"""Schedule independent alignment commands within one CPU budget."""

from __future__ import annotations

try:
    from workspace_layout import workspace_join
except ModuleNotFoundError:
    from .workspace_layout import workspace_join


import argparse
import codecs
import json
import os
import selectors
import signal
import stat
import statistics
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path


MANIFEST = "alignment_tasks.json"
Q0_MANIFEST = "q0_alignment_tasks.json"
NO_WORK_ACTION = "checkpoint_no_generated_tasks"


@dataclass(frozen=True)
class AlignmentTask:
    unit_id: str
    command: Path
    max_threads: int
    priority: int = 0
    max_concurrent: int | None = None
    work: int = 0
    largest_fraction: float | None = None


@dataclass(frozen=True)
class AlignmentPlan:
    tasks: list[AlignmentTask]
    checkpoint_without_tasks: bool


def _fai_record_lengths(fasta: Path) -> list[int] | None:
    """Return per-record base lengths from a fresh regular `<fasta>.fai`, or None to fall back."""
    fai = fasta.with_name(f"{fasta.name}.fai")
    try:
        fasta_stat = fasta.stat()
        fai_stat = fai.stat()
    except OSError:
        return None
    if (not stat.S_ISREG(fai_stat.st_mode)
            or fai_stat.st_size < 1
            or fai_stat.st_mtime_ns < fasta_stat.st_mtime_ns):
        return None
    lengths: list[int] = []
    try:
        with fai.open("r", encoding="utf-8") as handle:
            for line in handle:
                stripped = line.rstrip("\r\n")
                if not stripped:
                    return None
                cols = stripped.split("\t")
                if len(cols) < 2 or not cols[0]:
                    return None
                length = int(cols[1])
                if length < 0:
                    return None
                lengths.append(length)
    except (OSError, UnicodeError, ValueError):
        return None
    return lengths or None


def query_threads(fasta: Path, engine: str, budget: int) -> int:
    if engine != "minimap2":
        return budget
    # Minimap2 distributes query records, not pieces of a single chromosome.
    lengths = _fai_record_lengths(fasta)
    if lengths is not None:
        return max(1, min(budget, len(lengths)))
    with fasta.open("rb") as handle:
        count = sum(line.startswith(b">") for line in handle)
    return max(1, min(budget, count))


def query_profile(fasta: Path) -> tuple[int, float]:
    lengths = _fai_record_lengths(fasta)
    if lengths is not None:
        total = sum(lengths)
        if total >= 1:
            return total, max(lengths) / total
    lengths = []
    with fasta.open("rb") as handle:
        for line in handle:
            if line.startswith(b">"):
                lengths.append(0)
            elif lengths:
                lengths[-1] += len(line.strip())
    total = sum(lengths)
    if not lengths or total < 1:
        raise ValueError(f"query FASTA has no non-empty records: {fasta}")
    return total, max(lengths) / total


class AdaptiveDispatcher:
    """Non-preemptive, query-skew-aware admission for profiled Minimap2 tasks."""

    def __init__(self) -> None:
        self.rates: list[float] = []

    @staticmethod
    def desired(task: AlignmentTask, budget: int) -> int:
        if task.largest_fraction is None:
            return 1
        serial = task.largest_fraction
        cap = min(task.max_threads, budget, 8)
        threads = 1
        while threads < cap:
            before = serial + (1 - serial) / threads
            after = serial + (1 - serial) / (threads + 1)
            if before / after - 1 < 0.08:
                break
            threads += 1
        return threads

    def complete(self, task: AlignmentTask, threads: int, seconds: float) -> None:
        if task.largest_fraction is None or task.work < 1 or seconds <= 0:
            return
        fraction = task.largest_fraction + (1 - task.largest_fraction) / threads
        self.rates.append(seconds / max(task.work * fraction, 1))

    def __call__(self, pending, available, budget, active, slots):
        if not available or not slots:
            return []
        ordered = sorted(pending, key=lambda task: task.work or task.priority, reverse=True)
        selected = []
        for task in ordered:
            if any(task is chosen for chosen, _threads in selected):
                continue
            need = self.desired(task, budget)
            if need > available:
                if not self.rates or not active:
                    break
                rate = statistics.median(self.rates)
                now = time.monotonic()
                remaining = [
                    max(
                        0.1,
                        (item["task"].work or item["task"].priority)
                        * rate
                        * (
                            (item["task"].largest_fraction or 1.0)
                            + (1 - (item["task"].largest_fraction or 1.0))
                            / item["threads"]
                        )
                        - (now - item.get("started", now)),
                    )
                    for item in active
                ]
                short = next(
                    (
                        candidate
                        for candidate in ordered
                        if not any(candidate is chosen for chosen, _threads in selected)
                        and self.desired(candidate, budget) <= available
                        and (candidate.work or candidate.priority) * rate <= min(remaining) / 2
                    ),
                    None,
                )
                if short is not None:
                    selected.append((short, self.desired(short, budget)))
                break
            selected.append((task, need))
            available -= need
            if not available or len(selected) >= slots:
                break
        return selected


