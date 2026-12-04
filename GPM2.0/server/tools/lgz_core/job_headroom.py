"""Live additional job bytes, not the job allocation or the node's free RAM."""

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import time
from typing import NamedTuple

from . import memory_scope as scope
from . import q0_regional_execution as resources

# Unknown is provisional. Do not query the scheduler on every partition.
RETRY_SECONDS = 30


def _scheduler_sample():
    probe = os.environ.get("GPM_JOB_MEMORY_PROBE")
    try:
        if probe and os.path.isabs(probe):
            raw = subprocess.check_output(
                [probe], timeout=5, stderr=subprocess.DEVNULL
            ).strip()
            if raw.isdigit() and len(raw) <= 20:
                return int(raw), "launcher", None
        else:
            job_id = resources._donau_job_id(Path("/proc"))
            if job_id:
                cli_home = os.environ.get("CCS_CLI_HOME") or os.environ.get("CCSCHEDULER_CLI_HOME") or ""
                djob_bin = shutil.which("djob") or next(
                    (
                        p
                        for p in (
                            os.path.join(cli_home, "bin/djob") if cli_home else "",
                            "/opt/batch/cli/bin/djob",
                            "/opt/donau/cli/bin/djob",
                            "/usr/local/bin/djob",
                        )
                        if p and os.path.isfile(p)
                    ),
                    "djob",
                )
                raw = subprocess.check_output(
                    [djob_bin, "-ll", "-J", job_id], timeout=5, stderr=subprocess.DEVNULL
                )
                (job,) = json.loads(raw)["data"]["successData"]
                _, limit = resources.checked_job_allocation(job)
                usages = job["resGroups"][0].get("nodeResUsages", [])
                if not usages:  # verified allocation, no telemetry yet
                    return None, "donau", limit
                (usage,) = usages
                used = int(usage["memReal"])
                if used == 0 and usage["execNode"] == job["taskExecNodes"]:
                    return None, "donau", limit
                if used > 0 and usage["execNode"] == job["taskExecNodes"]:
                    return max(0, limit - (used << 20)), "donau", limit
    except (OSError, TypeError, ValueError, KeyError, subprocess.SubprocessError):
        pass
    return None, "launcher_unavailable" if probe else "scheduler_unavailable", None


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
            return self.host, "host_cap"
        return self.bound, self.source


def sample(envelopes, reason):
    limits = [(r["available_bytes"], r["source"]) for r in envelopes]
    room, source, *limit = scheduler_headroom(include_limit=True)
    if room is not None:
        limits.append((room, source))
    cap, origin = scope.declared_cap(os.environ, Path("/proc"))
    if cap is not None:
        # A declaration is never additional room. Price it against live usage
        # even in legacy mode so an explicit cap cannot be bypassed on fallback.
        measured = fast_job_sample(
            (room, source, limit[0] if limit else None), legacy_pricing=True
        )
        if measured is None:
            raise ValueError("cannot meter declared job memory cap")
        limits.append((measured.bound, origin))
        if source != "donau":
            room, source, limit = measured.own, origin, [measured.limit]
    bound, kind = (
        min(limits)
        if limits
        else (None, source if source == "launcher_unavailable" else reason or source)
    )
    return Sample(
        bound, kind, host_available(), room, source, limit[0] if limit else None
    )


def live_headroom(envelopes, reason):
    return sample(envelopes, reason).effective()


def host_available():
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            if line.startswith("MemAvailable:"):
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


class AdmissionSample(FastSample):
    """An allocation estimate/shared scope, never proof for signaling a child."""


class ProcSample(AdmissionSample):
    """Process RSS, not kernel-accounted job usage."""


class JobProcSample(ProcSample):
    """Dedicated job-scope RSS + swap; eligible for quantile admission with page-cache margin."""


