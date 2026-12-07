"""Local, unprivileged fixture gates for raw-cache transport and memory accounting."""

from concurrent.futures import ThreadPoolExecutor
import errno
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from server.tests import test_grt_repair_stages as stages
from server.tools.lgz_core import (
    job_headroom as meter,
    memory_scope as scopes,
    raw_cache,
)

G = 1 << 30
TOOLS = Path(__file__).resolve().parents[1] / "tools"
sys.path.insert(0, str(TOOLS))
from lgz_mummer_prewarm import shard, assign, Record, index_fasta, emit


class UniversalMeter(unittest.TestCase):
    def proc(self, p, v2=True, member="/slurm/uid_1000/job_42/step_0"):
        proc = p / "proc"
        (proc / "self").mkdir(parents=True)
        mount = p / "cg"
        leaf = mount / member[1:]
        leaf.mkdir(parents=True)
        (proc / "meminfo").write_text("MemTotal:       33554432 kB\n")
        (proc / "self/cgroup").write_text(
            ("0::" if v2 else "1:memory:") + member + "\n"
        )
        (proc / "self/mountinfo").write_text(
            f"1 0 0:1 / {mount} rw - "
            + ("cgroup2 rw rw" if v2 else "cgroup rw rw,memory")
            + "\n"
        )
        for d in (leaf, *leaf.parents):
            for k, v in (
                {
                    "memory.max": 16 * G,
                    "memory.current": 3 * G,
                    "memory.events": "max 0\noom 0\noom_kill 0",
                }
                if v2
                else {
                    "memory.limit_in_bytes": 16 * G,
                    "memory.usage_in_bytes": 3 * G,
                    "memory.failcnt": 0,
                }
            ).items():
                (d / k).write_text(str(v))
            if d == mount:
                break
        return proc, leaf

    def test_cgroup_native_v1_v2_and_caps(self):
        for v2, path in (
            (True, "/docker/cid"),
            (False, "/kubepods.slice/pod1"),
            (True, "/slurm/uid_1000/job_42/step_0"),
        ):
            with self.subTest(path=path), tempfile.TemporaryDirectory() as td:
                proc, d = self.proc(Path(td), v2, path)
                grant = (None, "scheduler_unavailable", None)
                s = meter.fast_job_sample(grant, proc=proc, env={})
                self.assertEqual((s.limit, s.own, s.membership), (16 * G, 13 * G, path))
                s = meter.fast_job_sample(
                    grant, proc=proc, env={"GPM_JOB_MEMORY_LIMIT_BYTES": str(12 * G)}
                )
                self.assertEqual((s.limit, s.own), (12 * G, 9 * G))
                if v2:
                    (d / "memory.swap.current").write_text("1")
                    self.assertIsNone(meter.fast_job_sample(grant, proc=proc, env={}))

    def test_cold_donau_verified_limit_is_not_an_empty_job(self):
        from server.tools.lgz_core import repair_mummer as engine
        from contextlib import ExitStack
        from threading import Event
        from unittest.mock import Mock
        import time

        with ExitStack() as stack:
            stack.enter_context(patch.dict(os.environ, GPM_MUMMER_GATE_MODE="auto"))
            stack.enter_context(
                patch.object(meter.resources, "_donau_job_id", return_value="12")
            )
            grant = (None, "donau", 40 * G)
            probe = stack.enter_context(
                patch.object(meter, "scheduler_headroom", return_value=grant)
            )
            fast = meter.ProcSample(
                time.monotonic(), 40 * G, 33 * G, 33 * G, 100 * G, 0, "/job"
            )
            reads = stack.enter_context(
                patch.object(meter, "fast_job_sample", side_effect=[None, fast])
            )
            stack.enter_context(
                patch.object(engine.mummer_attempt, "capable", return_value=True)
            )
            stack.enter_context(patch.object(engine.time, "sleep"))
            # Prevent an asynchronous epoch racing the two-call initialization fixture.
            stack.enter_context(
                patch.object(
                    engine.mummer_controller.Controller, "_loop", return_value=None
                )
            )
            g = engine.configured_gate(
                Mock(),
                2,
                [1, 2],
                meter.Sample(None, "none", 100 * G, None, "scheduler_unavailable"),
                Event(),
                stack,
            )
            self.assertEqual(g.mode, "adaptive")
            self.assertIs(g.sample, fast)
            probe.assert_called_once_with(include_limit=True)
            self.assertIn(unittest.mock.call(grant), reads.call_args_list)

    def test_adapters(self):
        with tempfile.TemporaryDirectory() as td:
            proc, _ = self.proc(Path(td))
            cap = lambda env: scopes.declared_cap(env, proc)
            self.assertEqual(
                cap(
                    dict(
                        SLURM_JOB_ID="42",
                        SLURM_MEM_PER_CPU="8192",
                        SLURM_CPUS_ON_NODE="2",
                    )
                ),
                (16 * G, "slurm"),
            )
            with self.assertRaises(ValueError):
                cap(dict(SLURM_JOB_ID="43", SLURM_MEM_PER_NODE="16384"))
            self.assertEqual(
                cap(
                    dict(
                        LSB_JOBID="2",
                        LSB_DJOB_MEMLIMIT="1048576",
                        LSB_MEMLIMIT_ENFORCE="Y",
                    )
                ),
                (G, "lsf"),
            )
            self.assertEqual(
                cap(dict(LSB_JOBID="2", LSB_MEMLIMIT_ENFORCE="Y")), (None, None)
            )
            self.assertEqual(
                cap(dict(PBS_JOBID="2.s", PBS_JOB_MEMORY_LIMIT_BYTES=str(G))),
                (G, "pbs"),
            )
            self.assertEqual(
                cap(dict(JOB_ID="3", SGE_JOB_MEMORY_LIMIT_BYTES=str(G))), (G, "sge")
            )
            for val in ("0", "1", "-2", "garbage", str(33 * G)):
                with self.assertRaises(ValueError):
                    cap({"GPM_JOB_MEMORY_LIMIT_BYTES": val})

    def test_proc_fallback_not_eviction_proof_and_stale_room_is_only_a_bound(self):
        group = "/batch/container_12_rg0_e01"
        with tempfile.TemporaryDirectory() as td:
            proc, _ = self.proc(Path(td), False, group)
            caller = os.getpid()
            pages = G // os.sysconf("SC_PAGE_SIZE")
            for pid, ppid in ((caller, 1), (caller + 1, caller), (caller + 2, 1)):
                d = proc / str(pid)
                d.mkdir()
                (d / "stat").write_text(f"{pid} (name) S {ppid} " + "0 " * 17 + "428 0")
                (d / "statm").write_text(f"{pages} {pages}")
                (d / "cgroup").write_text(
                    "1:memory:" + (group if pid != caller + 2 else "/other")
                )
            with patch.object(scopes, "hierarchy", side_effect=PermissionError()):
                grant = (G, "donau", 8 * G)
                s = meter.fast_job_sample(grant, proc=proc, env={})
                self.assertIsInstance(s, meter.JobProcSample)
                self.assertEqual((s.own, s.bound), (6 * G, G))
                (proc / str(caller + 1) / "statm").write_text("0 0")
                t = meter.fast_job_sample(grant, proc=proc, env={})
                self.assertGreater(t.own, s.own)
                self.assertEqual(t.bound, s.bound)
                self.assertEqual(scopes.process_rss(proc, group, pid=caller), G)
                read = Path.read_bytes

                def deny_statm(path):
                    if path.name == "statm":
                        raise PermissionError("masked by procfs")
                    return read(path)

                with patch.object(Path, "read_bytes", deny_statm):
                    self.assertIsNone(meter.fast_job_sample(grant, proc=proc, env={}))
                (proc / str(caller) / "statm").unlink()
                self.assertIsNone(meter.fast_job_sample(grant, proc=proc, env={}))

    def test_donau_cli_fallback_and_declared_cap_with_donau_cgroup(self):
        group = "/batch/container_99_rg0_e01"
        with tempfile.TemporaryDirectory() as td:
            proc, _ = self.proc(Path(td), False, group)
            caller = os.getpid()
            pages = G // os.sysconf("SC_PAGE_SIZE")
            d = proc / str(caller)
            d.mkdir()
            (d / "stat").write_text(f"{caller} (name) S 1 " + "0 " * 17 + "428 0")
            (d / "statm").write_text(f"{pages} {pages}")
            (d / "cgroup").write_text("1:memory:" + group)
            with patch.object(scopes, "hierarchy", side_effect=PermissionError()):
                # Duplicate bind mounts of the exact same cgroup superblock (e.g. /sys/fs/cgroup/memory
                # and legacy /cgroup/memory on RHEL/openEuler) must collapse to one scope, whereas two
                # distinct superblocks (0:1 vs 0:2) must still decline ambiguous mounting.
                orig_mountinfo = (proc / "self/mountinfo").read_text()
                alias = Path(td) / "legacy_cg_memory"
                (proc / "self/mountinfo").write_text(
                    f"99 0 0:1 / {alias} rw - cgroup rw rw,memory\n" + orig_mountinfo
                )
                s_dup = meter.fast_job_sample(
                    (None, "donau", 8 * G),
                    proc=proc,
                    env={"GPM_JOB_MEMORY_LIMIT_BYTES": str(8 * G)},
                )
                self.assertIsInstance(s_dup, meter.JobProcSample)
                self.assertEqual((s_dup.limit, s_dup.own, s_dup.bound), (8 * G, 7 * G, 7 * G))

                (proc / "self/mountinfo").write_text(
                    f"99 0 0:2 / {alias} rw - cgroup rw rw,memory\n" + orig_mountinfo
                )
                self.assertIsNone(
                    meter.fast_job_sample(
                        (None, "donau", 8 * G),
                        proc=proc,
                        env={"GPM_JOB_MEMORY_LIMIT_BYTES": str(8 * G)},
                    )
                )
                (proc / "self/mountinfo").write_text(orig_mountinfo)

                # Even when scheduler_unavailable occurs in non-login PATH, explicit declared
                # byte cap on a Donau batch cgroup produces a valid JobProcSample.
                s = meter.fast_job_sample(
                    (None, "scheduler_unavailable", None),
                    proc=proc,
                    env={"GPM_JOB_MEMORY_LIMIT_BYTES": str(8 * G)},
                )
                self.assertIsInstance(s, meter.JobProcSample)
                self.assertEqual((s.limit, s.own, s.bound), (8 * G, 7 * G, 7 * G))

            # Also verify _scheduler_sample discovers CCS_CLI_HOME/bin/djob when PATH lacks djob.
            fake_cli = Path(td) / "cli"
            (fake_cli / "bin").mkdir(parents=True)
            djob_bin = fake_cli / "bin" / "djob"
            djob_bin.write_text("#!/bin/sh\nexit 0\n")
            djob_bin.chmod(0o755)
            djob_json = json.dumps({
                "data": {
                    "successData": [{
                        "taskExecNodes": "agent-ARM-10",
                        "resGroups": [{"nodeResUsages": [{"execNode": "agent-ARM-10", "memReal": 40 * 1024}]}],
                    }]
                }
            }).encode()
            with (
                patch.dict(os.environ, {"CCS_CLI_HOME": str(fake_cli)}, clear=False),
                patch.object(meter.resources, "_donau_job_id", return_value="99"),
                patch.object(meter.resources, "checked_job_allocation", return_value=(64, 320 * G)),
                patch.object(meter.shutil, "which", return_value=None),
                patch.object(meter.subprocess, "check_output", return_value=djob_json) as run_mock,
            ):
                room, src, lim = meter.scheduler_headroom(include_limit=True)
                self.assertEqual(src, "donau")
                self.assertEqual(lim, 320 * G)
                self.assertEqual(room, 280 * G)
                self.assertEqual(run_mock.call_args[0][0][0], str(djob_bin))

    def test_job_scoped_proc_sample_admits_quantile_workers_after_single_outlier(self):
        from server.tools.lgz_core.mummer_policy import Policy, Task

        now = 1000.0
        cohort = ("full", "recipe", "qsha", 22)
        for sample, min_expected, max_expected in (
            (meter.JobProcSample(now, 320 * G, 318 * G, 318 * G, 400 * G, 0, "/batch/container_12_rg0_e01"), 18, 64),
            (meter.ProcSample(now, 320 * G, 318 * G, 318 * G, 400 * G, 0, "/user.slice"), 1, 4),
        ):
            policy = Policy(sample, 64, 1 << 26, 32 * G)
            policy.width = 32
            for idx in range(40):
                policy.stats(Task(f"k{idx}", cohort, 4_000_000, 1 * G, idx)).observe(f"k{idx}", 1 * G, int(4.5 * G))
            policy.stats(Task("outlier", cohort, 4_000_000, 1 * G, 99)).observe("outlier", 1 * G, int(65.7 * G))
            active = []
            for idx in range(30):
                cand = Task(f"run-{idx}", cohort, 4_000_000, 1 * G, 100 + idx)
                if not policy.fits(cand, active, now):
                    break
                active.append((cand, int(4 * G), int(4.5 * G), int(4 * G)))
            self.assertGreaterEqual(len(active), min_expected)
            self.assertLessEqual(len(active), max_expected)


