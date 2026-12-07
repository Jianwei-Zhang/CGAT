"""Raw PAF qualification, not a genome-scale performance benchmark."""
import errno
import hashlib
import json
import os
from pathlib import Path
import random
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch as verify_env
from contextlib import contextmanager
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]/"tools"))
import refinement_tgs_units as tgs
from workspace_layout import initialize_workspace

SERIAL = "0079df6092b81d9d14eade287740ceddbb741a8f6c2d3a0687d2f1170df016d8"
NAIVE = "15e1b16228facc657910c324e58e14db75088f8483b362898f1ac74a425341bb"


def fasta(path, records):
    path.write_text("".join(f">{name}\n{seq}\n" for name, seq in records))


def broker_sample():
    from lgz_core.job_headroom import FastSample
    return FastSample(time.monotonic(), *([16 << 30]*4), 0, "fixture")


class JobMemoryTests(unittest.TestCase):
    def hierarchy(self, tmp, v2, member):
        proc, mount = Path(tmp)/'proc', Path(tmp)/'cg'
        (proc/'self').mkdir(parents=True)
        leaf = mount/member.lstrip('/')
        leaf.mkdir(parents=True)
        (proc/'meminfo').write_text('MemTotal: 134217728 kB\nMemAvailable: 67108864 kB\n')
        (proc/'self/cgroup').write_text(('0::' if v2 else '7:memory:') + member + '\n')
        fs = 'cgroup2 cgroup rw' if v2 else 'cgroup memory rw,memory'
        (proc/'self/mountinfo').write_text(f'31 22 0:25 / {mount} rw - {fs}\n')
        limit, usage = ('memory.max', 'memory.current') if v2 else ('memory.limit_in_bytes', 'memory.usage_in_bytes')
        return proc, mount, leaf, limit, usage, 'max' if v2 else str(1 << 62)

    def test_job_headroom_uses_hierarchy_host_and_declared_caps(self):
        gib = 1 << 30
        for v2 in (True, False):
            with self.subTest(v2=v2), tempfile.TemporaryDirectory() as tmp:
                proc, mount, leaf, limit, usage, unlimited = self.hierarchy(tmp, v2, '/batch/job42')
                (mount/limit).write_text(unlimited)
                (leaf/limit).write_text(str(2*gib))
                (leaf/usage).write_text(str(gib))
                self.assertEqual(tgs.standalone_available_bytes(proc, {}), gib)
                self.assertEqual(tgs.standalone_available_bytes(proc, {'GPM_JOB_MEMORY_LIMIT_BYTES': str(gib*3//2)}), gib//2)
                with patch('lgz_core.job_headroom.scheduler_headroom', return_value=(100, 'launcher', None)):
                    self.assertEqual(tgs.standalone_available_bytes(proc, {'GPM_JOB_MEMORY_PROBE':'/fixture'}), 100)
                (leaf.parent/limit).write_text(str(8*gib))
                (leaf.parent/usage).write_text(str(8*gib - 83))
                self.assertEqual(tgs.standalone_available_bytes(proc, {}), 83)
                from lgz_core import memory_scope
                counter = memory_scope.counter
                def inaccessible(p):
                    if p == leaf/limit:
                        raise PermissionError(p)
                    return counter(p)
                with patch.object(memory_scope, 'counter', side_effect=inaccessible):
                    self.assertEqual(tgs.standalone_available_bytes(proc, {}), 0)
                (leaf.parent/limit).write_text(unlimited)
                (leaf/usage).unlink()
                self.assertEqual(tgs.standalone_available_bytes(proc, {}), 0)
                (leaf/limit).write_text(unlimited)
                self.assertEqual(tgs.standalone_available_bytes(proc, {'PBS_JOBID':'42'}), 0)

    def test_job_cap_charges_whole_job_even_with_unlimited_kernel_limit(self):
        gib = 1 << 30
        for v2 in (True, False):
            for job, env in [('/batch/container_42_rg0_0', {}), ('/slurm/uid_500/job_42', {'SLURM_JOB_ID':'42'}),
                             ('/lsf/test/job.42', {'LSB_JOBID':'42'}), ('/pbs_jobs.service/jobid/42.site', {'PBS_JOBID':'42.site'}),
                             ('/sge/queue/42.1', {'JOB_ID':'42'}), ('/batch/job42', {})]:
                with self.subTest(v2=v2, job=job), tempfile.TemporaryDirectory() as tmp, \
                        patch('lgz_core.job_headroom.scheduler_headroom', return_value=(None, 'unavailable', None)):
                    proc, _, task, limit, usage, unlimited = self.hierarchy(tmp, v2, job + '/task1')
                    (task/limit).write_text(str(16*gib)); (task/usage).write_text(str(gib))
                    (task.parent/limit).write_text(unlimited); (task.parent/usage).write_text(str(7*gib))
                    # A finite task bounds the result; it does not prove a job allocation.
                    self.assertEqual(tgs.standalone_available_bytes(proc, env), 0)
                    env = {**env, 'GPM_JOB_MEMORY_LIMIT_BYTES':str(8*gib)}
                    self.assertEqual(tgs.standalone_available_bytes(proc, env), gib)
                    (task/limit).write_text(str(gib + 100))
                    self.assertEqual(tgs.standalone_available_bytes(proc, env), 100)
                    (task.parent/usage).unlink()
                    self.assertEqual(tgs.standalone_available_bytes(proc, env), 0)

    def test_only_shared_batch_ancestor_never_establishes_job_headroom(self):
        gib = 1 << 30
        for v2 in (True, False):
            with self.subTest(v2=v2), tempfile.TemporaryDirectory() as tmp, \
                    patch('lgz_core.job_headroom.scheduler_headroom', return_value=(None, 'unavailable', None)):
                proc, _, job, limit, usage, unlimited = self.hierarchy(tmp, v2, '/batch/container_42_rg0_0')
                (job/limit).write_text(unlimited); (job/usage).write_text(str(gib))
                (job.parent/limit).write_text(str(32*gib)); (job.parent/usage).write_text(str(8*gib))
                self.assertEqual(tgs.standalone_available_bytes(proc, {}), 0)
                # Siblings are not charged to a known allocation either.
                self.assertEqual(tgs.standalone_available_bytes(proc, {'GPM_JOB_MEMORY_LIMIT_BYTES':str(8*gib)}), 7*gib)

    def test_job_visible_only_to_cpu_controller_has_no_memory_grant(self):
        with tempfile.TemporaryDirectory() as tmp, \
                patch('lgz_core.job_headroom.scheduler_headroom', return_value=(None, 'unavailable', None)):
            proc, *_ = self.hierarchy(tmp, False, '/batch/container_42_rg0_0')
            (proc/'self/cgroup').write_text('2:cpu:/batch/container_42_rg0_0/task1\n')
            self.assertEqual(tgs.standalone_available_bytes(proc, {}), 0)

    def test_mounted_task_subtree_cannot_impersonate_job_root(self):
        gib = 1 << 30
        with tempfile.TemporaryDirectory() as tmp:
            proc, mount, leaf, limit, usage, _ = self.hierarchy(tmp, True, '/')
            (leaf/limit).write_text(str(16*gib)); (leaf/usage).write_text(str(gib))
            info = proc/'self/mountinfo'
            for root, expected in [('/batch/container_42_rg0_a', 7*gib), ('/batch/container_42_rg0_a/task1', 0)]:
                info.write_text(f'31 22 0:25 {root} {mount} rw - cgroup2 cgroup rw\n')
                self.assertEqual(tgs.standalone_available_bytes(proc, {'GPM_JOB_MEMORY_LIMIT_BYTES':str(8*gib)}), expected)
            # A namespace-relative member that cannot be mapped is not a bare host.
            (proc/'self/cgroup').write_text('0::/worker\n')
            self.assertEqual(tgs.standalone_available_bytes(proc, {}), 0)

    def test_job_proc_sample_fallback_for_scheduler_without_cgroup_memory(self):
        gib = 1 << 30
        from lgz_core.job_headroom import JobProcSample, ProcSample
        # 1) Verified scheduler allocation whose telemetry has memReal=0 (room=None, cap=160GiB)
        #    and unreadable memory cgroup -> falls back to JobProcSample.
        with tempfile.TemporaryDirectory() as tmp:
            proc, mount, leaf, limit, usage, unlimited = self.hierarchy(tmp, False, '/batch/container_42_rg0_0')
            (mount/limit).write_text(unlimited)
            (leaf/limit).write_text(unlimited)
            sample = JobProcSample(time.monotonic(), 160*gib, 140*gib, 140*gib, 200*gib, 0, '/batch/container_42_rg0_0')
            with patch('lgz_core.job_headroom.scheduler_headroom', return_value=(None, 'donau', 160*gib)), \
                 patch('lgz_core.job_headroom.fast_job_sample', return_value=sample), \
                 patch('lgz_core.q0_regional_execution._donau_job_id', return_value='42'):
                self.assertEqual(tgs.standalone_available_bytes(proc, {'CCS_JOB_ID': '42'}), 64*gib)
                # Host MemAvailable in fixture is 64 GiB; verify bound is capped by both sample and host.
            (proc/'meminfo').write_text('MemTotal: 268435456 kB\nMemAvailable: 209715200 kB\n')
            with patch('lgz_core.job_headroom.scheduler_headroom', return_value=(None, 'donau', 160*gib)), \
                 patch('lgz_core.job_headroom.fast_job_sample', return_value=sample), \
                 patch('lgz_core.q0_regional_execution._donau_job_id', return_value='42'):
                self.assertEqual(tgs.standalone_available_bytes(proc, {'CCS_JOB_ID': '42'}), 140*gib)
        # 2) Scheduler/explicit cap on a host without mounted memory cgroup (not mapped):
        #    JobProcSample is accepted; unisolated ProcSample is rejected.
        with tempfile.TemporaryDirectory() as tmp:
            proc = Path(tmp)/'proc'
            (proc/'self').mkdir(parents=True)
            (proc/'meminfo').write_text('MemTotal: 268435456 kB\nMemAvailable: 209715200 kB\n')
            (proc/'self/cgroup').write_text('0::/slurm/uid_500/job_42\n')
            (proc/'self/mountinfo').write_text('')
            job_sample = JobProcSample(time.monotonic(), 64*gib, 50*gib, 50*gib, 200*gib, 0, '/slurm/uid_500/job_42')
            bare_sample = ProcSample(time.monotonic(), 64*gib, 50*gib, 50*gib, 200*gib, 0, '/slurm/uid_500/job_42')
            env = {'SLURM_JOB_ID': '42', 'SLURM_MEM_PER_NODE': '65536'}
            with patch('lgz_core.job_headroom.fast_job_sample', return_value=job_sample):
                self.assertEqual(tgs.standalone_available_bytes(proc, env), 50*gib)
            with patch('lgz_core.job_headroom.fast_job_sample', return_value=bare_sample):
                self.assertEqual(tgs.standalone_available_bytes(proc, env), 0)

    def test_dpc_nfs_fsync_staged_close_and_lease_anchor_contracts(self):
        # Pure unit coverage (no minimap2 binary required) for parallel/network FS
        # safety: fsync before bound_stamp, close fd before unlink, and no open
        # unlinked reservation file inside ephemeral tempdirs.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # 1) attest_worker must fsync out & err before capturing bound_stamp.
            paf = root / "part-0.paf"
            log = root / "part-0.log"
            paf.write_bytes(b"q1\t100\t0\t90\t+\tt1\t100\t0\t90\t90\t90\t60\n")
            log.write_bytes(b"[M::mm_mapopt_update::0.010*1.00] mid_occ = 89\n")
            fsynced, stamped = [], []
            orig_fsync, orig_stamp = tgs.os.fsync, tgs.bound_stamp
            def rec_fsync(fd):
                fsynced.append(fd)
                return orig_fsync(fd)
            def rec_stamp(stream, path, expected=None):
                if expected is None:
                    self.assertIn(stream.fileno(), fsynced)
                    stamped.append(path.name)
                return orig_stamp(stream, path, expected)
            with paf.open("r+b") as out, log.open("r+b") as err, \
                 verify_env.dict(os.environ, CGAT_STRICT_VERIFY="0"), \
                 patch.object(tgs.os, "fsync", side_effect=rec_fsync), \
                 patch.object(tgs, "bound_stamp", side_effect=rec_stamp):
                row, _, _ = tgs.attest_worker(["minimap2"], {"ordinal": 0, "records": 1, "bases": 100}, None, 1 << 20, out, err)
            self.assertEqual(row["mid_occ"], 89)
            self.assertEqual(stamped, ["part-0.paf", "part-0.log"])

            # 2) staged_input must close its fd before unlinking the staged shard.
            src = root / "src.fa"
            shard_path = root / "part-0.fa"
            data = b">r1\nACGTACGT\n"
            src.write_bytes(data)
            sha = hashlib.sha256(data).hexdigest()
            orig_unlink = Path.unlink
            checked = []
            def check_closed_unlink(self_path, *args, **kwargs):
                if self_path == shard_path:
                    target = str(self_path.resolve())
                    leaked = []
                    for fd_link in Path("/proc/self/fd").iterdir():
                        try:
                            if os.readlink(fd_link) == target:
                                leaked.append(fd_link.name)
                        except OSError:
                            pass
                    self.assertEqual(leaked, [])
                    checked.append(self_path.name)
                return orig_unlink(self_path, *args, **kwargs)
            with patch.object(Path, "unlink", autospec=True, side_effect=check_closed_unlink):
                with tgs.staged_input(src, shard_path, 0, len(data), sha) as fd_path:
                    self.assertEqual(fd_path.read_bytes(), data)
            self.assertEqual(checked, ["part-0.fa"])
            self.assertFalse(shard_path.exists())

            # 3) Non-strict scratch_budget closes its probe file before yielding,
            #    so an inner TemporaryDirectory never holds an open unlinked fd.
            probe_dir = root / "probe"
            probe_dir.mkdir()
            with verify_env.dict(os.environ, CGAT_STRICT_VERIFY="0"), tgs.scratch_budget(probe_dir, 4096):
                open_in_probe = []
                prefix = str(probe_dir.resolve()) + "/"
                for fd_link in Path("/proc/self/fd").iterdir():
                    try:
                        if os.readlink(fd_link).startswith(prefix):
                            open_in_probe.append(os.readlink(fd_link))
                    except OSError:
                        pass
                self.assertEqual(open_in_probe, [])


class ParallelTests(unittest.TestCase):
    def setUp(self):
        headroom = patch.object(tgs, "standalone_available_bytes", return_value=16 << 30)
        headroom.start()
        self.addCleanup(headroom.stop)
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        initialize_workspace(self.root)
        self.real = Path(shutil.which("minimap2") or "/missing-minimap2")
        self.target, self.query = self.root/"t.fa", self.root/"q.fa"
        self.out = self.root/"trial"
        self.out.mkdir()
        rng = random.Random(445)
        def dna(n):
            return "".join(rng.choices("ACGT", k=n))
        self.a, self.b = dna(11000), dna(11000)
        self.c, self.d = (dna(101)*110)[:11000], (dna(107)*104)[:11000]
        fasta(self.target, zip("abcd", (self.a, self.b, self.c, self.d)))
        fasta(self.query, [("q", dna(2200)+self.c[:5000]+dna(2200)), ("q2", self.a[:6000])])

    def qualified(self):
        if not self.real.exists() or subprocess.check_output([self.real, "--version"]).strip() != b"2.31-r1302":
            self.skipTest("requires minimap2 v2.31-r1302")

    def argv(self, limit="20k", threads=4):
        return ["-x", "asm20", "-I", limit, "-f", "0.005", "-t", str(threads), str(self.target), str(self.query)]

    def binding(self, argv):
        return dict(unit=dict(argv=argv, binary=str(self.real), binary_sha256=tgs.digest(self.real),
                              program="minimap2", stdout="tgs.fill.paf"),
                    inputs={str(i): tgs.file_fact(Path(p))[0] for i, p in enumerate(argv[-2:])})

    def native(self, argv):
        result = subprocess.run([self.real, *argv], capture_output=True, check=True)
        return result.stdout, list(map(int, re.findall(rb"mid_occ = (\d+)", result.stderr)))

    def trial(self, argv, expected, run=None):
        self.qualified()
        binding = self.binding(argv)
        serial, occ = self.native(argv)
        single = list(argv)
        single[single.index("-t")+1] = "1"
        self.assertEqual(self.native(single), (serial, occ))
        merged = self.out/"merged"
        m = tgs.run_parts(self.real, argv, binding, self.out, merged, 2, tgs.index_limit(argv), run)
        self.assertEqual(merged.read_bytes(), serial)
        self.assertEqual(m["stdout_sha256"], expected)
        self.assertEqual([r["mid_occ"] for r in m["parts"]], occ)
        return m

    def test_exact_drift_negative_control(self):
        self.qualified()
        argv = self.argv()
        naive, independent = b"", []
        for i, seqs in enumerate(((self.a, self.b), (self.c, self.d))):
            part = self.out/f"naive{i}"
            fasta(part, zip("ab" if not i else "cd", seqs))
            raw, occ = self.native([*argv[:-2], str(part), argv[-1]])
            naive += raw
            independent += occ
        self.assertEqual(independent, [50, 110])
        self.assertEqual(len(naive.splitlines()), 52)
        self.assertEqual(hashlib.sha256(naive).hexdigest(), NAIVE)
        m = self.trial(argv, SERIAL)
        self.assertEqual(len((self.out/"merged").read_bytes().splitlines()), 52)
        self.assertEqual(m["parts"][1]["argv"][6], "50")

    def test_equality_overshoot_eof_duplicates_and_empty_parts(self):
        fasta(self.target, zip(["dup"]*4 + ["z", "z", "dup"], [self.a[:3000], self.b[:3000], self.a[:6000],
              self.c[:6500], self.d[:5999], self.d[:3], self.b[:1000]]))
        fasta(self.query, [("dup", self.a[:3000]), ("dup", self.b[:3000])])
        # Force later native output to finish first. The merge must not use
        # completion order or either (non-unique) sequence name as its key.
        later_done = threading.Event()
        def reversed_finish(cmd, req, out, err):
            i = int(req["attempt"].rsplit(":", 1)[1])
            if i == 1:
                self.assertTrue(later_done.wait(5))
            rc = subprocess.run(cmd, stdout=out, stderr=err).returncode
            if i == 2:
                later_done.set()
            return rc
        m = self.trial(self.argv("6k"), "bc108f3112669aa1335757863f5ac4c784bbaf02662e5a06764f8b32b9ceace9",
                       run=reversed_finish)
        self.assertEqual([r["records"] for r in m["parts"]], [3, 1, 2, 1])
        self.assertEqual([r["paf_bytes"] == 0 for r in m["parts"]], [False, True, True, False])

    def test_propagates_nonfloor_cutoff(self):
        fasta(self.target, zip(["z"]*3, [self.c, self.d, self.a]))
        fasta(self.query, [("q", self.c[:3000])])
        m = self.trial(self.argv("6k"), "ef888172688a493a5d9c92bae50aa13087102c917fb08e464dba852a6f322da4")
        self.assertEqual(m["mid_occ"], 110)

    def test_gate_never_writes_before_fallback(self):
        self.qualified()
        p = self.out/"untouched"
        def attempt(argv=None, **env):
            args = argv or self.argv()
            with patch.dict(os.environ, dict(CGAT_TGS_PARALLEL_PARTS="2", **env), clear=True):
                result = tgs.parallel_command(self.real, args, self.binding(args), self.out, p, lambda: None)
            self.assertIsNone(result)
            self.assertFalse(p.exists())
            self.assertEqual(list(self.out.iterdir()), [])
        for flags in (["-x", "ava-ont", *self.argv()[2:]], [*self.argv()[:5], "50,500", *self.argv()[6:]],
                      ["-K", "1k", *self.argv()[2:]]):
            attempt(flags)
        attempt(["-a", *self.argv()])
        attempt(["--split-prefix", "foo", *self.argv()])
        attempt(["-c", *self.argv()])
        attempt(self.argv("2G"))
        with patch.object(tgs, "MM_VERSION", "unqualified"):
            attempt()
        with patch.object(tgs.shutil, "disk_usage", return_value=shutil.disk_usage(self.root)._replace(free=0)):
            attempt()
        # File size > I yet one exact native part (equality consumes the next record).
        fasta(self.target, [("a", self.a[:6000]), ("b", self.b[:5])])
        attempt(self.argv("6k"))

    def test_input_formats_and_snapshot(self):
        for raw in (b"@q\nAAA\n+\n!!!\n", b"\x1f\x8b", b"MMI\2", b">x\nA C\n", b">\nAG\n"):
            self.target.write_bytes(raw)
            with self.assertRaises(tgs.SerialOnly):
                tgs.fasta_parts(self.target, 1, tgs.file_fact(self.target)[0])
        self.target.write_bytes(b">dup info\r\nAC\r\nGT\r\n>dup\r\nA\n>z\nC")
        parts = tgs.fasta_parts(self.target, 4, tgs.file_fact(self.target)[0])
        self.assertEqual([r["bases"] for r in parts], [6])
        with self.assertRaises(tgs.PathError):
            tgs.fasta_parts(self.target, 4, {"sha256": "wrong", "bytes": 0})

    def test_multiple_minibatches_before_next_part(self):
        fasta(self.target, [("r", "A"*n) for n in (3, 3, 2, 2, 3)])
        with patch.object(tgs, "INDEX_MINI_BATCH", 3):
            parts = tgs.fasta_parts(self.target, 6, tgs.file_fact(self.target)[0])
        # Lengths 3+3 reach equality. 2+2 must finish the NEXT mini-batch,
        # not split after the first 2 when the outer counter first exceeds 6.
        self.assertEqual([(r["bases"], r["records"]) for r in parts], [(10, 4), (3, 1)])

    def test_fai_accelerated_fasta_parts_parity_and_strict_bypass(self):
        records = [(f"r{i}", "A" * n) for i, n in enumerate((3, 3, 2, 2, 3))]
        fasta(self.target, records)
        # Build matching single-line .fai identical to refinement_reads.py
        fai = Path(str(self.target) + ".fai")
        lines, offset = [], 0
        for name, seq in records:
            header = f">{name}\n"
            offset += len(header)
            lines.append(f"{name}\t{len(seq)}\t{offset}\t{len(seq)}\t{len(seq) + 1}\n")
            offset += len(seq) + 1
        fai.write_text("".join(lines))
        fact = tgs.file_fact(self.target, fast=True)[0]
        with patch.object(tgs, "INDEX_MINI_BATCH", 3):
            fast_parts = tgs.fasta_parts(self.target, 6, fact)
            with verify_env.dict(os.environ, CGAT_STRICT_VERIFY="1"):
                strict_parts = tgs.fasta_parts(self.target, 6, tgs.file_fact(self.target)[0])
        self.assertEqual(
            [(r["offset"], r["bytes"], r["bases"], r["records"]) for r in fast_parts],
            [(r["offset"], r["bytes"], r["bases"], r["records"]) for r in strict_parts],
        )
        # Verify >=1 MiB reads use fast_digest + .fai without invoking sha256_file
        big = self.root / "big_reads.fa"
        big_fai = Path(str(big) + ".fai")
        seq = "ACGT" * 70000  # 280 KB per record * 5 = 1.4 MB
        off = 0
        with big.open("w") as out, big_fai.open("w") as idx:
            for i in range(5):
                hdr = f">read_{i}\n"
                out.write(hdr)
                off += len(hdr)
                out.write(seq + "\n")
                idx.write(f"read_{i}\t{len(seq)}\t{off}\t{len(seq)}\t{len(seq) + 1}\n")
                off += len(seq) + 1
        with patch("run_orchestration.sha256_file", side_effect=AssertionError("unexpected full SHA-256 on >=1 MiB reads")):
            big_fact = tgs.file_fact(big, fast=True)[0]
            with patch.object(tgs, "INDEX_MINI_BATCH", 280000):
                big_parts = tgs.fasta_parts(big, 500000, big_fact)
        self.assertEqual([p["records"] for p in big_parts], [2, 2, 1])

    def test_broker_supervised_native_parts(self):
        self.qualified()
        try:
            from dynamic_resources import ResourceLedger
            from resource_broker import IsolatedSampler, ResourceBroker
        except ImportError:
            self.skipTest("requires the shared broker branch")
        journal = self.root/"journal"
        ledger = ResourceLedger(4, sampler=IsolatedSampler(broker_sample))
        with ResourceBroker(ledger, runtime_dir=self.root/"broker", journal_path=journal) as broker:
            with patch.dict(os.environ, broker.env_overlay("gap.tgsgapcloser:fixture")):
                self.trial(self.argv(), SERIAL, run=tgs.broker_runner())
            self.assertEqual(ledger.snapshot()["active_leases"], 0)
        ops = [json.loads(line)["op"] for line in journal.read_text().splitlines()]
        for op in ("grant", "started", "finished"):
            self.assertEqual(ops.count(op), 2)

    def execute(self, i, *, args=None, inputs=None, runner=None, env=None, hooks=None):
        """Enter the real wrapper with native redirections. Fork keeps test
        monkeypatches private and lets us inspect the exact post-exit files."""
        self.qualified()
        rid = f"{i:032x}"
        base = tgs.automatic_dir(self.root, "tgsgapcloser")
        jobs, native = base/"02_jobs"/rid, base/"03_native"/rid
        jobs.mkdir(parents=True); native.mkdir(parents=True)
        argv = list(args or self.argv())
        if inputs:
            argv[-2:] = list(map(str, inputs(native)))
        helpers = tgs.helper_hashes("tgsgapcloser")
        req = dict(schema="cgat.native-refinement-launch", run_id=rid, tool="tgsgapcloser", root=str(self.root),
                   jobs=str(jobs), cwd=str(native), helpers=helpers, input_snapshots={},
                   session=dict(threads=4, helpers=helpers, native_binding={}),
                   command=["bash", str(self.real.parent/"tgsgapcloser"), "--ne", "--output", str(native/"tgs")])
        tgs.seal(jobs/tgs.REQUEST, req)
        store = tgs.TgsUnits(req, create=True)
        tgs.seal(jobs/tgs.OWNER, dict(status="running", run_id=rid, request_sha256=tgs.digest(jobs/tgs.REQUEST),
                                     pid=os.getpid(), start=tgs.process_identity(os.getpid())))
        pid = os.fork()
        if not pid:
            with (native/"tgs.fill.paf").open("wb") as out, (native/"map.log").open("wb") as log:
                os.dup2(out.fileno(), 1); os.dup2(log.fileno(), 2)
                os.chdir(native)
                os.environ.update(CGAT_TGS_PARALLEL_PARTS="2")
                os.environ.update(env or {})
                if runner:
                    tgs.broker_runner = lambda: runner
                try:
                    if hooks:
                        hooks()
                    code = store.run("minimap2", argv)
                except BaseException as exc:
                    os.write(2, f"{type(exc).__name__}: {exc}\n".encode())
                    code = 2
                os._exit(code)
        return os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]), jobs, native

    def failed(self, i, **kw):
        rc, jobs, native = self.execute(i, **kw)
        self.assertNotEqual(rc, 0)
        self.assertEqual((native/"tgs.fill.paf").read_bytes(), b"")
        self.assertFalse(list(jobs.rglob(tgs.RECEIPT)))
        self.assertFalse(list(native.glob(".tgs-streams-*")))
        self.assertFalse(list(jobs.rglob("parts-*")))
        for attempt in jobs.glob("native_units/incomplete-*"):
            for path in attempt.iterdir():
                self.assertTrue(path.is_file() and not path.is_symlink())
                self.assertRegex(path.name, r"^(?:attempt\.json|(?:failed-)?part-[0-9]+\.log)$")
        return jobs, (native/"map.log").read_text()

    def test_replaced_worker_output_inode(self):
        fasta(self.target, [("a", self.a[:6001]), ("b", self.b[:6001])])
        fasta(self.query, [("x", self.a[:3000]), ("yy", self.b[:3000])])
        args = self.argv("6k")
        serial, _ = self.native(args)
        self.assertEqual([len(line) for line in serial.splitlines(keepends=True)], [95, 96])
        for i, stream in enumerate(("stdout", "stderr"), 1):
            def swap(cmd, req, out, err):
                rc = subprocess.run(cmd, stdout=out, stderr=err).returncode
                if req["attempt"].endswith(":0"):
                    p = Path((out if stream == "stdout" else err).name)
                    # The first real 95-byte native PAF is still open. Previously
                    # an empty replacement was certified, leaving only 96/191.
                    self.assertEqual(Path(out.name).stat().st_size, 95)
                    p.rename(p.with_suffix(".real"))
                    p.write_bytes(b"" if stream == "stdout" else p.with_suffix(".real").read_bytes())
                return rc
            jobs, diag = self.failed(i, args=args, runner=swap)
            self.assertIn("bound file changed", diag)
            self.assertIn(b"[M::main] Real time:", next(jobs.rglob("failed-part-0.log")).read_bytes())

    def test_receipt_inode_and_bytes_through_install(self):
        for i, fault in enumerate(("before", "after", "new inode"), 1):
            owner_check, rename = tgs.TgsUnits.live_owner, os.rename
            def corrupt_pending(store):
                owner_check(store)
                for p in store.directory.glob("incomplete-*/pending.json"):
                    p.write_bytes(b"{")
            def corrupt_installed(src, dst):
                rename(src, dst)
                if Path(src).name.startswith("incomplete-"):
                    receipt = Path(dst)/tgs.RECEIPT
                    if fault == "after":
                        receipt.write_bytes(b"{")
                    else:
                        raw = receipt.read_bytes(); receipt.unlink(); receipt.write_bytes(raw)
            def hooks():
                if fault == "before":
                    tgs.TgsUnits.live_owner = corrupt_pending
                else:
                    os.rename = corrupt_installed
            _, diag = self.failed(i, hooks=hooks)
            self.assertRegex(diag, "receipt bytes changed|artifacts changed|bound file changed")

    def test_partial_archive_copy_cleaned_after_enospc(self):
        link, copy = os.link, tgs.copy_private
        def cross_device(src, dst):
            if Path(dst).name == "stdout.paf":
                raise OSError(errno.EXDEV, "injected cross-device archive")
            link(src, dst)
        def short_copy(src, dst):
            if dst.name == "stdout.paf":
                with src.open("rb") as f:
                    dst.write_bytes(f.read(8))
                self.assertEqual(dst.stat().st_size, 8)
                raise OSError(errno.ENOSPC, "injected partial archive ENOSPC")
            copy(src, dst)
        def hooks():
            os.link = cross_device
            tgs.copy_private = short_copy
        jobs, diag = self.failed(1, hooks=hooks)
        self.assertIn("partial archive ENOSPC", diag)
        attempt, = jobs.glob("native_units/incomplete-*")
        self.assertEqual({p.name for p in attempt.iterdir()}, {"attempt.json", "part-0.log", "part-1.log"})

    def test_finished_owner_requires_its_finished_inventory(self):
        rc, jobs, native = self.execute(1)
        self.assertEqual(rc, 0, (native/"map.log").read_text())
        store = tgs.TgsUnits(tgs.checked_json(self.root, jobs/tgs.REQUEST))
        owner = tgs.checked_json(self.root, jobs/tgs.OWNER)
        tgs.seal(jobs/tgs.OWNER, dict(owner, status="finished", returncode=0))
        self.failed(2)  # cannot use the initial running inventory
        store.write_summary(0)
        rc, replay, native = self.execute(3)
        self.assertEqual(rc, 0, (native/"map.log").read_text())
        receipt, = jobs.rglob(tgs.RECEIPT)
        self.assertEqual(tgs.checked_json(self.root, next(replay.rglob(tgs.RECEIPT)))["origin"]["receipt_sha256"],
                         tgs.digest(receipt))
        (jobs/tgs.SUMMARY).unlink()
        self.failed(4)  # even an unchanged completed receipt needs the anchor
        v = tgs.checked_json(self.root, receipt); v["execution"]["seconds"] += 1; tgs.seal(receipt, v)
        self.failed(5)  # deleting the inventory cannot bless resealed bytes

    def test_rollback_rebinds_visible_error_log(self):
        sync = tgs.sync_directories
        def interrupt(*dirs):
            if len(dirs) == 1 and (dirs[0]/"tgs.fill.paf").is_file() and (dirs[0]/"tgs.fill.paf").stat().st_size:
                raise OSError(errno.EIO, "injected native directory fsync failure")
            sync(*dirs)
        jobs, diag = self.failed(1, hooks=lambda: setattr(tgs, "sync_directories", interrupt))
        self.assertIn("injected native directory fsync failure", diag)
        self.assertNotIn("injected", next(jobs.rglob("part-0.log")).read_text())

    @verify_env.dict(os.environ, CGAT_STRICT_VERIFY="1")
    def test_unit_publish_replay_and_tamper(self):
        rc, jobs, native = self.execute(1)
        self.assertEqual(rc, 0, (native/"map.log").read_text())
        self.assertEqual(tgs.digest(native/"tgs.fill.paf"), SERIAL)
        receipt, = jobs.glob("native_units/*/"+tgs.RECEIPT)
        producer = tgs.checked_json(self.root, receipt)
        self.assertEqual(producer["schema_version"], 2)
        self.assertEqual(set(producer["artifacts"]), {"parallel.json", "stdout.paf", "stderr.log", "part-0.log", "part-1.log"})
        self.assertFalse(list(native.glob(".tgs-merge-*")))
        rc, jobs2, native2 = self.execute(2)
        self.assertEqual(rc, 0, (native2/"map.log").read_text())
        copy = tgs.checked_json(self.root, jobs2/"native_units"/producer["key"]/tgs.RECEIPT)
        self.assertEqual(copy["origin"]["receipt_sha256"], tgs.digest(receipt))
        self.assertEqual(tgs.digest(native2/"tgs.fill.paf"), SERIAL)
        (receipt.parent/"part-1.log").write_text("altered sealed diagnostic")
        rc, _, failed = self.execute(3)
        self.assertNotEqual(rc, 0)
        self.assertEqual((failed/"tgs.fill.paf").read_bytes(), b"")

    @verify_env.dict(os.environ, CGAT_STRICT_VERIFY="1")
    def test_mutations_across_worker_launch(self):
        def mutate(p):
            st = p.stat()
            p.chmod(0o600)
            p.write_bytes(re.sub(rb"(?m)^[ACGT]+$", lambda m: b"N"*len(m[0]), p.read_bytes()))
            os.utime(p, ns=(st.st_atime_ns, st.st_mtime_ns))
        for i, what in enumerate(("shard", "query", "original_query"), 10):
            with self.subTest(what=what):
                def worker(cmd, req, out, err):
                    if req["attempt"].endswith(":0"):
                        mutate({"shard": Path(cmd[-2]), "query": Path(cmd[-1]), "original_query": self.query}[what])
                    return subprocess.run(cmd, stdout=out, stderr=err).returncode
                _, diag = self.failed(i, runner=worker)
                self.assertRegex(diag, "input changed|source changed|live inputs")

    def test_configured_broker_failure_is_not_a_serial_license(self):
        env = dict(CGAT_RESOURCE_BROKER=str(self.root/"bad-socket"), CGAT_RESOURCE_SCOPE="fixture", CGAT_RESOURCE_TOKEN="fixture")
        _, diag = self.failed(1, env=env)
        self.assertIn("broker", diag.lower())
        try:
            from resource_broker import BrokerUnavailableError
        except ModuleNotFoundError:
            class BrokerUnavailableError(RuntimeError): pass
        def worker(cmd, req, out, err):
            if req["attempt"].endswith(":0"):
                return subprocess.run(cmd, stdout=out, stderr=err).returncode
            raise BrokerUnavailableError("injected supervision loss")
        _, diag = self.failed(2, runner=worker)
        self.assertIn("injected supervision loss", diag)

    def test_mixed_tail_failures_are_both_observed(self):
        barrier = threading.Barrier(2, timeout=5)
        def worker(cmd, req, out, err):
            i = int(req["attempt"].rsplit(":",1)[1])
            if i in (1,2):
                barrier.wait()
                if i == 1:
                    raise RuntimeError("lost supervisor")
                err.write(b"failed native worker\n")
                return 17
            return subprocess.run(cmd, stdout=out, stderr=err).returncode
        jobs, diag = self.failed(1, args=self.argv("6k"), runner=worker)
        self.assertIn("lost supervisor", diag)
        self.assertIn("exit 17", diag)
        self.assertEqual(next(jobs.rglob("failed-part-2.log")).read_bytes(), b"failed native worker\n")

    @verify_env.dict(os.environ, CGAT_STRICT_VERIFY="1")
    def test_invalid_native_evidence_never_restarts(self):
        for i, fault in enumerate(("malformed paf", "no terminal timing", "false stats", "index count", "cutoff"), 1):
            with self.subTest(fault=fault):
                def worker(cmd, req, out, err):
                    r = subprocess.run(cmd, capture_output=True, check=True)
                    raw = r.stderr
                    if fault == "no terminal timing":
                        raw = raw.split(b"\n[M::main] Real time:")[0]
                    elif fault == "false stats":
                        raw = re.sub(rb"(?m)^\[M::mm_idx_stat::.*; total length:", b"[M::mm_idx_stat::garbage] fabricated; total length:", raw)
                        raw += b"[M::mm_mapopt_update::0.001*1.00] mid_occ = 999 broken\n"
                    elif fault == "index count":
                        raw = raw.replace(b"index for 2 target", b"index for 1 target")
                    elif fault == "cutoff" and req["attempt"].endswith(":1"):
                        raw = raw.replace(b"mid_occ = 50", b"mid_occ = 51")
                    err.write(raw); out.write(r.stdout + (b"invalid row\n" if fault == "malformed paf" else b""))
                    return 0
                jobs, diag = self.failed(i, runner=worker)
                self.assertTrue(list(jobs.rglob("failed-part-*.log")), diag)

    def test_nonzero_exit_precedes_bad_grant(self):
        try:
            from resource_broker import BrokerClient
        except ImportError:
            self.skipTest("requires the shared broker client")
        def fail(client, cmd, *, req_dict, stdout, stderr):
            stderr.write(b"native exit 17 with a bad grant\n")
            return 17, {"cpu": 0}
        env = dict(CGAT_RESOURCE_BROKER=str(self.root/"fixture"), CGAT_RESOURCE_SCOPE="fixture", CGAT_RESOURCE_TOKEN="fixture")
        _, diag = self.failed(1, env=env, hooks=lambda: setattr(BrokerClient, "run_supervised", fail))
        self.assertIn("exit 17", diag)

    def test_scratch_reservations_span_staging_to_publication(self):
        active = []
        reserve, stage, replace = tgs.scratch_budget, tgs.staged_input, os.replace
        @contextmanager
        def tracked(parent, size):
            with reserve(parent, size):
                active.append(size)
                try:
                    yield
                finally:
                    active.pop()
        def staged(*args):
            self.assertEqual(len(active), 2)
            return stage(*args)
        def publish(src, dst):
            if Path(dst).name == "tgs.fill.paf":
                self.assertEqual(len(active), 2)
            return replace(src, dst)
        def hooks():
            tgs.scratch_budget, tgs.staged_input, os.replace = tracked, staged, publish
        rc, _, native = self.execute(1, hooks=hooks)
        self.assertEqual(rc, 0, (native/"map.log").read_text())

    def test_zero_minimizers_and_unbounded_opt_in(self):
        fasta(self.target, [("empty", "N"*6500), ("hit", self.a[:6500])]); fasta(self.query, [("q", self.a[:3000])])
        args = self.argv("6k")
        serial, occ = self.native(args)
        self.assertEqual(occ, [500, 500]); self.assertTrue(serial)
        rc, jobs, native = self.execute(1, args=args, env={"CGAT_TGS_PARALLEL_PARTS":"9"*5000})
        self.assertEqual(rc, 0, (native/"map.log").read_text())
        self.assertEqual((native/"tgs.fill.paf").read_bytes(), serial)
        self.assertEqual(tgs.checked_json(self.root, next(jobs.rglob(tgs.MANIFEST)))["mid_occ"], 500)

    def test_publication_boundary_and_partial_replay(self):
        seal = tgs.seal
        def sabotage(path, value):
            seal(path, value)
            if path.name == tgs.MANIFEST:
                (path.parent/"part-0.log").write_bytes(b"altered after manifest closure\n")
        self.failed(1, hooks=lambda: setattr(tgs, "seal", sabotage))
        rc, producer, native = self.execute(2)
        self.assertEqual(rc, 0, (native/"map.log").read_text())
        original = tgs.shutil.copyfileobj
        def interrupt(src, dst, length=0):
            if Path(src.name).name == "stdout.paf":
                dst.write(src.read(8)); raise OSError("forced interruption after 8 bytes")
            return original(src, dst, length)
        _, diag = self.failed(3, hooks=lambda: setattr(tgs.shutil, "copyfileobj", interrupt))
        self.assertIn("after 8 bytes", diag)
        self.assertEqual(tgs.digest(next(producer.rglob("stdout.paf"))), SERIAL)

    def test_symlinks_stay_on_serial_path(self):
        for i, what in enumerate(("target", "query", "parent"), 1):
            def aliases(native):
                (native/"data").mkdir()
                t, q = native/"data/t", native/"data/q"
                shutil.copyfile(self.target, t); shutil.copyfile(self.query, q)
                if what == "parent":
                    (native/"alias").symlink_to(native/"data", target_is_directory=True)
                    return native/"alias/t", q
                (native/"alias").symlink_to(t if what == "target" else q)
                return (native/"alias", q) if what == "target" else (t, native/"alias")
            rc, jobs, native = self.execute(i, inputs=aliases)
            self.assertEqual(rc, 0, (native/"map.log").read_text())
            self.assertEqual(tgs.checked_json(self.root, next(jobs.rglob(tgs.RECEIPT)))["schema_version"], 1)
            self.assertEqual(tgs.digest(native/"tgs.fill.paf"), SERIAL)

    @verify_env.dict(os.environ, CGAT_STRICT_VERIFY="1")
    def test_resealed_false_provenance_is_not_a_cache_miss(self):
        rc, jobs, native = self.execute(1)
        self.assertEqual(rc, 0, (native/"map.log").read_text())
        receipt = next(jobs.rglob(tgs.RECEIPT)); manifest = receipt.parent/tgs.MANIFEST
        v, m = tgs.checked_json(self.root, receipt), tgs.checked_json(self.root, manifest)
        m["parts"][0]["target_sha256"] = "0"*64
        tgs.seal(manifest, m); v["artifacts"][tgs.MANIFEST] = tgs.digest(manifest); tgs.seal(receipt,v)
        _, diag = self.failed(2)
        self.assertIn("live inputs", diag)
        v["execution"]["computed"] = False; tgs.seal(receipt,v)
        _, diag = self.failed(3)
        self.assertIn("sealed parallel producer", diag)

    def test_independent_summary_anchor(self):
        rc, jobs, native = self.execute(1)
        self.assertEqual(rc, 0, (native/"map.log").read_text())
        store = tgs.TgsUnits(tgs.checked_json(self.root, jobs/tgs.REQUEST))
        owner = tgs.checked_json(self.root, jobs/tgs.OWNER)
        tgs.seal(jobs/tgs.OWNER, dict(owner, status="finished", returncode=0))
        store.write_summary(0)
        receipt = next(jobs.rglob(tgs.RECEIPT)); v = tgs.checked_json(self.root, receipt)
        v["execution"]["seconds"] += 1; tgs.seal(receipt,v)
        self.failed(2)

    def test_dpc_nfs_fsync_before_bound_stamp_and_external_lease_anchors(self):
        orig_fsync, orig_stamp, orig_reserve, orig_unlink = (
            tgs.os.fsync, tgs.bound_stamp, tgs.scratch_budget, Path.unlink
        )
        for run_no, strict in ((1, "0"), (2, "1")):
            trace_file = self.root / f"dpc_trace_{run_no}.jsonl"
            fsynced_fds = set()

            def record(kind, value):
                with trace_file.open("a") as out:
                    out.write(json.dumps([kind, value]) + "\n")

            def tracked_fsync(fd):
                fsynced_fds.add(fd)
                return orig_fsync(fd)

            def tracked_stamp(stream, path, expected=None):
                if path.name.startswith("part-") and path.suffix in (".paf", ".log") and expected is None:
                    self.assertIn(stream.fileno(), fsynced_fds)
                    record("fsync_before_stamp", path.name)
                return orig_stamp(stream, path, expected)

            @contextmanager
            def tracked_reserve(parent, size):
                # Never anchor scratch_budget inside ephemeral tempdirs that rmtree before leases close.
                self.assertFalse(parent.name.startswith("parts-"), f"ephemeral scratch dir: {parent}")
                self.assertFalse(parent.name.startswith(".tgs-streams-"), f"ephemeral stream dir: {parent}")
                record("reserve_anchor", parent.name)
                with orig_reserve(parent, size):
                    yield

            def checked_unlink(self_path, *args, **kwargs):
                if self_path.name.startswith("part-") and self_path.suffix == ".fa":
                    target_str = str(self_path.resolve())
                    open_links = []
                    for fd_entry in Path("/proc/self/fd").iterdir():
                        try:
                            if os.readlink(fd_entry) == target_str:
                                open_links.append(fd_entry.name)
                        except OSError:
                            pass
                    self.assertEqual(open_links, [], f"part file still open when unlinked: {open_links}")
                    record("closed_before_unlink", self_path.name)
                return orig_unlink(self_path, *args, **kwargs)

            def hooks():
                tgs.os.fsync = tracked_fsync
                tgs.bound_stamp = tracked_stamp
                tgs.scratch_budget = tracked_reserve
                Path.unlink = checked_unlink

            rc, _, native = self.execute(run_no, env={"CGAT_STRICT_VERIFY": strict}, hooks=hooks)
            self.assertEqual(rc, 0, (native/"map.log").read_text())
            rows = [json.loads(line) for line in trace_file.read_text().splitlines()]
            anchors = [v for k, v in rows if k == "reserve_anchor"]
            self.assertGreaterEqual(len(anchors), 2, rows)
            if run_no == 1:
                self.assertTrue(any(k == "fsync_before_stamp" for k, _ in rows), rows)
                self.assertTrue(any(k == "closed_before_unlink" for k, _ in rows), rows)


if __name__ == "__main__":
    unittest.main()
