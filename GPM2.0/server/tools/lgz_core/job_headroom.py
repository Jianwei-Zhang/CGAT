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
    grant, *, proc=Path("/proc"), clock=None, env=None, legacy_pricing=False, on_unavailable=None
):
    """Return a fresh sample or None; optionally send the refusal reason to a callback.

    The scheduler grant has no timestamp here: the caller owns its refresh.
    The four-second deadline applies to the whole local observation, including a rescan.
    Invalid explicit declarations still raise rather than falling back.
    """
    def unavailable(reason):
        if on_unavailable is not None:
            on_unavailable(reason)
        return None

    clock = clock or time.monotonic
    started = clock()
    env = os.environ if env is None else env
    room, source, scheduler_limit = grant
    declared, origin = scope.declared_cap(env, proc)
    if source == origin and declared is not None:
        # This is a locally derived sample, not an independent scheduler brake.
        room, scheduler_limit = None, None
    if scheduler_limit is not None and source != "donau":
        return unavailable("scheduler limit from non-Donau source")
    if source == "launcher":  # additional room only, no allocation identity
        return unavailable("launcher room has no allocation identity")
    stage = "memory membership"
    try:
        try:
            members = list(scope.memberships(proc / "self/cgroup"))
        except FileNotFoundError:
            members = []
        # On hybrid hosts v1 owns memory if explicitly mounted for memory.
        explicit_memory = [entry for entry in members if not entry[0]]
        ((v2, member),) = explicit_memory or members or [(False, "")]
        donau = resources._donau_job_id(proc)
        if source == "donau" and not donau:
            return unavailable("missing or ambiguous Donau job identity")
        if source == "donau" and not scheduler_limit:
            return unavailable("missing Donau scheduler allocation")
        if donau and source != "donau" and not declared:
            return unavailable("Donau job without verified allocation")
        job_scope = None
        if donau:
            m = re.match(
                rf"(/batch/container_{donau}_rg0_[A-Za-z0-9_]+)(?:/|$)", member
            )
            if not m:
                return unavailable("memory membership does not match Donau job")
            job_scope = Path(m[1])
        elif env.get("SLURM_JOB_ID"):
            m = re.search(rf"/job[_-]{re.escape(env['SLURM_JOB_ID'])}(?:/|$)", member)
            if m:
                job_scope = Path(member[: m.end()])
        elif env.get("LSB_JOBID"):
            jid = re.escape(env["LSB_JOBID"])
            m = re.search(rf"/(?:lsf/[^/]+/)?job[._-]{jid}(?:\.[^/]+)?(?:/|$)", member)
            if m:
                job_scope = Path(member[: m.end()])
        elif env.get("PBS_JOBID"):
            full = re.escape(env["PBS_JOBID"])
            num = re.escape(env["PBS_JOBID"].split(".", 1)[0])
            m = re.search(
                rf"(?:/pbs_jobs\.service/jobid/(?:{full}|{num})|/pbspro\.jobs/(?:{full}|{num})|/job[._-](?:{full}|{num}))(?:/|$)",
                member,
            )
            if m:
                job_scope = Path(member[: m.end()])
        elif env.get("JOB_ID"):
            jid = re.escape(env["JOB_ID"])
            m = re.search(rf"(?:/sge/[^/]+/{jid}(?:\.[^/]+)?|/job[._-]{jid}(?:\.[^/]+)?)(?:/|$)", member)
            if m:
                job_scope = Path(member[: m.end()])
        rows = []
        stage = "memory hierarchy"
        mounts = list(scope.mount_scope(proc, v2, member)) if member else []
        if len(mounts) > 1:
            return unavailable("ambiguous memory mounts")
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
            return unavailable("no finite allocation")
        limit = min(caps)
        host = host_available()
        if host is None:
            return unavailable("host MemAvailable unavailable")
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
            return unavailable("job cgroup limit differs from scheduler allocation")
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
                return unavailable("memory owner does not match Donau allocation")
            own = min(
                left, max(0, limit - used)
            )  # independently live even if the scheduler room is stale
            stage = "memory event counters"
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
            stage = "process RSS scan"
            # A fully vanished PID is already skipped by process_rss. A PID
            # exiting between reads can instead leave short or missing
            # records. Never skip a still-visible PID or use the partial sum:
            # discard it and repeat the complete identity-checked scan at most once.
            for attempt in range(2):
                try:
                    used = scope.process_rss(
                        proc, member, scope=job_scope, charge_swap=legacy_pricing or scoped
                    )
                    break
                except (ProcessLookupError, FileNotFoundError, IndexError, ValueError) as exc:
                    # process_rss wraps a missing file on a still-visible PID in
                    # ValueError. Other ValueErrors (migration, identity or bad
                    # counters) are not evidence of exit; refuse immediately.
                    if isinstance(exc, ValueError) and not isinstance(
                        exc.__context__, (FileNotFoundError, ProcessLookupError)
                    ):
                        raise
                    if attempt:
                        raise
                    if clock() - started >= 4:
                        return unavailable(f"process RSS scan: deadline before rescan: {exc}")
            own, alarms = max(0, limit - used), 0
            cls = JobProcSample if scoped else ProcSample
        if clock() - started > 4:
            return unavailable("sample exceeded four-second deadline")
        return cls(started, limit, own, min(bound, own), host, alarms, member)
    except (OSError, ValueError, KeyError, IndexError) as exc:
        return unavailable(f"{stage}: {type(exc).__name__}: {exc}")
