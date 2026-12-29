#!/usr/bin/env python3
"""Public post-LGZ refinement worker, using the existing runner lock/budget."""
from __future__ import annotations

import argparse
import csv
import fcntl
import tempfile
import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import time
import sys

from workspace_layout import TOOL_DIRECTORIES, WorkspaceLayout
from run_orchestration import atomic_write_json, sha256_file
from runtime_verification import verify_sealed_file
from run_resources import execution_threads, update_resources
from refinement_config import (resolve, save_request, load_request, preflight, json_file, validate_config, CONFIG)
from refinement_tools import fingerprint
from refinement_recipes import select_tools, select_reads
from refinement_batch import execute_batch, publish_batch, check_aliases, check_seal, baseline_seal
from refinement_commit import current_publication, recover_publication, targets
from refinement_delivery import validate_delivery
from job_final_catalog import publish_catalog, validate_catalog
from project_auto_patch import publish_auto_patch, validate_auto_patch
from refine_report import automatic_overview_digest
from refinement_overview import render_overview
from refinement_jobs_index import write_automatic_index
from lgz_final import publish_baseline, validate_baseline


try:
    import resource_telemetry as telemetry
except ImportError:  # an older prepared runtime has no observer
    telemetry = None


class Terminated(KeyboardInterrupt):
    def __init__(self, number):
        self.signal_number = number
        super().__init__(f"received signal {number}")


class ParentLock:
    """A verified live parent owns the real lock; this view cannot steal it."""
    for_migration = False
    def __init__(self, root, run_id):
        self.server_dir = Path(root).resolve()
        self.state_dir = WorkspaceLayout.detect(root).path(".run_all")
        self.owner = self._existing_owner()
        if (self.owner.get("run_id") != run_id or self.owner.get("pid") != os.getppid()
                or self.owner.get("hostname") != socket.gethostname()
                or self.owner.get("workspace") != str(self.server_dir)):
            raise ValueError("refinement worker requires its live runner parent's workspace lock")
        self.refinement_fd = None
        if "GPM_REFINEMENT_FD" in os.environ:
            self.refinement_fd = int(os.environ.pop("GPM_REFINEMENT_FD"))
            os.set_inheritable(self.refinement_fd, False)

    def _existing_owner(self):
        return json_file(self.state_dir / "lock/owner.json")
    @property
    def acquired(self):
        return os.getppid() == self.owner.get("pid")


def _fast_lgz_ready(layout: WorkspaceLayout) -> None:
    """< 5 ms LGZ readiness check: final_path (and optional summary) JSON parse and non-empty FASTA."""
    summary_path = layout.path("metadata/grt_contract_summary.json")
    final_path = layout.path("metadata/grt_final_path.json")
    if summary_path.exists():
        if not summary_path.is_file() or summary_path.stat().st_size <= 0:
            raise ValueError(f"LGZ contract summary is empty or invalid: {summary_path}")
        if not isinstance(json_file(summary_path), dict):
            raise ValueError("LGZ contract summary is malformed")
    if not final_path.is_file() or final_path.stat().st_size <= 0:
        raise ValueError(f"LGZ final path missing or empty: {final_path}")
    final = json_file(final_path)
    if not isinstance(final, dict):
        raise ValueError("LGZ final path is malformed")
    q4_rel = final.get("q4_relpath")
    if not isinstance(q4_rel, str) or not q4_rel:
        raise ValueError("LGZ final path is missing q4_relpath")
    q4_path = layout.path(q4_rel)
    if not q4_path.is_file() or q4_path.stat().st_size <= 0:
        raise ValueError(f"LGZ baseline FASTA missing or empty: {q4_path}")
    with q4_path.open("rb") as handle:
        if handle.read(1) != b">":
            raise ValueError(f"LGZ baseline FASTA does not start with '>': {q4_path}")


