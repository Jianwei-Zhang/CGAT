"""Run independent, single-query display mappings under one CPU and memory budget."""
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
import os
from pathlib import Path
import time
import sys

try:
    from lgz_core import job_headroom
    from long_cigar_recovery.ordinary_resource_grant import cgroup_envelopes
except ModuleNotFoundError:
    from .lgz_core import job_headroom
    from .long_cigar_recovery.ordinary_resource_grant import cgroup_envelopes


def available_room():
    room, source = job_headroom.live_headroom(*cgroup_envelopes())
    if room is None and not any(k in os.environ for k in (
        'CCS_JOB_ID', 'GPM_JOB_MEMORY_PROBE', 'SLURM_JOB_ID', 'LSB_JOBID', 'PBS_JOBID', 'JOB_ID',
    )) and job_headroom.resources._donau_job_id(Path('/proc')) is None:
        return job_headroom.host_available(), 'host'
    return room, source


def reservation(query_bases, target_bases):
    # Admission estimate, not an RSS limit. A 68 Mb single query against 72 Mb
    # peaked near 7 GiB on ZS11. Account for chaining/DP and indexing separately.
    return (512 << 20) + 128 * query_bases + 32 * target_bases


def ordered_display_map(jobs, cost, run, threads):
    """Collect completions immediately, return rows in the original publication order."""
    if not jobs:
        return []
    cpus = len(os.sched_getaffinity(0)) if hasattr(os, 'sched_getaffinity') else os.cpu_count() or 1
    cap = min(len(jobs), cpus, threads)
    room, source = available_room()
    print(f'LGZ display mappings: pairs={len(jobs)} cpu_budget={cap} memory_source={source}', file=sys.stderr, flush=True)
    results = [None] * len(jobs)
    costs = [cost(job) for job in jobs]
    pending = {}
    used = index = completed = 0
    peak = 0
    last_report = last_probe = time.monotonic()
    pool = ThreadPoolExecutor(max_workers=cap)
    try:
        while index < len(jobs) or pending:
            if room is None and time.monotonic() - last_probe >= job_headroom.RETRY_SECONDS:
                room, source = available_room()
                last_probe = time.monotonic()
            while index < len(jobs) and len(pending) < cap:
                size = costs[index]
                # Unknown room or an oversized pair: admit a single mapper, never overlap it.
                if pending and (room is None or used + size > room * 7 // 10):
                    break
                pending[pool.submit(run, jobs[index])] = index
                used += size
                index += 1
            peak = max(peak, len(pending))
            # If startup accounting was unavailable, do not wait out a long first pair
            # to discover that the remaining CPU/memory slots can now be used.
            timeout = (max(0., job_headroom.RETRY_SECONDS - (time.monotonic() - last_probe))
                       if room is None and cap > 1 and index < len(jobs) else None)
            ready, _ = wait(pending, timeout=timeout, return_when=FIRST_COMPLETED)
            for future in ready:
                i = pending.pop(future)
                results[i] = future.result()
                used -= costs[i]
                completed += 1
            if completed == len(jobs) or time.monotonic() - last_report >= 30:
                print(f'LGZ display mappings: completed={completed}/{len(jobs)} '
                      f'active={len(pending)} peak_pairs={peak} memory_source={source}', file=sys.stderr, flush=True)
                last_report = time.monotonic()
    finally:
        pool.shutdown(wait=True, cancel_futures=True)
    return results
