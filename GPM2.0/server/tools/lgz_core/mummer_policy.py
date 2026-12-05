"""Admission arithmetic only. A single owner serializes calls; no I/O or futures here."""

from collections import OrderedDict, deque
from dataclasses import dataclass, field
from fractions import Fraction
from math import ceil

from .job_headroom import AdmissionSample, JobProcSample, ProcSample

G = 1 << 30
GIANT = 1 << 27
PROBE_ROWS = 4
PROBE_WIDTH = 8
TAIL_PROBE_ROWS = 4


def p90(values):
    s = sorted(values)
    return s[(9 * len(s) - 1) // 10]


@dataclass
class Cohort:
    rows: dict = field(default_factory=OrderedDict)
    high: int = 0
    ratio: Fraction = Fraction(0)
    frozen: bool = False
    fresh: int = 0
    quiet: float = 0
    typical: tuple = (0, 0)

    def danger(self, base, peak):
        self.high = max(self.high, peak)
        self.ratio = max(self.ratio, Fraction(peak, base))

    def observe(self, key, base, peak):
        if not peak or key in self.rows:
            return
        self.danger(base, peak)
        self.rows[key] = (peak, Fraction(peak, base))
        if len(self.rows) > 128:
            self.rows.popitem(last=False)
        self.typical = tuple(map(p90, zip(*self.rows.values())))
        self.fresh += 1


@dataclass(eq=False)
class Task:
    key: str
    cohort: tuple  # kind, tools/parameter digest, query SHA, target band
    size: int
    base: int
    ticket: int
    evictions: int = 0
    high: int = 0
    after: float = float("-inf")
    heavy: bool = False
    generation: int = 0


class Policy:
    def __init__(self, sample, width, tail, reserve):
        self.sample = sample
        self.capacity = width
        self.tail = tail
        self.reserve = reserve
        self.width = min(width, max(2, min(PROBE_WIDTH, self._probe_room() // (16 * G))))
        self.initial_base = self.b0 = sample.limit - sample.own
        self.last_cut = float("-inf")
        self.cohorts = OrderedDict()
        self.epoch = self.quiet = sample.at
        self.last_tail = float("-inf")
        self.braked = self.alarm = False
        self.healthy = self.crossings = self.debt = 0
        self.alarm_quiet = None
        self.history = deque()

    def _probe_room(self):
        """Spend only verified spare room; a descendant-only RSS scan is not enough."""
        s = self.sample
        if isinstance(s, ProcSample) and not isinstance(s, JobProcSample):
            return 0
        if s.limit < 96 * G or s.own * 100 <= 65 * s.limit:
            return 0
        room = min(s.own, s.bound - self.reserve, s.host - min(16 * G, 15 * s.limit // 100))
        return room if room >= 64 * G else 0

    def _tail(self, task):
        return self.tail <= task.size < GIANT

    def _measured_tail(self, task):
        if not self._tail(task) or not self._probe_room():
            return False
        c = self.stats(task)
        return not c.frozen and len(c.rows) >= TAIL_PROBE_ROWS

    def stats(self, task):
        # The percentile cutoff can bisect a size band. Ordinary completions
        # in that band are danger priors, not successful tail pilots.
        key = (task.cohort, self._tail(task))
        if key not in self.cohorts:
            if len(self.cohorts) == 256:
                self.cohorts.popitem(last=False)
            self.cohorts[key] = Cohort()
        self.cohorts.move_to_end(key)
        return self.cohorts[key]

    def prices(self, task, *, downgrade=True):
        L = self.sample.limit
        b = task.base
        c = self.stats(task)
        # A compatible high is a floor, not a quantile vote for another query.
        known = max(c.high, ceil(c.ratio * b))
        prior = max(
            (
                max(peer.high, ceil(peer.ratio * b))
                for (k, _), peer in self.cohorts.items()
                if k[:2] == task.cohort[:2] and k[3:] == task.cohort[3:]
            ),
            default=0,
        )
        if task.size >= GIANT:
            p = max((L + 2) // 3, 16 * b, (5 * prior + 3) // 4, task.high)
            return p, p
        if self._tail(task) and len(c.rows) >= TAIL_PROBE_ROWS:
            p = max(2 * b, (3 * known + 1) // 2, prior)
            h = max(p, 2 * known, 4 * G, (115 * prior + 99) // 100, task.high)
            if c.frozen or not self._probe_room():
                h = max(h, 8 * b, (L + 2) // 3)
                if downgrade:
                    p = h
            return p, h
        warm = len(c.rows) >= 32
        if not warm and task.size < self.tail and self._probe_room():
            # base is already max(512 MiB, 32 * target_bp + 4 * query_bp),
            # not the input file size. Keep the old 8*base upper for blind probes.
            if len(c.rows) < PROBE_ROWS:
                p, upper = max(4 * b, 2 * G, prior), max(8 * b, 4 * G)
            else:
                p = max(2 * b, (3 * known + 1) // 2, prior)
                upper = max(2 * known, 2 * G)
            h = max(p, upper, (115 * prior + 99) // 100, task.high)
            return (h if c.frozen and downgrade else p), h
        typical, ratio = c.typical
        p = (
            max(b, (5 * typical + 3) // 4, ceil(5 * b * ratio / 4))
            if warm
            else max(2 * b, prior)
            if prior
            else 4 * b
        )
        cold = max(8 * b, L // 5) if not warm or not known else 0
        h = max(p, (115 * max(prior, known) + 99) // 100, cold, task.high)
        if task.size >= self.tail and not warm:
            p = h = max(h, (L + 2) // 3)
        if c.frozen and downgrade:
            p = h
        return p, h

    def freeze(self, task, now):
        c = self.stats(task)
        if not c.frozen and not self.braked and self.last_cut != now:
            self.last_cut = self.epoch = now
            self.width = max(1, self.width // 2)
        c.frozen = True
        c.fresh = 0
        c.quiet = self.quiet = now

    def tick(self, sample, active, pending):
        """active = (task, resident, native high, private bytes) coherent snapshot."""
        now, L, J, bound, host, events, _ = sample
        prev = self.sample
        self.sample = sample
        pool = sum(r for _, r, _, _ in active)
        used = L - J
        # With a scheduler-constrained J, charged bytes are not necessarily private.
        # Only the pre-launch/fully drained observation is an unambiguous base.
        if not active:
            self.b0 = max(self.initial_base, used)
        self.history.append((now, used, pool))
        while self.history and self.history[0][0] < now - 120:
            self.history.popleft()

        def rate(dt, a, b):
            return max(0, (used - a) / dt, (pool - b) / dt)

        self.debt = ceil(
            120 * max((rate(now - t, a, b) for t, a, b in self.history if now - t >= 2), default=0)
        )
        recent = [row for row in self.history if row[0] >= now - 30]
        slope = max(
            (
                max(0, b[1] - a[1]) / (b[0] - a[0])
                for a, b in zip(recent, recent[1:])
                if 1 <= b[0] - a[0] <= 10
            ),
            default=0,
        )
        alarm_floor = max(L // 5, min(48 * G, L // 4), ceil(slope * 10) + 8 * G)
        crossing = J <= alarm_floor
        self.crossings = self.crossings + 1 if crossing else 0
        urgent = J * 100 <= 12 * L or (slope and J <= slope * 10) or (events > prev.events and J < prev.own)
        if urgent or self.crossings >= 2:
            self.alarm = True
        if self.alarm:
            if J * 10 > 4 * L and not crossing:
                if self.alarm_quiet is None:
                    self.alarm_quiet = now
                if now - self.alarm_quiet >= 30:
                    self.alarm = False
            else:
                self.alarm_quiet = None
        pressure = (
            J * 100 <= 35 * L
            or crossing
            or self.alarm
            or bound <= self.reserve
            or host <= min(16 * G, 15 * L // 100)
        )
        if pressure:
            if not self.braked:
                self.width = max(1, self.width // 2)
            self.braked = True
            self.healthy = 0
            self.quiet = self.epoch = now
        elif self.braked:
            self.healthy = self.healthy + 1 if J * 100 > 45 * L else 0
            if self.healthy >= 2:
                self.braked = False
                self.epoch = now
        spikes = {}
        prices = [self.prices(t, downgrade=False) for t, *_ in active]
        for (t, r, peak, _), (p, h) in zip(active, prices):
            c = self.stats(t)
            if t.size < GIANT and r - p >= max(2 * G, p // 2):
                spikes[t.cohort] = spikes.get(t.cohort, 0) + 1
            if peak > h and t.size < GIANT:
                self.freeze(t, now)
            if peak:
                c.danger(t.base, peak)
                t.high = max(t.high, peak)
        for t, *_ in active:
            c = self.stats(t)
            if spikes.get(t.cohort, 0) >= 2:
                self.freeze(t, now)
            elif c.frozen and c.fresh >= 32 and now - max(c.quiet, self.quiet) >= 240:
                c.frozen = False
        if not pending or len(active) < self.width or self.braked:
            self.epoch = now
        elif now - self.epoch >= 30 and (
            self.width < 8 or (now - self.quiet >= 120 and self.debt * 4 < bound - self.reserve)
        ):
            step = 2 if self.width < 8 and self.debt * 4 < self._probe_room() else 1
            self.width = min(self.capacity, self.width + step)
            self.epoch = now

    def fits(self, t, active, now, io_budget=0):
        s = self.sample
        if now - s.at > 4 or self.braked or self.alarm or len(active) >= self.width:
            return False
        cohort = self.stats(t)
        peers = [a for a, *_ in active]
        warm = len(cohort.rows) >= 32
        probe = False
        if t.size >= GIANT:
            giants = [a for a in peers if a.size >= GIANT]
            if len(giants) >= 2 or (len(cohort.rows) < 3 and any(a.cohort[2] == t.cohort[2] for a in giants)):
                return False
        elif not self._measured_tail(t):
            if not warm:
                cold = [a for a in peers if a.size < GIANT and len(self.stats(a).rows) < 32
                        and not self._measured_tail(a)]
                if t.size < self.tail and not cohort.frozen and self._probe_room():
                    probe = len(cohort.rows) < PROBE_ROWS
                    if probe and sum(len(self.stats(a).rows) < PROBE_ROWS for a in cold) >= PROBE_WIDTH:
                        return False
                elif len(cold) >= 2 or any(a.cohort == t.cohort for a in cold):
                    return False
            if self._tail(t):
                # Measured peers spend their upper in fits_io, not a pilot slot.
                risky = [a for a in peers if a.size >= self.tail and not self._measured_tail(a)]
                if (not warm or cohort.frozen) and (
                    len(risky) >= 2 or any(a.cohort == t.cohort for a in risky)
                ):
                    return False
                if warm and now - self.last_tail < 30:
                    return False
        return self.fits_io(io_budget, [*active, (t, 0, 0, 0)], now, full_wave=probe)

    def fits_io(self, io_budget, active, now, *, full_wave=False):
        s = self.sample
        L = s.limit
        if now - s.at > 4 or self.braked or self.alarm:
            return False
        total = residual = io_budget
        spikes = []
        quantile = not isinstance(s, AdmissionSample) or isinstance(s, JobProcSample)
        for a, _, peak, private in active:
            p, h = self.prices(a)
            # A blind probe wave must fit at every upper simultaneously, not
            # just the largest two spikes. Do not spend a probe's reservation
            # on a subsequent reader or measured worker before calibration.
            blind = (
                s.limit >= 96 * G and a.size < min(GIANT, self.tail)
                and len(self.stats(a).rows) < PROBE_ROWS
            )
            # Tail peaks may be correlated. Reserve *every* tail upper, also
            # when a later admission is for IO or an ordinary partition.
            price = max(p if quantile and not (full_wave or blind or self._tail(a)) else h, peak, a.high)
            if a.heavy:
                price = max(price, h, (5 * a.high + 3) // 4)
            total += price
            residual += max(0, price - private)
            if a.size < GIANT:
                spikes.append(max(0, h - price))
        spike = sum(sorted(spikes, reverse=True)[:2])
        margin = min(16 * G, L // 12) if isinstance(s, JobProcSample) else 0
        floor = min(16 * G, 15 * L // 100)
        return total + spike + margin <= L - self.b0 - self.reserve and residual + spike + margin + self.debt <= min(
            s.bound - self.reserve, s.host - floor
        )