def overview_members(layout, batch):
    files = ["06_report/report.html"]
    if not layout.project_delivery or batch["tools"]:
        files.extend(f"06_report/03_comparison/{batch['batch_id']}/{name}" for name in
                     ("comparison.json", "original_gaps.json", "gap_comparison.tsv"))
    return files


def final_result_lines(tool, paths, provenance, *, fasta=None, project_delivery=False, fallback_count=0):
    """Do not label a successful zero-admission run as an applied refinement."""
    accepted = provenance["accepted_edit_count"]
    counts = provenance["counts"]
    outcome = (f"[REFINEMENT OUTCOME] {tool}: status={provenance['status']} "
               f"accepted_edits={accepted} closed={counts['closed']} partial={counts['partial']} "
               f"unfilled={counts['unfilled']} rejected={counts['rejected']}")
    label = "REFINED FINAL" if accepted else "UNCHANGED AFTER REFINEMENT; ZERO ACCEPTED EDITS"
    if fallback_count:
        label = f"FINAL WITH {fallback_count} ACCEPTED FALLBACK(S)"
    return [outcome, f"[{label}] {tool}: {fasta if fasta is not None else paths['final'] / 'assembly.fa'}",
            f"[FINAL PATH] {tool}: {paths['final'] / 'final_path.json'}",
            *([] if project_delivery else [f"[APP DELIVERY] {tool}: {paths['delivery']}"])]