def write_manifest(
    path: Path,
    root: Path,
    tasks: list[tuple],
    max_concurrent: int | None = None,
    *, checkpoint_without_tasks: bool = False,
) -> None:
    rows = []
    for row in tasks:
        command, cap, priority, *profile = row
        item = {
            "command": command.relative_to(root).as_posix(),
            "max_threads": cap,
            "priority": priority,
        }
        if profile:
            work, largest_fraction = profile
            item.update(work=work, largest_fraction=largest_fraction)
        rows.append(item)
    payload = {"version": 3, "tasks": rows}
    if checkpoint_without_tasks:
        if rows:
            raise ValueError("cannot declare an alignment plan with work as empty")
        payload["empty_action"] = NO_WORK_ACTION
    if max_concurrent is not None:
        payload["max_concurrent"] = max_concurrent
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


def load_task_plan(root: Path, unit_id: str, command: str) -> AlignmentPlan | None:
    q0_phase = unit_id.startswith("q0_chr:")
    manifest = (workspace_join(root, command)).parent / (Q0_MANIFEST if q0_phase else MANIFEST)
    if not manifest.is_file():
        if q0_phase:
            raise ValueError(f"required q0 alignment task manifest is missing: {manifest}")
        return None  # Older prepared workspaces retain their sequential contract.
    payload = json.loads(manifest.read_text(encoding="utf-8"))
    if not isinstance(payload, dict) or payload.get("version") not in {1, 2, 3}:
        raise ValueError(f"invalid alignment task manifest: {manifest}")
    max_concurrent = payload.get("max_concurrent")
    if max_concurrent is not None and (type(max_concurrent) is not int or max_concurrent < 1):
        raise ValueError(f"invalid alignment concurrency: {manifest}")
    rows = payload.get("tasks")
    if not isinstance(rows, list):
        raise ValueError(f"invalid alignment task list: {manifest}")
    empty_action = payload.get("empty_action")
    if "empty_action" in payload:
        kind, _, chromosome = unit_id.partition(":")
        if (empty_action != NO_WORK_ACTION or payload["version"] != 3 or rows
                or kind not in {"q0_chr", "chr"} or not chromosome):
            raise ValueError(f"invalid empty alignment plan: {manifest}")
        if q0_phase:
            descriptor = manifest.parent / "q0_alignment_inputs.json"
            declared = json.loads(descriptor.read_text(encoding="utf-8"))
            if (not isinstance(declared, dict) or type(declared.get("version")) is not int
                    or declared["version"] != 1 or declared.get("chromosome") != chromosome
                    or declared.get("alignments") != []):
                raise ValueError(f"empty q0 plan disagrees with its alignment descriptor: {manifest}")
    tasks = []
    seen = set()
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError(f"invalid alignment task: {manifest}")
        relative, cap = row.get("command"), row.get("max_threads")
        priority = row.get("priority", 0)
        work = row.get("work", priority)
        largest_fraction = row.get("largest_fraction")
        if not isinstance(relative, str) or not relative or Path(relative).is_absolute():
            raise ValueError(f"invalid alignment task command: {manifest}")
        path = (workspace_join(root, relative)).resolve()
        path.relative_to(root.resolve())
        if (not path.is_file() or path in seen or type(cap) is not int or cap < 1
                or type(priority) is not int or priority < 0 or type(work) is not int or work < 0
                or (largest_fraction is not None and (
                    type(largest_fraction) is not float or not 0 < largest_fraction <= 1
                ))):
            raise ValueError(f"invalid or duplicate alignment task: {manifest}")
        seen.add(path)
        tasks.append(AlignmentTask(
            unit_id, path, cap, priority, max_concurrent, work, largest_fraction
        ))
    return AlignmentPlan(tasks, empty_action == NO_WORK_ACTION)


