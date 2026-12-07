"""Node-local, pre-exec reservations. This module never spawns or signals a task."""
from __future__ import annotations

from dataclasses import astuple, dataclass
import math
import os
from pathlib import Path
import sys
import subprocess
import threading
import time
from uuid import uuid4

if __package__:
    from .lgz_core import job_headroom, memory_scope
else:
    try:
        from lgz_core import job_headroom, memory_scope
    except ModuleNotFoundError as e:
        if e.name != 'lgz_core':
            raise
        from server.tools.lgz_core import job_headroom, memory_scope

__all__ = ['ResourceRequest', 'ResourceGrant', 'ResourceLedger', 'Observation', 'discover_sample',
           'default_hifiasm_peak_bytes', 'default_minimap2_peak_bytes']

GIB = 1 << 30
SAMPLE_TTL = 5.0
START_TTL = 30.0
MAX_BYPASS = 3
AGE_BARRIER = 5.0
PENDING_TTL = 60.0


def _integer(n, minimum=0):
    if type(n) is not int or n < minimum:
        raise ValueError(f"expected integer >= {minimum}")
    return n


def default_hifiasm_peak_bytes(input_bytes):
    """Planning envelope: 16 GiB startup PLUS 12x uncompressed input bytes.

    Not a biological upper bound. Increase for a higher known cohort peak or
    qualify the workload in isolation; never price a burst from current RSS.
    """
    return 16 * GIB + 12 * _integer(input_bytes)


def default_minimap2_peak_bytes(index_bytes):
    """Budget 2 GiB workspace plus 4x the *resident index* estimate, not -I.

    Increase for large query batches, thread-local buffers and pipeline helpers.
    """
    return 2 * GIB + 4 * _integer(index_bytes)


@dataclass(frozen=True)
class ResourceRequest:
    """Atomic whole-stage request. peak_bytes is a configured upper envelope
    including pre-exec/startup bursts, not an estimate of current live RSS.
    """
    scope: str
    attempt: str
    stage: str
    min_cpu: int
    desired_cpu: int
    peak_bytes: int
    scratch_bytes: int = 0
    io_class: str = 'default'
    retry_class: str = 'non_evictable'

    def __post_init__(self):
        for s in (self.scope, self.attempt, self.stage, self.io_class, self.retry_class):
            if not isinstance(s, str) or not s.strip() or len(s) > 512:
                raise ValueError('invalid task label')
        _integer(self.desired_cpu, _integer(self.min_cpu, 1))
        _integer(self.peak_bytes, 1)
        _integer(self.scratch_bytes)

    @property
    def key(self):
        return self.scope, self.attempt, self.stage


@dataclass(frozen=True)
class ResourceGrant:
    lease_id: str
    cpu: int
    peak_bytes: int
    epoch: int
    source: str
    headroom_bytes: int


@dataclass(frozen=True)
class Observation:
    """Optional same-sample, same-accounting-domain attribution by lease UUID.

    Supply accounted_live ONLY for disjoint trees already charged in every
    limiting live bound. An RSS sum is not proof of kernel-accounted bytes.
    """
    sample: job_headroom.FastSample
    accounted_live: dict[str, int] | None = None
    # An independent live byte measurement covering ALL spenders under the
    # limiting allocation, bound to this sample's scope, cap and timestamp by
    # the sampler. A tree-RSS estimate or an "exclusive" flag is not proof.
    allocation_headroom_bytes: int | None = None


def _observation(value):
    # Both documented import roots may coexist in one interpreter. Only unwrap
    # the dataclass from this source file, not an arbitrary lookalike object.
    cls = type(value)
    mod = sys.modules.get(cls.__module__)
    if (cls is Observation or (cls.__name__ == 'Observation' and
            getattr(mod, 'Observation', None) is cls and
            os.path.realpath(mod.__file__) == os.path.realpath(__file__))):
        return Observation(value.sample, value.accounted_live, value.allocation_headroom_bytes)
    return Observation(value)


def _tier(sample):
    cls = type(sample)
    name = cls.__name__
    if name in ('FastSample', 'AdmissionSample', 'ProcSample', 'JobProcSample'):
        mod = sys.modules.get(cls.__module__)
        if (getattr(mod, name, None) is cls and
                os.path.realpath(mod.__file__) == os.path.realpath(job_headroom.__file__)):
            return name
    raise ValueError('unsupported sample class')