def run(root, lock, request, *, max_parallel_tools=None):
    from lgz_contract import validate_contract
    from lgz_core.contract.validation_pass import can_reuse_validation, refinement_channel
    root = Path(root).resolve()
    layout = WorkspaceLayout.detect(root)
    if layout.version != 2:
        raise ValueError("post-LGZ refinement requires explicit legacy workspace migration")
    if layout.project_delivery and layout.path('.runtime/telomere/publishing.json').exists():
        from telomere_commit import recover
        recover(layout,lock)
    # Fast O(1) LGZ readiness check by default; deep validate_contract only on CGAT_STRICT_VERIFY=1.
    started = time.monotonic()
    strict = os.environ.get("CGAT_STRICT_VERIFY") == "1"
    reused = False
    if strict:
        channel = refinement_channel() if isinstance(lock, ParentLock) and lock.acquired else None
        reused = bool(channel and can_reuse_validation(channel, root, request["run_id"]))
        if not reused:
            validate_contract(root)
    else:
        _fast_lgz_ready(layout)
    validated = time.monotonic()
    label = "same-run reuse" if reused else ("strict validation" if strict else "fast readiness check")
    print(f"[REFINE CHECK] LGZ evidence: {label} in {validated - started:.2f}s", flush=True)
    publish_baseline(root, lock)
    print(f"[REFINE CHECK] LGZ baseline ready in {time.monotonic() - validated:.2f}s", flush=True)
    if isinstance(lock, ParentLock) and lock.refinement_fd is not None:
        with os.fdopen(lock.refinement_fd, "wb", buffering=0) as ready:
            try:
                ready.write(b"L")
            except BrokenPipeError:
                pass  # A failed Tel worker must not cancel independent gap tools.
    for tool in (TOOL_DIRECTORIES if layout.result_prefix else request["selected"]):
        pointer = layout.path(f".runtime/refinement/publication/{tool}.json")
        if pointer.exists() and json_file(pointer).get("status") in ("publishing", "rolling_back"):
            recover_publication(root, lock, tool, validate_delivery)
    if layout.result_prefix and request["selected"]:
        # The LGZ genome is available even while optional native tools are running.
        publish_catalog(root, lock, request["run_id"], {t: {"status": "pending"} for t in request["selected"]})
    options = {}
    with layout.path("metadata/prepare_options.tsv").open(newline="", encoding="utf-8") as stream:
        options = {row["key"]: row["value"] for row in csv.DictReader(stream, delimiter="\t")}
    budget = execution_threads(int(options.get("threads", "1")), root=root)
    cpu = len(os.sched_getaffinity(0)) if hasattr(os, "sched_getaffinity") else os.cpu_count() or 1
    budget = min(budget, cpu)
    task_threads = os.environ.get("GPM_TASK_THREADS")
    if isinstance(lock, ParentLock) and task_threads and task_threads.isdecimal() and int(task_threads) >= 1:
        budget = min(budget, int(task_threads))
    try:
        from lgz_core.final_fallback import seals
        has_fallback = bool(seals(layout))
        batch_result = execute_batch(root, request["groups"], budget, tools=request["tools"],
                                     max_parallel_tools=max_parallel_tools, defer_outcomes=True, render_overview_now=False)
        batch_result = publish_batch(root, lock, batch_result, render_overview_now=not has_fallback)
    except (Exception, KeyboardInterrupt) as error:
        if layout.result_prefix:
            status = "interrupted" if isinstance(error, KeyboardInterrupt) else "failed"
            try:
                publish_catalog(root, lock, request["run_id"], {t: {"status": status} for t in request["selected"]})
            except (OSError, ValueError, KeyError) as catalog_error:
                print(f"[GENOME RESULTS] cannot record {status} attempt: {catalog_error}", file=sys.stderr)
        raise
    batch = batch_result["batch"]
    if not batch.get("baseline_inputs"):
        batch["baseline_inputs"] = baseline_seal(root)
    from lgz_core.highcopy_fallback import publish_fallbacks
    if has_fallback:
        inputs = {}
        for tool, row in batch["tools"].items():
            if row["status"] != "published":
                continue
            proof = current_publication(root, tool, verify=False)
            provenance = batch_result["staged_results"][tool]["provenance"]
            if (not proof or proof["transaction"] != row["publication_transaction"]
                    or proof["areas"]["final"]["new"]["files"]["assembly.fa"] != provenance["artifacts"]["assembly.fa"]):
                raise ValueError("fallback input differs from published refinement")
            inputs[tool] = (targets(layout, tool)["final"] / "assembly.fa",
                            dict(provenance, fasta_stat=proof.get("fasta_stat")))
        publish_fallbacks(layout, batch, inputs)
    catalog_sha = None
    if layout.result_prefix:
        catalog_sha = publish_catalog(root, lock, request["run_id"], batch["tools"],
                                      fallbacks=batch.get("public_fallbacks", {}))
    if not batch.get("overview"):
        batch["overview"] = render_overview(root, batch, batch_result["staged_results"])
        atomic_write_json(layout.path(f".runtime/refinement/batches/{batch['batch_id']}.json"), batch)
    overview_paths = overview_members(layout,batch)
    receipt = {"schema": "cgat.refinement-invocation", "schema_version": 1, "run_id": request["run_id"],
               "request_sha256": fingerprint(request), "batch_id": batch["batch_id"], "exit_code": batch_result["exit_code"],
               "batch_sha256": sha256_file(layout.path(f".runtime/refinement/batches/{batch['batch_id']}.json")),
               "overview_files": {name: (automatic_overview_digest if name == "06_report/report.html" else sha256_file)(layout.path(name))
                                  for name in overview_paths}}
    if layout.result_prefix:
        receipt["final_catalog_sha256"] = catalog_sha
        receipt["auto_patch_sha256"] = publish_auto_patch(root, lock, gap_batch=batch)
    completion_path = layout.path(f".runtime/refinement/completions/{request['run_id']}.json")
    atomic_write_json(completion_path, receipt)
    try:
        index = write_automatic_index(layout, completion_path)
    except (OSError, ValueError, KeyError, TypeError) as error:
        print(f"[REFINEMENT JOB INDEX] unavailable: {error}", file=sys.stderr, flush=True)
    else:
        if index is not None:
            print(f"[REFINEMENT JOB INDEX] {index}", flush=True)
    print(f"[REFINEMENT] status={batch['status']} exit_code={batch_result['exit_code']} threads={budget}", flush=True)
    for tool, row in batch["tools"].items():
        if row["status"] == "published":
            paths = targets(layout, tool)
            provenance = batch_result["staged_results"][tool]["provenance"]
            fasta = layout.path(f"05_final/{layout.result_prefix}.{tool}.fa") if layout.result_prefix else None
            projection = batch.get("public_fallbacks", {}).get(tool, {}) if fasta else {}
            for line in final_result_lines(tool, paths, provenance, fasta=fasta, project_delivery=layout.project_delivery,
                                           fallback_count=len(projection.get("edits", []))):
                print(line, flush=True)
    baseline = layout.path(f"05_final/{layout.result_prefix}.lgz.fa" if layout.result_prefix else "05_final/00_lgz/assembly.fa")
    print(f"[LGZ RESULT] {baseline}", flush=True)
    if layout.result_prefix:
        print(f"[GENOME RESULTS] {layout.path('05_final/results.tsv')}", flush=True)
    print(f"[REPORT] {layout.path('06_report/report.html')}", flush=True)
    return batch_result["exit_code"]


