"""Process-supervised, failure-isolated staging for one post-LGZ refinement batch.

The caller must hold the workspace lock and validate the LGZ completion receipt.
The batch does not publish private staging or pretend that App delivery is done.
It returns verified staged results so a separate publication transaction can
commit successful branches even when another native tool fails.
"""
from __future__ import annotations

from collections import deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager, nullcontext
import csv
import ctypes
import fcntl
import math
import select
import hashlib
import io
import json
from pathlib import Path
import os
import re
import signal
import stat
import subprocess
import tempfile
import threading
import time
import sys
import uuid

try:
    from workspace_migration import durable_json as atomic_json
    from workspace_layout import automatic_dir, WorkspaceLayout, TOOL_DIRECTORIES, workspace_join
    from post_lgz_degap import digest
    from refinement_tools import ToolError, fingerprint
    from refinement_recipes import select_tools, select_reads, broker_control, degap_worker_budget
    from refinement_native import stage_refinement
    from refinement_cache import find_completed
    from refinement_presets import sync_workspace
    from refinement_reports import build_tool_report, build_failure_report
    from refinement_overview import render_overview
    from refinement_source_evidence import build as build_source_evidence
    from refinement_source_marks import annotation_inputs
    from degap_manual_catalog import content_digest
except ModuleNotFoundError:
    from .workspace_migration import durable_json as atomic_json
    from .workspace_layout import automatic_dir, WorkspaceLayout, TOOL_DIRECTORIES, workspace_join
    from .post_lgz_degap import digest
    from .refinement_tools import ToolError, fingerprint
    from .refinement_recipes import select_tools, select_reads, broker_control, degap_worker_budget
    from .refinement_native import stage_refinement
    from .refinement_cache import find_completed
    from .refinement_presets import sync_workspace
    from .refinement_reports import build_tool_report, build_failure_report
    from .refinement_overview import render_overview
    from .refinement_source_evidence import build as build_source_evidence
    from .refinement_source_marks import annotation_inputs
    from .degap_manual_catalog import content_digest


try:
    import resource_telemetry as telemetry
except ImportError:  # an older prepared runtime has no observer
    telemetry = None


def _stat_token(path: Path, *, nonempty: bool = True) -> dict:
    try:
        st = Path(path).stat()
    except OSError as exc:
        raise ToolError(f"required refinement file is missing: {path}") from exc
    if not stat.S_ISREG(st.st_mode) or (nonempty and st.st_size <= 0):
        raise ToolError(f"required refinement file is missing or empty: {path}")
    return {"size": st.st_size, "mtime_ns": st.st_mtime_ns}


def baseline_seal(root):
    final_path = workspace_join(root, "metadata/grt_final_path.json")
    payload = json.loads(final_path.read_bytes())
    q4_path = workspace_join(root, payload["q4_relpath"])
    sealed = {
        str(final_path): _stat_token(final_path, nonempty=True),
        str(q4_path): _stat_token(q4_path, nonempty=True),
    }
    ref_tsv = workspace_join(root, "metadata/reference.tsv")
    if ref_tsv.is_file():
        with ref_tsv.open(newline="", encoding="utf-8") as handle:
            rows = list(csv.DictReader(handle, delimiter="\t"))
        if len(rows) == 1 and rows[0].get("fasta_relpath"):
            ref_path = workspace_join(root, rows[0]["fasta_relpath"])
            if ref_path.is_file():
                sealed[str(ref_path)] = _stat_token(ref_path, nonempty=True)
    return sealed


def check_seal(seal):
    if not isinstance(seal, dict):
        return
    for path, expected in seal.items():
        p = Path(path)
        try:
            st = p.stat()
        except OSError as exc:
            raise ToolError(f"shared refinement input changed: {path}") from exc
        if not stat.S_ISREG(st.st_mode):
            raise ToolError(f"shared refinement input changed: {path}")
        if isinstance(expected, dict):
            if st.st_size != expected.get("size") or st.st_mtime_ns != expected.get("mtime_ns"):
                raise ToolError(f"shared refinement input changed: {path}")
        elif isinstance(expected, str):
            if digest(p) != expected:
                raise ToolError(f"shared refinement input changed: {path}")
        elif st.st_size <= 0:
            raise ToolError(f"shared refinement input changed: {path}")


def freeze_reads(groups, selected):
    aliases = {str(Path(p).absolute()): str(Path(p).resolve()) for paths in groups.values() for p in paths}
    frozen = {kind: [aliases[str(Path(p).absolute())] for p in groups[kind]] for kind in ("hifi", "ont")}
    stats, manifests = {}, {}
    for tool in selected:
        rows = []
        for kind, paths in select_reads(tool, frozen)["selected"].items():
            for path in paths:
                if path not in stats:
                    stats[path] = _stat_token(Path(path), nonempty=True)
                rows.append(dict(technology=kind, path=path, **stats[path]))
        manifests[tool] = rows
    return frozen, stats, aliases, manifests


def check_aliases(aliases):
    for alias, target in aliases.items():
        if str(Path(alias).resolve()) != target:
            raise InputChanged(f"requested reads alias changed: {alias}")


def attest_reads(expected, recipe, *, skipped=False):
    rows = recipe.get("reads") if isinstance(recipe, dict) else None
    if not isinstance(rows, list) or len(rows) != len(expected):
        raise InputChanged("consumed reads inventory differs from frozen request")
    for actual, want in zip(rows, expected):
        if (not isinstance(actual, dict) or any(actual.get(k) != want[k] for k in ("technology", "path"))
                or (not skipped and actual.get("not_consumed"))):
            raise InputChanged("ordered reads binding differs from frozen request")