def _cap_probe(env, cap):
    if not os.path.isabs(env.get('GPM_JOB_MEMORY_PROBE', '')):
        raise ValueError('cannot meter explicit budget without cap-aware probe')
    # The configured executable is the authority for this invocation's
    # scope and effective cap. Never price a smaller CLI cap with a probe
    # run against the parent's larger budget. Zero is a valid live bound.
    try:
        raw = subprocess.check_output([env['GPM_JOB_MEMORY_PROBE']], env=env,
                                      stderr=subprocess.DEVNULL, timeout=4).strip()
    except (OSError, subprocess.SubprocessError) as e:
        raise ValueError('configured memory probe unavailable') from e
    if not raw.isdigit() or len(raw) > 20 or int(raw) > cap:
        raise ValueError('probe room incompatible with effective budget')
    return int(raw)


def discover_sample(*, proc=Path('/proc'), memory_limit_gib=None):
    """Read-only adapter. A launcher probe returns additional bytes, not a cap.

    On macOS an explicit supervised budget requires a launcher probe metering
    *that budget*. An unmetered declaration cannot enable parallel execution.
    """
    at = time.monotonic()
    env = os.environ.copy()
    cap_var = 'GPM_JOB_MEMORY_LIMIT_BYTES'
    if memory_limit_gib is not None:
        if type(memory_limit_gib) not in (int, float) or not 0 < memory_limit_gib < (1 << 33):
            raise ValueError('invalid explicit GiB budget')
        cap = int(memory_limit_gib * GIB)
        env[cap_var] = str(min(cap, memory_scope.positive(env.get(cap_var, str(cap)))))
    if sys.platform == 'darwin':
        if cap_var not in env:
            return None
        cap = memory_scope.positive(env[cap_var])
        if cap < GIB // 4:
            raise ValueError('invalid explicit budget')
        room = _cap_probe(env, cap)
        return job_headroom.AdmissionSample(at, cap, room, room, room, 0, 'explicit_probe')
    declared, _ = memory_scope.declared_cap(env, proc)  # invalid cap is terminal
    cap_probe = bool(declared is not None and env.get('GPM_JOB_MEMORY_PROBE'))
    if cap_probe:
        # Only a probe explicitly invoked against the effective allocation can
        # price a declaration when kernel discovery cannot identify its owner.
        room = _cap_probe(dict(env, GPM_JOB_MEMORY_LIMIT_BYTES=str(declared)), declared)
        grant = (room, 'launcher', None)
    else:
        grant = job_headroom.scheduler_headroom(include_limit=True)
    room, source, scheduler_limit = grant
    if 'GPM_JOB_MEMORY_PROBE' in env and env['GPM_JOB_MEMORY_PROBE']:
        if source != 'launcher' or room is None:
            raise ValueError('configured memory probe unavailable')
    # The launcher has no allocation identity. Independently meter the local
    # allocation, then intersect it with the launcher brake (including zero).
    local = (None, 'local', None) if source == 'launcher' else grant
    sample = job_headroom.fast_job_sample(local, proc=proc, env=env)
    if sample is not None:
        if type(sample) is job_headroom.AdmissionSample and (declared is not None or scheduler_limit is not None):
            if cap_probe:
                covering_room = room
            elif scheduler_limit is not None and room is not None and 0 <= room <= scheduler_limit:
                # The verified scheduler reports both allocation and remainder
                # for the job, not just this leaf. Price a tighter declaration
                # against that job-wide charge, not against the leaf's usage.
                covering_room = max(0, min(declared or scheduler_limit, scheduler_limit) - (scheduler_limit-room))
            else:
                raise ValueError('no job-wide live charge for declared cap')
            sample = sample._replace(own=min(covering_room, sample.own), bound=min(covering_room, sample.bound))
        if type(sample) is job_headroom.JobProcSample:
            # Dedicated job RSS can price a job budget, not an unreadable
            # *shared ancestor*. Refuse ambiguous finite controller charges.
            members = list(memory_scope.memberships(proc / 'self/cgroup'))
            for v2, member in members:
                for mount, leaf, _ in memory_scope.mount_scope(proc, v2, member):
                    if any(used is None for _, _, used, _ in memory_scope.hierarchy(mount, leaf, v2)):
                        raise ValueError('unmetered limiting memory controller')
        return sample._replace(at=at, bound=min(sample.bound, room) if room is not None else sample.bound)
    if declared is not None:
        raise ValueError('cannot meter declared job memory cap')
    return None