def load_tasks(root: Path, unit_id: str, command: str) -> list[AlignmentTask] | None:
    plan = load_task_plan(root, unit_id, command)
    return None if plan is None else plan.tasks


def allocate_threads(caps: list[int], budget: int) -> list[int]:
    """Fairly share available cores, returning unused capacity from small jobs."""
    allocations = [0] * min(len(caps), budget)
    while budget:
        changed = False
        for index in range(len(allocations)):
            if allocations[index] < caps[index] and budget:
                allocations[index] += 1
                budget -= 1
                changed = True
        if not changed:
            break
    return allocations


REFERENCE_DISPATCH_ENV = "GPM_REFERENCE_DISPATCH"


def dispatch_environment(environment, task, threads, *, exclusive):
    """Fresh child-local ownership proof, not a user memory/configuration knob.

    Only a reference leaf with no active OR pending mapping siblings may seek
    an extra original-part allowance. Other tasks keep their existing resource
    behavior; inherited contexts are always stripped before spawning.
    """
    result = {k:v for k,v in environment.items() if k != REFERENCE_DISPATCH_ENV}
    if task.unit_id.startswith("ref:") and result.get("GPM_REPORT_RUN_ID"):
        try:
            start = Path(f"/proc/{os.getpid()}/stat").read_text().rsplit(")",1)[1].split()[19]
            result[REFERENCE_DISPATCH_ENV] = json.dumps({"schema":1,"parent_pid":os.getpid(),
                "parent_start":start,"command":str(task.command.resolve()),"threads":threads,
                "run_id":result["GPM_REPORT_RUN_ID"],"unit_id":task.unit_id,"exclusive":exclusive},
                sort_keys=True,separators=(",",":"))
        except (OSError,IndexError,ValueError):
            pass  # No ownership proof means no new partition parallelism.
    return result


def _poll_with_rusage(child):
    if child.returncode is not None:
        return child.returncode, None
    if hasattr(os, "wait4"):
        try:
            pid, status, rusage = os.wait4(child.pid, os.WNOHANG)
        except ChildProcessError:
            return child.poll(), None
        if pid == 0:
            return None, None
        code = -os.WTERMSIG(status) if os.WIFSIGNALED(status) else os.WEXITSTATUS(status)
        child.returncode = code
        rss = getattr(rusage, "ru_maxrss", 0) or 0
        if rss > 0:
            is_darwin = hasattr(os, "uname") and os.uname().sysname == "Darwin"
            mb = rss / (1024.0 * 1024.0) if is_darwin else rss / 1024.0
            return code, round(mb, 2)
        return code, None
    return child.poll(), None


