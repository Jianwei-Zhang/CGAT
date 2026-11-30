"""Live additional job bytes, not the job allocation or the node's free RAM."""
import json
import os
from pathlib import Path
import subprocess

from . import q0_regional_execution as resources

# Unknown is provisional. Do not query the scheduler on every partition.
RETRY_SECONDS = 30


def scheduler_headroom():
    probe = os.environ.get('GPM_JOB_MEMORY_PROBE')
    try:
        if probe and os.path.isabs(probe):
            raw = subprocess.check_output([probe], timeout=5, stderr=subprocess.DEVNULL).strip()
            if raw.isdigit() and len(raw) <= 20:
                return int(raw), 'launcher'
        else:
            job_id = resources._donau_job_id(Path('/proc'))
            if job_id:
                raw = subprocess.check_output(['djob', '-ll', '-J', job_id], timeout=5, stderr=subprocess.DEVNULL)
                job, = json.loads(raw)['data']['successData']
                _, limit = resources.checked_job_allocation(job)
                usage, = job['resGroups'][0]['nodeResUsages']
                used = int(usage['memReal'])
                if used > 0 and usage['execNode'] == job['taskExecNodes']:
                    return max(0, limit - (used << 20)), 'donau'
    except (OSError, TypeError, ValueError, KeyError, subprocess.SubprocessError):
        pass
    return None, 'launcher_unavailable' if probe else 'scheduler_unavailable'


def live_headroom(envelopes, reason):
    limits = [(r['available_bytes'], r['source']) for r in envelopes]
    room, source = scheduler_headroom()
    if room is not None:
        limits.append((room, source))
    if not limits:
        return None, source if source == 'launcher_unavailable' else reason or source
    host = host_available()
    if host is not None:
        limits.append((host, 'host_cap'))
    return min(limits)


def host_available():
    try:
        for line in Path('/proc/meminfo').read_text().splitlines():
            if line.startswith('MemAvailable:'):
                return int(line.split()[1]) * 1024
    except (OSError, ValueError, IndexError):
        pass
    return None