def fast_job_sample(
    grant, *, proc=Path("/proc"), clock=None, env=None, legacy_pricing=False
):
    clock = clock or time.monotonic
    started = clock()
    env = os.environ if env is None else env
    room, source, scheduler_limit = grant
    declared, origin = scope.declared_cap(env, proc)
    if source == origin and declared is not None:
        # This is a locally derived sample, not an independent scheduler brake.
        room, scheduler_limit = None, None
    if scheduler_limit is not None and source != "donau":
        return None
    if source == "launcher":  # additional room only, no allocation identity
        return None
    try:
        try:
            members = list(scope.memberships(proc / "self/cgroup"))
        except FileNotFoundError:
            members = []
        # On hybrid hosts v1 owns memory if explicitly mounted for memory.
        explicit_memory = [entry for entry in members if not entry[0]]
        ((v2, member),) = explicit_memory or members or [(False, "")]
        donau = resources._donau_job_id(proc)
        if source == "donau" and (not donau or not scheduler_limit):
            return None
        if donau and source != "donau" and not declared:
            return None
        job_scope = None
        if donau:
            m = re.match(
                rf"(/batch/container_{donau}_rg0_[A-Za-z0-9_]+)(?:/|$)", member
            )
            if not m:
                return None
            job_scope = Path(m[1])
        elif env.get("SLURM_JOB_ID"):
            m = re.search(rf"/job[_-]{re.escape(env['SLURM_JOB_ID'])}(?:/|$)", member)
            if m:
                job_scope = Path(member[: m.end()])
        rows = []
        mounts = list(scope.mount_scope(proc, v2, member)) if member else []
        if len(mounts) > 1:
            return None
        if mounts:
            mount, leaf, root = mounts[0]
            try:
                rows = scope.hierarchy(mount, leaf, v2, charge_swap=legacy_pricing)
            except (FileNotFoundError, PermissionError):
                pass
        caps = [v for v in (declared, scheduler_limit) if v]
        finite = [row for row in rows if row[1] < scope.UNLIMITED]
        caps.extend(row[1] for row in finite)
        if not caps:
            return None
        limit = min(caps)
        host = host_available()
        if host is None:
            return None
        bound = min(
            [limit, *(r[3] for r in rows), *([room] if room is not None else [])]
        )
        owned = next(
            (
                r
                for r in finite
                if job_scope
                and job_scope.is_relative_to(root)
                and r[0] == mount / job_scope.relative_to(root)
            ),
            None,
        )
        if owned and donau and scheduler_limit and owned[1] != scheduler_limit:
            return None  # inconsistent allocation, even if usage is unreadable
        if (
            finite
            and all(r[2] is not None for r in finite)
            and (owned or not job_scope)
        ):
            owner = owned or finite[0]
            directory, maximum, used, left = owner
            if donau and (
                not job_scope.is_relative_to(root)
                or directory != mount / job_scope.relative_to(root)
                or (scheduler_limit and maximum != scheduler_limit)
            ):
                return None
            own = min(
                left, max(0, limit - used)
            )  # independently live even if the scheduler room is stale
            if v2:
                events = dict(
                    row.split()
                    for row in (directory / "memory.events").read_text().splitlines()
                )
                alarms = sum(int(events[k]) for k in ("max", "oom", "oom_kill"))
            else:
                alarms = scope.counter(directory / "memory.failcnt")
            cls = (
                FastSample
                if not legacy_pricing
                and owned
                and (not declared or declared >= maximum)
                else AdmissionSample
            )
        else:
            scoped = job_scope is not None and not legacy_pricing
            used = scope.process_rss(
                proc, member, scope=job_scope, charge_swap=legacy_pricing or scoped
            )
            own, alarms = max(0, limit - used), 0
            cls = JobProcSample if scoped else ProcSample
        if clock() - started > 4:
            return None
        return cls(started, limit, own, min(bound, own), host, alarms, member)
    except (OSError, ValueError, KeyError, IndexError):
        return None
