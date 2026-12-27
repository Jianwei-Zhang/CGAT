"""Collection-scoped controller. Default mode never constructs this controller."""

from collections import OrderedDict
from concurrent.futures import Future, InvalidStateError
from contextvars import ContextVar
from dataclasses import dataclass
from itertools import count
import os
from threading import Event, Lock, Thread
from queue import Empty, Full, Queue
import stat
import time

from . import job_headroom, mummer_attempt, mummer_rss
from .mummer_policy import G, GIANT, Policy, Task, screen_spike

shadow_task = ContextVar("shadow_mummer_task", default=None)


@dataclass
class Work:
    task: Task
    fn: object
    args: tuple
    future: Future
    queued: float
    query: int
    io_budget: int = 0
    probe: tuple = ()
    probe_after: float = 0
    probe_epoch: int = 0
    hinted_path: object = None
    bypassed_at: float | None = None
    bypasses: int = 0
    aged_backfills: int = 0
    cache_probe: bool = False


class ProbeService:
    """Hints only. Even a permanently blocked stat cannot hold the gate or its owner."""
    def __init__(self, stop, wake):
        self.requests, self.results = Queue(64), Queue()
        self.inflight = {}
        self.negative = OrderedDict()
        self.expiry = {}
        self.closed = Event()
        for _ in range(2):
            Thread(target=self.worker, args=(stop, wake), daemon=True, name="mummer-cache-stat").start()

    def worker(self, stop, wake):
        while not (stop.is_set() or self.closed.is_set()):
            try:
                descriptor, token = self.requests.get(timeout=.5)
            except Empty:
                continue
            if self.closed.is_set() or stop.is_set():
                return
            hint = None
            for path in descriptor[2]:
                try:
                    st = path.lstat()
                except OSError:
                    continue
                if stat.S_ISREG(st.st_mode):
                    hint = path, max(512 << 20, 128 * st.st_size)
                break
            self.results.put((descriptor, token, hint))
            wake.set()

    def offer(self, work, now):
        descriptor = work.probe
        if (not descriptor or self.closed.is_set() or now < self.negative.get(descriptor, 0)
                or now < work.probe_after or work.io_budget or work.task.heavy or work.task.evictions
                or descriptor in self.inflight or len(self.inflight) >= 64):
            return
        work.probe_epoch += 1
        token = (work.task.ticket, work.task.generation, work.probe_epoch)
        try:
            self.requests.put_nowait((descriptor, token))
        except Full:
            return
        self.inflight[descriptor] = token
        self.expiry[descriptor] = now + 30
        work.probe_after = now + 30


def bounded_read(fn, timeout=4):
    """No gate state in the reader: a late /proc or cgroup read can never signal."""
    result = Queue(maxsize=1)

    def read():
        try:
            result.put(fn())
        except (OSError, ValueError):
            result.put(None)

    Thread(target=read, name="mummer-local-read", daemon=True).start()
    try:
        return result.get(timeout=timeout)
    except Empty:
        return None


def fail_pending(work, exc):
    # cancel() can race with the watchdog retiring the queue.
    try:
        work.future.set_exception(exc)
    except InvalidStateError:
        if not work.future.cancelled():
            raise


