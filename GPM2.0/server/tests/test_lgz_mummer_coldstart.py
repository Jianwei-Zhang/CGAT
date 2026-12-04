"""Adaptive admission and local procfs regressions; no scheduler or native tools needed."""
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
from queue import Queue
import shutil
import subprocess
import sys
import tempfile
from threading import Event
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from server.tools.lgz_core import job_headroom as meter
from server.tools.lgz_core.mummer_controller import Controller
from server.tools.lgz_core.mummer_policy import G, GIANT, Policy, Task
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
        self.assertEqual(p.width, 9)
        fill(120)
        self.assertEqual(len(active), 8)  # Width is not a license for a ninth blind probe.
        for i in range(48):
            t, *_ = active.pop(0)
            c.observe(t.key, t.base, peak)
            fill(120)
            if i in (2, 3):
                self.assertEqual(len(active), 8 if i == 2 else 9)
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
        for s in (sample(16), sample(24), sample(48), sample(cls=meter.ProcSample),
                  sample()._replace(host=60 * G), sample()._replace(bound=60 * G)):
            p = Policy(s, 64, GIANT, s.limit // 10)
            t = task(0)
            self.assertEqual(p.width, 2)
            self.assertGreaterEqual(p.prices(t)[1], max(8 * t.base, s.limit // 5))
            self.assertFalse(p.fits(t, [row(task(1))], 0))
            self.assertFalse(p.fits(t, [], 0, s.limit - p.b0 - p.reserve))

    def test_small_wide_ramp_tail_giant_freeze_and_pressure(self):
        p = Policy(sample(112, meter.AdmissionSample), 64, 1 << 26, 32 * G)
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