def parallel_width(threads, count, explicit):
    value = explicit if explicit is not None else os.environ.get("CGAT_REFINE_PARALLEL_TOOLS", "auto")
    if value == "auto":
        value = 2 if threads >= 8 else 1
    if not re.fullmatch(r"[1-9][0-9]*", str(value)):
        raise ToolError("max_parallel_tools must be positive")
    width = min(int(value), threads, count)
    # When the launcher has a qualified per-attempt envelope, budget all
    # simultaneous attempts against this family's share, not the entire job.
    if "GPM_REFINEMENT_MEMORY_BYTES" in os.environ and "CGAT_REFINE_ATTEMPT_PEAK_BYTES" in os.environ:
        peak = int(os.environ["CGAT_REFINE_ATTEMPT_PEAK_BYTES"])
        if peak > 0:
            width = min(width, int(os.environ["GPM_REFINEMENT_MEMORY_BYTES"]) // peak)
            if width < 1:
                raise ToolError("refinement memory budget cannot cover one attempt")
    return width


def _cancel_scope(env):
    if env.get("CGAT_RESOURCE_BROKER"):
        try:
            broker_control(env, "cancel")
        except (OSError, ValueError) as error:
            # Never let a lost broker skip local process-group cleanup.
            print(f"[REFINEMENT] broker cancellation unavailable: {type(error).__name__}", file=sys.stderr)


def _broker_overlay(stack, threads):
    if "CGAT_RESOURCE_BROKER" in os.environ:
        if not os.path.isabs(os.environ["CGAT_RESOURCE_BROKER"]):
            raise ToolError("configured resource broker lacks capability")
        return lambda scope: {"CGAT_RESOURCE_SCOPE": scope}
    if not os.environ.get("CGAT_REFINE_ATTEMPT_PEAK_BYTES"):
        return lambda scope: {}  # no qualified whole-tool memory envelope
    try:
        from dynamic_resources import ResourceLedger
        from resource_broker import ResourceBroker
    except ImportError:
        return lambda scope: {}
    directory = stack.enter_context(tempfile.TemporaryDirectory(prefix="cgat-broker-"))
    broker = stack.enter_context(ResourceBroker(ResourceLedger(threads), runtime_dir=Path(directory)))
    return broker.env_overlay


@contextmanager
def bounded_affinity(threads):
    """Serial callers keep native settings; pipeline helpers inherit the same CPU cap."""
    original = os.sched_getaffinity(0)
    allowed = set(sorted(original)[:threads])
    if allowed == original:
        yield
    else:
        os.sched_setaffinity(0, allowed)
        try:
            yield
        finally:
            os.sched_setaffinity(0, original)


def _worker_command():
    return [sys.executable, "-B", str(Path(__file__).resolve())]


def _worker(task):
    root, tool, threads = Path(task["root"]), task["tool"], task["threads"]
    if task["family"] == "gap":
        return stage_refinement(root, tool, task["groups"], threads, run_id=task["attempt"])
    if task["family"] == "tel":
        from telomere_batch import native_worker
        return native_worker(task)
    raise ToolError("unknown native worker family")


def _timeout(name, default):
    seconds = float(os.environ.get(name, default))
    if not math.isfinite(seconds) or seconds <= 0:
        raise ToolError(f"invalid {name}")
    return seconds


def _drain_children():
    # Private Linux subreaper. Killing and reaping *direct* children repeatedly
    # captures double forks and detached sessions too. Unreaped PIDs cannot recycle.
    while True:
        try:
            pid, _ = os.waitpid(-1, os.WNOHANG)
        except ChildProcessError:
            return
        if pid:
            continue
        for pid in Path(f"/proc/self/task/{os.getpid()}/children").read_text().split():
            try:
                os.kill(int(pid), signal.SIGKILL)
            except ProcessLookupError:
                pass
        time.sleep(.01)


def _become_subreaper():
    if ctypes.CDLL(None, use_errno=True).prctl(36, 1, 0, 0, 0):  # PR_SET_CHILD_SUBREAPER
        raise ToolError("cannot supervise native descendants")


def _attempt_owner(command):
    # An isolated adoption domain per attempt: if the guard is killed, even
    # setsid/double-forked native children are reparented here, not to PID 1.
    # Both processes inherit the coordinator lifeline and outer barrier. The
    # owner cannot release its token or report guard exit until adoption drains.
    _become_subreaper()
    try:
        guard = subprocess.Popen([sys.executable, "-B", __file__, "--attempt-guard", *command],
                                 close_fds=False)  # only FDs explicitly passed to this exec'd owner
        code = guard.wait()
    finally:
        _drain_children()
    if code < 0:
        _cancel_scope(os.environ)
        raise ToolError(f"attempt guard exited {code}")
    return code


def _attempt_guard(command):
    _become_subreaper()
    if os.read(0, 1) != b"1":
        raise ToolError("attempt not admitted by coordinator")
    task = json.loads(Path("request.json").read_text())
    env = dict(os.environ)
    owner = env.get("CGAT_REFINE_DRAIN_DIR")
    stop = Path(owner, "stop") if owner else None
    deadline = (time.monotonic() + _timeout("CGAT_REFINE_ATTEMPT_TIMEOUT", 0)
                if "CGAT_REFINE_ATTEMPT_TIMEOUT" in env else math.inf)
    lifelines = [0]
    if "CGAT_REFINE_SIGNAL_FD" in env:
        lifelines.append(int(env["CGAT_REFINE_SIGNAL_FD"]))
    def check():
        if select.select(lifelines, [], [], 0)[0] or (stop and stop.exists()):
            raise ToolError("attempt cancelled by coordinator")
        if time.monotonic() >= deadline:
            raise TimeoutError("native attempt deadline expired")
    broker = bool(env.get("CGAT_RESOURCE_BROKER"))
    lease = None
    ok = False
    try:
        check()
        cpu = len(task["cpus"])
        os.sched_setaffinity(0, task["cpus"])
        native_env = dict(env)
        native_env.pop("CGAT_REFINE_SIGNAL_FD", None)
        native_env.pop("CGAT_REFINE_DRAIN_DIR", None)
        if broker:
            # Opaque attempt owns ONE fixed grant; descendants inherit affinity,
            # not the broker capability. Inner TGS/DEGAP leases must not nest.
            peak = int(env.get("CGAT_REFINE_ATTEMPT_PEAK_BYTES", "0"))
            if peak <= 0:
                raise ToolError("configured broker requires CGAT_REFINE_ATTEMPT_PEAK_BYTES")
            until = time.monotonic() + _timeout("CGAT_REFINE_ADMISSION_TIMEOUT", 30)
            while True:
                check()
                grant = broker_control(env, "request", attempt=task["attempt"], stage="native", min_cpu=cpu,
                                       desired_cpu=cpu, peak_bytes=peak, wait_seconds=0)
                if grant["status"] == "grant":
                    lease = grant["lease_id"]
                    if grant["cpu"] != cpu:
                        raise ToolError("broker grant does not cover native attempt")
                    break
                if time.monotonic() >= until:
                    raise TimeoutError("resource admission deadline expired")
                time.sleep(.1)
            for key in ("CGAT_RESOURCE_BROKER", "CGAT_RESOURCE_SCOPE", "CGAT_RESOURCE_TOKEN"):
                native_env.pop(key, None)
            native_env["CGAT_REFINE_GRANTED_CPU"] = str(cpu)
        # Pin the group before exec: even a lost 'started' acknowledgement
        # cannot leave an unregistered native command running.
        gate = "import os,sys;go=os.read(0,1);os.dup2(os.open(os.devnull,0),0);" \
               "os.execv(sys.argv[1],sys.argv[1:]) if go==b'1' else sys.exit(125)"
        child = subprocess.Popen([sys.executable, "-c", gate, *command], stdin=subprocess.PIPE,
                                 env=native_env, start_new_session=True)
        with child.stdin:
            if broker:
                ticks = Path(f"/proc/{child.pid}/stat").read_text().rsplit(") ", 1)[1].split()[19]
                broker_control(env, "started", lease_id=lease, pid=child.pid, pgid=child.pid, start_ticks=ticks)
                status = broker_control(env, "status", lease_id=lease)
                if status.get("draining", True) or status.get("cancelled", True):
                    raise ToolError("broker draining before native launch")
            check()
            Path("native.begin").write_text(str(time.monotonic_ns()))
            child.stdin.write(b"1")
        last_status = time.monotonic()
        while True:
            check()
            if broker and time.monotonic() - last_status >= 0.25:
                last_status = time.monotonic()
                status = broker_control(env, "status", lease_id=lease)
                if status.get("cancelled", True) or status.get("draining", True):
                    raise ToolError("native lease revoked")
            if child.poll() is not None:
                break
            time.sleep(.05)
        if child.returncode:
            raise ToolError(f"native worker exited with status {child.returncode}")
        reply = json.loads(Path("result.json").read_text())
        if "error" in reply:
            raise ToolError(reply["error"])
        result = reply["result"]
        if task["family"] == "gap":
            expected = WorkspaceLayout.detect(Path(task["root"])).path(
                f".runtime/refinement/{TOOL_DIRECTORIES[task['tool']]}/{task['attempt']}/final")
            if ((result["tool"], result["run_id"]) != (task["tool"], task["attempt"])
                    or Path(result["staging"]) != expected or not expected.is_dir()):
                raise ToolError("worker result belongs to another attempt")
        if task["family"] == "tel":
            if not (isinstance(result, list) and len(result) == 4 and isinstance(result[2], dict)
                    and isinstance(result[3], dict)):
                raise ToolError("invalid telomere worker result")
            proposal = Path(result[0])
            if (not proposal.is_file() or proposal.is_symlink() or
                    proposal != Path(task["parent"]) and not proposal.resolve().is_relative_to(task["job"])):
                raise ToolError("telomere result belongs to another attempt")
        ok = True
    finally:
        ended = time.monotonic_ns()
        try:
            if broker and not ok:
                _cancel_scope(env)
        finally:
            _drain_children()
        if lease:
            broker_control(env, "finished", lease_id=lease, exit_status="ok" if ok else "failed")
        Path("native.end").write_text(str(ended))


def supervise(root, tools, threads, width, prepare, finish, verify, *, family, batch, parent_variant=None,
              intervals=None):
    """Only the parent folds results. Two private subreapers contain each native subtree."""
    parent_id = telemetry.parent_attempt() if telemetry else None
    intervals = intervals if intervals is not None else {}
    live = {}
    critical = False
    stopped = None

    def check_stop():
        if stopped:
            from post_lgz_refinement import Terminated
            raise Terminated(stopped)

    def stop(number, _frame):
        nonlocal stopped
        if not stopped:
            stopped = number
            if not critical:
                check_stop()

    def close_attempt(owner, cwd):
        owner.stdin.close()  # revoke a surviving guard's lifeline
        if owner.wait() < 0:
            # Even without an enclosing workspace barrier, do not reclaim the
            # attempt directory or reuse the lane while its guard is draining.
            with (cwd / "drain.lock").open("rb") as barrier:
                fcntl.flock(barrier, fcntl.LOCK_EX)

    starts = {}
    def bounds(tool, cwd=None):
        unit, attempt, start = starts[tool]
        end = time.monotonic_ns()
        if cwd:
            for file in ("native.begin", "native.end"):
                if (cwd/file).exists():
                    stamp = int((cwd/file).read_text())
                    if not start <= stamp <= end:
                        raise ValueError("invalid native interval")
                    if file == "native.begin":
                        start = stamp
                    else:
                        end = stamp
        phase = (telemetry.begin(unit, batch=batch, tool_attempt=attempt, parent_variant=parent_variant,
                                 attempt_id=attempt, parent_id=parent_id, at_ns=start) if telemetry else None)
        intervals[tool] = [phase, end]

    def complete(tool, result=None, error=None, reused=False):
        if tool not in intervals:
            bounds(tool)
        finish(tool, result, error, reused)

    cpus = sorted(os.sched_getaffinity(0))[:threads]
    width = min(width, len(cpus))
    slots = len(cpus) // width
    pending = deque(tools)
    with ExitStack() as stack:
        for sig in (signal.SIGINT, signal.SIGTERM):
            stack.callback(signal.signal, sig, signal.signal(sig, stop))
        tmp = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="attempts-", dir=root)))
        signal_fd = None
        overlay = None
        try:
            while live or pending:
                check_stop()
                if pending and len(live) < width:
                    tool = pending.popleft()
                    attempt = uuid.uuid4().hex
                    unit = family + "." + ("telseeker" if family == "tel" and tool == "degap" else tool)
                    starts[tool] = unit, attempt, time.monotonic_ns()
                    try:
                        task, cached = prepare(tool, attempt)
                        if task is not None:
                            if overlay is None:
                                overlay = _broker_overlay(stack, threads)
                            lane = next(i for i in range(width) if all(row[3] != i for row in live.values()))
                            cwd = tmp / attempt
                            cwd.mkdir(mode=0o700)
                            env = {**os.environ, **overlay(unit + ":" + attempt), "TMPDIR": str(cwd)}
                            env.pop("CGAT_TELEMETRY_CHANNEL", None)
                            # A local ledger covers this whole affinity; an external
                            # broker may share a smaller allocation with other jobs.
                            sole = not live and not pending and "CGAT_RESOURCE_BROKER" not in os.environ
                            assigned = cpus if sole else cpus[lane*slots:(lane+1)*slots]
                            task.update(tool=tool, attempt=attempt, family=family, cpus=assigned,
                                        threads=max(1, len(assigned) - task.get("helpers", 0)))
                            (cwd / "request.json").write_text(json.dumps(task))
                            check_stop()
                            critical = True
                            if (not env.get("CGAT_REFINE_DRAIN_DIR") and
                                    os.environ.get("GPM_REPORT_UNIT_ID") in ("refinement", "telomere_refinement")):
                                # The run-all owner signals its command group, and waits on
                                # its stdout pipe. Guards retain stdout through drain but
                                # survive group escalation. This in-group sentinel closes
                                # the second lifeline even if the coordinator is stuck in C.
                                if signal_fd is None:
                                    signal_fd, writer = os.pipe()
                                    stack.callback(os.close, signal_fd)
                                    try:
                                        sentinel = subprocess.Popen([sys.executable, "-c", "import os;os.read(0,1)"],
                                            stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                            pass_fds=(writer,))
                                    finally:
                                        os.close(writer)
                                    stack.callback(sentinel.wait)
                                    stack.callback(sentinel.stdin.close)
                                env["CGAT_REFINE_SIGNAL_FD"] = str(signal_fd)
                            # Shared token is inherited atomically with spawn. The lock owner
                            # obtains EX only after both subreapers finish their drain.
                            with ExitStack() as launch:
                                fds = () if signal_fd is None else (signal_fd,)
                                attempt_lock = launch.enter_context((cwd / "drain.lock").open("xb"))
                                fcntl.flock(attempt_lock, fcntl.LOCK_SH)
                                fds += (attempt_lock.fileno(),)
                                if directory := env.get("CGAT_REFINE_DRAIN_DIR"):
                                    token = launch.enter_context(open(Path(directory)/"guards", "rb"))
                                    fcntl.flock(token, fcntl.LOCK_SH)
                                    fds += (token.fileno(),)
                                check_stop()
                                owner = subprocess.Popen([sys.executable, "-B", str(Path(__file__).resolve()),
                                                          "--attempt-owner", *_worker_command()], cwd=cwd, env=env,
                                                         stdin=subprocess.PIPE, start_new_session=True, pass_fds=fds)
                                live[tool] = owner, cwd, env, lane
                                check_stop()
                                owner.stdin.write(b"1")
                                owner.stdin.flush()
                            critical = False
                    except Exception as error:
                        critical = False
                        complete(tool, error=error)
                    else:
                        if task is None:
                            complete(tool, cached, reused=cached is not None)
                    continue
                for tool, (owner, cwd, env, _) in list(live.items()):
                    if owner.poll() is None:
                        continue
                    close_attempt(owner, cwd)
                    bounds(tool, cwd)
                    del live[tool]
                    try:
                        if owner.returncode:
                            raise ToolError((cwd/"error.txt").read_text() if owner.returncode > 0 and (cwd/"error.txt").exists()
                                            else f"attempt owner exited {owner.returncode}")
                        result = json.loads((cwd/"result.json").read_text())["result"]
                    except Exception as error:
                        _cancel_scope(env)
                        complete(tool, error=error)
                    else:
                        try:
                            complete(tool, result)
                        except BaseException:
                            _cancel_scope(env)
                            raise
                if live:
                    time.sleep(.02)
        finally:
            critical = True
            for owner, _, _, _ in live.values():
                owner.stdin.close()
            for owner, cwd, _, _ in live.values():
                close_attempt(owner, cwd)
            for tool, (_, cwd, _, _) in live.items():
                if tool not in intervals:
                    bounds(tool, cwd)
            for tool in starts.keys() - intervals.keys():
                bounds(tool)
    check_stop()