class Controller:
    POLL_SECONDS = 2
    MIN_PRIVATE = 2 * G

    def __init__(self, legacy, cancel, mode, grant, sample, reserve):
        self.legacy = legacy
        self.sizes = legacy.sizes
        self.cancel = cancel
        self.mode = mode
        self.policy = Policy(sample, legacy.capacity, legacy.tail, reserve) if sample else None
        self.grant = grant
        self.state_sink = Lock()
        self.last_state_log = float("-inf")
        self.grant_at = time.monotonic()
        self.grant_busy = False
        self.pending = []
        self.by_ticket = {}
        self.active = {}
        self.tickets = count()
        self.lock = Lock()
        self.stop = Event()
        self.wake = Event()
        self.buckets = OrderedDict()
        self.bypass_scan = None
        self.fair_ticket = None
        self.next_probe_scan = 0
        self.probe_cursor = 0
        self.probes = None
        self.failure = None
        self.loss = False
        self.transient_misses = 0
        self.victim = None
        self.release_at = 0
        self.relief = None
        self.signals = []
        self.drain_only = False
        self.sample = sample
        self.saturated_epoch = False
        self.last_exit = 0
        self.pressure_exit = False
        self.samples_since_exit = 0
        self.shadow_active = {}
        self.critical_since = None
        self.idle_since = None
        self.cpu_us = self.lost_us = 0
        self.published = set()
        self.thread = (
            Thread(target=self._loop, name="mummer-watchdog", daemon=True) if mode == "adaptive" else None
        )
        if self.thread:
            self.thread.start()

    def close(self):
        self.stop.set()
        with self.lock:
            if self.probes:
                self.probes.closed.set()
            pending = self._take_pending()
        for w in pending:
            fail_pending(w, RuntimeError("MUMmer controller closed"))
        self.wake.set()
        if self.thread:
            self.thread.join(timeout=8)

    def observe(self, size, query, peak):
        a = mummer_attempt.current.get()
        if a:
            a.measured = peak
        else:
            self.legacy.observe(size, query, peak)
            t = shadow_task.get()
            if t:
                t.high = peak

    def submit_task(self, size, query, fn, args, key, cohort, io_budget=0, probe=(), *, base=None, cache_probe=False):
        task_base = self.legacy.base(size, query) if base is None else base
        t = Task(key, cohort, size, task_base, next(self.tickets))
        if self.mode == "shadow":

            def shadow():
                # Mirror the actual legacy snapshot without issuing a scheduler query
                # or ever influencing its reservations. Stale/missing = no forecast.
                with self.legacy.lock:
                    sample, at = self.legacy.sample, self.legacy.live_checked_at
                    pending = bool(self.legacy.pending)
                with self.lock:
                    if sample.limit and sample.own is not None and time.monotonic() - at <= 4:
                        snap = job_headroom.FastSample(
                            at, sample.limit, sample.own, sample.bound or 0, sample.host or 0, 0, "audit-only"
                        )
                        if not self.policy:
                            self.policy = Policy(
                                snap, self.legacy.capacity, self.legacy.tail, self.legacy.reserve
                            )
                        if at > self.policy.sample.at:
                            self.policy.tick(
                                snap, [(p, 0, p.high, 0) for p in self.shadow_active.values()], pending
                            )
                        projected = self.policy.fits(
                            t, [(p, 0, p.high, 0) for p in self.shadow_active.values()], time.monotonic()
                        )
                        line = f"LGZ MUMmer shadow: key={key} admit={projected} prices={self.policy.prices(t)}"
                    else:
                        line = f"LGZ MUMmer shadow: key={key} recommendation=legacy reason=no-verified-sample"
                    self.shadow_active[t.ticket] = t
                self._emit_state(line)
                token = shadow_task.set(t)
                try:
                    result = fn(*args)
                    if self.policy and t.high:
                        with self.lock:
                            self.policy.stats(t).observe(t.key, t.base, t.high)
                    return result
                finally:
                    shadow_task.reset(token)
                    with self.lock:
                        self.shadow_active.pop(t.ticket, None)

            work_class = cohort[0] if cohort[0] in {"resolver", "mm2_screen"} else "nucmer"
            return self.legacy.submit(
                size, query, shadow, (), query_scope=cohort[2],
                **({"cache_probe": True} if cache_probe else {}),
                **({"work_class": work_class} if work_class != "nucmer" else {}),
                **({"base": base} if base is not None else {}),
            )
        work = Work(t, fn, args, Future(), time.monotonic(), query, io_budget, probe, cache_probe=cache_probe)
        with self.lock:
            if self.failure or self.stop.is_set():
                work.future.set_exception(self.failure or RuntimeError("MUMmer controller closed"))
            else:
                self._enqueue(work)
                if probe and not self.loss and self.mode == "adaptive":
                    if self.probes is None:
                        self.probes = ProbeService(self.stop, self.wake)
                    self.probes.offer(work, time.monotonic())
        self.wake.set()
        return work.future

    def _refresh_grant(self):
        at = time.monotonic()
        try:
            grant = job_headroom.scheduler_headroom(include_limit=True)
        except Exception:
            grant = (None, "unavailable", None)
        with self.lock:
            old_room, old_source, old_limit = self.grant
            if (
                old_source not in ("scheduler_unavailable", "unavailable", "launcher_unavailable", "launcher")
                and old_limit
                and grant[1] in ("scheduler_unavailable", "unavailable")
                and grant[2] is None
            ):
                # Preserve any verified immutable scheduler allocation across
                # transient scheduler CLI timeouts while dropping stale headroom.
                self.grant = (None, old_source, old_limit)
                self.grant_busy = False
                return
            self.grant, self.grant_at, self.grant_busy = grant, at, False

    def _epoch(self):
        with self.lock:
            grant, at = self.grant, self.grant_at
            if time.monotonic() - at >= 30 and not self.grant_busy:
                self.grant_busy = True
                Thread(target=self._refresh_grant, daemon=True).start()
            groups = [(a, a.group, a.serial) for a in self.active.values() if a.group is not None]

        reasons = []

        def read():
            try:
                s = job_headroom.fast_job_sample(grant, on_unavailable=reasons.append)
            except TypeError:
                s = job_headroom.fast_job_sample(grant)
            if not s:
                return None
            def child_memory(group):
                if s.membership:
                    return mummer_rss.group_memory(group, membership=s.membership)
                # No memory controller mounted: registered group identity still
                # binds RSS/HWM. Never infer private reclaim from these values.
                row = mummer_rss.group_memory(group)
                return (*row, 0) if row else None

            return s, [(a, g, i, child_memory(g)) for a, g, i in groups]

        grant_age = time.monotonic() - at
        snapshot = bounded_read(read) if grant_age <= 90 else None
        s, readings = snapshot or (None, [])
        now = time.monotonic()
        with self.lock:
            if not s:
                reason = (
                    f"grant_stale={grant_age:.1f}s"
                    if grant_age > 90
                    else (reasons[-1] if reasons else "bounded_read_timeout")
                )
                self.transient_misses += 1
                if grant_age <= 90 and self.transient_misses < 3:
                    return
                self.loss = True
                self._emit_state(f"LGZ MUMmer: fast capability lost ({reason}); drain to legacy")
                return
            if (
                now - s.at > 4
                or type(s) is not type(self.sample)
                or s.membership != self.sample.membership
                or s.limit != self.sample.limit
            ):
                reason = (
                    f"sample_stale={now - s.at:.1f}s"
                    if now - s.at > 4
                    else "meter_identity_changed"
                )
                self.loss = True
                self._emit_state(f"LGZ MUMmer: fast capability lost ({reason}); drain to legacy")
                return
            self.transient_misses = 0
            previous_at = self.sample.at
            self.sample = s
            for a, g, i, r in readings:
                if a.group != g or a.serial != i:
                    continue
                if not r:
                    a.rss = a.private = 0
                    miss_age = now - getattr(a, "seen_at", a.started)
                    if miss_age > 15 and a.phase == "building":
                        if not self.loss:
                            self.loss = True
                            self._emit_state(
                                f"LGZ MUMmer: fast capability lost (child_meter_missing key={a.task.key} "
                                f"pgid={g} age={miss_age:.1f}s); drain to legacy"
                            )
                    continue
                a.seen_at = now
                a.rss, peak, a.private = r
                a.peak = max(a.peak, peak)
            active = self._rows()
            self.policy.tick(s, active, bool(self.pending),
                             saturated=self.saturated_epoch or len(active) >= self.policy.width)
            line = self._state_line(now, active)
            self.saturated_epoch = False
            if s.at > max(self.last_exit, previous_at):
                self.samples_since_exit += 1
            self._pressure_epoch(s, now)
        if line is not None:
            self._emit_state(line)

    def _pressure_epoch(self, s, now):
        if isinstance(s, job_headroom.AdmissionSample):
            return  # no verified reclaim signal from an admission-only sample
        if self.policy.alarm and s.own * 100 <= 12 * s.limit:
            if self.critical_since is None:
                self.critical_since = now
            if now - self.critical_since >= 30:
                raise RuntimeError(
                    f"MUMmer sustained critical job pressure: limit={s.limit}, headroom={s.own}; not retrying"
                )
        else:
            self.critical_since = None
        if self.loss or self.victim or self.drain_only:
            return
        if self.relief is not None:
            if self.samples_since_exit < 2 or now - self.release_at < 5:
                return
            if s.own > self.relief:
                self.relief = None
            elif self.policy.alarm:
                self.drain_only = True
                self._emit_state("No verified reclaim; draining without further signals")
                return
        if not self.policy.alarm or now - self.release_at < 5:
            return
        self.signals = [x for x in self.signals if now - x < 30]
        if len(self.signals) >= 2:
            self.drain_only = True
            return
        self._request(s, now)

    def _request(self, s, now):
        if self.victim is not None:
            return False
        builders = [
            a
            for a in self.active.values()
            if a.phase == "building" and a.group is not None and a.pipe is not None and a.rss > 0
        ]
        if len(builders) < 2:
            return False
        oldest = min(builders, key=lambda a: a.task.ticket)
        options = [
            a for a in builders if a is not oldest and a.private >= self.MIN_PRIVATE and not a.task.heavy
        ]
        if not options:
            return False
        victim = max(
            options,
            key=lambda a: (
                min(a.private, max(8 * G, s.limit // 5 - s.own + 8 * G)) / (10 + now - a.started),
                a.task.ticket,
            ),
        )
        try:
            os.write(victim.pipe, b"E")  # one byte, exclusive per-stage FD; never a recycled PID
        except BrokenPipeError:
            return False
        victim.requested = True
        self.victim = victim
        self.relief = s.own
        self.signals.append(now)
        self._emit_state(f"LGZ MUMmer memory eviction request: key={victim.task.key} "
                         f"generation={victim.task.generation} pgid={victim.group}")
        return True

    def _emit_state(self, line):
        # One outstanding writer at most. A stalled pipe drops later snapshots;
        # neither the watchdog nor close() waits for the logging destination.
        if not self.state_sink.acquire(blocking=False):
            return
        def emit():
            try:
                print(line, flush=True)
            except OSError:
                pass
            finally:
                self.state_sink.release()
        try:
            Thread(target=emit, daemon=True).start()
        except RuntimeError:
            self.state_sink.release()

    def _state_line(self, now, rows):
        if now - self.last_state_log < 60:
            return
        self.last_state_log = now
        p = self.policy
        io = sum(a.io_budget for a in self.active.values())
        static, residual = p.charges(io, rows)
        reason = "no_pending"
        if self.pending:
            w = self.pending[0]
            if self.drain_only or self.victim:
                reason = "draining"
            elif p.braked or p.alarm:
                reason = "alarm" if p.alarm else "braked"
            elif self.pressure_exit and (p.sample.at < self.last_exit or self.samples_since_exit < 2):
                reason = "post_pressure_sample"
            elif any(a.task.heavy for a in self.active.values()):
                reason = "protected_retry"
            elif len(self.active) >= p.capacity:
                reason = "capacity"
            elif any(a.task.key == w.task.key for a in self.active.values()):
                reason = "duplicate"
            elif w.task.after > now:
                reason = "retry_delay"
            elif w.io_budget:
                reason = "io_reader_limit" if len(self.active) - len(rows) >= 2 else (
                    p.budget_refusal(static + w.io_budget, residual + w.io_budget) or "none")
            else:
                reason = p.refusal(w.task, rows, now, io) or "none"
        cap = p.sample.limit - p.b0 - p.reserve
        room = min(p.sample.bound - p.reserve, p.sample.host - min(16 * G, 15 * p.sample.limit // 100))
        return (f"LGZ MUMmer adaptive state: width={p.width} cap={p.capacity} active={len(self.active)} "
              f"pending={len(self.pending)} braked={p.braked} alarm={p.alarm} debt_gib={p.debt/G:.2f} "
              f"b0_gib={p.b0/G:.2f} static_gib={static/G:.2f}/{cap/G:.2f} residual_gib={residual/G:.2f}/{room/G:.2f} "
              f"frozen={sum(c.frozen for c in p.cohorts.values())} first_refusal={reason}")

    def _rows(self):
        return [(a.task, a.rss, a.peak, a.private) for a in self.active.values() if not a.io_budget]

    def _abort(self, exc):
        self.failure = exc
        self.cancel.set()
        return self._take_pending()

    def _take_pending(self):
        work, self.pending = self.pending, []
        self.by_ticket.clear()
        self.buckets.clear()
        self.bypass_scan = self.fair_ticket = None
        return work

    def _loop(self):
        due = time.monotonic()
        try:
            while not self.stop.is_set():
                now = time.monotonic()
                if not self.loss and now >= due:
                    self._epoch()
                    due = time.monotonic() + self.POLL_SECONDS
                transfer = []
                with self.lock:
                    if self.cancel.is_set():
                        raise RuntimeError("MUMmer collection cancelled")
                    if self.loss:
                        if self.probes:
                            self.probes.closed.set()
                        if not self.active:
                            transfer = self._take_pending()
                    else:
                        self._dispatch(time.monotonic(), deadline=due)
                for w in transfer:
                    self._legacy_transfer(w)
                self.wake.wait(2 if self.loss else max(0.01, due - time.monotonic()))
                self.wake.clear()
        except BaseException as exc:
            with self.lock:
                failed = self._abort(exc)
            for w in failed:
                fail_pending(w, exc)

    def _legacy_transfer(self, w):
        if w.future.cancelled():
            return
        if w.task.evictions:
            w.future.set_exception(
                RuntimeError("capability lost during protected retry; larger verified grant required")
            )
            return
        if not w.task.generation and not w.future.set_running_or_notify_cancel():
            return
        # Legacy gate owns every admission after drain. The public future is not resubmitted.
        try:
            work_class = w.task.cohort[0] if w.task.cohort[0] in {"resolver", "mm2_screen"} else "nucmer"
            f = self.legacy.submit(
                w.task.size, w.query, w.fn, w.args, query_scope=w.task.cohort[2],
                **({"cache_probe": True} if w.cache_probe else {}),
                **({"work_class": work_class} if work_class != "nucmer" else {}),
                **({"base": w.task.base} if work_class == "mm2_screen" else {}),
            )
        except BaseException as exc:
            fail_pending(w, exc)
            return

        def done(inner):
            try:
                w.future.set_result(inner.result())
            except BaseException as exc:
                w.future.set_exception(exc)

        f.add_done_callback(done)

    def _bucket(self, t):
        return t.cohort, t.size, t.base, t.high

    def _enqueue(self, w):
        self.pending.append(w)
        self.by_ticket[w.task.ticket] = w
        if (
            self.policy
            and (w.task.size < min(self.policy.tail, GIANT) or w.task.cohort[0] == "mm2_screen")
            and not w.task.evictions
        ):
            bucket = self.buckets.setdefault(self._bucket(w.task), OrderedDict())
            bucket[w.task.ticket] = w
            if w.task.generation:
                # A stale reader requeues with its original ticket, not a new FIFO age.
                self.buckets[self._bucket(w.task)] = OrderedDict(sorted(bucket.items()))

    def _remove(self, w):
        if self.fair_ticket == w.task.ticket:
            self.fair_ticket = None
        self.pending.remove(w)
        self.by_ticket.pop(w.task.ticket, None)
        key = self._bucket(w.task)
        if key in self.buckets:
            self.buckets[key].pop(w.task.ticket, None)
            if not self.buckets[key]:
                del self.buckets[key]

    def _probe_tick(self, now):
        if not self.probes:
            return
        while True:
            try:
                desc, token, hint = self.probes.results.get_nowait()
            except Empty:
                break
            self.probes.inflight.pop(desc, None)
            self.probes.expiry.pop(desc, None)
            if not hint:
                self.probes.negative[desc] = now + 30
                self.probes.negative.move_to_end(desc)
                if len(self.probes.negative) > 256:
                    self.probes.negative.popitem(last=False)
            w = self.by_ticket.get(token[0])
            if (w and not self.probes.closed.is_set() and not w.task.evictions and not w.task.heavy and not w.io_budget
                    and token[1:] == (w.task.generation, w.probe_epoch) and hint):
                w.hinted_path, w.io_budget = hint
        if any(deadline < now for deadline in self.probes.expiry.values()):
            self.probes.closed.set()
            return
        if now < self.next_probe_scan:
            return
        self.next_probe_scan = now + .25
        window = []
        for _ in range(min(64, len(self.pending))):
            self.probe_cursor %= len(self.pending)
            window.append(self.pending[self.probe_cursor])
            self.probe_cursor += 1
        # Alternate an unmodified FIFO half with expensive/aged first in the
        # remainder. A saturated service never creates extra threads.
        for w in [*window[:32], *sorted(window[32:], key=lambda v: (now-v.queued <= 300, -v.task.base, v.task.ticket))]:
            self.probes.offer(w, now)

    def _start(self, w, now):
        self._remove(w)
        t = w.task
        if not t.generation and not w.future.set_running_or_notify_cancel():
            return False
        t.generation += 1
        a = mummer_attempt.Attempt(self, t)
        a.io_budget, a.hinted_path = w.io_budget, w.hinted_path
        if not a.io_budget:
            t.spiked = False
            a.admit_price, a.admit_upper = self.policy.prices(t)
            t.launch_upper = a.admit_upper
            if t.cohort[0] == "screen":
                t.screen_quote = (a.admit_price, a.admit_upper)
            if self.policy.screen_partition(t):
                self.policy.last_screen_launch = now
            if t.size >= self.policy.tail and t.cohort[0] != "mm2_screen":
                self.policy.last_tail = now
        self.active[t.ticket] = a
        if not a.io_budget and len(self._rows()) >= self.policy.width:
            self.saturated_epoch = True
        self.legacy.pool.submit(self._run, w, a)
        return True

    def _count_bypasses(self):
        if self.bypass_scan is None:
            return True
        older, cost, admitted, at = self.bypass_scan
        start = time.monotonic()
        for _ in range(64):
            w = next(older, None)
            if w is None:
                self.bypass_scan = None
                return True
            if not w.future.cancelled() and cost(w.task) > admitted:
                w.bypasses += 1
                if w.bypassed_at is None:
                    w.bypassed_at = at
            if time.monotonic() - start >= .010:
                break
        self.wake.set()
        return False

    def _pack(self, ready, ordinary, rows, clock, io, quote):
        best = chosen = None
        scan = time.monotonic()
        for _ in range(min(64, len(self.buckets))):
            key, bucket = next(iter(self.buckets.items()))
            self.buckets.move_to_end(key)
            rep = next((v for v in bucket.values() if ready(v) and ordinary(v)), None)
            if rep and self.policy.fits(rep.task, rows, clock, io, quote=quote):
                cost = (*quote(rep.task), rep.task.ticket)
                if best is None or cost < best:
                    best, chosen = cost, rep
            if time.monotonic() - scan >= .010:
                break
        return chosen

    def _aged_priority(self, ready, rows, io, clock, pinned_ticket):
        """Return (priority, ordinary_waiter, heavy_waiter) for aged heavy partitions."""
        p = self.policy
        heavy_cutoff = min(p.tail, GIANT)
        heavy_rows = None
        waiting = heavy_waiter = quote = None
        for w in self.pending:
            t = w.task
            if (w.io_budget or t.size < heavy_cutoff or t.cohort[0] == "mm2_screen" or clock - w.queued <= 300 or not ready(w)
                    or (pinned_ticket is not None and t.size >= heavy_cutoff and t.ticket > pinned_ticket)):
                continue
            if not p.dynamic_screen(t):
                # Preserve the conservative pilot's drain opportunity only when draining
                # unfrozen ordinary work can actually let this aged partition fit.
                cutoff = GIANT if t.size >= GIANT else p.tail
                blockers = [
                    r for r in rows
                    if (r[0].size >= cutoff and r[0].cohort[0] != "mm2_screen") or p.quote_stats(r[0]).frozen
                ]
                if p.fits(t, blockers, clock):
                    return w, waiting, heavy_waiter
                if heavy_waiter is None and p.fits(t, [], clock):
                    heavy_waiter = w
                continue
            if p.screen_wave_paused():
                continue
            # Compare against the actual native AND reader load. Price the active
            # prefix once for this scan; dispatch still rechecks the winner live.
            if quote is None:
                quote = p.quote_wave(rows, io)
            if p.fits(t, rows, clock, quote=quote):
                if heavy_waiter is not None:
                    continue
                return w, waiting, heavy_waiter
            if p.fits(t, [], clock):
                if heavy_rows is None:
                    heavy_rows = [
                        r for r in rows
                        if (r[0].size >= heavy_cutoff and r[0].cohort[0] != "mm2_screen") or p.quote_stats(r[0]).frozen
                    ]
                if p.fits(t, heavy_rows, clock):
                    # Ordinary work is what is blocking this aged heavy partition:
                    # allow one capacity-wave of backfills, then drain ordinary work.
                    if waiting is None:
                        if w.aged_backfills >= p.capacity:
                            return w, None, None
                        waiting = w
                elif heavy_waiter is None:
                    # Already-running heavy/frozen work blocks this aged partition even with
                    # zero ordinary work: block newer heavy/frozen work from jumping ahead,
                    # but keep backfilling fitting ordinary work into idle cores/RAM.
                    heavy_waiter = w
        return None, waiting, heavy_waiter

    def _dispatch(self, now, deadline=float("inf")):
        if self.stop.is_set() or self.loss or self.cancel.is_set() or now >= deadline:
            return
        for w in list(self.pending):
            if w.future.cancelled():
                self._remove(w)
        pressure = (self.pressure_exit or self.relief is not None or self.victim is not None
                    or self.policy.braked or self.policy.alarm)
        if pressure and (self.sample.at < self.last_exit or self.samples_since_exit < 2):
            return
        if self.victim or self.drain_only:
            if self.active:
                return
            if self.drain_only:
                raise RuntimeError("no verified reclaim; drained, refusing optimistic restart")
        self._probe_tick(now)
        p = self.policy
        started = time.monotonic()
        while self.pending and len(self.active) < p.capacity:
            if not self._count_bypasses():
                return
            clock = now + (time.monotonic() - started)
            if clock >= deadline or clock - p.sample.at > 4:
                return
            if any(a.task.heavy for a in self.active.values()):
                return
            rows = self._rows()
            keys = {a.task.key for a in self.active.values()}
            io = sum(a.io_budget for a in self.active.values())
            readers = len(self.active) - len(rows)
            def ready(w):
                return w.task.key not in keys and w.task.after <= clock
            def ordinary(w):
                return (
                    not w.io_budget
                    and not w.task.evictions
                    and (w.task.size < min(GIANT, p.tail) or w.task.cohort[0] == "mm2_screen")
                )
            def fits(w):
                return p.fits(w.task, rows, clock, io)
            heavy = next((w for w in self.pending if w.task.heavy), None)
            fair = self.by_ticket.get(self.fair_ticket)
            if fair is None:
                fair = min((w for w in self.pending if ordinary(w) and ready(w) and w.bypassed_at is not None
                            and clock - w.bypassed_at >= 300), key=lambda w: w.task.ticket, default=None)
                self.fair_ticket = fair.task.ticket if fair else None
            if fair and not ready(fair):
                fair = None  # keep the latch until its duplicate/retry has finished
            heavy_cutoff = min(p.tail, GIANT)
            giants = [r for r in rows if r[0].size >= GIANT and r[0].cohort[0] != "mm2_screen"]
            fair_blockers = (
                [
                    r for r in rows
                    if (r[0].size >= heavy_cutoff and r[0].cohort[0] != "mm2_screen")
                    or p.quote_stats(r[0]).frozen
                    or r[0].cohort == fair.task.cohort
                ]
                if fair else []
            )
            pinned = bool(fair and fair_blockers and not p.fits(fair.task, fair_blockers, clock))
            aged, waiting, heavy_waiter = self._aged_priority(
                ready, rows, io, clock, fair.task.ticket if pinned else None
            )
            priority = heavy or aged or (fair if not pinned else None)
            if priority and priority.io_budget:
                if readers >= 2 or not p.fits_io(priority.io_budget + io, rows, clock):
                    return
                self._start(priority, clock)
                continue
            if priority:
                if heavy and (self.active or not ready(heavy)):
                    return
                candidates = [priority]
            else:
                reader = next((w for w in self.pending if readers < 2 and ready(w) and w.io_budget
                               and p.fits_io(w.io_budget + io, rows, clock)), None)
                if reader:
                    if not p.fits_io(reader.io_budget + io, rows, now + time.monotonic() - started):
                        return
                    if self._start(reader, clock) and waiting:
                        waiting.aged_backfills += 1
                    continue
                candidates = self.pending
            if len(rows) >= p.width or ((p.braked or p.alarm) and self.active):
                return
            packing = not priority and (giants or p.charges(io, rows)[0] >= (p.sample.limit-p.b0-p.reserve)//2)
            quote = p.quote_wave(rows, io) if packing else None
            chosen = slot = None

            def pinned_blocks(w):
                if not pinned:
                    return False
                t = w.task
                if t.size >= heavy_cutoff and t.cohort[0] != "mm2_screen":
                    return w is not aged
                if t.ticket <= fair.task.ticket:
                    return False
                if t.cohort == fair.task.cohort:
                    return True
                return p.quote_stats(t).frozen and not p.fits(fair.task, [(t, 0, 0, 0)], clock)

            def heavy_blocks(w):
                return bool(
                    heavy_waiter and not priority
                    and ((w.task.size >= heavy_cutoff and w.task.cohort[0] != "mm2_screen") or p.quote_stats(w.task).frozen)
                )

            def eligible_ordinary(w):
                return ordinary(w) and not pinned_blocks(w) and not heavy_blocks(w)

            for w in candidates:
                if (
                    w.io_budget
                    or not ready(w)
                    or pinned_blocks(w)
                    or heavy_blocks(w)
                ):
                    continue
                if packing and ordinary(w):
                    # Only change relative ordinary order. Rotate across distinct prices,
                    # not tickets: identical partitions must not monopolize the scan.
                    chosen = self._pack(ready, eligible_ordinary, rows, clock, io, quote)
                    if chosen:
                        slot = w
                        break
                    # Continue looking for special classes without rescanning ordinary buckets.
                    candidates = None
                    break
                if (not w.task.heavy or self.sample.own * 2 > self.sample.limit) and fits(w):
                    chosen = w
                    break
            if candidates is None:
                chosen = next((w for w in self.pending if not ordinary(w) and not w.io_budget
                               and ready(w) and not pinned_blocks(w)
                               and not heavy_blocks(w)
                               and fits(w)), None)
            if chosen is None:
                if not self.active:
                    if p.alarm or p.braked:
                        if self.idle_since is None:
                            self.idle_since = clock
                        if clock - self.idle_since <= 60:
                            return
                    else:
                        self.idle_since = None
                    # A fast native can finish inside its launch sample. Waiting
                    # one meter tick is not evidence that the task cannot fit solo.
                    overdue = next((w for w in self.pending if ready(w) and clock - max(w.queued, w.task.after) > 300
                                    and not (p.dynamic_screen(w.task) and p.screen_wave_paused())), None)
                    if overdue:
                        raise RuntimeError(f"MUMmer no fit: key={overdue.task.key} limit={self.sample.limit} headroom={self.sample.bound}")
                else:
                    self.idle_since = None
                return
            self.idle_since = None
            clock = now + (time.monotonic() - started)
            if clock >= deadline or not p.fits(chosen.task, self._rows(), clock, io):
                return
            if slot is not None and slot is not chosen:
                # Consume this ordinary slot, not another slot ahead of an intervening
                # tail/GIANT. Tickets, wait times and the per-price FIFOs do not move.
                first, picked = self.pending.index(slot), self.pending.index(chosen)
                self.pending[first], self.pending[picked] = chosen, slot
            launched = self._start(chosen, clock)
            if launched and waiting and waiting is not chosen:
                waiting.aged_backfills += 1
            if launched and ordinary(chosen):
                # Snapshot readiness at the actual admission, including non-fitting older
                # work. Charge every bypass, in bounded slices, before another packing pass.
                older = [w for w in self.pending if w.task.ticket < chosen.task.ticket and ready(w) and ordinary(w)]
                if older:
                    quote = quote or p.quote_wave(rows, io)
                    self.bypass_scan = iter(older), quote, quote(chosen.task), clock
                    self._count_bypasses()
            if time.monotonic() - started > .020:
                self.wake.set()
                return

    def _run(self, w, a):
        token = mummer_attempt.current.set(a)
        t = w.task
        exc = None
        retry = miss = False
        failed = []
        try:
            result = w.fn(*w.args)
        except mummer_attempt.NeedsNativePermit as reason:
            miss = True
            replacement = reason.args
        except mummer_attempt.PreemptedForMemory:
            if t.heavy or t.evictions >= 2:
                exc = RuntimeError("protected retry cannot be preempted")
            else:
                retry = True
        except BaseException as error:
            exc = error
        finally:
            mummer_attempt.current.reset(token)
        with self.lock:
            self.active.pop(t.ticket)
            now = time.monotonic()
            # A healthy exit frees a slot, not extra measured headroom. Refill
            # against the same fresh sample and normal fit checks. A pressure
            # exit (including a successful evicted retry) needs fresh samples.
            exceeded = not a.io_budget and (
                a.measured > a.admit_upper or screen_spike(t.screen_quote, a.measured, a.measured)
            )
            froze = False
            if a.measured and not a.io_budget and exceeded:
                if t.screen_quote is not None and self.policy.screen_partition(t):
                    froze = self.policy.record_screen_exceedance(t, a.measured, t.screen_quote, now)
                elif t.size < GIANT or t.cohort[0] == "mm2_screen" or t.screen_quote is not None:
                    self.policy.freeze(t, now)
                    froze = True
            self.pressure_exit = bool(
                (self.pressure_exit and self.samples_since_exit < 2)
                or self.relief is not None or self.victim is not None or self.policy.braked or self.policy.alarm
                or retry or t.evictions or froze or (exceeded and t.screen_quote is None)
            )
            self.last_exit = now
            self.samples_since_exit = 0
            if self.victim is a:
                self.victim = None
                self.release_at = now
            if self.stop.is_set() and (retry or miss):
                exc = RuntimeError("MUMmer controller closed before retry")
            if self.cancel.is_set() and not exc:
                exc = RuntimeError("MUMmer collection cancelled")
            if exc:
                failed = self._abort(exc)
            elif miss:
                w.hinted_path, w.io_budget = replacement or (None, 0)
                w.probe_after = now + 30
                self._enqueue(w)
            elif retry:
                p = a.admit_price
                t.high = max(t.high, a.peak)
                t.evictions += 1
                self.policy.stats(t).danger(t.base, t.high)
                self.policy.freeze(t, now)
                t.heavy = (
                    t.evictions >= 2 or t.high >= max(16 * G, self.sample.limit // 10) or t.high >= 2 * p
                )
                t.after = now + min(300, 30 * 2 ** (t.evictions - 1))
                self._enqueue(w)
            elif a.measured and not a.io_budget:
                self.policy.stats(t).danger(t.base, a.measured)
                if t.key not in self.published:
                    self.policy.stats(t).observe(t.key, t.base, a.measured)
                    self.published.add(t.key)
            t.launch_upper = 0
            t.screen_quote = None  # the next generation must qualify independently
            t.spiked = False
            self.cpu_us += a.cpu_us
            if retry:
                self.lost_us += a.cpu_us
        self.wake.set()
        for other in failed:
            fail_pending(other, exc)
        if exc:
            w.future.set_exception(exc)
        elif not retry and not miss:
            w.future.set_result(result)
