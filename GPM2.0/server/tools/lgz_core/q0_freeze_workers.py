"""Step 20 CPU scheduling. Workers inherit a read-only round; only keys cross the queue."""
from collections import deque
from concurrent.futures import FIRST_COMPLETED, ProcessPoolExecutor, ThreadPoolExecutor, wait
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from itertools import islice
import multiprocessing
import os
from pathlib import Path
import sys
import time

from . import job_headroom, q0_regional_execution as resources

try:
    from long_cigar_recovery.ordinary_resource_grant import cgroup_envelopes
except ModuleNotFoundError:
    from ..long_cigar_recovery.ordinary_resource_grant import cgroup_envelopes


current = ContextVar("q0_freeze_workers", default=None)


def _owner_memory():
    values = {row.split()[0]: int(row.split()[1]) * 1024
              for row in Path('/proc/self/status').read_text().splitlines()
              if row.startswith(('VmRSS:', 'VmSwap:'))}
    return values['VmRSS:'], values.get('VmSwap:', 0)


def fork_lanes(cpu, room, rss, swap, immutable_bytes, scratch_bytes=0):
    # Before fork an immutable Python string is still reported as private RSS.
    # Discount only its known payload, not all anonymous pages. Charge everything
    # else (including Python objects, geometry and COW) once per additional lane.
    shared = max(0, immutable_bytes - swap)
    reserve = max(512 << 20, rss - shared, scratch_bytes)
    return min(cpu, 1 + max(0, room) * 7 // (10 * reserve)), reserve


def _single_task_owner():
    # A joined reporter or executor thread can remain in /proc until its
    # kernel teardown finishes. Retry briefly; never fork on a timeout.
    for attempt in range(6):
        if len(os.listdir('/proc/self/task')) == 1:
            return True
        if attempt < 5:
            time.sleep(0.005)
    return False


def _initialize(evaluate):
    global _evaluate
    _evaluate = evaluate


def _run(key):
    return _evaluate(key)


class FreezeWorkers:
    def __init__(self, threads):
        self.threads = threads
        self.limit = None
        self.discovered = False
        self.immutable_bytes = self.scratch_bytes = 0
        self.memory_reason = ''

    def lanes(self, count):
        self.memory_reason = 'serial'
        if min(count, self.threads) < 2 or sys.platform != 'linux':
            return 1
        if not self.discovered:
            self.limit = resources.execution_memory_limit(self.threads, discover=True)
            self.in_job = resources._donau_job_id(Path('/proc')) is not None or any(
                k in os.environ for k in ('CCS_JOB_ID', 'GPM_JOB_MEMORY_PROBE', 'SLURM_JOB_ID', 'LSB_JOBID', 'PBS_JOBID', 'JOB_ID'))
            self.discovered = True
        cpu = min(count, self.threads, len(os.sched_getaffinity(0)))
        envelopes, reason = cgroup_envelopes()
        rss, swap = _owner_memory()
        room, source = job_headroom.live_headroom(envelopes, reason)
        if room is None and not self.in_job:
            room = job_headroom.host_available()
            source = 'host'
        if room is None:
            self.memory_reason = 'unknown_headroom'
            return 1
        if self.limit is not None:
            room = min(room, max(0, self.limit - rss))
        lanes, reserve = fork_lanes(cpu, room, rss, swap, self.immutable_bytes, self.scratch_bytes)
        self.memory_reason = f'memory_source={source} headroom_mib={room >> 20} worker_reserve_mib={reserve >> 20}'
        return lanes

    def completed_batches(self, keys, evaluate, log, label, *, fork_window=nullcontext):
        """Reduce independent batches as they finish, with one in flight per lane."""
        lanes = self.lanes(len(keys))
        it = iter(keys)
        if self.memory_reason == 'unknown_headroom':
            log(f"{label}: parts={len(keys)} cpu_budget={self.threads} lanes=1 unknown_headroom; will retry")
            retry_at = time.monotonic() + job_headroom.RETRY_SECONDS
            for index, key in enumerate(it, 1):
                yield key, evaluate(key)
                if len(keys) - index > 1 and time.monotonic() >= retry_at:
                    lanes = self.lanes(len(keys) - index)
                    if self.memory_reason != 'unknown_headroom':
                        break
                    retry_at = time.monotonic() + job_headroom.RETRY_SECONDS
            else:
                return
        pool = None
        in_flight = {}
        try:
            if lanes > 1:
                with fork_window():
                    if _single_task_owner():
                        pool = ProcessPoolExecutor(lanes - 1, mp_context=multiprocessing.get_context('fork'),
                                                   initializer=_initialize, initargs=(evaluate,))
                        for key in islice(it, lanes - 1):
                            in_flight[pool.submit(_run, key)] = (key, pool, _run)
            log(f"{label}: parts={len(keys)} cpu_budget={self.threads} lanes={lanes if pool else 1} "
                f"{self.memory_reason if pool or lanes == 1 else 'multithreaded_owner'}")
            if pool is None:
                for key in it:
                    yield key, evaluate(key)
                return
            # Fork before starting this thread. The owner contributes one compute
            # lane while its main thread dispatches and reduces ready batches.
            with ThreadPoolExecutor(1) as owner:
                key = next(it)
                in_flight[owner.submit(evaluate, key)] = (key, owner, evaluate)
                while in_flight:
                    ready, _ = wait(in_flight, return_when=FIRST_COMPLETED)
                    for future in ready:
                        key, executor, run = in_flight.pop(future)
                        result = future.result()
                        for following in it:
                            in_flight[executor.submit(run, following)] = (following, executor, run)
                            break
                        yield key, result
        finally:
            if pool is not None:
                pool.shutdown(wait=True, cancel_futures=True)

    def ordered(self, keys, evaluate, log, label, *, fork_window=nullcontext):
        lanes = self.lanes(len(keys))
        it = iter(enumerate(keys))
        if self.memory_reason == 'unknown_headroom':
            log(f"{label}: parts={len(keys)} cpu_budget={self.threads} lanes=1 unknown_headroom; will retry")
            retry_at = time.monotonic() + job_headroom.RETRY_SECONDS
            for index, key in it:
                yield evaluate(key)
                remaining = len(keys) - index - 1
                if remaining > 1 and time.monotonic() >= retry_at:
                    lanes = self.lanes(remaining)
                    if self.memory_reason != 'unknown_headroom':
                        break
                    retry_at = time.monotonic() + job_headroom.RETRY_SECONDS
            else:
                return
        # The owner consumes and reduces results, and takes a share of the CPU
        # work itself. This leaves at most -t - 1 additional compute processes.
        def submit(item):
            i, key = item
            return (key, None if i % lanes == lanes - 1 else pool.submit(_run, key))

        def receive(item):
            key, future = item
            return evaluate(key) if future is None else future.result()

        pool = None
        try:
            if lanes > 1:
                with fork_window():
                    # Never fork a multi-threaded owner. ProcessPoolExecutor with
                    # the fork context launches all workers at its first submit.
                    if _single_task_owner():
                        pool = ProcessPoolExecutor(lanes - 1, mp_context=multiprocessing.get_context('fork'),
                                                   initializer=_initialize, initargs=(evaluate,))
                        pending = deque(map(submit, islice(it, 2 * lanes)))
            log(
                f"{label}: parts={len(keys)} cpu_budget={self.threads} "
                f"lanes={lanes if pool else 1} {self.memory_reason if pool or lanes == 1 else 'multithreaded_owner'}"
            )
            if pool is None:
                yield from (evaluate(key) for _, key in it)
            else:
                for item in it:
                    result = receive(pending.popleft())
                    pending.append(submit(item))
                    yield result
                for item in pending:
                    yield receive(item)
        finally:
            if pool is not None:
                pool.shutdown(wait=True, cancel_futures=True)


@contextmanager
def scheduling(threads):
    scheduler = FreezeWorkers(threads)
    token = current.set(scheduler)
    try:
        yield scheduler
    finally:
        current.reset(token)
