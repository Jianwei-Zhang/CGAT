"""Bounded fresh-process regional planning, sharing one run CPU/memory budget.

No fork of the multi-gigabase DNA heap, no mapper in a planning worker, and no
scientific fallback on infrastructure failure: replan exactly in the owner.
Unknown job memory retains the earlier serial-planner/four-mapper ceiling.
"""
from __future__ import annotations

from collections import deque
from contextlib import contextmanager
from concurrent.futures import FIRST_COMPLETED, ProcessPoolExecutor, ThreadPoolExecutor, wait
from concurrent.futures.process import BrokenProcessPool
from dataclasses import asdict, dataclass
import multiprocessing
import hashlib
import json
import os
import re
import socket
import subprocess
from pathlib import Path
import pickle
try:
    import resource
except ImportError:  # Windows may inspect/import Server packages without POSIX guards.
    resource = None
from types import SimpleNamespace

from .q0_reference_index import ReferenceIndex, _signature
from .q0_sources import Q0EvidenceError

GIB = 1024**3
PLANNER_ADDRESS_SPACE = 8*GIB
MAPPER_ADDRESS_SPACE = 4*GIB
MAX_RESULT_BYTES = 64*1024**2
# One GiB per mapper reserves owner-side extraction/validation temporaries.
MAPPER_RESERVATION = MAPPER_ADDRESS_SPACE+GIB
# Serialized results are bounded; reserve 8x for one expanded result as well.
PLAN_RESERVATION = MAX_RESULT_BYTES*10


@dataclass(frozen=True)
class ExecutionBudget:
    planner_workers: int
    mapper_workers: int
    mapper_threads: int
    total_threads: int
    memory_limit_bytes: int | None
    parent_peak_bytes: int
    reserved_bytes: int
    reason: str

    @property
    def mapper_space(self):
        if self.reason == "small_budget_serial":
            return min(MAPPER_ADDRESS_SPACE, self.memory_limit_bytes-self.parent_peak_bytes)
        return MAPPER_ADDRESS_SPACE

    def record(self):
        return {**asdict(self), "start_method": "spawn", "planner_address_space_bytes": PLANNER_ADDRESS_SPACE,
                "mapper_address_space_bytes": self.mapper_space, "result_limit_bytes": MAX_RESULT_BYTES}