class _DiscoveryCache:
    # Coalesce bursts of simultaneous polls; each outstanding peak is still
    # charged against this observation, which keeps its original timestamp.
    def __init__(self):
        self.until = 0
        self.sample = None

    def __call__(self):
        if time.monotonic() >= self.until:
            self.sample = discover_sample()
            self.until = time.monotonic() + 0.5
        return self.sample


@dataclass
class _Waiting:
    request: ResourceRequest
    since: float
    seen: float
    bypasses: int = 0


@dataclass
class _Lease:
    request: ResourceRequest
    grant: ResourceGrant
    identity: tuple | None = None


class ResourceLedger:
    """Single owner's serialized stage ledger. Caller verifies exit before finished.

    total_cpu is the caller's verified node-local allocation. Scope names label
    independent opaque reservations, not additional parent capacity. Scratch
    is recorded for the launcher's filesystem/quota check, not spent as RAM.
    """
    def __init__(self, total_cpu, *, sampler=None, reserve_bytes=GIB // 4,
                 cache_margin_bytes=GIB // 8, strict_cap=False):
        n = _integer(total_cpu, 1)
        self.total_cpu = min(n, len(os.sched_getaffinity(0)) if hasattr(os, 'sched_getaffinity') else os.cpu_count() or 1)
        self.sampler = sampler or _DiscoveryCache()
        self.reserve = _integer(reserve_bytes)
        self.cache = _integer(cache_margin_bytes)
        self.strict_cap = strict_cap
        self._admission = threading.Lock()
        self._lock = threading.Lock()
        self._pending = {}
        self._leases = {}
        self._cancelled = set()
        self._previous = None
        # Intentionally conservative across input sizes: until callers supply
        # qualified cohort IDs, any observed stage overrun raises its floor.
        self._peak_floors = {}
        self._pressure = False
        self._reason = 'not_sampled'
        self._source = 'unknown'
        self._epoch = 0

    def _measure(self, reading):
        try:
            obs = _observation(reading)
            s = obs.sample
            if s is None:
                return None, 'unmetered'
            if not math.isfinite(s.at) or not 0 <= time.monotonic() - s.at <= SAMPLE_TTL:
                return None, 'stale_sample'
            for n in (s.own, s.bound, s.host, s.events):
                _integer(n)
            _integer(s.limit, 1)
            room = min(s.own, s.bound, s.host, s.limit)
            # The two supported import roots can load distinct class objects.
            source = _tier(s)
            if source == 'ProcSample' and obs.allocation_headroom_bytes is None:
                return None, 'unmetered_shared_scope'
            if obs.allocation_headroom_bytes is not None:
                room = min(room, _integer(obs.allocation_headroom_bytes))
            margin = self.reserve + self.cache * (2 if source in ('JobProcSample', 'ProcSample') else 1)
            prev = self._previous
            committed = sum(v.grant.peak_bytes for v in self._leases.values())
            alarm = prev is not None and (s.membership != prev.membership or s.events != prev.events or
                                          (bool(self._leases) and prev.own - s.own > max(prev.own // 2, committed)))
            self._previous = s
            promised = accounted = 0
            for k, lease in self._leases.items():
                peak = lease.grant.peak_bytes
                live = 0
                if lease.identity and obs.accounted_live and source == 'FastSample':
                    live = _integer(obs.accounted_live.get(k, 0))
                alarm |= live > peak
                accounted += live
                promised += max(0, peak - live)
            if accounted > max(0, s.limit - s.own):
                promised = committed  # attribution cannot possibly be fully charged
            self._pressure = bool(alarm or (self._pressure and self._leases))
            self._source = source
            return (s.limit - margin, max(0, min(room - promised, s.limit - committed) - margin)), (
                'pressure' if self._pressure else None)
        except (ValueError, TypeError, KeyError, OSError, IndexError, AttributeError, OverflowError):
            return None, 'invalid_meter'

    def request(self, req: ResourceRequest):
        # Only one sampler/admitter, but cancellation, exit proof and status
        # must not wait behind a stalled launcher probe or procfs scan.
        with self._admission:
            try:
                reading = self.sampler()
            except (ValueError, TypeError, KeyError, OSError, IndexError, OverflowError):
                reading = False  # invalid, distinct from unknown/None
            return self._admit(req, reading)

    def _admit(self, req, reading, *, prepare_only=False, fair_turn_held=False):
        with self._lock:
            now = time.monotonic()
            self._pending = {k: p for k, p in self._pending.items() if now - p.seen < PENDING_TTL}
            if req.scope in self._cancelled:
                return 'denied', {'reason': 'cancelled'}
            if any(v.request.key == req.key for v in self._leases.values()):
                return 'denied', {'reason': 'already_granted'}
            if req.peak_bytes < self._peak_floors.get(req.stage, 0):
                self._pending.pop(req.key, None)
                return 'unsupported', {'reason': 'underpriced_peak', 'detail': 'raise envelope after observed spike'}
            bounds, reason = self._measure(reading)
            self._reason = reason
            if bounds is None and self._leases:
                self._pressure = True
            if req.min_cpu > self.total_cpu or (bounds and req.peak_bytes > bounds[0]):
                self._pending.pop(req.key, None)
                return 'unsupported', {'reason': 'exceeds_job_cap', 'detail': 'stage exceeds usable CPU or peak budget'}
            if reason and (reason == 'invalid_meter' or (bounds is None and self.strict_cap)):
                return 'denied', {'reason': 'draining', 'detail': reason}
            p = self._pending.setdefault(req.key, _Waiting(req, now, now))
            if astuple(req) != astuple(p.request):
                return 'denied', {'reason': 'changed_request'}
            p.seen = now
            cpu = self.total_cpu - sum(v.grant.cpu for v in self._leases.values())
            older = []
            if not reason:
                room = bounds[1]
                for candidate in self._pending.values():
                    r = candidate.request
                    fits = r.peak_bytes <= room and r.min_cpu <= cpu
                    if candidate is p:
                        reason = None if fits else ('memory_headroom' if r.peak_bytes > room else 'cpu')
                        break
                    # The sole preparation ticket already won this fair turn.
                    # Recheck its own live fit above, not the selection order:
                    # no other preparer can advance until this one is charged.
                    if not fair_turn_held and (fits or candidate.bypasses >= MAX_BYPASS or
                                               now - candidate.since >= AGE_BARRIER):
                        reason = 'fair_queue'
                        break
                    older.append(candidate)
            if reason:
                return 'queued', {'reason': reason, 'retry_after': 0.25}
            if prepare_only:
                return 'ready', {}  # pending, no CPU/RAM reservation or bypass consumed
            for candidate in older:
                candidate.bypasses += 1
            self._epoch = max(self._epoch + 1, time.monotonic_ns())
            grant = ResourceGrant(uuid4().hex, min(cpu, req.desired_cpu), req.peak_bytes,
                                  self._epoch, self._source, room)
            self._leases[grant.lease_id] = _Lease(req, grant)
            del self._pending[req.key]
            return 'grant', grant

    def started(self, lease_id, *, pid=None, pgid=None, start_ticks=None):
        with self._lock:
            lease = self._leases[lease_id]
            identity = (pid, pgid, start_ticks)
            if lease.identity is not None and identity != lease.identity:
                raise ValueError('lease identity changed')
            lease.identity = identity

    def finished(self, lease_id, *, status='ok', observed_peak_bytes=None):
        """Trusted supervisor callback, NOT a wire-level assertion of exit."""
        with self._lock:
            lease = self._leases[lease_id]
            if observed_peak_bytes is not None and _integer(observed_peak_bytes) > lease.grant.peak_bytes:
                self._pressure = True
                stage = lease.request.stage
                self._peak_floors[stage] = max(observed_peak_bytes, self._peak_floors.get(stage, 0))
            del self._leases[lease_id]

    def cancel(self, scope):
        with self._lock:
            self._cancelled.add(scope)
            self._pending = {k: p for k, p in self._pending.items() if p.request.scope != scope}
            return [k for k, v in self._leases.items() if v.request.scope == scope]

    def _withdraw(self, req):
        with self._lock:
            pending = self._pending.get(req.key)
            if pending and astuple(pending.request) == astuple(req):
                del self._pending[req.key]

    def snapshot(self):
        with self._lock:
            return dict(total_cpu=self.total_cpu, granted_cpu=sum(v.grant.cpu for v in self._leases.values()),
                        active_leases=len(self._leases), headroom_source=self._source,
                        sample_at_mono=None if self._previous is None else self._previous.at,
                        draining=self._reason not in (None, 'not_sampled'), meter_ready=self._previous is not None, reason=self._reason, queued=len(self._pending))
