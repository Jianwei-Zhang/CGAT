"""Adaptive admission and local procfs regressions; no scheduler or native tools needed."""
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
from queue import Queue
import shutil
import subprocess
import sys
import tempfile
import threading
from threading import Event
import time
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

from server.tools.lgz_core import job_headroom as meter
from server.tools.lgz_core.mummer_controller import Controller
from server.tools.lgz_core.mummer_policy import G, GIANT, TAIL_PROBE_ROWS, Policy, Task
from server.tools.lgz_core.repair_mummer import MemoryGate


def sample(limit=320, cls=meter.JobProcSample):
    return cls(0, limit * G, (limit - 2) * G, (limit - 2) * G, 400 * G, 0, "/job")


def task(i, size=3_000_000, query="1D"):
    return Task(str(i), ("full", "recipe", query, size.bit_length()), size,
                MemoryGate.base(size, 489_267_806), i)


def row(t):
    return (t, 0, 0, 0)


class Admission(unittest.TestCase):
    def test_48_same_band_native_permits_progress_from_blind_to_measured_to_warm(self):
        s = sample()
        p = Policy(s, 64, GIANT, 32 * G)
        pending = [task(i, 3_000_000 + i) for i in range(48)]
        active = []
        peak = 18 * G // 10
        c = p.stats(pending[0])

        def fill(at):
            while pending and p.fits(pending[0], active, at):
                active.append(row(pending.pop(0)))

        fill(0)
        self.assertEqual(len(active), 8)
        p.tick(s._replace(at=120), active, True)
        self.assertEqual(p.width, 10)
        fill(120)
        self.assertEqual(len(active), 8)  # Width is not a license for a ninth blind probe.
        for i in range(48):
            t, *_ = active.pop(0)
            c.observe(t.key, t.base, peak)
            fill(120)
            if i in (2, 3):
                self.assertEqual(len(active), 8 if i == 2 else p.width)
            if i in (3, 31):
                price, high = p.prices(t)
                self.assertGreaterEqual(high, peak)
                if i == 3:
                    self.assertEqual(price, max(2 * t.base, (3 * peak + 1) // 2))
                    self.assertEqual(high, max(price, 2 * peak))
                else:
                    self.assertLess(price, 2 * t.base)  # existing warm p90 formula
        self.assertEqual((len(c.rows), pending, active), (48, [], []))

    def test_controller_dispatches_eight_live_children_before_any_completion(self):
        # A pipe holds each fixture child alive without sleep-based overlap assertions.
        ready, release = Queue(), Event()

        def worker():
            with subprocess.Popen([sys.executable, "-I", "-S", "-c", "import sys; sys.stdin.read()"],
                                  stdin=subprocess.PIPE) as child:
                ready.put(child)
                release.wait()
                child.communicate()

        with ThreadPoolExecutor(max_workers=64) as pool:
            legacy = SimpleNamespace(capacity=64, tail=GIANT, sizes=[], base=MemoryGate.base, pool=pool)
            now = time.monotonic()
            # Drive a single watchdog dispatch explicitly; no live scheduler grant.
            gate = Controller(legacy, Event(), "manual", None, sample()._replace(at=now), 32 * G)
            for i in range(48):
                t = task(i)
                gate.submit_task(t.size, 489_267_806, worker, (), t.key, t.cohort)
            try:
                with gate.lock:
                    gate._dispatch(now)
                    self.assertEqual((len(gate.active), len(gate.pending)), (8, 40))
                children = [ready.get(timeout=5) for _ in range(8)]
                self.assertEqual(len({child.pid for child in children if child.poll() is None}), 8)
            finally:
                release.set()
                gate.close()

    def test_blind_wave_cannot_spend_top_two_spike_discount_or_io_reservation(self):
        p = Policy(sample(), 64, GIANT, 32 * G)
        tasks = [task(i) for i in range(8)]
        uppers = sum(p.prices(t)[1] for t in tasks)
        margin = 16 * G
        io = p.sample.limit - p.b0 - p.reserve - margin - uppers
        active = [row(t) for t in tasks[:-1]]
        self.assertTrue(p.fits(tasks[-1], active, 0, io))
        self.assertFalse(p.fits(tasks[-1], active, 0, io + 1))
        p.debt = 1
        self.assertFalse(p.fits(tasks[-1], active, 0, io))
        p.debt = 0
        for field, room in (("bound", p.reserve), ("host", 16 * G)):
            p.sample = sample()._replace(**{field: room + margin + uppers + io - 1})
            self.assertFalse(p.fits(tasks[-1], active, 0, io))

    def test_tight_unverified_or_constrained_samples_keep_legacy_pilots(self):
        for s in (sample(16), sample(80, meter.ProcSample), sample(cls=meter.ProcSample),
                  sample(80)._replace(own=52*G), sample(80)._replace(host=31*G),
                  sample(80)._replace(bound=27*G),
                  sample()._replace(host=60 * G), sample()._replace(bound=60 * G)):
            p = Policy(s, 64, GIANT, s.limit // 10)
            t = task(0)
            self.assertEqual(p.width, 2)
            self.assertGreaterEqual(p.prices(t)[1], max(8 * t.base, s.limit // 5))
            self.assertFalse(p.fits(t, [row(task(1))], 0))
            self.assertFalse(p.fits(t, [], 0, s.limit - p.b0 - p.reserve))

    def test_verified_grants_price_blind_screen_and_full_waves_by_budget(self):
        for limit, width in [(32, 2), (48, 4), (64, 6), (80, 8),
                             (112, 8), (160, 8), (320, 8), (440, 8)]:
            for cls in (meter.FastSample, meter.AdmissionSample, meter.JobProcSample):
                with self.subTest(limit=limit, meter=cls.__name__):
                    s = sample(limit, cls)
                    reserve = min(32*G, max(8*G, 15*s.limit//100))
                    p = Policy(s, 64, GIANT, reserve)
                    self.assertEqual(p.width, width)
                    for kind, base in [('screen', G//2), ('full', 2*G)]:
                        active = []
                        for i in range(width + 1):
                            t = Task(str(i), (kind, 'recipe', 'q', 20), 1<<20, base, i)
                            self.assertEqual(p.prices(t)[1], 8*base)
                            if not p.fits(t, active, 0):
                                break
                            active.append(row(t))
                        margin = min(16*G, s.limit//12) if cls == meter.JobProcSample else 0
                        budget = min(s.own-reserve, s.bound-reserve, s.host-min(16*G,15*s.limit//100)) - margin
                        self.assertEqual(len(active), min(width, budget//(8*base)))
                        if len(active) < width:
                            self.assertFalse(p.within_budget(*p.candidate_charges(t, active, 0)))
                            self.assertFalse(p.fits(t, active, 0, quote=p.quote_wave(active, 0)))

    def test_24_gib_probe_boundary_needs_at_least_16_gib_after_reserve(self):
        s = sample(24)
        p = Policy(s, 32, GIANT, 6*G)
        self.assertEqual((p._probe_room(), p.width), (16*G, 2))
        p = Policy(s, 32, GIANT, 6*G+1)
        self.assertEqual((p._probe_room(), p.width), (0, 2))
        self.assertFalse(p.fits(task(1), [row(task(0))], 0))

    def test_fast_measured_screen_waves_widen_until_individual_fit_fails(self):
        for limit in (48, 64, 80):
            s = sample(limit)
            p = Policy(s, 64, GIANT, s.limit//10)
            def screen(i):
                return Task(str(i), ('screen', 'recipe', 'windows', 20), 1<<20, G//2, i)
            # Four distinct successful numerical keys, not cache hits. The
            # intermediate (not yet warm) upper for this small cohort is 2 GiB.
            for i in range(4):
                p.stats(screen(i)).observe(str(i), G//2, G//2)
            start_width = p.width
            saturated = True
            for at in range(2, 242, 2):
                p.tick(s._replace(at=at), [], True, saturated=saturated)
                wave = []
                while p.fits(screen(len(wave)+4), wave, at):
                    wave.append(row(screen(len(wave)+4)))
                saturated = len(wave) == p.width
            self.assertGreater(len(wave), start_width)
            self.assertLess(len(wave), p.width)
            self.assertTrue(p.within_budget(*p.charges(0, wave)))
            self.assertFalse(p.within_budget(*p.candidate_charges(screen(100), wave, 0)))

    def test_saturated_between_polls_ramps_only_with_verified_spare_room(self):
        s = sample(320)
        p = Policy(s, 64, GIANT, 32*G)
        # Small measured workers all finish before each poll. No active-row
        # count in these snapshots would ever justify growing the width alone.
        for at in range(2, 241, 2):
            previous = p.width
            p.tick(s._replace(at=at), [], True, saturated=True)
            self.assertLessEqual(p.width-previous, max(2, (previous+3)//4))
            if at < 60:
                self.assertEqual(p.width, 8)
        self.assertEqual(p.width, 64)
        for running, pending in [(False, True), (True, False)]:
            p = Policy(s, 64, GIANT, 32*G)
            p.tick(s._replace(at=120), [], pending, saturated=running)
            self.assertEqual((p.width, p.epoch), (8, 120))
        p = Policy(s, 64, GIANT, 32*G)
        p.tick(s._replace(at=58), [], True, saturated=True)
        # Live growth creates debt, even though the limit and free-room test pass.
        high = s._replace(at=60, own=s.own-2*G, bound=s.bound-2*G)
        p.tick(high, [], True, saturated=True)
        self.assertGreaterEqual(p.debt*4, p._probe_room())
        self.assertEqual(p.width, 8)
        p.tick(high._replace(at=62, own=10*G), [], True, saturated=True)
        self.assertTrue(p.alarm and p.braked)
        self.assertEqual(p.width, 4)
        self.assertFalse(p.fits(task(1), [], 62))

    def test_small_wide_ramp_tail_giant_freeze_and_pressure(self):
        p = Policy(sample(48, meter.AdmissionSample), 64, 1 << 26, 8 * G)
        self.assertEqual(p.width, 4)
        p.tick(p.sample._replace(at=30), [row(task(i)) for i in range(4)], True)
        self.assertEqual(p.width, 6)
        p = Policy(sample(), 64, 1 << 26, 32 * G)
        for size in (GIANT, p.tail):
            t = task(0, size)
            self.assertGreaterEqual(p.prices(t)[0], p.sample.limit // 3)
            self.assertFalse(p.fits(t, [row(task(1, size))], 0))
            self.assertFalse(p.fits(t, [row(task(1, size, "A")), row(task(2, size, "B"))], 0))
        t = task(0)
        peak = p.prices(t)[1] + 1
        p.tick(p.sample._replace(at=2), [(t, peak, peak, 0)], True)
        self.assertTrue(p.stats(t).frozen)
        self.assertEqual(p.width, 4)
        self.assertFalse(p.fits(task(1), [row(t)], 2))
        p.tick(p.sample._replace(at=4, own=112 * G), [], True)
        self.assertTrue(p.braked)
        self.assertFalse(p.fits(t, [], 4))


class MeasuredTailAdmission(unittest.TestCase):
    cutoff = 12 << 20  # deliberately bisects the 8..16 MiB band

    def tail(self, i, query="2D"):
        return task(i, self.cutoff, query)

    def test_96_light_tails_calibrate_then_fill_width_without_stagger(self):
        for cls in (meter.FastSample, meter.JobProcSample, meter.AdmissionSample):
            with self.subTest(contract=cls.__name__):
                s = sample(440, cls)
                p = Policy(s, 88, self.cutoff, 32 * G)
                tasks = [self.tail(i) for i in range(96)]
                running = []  # (admission time, task); synthetic 400 s, 2 GiB each
                launched = done = widest = 0
                for at in range(0, 16000, 10):
                    for start, t in running[:]:
                        if at - start >= 400:
                            p.stats(t).observe(t.key, t.base, 2 * G)
                            running.remove((start, t))
                            done += 1
                    if done == len(tasks):
                        break
                    active = [(t, 2 * G, 2 * G, 2 * G) for _, t in running]
                    room = s.own - 2 * G * len(active)
                    p.tick(s._replace(at=at, own=room, bound=room), active, launched < len(tasks))
                    while launched < len(tasks) and p.fits(tasks[launched], active, at):
                        active.append(row(tasks[launched]))
                        running.append((at, tasks[launched]))
                        p.last_tail = at
                        launched += 1
                    if done < TAIL_PROBE_ROWS:
                        self.assertEqual(len(active), 1)
                    elif done == TAIL_PROBE_ROWS and at == 400 * TAIL_PROBE_ROWS:
                        self.assertEqual(len(active), 8)  # same dispatch, not 30 s apart
                    widest = max(widest, len(active))
                self.assertEqual(done, 96)
                self.assertGreater(widest, 12)

    def test_pilots_require_distinct_local_tail_successes_not_ordinary_or_peer_votes(self):
        p = Policy(sample(440), 88, self.cutoff, 32 * G)
        t, peer = self.tail(1), self.tail(2, "3D")
        below = task(3, self.cutoff - 1, "2D")
        self.assertEqual(below.cohort, t.cohort)
        for i in range(32):
            p.stats(below).observe(str(i), below.base, 2 * G)
        self.assertTrue(p.fits(peer, [row(t)], 0))
        self.assertFalse(p.fits(self.tail(4, "1D"), [row(t), row(peer)], 0))
        for i in range(TAIL_PROBE_ROWS):
            p.stats(peer).observe(str(i), peer.base, 60 * G)
            p.stats(t).observe("replay", t.base, 2 * G)
            p.stats(t).observe(str(i), t.base, 0)
        self.assertFalse(p.fits(self.tail(5), [row(t)], 0))
        self.assertGreaterEqual(p.prices(t)[0], (p.sample.limit + 2) // 3)
        for i in range(TAIL_PROBE_ROWS - 1):
            p.stats(t).observe(str(i), t.base, 2 * G)
        self.assertEqual(p.prices(t)[0], 60 * G)  # peer high remains a danger floor
        self.assertTrue(p.fits(self.tail(6, "1D"), [row(t), row(t)], 0))

    def test_heavy_tail_upper_is_reserved_for_every_worker_and_io(self):
        p = Policy(sample(440), 88, self.cutoff, 32 * G)
        t = self.tail(0)
        for i in range(40):  # warm p90 must not erase an early heavy observation
            p.stats(t).observe(str(i), t.base, (60 if i == 0 else 2) * G)
        self.assertEqual(p.prices(t), (90 * G, 120 * G))
        active = []
        for i in range(3):
            self.assertTrue(p.fits(self.tail(i), active, 0))
            active.append(row(self.tail(i)))
        self.assertFalse(p.fits(self.tail(4), active, 0))
        io = min(p.sample.bound - p.reserve, p.sample.host - 16 * G) - (16 + 3 * 120) * G
        self.assertTrue(p.fits_io(io, active, 0))
        self.assertFalse(p.fits_io(io + 1, active, 0))
        p.debt = 1
        self.assertFalse(p.fits_io(io, active, 0))
        width = p.width
        spike = 121 * G
        p.tick(p.sample._replace(at=2), [(t, spike, spike, 0)], True)
        self.assertTrue(p.stats(t).frozen)
        self.assertEqual(p.width, width // 2)
        self.assertFalse(p.fits(self.tail(5), [row(t)], 2))

    def test_unverified_or_lost_room_cannot_use_measured_fast_path(self):
        for s in (sample(440, meter.ProcSample), sample(440)._replace(own=280 * G),
                  sample(440)._replace(host=60 * G), sample(440)._replace(bound=80 * G)):
            p = Policy(sample(440), 88, self.cutoff, 32 * G)
            t = self.tail(0)
            for i in range(TAIL_PROBE_ROWS):
                p.stats(t).observe(str(i), t.base, 2 * G)
            self.assertTrue(p.fits(self.tail(1), [row(t)], 0))
            p.sample = s
            self.assertFalse(p.fits(self.tail(1), [row(t)], 0))
            self.assertGreaterEqual(p.prices(t)[0], (s.limit + 2) // 3)

    def test_giant_boundary_and_maize_peak_keep_original_floor_and_cap(self):
        p = Policy(sample(440), 88, self.cutoff, 32 * G)
        for size in (GIANT, 270_000_000):
            t = task(0, size)
            self.assertFalse(p.fits(task(1, size), [row(t)], 0))
            for i in range(32):
                p.stats(t).observe(str(i), t.base, 97 * G)
            price = max((440 * G + 2) // 3, 16 * t.base, (5 * 97 * G + 3) // 4)
            self.assertEqual(p.prices(t), (price, price))
            self.assertTrue(p.fits(task(1, size), [row(t)], 0))
            self.assertFalse(p.fits(task(2, size), [row(t), row(task(1, size))], 0))

    def test_screen_giant_donor_fits_160gib_while_full_keeps_16x_floor(self):
        # A 311 Mb maize donor under direct gap-window screening has base ~9.3 GiB.
        # Full-chromosome GIANT still keeps 16*base (148.3 GiB), whereas screen
        # reserves the full cold upper of 4*base (37.1 GiB) with verified room.
        s = sample(160, meter.JobProcSample)._replace(
            own=148 * G, bound=148 * G, host=300 * G
        )
        p = Policy(s, 32, self.cutoff, 24 * G)
        maize_bp = 311_000_000
        base = 32 * maize_bp + 4 * 6_300_000
        screen_t = Task("s1", ("screen", "t", "chr1", "b"), maize_bp, base, 1)
        full_t = Task("f1", ("full", "t", "chr1", "b"), maize_bp, base, 2)
        self.assertEqual(p.prices(screen_t), (3 * base, 4 * base))
        self.assertTrue(p.fits(screen_t, [], 0))
        self.assertEqual(p.prices(full_t), (16 * base, 16 * base))
        self.assertFalse(p.fits(full_t, [], 0))
        # Observed high peak on a screen GIANT still raises price immediately.
        p.stats(screen_t).observe("s1", base, 70 * G)
        self.assertEqual(p.prices(screen_t), (105 * G, 140 * G))


class MeasuredScreenGiantAdmission(unittest.TestCase):
    def giant(self, i, query="A", kind="screen", size=210_000_000):
        return Task(str(i), (kind, "recipe", query, size.bit_length()), size,
                    MemoryGate.base(size, 400_000), i)

    def train(self, p, t, peak):
        for i in range(TAIL_PROBE_ROWS):
            p.stats(t).observe(str(i), t.base, peak)

    def test_measured_screen_reserves_every_calibrated_upper(self):
        for cls in (meter.FastSample, meter.AdmissionSample, meter.JobProcSample):
            for limit, base, reserve, peak in ((160, 2, 24, 18), (160, 15, 24, 15), (160, 15, 24, 16),
                                               (160, 15, 24, 18), (320, 32, 32, 20), (320, 32, 32, 25)):
                with self.subTest(cls=cls, limit=limit, peak=peak):
                    s = sample(limit, cls)._replace(own=(limit - base) * G, bound=(limit - base) * G)
                    p = Policy(s, 32, GIANT, reserve * G)
                    t = self.giant(0)
                    self.train(p, t, peak * G)
                    upper = max(4 * t.base, (135 * peak * G + 99) // 100)
                    self.assertEqual(p.prices(t), (peak * G, upper))
                    margin = min(16 * G, s.limit // 12) if cls is meter.JobProcSample else 0
                    count = (s.limit - p.b0 - p.reserve - margin) // upper
                    if (cls, limit, base, peak) == (meter.FastSample, 160, 2, 18):
                        self.assertEqual(count, 5)
                        self.assertLessEqual(5 * upper, 134 * G)
                    self.assertEqual(p.width, 8)
                    p.width = p.capacity  # isolate the budget limit from the ramp limit
                    rows = [row(self.giant(i)) for i in range(count)]
                    self.assertTrue(p.fits(t, rows[:-1], 0))
                    self.assertFalse(p.fits(t, rows, 0))
                    self.assertEqual(p.quote_wave(rows[:-1], 1)(t), (margin + count * upper + 1,) * 2)
                    spare = s.limit - p.b0 - p.reserve - margin - count * upper
                    self.assertTrue(p.fits(t, rows[:-1], 0, io_budget=spare))
                    p.debt = 1
                    self.assertFalse(p.fits(t, rows[:-1], 0, io_budget=spare))

    def test_five_delayed_giant_screens_cannot_overcommit_160_gib(self):
        s = sample(160, meter.FastSample)._replace(own=158 * G, bound=158 * G)
        p = Policy(s, 32, GIANT, 24 * G)
        self.train(p, self.giant(0), 18 * G)
        active = []
        for i in range(1, 7):
            now = 2*i
            p.tick(s._replace(at=now), active, True)
            t = self.giant(i)
            if i == 6:
                self.assertFalse(p.fits(t, active, now))
                break
            self.assertTrue(p.fits(t, active, now))
            t.screen_quote = p.prices(t)
            t.launch_upper = t.screen_quote[1]
            p.last_screen_launch = now
            active.append(row(t))
        simultaneous = sum(t.launch_upper for t, *_ in active)
        self.assertEqual(len(active), 5)
        self.assertEqual(p.charges(0, active), (simultaneous, simultaneous))
        self.assertLessEqual(simultaneous + p.b0 + p.reserve, s.limit)

    def test_simultaneous_uppers_across_measured_cohorts(self):
        p = Policy(sample(), 32, GIANT, 32 * G)
        rows = []
        for i, peak in enumerate([18, 24, 16, 22]):
            t = self.giant(i, query=str(i))
            self.train(p, t, peak * G)
            rows.append((t, 3 * G, 0, 2 * G))
        total = 16 * G + sum(p.prices(t)[1] for t, *_ in rows)
        self.assertEqual(p.charges(0, rows), (total, total - 8 * G))

    def test_mixed_giants_keep_full_cap_and_peer_outliers_only_price_cold_or_frozen(self):
        t, peer, full = self.giant(10), self.giant(11, "B"), self.giant(12, kind="full")
        p = Policy(sample(440), 32, GIANT, 32 * G)
        self.assertTrue(p.fits(t, [row(t), row(peer)], 0))
        self.assertFalse(p.fits(t, [row(t), row(full)], 0))
        self.assertFalse(p.fits(full, [row(t), row(t)], 0))
        for size in (t.size, 32 << 20, 10 << 20):
            with self.subTest(size=size):
                p.tail = 32 << 20
                t, peer = self.giant(10, size=size), self.giant(11, "B", size=size)
                p.stats(peer).danger(peer.base, 60 * G)
                self.assertGreaterEqual(p.prices(t)[1], 69 * G)
                active = self.giant(12, size=size)
                if p.screen_partition(active):
                    active.screen_quote = p.prices(active)
                for n in range(32):
                    p.stats(t).observe(str(n), t.base, 16 * G)
                    if n >= (3 if size < p.tail else 0):
                        self.assertLess(p.prices(t)[1], 60 * G)
                        self.assertEqual(p.quote_wave([], 0)(t), p.candidate_charges(t, [], 0))
                if active.screen_quote:
                    self.assertGreaterEqual(p.charge_row(active, 0, 0, False)[0], 69 * G)
                p.freeze(t, 1)
                # Measured frozen screen cohorts keep query-local evidence under verified calm room.
                self.assertLess(p.prices(t)[1], 60 * G)
                self.assertEqual(p.quote_wave([], 0)(t), p.candidate_charges(t, [], 0))
                # Cold frozen cohorts and pressure fallbacks still pull in the cross-cohort outlier.
                cold_frozen = self.giant(13, "C", size=size)
                p.freeze(cold_frozen, 1)
                self.assertGreaterEqual(p.prices(cold_frozen)[1], 69 * G)
                p.braked = True
                self.assertGreaterEqual(p.prices(t)[1], 69 * G)
                p.braked = False

    def test_shared_host_and_lost_verified_room_restore_pilot(self):
        # Dynamic screen stays active down to >40% free (<=60% used) on verified
        # job meters, and falls back to L/3 pilot once own <= 40% L or on shared host.
        for s in (sample(320, meter.ProcSample), sample()._replace(own=128 * G),
                  sample()._replace(bound=60 * G), sample()._replace(host=55 * G)):
            p = Policy(sample(), 32, GIANT, 32 * G)
            t = self.giant(0)
            self.train(p, t, 16 * G)
            p.sample = s
            self.assertEqual(p.prices(t), ((s.limit + 2) // 3,) * 2)
            self.assertFalse(p.fits(t, [row(t), row(t)], 0))

        # Between 40% and 65% free (e.g. 50% used on 160/320 GiB), dynamic screen
        # remains active instead of collapsing to L/3 drain.
        for cls in (meter.FastSample, meter.JobProcSample):
            s = sample(160, cls)._replace(own=80 * G, bound=80 * G, host=200 * G)
            p = Policy(sample(160, cls), 32, GIANT, 24 * G)
            t = self.giant(0)
            self.train(p, t, 12 * G)
            p.sample = s
            self.assertTrue(p.dynamic_screen(t))
            self.assertEqual(p.prices(t), (max(2 * t.base, 12 * G), max(4 * t.base, 24 * G)))

        # A running generation cannot release its launch reservation just
        # because the meter stopped qualifying its cohort for new admissions.
        p = Policy(sample(320), 32, GIANT, 32 * G)
        self.train(p, t, 72 * G)
        t.screen_quote = p.prices(t)
        p.sample = p.sample._replace(own=128 * G)
        self.assertEqual(p.prices(self.giant(1)), ((320 * G + 2) // 3,) * 2)
        h = max(t.screen_quote[1], p.prices(t)[1])
        self.assertEqual(p.charge_row(t, 0, 0, False), (h, h, 0))

    def test_live_spike_recalibrates_mild_then_freezes_on_severe_or_repeat_or_pressure(self):
        # 1) Mild first exceedance while ample verified room remains (>40% free)
        #    recalibrates cohort danger upward without cutting width or L/3 freeze.
        base_s = sample(320)._replace(own=205 * G, bound=205 * G)
        p = Policy(base_s, 32, GIANT, 32 * G)
        p.width = 8
        t = self.giant(10)
        t.base = 10 * G
        self.train(p, t, 16 * G)
        t.screen_quote = p.prices(t)
        self.assertEqual(t.screen_quote, (20 * G, 40 * G))
        # Staying inside reserved upper bound (36G <= 40G) is NOT a spike.
        p.tick(base_s._replace(at=2), [(t, 36 * G, 36 * G, 0)], True)
        self.assertFalse(p.stats(t).frozen)
        self.assertEqual(p.stats(t).spikes, 0)
        # Mild first exceedance (42G > 40G, <= 60G, <= L/4=80G) recalibrates without freezing.
        p.tick(base_s._replace(at=4), [(t, 42 * G, 42 * G, 0)], True)
        self.assertFalse(p.stats(t).frozen)
        self.assertEqual(p.width, 8)
        self.assertEqual(p.stats(t).spikes, 1)
        self.assertGreaterEqual(p.prices(self.giant(11))[1], (135 * 42 * G + 99) // 100)

        # 2) A second distinct task exceeding its launch quote DOES freeze.
        t2 = self.giant(12)
        t2.base = 10 * G
        t2.screen_quote = (24 * G, 40 * G)
        p.tick(base_s._replace(at=6), [(t2, 42 * G, 42 * G, 0)], True)
        self.assertTrue(p.stats(t2).frozen)
        self.assertEqual(p.width, 4)

        # 3) A single severe spike (> max(1.5*H, L/4)) freezes immediately,
        #    and heavy screen unfreezes after 4 quiet completions & 120s quiet.
        p2 = Policy(base_s, 32, GIANT, 32 * G)
        p2.width = 8
        s1 = self.giant(20)
        s1.base = 10 * G
        self.train(p2, s1, 16 * G)
        s1.screen_quote = p2.prices(s1)
        p2.tick(base_s._replace(at=4), [(s1, 2 * G, 81 * G, 0)], True)
        self.assertTrue(p2.stats(s1).frozen)
        self.assertEqual(p2.width, 4)
        self.assertEqual(p2.prices(s1), ((3 * 81 * G + 1) // 2,) * 2)
        self.assertFalse(p2.fits(s1, [row(s1)], 4))
        for k in range(4):
            p2.stats(s1).observe(f"recover-{k}", s1.base, 16 * G)
        p2.tick(base_s._replace(at=130), [(s1, 10 * G, 16 * G, 0)], True)
        self.assertFalse(p2.stats(s1).frozen)
        self.assertEqual(p2.stats(s1).spikes, 0)

    def controller(self):
        s = sample(160)._replace(own=145 * G, bound=145 * G, host=300 * G)
        legacy = MagicMock(capacity=32, tail=32 << 20)
        legacy.base.side_effect = MemoryGate.base
        return Controller(legacy, Event(), "manual", (None, "", s.limit), s, 24 * G)

    def test_snapshot_is_rate_limited_and_does_not_touch_fairness_or_lru(self):
        ctrl = self.controller()
        t = self.giant(0)
        ctrl.submit_task(t.size, 400_000, lambda: None, (), t.key, t.cohort)
        p = ctrl.policy
        self.train(p, self.giant(1, 'other'), G)
        p.braked = True
        before = list(p.cohorts), p.epoch, list(ctrl.pending), ctrl.fair_ticket, p.last_screen_launch
        snapshots = [ctrl._state_line(at, []) for at in (0, 1, 59, 60)]
        self.assertEqual([s is not None for s in snapshots], [True, False, False, True])
        self.assertIn('first_refusal=braked', snapshots[0])
        self.assertEqual(before, (list(p.cohorts), p.epoch, list(ctrl.pending), ctrl.fair_ticket, p.last_screen_launch))

    def test_blocked_or_broken_epoch_output_cannot_hold_admission(self):
        ctrl = self.controller()
        entered, release = Event(), Event()
        def blocked(*args, **kwargs):
            entered.set()
            release.wait(5)
            raise OSError('closed pipe')
        with patch('builtins.print', side_effect=blocked), patch.object(meter, 'fast_job_sample',
                side_effect=lambda *a, **kw: ctrl.sample._replace(at=time.monotonic())):
            try:
                ctrl._epoch()
                self.assertTrue(entered.wait(2))
                self.assertTrue(ctrl.lock.acquire(timeout=1))
                ctrl.lock.release()
                ctrl._epoch()  # watchdog still makes progress before the sink returns
            finally:
                release.set()
            self.assertTrue(ctrl.state_sink.acquire(timeout=2))
            ctrl.state_sink.release()
            self.assertFalse(ctrl.failure)

    def test_completion_only_exceedance_freezes_after_room_loss(self):
        for size, final_peak in ((210_000_000, 40 * G), (311_000_000, 48 * G)):
            with self.subTest(size=size):
                ctrl = self.controller()
                p = ctrl.policy
                t = self.giant(10, size=size)
                self.train(p, t, 16 * G)
                ctrl.submit_task(size, 400_000, ctrl.observe, (size, 400_000, final_peak), t.key, t.cohort)
                ctrl._dispatch(0)
                run, w, a = ctrl.legacy.pool.submit.call_args.args
                self.assertEqual(a.admit_price, max(2 * t.base, 16 * G))
                self.assertGreater(final_peak, a.admit_upper)
                # Room loss (<=40% free = 64 GiB on 160 GiB) forces freeze & pressure_exit.
                ctrl.sample = p.sample = ctrl.sample._replace(own=64 * G, bound=64 * G)
                run(w, a)
                self.assertTrue(p.stats(t).frozen)
                self.assertTrue(ctrl.pressure_exit)
                self.assertEqual(p.prices(t), (2 * final_peak,) * 2)

    def test_controller_twenty_giants_ramp_on_fresh_samples_and_drain(self):
        ctrl = self.controller()
        p, initial = ctrl.policy, ctrl.sample
        running = {}
        futures = []
        peak_used = cold_widest = 0
        with patch("time.monotonic", return_value=0) as clock:
            for i in range(20):
                size = 210_000_000 - i * 3_970_000  # all in the 128..256 MiB band
                t = self.giant(i, size=size)
                futures.append(ctrl.submit_task(size, 400_000, ctrl.observe, (size, 400_000, 16 * G),
                                                t.key, t.cohort))
            for at in range(0, 14000, 2):
                clock.return_value = at
                for ticket, (start, run, w, a) in list(running.items()):
                    if at - start >= 480:
                        run(w, a)
                        del running[ticket]
                    else:
                        a.rss = a.peak = min(120, at - start) * 16 * G // 120
                        a.private = a.rss * 7 // 8
                used = 15 * G + sum(a.rss for a in ctrl.active.values())
                peak_used = max(used, peak_used)
                room = initial.limit - used
                ctrl.sample = initial._replace(at=at, own=room, bound=room)
                p.tick(ctrl.sample, ctrl._rows(), bool(ctrl.pending))
                ctrl._dispatch(at)
                launches = ctrl.legacy.pool.submit.call_args_list
                self.assertLessEqual(len(launches), 1)
                for call in launches:
                    run, w, a = call.args
                    running[w.task.ticket] = at, run, w, a
                ctrl.legacy.pool.submit.reset_mock()
                if not ctrl.published:
                    cold_widest = max(cold_widest, len(running))
                if not running and not ctrl.pending:
                    break
        self.assertEqual(len(ctrl.published), 20)
        self.assertTrue(all(f.done() and f.exception() is None for f in futures))
        self.assertGreaterEqual(cold_widest, 3)
        self.assertLessEqual(peak_used, initial.limit - p.reserve)
        self.assertGreaterEqual(peak_used, (15 + 3 * 16) * G)


class ColdScreenReplay(unittest.TestCase):
    def controller(self, meter_type, capacity=32):
        s = sample(160, meter_type)._replace(own=149 * G, bound=149 * G)
        legacy = MagicMock(capacity=capacity, tail=14_500_000)
        legacy.base.side_effect = MemoryGate.base
        return Controller(legacy, Event(), "manual", (None, "", s.limit), s, 24 * G)

    def submit(self, ctrl, key, size, query="q"):
        ctrl.submit_task(size, 400_000, lambda: None, (), key,
                         ("screen", "recipe", query, size.bit_length()))
        return ctrl.pending[-1]

    def test_160_gib_mixed_wave_before_any_completion(self):
        for cls in (meter.FastSample, meter.JobProcSample):
            with self.subTest(meter=cls.__name__), patch("time.monotonic", return_value=0) as clock:
                ctrl = self.controller(cls)
                p = ctrl.policy
                rss = dict(large=16, medium=12, tail=10, a=6, b=7, c=9)
                for key, size in (("large", 209_000_000), ("medium", 168_000_000), ("tail", 131_000_000)):
                    t = self.submit(ctrl, key, size).task
                    self.assertLessEqual(p.prices(t)[1], 25 * G)
                ctrl._dispatch(0)
                ctrl._dispatch(0)  # waking up again is not an RSS observation
                self.assertEqual(len(ctrl.active), 1)
                # Slowly ramp each long native worker; no completion or invented
                # peak credit. The ordinary wave joins after all three are resident.
                starts = {"large": 0}
                for at in range(2, 606, 2):
                    clock.return_value = at
                    for a in ctrl.active.values():
                        start = starts.setdefault(a.task.key, at - 2)
                        a.rss = a.peak = min(180, at - start) * rss[a.task.key] * G // 180
                        a.private = 3 * a.rss // 4
                    used = 11 * G + sum(a.rss for a in ctrl.active.values())
                    room = p.sample.limit - used
                    ctrl.sample = p.sample._replace(at=at, own=room, bound=room)
                    p.tick(ctrl.sample, ctrl._rows(), bool(ctrl.pending))
                    if at == 400:
                        self.assertEqual(used, 49 * G)
                        for key, size in (("a", 10_000_000), ("b", 12_000_000), ("c", 14_000_000)):
                            self.submit(ctrl, key, size)
                    before = len(ctrl.active)
                    ctrl._dispatch(at)
                    if at < 400:
                        self.assertLessEqual(len(ctrl.active) - before, 1)
                self.assertEqual(len(ctrl.active), 6)
                self.assertEqual((used, room), (71 * G, 89 * G))
                self.assertFalse(ctrl.published)

    def test_aged_empty_pool_waits_for_post_launch_sample_and_growth_debt(self):
        with patch("time.monotonic", return_value=0) as clock:
            ctrl = self.controller(meter.JobProcSample)
            p = ctrl.policy
            first = self.submit(ctrl, "first", 168_000_000)
            aged = self.submit(ctrl, "aged", 131_000_000)
            clock.return_value = 302
            ctrl.sample = p.sample = p.sample._replace(at=301)
            ctrl._dispatch(302)
            self.assertIn(first.task.ticket, ctrl.active)
            run, w, a = ctrl.legacy.pool.submit.call_args.args
            run(w, a)
            for stamp, debt in ((301.5, 0), (303, 40 * G), (304, 0)):
                clock.return_value = max(302, stamp)
                ctrl.sample = p.sample = p.sample._replace(at=stamp)
                p.debt = debt
                self.assertTrue(p.within_budget(*p.candidate_charges(aged.task, [], 0)))
                ctrl._dispatch(clock.return_value)
                self.assertEqual(aged.task.ticket in ctrl.active, stamp == 304)

    def test_aged_screen_backfills_then_gets_first_fit_or_bounded_drain(self):
        for drain in (False, True):
            with self.subTest(drain=drain), patch("time.monotonic", return_value=0) as clock:
                ctrl = self.controller(meter.JobProcSample, capacity=5)
                p = ctrl.policy
                g = self.submit(ctrl, "large", 209_000_000)
                for key in ("a", "b"):
                    w = self.submit(ctrl, key, 12_000_000)
                    for i in range(32):
                        p.stats(w.task).observe(str(i), w.task.base, 8 * G)
                ctrl._dispatch(0)
                aged = self.submit(ctrl, "old-tail", 131_000_000)
                sibling = self.peer(aged.task)
                p.stats(sibling).danger(sibling.base, 52 * G)
                clock.return_value = 3302  # long natives still running, ~110 GiB free
                for a in ctrl.active.values():
                    a.rss = a.peak = a.private = (16 if a.task is g.task else 9) * G
                ctrl.sample = p.sample._replace(at=3302, own=115 * G, bound=115 * G)
                p.tick(ctrl.sample, ctrl._rows(), True)
                self.assertTrue(p.fits(aged.task, [r for r in ctrl._rows() if r[0].size >= p.tail], 3302))
                self.assertFalse(p.fits(aged.task, ctrl._rows(), 3302))
                for i in range(10):
                    self.submit(ctrl, f"small-{i}", 2_000_000, "other")
                ctrl._dispatch(3302)
                self.assertEqual(len(ctrl.active), 5)
                if drain:
                    # Repeatedly completing backfills cannot postpone the tail forever.
                    for _ in range(5):
                        for ticket, a in list(ctrl.active.items()):
                            if a.task.key.startswith("small-"):
                                del ctrl.active[ticket]
                        ctrl._dispatch(3302)
                    self.assertEqual((aged.aged_backfills, len(ctrl.active)), (5, 3))
                del ctrl.active[g.task.ticket]
                ctrl._dispatch(3302)
                self.assertIn(aged.task.ticket, ctrl.active)

    def test_shared_host_aged_screen_keeps_drain_priority(self):
        with patch("time.monotonic", return_value=0) as clock:
            ctrl = self.controller(meter.ProcSample)
            p = ctrl.policy
            p.width = 4  # an already warmed pool
            for key in ("a", "b"):
                w = self.submit(ctrl, key, 12_000_000)
                for i in range(32):
                    p.stats(w.task).observe(str(i), w.task.base, 30 * G)
            ctrl._dispatch(0)
            aged = self.submit(ctrl, "large", 209_000_000)
            clock.return_value = 302
            small = self.submit(ctrl, "small", 2_000_000)
            ctrl.sample = p.sample = p.sample._replace(at=302)
            self.assertTrue(p.fits(small.task, ctrl._rows(), 302))
            self.assertFalse(p.fits(aged.task, ctrl._rows(), 302))
            ctrl._dispatch(302)
            self.assertEqual(len(ctrl.active), 2)
            self.assertEqual(aged.aged_backfills, 0)

    @staticmethod
    def peer(t):
        return Task("peer", ("screen", "recipe", "peer", t.size.bit_length()), t.size, t.base, -1)

    def test_cold_heavy_spike_and_global_brakes(self):
        for size in (15_000_000, 131_000_000, 209_000_000):
            with self.subTest(size=size), patch("time.monotonic", return_value=0):
                ctrl = self.controller(meter.JobProcSample)
                p = ctrl.policy
                t = self.submit(ctrl, "first", size).task
                other = self.submit(ctrl, "second", size).task
                ctrl._dispatch(0)
                _, upper = t.screen_quote
                self.assertLess(upper, p.sample.limit // 3)
                # Mild 1st surprise recalibrates without cutting width; severe surprise freezes.
                mild = upper + 1
                p.tick(p.sample._replace(at=2), [(t, G, mild, 0)], True)
                self.assertFalse(p.stats(t).frozen)
                self.assertEqual(p.width, 8)
                self.assertGreaterEqual(p.prices(other)[1], 2 * mild)
                severe = max(upper + upper // 2, p.sample.limit // 4) + G
                p.tick(p.sample._replace(at=3), [(t, G, severe, 0)], True)
                self.assertTrue(p.stats(t).frozen)
                self.assertEqual(p.width, 4)
                self.assertGreaterEqual(p.prices(other)[0], max((p.sample.limit + 2) // 3, 2 * severe))
                self.assertFalse(p.fits(other, [row(t)], 3))
                for at, own in ((4, 56), (6, 32), (8, 32)):
                    p.tick(p.sample._replace(at=at, own=own * G), [row(t)], True)
                    self.assertTrue(p.braked)
                    self.assertFalse(p.fits(self.peer(t), [], at))
                self.assertTrue(p.alarm)

    def test_aged_heavy_blocked_by_running_heavy_keeps_ordinary_backfilling(self):
        for cls in (meter.FastSample, meter.JobProcSample):
            with self.subTest(meter=cls.__name__), patch("time.monotonic", return_value=0) as clock:
                ctrl = self.controller(cls, capacity=8)
                p = ctrl.policy
                # Start 3 heavy tasks that fill heavy capacity (3*32G=96G; 4th=128G > 125G).
                heavies = [self.submit(ctrl, f"h{i}", 168_000_000) for i in range(3)]
                for i, h in enumerate(heavies):
                    p.stats(h.task).observe(f"seed-{i}", h.task.base, 16 * G)
                    for a in ctrl.active.values():
                        a.rss = a.peak = a.private = 16 * G
                    clock.return_value = i * 4
                    own_g = 149 - len(ctrl.active) * 16
                    ctrl.sample = p.sample = p.sample._replace(at=i * 4, own=own_g * G, bound=own_g * G)
                    ctrl._dispatch(i * 4)
                self.assertEqual(len(ctrl.active), 3)
                # Queue an aged heavy waiter + a newer heavy + 12 short ordinary tasks.
                aged_h = self.submit(ctrl, "aged-heavy", 168_000_000)
                clock.return_value = 350
                newer_h = self.submit(ctrl, "newer-heavy", 168_000_000, "other")
                smalls = [self.submit(ctrl, f"small-{i}", 2_000_000, "other") for i in range(20)]
                clock.return_value = 400
                for a in ctrl.active.values():
                    a.rss = a.peak = a.private = 16 * G
                ctrl.sample = p.sample = p.sample._replace(at=400, own=101 * G, bound=101 * G)
                p.tick(ctrl.sample, ctrl._rows(), True)
                heavy_rows = [r for r in ctrl._rows() if r[0].size >= min(p.tail, GIANT)]
                self.assertFalse(p.fits(aged_h.task, heavy_rows, 400))
                # Repeatedly complete & refill ordinary work PAST p.capacity: ordinary
                # work must NEVER deadlock while running heavy work still blocks aged_h,
                # and newer_h must NOT jump ahead of aged_h.
                completed_small = 0
                for step in range(4):
                    ctrl.sample = p.sample = p.sample._replace(at=400 + step * 2, own=101 * G, bound=101 * G)
                    clock.return_value = 400 + step * 2
                    ctrl._dispatch(clock.return_value)
                    self.assertNotIn(newer_h.task.ticket, ctrl.active)
                    active_small = [tk for tk, a in list(ctrl.active.items()) if a.task.key.startswith("small-")]
                    self.assertGreater(len(active_small), 0)
                    for tk in active_small:
                        del ctrl.active[tk]
                        completed_small += 1
                self.assertGreaterEqual(completed_small, 10)
                self.assertEqual(aged_h.aged_backfills, 0)
                # Once one running heavy finishes, aged_h immediately launches ahead of newer_h.
                del ctrl.active[heavies[0].task.ticket]
                clock.return_value = 420
                ctrl.sample = p.sample = p.sample._replace(at=420, own=117 * G, bound=117 * G)
                ctrl._dispatch(420)
                self.assertIn(aged_h.task.ticket, ctrl.active)
                self.assertNotIn(newer_h.task.ticket, ctrl.active)


class FastScan(unittest.TestCase):
    group = "/batch/container_12_rg0_e01"
    grant = (318 * G, "donau", 320 * G)

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.proc = Path(temp.name)
        (self.proc / "self").mkdir()
        (self.proc / "self/cgroup").write_text("1:memory:" + self.group)
        (self.proc / "self/mountinfo").write_text("")
        caller = os.getpid()
        for pid in (caller, caller + 1):
            d = self.proc / str(pid)
            d.mkdir()
            (d / "stat").write_text(f"{pid} (proc) S {caller} " + "0 " * 17 + "42 0")
            (d / "statm").write_text("8 8")
            (d / "status").write_text("VmSwap: 4 kB")
            (d / "cgroup").write_text("1:memory:" + self.group)
        self.child = d
        self.errors = []

    def read(self, grant=None, **kwargs):
        with patch.object(meter, "host_available", return_value=400 * G):
            return meter.fast_job_sample(grant or self.grant, proc=self.proc, env={},
                                         on_unavailable=self.errors.append, **kwargs)

    def test_child_vanishes_between_pid_enumeration_and_charge(self):
        self.vanish(short=False)

    def test_short_read_during_exit_discards_partial_scan(self):
        self.vanish(short=True)

    def vanish(self, short):
        read = Path.read_bytes

        def race(path):
            if path == self.child / "statm":
                shutil.rmtree(self.child)
                if short:
                    return b""
            return read(path)

        with patch.object(Path, "read_bytes", race):
            s = self.read()
        self.assertIsInstance(s, meter.JobProcSample)
        self.assertEqual(s.limit - s.own, 8 * os.sysconf("SC_PAGE_SIZE") + 4096)
        self.assertEqual(self.errors, [])

    def test_rescan_cannot_extend_four_second_deadline(self):
        with patch.object(meter.scope, "process_rss", side_effect=[IndexError("short stat"), 4096]) as scan:
            self.assertIsNone(self.read(clock=iter((0, 3, 5)).__next__))
            self.assertEqual(scan.call_count, 2)
            self.assertIn("four-second deadline", self.errors.pop())

    def test_live_child_is_not_skipped_and_refusals_have_reasons(self):
        (self.child / "statm").unlink()
        self.assertIsNone(self.read())
        self.assertIn(f"unreadable live process: {self.child}", self.errors.pop())
        with patch.object(meter.scope, "process_rss", side_effect=PermissionError("denied")) as scan:
            self.assertIsNone(self.read())
            scan.assert_called_once()
            self.assertEqual(self.errors.pop(), "process RSS scan: PermissionError: denied")
        with patch.object(meter.scope, "process_rss", side_effect=ValueError("process migrated while sampling")) as scan:
            self.assertIsNone(self.read())
            scan.assert_called_once()
            self.assertIn("process migrated", self.errors.pop())
        (self.child / "statm").write_text("8 8")
        self.assertIsNone(self.read(clock=iter((1, 6)).__next__))
        self.assertIn("four-second deadline", self.errors.pop())
        self.assertIsNone(self.read((G, "launcher", 320 * G)))
        self.assertIn("non-Donau", self.errors.pop())


class ControllerStarvationAndGrantResilienceTests(unittest.TestCase):
    def _controller(self, limit=440 * G, capacity=88):
        now = time.monotonic()
        s = meter.JobProcSample(now, limit, limit - 4 * G, limit - 4 * G, limit, 0, "/batch/container_9_rg0_a")
        legacy = MagicMock(capacity=capacity, tail=32 << 20)
        legacy.base.side_effect = lambda size, q: max(512 << 20, 32 * size + 4 * q)
        legacy.pool = MagicMock()
        cancel = threading.Event()
        with patch.object(Controller, "_loop", return_value=None):
            ctrl = Controller(legacy, cancel, "adaptive", (limit - 4 * G, "donau", limit), s, 32 * G)
        return ctrl, s, now

    def test_aged_giant_blocked_by_active_giant_does_not_drain_ordinary_workers(self):
        from server.tools.lgz_core import mummer_attempt as life

        ctrl, s, now = self._controller()
        # One giant running on chr4 (size >= 128 MiB, cold cohort -> blocks 2nd same-chr giant)
        active_giant = Task("g1", ("full", "t", "chr4", "giant"), 200 << 20, 7 * G, 0)
        a = life.Attempt(ctrl, active_giant)
        ctrl.active[0] = a

        # Second giant on chr4 aged > 300s (cannot fit alongside active_giant!)
        ctrl.submit_task(200 << 20, 260 << 20, lambda: 0, (), "g2", ("full", "t", "chr4", "giant"))
        ctrl.pending[0].queued = now - 350

        # Ordinary partitions queued right behind it must STILL dispatch alongside active_giant
        for i in range(6):
            ctrl.submit_task(5 << 20, 260 << 20, lambda: i, (), f"o{i}", ("full", "t", "chr4", "ord"))

        with ctrl.lock:
            ctrl._dispatch(now)
        # Active must now include active_giant + multiple ordinary workers, NOT drained to 1!
        self.assertGreaterEqual(len(ctrl.active), 5)
        self.assertTrue(any(w.task.key == "g2" for w in ctrl.pending))

    def test_aged_giant_still_drains_ordinary_workers_when_no_giant_is_active(self):
        from server.tools.lgz_core import mummer_attempt as life

        ctrl, s, now = self._controller(limit=220 * G, capacity=16)
        ctrl.policy.width = 8
        # Ordinary workers occupying enough priced memory to prevent an aged giant from fitting
        for i in range(5):
            t = Task(f"o{i}", ("full", "t", "chr4", "ord"), 5 << 20, 10 * G, i)
            ctrl.active[i] = life.Attempt(ctrl, t)
        ctrl.submit_task(160 << 20, 200 << 20, lambda: 0, (), "g_aged", ("full", "t", "chr4", "giant"))
        ctrl.pending[0].queued = now - 350
        ctrl.submit_task(5 << 20, 200 << 20, lambda: 1, (), "o_new", ("full", "t", "chr4", "ord"))

        with ctrl.lock:
            ctrl._dispatch(now)
        # Ordinary worker o_new must NOT steal room from drainable aged giant g_aged
        self.assertEqual(len(ctrl.active), 5)
        self.assertTrue(any(w.task.key == "o_new" for w in ctrl.pending))

    def test_quote_is_lru_neutral_and_matches_every_live_charge(self):
        p = Policy(sample(), 64, 1 << 26, 32 * G)
        for i in range(256):
            t = task(i, query=str(i))
            p.stats(t).observe(t.key, t.base, 2*G)
        before = list(p.cohorts.items())
        active = [row(task(1)), row(task(2, GIANT))]
        quote = p.quote_wave(active, G)
        for i in range(300):
            t = task(i, query=str(i))
            self.assertEqual(quote(t), p.candidate_charges(t, active, G))
        self.assertEqual(list(p.cohorts.items()), before)

    def test_post_cut_regains_only_previous_width(self):
        p = Policy(sample(), 64, GIANT, 32*G)
        p.width = 32
        p.freeze(task(0), 1)
        self.assertEqual((p.width, p.recover_to), (16,32))
        def tick(at):
            p.tick(p.sample._replace(at=at), [row(task(i)) for i in range(p.width)], True)
        tick(120)
        self.assertEqual(p.width, 16)
        for at, expected in [(121,20),(122,20),(151,24),(181,28),(211,32),(241,40)]:
            tick(at)
            self.assertEqual(p.width, expected)
        self.assertEqual(p.recover_to, 0)

    def test_packing_by_charge_and_bypass_fifo(self):
        from server.tools.lgz_core.mummer_attempt import Attempt
        for trigger in ("giant", "half", "neither"):
            g,s,now = self._controller(capacity=3)
            self.addCleanup(g.close)
            g.policy.width = 2
            giant = Task("running", ("full","t","X","z"), GIANT if trigger=="giant" else 1, G, 99)
            a = Attempt(g, giant)
            if trigger == "half":
                a.peak = 215*G
            g.active[99] = a
            for name, qbp in (("pricey", 1_000_000_000), ("cheap", 10)):
                g.submit_task(1, qbp, lambda: None, (), name, ("full","t",name,1))
            g._dispatch(now)
            chosen = next(a.task.key for i,a in g.active.items() if i != 99)
            self.assertEqual(chosen, "pricey" if trigger == "neither" else "cheap")
            if trigger != "neither":
                head = g.pending[0]
                self.assertEqual(head.bypasses, 1)
                head.bypassed_at = now - 301
                g.active.pop(1)
                g.submit_task(1, 10, lambda: None, (), "younger", ("full","t","q",1))
                g._dispatch(now)
                self.assertIn(head.task.ticket, g.active)

    def test_blocked_metadata_does_not_delay_epochs_or_cancel(self):
        g,s,now = self._controller()
        entered, release = Event(), Event()
        class Blocked:
            def lstat(self):
                entered.set()
                release.wait(10)
                return SimpleNamespace(st_mode=0o100644, st_size=1)
        path = Blocked()
        try:
            f = g.submit_task(1, 1, lambda: None, (), "k", ("full","t","q",1),
                              probe=("full","k",(path,)))
            self.assertTrue(entered.wait(2))
            with patch.object(meter, "fast_job_sample", return_value=s) as read:
                g._epoch()
                g._epoch()
                self.assertEqual(read.call_count, 2)
            self.assertTrue(f.cancel())
            g._dispatch(now)
            self.assertFalse(g.pending or g.active)
            g.close()  # does not join the stuck metadata worker
        finally:
            release.set()

    def test_late_hint_miss_keeps_single_ticket_and_reader_reservations(self):
        from server.tools.lgz_core.mummer_attempt import Attempt, NeedsNativePermit, current
        g,s,now = self._controller(capacity=4)
        self.addCleanup(g.close)
        g.policy.width = 1
        busy = task(99)
        g.active[99] = Attempt(g,busy)
        attempts = []
        def worker():
            a = current.get()
            attempts.append((a.task.ticket, a.task.generation, a.io_budget))
            if a.io_budget:
                raise NeedsNativePermit()  # vanished before scratch
            return 42
        with tempfile.TemporaryDirectory() as td:
            coords = Path(td)/"result.coords"
            desc = ("full","key",(coords,))
            f = g.submit_task(1,1,worker,(),"key",("full","t","q",1),probe=desc)
            def complete_probe():
                event = g.probes.results.get(timeout=3)
                g.probes.results.put(event)
                return event[-1]
            self.assertIsNone(complete_probe())
            g._dispatch(now)
            self.assertEqual(list(g.active),[99])
            coords.write_bytes(b"123")
            later = now+31
            g.policy.sample = g.sample = s._replace(at=later)
            g._dispatch(later)
            self.assertEqual(complete_probe(),(coords,512<<20))
            g._dispatch(later)
            w,a = g.legacy.pool.submit.call_args.args[1:]
            self.assertEqual(a.hinted_path, coords)
            self.assertEqual(len(g.active),2)  # native lane is still full
            coords.unlink()
            g._run(w,a)
            self.assertFalse(f.done())
            self.assertEqual(w.io_budget,0)
            self.assertFalse(g.policy.cohorts)
            g.active.pop(99)
            g._dispatch(later)
            w,a = g.legacy.pool.submit.call_args.args[1:]
            g._run(w,a)
            self.assertEqual(f.result(timeout=1),42)
            self.assertEqual(attempts,[(0,1,512<<20),(0,2,0)])

    def test_duplicate_reader_and_overbudget_hint_never_use_native_slot(self):
        g,s,now = self._controller(capacity=5)
        self.addCleanup(g.close)
        for key, budget in [("same", G),("same", G),("too-big", s.limit),("other", G),("third", G)]:
            g.submit_task(1,1,lambda: None,(),key,("full","t","q",1),io_budget=budget)
        g._dispatch(now)
        self.assertEqual([a.task.key for a in g.active.values()], ["same","other"])
        self.assertTrue(all(a.io_budget for a in g.active.values()))

    def test_second_giant_same_dispatch_reprices_every_native_prefix(self):
        g,s,now = self._controller(capacity=20)
        self.addCleanup(g.close)
        g.policy.width = 20
        def submit(name, size, q, peak, freeze=False):
            cohort = ("full","tools",q,size.bit_length())
            g.submit_task(size, 50_000_000, lambda: None, (), name, cohort)
            t = g.pending[-1].task
            c = g.policy.stats(t)
            for i in range(32):
                c.observe(f"prior-{i}", t.base, peak)
            c.frozen = freeze
        submit("g1", GIANT, "A", G)
        submit("g2", GIANT, "A", G)
        submit("pricey", 16<<20, "A", 55*G, True)
        for i in range(12):
            submit(f"small{i}",1<<20,"A",6*G)
        tasks = list(g.pending)
        fifo = []
        for w in tasks:
            if g.policy.fits(w.task, fifo, now):
                fifo.append(row(w.task))
        start = g._start
        def checked(w,clock):
            self.assertTrue(g.policy.fits(w.task,g._rows(),clock))
            return start(w,clock)
        with patch.object(g,"_start",side_effect=checked):
            for _ in tasks:
                g._dispatch(now)
        admitted = [a.task.key for a in g.active.values()]
        self.assertEqual(admitted[:3],["g1","g2","small0"])
        self.assertGreater(len(admitted),len(fifo))
        self.assertNotIn("pricey",admitted)

    def test_backfill_rotates_through_many_nonfitting_buckets(self):
        from server.tools.lgz_core.mummer_attempt import Attempt
        g,s,now = self._controller(capacity=4)
        self.addCleanup(g.close)
        g.policy.width = 2
        g.active[999] = Attempt(g,task(999,GIANT))
        for i in range(300):
            g.submit_task(1, 80*G, lambda: None, (), str(i), ("full","t",str(i),1))
        g.submit_task(1,1,lambda: None,(),"fits",("full","t","q",1))
        with patch.object(g.policy, "fits", wraps=g.policy.fits) as fit:
            for epoch in range(301):
                before = fit.call_count
                # Refresh through the actual policy tick; the scan cursor survives epochs.
                s = s._replace(at=now+epoch*2)
                g.sample = s
                g.policy.tick(s,g._rows(),True)
                g._dispatch(s.at)
                self.assertLessEqual(fit.call_count-before,66)
                if len(g.active)==2:
                    break
            self.assertIn("fits",[a.task.key for a in g.active.values()])
            self.assertEqual(len(g.policy.cohorts),1)  # only the observed active giant

    def test_transient_scheduler_refresh_and_single_miss_preserve_adaptive_mode(self):
        ctrl, s, now = self._controller()
        # Transient djob timeout must preserve verified Donau allocation
        with patch.object(meter, "scheduler_headroom", return_value=(None, "scheduler_unavailable", None)):
            ctrl._refresh_grant()
        self.assertEqual(ctrl.grant, (None, "donau", 440 * G))
        self.assertFalse(ctrl.loss)

        # Single transient fast_job_sample miss must not immediately drop adaptive mode
        with patch.object(meter, "fast_job_sample", return_value=None):
            ctrl._epoch()
            self.assertFalse(ctrl.loss)
            ctrl._epoch()
            self.assertFalse(ctrl.loss)
        # Recovery resets transient counter
        fresh = meter.JobProcSample(time.monotonic(), 440 * G, 430 * G, 430 * G, 435 * G, 0, s.membership)
        with patch.object(meter, "fast_job_sample", return_value=fresh):
            ctrl._epoch()
        self.assertFalse(ctrl.loss)
        self.assertEqual(ctrl.transient_misses, 0)
        # Three consecutive misses still safely drain to legacy
        with patch.object(meter, "fast_job_sample", return_value=None):
            ctrl._epoch()
            ctrl._epoch()
            ctrl._epoch()
        self.assertTrue(ctrl.loss)

    def test_transient_refresh_preserves_non_donau_verified_scheduler_limit(self):
        ctrl, _, _ = self._controller()
        ctrl.grant = (300 * G, "slurm", 440 * G)
        with patch.object(meter, "scheduler_headroom", return_value=(None, "scheduler_unavailable", None)):
            ctrl._refresh_grant()
        self.assertEqual(ctrl.grant, (None, "slurm", 440 * G))

    def _dmel_frozen_controller(self, sample_cls, now):
        limit = 160 * G
        own = 126 * G  # ~34 GiB used by two active frozen repeat workers (126/160 = 78.75% free)
        s = sample_cls(now, limit, own, own, 300 * G, 0, "/slurm/uid_1000/job_55/step_0")
        legacy = MagicMock(capacity=32, tail=24_431_995)
        legacy.base.side_effect = MemoryGate.base
        legacy.pool = MagicMock()
        cancel = threading.Event()
        with patch.object(Controller, "_loop", return_value=None):
            ctrl = Controller(legacy, cancel, "adaptive", (own, "slurm", limit), s, 24 * G)
        ctrl.policy.b0 = 720 << 20
        ctrl.policy.width = 4
        ctrl.policy.recover_to = 28
        return ctrl, s

    def test_frozen_ordinary_blockers_pin_fair_and_allow_unfrozen_backfill_multi_scheduler(self):
        from server.tools.lgz_core import mummer_attempt as life

        for sample_cls in (meter.FastSample, meter.JobProcSample, meter.AdmissionSample):
            with self.subTest(meter=sample_cls.__name__):
                now = time.monotonic()
                ctrl, s = self._dmel_frozen_controller(sample_cls, now)
                p = ctrl.policy
                # Two active frozen ordinary repeat bands (peak 21 GiB -> 42 GiB upper each, <32 rows).
                a1 = Task("f-run-1", ("screen", "r", "CM113952.1", 23), 6_000_000, 512 << 20, 1000)
                a2 = Task("f-run-2", ("screen", "r", "CM113952.1", 24), 10_000_000, 512 << 20, 1001)
                for a_task in (a1, a2):
                    c = p.stats(a_task)
                    for k in range(5):
                        c.observe(f"prior-{a_task.key}-{k}", a_task.base, 21 * G)
                    c.frozen = True
                    a_task.launch_upper = p.prices(a_task)[1]
                    att = life.Attempt(ctrl, a_task)
                    att.rss = att.peak = att.private = 16 * G
                    ctrl.active[a_task.ticket] = att

                # Bypassed frozen ordinary task (different frozen cohort from a1, same as a2) latched as fair.
                ctrl.submit_task(10_000_000, 3_000_000, lambda: 0, (), "fair-frozen", a2.cohort)
                fair_w = ctrl.pending[-1]
                fair_w.bypassed_at = now - 350
                # Newer same-cohort frozen task and newer tail must NOT jump ahead of fair.
                ctrl.submit_task(10_000_000, 3_000_000, lambda: 0, (), "newer-same-cohort", a2.cohort)
                ctrl.submit_task(30_000_000, 1_500_000, lambda: 0, (), "newer-tail",
                                 ("full", "r", "JBMFZO8", (30_000_000).bit_length()))
                # Cheap unfrozen ordinary tasks from other chromosomes must backfill immediately.
                for i in range(12):
                    ctrl.submit_task(2_000_000, 1_500_000, lambda i=i: i, (), f"cheap-{i}",
                                     ("full", "r", "JBMFZO8", (2_000_000).bit_length()))

                with ctrl.lock:
                    ctrl._dispatch(now)
                active_keys = {a.task.key for a in ctrl.active.values()}
                self.assertEqual(len(ctrl.active), 4)
                self.assertIn("cheap-0", active_keys)
                self.assertIn("cheap-1", active_keys)
                self.assertNotIn("fair-frozen", active_keys)
                self.assertNotIn("newer-same-cohort", active_keys)
                self.assertNotIn("newer-tail", active_keys)
                self.assertTrue(ctrl.saturated_epoch)

                # Width recovers upward once backfills saturate width=4.
                later = now + 35
                ctrl.sample = p.sample = s._replace(at=later)
                p.tick(ctrl.sample, ctrl._rows(), True, saturated=ctrl.saturated_epoch)
                self.assertGreater(p.width, 4)

                # Once a2 finishes, only a1 (different cohort) remains -> fair_w unpins,
                # stops admitting new cheap backfills, and launches immediately after backfills finish.
                del ctrl.active[a2.ticket]
                for tk in [k for k, a in list(ctrl.active.items()) if a.task.key.startswith("cheap-")]:
                    del ctrl.active[tk]
                ctrl.sample = p.sample = s._replace(at=later + 2, own=142 * G, bound=142 * G)
                with ctrl.lock:
                    ctrl._dispatch(later + 2)
                active_keys = {a.task.key for a in ctrl.active.values()}
                self.assertIn("fair-frozen", active_keys)
                self.assertNotIn("newer-same-cohort", active_keys)
                self.assertNotIn("newer-tail", active_keys)

    def test_aged_non_dynamic_tail_blocked_by_frozen_ordinary_keeps_unfrozen_backfill(self):
        from server.tools.lgz_core import mummer_attempt as life

        for sample_cls in (meter.FastSample, meter.JobProcSample):
            with self.subTest(meter=sample_cls.__name__):
                now = time.monotonic()
                ctrl, s = self._dmel_frozen_controller(sample_cls, now)
                p = ctrl.policy
                a1 = Task("f-run-1", ("screen", "r", "CM113952.1", 23), 6_000_000, 512 << 20, 1000)
                a2 = Task("f-run-2", ("screen", "r", "CM113952.1", 24), 10_000_000, 512 << 20, 1001)
                for a_task in (a1, a2):
                    c = p.stats(a_task)
                    for k in range(5):
                        c.observe(f"prior-{a_task.key}-{k}", a_task.base, 21 * G)
                    c.frozen = True
                    a_task.launch_upper = p.prices(a_task)[1]
                    att = life.Attempt(ctrl, a_task)
                    att.rss = att.peak = att.private = 16 * G
                    ctrl.active[a_task.ticket] = att

                # Aged non-dynamic full tail blocked by the two running frozen ordinary tasks.
                ctrl.submit_task(36_000_000, 1_500_000, lambda: 0, (), "aged-tail",
                                 ("full", "r", "JBMFZO8", (36_000_000).bit_length()))
                ctrl.pending[-1].queued = now - 350
                # Newer frozen ordinary task and newer tail must NOT jump ahead of aged-tail.
                ctrl.submit_task(10_000_000, 3_000_000, lambda: 0, (), "newer-frozen", a2.cohort)
                ctrl.submit_task(30_000_000, 1_000_000, lambda: 0, (), "newer-tail",
                                 ("full", "r", "JBMFZO9", (30_000_000).bit_length()))
                # Cheap unfrozen ordinary tasks must backfill instead of idling 30 cores.
                for i in range(8):
                    ctrl.submit_task(2_000_000, 1_500_000, lambda i=i: i, (), f"cheap-{i}",
                                     ("full", "r", "JBMFZO8", (2_000_000).bit_length()))

                with ctrl.lock:
                    ctrl._dispatch(now)
                active_keys = {a.task.key for a in ctrl.active.values()}
                self.assertEqual(len(ctrl.active), 4)
                self.assertIn("cheap-0", active_keys)
                self.assertIn("cheap-1", active_keys)
                self.assertNotIn("aged-tail", active_keys)
                self.assertNotIn("newer-frozen", active_keys)
                self.assertNotIn("newer-tail", active_keys)

                # Once a2 finishes, aged-tail now fits alongside a1 -> drains cheap backfills
                # (refuses to admit new cheap tasks) and launches aged-tail once backfills exit.
                del ctrl.active[a2.ticket]
                ctrl.policy.width = 8
                with ctrl.lock:
                    ctrl._dispatch(now)
                self.assertEqual(len(ctrl.active), 3)  # no new cheap-2 admitted while aged-tail drains
                for tk in [k for k, a in list(ctrl.active.items()) if a.task.key.startswith("cheap-")]:
                    del ctrl.active[tk]
                with ctrl.lock:
                    ctrl._dispatch(now)
                active_keys = {a.task.key for a in ctrl.active.values()}
                self.assertIn("aged-tail", active_keys)
                self.assertNotIn("newer-frozen", active_keys)
                self.assertNotIn("newer-tail", active_keys)

    def test_unfrozen_ordinary_workers_still_drain_for_unpinned_fair_and_aged_tail(self):
        from server.tools.lgz_core import mummer_attempt as life

        now = time.monotonic()
        ctrl, s = self._dmel_frozen_controller(meter.JobProcSample, now)
        ctrl.policy.width = 8
        # Active unfrozen ordinary workers occupying enough budget to block a pricey ordinary fair task.
        for i in range(4):
            t = Task(f"ord-{i}", ("full", "r", f"chr{i}", 22), 3_000_000, 4 * G, 500 + i)
            ctrl.active[t.ticket] = life.Attempt(ctrl, t)
        # Bypassed ordinary fair task (not blocked by any heavy/frozen/same-cohort task).
        ctrl.submit_task(3_000_000, 3_000_000, lambda: 0, (), "fair-pricey",
                         ("full", "r", "pricey", 22))
        fair_t = ctrl.pending[-1].task
        ctrl.pending[-1].bypassed_at = now - 350
        for k in range(4):
            ctrl.policy.stats(fair_t).observe(f"p-{k}", fair_t.base, 25 * G)
        ctrl.submit_task(1_000_000, 1_000_000, lambda: 0, (), "cheap-new",
                         ("full", "r", "cheap", 20))
        with ctrl.lock:
            ctrl._dispatch(now)
        # Must drain unfrozen ordinary workers for fair-pricey rather than admitting cheap-new.
        self.assertEqual(len(ctrl.active), 4)
        self.assertTrue(any(w.task.key == "cheap-new" for w in ctrl.pending))



class MultiSchedulerScopeTests(unittest.TestCase):
    def _make_proc(self, cgroup_line):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        proc = Path(temp.name)
        (proc / "self").mkdir()
        (proc / "self/cgroup").write_text(cgroup_line)
        (proc / "self/mountinfo").write_text("")
        caller = os.getpid()
        d = proc / str(caller)
        d.mkdir()
        (d / "stat").write_text(f"{caller} (proc) S 1 " + "0 " * 17 + "42 0")
        (d / "statm").write_text("8 8")
        (d / "status").write_text("VmSwap: 0 kB")
        (d / "cgroup").write_text(cgroup_line)
        return proc

    def test_scheduler_scopes_use_identical_cold_and_measured_pricing(self):
        cases = [
            ("donau", "0::/batch/container_555_rg0_a", {}),
            (
                "slurm",
                "0::/slurm/uid_1000/job_555/step_0",
                {"SLURM_JOB_ID": "555", "SLURM_MEM_PER_NODE": str(256 * 1024)},
            ),
            (
                "explicit-cap",
                "0::/slurm/uid_1000/job_555/step_0",
                {"SLURM_JOB_ID": "555", "GPM_JOB_MEMORY_LIMIT_BYTES": str(256 * G)},
            ),
            (
                "lsf",
                "1:memory:/lsf/cluster/job.777.1234.1",
                {"LSB_JOBID": "777", "LSB_DJOB_MEMLIMIT": str(256 * 1024), "LSF_UNIT_FOR_LIMITS": "MB"},
            ),
            (
                "pbs",
                "0::/pbs_jobs.service/jobid/888.pbs",
                {"PBS_JOBID": "888.pbs", "PBS_JOB_MEMORY_LIMIT_BYTES": str(256 * G)},
            ),
            (
                "sge",
                "0::/sge/default/999.1",
                {"JOB_ID": "999", "SGE_JOB_MEMORY_LIMIT_BYTES": str(256 * G)},
            ),
        ]
        for label, cg, env in cases:
            with self.subTest(scheduler=label):
                proc = self._make_proc(cg)
                (proc / "meminfo").write_text(f"MemTotal: {512 * G // 1024} kB\n")
                with patch.object(meter, "host_available", return_value=400 * G):
                    grant = (200 * G, "donau", 256 * G) if label == "donau" else (None, "scheduler_unavailable", None)
                    s = meter.fast_job_sample(grant, proc=proc, env=env)
                self.assertIsInstance(s, meter.JobProcSample)
                self.assertEqual(s.limit, 256 * G)
                p = Policy(s, 32, GIANT, 32 * G)
                self.assertEqual(p.width, 8)
                for size in (GIANT, GIANT - 1):
                    p.tail = GIANT // 2
                    t = Task("cold", ("screen", "recipe", "q", size.bit_length()), size, 4 * G, 0)
                    self.assertEqual(p.prices(t)[1], 16 * G)
                    self.assertTrue(p.fits(t, [row(t)], s.at))
                # Stays dynamic at 50% used (50% free > 40% screen floor), falls back at <=40% free.
                p.sample = s._replace(own=128 * G, bound=128 * G)
                t_mid = Task("mid", ("screen", "recipe", "q", GIANT.bit_length()), GIANT, 4 * G, 1)
                self.assertTrue(p.dynamic_screen(t_mid))
                self.assertEqual(p.prices(t_mid)[1], 16 * G)
                for i in range(TAIL_PROBE_ROWS):
                    p.stats(t_mid).observe(str(i), t_mid.base, 15 * G)
                # Every screen reserves its upper in addition to the scope margin.
                self.assertEqual(p.charges(0, [row(t_mid)] * 3), (16 * G + 3 * (81 * G // 4),) * 2)
                p.sample = s._replace(own=102 * G, bound=102 * G)
                self.assertFalse(p.dynamic_screen(t_mid))
                self.assertEqual(p.prices(t_mid), ((s.limit + 2) // 3,) * 2)

    def test_retryable_cold_start_requires_allocation_evidence_not_a_scheduler_name(self):
        blank = meter.Sample(None, 'unknown', None, None, 'scheduler_unavailable')
        for cg, env, bound in [
            ('0::/unit', {}, 24*G),  # finite cgroup v2 envelope
            ('0::/slurm/job_45', {'SLURM_JOB_ID':'45', 'SLURM_MEM_PER_NODE':'24576'}, None),
            ('1:memory:/lsf/job.77', {'LSB_JOBID':'77', 'LSB_DJOB_MEMLIMIT':'24576'}, None),
            ('0::/unit', {'GPM_JOB_MEMORY_LIMIT_BYTES':str(24*G)}, None),
            ('0::/batch/container_555_rg0_a', {}, None),
            ('3:cpu:/batch/container_555_rg0_a', {}, None),
        ]:
            with self.subTest(cg=cg, env=env):
                proc = self._make_proc(cg)
                (proc/'meminfo').write_text(f'MemTotal: {64*G//1024} kB\n')
                self.assertTrue(meter.retryable_meter(blank._replace(bound=bound), proc=proc, env=env))
        self.assertFalse(meter.retryable_meter(blank, proc=self._make_proc('0::/user.slice'), env={}))

    def test_unscoped_shared_cgroup_stays_conservative_proc_sample(self):
        proc = self._make_proc("0::/user.slice/user-1000.slice")
        env = {"LSB_JOBID": "777", "LSB_DJOB_MEMLIMIT": str(256 * 1024), "LSF_UNIT_FOR_LIMITS": "MB"}
        with patch.object(meter, "host_available", return_value=400 * G):
            s = meter.fast_job_sample((None, "scheduler_unavailable", None), proc=proc, env=env)
        self.assertIs(type(s), meter.ProcSample)
        p = Policy(s, 32, GIANT, 32 * G)
        self.assertEqual(p.width, 2)
        for size in (GIANT, GIANT - 1):
            p.tail = GIANT // 2
            t = Task("cold", ("screen", "recipe", "q", size.bit_length()), size, 4 * G, 0)
            self.assertEqual(p.prices(t), ((s.limit + 2) // 3,) * 2)
            self.assertFalse(p.fits(t, [row(t)], s.at))

    def test_rmtree_best_effort_survives_transient_enotempty(self):
        import errno
        from server.tools.lgz_core import repair_mummer

        with tempfile.TemporaryDirectory() as d:
            scratch = Path(d) / "part-0294"
            scratch.mkdir()
            (scratch / "tmp.txt").write_text("x", encoding="utf-8")
            calls = []
            real_rmtree = repair_mummer.shutil.rmtree

            def flaky(path, *args, **kwargs):
                calls.append((str(path), kwargs.get("ignore_errors", False)))
                if len(calls) < 3 and not kwargs.get("ignore_errors", False):
                    raise OSError(errno.ENOTEMPTY, "Directory not empty", str(path))
                return real_rmtree(path, *args, **kwargs)

            with patch.object(repair_mummer.shutil, "rmtree", side_effect=flaky), \
                 patch.object(repair_mummer.time, "sleep"):
                repair_mummer._rmtree_best_effort(scratch, retries=2, delay=0.0)
            self.assertEqual(len(calls), 3)
            self.assertTrue(calls[-1][1])
            self.assertFalse(scratch.exists())

    def test_exiting_zombie_child_detached_to_root_cgroup_is_not_migration(self):
        cases = [
            (
                "donau",
                "0::/batch/container_555_rg0_a",
                {},
                (200 * G, "donau", 256 * G),
            ),
            (
                "slurm",
                "0::/slurm/uid_1000/job_555/step_0",
                {"SLURM_JOB_ID": "555", "SLURM_MEM_PER_NODE": str(256 * 1024)},
                (None, "scheduler_unavailable", None),
            ),
            (
                "lsf",
                "1:memory:/lsf/cluster/job.777.1234.1",
                {"LSB_JOBID": "777", "LSB_DJOB_MEMLIMIT": str(256 * 1024), "LSF_UNIT_FOR_LIMITS": "MB"},
                (None, "scheduler_unavailable", None),
            ),
        ]
        for label, cg, env, grant in cases:
            for exit_state in ("Z", "X"):
                with self.subTest(scheduler=label, exit_state=exit_state):
                    proc = self._make_proc(cg)
                    child = proc / "99999"
                    child.mkdir()
                    (child / "stat").write_text(f"99999 (nucmer) R {os.getpid()} " + "0 " * 17 + "77 0")
                    (child / "statm").write_text("16 16")
                    (child / "status").write_text("VmSwap: 0 kB")
                    (child / "cgroup").write_text(cg)

                    real_read_bytes = Path.read_bytes

                    def race_to_zombie(path):
                        if path == child / "statm":
                            # Simulate Linux do_exit() -> cgroup_exit() moving an exiting
                            # child to root cgroup '/' before waitpid() reaps it.
                            (child / "stat").write_text(
                                f"99999 (nucmer) {exit_state} {os.getpid()} " + "0 " * 17 + "77 0"
                            )
                            (child / "cgroup").write_text("0::/\n" if cg.startswith("0::") else "1:memory:/\n")
                        return real_read_bytes(path)

                    errors = []
                    with patch.object(Path, "read_bytes", race_to_zombie), \
                         patch.object(meter, "host_available", return_value=400 * G):
                        s = meter.fast_job_sample(grant, proc=proc, env=env, on_unavailable=errors.append)
                    self.assertIsInstance(s, meter.JobProcSample)
                    self.assertEqual(errors, [])
                    self.assertEqual(s.limit - s.own, 8 * os.sysconf("SC_PAGE_SIZE"))

    def test_live_child_cgroup_migration_still_refuses_immediately(self):
        cg = "0::/slurm/uid_1000/job_555/step_0"
        env = {"SLURM_JOB_ID": "555", "SLURM_MEM_PER_NODE": str(256 * 1024)}
        proc = self._make_proc(cg)
        child = proc / "99998"
        child.mkdir()
        (child / "stat").write_text(f"99998 (nucmer) S {os.getpid()} " + "0 " * 17 + "77 0")
        (child / "statm").write_text("16 16")
        (child / "status").write_text("VmSwap: 0 kB")
        (child / "cgroup").write_text(cg)

        real_read_bytes = Path.read_bytes

        def migrate_live(path):
            if path == child / "statm":
                (child / "cgroup").write_text("0::/slurm/uid_1000/job_999/step_0\n")
            return real_read_bytes(path)

        errors = []
        with patch.object(Path, "read_bytes", migrate_live), \
             patch.object(meter, "host_available", return_value=400 * G):
            s = meter.fast_job_sample(
                (None, "scheduler_unavailable", None), proc=proc, env=env, on_unavailable=errors.append
            )
        self.assertIsNone(s)
        self.assertTrue(any("process migrated while sampling" in msg for msg in errors))

    def test_iter_n_runs_and_sha256_ascii_match_regex_across_chunk_boundaries(self):
        import re
        from server.tools.lgz_core import common, stage_io

        samples = [
            "",
            "ACGT" * 80,
            "A" * 200 + "N" * 99 + "A" * 200,
            "A" * 200 + "N" * 100 + "A" * 200,
            "A" * 210 + "N" * 100 + "A" * 200,  # straddles chunk=250
            "A" * 151 + "N" * 99 + "N" * 1 + "A" * 50,  # ends right at chunk=250
            "N" * 100 + "A" * 50 + "N" * 600 + "C" * 30 + "N" * 99 + "T" * 10 + "N" * 101,
            "N" * 800,
        ]
        for seq in samples:
            expected = [(m.start(), m.end()) for m in re.finditer(r"N{100,}", seq)]
            self.assertEqual(list(common.iter_n_runs(seq, 100, chunk_size=250)), expected)
            self.assertEqual(common.has_n_run(seq, 100, chunk_size=250), bool(expected))
            self.assertEqual(
                common.sha256_ascii(seq, chunk_size=128),
                common.sha256_bytes(seq.encode("ascii")),
            )
            gaps = stage_io.gap_objects("chr1", "q0", seq)
            self.assertEqual([(g["start0"], g["end0"]) for g in gaps], expected)

    def test_controller_loop_spaces_retries_after_slow_epoch(self):
        now = time.monotonic()
        s = meter.JobProcSample(now, 320 * G, 280 * G, 280 * G, 300 * G, 0, "/batch/container_9_rg0_a")
        legacy = MagicMock(capacity=16, tail=32 << 20)
        legacy.base.side_effect = lambda size, q: max(512 << 20, 32 * size + 4 * q)
        legacy.pool = MagicMock()
        cancel = threading.Event()
        wait_timeouts = []
        calls = 0

        with patch.object(Controller, "_loop", return_value=None):
            ctrl = Controller(legacy, cancel, "adaptive", (280 * G, "donau", 320 * G), s, 32 * G)
        ctrl.POLL_SECONDS = 0.2

        def slow_epoch():
            nonlocal calls
            calls += 1
            time.sleep(0.08)
            if calls >= 2:
                ctrl.stop.set()

        real_wait = ctrl.wake.wait

        def record_wait(timeout=None):
            wait_timeouts.append(timeout)
            return real_wait(0.01)

        ctrl._epoch = slow_epoch
        ctrl.wake.wait = record_wait
        Controller._loop(ctrl)
        self.assertGreaterEqual(len(wait_timeouts), 1)
        # First poll timeout must reflect full POLL_SECONDS after slow_epoch(),
        # not collapse to 0.01s from pre-epoch `now`.
        self.assertGreater(wait_timeouts[0], 0.15)


class ColdPeerScalingTests(unittest.TestCase):
    def _dmel_controller(self, sample_cls, now, *, kind="screen", width=4, own_gib=142):
        limit = 160 * G
        own = int(own_gib * G)
        s = sample_cls(now, limit, own, own, 300 * G, 0, "/slurm/uid_1000/job_88/step_0")
        legacy = MagicMock(capacity=32, tail=24_431_995)
        legacy.base.side_effect = MemoryGate.base
        legacy.pool = MagicMock()
        cancel = threading.Event()
        with patch.object(Controller, "_loop", return_value=None):
            ctrl = Controller(legacy, cancel, "adaptive", (own, "slurm", limit), s, 24 * G)
        ctrl.policy.b0 = int(0.69 * G)
        ctrl.policy.width = width
        ctrl.policy.recover_to = 28
        return ctrl, s

    def _seed_frozen_cohort(self, p, cohort, base, peak, rows=5):
        t = Task(f"seed-{cohort[2]}-{cohort[3]}", cohort, 6_000_000, base, -1)
        c = p.stats(t)
        for k in range(rows):
            c.observe(f"prior-{cohort[2]}-{cohort[3]}-{k}", base, peak)
        c.frozen = True
        return c

    def test_dmel_05_frozen_six_cohorts_scale_beyond_two_and_ramp_width_multi_scheduler(self):
        from server.tools.lgz_core import mummer_attempt as life

        # Exact 05_Dm_nT2T grt_step2 scenario: 160 GiB job, 32 cores, b0=0.69 GiB,
        # reserve=24 GiB, 6 frozen ordinary cohorts (h≈16.18 GiB each), 2 active,
        # 13 pending, static≈45.69/135.31 GiB, residual≈28.48/117.84 GiB, width=4.
        peak = int(8.09 * G)
        live_rss = int(8.60 * G)
        for sample_cls in (meter.FastSample, meter.JobProcSample, meter.AdmissionSample):
            for kind in ("screen", "full"):
                with self.subTest(meter=sample_cls.__name__, kind=kind):
                    now = 1000.0
                    ctrl, s = self._dmel_controller(
                        sample_cls, now, kind=kind, width=4, own_gib=141.84
                    )
                    p = ctrl.policy
                    base = MemoryGate.base(6_000_000, 1_500_000)
                    cohorts = [(kind, "r", f"repeat-{i}", 23) for i in range(6)]
                    for cohort in cohorts:
                        self._seed_frozen_cohort(p, cohort, base, peak, rows=5)
                    self.assertEqual(sum(c.frozen for c in p.cohorts.values()), 6)

                    # Two active frozen cohorts (repeat-0 and repeat-1).
                    for idx in (0, 1):
                        t = Task(f"run-{idx}", cohorts[idx], 6_000_000, base, 1000 + idx)
                        t.launch_upper = p.prices(t)[1]
                        att = life.Attempt(ctrl, t)
                        att.rss = att.peak = att.private = live_rss
                        ctrl.active[t.ticket] = att

                    # Verify initial charges match the logged 05_Dm_nT2T envelope.
                    static0, residual0 = p.charges(0, ctrl._rows())
                    if sample_cls is meter.JobProcSample:
                        self.assertAlmostEqual(static0 / G, 45.69, delta=0.1)
                        self.assertAlmostEqual(residual0 / G, 28.48, delta=0.1)

                    # Queue 13 pending tasks across all 6 frozen cohorts (including duplicates
                    # of already-active cohorts first, plus distinct cohorts repeat-2..5).
                    ctrl.submit_task(6_000_000, 1_500_000, lambda: 0, (), "dup-0", cohorts[0])
                    ctrl.submit_task(6_000_000, 1_500_000, lambda: 0, (), "dup-1", cohorts[1])
                    for idx in (2, 3, 4, 5):
                        ctrl.submit_task(6_000_000, 1_500_000, lambda: 0, (), f"peer-{idx}-a", cohorts[idx])
                    for idx in range(6):
                        ctrl.submit_task(6_000_000, 1_500_000, lambda: 0, (), f"peer-{idx}-b", cohorts[idx])
                    ctrl.submit_task(6_000_000, 1_500_000, lambda: 0, (), "extra-0", cohorts[0])
                    self.assertEqual(len(ctrl.pending), 13)

                    # Check quote_wave matches live refusal and is LRU-neutral.
                    quote = p.quote_wave(ctrl._rows(), 0)
                    before_lru = list(p.cohorts)
                    for w in ctrl.pending:
                        self.assertEqual(
                            p.fits(w.task, ctrl._rows(), now, quote=quote),
                            p.fits(w.task, ctrl._rows(), now),
                        )
                    self.assertEqual(list(p.cohorts), before_lru)

                    # Record steady baseline tick at `now`, then dispatch at width=4:
                    # scales active 2 -> 4 (distinct cohorts only).
                    p.tick(s, ctrl._rows(), True)
                    with ctrl.lock:
                        ctrl._dispatch(now)
                    active_cohorts = [a.task.cohort for a in ctrl.active.values()]
                    self.assertEqual(len(ctrl.active), 4)
                    self.assertEqual(len(set(active_cohorts)), 4)
                    self.assertTrue(ctrl.saturated_epoch)

                    # Ramp RSS of the 2 new workers: live growth creates debt > 0, which
                    # pauses further cold-peer expansion while RSS is actively climbing.
                    for a in ctrl.active.values():
                        a.rss = a.peak = a.private = live_rss
                    used4 = p.b0 + 4 * live_rss
                    s_ramp = s._replace(at=now + 10, own=s.limit - used4, bound=s.limit - used4)
                    ctrl.sample = s_ramp
                    p.tick(s_ramp, ctrl._rows(), True, saturated=ctrl.saturated_epoch)
                    self.assertGreater(p.debt, 0)
                    p.width = 6  # even if width were 6, nonzero debt keeps cold_peer at 2
                    with ctrl.lock:
                        ctrl._dispatch(s_ramp.at)
                    self.assertEqual(len(ctrl.active), 4)

                    # Restore width=4 and let RSS plateau past the 120s debt window so
                    # saturated width=4 ramps naturally 4 -> 6 and admits cohorts 4 & 5.
                    p.width = 4
                    s_quiet = s_ramp._replace(at=s_ramp.at + 125)
                    ctrl.sample = s_quiet
                    p.tick(s_quiet, ctrl._rows(), True, saturated=True)
                    self.assertEqual(p.width, 6)
                    self.assertEqual(p.debt, 0)
                    with ctrl.lock:
                        ctrl._dispatch(s_quiet.at)
                    active_cohorts = [a.task.cohort for a in ctrl.active.values()]
                    self.assertEqual(len(ctrl.active), 6)
                    self.assertEqual(len(set(active_cohorts)), 6)
                    # All remaining pending tasks are same-cohort duplicates and stay serialized.
                    self.assertEqual(len(ctrl.pending), 9)
                    for w in ctrl.pending:
                        self.assertEqual(p.refusal(w.task, ctrl._rows(), s_quiet.at), "width")
                    p.width = 8
                    for w in ctrl.pending:
                        self.assertEqual(p.refusal(w.task, ctrl._rows(), s_quiet.at), "cold_peer")

                    # A 7th distinct frozen cohort on JobProcSample is refused by the spike cushion
                    # (110.4 + 16.2 + 16.2 = 142.8 > 135.3 GiB), preserving a full 1x upper cushion.
                    if sample_cls is meter.JobProcSample:
                        c7 = (kind, "r", "repeat-7", 23)
                        self._seed_frozen_cohort(p, c7, base, peak, rows=5)
                        t7 = Task("peer-7", c7, 6_000_000, base, 9999)
                        self.assertEqual(p.refusal(t7, ctrl._rows(), s_quiet.at), "cold_peer")

    def test_same_cohort_frozen_serialization_under_probe_rows_2x_upper_and_probe_width_cap(self):
        s = sample(320, meter.JobProcSample)
        p = Policy(s, 64, 24_431_995, 32 * G)
        p.width = 16
        base = MemoryGate.base(6_000_000, 1_500_000)

        # Frozen ordinary cohort with < PROBE_ROWS (1 observation) still reserves 2*known upper.
        c_young = ("full", "r", "young-0", 23)
        self._seed_frozen_cohort(p, c_young, base, 10 * G, rows=1)
        t_y1 = Task("y1", c_young, 6_000_000, base, 1)
        t_y2 = Task("y2", c_young, 6_000_000, base, 2)
        self.assertEqual(p.prices(t_y1), (20 * G, 20 * G))
        # Same-cohort second task is ALWAYS serialized even at active=1 on 320 GiB.
        self.assertEqual(p.refusal(t_y2, [row(t_y1)], 0), "cold_peer")

        # Distinct frozen cohorts scale up to PROBE_WIDTH (8), then refuse the 9th with cold_peer.
        active = []
        for i in range(9):
            cohort = ("screen", "r", f"band-{i}", 23)
            self._seed_frozen_cohort(p, cohort, base, 6 * G, rows=5)
            cand = Task(f"f-{i}", cohort, 6_000_000, base, 10 + i)
            if i < 8:
                self.assertIsNone(p.refusal(cand, active, 0))
                active.append(row(cand))
            else:
                self.assertEqual(p.refusal(cand, active, 0), "cold_peer")
        self.assertEqual(len(active), 8)

        # Unmeasured/frozen tail tasks (size >= tail) still strictly enforce pilot limit 2.
        tail_a = Task("ta", ("full", "r", "chrA", 25), 25_000_000, MemoryGate.base(25_000_000, 1_500_000), 100)
        tail_b = Task("tb", ("full", "r", "chrB", 25), 25_000_000, MemoryGate.base(25_000_000, 1_500_000), 101)
        tail_c = Task("tc", ("full", "r", "chrC", 25), 25_000_000, MemoryGate.base(25_000_000, 1_500_000), 102)
        self.assertIsNone(p.refusal(tail_b, [row(tail_a)], 0))
        self.assertEqual(p.refusal(tail_c, [row(tail_a), row(tail_b)], 0), "cold_peer")

    def test_tight_scopes_unverified_host_and_nonzero_debt_alarm_brake_stay_at_two(self):
        base = MemoryGate.base(2_000_000, 500_000)

        def three_frozen(p, kind="screen", peak=2 * G):
            tasks = []
            for i in range(3):
                cohort = (kind, "r", f"tight-{i}", 21)
                self._seed_frozen_cohort(p, cohort, base, peak, rows=5)
                tasks.append(Task(f"t-{i}", cohort, 2_000_000, base, i))
            return tasks

        # 1) Tight 16/24/32 GiB scopes across Slurm/LSF/PBS/cgroup meters stay capped at 2.
        tight_cases = [
            ("cgroup-16g", meter.FastSample(0, 16 * G, 15 * G, 15 * G, 64 * G, 0, "/docker/cid"), 4 * G),
            ("slurm-24g", meter.JobProcSample(0, 24 * G, 22 * G, 22 * G, 64 * G, 0, "/slurm/uid_1/job_1/step_0"), 6 * G),
            ("lsf-32g", meter.JobProcSample(0, 32 * G, 30 * G, 30 * G, 64 * G, 0, "/lsf/cluster/job.1"), 6 * G),
            ("pbs-32g", meter.AdmissionSample(0, 32 * G, 30 * G, 30 * G, 64 * G, 0, "/pbs_jobs.service/jobid/1.pbs"), 4 * G),
            ("unscoped-proc-160g", meter.ProcSample(0, 160 * G, 150 * G, 150 * G, 300 * G, 0, "/user.slice"), 24 * G),
            ("shared-host-tight", meter.FastSample(0, 160 * G, 150 * G, 150 * G, 44 * G, 0, "/slurm/job_2"), 24 * G),
            ("ancestor-bound-tight", meter.FastSample(0, 160 * G, 150 * G, 48 * G, 300 * G, 0, "/slurm/job_3"), 24 * G),
        ]
        for label, s, reserve in tight_cases:
            with self.subTest(case=label):
                p = Policy(s, 32, 24_431_995, reserve)
                p.width = 8  # even if width is wide, cold_peer must stay at 2
                t0, t1, t2 = three_frozen(p)
                self.assertIn(p.refusal(t2, [row(t0), row(t1)], 0), ("cold_peer", "static_budget", "residual_budget"))
                if p.within_budget(*p.charges(0, [row(t0), row(t1), row(t2)])):
                    self.assertEqual(p.refusal(t2, [row(t0), row(t1)], 0), "cold_peer")

        # 2) On a roomy 160 GiB scope, 3rd cohort fits at debt=0, but ANY nonzero debt,
        #    braked, alarm, or stale sample immediately refuses the 3rd cohort.
        s160 = sample(160, meter.JobProcSample)._replace(own=142 * G, bound=142 * G)
        p = Policy(s160, 32, 24_431_995, 24 * G)
        p.width = 8
        t0, t1, t2 = three_frozen(p, peak=8 * G)
        self.assertIsNone(p.refusal(t2, [row(t0), row(t1)], 0))
        for debt in (1, 4 * G):
            p.debt = debt
            self.assertEqual(p.refusal(t2, [row(t0), row(t1)], 0), "cold_peer")
        p.debt = 0
        p.braked = True
        self.assertEqual(p.refusal(t2, [row(t0), row(t1)], 0), "braked")
        p.braked = False
        p.alarm = True
        self.assertEqual(p.refusal(t2, [row(t0), row(t1)], 0), "alarm")
        p.alarm = False
        self.assertEqual(p.refusal(t2, [row(t0), row(t1)], 5), "stale_sample")

    def test_sudden_rss_spike_in_frozen_cohort_triggers_brake_and_alarm_safely(self):
        for sample_cls in (meter.FastSample, meter.JobProcSample):
            with self.subTest(meter=sample_cls.__name__):
                now = 2000.0
                ctrl, s = self._dmel_controller(sample_cls, now, width=8, own_gib=150)
                p = ctrl.policy
                base = MemoryGate.base(6_000_000, 1_500_000)
                tasks = []
                for i in range(7):
                    cohort = ("screen", "r", f"spike-{i}", 23)
                    self._seed_frozen_cohort(p, cohort, base, 8 * G, rows=5)
                    tasks.append(Task(f"s-{i}", cohort, 6_000_000, base, i))

                # Admit 6 distinct frozen cohorts safely under verified headroom.
                active = []
                for t in tasks[:6]:
                    self.assertIsNone(p.refusal(t, active, now))
                    t.launch_upper = p.prices(t)[1]
                    active.append((t, 8 * G, 8 * G, 8 * G))
                p.tick(s._replace(at=now + 2, own=111 * G, bound=111 * G), active, True)

                # Cohort 0 suddenly spikes from 8 GiB -> 45 GiB over 12s (used = 86 GiB,
                # own = 74 GiB): danger immediately reprices cohort 0 >= 90 GiB and live
                # debt collapses cross-cohort scaling back to 2 (refusing cohort 6).
                spiked = [(tasks[0], 45 * G, 45 * G, 45 * G), *active[1:]]
                p.tick(s._replace(at=now + 14, own=74 * G, bound=74 * G), spiked, True)
                self.assertGreaterEqual(p.prices(tasks[0])[1], 90 * G)
                self.assertGreater(p.debt, 0)
                self.assertIsNotNone(p.refusal(tasks[6], spiked, now + 14))
                self.assertLess(s.limit - 74 * G, s.limit - p.reserve)

                # Continued gradual growth drops own to 55 GiB (<= 35% of 160 GiB) after
                # slope settles: brake cuts width and halts all new admissions well before
                # job limit without false alarm.
                surge1 = [(tasks[0], 64 * G, 64 * G, 64 * G), *active[1:]]
                p.tick(s._replace(at=now + 46, own=55 * G, bound=55 * G), surge1, True)
                self.assertTrue(p.braked)
                self.assertFalse(p.alarm)
                self.assertEqual(p.width, 4)
                self.assertEqual(p.refusal(tasks[6], surge1, now + 46), "braked")

                # Severe surge drops own to 30 GiB (<= alarm_floor): alarm latches while
                # 30 GiB still remains free inside the 160 GiB job limit.
                surge2 = [(tasks[0], 89 * G, 89 * G, 89 * G), *active[1:]]
                p.tick(s._replace(at=now + 48, own=30 * G, bound=30 * G), surge2, True)
                p.tick(s._replace(at=now + 50, own=30 * G, bound=30 * G), surge2, True)
                self.assertTrue(p.alarm)
                self.assertEqual(p.refusal(tasks[6], surge2, now + 50), "alarm")


class FrozenScreenBudgetAndUnfreezeTests(unittest.TestCase):
    def test_mhaesc_07_frozen_screen_admits_unrelated_cohorts_and_blocks_frozen_peer_multi_scheduler(self):
        # Exact 07_mhaESC live envelope: L=160 GiB, b0=5.52 GiB, reserve=24 GiB,
        # static_cap=130.48 GiB, width=6, cap=32, 2 active frozen screen tasks at
        # ~20.13 GiB private RSS each (40.26 GiB total), debt=0.33 GiB, room=90.07 GiB.
        limit = 160 * G
        b0 = int(5.52 * G)
        reserve = 24 * G
        own = int(114.07 * G)  # bound - reserve = 90.07 GiB free headroom
        rss_each = int(20.13 * G)
        debt = int(0.33 * G)
        for sample_cls in (meter.FastSample, meter.AdmissionSample, meter.JobProcSample):
            for size, base, observed_rows in (
                (120 << 20, int(7.25 * G), 5),  # < GIANT with large base (old 8*b=58 GiB cliff!)
                (120 << 20, int(7.25 * G), 0),  # < GIANT, live peak only (0 completions yet)
                (160 << 20, 5 * G, 5),          # >= GIANT, measured
                (160 << 20, 5 * G, 0),          # >= GIANT, live peak only
            ):
                with self.subTest(meter=sample_cls.__name__, size=size, rows=observed_rows):
                    s = sample_cls(1000.0, limit, own, own, 300 * G, 0, "/slurm/uid_1000/job_7/step_0")
                    p = Policy(s, 32, 32 << 20, reserve)
                    p.b0 = b0
                    p.width = 6
                    p.debt = debt
                    cohort_cm = ("screen", "r", "CM115057.1", size.bit_length())
                    t16 = Task("CM115057.1-16", cohort_cm, size, base, 16)
                    t17 = Task("CM115057.1-17", cohort_cm, size, base, 17)
                    c = p.stats(t16)
                    if observed_rows:
                        for k in range(observed_rows):
                            c.observe(f"done-{k}", base, rss_each)
                    else:
                        c.danger(base, rss_each)
                    p.freeze(t16, 900.0)
                    t16.launch_upper = t17.launch_upper = 4 * base

                    # Cold frozen (0 completions) keeps 2*known; measured frozen (>=PROBE_ROWS)
                    # uses 1.5*max(2*b, known), NOT L/3 (53.33) or 8*b (58).
                    if observed_rows:
                        expected_h = max(
                            (3 * max(2 * base, rss_each) + 1) // 2,
                            4 * base if size >= GIANT else 0,
                        )
                    else:
                        expected_h = max(2 * rss_each, 4 * base)
                    self.assertEqual(p.prices(t16), (expected_h, expected_h))
                    self.assertLess(expected_h, (limit + 2) // 3)

                    active = [
                        (t16, rss_each, rss_each, rss_each),
                        (t17, rss_each, rss_each, rss_each),
                    ]
                    static, residual = p.charges(0, active)
                    cap = limit - b0 - reserve
                    self.assertLess(static, cap - 30 * G)
                    self.assertLess(residual + debt, own - reserve - 30 * G)

                    # Unrelated pending ordinary & screen cohorts fit (never static_budget deadlock).
                    unrelated_ord = Task(
                        "chr2-ord", ("full", "r", "CM115058.1", 23), 6_000_000, 1 * G, 100
                    )
                    unrelated_scr = Task(
                        "chr2-scr", ("screen", "r", "CM115058.1", 26), 60 << 20, 2 * G, 101
                    )
                    self.assertIsNone(p.refusal(unrelated_ord, active, 1000.0))
                    self.assertIsNone(p.refusal(unrelated_scr, active, 1000.0))

                    # Quote snapshot matches live candidate charges and is LRU-neutral.
                    before_lru = list(p.cohorts)
                    quote = p.quote_wave(active, 0)
                    for cand in (unrelated_ord, unrelated_scr):
                        self.assertEqual(quote(cand), p.candidate_charges(cand, active, 0))
                    self.assertEqual(list(p.cohorts), before_lru)

                    # A 3rd task in the SAME frozen cohort is strictly blocked by frozen_peer.
                    same_cohort = Task("CM115057.1-18", cohort_cm, size, base, 18)
                    self.assertEqual(p.refusal(same_cohort, active, 1000.0), "frozen_peer")

    def test_wheat_08_320_gib_frozen_screen_avoids_l_over_3_starvation_multi_scheduler(self):
        # 08_wheat_JM19 envelope: L=320 GiB, reserve=32 GiB; 2 active frozen screen tasks
        # with observed ~20 GiB peaks must NOT consume 2*(L/3)=213.3 GiB of static budget.
        limit = 320 * G
        b0 = int(31.6 * G)
        reserve = 32 * G
        own = 248 * G
        for sample_cls in (meter.FastSample, meter.AdmissionSample, meter.JobProcSample):
            for size in (120 << 20, 180 << 20):
                with self.subTest(meter=sample_cls.__name__, size=size):
                    s = sample_cls(500.0, limit, own, own, 400 * G, 0, "/pbs_jobs.service/jobid/8.pbs")
                    p = Policy(s, 32, 64 << 20, reserve)
                    p.b0 = b0
                    p.width = 8
                    base = 6 * G
                    cohort = ("screen", "r", "chr1A", size.bit_length())
                    t1 = Task("w1", cohort, size, base, 1)
                    t2 = Task("w2", cohort, size, base, 2)
                    c = p.stats(t1)
                    for k in range(4):
                        c.observe(f"k-{k}", base, 20 * G)
                    p.freeze(t1, 400.0)
                    self.assertEqual(p.prices(t1), (30 * G, 30 * G))
                    self.assertLess(p.prices(t1)[1], (limit + 2) // 3)

                    active = [(t1, 20 * G, 20 * G, 20 * G), (t2, 20 * G, 20 * G, 20 * G)]
                    static, _ = p.charges(0, active)
                    self.assertLessEqual(static, 76 * G)  # 2*30G + <=16G margin, far below 213.3G!

                    other = Task("chr2B", ("screen", "r", "chr2B", 27), 80 << 20, 4 * G, 3)
                    self.assertIsNone(p.refusal(other, active, 500.0))
                    same = Task("w3", cohort, size, base, 4)
                    self.assertEqual(p.refusal(same, active, 500.0), "frozen_peer")

    def test_blind_unverified_pressure_and_huge_peak_frozen_screens_remain_strictly_gated(self):
        limit = 160 * G
        reserve = 24 * G
        l_third = (limit + 2) // 3

        # 1) Bare ProcSample (unverified scope) keeps (L+2)//3 and 8*b floor even with observations.
        s_proc = meter.ProcSample(0.0, limit, 140 * G, 140 * G, 300 * G, 0, "/user.slice")
        p_proc = Policy(s_proc, 32, 32 << 20, reserve)
        t_proc = Task("p1", ("screen", "r", "chr1", 27), 120 << 20, 4 * G, 1)
        for k in range(5):
            p_proc.stats(t_proc).observe(f"p-{k}", t_proc.base, 15 * G)
        p_proc.freeze(t_proc, 0.0)
        self.assertGreaterEqual(p_proc.prices(t_proc)[0], l_third)

        # 2) Verified scope but lost headroom (own <= 40% L) or braked or alarm keeps (L+2)//3.
        s_ok = meter.JobProcSample(0.0, limit, 130 * G, 130 * G, 300 * G, 0, "/lsf/cluster/job.1")
        p = Policy(s_ok, 32, 32 << 20, reserve)
        t = Task("s1", ("screen", "r", "chr1", 27), 120 << 20, 4 * G, 1)
        for k in range(5):
            p.stats(t).observe(f"s-{k}", t.base, 15 * G)
        p.freeze(t, 0.0)
        self.assertEqual(p.prices(t), ((3 * 15 * G + 1) // 2,) * 2)

        p.sample = s_ok._replace(own=64 * G, bound=64 * G)  # 40% free -> _screen_room() == 0
        self.assertGreaterEqual(p.prices(t)[0], l_third)
        p.sample = s_ok

        p.braked = True
        self.assertGreaterEqual(p.prices(t)[0], l_third)
        self.assertEqual(p.refusal(t, [], 0.0), "braked")
        p.braked = False

        p.alarm = True
        self.assertGreaterEqual(p.prices(t)[0], l_third)
        self.assertEqual(p.refusal(t, [], 0.0), "alarm")
        p.alarm = False

        # 3) Blind frozen screen (known == 0) and blind GIANT without observations keep (L+2)//3.
        t_blind = Task("b1", ("screen", "r", "blind", 28), 160 << 20, 5 * G, 2)
        p.freeze(t_blind, 0.0)
        self.assertGreaterEqual(p.prices(t_blind)[0], l_third)
        t_full_giant = Task("fg1", ("full", "r", "blind", 28), 160 << 20, 5 * G, 3)
        self.assertGreaterEqual(p.prices(t_full_giant)[0], max(l_third, 16 * t_full_giant.base))

        # 4) Genuinely huge observed peak (55 GiB on 160 GiB) reserves 2*known = 110 GiB and blocks.
        t_huge = Task("h1", ("screen", "r", "huge", 28), 160 << 20, 5 * G, 4)
        p.stats(t_huge).danger(t_huge.base, 55 * G)
        p.freeze(t_huge, 0.0)
        self.assertEqual(p.prices(t_huge), (110 * G, 110 * G))
        other = Task("o1", ("screen", "r", "other", 27), 80 << 20, 4 * G, 5)
        self.assertEqual(
            p.refusal(other, [(t_huge, 55 * G, 55 * G, 55 * G)], 0.0),
            "static_budget",
        )

        # 5) Freezing NEVER lowers the upper price across verified or unverified meters,
        #    even when 8*b > L//3 on a tight 64 GiB scope.
        for cls in (meter.FastSample, meter.AdmissionSample, meter.JobProcSample, meter.ProcSample):
            for lim, res in ((64 * G, 8 * G), (160 * G, 24 * G)):
                s_m = cls(0.0, lim, lim - 4 * G, lim - 4 * G, 300 * G, 0, "/slurm/uid_1/job_9")
                for kind, size, base in (
                    ("screen", 120 << 20, int(3.5 * G)),
                    ("screen", 160 << 20, 5 * G),
                    ("full", 64 << 20, 2 * G),
                    ("full", 6 << 20, 1 * G),
                ):
                    with self.subTest(meter=cls.__name__, limit=lim, kind=kind, size=size):
                        pm = Policy(s_m, 32, 32 << 20, res)
                        tm = Task("m", (kind, "r", "q", size.bit_length()), size, base, 1)
                        for k in range(5):
                            pm.stats(tm).observe(f"m-{k}", base, 6 * G)
                        _, h_before = pm.prices(tm)
                        pm.freeze(tm, 0.0)
                        _, h_after = pm.prices(tm)
                        self.assertGreaterEqual(h_after, h_before)

    def test_measured_frozen_full_tail_avoids_l_over_3_when_verified_and_keeps_tail_pilot(self):
        limit = 320 * G
        reserve = 32 * G
        l_third = (limit + 2) // 3
        for sample_cls in (meter.FastSample, meter.AdmissionSample, meter.JobProcSample):
            with self.subTest(meter=sample_cls.__name__):
                s = sample_cls(0.0, limit, 280 * G, 280 * G, 400 * G, 0, "/slurm/uid_1/job_10")
                p = Policy(s, 32, 32 << 20, reserve)
                t1 = Task("ft1", ("full", "r", "chr1", 26), 60 << 20, 2 * G, 1)
                t2 = Task("ft2", ("full", "r", "chr1", 26), 60 << 20, 2 * G, 2)
                for k in range(TAIL_PROBE_ROWS):
                    p.stats(t1).observe(f"t-{k}", t1.base, 15 * G)
                p.freeze(t1, 0.0)
                # Verified + measured frozen tail bills 2*known (30 GiB), not L/3 (106.7 GiB).
                self.assertEqual(p.prices(t1), (30 * G, 30 * G))
                self.assertLess(p.prices(t1)[1], l_third)
                # Same-cohort tail is still serialized by tail_pilot (or cold_peer).
                self.assertIn(p.refusal(t2, [row(t1)], 0.0), ("tail_pilot", "cold_peer"))
                # Losing verified room (<= 65% free for full) immediately restores L/3.
                p.sample = s._replace(own=200 * G, bound=200 * G)
                self.assertGreaterEqual(p.prices(t1)[0], l_third)

        # Bare ProcSample also keeps L/3 on measured frozen tail.
        s_proc = meter.ProcSample(0.0, limit, 280 * G, 280 * G, 400 * G, 0, "/user.slice")
        p_proc = Policy(s_proc, 32, 32 << 20, reserve)
        tp = Task("ftp", ("full", "r", "chr1", 26), 60 << 20, 2 * G, 1)
        for k in range(TAIL_PROBE_ROWS):
            p_proc.stats(tp).observe(f"p-{k}", tp.base, 15 * G)
        p_proc.freeze(tp, 0.0)
        self.assertGreaterEqual(p_proc.prices(tp)[0], l_third)

    def test_idle_frozen_cohorts_unfreeze_after_fresh_and_quiet_without_active_tasks(self):
        s = sample(160, meter.JobProcSample)._replace(own=140 * G, bound=140 * G)
        p = Policy(s, 32, 32 << 20, 24 * G)

        t_scr = Task("scr-0", ("screen", "r", "CM115057.1", 27), 120 << 20, 4 * G, 1)
        t_ord = Task("ord-0", ("full", "r", "CM115058.1", 23), 6_000_000, 1 * G, 2)
        p.freeze(t_scr, 10.0)
        p.freeze(t_ord, 10.0)
        c_scr = p.stats(t_scr)
        c_ord = p.stats(t_ord)
        self.assertTrue(c_scr.frozen and c_ord.frozen)

        # 4 completions finish on both cohorts, then BOTH cohorts become completely idle.
        for k in range(4):
            c_scr.observe(f"s-{k}", t_scr.base, 18 * G)
            c_ord.observe(f"o-{k}", t_ord.base, 4 * G)

        # Before need_quiet (120s): idle screen cohort remains frozen.
        p.tick(s._replace(at=120.0), [], True)
        self.assertTrue(c_scr.frozen)
        self.assertTrue(c_ord.frozen)

        # While braked (gradual pressure, no alarm): idle screen cohort must NOT unfreeze past need_quiet.
        p.tick(s._replace(at=135.0, own=55 * G, bound=55 * G), [], True)
        self.assertTrue(p.braked)
        self.assertFalse(p.alarm)
        self.assertTrue(c_scr.frozen)
        # Recover brake (2 healthy samples > 45% L -> at=137, 139); self.quiet was updated at 135.
        p.tick(s._replace(at=137.0, own=140 * G, bound=140 * G), [], True)
        p.tick(s._replace(at=139.0, own=140 * G, bound=140 * G), [], True)
        self.assertFalse(p.braked)
        self.assertTrue(c_scr.frozen)

        # While alarm is latched (even past 120s quiet), idle screen cohort must NOT unfreeze.
        p.alarm = True
        p.tick(s._replace(at=255.0, own=140 * G, bound=140 * G), [], True)
        self.assertTrue(c_scr.frozen)
        # Clear alarm (30s alarm_quiet at 285) and brake (2 healthy samples at 287, 289);
        # last pressure tick was at 255 -> 255 + 120 = 375 unfreezes idle screen cohort!
        p.tick(s._replace(at=285.0, own=140 * G, bound=140 * G), [], True)
        self.assertFalse(p.alarm)
        p.tick(s._replace(at=287.0, own=140 * G, bound=140 * G), [], True)
        p.tick(s._replace(at=289.0, own=140 * G, bound=140 * G), [], True)
        self.assertFalse(p.braked)
        self.assertTrue(c_scr.frozen)

        # 120s after quiet (255 + 120 = 375): idle screen cohort unfreezes with active=[]!
        p.tick(s._replace(at=375.0, own=140 * G, bound=140 * G), [], True)
        self.assertFalse(c_scr.frozen)
        self.assertEqual(c_scr.spikes, 0)
        # Ordinary cohort still needs 32 fresh completions and 240s quiet.
        self.assertTrue(c_ord.frozen)

        for k in range(4, 32):
            c_ord.observe(f"o-{k}", t_ord.base, 4 * G)
        p.tick(s._replace(at=494.0, own=140 * G, bound=140 * G), [], True)
        self.assertTrue(c_ord.frozen)  # 494 - 255 = 239 < 240
        p.tick(s._replace(at=495.0, own=140 * G, bound=140 * G), [], True)
        self.assertFalse(c_ord.frozen)
        self.assertEqual(c_ord.spikes, 0)

    def test_mhaesc_07_measured_frozen_giant_resists_peer_ratio_inflation_and_2x_deadlock(self):
        # Exact 07_mhaESC live deadlock regression: L=160 GiB, b0=2.96 GiB, reserve=24 GiB,
        # static_cap=133.04 GiB, margin=13.33 GiB (JobProcSample), width=7, cap=32,
        # debt=0.32 GiB. CM115057.1 has 20 completed local screen tasks (known=22.97 GiB),
        # while a sibling cohort in the same band has a high peer.ratio such that
        # peer.ratio * b = 47.06 GiB (previously inflating each frozen task to 58.83 GiB!).
        limit = 160 * G
        b0 = int(2.96 * G)
        reserve = 24 * G
        known = int(22.97 * G)
        debt = int(0.32 * G)
        own = limit - b0 - 2 * known  # ~111.10 GiB free (bound - reserve ~ 87.10 GiB)
        size = 160 << 20
        base = int(6.5 * G)
        sibling_base = int(2.0 * G)
        sibling_peak = int(47.06 * G * sibling_base / base)  # peer.ratio * base ≈ 47.06 GiB
        expected_h = (3 * known + 1) // 2  # ~34.46 GiB (1.5 * known, > 4*b=26 GiB)

        for sample_cls in (meter.FastSample, meter.AdmissionSample, meter.JobProcSample):
            with self.subTest(meter=sample_cls.__name__):
                s = sample_cls(1000.0, limit, own, own, 300 * G, 0, "/slurm/uid_1000/job_7/step_0")
                p = Policy(s, 32, 32 << 20, reserve)
                p.b0 = b0
                p.width = 7
                p.debt = debt

                # Seed sibling cohort in the SAME band with high peer.ratio.
                band_bits = size.bit_length()
                sib_t = Task("sib-0", ("screen", "r", "CM115099.1", band_bits), size, sibling_base, 1)
                p.stats(sib_t).observe("sib-done-0", sibling_base, sibling_peak)

                # Seed CM115057.1 with 20 completed local screen tasks, then freeze it.
                cohort_cm = ("screen", "r", "CM115057.1", band_bits)
                t11 = Task("CM115057.1-11", cohort_cm, size, base, 11)
                t12 = Task("CM115057.1-12", cohort_cm, size, base, 12)
                c = p.stats(t11)
                for k in range(20):
                    c.observe(f"cm-done-{k}", base, known)
                p.freeze(t11, 900.0)
                p.width = 7  # matches live 07_mhaESC post-freeze width=7
                t11.launch_upper = t12.launch_upper = int(30.82 * G)

                # (a) Cross-cohort prior must NOT inflate CM115057.1 to ~58.83 GiB,
                # (b) Billing uses 1.5 * known (~34.46 GiB), NOT 2 * known (~45.94 GiB).
                self.assertEqual(p.prices(t11), (expected_h, expected_h))
                self.assertLess(expected_h, 35 * G)

                active = [
                    (t11, known, known, known),
                    (t12, known, known, known),
                ]
                static, residual = p.charges(0, active)
                cap = limit - b0 - reserve
                room_limit = own - reserve
                self.assertLess(static, cap - 50 * G)
                self.assertLess(residual + debt, room_limit - 50 * G)

                # (c) Unrelated non-giant pending tasks pack cleanly up to width=7.
                packed = list(active)
                for i in range(5):
                    kind = "screen" if i % 2 == 0 else "full"
                    cand_size = (60 << 20) if kind == "screen" else 6_000_000
                    cand_base = 2 * G if kind == "screen" else 1 * G
                    cand = Task(
                        f"other-{i}",
                        (kind, "r", f"CM1150{58 + i}.1", cand_size.bit_length()),
                        cand_size,
                        cand_base,
                        100 + i,
                    )
                    self.assertEqual(
                        p.quote_wave(packed, 0)(cand),
                        p.candidate_charges(cand, packed, 0),
                    )
                    self.assertIsNone(p.refusal(cand, packed, 1000.0))
                    packed.append((cand, 0, 0, 0))
                self.assertEqual(len(packed), p.width)

                # (d) A 3rd GIANT (even on a different unfrozen chromosome) is refused by giant_pilot.
                third_giant = Task(
                    "other-giant", ("screen", "r", "CM115070.1", band_bits), size, base, 200
                )
                self.assertEqual(p.refusal(third_giant, active, 1000.0), "giant_pilot")

                # (e) A 3rd task in the SAME frozen cohort is refused by frozen_peer.
                same_cohort = Task("CM115057.1-13", cohort_cm, size, base, 13)
                self.assertEqual(p.refusal(same_cohort, active, 1000.0), "frozen_peer")

                # (f) quote_wave matches candidate_charges and is LRU-neutral across all candidates.
                before_lru = list(p.cohorts)
                quote = p.quote_wave(active, 0)
                for cand in (t11, same_cohort, third_giant):
                    self.assertEqual(quote(cand), p.candidate_charges(cand, active, 0))
                self.assertEqual(list(p.cohorts), before_lru)

                # Cold frozen screen cohort (0 completions) STILL retains cross-cohort prior (~58.83 GiB).
                cold_cohort = ("screen", "r", "CM115080.1", band_bits)
                t_cold = Task("cold-1", cold_cohort, size, base, 300)
                p.stats(t_cold).danger(base, known)
                p.freeze(t_cold, 900.0)
                self.assertGreater(p.prices(t_cold)[0], 58 * G)
                self.assertEqual(p.quote_wave(active, 0)(t_cold), p.candidate_charges(t_cold, active, 0))

                # Partially observed frozen screen cohort (1..3 completions) avoids cross-cohort inflation
                # while retaining conservative 2 * known upper.
                partial_cohort = ("screen", "r", "CM115081.1", band_bits)
                t_partial = Task("partial-1", partial_cohort, size, base, 301)
                for k in range(2):
                    p.stats(t_partial).observe(f"part-{k}", base, known)
                p.freeze(t_partial, 900.0)
                self.assertEqual(p.prices(t_partial), (2 * known, 2 * known))
                self.assertEqual(
                    p.quote_wave(active, 0)(t_partial), p.candidate_charges(t_partial, active, 0)
                )

                # Pressure / lost headroom fallbacks revert measured frozen cohort to cross-cohort prior & >= L/3.
                l_third = (limit + 2) // 3
                for label, mutate, restore in (
                    ("braked", lambda: setattr(p, "braked", True), lambda: setattr(p, "braked", False)),
                    ("alarm", lambda: setattr(p, "alarm", True), lambda: setattr(p, "alarm", False)),
                    (
                        "lost_room",
                        lambda: setattr(p, "sample", s._replace(own=64 * G, bound=64 * G)),
                        lambda: setattr(p, "sample", s),
                    ),
                ):
                    with self.subTest(fallback=label):
                        mutate()
                        self.assertGreaterEqual(p.prices(t11)[0], max(l_third, 58 * G))
                        self.assertEqual(
                            p.quote_wave(active, 0)(t11), p.candidate_charges(t11, active, 0)
                        )
                        restore()

        # Bare ProcSample (unverified) and blind frozen (known == 0) retain L/3 and cross-cohort prior.
        s_proc = meter.ProcSample(1000.0, limit, own, own, 300 * G, 0, "/user.slice")
        p_proc = Policy(s_proc, 32, 32 << 20, reserve)
        sib_proc = Task("sib-p", ("screen", "r", "CM115099.1", size.bit_length()), size, sibling_base, 1)
        p_proc.stats(sib_proc).observe("sib-done-0", sibling_base, sibling_peak)
        t_proc = Task("cm-p", ("screen", "r", "CM115057.1", size.bit_length()), size, base, 2)
        for k in range(20):
            p_proc.stats(t_proc).observe(f"p-{k}", base, known)
        p_proc.freeze(t_proc, 900.0)
        self.assertGreaterEqual(p_proc.prices(t_proc)[0], max((limit + 2) // 3, 58 * G))
        self.assertEqual(p_proc.quote_wave([], 0)(t_proc), p_proc.candidate_charges(t_proc, [], 0))

        # Cold frozen cohort without sibling outlier still uses conservative 2 * known (NOT 1.5 * known).
        s_clean = meter.JobProcSample(1000.0, limit, own, own, 300 * G, 0, "/slurm/uid_1000/job_8")
        p_clean = Policy(s_clean, 32, 32 << 20, reserve)
        t_cold_only = Task("cold-only", ("screen", "r", "CM115082.1", size.bit_length()), size, base, 3)
        p_clean.stats(t_cold_only).danger(base, known)
        p_clean.freeze(t_cold_only, 900.0)
        self.assertEqual(p_clean.prices(t_cold_only), (2 * known, 2 * known))
        # Blind frozen cohort (known == 0) keeps >= (L + 2) // 3.
        t_zero = Task("blind-zero", ("screen", "r", "CM115083.1", size.bit_length()), size, base, 4)
        p_clean.freeze(t_zero, 900.0)
        self.assertGreaterEqual(p_clean.prices(t_zero)[0], (limit + 2) // 3)
        self.assertEqual(p_clean.quote_wave([], 0)(t_zero), p_clean.candidate_charges(t_zero, [], 0))

    def test_mm2_screen_210mb_high_concurrency_and_safety_boundaries(self):
        from server.tools.lgz_core.repair_mummer import mm2_screen_base

        target_bp = 210_000_000
        query_bp = 2_000_000
        base = mm2_screen_base(target_bp, query_bp)
        self.assertEqual(base, 8 * target_bp + 2 * query_bp)
        self.assertEqual(mm2_screen_base(12_000_000, query_bp), 512 << 20)
        real_peak = int(1.71 * G)

        for limit_gib, min_high_conc in ((100, 14), (160, 24)):
            limit = limit_gib * G
            own = int(limit_gib * 0.90) * G
            reserve = min(32 * G, max(8 * G, 15 * limit // 100))
            for sample_cls in (meter.FastSample, meter.AdmissionSample, meter.JobProcSample):
                for task_size in (GIANT - 1, target_bp):
                    with self.subTest(limit_gib=limit_gib, meter=sample_cls.__name__, size=task_size):
                        s = sample_cls(0.0, limit, own, own, 300 * G, 0, "/slurm/uid_1000/job_mm2")
                        p = Policy(s, 32, 32 << 20, reserve)
                        cohort = ("mm2_screen", "mm2-recipe", "CM115057.1", target_bp.bit_length())

                        def mk(idx):
                            return Task(f"mm2-{idx}", cohort, task_size, base, idx)

                        # Blind wave: NOT capped at 2 by giant_pilot or tail_pilot!
                        blind_active = []
                        for i in range(10):
                            cand = mk(i)
                            self.assertEqual(
                                p.quote_wave(blind_active, 0)(cand),
                                p.candidate_charges(cand, blind_active, 0),
                            )
                            reason = p.refusal(cand, blind_active, 0.0)
                            if reason is not None:
                                self.assertNotIn(reason, ("giant_pilot", "tail_pilot", "cold_peer"))
                                break
                            blind_active.append(row(cand))
                        self.assertGreaterEqual(len(blind_active), 4)

                        # After 4 measured completions (1.71 GiB real peak) and quiet ticks,
                        # concurrency ramps smoothly into high concurrency (14..32).
                        for i in range(4):
                            p.stats(mk(i)).observe(f"done-{i}", base, real_peak)
                        for at in range(2, 242, 2):
                            p.tick(s._replace(at=float(at)), [], True, saturated=True)
                        wave = []
                        for i in range(4, 40):
                            cand = mk(i)
                            self.assertEqual(
                                p.quote_wave(wave, 0)(cand),
                                p.candidate_charges(cand, wave, 0),
                            )
                            if not p.fits(cand, wave, 240.0):
                                break
                            wave.append((cand, real_peak, real_peak, real_peak))
                        self.assertGreaterEqual(len(wave), min_high_conc)

                        # Safety boundaries: braked, alarm, debt, and static_budget still enforce limits.
                        p.braked = True
                        self.assertEqual(p.refusal(mk(99), [], 240.0), "braked")
                        p.braked = False
                        p.alarm = True
                        self.assertEqual(p.refusal(mk(99), [], 240.0), "alarm")
                        p.alarm = False
                        p.debt = own
                        self.assertEqual(p.refusal(mk(99), [], 240.0), "residual_budget")
                        p.debt = 0

                        # Exceedance above upper h still freezes the mm2_screen cohort.
                        spike_task = mk(100)
                        spike_peak = p.prices(spike_task)[1] + G
                        p.tick(s._replace(at=242.0), [(spike_task, spike_peak, spike_peak, spike_peak)], True)
                        self.assertTrue(p.stats(spike_task).frozen)

        # Bare ProcSample (unverified): strictly conservative width=2, cold >= L//5, cold_peer refusal.
        s_proc = meter.ProcSample(0.0, 160 * G, 144 * G, 144 * G, 300 * G, 0, "/user.slice")
        p_proc = Policy(s_proc, 32, 32 << 20, 24 * G)
        self.assertEqual(p_proc.width, 2)
        t0 = Task("p0", ("mm2_screen", "mm2-recipe", "CM115057.1", target_bp.bit_length()), GIANT - 1, base, 0)
        t1 = Task("p1", ("mm2_screen", "mm2-recipe", "CM115057.1", target_bp.bit_length()), GIANT - 1, base, 1)
        self.assertGreaterEqual(p_proc.prices(t0)[1], 160 * G // 5)
        self.assertIsNone(p_proc.refusal(t0, [], 0.0))
        self.assertEqual(p_proc.refusal(t1, [row(t0)], 0.0), "cold_peer")

    def test_mm2_screen_controller_and_legacy_gate_admission(self):
        from server.tools.lgz_core.repair_mummer import MummerExecution, PreparedMummerInput, mm2_screen_base

        target_bp = 210_000_000
        query_bp = 2_000_000
        mm2_tool = {"resolved": "/usr/bin/minimap2", "sha256": "a" * 64, "version": "2.28"}
        tools = {
            name: {"resolved": f"/usr/bin/{name}", "sha256": "b" * 64, "version": "4.0"}
            for name in ("nucmer", "delta-filter", "show-coords")
        }
        sizes = [target_bp] * 8
        with ThreadPoolExecutor(max_workers=16) as pool:
            legacy = MemoryGate(
                pool, 16, sizes,
                meter.Sample(140 * G, "donau", 300 * G, 140 * G, "donau", 160 * G),
            )
            # Legacy MemoryGate: mm2_screen uses lightweight base without giant surge_factor=24
            # and does not pollute nucmer tail_completions.
            self.assertEqual(legacy.surge_factor, MemoryGate.GIANT_POOL_SURGE_FACTOR)
            mm2_base = mm2_screen_base(target_bp, query_bp)
            mm2_charge = legacy.submit(
                GIANT - 1, query_bp,
                lambda: legacy.observe(target_bp, query_bp, int(1.5 * G)), (),
                query_scope="q-mm2", work_class="mm2_screen", base=mm2_base,
            )
            mm2_charge.result(timeout=5)
            self.assertEqual(legacy.tail_completions, {})
            self.assertIn((GIANT - 1).bit_length(), legacy.mm2_scale)

            # Adaptive Controller via MummerExecution.submit_part: dispatches >= 5 concurrent 210 Mb
            # mm2_screen tasks on 160 GiB verified headroom without giant_pilot capping at 2.
            now = time.monotonic()
            s = sample(160, meter.JobProcSample)._replace(at=now, own=140 * G, bound=140 * G)
            ctrl = Controller(legacy, Event(), "manual", None, s, 24 * G)
            inputs = {
                i: PreparedMummerInput(Path(f"/nonexistent/p{i}.fa"), f"{i:064x}")
                for i in range(1, 9)
            }
            execution = MummerExecution(
                {}, [[(f"d{i}", "A")] for i in range(1, 9)], [], inputs, pool, 16, Event(), gate=ctrl
            )
            started = Queue()
            release = Event()

            def hold(server_dir, idx):
                started.put(idx)
                release.wait(timeout=10)
                return idx

            with patch.dict(os.environ, {"GPM_LGZ_SCREEN_ALIGNER": "auto"}):
                for i in range(1, 9):
                    execution.submit_part(
                        i, query_bp, hold, Path("/nonexistent/server"), i,
                        kind="screen", query_digest="qsha", tools=tools, minimap_tool=mm2_tool,
                    )
            try:
                with ctrl.lock:
                    for w in ctrl.pending:
                        self.assertEqual(w.task.cohort[0], "mm2_screen")
                        self.assertEqual(w.task.size, GIANT - 1)
                        self.assertEqual(w.task.base, mm2_base)
                    ctrl._dispatch(now)
                    dispatched = len(ctrl.active)
                self.assertGreaterEqual(dispatched, 5)
                for _ in range(dispatched):
                    started.get(timeout=5)
            finally:
                release.set()
                ctrl.close()