def choose_budget(threads, memory_limit_bytes=None, parent_peak_bytes=0):
    """Memory is an allocation/cgroup bound, never node physical free memory."""
    if type(threads) is not int or threads < 1:
        raise Q0EvidenceError("regional thread budget must be a positive integer")
    if type(parent_peak_bytes) is not int or parent_peak_bytes < 0:
        raise Q0EvidenceError("invalid regional owner memory measurement")
    if memory_limit_bytes is not None and (type(memory_limit_bytes) is not int or memory_limit_bytes < 1):
        raise Q0EvidenceError("invalid regional allocation memory bound")
    # These are independent pool ceilings, not static CPU partitions. A window
    # has exactly one query. All runnable jobs share total_threads at dispatch.
    fixed = parent_peak_bytes + max(16*GIB, parent_peak_bytes//2)
    if memory_limit_bytes is None:
        planners, maps, reason = 0, min(4, threads), "unknown_memory_conservative"
    else:
        room = max(0, memory_limit_bytes - fixed)
        # A spawned index reader can stay resident even after its CPU is free.
        reader = PLANNER_ADDRESS_SPACE + 2*PLAN_RESERVATION
        maps = min(threads, room//MAPPER_RESERVATION)
        # Planning can always run in the owner. Do not evict mapping capacity
        # to keep idle index readers resident on a memory-limited Donau job.
        planners = min(3, threads-1, (room-maps*MAPPER_RESERVATION)//reader)
        reason = "verified_memory_shared_slots"
        if not maps and memory_limit_bytes-parent_peak_bytes >= 16*1024**2:
            # The growth/headroom reservation is for parallel dispatch, not a
            # new minimum workspace size. Preserve a single bounded mapper.
            room = memory_limit_bytes-parent_peak_bytes
            return ExecutionBudget(0, 1, 1, threads, memory_limit_bytes, parent_peak_bytes,
                                   parent_peak_bytes+min(room,MAPPER_ADDRESS_SPACE), "small_budget_serial")
    reserved = fixed + planners*(PLANNER_ADDRESS_SPACE+2*PLAN_RESERVATION) + maps*MAPPER_RESERVATION
    return ExecutionBudget(planners, maps, 1, threads, memory_limit_bytes, parent_peak_bytes, reserved, reason)


def cgroup_memory_limit(proc=Path("/proc"), cgroups=Path("/sys/fs/cgroup")):
    """Only finite limits on this process's cgroup ancestry; no /proc/meminfo.

    Nonstandard/unreadable mounts fail conservatively to serial planning. The
    scheduler-bound incident launcher may supply an independently verified
    budget to RegionalExecutor; an arbitrary environment value is not trusted.
    """
    limits = []
    try:
        for row in (proc/"self/cgroup").read_text().splitlines():
            _, controllers, relative = row.split(":", 2)
            if controllers == "":
                root, name = cgroups, "memory.max"
            elif "memory" in controllers.split(","):
                root, name = cgroups/"memory", "memory.limit_in_bytes"
            else:
                continue
            # Namespace traversal and unfamiliar cgroup layouts are not proof.
            if ".." in Path(relative).parts or not relative.startswith("/"):
                continue
            current = root/relative.lstrip("/")
            while True:
                value = (current/name).read_text().strip()
                if value.isascii() and value.isdecimal() and 0 < int(value) < 1 << 60:
                    limits.append(int(value))
                if current == root:
                    break
                current = current.parent
    except (OSError, ValueError):
        return None
    return min(limits) if limits else None


SCHEDULER_PROOF_ENV = "_GPM_Q0_SCHEDULER_PROOF"
SCHEDULER_SHA_ENV = "_GPM_Q0_SCHEDULER_SHA256"


def _donau_job_id(proc):
    ids = set()
    try:
        lines = (proc/"self/cgroup").read_text().splitlines()
    except OSError:
        return None
    for row in lines:
        _, controllers, relative = row.split(":", 2)
        match = re.fullmatch(r"/batch/container_([0-9]+)_rg0_[A-Za-z0-9_]+(?:/.*)?", relative)
        if match and (not controllers or set(controllers.split(",")) & {"memory", "cpu"}):
            ids.add(match[1])
    return next(iter(ids)) if len(ids) == 1 else None


def checked_job_allocation(job, *, proc=Path("/proc"), host=None, user=None):
    """Trust only a live single-node grant matching this process, host and user."""
    import pwd
    groups = job["resGroups"]; job_id = str(job["jobId"])
    if (not job_id.isascii() or not job_id.isdecimal() or int(job_id) < 1
            or job["state"] != "RUNNING" or job["taskExecNodesCount"] != 1 or len(groups) != 1
            or job["taskExecNodes"] != (host or socket.gethostname())
            or job["user"] != (user or pwd.getpwuid(os.getuid()).pw_name)):
        raise ValueError("allocation proof is for a different running job")
    allocated, limited = groups[0]["resAlloc"], groups[0]["resLimit"]
    if (type(allocated["cpu"]) is not int or allocated["cpu"] < 1
            or any(type(n) is not int or n < 1 for n in (allocated["mem"], limited["mem"]))):
        raise ValueError("allocation proof lacks the requested CPU/memory bound")
    if _donau_job_id(proc) != job_id:
        raise ValueError("allocation proof does not own this process's job cgroup")
    return allocated["cpu"], min(allocated["mem"], limited["mem"])*1024**2


def allocation_memory_limit(threads, *, environ=None, proc=Path("/proc"), host=None, user=None, discover=False):
    """Read an internal resource-ready receipt bound to THIS Donau job.

    The incident gate supplies both path and digest after checking djob. A raw
    user-supplied memory number is never used. Host, account, single-node CPU,
    scheduler limit and the live process's job cgroup must all agree. This is a
    runtime-only resource proof, not a scientific cache or a resume shortcut.
    """
    env = os.environ if environ is None else environ
    path, expected = env.get(SCHEDULER_PROOF_ENV), env.get(SCHEDULER_SHA_ENV)
    if path is None and expected is None:
        # New submission, new allocation. Never reuse the last job's resources
        # from the workspace. Non-Donau runs never invoke a scheduler command.
        job_id = _donau_job_id(proc) if discover else None
        if job_id is None:
            return None
        try:
            response = subprocess.run(["djob", "-ll", "-J", job_id], capture_output=True,
                                      check=True, timeout=10)
            row, = json.loads(response.stdout)["data"]["successData"]
            cpu, memory = checked_job_allocation(row, proc=proc, host=host, user=user)
        except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError):
            return None  # No trusted scheduler bound; still check the cgroup limit.
        if cpu < threads:
            raise Q0EvidenceError(f"regional thread budget {threads} exceeds current Donau grant {cpu}")
        return memory
    try:
        proof = Path(path)
        if (not proof.is_absolute() or proof.is_symlink() or not proof.is_file()
                or not isinstance(expected, str) or re.fullmatch(r"[0-9a-f]{64}", expected) is None):
            raise ValueError("allocation proof is not a bound regular file")
        before = _signature(proof)
        if before[2] > 1024**2:
            raise ValueError("allocation proof is oversized")
        raw = proof.read_bytes()
        if hashlib.sha256(raw).hexdigest() != expected or _signature(proof) != before:
            raise ValueError("allocation proof changed")
        rows = json.loads(raw)["data"]["successData"]
        if len(rows) != 1:
            raise ValueError("allocation proof is not one job")
        cpu, memory = checked_job_allocation(rows[0], proc=proc, host=host, user=user)
        if cpu < threads:
            raise ValueError("allocation proof lacks the requested CPU/memory bound")
        return memory
    except (ImportError, OSError, ValueError, KeyError, TypeError) as exc:
        raise Q0EvidenceError("invalid current-job scheduler allocation proof") from exc


def execution_memory_limit(threads, *, discover=False):
    cgroup = cgroup_memory_limit()
    allocation = allocation_memory_limit(threads, discover=True) if discover else allocation_memory_limit(threads)
    known = [n for n in (cgroup, allocation) if n is not None]
    return min(known) if known else None


@dataclass(frozen=True)
class ParentRequest:
    kind: str
    segment_id: str
    windows: tuple = ()
    chromosomes: tuple = ()
    regional_mask: int = 0
    native_mask: int = 0
    eligible_mask: int = 0
    # Cheap owner-only decisions need no index work, but retain stream order.
    ready: tuple | None = None


def plan_request(request, index):
    """The same scientific planner in owner and worker; no altered thresholds."""
    if request.ready is not None:
        return request.ready
    if request.kind == "partial":
        from .q0_regional_discovery import plan_parent
        plans, reason = plan_parent(SimpleNamespace(parts=index.parts), index, request.windows)
        return plans, 0, reason
    if request.kind != "candidate":
        raise Q0EvidenceError("unknown regional planning request")
    from .q0_regional_candidates import candidate_window_targets
    selection = index.target_selection(request.regional_mask)
    plans = []; unroutable = None
    for query in request.windows:
        targets, reason = candidate_window_targets(index, request.segment_id, query, request.chromosomes, selection)
        if reason is not None:
            unroutable = reason
            continue
        if targets:
            plans.append((query, targets))
    if unroutable:
        return plans, request.eligible_mask, unroutable
    return plans, request.native_mask, "target_without_qualified_reference" if request.native_mask else None


_WORKER_INDEX = None
_WORKER_SNAPSHOT = None


def _initialize_reader(snapshot):
    global _WORKER_INDEX, _WORKER_SNAPSHOT
    soft, hard = resource.getrlimit(resource.RLIMIT_AS)
    limit = min([PLANNER_ADDRESS_SPACE, *(x for x in (soft, hard) if x != resource.RLIM_INFINITY)])
    resource.setrlimit(resource.RLIMIT_AS, (limit, limit))
    _WORKER_INDEX = ReferenceIndex.open_reader(snapshot)
    _WORKER_SNAPSHOT = snapshot


def _plan_in_worker(request):
    # Verify even when the record cache would avoid a new file read.
    _WORKER_SNAPSHOT.verify()
    try:
        result = plan_request(request, _WORKER_INDEX)
        payload = pickle.dumps(result, protocol=5)
        if len(payload) > MAX_RESULT_BYTES:
            return None
        _WORKER_SNAPSHOT.verify()
        return payload
    except MemoryError:
        return None  # Exact owner replan, never drop/approximate a parent.


def completed_result(pending):
    """Reclaim a ready mapper slot, not the oldest submitted slow task.

    Callers retain the original ordinal beside each result and restore that
    order before scientific evidence consumption. The pending bound is unchanged.
    """
    if not pending:
        raise Q0EvidenceError("no pending regional mapping result")
    ready = [future for future in pending if future.done()]
    if not ready:
        ready, _ = wait(tuple(pending), return_when=FIRST_COMPLETED)
    future = min(ready, key=pending.__getitem__)
    ordinal = pending.pop(future)
    return ordinal, future.result()


class RegionalSlots:
    """Single owner dispatches whole batches. Never queue work beyond its grant."""
    def __init__(self, budget, pool, on_result):
        self.budget, self.pool, self.on_result = budget, pool, on_result
        self.plans = set()  # separate from the bounded plan-result reorder buffer
        self.maps = {}
        self.peak = 0

    def room(self, *, mapping=False):
        if mapping and not self.budget.mapper_workers:
            raise Q0EvidenceError("job memory budget is insufficient for one regional mapper")
        while True:
            for future in tuple(self.maps):
                if future.done():
                    ordinal = self.maps.pop(future)
                    self.on_result(ordinal, future.result())
            self.plans = {f for f in self.plans if not f.done()}
            if mapping and len(self.maps) >= self.budget.mapper_workers:
                active = self.maps  # Memory only comes back when a batch finishes.
            elif len(self.maps) + len(self.plans) >= (1 if self.budget.reason == "small_budget_serial" else self.budget.total_threads):
                active = self.plans.union(self.maps)
            else:
                return
            wait(active, return_when=FIRST_COMPLETED)

    def submit(self, ordinal, fn, *args, **kwargs):
        self.room(mapping=True)
        future = self.pool.submit(fn, *args, **kwargs)
        self.maps[future] = ordinal
        self.peak = max(self.peak, len(self.maps))

    def drain(self):
        while self.maps:
            self.on_result(*completed_result(self.maps))


class RegionalExecutor:
    def __init__(self, index, threads, *, budget=None):
        if type(threads) is not int or threads < 1:
            raise Q0EvidenceError("regional thread budget must be positive")
        self.index = index
        peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss*1024 if resource else 0
        memory = execution_memory_limit(threads, discover=True) if budget is None and resource and isinstance(index, ReferenceIndex) else None
        self.budget = budget or choose_budget(threads, memory, peak)
        b = self.budget
        if (b.total_threads != threads or b.planner_workers < 0 or b.mapper_workers < 0
                or b.mapper_threads < 0 or max(b.planner_workers, b.mapper_workers*b.mapper_threads) > threads
                or (b.planner_workers and (b.memory_limit_bytes is None or b.reserved_bytes > b.memory_limit_bytes))):
            raise Q0EvidenceError("regional executor budget exceeds allocation")
        self.report = {"execution_budget": self.budget.record(), "parallel_parents": 0,
                       "serial_parents": 0, "exact_owner_replans": 0, "pool_failure": None}
        self.pool = None; self.snapshot = None; self.slots = None

    def __enter__(self):
        if self.budget.planner_workers:
            self.snapshot = self.index.reader_snapshot()
            try:
                self.pool = ProcessPoolExecutor(max_workers=self.budget.planner_workers,
                    mp_context=multiprocessing.get_context("spawn"),
                    initializer=_initialize_reader, initargs=(self.snapshot,))
            except (OSError, MemoryError) as exc:
                self.report["pool_failure"] = type(exc).__name__
        return self

    def __exit__(self, *args):
        if self.pool is not None:
            self.pool.shutdown(wait=True, cancel_futures=True)
        if self.snapshot is not None:
            self.snapshot.verify()
        self.index.verify_inputs()

    @contextmanager
    def mapping(self, on_result):
        pool = ThreadPoolExecutor(max_workers=max(1, self.budget.mapper_workers), thread_name_prefix="q0-region")
        slots = self.slots = RegionalSlots(self.budget, pool, on_result)
        try:
            yield slots
            slots.drain()
        finally:
            pool.shutdown(wait=True, cancel_futures=True)
            self.report["peak_mapping_batches"] = slots.peak
            self.slots = None

    def _submit(self, request):
        if self.pool is not None and not self.report["pool_failure"] and request.ready is None:
            try:
                return self.pool.submit(_plan_in_worker, request)
            except (BrokenProcessPool, OSError, MemoryError) as exc:
                self.report["pool_failure"] = type(exc).__name__
        return None

    def _result(self, request, future):
        # Only our own spawned workers produce this transient pickle stream.
        # No customer/persistent pickle is loaded, and content errors propagate.
        payload = None
        if future is not None:
            try:
                payload = future.result()
            except (BrokenProcessPool, MemoryError) as exc:
                self.report["pool_failure"] = type(exc).__name__
            if self.snapshot is not None:
                self.snapshot.verify()
        if payload is not None:
            result = pickle.loads(payload)
            self.report["parallel_parents"] += 1
        else:
            if future is not None:
                self.report["exact_owner_replans"] += 1
            result = plan_request(request, self.index)
            self.report["serial_parents"] += 1
        return result

    def ordered(self, requests):
        """Compatibility iterator for consumers that need immediate FIFO order."""
        pending = deque(); requests = iter(requests); exhausted = False
        limit = max(1, 2*self.budget.planner_workers)
        while pending or not exhausted:
            while not exhausted and len(pending) < limit:
                try:
                    request = next(requests)
                except StopIteration:
                    exhausted = True
                    break
                pending.append((request, self._submit(request)))
            if pending:
                request, future = pending.popleft()
                yield request, self._result(request, future)

    def completed(self, requests):
        """Bounded completion-order whole-parent plans with original ordinals.

        This is for consumers that restore final task/fallback order themselves.
        A parent still finishes its complete regional/native decision before any
        of its windows can map; failures retain the same exact-owner replan.
        """
        pending = {}; requests = enumerate(requests); exhausted = False
        limit = max(1, self.budget.planner_workers * (1 if self.slots else 2))
        while pending or not exhausted:
            while not exhausted and len(pending) < limit:
                if self.slots:
                    # Prefer an already prepared parent to more prefetch.
                    if any(f is None or f.done() for _, f in pending.values()):
                        break
                    self.slots.room()
                try:
                    ordinal, request = next(requests)
                except StopIteration:
                    exhausted = True
                    break
                future = self._submit(request)
                pending[ordinal] = (request, future)
                if self.slots and future is not None:
                    self.slots.plans.add(future)
            if not pending:
                continue
            ready = [ordinal for ordinal, (request, future) in pending.items()
                     if (future is not None and future.done())
                     or (future is None and request.ready is not None)]
            if not ready:
                ready = [ordinal for ordinal, (_request, future) in pending.items() if future is None]
            if not ready:
                wait([future for _request, future in pending.values()], return_when=FIRST_COMPLETED)
                ready = [ordinal for ordinal, (_request, future) in pending.items() if future.done()]
            ordinal = min(ready)
            request, future = pending.pop(ordinal)
            if self.slots:
                self.slots.room()  # the owner may have to replan this parent itself
            yield ordinal, request, self._result(request, future)