def run_tasks(tasks, budget, children, cancel_signal, on_start, on_line, on_finish, environment, *, dispatch=None, peak_rss_out=None):
    """All callbacks run on the caller thread; each command owns a process group."""
    pending = sorted(tasks, key=lambda task: task.priority, reverse=True)
    limits = [task.max_concurrent for task in tasks if task.max_concurrent is not None]
    max_concurrent = min(limits) if limits else None
    active = {}
    selector = selectors.DefaultSelector()
    failure = 0
    failed_pid = None
    stopped_at = None

    def stop_all(sig):
        for child in list(children.values()):
            try:
                os.killpg(child.pid, sig)
            except ProcessLookupError:
                pass

    try:
        while pending or active:
            requested = cancel_signal()
            if requested and not failure:
                failure = 128 + requested
            if failure and stopped_at is None:
                stopped_at = time.monotonic()
                stop_all(requested or signal.SIGTERM)
            if stopped_at is not None and time.monotonic() - stopped_at > 2:
                stop_all(signal.SIGKILL)
            if not failure:
                available = budget - sum(item["threads"] for item in active.values())
                slots = len(pending)
                if max_concurrent is not None:
                    slots = max(0, max_concurrent - len(active))
                if dispatch is None:
                    allocations = allocate_threads(
                        [task.max_threads for task in pending[:slots]], available
                    )
                    grants = list(zip(pending[:len(allocations)], allocations))
                else:
                    # Internal experiment hook only. Default/public scheduling is unchanged.
                    grants = dispatch(tuple(pending), available, budget, tuple(active.values()), slots)
                    identities = [id(task) for task, _ in grants]
                    if (len(identities) != len(set(identities)) or len(grants) > slots
                            or sum(n for _, n in grants) > available
                            or any(not any(task is p for p in pending) or type(n) is not int
                                   or not 1 <= n <= task.max_threads for task, n in grants)):
                        raise ValueError("invalid dispatch grants or CPU budget exceeded")
                    if pending and not active and not grants:
                        raise ValueError("dispatch stalled with no running tasks")
                exclusive = not active and len(pending) == len(grants) == 1
                for task, threads in grants:
                    pending.remove(task)
                    on_start(task, threads)
                    child = subprocess.Popen(
                        ["bash", str(task.command)], cwd=task.command.parent,
                        stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                        start_new_session=True,
                        env={**dispatch_environment(environment, task, threads, exclusive=exclusive), "GPM_REPORT_UNIT_ID": task.unit_id,
                             "GPM_TASK_THREADS": str(threads), "OMP_NUM_THREADS": str(threads),
                             "OPENBLAS_NUM_THREADS": str(threads)},
                    )
                    children[child.pid] = child
                    assert child.stdout is not None
                    os.set_blocking(child.stdout.fileno(), False)
                    item = {"task": task, "child": child, "threads": threads,
                            "started": time.monotonic(),
                            "decoder": codecs.getincrementaldecoder("utf-8")("replace"),
                            "buffer": "", "eof": False}
                    active[child.pid] = item
                    selector.register(child.stdout, selectors.EVENT_READ, item)
            for key, _ in selector.select(timeout=0.1):
                item = key.data
                data = os.read(key.fd, 65536)
                item["buffer"] += item["decoder"].decode(data, final=not data)
                while "\n" in item["buffer"]:
                    line, item["buffer"] = item["buffer"].split("\n", 1)
                    on_line(item["task"], line.rstrip("\r"))
                if not data:
                    selector.unregister(key.fileobj)
                    key.fileobj.close()
                    item["eof"] = True
                    if item["buffer"]:
                        on_line(item["task"], item["buffer"])
            for pid, item in list(active.items()):
                code, peak_mb = _poll_with_rusage(item["child"])
                if peak_mb is not None and peak_rss_out is not None:
                    uid = item["task"].unit_id
                    peak_rss_out[uid] = max(peak_rss_out.get(uid, 0.0), peak_mb)
                if code not in {None, 0} and not failure:
                    failure = 128 - code if code < 0 else code
                    failed_pid = pid
                    # A failed shell may leave a descendant holding its output
                    # pipe open. Cancel its process group before waiting for EOF.
                    stopped_at = time.monotonic()
                    stop_all(signal.SIGTERM)
                if code is None or not item["eof"]:
                    continue
                del active[pid]
                del children[pid]
                code = 128 - code if code < 0 else code
                # Finishing a valid sibling is still useful after another task fails.
                on_finish(item["task"], code, bool(failure and pid != failed_pid))
            if failure and not active:
                break
        return failure
    finally:
        stop_all(signal.SIGTERM)
        for child in list(children.values()):
            try:
                child.wait(timeout=2)
            except subprocess.TimeoutExpired:
                stop_all(signal.SIGKILL)
                child.wait()
            if child.stdout is not None:
                child.stdout.close()
        children.clear()
        selector.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", required=True, type=Path)
    parser.add_argument("--command", required=True, type=Path)
    parser.add_argument("--query", required=True, type=Path)
    parser.add_argument("--engine", required=True)
    parser.add_argument("--threads", required=True, type=int)
    args = parser.parse_args()
    write_manifest(
        args.command.parent / MANIFEST,
        args.root,
        [(args.command, query_threads(args.query, args.engine, args.threads), args.query.stat().st_size)],
    )


if __name__ == "__main__":
    main()