def _published_fasta(layout: WorkspaceLayout, tool: str) -> Path:
    if layout.result_prefix:
        return layout.path(f"05_final/{layout.result_prefix}.{tool}.fa")
    return layout.path(f"05_final/{TOOL_DIRECTORIES[tool]}/assembly.fa")


def _fasta_nonempty(path: Path) -> bool:
    if not path.is_file() or path.stat().st_size <= 0:
        return False
    with path.open("rb") as handle:
        return handle.read(1) == b">"


def validate_completion(root, run_id):
    try:
        layout = WorkspaceLayout.detect(root)
        request = load_request(root, run_id)
        receipt = json_file(layout.path(f".runtime/refinement/completions/{run_id}.json"))
        if (receipt.get("schema") != "cgat.refinement-invocation" or receipt.get("schema_version") != 1
                or receipt.get("run_id") != run_id or receipt.get("exit_code") != 0
                or receipt.get("request_sha256") != fingerprint(request)):
            return False, "refinement completion does not bind this successful invocation"
        batch_file = layout.path(f".runtime/refinement/batches/{receipt['batch_id']}.json")
        batch = json_file(batch_file)
        if (batch.get("schema") != "cgat.refinement-batch" or batch.get("schema_version") != 1
                or batch.get("batch_id") != receipt["batch_id"] or batch["exit_code"] != 0
                or set(batch["tools"]) != set(request["selected"])):
            return False, "refinement batch is incomplete"
        if batch.get("public_fallbacks") and receipt.get("batch_sha256") != sha256_file(batch_file):
            return False, "refinement fallback batch changed"
        for family in ("highcopy_fallback", "telomere_fallback"):
            if batch.get(family) and batch.get("public_fallbacks"):
                ledger = layout.path(f"05_final/{family}/{batch['batch_id']}/resolution.json")
                if json_file(ledger) != batch[family]:
                    return False, "refinement fallback resolution changed"
        overview_paths = set(overview_members(layout, batch))
        if (set(receipt.get("overview_files", {})) != overview_paths
                or any(layout.path(name).is_symlink() or
                       (automatic_overview_digest if name == "06_report/report.html" else sha256_file)(layout.path(name)) != digest
                       for name, digest in receipt["overview_files"].items())):
            return False, "refinement overview/comparison report changed or is incomplete"
        if layout.result_prefix:
            validate_catalog(layout, receipt.get("final_catalog_sha256"))
            validate_auto_patch(layout, receipt["auto_patch_sha256"])
        if not validate_baseline(root):
            return False, "explicit LGZ baseline publication changed or is incomplete"
        check_aliases(batch.get("read_aliases", {}))
        check_seal(batch.get("baseline_inputs", {}))
        check_seal(batch.get("reads_inputs", {}))
        if batch["status"] == "no_remaining_gaps":
            baseline_fasta = layout.path(
                f"05_final/{layout.result_prefix}.lgz.fa"
                if layout.result_prefix
                else "05_final/00_lgz/assembly.fa"
            )
            if not _fasta_nonempty(baseline_fasta):
                return False, "LGZ baseline output is missing or empty for no-gap completion"
        for tool, row in batch["tools"].items():
            if batch["status"] == "no_remaining_gaps" and row["status"] == "no_remaining_gaps" and batch.get("gap_count") == 0:
                continue
            if row["status"] != "published":
                return False, "refinement final/report/App delivery is not committed for this invocation"
            pub = current_publication(root, tool, verify=False)
            if pub and tool in batch.get("public_fallbacks", {}):
                strict = targets(layout, tool)["final"] / "assembly.fa"
                if not verify_sealed_file(strict, pub["areas"]["final"]["new"]["files"]["assembly.fa"],
                                          stamp=pub.get("fasta_stat"), allow_symlink=False):
                    return False, "strict refinement input differs from the fallback publication"
            if (not pub or pub.get("run_id") != row.get("run_id")
                    or pub.get("transaction") != row.get("publication_transaction")
                    or not _fasta_nonempty(_published_fasta(layout, tool))):
                return False, "refinement final/report/App delivery is not committed for this invocation"
            live_manifest = layout.path(f"06_report/02_refinement/{TOOL_DIRECTORIES[tool]}/manifest.json")
            expected_manifest = (
                ((pub.get("areas") or {}).get("report") or {})
                .get("new", {})
                .get("files", {})
                .get("manifest.json")
            )
            if (not live_manifest.is_file() or live_manifest.stat().st_size <= 0
                    or (expected_manifest is not None and sha256_file(live_manifest) != expected_manifest)):
                return False, "refinement published report manifest is missing or changed"
        return True, "refinement batch and all requested publications are complete"
    except (OSError, ValueError, KeyError, TypeError) as error:
        return False, str(error)