class CacheAndShards(unittest.TestCase):
    def test_array_forms_and_sparse_rejection(self):
        for env in (
            dict(
                SLURM_ARRAY_TASK_ID="4",
                SLURM_ARRAY_TASK_MIN="2",
                SLURM_ARRAY_TASK_STEP="2",
                SLURM_ARRAY_TASK_MAX="6",
            ),
            dict(LSB_JOBINDEX="2", LSB_JOBINDEX_END="3"),
            dict(PBS_ARRAY_INDEX="2", GPM_SHARD_COUNT="3"),
            dict(
                SGE_TASK_ID="3",
                SGE_TASK_FIRST="1",
                SGE_TASK_LAST="5",
                SGE_TASK_STEPSIZE="2",
            ),
            dict(GPM_SHARD_INDEX="2", GPM_SHARD_COUNT="3"),
        ):
            self.assertEqual(shard("auto", env), (2, 3))
        with self.assertRaises(ValueError):
            shard(
                "auto",
                dict(
                    SLURM_ARRAY_TASK_ID="0",
                    SLURM_ARRAY_TASK_MIN="0",
                    SLURM_ARRAY_TASK_MAX="9",
                    SLURM_ARRAY_TASK_COUNT="2",
                ),
            )
        with self.assertRaises(ValueError):
            shard("0/2", {})
        rec = {
            k: Record(0, 0, v, k != "Z") for k, v in zip("ABCDEZ", [7, 4, 10, 5, 4, 18])
        }
        self.assertEqual(assign(rec, 1, 2), ["B", "C"])
        self.assertEqual(assign(rec, 2, 2), ["A", "D", "E"])

    def test_fasta_wrap_and_cross_line_gaps(self):
        from lgz_core.stage_cache import fasta_bytes

        with tempfile.TemporaryDirectory() as td:
            f = Path(td) / "q"
            f.write_bytes(b">a\n" + b"n" * 65 + b"\n" + b"N" * 35 + b"\n>b\nNNN\n")
            idx = index_fasta(f)
            self.assertTrue(idx["a"].gap)
            self.assertFalse(idx["b"].gap)
            self.assertEqual(
                emit(f, idx, idx),
                hashlib.sha256(
                    fasta_bytes([("a", "N" * 100), ("b", "NNN")])
                ).hexdigest(),
            )

    def test_streamed_window_bytes_match_owner_at_chunk_boundaries(self):
        import io
        import lgz_mummer_prewarm as warmer
        seq = "C"*((1<<20)-50) + "N"*((1<<20)+101) + "C"*1_200_000
        with tempfile.TemporaryDirectory() as td:
            path = Path(td)/"frozen.fa"
            path.write_text(">Q\n" + seq + "\n")
            rec = index_fasta(path)["Q"]
            windows = warmer.engine.screen_geometry("step1", rec.bp, warmer.gap_runs(path, rec))
            records, expected = warmer.engine.mummer_screen_windows("Q", "step1", seq)
            self.assertEqual(windows, expected)
            self.assertEqual(next(iter(windows.values()))["end"], (1<<21)+51+1_050_000)
            out = io.BytesIO()
            sha = warmer.emit_windows(path, rec, windows, out)
            data = warmer.engine.fasta_bytes(records)
            self.assertEqual(out.getvalue(), data)
            self.assertEqual(sha, hashlib.sha256(data).hexdigest())

    def test_simultaneous_publish_and_nonempty_race(self):
        with tempfile.TemporaryDirectory() as td:
            r = Path(td)
            src = r / "src"
            src.mkdir()
            (src / "coords").write_bytes(b"OK")
            (src / "cache.json").write_bytes(b"{}")
            dest = r / "pool/key"

            def verify(d):
                self.assertTrue(raw_cache.regular_entry(d, ["coords"]))
                self.assertEqual((d / "coords").read_bytes(), b"OK")

            def publish():
                return raw_cache.publish(src, dest, ["coords"], verify)

            with ThreadPoolExecutor(2) as pool:
                self.assertEqual(
                    sorted(
                        x.result() for x in [pool.submit(publish), pool.submit(publish)]
                    ),
                    [False, True],
                )
            ino = dest.stat().st_ino
            for err in (errno.EEXIST, errno.ENOTEMPTY):
                with (
                    patch("os.path.lexists", return_value=False),
                    patch.object(
                        raw_cache, "install_new", side_effect=OSError(err, "race")
                    ),
                ):
                    self.assertTrue(publish())
            (dest / "coords").unlink()
            (dest / "coords").symlink_to(src / "coords")
            with self.assertRaises(AssertionError):
                publish()
            self.assertEqual(dest.stat().st_ino, ino)
            self.assertEqual(list(dest.parent.glob(".publish-*")), [])

    @unittest.skipUnless(sys.platform.startswith("linux"), "Linux cache transport")
    def test_two_process_publish_verifies_the_winner(self):
        import multiprocessing
        ctx = multiprocessing.get_context("fork")
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            dest = root/"raw_mummer_screen"/"v1"/"key"
            barrier = ctx.Barrier(2)
            results = ctx.Queue()
            def writer(label):
                src = root/label
                src.mkdir()
                (src/"result.coords").write_text(label)
                (src/"cache.json").write_text("{}")
                checked = []
                def verify(path):
                    checked.append((path/"result.coords").read_text())
                    if path != dest:
                        barrier.wait(5)
                race = raw_cache.publish(src, dest, ["result.coords"], verify)
                results.put((label,race,checked))
            children = [ctx.Process(target=writer,args=(k,)) for k in ("first","second")]
            for child in children:
                child.start()
            for child in children:
                child.join(10)
                self.assertEqual(child.exitcode,0)
            winner = (dest/"result.coords").read_text()
            for _ in children:
                label,race,checked = results.get(timeout=1)
                self.assertEqual(race, label != winner)
                self.assertEqual(checked, [label,winner] if race else [label])
            results.close()
            results.join_thread()

    def test_prewarm_rejects_faulty_sink_before_publication_or_dispatch(self):
        from types import SimpleNamespace
        import lgz_mummer_prewarm as warm
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp); ws = root / "ws"; ws.mkdir()
            d, q = ws / "d.fa", ws / "q.fa"
            d.write_bytes(b">D\nACGT\n"); q.write_bytes(b">Q\n" + b"N"*100 + b"\n")
            opts = SimpleNamespace(workspace=ws, cache_out=root/"cache", work_dir=root/"scratch",
                                   extra_raw_cache=[], import_from=[], threads=1, memory_limit_gib=None,
                                   shard="1/1", chromosomes=None, plan_only=False, verify_only=False,
                                   nucmer="unused", delta_filter="unused", show_coords="unused")
            emit = warm.emit
            def corrupt(path, index, names, out):
                self.assertEqual(path, d)
                class Sink:
                    def write(self, data):
                        return out.write(data.replace(b"ACGT", b"TTTT"))
                return emit(path, index, names, Sink())
            with patch.object(warm, "inputs", return_value=(q,d,[{"fasta_record_name":"D"}])), \
                    patch.object(warm.engine,"executable_identity",return_value={}), \
                    patch.object(warm, "emit", side_effect=corrupt) as writer, \
                    patch.object(warm.os, "replace", wraps=os.replace) as publish:
                with self.assertRaisesRegex(SystemExit, "partition digest"):
                    warm.run(opts)
            writer.assert_called_once()
            publish.assert_not_called()
            self.assertFalse(list(opts.work_dir.rglob("*.fa")))

    def test_window_warmer_build_verify_import_and_external_owner(self):
        from types import SimpleNamespace
        import lgz_mummer_prewarm as warm
        from server.tests.test_grt_mummer_parallel import MummerParallelTests
        fixture = MummerParallelTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        root, ws = fixture.root, fixture.server
        seq = "C"*1_100_000+"N"*100+"A"*1_100_000
        q = ws/"frozen-q.fa"
        q.write_bytes(warm.engine.fasta_bytes([("Q",seq)]))
        rows = [{k:"" for k in warm.engine.DONOR_MEMBER_FIELDS} | {"fasta_record_name": name}
                for name in fixture.members]
        out, imported = root/"one"/"raw_mummer_screen"/"v1", root/"two"/"raw_mummer_screen"/"v1"
        opts = dict(workspace=ws, cache_out=out, work_dir=root/"scratch", scope="gap-screen", extra_raw_cache=[],
                    extra_screen_cache=[], import_from=[], threads=2, memory_limit_gib=None, shard="1/1",
                    chromosomes=None, plan_only=False, verify_only=False, **{k.replace("-","_"):v["resolved"]
                    for k,v in fixture.tools.items()})
        def run(**kwargs):
            return warm.run(SimpleNamespace(**(opts|kwargs)))
        def stamp():
            return {p.relative_to(ws): (p.stat().st_ino,p.stat().st_mtime_ns) for p in ws.rglob("*")}
        before = stamp()
        with patch.object(warm, "inputs", return_value=(q, fixture.target, rows)), \
             patch.object(warm.engine, "executable_identity", side_effect=lambda p: fixture.identity(Path(p))), \
             patch.dict(os.environ, GPM_MUMMER_GATE_MODE="legacy"):
            self.assertEqual(run(plan_only=True)["missing"],3)
            self.assertFalse(out.exists())
            self.assertEqual(run(shard="2/2")["planned_screen"],0)
            self.assertEqual(run()["published"],3)
            self.assertEqual(run(verify_only=True)["hits"],3)
            self.assertEqual(run(cache_out=imported,import_from=[out])["published"],3)
            self.assertEqual(run(cache_out=root/"empty",extra_screen_cache=[imported],verify_only=True)["hits"],3)
            self.assertEqual(before, stamp())
        with patch.dict(os.environ,GPM_LGZ_EXTRA_RAW_MUMMER_SCREEN_CACHE=str(imported)):
            wrapper,_,_ = warm.engine.cached_mummer_chromosome(ws,"step1","Q","source",seq,[],fixture.donor_set,
                    fixture.members, fixture.lengths, fixture.tools, 2, True, "correction", "gap-screen")
        evidence = warm.engine.read_tsv(wrapper/"screen_partitions.tsv")
        self.assertEqual([row["evidence_origin"] for row in evidence], ["screen_raw_hit"]*3)
        self.assertEqual({row["input_key"] for row in evidence}, {p.name for p in imported.iterdir()})

    def test_private_warm_import_and_unmodified_step1_consumer(self):
        helper = stages.GrtRepairStagesTests()
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ws = helper.make_server(root)
            tools = helper.make_tools(root)
            out = root / "warm"
            imported = root / "imported"
            env = dict(
                os.environ,
                FAKE_GRT_MINIMAP_LOG=str(root / "minimap.log"),
                FAKE_GRT_MUMMER_LOG=str(root / "native.log"),
                GPM_MUMMER_GATE_MODE="legacy",
                PYTHONDONTWRITEBYTECODE="1",
            )
            opts = sum(
                (
                    ["--" + k.replace("_", "-"), str(v)]
                    for k, v in tools.items()
                    if k != "minimap2"
                ),
                [],
            )

            def warm(dst, *args, ok=True):
                cp = subprocess.run(
                    [
                        sys.executable,
                        str(TOOLS / "lgz_mummer_prewarm.py"),
                        "--workspace",
                        str(ws),
                        "--cache-out",
                        str(dst),
                        *opts,
                        *args,
                    ],
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                if ok:
                    self.assertEqual(cp.returncode, 0, cp.stderr)
                    return json.loads(cp.stdout)
                self.assertNotEqual(cp.returncode, 0)

            def stamp():
                return {
                    p.relative_to(ws): (p.stat().st_mtime_ns, p.stat().st_size)
                    for p in ws.rglob("*")
                }

            reference = root / "cold-reference"
            shutil.copytree(ws, reference)
            before = stamp()
            plan = warm(out, "--plan-only")
            self.assertEqual(plan, warm(out,"--scope","full","--plan-only"))
            screen = root/"screen"/"raw_mummer_screen"/"v1"
            preview = warm(screen,"--scope","gap-screen","--plan-only")
            self.assertEqual(preview["scope"], "gap-screen")
            self.assertFalse(screen.exists())
            warm(out/"raw_mummer"/"v1","--scope","gap-screen","--plan-only",ok=False)
            self.assertGreater(plan["missing"], 0)
            self.assertFalse(out.exists())
            warm(ws / "forbidden", ok=False)
            cold = warm(out)
            self.assertEqual(cold["published"], plan["missing"])
            self.assertEqual(warm(out, "--verify-only")["missing"], 0)
            self.assertEqual(
                warm(imported, "--import-from", str(out))["published"],
                cold["published"],
            )
            self.assertEqual(before, stamp())
            native = (root / "native.log").read_bytes()
            env["GPM_LGZ_EXTRA_RAW_MUMMER_CACHE"] = str(imported)
            cp = subprocess.run(
                [
                    sys.executable,
                    str(TOOLS / "lgz_step1.py"),
                    "--server-dir",
                    str(ws),
                    "--minimap2",
                    str(tools["minimap2"]),
                    *opts,
                    "--threads",
                    "2",
                    "--step1-mummer-scope",
                    "full",
                ],
                env=env,
                text=True,
                capture_output=True,
                timeout=30,
            )
            self.assertEqual(cp.returncode, 0, cp.stderr)
            self.assertIn("CACHE_HIT", cp.stdout)
            self.assertEqual((root / "native.log").read_bytes(), native)
            self.assertTrue((ws / "grt/checkpoints/step1.json").exists())
            cmd = list(cp.args)
            cmd[cmd.index(str(ws))] = str(reference)
            del env["GPM_LGZ_EXTRA_RAW_MUMMER_CACHE"]
            ref = subprocess.run(
                cmd, env=env, text=True, capture_output=True, timeout=30
            )
            self.assertEqual(ref.returncode, 0, ref.stderr)
            cold_root = reference / "grt/cache/step12/raw_mummer/v1"
            self.assertEqual(
                {p.name for p in cold_root.iterdir()}, {p.name for p in out.iterdir()}
            )
            for entry in cold_root.iterdir():
                warm = (out / entry.name / "result.coords").read_bytes()
                self.assertEqual(
                    warm, (imported / entry.name / "result.coords").read_bytes()
                )
                self.assertIn(
                    warm,
                    [
                        p.read_bytes()
                        for p in (ws / "grt/cache/step12/step1/mummer").glob(
                            "*/*/result.coords"
                        )
                    ],
                )
                # Native show-coords puts its two actual FASTA paths on line 1.
                # Preserve that line on transport; for independent cold runs,
                # compare their content-addressed basenames and ALL remaining bytes.
                ch, cb = (entry / "result.coords").read_bytes().split(b"\n", 1)
                wh, wb = warm.split(b"\n", 1)
                self.assertEqual(
                    [os.path.basename(x) for x in ch.split()],
                    [os.path.basename(x) for x in wh.split()],
                )
                self.assertIn(b"99.00", wb)
                self.assertEqual(cb, wb)
            self.assertEqual(
                (reference / "grt/q/q1.fa").read_bytes(),
                (ws / "grt/q/q1.fa").read_bytes(),
            )
            # A forged self-consistent hash manifest is not coordinate validation.
            entry = next(imported.iterdir())
            coords = entry / "result.coords"
            coords.write_bytes(coords.read_bytes().replace(b"Chr01", b"NotThisQuery"))
            receipt = entry / "cache.json"
            row = json.loads(receipt.read_bytes())
            row["output_hashes"]["result.coords"] = hashlib.sha256(
                coords.read_bytes()
            ).hexdigest()
            receipt.write_text(json.dumps(row))
            warm_result = subprocess.run(
                [
                    sys.executable,
                    str(TOOLS / "lgz_mummer_prewarm.py"),
                    "--workspace",
                    str(ws),
                    "--cache-out",
                    str(imported),
                    "--verify-only",
                    *opts,
                ],
                env=env,
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertNotEqual(warm_result.returncode, 0)
            self.assertIn("coords query is not Chr01", warm_result.stderr)
