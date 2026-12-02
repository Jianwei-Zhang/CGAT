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