class InputChanged(ToolError):
    pass


def _prewarm_read_subtraction(root: Path, layout: WorkspaceLayout, final: dict, selected, groups: dict, threads: int) -> None:
    """Pre-warm shared ReadSubtraction once at full batch threads before parallel tools spawn."""
    if "CGAT_RESOURCE_BROKER" in os.environ:
        return
    sub_tools = [t for t in selected if t in ("degap", "tgsgapcloser", "lrgapcloser")]
    if not sub_tools:
        return
    chroms = final.get("chromosomes") or ()
    if not any(int(c.get("q4_length", c.get("length", 0))) > 200_000 for c in chroms if isinstance(c, dict)):
        return
    try:
        from project_minimap import project_policy
        from refinement_presets import effective as effective_degap
        from refinement_read_subtraction import (
            ENV_READ_SUBTRACTION_ONT_MIN_TARGETS,
            prepare_read_subtraction_for_conversions,
            resolve_workspace_telomere_motif,
        )
        from refinement_reads import shared_cache
        from refinement_recipes import _count_baseline_gaps, prepare_native_reads

        degap_params = effective_degap(root)
        sub_mode = degap_params.get("read_subtraction", "auto")
        if sub_mode not in ("shadow", "auto"):
            return
        prep_tool = "degap" if "degap" in sub_tools else sub_tools[0]
        baseline_fasta = layout.path(final["q4_relpath"])
        with bounded_affinity(threads):
            pre_reads = prepare_native_reads(
                prep_tool,
                groups,
                shared_cache(layout),
                shared_degap=(prep_tool == "degap"),
                include_degap_parts=False,
            )
            conversions = pre_reads.get("conversions") or {}
            if not conversions:
                return
            target_count = 1
            raw_min = (os.environ.get(ENV_READ_SUBTRACTION_ONT_MIN_TARGETS) or "").strip()
            if "ont" in conversions and raw_min.isdigit() and int(raw_min) > 1:
                target_count = _count_baseline_gaps(baseline_fasta, int(raw_min)) or 1
            baseline_bp = sum(int(c.get("q4_length", c.get("length", 0))) for c in chroms if isinstance(c, dict)) or None
            prepare_read_subtraction_for_conversions(
                conversions,
                baseline_fasta,
                mode=sub_mode,
                threads=threads,
                policy=project_policy(root),
                motif=resolve_workspace_telomere_motif(root),
                edge=degap_params.get("edge", 500),
                allow_step3_reuse=False,
                target_count=target_count,
                baseline_bp=baseline_bp,
            )
    except Exception as exc:
        print(f"[REFINEMENT] ReadSubtraction prewarm skipped ({exc}); tools will proceed normally.", flush=True)


