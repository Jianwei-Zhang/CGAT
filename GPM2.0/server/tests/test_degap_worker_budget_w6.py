"""DEGAP launch planning with tiny gap fixtures and synthetic memory counters."""
import errno
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from server.tools import refinement_recipes as recipes


GIB = 1 << 30


class WorkerBudgetTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {}, clear=True))
        self.baseline = Path(self.enterContext(tempfile.TemporaryDirectory())) / "baseline.fa"
        self.baseline.write_text(">chr\n" + ("A" + "N" * 100) * 22 + "C\n")

    def budget(self, available, threads=72, **kwargs):
        with patch.object(recipes, "_available_memory_bytes", return_value=available):
            return recipes.degap_worker_budget(self.baseline, threads, **kwargs)

    def test_cpu_memory_and_io_limits_with_and_without_lease(self):
        for threads, gib, expected in (
            (36, 220, (4, 9)), (54, 330, (6, 9)), (72, 330, (9, 8)),
            (72, 440, (9, 8)), (256, 1024, (12, 21)), (72, 32, (1, 72)),
            (72, 64, (2, 36)), (72, 120, (4, 18)), (72, 119, (3, 24)),
            (15, 440, (1, 15)), (16, 440, (2, 8)),
        ):
            for env in ({}, {"CGAT_REFINE_GRANTED_CPU": str(threads)}):
                with self.subTest(threads=threads, gib=gib, env=env), patch.dict(os.environ, env):
                    self.assertEqual(self.budget(gib * GIB, threads), expected)
                    self.assertLessEqual(expected[0] * expected[1], threads)

    def test_missing_memory_and_gap_count_still_bound_workers(self):
        self.assertEqual(self.budget(None), (4, 18))
        self.assertEqual(self.budget(None, 24), (3, 8))
        # Known zero or negative live memory must clamp to 1 worker, never widen to 4.
        for exhausted in (0, -1):
            self.assertEqual(self.budget(exhausted), (1, 72))
            self.assertEqual(self.budget(exhausted, 24), (1, 24))
        self.assertEqual(self.budget(440 * GIB, 24, min_threads_per_worker=4), (6, 4))
        self.baseline.write_text(">chr\n" + ("A" + "n" * 100) * 2 + "C\n")
        self.assertEqual(self.budget(None), (2, 36))
        self.assertEqual(self.budget(440 * GIB), (2, 36))
        self.baseline.unlink()
        self.assertEqual(self.budget(440 * GIB), (1, 72))

    def test_explicit_worker_limits_only_tighten_the_plan(self):
        self.assertEqual(recipes.worker_limit("TELSEEKER", 72), 4)
        self.assertEqual(recipes.worker_limit("DEGAP", 72), 4)
        self.assertEqual(self.budget(440 * GIB, max_workers=6), (6, 12))
        with patch.dict(os.environ, CGAT_DEGAP_MAX_WORKERS="3", CGAT_TELSEEKER_MAX_WORKERS="6"):
            self.assertEqual(self.budget(440 * GIB), (3, 24))
            self.assertEqual(self.budget(440 * GIB, max_workers=2), (2, 36))
            self.assertEqual(self.budget(64 * GIB, max_workers=10), (2, 36))
            self.assertEqual(recipes.worker_limit("TELSEEKER", 72), 6)
        for name in ("DEGAP", "TELSEEKER"):
            for bad in ("", "0", "-1", " 3", "３", "1.0", "abc"):
                with patch.dict(os.environ, {f"CGAT_{name}_MAX_WORKERS": bad}):
                    with self.assertRaises(recipes.ToolError):
                        recipes.worker_limit(name, 72, 2)

    def test_broker_and_grant_validation_precedes_serial_shortcut(self):
        for bad in ("", "bad", "0", "7", " 8", "8_0", "８"):
            with patch.dict(os.environ, CGAT_REFINE_GRANTED_CPU=bad), self.assertRaises(recipes.ToolError):
                self.budget(440 * GIB, 8)
        with patch.dict(os.environ, CGAT_RESOURCE_BROKER="/fixture/broker"):
            with patch.object(recipes, "broker_control", return_value={"status": "ok"}):
                with self.assertRaisesRegex(recipes.ToolError, "requires an attempt lease"):
                    self.budget(440 * GIB, 8)
            with patch.object(recipes, "broker_control", side_effect=recipes.BrokerUnreachableError("offline")):
                self.assertEqual(self.budget(440 * GIB), (4, 18))
                self.assertEqual(self.budget(32 * GIB), (1, 72))
                with patch.dict(os.environ, CGAT_STRICT_VERIFY="1"), self.assertRaises(recipes.BrokerUnreachableError):
                    self.budget(440 * GIB)

    def test_family_ceiling_reaches_worker_plan_even_with_a_cpu_lease(self):
        with patch.object(recipes, "_host_available_bytes", return_value=440 * GIB), \
                patch.object(recipes, "_memory_groups", return_value=[]):
            os.environ.update(CGAT_REFINE_GRANTED_CPU="72", GPM_JOB_MEMORY_LIMIT_BYTES=str(330 * GIB),
                              GPM_REFINEMENT_MEMORY_BYTES=str(64 * GIB))
            self.assertEqual(recipes.degap_worker_budget(self.baseline, 72), (2, 36))
            os.environ["GPM_REFINEMENT_MEMORY_BYTES"] = "invalid"
            with self.assertRaises(recipes.ToolError):
                recipes.degap_worker_budget(self.baseline, 8)


class MemoryDiscoveryTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {}, clear=True))
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.proc, self.cg = root / "proc", root / "cgroup"
        (self.proc / "self").mkdir(parents=True)
        self.meminfo = self.proc / "meminfo"
        self.meminfo.write_text(f"MemAvailable: {440 * GIB // 1024} kB\n")
        self.member = self.proc / "self/cgroup"

    def available(self):
        return recipes._available_memory_bytes(proc=self.proc, cgroup_root=self.cg)

    def group(self, path, limit, usage, *, v2=True):
        group = self.cg / path
        group.mkdir(parents=True, exist_ok=True)
        (group / ("memory.max" if v2 else "memory.limit_in_bytes")).write_text(str(limit))
        if usage is not None:
            (group / ("memory.current" if v2 else "memory.usage_in_bytes")).write_text(str(usage))
        return group

    def test_caps_without_scheduler_identity(self):
        for env in (
            {"GPM_JOB_MEMORY_LIMIT_BYTES": str(64 * GIB)},
            {"GPM_REFINEMENT_MEMORY_BYTES": str(64 * GIB)},
            {"SLURM_MEM_PER_NODE": "65536"},
            {"SLURM_MEM_PER_CPU": "4096", "SLURM_CPUS_ON_NODE": "16"},
            {"LSB_DJOB_MEMLIMIT": str(64 * GIB // 1024)},
            {"LSB_DJOB_MEMLIMIT": "64", "LSF_UNIT_FOR_LIMITS": "gb"},
            {"PBS_JOB_MEMORY_LIMIT_BYTES": str(64 * GIB)},
            {"SGE_JOB_MEMORY_LIMIT_BYTES": str(64 * GIB)},
            {"PBS_RESC_MEM": "65536mb"}, {"SGE_H_VMEM": "64G"},
        ):
            with self.subTest(env=env), patch.dict(os.environ, env):
                self.assertEqual(self.available(), 64 * GIB)

    def test_tightest_bound_and_host_fallback(self):
        os.environ.update(GPM_JOB_MEMORY_LIMIT_BYTES=str(330 * GIB), GPM_REFINEMENT_MEMORY_BYTES=str(220 * GIB),
                          SLURM_MEM_PER_NODE="327680", SGE_H_VMEM="300GiB")
        self.assertEqual(self.available(), 220 * GIB)
        self.member.write_text("0::/job\n")
        self.group("job", 192 * GIB, 64 * GIB)
        self.assertEqual(self.available(), 128 * GIB)
        self.meminfo.write_text(f"MemAvailable: {32 * GIB // 1024} kB\n")
        self.assertEqual(self.available(), 32 * GIB)
        self.meminfo.unlink()
        with patch.object(os, "sysconf", side_effect={"SC_AVPHYS_PAGES": 1 << 24, "SC_PAGE_SIZE": 4096}.__getitem__):
            self.assertEqual(self.available(), 64 * GIB)

    def test_no_memory_visibility(self):
        self.meminfo.unlink()
        with patch.object(os, "sysconf", side_effect=ValueError):
            self.assertIsNone(self.available())

    def test_invalid_declarations_fail_closed(self):
        for key in ("GPM_JOB_MEMORY_LIMIT_BYTES", "GPM_REFINEMENT_MEMORY_BYTES"):
            for value in ("", "0", "-1", "32G"):
                with patch.dict(os.environ, {key: value}), self.assertRaises(recipes.ToolError):
                    self.available()
        with patch.dict(os.environ, LSB_DJOB_MEMLIMIT="64", LSF_UNIT_FOR_LIMITS="?"), self.assertRaises(recipes.ToolError):
            self.available()

    def test_v1_v2_hidden_intermediate_does_not_hide_root_or_leaf(self):
        read = Path.read_text
        for v2, root, row in ((True, "", "0::"), (False, "memory", "4:memory:")):
            self.member.write_text(f"2:cpu:/other\n{row}/hidden/leaf\n")
            self.group(root, 96 * GIB, 32 * GIB, v2=v2)
            hidden = self.group(Path(root) / "hidden", 8 * GIB, 0, v2=v2)
            leaf = Path(root) / "hidden/leaf"
            for code in (errno.EACCES, errno.EPERM, errno.ENOENT):
                def guarded(path):
                    if path.parent == hidden:
                        raise OSError(code, "hidden")
                    return read(path)

                with self.subTest(v2=v2, code=code), patch.object(Path, "read_text", guarded):
                    self.group(leaf, 128 * GIB, 0, v2=v2)
                    self.assertEqual(self.available(), 64 * GIB)
                    self.group(leaf, 48 * GIB, 16 * GIB, v2=v2)
                    self.assertEqual(self.available(), 32 * GIB)

    def test_namespaced_mount_and_reclaimable_cache(self):
        self.member.write_text("0::/tenant/job\n")
        base = self.cg / "nested"
        (self.proc / "self/mountinfo").write_text(f"7 1 0:7 /tenant {base} rw - cgroup2 cgroup rw\n")
        self.group("nested", "max", None)
        leaf = self.group("nested/job", 80 * GIB, 32 * GIB)
        (leaf / "memory.stat").write_text(f"inactive_file {20 * GIB}\nfile_dirty {4 * GIB}\n")
        self.assertEqual(self.available(), 64 * GIB)
        self.member.write_text("0::/../outside\n")
        self.group("nested", 32 * GIB, 0)
        self.assertEqual(self.available(), 32 * GIB)

    def test_corrupt_counters_and_missing_or_denied_finite_usage_fail_closed(self):
        self.member.write_text("0::/job\n")
        for limit, used in (("oops", 0), ("-1", 0), (0, 0), (32 * GIB, "-1"), (32 * GIB, None)):
            group = self.group("job", limit, used)
            if used is None:
                (group / "memory.current").unlink(missing_ok=True)
            with self.subTest(limit=limit, used=used), self.assertRaises(recipes.ToolError):
                self.available()
        read = Path.read_text

        def denied(path):
            if path.name == "memory.current":
                raise PermissionError(errno.EACCES, "denied")
            return read(path)

        with patch.object(Path, "read_text", denied), self.assertRaises(recipes.ToolError):
            self.available()

    def test_exhausted_live_memory_clamps_to_one_worker_instead_of_crashing_or_widening(self):
        # Transient cache/writeback pressure at memory.max returns 0 -> workers=1, not ToolError or 4.
        baseline = self.proc.parent / "baseline.fa"
        baseline.write_text(">chr\n" + ("A" + "N" * 100) * 22 + "C\n")
        real_available = recipes._available_memory_bytes
        self.member.write_text("0::/job\n")
        leaf = self.group("job", 64 * GIB, 64 * GIB)
        (leaf / "memory.stat").write_text(f"inactive_file {48 * GIB}\nfile_dirty {48 * GIB}\n")
        self.assertEqual(self.available(), 0)
        with patch.object(recipes, "_available_memory_bytes", side_effect=lambda: real_available(proc=self.proc, cgroup_root=self.cg)):
            self.assertEqual(recipes.degap_worker_budget(baseline, 72), (1, 72))
        # Host MemAvailable: 0 kB also clamps to 0 -> workers=1.
        self.member.unlink()
        self.meminfo.write_text("MemAvailable: 0 kB\n")
        self.assertEqual(self.available(), 0)
        with patch.object(recipes, "_available_memory_bytes", side_effect=lambda: real_available(proc=self.proc, cgroup_root=self.cg)):
            self.assertEqual(recipes.degap_worker_budget(baseline, 72), (1, 72))

    def test_cgroup_v1_unlimited_minus_one_reclaimable_and_hybrid_v1_v2(self):
        # Hybrid v1+v2: v1 memory controller + systemd-only v2 without memory.max.
        self.member.write_text("4:memory:/job\n0::/system.slice/job.scope\n\n")
        self.group("memory", "-1", 0, v2=False)
        leaf = self.group("memory/job", 80 * GIB, 40 * GIB, v2=False)
        (leaf / "memory.stat").write_text(
            f"total_inactive_file {24 * GIB}\n"
            f"total_active_file {8 * GIB}\n"
            f"total_mapped_file {4 * GIB}\n"
            f"total_dirty {4 * GIB}\n"
        )
        # reclaimable = (24 + 8) - (4 + 4) = 24 GiB -> used_net = 16 GiB -> headroom = 64 GiB
        self.assertEqual(self.available(), 64 * GIB)
        # If v2 also has a tighter finite bound, hybrid takes the intersection.
        self.group("system.slice/job.scope", 48 * GIB, 16 * GIB, v2=True)
        self.assertEqual(self.available(), 32 * GIB)
        # Cgroup v1 literal "0" limit fails closed; "max" is invalid on v1.
        for bad_v1 in (0, "max"):
            self.group("memory/job", bad_v1, 0, v2=False)
            with self.subTest(bad_v1=bad_v1), self.assertRaises(recipes.ToolError):
                self.available()

    def test_pbs_sge_fractional_units_sentinels_and_malformed_suffix(self):
        for env, expected in (
            ({"SGE_H_VMEM": "1.5G"}, (3 * GIB) // 2),
            ({"PBS_RESC_MEM": "2.5gb"}, (5 * GIB) // 2),
            ({"SGE_H_VMEM": "NONE"}, 440 * GIB),
            ({"PBS_RESC_MEM": "unlimited"}, 440 * GIB),
            ({"SLURM_MEM_PER_CPU": "4096"}, 4 * GIB),  # conservative 1-CPU fallback without SLURM_CPUS_ON_NODE
        ):
            with self.subTest(env=env), patch.dict(os.environ, env):
                self.assertEqual(self.available(), expected)
        for key in ("PBS_RESC_MEM", "SGE_H_VMEM"):
            for bad in ("", "0", "0G", "64IB", "-1G", "bogus"):
                with self.subTest(key=key, bad=bad), patch.dict(os.environ, {key: bad}), \
                        self.assertRaises(recipes.ToolError):
                    self.available()

    def test_missing_degap_core_and_lgz_core_fall_back_without_import_error(self):
        real_import = __import__

        def block_optional(name, globals=None, locals=None, fromlist=(), level=0):
            if "degap_core" in name or "lgz_core" in name:
                raise ModuleNotFoundError(name)
            return real_import(name, globals, locals, fromlist, level)

        self.member.write_text("0::/job\n")
        leaf = self.group("job", 80 * GIB, 32 * GIB)
        (leaf / "memory.stat").write_text(f"inactive_file {20 * GIB}\nfile_dirty {4 * GIB}\n")
        with patch("builtins.__import__", side_effect=block_optional), \
                patch.dict(os.environ, GPM_REFINEMENT_MEMORY_BYTES=str(96 * GIB)):
            self.assertEqual(self.available(), 64 * GIB)
        with patch("builtins.__import__", side_effect=block_optional), \
                patch.dict(os.environ, GPM_REFINEMENT_MEMORY_BYTES="invalid"), \
                self.assertRaises(recipes.ToolError):
            self.available()
