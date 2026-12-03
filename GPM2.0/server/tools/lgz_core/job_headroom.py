"""Live additional job bytes, not the job allocation or the node's free RAM."""
import json
import os
from pathlib import Path
import subprocess
from typing import NamedTuple

from . import q0_regional_execution as resources

# Unknown is provisional. Do not query the scheduler on every partition.
RETRY_SECONDS = 30


def _scheduler_sample():
    probe = os.environ.get('GPM_JOB_MEMORY_PROBE')
    try:
        if probe and os.path.isabs(probe):
            raw = subprocess.check_output([probe], timeout=5, stderr=subprocess.DEVNULL).strip()
            if raw.isdigit() and len(raw) <= 20:
                return int(raw), 'launcher', None
        else:
            job_id = resources._donau_job_id(Path('/proc'))
            if job_id:
                raw = subprocess.check_output(['djob', '-ll', '-J', job_id], timeout=5, stderr=subprocess.DEVNULL)
                job, = json.loads(raw)['data']['successData']
                _, limit = resources.checked_job_allocation(job)
                usage, = job['resGroups'][0]['nodeResUsages']
                used = int(usage['memReal'])
                if used > 0 and usage['execNode'] == job['taskExecNodes']:
                    return max(0, limit - (used << 20)), 'donau', limit
    except (OSError, TypeError, ValueError, KeyError, subprocess.SubprocessError):
        pass
    return None, 'launcher_unavailable' if probe else 'scheduler_unavailable', None


def scheduler_headroom(*, include_limit=False):
    row = _scheduler_sample()
    return row if include_limit else row[:2]


class Sample(NamedTuple):
    # Cgroup ancestors and host RAM may be shared. Only the verified scheduler
    # or launcher signal is eligible for attributing growth to this job.
    bound: int | None
    source: str
    host: int | None
    own: int | None
    own_source: str
    # Verified total allocation, not additional available bytes.
    limit: int | None = None

    def effective(self):
        if self.bound is not None and self.host is not None and self.host < self.bound:
            return self.host, 'host_cap'
        return self.bound, self.source


def sample(envelopes, reason):
    limits = [(r['available_bytes'], r['source']) for r in envelopes]
    room, source, *limit = scheduler_headroom(include_limit=True)
    if room is not None:
        limits.append((room, source))
    bound, kind = min(limits) if limits else (None, source if source == 'launcher_unavailable' else reason or source)
    return Sample(bound, kind, host_available(), room, source, limit[0] if limit else None)


def live_headroom(envelopes, reason):
    return sample(envelopes, reason).effective()


def host_available():
    try:
        for line in Path('/proc/meminfo').read_text().splitlines():
            if line.startswith('MemAvailable:'):
                return int(line.split()[1]) * 1024
    except (OSError, ValueError, IndexError):
        pass
    return None


class FastSample(NamedTuple):
    at: float
    limit: int
    own: int
    bound: int
    host: int
    events: int
    membership: str


def fast_job_sample(grant, *, proc=Path("/proc"), clock=None):
    """Read only a controller explicitly rooted in this verified Donau allocation.

    A finite shared ancestor is a brake, never evidence to evict. A namespaced
    root with no verifiable job identity, hidden counters or stale grant declines.
    """
    import re
    import time

    clock = clock or time.monotonic
    started = clock()
    room, source, limit = grant
    if source != "donau" or room is None or not limit:
        return None
    try:
        job = resources._donau_job_id(proc)
        found = []
        for line in (proc / "self/cgroup").read_text().splitlines():
            _, controllers, member = line.split(":", 2)
            if controllers and "memory" not in controllers.split(","):
                continue
            match = re.fullmatch(rf"(/batch/container_{job}_rg0_[A-Za-z0-9_]+)(?:/[\w.-]+)*", member)
            if not job or not match or ".." in Path(member).parts:
                continue
            owner = Path(match[1])
            v2 = not controllers
            for line in (proc / "self/mountinfo").read_text().splitlines():
                left, right = line.split(" - ", 1)
                fs, _, opts = right.split()[:3]
                if not (
                    (v2 and fs == "cgroup2") or (not v2 and fs == "cgroup" and "memory" in opts.split(","))
                ):
                    continue
                root, mount = map(Path, left.split()[3:5])
                directory = mount / Path(member).relative_to(root)
                jobdir = mount / owner.relative_to(root)

                def number(p):
                    value = p.read_text().strip()
                    if value == "max":
                        return 1 << 63
                    if not value.isascii() or not value.isdigit():
                        raise ValueError(value)
                    return int(value)

                own = None
                bound = room
                events = 0
                while True:
                    lim = directory / ("memory.max" if v2 else "memory.limit_in_bytes")
                    if lim.is_file():
                        maximum = number(lim)
                        used = number(directory / ("memory.current" if v2 else "memory.usage_in_bytes"))
                        left = max(0, maximum - used)
                        if v2:
                            # Swap is a distinct resource, not additive RAM headroom. Decline active swap.
                            swap = directory / "memory.swap.current"
                            swap_max = directory / "memory.swap.max"
                            if swap_max.exists():
                                number(swap_max)  # a distinct bound, not available RAM
                            if (swap_max.exists() and not swap.exists()) or (swap.exists() and number(swap)):
                                return None
                        else:
                            combined = directory / "memory.memsw.limit_in_bytes"
                            if combined.exists():
                                left = min(
                                    left,
                                    max(
                                        0,
                                        number(combined) - number(directory / "memory.memsw.usage_in_bytes"),
                                    ),
                                )
                        bound = min(bound, left)
                        if directory == jobdir:
                            if maximum != limit:
                                return None
                            own = min(room, left)
                            if v2:
                                event = dict(
                                    r.split() for r in (directory / "memory.events").read_text().splitlines()
                                )
                                events = sum(int(event[k]) for k in ("max", "oom", "oom_kill"))
                            else:
                                events = number(directory / "memory.failcnt")
                    elif directory != mount or directory == jobdir:
                        return None
                    if directory == mount:
                        break
                    directory = directory.parent
                host = host_available()
                if own is not None and host is not None and clock() - started <= 4:
                    found.append(FastSample(started, limit, own, bound, host, events, member))
        return found[0] if len(found) == 1 else None
    except (OSError, ValueError, KeyError, IndexError):
        return None
