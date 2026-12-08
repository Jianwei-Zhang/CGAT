"""Replay completed peaks and recorded envelopes; no genome-scale allocations."""

import csv
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

from server.tools.lgz_core import job_headroom as meter, repair_mummer as engine
from server.tools.lgz_core import mummer_attempt as life, mummer_controller as controller
from server.tools.lgz_core.mummer_policy import G, GIANT, Policy, Task, p90

FIX = Path(__file__).with_name("fixtures") / "adaptive_mummer"


def sample(at=0, own=272 * G, limit=320 * G, bound=None, host=400 * G, events=0):
    return meter.FastSample(at, limit, own, own if bound is None else bound, host, events, "/job")


def task(i=0, size=1 << 24, q=685839105, chrom="1B"):
    return Task(
        str(i), ("full", "recipe", chrom, size.bit_length()), size, engine.MemoryGate.base(size, q), i
    )


def row(t, r=0, h=0, c=0):
    return (t, r, h, c)


class Replay(unittest.TestCase):
    def setUp(self):
        self.p = Policy(sample(), 64, GIANT, 32 * G)

    def test_wheat_412_held_out_and_width(self):
        p = self.p
        peaks = []
        with (FIX / "wheat.tsv").open() as f:
            for rec in csv.DictReader(f, delimiter="\t"):
                i, size, peak = map(int, rec.values())
                t = task(i, size)
                peak0 = p.stats(t).high
                peaks.append(peak)
                p.stats(t).observe(t.key, t.base, peak)
        self.assertEqual((len(peaks), i), (412, 228))
        self.assertEqual(round(p90(peaks) / G, 2), 4.56)
        self.assertEqual(round(p.stats(t).high / G, 2), 65.72)
        self.assertLess(peak0, peak)
        p.stats(t).observe(t.key, t.base, peak)
        self.assertLessEqual(len(p.stats(t).rows), 128)
        active = []
        n = 0
        for at in range(0, 1800, 2):
            p.tick(sample(at), active, True)
            while True:
                candidate = task(1000 + n, t.size)
                if not p.fits(candidate, active, at):
                    break
                active.append(row(candidate))
                n += 1
        self.assertTrue(12 <= len(active) <= 24, (len(active), p.prices(t)))
        print("wheat replay width", len(active), "with #228 retained, vs 5 logged natives")

    def test_one_two_three_correlated_spikes(self):
        for count in (1, 2, 3):
            p = Policy(sample(), 64, GIANT, 32 * G)
            tasks = [task(i) for i in range(3)]
            t = tasks[0]
            c = p.stats(t)
            for i in range(32):
                c.observe(str(i), t.base, 4 * G)
            c.danger(t.base, 65 * G)
            price, upper = p.prices(t)
            active = [
                row(a, price + max(2 * G, price // 2) if n < count else G, price + 4 * G, 0)
                for n, a in enumerate(tasks)
            ]
            p.tick(sample(2), active, True)
            self.assertEqual(c.frozen, count >= 2)
            if count >= 2:
                self.assertEqual(p.prices(t), (upper, upper))

    def test_maize_epoch_replay_and_delayed_surge(self):
        d = json.loads((FIX / "maize.json").read_text())
        self.assertEqual(max(n for n, _ in d["epochs"]), 39)
        for reverse in (False, True):
            p = Policy(sample(), 64, d["tail"], 32 * G)
            tasks = [task(i, size, d["queries"]["chr2"], "chr2") for i, size in enumerate(d["sizes"])]
            giants = [t for t in tasks if t.size >= GIANT][:13]
            ordinary = [t for t in tasks if t.size < p.tail]
            self.assertEqual(len(giants), 13)
            items = [*giants, *ordinary[:40]]
            active = []
            if reverse:
                items.reverse()
            for n, (_, line) in enumerate(d["epochs"]):
                head = float(re.search(r"job_avail_gib=([.\d]+)", line)[1])
                s = sample(30 * n, int(head * G))
                p.tick(s, active, True)
                for t in items:
                    if t not in [a for a, *_ in active] and p.fits(t, active, s.at):
                        active.append(row(t))
                self.assertLessEqual(sum(t.size >= GIANT for t, *_ in active), 2)
                self.assertLess(len(active), 64)
            p = Policy(sample(), 64, d["tail"], 32 * G)
            a = ordinary[0]
            g = giants[0]
            high = int(a.base * 18.24)
            gh = int(g.base * 10.65)
            p.tick(sample(1200), [row(g, G, gh), row(a, 2 * G, high)], True)
            before = p.prices(a)
            p.tick(sample(1800), [row(g, 0, gh), row(a, 0, high)], True)
            self.assertGreaterEqual(p.prices(a)[1], before[1])
            self.assertGreaterEqual(p.prices(g)[0], 16 * g.base)

    def test_cold_pilots_light_tails_and_alternating_repeats(self):
        p = self.p
        p.tail = 1 << 22
        t = task(size=p.tail, q=10000)
        p.width = 20
        self.assertFalse(p.fits(t, [row(t)], 0))
        c = p.stats(t)
        c.observe("absent", t.base, 0)
        self.assertFalse(c.rows)
        for i in range(32):
            c.observe(str(i), t.base, G if i % 2 else 2 * G)
        self.assertTrue(p.fits(t, [row(t), row(t)], 0))
        p.last_tail = 0
        self.assertTrue(p.fits(t, [row(t)] * 2, 0))  # verified measured tails need no stagger
        p.sample = sample(bound=90 * G)  # insufficient verified probe room after reserve
        self.assertFalse(p.fits(t, [row(t)] * 2, 0))
        p.sample = sample()
        self.assertEqual(c.high, 2 * G)
        young = task(size=t.size, chrom="unseen")
        self.assertFalse(p.stats(young).rows)
        self.assertGreaterEqual(p.prices(young)[0], p.sample.limit // 3)
        for i in range(200):
            c.observe("new" + str(i), t.base, G)
        self.assertEqual((len(c.rows), c.high), (128, 2 * G))

    def test_shared_pressure_brakes_not_alarm_sharp_surge_halves_once(self):
        p = self.p
        p.width = 16
        p.tick(sample(2, bound=10 * G), [], True)
        self.assertEqual(p.width, 8)
        self.assertFalse(p.alarm)
        p.tick(sample(4, bound=10 * G), [], True)
        self.assertEqual(p.width, 8)
        p.tick(sample(6, own=30 * G), [], True)
        self.assertTrue(p.alarm)
        self.assertEqual(p.width, 8)
        self.assertFalse(p.fits(task(), [], 11))


class MeterTests(unittest.TestCase):
    def fake_tree(self, tmp, v2, subroot=False):
        proc = tmp / "proc"
        (proc / "self").mkdir(parents=True)
        mount = tmp / "cg"
        name = "container_12_rg0_e01"
        root = "/batch" if subroot else "/"
        owner = mount / ("" if subroot else "batch") / name
        owner.mkdir(parents=True)
        member = "/batch/" + name
        ctrl = "" if v2 else "memory"
        fs = "cgroup2 rw rw" if v2 else "cgroup rw rw,memory"
        (proc / "self/cgroup").write_text(f"2:{ctrl}:{member}\n")
        (proc / "self/mountinfo").write_text(f"1 0 0:1 {root} {mount} rw - {fs}\n")
        for p in {mount, owner.parent, owner}:
            for n, v in (
                {
                    "memory.max": 40 * G,
                    "memory.current": 3 * G,
                    "memory.swap.current": 0,
                    "memory.events": "max 1\noom 0\noom_kill 0",
                }
                if v2
                else {
                    "memory.limit_in_bytes": 40 * G,
                    "memory.usage_in_bytes": 3 * G,
                    "memory.memsw.limit_in_bytes": 42 * G,
                    "memory.memsw.usage_in_bytes": 7 * G,
                    "memory.failcnt": 2,
                }
            ).items():
                (p / n).write_text(str(v))
        return proc, owner

    def test_v1_memsw_v2_mount_root_shared_wrong_container_and_staleness(self):
        grant = (40 * G, "donau", 40 * G)
        for v2 in (True, False):
            for sub in (True, False):
                with tempfile.TemporaryDirectory() as td:
                    proc, owner = self.fake_tree(Path(td), v2, sub)
                    (owner.parent / ("memory.current" if v2 else "memory.usage_in_bytes")).write_text(
                        str(39 * G)
                    )
                    s = meter.fast_job_sample(grant, proc=proc)
                    self.assertEqual(s.own, (37 if v2 else 35) * G)
                    self.assertEqual(s.bound, G)
                    self.assertIsNone(meter.fast_job_sample(grant, proc=proc, clock=iter([0, 5]).__next__))
                    self.assertIsNone(meter.fast_job_sample((G, "launcher", 40 * G), proc=proc))
                    self.assertIsNone(meter.fast_job_sample((G, "donau", 5 * G), proc=proc))
                    (proc / "self/cgroup").write_text("0::/user.slice/12")
                    self.assertIsNone(meter.fast_job_sample(grant, proc=proc))

    def test_bad_uid_node_and_timeout(self):
        job = dict(
            jobId=12,
            state="RUNNING",
            taskExecNodesCount=1,
            taskExecNodes="node",
            user="me",
            resGroups=[dict(resAlloc={"cpu": 8, "mem": 40960}, resLimit={"mem": 40960})],
        )
        with tempfile.TemporaryDirectory() as td:
            proc, _ = self.fake_tree(Path(td), False)
            for host, user in [("other", "me"), ("node", "other")]:
                with self.assertRaises(ValueError):
                    meter.resources.checked_job_allocation(job, proc=proc, host=host, user=user)
        with (
            patch.object(meter.resources, "_donau_job_id", return_value="12"),
            patch.object(meter.subprocess, "check_output", side_effect=subprocess.TimeoutExpired("djob", 5)),
            patch.dict(os.environ, {"GPM_JOB_MEMORY_PROBE": ""}),
        ):
            self.assertIsNone(meter._scheduler_sample()[0])


class Lifecycle(unittest.TestCase):
    def gate(self):
        now = time.monotonic()
        legacy = engine.MemoryGate(
            Mock(), 8, [1 << 22, 1 << 24], meter.Sample(272 * G, "donau", 400 * G, 272 * G, "donau", 320 * G)
        )
        with patch.object(threading.Thread, "start"):
            return controller.Controller(
                legacy, threading.Event(), "adaptive", (272 * G, "donau", 320 * G), sample(now), 32 * G
            )

    def test_two_retries_one_public_future_heavy_solo_and_pending_cancel(self):
        for cancel in (False, True):
            g = self.gate()
            t = task(1)
            other = task(2, chrom="other")
            outcomes = iter([life.PreemptedForMemory(), life.PreemptedForMemory(), 17])
            n = 0

            def execute():
                x = next(outcomes)
                if isinstance(x, Exception):
                    raise x
                return x

            f = g.submit_task(t.size, 10000, execute, (), t.key, t.cohort)
            w = g.pending[0]
            with patch.object(
                f, "set_running_or_notify_cancel", wraps=f.set_running_or_notify_cancel
            ) as mark:
                while not f.done():
                    now = max(time.monotonic(), w.task.after)
                    # Advance the same two post-exit observations required of
                    # a real retry, not just its time-based backoff deadline.
                    if n:
                        for at in (now - 1, now):
                            with patch.object(controller.time, 'monotonic', return_value=at), \
                                    patch.object(meter, 'fast_job_sample', return_value=sample(at)):
                                g.grant_at = at
                                g._epoch()
                    with g.lock:
                        g._dispatch(now)
                    fn, *args = g.legacy.pool.submit.call_args.args
                    fn(*args)
                    n += 1
                    if n == 1 and cancel:
                        self.assertFalse(f.cancel())
                        g.cancel.set()
                        g.loss = True
                        g._loop()
                        break
                    if n == 2:
                        self.assertTrue(w.task.heavy)
                        self.assertEqual(w.task.evictions, 2)
                        g.submit_task(other.size, 10000, lambda: 0, (), other.key, other.cohort)
                    self.assertLessEqual(n, 3)
                self.assertEqual(mark.call_count, 1)
            if cancel:
                self.assertRaisesRegex(RuntimeError, "cancelled", f.result)
            else:
                self.assertEqual(f.result(), 17)
                self.assertEqual(n, 3)
                self.assertFalse(g.failure)

    def test_healthy_exit_refills_mid_poll_but_pressure_exit_waits(self):
        for exit_kind in ('ordinary', 'braked', 'eviction', 'completed-retry'):
            with self.subTest(exit_kind=exit_kind):
                g = self.gate()
                g.policy.width = 1
                def first():
                    if exit_kind == 'eviction':
                        raise life.PreemptedForMemory()
                for i, fn in enumerate((first, lambda: 2)):
                    t = task(i)
                    g.submit_task(1, 1, fn, (), t.key, t.cohort)
                origin = g.sample.at
                clock = [origin]
                starts = []
                def wait(_timeout):
                    starts.append(g.legacy.pool.submit.call_count)
                    if len(starts) == 1:
                        clock[0] = origin + 1  # completion between two meter polls
                        a = next(iter(g.active.values()))
                        if exit_kind == 'braked':
                            g.policy.braked = True
                        elif exit_kind == 'eviction':
                            g.victim, g.relief = a, g.sample.own-G
                        elif exit_kind == 'completed-retry':
                            a.task.evictions = 1  # relief already cleared, task now succeeds
                        fn, *args = g.legacy.pool.submit.call_args.args
                        fn(*args)
                    elif len(starts) == 2:
                        clock[0] = origin + 2
                    elif len(starts) == 3:
                        clock[0] = origin + 4
                    else:
                        g.stop.set()
                with patch.object(controller.time, 'monotonic', side_effect=lambda: clock[0]), \
                        patch.object(controller, 'bounded_read', side_effect=lambda read: read()), \
                        patch.object(meter, 'fast_job_sample', side_effect=lambda *a, **k: sample(clock[0])), \
                        patch.object(g.wake, 'wait', side_effect=wait):
                    g._loop()
                self.assertIsNone(g.failure)
                # Initial dispatch, healthy-exit wake, first poll, second poll.
                self.assertEqual(starts, [1,2,2,2] if exit_kind=='ordinary' else [1,1,1,2])

    def test_controller_consumes_native_saturation_once_at_poll(self):
        g = self.gate()
        g.policy.width = 2
        for i in range(3):
            t = task(i)
            g.submit_task(1, 1, lambda: None, (), t.key, t.cohort)
        g._dispatch(g.sample.at)
        self.assertTrue(g.saturated_epoch)
        for call in g.legacy.pool.submit.call_args_list:
            fn, *args = call.args
            fn(*args)
        self.assertFalse(g.active)
        start = g.sample.at
        for offset, expected_epoch in [(30,30),(32,32)]:
            at = start + offset
            with patch.object(controller.time,'monotonic',return_value=at), \
                    patch.object(controller,'bounded_read',side_effect=lambda read: read()), \
                    patch.object(meter,'fast_job_sample',return_value=sample(at)):
                g.grant_at = at
                g._epoch()
            self.assertEqual(g.policy.width,4)
            self.assertFalse(g.saturated_epoch)
            self.assertEqual(g.policy.epoch,start+expected_epoch)

    def test_identity_cleanup_and_non_preemptible_commit(self):
        g = self.gate()
        a = life.Attempt(g, task())
        a.task.generation = 1
        with tempfile.TemporaryDirectory() as td:
            p = a.scratch(Path(td), "p")
            p.rename(p.with_name("old"))
            p.mkdir()
            self.assertRaisesRegex(RuntimeError, "identity changed", a.cleanup)
            self.assertTrue(p.is_dir())
        a.commit()
        self.assertEqual(a.phase, "committing")
        a.requested = True
        self.assertRaises(RuntimeError, a.commit)

    def test_zero_reclaim_and_shared_pressure_never_signal_new_victim(self):
        g = self.gate()
        g.policy.alarm = True
        g.relief = 40 * G
        g.samples_since_exit = 2
        with (
            patch.object(meter, "fast_job_sample", return_value=sample(time.monotonic(), 30 * G)),
            patch.object(g, "_request") as kill,
        ):
            g._epoch()
            kill.assert_not_called()
            self.assertTrue(g.drain_only)
        self.assertRaisesRegex(RuntimeError, "no verified reclaim", g._dispatch, time.monotonic())

    def test_post_exit_relief_uses_live_own_not_stale_scheduler_bound(self):
        g = self.gate()
        g.relief = 30 * G
        g.samples_since_exit = 2
        fresh = sample(time.monotonic(), own=36 * G, bound=30 * G)
        with patch.object(meter, 'fast_job_sample', return_value=fresh):
            g._epoch()
        self.assertIsNone(g.relief)
        self.assertFalse(g.drain_only)
        g.sample = meter.ProcSample(*fresh)
        with patch.object(meter, 'fast_job_sample', return_value=g.sample), patch.object(g, '_request') as signal:
            g.policy.alarm = True
            g._epoch()
            signal.assert_not_called()

    def test_single_outstanding_victim_ranking_stage_rollover_and_sole(self):
        g = self.gate()
        at = time.monotonic()
        pipes = []
        try:
            for i in range(3):
                a = life.Attempt(g, task(i))
                r, w = os.pipe()
                pipes.extend([r, w])
                a.phase = "building"
                a.group = 1234 + i
                a.pipe = w
                a.rss = a.private = (4 + i) * G
                g.active[i] = a
            g.active[0].private = 80 * G
            g.active[2].phase = "committing"
            self.assertTrue(g._request(sample(at), at))
            self.assertIs(g.victim, g.active[1])
            self.assertEqual(os.read(pipes[2], 1), b"E")
            with (
                patch.object(meter, "fast_job_sample", return_value=sample(at, 15 * G)),
                patch.object(g, "_request") as kill,
            ):
                g._epoch()
                kill.assert_not_called()
            g.victim = None
            g.active[1].phase = "reaping"
            self.assertFalse(g._request(sample(at), at))
        finally:
            for fd in pipes:
                os.close(fd)

    def test_stale_and_changed_group_generation(self):
        g = self.gate()
        a = life.Attempt(g, task())
        a.group = 1234
        a.pipe = 7
        a.phase = "building"
        g.active[0] = a

        def rollover(*args, **kw):
            a.serial += 1
            a.group = 1234
            return (5 * G, 8 * G, 4 * G)

        with (
            patch.object(meter, "fast_job_sample", return_value=sample(time.monotonic())),
            patch.object(controller.mummer_rss, "group_memory", side_effect=rollover),
        ):
            g._epoch()
        self.assertEqual((a.rss, a.peak), (0, 0))
        with patch.object(meter, "fast_job_sample", return_value=sample(time.monotonic() - 5)):
            g._epoch()
        self.assertTrue(g.loss)

    def test_no_fit_sole_explicit_grant_diagnostic(self):
        for now in (250.0, time.monotonic()):
            g = self.gate()
            g.policy.sample = g.sample = sample(now)
            t = task(size=3 * G)
            f = g.submit_task(t.size, 10000, lambda: 0, (), t.key, t.cohort)
            g.pending[0].queued = now - 301
            self.assertRaisesRegex(RuntimeError, "no fit: key", g._dispatch, now)
            self.assertFalse(f.running())
            self.assertFalse(g.victim)

    def test_transient_alarm_cooldown_waits_before_no_fit(self):
        now = time.monotonic()
        g = self.gate()
        g.policy.sample = g.sample = sample(now)
        g.samples_since_exit = 2
        g.policy.alarm = True
        t = task(size=200 * (1 << 20))
        f = g.submit_task(t.size, 10000, lambda: 0, (), t.key, ("mm2_screen", 0, 0, "chr1"), base=2 * G)
        g.pending[0].queued = now - 301
        # Within the 60s cooldown grace window, active==0 during alarm must NOT raise no-fit.
        g._dispatch(now)
        self.assertIsNotNone(g.idle_since)
        g.policy.sample = g.sample = sample(now + 45)
        g._dispatch(now + 45)
        self.assertFalse(f.running())
        # Once alarm stays stuck beyond 60s with active==0, fail closed cleanly.
        g.policy.sample = g.sample = sample(now + 62)
        self.assertRaisesRegex(RuntimeError, "no fit: key", g._dispatch, now + 62)

    def test_real_subreaper_term_resistant_descendant(self):
        g = self.gate()
        a = life.Attempt(g, task())
        old = life.Attempt(g, task(-1))
        old.phase = "building"
        old.group = 1234
        old.pipe = -1
        old.rss = G
        g.active = {0: a, -1: old}
        error = []
        with tempfile.TemporaryDirectory() as td:
            p = Path(td)
            ready = p / "ready"
            os.mkfifo(ready)
            path = a.scratch(p, "part")
            cmd = [
                sys.executable,
                "-c",
                'import os,signal,time,sys; signal.signal(signal.SIGTERM,signal.SIG_IGN); child=os.fork(); f=open(sys.argv[1],"w") if not child else None; print(os.getpid(),file=f,flush=True) if f else None; time.sleep(20)',
                str(ready),
            ]

            def run():
                try:
                    a.execute(cmd, path, subprocess.DEVNULL, subprocess.DEVNULL, g.cancel)
                except BaseException as e:
                    error.append(e)

            th = threading.Thread(target=run)
            th.start()
            with ready.open() as f:
                child = int(f.readline())
            with g.lock:
                a.rss = a.private = 3 * G
                self.assertTrue(g._request(sample(time.monotonic()), time.monotonic()))
            th.join(10)
            self.assertFalse(th.is_alive())
            self.assertIsInstance(error[0], life.PreemptedForMemory)
            self.assertFalse(Path(f"/proc/{child}").exists())
            a.cleanup()
            self.assertFalse(path.exists())

    def test_nonzero_and_natural_exit_not_typed_private(self):
        g = self.gate()
        a = life.Attempt(g, task())
        with tempfile.TemporaryDirectory() as td:
            for status in (0, 9, 130):
                code, _ = a.execute(
                    [sys.executable, "-c", f"raise SystemExit({status})"],
                    td,
                    subprocess.DEVNULL,
                    subprocess.DEVNULL,
                    g.cancel,
                )
                self.assertEqual(code, status)
                self.assertIsNone(a.group)
                self.assertIsNone(a.pipe)

    def test_fast_loop_does_not_wait_for_scheduler(self):
        g = self.gate()
        entered = threading.Event()
        release = threading.Event()
        g.grant_at = time.monotonic() - 31

        def slow(**kwargs):
            entered.set()
            release.wait(5)
            return None, "scheduler_unavailable", None

        try:
            with (
                patch.object(meter, "scheduler_headroom", side_effect=slow),
                patch.object(meter, "fast_job_sample", return_value=sample(time.monotonic())),
            ):
                g._epoch()
                self.assertTrue(entered.wait(1))
                self.assertFalse(g.loss)
                self.assertTrue(g.grant_busy)
        finally:
            release.set()


class Equivalence(unittest.TestCase):
    def test_serial_legacy_shadow_adaptive_full_screen_hits_and_rebuild(self):
        from server.tests.test_grt_mummer_parallel import MummerParallelTests
        import shutil

        fixture = MummerParallelTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        root = fixture.server
        parts = [[fixture.records[0]]]
        query = fixture.query
        qbp = len(query)
        inputs = engine.prepare_mummer_inputs(root, parts, None)
        results = {}
        fds = len(os.listdir("/proc/self/fd"))
        for mode in ("serial", "legacy", "shadow", "adaptive"):
            with ExitStack() as stack:
                pool = stack.enter_context(ThreadPoolExecutor(max_workers=2))
                cancel = threading.Event()
                stack.enter_context(
                    patch.dict(os.environ, GPM_MUMMER_GATE_MODE="legacy" if mode == "serial" else mode)
                )
                stack.enter_context(
                    patch.object(meter, "fast_job_sample", side_effect=lambda _: sample(time.monotonic()))
                )
                stack.enter_context(patch.object(controller.Controller, "POLL_SECONDS", 0.03))
                g = engine.configured_gate(
                    pool,
                    2,
                    [len(parts[0][0][1])],
                    meter.Sample(272 * G, "donau", 400 * G, 272 * G, "donau", 320 * G),
                    cancel,
                    stack,
                )
                e = engine.MummerExecution({}, parts, [], inputs, pool, 2, cancel, gate=g)
                for kind in ("full", "screen"):
                    tmp = root / kind
                    tmp.mkdir(exist_ok=True)
                    name = "Chr01" if kind == "full" else "screen_1"
                    data = engine.fasta_bytes([(name, query)])
                    (tmp / "query.fa").write_bytes(data)
                    sha = engine.sha256_bytes(data)
                    args = (root, tmp, "step1", "Chr01", 1, 1, parts[0], sha)
                    rest = (fixture.members, fixture.lengths, fixture.tools, cancel, inputs[1], e)
                    if kind == "full":
                        fn = engine.cached_mummer_partition
                        args += (qbp, "correction", *rest)
                    else:
                        fn = engine.cached_mummer_screen_partition
                        args += ({name: {"start": 1, "end": qbp}}, *rest)

                    def submit():
                        return (
                            fn(*args)
                            if mode == "serial"
                            else e.submit_part(
                                1, qbp, fn, *args, kind=kind, query_digest=sha, tools=fixture.tools
                            ).result(timeout=10)
                        )

                    path, hit, *_ = submit()
                    self.assertFalse(hit)
                    digests = (path.name, (path / "result.coords").read_bytes())
                    results.setdefault(kind, digests)
                    self.assertEqual(digests, results[kind])
                    self.assertTrue(submit()[1])
                    if mode == "adaptive":
                        (path / "result.coords").write_text("corrupt")
                        # Probe corruption with the same builder in isolation: an adaptive
                        # worker failure would correctly cancel the entire live collection.
                        with self.assertRaisesRegex(SystemExit, "invalid immutable"):
                            fn(*args)
                        self.assertEqual((path / "result.coords").read_bytes(), b"corrupt")
                        path.rename(root / ("quarantined-" + kind))
                        self.assertFalse(submit()[1])
                        self.assertEqual((path / "result.coords").read_bytes(), digests[1])
                        self.assertEqual(
                            sum(len(c.rows) for c in g.policy.cohorts.values()),
                            len(results) if kind == "screen" else 1,
                        )
                    shutil.rmtree(path)
                    self.assertEqual([p.name for p in tmp.iterdir()], ["query.fa"])
                    self.assertFalse(e.cache_lock(path).locked())
        self.assertEqual(len(os.listdir("/proc/self/fd")), fds)


class BoundaryRaces(unittest.TestCase):
    def test_cache_commit_barrier_before_and_after_rename(self):
        # No lease exists between native completion and publication. Both the
        # cache validator and atomic rename remain under the same numerical lock.
        g = Lifecycle().gate()
        a = life.Attempt(g, task(2))
        a.task.generation = 1
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            path = a.scratch(root, "part")
            (path / "result.coords").write_text("sealed")
            entered = threading.Event()
            resume = threading.Event()
            done = threading.Event()
            g.active[2] = a

            def publisher():
                a.commit()
                entered.set()
                resume.wait(3)
                os.replace(path, root / "cache")
                done.set()

            thread = threading.Thread(target=publisher)
            thread.start()
            try:
                self.assertTrue(entered.wait(2))
                self.assertFalse(g._request(sample(), 0))
                self.assertFalse((root / "cache").exists())
                resume.set()
                self.assertTrue(done.wait(2))
                self.assertFalse(g._request(sample(), 0))
                self.assertEqual((root / "cache/result.coords").read_text(), "sealed")
            finally:
                resume.set()
                thread.join()

    def test_lease_before_registration_is_not_a_victim(self):
        g = Lifecycle().gate()
        a = life.Attempt(g, task(1))
        g.active[1] = a
        entered = threading.Event()
        resume = threading.Event()
        popen = subprocess.Popen

        def before_registration(*args, **kw):
            process = popen(*args, **kw)
            entered.set()
            resume.wait(3)
            return process

        with (
            tempfile.TemporaryDirectory() as td,
            ThreadPoolExecutor(1) as pool,
            patch.object(life.subprocess, "Popen", side_effect=before_registration),
        ):
            f = pool.submit(
                a.execute,
                [sys.executable, "-c", "pass"],
                td,
                subprocess.DEVNULL,
                subprocess.DEVNULL,
                g.cancel,
            )
            try:
                self.assertTrue(entered.wait(2))
                self.assertIsNone(a.pipe)
                self.assertFalse(g._request(sample(), 0))
            finally:
                resume.set()
            self.assertEqual(f.result(timeout=3)[0], 0)
            self.assertIsNone(a.pipe)

    def test_genuine_exit_wins_matching_private_request(self):
        # The native catches TERM and decides its own exit status. A concurrent
        # private request must not manufacture a memory retry for 0 or 9.
        g = Lifecycle().gate()
        a = life.Attempt(g, task())
        with tempfile.TemporaryDirectory() as td, ThreadPoolExecutor(1) as pool:
            for status in (0, 9):
                fifo = Path(td) / f"ready{status}"
                os.mkfifo(fifo)
                code = 'import signal,sys,time; signal.signal(signal.SIGTERM,lambda *_:sys.exit(int(sys.argv[2]))); open(sys.argv[1],"w").write("ready"); time.sleep(5)'
                f = pool.submit(
                    a.execute,
                    [sys.executable, "-c", code, str(fifo), str(status)],
                    td,
                    subprocess.DEVNULL,
                    subprocess.DEVNULL,
                    g.cancel,
                )
                with fifo.open() as reader:
                    self.assertEqual(reader.read(), "ready")
                with g.lock:
                    a.requested = True
                    os.write(a.pipe, b"E")
                self.assertEqual(f.result(timeout=3)[0], status)
                self.assertIsNone(a.group)

    def test_unverified_reap_preserves_scratch_no_retry(self):
        g = Lifecycle().gate()
        a = life.Attempt(g, task())
        with tempfile.TemporaryDirectory() as td:
            p = a.scratch(Path(td), "part")
            a.group = 1234
            self.assertRaisesRegex(RuntimeError, "unverified", a.cleanup)
            self.assertTrue(p.exists())
            a.group = None
            g.cancel.set()
            self.assertRaisesRegex(RuntimeError, "cancelled", a.commit)

    def test_drained_fallback_and_unverifiable_retry(self):
        g = Lifecycle().gate()
        t = task()
        f = g.submit_task(t.size, 10000, lambda: 7, (), t.key, t.cohort)
        work = g.pending.pop()
        from concurrent.futures import Future

        completed = Future()
        completed.set_result(7)
        g.legacy.submit = Mock(return_value=completed)
        g._legacy_transfer(work)
        self.assertEqual(f.result(), 7)
        g.legacy.submit.assert_called_once()
        f = g.submit_task(t.size, 10000, lambda: 7, (), t.key, t.cohort)
        work = g.pending.pop()
        work.task.evictions = 1
        g._legacy_transfer(work)
        self.assertRaisesRegex(RuntimeError, "capability lost", f.result)
        g.legacy.submit.assert_called_once()

    def test_controller_read_deadline_no_late_signal(self):
        entered = threading.Event()
        release = threading.Event()

        def slow():
            entered.set()
            release.wait(3)
            return sample()

        try:
            self.assertIsNone(controller.bounded_read(slow, timeout=0.05))
            self.assertTrue(entered.is_set())
        finally:
            release.set()


class Controls(unittest.TestCase):
    def test_mishima_tail_and_small_genome_ramp(self):
        for is_tail in (False, True):
            t = task(size=2 << 20, q=10000)
            p = Policy(sample(), 24, t.size if is_tail else GIANT, 32 * G)
            for i in range(32):
                p.stats(t).observe(str(i), t.base, G // 4)
            active = []
            for at in range(0, 1000, 2):
                previous = p.width
                p.tick(sample(at), active, True)
                self.assertLessEqual(p.width, previous + max(2, (previous + 3) // 4))
                while p.fits(t, active, at):
                    active.append(row(t))
                    if is_tail:
                        p.last_tail = at
            self.assertEqual(len(active), 24)

    def test_three_distinct_giant_successes_not_three_ticks_or_cache_hits(self):
        p = Policy(sample(), 64, 2 * GIANT, 32 * G)
        p.width = 10
        a = task(size=GIANT, q=1)
        b = task(2, size=GIANT, q=1)
        c = task(3, size=GIANT, q=1, chrom="other")
        for _ in range(8):
            p.stats(a).observe("same", a.base, 4 * G)
        self.assertFalse(p.fits(b, [row(a)], 0))
        self.assertTrue(p.fits(c, [row(a)], 0))
        for i in (1, 2):
            p.stats(a).observe(str(i), a.base, 4 * G)
        self.assertTrue(p.fits(b, [row(a)], 0))
        self.assertFalse(p.fits(c, [row(a), row(b)], 0))

    def test_price_tokens_global_and_no_plateau_credit(self):
        p = Policy(sample(), 64, GIANT, 32 * G)
        p.width = 32
        tasks = [task(i, chrom=f"q{i % 3}") for i in range(16)]
        for t in tasks[:3]:
            c = p.stats(t)
            for n in range(32):
                c.observe(str(n), t.base, 4 * G)
            c.danger(t.base, 64 * G)
        active = [row(t, G, 0, 0) for t in tasks]
        prices = [p.prices(t) for t in tasks]
        reservation = sum(x for x, y in prices) + sum(sorted((y - x for x, y in prices), reverse=True)[:2])
        floor = 32 * G
        p.tick(sample(1800, bound=reservation + floor), active, True)
        self.assertTrue(p.fits_io(0, active, 1800))
        p.tick(sample(3600, bound=reservation + floor - 1), active, True)
        self.assertFalse(p.fits_io(0, active, 3600))

    def test_sustained_critical_sole_is_resource_failure_not_eviction(self):
        g = Lifecycle().gate()
        a = life.Attempt(g, task())
        a.phase = "building"
        a.peak = 80 * G
        g.active[1] = a
        g.critical_since = time.monotonic() - 31
        with (
            patch.object(meter, "fast_job_sample", return_value=sample(time.monotonic(), 12 * G)),
            patch.object(g, "_request") as kill,
        ):
            self.assertRaisesRegex(RuntimeError, "sustained critical", g._epoch)
            kill.assert_not_called()

    def test_frozen_six_cohort_tail_drain_scales_within_job_reserve(self):
        s0 = meter.JobProcSample(0, 160 * G, 159 * G, 159 * G, 300 * G, 0, "/job")
        p = Policy(s0, 32, 24_431_995, 24 * G)
        p.b0 = int(0.69 * G)
        p.width = 4
        p.recover_to = 28
        base = engine.MemoryGate.base(6_000_000, 1_500_000)
        cohorts = [("screen", "r", f"sat-{i}", 23) for i in range(6)]
        for c_key in cohorts:
            seed = Task(f"seed-{c_key[2]}", c_key, 6_000_000, base, -1)
            for k in range(5):
                p.stats(seed).observe(f"{c_key[2]}-{k}", base, int(8.1 * G))
            p.stats(seed).frozen = True

        # 15 heavy repeat tasks across 6 frozen cohorts, each running 1200s at 8.6 GiB RSS.
        pending = [
            Task(f"t-{i}", cohorts[i % 6], 6_000_000, base, i)
            for i in range(15)
        ]
        running = []
        done = 0
        max_active = 0
        peak_used = 0
        for at in range(0, 8000, 10):
            for start, t in running[:]:
                if at - start >= 1200:
                    p.stats(t).observe(t.key, t.base, int(8.6 * G))
                    running.remove((start, t))
                    done += 1
            if done == 15:
                break
            active = []
            for start, t in running:
                rss = min(60, at - start) * int(8.6 * G) // 60
                active.append((t, rss, rss, rss))
            used = p.b0 + sum(r for _, r, _, _ in active)
            peak_used = max(peak_used, used)
            own = s0.limit - used
            p.tick(s0._replace(at=at, own=own, bound=own), active, bool(pending))
            for t in list(pending):
                if p.fits(t, active, at):
                    t.launch_upper = p.prices(t)[1]
                    active.append((t, 0, 0, 0))
                    running.append((at, t))
                    pending.remove(t)
            active_cohorts = [t.cohort for _, t in running]
            self.assertEqual(len(active_cohorts), len(set(active_cohorts)))
            max_active = max(max_active, len(running))

        self.assertEqual(done, 15)
        self.assertGreaterEqual(max_active, 6)
        self.assertLessEqual(peak_used, s0.limit - p.reserve)
