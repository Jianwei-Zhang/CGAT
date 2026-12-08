"""Admission arithmetic only. A single owner serializes calls; no I/O or futures here."""

from copy import copy
from collections import OrderedDict, deque
from dataclasses import dataclass, field
from fractions import Fraction
from math import ceil

from .job_headroom import AdmissionSample, JobProcSample, ProcSample

G = 1 << 30
GIANT = 1 << 27
PROBE_ROWS = 4
PROBE_WIDTH = 8
MIN_PROBE_LIMIT = 24 * G
FAST_RAMP_SECONDS = 20
TAIL_PROBE_ROWS = 4


def p90(values):
    s = sorted(values)
    return s[(9 * len(s) - 1) // 10]


def screen_spike(quote, rss, peak):
    if quote is None:
        return False
    _, h = quote
    return max(peak, rss) > h


@dataclass
class Cohort:
    rows: dict = field(default_factory=OrderedDict)
    high: int = 0
    ratio: Fraction = Fraction(0)
    frozen: bool = False
    fresh: int = 0
    quiet: float = 0
    typical: tuple = (0, 0)
    spikes: int = 0
    screen_part: bool = False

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


_COLD = Cohort()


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
    launch_upper: int = 0
    screen_quote: tuple[int, int] | None = None  # heavy screen quote at native admission
    spiked: bool = False


class Policy:
    def __init__(self, sample, width, tail, reserve):
        self.sample = sample
        self.capacity = width
        self.tail = tail
        self.reserve = reserve
        self.width = min(width, max(2, min(PROBE_WIDTH, self._probe_room() // (8 * G))))
        self.initial_base = self.b0 = sample.limit - sample.own
        self.recover_to = 0
        self.last_cut = float("-inf")
        self.cohorts = OrderedDict()
        self.epoch = self.quiet = sample.at
        self.last_tail = float("-inf")
        self.last_screen_launch = float("-inf")
        self.braked = self.alarm = False
        self.healthy = self.crossings = self.debt = 0
        self.alarm_quiet = None
        self.history = deque()

    def _probe_room(self):
        """Spend only verified spare room; a descendant-only RSS scan is not enough."""
        s = self.sample
        if isinstance(s, ProcSample) and not isinstance(s, JobProcSample):
            return 0
        if s.limit < MIN_PROBE_LIMIT or s.own * 100 <= 65 * s.limit:
            return 0
        room = min(s.own, s.bound - self.reserve, s.host - min(16 * G, 15 * s.limit // 100))
        return room if room >= max(16 * G, s.limit // 4) else 0

    def _screen_room(self):
        """Verified spare room for dynamic gap-screen waves (down to 40% free, above 35% brake)."""
        s = self.sample
        if isinstance(s, ProcSample) and not isinstance(s, JobProcSample):
            return 0
        if s.limit < MIN_PROBE_LIMIT or s.own * 100 <= 40 * s.limit:
            return 0
        room = min(s.own, s.bound - self.reserve, s.host - min(16 * G, 15 * s.limit // 100))
        return room if room >= max(16 * G, s.limit // 8) else 0

    @staticmethod
    def _mm2_screen(task):
        return task.cohort[0] == "mm2_screen"

    def _task_room(self, task):
        return self._screen_room() if task.cohort[0] in ("screen", "mm2_screen") else self._probe_room()

    def _tail(self, task):
        return not self._mm2_screen(task) and self.tail <= task.size < GIANT

    def _measured_tail(self, task):
        if not self._tail(task) or not self._probe_room():
            return False
        c = self.quote_stats(task)
        return not c.frozen and len(c.rows) >= TAIL_PROBE_ROWS

    def screen_partition(self, t):
        return t.cohort[0] == "screen" and t.size >= min(GIANT, self.tail)

    def dynamic_screen(self, t):
        return self.screen_partition(t) and not self.quote_stats(t).frozen and self._screen_room() > 0

    def measured_screen(self, task):
        return self.dynamic_screen(task) and len(self.quote_stats(task).rows) >= PROBE_ROWS

    def screen_wave_paused(self):
        # Even a newly delivered reading may have started before the last launch.
        return self.sample.at <= self.last_screen_launch or self.debt * 4 >= self._screen_room()

    def stats(self, task):
        # The percentile cutoff can bisect a size band. Ordinary completions
        # in that band are danger priors, not successful tail pilots.
        key = (task.cohort, self._tail(task))
        if key not in self.cohorts:
            if len(self.cohorts) == 256:
                self.cohorts.popitem(last=False)
            self.cohorts[key] = Cohort()
        self.cohorts.move_to_end(key)
        c = self.cohorts[key]
        c.screen_part = self.screen_partition(task)
        return c

    def quote_stats(self, task):
        # No insertion or LRU promotion for speculative work.
        return self.cohorts.get((task.cohort, self._tail(task)), _COLD)

    def prices(self, task, *, downgrade=True):
        L = self.sample.limit
        b = task.base
        c = self.quote_stats(task)
        # A compatible high is a floor, not a quantile vote for another query.
        known = max(c.high, ceil(c.ratio * b))
        band = task.cohort[:2] + task.cohort[3:]
        verified = self._task_room(task)
        screen = self.screen_partition(task)
        if (
            task.cohort[0] == "screen"
            and verified
            and c.rows
            and not self.braked
            and not self.alarm
            and (screen or len(c.rows) >= PROBE_ROWS)
        ):
            prior = known
        elif hasattr(self, "_priors"):
            peak, ratio = self._priors.get(band, (0, 0))
            prior = max(peak, ceil(ratio * b))
        else:
            prior = max((max(peer.high, ceil(peer.ratio * b)) for (k, _), peer in self.cohorts.items()
                         if k[:2] + k[3:] == band), default=0)
        if screen and (c.frozen or verified):
            # Retain the conservative upper for blind waves and spike detection.
            # A live native high raises known immediately; only a local completion
            # can replace the compatible sibling prior with query-local evidence.
            if len(c.rows) >= PROBE_ROWS:
                p = max(2 * b, known)
                if c.frozen:
                    if verified and known and not self.braked and not self.alarm:
                        h = max(
                            (3 * p + 1) // 2,
                            4 * b if task.size >= GIANT else 0,
                            4 * G,
                            (5 * prior + 3) // 4,
                            task.high,
                        )
                    else:
                        h = max(
                            p,
                            4 * G,
                            2 * known,
                            (5 * prior + 3) // 4,
                            (L + 2) // 3,
                            (4 if task.size >= GIANT else 8) * b,
                            task.high,
                        )
                    return h, h
                h = max((135 * p + 99) // 100, 4 * b if task.size >= GIANT else 0, 4 * G, task.high)
                return p, h
            cold = not c.rows
            p = max((3 if cold else 2) * b, 2 * G, (3 * known + 1) // 2, prior)
            h = max(p, 4 * b if cold or task.size >= GIANT else 0, 4 * G, 2 * known,
                    (115 * prior + 99) // 100, task.high)
            if c.frozen:
                h = max(h, (5 * prior + 3) // 4, 4 * b)
                if not verified or not known or self.braked or self.alarm:
                    h = max(h, (L + 2) // 3, (4 if task.size >= GIANT else 8) * b)
                return h, h
            return p, h
        if task.size >= GIANT and not self._mm2_screen(task):
            pilot = max((L + 2) // 3, (4 if screen else 16) * b,
                        (5 * prior + 3) // 4, task.high)
            return pilot, pilot
        if self._tail(task) and len(c.rows) >= TAIL_PROBE_ROWS:
            p = max(2 * b, (3 * known + 1) // 2, prior)
            h = max(p, 2 * known, 4 * G, (115 * prior + 99) // 100, task.high)
            if c.frozen or not verified:
                h = max(h, 8 * b)
                if not verified or not known or self.braked or self.alarm:
                    h = max(h, (L + 2) // 3)
                if downgrade:
                    p = h
            return p, h
        warm = len(c.rows) >= 32
        if not warm and (task.size < self.tail or self._mm2_screen(task)) and verified:
            # base is already max(512 MiB, 32 * target_bp + 4 * query_bp),
            # not the input file size. Keep the old 8*base upper for blind probes;
            # a frozen cohort keeps a 2x danger upper even before PROBE_ROWS.
            if len(c.rows) < PROBE_ROWS:
                p = max(4 * b, 2 * G, prior)
                upper = max(8 * b, 4 * G, 2 * known if c.frozen else 0)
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
        if task.size >= self.tail and not warm and not self._mm2_screen(task):
            p = h = max(h, (L + 2) // 3)
        if c.frozen and downgrade:
            p = h
        return p, h

    def _cut(self):
        width = max(1, self.width // 2)
        if width < self.width:
            self.recover_to = max(self.recover_to, self.width)
            self.width = width

    def freeze(self, task, now):
        c = self.stats(task)
        if not c.frozen and not self.braked and self.last_cut != now:
            self.last_cut = self.epoch = now
            self._cut()
        c.frozen = True
        c.fresh = 0
        c.quiet = self.quiet = now

    def record_screen_exceedance(self, task, peak, quote, now):
        """Recalibrate cohort danger immediately; freeze only under pressure, severe spike, or repeat."""
        c = self.stats(task)
        if peak:
            c.danger(task.base, peak)
            task.high = max(task.high, peak)
        if not task.spiked:
            task.spiked = True
            c.spikes += 1
        h = quote[1] if quote is not None else self.prices(task, downgrade=False)[1]
        severe = peak > max(h + h // 2, self.sample.limit // 4)
        if self.braked or self.alarm or self._screen_room() == 0 or severe or c.spikes >= 2:
            self.freeze(task, now)
            return True
        return False

    def tick(self, sample, active, pending, *, saturated: bool | None = None):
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
                self._cut()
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
            if (t.size < GIANT or self._mm2_screen(t)) and r - p >= max(2 * G, p // 2):
                spikes[t.cohort] = spikes.get(t.cohort, 0) + 1
            # The launch quote survives mid-run repricing, loss of probe room,
            # and peer peaks. Recalibrate mild first surprises while ample room
            # remains; freeze on pressure, severe spikes, or repeat surprises.
            quote = t.screen_quote
            if quote is None and self.dynamic_screen(t):
                quote = (p, h)
            if screen_spike(quote, r, peak):
                self.record_screen_exceedance(t, max(peak, r), quote, now)
            elif peak > h and (t.size < GIANT or self._mm2_screen(t)):
                self.freeze(t, now)
            if peak:
                c.danger(t.base, peak)
                t.high = max(t.high, peak)
        for t, *_ in active:
            if spikes.get(t.cohort, 0) >= 2:
                self.freeze(t, now)
        if not self.braked and not self.alarm:
            for c in self.cohorts.values():
                if not c.frozen:
                    continue
                need_fresh = 4 if c.screen_part else 32
                need_quiet = 120 if c.screen_part else 240
                if c.fresh >= need_fresh and now - max(c.quiet, self.quiet) >= need_quiet:
                    c.frozen = False
                    c.spikes = 0
        if saturated is None:
            saturated = len(active) >= self.width
        room = max(self._probe_room(), self._screen_room())
        spare = self.debt * 4 < room
        recovering = self.width < self.recover_to
        # Growth is a concurrency ceiling, never an admission. Keep post-cut
        # recovery on its old cadence; only accelerate verified, quiet waves.
        fast = self.width >= 8 and not recovering and spare and now - self.quiet >= 60
        if (not pending or not saturated or self.braked or self.alarm
                or self.debt * 4 >= bound - self.reserve or (room and not spare)):
            self.epoch = now
        elif now - self.epoch >= (FAST_RAMP_SECONDS if fast else 30) and (
                self.width < 8 or fast or now - self.quiet >= 120):
            if fast:
                step = max(2, (self.width + 3) // 4)
            elif 8 < self.width and recovering and spare:
                step = min(4, self.width // 4, self.recover_to - self.width)
            else:
                step = 2 if self.width < 8 and spare else 1
            self.width = min(self.capacity, self.width + step)
            if self.width >= self.recover_to:
                self.recover_to = 0
            self.epoch = now

    def _cold_peer_ceiling(self, t):
        """Static cross-cohort ceiling for frozen ordinary peers under verified headroom."""
        if (
            self.braked
            or self.alarm
            or self.debt > 0
            or (t.size >= self.tail and not self._mm2_screen(t))
            or not self.quote_stats(t).frozen
            or not self._task_room(t)
        ):
            return 2
        cap = self.sample.limit - self.b0 - self.reserve
        if cap <= 0:
            return 2
        return min(self.capacity, PROBE_WIDTH, max(2, cap // (16 * G)))

    def _cold_peer_limit(self, t, cold, static, residual):
        """Memory-bounded cross-cohort pilot ceiling with an unspent spike cushion."""
        ceiling = self._cold_peer_ceiling(t)
        if ceiling <= 2:
            return 2
        s = self.sample
        cap = s.limit - self.b0 - self.reserve
        room_limit = min(s.bound - self.reserve, s.host - min(16 * G, 15 * s.limit // 100))
        if room_limit <= 0:
            return 2
        envelope = min(cap, room_limit + max(0, static - residual))
        limit = min(ceiling, max(2, envelope // (16 * G)))
        if limit <= 2:
            return 2
        h_cand = self.prices(t)[1]
        h_worst = max((max(self.prices(a)[1], a.launch_upper) for a in cold), default=0)
        cushion = max(h_cand, h_worst // 2)
        if static + cushion > cap or residual + self.debt + cushion > room_limit:
            return 2
        return limit

    def fits(self, t, active, now, io_budget=0, *, quote=None):
        return self.refusal(t, active, now, io_budget, quote=quote) is None

    def refusal(self, t, active, now, io_budget=0, *, quote=None):
        s = self.sample
        if now - s.at > 4:
            return "stale_sample"
        if self.braked or self.alarm:
            return "alarm" if self.alarm else "braked"
        if len(active) >= self.width:
            return "width"
        cohort = self.quote_stats(t)
        peers = [a for a, *_ in active]
        warm = len(cohort.rows) >= 32
        probe = False
        cold_check = None
        dynamic = self.dynamic_screen(t)
        if dynamic and self.screen_wave_paused():
            return 'screen_wave'
        if self.screen_partition(t) and cohort.frozen and any(a.cohort == t.cohort for a in peers):
            return 'frozen_peer'
        if t.size >= GIANT and not self._mm2_screen(t):
            giants = [a for a in peers if a.size >= GIANT and not self._mm2_screen(a)]
            if not dynamic or not all(self.dynamic_screen(a) for a in giants):
                if len(giants) >= 2 or (len(cohort.rows) < 3 and any(a.cohort[2] == t.cohort[2] for a in giants)):
                    return 'giant_pilot'
        elif not dynamic and not self._measured_tail(t):
            if not warm:
                cold = [a for a in peers if (a.size < GIANT or self._mm2_screen(a)) and len(self.quote_stats(a).rows) < 32
                        and not self._measured_tail(a)]
                if (t.size < self.tail or self._mm2_screen(t)) and not cohort.frozen and self._task_room(t):
                    probe = len(cohort.rows) < PROBE_ROWS
                    if probe and sum(len(self.quote_stats(a).rows) < PROBE_ROWS for a in cold) >= PROBE_WIDTH:
                        return 'probe_width'
                elif any(a.cohort == t.cohort for a in cold) or len(cold) >= self._cold_peer_ceiling(t):
                    return 'cold_peer'
                elif len(cold) >= 2:
                    cold_check = cold
            if self._tail(t):
                # Measured peers spend their upper in fits_io, not a pilot slot.
                risky = [a for a in peers if a.size >= self.tail and not self._measured_tail(a)]
                if (not warm or cohort.frozen) and (
                    len(risky) >= 2 or any(a.cohort == t.cohort for a in risky)
                ):
                    return 'tail_pilot'
                if warm and now - self.last_tail < 30:
                    return 'tail_pacing'
        static, residual = quote(t) if quote else self.charges(io_budget, [*active, (t, 0, 0, 0)], full_wave=probe)
        budget = self.budget_refusal(static, residual)
        if budget is not None:
            return budget
        if cold_check is not None and len(cold_check) >= self._cold_peer_limit(t, cold_check, static, residual):
            return 'cold_peer'
        return None

    def fits_io(self, io_budget, active, now, *, full_wave=False):
        s = self.sample
        if now - s.at > 4 or self.braked or self.alarm:
            return False
        return self.within_budget(*self.charges(io_budget, active, full_wave=full_wave))

    def within_budget(self, static, residual):
        return self.budget_refusal(static, residual) is None

    def budget_refusal(self, static, residual):
        s = self.sample
        if static > s.limit - self.b0 - self.reserve:
            return "static_budget"
        if residual + self.debt > min(s.bound - self.reserve, s.host - min(16 * G, 15 * s.limit // 100)):
            return "residual_budget"
        return None

    def candidate_charges(self, t, rows, io):
        blind = ((t.size < min(self.tail, GIANT) or self._mm2_screen(t)) and self._task_room(t)
                 and not self.quote_stats(t).frozen and len(self.quote_stats(t).rows) < PROBE_ROWS)
        return self.charges(io, [*rows, (t, 0, 0, 0)], full_wave=blind)

    def charge_row(self, a, peak, private, full_wave, *, hard=False):
        p, h = self.prices(a)
        # Do not discount active blind probes if verified room shrinks mid-wave.
        small_or_mm2 = a.size < min(GIANT, self.tail) or self._mm2_screen(a)
        blind = (self.sample.limit >= MIN_PROBE_LIMIT and small_or_mm2
                 and len(self.quote_stats(a).rows) < PROBE_ROWS)
        quantile = not isinstance(self.sample, AdmissionSample) or isinstance(self.sample, JobProcSample)
        use_p = quantile and not (full_wave or blind) and small_or_mm2
        price = max(p if use_p else h, peak, a.high)
        # Measured screens can grow together between two meter samples. Reserve
        # every upper, including the launch quote if later observations get cheaper.
        if hard or a.cohort[0] == "screen":
            price = max(price, h, a.launch_upper, a.screen_quote[1] if a.screen_quote else 0)
        if a.heavy:
            price = max(price, h, (5 * a.high + 3) // 4)
        return price, max(0, price-private), max(0, h-price) if (a.size < GIANT or self._mm2_screen(a)) else 0

    def components(self, io, rows, full_wave, *, hard=False):
        margin = min(16 * G, self.sample.limit // 12) if isinstance(self.sample, JobProcSample) else 0
        total = residual = io + margin
        spikes = []
        for t, _, peak, private in rows:
            price, remaining, spike = self.charge_row(t, peak, private, full_wave, hard=hard)
            total += price
            residual += remaining
            spikes.append(spike)
        return total, residual, sorted(spikes, reverse=True)[:2]

    def charges(self, io_budget, active, *, full_wave=False):
        hard = any(t.cohort[0] in ("screen", "resolver") for t, *_ in active)
        total, residual, spikes = self.components(io_budget, active, full_wave, hard=hard)
        return total + sum(spikes), residual + sum(spikes)

    def quote_wave(self, rows, io):
        """Detached price snapshot for ordering and deferred bypass bookkeeping only."""
        snap = copy(self)
        snap.cohorts = {}
        snap._priors = {}
        for (k, tail), c in self.cohorts.items():
            summary = copy(c)
            summary.rows = range(len(c.rows))  # only its length is used when quoting
            snap.cohorts[k, tail] = summary
            band = k[:2] + k[3:]
            high, ratio = snap._priors.get(band, (0, 0))
            snap._priors[band] = max(high, c.high), max(ratio, c.ratio)
        hard_active = any(t.cohort[0] in ("screen", "resolver") for t, *_ in rows)
        waves = {blind: snap.components(io, rows, blind) for blind in (False, True)} if not hard_active else {}
        # A first screen also reserves every running full worker at its upper.
        hard_wave = snap.components(io, rows, False, hard=True)
        def cost(t):
            cohort = snap.quote_stats(t)
            blind = bool((t.size < min(snap.tail, GIANT) or snap._mm2_screen(t)) and snap._task_room(t) and
                         not cohort.frozen and len(cohort.rows) < PROBE_ROWS)
            hard = hard_active or t.cohort[0] in ("screen", "resolver")
            total, residual, spikes = hard_wave if hard else waves[blind]
            p, r, s = snap.charge_row(t, 0, 0, blind, hard=hard)
            surcharge = sum(sorted([*spikes, s], reverse=True)[:2])
            return total + p + surcharge, residual + r + surcharge
        return cost
