"""Collection-scoped controller. Default mode never constructs this controller."""

from concurrent.futures import Future, InvalidStateError
from contextvars import ContextVar
from dataclasses import dataclass
from itertools import count
import logging
import os
from threading import Event, Lock, Thread
from queue import Empty, Queue
import time

from . import job_headroom, mummer_attempt, mummer_rss
from .mummer_policy import G, GIANT, Policy, Task

log = logging.getLogger(__name__)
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
        self.grant_at = time.monotonic()
        self.grant_busy = False
        self.pending = []
        self.active = {}
        self.tickets = count()
        self.lock = Lock()
        self.stop = Event()
        self.wake = Event()
        self.failure = None
        self.loss = False
        self.transient_misses = 0
        self.victim = None
        self.release_at = 0
        self.relief = None
        self.signals = []
        self.drain_only = False
        self.sample = sample
        self.last_exit = 0
        self.samples_since_exit = 0
        self.shadow_active = {}
        self.critical_since = None
        self.cpu_us = self.lost_us = 0
        self.published = set()
        self.thread = (
            Thread(target=self._loop, name="mummer-watchdog", daemon=True) if mode == "adaptive" else None
        )
        if self.thread:
            self.thread.start()

    def close(self):
        self.stop.set()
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

    def submit_task(self, size, query, fn, args, key, cohort, io_budget=0):
        t = Task(key, cohort, size, self.legacy.base(size, query), next(self.tickets))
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
                        print(
                            f"LGZ MUMmer shadow: key={key} admit={projected} prices={self.policy.prices(t)}",
                            flush=True,
                        )
                    else:
                        print(
                            f"LGZ MUMmer shadow: key={key} recommendation=legacy reason=no-verified-sample",
                            flush=True,
                        )
                    self.shadow_active[t.ticket] = t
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

            return self.legacy.submit(size, query, shadow, ())
        work = Work(t, fn, args, Future(), time.monotonic(), query, io_budget)
        with self.lock:
            if self.failure:
                work.future.set_exception(self.failure)
            else:
                self.pending.append(work)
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
                print(
                    f"LGZ MUMmer: fast capability lost ({reason}); drain to legacy",
                    flush=True,
                )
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
                print(
                    f"LGZ MUMmer: fast capability lost ({reason}); drain to legacy",
                    flush=True,
                )
                return
            self.transient_misses = 0
            self.sample = s
            for a, g, i, r in readings:
                if a.group != g or a.serial != i:
                    continue
                if not r:
                    a.rss = a.private = 0
                    if now - getattr(a, "seen_at", a.started) > 4 and a.phase == "building":
                        self.loss = True
                    continue
                a.seen_at = now
                a.rss, peak, a.private = r
                a.peak = max(a.peak, peak)
            active = self._rows()
            self.policy.tick(s, active, bool(self.pending))
            if s.at > self.last_exit:
                self.samples_since_exit += 1
            if isinstance(s, job_headroom.AdmissionSample):
                # RSS omits page cache/kernel charges, and a shared ancestor may
                # include siblings. Use these for pacing, never to request a kill.
                return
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
                    log.warning("No verified reclaim; draining without further signals")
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
        print(
            f"LGZ MUMmer memory eviction request: key={victim.task.key} generation={victim.task.generation} pgid={victim.group}",
            flush=True,
        )
        return True

    def _rows(self):
        return [(a.task, a.rss, a.peak, a.private) for a in self.active.values() if not a.io_budget]

    def _abort(self, exc):
        self.failure = exc
        self.cancel.set()
        work, self.pending = self.pending, []
        return work

    def _loop(self):
        due = time.monotonic()
        try:
            while not self.stop.is_set():
                now = time.monotonic()
                if not self.loss and now >= due:
                    self._epoch()
                    due = now + self.POLL_SECONDS
                transfer = []
                with self.lock:
                    if self.cancel.is_set():
                        raise RuntimeError("MUMmer collection cancelled")
                    if self.loss:
                        if not self.active:
                            transfer, self.pending = self.pending, []
                    elif self.sample.at >= self.last_exit:
                        self._dispatch(time.monotonic())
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
            f = self.legacy.submit(w.task.size, w.query, w.fn, w.args)
        except BaseException as exc:
            fail_pending(w, exc)
            return

        def done(inner):
            try:
                w.future.set_result(inner.result())
            except BaseException as exc:
                w.future.set_exception(exc)

        f.add_done_callback(done)

    def _dispatch(self, now):
        self.pending[:] = [w for w in self.pending if not w.future.cancelled()]
        if self.relief is not None and self.samples_since_exit < 2:
            return
        if self.victim or self.drain_only:
            if self.active:
                return
            if self.drain_only:
                raise RuntimeError("no verified reclaim; drained, refusing optimistic restart")
        if any(a.task.heavy for a in self.active.values()):
            return
        io = sum(a.io_budget for a in self.active.values())
        readers = sum(bool(a.io_budget) for a in self.active.values())
        rows = self._rows()
        aged = next(
            (
                w
                for w in self.pending
                if w.task.size >= self.policy.tail
                and now - w.queued > 300
                and self.policy.fits(
                    w.task,
                    [
                        row
                        for row in rows
                        if row[0].size >= (GIANT if w.task.size >= GIANT else self.policy.tail)
                    ],
                    now,
                )
            ),
            None,
        )
        protected = next((w for w in self.pending if w.task.heavy), None)
        if not protected and not aged:
            for w in list(self.pending):
                if readers >= 2 or len(self.active) >= self.policy.capacity:
                    break
                if not w.io_budget or not self.policy.fits_io(w.io_budget + io, self._rows(), now):
                    continue
                self.pending.remove(w)
                if not w.task.generation and not w.future.set_running_or_notify_cancel():
                    continue
                w.task.generation += 1
                a = mummer_attempt.Attempt(self, w.task)
                a.io_budget = w.io_budget
                self.active[w.task.ticket] = a
                readers += 1
                io += w.io_budget
                self.legacy.pool.submit(self._run, w, a)
        # Do not turn an old ordinary queue into a permanently serial drain lane.
        blocking = protected
        if aged and not protected and self.active and len(rows) < self.policy.width:
            if not self.policy.fits(aged.task, rows, now, io):
                return
        for w in [blocking] if blocking else list(self.pending):
            t = w.task
            if len(self.active) >= self.policy.capacity:
                break
            if len(self.active) - readers >= self.policy.width or self.policy.braked or self.policy.alarm:
                if self.active:
                    break
            if blocking and self.active:
                break
            if t.heavy and self.sample.own * 2 <= self.sample.limit and now - max(w.queued, t.after) <= 300:
                break
            if now < t.after or any(a.task.key == t.key for a in self.active.values()):
                continue
            if (t.heavy and self.sample.own * 2 <= self.sample.limit) or not self.policy.fits(
                t, self._rows(), now, io
            ):
                if not self.active and now - max(w.queued, t.after) > 300:
                    raise RuntimeError(
                        f"MUMmer no fit: key={t.key} limit={self.sample.limit} headroom={self.sample.bound}"
                    )
                continue
            self.pending.remove(w)
            if not t.generation and not w.future.set_running_or_notify_cancel():
                continue
            t.generation += 1
            a = mummer_attempt.Attempt(self, t)
            a.admit_price, a.admit_upper = self.policy.prices(t)
            self.active[t.ticket] = a
            if t.size >= self.policy.tail:
                self.policy.last_tail = now
            self.legacy.pool.submit(self._run, w, a)

    def _run(self, w, a):
        token = mummer_attempt.current.set(a)
        t = w.task
        exc = None
        retry = miss = False
        failed = []
        try:
            result = w.fn(*w.args)
        except mummer_attempt.NeedsNativePermit:
            miss = True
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
            self.last_exit = now
            self.samples_since_exit = 0
            if self.victim is a:
                self.victim = None
                self.release_at = now
            if self.cancel.is_set() and not exc:
                exc = RuntimeError("MUMmer collection cancelled")
            if exc:
                failed = self._abort(exc)
            elif miss:
                w.io_budget = 0
                self.pending.append(w)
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
                w.queued = now
                self.pending.append(w)
            elif a.measured:
                if a.measured > a.admit_upper and t.size < (1 << 27):
                    self.policy.freeze(t, now)
                self.policy.stats(t).danger(t.base, a.measured)
                if t.key not in self.published:
                    self.policy.stats(t).observe(t.key, t.base, a.measured)
                    self.published.add(t.key)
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
