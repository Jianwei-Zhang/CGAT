import contextlib
import io
import hashlib
import json
import mmap
import os
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from server.tools.grt_core import repair_mummer as engine
from server.tools.grt_core.repair_structural import _step2_anchor_pairs


class MummerJobMemoryTests(unittest.TestCase):
    def setUp(self):
        # These gates use inert worker pools / synthetic clocks; tests explicitly
        # advance the wave. Never leak a real timer into a subsequent test.
        wake = patch.object(engine.MemoryGate, '_arm_wake')
        wake.start()
        self.addCleanup(wake.stop)

    def test_oversized_resolver_cannot_borrow_solo_mummer_pilot(self):
        from unittest.mock import Mock
        pool = Mock()
        gate = engine.MemoryGate(pool, 4, [100], 20 << 30)
        gate.budget = 1
        future = gate.submit(100, 100, lambda: None, (), work_class="resolver")
        with self.assertRaisesRegex(RuntimeError, 'resolver reservation'):
            future.result(timeout=1)
        pool.submit.assert_not_called()

    def test_reservations_cold_start_repricing_and_small_backfill(self):
        from unittest.mock import Mock
        pool = Mock()
        big = 32 << 20
        gate = engine.MemoryGate(pool, 8, [big, 1], 5 << 30)
        insert = lambda size: gate.submit(size, 0, lambda: None, ())
        first, second, third, small = [insert(size) for size in (big, big, big, 1)]
        self.assertEqual(set(gate.running), {first, second})
        gate.observe(big, 0, 2 << 30)
        gate.observe(1, 0, 1)
        gate.observe(big, 0, 1)
        self.assertEqual(gate.scale, 2048)
        # Only 1.5 GiB remains after repricing the second heavy partition.
        fn, *args = pool.submit.call_args_list[0].args
        fn(*args)
        self.assertEqual(set(gate.running), {second, small})
        self.assertFalse(third.running())

    def test_memory_gate_throttles_on_live_headroom_drop_and_recovers(self):
        from unittest.mock import Mock
        pool = Mock()
        big = 64 << 20  # base = 2 GiB
        clock = [100.0]
        live = [160 << 30]
        with patch.object(engine.time, "monotonic", side_effect=lambda: clock[0]), \
                patch.object(engine, "mummer_memory_sample", side_effect=lambda: engine.job_headroom.Sample(live[0], "donau", None, live[0], "donau")):
            gate = engine.MemoryGate(pool, 32, [big] * 10, 160 << 30)
            for _ in range(4):
                gate.observe(big, 0, 2 << 30)
            # Static job budget leaves a 24 GiB reserve; 10 * 2 GiB = 20 GiB << 112 GiB.
            f1 = gate.submit(big, 0, lambda: None, ())
            f2 = gate.submit(big, 0, lambda: None, ())
            self.assertEqual(set(gate.running), {f1, f2})
            # Advance past refresh + warmup and simulate a repeat-heavy RSS spike leaving only 20 GiB.
            clock[0] += 40.0
            live[0] = 20 << 30
            f3 = gate.submit(big, 0, lambda: None, ())
            self.assertNotIn(f3, gate.running)
            self.assertFalse(f3.running())
            # When live headroom recovers above reserve + est, completing a worker resumes dispatch.
            clock[0] += 15.0
            live[0] = 90 << 30
            fn, *args = pool.submit.call_args_list[0].args
            fn(*args)
            self.assertIn(f3, gate.running)

    def test_memory_gate_ramps_smoothly_and_tightens_scale_on_late_spike(self):
        from unittest.mock import Mock
        pool = Mock()
        big = 32 << 20  # base = 1 GiB
        gate = engine.MemoryGate(pool, 32, [big] * 10 + [1], 160 << 30)
        gate.observe(big, 0, 1 << 30)
        # First calibration caps width at 4 rather than jumping straight from 2 to 32.
        submitted = [gate.submit(big, 0, lambda: None, ()) for _ in range(10)]
        self.assertEqual(len(gate.running), 4)
        # Even a smaller partition with a high-repeat peak tightens scale monotonically.
        gate.observe(1, 0, 4 << 30)
        self.assertGreaterEqual(gate.scale, 8 * 1024)
        # Subsequent heavy observations ramp concurrency smoothly.
        gate.observe(big, 0, 1 << 30)
        gate.observe(big, 0, 1 << 30)
        self.assertEqual(gate.observed_heavy, 3)
        gate._cancel_wake()

    def test_memory_gate_warmup_ramp_unlocks_long_running_heavy_waves_and_reprices(self):
        from unittest.mock import Mock
        pool = Mock()
        big = 64 << 20  # base = 2 GiB
        clock = [100.0]
        live = [320 << 30]
        with patch.object(engine.time, "monotonic", side_effect=lambda: clock[0]), \
                patch.object(engine, "mummer_memory_sample", side_effect=lambda: engine.job_headroom.Sample(live[0], "donau", None, live[0], "donau")):
            gate = engine.MemoryGate(pool, 32, [big] * 12, 320 << 30)
            try:
                for _ in range(12):
                    gate.submit(big, 0, lambda: None, ())
                self.assertEqual(len(gate.running), 2)
                # Before uncalibrated wave wait completes, live wake does not prematurely expand.
                clock[0] += 60.0
                live[0] = 308 << 30
                gate._wake()
                self.assertEqual(len(gate.running), 2)
                # After uncalibrated wave wait completes with ample live headroom, wave ramps 2 -> 4.
                clock[0] += 65.0
                gate._wake()
                self.assertEqual(len(gate.running), 4)
                # Another settled wave ramps 4 -> 8, and caps at MAX_UNCALIBRATED_WIDTH (8) until calibrated.
                clock[0] += 125.0
                live[0] = 296 << 30
                gate._wake()
                self.assertEqual(len(gate.running), 8)
                clock[0] += 125.0
                gate._wake()
                self.assertEqual(len(gate.running), 8)
                # Once calibrated with a true peak, a transient wave no longer inflates the measured peak; low headroom still brakes.
                gate.observe(big, 0, 2 << 30)
                clock[0] += 35.0
                live[0] = 20 << 30
                gate._wake()
                self.assertEqual(gate.scale, 1024)
                self.assertEqual(len(gate.running), 8)
            finally:
                gate._cancel_wake()

    def test_shared_node_drop_is_a_brake_not_a_worker_rss_measurement(self):
        from unittest.mock import Mock
        G = 1 << 30
        clock = [100.0]
        sample = engine.job_headroom.Sample
        start = sample(320*G, 'donau', 240*G, 320*G, 'donau')
        with patch.object(engine.time, 'monotonic', side_effect=lambda: clock[0]), patch.object(engine, 'mummer_memory_sample') as read:
            gate = engine.MemoryGate(Mock(), 64, [64 << 20]*64, start)
            self.addCleanup(gate._cancel_wake)
            for i in range(64): gate.submit(64 << 20, 0, lambda: None, ())
            self.assertEqual(len(gate.running), 2)
            clock[0] += 125
            read.return_value = sample(318*G, 'donau', 90*G, 318*G, 'donau')
            gate._wake()
            self.assertEqual(gate.scale, 1024)
            self.assertEqual(len(gate.running), 4)
            clock[0] += 125
            read.return_value = sample(289*G, 'donau', 90*G, 289*G, 'donau')
            gate._wake()
            self.assertGreater(gate.wave_scale, 3*1024)
            for _ in range(4): gate.observe(64 << 20, 0, 2*G)
            clock[0] += 35
            read.return_value = sample(307*G, 'donau', 90*G, 307*G, 'donau')
            gate._wake()
            self.assertEqual(gate.scale, 1024)
            self.assertEqual(len(gate.running), 8)
            clock[0] += 35
            gate._wake()
            self.assertEqual(len(gate.running), 8)  # one light wave is not a wide-wave plateau
            clock[0] += 125
            gate._wake()
            self.assertGreaterEqual(len(gate.running), 16)
            self.assertEqual(gate.reserve, 32*G)
            for bound, host in ((15*G, 90*G), (310*G, 15*G)):
                before=len(gate.running); clock[0] += 35
                read.return_value=sample(bound,'donau',host,bound,'donau'); gate._wake()
                self.assertEqual(len(gate.running), before)

    def test_late_job_surge_stops_ramp_and_replacement_until_settled(self):
        from unittest.mock import Mock
        G = 1 << 30
        clock = [100.0]
        sample = lambda used: engine.job_headroom.Sample((320-used)*G, 'donau', 500*G, (320-used)*G, 'donau')
        with patch.object(engine.time, 'monotonic', side_effect=lambda: clock[0]), patch.object(engine, 'mummer_memory_sample') as read:
            gate = engine.MemoryGate(Mock(), 64, [64 << 20]*64, sample(20))
            self.addCleanup(gate._cancel_wake)
            for _ in range(8):
                gate.observe(64 << 20, 0, 2*G)
            for _ in range(64):
                gate.submit(64 << 20, 0, lambda: None, ())
            def tick(seconds, used):
                clock[0] += seconds
                read.return_value = sample(used)
                gate._wake()
            tick(35, 20)
            self.assertEqual(len(gate.running), 8)
            tick(125, 196)
            self.assertEqual(len(gate.running), 8)
            tick(60, 295)
            self.assertGreaterEqual(gate.growth_reserve, 99*G)
            future = next(iter(gate.running))
            del gate.running[future], gate.started_at[future]
            gate.dispatch()
            self.assertEqual(len(gate.running), 7)
            self.assertEqual(gate.scale, 1024)
            clock[0] += 15
            read.return_value = engine.job_headroom.Sample(300*G, 'cgroup', 500*G, None, 'unavailable')
            gate._wake()
            self.assertEqual(len(gate.running), 7)  # no expansion on loss of telemetry
            tick(130, 140)
            self.assertEqual(gate.growth_reserve, 0)
            tick(120, 140)
            self.assertLessEqual(len(gate.running), 15)  # no instant return to old width
            tick(120, 140)
            self.assertGreaterEqual(len(gate.running), 16)

    def test_query_size_does_not_certify_a_tiny_target(self):
        from unittest.mock import Mock
        gate = engine.MemoryGate(Mock(), 64, [64 << 20] * 20 + [1], 320 << 30)
        gate.observe(1, 1 << 30, 2 << 30)
        self.assertFalse(gate.calibrated)

    def test_residual_is_not_released_on_birthday_or_missing_proc(self):
        from unittest.mock import Mock
        G = 1 << 30
        gate = engine.MemoryGate(Mock(), 8, [64 << 20]*8, 20*G)
        for _ in range(4):
            gate.observe(64 << 20, 0, 4*G)
        first = gate.submit(64 << 20, 0, lambda: None, ())
        gate._register(first, 123)
        gate.started_at[first] -= 1800
        gate._set_sample(engine.job_headroom.Sample(12*G, 'limit', None, None, ''))
        second = gate.submit(64 << 20, 0, lambda: None, ())
        self.assertNotIn(second, gate.running)  # 12 - 4 - 4 < reserve (6)
        gate._apply_native([(first, 123, None)], time.monotonic())
        gate.dispatch()
        self.assertNotIn(second, gate.running)
        gate._apply_native([(first, 123, (3*G, 4*G))], time.monotonic())
        gate.dispatch()
        self.assertIn(second, gate.running)  # charge only the remaining 1 GiB

    def test_active_long_pilot_keeps_reserve_after_cheap_siblings_finish(self):
        from unittest.mock import Mock
        G, M = 1 << 30, 1 << 20
        sample = engine.job_headroom.Sample(290*G, 'donau', 400*G, 290*G, 'donau', 320*G)
        gate = engine.MemoryGate(Mock(), 64, [2*M]*20 + [128*M]*4, sample)
        f = gate.submit(128*M, 0, lambda: None, ())
        for _ in range(3):
            gate.observe(128*M, 0, 2*G)
        self.assertEqual(gate._estimate(gate.running[f]), 320*G//3)
        new = engine.WorkerCharge(128*M, gate.base(128*M, 0))
        self.assertEqual(gate._estimate(new), 5 * G)  # 1.25 times the measured base floor

    def test_blind_generation_keeps_96g_after_global_pilot_retires(self):
        from unittest.mock import Mock
        G, size = 1 << 30, 128 << 20
        sample = engine.job_headroom.Sample(300*G, 'scope', 400*G, 300*G, 'scope', 320*G)
        gate = engine.MemoryGate(Mock(), 8, [1]*20 + [size]*4, sample)
        self.addCleanup(gate._cancel_wake)
        for _ in range(3):
            gate.observe(size, 0, 2*G)
        f = gate.submit(size, 0, lambda: None, (), query_scope='B')
        charge = gate.running[f]
        self.assertEqual(charge.pilot_reserve, 0)
        self.assertEqual(gate._estimate(charge), 96*G)
        token = engine._legacy_worker.set(charge)
        try:
            for _ in range(3):
                gate.observe(size, 0, 2*G)
        finally:
            engine._legacy_worker.reset(token)
        self.assertEqual(gate._estimate(engine.WorkerCharge(size, 4*G, query_scope='B')), 5*G)
        self.assertEqual(gate._estimate(charge), 96*G)

    def test_resolver_completions_cannot_retire_a_blind_nucmer_pilot(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Event
        M, G = 1 << 20, 1 << 30
        size = 64*M
        sample = engine.job_headroom.Sample(288*G, 'scope', 400*G, 288*G, 'scope', 320*G)
        with ThreadPoolExecutor(4) as pool:
            gate = engine.MemoryGate(pool, 4, [M]*20 + [size]*4, sample)
            execution = engine.MummerExecution({}, [], [], {}, pool, 4, Event(), gate=gate)
            unseen = engine.WorkerCharge(size, gate.base(size, 0), query_scope='unseen')
            initial = gate._estimate(unseen)
            self.assertEqual(initial, 320*G//3)
            for i in range(3):
                execution.validation(size, 0, f'resolver-{i}', gate.observe, (size, 0, G))
            self.assertTrue(gate.resolver_scale)  # real reports, not discarded completions
            self.assertFalse(gate.calibrated)
            self.assertEqual((gate.class_scale, gate.tail_completions, gate.query_pilots), ({}, {}, {}))
            self.assertEqual(gate._estimate(unseen), initial)
            for i in range(3):  # the same three actual nucmer observations do count
                gate.submit(size, 0, gate.observe, (size, 0, G), query_scope='screen').result(timeout=3)
            self.assertTrue(gate.calibrated)
            self.assertEqual(gate.tail_completions[size.bit_length()], 3)

    def _tail_gate(self, measured, peak_gib):
        from unittest.mock import Mock
        G, size = 1 << 30, 64 << 20  # small-target (Mishima-like) population
        room = engine.job_headroom.Sample(320*G, 'donau', 400*G, 320*G, 'donau', 320*G)
        gate = engine.MemoryGate(Mock(), 64, [1]*100+[size]*10, room)
        gate.burst_cap = 64  # already opened by ordinary partitions
        for _ in range(measured):
            gate.observe(size, 0, peak_gib*G)
        with patch.object(gate, '_refresh_live'):
            for _ in range(60):
                gate.submit(size, 0, lambda: None, ())
        return gate, size

    def test_uncalibrated_tails_keep_two_pilots_and_their_reserve(self):
        gate, size = self._tail_gate(2, 2)
        gate.live_checked_at += 10000
        gate.dispatch()
        self.assertEqual(len(gate.running), 2)
        self.assertTrue(all(c.pilot_reserve == gate.job_limit//3 for c in gate.running.values()))
        # Even if calibration arrives behind an already-wide pool, just one
        # new tail can enter, not all the waiting siblings at this timestamp.
        gate.observe(size, 0, 2 << 30)
        with patch.object(engine.time, 'monotonic', return_value=gate.live_checked_at):
            for _ in range(10):
                gate.dispatch()
        self.assertEqual(len(gate.running), 3)
        self.assertEqual(sum(bool(c.pilot_reserve) for c in gate.running.values()), 2)

    def _step_tail_wave(self, gate):
        gate.live_checked_at = max(gate.live_checked_at, gate.tail_admitted_at) + gate.WARMUP_SECONDS
        with patch.object(engine.time, 'monotonic', return_value=gate.live_checked_at):
            gate.dispatch(); gate.dispatch()

    def test_calibrated_light_tail_expands_one_per_live_warmup(self):
        gate, _ = self._tail_gate(3, 2)
        self.assertEqual(len(gate.running), 2)
        for count in range(3, 11):
            self._step_tail_wave(gate)
            self.assertEqual(len(gate.running), count)
            self.assertLessEqual(sum(gate._estimate(c) for c in gate.running.values()), gate.budget)

    def test_calibrated_65_gib_tail_cannot_overfill_320_gib_job(self):
        gate, _ = self._tail_gate(3, 65)
        for _ in range(15):
            self._step_tail_wave(gate)
            self.assertLessEqual(sum(gate._estimate(c) for c in gate.running.values()), gate.budget)
        self.assertEqual(len(gate.running), 4)
        self.assertTrue(gate.pending)

    def test_giant_pool_prices_delayed_cross_query_growth_before_first_dispatch(self):
        from unittest.mock import Mock
        G, giant, peer = 1 << 30, 239_556_303, 9_957_016
        def sample(used):
            return engine.job_headroom.Sample(320*G-used, 'donau', 430*G-used, 320*G-used, 'donau', 320*G)
        # Both admission orders matter: an ordinary wave must not acquire
        # cheap slots before the first giant makes this a mixed pool.
        for first in (giant, peer):
            clock = [1000.0]; groups = {}; submitted = set(); baseline = 12*G
            with patch.object(engine.time, 'monotonic', side_effect=lambda: clock[0]):
                gate = engine.MemoryGate(Mock(), 64, [giant]*13 + [peer]*200, sample(baseline))
                for size in (giant, peer):
                    for _ in range(13):  # chr1: cheap, genuinely measured, same bands
                        gate.observe(size, 310_968_907, gate.base(size, 310_968_907))
                gate.burst_cap = 64
                with patch.object(gate, '_refresh_live'):
                    for size in [first, (peer if first == giant else giant)] + [peer]*26 + [giant]*13:
                        gate.submit(size, 283_789_315, lambda: None, ())
                # Keep every admitted worker alive throughout the slow surge;
                # no timely completion, instantaneous RSS or brake can save us.
                for tick in range(101):
                    rss = {}; eventual = 0
                    for f, c in gate.running.items():
                        submitted.add(c.size); peak = c.base * (1065 if c.size == giant else 1824)//100
                        eventual += peak
                        groups.setdefault(f, len(groups)+1); gate._register(f, groups[f])
                        rss[f] = peak * min(80, max(0, tick-20)) // 80
                    self.assertLessEqual(baseline+eventual, 320*G-gate.reserve)
                    self.assertLessEqual(sum(c.size == giant for c in gate.running.values()), 2)
                    clock[0] += 30; gate.live_checked_at = clock[0]
                    gate._set_sample(sample(baseline+sum(rss.values())))
                    gate._apply_native([(f,groups[f],(n,n)) for f,n in rss.items()], clock[0]); gate.dispatch()
                self.assertEqual(submitted, {giant, peer}); self.assertTrue(gate.pending)
                self.assertGreater(gate.class_scale[giant.bit_length()], 10*1024)

    def test_live_high_water_reprices_only_matching_class_and_group(self):
        from unittest.mock import Mock
        G, size = 1 << 30, 64 << 20
        sample = engine.job_headroom.Sample(290*G, 'donau', 350*G, 290*G, 'donau', 320*G)
        gate = engine.MemoryGate(Mock(), 64, [size] * 10, sample)
        f = gate.submit(size, 0, lambda: None, ())
        gate._register(f, 123)
        with patch.object(engine, 'mummer_memory_sample', return_value=sample), \
                patch.object(engine.mummer_rss, 'group_memory', return_value=(20*G, 30*G)) as read:
            gate._refresh_live(force=True)
            read.assert_called_once_with(123)
        self.assertFalse(gate.calibrated)  # still running; not a completed representative
        self.assertEqual(gate.observed_scale, 15*1024)
        self.assertEqual(gate.live_pool_rss, 20*G)
        self.assertEqual(gate._estimate(gate.running[f]), 30*G)
        small = engine.WorkerCharge(1, gate.base(1, 0))
        self.assertEqual(gate._estimate(small), small.base)
        gate._register(f, 124)
        gate._apply_native([(f, 123, (90*G, 90*G))], time.monotonic())
        self.assertEqual(gate.observed_scale, 15*1024)  # stale group is not this command

    @unittest.skipUnless(sys.platform.startswith('linux'), 'requires native Linux /proc')
    def test_live_child_before_completion_and_cancelled_group(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Event
        G = 1 << 30
        sample = engine.job_headroom.Sample(320*G, 'test', None, 320*G, 'test', 320*G)
        with tempfile.TemporaryDirectory() as tmp, ThreadPoolExecutor(1) as pool, \
                patch.object(engine, 'mummer_memory_sample', return_value=sample):
            root = Path(tmp); stop = Event(); gate = engine.MemoryGate(pool, 1, [1], sample)
            cmd = [sys.executable, '-c', "import os,time; x=bytearray(64<<20); open('pid','w').write(str(os.getpid())); time.sleep(20)"]
            f = gate.submit(1, 0, engine.run_logged, (cmd, root, root/'cmd', root/'out', root/'err', None, stop))
            try:
                for _ in range(100):
                    gate._refresh_live(force=True)
                    if gate.live_pool_rss >= 60 << 20 and (root/'pid').exists() and (root/'pid').read_text().strip():
                        break
                    time.sleep(0.02)
                self.assertFalse(f.done())
                self.assertGreaterEqual(gate.live_pool_rss, 60 << 20)
                c = gate.running[f]; self.assertGreaterEqual(c.peak, c.rss)
                pid = int((root/'pid').read_text()); group = c.group
                self.assertEqual(os.getpgid(pid), group)
            finally:
                stop.set()
            with self.assertRaisesRegex(SystemExit, 'cancelled'):
                f.result(timeout=5)
            for p in (pid, group):
                self.assertFalse(Path(f'/proc/{p}').exists())

    def _simulate(self, profile):
        """Drive the production gate in five-second ticks, including real exits
        and per-group samples; scheduler accounting lags native RSS by one tick.
        Tasks know their eventual peaks; admission never sees that oracle.
        """
        from unittest.mock import Mock
        G, M = 1 << 30, 1 << 20
        clock = [1000.0]; baseline = 44; limit = 320
        # Deliberately queue maize outliers adjacent, and include mhaESC repeats
        # indistinguishable by target length from ordinary partitions.
        def task(i):
            if profile == 'maize' and 600 <= i < 606:
                return 192*M, (100, 70, 30)[i % 3], 2100
            if profile == 'mhaESC' and i % 7 == 3:
                return 32*M, 30, 360
            return 32*M, (1.5, 1.8, 2.0, 2.2)[i % 4], 100 + 10*(i % 5)
        specs = [task(i) for i in range(2800 if profile == 'maize' else 1100)]
        def sample(used):
            host = 350 if profile == 'shared' and clock[0] >= 1400 else 500
            return engine.job_headroom.Sample(int((limit-used)*G), 'donau', host*G, int((limit-used)*G), 'donau', limit*G)
        tail_finished = 0
        trace = []; seen_live = False; groups = {}; futures = {}; submitted = 0; lag = baseline
        with patch.object(engine.time, 'monotonic', side_effect=lambda: clock[0]), \
                patch.object(engine, 'mummer_memory_sample') as probe, \
                patch.object(engine.mummer_rss, 'group_memory', side_effect=lambda g: groups[g]), \
                contextlib.redirect_stdout(io.StringIO()):
            gate = engine.MemoryGate(Mock(), 64, [s for s, _, _ in specs], sample(baseline))
            for tick in range(1, 20001 if profile == 'maize' else 7001):
                while submitted < len(specs) and len(gate.pending) < 80:
                    # A short following chromosome becomes available after the heavy tail drains.
                    if profile == 'maize' and submitted >= len(specs) - 200 and tail_finished < 6:
                        break
                    size, _, _ = specs[submitted]
                    f = gate.submit(size, 256*M, lambda: None, ())
                    futures[f] = submitted; submitted += 1
                clock[0] += 5
                done = []; groups.clear()
                for f, c in gate.running.items():
                    i = futures[f]; size, peak, duration = specs[i]; age = clock[0] - gate.started_at[f]
                    if peak > 3:
                        delay = 900 if profile == 'maize' else 90
                        rss = 1 + (peak-1)*min(1, max(0, age-delay)/((duration-delay)*0.8))
                    else:
                        rss = peak*min(1, age/25)
                    gate._register(f, i+1); groups[i+1] = (int(rss*G), int(rss*G))
                    if age >= duration:
                        done.append(f)
                actual = baseline + sum(r for r, _ in groups.values()) / G
                probe.return_value = sample(lag); lag = actual
                gate._wake()
                seen_live |= any(c.peak >= 15*G and clock[0]-gate.started_at[f] < specs[futures[f]][2] for f,c in gate.running.items())
                tail = sum(c.size >= gate.tail for c in gate.running.values())
                trace.append((tick*5, actual, len(groups), tail, gate.pressure))
                for f in done:
                    size, peak, _ = specs[futures[f]]
                    tail_finished += size >= gate.tail
                    gate.observe(size, 256*M, int(peak*G)); del gate.running[f], gate.started_at[f]
                gate.dispatch()
                if submitted == len(specs) and not gate.running and not gate.pending:
                    break
            self.assertEqual(submitted, len(specs)); self.assertFalse(gate.running or gate.pending)
        max_used = max(r[1] for r in trace); high = max(r[2] for r in trace)
        self.assertLess(max_used, 320)
        print(f'{profile}: peak_job_gib={max_used:.2f} max_native={high} duration_s={trace[-1][0]}')
        return trace, seen_live, gate.observed_scale

    def test_simulate_wheat(self):
        trace, _, scale = self._simulate('wheat')
        shared, _, shared_scale = self._simulate('shared')
        self.assertEqual(shared_scale, scale)
        self.assertEqual(shared, trace)  # the other user did not change any admission
        self.assertGreaterEqual(sum(r[2] >= 48 for r in trace)*5, 120)

    def test_simulate_maize(self):
        trace, seen_live, _ = self._simulate('maize')
        self.assertTrue(seen_live)
        self.assertLessEqual(max(r[3] for r in trace), 2)
        self.assertLess(max(r[1] for r in trace), 320 * 0.65)  # no pressure brake needed
        first, last = min(r[0] for r in trace if r[3]), max(r[0] for r in trace if r[3])
        # 244 GiB usable / (24 * 2 GiB base) = five ordinary workers,
        # even before/after the giant wave; no banked ordinary permits.
        for wave in ([r for r in trace if r[0] < first], [r for r in trace if r[0] > last and not r[4]]):
            self.assertEqual(max(r[2] for r in wave), 5)

    def test_simulate_mhaesc(self):
        trace, seen_live, _ = self._simulate('mhaESC')
        self.assertTrue(seen_live)
        steady = trace[120:-90]  # exclude startup and final drain
        self.assertGreater(len(steady), 20)
        self.assertGreaterEqual(min(r[2] for r in steady), 4)
        print(f'mhaESC steady workers: {min(r[2] for r in steady)}–{max(r[2] for r in steady)}')

    def test_empty_pool_oversized_band_projection_can_probe_but_never_cross_floors(self):
        from unittest.mock import Mock
        G, size = 1 << 30, 64 << 20
        sample = lambda room, host: engine.job_headroom.Sample(room*G, 'donau', host*G, room*G, 'donau', 320*G)
        gate = engine.MemoryGate(Mock(), 64, [size]*64, sample(320, 400))
        gate.observe(size, 0, 200*G)
        target = 2*size-1  # same length band, almost twice the base price
        self.assertGreater(gate._estimate(engine.WorkerCharge(target, gate.base(target, 0))), gate.budget)
        gate._set_sample(sample(31, 400))
        f = gate.submit(target, 0, lambda: None, ())
        self.assertFalse(gate.running)
        gate._set_sample(sample(320, 15)); gate.dispatch()
        self.assertFalse(gate.running)
        gate._set_sample(sample(320, 400)); gate.dispatch()
        self.assertIn(f, gate.running)
        other = gate.submit(target, 0, lambda: None, ())
        self.assertNotIn(other, gate.running)

    def test_native_exit_drops_only_its_rss_without_a_new_probe(self):
        from unittest.mock import Mock
        G = 1 << 30
        gate = engine.MemoryGate(Mock(), 4, [1, 1], 320*G)
        a, b = [gate.submit(1, 0, lambda: None, ()) for _ in range(2)]
        gate._register(a, 123); gate._register(b, 124)
        gate._apply_native([(a, 123, (30*G, 31*G)), (b, 124, (G, G))], time.monotonic())
        gate._register(a, None)
        self.assertEqual(gate.live_pool_rss, G)
        with patch.object(gate, '_refresh_live'):
            gate.run(b, lambda: None, ())
        self.assertEqual(gate.live_pool_rss, 0)

    def test_host_only_is_not_a_grant_and_low_host_brakes_an_empty_pool(self):
        from unittest.mock import Mock
        G = 1 << 30
        with patch.object(engine.job_headroom, 'scheduler_headroom', return_value=(None, 'unavailable')), \
                patch.object(engine.job_headroom, 'host_available', return_value=90*G):
            sample = engine.job_headroom.sample([], 'unknown')
            self.assertEqual(sample.effective(), (None, 'unknown'))
        gate = engine.MemoryGate(Mock(), 64, [1], engine.job_headroom.Sample(320*G, 'donau', G, 320*G, 'donau'))
        future = gate.submit(1, 0, lambda: None, ())
        self.assertNotIn(future, gate.running)
        with patch.object(engine, 'mummer_memory_sample', return_value=engine.job_headroom.Sample(310*G, 'donau', 30*G, 310*G, 'donau')):
            gate._wake()
        self.assertIn(future, gate.running)

    @unittest.skipUnless(sys.platform.startswith('linux'), 'Linux wait4 accounting')
    def test_native_peak_excludes_large_python_parent(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d); resident=bytearray(96 << 20)
            peak=engine.run_logged(['/bin/true'],root,*(root/n for n in ('cmd','out','err')))
            self.assertLess(peak,len(resident)//2)
            peak=engine.run_logged([sys.executable,'-c','x=bytearray(64<<20)'],root,*(root/n for n in ('cmd','out','err')))
            self.assertGreater(peak,64<<20)

    def test_worker_admission_uses_remaining_job_memory_on_v1(self):
        # Host free RAM does not give a worker permission to use the whole node.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp); proc = root / "proc"; mount = root / "memory"
            (proc / "self").mkdir(parents=True); group = mount / "job"; group.mkdir(parents=True)
            (proc / "self/cgroup").write_text("10:memory:/job\n")
            (proc / "self/mountinfo").write_text(f"43 31 0:40 / {mount} rw - cgroup cgroup rw,memory\n")
            (group / "memory.limit_in_bytes").write_text(str(160 << 30))
            (group / "memory.usage_in_bytes").write_text(str(159 << 30))
            read = engine.cgroup_envelopes
            with patch.dict(os.environ, {"GPM_JOB_MEMORY_PROBE": ""}), patch.object(engine, "cgroup_envelopes", side_effect=lambda: read(proc=proc)):
                self.assertLessEqual(engine.mummer_available_memory()[0], 1 << 30)
                self.assertEqual(engine.mummer_partition_workers(32, [1_000_000]*32, 40_000_000), 1)
                (group / "memory.usage_in_bytes").unlink()
                self.assertIsNone(engine.mummer_available_memory()[0])

    def test_native_donau_headroom_without_launcher_uses_own_job_usage(self):
        import getpass
        import socket
        provider = engine.job_headroom
        node = socket.gethostname()
        usage = {'execNode': node, 'memReal': 4096}
        group = {'resAlloc': {'cpu': 32, 'mem': 196608}, 'resLimit': {'mem': 163840},
                 'nodeResUsages': [usage]}
        job = {'jobId': '123', 'state': 'RUNNING', 'taskExecNodesCount': 1,
               'taskExecNodes': node, 'user': getpass.getuser(), 'resGroups': [group]}
        with patch.dict(os.environ, {'GPM_JOB_MEMORY_PROBE': ''}), \
                patch.object(provider.resources, '_donau_job_id', return_value='123') as job_id, \
                patch.object(provider.subprocess, 'check_output', side_effect=lambda *a, **k:
                             json.dumps({'data': {'successData': [job]}})) as read:
            self.assertEqual(provider.scheduler_headroom(), (156 << 30, 'donau'))
            usage['memReal'] = 0  # No accounting sample yet, not an empty job.
            self.assertIsNone(provider.scheduler_headroom()[0])
            usage.update(memReal=8192, execNode='wrong-node')
            self.assertIsNone(provider.scheduler_headroom()[0])
            usage['execNode'] = node
            job['jobId'] = '456'
            self.assertIsNone(provider.scheduler_headroom()[0])
            job_id.return_value = None
            read.reset_mock()
            self.assertIsNone(provider.scheduler_headroom()[0])
            read.assert_not_called()

    def test_launcher_reads_live_bytes_and_clamps_to_cgroup(self):
        with tempfile.TemporaryDirectory() as tmp:
            probe = Path(tmp) / "job headroom"; value = Path(tmp) / "bytes"
            probe.write_text('#!/bin/sh\ncat "$(dirname "$0")/bytes"\n'); probe.chmod(0o700)
            with patch.dict(os.environ, {"GPM_JOB_MEMORY_PROBE": str(probe)}), patch.object(engine, "cgroup_envelopes") as cg:
                cg.return_value = ([], "cgroup_memory_envelope_unavailable_or_ambiguous")
                value.write_text("1234\n")
                self.assertEqual(engine.mummer_available_memory(), (1234, "launcher"))
                cg.return_value = ([{"source": "cgroup_v2", "available_bytes": 100}], None)
                self.assertEqual(engine.mummer_available_memory(), (100, "cgroup_v2"))
                value.write_text("0")
                self.assertEqual(engine.mummer_available_memory(), (0, "launcher"))
                value.write_text("192GiB")
                self.assertEqual(engine.mummer_available_memory(), (100, "cgroup_v2"))
                cg.return_value = ([], "no_visible_finite_cgroup_memory_limit")
                value.unlink()  # Nonzero exit, no fallback to host RAM.
                with contextlib.redirect_stdout(io.StringIO()) as log:
                    self.assertEqual(engine.mummer_partition_workers(32, [123]*3, 10), 1)
                self.assertIn("available_gib=unknown", log.getvalue())
                self.assertIn("reason=job_memory_unknown", log.getvalue())


class MummerParallelTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.server = self.root / "gpm_server"
        self.server.mkdir()
        self.events = self.root / "events.jsonl"
        self.failure = self.root / "fail"
        self.query = "C" * 20_000
        self.records = [(f"donor-{index}", "A" * 1_000_000) for index in range(1, 4)]
        self.members = {
            name: {"member_id": name, "dataset_name": "support", "contig_name": name}
            for name, _seq in self.records
        }
        self.lengths = {name: len(seq) for name, seq in self.records}
        self.target = self.server / "target.fa"
        self.update_target()
        nucmer = self.executable("nucmer", f'''import json, sys, time
from pathlib import Path
args = sys.argv[1:]
prefix = args[args.index('-p') + 1]
reference, query = args[-2:]
name = Path(reference).read_text().splitlines()[0][1:]
index = int(name.split('-')[1])
def event(action):
    with open({str(self.events)!r}, 'a') as handle:
        handle.write(json.dumps([name, action, time.monotonic()]) + '\\n')
event('start')
if index == 2 and Path({str(self.failure)!r}).exists():
    print('injected partition failure', file=sys.stderr)
    raise SystemExit(9)
time.sleep(0.4 if index == 1 else 0.05)
Path(prefix + '.delta').write_text(reference + '\\n' + query + '\\n')
event('end')
''')
        filter_tool = self.executable("delta-filter", "import sys\nprint(open(sys.argv[-1]).read(), end='')\n")
        coords_tool = self.executable("show-coords", '''import sys
from pathlib import Path
reference, query = Path(sys.argv[-1]).read_text().splitlines()
def read(path):
    lines = Path(path).read_text().splitlines()
    return lines[0][1:], len(''.join(lines[1:]))
name, length = read(reference)
qname, qlength = read(query)
print(reference + ' ' + query)
print('NUCMER')
print(f'1 10000 | 1 10000 | 10000 10000 | 99.00 | {length} {qlength} | {name} {qname}')
''')
        self.tools = {name: self.identity(path) for name, path in [
            ("nucmer", nucmer), ("delta-filter", filter_tool), ("show-coords", coords_tool)
        ]}
        self.memory = patch.object(engine, "mummer_memory_sample", return_value=engine.job_headroom.Sample(16 << 30, "fixture", None, None, ""))
        self.memory_probe = self.memory.start()
        self.addCleanup(self.memory.stop)
        self.cpu = patch.object(engine.os, "sched_getaffinity", return_value=set(range(8)), create=True)
        self.cpu.start()
        self.addCleanup(self.cpu.stop)

    def executable(self, name, source):
        path = self.root / name
        path.write_text("#!/usr/bin/env python3\n" + source)
        path.chmod(0o755)
        return path

    @staticmethod
    def identity(path):
        return {"resolved": str(path), "sha256": hashlib.sha256(path.read_bytes()).hexdigest(), "version": "fixture"}

    def update_target(self):
        self.target.write_bytes(engine.fasta_bytes(self.records))
        self.donor_set = {"donor_set_id": "target", "fasta_relpath": "target.fa",
                          "fasta_sha256": hashlib.sha256(self.target.read_bytes()).hexdigest()}

    def run_alignment(self, stage="step1", source="source", threads=2, mummer_scope="full", **kwargs):
        return engine.cached_mummer_chromosome(
            self.server, stage, "Chr01", source, self.query, [], self.donor_set,
            self.members, self.lengths, self.tools, threads, True,
            target_kind="correction",
            mummer_scope=mummer_scope, **kwargs,
        )

    def calls(self):
        return [json.loads(line) for line in self.events.read_text().splitlines()]

    def parsed(self, directory):
        return engine.parse_mummer_coords(directory / "result.coords", "step1", "Chr01",
                                         len(self.query), self.members, self.lengths)

    def test_parallel_order_matches_serial_and_respects_budget(self):
        # Synchronize the first two workers: shared HPC filesystems can take
        # longer to launch a process than the fixture's short simulated work.
        first_started = self.root / "first-started"
        second_finished = self.root / "second-finished"
        path = Path(self.tools["nucmer"]["resolved"])
        source = path.read_text().replace(
            "time.sleep(0.4 if index == 1 else 0.05)",
            f"""if index in (1, 2):
    if index == 1:
        Path({str(first_started)!r}).touch()
    marker = Path({str(second_finished)!r} if index == 1 else {str(first_started)!r})
    deadline = time.monotonic() + 20
    while not marker.exists():
        if time.monotonic() >= deadline:
            raise RuntimeError('parallel fixture synchronization timed out')
        time.sleep(0.02)""",
        ).replace(
            "event('end')",
            f"event('end')\nif index == 2:\n    Path({str(second_finished)!r}).touch()",
        )
        path.write_text(source)
        self.tools["nucmer"] = self.identity(path)
        parallel, _hit, _key = self.run_alignment()
        rows = self.parsed(parallel)
        self.assertEqual([row["ref_record"] for row in rows], list(self.members))
        calls = sorted(self.calls(), key=lambda row: row[2])
        active = peak = 0
        for _name, event, _at in calls:
            active += 1 if event == "start" else -1
            peak = max(peak, active)
        self.assertEqual(active, 0)
        self.assertEqual(peak, 2)
        self.assertEqual(next(name for name, event, _at in calls if event == "end"), "donor-2")
        shutil.rmtree(self.server / "grt/cache/step12/raw_mummer")
        serial, _hit, _key = self.run_alignment(source="serial", threads=1)
        self.assertEqual(self.parsed(serial), rows)

    def test_cross_stage_cache_invalidation_and_provenance(self):
        first, _, _ = self.run_alignment()
        starts = lambda: len([row for row in self.calls() if row[1] == "start"])
        self.assertEqual(starts(), 3)
        reused, wrapper_hit, _ = self.run_alignment(stage="step2", source="new-whole-q")
        self.assertFalse(wrapper_hit)
        self.assertNotEqual(first, reused)
        self.assertEqual(starts(), 3)
        checkpoint = json.loads((reused / "cache.json").read_text())
        self.assertEqual(checkpoint["fingerprint_payload"]["stage"], "step2")
        self.assertEqual(checkpoint["fingerprint_payload"]["q_source_sha256"], "new-whole-q")

        raw = next((self.server / "grt/cache/step12/raw_mummer/v1").iterdir())
        (raw / "result.coords").write_text("corrupt\n")
        with self.assertRaisesRegex(SystemExit, "invalid immutable raw MUMmer entry"):
            self.run_alignment(source="verify-corruption")
        self.assertEqual((raw / "result.coords").read_text(), "corrupt\n")
        self.assertEqual(starts(), 3)
        raw.rename(self.server / "quarantined-key")  # explicit offline maintenance
        self.run_alignment(source="after-quarantine")
        self.assertEqual(starts(), 4)
        self.records[0] = ("donor-1", "G" + self.records[0][1][1:])
        self.update_target()
        self.run_alignment(source="target-changed")
        self.assertEqual(starts(), 5)
        self.query = "T" + self.query[1:]
        self.run_alignment(source="query-changed")
        self.assertEqual(starts(), 8)
        path = Path(self.tools["nucmer"]["resolved"])
        path.write_text(path.read_text() + "\n# new tool identity\n")
        self.tools["nucmer"] = self.identity(path)
        self.run_alignment(source="tool-changed")
        self.assertEqual(starts(), 11)
        with patch.object(engine, "MUMMER_MIN_ALIGNMENT", 11_000):
            changed, _, _ = self.run_alignment(source="threshold-changed")
        self.assertEqual(starts(), 14)
        self.assertIn(" -l 11000 ", (changed / "delta_filter.command.txt").read_text())

    def test_step2_direct_window_preserves_no_hit_block_headers(self):
        self.query = "C" * 600_000 + "N" * 100 + "C" * 600_000
        coords_tool = self.executable("screen-show-coords", '''import sys
from pathlib import Path
reference, query = Path(sys.argv[-1]).read_text().splitlines()
def read(path):
    lines = Path(path).read_text().splitlines()
    return lines[0][1:], len(''.join(lines[1:]))
name, length = read(reference)
qname, qlength = read(query)
print(reference + ' ' + query)
print('NUCMER')
if qname.startswith('screen_'):
    if name != 'donor-2':
        raise SystemExit(0)
    start = int(qname.split('_')[-2])
    local = 600001 - start + 1
    print(f'1 10000 | {local - 5000} {local + 4999} | 10000 10000 | 99.00 | {length} {qlength} | {name} {qname}')
else:
    print(f'1 10000 | 1 10000 | 10000 10000 | 99.00 | {length} {qlength} | {name} {qname}')
''')
        self.tools["show-coords"] = self.identity(coords_tool)

        rows = []
        result, hit, _ = self.run_alignment(stage='step2', mummer_scope='gap-screen', parsed_rows=rows)
        self.assertFalse(hit)
        self.assertEqual([(r['ref_record'], r['line_number'], r['query_length']) for r in rows],
                         [('donor-2', 5, len(self.query))])
        self.assertEqual(rows[0]['query_min'], 595001)
        entries = json.loads((result/'screen_windows.json').read_text())['partitions']
        self.assertEqual([(e['line_start'], e['line_end'], e['alignment_count']) for e in entries],
                         [(1,2,0), (3,5,1), (6,7,0)])
        self.assertFalse((result/'full_query.fa').exists())
        before = self.calls()
        self.assertEqual(len([r for r in before if r[1]=='start']), 3)
        warm = []
        self.assertTrue(self.run_alignment(stage='step2', mummer_scope='gap-screen', parsed_rows=warm)[1])
        self.assertEqual(warm, rows)
        self.assertEqual(before, self.calls())

    def test_step1_direct_window_keeps_both_anchors(self):
        self.query = "C" * 1_200_000 + "N" * 100 + "C" * 1_200_000
        coords_tool = self.executable("step1-screen-show-coords", '''import sys
from pathlib import Path
reference, query = Path(sys.argv[-1]).read_text().splitlines()
def read(path):
    lines = Path(path).read_text().splitlines()
    return lines[0][1:], len(''.join(lines[1:]))
name, length = read(reference)
qname, qlength = read(query)
print(reference + ' ' + query)
print('NUCMER')
if qname.startswith('screen_'):
    if name != 'donor-2':
        raise SystemExit(0)
    start = int(qname.split('_')[-2])
    local = 1200001 - start + 1
    print(f'1 10000 | {local - 20000} {local - 10001} | 10000 10000 | 99.00 | {length} {qlength} | {name} {qname}')
    print(f'20001 30000 | {local + 10001} {local + 20000} | 10000 10000 | 99.00 | {length} {qlength} | {name} {qname}')
else:
    print(f'1 10000 | 1 10000 | 10000 10000 | 99.00 | {length} {qlength} | {name} {qname}')
''')
        self.tools["show-coords"] = self.identity(coords_tool)

        rows = []
        directory, hit, _ = self.run_alignment(mummer_scope='gap-screen', parsed_rows=rows)
        self.assertEqual([r['ref_record'] for r in rows], ['donor-2']*2)
        self.assertTrue(all(r['raw_query_kind'] == 'gap_windows' for r in rows))
        self.assertFalse(hit or (directory/'full_query.fa').exists())
        self.assertEqual(sum(r[1]=='start' for r in self.calls()), 3)
        before = self.calls()
        self.assertTrue(self.run_alignment(mummer_scope='gap-screen')[1])
        self.assertEqual(self.calls(), before)

    def test_direct_execution_independent_of_partial_and_complete_full_cache(self):
        self.query = 'C'*1_200_000 + 'N'*100 + 'C'*1_200_000
        def direct(label):
            rows = []
            directory, _, _ = self.run_alignment(source=label, mummer_scope='gap-screen', parsed_rows=rows)
            self.assertFalse((directory/'full_query.fa').exists())
            self.assertEqual([r['raw_query_kind'] for r in rows], ['gap_windows']*3)
            return rows
        cold = direct('cold')
        self.run_alignment()
        starts = self.calls()
        self.assertEqual(cold, direct('all-full-warm'))
        raw = self.server/'grt/cache/step12/raw_mummer/v1'
        shutil.rmtree(next(raw.iterdir()))
        self.assertEqual(cold, direct('partial-full'))
        self.assertEqual(starts, self.calls())

    def test_screen_preserves_one_sided_anchors_that_stop_window_expansion(self):
        gap_pos = 1_000_050
        gap = {"start0": 1_000_000, "end0": 1_000_100}
        def row(record, start, end):
            return {"ref_record": record, "query_min": start, "query_max": end,
                    "identity": 0.99, "query_aligned": end - start + 1}
        partitions = [
            [row("near-left-only", gap_pos - 60_000, gap_pos - 50_000)],
            [row("near-right-only", gap_pos + 50_000, gap_pos + 60_000)],
            [row("far-pair", gap_pos - 220_000, gap_pos - 200_000),
             row("far-pair", gap_pos + 200_000, gap_pos + 220_000)],
        ]
        original = [r for partition in partitions for r in partition]
        # Near anchors on different records stop the search at 100 kb; there
        # must not be an artificial 200 kb pair after screening them away.
        self.assertEqual(_step2_anchor_pairs(gap_pos, original), [])
        selected = [
            partition for partition in partitions
            if engine.step2_screen_partition_relevant([gap], partition)
        ]
        self.assertEqual(len(selected), 3)
        screened = [r for partition in selected for r in partition]
        self.assertEqual(_step2_anchor_pairs(gap_pos, screened), [])
        outside = [row("irrelevant", gap_pos + 600_000, gap_pos + 620_000)]
        self.assertFalse(engine.step2_screen_partition_relevant([gap], outside))

    def test_complete_raw_cache_requires_every_partition(self):
        self.run_alignment(stage="step1", source="cache-source", threads=2)
        partitions = engine.partition_mummer_targets(dict(self.records))
        self.assertTrue(
            engine.complete_raw_mummer_cache(
                self.server, "Chr01", self.query, partitions, self.tools
            )
        )
        raw_dirs = sorted((self.server / "grt/cache/step12/raw_mummer/v1").iterdir())
        shutil.rmtree(raw_dirs[0])
        self.assertFalse(
            engine.complete_raw_mummer_cache(
                self.server, "Chr01", self.query, partitions, self.tools
            )
        )

    def collect_unchanged_q1(self):
        q_dir = self.server / "grt/q"
        q_dir.mkdir(parents=True, exist_ok=True)
        (q_dir / "q0.fa").write_bytes(engine.fasta_bytes([("Chr01", self.query)]))
        temporary = self.server / "stage-artifacts"
        temporary.mkdir()
        members = [
            {**member, "fasta_record_name": name}
            for name, member in self.members.items()
        ]
        return engine.collect_mummer(
            self.server, temporary, "grt/evidence/step2", "step2", "source-q1",
            ["Chr01"], {"Chr01": self.query}, [], self.donor_set, members,
            self.tools, 2, target_kind="correction", mummer_scope="gap-screen",
        )

    def test_changed_prepared_target_cannot_publish_full_or_screen_raw_cache(self):
        from threading import Event
        part = self.records[:1]
        native = engine.run_logged
        for screen in (False, True):
            for when in ("before", "during"):
                with self.subTest(screen=screen, when=when), tempfile.TemporaryDirectory(dir=self.root) as td:
                    work = Path(td)
                    (work / "query.fa").write_text(">Q\n" + self.query + "\n")
                    target = engine.prepare_mummer_inputs(work, [part])[1]
                    path = target.path
                    path.chmod(0o644)
                    with path.open("r+b") as f, mmap.mmap(f.fileno(), 0) as mapping:
                        pos = mapping.find(b"AAAA"); self.assertGreater(pos, 0)
                        path.chmod(0o444); mapping[pos] = ord("A")
                        # Bind the verified, already-dirty inode through the normal warm path.
                        target = engine.prepare_mummer_inputs(work, [part])[1]
                        def edit():
                            st = path.stat()
                            mapping[pos] = ord("T")
                            if engine.strict_verify():
                                self.assertEqual(path.stat().st_ctime_ns, st.st_ctime_ns)
                            else:
                                os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns))
                                self.assertNotEqual(path.stat().st_ctime_ns, st.st_ctime_ns)
                        def native_then_edit(command, *args, **kwargs):
                            result = native(command, *args, **kwargs)
                            if command[0] == self.tools["nucmer"]["resolved"]:
                                edit()
                            return result
                        if when == "before":
                            edit()
                        args = (work, work, "step1", "Q", 1, 1, part, "query-sha")
                        tail = (self.members, self.lengths, self.tools, Event(), target)
                        with patch.object(engine, "run_logged", side_effect=native_then_edit) as runner:
                            with self.assertRaisesRegex(SystemExit, "partition"):
                                if screen:
                                    engine.cached_mummer_screen_partition(*args, {"Q": {"start":1, "end":len(self.query)}}, *tail)
                                else:
                                    engine.cached_mummer_partition(*args, len(self.query), "correction", *tail)
                        self.assertEqual(runner.call_count, 0 if when == "before" else 3)
                        self.assertEqual(list(work.rglob("cache.json")), [])

    def test_baseline_reuses_partition_view_without_reopening_donor_fasta(self):
        donors = engine.indexed_targets(self.server, self.donor_set)
        dest = self.server / "baseline"
        dest.mkdir()
        members = [dict(row, fasta_record_name=name) for name, row in self.members.items()]
        with patch.object(engine, "indexed_targets", side_effect=AssertionError("reopened donor FASTA")), \
                patch.object(engine, "read_fasta_allow_empty", side_effect=AssertionError("eager FASTA")), \
                patch.object(engine, "mummer_partition_manifest", wraps=engine.mummer_partition_manifest) as manifest:
            engine.collect_mummer(self.server, dest, "evidence", "step1", "source", ["gapless", "gapped"],
                                  {"gapless": self.query, "gapped": self.query + "N"*100}, [], self.donor_set,
                                  members, self.tools, 1, loaded_target_records=donors, target_kind="correction",
                                  mummer_scope="full", execution_profile="baseline")
        manifest.assert_called_once()

    def test_unchanged_q1_still_uses_exact_step2_window_key(self):
        self.query = 'C'*600_000 + 'N'*100 + 'C'*600_000
        self.run_alignment(stage='step1')
        before = self.calls()
        alignments, _, tasks = self.collect_unchanged_q1()
        self.assertEqual([row['raw_query_kind'] for row in alignments], ['gap_windows']*3)
        self.assertEqual(tasks[0]['effective_scope'], 'gap-screen')
        self.assertEqual(len(self.calls()), len(before)+6)

    def test_fence_resolution_replaces_one_partition_in_both_profiles_and_stages(self):
        from server.tools.lgz_core.repair_structural import (build_structural_pool,
            fence_resolution_partitions, fenced_edge_rows)
        from server.tools.lgz_core.source_intervals import SourceAuthorization, SourceKey

        from server.tests.test_q0_admission import dna
        from server.tests.test_source_intervals import segment, gap
        before, overlap, after = dna(18000, 411), dna(12000, 412), dna(18000, 413)
        self.query = before + overlap + 'N'*100 + overlap + after
        guide = 'A'*10000 + before + overlap + after
        self.records[1] = ('donor-2', guide.ljust(1000000, 'A'))
        self.update_target()
        sources = {('q', 'L'): before + overlap, ('q', 'R'): overlap + after,
                   ('support', 'donor-2'): self.records[1][1]}
        paths = {'Chr01': [segment(SourceKey('q', 'L'), 0, 30000), gap(), segment(SourceKey('q', 'R'), 0, 30000)]}
        for member in self.members.values():
            member.update(source_start='1', source_end='1000000', orientation='+')
        # Part 1 has no bytes, 2 has two clipped collinear anchors, 3 has a
        # reverse row. Headers cannot serve as alignment ordinals.
        show = self.executable('project-coords', """import sys
from pathlib import Path
ref, query = Path(sys.argv[-1]).read_text().splitlines()
def fasta(p):
    lines = Path(p).read_text().splitlines()
    return lines[0][1:], len(''.join(lines[1:]))
r, lr = fasta(ref)
q, lq = fasta(query)
if r == 'donor-1': raise SystemExit(0)
print('NUCMER')
print()
window = q.startswith('screen_')
offset = 10000 if window else 0
pairs = [(20001 if window else 10001, 40000, 10001 if window else 1, 30000),
         (28001, 48000, 30101, 50100)] if r == 'donor-2' else [(10001,20000,25000,15001)]
for a,b,c,d in pairs:
    print(f'{a} {b} | {c-offset} {d-offset} | {b-a+1} {abs(c-d)+1} | 99.00 | {lr} {lq} | {r} {q}')
""")
        self.tools['show-coords'] = self.identity(show)
        member_rows = [dict(row, fasta_record_name=n) for n,row in self.members.items()]
        key = SourceKey('support','donor-2')
        gaps = engine.gap_objects('Chr01', 'q0', self.query)
        root = self.server/'grt/cache/step12'
        def starts():
            return sum(r[1]=='start' for r in self.calls()) if self.events.exists() else 0
        for stage in ('step1','step2'):
            for name, cut, expected, rejection in [('no-fence',None,[],None),
                    ('already-crossed',30000,[],'donor_crosses_forbidden_junction'),
                    ('outside-local',15000,[2],'donor_crosses_forbidden_junction'),
                    ('outside-full',80000,[2],None)]:
                fences = {key:[(cut,cut)]} if cut else {SourceKey('different','donor-2'):[(15000,15000)]}
                def verified_pool(rows):
                    pool = build_structural_pool(gaps, rows, self.members, 'conservative', use_index=True,
                        input_paths=paths, sources=sources, input_records={'Chr01': self.query}, overlap_support=None)
                    self.assertEqual(pool[0]['direct_overlap_bp'], 12000)
                    return pool
                def resolve(chr_, rows):
                    return fence_resolution_partitions(verified_pool(rows), fenced_edge_rows(rows, fences))
                for profile in ('baseline','optimized'):
                    dest = self.server/f'{stage}-{name}-{profile}'
                    dest.mkdir()
                    before = starts()
                    with patch.object(engine,'screen_geometry',return_value={'screen_test':{'start':10001,'end':50100}}):
                        rows, ids, tasks = engine.collect_mummer(self.server,dest,'evidence',stage,'qhash',
                            ['Chr01'],{'Chr01':self.query},[],self.donor_set,member_rows,self.tools,2,
                            target_kind='correction',mummer_scope='gap-screen',execution_profile=profile,
                            resolve_fences=resolve, resolution_context=(name,profile))
                    # Raw numerical keys are shared across stages and profiles.
                    expected_starts = (3 if name=='no-fence' else 1 if name=='outside-local' else 0
                                      ) if stage=='step1' and profile=='baseline' else 0
                    self.assertEqual(starts()-before, expected_starts)
                    self.assertEqual(tasks[0]['escalated_partitions'],expected)
                    wrapper = next((dest/'mummer/by_chr').iterdir())
                    manifest = json.loads((wrapper/'screen_windows.json').read_text())
                    parts = manifest['partitions']
                    self.assertEqual([(p['line_start'],p['line_end']) for p in parts], [(1,0),(1,4),(5,7)])
                    self.assertEqual([p['kind'] for p in parts], ['gap_windows','full' if expected else 'gap_windows','gap_windows'])
                    block = b''
                    logs = {name: b'' for name in engine.MUMMER_LOG_NAMES}
                    for part in parts:
                        folder = 'raw_mummer' if part['kind']=='full' else 'raw_mummer_screen'
                        raw = root/folder/'v1'/part['input_key']/'result.coords'
                        self.assertEqual(part['byte_start0'],len(block))
                        block += raw.read_bytes()
                        self.assertEqual(part['byte_end0'],len(block))
                        for log in logs:
                            logs[log] += f"# part-{part['partition']:04d}\n".encode()+(raw.parent/log).read_bytes()
                    for log, content in logs.items():
                        self.assertEqual((wrapper/log).read_bytes(),content)
                    public = engine.read_tsv(dest/'mummer/alignments.tsv')
                    self.assertEqual([r['raw_line'] for r in public], [r['raw_line'] for r in rows])
                    self.assertEqual([block.splitlines()[int(r['line_number'])-1].decode() for r in public],
                                     [r['raw_line'] for r in rows])
                    self.assertEqual((wrapper/'result.coords').read_bytes(),block)
                    self.assertEqual([r['line_number'] for r in rows],[3,4,7])
                    self.assertEqual((rows[-1]['query_start'],rows[-1]['query_end'],rows[-1]['orientation']), (25000,15001,'-'))
                    self.assertTrue(all(r['query_length']==len(self.query) for r in rows))
                    self.assertEqual((wrapper/'full_query.fa').exists(),bool(expected))
                    if expected:
                        self.assertEqual((wrapper/'full_query.fa').read_bytes(),engine.fasta_bytes([('Chr01',self.query)]))
                        self.assertTrue((root/'raw_mummer_screen/v1'/parts[1]['trigger_key']).is_dir())
                        self.assertEqual(parts[1]['escalation_reason'],'source_fence_clipped_anchor')
                    c, = verified_pool(rows)
                    c['interval_edit_kind'] = 'remove'
                    auth = SourceAuthorization({}, {}, {}, fingerprint='fixture', fences=fences)
                    frame = auth.frame({'Chr01':[dict(segment_kind='gap',length=len(self.query),evidence_ids=[])]},'D0','q1')
                    self.assertEqual(frame.try_accept(c),rejection)
                    for lines, filename in [((3,4),'full_query.fa' if expected else 'query.fa'),((7,''),'query.fa')]:
                        actual, params = engine.mummer_evidence(ids['Chr01'],dict(zip(('left_line','right_line'),lines)))
                        projection = params['mummer_window_projection']
                        self.assertEqual(Path(actual['query_relpath']).name,filename)
                        self.assertEqual(projection['query_sha256'],engine.sha256_file(wrapper/filename))
                        self.assertEqual(projection['map_sha256'],engine.sha256_file(wrapper/'screen_windows.json'))
                    if profile=='baseline':
                        baseline = rows
                    else:
                        self.assertEqual(rows,baseline)

    def test_direct_rejects_malformed_streams_and_tampered_wrapper(self):
        self.query = 'C'*600000+'N'*100+'C'*600000
        wrapper, _, _ = self.run_alignment(stage='step2',mummer_scope='gap-screen')
        path = wrapper/'screen_windows.json'
        manifest = json.loads(path.read_text())
        manifest['partitions'][1]['line_start'] -= 1
        path.write_text(json.dumps(manifest))
        with self.assertRaisesRegex(SystemExit,'invalid MUMmer wrapper'):
            self.run_alignment(stage='step2',mummer_scope='gap-screen')
        cp = wrapper/'cache.json'
        checkpoint = json.loads(cp.read_text())
        checkpoint['output_hashes'][path.name] = engine.sha256_file(path)
        cp.write_text(json.dumps(checkpoint))
        with self.assertRaisesRegex(SystemExit,'projection partition extent'):
            self.run_alignment(stage='step2',mummer_scope='gap-screen')
        show = self.executable('bad-newline', "import sys;sys.stdout.write('NUCMER')")
        self.tools['show-coords'] = self.identity(show)
        with self.assertRaisesRegex(SystemExit,'unterminated non-final'):
            self.run_alignment(stage='step2',mummer_scope='gap-screen')

    def test_required_full_failure_never_publishes_window_only_success(self):
        self.query = 'C'*600000+'N'*100+'C'*600000
        def require_full(chr_, rows):
            self.failure.touch()  # fake nucmer now fails for donor-2
            row = next(r for r in rows if r['partition']==2)
            return {2: [{'provisional_lines':[row['line_number']]}]}
        with self.assertRaisesRegex(SystemExit,'injected partition failure'):
            self.run_alignment(stage='step2',mummer_scope='gap-screen',resolve_fences=require_full,
                               resolution_context='required-failure')
        self.assertFalse(list((self.server/'grt/cache/step12/step2/mummer').rglob('cache.json')))
        self.assertEqual(len(list((self.server/'grt/cache/step12/raw_mummer_screen/v1').iterdir())),3)

    def test_skipped_direct_wrapper_has_no_query_or_partition_work(self):
        receipt = {}
        directory, _, _ = engine.cached_mummer_chromosome(self.server, 'step2', 'Chr01', 'qhash', self.query,
            [], self.donor_set, self.members, self.lengths, self.tools, 1, False, 'correction', 'gap-screen',
            scope_receipt=receipt)
        self.assertEqual((directory/'query.fa').read_bytes(), b'')
        self.assertEqual((directory/'result.coords').read_bytes(), b'')
        self.assertEqual(json.loads((directory/'screen_windows.json').read_text())['partitions'], [])
        self.assertEqual(receipt['scope_reason'], 'no_alignment_required')
        self.assertFalse(self.events.exists())

    def test_whole_window_uses_full_once_in_both_stages(self):
        self.query = 'C'*20_000 + 'N'*100 + 'C'*20_000
        for stage in ('step1', 'step2'):
            receipt = {}
            directory, _, _ = self.run_alignment(stage=stage, mummer_scope='gap-screen', scope_receipt=receipt)
            self.assertEqual((receipt['effective_scope'],receipt['scope_reason']), ('full','windows_cover_chromosome'))
            self.assertFalse((directory/'screen_windows.json').exists())
            self.assertEqual((directory/'query.fa').read_bytes(), engine.fasta_bytes([('Chr01',self.query)]))
        self.assertEqual(sum(r[1]=='start' for r in self.calls()), 3)

    def test_failure_keeps_completed_partitions_and_cancels_workers(self):
        self.failure.touch()
        with self.assertRaisesRegex(SystemExit, "injected partition failure.*failed_artifacts="):
            self.run_alignment(threads=1)
        raw = self.server / "grt/cache/step12/raw_mummer/v1"
        self.assertEqual(len(list(raw.iterdir())), 1)
        failed = list((self.server / "grt/failed").glob("step1-mummer-*"))
        self.assertEqual(len(failed), 1)
        self.assertTrue((failed[0] / "part-0002/nucmer.stderr.log").is_file())
        before = self.calls()
        self.failure.unlink()
        result, _hit, _key = self.run_alignment(threads=2)
        self.assertEqual(len(self.parsed(result)), 3)
        self.assertEqual([row for row in self.calls() if row[:2] == ["donor-1", "start"]],
                         [row for row in before if row[:2] == ["donor-1", "start"]])
        self.assertEqual(len(list(raw.iterdir())), 3)

    def collect_alignment(self, profile, *, scope="full", threads=2, label="collect"):
        temporary = self.server / label
        temporary.mkdir()
        query = "C" * 20000 + "N" * 100 + "C" * (1_100_000 if scope == "gap-screen" else 20000)
        return engine.collect_mummer(
            self.server, temporary, "grt/artifacts/step1/fixture", "step1", "source",
            ["Chr01", "Chr02"], {"Chr01": query, "Chr02": query}, [],
            self.donor_set, [dict(row, fasta_record_name=name) for name, row in self.members.items()],
            self.tools, threads, target_kind="correction", mummer_scope=scope,
            execution_profile=profile,
        )

    def test_four_gap_screen_coordinators_preserve_publication_order_and_raw_keys(self):
        import shutil
        from threading import Barrier
        from server.tools.lgz_core.stage_io import gap_objects
        order = ["Chr04", "Chr01", "Chr03", "Chr02"]
        records = {c: "A" * (20000 + i) + "N" * 100 + "C" * 1100000 for i, c in enumerate(order)}
        barrier = Barrier(4)
        run = engine.cached_mummer_chromosome
        def rendezvous(*args, **kwargs):
            barrier.wait(timeout=10)
            return run(*args, **kwargs)
        def collect(label, residual=None):
            dest = self.server / label
            dest.mkdir()
            return engine.collect_mummer(self.server, dest, label, "step1", "frozen", order, records, [],
                self.donor_set, [dict(r, fasta_record_name=k) for k, r in self.members.items()], self.tools, 4,
                target_kind="correction", execution_profile="optimized", mummer_scope="gap-screen",
                remaining_gaps=residual)[2]
        with patch.object(engine, 'cached_mummer_chromosome', side_effect=rendezvous):
            tasks = collect('old')
        self.assertEqual([r['chr'] for r in tasks], order)
        cache = self.server / 'grt/cache/step12/raw_mummer_screen/v1'
        keys = {p.name for p in cache.iterdir()}
        calls = self.calls()
        self.assertTrue(keys and calls)
        # Force a fresh wrapper calculation for the same queries, leaving only raw numerical results.
        shutil.rmtree(self.server / 'grt/cache/step12/step1/mummer')
        collect('new', {c: gap_objects(c, 'q0', records[c]) for c in order})
        self.assertEqual({p.name for p in cache.iterdir()}, keys)
        self.assertEqual(calls, self.calls())

    def test_four_fence_resolvers_share_native_memory_and_cpu(self):
        from threading import Barrier, Lock
        from server.tools.grt_core import step1_engine as step1
        order = ['Chr04', 'Chr01', 'Chr03', 'Chr02']
        records = {c: 'A' * (20000+i) + 'N'*100 + 'C'*1100000 for i, c in enumerate(order)}
        barrier = Barrier(4)
        admitted = Barrier(2)
        lock = Lock()
        active = high = calls = 0
        gate = None
        configure = engine.configured_gate
        def setup(*args):
            nonlocal gate
            gate = configure(*args)
            self.assertEqual(gate.budget, 1 << 30)  # two 512 MiB validation reservations
            return gate
        def validate(chrom, alignments):
            barrier.wait(timeout=15)  # four coordinators, not four independent native budgets
            step1.cached_validation_alignment(self.server, chrom, 'frozen', records[chrom], [('test', 'A'*20)],
                {}, self.donor_set, self.tools['nucmer'], 4)
            return {}
        def mapper(argv, *args, **kwargs):
            nonlocal active, high, calls
            threads = int(argv[argv.index('-t')+1])
            with lock, gate.lock:
                calls += 1
                active += threads
                high = max(high, active)
                charges = [c for c in gate.running.values() if str(c.query_scope).startswith('resolver-')]
                self.assertEqual(gate.budget, 1 << 30)
                self.assertLessEqual(active, len(charges))
                self.assertLessEqual(sum(gate._estimate(c) for c in gate.running.values()), gate.budget)
            admitted.wait(timeout=10)
            for path in args[1:4]:
                path.touch()
            Path(argv[argv.index('-o')+1]).touch()
            with lock:
                active -= threads
        (self.server/'metadata').mkdir(exist_ok=True)
        (self.server/'metadata/grt_donor_fragments.tsv').touch()
        dest = self.server/'resolver'
        dest.mkdir()
        # The coordinator cap remains four while the native memory budget admits only two.
        # A real sample refresh must preserve the test budget, too.
        with patch.object(engine, '_job_reserve', return_value=15 << 30), \
             patch.dict(os.environ, GPM_MUMMER_GATE_MODE='legacy'), patch.object(engine, 'configured_gate', setup), \
             patch.object(step1, 'execution_threads', return_value=4), patch.object(step1, 'run_logged', mapper):
            _, _, tasks = engine.collect_mummer(self.server, dest, 'resolver', 'step1', 'frozen', order, records, [],
                self.donor_set, [dict(r, fasta_record_name=k) for k, r in self.members.items()], self.tools, 4,
                target_kind='correction', execution_profile='optimized', mummer_scope='gap-screen',
                resolve_fences=validate, resolution_context='test')
        self.assertEqual(calls, 4)
        self.assertEqual(high, 2)
        self.assertEqual([r['chr'] for r in tasks], order)

    def test_shared_chromosomes_keep_order_and_do_not_multiply_worker_budget(self):
        # One target per chromosome: the former per-chromosome worker cap must
        # not accidentally serialize the shared executor to one worker.
        self.records = self.records[:1]
        self.members = {self.records[0][0]: self.members[self.records[0][0]]}
        self.lengths = {name: len(seq) for name, seq in self.records}
        self.update_target()
        # Synchronize the two real child processes; launch latency on a busy
        # runner/shared filesystem is not a concurrency oracle.
        path = Path(self.tools["nucmer"]["resolved"])
        source = path.read_text().replace(
            "time.sleep(0.4 if index == 1 else 0.05)",
            f"""qname = Path(query).read_text().splitlines()[0][1:]
Path({str(self.root)!r}, 'started-' + qname).touch()
other = 'Chr02' if qname == 'Chr01' else 'Chr01'
deadline = time.monotonic() + 20
while not Path({str(self.root)!r}, 'started-' + other).exists():
    if time.monotonic() >= deadline:
        raise RuntimeError('shared chromosome synchronization timed out')
    time.sleep(0.01)""",
        )
        path.write_text(source)
        self.tools["nucmer"] = self.identity(path)
        with patch.object(engine, "indexed_targets", wraps=engine.indexed_targets) as load, \
                patch.object(engine, "read_fasta_allow_empty", side_effect=AssertionError("eager FASTA")):
            rows, identities, tasks = self.collect_alignment("optimized")
        load.assert_called_once_with(self.server, self.donor_set)
        self.assertEqual([row["chr"] for row in rows], ["Chr01", "Chr02"])
        self.assertEqual([row["chr"] for row in tasks], ["Chr01", "Chr02"])
        active = peak = 0
        for _name, event, _at in sorted(self.calls(), key=lambda row: row[2]):
            active += 1 if event == "start" else -1
            peak = max(peak, active)
        self.assertEqual(active, 0)
        self.assertEqual(peak, 2)
        paths = list((self.server / "grt/cache/step12/inputs/v1").glob("*.fa"))
        self.assertEqual(len(paths), 1)
        self.assertEqual(paths[0].stat().st_mode & 0o777, 0o444)
        paths[0].chmod(0o644)  # simulate external corruption of a published target
        paths[0].write_text("corrupt\n")
        before = len(self.calls())
        self.collect_alignment("optimized", label="repaired-input")
        self.assertEqual(len(self.calls()), before)
        self.assertEqual(paths[0].read_bytes(), engine.fasta_bytes(self.records))

    def test_late_job_sample_expands_live_pool_without_replaying_partitions(self):
        self.memory_probe.side_effect = [engine.job_headroom.Sample(n, 'donau', None, n, 'donau') for n in (None, 4 << 30, 4 << 30)]
        with patch.object(engine.job_headroom, 'RETRY_SECONDS', 0.03):
            rows, _, tasks = self.collect_alignment('optimized', threads=3)
        calls = self.calls()
        self.assertEqual(len([e for _, e, _ in calls if e == 'start']), 6)
        active = peak = 0
        for _, event, _ in sorted(calls, key=lambda row: row[2]):
            active += 1 if event == 'start' else -1
            peak = max(peak, active)
        self.assertIn(peak, (2, 3))
        self.assertEqual([r['chr'] for r in tasks], ['Chr01', 'Chr02'])
        self.assertEqual([r['chr'] for r in rows], ['Chr01'] * 3 + ['Chr02'] * 3)
        self.assertEqual(self.memory_probe.call_count, 3)

    def test_full_chromosome_tail_admission_uses_live_room(self):
        from threading import Event
        for room, overlap in ((0, False), (None, False), (2 << 30, True)):
            with self.subTest(room=room):
                sampled, second = Event(), Event()
                def sample():
                    sampled.set()
                    return engine.job_headroom.Sample(room, 'fixture', None, None, '')
                self.memory_probe.side_effect = sample
                execution = engine.MummerExecution({}, [None] * 365, [], {}, None, 14, Event())
                def align(chromosome):
                    if chromosome == 'first':
                        self.assertFalse(second.is_set())
                        execution.partition_tail(chromosome)
                        self.assertTrue(sampled.wait(3))
                        if overlap:
                            self.assertTrue(second.wait(3))
                        else:
                            self.assertFalse(second.is_set())
                    else:
                        second.set()
                    return chromosome
                collected = {}
                engine.collect_full_chromosomes(['first', 'next'], align, execution, 14, 1 << 30, collected)
                self.assertEqual(collected, {'first': 'first', 'next': 'next'})

    def test_optimized_execution_matches_baseline_without_new_numerical_keys(self):
        baseline, _, _ = self.collect_alignment("baseline", label="baseline")
        starts = len([row for row in self.calls() if row[1] == "start"])
        self.assertEqual(starts, 6)
        # Remove wrappers only: optimized input reuse must retain raw-cache keys.
        shutil.rmtree(self.server / "grt/cache/step12/step1")
        with patch.object(engine, "parse_mummer_coords", wraps=engine.parse_mummer_coords) as parsed:
            optimized, _, _ = self.collect_alignment("optimized", label="optimized")
        self.assertEqual(optimized, baseline)
        self.assertEqual(len([row for row in self.calls() if row[1] == "start"]), starts)
        # Six raw validation parses and two merged parses; no third parse in collect.
        self.assertEqual(parsed.call_count, 8)

    def test_shared_screen_and_full_jobs_obey_one_global_budget(self):
        self.collect_alignment("optimized", scope="gap-screen")
        self.memory_probe.assert_called_once_with()
        active = peak = 0
        for _name, event, _at in sorted(self.calls(), key=lambda row: row[2]):
            active += 1 if event == "start" else -1
            peak = max(peak, active)
        self.assertEqual(active, 0)
        self.assertLessEqual(peak, 2)
        self.assertGreaterEqual(peak, 1)

    def test_identical_screen_queries_share_one_build_and_repair_corruption(self):
        from threading import Barrier
        self.records = self.records[:1]
        self.members = {self.records[0][0]: self.members[self.records[0][0]]}
        self.lengths = {name: len(seq) for name, seq in self.records}
        self.update_target()
        original_worker = engine.cached_mummer_screen_partition
        original_valid = engine.valid_mummer_cache

        worker_errors = []

        def run_pair(label):
            simultaneous = Barrier(2)
            def worker(*args, **kwargs):
                simultaneous.wait(timeout=20)
                try:
                    return original_worker(*args, **kwargs)
                except SystemExit as error:
                    worker_errors.append(str(error))
                    raise
            def validate(directory, *args):
                valid = original_valid(directory, *args)
                if not valid and "raw_mummer_screen" in str(directory):
                    # Without per-key locking both simultaneous callers would
                    # see a miss and build/publish the same directory.
                    time.sleep(0.1)
                return valid
            with patch.object(engine, "cached_mummer_screen_partition", side_effect=worker), \
                 patch.object(engine, "valid_mummer_cache", side_effect=validate):
                return self.collect_alignment("optimized", scope="gap-screen", label=label)

        first, _, _ = run_pair("same-window-first")
        starts = lambda: len([row for row in self.calls() if row[1] == "start"])
        # Identical serialized windows share one numerical entry, never a full rerun.
        self.assertEqual(starts(), 1)
        screen = next((self.server / "grt/cache/step12/raw_mummer_screen/v1").iterdir())
        (screen / "result.coords").write_text("corrupt\n")
        shutil.rmtree(self.server / "grt/cache/step12/step1")
        # Either coordinator can report first: one detects corruption; the
        # other may observe cancellation. Require the original worker error too.
        with self.assertRaisesRegex(SystemExit, "invalid immutable|screen partition cancelled"):
            run_pair("same-window-corrupt")
        self.assertTrue(any("invalid immutable" in message for message in worker_errors), worker_errors)
        self.assertEqual(starts(), 1)
        self.assertEqual((screen / "result.coords").read_bytes(), b"corrupt\n")
        screen.rename(self.root / "quarantined-screen")
        repaired, _, _ = run_pair("same-window-repaired")
        self.assertEqual(starts(), 2)
        self.assertEqual(repaired, first)
        checkpoint = json.loads((screen / "cache.json").read_text())
        if hasattr(os, 'wait4'):
            self.assertGreater(checkpoint['peak_rss_bytes']['nucmer'], 0)
        self.assertTrue(original_valid(screen, checkpoint["input_fingerprint"], list(checkpoint["output_hashes"])))

    def test_largest_partition_first_keeps_original_aggregation_order(self):
        partitions = [[("small", "A")], [("large", "A" * 20)], [("medium", "A" * 5)]]
        execution = engine.MummerExecution({}, partitions, [], {}, None, 2, engine.Event())
        self.assertEqual(execution.indices(), [2, 3, 1])
        self.assertEqual(execution.indices({1, 3}), [3, 1])

    def test_shared_failure_cancels_other_chromosomes_promptly(self):
        self.failure.touch()
        path = Path(self.tools["nucmer"]["resolved"])
        path.write_text(path.read_text().replace("0.4 if index == 1", "30 if index == 1"))
        self.tools["nucmer"] = self.identity(path)
        started = time.monotonic()
        with self.assertRaises(SystemExit):
            # Two chromosomes can occupy two slots with their slow first job;
            # a third slot guarantees the injected failure can start, regardless
            # of coordinator interleaving. The existing serial-chromosome test
            # separately verifies termination of an already active command.
            self.collect_alignment("optimized", threads=3)
        self.assertLess(time.monotonic() - started, 5)
        self.assertTrue(list((self.server / "grt/failed").iterdir()))
        self.assertFalse(list((self.server / "grt/cache/step12/step1").glob("*/**/cache.json")))

    def test_worker_admission_limits(self):
        workers = engine.mummer_partition_workers
        self.assertEqual(workers(10, [1_000_000] * 30, 30_000_000, available_memory=16 * 1024**3), 8)
        self.assertEqual(workers(2, [1_000_000] * 30, 30_000_000, available_memory=16 * 1024**3), 2)
        self.assertEqual(workers(10, [1_000_000] * 30, 30_000_000, available_memory=1024**3), 1)
        self.assertEqual(workers(10, [1_000_000] * 30, 30_000_000, available_memory=0), 1)
        self.assertEqual(workers(0, [], 0, available_memory=0), 1)

    def test_parallel_failure_terminates_an_active_command(self):
        pid_path = self.root / "active.pid"
        path = Path(self.tools["nucmer"]["resolved"])
        source = path.read_text().replace(
            "event('start')",
            f"event('start')\nif index == 1:\n    Path({str(pid_path)!r}).write_text(str(__import__('os').getpid()))",
        ).replace(
            "print('injected partition failure', file=sys.stderr)",
            f"deadline = time.monotonic() + 2\n    while not Path({str(pid_path)!r}).exists() and time.monotonic() < deadline:\n        time.sleep(0.01)\n    print('injected partition failure', file=sys.stderr)",
        ).replace("0.4 if index == 1", "30 if index == 1")
        path.write_text(source)
        self.tools["nucmer"] = self.identity(path)
        self.failure.touch()
        started = time.monotonic()
        with self.assertRaisesRegex(SystemExit, "injected partition failure"):
            self.run_alignment(threads=2)
        self.assertLess(time.monotonic() - started, 5)
        pid = int(pid_path.read_text())
        with self.assertRaises(ProcessLookupError):
            os.kill(pid, 0)

    def test_paf_to_mummer_coords_strands_filtering_sorting_and_empty(self):
        target = self.root / "mini-target.fa"
        query = self.root / "mini-query.fa"
        paf = self.root / "screen.paf"
        coords = self.root / "screen.coords"
        target.write_text(">donor-2\n" + "A" * 50_000 + "\n>donor-1\n" + "A" * 40_000 + "\n")
        query.write_text(">screen_0001_10001_50000\n" + "C" * 40_000 + "\n")
        # Unsorted PAF rows: reverse strand, forward strand, sub-threshold hit, invalid strand, zero-length span.
        paf.write_text(
            "\n".join(
                [
                    "screen_0001_10001_50000\t40000\t5000\t20000\t-\tdonor-1\t40000\t1000\t16000\t14850\t15000\t60\ttp:A:P",
                    "screen_0001_10001_50000\t40000\t0\t9999\t+\tdonor-1\t40000\t0\t9999\t9999\t9999\t60",
                    "screen_0001_10001_50000\t40000\t1000\t13000\t+\tdonor-2\t50000\t2000\t14000\t11940\t12000\t60",
                    "screen_0001_10001_50000\t40000\t1000\t13000\t*\tdonor-2\t50000\t2000\t14000\t11940\t12000\t60",
                    "screen_0001_10001_50000\t40000\t5000\t5000\t+\tdonor-2\t50000\t2000\t14000\t12000\t12000\t60",
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        written = engine.paf_to_mummer_coords(
            paf,
            coords,
            target,
            query,
            min_alignment=10_000,
            record_order={"donor-2": 0, "donor-1": 1},
        )
        self.assertEqual(written, 2)
        windows = {"screen_0001_10001_50000": {"start": 10_001, "end": 50_000}}
        members = {
            "donor-1": {"member_id": "m1", "dataset_name": "support", "contig_name": "donor-1"},
            "donor-2": {"member_id": "m2", "dataset_name": "support", "contig_name": "donor-2"},
        }
        lengths = {"donor-1": 40_000, "donor-2": 50_000}
        rows = engine.parse_mummer_window_coords(
            coords, "step1", "Chr01", 100_000, members, lengths, windows
        )
        # record_order places donor-2 before donor-1 deterministically.
        self.assertEqual([r["ref_record"] for r in rows], ["donor-2", "donor-1"])
        # Forward strand (+): 0-based [2000, 14000) -> 1-based [2001, 14000]; query window offset +10000 -> [11001, 23000].
        fwd = rows[0]
        self.assertEqual(fwd["orientation"], "+")
        self.assertEqual((fwd["ref_start"], fwd["ref_end"]), (2001, 14000))
        self.assertEqual((fwd["query_start"], fwd["query_end"]), (11001, 23000))
        self.assertAlmostEqual(fwd["identity"], 0.995, places=4)
        # Reverse strand (-): query coordinates reversed so decode_mummer_line computes orientation == "-".
        rev = rows[1]
        self.assertEqual(rev["orientation"], "-")
        self.assertEqual((rev["ref_start"], rev["ref_end"]), (1001, 16000))
        self.assertEqual((rev["query_start"], rev["query_end"]), (30000, 15001))
        self.assertEqual((rev["query_min"], rev["query_max"]), (15001, 30000))
        self.assertAlmostEqual(rev["identity"], 0.99, places=4)
        # Zero-hit PAF -> empty coords file (matching header_only_delta behavior).
        empty_paf = self.root / "empty.paf"
        empty_coords = self.root / "empty.coords"
        empty_paf.write_text(
            "screen_0001_10001_50000\t40000\t0\t5000\t+\tdonor-1\t40000\t0\t5000\t5000\t5000\t60\n",
            encoding="utf-8",
        )
        self.assertEqual(engine.paf_to_mummer_coords(empty_paf, empty_coords, target, query), 0)
        self.assertEqual(empty_coords.read_bytes(), b"")
        self.assertEqual(
            engine.parse_mummer_window_coords(
                empty_coords, "step1", "Chr01", 100_000, members, lengths, windows
            ),
            [],
        )

    def test_screen_aligner_for_partition_policy_and_env_validation(self):
        mm2 = {"resolved": "/usr/bin/minimap2", "sha256": "0" * 64, "version": "2.28"}
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("GPM_LGZ_SCREEN_ALIGNER", None)
            os.environ.pop("GPM_LGZ_MM2_SCREEN_MIN_BP", None)
            self.assertEqual(engine.MUMMER_FAST_SCREEN_MIN_BP, 0)
            self.assertEqual(engine.screen_aligner_for_partition(100, mm2), "minimap2")
            self.assertEqual(engine.screen_aligner_for_partition(8_000_000, mm2), "minimap2")
            self.assertEqual(engine.screen_aligner_for_partition(20_000_000, None), "nucmer")
        with patch.dict(os.environ, {"GPM_LGZ_SCREEN_ALIGNER": "auto", "GPM_LGZ_MM2_SCREEN_MIN_BP": "1000000"}):
            self.assertEqual(engine.screen_aligner_for_partition(999_999, mm2), "nucmer")
            self.assertEqual(engine.screen_aligner_for_partition(1_000_000, mm2), "minimap2")
            self.assertEqual(engine.screen_aligner_for_partition(1_000_000, None), "nucmer")
        with patch.dict(os.environ, {"GPM_LGZ_SCREEN_ALIGNER": "minimap2"}):
            self.assertEqual(engine.screen_aligner_for_partition(100, mm2), "minimap2")
            self.assertEqual(engine.screen_aligner_for_partition(100, None), "nucmer")
        with patch.dict(os.environ, {"GPM_LGZ_SCREEN_ALIGNER": "nucmer"}):
            self.assertEqual(engine.screen_aligner_for_partition(200_000_000, mm2), "nucmer")
        with patch.dict(os.environ, {"GPM_LGZ_SCREEN_ALIGNER": "invalid_aligner"}):
            with self.assertRaisesRegex(SystemExit, "GPM_LGZ_SCREEN_ALIGNER"):
                engine.screen_aligner_for_partition(10_000_000, mm2)
        for bad in ("-1", "abc"):
            with patch.dict(os.environ, {"GPM_LGZ_MM2_SCREEN_MIN_BP": bad}):
                with self.assertRaisesRegex(SystemExit, "GPM_LGZ_MM2_SCREEN_MIN_BP"):
                    engine.screen_aligner_for_partition(10_000_000, mm2)

    def test_minimap2_screen_v2_end_to_end_cache_logs_contract_and_escalation(self):
        from server.tools.lgz_core.contract.validator import validate_mummer_projection

        mm2_log = self.root / "mm2-calls.jsonl"
        mock_mm2 = self.executable(
            "mock-minimap2",
            f"""import json, sys
from pathlib import Path
argv = sys.argv[1:]
target, query = Path(argv[-2]), Path(argv[-1])
def read_fa(p):
    recs = []
    name, chunks = None, []
    for line in p.read_text().splitlines():
        if line.startswith(">"):
            if name is not None:
                recs.append((name, len("".join(chunks))))
            name, chunks = line[1:].split()[0], []
        else:
            chunks.append(line.strip())
    if name is not None:
        recs.append((name, len("".join(chunks))))
    return recs
t_recs = read_fa(target)
q_recs = read_fa(query)
with Path({str(mm2_log)!r}).open("a") as fh:
    fh.write(json.dumps({{"argv": argv[:-2], "targets": [n for n, _ in t_recs]}}) + "\\n")
print("mock minimap2 stderr banner", file=sys.stderr)
qname, qlen = q_recs[0]
for tname, tlen in t_recs:
    if tname == "donor-1":
        continue  # zero-hit partition
    elif tname == "donor-2":
        # One sub-threshold hit (filtered out) + one forward hit reaching window edge.
        print(f"{{qname}}\\t{{qlen}}\\t0\\t5000\\t+\\t{{tname}}\\t{{tlen}}\\t0\\t5000\\t5000\\t5000\\t60")
        print(f"{{qname}}\\t{{qlen}}\\t0\\t12000\\t+\\t{{tname}}\\t{{tlen}}\\t1000\\t13000\\t11940\\t12000\\t60")
    else:
        # Reverse-strand hit on donor-3.
        print(f"{{qname}}\\t{{qlen}}\\t15000\\t27000\\t-\\t{{tname}}\\t{{tlen}}\\t2000\\t14000\\t11880\\t12000\\t60")
""",
        )
        minimap_tool = self.identity(mock_mm2)
        member_rows = [dict(row, fasta_record_name=name) for name, row in self.members.items()]
        query = "C" * 30_000 + "N" * 100 + "C" * 1_100_000

        # 1) Backward compatibility: explicit nucmer mode or omitted minimap_tool stays on nucmer v1
        #    with byte-identical wrapper fingerprint.
        with patch.dict(os.environ, {"GPM_LGZ_SCREEN_ALIGNER": "nucmer"}, clear=False):
            os.environ.pop("GPM_LGZ_MM2_SCREEN_MIN_BP", None)
            dest_v1_a = self.server / "v1-no-mm2"
            dest_v1_b = self.server / "v1-with-mm2"
            dest_v1_a.mkdir()
            dest_v1_b.mkdir()
            _, _, tasks_a = engine.collect_mummer(
                self.server, dest_v1_a, "v1-no-mm2", "step1", "qsrc",
                ["Chr01"], {"Chr01": query}, [], self.donor_set, member_rows,
                self.tools, 2, target_kind="correction", mummer_scope="gap-screen",
                execution_profile="optimized",
            )
            _, _, tasks_b = engine.collect_mummer(
                self.server, dest_v1_b, "v1-with-mm2", "step1", "qsrc",
                ["Chr01"], {"Chr01": query}, [], self.donor_set, member_rows,
                self.tools, 2, target_kind="correction", mummer_scope="gap-screen",
                execution_profile="optimized", minimap_tool=minimap_tool,
            )
            self.assertEqual(tasks_a[0]["cache_key"], tasks_b[0]["cache_key"])
            self.assertFalse(mm2_log.exists())
            v1_wrapper_key = tasks_a[0]["cache_key"]
            v1_raw_keys = {p.name for p in (self.server / "grt/cache/step12/raw_mummer_screen/v1").iterdir()}

        # 2) Default global minimap2 screen v2 (min_bp=0) with base-level CIGAR (-c) and gap-split (-g 2000 -r 500,2000).
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("GPM_LGZ_SCREEN_ALIGNER", None)
            os.environ.pop("GPM_LGZ_MM2_SCREEN_MIN_BP", None)
            dest_opt = self.server / "mm2-opt"
            dest_opt.mkdir()
            rows_opt, ids_opt, tasks_opt = engine.collect_mummer(
                self.server, dest_opt, "mm2-opt", "step1", "qsrc",
                ["Chr01"], {"Chr01": query}, [], self.donor_set, member_rows,
                self.tools, 2, target_kind="correction", mummer_scope="gap-screen",
                execution_profile="optimized", minimap_tool=minimap_tool,
            )
            mm2_calls = [json.loads(line) for line in mm2_log.read_text().splitlines()]
            self.assertEqual(len(mm2_calls), 3)
            for call in mm2_calls:
                self.assertEqual(
                    call["argv"],
                    ["-x", "asm5", "-c", "-g", "2000", "-r", "500,2000", "-U", "20,100", "-f", "0.005", "--secondary=yes", "-N", "20", "-p", "0.5", "-t", "1"],
                )
            # Wrapper fingerprint is distinct from nucmer v1 and carries screen_aligner_v2 metadata.
            mm2_wrapper_key = tasks_opt[0]["cache_key"]
            self.assertNotEqual(mm2_wrapper_key, v1_wrapper_key)
            wrapper = next((dest_opt / "mummer/by_chr").iterdir())
            wrapper_cp = json.loads((wrapper / "cache.json").read_text())
            self.assertEqual(wrapper_cp["fingerprint_payload"]["screen_aligner_v2"]["aligner"], "minimap2")
            self.assertEqual(wrapper_cp["fingerprint_payload"]["screen_aligner_v2"]["min_bp"], 0)
            # Raw screen keys are disjoint from nucmer v1 and record screen_version=2.
            all_raw_keys = {p.name for p in (self.server / "grt/cache/step12/raw_mummer_screen/v1").iterdir()}
            mm2_raw_keys = all_raw_keys - v1_raw_keys
            self.assertEqual(len(mm2_raw_keys), 3)
            for key in mm2_raw_keys:
                raw_dir = self.server / "grt/cache/step12/raw_mummer_screen/v1" / key
                raw_cp = json.loads((raw_dir / "cache.json").read_text())
                self.assertEqual(raw_cp["fingerprint_payload"]["screen_version"], 2)
                self.assertEqual(raw_cp["fingerprint_payload"]["screen_aligner"], "minimap2")
                self.assertIn("skipped: screen_aligner=minimap2_v2", (raw_dir / "nucmer.command.txt").read_text())
                self.assertIn("minimap2:", (raw_dir / "nucmer.command.txt").read_text())
                self.assertIn("mock minimap2 stderr banner", (raw_dir / "nucmer.stderr.log").read_text())
                self.assertIn("minimap2_screen_v2: paf_rows=", (raw_dir / "nucmer.stdout.log").read_text())
                self.assertIn("skipped: screen_aligner=minimap2_v2", (raw_dir / "delta_filter.command.txt").read_text())
                self.assertIn("skipped: screen_aligner=minimap2_v2", (raw_dir / "show_coords.command.txt").read_text())
            # Parsed rows: donor-1 has 0 rows, donor-2 has 1 '+' row, donor-3 has 1 '-' row.
            self.assertEqual([(r["ref_record"], r["orientation"]) for r in rows_opt], [("donor-2", "+"), ("donor-3", "-")])
            manifest = json.loads((wrapper / "screen_windows.json").read_text())
            self.assertEqual([p["alignment_count"] for p in manifest["partitions"]], [0, 1, 1])
            stats = engine.read_tsv(wrapper / "screen_partitions.tsv")
            self.assertEqual(len(stats), 3)
            self.assertEqual([int(s["coords_bytes"]) == 0 for s in stats], [True, False, False])
            # Contract validate_mummer_projection passes on the generated evidence!
            def validate_art(relpath, expected_sha, _label):
                p = self.server / relpath
                self.assertEqual(engine.sha256_file(p), expected_sha)
                return p
            for r in rows_opt:
                ident, proj = engine.mummer_evidence(ids_opt["Chr01"], {"left_line": r["line_number"]})
                ev_row = {
                    "evidence_id": f"ev-{r['ref_record']}",
                    "stage": "step1",
                    "target_chr": "Chr01",
                    "q_source_sha256": "qsrc",
                    "raw_artifact_relpath": ident["coords_relpath"],
                    "raw_artifact_sha256": ident["coords_sha256"],
                    "query_artifact_relpath": ident["query_relpath"],
                    "query_sha256": ident["query_sha256"],
                }
                validate_mummer_projection(self.server, ev_row, proj, {}, validate_art)

            # Second run (wrapper cache hit) + baseline run after clearing wrapper (raw cache hit): 0 new minimap2 calls!
            dest_hit = self.server / "mm2-hit"
            dest_hit.mkdir()
            rows_hit, _, _ = engine.collect_mummer(
                self.server, dest_hit, "mm2-hit", "step1", "qsrc",
                ["Chr01"], {"Chr01": query}, [], self.donor_set, member_rows,
                self.tools, 2, target_kind="correction", mummer_scope="gap-screen",
                execution_profile="optimized", minimap_tool=minimap_tool,
            )
            self.assertEqual(rows_hit, rows_opt)
            shutil.rmtree(self.server / "grt/cache/step12/step1/mummer")
            dest_base = self.server / "mm2-base"
            dest_base.mkdir()
            rows_base, _, _ = engine.collect_mummer(
                self.server, dest_base, "mm2-base", "step1", "qsrc",
                ["Chr01"], {"Chr01": query}, [], self.donor_set, member_rows,
                self.tools, 2, target_kind="correction", mummer_scope="gap-screen",
                execution_profile="baseline", minimap_tool=minimap_tool,
            )
            self.assertEqual(rows_base, rows_opt)
            self.assertEqual(len(mm2_log.read_text().splitlines()), 3)

            # 3) Fence escalation on partition 2 stays on nucmer full while trigger_key references mm2 screen v2!
            nucmer_before = sum(r[1] == "start" for r in self.calls())
            def escalate_part2(_chrom, rows):
                row2 = next(
                    (r for r in rows if r["partition"] == 2 and r["raw_query_kind"] == "gap_windows"),
                    None,
                )
                return {2: [{"provisional_lines": [row2["line_number"]]}]} if row2 is not None else {}
            dest_esc = self.server / "mm2-escalate"
            dest_esc.mkdir()
            rows_esc, ids_esc, tasks_esc = engine.collect_mummer(
                self.server, dest_esc, "mm2-escalate", "step1", "qsrc",
                ["Chr01"], {"Chr01": query}, [], self.donor_set, member_rows,
                self.tools, 2, target_kind="correction", mummer_scope="gap-screen",
                execution_profile="optimized", resolve_fences=escalate_part2,
                resolution_context="mm2-esc", minimap_tool=minimap_tool,
            )
            self.assertEqual(tasks_esc[0]["escalated_partitions"], [2])
            self.assertEqual(sum(r[1] == "start" for r in self.calls()), nucmer_before + 1)
            self.assertEqual(len(mm2_log.read_text().splitlines()), 3)
            esc_wrapper = next((dest_esc / "mummer/by_chr").iterdir())
            esc_manifest = json.loads((esc_wrapper / "screen_windows.json").read_text())
            self.assertEqual([p["kind"] for p in esc_manifest["partitions"]], ["gap_windows", "full", "gap_windows"])
            self.assertIn(esc_manifest["partitions"][1]["trigger_key"], mm2_raw_keys)
            for r in rows_esc:
                ident, proj = engine.mummer_evidence(ids_esc["Chr01"], {"left_line": r["line_number"]})
                ev_row = {
                    "evidence_id": f"ev-esc-{r['ref_record']}",
                    "stage": "step1",
                    "target_chr": "Chr01",
                    "q_source_sha256": "qsrc",
                    "raw_artifact_relpath": ident["coords_relpath"],
                    "raw_artifact_sha256": ident["coords_sha256"],
                    "query_artifact_relpath": ident["query_relpath"],
                    "query_sha256": ident["query_sha256"],
                }
                validate_mummer_projection(self.server, ev_row, proj, {}, validate_art)


class RealMinimap2Step12ScreenEquivalenceTests(unittest.TestCase):
    """Real minimap2 vs nucmer micro-fixture equivalence across Step1 and Step2 gap-screen."""

    @classmethod
    def setUpClass(cls):
        selected = os.environ.get("GPM_TEST_MUMMER_BIN")
        cls.nucmer_bins = {
            name: str(Path(selected) / name) if selected else shutil.which(name)
            for name in ("nucmer", "delta-filter", "show-coords")
        }
        cls.minimap2_bin = shutil.which("minimap2")
        if not cls.minimap2_bin or not all(v and Path(v).is_file() for v in cls.nucmer_bins.values()):
            raise unittest.SkipTest("real minimap2 / MUMmer4 tools are not installed")

    def test_step1_and_step2_default_and_auto_select_minimap2_and_match_nucmer_on_real_micro_fixture(self):
        from server.tests.test_q0_admission import dna
        from server.tools.lgz_core import step1_engine
        from server.tools.lgz_core.common import reverse_complement
        from server.tools.lgz_core.contract.validator import validate_mummer_projection

        prefix = dna(20_000, 9101)
        left_anchor = dna(18_000, 9102)
        right_anchor = dna(18_000, 9103)
        suffix = dna(34_000, 9104)
        query_seq = prefix + left_anchor + ("N" * 100) + right_anchor + suffix

        donor_fwd_seq = dna(4_000, 9105) + left_anchor + dna(3_000, 9106) + right_anchor + dna(4_000, 9107)
        donor_rev_seq = reverse_complement(
            dna(4_000, 9108) + left_anchor + dna(3_000, 9109) + right_anchor + dna(4_000, 9110)
        )
        donor_empty_seq = dna(25_000, 9111)
        donor_records = {
            "donor_fwd": donor_fwd_seq,
            "donor_rev": donor_rev_seq,
            "donor_empty": donor_empty_seq,
        }

        tools = {name: engine.executable_identity(path) for name, path in self.nucmer_bins.items()}
        minimap_tool = engine.executable_identity(self.minimap2_bin)

        with tempfile.TemporaryDirectory() as tmp:
            server = Path(tmp) / "server"
            (server / "metadata").mkdir(parents=True)
            donor_fa = server / "metadata/d0.fa"
            engine.write_fasta(donor_fa, list(donor_records.items()))
            donor_set = {
                "donor_set_id": "d0-real-mm2-test",
                "fasta_relpath": "metadata/d0.fa",
                "fasta_sha256": engine.sha256_file(donor_fa),
            }
            member_rows = [
                {
                    "donor_set_id": donor_set["donor_set_id"],
                    "member_id": f"m-{name}",
                    "dataset_name": "support",
                    "contig_name": name,
                    "source_start": "1",
                    "source_end": str(len(seq)),
                    "orientation": "+",
                    "fasta_record_name": name,
                    "sequence_sha256": engine.sha256_ascii(seq),
                }
                for name, seq in donor_records.items()
            ]
            members_by_record = {row["fasta_record_name"]: row for row in member_rows}
            sample = engine.job_headroom.Sample(16 << 30, "fixture", 16 << 30, 16 << 30, "fixture", 16 << 30)

            with (
                patch.object(engine, "PATCH_MAX_ANCHOR_DISTANCE", 15_000),
                patch.object(engine, "STEP1_SCREEN_GUARD_BP", 5_000),
                patch.object(engine, "CORRECTION_SEARCH_RANGE", 10_000),
                patch.object(engine, "mummer_memory_sample", return_value=sample),
                patch.dict(os.environ, {"GPM_MUMMER_GATE_MODE": "legacy"}, clear=False),
            ):
                for stage in ("step1", "step2"):
                    with self.subTest(stage=stage):
                        def run_collect(label: str, env_updates: dict[str, str | None]):
                            dest = server / f"{stage}-{label}"
                            dest.mkdir()
                            with patch.dict(os.environ, {}, clear=False):
                                for k, v in env_updates.items():
                                    if v is None:
                                        os.environ.pop(k, None)
                                    else:
                                        os.environ[k] = v
                                rows, ids, tasks = engine.collect_mummer(
                                    server, dest, f"{stage}-{label}", stage, f"qsrc-{stage}",
                                    ["Chr01"], {"Chr01": query_seq}, [], donor_set, member_rows,
                                    tools, 1, target_kind="correction", mummer_scope="gap-screen",
                                    execution_profile="optimized", minimap_tool=minimap_tool,
                                )
                            return dest, rows, ids, tasks

                        # 1) Default (unset env) selects minimap2 -x asm5.
                        dest_def, rows_def, ids_def, tasks_def = run_collect(
                            "default", {"GPM_LGZ_SCREEN_ALIGNER": None, "GPM_LGZ_MM2_SCREEN_MIN_BP": None}
                        )
                        self.assertEqual(tasks_def[0]["effective_scope"], "gap-screen")
                        wrapper_def = next((dest_def / "mummer/by_chr").iterdir())
                        cp_def = json.loads((wrapper_def / "cache.json").read_text(encoding="utf-8"))
                        self.assertEqual(cp_def["fingerprint_payload"]["screen_aligner_v2"]["aligner"], "minimap2")
                        self.assertEqual(cp_def["fingerprint_payload"]["screen_aligner_v2"]["min_bp"], 0)
                        nucmer_cmd_def = (wrapper_def / "nucmer.command.txt").read_text(encoding="utf-8")
                        self.assertIn("skipped: screen_aligner=minimap2_v2", nucmer_cmd_def)
                        self.assertIn("-x asm5", nucmer_cmd_def)
                        self.assertIn("skipped: screen_aligner=minimap2_v2", (wrapper_def / "delta_filter.command.txt").read_text(encoding="utf-8"))
                        self.assertIn("skipped: screen_aligner=minimap2_v2", (wrapper_def / "show_coords.command.txt").read_text(encoding="utf-8"))

                        # Validate contract projection binding on real minimap2 screen output.
                        def validate_art(relpath, expected_sha, _label):
                            p = server / relpath
                            self.assertEqual(engine.sha256_file(p), expected_sha)
                            return p
                        for row in rows_def:
                            ident, proj = engine.mummer_evidence(ids_def["Chr01"], {"left_line": row["line_number"]})
                            ev_row = {
                                "evidence_id": f"ev-{stage}-{row['ref_record']}-{row['line_number']}",
                                "stage": stage,
                                "target_chr": "Chr01",
                                "q_source_sha256": f"qsrc-{stage}",
                                "raw_artifact_relpath": ident["coords_relpath"],
                                "raw_artifact_sha256": ident["coords_sha256"],
                                "query_artifact_relpath": ident["query_relpath"],
                                "query_sha256": ident["query_sha256"],
                            }
                            validate_mummer_projection(server, ev_row, proj, {}, validate_art)

                        # 2) Explicit GPM_LGZ_SCREEN_ALIGNER=auto hits the exact same minimap2 cache key.
                        _dest_auto, rows_auto, _ids_auto, tasks_auto = run_collect(
                            "auto", {"GPM_LGZ_SCREEN_ALIGNER": "auto", "GPM_LGZ_MM2_SCREEN_MIN_BP": None}
                        )
                        self.assertEqual(tasks_auto[0]["cache_key"], tasks_def[0]["cache_key"])
                        self.assertEqual(rows_auto, rows_def)

                        # 3) Forced GPM_LGZ_SCREEN_ALIGNER=minimap2 with high min_bp normalizes min_bp=0 and hits cache.
                        _dest_forced, rows_forced, _ids_forced, tasks_forced = run_collect(
                            "forced-mm2",
                            {"GPM_LGZ_SCREEN_ALIGNER": "minimap2", "GPM_LGZ_MM2_SCREEN_MIN_BP": "999999999"},
                        )
                        self.assertEqual(tasks_forced[0]["cache_key"], tasks_def[0]["cache_key"])
                        self.assertEqual(rows_forced, rows_def)

                        # 4) Explicit GPM_LGZ_SCREEN_ALIGNER=nucmer cleanly runs real nucmer with distinct provenance.
                        dest_nuc, rows_nuc, _ids_nuc, tasks_nuc = run_collect(
                            "nucmer", {"GPM_LGZ_SCREEN_ALIGNER": "nucmer", "GPM_LGZ_MM2_SCREEN_MIN_BP": None}
                        )
                        self.assertEqual(tasks_nuc[0]["effective_scope"], "gap-screen")
                        self.assertNotEqual(tasks_nuc[0]["cache_key"], tasks_def[0]["cache_key"])
                        wrapper_nuc = next((dest_nuc / "mummer/by_chr").iterdir())
                        cp_nuc = json.loads((wrapper_nuc / "cache.json").read_text(encoding="utf-8"))
                        self.assertNotIn("screen_aligner_v2", cp_nuc["fingerprint_payload"])
                        nucmer_cmd_nuc = (wrapper_nuc / "nucmer.command.txt").read_text(encoding="utf-8")
                        self.assertNotIn("skipped: screen_aligner=minimap2_v2", nucmer_cmd_nuc)
                        self.assertIn("--maxmatch", nucmer_cmd_nuc)

                        # 5) Exact coordinate/orientation/record equivalence between real minimap2 and real nucmer.
                        def coords_signature(rows):
                            return sorted(
                                (
                                    row["ref_record"],
                                    row["orientation"],
                                    int(row["ref_min"]),
                                    int(row["ref_max"]),
                                    int(row["query_min"]),
                                    int(row["query_max"]),
                                )
                                for row in rows
                            )

                        sig_mm2 = coords_signature(rows_def)
                        sig_nuc = coords_signature(rows_nuc)
                        self.assertEqual(len(sig_mm2), 4)
                        self.assertEqual(sig_mm2, sig_nuc)
                        self.assertEqual({row["ref_record"] for row in rows_def}, {"donor_fwd", "donor_rev"})
                        self.assertTrue(all(float(row["identity"]) >= 0.999 for row in rows_def))

                        if stage == "step1":
                            gaps = engine.gap_objects("Chr01", "q0", query_seq)
                            cands_mm2, _ = step1_engine.build_step1_candidates(
                                gaps, rows_def, members_by_record, donor_records
                            )
                            cands_nuc, _ = step1_engine.build_step1_candidates(
                                gaps, rows_nuc, members_by_record, donor_records
                            )
                            def cand_sig(cands):
                                return sorted(
                                    (c["source_contig"], c["orientation"], c["patch_start"], c["patch_end"], c["outcome"])
                                    for c in cands
                                )
                            self.assertEqual(cand_sig(cands_mm2), cand_sig(cands_nuc))
                            self.assertEqual(len(cands_mm2), 2)
                            self.assertTrue(all(c["outcome"] == "candidate" for c in cands_mm2))


if __name__ == "__main__":
    unittest.main()
