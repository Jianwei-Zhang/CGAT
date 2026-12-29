#!/usr/bin/env python3

"""Execute the generated Server plan with live logging and workspace locking."""

from __future__ import annotations

try:
    from workspace_layout import workspace_join
except ModuleNotFoundError:
    from .workspace_layout import workspace_join


from delivery_archive import delivery_path, delivery_staging_path

import argparse
import csv
import errno
import json
import os

try:
    from runtime_verification import strict_verify
except ModuleNotFoundError:
    from .runtime_verification import strict_verify
import selectors
import shutil
import signal
import socket
import subprocess
import threading
import sys
import tempfile
import time
import uuid
from contextlib import ExitStack, suppress
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path

from run_progress import ProgressDisplay, plain
from workspace_layout import WorkspaceLayout, workspace_path
from run_resources import execution_threads, read_resources, resource_environment
from minimap2_diagnostics import (CIGAR_ASSERTION_CODE, CIGAR_ASSERTION_HINT,
                                  changed_log_hint, cigar_assertion_hint, log_identity, runtime_snapshot)
from run_outer_checkpoints import OuterCheckpointManager, PreparedOuterCheckpoint
from lgz_core.contract.validation_pass import CHANNEL_ENV, DEFER_ENV, READY
from run_orchestration import refinement_plan, breakpoint_index, LGZ_PREPARE_IDS, LGZ_PREPARE_UNIT_ID, OrchestrationContractError, atomic_write_json
from server_report import ReportSession, finalize_delivery_archives_from_staging
from alignment_tasks import (AdaptiveDispatcher, AlignmentPlan, AlignmentTask, dispatch_environment,
                             load_task_plan, run_tasks)


PLAN_FIELDS = ["unit_id", "command_relpath", "detail_log_relpath"]
LEGACY_STATUS_FIELDS = [
    "unit_id",
    "phase_index",
    "phase_total",
    "state",
    "attempt",
    "started_at",
    "ended_at",
    "elapsed_seconds",
    "exit_code",
    "detail_log_relpath",
]
STATUS_FIELDS = [*LEGACY_STATUS_FIELDS, "peak_rss_mb"]
LGZ_CACHE_MARKERS = {
    **dict.fromkeys(LGZ_PREPARE_IDS, ("LGZ prepare inputs are current:",)),
    "grt_step1": ("LGZ step1 cache hit:",),
    "grt_step2": ("LGZ step2 cache hit:",),
    "grt_step12": ("LGZ step1 cache hit:", "LGZ step2 cache hit:"),
    "grt_step3": ("LGZ step3 cache hit:",),
}

STAGE_CACHE_MARKERS = {**LGZ_CACHE_MARKERS, "degap_gapfill": ("DEGAP gapfill cache hit:",)}

REF_MAX_CONCURRENT_ENV = "GPM_REF_MAX_CONCURRENT"
REF_MAX_CONCURRENT_CAP = 4
REF_THREADS_PER_WORKER = 8
REF_MIN_RSS_BYTES = 2 * (1 << 30)
REF_RSS_MULTIPLIER = 10
REF_HEADROOM_FRACTION = 0.80


def _degap_presets_current(layout):
    """Do not predict a cache hit if the worker's sync_workspace could change its presets."""
    import refinement_presets as presets

    binding = presets.regular_bytes(layout.path(".prepare_lib/server-tools.path"))
    if binding is None:
        return True
    installed = Path(os.fsdecode(binding).rstrip("\n"))
    if not installed.is_absolute():
        return False
    if not (installed / "run.sh").is_file():
        return True
    source = presets.regular_bytes(installed / "tools" / presets.FILENAME)
    if source is None or presets._is_legacy_default_template(source):
        source = presets.TEMPLATE.read_bytes()
    return presets.regular_bytes(presets.workspace_file(layout)) == source


def _idle_refinement_family(layout, gap_request=None, tel_request=None):
    """Read-only scheduling hint. Never bypass either worker's validation/publication."""
    from refinement_batch import baseline_has_gap, find_completed, freeze_reads

    try:
        final = json.loads(layout.path("metadata/grt_final_path.json").read_text())
        if not baseline_has_gap(layout, final):
            return "gap"
    except (Exception, SystemExit):
        return None
    try:
        selected = gap_request["selected"] if gap_request else []
        if selected and ("degap" not in selected or _degap_presets_current(layout)):
            groups, _, _, _ = freeze_reads(gap_request["groups"], selected)
            if all(find_completed(layout.root, tool, groups) is not None for tool in selected):
                return "gap"
    except (Exception, SystemExit):
        # A cache lookup error is not a hit. The other family can still be idle.
        pass
    try:
        from telomere_batch import can_skip_native
        if (tel_request and {"degap", "telseeker"}.intersection(tel_request["selected"])
                and not _degap_presets_current(layout)):
            tel_request = {**tel_request, "selected": []}  # Census skips remain valid, tool reuse is uncertain.
        if can_skip_native(layout, layout.path(final["q4_relpath"]), tel_request):
            return "telomere"
    except (Exception, SystemExit):
        # Includes LGZ readers that use SystemExit for missing/invalid evidence.
        pass
    return None


def _reference_fasta_size_bytes(server_dir: Path) -> int | None:
    ref_tsv = workspace_join(server_dir, "metadata/reference.tsv")
    if not ref_tsv.is_file():
        return None
    try:
        with ref_tsv.open(newline="", encoding="utf-8") as handle:
            row = next(csv.DictReader(handle, delimiter="\t"), None)
        if not row or not row.get("fasta_relpath"):
            return None
        ref_path = workspace_join(server_dir, row["fasta_relpath"])
        if not ref_path.is_file():
            return None
        size = ref_path.stat().st_size
        return size if size > 0 else None
    except (OSError, UnicodeError, csv.Error, ValueError):
        return None


def _discover_memory_headroom_bytes() -> int | None:
    """Return conservative scheduler-agnostic available memory headroom bytes, or None if unknown."""
    try:
        from dynamic_resources import discover_sample
    except ImportError:
        try:
            from .dynamic_resources import discover_sample
        except ImportError:
            return None
    try:
        sample = discover_sample()
    except (OSError, ValueError, RuntimeError):
        return None
    if sample is None:
        return None
    candidates = [
        value for value in (
            getattr(sample, "own", None),
            getattr(sample, "bound", None),
            getattr(sample, "host", None),
            getattr(sample, "limit", None),
        )
        if type(value) is int and value >= 0
    ]
    if not candidates:
        return None
    room = min(candidates)
    return room if room > 0 else 0