def baseline_has_gap(layout, final):
    """Share the worker's skip predicate with the launcher's scheduling hint."""
    with layout.path(final['q4_relpath']).open('rb') as fasta:
        if final.get('backbone_mode') == 'user_supplied':
            from backbone_refinement import has_gap as has_structural_gap
            return has_structural_gap(fasta)
        # Bound memory even for unwrapped chromosome records. A long header
        # remains a header across readline chunks; its name is not sequence.
        at_start = True
        while chunk := fasta.readline(1 << 20):
            if at_start:
                header = chunk.startswith(b'>')
            if not header and (b'N' in chunk or b'n' in chunk):
                return True
            at_start = chunk.endswith(b'\n')
    return False


def _failure(root, tool, record, error):
    record.update(status="failed", error_type=type(error).__name__, error=str(error))
    try:
        record["report"] = build_failure_report(root, tool, record["run_id"], error, phase=record["phase"])
    except Exception as report_error:
        record["report_error"] = str(report_error)


def _parallel_reports(root, batch, staged, target):
    # Workers own distinct tool directories. Only the coordinator touches the
    # batch, telemetry, or staged result mappings. Preserve batch["threads"]
    # for source_evidence so its thread-bound recipe stays cache-compatible
    # across single-tool, partial-failure, and multi-tool runs.
    workers = min(len(staged), batch["threads"], 4)
    if not workers:
        return
    threads = batch["threads"]
    # Serialize source_evidence calls that may spawn multithreaded minimap2/
    # cen_scan subprocesses; zero-patch measurements are pure single-threaded
    # Python and run concurrently, and all tool reports run concurrently.
    heavy_evidence = threading.Semaphore(1)

    def prepare_tool(result):
        accepted = result.get("provenance", {}).get("accepted_edit_count")
        if isinstance(accepted, int) and accepted == 0:
            ev = build_source_evidence(root, result, threads)
        else:
            with heavy_evidence:
                ev = build_source_evidence(root, result, threads)
        enriched = {**result, "source_evidence": ev}
        try:
            rep = build_tool_report(root, enriched)
        except Exception as error:
            return ev, None, error
        return ev, rep, None

    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {tool: pool.submit(prepare_tool, result) for tool, result in staged.items()}
        for tool, future in futures.items():
            record = batch["tools"][tool]
            try:
                ev, rep, report_error = future.result()
                staged[tool]["source_evidence"] = record["source_evidence"] = ev
                record["phase"] = "report"
                if report_error is not None:
                    raise report_error
                record.update(report=rep, phase="staged", status="staged")
            except Exception as error:
                _failure(root, tool, record, error)
            atomic_json(target, batch)


