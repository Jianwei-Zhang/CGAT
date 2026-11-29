"""Step 20 CPU scheduling. Workers inherit a read-only round; only keys cross the queue."""
from collections import deque
from concurrent.futures import ProcessPoolExecutor
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from itertools import islice
import multiprocessing
import os
from pathlib import Path
import sys

from . import q0_regional_execution as resources

current = ContextVar("q0_freeze_workers", default=None)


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

    def lanes(self, count):
        if min(count, self.threads) < 2 or sys.platform != 'linux':
            return 1
        if not self.discovered:
            self.limit = resources.execution_memory_limit(self.threads, discover=True)
            # A normal Linux workstation need not have a finite cgroup limit.
            # Do not substitute node RAM for an unknown scheduler allocation.
            if self.limit is None and resources._donau_job_id(Path('/proc')) is None and not any(
                    k in os.environ for k in ('SLURM_JOB_ID', 'LSB_JOBID', 'PBS_JOBID', 'JOB_ID')):
                for line in Path('/proc/meminfo').read_text().splitlines():
                    if line.startswith('MemAvailable:'):
                        self.limit = int(line.split()[1]) * 1024
                        break
            self.discovered = True
        if not self.limit:
            return 1
        # Fork shares sequences and alignment rows. Allow for private caches,
        # temporary geometry and COW by reserving a whole owner peak per worker.
        peak = max(resources.resource.getrusage(resources.resource.RUSAGE_SELF).ru_maxrss * 1024, 64 << 20)
        return max(1, min(count, self.threads, len(os.sched_getaffinity(0)), self.limit // peak - 1))

    def ordered(self, keys, evaluate, log, label, *, fork_window=nullcontext):
        lanes = self.lanes(len(keys))
        it = iter(enumerate(keys))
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
                    if len(os.listdir('/proc/self/task')) == 1:
                        pool = ProcessPoolExecutor(lanes - 1, mp_context=multiprocessing.get_context('fork'),
                                                   initializer=_initialize, initargs=(evaluate,))
                        pending = deque(map(submit, islice(it, 2 * lanes)))
            log(f"{label}: parts={len(keys)} cpu_budget={self.threads} lanes={lanes if pool else 1}")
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
