"""Tiny synthetic procfs/mount fixtures. No native tools, scheduler or datasets."""

import os
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import resource_telemetry as t


def put(p, v):
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(str(v))
    return p


class MeterTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.proc = self.home / "proc"
        self.cg = self.home / "cg"
        self.sched = lambda **kw: (None, None, None)
        put(self.proc / "meminfo", "MemTotal:       8388608 kB\n")
        put(self.proc / "self/cgroup", "0::/\n")
        put(self.proc / "self/mountinfo", "")
        ns = put(self.proc / "1/ns/pid", "ns")
        (self.proc / "self/ns").mkdir()
        os.link(ns, self.proc / "self/ns/pid")
        self.task(10, 1, 8, 4, 40, 10)
        self.task(11, 10, 2, 18, 10, 0)
        self.task(12, 10, 50, 9, 77, 0)
        self.task(13, 12, 50, 1, 77, 0)

    def task(self, pid, parent, rss, threads, ticks, waited, key=100, state="S"):
        fields = ["0"] * 22
        fields[0] = state
        fields[1] = str(parent)
        fields[11] = str(ticks)
        fields[13] = str(waited)
        fields[17] = str(threads)
        fields[19] = str(key)
        put(self.proc / str(pid) / "stat", f"{pid} (task with ) space) " + " ".join(fields))
        put(self.proc / str(pid) / "statm", f"100 {rss}")
        put(self.proc / str(pid) / "status", "VmRSS: 32 kB\nVmSwap: 400000 kB\n")

    def meter(self, env=None):
        return t.Meter(10, 12, self.proc, env or {}, self.sched)

    def mount(self, v2=True, member="/job_17"):
        lines = []
        members = []
        for i, ctrl in enumerate([""] if v2 else ["memory", "cpu,cpuacct"]):
            cg = self.cg / (ctrl or "unified")
            leaf = cg / member.lstrip("/")
            leaf.mkdir(parents=True, exist_ok=True)
            fs = "cgroup2" if v2 else "cgroup"
            lines.append(f"{10 + i} 1 0:{10 + i} / {cg} rw - {fs} cgroup rw,{ctrl}")
            members.append(f"{i}:{ctrl}:{member}")
            put(leaf / "cgroup.procs", "10\n11\n12\n13")
            if v2 or ctrl == "memory":
                put(leaf / ("memory.max" if v2 else "memory.limit_in_bytes"), 4 * t.GIB)
                put(leaf / ("memory.current" if v2 else "memory.usage_in_bytes"), 3 * t.GIB)
                put(
                    leaf / "memory.stat",
                    "file 3000000000\nanon 99\ninactive_file 1000"
                    if v2
                    else "total_cache 3000000000\ntotal_rss 99\ntotal_swap 1024\ntotal_inactive_file 1000",
                )
                put(leaf / "memory.memsw.usage_in_bytes", 3 * t.GIB + 1024)
            if v2:
                put(leaf / "cpu.max", "250000 100000")
                put(leaf / "cpu.stat", "usage_usec 98765432")
            elif "cpuacct" in ctrl:
                put(leaf / "cpuacct.usage", 98765432000)
                put(leaf / "cpu.cfs_quota_us", 250000)
                put(leaf / "cpu.cfs_period_us", 100000)
        put(self.proc / "self/mountinfo", "\n".join(lines))
        put(self.proc / "self/cgroup", "\n".join(members))

    def test_cgroup2_cache_is_not_rss_and_observer_is_excluded(self):
        self.mount()
        m = self.meter()
        s = m.sample()
        self.assertEqual(s["procs"], 2)
        self.assertEqual(s["threads"], 22)
        self.assertEqual(s["tree_rss_bytes"], 10 * os.sysconf("SC_PAGE_SIZE"))
        self.assertEqual(s["file_bytes"], 3000000000)
        self.assertEqual(s["cgroup_charge_bytes"], 3 * t.GIB)
        self.assertEqual(s["cpu_total_s"], 98.765432)
        self.assertEqual(m.ceiling, min(2.5, m.ceiling))
        self.assertEqual(m.cpu_meter, "cgroup2_usage")
        put(self.cg / "unified/job_17/cpu.stat", "usage_usec 100000000")
        self.assertAlmostEqual(m.sample()["cpu_total_s"] - s["cpu_total_s"], 1.234568)

    def test_v1_split_controllers_independent_denial(self):
        self.mount(False)
        m = self.meter()
        s = m.sample()
        self.assertEqual(s["scope_id"], "cpuacct")
        self.assertEqual(s["swap_bytes"], 1024)
        self.assertEqual(s["file_bytes"], 3000000000)
        with (self.cg / "cpu,cpuacct/job_17/cgroup.procs").open("a") as f:
            f.write("\n99")
        s = m.sample()
        self.assertEqual(s["scope_id"], "tree")
        self.assertEqual(s["cgroup_charge_bytes"], 3 * t.GIB)

    def test_host_root_and_shared_group_never_authorize_counters(self):
        self.mount(member="/")
        m = self.meter({"GPM_JOB_MEMORY_LIMIT_BYTES": str(t.GIB)})
        s = m.sample()
        self.assertEqual(s["scope_id"], "tree")
        self.assertIsNone(s["cgroup_charge_bytes"])
        self.assertEqual(m.declared, t.GIB)
        self.mount()
        put(self.cg / "unified/job_17/cgroup.procs", "10\n11\n12\n13\n99")
        s = self.meter().sample()
        self.assertEqual(s["scope_id"], "tree")
        self.assertIsNone(s["cgroup_charge_bytes"])

    def test_waited_cpu_transfer_zombie_short_child_pid_reuse_and_escape(self):
        m = self.meter()
        ticks = os.sysconf("SC_CLK_TCK")
        s = m.sample()
        self.assertEqual(s["cpu_total_s"], 60 / ticks)
        self.task(11, 10, 2, 18, 10, 0, state="Z")
        self.assertEqual(m.sample()["procs"], 1)
        (self.proc / "11/stat").unlink()
        self.task(10, 1, 8, 4, 42, 23)
        self.assertEqual(m.sample()["cpu_total_s"], 65 / ticks)
        self.task(14, 10, 1, 1, 5, 0)
        m.sample()
        self.task(14, 1, 1, 1, 8, 0)
        self.assertIsNone(m.sample()["cpu_total_s"])
        m = self.meter()
        self.task(10, 1, 8, 4, 1, 0, key=101)
        self.assertIsNone(m.sample()["tree_rss_bytes"])

    def test_permission_denial_and_rss_fallback(self):
        m = self.meter()
        (self.proc / "11/statm").unlink()
        self.assertEqual(m.sample()["tree_rss_bytes"], 8 * os.sysconf("SC_PAGE_SIZE") + 32 * 1024)
        old = t._stat

        def deny(proc, pid):
            if pid == 11:
                raise PermissionError
            return old(proc, pid)

        with patch.object(t, "_stat", deny):
            self.assertIsNone(m.sample()["tree_rss_bytes"])

    def test_scheduler_caps_are_declarations_not_isolation(self):
        for env, n in [
            (dict(SLURM_JOB_ID="17", SLURM_MEM_PER_CPU="256", SLURM_CPUS_ON_NODE="4"), t.GIB),
            (dict(LSB_JOBID="17", LSB_DJOB_MEMLIMIT="1024", LSF_UNIT_FOR_LIMITS="MB"), t.GIB),
            (dict(PBS_JOBID="17.site", PBS_JOB_MEMORY_LIMIT_BYTES=str(t.GIB)), t.GIB),
            (dict(JOB_ID="17", SGE_JOB_MEMORY_LIMIT_BYTES=str(t.GIB)), t.GIB),
            (dict(PBS_JOBID="17"), None),
            (
                dict(SLURM_JOB_ID="17", SLURM_MEM_PER_NODE="2048", GPM_JOB_MEMORY_LIMIT_BYTES=str(t.GIB)),
                t.GIB,
            ),
        ]:
            with self.subTest(env=env):
                m = self.meter(env)
                self.assertEqual(m.declared, n)
                self.assertIsNone(m.sample()["cgroup_charge_bytes"])
        self.sched = lambda **kw: (123, "donau", 2 * t.GIB)
        m = self.meter()
        self.assertEqual(m.declared, 2 * t.GIB)
        self.assertEqual(m.sample()["scope_id"], "tree")
        self.assertIsNone(self.meter({"GPM_JOB_MEMORY_PROBE": "/never/run"}).declared)
        with patch.object(sys, "platform", "darwin"):
            self.assertEqual(self.meter().sample()["quality"], "unavailable")

    def test_smaps_rollup_pss_deduplicates_cow_shared_pages(self):
        # Forked workers sharing 40 MiB CoW pages: VmRSS=40 MiB each, Pss=20 MiB each
        for pid in (10, 11):
            put(
                self.proc / str(pid) / "smaps_rollup",
                "4000-5000 ---p 0000 00:00 0 [rollup]\nRss: 40960 kB\nPss: 20480 kB\n",
            )
        s = self.meter().sample()
        self.assertEqual(s["tree_rss_bytes"], 2 * 20480 * 1024)


class DiskTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.ws = self.home / "workspace"
        self.sc = self.home / "scratch"
        self.proc = self.home / "proc"
        self.ws.mkdir()
        self.sc.mkdir()
        put(
            self.proc / "self/mountinfo",
            f"10 1 1:2 / {self.home} rw - ext4 disk rw\n11 10 1:2 /other {self.ws}/02_alignments ro - ext4 disk ro\n",
        )

    def test_sparse_bind_hardlink_loop_external_inputs_and_allocated_vs_logical(self):
        file = put(self.sc / "shared", "a")
        os.link(file, self.ws / "hard")
        owned = put(self.ws / "own", "a")
        sparse = self.ws / "sparse"
        sparse.touch()
        os.truncate(sparse, 20 * t.MIB)
        put(self.ws / "02_alignments/external", "skip")
        put(self.ws / ".lib/tool", "skip")
        put(self.ws / ".runtime/metrics/private", "skip")
        (self.ws / "loop").symlink_to(self.ws)
        (self.ws / "input").symlink_to(self.home / "outside")
        put(self.home / "outside", "outside")
        w, s, b = t.storage(self.ws, self.sc, proc=self.proc)
        self.assertEqual(
            (w, s, b),
            (
                (owned.stat().st_blocks + sparse.stat().st_blocks) * 512,
                file.stat().st_blocks * 512,
                "allocated",
            ),
        )
        self.assertEqual(
            t.storage(self.ws, self.sc, proc=self.proc, logical=True), (20 * t.MIB + 1, 1, "logical")
        )
        (self.home / "redirect").symlink_to(self.ws)
        with self.assertRaises(OSError):
            t.storage(self.home / "redirect", None, proc=self.proc)
        with self.assertRaises(TimeoutError):
            t.storage(self.ws, self.sc, proc=self.proc, deadline=0)

    def test_stuck_worker_deadline_coalescing_and_failure_are_nonblocking(self):
        release = threading.Event()
        started = threading.Event()
        clock = [0]
        self.addCleanup(release.set)
        calls = []

        def scan():
            calls.append(1)
            started.set()
            release.wait()
            return 123, 4, "allocated"

        w = t.DiskWorker(scan, lambda: clock[0])
        w.request()
        self.assertTrue(started.wait(1))
        w.request()
        clock[0] = 1_499_999_999
        self.assertIsNone(w.poll())
        clock[0] += 1
        self.assertIsNone(w.poll()["workspace_bytes"])
        start = time.monotonic()
        for _ in range(100):
            w.request()
            self.assertIsNone(w.poll())
        self.assertLess(time.monotonic() - start, 0.5)
        self.assertEqual(calls, [1])
        release.set()

    def test_stacked_autofs_and_cluster_fs_mount_selects_topmost_mount(self):
        # Stacked autofs + writable cluster filesystem (dpc/lustre/gpfs) at the exact same mountpoint
        put(
            self.proc / "self/mountinfo",
            f"10 1 1:2 / {self.home} rw - autofs auto rw\n"
            f"12 10 0:59 / {self.home} rw - dpc cluster rw\n"
            f"13 12 1:2 /other {self.ws}/02_alignments ro - ext4 disk ro\n",
        )
        owned = put(self.ws / "own.bin", "hello")
        put(self.ws / "02_alignments/ro.paf", "skip")
        w, s, b = t.storage(self.ws, None, proc=self.proc)
        self.assertEqual((w, s, b), (owned.stat().st_blocks * 512, 0, "allocated"))