def ref_concurrency_limit(
    pending_count: int,
    thread_budget: int,
    ref_size_bytes: int | None,
    headroom_bytes: int | None,
    *,
    env: dict[str, str] | None = None,
) -> int:
    """Compute conservative memory-safe concurrency K for consecutive `ref:*` units."""
    if pending_count <= 1 or thread_budget < 2:
        return 1
    source_env = os.environ if env is None else env
    override_raw = source_env.get(REF_MAX_CONCURRENT_ENV, "").strip()
    if override_raw:
        if (not override_raw.isascii() or not override_raw.isdecimal()
                or int(override_raw) < 1):
            raise RunnerError(f"invalid {REF_MAX_CONCURRENT_ENV}: {override_raw!r}")
        return max(1, min(pending_count, thread_budget, int(override_raw)))
    if ref_size_bytes is None or ref_size_bytes < 1:
        return 1
    if headroom_bytes is None or headroom_bytes < 1:
        return 1
    est_per_proc = max(REF_MIN_RSS_BYTES, int(ref_size_bytes * REF_RSS_MULTIPLIER))
    usable_bytes = int(headroom_bytes * REF_HEADROOM_FRACTION)
    mem_cap = usable_bytes // est_per_proc
    if mem_cap < 2:
        return 1
    cpu_cap = max(1, thread_budget // REF_THREADS_PER_WORKER)
    return max(1, min(pending_count, REF_MAX_CONCURRENT_CAP, mem_cap, cpu_cap))

class RunnerError(RuntimeError):
    """Raised for an invalid plan, lock, or execution state."""


@dataclass(frozen=True)
class PlanUnit:
    unit_id: str
    command_relpath: str
    detail_log_relpath: str


def timestamp() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _available_threads(threads: int) -> int:
    available = len(os.sched_getaffinity(0)) if hasattr(os, "sched_getaffinity") else (os.cpu_count() or 1)
    return max(1, min(threads, available))


def _checkpoint_timing(started: float, inputs_checked: float) -> str:
    # Cached stages still have zero command time; report validation separately.
    return (f"checkpoint_prepare={inputs_checked - started:.3f}s "
            f"checkpoint_validate={time.monotonic() - inputs_checked:.3f}s")


def process_start_identity(pid: int) -> str:
    try:
        fields = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8").split()
        return fields[21] if len(fields) > 21 else ""
    except (OSError, UnicodeError):
        return ""


def process_is_alive(pid: int, expected_start: str) -> bool:
    if pid < 1:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    if expected_start:
        actual_start = process_start_identity(pid)
        return bool(actual_start and actual_start == expected_start)
    return True


def validate_relative_path(value: str, label: str) -> str:
    path = Path(value)
    if not value or path.is_absolute() or ".." in path.parts or "\\" in value:
        raise RunnerError(f"invalid {label}: {value!r}")
    return path.as_posix()


def load_plan(server_dir: Path, from_stage=None) -> list[PlanUnit]:
    layout = WorkspaceLayout.detect(server_dir)
    plan_path = layout.path(".run_all/plan.tsv")
    if not plan_path.is_file():
        raise RunnerError(f"execution plan is missing: {plan_path}")
    try:
        with plan_path.open(newline="", encoding="utf-8") as handle:
            reader = csv.DictReader(handle, delimiter="\t")
            if list(reader.fieldnames or []) != PLAN_FIELDS:
                raise RunnerError(
                    f"invalid execution plan header: expected {PLAN_FIELDS}, got {reader.fieldnames}"
                )
            rows = list(reader)
    except (OSError, UnicodeError, csv.Error) as exc:
        raise RunnerError(f"cannot read execution plan {plan_path}: {exc}") from exc
    if not rows:
        raise RunnerError("execution plan contains no units")

    breakpoint_index([r.get("unit_id", "") for r in rows], from_stage)
    units: list[PlanUnit] = []
    seen: set[str] = set()
    for row in rows:
        unit_id = row.get("unit_id", "")
        if not unit_id or any(character in unit_id for character in "\t\r\n"):
            raise RunnerError(f"invalid execution unit ID: {unit_id!r}")
        # Keep the saved ID in status/checkpoints, but never run both spellings.
        identity = LGZ_PREPARE_UNIT_ID if unit_id in LGZ_PREPARE_IDS else unit_id
        if identity in seen:
            raise RunnerError(f"duplicate execution unit ID: {unit_id}")
        seen.add(identity)
        command_relpath = validate_relative_path(
            row.get("command_relpath", ""), f"command path for {unit_id}"
        )
        detail_relpath = validate_relative_path(
            row.get("detail_log_relpath", ""), f"detail log path for {unit_id}"
        )
        command_relpath = layout.relative(command_relpath)
        detail_relpath = layout.relative(detail_relpath)
        if from_stage is None and not layout.path(command_relpath).is_file():
            raise RunnerError(f"command script for {unit_id} is missing: {command_relpath}")
        units.append(PlanUnit(unit_id, command_relpath, detail_relpath))
    return units


def breakpoint_tail(root, requested):
    if requested is None:
        return None
    ids = [u.unit_id for u in load_plan(root, requested)]
    return set(ids[breakpoint_index(ids, requested):])


try:
    import resource_telemetry as telemetry
except ImportError:  # an older prepared runtime has no observer
    telemetry = None


def _wait_with_rusage(child: subprocess.Popen) -> tuple[int, float | None]:
    if child.returncode is not None:
        return child.returncode, None
    if hasattr(os, "wait4"):
        while True:
            try:
                _, status, rusage = os.wait4(child.pid, 0)
                break
            except InterruptedError:
                continue
            except ChildProcessError:
                return child.wait(), None
        code = -os.WTERMSIG(status) if os.WIFSIGNALED(status) else os.WEXITSTATUS(status)
        child.returncode = code
        if telemetry:
            telemetry.wait_usage(child, rusage)
        rss = getattr(rusage, "ru_maxrss", 0) or 0
        if rss > 0:
            mb = rss / (1024.0 * 1024.0) if sys.platform == "darwin" else rss / 1024.0
            return code, round(mb, 2)
        return code, None
    return child.wait(), None


def atomic_write_status(path: Path, rows: list[dict[str, str]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.tmp.{os.getpid()}")
    try:
        with temporary.open("w", newline="", encoding="utf-8") as handle:
            writer = csv.DictWriter(
                handle,
                fieldnames=STATUS_FIELDS,
                delimiter="\t",
                lineterminator="\n",
                extrasaction="ignore",
                restval="",
            )
            writer.writeheader()
            writer.writerows(rows)
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def load_prior_status(path: Path) -> dict[str, dict[str, str]]:
    if not path.is_file():
        return {}
    try:
        with path.open(newline="", encoding="utf-8") as handle:
            reader = csv.DictReader(handle, delimiter="\t")
            if list(reader.fieldnames or []) not in (STATUS_FIELDS, LEGACY_STATUS_FIELDS):
                return {}
            return {
                row["unit_id"]: row
                for row in reader
                if row.get("unit_id") and row.get("attempt", "").isdigit()
            }
    except (OSError, UnicodeError, csv.Error):
        return {}


def initial_status_rows(
    units: list[PlanUnit], prior: dict[str, dict[str, str]]
) -> tuple[list[dict[str, str]], list[str]]:
    rows: list[dict[str, str]] = []
    abandoned: list[str] = []
    total = len(units)
    now = timestamp()
    for index, unit in enumerate(units, start=1):
        previous = prior.get(unit.unit_id, {})
        previous_state = previous.get("state", "")
        state = "interrupted" if previous_state == "running" else "pending"
        if state == "interrupted":
            abandoned.append(unit.unit_id)
        rows.append(
            {
                "unit_id": unit.unit_id,
                "phase_index": str(index),
                "phase_total": str(total),
                "state": state,
                "attempt": previous.get("attempt", "0"),
                "started_at": previous.get("started_at", "") if state == "interrupted" else "",
                "ended_at": now if state == "interrupted" else "",
                "elapsed_seconds": previous.get("elapsed_seconds", "") if state == "interrupted" else "",
                "exit_code": previous.get("exit_code", "") if state == "interrupted" else "",
                "detail_log_relpath": unit.detail_log_relpath,
                "peak_rss_mb": previous.get("peak_rss_mb", "") if state == "interrupted" else "",
            }
        )
    return rows, abandoned


class WorkspaceLock:
    def __init__(self, server_dir: Path, run_id: str, *, for_migration: bool = False):
        self.server_dir = server_dir
        # Recovery must acquire the legacy lock even while ordinary launches
        # are blocked by an unfinished migration journal.
        self.state_dir = (server_dir / ".run_all" if for_migration
                          else workspace_path(server_dir, ".run_all"))
        self.lock_dir = self.state_dir / "lock"
        self.run_id = run_id
        self.for_migration = for_migration
        self.owner = {
            "workspace": str(server_dir),
            "hostname": socket.gethostname(),
            "pid": os.getpid(),
            "process_start": process_start_identity(os.getpid()),
            "run_id": run_id,
            "acquired_at": timestamp(),
        }
        self.acquired = False

    def _existing_owner(self) -> dict[str, object]:
        try:
            value = json.loads((self.lock_dir / "owner.json").read_text(encoding="utf-8"))
            return value if isinstance(value, dict) else {}
        except (OSError, UnicodeError, json.JSONDecodeError):
            return {}

    def _owner_is_active(self, owner: dict[str, object]) -> bool:
        # A migration cannot infer cross-node inactivity from a missing/broken
        # owner record or an unexpected workspace identity.
        if self.for_migration and (not owner or owner.get("workspace") != str(self.server_dir)
                                   or not owner.get("hostname")
                                   or type(owner.get("pid")) is not int or owner["pid"] < 1
                                   or (owner.get("process_start") and
                                       (not isinstance(owner["process_start"], str)
                                        or not owner["process_start"].isdigit()))):
            return True
        if owner.get("workspace") != str(self.server_dir):
            return False
        if owner.get("hostname") != socket.gethostname():
            return True
        try:
            pid = int(owner.get("pid", 0))
        except (TypeError, ValueError):
            return False
        return process_is_alive(pid, str(owner.get("process_start", "")))

    def acquire(self) -> None:
        self.state_dir.mkdir(parents=True, exist_ok=True)
        for _ in range(4):
            # POSIX rename may replace an empty directory. During migration an
            # ownerless lock is uncertain, not permission to steal that lock.
            if self.for_migration and (self.lock_dir.exists() or self.lock_dir.is_symlink()):
                owner = self._existing_owner()
                if self.lock_dir.is_symlink() or self._owner_is_active(owner):
                    raise RunnerError("workspace is already running or migration lock ownership is unknown")
            temporary = Path(
                tempfile.mkdtemp(prefix=".lock.", dir=self.state_dir)
            )
            try:
                atomic_write_json(temporary / "owner.json", self.owner)
                try:
                    temporary.rename(self.lock_dir)
                    self.acquired = True
                    return
                except OSError as exc:
                    if exc.errno not in {errno.EEXIST, errno.ENOTEMPTY}:
                        raise
            finally:
                if temporary.exists():
                    shutil.rmtree(temporary)

            owner = self._existing_owner()
            if self._owner_is_active(owner):
                raise RunnerError(
                    "workspace is already running: "
                    f"run_id={owner.get('run_id', 'unknown')} "
                    f"host={owner.get('hostname', 'unknown')} "
                    f"pid={owner.get('pid', 'unknown')}"
                )
            stale = self.state_dir / f".stale-lock.{uuid.uuid4().hex}"
            try:
                self.lock_dir.rename(stale)
            except FileNotFoundError:
                continue
            shutil.rmtree(stale, ignore_errors=True)
        raise RunnerError(f"could not acquire workspace lock: {self.lock_dir}")

    def release(self) -> None:
        if not self.acquired:
            return
        owner = self._existing_owner()
        if owner.get("run_id") != self.run_id:
            return
        stale = self.state_dir / f".released-lock.{uuid.uuid4().hex}"
        try:
            self.lock_dir.rename(stale)
        except FileNotFoundError:
            self.acquired = False
            return
        shutil.rmtree(stale, ignore_errors=True)
        self.acquired = False


class Runner:
    def __init__(self, server_dir: Path, units: list[PlanUnit], run_id: str, *, log_style="compact", color="auto"):
        self.server_dir = server_dir
        self.workspace_lock = None
        self.units = units
        self.run_id = run_id
        self.logs_dir = workspace_join(server_dir, "logs")
        self.log_path = self.logs_dir / "run_all.log"
        self.status_path = self.logs_dir / "status.tsv"
        self.status_rows: list[dict[str, str]] = []
        self.log_handle = None
        self.progress = ProgressDisplay(
            self.logs_dir / "progress.log",
            {unit.unit_id: f"{index:02d}/{len(units):02d}" for index, unit in enumerate(units, 1)},
            style=log_style, color=color,
        )
        self.active_child: subprocess.Popen[str] | None = None
        self.active_children: dict[int, subprocess.Popen] = {}
        self.received_signal: int | None = None
        self.outer_checkpoints = OuterCheckpointManager(server_dir)
        self.contract_channel = None
        self.child_cache_markers: set[str] = set()
        self.report: ReportSession | None = None
        self.minimap2_failure_hints: dict[str, str] = {}
        self.from_stage = None
        self.child_environment = resource_environment(server_dir)
        for key in ("GPM_REFINEMENT_FD", "GPM_REFINEMENT_MEMORY_BYTES"):
            self.child_environment.pop(key, None)
        self.child_environment["GPM_SKIP_UPSTREAM_CHECKS"] = "0" if strict_verify() else "1"
        self.refinement_exit_code = 0
        self.refinement_children = {}
        self.refinement_stop_timers = {}

    def _event(self, event: str, unit: PlanUnit | None, message: str) -> None:
        if unit is None:
            position = "-/-"
            unit_id = "run_all"
        else:
            index = next(
                index for index, candidate in enumerate(self.units, start=1) if candidate == unit
            )
            position = f"{index}/{len(self.units)}"
            unit_id = unit.unit_id
        if telemetry and unit is not None:
            telemetry.event(event, unit_id, no_tasks=message.startswith("no generated tasks"),
                            peak_mib=self._row(unit).get("peak_rss_mb") if event in ("SUCCESS", "FAILED", "INTERRUPTED") else None)
        message = plain(message)
        line = (
            f"{timestamp()} [run={self.run_id}] [{position}] "
            f"[{event}] [{unit_id}] {message}"
        )
        self.progress.raw(line)
        assert self.log_handle is not None
        self.log_handle.write(line + "\n")
        self.log_handle.flush()

        if self.report is not None:
            self.report.event(event, unit, message, self._row(unit) if unit else None)
        self.progress.event(event, unit_id, message)

    def _stream_child(self, unit: PlanUnit, child: subprocess.Popen[str]) -> None:
        assert child.stdout is not None
        with child.stdout as output:
            for raw_line in output:
                self._child_line(unit, raw_line.rstrip("\r\n"))

    def _child_line(self, unit: PlanUnit, line: str) -> None:
        line = plain(line)
        hint = cigar_assertion_hint(line)
        if hint or CIGAR_ASSERTION_CODE in line:
            self.minimap2_failure_hints[unit.unit_id] = hint or CIGAR_ASSERTION_HINT
        assert self.log_handle is not None
        if self.report is not None:
            self.report.child_output(line, unit.unit_id)
        # Old embedded workspace tools can still emit the former public name.
        cache_line = "LGZ " + line[4:] if line.startswith("GRT ") else line
        if unit.unit_id == "finalize_evidence" and line == READY:
            self.child_cache_markers.add(READY)
        for marker in STAGE_CACHE_MARKERS.get(unit.unit_id, ()):
            if cache_line.startswith(marker):
                self.child_cache_markers.add(marker)
        rendered = f"{timestamp()} [run={self.run_id}] [CHILD] [{unit.unit_id}] {line}"
        self.progress.raw(rendered)
        self.log_handle.write(rendered + "\n")
        self.log_handle.flush()
        self.progress.child(unit.unit_id, line)

    def _failure_logs(self, unit: PlanUnit, command: Path) -> dict:
        # Never attribute another parallel unit's assertion from the shared run log.
        paths = {command.parent / "stderr.log", workspace_join(self.server_dir, unit.detail_log_relpath)}
        return {path: log_identity(path) for path in paths if path.resolve() != self.log_path.resolve()}

    def _failure_hint(self, unit: PlanUnit, logs: dict) -> str:
        hint = self.minimap2_failure_hints.get(unit.unit_id, "")
        if not hint:
            hint = next((hint for path, before in logs.items()
                         if (hint := changed_log_hint(path, before))), "")
        return f"; {hint}" if hint else ""

    def _handle_signal(self, signal_number: int, _frame: object) -> None:
        if self.received_signal is None:
            self.received_signal = signal_number
        child = self.active_child
        if child is not None and child.poll() is None:
            try:
                os.killpg(child.pid, signal_number)
            except ProcessLookupError:
                pass
        for pid in list(self.refinement_children):
            self._stop_refinement(pid, signal_number)
        for child in list(self.active_children.values()):
            try:
                os.killpg(child.pid, signal_number)
            except ProcessLookupError:
                pass

    @staticmethod
    def _kill_refinement_group(pid):
        try:
            os.killpg(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass

    def _stop_refinement(self, pid, number):
        try:
            os.killpg(pid, number)
        except ProcessLookupError:
            return
        if pid not in self.refinement_stop_timers:
            timer = threading.Timer(5, self._kill_refinement_group, (pid,))
            timer.daemon = True
            self.refinement_stop_timers[pid] = timer
            timer.start()

    def _finish_refinement_group(self, pid):
        self.refinement_children.pop(pid, None)
        timer = self.refinement_stop_timers.pop(pid, None)
        if timer:
            timer.cancel()
            self._kill_refinement_group(pid)

    def _ref_concurrency(self, pending_count: int, budget: int) -> int:
        if pending_count <= 1 or budget < 2:
            return 1
        env = {**os.environ, **self.child_environment}
        if env.get(REF_MAX_CONCURRENT_ENV, "").strip():
            return ref_concurrency_limit(pending_count, budget, None, None, env=env)
        ref_size = _reference_fasta_size_bytes(self.server_dir)
        if ref_size is None:
            return 1
        headroom = _discover_memory_headroom_bytes()
        return ref_concurrency_limit(pending_count, budget, ref_size, headroom, env=env)

    def _run_alignment_group(
        self,
        units: list[PlanUnit],
        plans: dict[str, AlignmentPlan],
        threads: int,
        *,
        ref_max_concurrent: int | None = None,
    ) -> int:
        """Run independent leaf commands; publish checkpoints per original unit."""
        budget = _available_threads(threads)
        by_id = {unit.unit_id: unit for unit in units}
        prepared = {}
        remaining = {}
        started = {}
        tasks = []
        for unit in units:
            row = self._row(unit)
            check_started = time.monotonic()
            checkpoint = self.outer_checkpoints.prepare(unit.unit_id, unit.command_relpath)
            assert checkpoint is not None
            inputs_checked = time.monotonic()
            valid, reason = (self.outer_checkpoints.validate(checkpoint) if self.from_stage is None else (False, "explicit breakpoint"))
            check_times = _checkpoint_timing(check_started, inputs_checked)
            if valid:
                row.update(state="success", ended_at=timestamp(), elapsed_seconds="0.000", exit_code="0")
                atomic_write_status(self.status_path, self.status_rows)
                self._event(
                    "SKIP_VALID", unit,
                    f"elapsed=0.000s checkpoint={checkpoint.path.relative_to(self.server_dir)} {reason}; {check_times}",
                )
                continue
            if checkpoint.path.is_file():
                row["state"] = "stale"
                self._event("STALE", unit, f"{reason}; rerunning; {check_times}")
            plan = plans[unit.unit_id]
            if plan.checkpoint_without_tasks:
                if self.received_signal is not None:
                    return 128 + self.received_signal
                checked = timestamp()
                row.update(attempt=str(int(row["attempt"] or "0") + 1), started_at=checked)
                started_at = time.monotonic()
                try:
                    result = self.outer_checkpoints.commit(checkpoint, expect_no_outputs=True)
                except (OSError, OrchestrationContractError) as exc:
                    row.update(state="failed", ended_at=timestamp(), exit_code="2",
                               elapsed_seconds=f"{time.monotonic() - started_at:.3f}")
                    atomic_write_status(self.status_path, self.status_rows)
                    self._event("FAILED", unit, f"empty plan checkpoint failed: {exc}")
                    return 2
                row.update(state="success", ended_at=timestamp(), exit_code="0",
                           elapsed_seconds=f"{time.monotonic() - started_at:.3f}")
                atomic_write_status(self.status_path, self.status_rows)
                self._event("SUCCESS", unit, "no generated tasks; committed checkpoint="
                            + str(result.relative_to(self.server_dir)))
                continue
            unit_tasks = plan.tasks
            if not unit_tasks:
                # Older task manifests did not say whether the wrapper is a
                # pure no-op. Preserve their original execution path.
                unit_tasks = [AlignmentTask(unit.unit_id, workspace_join(self.server_dir, unit.command_relpath), 1)]
            prepared[unit.unit_id] = checkpoint
            remaining[unit.unit_id] = len(unit_tasks)
            tasks.extend(unit_tasks)
        if not tasks:
            return 0
        is_ref_group = units[0].unit_id.startswith("ref:")
        effective_ref_k = 1
        if is_ref_group:
            effective_ref_k = max(1, min(len(tasks), budget, ref_max_concurrent or 1))
            if effective_ref_k == 1:
                # Only this DS is admitted. Ignore the prepared query-count CPU cap,
                # not the allocation affinity, task lifecycle or checkpoint contract.
                tasks = [replace(task, max_threads=budget, max_concurrent=1) for task in tasks]
            else:
                tasks = [replace(task, max_threads=budget, max_concurrent=effective_ref_k) for task in tasks]
        dispatcher = AdaptiveDispatcher() if not is_ref_group and any(
            task.largest_fraction is not None for task in tasks
        ) else None
        allocations = {}
        peak_rss: dict[str, float] = {}
        ref_tag = f" ref_max_concurrent={effective_ref_k}" if is_ref_group and effective_ref_k > 1 else ""
        self._event("PARALLEL", None, f"alignment_tasks={len(tasks)} thread_budget={budget}{ref_tag}")

        def start(task, allocation):
            unit = by_id[task.unit_id]
            row = self._row(unit)
            if task.unit_id not in started:
                started[task.unit_id] = time.monotonic()
                row.update(state="running", attempt=str(int(row["attempt"] or "0") + 1),
                           started_at=timestamp(), ended_at="", elapsed_seconds="", exit_code="", peak_rss_mb="")
                atomic_write_status(self.status_path, self.status_rows)
                self._event("START", unit, f"attempt={row['attempt']} command={unit.command_relpath}")
            self._event("TASK_START", unit, f"threads={allocation} command={task.command.relative_to(self.server_dir)}")
            allocations[task.command] = (allocation, time.monotonic(), self._failure_logs(unit, task.command))

        def finish(task, code, cancelling):
            unit = by_id[task.unit_id]
            row = self._row(unit)
            remaining[task.unit_id] -= 1
            allocation, task_started, failure_logs = allocations.pop(task.command)
            rss_str = f"{peak_rss[task.unit_id]:.2f}" if task.unit_id in peak_rss else ""
            if code == 0 and dispatcher is not None:
                dispatcher.complete(task, allocation, time.monotonic() - task_started)
            self._event("TASK_END", unit, f"exit_code={code} command={task.command.relative_to(self.server_dir)}")
            if row["state"] in {"failed", "interrupted"}:
                return
            if code:
                state = "interrupted" if cancelling or self.received_signal else "failed"
                row.update(state=state, ended_at=timestamp(), exit_code=str(code),
                           elapsed_seconds=f"{time.monotonic() - started[task.unit_id]:.3f}", peak_rss_mb=rss_str)
                atomic_write_status(self.status_path, self.status_rows)
                self._event(state.upper(), unit, f"exit_code={code} command={task.command.relative_to(self.server_dir)} detail={unit.detail_log_relpath}"
                            + (self._failure_hint(unit, failure_logs) if state == "failed" else ""))
            elif remaining[task.unit_id] == 0:
                try:
                    checkpoint = self.outer_checkpoints.commit(prepared[task.unit_id])
                except (OSError, OrchestrationContractError) as exc:
                    row.update(state="failed", ended_at=timestamp(), exit_code="2", peak_rss_mb=rss_str)
                    atomic_write_status(self.status_path, self.status_rows)
                    self._event("FAILED", unit, f"output validation/checkpoint failed: {exc}")
                    raise
                row.update(state="success", ended_at=timestamp(), exit_code="0",
                           elapsed_seconds=f"{time.monotonic() - started[task.unit_id]:.3f}", peak_rss_mb=rss_str)
                atomic_write_status(self.status_path, self.status_rows)
                self._event("SUCCESS", unit, f"elapsed={row['elapsed_seconds']}s checkpoint={checkpoint.relative_to(self.server_dir)}")

        code = 2
        try:
            code = run_tasks(
                tasks, budget, self.active_children, lambda: self.received_signal,
                start, lambda task, line: self._child_line(by_id[task.unit_id], line), finish,
                {**self.child_environment, "GPM_REPORT_RUN_ID": self.run_id},
                dispatch=dispatcher, peak_rss_out=peak_rss,
            )
        finally:
            if code:
                for unit in units:
                    row = self._row(unit)
                    if row["state"] == "running":
                        row.update(state="interrupted", ended_at=timestamp(), exit_code=str(code),
                                   elapsed_seconds=f"{time.monotonic() - started[unit.unit_id]:.3f}")
                        atomic_write_status(self.status_path, self.status_rows)
                        self._event("INTERRUPTED", unit, "alignment group stopped before all tasks completed")
        return code

    def _row(self, unit: PlanUnit) -> dict[str, str]:
        return next(row for row in self.status_rows if row["unit_id"] == unit.unit_id)

    def _app_pair_channel(self, index: int) -> str:
        # Only consecutive full/light units in this live lock share a projection.
        if self.contract_channel is None:
            return ""
        first = index - int(self.units[index].unit_id == "package_light")
        if first < 0 or [u.unit_id for u in self.units[first:first + 2]] != ["package_full", "package_light"]:
            return ""
        return str(self.contract_channel.with_name(f"app-pair-{first}.json"))

    def _terminal_validation(self, unit_id: str, command_relpath: str) -> tuple[bool, str]:
        if unit_id == "telomere_refinement":
            from post_lgz_telomere_refinement import validate_completion
            return validate_completion(self.server_dir, self.run_id)
        if unit_id == "refinement":
            from post_lgz_refinement import validate_completion
            return validate_completion(self.server_dir, self.run_id)
        if unit_id == "degap_gapfill":
            from post_lgz_degap import validate_result
            return validate_result(self.server_dir)
        if unit_id in LGZ_CACHE_MARKERS:
            valid, reason = self.outer_checkpoints.validate_lgz_unit(unit_id)
            if valid and not strict_verify():
                self.outer_checkpoints.record_lgz_outputs(unit_id, command_relpath)
            return valid, reason
        if unit_id == "finalize_evidence":
            if self.contract_channel is not None and READY in self.child_cache_markers:
                return self.outer_checkpoints.publish_validated_evidence(self.contract_channel, self.run_id)
            return self.outer_checkpoints.validate_evidence()
        if unit_id == "package_full":
            return self.outer_checkpoints.validate_package("full")
        if unit_id == "package_light":
            return self.outer_checkpoints.validate_package("light")
        return True, "no terminal validation required"

    def _emit_summary(self, lines: list[str]) -> None:
        assert self.log_handle is not None
        for line in lines:
            self.progress.summary(line)
            self.log_handle.write(plain(line) + "\n")
        self.log_handle.flush()

    @staticmethod
    def _format_size(size_bytes: int) -> str:
        size = float(size_bytes)
        for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
            if size < 1024 or unit == "TiB":
                return f"{int(size)} {unit}" if unit == "B" else f"{size:.1f} {unit}"
            size /= 1024
        raise AssertionError("unreachable")

    def _delivery_stagings(self) -> list[tuple[Path, Path]]:
        unit_ids = {unit.unit_id for unit in self.units}
        if not {"package_full", "package_light"}.issubset(unit_ids):
            return []
        return [
            (delivery_path(self.server_dir, kind), delivery_staging_path(self.server_dir, kind))
            for kind in ("full", "light")
        ]

    def _emit_success_summary(self, artifacts: list[dict[str, object]]) -> None:
        by_name = {str(artifact["file"]): artifact for artifact in artifacts}
        full = by_name[delivery_path(self.server_dir, "full").name]
        light = by_name[delivery_path(self.server_dir, "light").name]
        has_refinement = any(unit.unit_id == "refinement" for unit in self.units)
        self._emit_summary(
            [
                "",
                ("LGZ baseline delivery completed; refinement did not fully succeed." if self.refinement_exit_code else "GPM Server workflow completed successfully."),
                "",
                ("Project App packages (LGZ + all published automatic tools):" if WorkspaceLayout.detect(self.server_dir).project_delivery
                 else "LGZ baseline App packages (not refined):" if has_refinement else "Final delivery packages:"),
                "  1. Full package (FASTA + report):",
                f"     {full['path']}",
                f"     Size: {self._format_size(int(full['size_bytes']))}",
                f"     SHA-256: {full['sha256'] or 'not computed'}",
                "     Use: complete App import and FASTA export.",
                "",
                "  2. Light package (report included, FASTA omitted):",
                f"     {light['path']}",
                f"     Size: {self._format_size(int(light['size_bytes']))}",
                f"     SHA-256: {light['sha256'] or 'not computed'}",
                "     Use: App import and browsing; FASTA export is unavailable.",
                "",
                ("Local LGZ process report:" if has_refinement else "Local report:"),
                f"  {workspace_join(self.server_dir, 'report/report.html')}",
                *(["Overall/refinement report (FASTA, Final Paths and tool outcomes):",
                   str(self.server_dir / "06_report/report.html")] if (self.server_dir / "06_report/report.html").is_file() else []),
            ]
        )

    def _emit_incomplete_summary(self) -> None:
        failed = next(
            (row["unit_id"] for row in self.status_rows if row["state"] in {"failed", "interrupted"}),
            None,
        )
        lines = ["", "GPM Server workflow did not complete successfully."]
        if failed:
            lines.append(f"Failure stage: {failed}")
        lines.extend(
            [
                f"Diagnostic report: {workspace_join(self.server_dir, 'report/report.html')}",
                f"Rerun: bash {workspace_join(self.server_dir, 'run_all.sh')}",
                "No delivery package is declared final for this run.",
            ]
        )
        self._emit_summary(lines)

    def _refinement_pair(self, index, threads):
        if ([u.unit_id for u in self.units[index:index + 2]] != ["refinement", "telomere_refinement"]
                or not threads or threads < 2):
            return None
        available = (len(os.sched_getaffinity(0)) if hasattr(os, "sched_getaffinity")
                     else (os.cpu_count() or threads))
        total_threads = min(threads, available)
        if total_threads < 2:
            return None
        from telomere_config import load_record
        from refinement_config import load_request
        try:
            layout = WorkspaceLayout.detect(self.server_dir)
            request = load_record(layout, self.run_id)
            gap, tel, _ = refinement_plan(request["baseline"])
            gap_request = load_request(self.server_dir, self.run_id)
            if (gap.dependencies != tel.dependencies or not request["selected"]
                    or not gap_request["selected"]):
                return None
        except (OSError, ValueError, KeyError, TypeError):
            # Missing or invalid requests cannot authorize fan-out. The regular
            # workers still validate their own receipts and report failures.
            return None
        room = _discover_memory_headroom_bytes()
        if room is None and "GPM_JOB_MEMORY_LIMIT_BYTES" not in os.environ:
            from lgz_display_schedule import available_room
            try:
                room, _ = available_room()
            except (OSError, ValueError):
                room = None
        peak = int(os.environ.get("CGAT_REFINE_ATTEMPT_PEAK_BYTES", "0"))
        if peak > 0 and room is not None and 2 * peak > room:
            return None
        # Use the normal sequential path, not an N-1 lane: a single reserved
        # core costs a whole eight-thread DEGAP worker at exact multiples of 8.
        # Both units still run, with no split memory cap or publication pipe.
        if _idle_refinement_family(layout, gap_request, request):
            return None
        tel_threads = max(1, total_threads // 4)
        gap_mem = (3 * room) // 4 if room else None
        tel_mem = room // 4 if room else None
        gap_threads = total_threads - tel_threads
        if peak > 0 and room and min(gap_mem, tel_mem) < peak:
            tel_mem = min(room - peak, max(peak, tel_mem))
            gap_mem = room - tel_mem
        return [(gap_threads, gap_mem), (tel_threads, tel_mem)]

    def _run_refinement_pair(self, index, grants):
        """Only this parent touches status, progress, validation and the workspace lock."""
        with ExitStack() as stack:
            selector = stack.enter_context(selectors.DefaultSelector())
            # L: gap worker has committed LGZ. P: parent has finished checking
            # gap publication. Unexpected EOF never authorizes a catalog write.
            read, write = os.pipe()
            reader = stack.enter_context(os.fdopen(read, "rb"))
            writer = stack.enter_context(os.fdopen(write, "wb", buffering=0))
            buffers = {}
            for offset, (family_threads, memory) in enumerate(grants):
                if self.received_signal is not None:
                    break
                unit = self.units[index + offset]
                started, logs = self._start_unit(unit)
                fd = read if offset else write
                extra = {
                    "GPM_REFINEMENT_FD": str(fd),
                    "GPM_RUN_THREADS": str(family_threads),
                    "OMP_NUM_THREADS": str(family_threads),
                    "OPENBLAS_NUM_THREADS": str(family_threads),
                }
                if memory is not None:
                    extra["GPM_REFINEMENT_MEMORY_BYTES"] = str(memory)
                child = self._spawn_unit(index + offset, family_threads, set(), pass_fds=(fd,), **extra)
                self.refinement_children[child.pid] = child
                stack.enter_context(child.stdout)
                selector.register(child.stdout, selectors.EVENT_READ, (unit, child, started, logs))
                buffers[child.pid] = b""
                mem_note = f" memory_hint_bytes={memory}" if memory is not None else ""
                self._event("INFO", unit, f"parallel LGZ refinement threads={family_threads}{mem_note}")
                if self.received_signal is not None:
                    self._stop_refinement(child.pid, self.received_signal)
                    break
            reader.close()
            while selector.get_map():
                for key, _ in selector.select(timeout=0.5):
                    unit, child, started, logs = key.data
                    data = os.read(key.fd, 65536)
                    lines = (buffers[child.pid] + data).split(b"\n")
                    buffers[child.pid] = lines.pop() if data else b""
                    for line in lines:
                        if line or data:
                            self._child_line(unit, line.rstrip(b"\r").decode("utf-8", "replace"))
                    if not data:
                        selector.unregister(key.fileobj)
                        result = _wait_with_rusage(child)
                        self._finish_refinement_group(child.pid)
                        self._finish_unit(unit, child, started, logs, *result)
                        if unit.unit_id == "refinement":
                            if self.received_signal is None:
                                with suppress(BrokenPipeError):  # Tel already failed or reused a publication.
                                    writer.write(b"P")
                            writer.close()

    def _start_unit(self, unit):
        row = self._row(unit)
        attempt = int(row["attempt"] or "0") + 1
        started = time.monotonic()
        row.update(state="running", attempt=str(attempt), started_at=timestamp(), ended_at="",
                   elapsed_seconds="", exit_code="")
        atomic_write_status(self.status_path, self.status_rows)
        self._event("START", unit, f"attempt={attempt} command={unit.command_relpath}")
        self.child_cache_markers.clear()
        return started, self._failure_logs(unit, workspace_join(self.server_dir, unit.command_relpath))

    def _spawn_unit(self, unit_index, child_threads, breakpoint_skipped, *, pass_fds=(), **extra):
        unit = self.units[unit_index]
        command = workspace_join(self.server_dir, unit.command_relpath)
        task = AlignmentTask(unit.unit_id, command, child_threads or 1)
        env = dispatch_environment({**self.child_environment, "GPM_REPORT_RUN_ID": self.run_id},
                                   task, child_threads or 1, exclusive=not pass_fds)
        downstream = unit.unit_id in ("refinement", "telomere_refinement", "package_full", "package_light")
        env["GPM_REPORT_UNIT_ID"] = unit.unit_id
        env["GPM_APP_PROJECTION_PAIR"] = self._app_pair_channel(unit_index)
        env[DEFER_ENV] = "1" if self.contract_channel and unit.unit_id == "finalize_evidence" else ""
        env[CHANNEL_ENV] = str(self.contract_channel) if (
            downstream and self.contract_channel and self.contract_channel.is_file()) else ""
        if telemetry and downstream:
            env.update(telemetry.channel())
        if unit.unit_id == "telomere_refinement" and "refinement" in breakpoint_skipped:
            env["GPM_BREAKPOINT_SKIPPED_REFINEMENT"] = "1"
        if child_threads is not None:
            env["GPM_TASK_THREADS"] = str(child_threads)
        return subprocess.Popen(
            ["bash", str(command)],
            cwd=self.server_dir,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            start_new_session=True,
            pass_fds=pass_fds,
            env={**env, **extra},
        )

    def _finish_unit(self, unit, child, started_monotonic, failure_logs, child_return_code,
                     peak_rss_mb, prepared=None):
        row = self._row(unit)
        if telemetry:
            telemetry.event("WAIT", unit.unit_id, child=child.pid)
        exit_code = (
            128 - child_return_code
            if child_return_code < 0
            else child_return_code
        )
        elapsed = time.monotonic() - started_monotonic
        row.update(
            {
                "ended_at": timestamp(),
                "elapsed_seconds": f"{elapsed:.3f}",
                "exit_code": str(exit_code),
                "peak_rss_mb": f"{peak_rss_mb:.2f}" if peak_rss_mb is not None else "",
            }
        )
        if self.received_signal is not None:
            row["state"] = "interrupted"
            atomic_write_status(self.status_path, self.status_rows)
            self._event(
                "INTERRUPTED",
                unit,
                f"signal={self.received_signal} exit_code={exit_code} "
                f"detail={unit.detail_log_relpath} rerun='bash {workspace_join(self.server_dir, 'run_all.sh')}'",
            )
            return 128 + self.received_signal
        if exit_code != 0:
            row["state"] = "failed"
            atomic_write_status(self.status_path, self.status_rows)
            self._event(
                "FAILED",
                unit,
                f"exit_code={exit_code} detail={unit.detail_log_relpath} "
                f"rerun='bash {workspace_join(self.server_dir, 'run_all.sh')}'"
                + self._failure_hint(unit, failure_logs),
            )
            if unit.unit_id in ("telomere_refinement", "refinement"):
                self.refinement_exit_code = self.refinement_exit_code or exit_code
                return 0
            return exit_code
        try:
            valid, reason = self._terminal_validation(unit.unit_id, unit.command_relpath)
        except (OSError, OrchestrationContractError) as exc:
            valid, reason = False, str(exc)
        if unit.unit_id == "finalize_evidence":
            # This stage finishes when the owner has checked and published
            # the evidence, not when the assembler process exits.
            child_seconds, elapsed = elapsed, time.monotonic() - started_monotonic
            row.update(ended_at=timestamp(), elapsed_seconds=f"{elapsed:.3f}")
            self._event("INFO", unit, f"child={child_seconds:.3f}s terminal_check={elapsed - child_seconds:.3f}s; {reason}")
        if not valid:
            row["state"] = "failed"
            row["exit_code"] = "2"
            atomic_write_status(self.status_path, self.status_rows)
            self._event(
                "FAILED",
                unit,
                f"exit_code=2 terminal validation failed: {reason} "
                f"detail={unit.detail_log_relpath} "
                f"rerun='bash {workspace_join(self.server_dir, 'run_all.sh')}'",
            )
            if unit.unit_id in ("telomere_refinement", "refinement"):
                self.refinement_exit_code = self.refinement_exit_code or 2
                return 0
            return 2
        cache_markers = STAGE_CACHE_MARKERS.get(unit.unit_id, ())
        if cache_markers and self.child_cache_markers == set(cache_markers):
            self._event("CACHE_HIT", unit, f"elapsed={elapsed:.3f}s {reason}")
        if prepared is not None:
            try:
                checkpoint_path = self.outer_checkpoints.commit(prepared)
            except (OSError, OrchestrationContractError) as exc:
                row["state"] = "failed"
                row["exit_code"] = "2"
                atomic_write_status(self.status_path, self.status_rows)
                self._event(
                    "FAILED",
                    unit,
                    f"exit_code=2 output validation/checkpoint failed: {exc} "
                    f"detail={unit.detail_log_relpath} "
                    f"rerun='bash {workspace_join(self.server_dir, 'run_all.sh')}'",
                )
                return 2
            row["state"] = "success"
            atomic_write_status(self.status_path, self.status_rows)
            self._event(
                "SUCCESS",
                unit,
                f"elapsed={elapsed:.3f}s checkpoint={checkpoint_path.relative_to(self.server_dir)}",
            )
            return 0
        row["state"] = "success"
        atomic_write_status(self.status_path, self.status_rows)
        self._event("SUCCESS", unit, f"elapsed={elapsed:.3f}s")
        return 0

    def run(self) -> int:
        from migrated_lgz import verified_baseline
        start = breakpoint_index([u.unit_id for u in self.units], self.from_stage)
        frozen = verified_baseline(self.server_dir, fast=start is not None or not strict_verify())
        frozen_units = {row["unit_id"] for row in frozen["prefix"]} if frozen else set()
        if start is not None and self.units[start].unit_id in frozen_units:
            raise RunnerError("requested stage belongs to a frozen original-engine baseline; choose a downstream stage")
        if start is not None:
            target = self.units[start]
            self.outer_checkpoints.check_direct_inputs(target.unit_id, target.command_relpath)
        self.logs_dir.mkdir(parents=True, exist_ok=True)
        prior = load_prior_status(self.status_path)
        self.status_rows, abandoned = initial_status_rows(self.units, prior)
        atomic_write_status(self.status_path, self.status_rows)
        mode = "resume" if prior or self.log_path.exists() else "fresh"
        self.report = ReportSession(self.server_dir, self.units, self.run_id,
                                    trust_prefix=start is not None or mode == "resume" and not strict_verify())
        threads = "unknown"
        options = {}
        completed = False
        options_path = workspace_join(self.server_dir, "metadata/prepare_options.tsv")
        if options_path.is_file():
            try:
                with options_path.open(newline="", encoding="utf-8") as handle:
                    options = {
                        row["key"]: row["value"]
                        for row in csv.DictReader(handle, delimiter="\t")
                    }
                threads = options.get("threads", "unknown")
                if threads != "unknown":
                    threads = str(execution_threads(int(threads), root=self.server_dir))
            except (OSError, UnicodeError, csv.Error, KeyError):
                pass

        with self.log_path.open("a", encoding="utf-8", buffering=1) as log_handle, self.progress:
            self.log_handle = log_handle
            separator = (
                f"===== RUN {self.run_id} {mode.upper()} "
                f"workspace={self.server_dir} threads={threads} units={len(self.units)} ====="
            )
            self.progress.raw(separator)
            self.progress.header(self.run_id, mode, self.server_dir, threads)
            log_handle.write(separator + "\n")
            resources = read_resources(self.server_dir)
            if telemetry:
                telemetry.plan(u.unit_id for u in self.units)
                telemetry.grant(resources.get("effective", {}).get("threads") or options.get("threads"))
            if resources["effective"]:
                self._event("RESOURCES", None, json.dumps(resources, sort_keys=True))
            if mode == "resume":
                self._event("RESUME", None, "resuming the prepared execution plan")
            for unit_id in abandoned:
                unit = next(item for item in self.units if item.unit_id == unit_id)
                self._event("INTERRUPTED", unit, "recovered abandoned running state")

            previous_handlers = {
                signal_number: signal.getsignal(signal_number)
                for signal_number in (signal.SIGINT, signal.SIGTERM)
            }
            for signal_number in previous_handlers:
                signal.signal(signal_number, self._handle_signal)
            try:
                if start is None and mode == "fresh" and frozen is None and (options.get("alignment_engine") == "minimap2" or options.get("grt_minimap2")):
                    snapshot_path = workspace_join(self.server_dir, ".run_all/diagnostics", self.run_id, "minimap2_runtime.json")
                    try:
                        snapshot = runtime_snapshot(self.server_dir, options)
                        snapshot.update(run_id=self.run_id, recorded_at=timestamp())
                        atomic_write_json(snapshot_path, snapshot)
                        long_records = sum(item.get("over_cigar_operation_limit", 0) for item in snapshot["inputs"])
                        self._event("PREFLIGHT", None,
                                    f"minimap2 evidence={snapshot_path.relative_to(self.server_dir)} "
                                    f"long_records={long_records} (risk indicator only; parameters unchanged)")
                    except (OSError, ValueError) as exc:
                        self._event("PREFLIGHT", None, f"minimap2 evidence unavailable: {exc}; parameters unchanged")
                handled: set[str] = set()
                fast_prefix = start is None and not strict_verify()
                breakpoint_skipped: set[str] = set()
                for unit_index, unit in enumerate(self.units):
                    if unit.unit_id in handled:
                        continue
                    if self.received_signal is not None:
                        self._event(
                            "INTERRUPTED",
                            None,
                            f"received signal {self.received_signal} between units",
                        )
                        return 128 + self.received_signal
                    if start is not None and unit_index < start:
                        breakpoint_skipped.add(unit.unit_id)
                        self._row(unit).update(state="skipped", ended_at=timestamp(), elapsed_seconds="0.000", exit_code="")
                        atomic_write_status(self.status_path, self.status_rows)
                        self._event("SKIP_BREAKPOINT", unit, "elapsed=0.000s; not verified or executed")
                        continue
                    if unit.unit_id in frozen_units:
                        row = self._row(unit)
                        row.update(state="success", ended_at=timestamp(), elapsed_seconds="0.000", exit_code="0")
                        atomic_write_status(self.status_path, self.status_rows)
                        self._event("SKIP_MIGRATED_LGZ", unit,
                                    "elapsed=0.000s validated original-engine frozen LGZ; no new-engine checkpoint created")
                        continue
                    if fast_prefix:
                        valid, reason = self.outer_checkpoints.fast_validate(unit.unit_id, unit.command_relpath)
                        if valid and prior.get(unit.unit_id, {}).get("state", "success") == "success":
                            self._row(unit).update(state="success", ended_at=timestamp(), elapsed_seconds="0.000", exit_code="0")
                            atomic_write_status(self.status_path, self.status_rows)
                            self._event("SKIP_VALID", unit, f"elapsed=0.000s; {reason}")
                            continue
                        fast_prefix = False
                    kind = unit.unit_id.split(":", 1)[0]
                    first_plan = (load_task_plan(self.server_dir, unit.unit_id, unit.command_relpath)
                                  if kind in {"ref", "q0_chr", "chr"} else None)
                    if first_plan is not None:
                        group = [unit]
                        plans = {unit.unit_id: first_plan}
                        ref_max_concurrent = None
                        group_threads = int(threads) if threads != "unknown" else 1
                        if kind == "ref":
                            if self.from_stage is None:
                                ref_candidates = [unit]
                                ref_plans = {unit.unit_id: first_plan}
                                for candidate in self.units[unit_index + 1:]:
                                    if candidate.unit_id.split(":", 1)[0] != "ref":
                                        break
                                    candidate_plan = load_task_plan(
                                        self.server_dir, candidate.unit_id, candidate.command_relpath
                                    )
                                    if candidate_plan is None:
                                        break
                                    ref_candidates.append(candidate)
                                    ref_plans[candidate.unit_id] = candidate_plan
                                ref_max_concurrent = self._ref_concurrency(
                                    len(ref_candidates), _available_threads(group_threads)
                                )
                                if ref_max_concurrent >= 2:
                                    group = ref_candidates
                                    plans = ref_plans
                            else:
                                ref_max_concurrent = 1
                        else:
                            for candidate in self.units[unit_index + 1:]:
                                if self.from_stage is not None:
                                    break
                                if candidate.unit_id.split(":", 1)[0] != kind:
                                    break
                                candidate_plan = load_task_plan(
                                    self.server_dir, candidate.unit_id, candidate.command_relpath
                                )
                                if candidate_plan is None:
                                    break
                                group.append(candidate)
                                plans[candidate.unit_id] = candidate_plan
                        from contextlib import nullcontext
                        with telemetry.phase(unit.unit_id, "alignment_group") if telemetry else nullcontext() as phase:
                            result = self._run_alignment_group(
                                group, plans, group_threads, ref_max_concurrent=ref_max_concurrent
                            )
                            if phase and result:
                                phase["status"] = "interrupted" if self.received_signal else "failed"
                        handled.update(candidate.unit_id for candidate in group)
                        if result:
                            return result
                        continue
                    row = self._row(unit)
                    prepared: PreparedOuterCheckpoint | None = None
                    check_started = time.monotonic()
                    try:
                        prepared = self.outer_checkpoints.prepare(
                            unit.unit_id, unit.command_relpath
                        )
                    except OrchestrationContractError as exc:
                        row.update(
                            {
                                "state": "failed",
                                "attempt": str(int(row["attempt"] or "0") + 1),
                                "started_at": timestamp(),
                                "ended_at": timestamp(),
                                "elapsed_seconds": "0.000",
                                "exit_code": "2",
                            }
                        )
                        atomic_write_status(self.status_path, self.status_rows)
                        self._event(
                            "FAILED",
                            unit,
                            f"exit_code=2 checkpoint preparation failed: {exc} "
                            f"detail={unit.detail_log_relpath} "
                            f"rerun='bash {workspace_join(self.server_dir, 'run_all.sh')}'",
                        )
                        return 2

                    if prepared is not None:
                        inputs_checked = time.monotonic()
                        valid, reason = (self.outer_checkpoints.validate(prepared) if start is None else (False, "explicit breakpoint"))
                        check_times = _checkpoint_timing(check_started, inputs_checked)
                        if valid:
                            row.update(
                                {
                                    "state": "success",
                                    "ended_at": timestamp(),
                                    "elapsed_seconds": "0.000",
                                    "exit_code": "0",
                                }
                            )
                            atomic_write_status(self.status_path, self.status_rows)
                            self._event(
                                "SKIP_VALID",
                                unit,
                                f"elapsed=0.000s checkpoint="
                                f"{prepared.path.relative_to(self.server_dir)} {reason}; {check_times}",
                            )
                            continue
                        if prepared.path.is_file():
                            row["state"] = "stale"
                            atomic_write_status(self.status_path, self.status_rows)
                            self._event(
                                "STALE",
                                unit,
                                f"checkpoint={prepared.path.relative_to(self.server_dir)} {reason}; "
                                f"rerunning; {check_times}",
                            )

                    child_threads = int(threads) if threads != "unknown" else None
                    if kind == "ref":  # Legacy workspace without a leaf-task manifest.
                        child_threads = _available_threads(child_threads or 1)
                    grants = self._refinement_pair(unit_index, child_threads)
                    if grants:
                        self._run_refinement_pair(unit_index, grants)
                        handled.add("telomere_refinement")
                        if self.received_signal is not None:
                            return 128 + self.received_signal
                        continue
                    started, logs = self._start_unit(unit)
                    child = self._spawn_unit(unit_index, child_threads, breakpoint_skipped)
                    refinement = unit.unit_id in ("refinement", "telomere_refinement")
                    if refinement:
                        self.refinement_children[child.pid] = child
                    else:
                        self.active_child = child
                    if self.received_signal is not None:
                        self._handle_signal(self.received_signal, None)
                    self._stream_child(unit, child)
                    result = _wait_with_rusage(child)
                    if refinement:
                        self._finish_refinement_group(child.pid)
                    self.active_child = None
                    code = self._finish_unit(unit, child, started, logs, *result, prepared)
                    if code:
                        return code
                self._event("FAILED" if self.refinement_exit_code else "SUCCESS", None,
                            "LGZ complete; refinement has failures" if self.refinement_exit_code else "pipeline completed")
                completed = True
                return self.refinement_exit_code
            finally:
                error = sys.exc_info()[1]
                for pid, child in list(self.refinement_children.items()):
                    self._kill_refinement_group(pid)
                    child.wait()
                    self._finish_refinement_group(pid)
                self.active_child = None
                for signal_number, handler in previous_handlers.items():
                    signal.signal(signal_number, handler)
                self.report.finish(str(error) if error else None)
                if not completed:
                    layout = WorkspaceLayout.detect(self.server_dir)
                    if layout.version == 2:
                        from refinement_overview import refresh_diagnostic_overview
                        try:
                            refresh_diagnostic_overview(layout)
                        except (OSError, ValueError, KeyError, TypeError) as exc:
                            print(f"[REPORT] diagnostic overview unavailable: {exc}", file=sys.stderr)
                deliveries = self._delivery_stagings()
                if completed and deliveries:
                    phase = telemetry.begin("delivery", "final_publication") if telemetry else None
                    try:
                        if WorkspaceLayout.detect(self.server_dir).project_delivery:
                            from project_delivery_publish import publish_current
                            artifacts = publish_current(self.server_dir, self.workspace_lock, runner_staging=True)
                            from refinement_jobs_index import refresh_after_delivery
                            refresh_after_delivery(self.server_dir, self.run_id, self.workspace_lock)
                        else:
                            artifacts = finalize_delivery_archives_from_staging(self.server_dir, deliveries)
                        if telemetry:
                            telemetry.publication(artifacts)
                        if WorkspaceLayout.detect(self.server_dir).version == 2:
                            from post_lgz_refinement import compact_after_delivery
                            compact_after_delivery(self.server_dir, self.run_id, self.workspace_lock)
                    except Exception as exc:
                        message = f"failed to build final delivery archives: {exc}"
                        self.report.delivery_failure(message)
                        self._emit_incomplete_summary()
                        self.log_handle = None
                        raise RunnerError(message) from exc
                    finally:
                        if telemetry:
                            telemetry.end(phase, "failed" if sys.exc_info()[0] else "success", "computed")
                    self._emit_success_summary(artifacts)
                elif completed:
                    self._emit_summary(
                        [
                            "",
                            ("LGZ baseline delivery completed; refinement did not fully succeed." if self.refinement_exit_code else "GPM Server workflow completed successfully."),
                            "No delivery package units are present in this execution plan.",
                            f"Local report: {workspace_join(self.server_dir, 'report/report.html')}",
                        ]
                    )
                else:
                    self._emit_incomplete_summary()
                self.log_handle = None


def run_locked_plan(server_dir, units, lock, *, log_style="compact", color="auto", from_stage=None):
    """Both CLI entrypoints delegate the same live lock, never reacquire or reconstruct it."""
    if (lock is None or not lock.acquired or lock.for_migration or lock.server_dir.resolve() != Path(server_dir).resolve()
            or lock.owner.get("pid") != os.getpid() or lock._existing_owner() != lock.owner):
        raise RunnerError("running the prepared plan requires its held workspace lock")
    from job_final_catalog import record_early_failure
    runner = Runner(server_dir, units, lock.run_id, log_style=log_style, color=color)
    runner.from_stage = from_stage
    runner.workspace_lock = lock
    # A checked LGZ handoff is private to this invocation and never survives releasing the lock.
    with tempfile.TemporaryDirectory(prefix="cgat-lgz-check-") as private:
        runner.contract_channel = Path(private) / "verified.json"
        return record_early_failure(server_dir, lock, lock.run_id, runner.run())


def new_run_id() -> str:
    prefix = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return f"{prefix}-{os.getpid()}-{uuid.uuid4().hex[:8]}"


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run the prepared GPM2.0 Server workflow")
    parser.add_argument("--from-stage", "--resume-from")
    parser.add_argument("--strict-verify", action="store_true")
    parser.add_argument("--skip-upstream-checks", action="store_true", help="use fast resume (default)")
    parser.add_argument("--server-dir", required=True, type=Path)
    parser.add_argument("--log-style", choices=("compact", "detailed"), default="compact")
    parser.add_argument("--color", choices=("auto", "always", "never"), default="auto")
    parser.add_argument("--hifi", nargs="+", action="extend")
    parser.add_argument("--ont", nargs="+", action="extend")
    parser.add_argument("--gap-tools", "-gt", "--gapfill-tools", dest="gapfill_tools", help="gap tools: CSV, all or none (default degap with reads)")
    parser.add_argument("--tel-tools", "-tt", "--telomere-tools", dest="telomere_tools", help="telomere tools: CSV, all or none (default degap; alias telseeker)")
    parser.add_argument("--threads", "-t", type=int)
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    if args.strict_verify:
        os.environ["CGAT_STRICT_VERIFY"] = "1"
    server_dir = args.server_dir.resolve()
    if not server_dir.is_dir():
        print(f"ERROR: Server workspace is missing: {server_dir}", file=sys.stderr)
        return 2
    run_id = new_run_id()
    try:
        lock = WorkspaceLock(server_dir, run_id)
    except (OSError, ValueError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    session = code = None
    try:
        lock.acquire()
        if telemetry:
            session = telemetry.open_session(server_dir, run_id, "prepared_plan", threads=args.threads)
        from refinement_config import ensure_plan, resolve, preflight
        supplied = {"--" + kind: [[os.path.abspath(path)] for path in getattr(args, kind)]
                    for kind in ("hifi", "ont") if getattr(args, kind) is not None}
        if args.gapfill_tools is not None:
            supplied["--gapfill-tools"] = [[args.gapfill_tools]]
        tail = breakpoint_tail(server_dir, args.from_stage)
        needs_requests = tail is None or bool({"refinement", "telomere_refinement"} & tail)
        if not needs_requests and (supplied or args.telomere_tools is not None):
            raise RunnerError("refinement options cannot change stages before the breakpoint")
        if tail is None:
            _, request = resolve(server_dir, supplied)
            preflight(request, runtime=False)
        if args.threads is not None:
            if args.threads < 1:
                raise RunnerError("--threads must be positive")
            from run_resources import update_resources
            update_resources(server_dir, {"--threads": [[str(args.threads)]]}, run_id)
        from telomere_config import save_run_requests, ensure_plan as ensure_tel_plan
        if args.telomere_tools is not None:
            supplied["--telomere-tools"] = [[args.telomere_tools]]
        if needs_requests:
            save_run_requests(server_dir, supplied, run_id)
        if not args.from_stage or supplied:
            ensure_plan(server_dir)
            ensure_tel_plan(server_dir)
        units = load_plan(server_dir, args.from_stage)
        runtime = workspace_join(server_dir, ".prepare_lib/tools/long_cigar_recovery")
        from migrated_lgz import verified_baseline
        if strict_verify() and not args.from_stage and runtime.is_dir() and verified_baseline(server_dir) is None and any(unit.unit_id.startswith("ref:") for unit in units):
            # run.sh uses its own locked handoff; direct run_all.sh reaches this
            # entry instead. Do not perform the handoff twice in Runner.run().
            sys.path.insert(0, str(runtime))
            from resume_reference import handoff
            report = handoff(server_dir, workspace_join(server_dir, ".prepare_lib"), run_id, units, OuterCheckpointManager(server_dir))
            print("[REFERENCE HANDOFF] " + json.dumps(report, ensure_ascii=True), flush=True)
        code = run_locked_plan(server_dir, units, lock, log_style=args.log_style, color=args.color, from_stage=args.from_stage)
        return code
    except (OSError, ValueError, RunnerError, OrchestrationContractError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        code = 2
        return code
    finally:
        try:
            if telemetry:
                telemetry.close_session(session, code)
            if telemetry and session and code == 0:
                try:
                    from regenerate_reports import refresh_in_place
                    layout = WorkspaceLayout.detect(server_dir)
                    if layout.version == 2:
                        refresh_in_place(layout, lock)
                except Exception:
                    pass
        finally:
            lock.release()



# Compatibility constants; persisted values remain unchanged.
GRT_CACHE_MARKERS = LGZ_CACHE_MARKERS

if __name__ == "__main__":
    raise SystemExit(main())