def run_child_group(command, *, environment, cwd=None, output=None, rusage_out=None):
    """Keep the workspace lock until the worker and its native group stop.

    Direct invocations use the same verified parent/worker boundary as run_all.
    SIGTERM reaches native grandchildren too; a stubborn tool is killed before
    the caller may release the workspace lock.
    """
    with tempfile.TemporaryDirectory(prefix="cgat-drain-") as directory:
        token = Path(directory, "guards")
        token.touch(mode=0o600)
        with token.open("rb") as barrier:
            try:
                return _run_group(command, {**environment, "CGAT_REFINE_DRAIN_DIR": directory}, cwd, output, rusage_out)
            finally:
                Path(directory, "stop").touch()
                fcntl.flock(barrier, fcntl.LOCK_EX)


def _run_group(command, environment, cwd, output, rusage_out):
    child = None
    received = None
    deadline = None
    previous = {}

    def forward(number, _frame):
        nonlocal received, deadline
        if received is None:
            received = number
            Path(environment["CGAT_REFINE_DRAIN_DIR"], "stop").touch()
            deadline = time.monotonic() + 5
        if child is not None:
            try:
                os.killpg(child.pid, number)
            except ProcessLookupError:
                pass

    try:
        for number in (signal.SIGINT, signal.SIGTERM):
            previous[number] = signal.signal(number, forward)
        child = subprocess.Popen(command, env=environment, cwd=cwd, stdout=output,
                                 stderr=subprocess.STDOUT if output is not None else None,
                                 start_new_session=True)
        if received is not None:
            forward(received, None)
        while True:
            if hasattr(os, "wait4"):
                try:
                    pid, status_bits, rusage = os.wait4(child.pid, os.WNOHANG)
                except InterruptedError:
                    continue
                except ChildProcessError:
                    code = child.wait()
                    return 128 + received if received is not None else (128 - code if code < 0 else code)
                if pid:
                    code = -os.WTERMSIG(status_bits) if os.WIFSIGNALED(status_bits) else os.WEXITSTATUS(status_bits)
                    child.returncode = code
                    rss = getattr(rusage, "ru_maxrss", 0) or 0
                    if rusage_out is not None and rss > 0:
                        is_darwin = hasattr(os, "uname") and os.uname().sysname == "Darwin"
                        rusage_out["peak_rss_mb"] = round(rss / (1024.0 * 1024.0) if is_darwin else rss / 1024.0, 2)
                    return 128 + received if received is not None else (128 - code if code < 0 else code)
                if deadline is not None and time.monotonic() >= deadline:
                    try:
                        os.killpg(child.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                time.sleep(0.05)
            else:
                try:
                    code = child.wait(timeout=0.1)
                    return 128 + received if received is not None else (128 - code if code < 0 else code)
                except subprocess.TimeoutExpired:
                    if deadline is not None and time.monotonic() >= deadline:
                        try:
                            os.killpg(child.pid, signal.SIGKILL)
                        except ProcessLookupError:
                            pass
    finally:
        if child is not None:
            if child.poll() is None:
                forward(signal.SIGTERM, None)
                try:
                    child.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    os.killpg(child.pid, signal.SIGKILL)
                    child.wait()
            if received is not None:
                # The worker can exit while an uncooperative native grandchild
                # remains in the group. Do not unlock while it can still write.
                try:
                    os.killpg(child.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
        for number, handler in previous.items():
            signal.signal(number, handler)


def compact_after_delivery(root, run_id, lock):
    layout = WorkspaceLayout.detect(root)
    completion = layout.path(f'.runtime/refinement/completions/{run_id}.json')
    if not completion.is_file() or os.environ.get('CGAT_KEEP_NATIVE_INTERMEDIATES') == '1':
        return
    receipt = json_file(completion)
    if receipt.get('exit_code') != 0:
        return
    ok, reason = validate_completion(root, run_id)
    if not ok:
        raise ValueError('Cannot compact unverified refinement publication: ' + reason)
    batch = json_file(layout.path(f".runtime/refinement/batches/{receipt['batch_id']}.json"))
    tools = [tool for tool, row in batch['tools'].items() if row['status'] == 'published']
    if tools:
        from compact_refinement import compact
        result = compact(root, tools, held_lock=lock, after_delivery=True)
        print(f"[REFINEMENT SCRATCH] {result['state']} ({result.get('unlink_count', 0)} files)", flush=True)


def arguments():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--server-dir", required=True, type=Path)
    parser.add_argument("--hifi", nargs="+", action="extend", default=None)
    parser.add_argument("--ont", nargs="+", action="extend", default=None)
    parser.add_argument("--gap-tools", "-gt", "--gapfill-tools", dest="gapfill_tools", help="gap tools: CSV, all or none (default degap with reads)")
    parser.add_argument("--threads", type=int)
    parser.add_argument("--scratch-dir", type=Path, help="Shared reads cache location (or CGAT_REFINEMENT_SCRATCH); native evidence remains in the workspace")
    parser.add_argument("--keep-native-intermediates", action="store_true", help="Keep full DEGAP stages and skip post-delivery compaction")
    parser.add_argument("--defer-native-check", action="store_true", help=argparse.SUPPRESS)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check-environment", action="store_true")
    mode.add_argument("--configure-prepare", action="store_true")
    mode.add_argument("--runner-owned", action="store_true", help=argparse.SUPPRESS)
    return parser.parse_args()


def main():
    args = arguments()
    if args.scratch_dir:
        os.environ['CGAT_REFINEMENT_SCRATCH'] = str(args.scratch_dir.resolve())
    if args.keep_native_intermediates:
        os.environ['CGAT_KEEP_NATIVE_INTERMEDIATES'] = '1'
    root = args.server_dir.resolve()
    supplied = {"--" + kind: [[path] for path in getattr(args, kind)]
                for kind in ("hifi", "ont") if getattr(args, kind) is not None}
    if args.gapfill_tools is not None:
        supplied["--gapfill-tools"] = [[args.gapfill_tools]]
    try:
        if args.check_environment:
            groups = {kind: [row[0] for row in supplied.get("--" + kind, [])] for kind in ("hifi", "ont")}
            tools = select_tools(args.gapfill_tools, has_reads=any(groups.values()))
            if any(groups.values()):
                select_reads("degap", groups)
            preflight({"groups": groups, "selected": tools}, runtime=not args.defer_native_check)
            return 0
        if args.configure_prepare:
            stable, _ = resolve(root, supplied)
            # prepare.sh stores a configuration, not an invocation; explicit
            # none here remains disabled until the next explicit tool choice.
            if args.gapfill_tools == "none":
                stable["tools"] = "none"
            validate_config(stable)
            atomic_write_json(WorkspaceLayout.detect(root).path(CONFIG), stable)
            return 0
        from run_all_runner import WorkspaceLock, new_run_id
        run_id = os.environ.get("GPM_REPORT_RUN_ID") if args.runner_owned else new_run_id()
        if args.runner_owned and (not run_id or supplied or args.threads is not None):
            raise ValueError("runner-owned refinement uses only its recorded invocation settings")
        lock = ParentLock(root, run_id) if args.runner_owned else WorkspaceLock(root, run_id)
        if not args.runner_owned:
            lock.acquire()
        session = telemetry.open_session(root, run_id, "gap_standalone", attached=args.runner_owned, threads=args.threads) if telemetry else None
        code = None
        previous = {}
        try:
            if not args.runner_owned:
                _, candidate = resolve(root, supplied)
                if candidate is None:
                    raise ValueError("legacy workspaces require explicit numbered-layout migration")
                preflight(candidate, runtime=False)
            if args.threads is not None:
                if args.threads < 1:
                    raise ValueError("--threads must be positive")
                update_resources(root, {"--threads": [[str(args.threads)]]}, run_id)
            request = load_request(root, run_id) if args.runner_owned else save_request(root, supplied, run_id)
            if request is None:
                raise ValueError("legacy workspaces require explicit numbered-layout migration")
            if not args.runner_owned:
                code = run_child_group(
                    [sys.executable, "-B", str(Path(__file__).resolve()), "--server-dir", str(root), "--runner-owned"],
                    environment={**os.environ, **(telemetry.channel() if telemetry else {}), "GPM_REPORT_RUN_ID": run_id},
                )
                if WorkspaceLayout.detect(root).project_delivery:
                    # Aggregate nonzero may still have published some tools. Do not update the
                    # pair for an interrupted attempt without its completion receipt.
                    completion = WorkspaceLayout.detect(root).path(f".runtime/refinement/completions/{run_id}.json")
                    if completion.is_file():
                        from project_delivery_publish import publish_current
                        phase = telemetry.begin("delivery") if telemetry else None
                        try:
                            artifacts = publish_current(root,lock)
                            if telemetry:
                                telemetry.publication(artifacts)
                        finally:
                            if telemetry:
                                telemetry.end(phase, "failed" if sys.exc_info()[0] else "success")
                        for file in artifacts:
                            print(f"[PROJECT APP DELIVERY] {file['path']}", flush=True)
                        from refinement_jobs_index import refresh_after_delivery
                        refresh_after_delivery(root, run_id, lock)
                if code == 0:
                    compact_after_delivery(root, run_id, lock)
                return code
            for number in (signal.SIGINT, signal.SIGTERM):
                previous[number] = signal.signal(number, lambda n, _frame: (_ for _ in ()).throw(Terminated(n)))
            code = run(root, lock, request)
            return code
        finally:
            for number, handler in previous.items():
                signal.signal(number, handler)
            try:
                if telemetry:
                    telemetry.close_session(session, code)
            finally:
                if not args.runner_owned:
                    lock.release()
    except KeyboardInterrupt as error:
        return 128 + getattr(error, "signal_number", signal.SIGINT)
    except (OSError, ValueError, KeyError, TypeError) as error:
        print("ERROR: " + str(error), file=sys.stderr, flush=True)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