def execute_batch(root, groups, threads, *, tools=None, batch_id=None, max_parallel_tools=None,
                  defer_outcomes=False, render_overview_now=True):
    root = Path(root).resolve()
    if WorkspaceLayout.detect(root).version != 2:
        raise ToolError("refinement batch requires explicit migration to the numbered workspace")
    selected = select_tools(tools, has_reads=any(groups.values()))
    if type(threads) is not int or threads < 1:
        raise ToolError("refinement threads must be positive")
    batch_id = batch_id or uuid.uuid4().hex
    if not re.fullmatch(r"[0-9a-f]{32}", batch_id):
        raise ToolError("invalid refinement batch identity")
    target = root / ".runtime/refinement/batches" / (batch_id + ".json")
    if target.exists() or target.is_symlink():
        raise ToolError("refinement batch already exists; resume requires content validation")
    if telemetry:
        for unit in telemetry.GAP:
            if unit[4:] not in selected:
                telemetry.end(telemetry.begin(unit, batch=batch_id), "not_requested", "not_run")
    # No tools selected does not fabricate a refined result or require new reads.
    if not selected:
        batch = {"schema": "cgat.refinement-batch", "schema_version": 1, "batch_id": batch_id,
                 "status": "not_requested", "tools": {}, "exit_code": 0}
        atomic_json(target, batch)
        return {"batch": batch, "staged_results": {}, "exit_code": 0}
    for tool in selected:
        select_reads(tool, groups)
    layout = WorkspaceLayout.detect(root)
    final = json.loads(layout.path('metadata/grt_final_path.json').read_text())
    if not baseline_has_gap(layout, final):
        if telemetry:
            for tool in selected:
                telemetry.end(telemetry.begin("gap." + tool, batch=batch_id), "skipped", "not_run")
        print('[REFINEMENT] 0 gaps in LGZ baseline; skipping all requested tools', flush=True)
        batch = {'schema': 'cgat.refinement-batch', 'schema_version': 1, 'batch_id': batch_id,
                 'status': 'no_remaining_gaps', 'gap_count': 0, 'exit_code': 0,
                 'tools': {tool: {'status': 'no_remaining_gaps', 'native_executed': False} for tool in selected}}
        atomic_json(target, batch)
        return {'batch': batch, 'staged_results': {}, 'exit_code': 0}
    width = parallel_width(threads, len(selected), max_parallel_tools)
    sealed = baseline_seal(root)
    groups, shared_reads, aliases, manifests = freeze_reads(groups, selected)
    supervised = width > 1 or "CGAT_RESOURCE_BROKER" in os.environ or "CGAT_REFINE_ATTEMPT_TIMEOUT" in os.environ
    staged, intervals = {}, {}
    parallel_prep = threads >= 2 and len(selected) > 1
    quartet_noop = False
    if "quartet" in selected:
        from refinement_recipes import _count_baseline_gaps
        quartet_noop = _count_baseline_gaps(layout.path(final['q4_relpath']), 1) == 0
    batch = {"schema": "cgat.refinement-batch", "schema_version": 1, "batch_id": batch_id,
             "status": "running", "baseline_inputs": sealed, "threads": threads, "reads_inputs": shared_reads,
             "read_aliases": aliases, "read_manifests": manifests,
             "tools": {tool: {"status": "pending"} for tool in selected}, "exit_code": None}
    atomic_json(target, batch)
    invalidated = False
    outcomes = {}

    def verify():
        pass

    # Planning and dispatch must use the same validated receipt (or failure).
    # Surface lookup errors in the normal per-tool attempt, not as batch errors.
    lookups = {}

    def lookup(tool):
        if tool not in lookups:
            try:
                if tool == "degap":
                    sync_workspace(root)
                lookups[tool] = find_completed(root, tool, groups)
            except Exception as error:
                lookups[tool] = error
        if isinstance(lookups[tool], Exception):
            raise lookups[tool]
        return lookups[tool]

    def peer_skips_native(tool):
        if quartet_noop and tool == "quartet":
            return True
        try:
            return lookup(tool) is not None
        except Exception:
            # A failing peer lookup will fail immediately in prepare() without
            # spawning a native worker, so it consumes no CPU lane.
            return True

    def prefer_full_degap_lane(other_tools, lanes):
        # External broker work requires an attempt lease even to size workers;
        # keep its concurrent queue and dispatch-time cache lookups intact.
        if "CGAT_RESOURCE_BROKER" in os.environ:
            return False
        try:
            if lookup("degap") is not None:
                return False
            if all(peer_skips_native(t) for t in other_tools):
                return True
            baseline = layout.path(final["q4_relpath"])
            full_workers, _ = degap_worker_budget(baseline, threads)
            split_workers, _ = degap_worker_budget(baseline, max(1, threads // lanes))
            return full_workers > split_workers
        except Exception:
            # A scheduling hint must not prevent healthy siblings from running.
            return False

    def prepare(tool, attempt):
        batch["tools"][tool].update(status="running", request_attempt=attempt, run_id=attempt, phase="native")
        atomic_json(target, batch)
        cached = lookup(tool)
        if cached is not None:
            return None, cached
        if tool == "quartet" and quartet_noop:
            # The unchanged-result writer still produces its normal receipt. Defer
            # it to the canonical fold; no native worker/lease for this operation.
            return None, None
        return dict(root=str(root), groups=groups, expected_reads=manifests[tool]), None

    def finish(tool, result, error, reused):
        record = batch["tools"][tool]
        outcomes[tool] = result, error, reused
        origin = result["run_id"] if result else record["request_attempt"]
        if result is not None:
            receipt = dict(phase="native_completed", request_attempt=record["request_attempt"], origin=origin,
                           result=result)
            path = target.parent/batch_id/(tool+".native.json")
            atomic_json(path, receipt)
            record.update(status="native_completed", phase="awaiting_admission", run_id=origin,
                          final_staging=result["staging"], completion=str(path))
            if reused:
                record["reused_from"] = origin
        if error is not None:
            record.update(status="failed", error=str(error))
        atomic_json(target, batch)

    def stage(tool, attempt):
        writer = (telemetry.phase("other", "gap.quartet.materialize", batch=batch_id, tool_attempt=attempt)
                  if telemetry and tool == "quartet" and quartet_noop else nullcontext())
        with writer, bounded_affinity(threads):
            return stage_refinement(root, tool, groups, threads, run_id=attempt)

    try:
        if supervised:
            if width > 1:
                _prewarm_read_subtraction(root, layout, final, selected, groups, threads)
            # Only native launch order changes. Admission, reporting and
            # publication still fold in selected order across both phases.
            launch = list(selected)
            if width > 1 and "degap" in launch and "lrgapcloser" in launch:
                launch.remove("lrgapcloser")
                launch.insert(1, "lrgapcloser")
            # A no-op quartet has no native lease and must not reserve a CPU lane.
            lanes = min(width, max(1, len(launch) - int(quartet_noop)))
            phases = [(launch, lanes)]
            if "degap" in launch and lanes > 1:
                other_tools = [t for t in launch if t != "degap"]
                if prefer_full_degap_lane(other_tools, lanes):
                    peer_lanes = min(width, max(1, len(other_tools) - int(quartet_noop)))
                    phases = [(other_tools, peer_lanes), (["degap"], 1)]
            for phase_tools, phase_lanes in phases:
                supervise(target.parent, phase_tools, threads, phase_lanes, prepare, finish, verify,
                          family="gap", batch=batch_id, intervals=intervals)
        for tool in selected:
            record = batch["tools"][tool]
            attempt = record.get("request_attempt") or uuid.uuid4().hex
            record.update(status="running", run_id=record.get("run_id", attempt), phase="native")
            atomic_json(target, batch)
            phase = telemetry.begin("gap." + tool, batch=batch_id, tool_attempt=attempt) if telemetry and not supervised else None
            result = None
            if tool == "quartet" and quartet_noop:
                record["native_executed"] = False
            try:
                try:
                    if supervised:
                        result, error, reused = outcomes[tool]
                        if error is not None:
                            raise error
                        if result is None:
                            result = stage(tool, attempt)
                    else:
                        result = lookup(tool)
                        reused = result is not None
                        if not reused:
                            result = stage(tool, attempt)
                    if not reused and final.get("backbone_mode") == "user_supplied":
                        from backbone_refinement import admit
                        admit(root, result)
                    if reused:
                        record["reused_from"] = result["run_id"]
                        record["requested_reads"] = select_reads(tool, groups)
                    record.update(status="running" if parallel_prep else "staged", run_id=result["run_id"],
                                  final_staging=result["staging"])
                    staged[tool] = result
                    execution = result.get("provenance", {}).get("execution", {})
                    if "native_executed" in execution:
                        record["native_executed"] = execution["native_executed"]
                    record.update(phase="source_evidence", native_status="staged", native_reused=execution.get("native_reused", False),
                                  native_origin=execution.get("native_origin"))
                    atomic_json(target, batch)
                    if parallel_prep:
                        continue
                    result["source_evidence"] = build_source_evidence(root, result, threads)
                    record["source_evidence"] = result["source_evidence"]
                    record["phase"] = "report"
                    record["report"] = build_tool_report(root, result)
                    record["phase"] = "staged"
                except Exception as error:
                    if record["phase"] == "native":
                        marker = automatic_dir(root, tool) / "02_jobs" / record["run_id"] / "invocation.json"
                        try:
                            if marker.is_symlink():
                                raise ValueError("invalid invocation marker")
                            state = json.loads(marker.read_text())
                            if state.get("native_status") == "success" and state.get("phase") == "admission":
                                record.update(phase="admission", native_status="success", native_reused=state.get("native_reused", False),
                                              native_origin=state.get("native_origin"))
                        except (OSError, ValueError, TypeError):
                            pass
                    _failure(root, tool, record, error)
            finally:
                if telemetry and not supervised:
                    if sys.exc_info()[0]:
                        telemetry.end(phase, "interrupted" if isinstance(sys.exc_info()[1], KeyboardInterrupt) else "failed")
                    elif parallel_prep and tool in staged:
                        intervals[tool] = phase, time.monotonic_ns()
                    else:
                        telemetry.outcome(phase, record, result)
            atomic_json(target, batch)
        if parallel_prep:
            _parallel_reports(root, batch, staged, target)
        failed = any(record["status"] == "failed" for record in batch["tools"].values())
        ready = any(record["status"] == "staged" for record in batch["tools"].values())
        batch.update(status="partial_failure" if failed and ready else "failed" if failed else "staged", exit_code=int(failed))
        batch["reads_inputs"] = shared_reads
        if render_overview_now:
            try:
                batch["overview"] = render_overview(root, batch, staged)
            except Exception as error:
                batch["overview_error"] = {"type": type(error).__name__, "message": str(error)}
                if batch["exit_code"] == 0:
                    batch["status"] = "report_failed"
                batch["exit_code"] = 1
        atomic_json(target, batch)
        answer = {"batch": batch, "staged_results": staged, "exit_code": batch["exit_code"]}
        if defer_outcomes and intervals:
            answer["_native_intervals"] = intervals.copy()
            intervals.clear()
        return answer
    except BaseException as error:
        for record in batch["tools"].values():
            if record["status"] == "running":
                record["status"] = "interrupted"
            elif record["status"] == "pending":
                record["status"] = "not_started"
        batch.update(status="interrupted", exit_code=128 + getattr(error, "signal_number", 2))
        atomic_json(target, batch)
        raise
    finally:
        _fold_telemetry(intervals, batch, staged)


def _fold_telemetry(intervals, batch, results):
    if telemetry:
        for tool, (phase, at) in intervals.items():
            record = dict(batch["tools"][tool])
            if batch["status"] == "invalidated":
                record["status"] = "invalidated"
            elif batch["status"] == "interrupted" and record["status"] != "failed":
                record["status"] = "interrupted"
            telemetry.outcome(phase, record, results.get(tool), at_ns=at)


def publish_batch(root, lock, batch_result, *, render_overview_now: bool = True):
    deliveries = []
    try:
        return _publish_batch(root, lock, batch_result, deliveries, render_overview_now=render_overview_now)
    finally:
        # An initially successful commit can still be undone by a sibling's
        # seal check. Keep the original endpoint but report the terminal state.
        for phase, at, status, execution in deliveries:
            if batch_result["batch"]["status"] == "invalidated":
                status, execution = "failed", "unknown"
            telemetry.end(phase, status, execution, at_ns=at)
        _fold_telemetry(batch_result.pop("_native_intervals", {}), batch_result["batch"], batch_result["staged_results"])


_EMPTY_FILE_SHA256 = "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"


def _publish_batch(root, lock, batch_result, deliveries, *, render_overview_now=True):
    """Publish every successful branch with the real full/light App validator.

    This does not hold/reacquire a second lock or rerun native tools. The caller
    owns the existing outer lock for execution, archive creation and publication.
    """
    try:
        from refinement_commit import layout_and_lock, publish_result, current_publication, release_published_stages, undo_batch_publication, targets
        from refinement_delivery import build_delivery, validate_delivery, delivery_generation
    except ModuleNotFoundError:
        from .refinement_commit import layout_and_lock, publish_result, current_publication, release_published_stages, undo_batch_publication, targets
        from .refinement_delivery import build_delivery, validate_delivery, delivery_generation
    layout = layout_and_lock(root, lock)
    batch = batch_result["batch"]
    if not render_overview_now:
        batch.pop("overview", None)
    if not batch["tools"] or batch['status'] == 'no_remaining_gaps':
        return batch_result
    results = batch_result["staged_results"]
    if batch["status"] == "invalidated":
        raise ToolError("shared-input-invalidated refinement results cannot be published")
    releases = []
    eligible = [tool for tool in results if batch["tools"][tool]["status"] in {"staged", "published"}]

    def prepare_delivery(tool):
        result, record = results[tool], batch["tools"][tool]
        previous = current_publication(layout.root, tool, verify=False)
        live = targets(layout, tool)
        pub_fasta = live["final"] / "assembly.fa"
        prev_manifest = (
            ((previous or {}).get("areas") or {})
            .get("report", {})
            .get("new", {})
            .get("files", {})
            .get("manifest.json")
        )
        cur_manifest = (record.get("report") or {}).get("manifest_sha256")
        live_manifest = live["report"] / "manifest.json"
        live_delivery_dir = live["delivery"]
        delivery_files = (
            ((previous or {}).get("areas") or {})
            .get("delivery", {})
            .get("new", {})
            .get("files")
        )
        live_delivery_ok = (
            isinstance(delivery_files, dict)
            and bool(delivery_files)
            and all(
                (p := live_delivery_dir / rel).is_file()
                and (p.stat().st_size > 0 or expected_sha == _EMPTY_FILE_SHA256)
                for rel, expected_sha in delivery_files.items()
            )
        ) if delivery_files is not None else True
        gen_ok = True
        if previous and result.get("source_evidence") and (record.get("report") or {}).get("directory"):
            expected_gen = fingerprint(delivery_generation(layout.root, result, record["report"]))
            gen_ok = (previous.get("delivery_validation") or {}).get("generation_sha256") == expected_gen
        if (previous and previous.get("run_id") == result["run_id"]
                and prev_manifest is not None and prev_manifest == cur_manifest
                and gen_ok
                and live_manifest.is_file() and digest(live_manifest) == cur_manifest
                and live_delivery_ok
                and pub_fasta.is_file() and pub_fasta.stat().st_size > 0):
            if os.environ.get("CGAT_STRICT_VERIFY") == "1":
                current_publication(layout.root, tool, verify=True)
            return previous, None
        return None, build_delivery(layout.root, result, record["report"])

    # Keep the serial path lazy: an interruption must not start a later tool
    # before the previous receipt has been committed on a single-thread run.
    workers = min(len(eligible), batch.get("threads", 1), 4)
    phases = {}

    def begin(tool):
        record = batch["tools"][tool]
        phases[tool] = telemetry.begin("delivery", "gap." + tool, batch=batch["batch_id"],
                                       tool_attempt=record.get("run_id")) if telemetry else None
        record["phase"] = "app_delivery"

    try:
        with ThreadPoolExecutor(max_workers=workers) if workers > 1 else nullcontext() as pool:
            pending = {}
            if pool:
                for tool in eligible:
                    begin(tool)
                    pending[tool] = pool.submit(prepare_delivery, tool)
            for tool in eligible:
                if not pool:
                    begin(tool)
                result, record = results[tool], batch["tools"][tool]
                status, execution = "failed", "unknown"
                try:
                    receipt, delivery = pending[tool].result() if pool else prepare_delivery(tool)
                    if receipt is None:
                        record["phase"] = "publication"
                        receipt = publish_result(layout.root, lock, result, record["report"], delivery, validate_delivery)
                        execution = "computed"
                    else:
                        execution = "cache_reused"
                    record.update(status="published", publication_transaction=receipt["transaction"], phase="published")
                    if layout.project_delivery:
                        releases.append((layout, tool, result, record, receipt, Path(delivery) if delivery else None, batch))
                    status = "success"
                except KeyboardInterrupt:
                    status = "interrupted"
                    raise
                except Exception as error:
                    record.update(status="failed", error_type=type(error).__name__, error=str(error))
                finally:
                    phase = phases.pop(tool)
                    if telemetry:
                        deliveries.append((phase, time.monotonic_ns(), status, execution))
                atomic_json(layout.path(f".runtime/refinement/batches/{batch['batch_id']}.json"), batch)
    finally:
        if telemetry:
            for phase in phases.values():
                deliveries.append((phase, time.monotonic_ns(), "interrupted", "unknown"))
    for release in releases:
        release_published_stages(*release)
    failed = any(row["status"] != "published" for row in batch["tools"].values())
    success = any(row["status"] == "published" for row in batch["tools"].values())
    batch.update(status="partial_failure" if failed and success else "failed" if failed else "published", exit_code=int(failed))
    if render_overview_now:
        try:
            batch["overview"] = render_overview(layout.root, batch, results)
        except Exception as error:
            batch.update(overview_error={"type": type(error).__name__, "message": str(error)}, exit_code=1)
            if not failed:
                batch["status"] = "report_failed"
    atomic_json(layout.path(f".runtime/refinement/batches/{batch['batch_id']}.json"), batch)
    batch_result["exit_code"] = batch["exit_code"]
    return batch_result


if __name__ == "__main__":
    if sys.argv[1:2] in (["--attempt-guard"], ["--attempt-owner"]):
        try:
            if sys.argv[1] == "--attempt-owner":
                sys.exit(_attempt_owner(sys.argv[2:]))
            _attempt_guard(sys.argv[2:])
        except Exception as exc:
            Path("error.txt").write_text(str(exc))
            sys.exit(1)
        sys.exit(0)
    try:
        value = {"result": _worker(json.loads(Path("request.json").read_text()))}
    except Exception as exc:
        value = {"error": f"{type(exc).__name__}: {exc}"}
    Path("result.json").write_text(json.dumps(value))
