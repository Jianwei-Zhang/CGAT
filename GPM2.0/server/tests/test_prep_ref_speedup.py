#!/usr/bin/env python3
"""Unit and integration tests for prepare.sh staging/indexing and parallel ref:* execution."""

from __future__ import annotations

import csv
import gzip
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

SERVER_DIR = Path(__file__).resolve().parents[1]
TOOLS_DIR = SERVER_DIR / "tools"
PREPARE_SH = SERVER_DIR / "prepare.sh"
RUNNER_PY = TOOLS_DIR / "run_all_runner.py"

if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

from alignment_tasks import _fai_record_lengths, query_profile, query_threads  # noqa: E402
from run_all_runner import (  # noqa: E402
    Runner,
    RunnerError,
    WorkspaceLock,
    load_plan,
    ref_concurrency_limit,
)
from run_outer_checkpoints import OuterCheckpointManager  # noqa: E402
from workspace_layout import workspace_join  # noqa: E402
from server.tests import test_run_all_runner as _runner_tests  # noqa: E402


GIB = 1 << 30


def _write_fasta_and_fai(path: Path, records: list[tuple[str, str]], *, line_width: int = 10) -> Path:
    """Write a wrapped FASTA and a matching valid .fai file without external binaries."""
    fai = path.with_name(f"{path.name}.fai")
    offset = 0
    fasta_chunks: list[bytes] = []
    fai_lines: list[str] = []
    for name, seq in records:
        header = f">{name} description\n".encode("utf-8")
        fasta_chunks.append(header)
        offset += len(header)
        seq_start = offset
        lines = [seq[i : i + line_width] for i in range(0, len(seq), line_width)] or [""]
        for chunk in lines:
            row = (chunk + "\n").encode("utf-8")
            fasta_chunks.append(row)
            offset += len(row)
        line_bases = min(line_width, len(seq)) if seq else 0
        line_bytes = line_bases + 1 if seq else 0
        fai_lines.append(f"{name}\t{len(seq)}\t{seq_start}\t{line_bases}\t{line_bytes}\n")
    path.write_bytes(b"".join(fasta_chunks))
    fai.write_text("".join(fai_lines), encoding="utf-8")
    # Ensure fai mtime_ns >= fasta mtime_ns
    st = path.stat()
    os.utime(fai, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))
    return fai


class AlignmentTasksFaiFastPathTests(unittest.TestCase):
    def test_fai_fast_path_matches_fasta_fallback_identically(self):
        records = [
            ("ctg1", "A" * 125),
            ("ctg2", "C" * 37),
            ("ctg3", "G" * 512),
            ("ctg4", "T" * 19),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fa_with_fai = root / "with_fai.fa"
            fa_no_fai = root / "no_fai.fa"
            _write_fasta_and_fai(fa_with_fai, records, line_width=20)
            fa_no_fai.write_bytes(fa_with_fai.read_bytes())

            for budget in (1, 2, 4, 8, 32):
                self.assertEqual(
                    query_threads(fa_with_fai, "minimap2", budget),
                    query_threads(fa_no_fai, "minimap2", budget),
                )
            self.assertEqual(query_threads(fa_with_fai, "nucmer", 16), 16)
            self.assertEqual(query_profile(fa_with_fai), query_profile(fa_no_fai))
            self.assertEqual(_fai_record_lengths(fa_with_fai), [125, 37, 512, 19])
            self.assertIsNone(_fai_record_lengths(fa_no_fai))

    def test_fai_fast_path_avoids_reading_fasta_bytes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fa = root / "sample.fa"
            _write_fasta_and_fai(fa, [("c1", "A" * 80), ("c2", "C" * 20)])
            # If query_threads / query_profile tried to open sample.fa, this would fail.
            real_open = Path.open

            def guarded_open(self_path, *args, **kwargs):
                if self_path == fa:
                    raise AssertionError("FASTA was scanned despite valid fresh .fai")
                return real_open(self_path, *args, **kwargs)

            with patch.object(Path, "open", guarded_open):
                self.assertEqual(query_threads(fa, "minimap2", 16), 2)
                self.assertEqual(query_profile(fa), (100, 0.8))

    def test_falls_back_when_fai_is_stale_empty_or_malformed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fa = root / "sample.fa"
            fai = _write_fasta_and_fai(fa, [("c1", "A" * 50), ("c2", "G" * 50)])

            # 1) Stale .fai (older mtime than FASTA, with intentionally wrong lengths)
            fai.write_text("c1\t9999\t4\t9999\t10000\n", encoding="utf-8")
            st = fa.stat()
            os.utime(fai, ns=(st.st_atime_ns, st.st_mtime_ns - 5_000_000_000))
            self.assertIsNone(_fai_record_lengths(fa))
            self.assertEqual(query_threads(fa, "minimap2", 10), 2)
            self.assertEqual(query_profile(fa), (100, 0.5))

            # 2) Empty .fai
            fai.write_text("", encoding="utf-8")
            os.utime(fai, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000_000))
            self.assertIsNone(_fai_record_lengths(fa))
            self.assertEqual(query_profile(fa), (100, 0.5))

            # 3) Malformed .fai
            fai.write_text("bad_line_without_tabs\n", encoding="utf-8")
            os.utime(fai, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000_000))
            self.assertIsNone(_fai_record_lengths(fa))
            self.assertEqual(query_threads(fa, "minimap2", 10), 2)
            self.assertEqual(query_profile(fa), (100, 0.5))

            # 4) Zero-length records raise ValueError in query_profile
            empty_fa = root / "empty_records.fa"
            empty_fa.write_text(">only_header\n", encoding="utf-8")
            empty_fai = empty_fa.with_name("empty_records.fa.fai")
            empty_fai.write_text("only_header\t0\t13\t0\t0\n", encoding="utf-8")
            with self.assertRaises(ValueError):
                query_profile(empty_fa)


class PrepareParallelStagingTests(unittest.TestCase):
    @staticmethod
    def _extract_prepare_function(func_name: str, next_func_name: str) -> str:
        text = PREPARE_SH.read_text(encoding="utf-8")
        start = text.index(f"{func_name}() {{")
        end = text.index(f"\n{next_func_name}() {{", start)
        return text[start:end]

    def test_collect_reference_chr_names_uses_fai_and_falls_back_when_stale(self):
        body = self._extract_prepare_function("collect_reference_chr_names", "stage_datasets_parallel")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ref = root / "ref.fa"
            fai = _write_fasta_and_fai(ref, [("chr1", "ACGT" * 5), ("chr2", "TGCA" * 5), ("chrX", "AAAA")])

            script = root / "run.sh"
            script.write_text(f"#!/usr/bin/env bash\nset -euo pipefail\n{body}\ncollect_reference_chr_names \"$1\"\n", encoding="utf-8")

            # Fresh .fai path
            fast = subprocess.run(["bash", str(script), str(ref)], capture_output=True, text=True, check=True)
            self.assertEqual(fast.stdout.splitlines(), ["chr1", "chr2", "chrX"])

            # Missing .fai fallback
            fai.unlink()
            fallback = subprocess.run(["bash", str(script), str(ref)], capture_output=True, text=True, check=True)
            self.assertEqual(fallback.stdout.splitlines(), ["chr1", "chr2", "chrX"])

            # Stale .fai fallback (wrong contents in stale .fai must be ignored)
            fai.write_text("stale_chr\t10\t5\t10\t11\n", encoding="utf-8")
            st = ref.stat()
            os.utime(fai, ns=(st.st_atime_ns, st.st_mtime_ns - 5_000_000_000))
            stale = subprocess.run(["bash", str(script), str(ref)], capture_output=True, text=True, check=True)
            self.assertEqual(stale.stdout.splitlines(), ["chr1", "chr2", "chrX"])

    def test_stage_datasets_parallel_respects_worker_cap_and_fails_fast(self):
        body = self._extract_prepare_function("stage_datasets_parallel", "write_package_metadata")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tracker = root / "track.py"
            tracker.write_text(
                "import fcntl, json, sys, time\n"
                "from pathlib import Path\n"
                "root = Path(sys.argv[1])\n"
                "ds = sys.argv[2]\n"
                "delay = float(sys.argv[3])\n"
                "def update(delta):\n"
                "    with (root / 'lock').open('w') as lk:\n"
                "        fcntl.flock(lk, fcntl.LOCK_EX)\n"
                "        p = root / 'stats.json'\n"
                "        d = json.loads(p.read_text()) if p.exists() else {'active': 0, 'peak': 0, 'done': []}\n"
                "        d['active'] += delta\n"
                "        d['peak'] = max(d['peak'], d['active'])\n"
                "        if delta < 0: d['done'].append(ds)\n"
                "        p.write_text(json.dumps(d))\n"
                "update(1)\n"
                "time.sleep(delay)\n"
                "update(-1)\n",
                encoding="utf-8",
            )
            harness = root / "harness.sh"
            harness.write_text(
                "#!/usr/bin/env bash\n"
                "set -euo pipefail\n"
                "die() { echo \"ERROR: $*\" >&2; exit 1; }\n"
                "cgat_workspace_path() { printf '%s/%s\\n' \"$1\" \"$2\"; }\n"
                f"WORK_ROOT={str(root)!r}\n"
                "mkdir -p \"$WORK_ROOT/data/datasets\"\n"
                "THREADS=16\n"
                "DATASET_NAMES=(ds1 ds2 ds3 ds4 ds5 ds6 ds7 ds8)\n"
                "DATASET_SRCS=(0.15 0.05 0.15 0.05 0.15 0.05 0.05 0.05)\n"
                "materialize_fasta_input() {\n"
                f"  python3 {str(tracker)!r} \"$WORK_ROOT\" \"$(basename \"$2\" .fa)\" \"$1\"\n"
                "  printf '>s\\nACGT\\n' > \"$2\"\n"
                "}\n"
                "ensure_fai() { printf 's\\t4\\t3\\t4\\t5\\n' > \"${1}.fai\"; }\n"
                f"{body}\n"
                "stage_datasets_parallel\n",
                encoding="utf-8",
            )
            res = subprocess.run(["bash", str(harness)], capture_output=True, text=True, check=True)
            self.assertEqual(res.returncode, 0, res.stderr)
            stats = json.loads((root / "stats.json").read_text(encoding="utf-8"))
            self.assertGreaterEqual(stats["peak"], 2, "datasets should stage in parallel")
            self.assertLessEqual(stats["peak"], 6, "concurrency must be capped at min(THREADS, 6)")
            self.assertEqual(len(stats["done"]), 8)

            # Fail-fast test: ds2 fails immediately while ds1 sleeps 30s -> must abort quickly
            fail_harness = root / "fail_harness.sh"
            fail_harness.write_text(
                "#!/usr/bin/env bash\n"
                "set -euo pipefail\n"
                "die() { echo \"ERROR: $*\" >&2; exit 1; }\n"
                "cgat_workspace_path() { printf '%s/%s\\n' \"$1\" \"$2\"; }\n"
                f"WORK_ROOT={str(root)!r}\n"
                "THREADS=4\n"
                "DATASET_NAMES=(slow1 bad2 slow3)\n"
                "DATASET_SRCS=(slow bad slow)\n"
                "materialize_fasta_input() {\n"
                "  if [[ \"$1\" == bad ]]; then die 'corrupt dataset'; fi\n"
                "  sleep 30\n"
                "}\n"
                "ensure_fai() { :; }\n"
                f"{body}\n"
                "stage_datasets_parallel\n",
                encoding="utf-8",
            )
            started = time.monotonic()
            failed = subprocess.run(["bash", str(fail_harness)], capture_output=True, text=True, timeout=10)
            elapsed = time.monotonic() - started
            self.assertNotEqual(failed.returncode, 0)
            self.assertLess(elapsed, 5.0, "parallel staging did not fail fast")
            self.assertIn("corrupt dataset", failed.stderr)

    def test_prepare_sh_end_to_end_parallel_staging_deterministic_order_and_corrupt_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ref = root / "ref.fa"
            ref.write_text(">chr1\n" + "ACGT" * 50 + "\n>chr2\n" + "TGCA" * 40 + "\n", encoding="utf-8")

            ds_specs = [
                ("zebra", False, ">z1\n" + "ACGT" * 30 + "\n"),
                ("alpha", True, ">a1\n" + "TGCA" * 25 + "\n>a2\n" + "GGGG" * 10 + "\n"),
                ("middle", False, ">m1\n" + "CCCC" * 20 + "\n"),
                ("delta", True, ">d1\n" + "TTTT" * 15 + "\n"),
            ]
            ds_args: list[str] = []
            for name, gz, content in ds_specs:
                if gz:
                    p = root / f"{name}.fa.gz"
                    with gzip.open(p, "wt", encoding="utf-8") as fh:
                        fh.write(content)
                else:
                    p = root / f"{name}.fa"
                    p.write_text(content, encoding="utf-8")
                ds_args.extend(["--ds", name, str(p)])

            out_dir = root / "ws_ok"
            cmd = [
                "bash", str(PREPARE_SH),
                "--ref", "myref", str(ref),
                *ds_args,
                "-o", str(out_dir),
                "--threads", "8",
                "--archive-format", "zip",
            ]
            res = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)

            datasets_tsv = workspace_join(out_dir, "metadata/datasets.tsv")
            with datasets_tsv.open(newline="", encoding="utf-8") as handle:
                rows = list(csv.DictReader(handle, delimiter="\t"))
            self.assertEqual([r["dataset_name"] for r in rows], ["zebra", "alpha", "middle", "delta"])

            for name, _, _ in ds_specs:
                fa_dst = workspace_join(out_dir, f"data/datasets/{name}.fa")
                fai_dst = workspace_join(out_dir, f"data/datasets/{name}.fa.fai")
                self.assertTrue(fa_dst.is_file(), f"missing {fa_dst}")
                self.assertTrue(fai_dst.is_file() and fai_dst.stat().st_size > 0, f"missing/empty {fai_dst}")
                manifest = workspace_join(out_dir, f"runs/{name}_vs_ref/alignment_tasks.json")
                self.assertTrue(manifest.is_file(), f"missing {manifest}")

            # Verify reference_segments.tsv and ref .fai exist
            self.assertTrue(workspace_join(out_dir, "data/reference/myref.fa.fai").is_file())
            self.assertTrue(workspace_join(out_dir, "metadata/reference_segments.tsv").is_file())

            # Now test corrupt gzip dataset fails cleanly
            corrupt = root / "corrupt.fa.gz"
            corrupt.write_bytes(b"not-a-valid-gzip-stream")
            out_bad = root / "ws_bad"
            bad_res = subprocess.run(
                [
                    "bash", str(PREPARE_SH),
                    "--ref", "myref", str(ref),
                    "--ds", "good1", str(root / "zebra.fa"),
                    "--ds", "badgz", str(corrupt),
                    "-o", str(out_bad),
                    "--threads", "4",
                    "--archive-format", "zip",
                ],
                capture_output=True, text=True, timeout=60,
            )
            self.assertNotEqual(bad_res.returncode, 0)
            self.assertFalse((out_bad / "run_all.sh").exists())


class ParallelReferenceExecutionTests(unittest.TestCase):
    def test_ref_concurrency_limit_headroom_and_overrides(self):
        # 1 Gb Brassica ref on 160 GiB, 32c, 6 datasets -> K = 4
        self.assertEqual(
            ref_concurrency_limit(6, 32, 1_000_000_000, 160 * GIB, env={}),
            4,
        )
        # 1 Gb ref on 160 GiB, 16c, 6 datasets -> K = 2
        self.assertEqual(
            ref_concurrency_limit(6, 16, 1_000_000_000, 160 * GIB, env={}),
            2,
        )
        # 14.5 Gb wheat ref on 160 GiB, 32c, 6 datasets -> K = 1 (zero OOM risk!)
        self.assertEqual(
            ref_concurrency_limit(6, 32, 14_500_000_000, 160 * GIB, env={}),
            1,
        )
        # Unknown memory limit -> K = 1 (fail-safe conservative)
        self.assertEqual(
            ref_concurrency_limit(6, 32, 1_000_000_000, None, env={}),
            1,
        )
        # Zero headroom -> K = 1
        self.assertEqual(
            ref_concurrency_limit(6, 32, 1_000_000_000, 0, env={}),
            1,
        )
        # Unknown ref size -> K = 1
        self.assertEqual(
            ref_concurrency_limit(6, 32, None, 160 * GIB, env={}),
            1,
        )
        # Single pending ref -> K = 1
        self.assertEqual(
            ref_concurrency_limit(1, 32, 1_000_000_000, 160 * GIB, env={}),
            1,
        )
        # Explicit env override GPM_REF_MAX_CONCURRENT
        self.assertEqual(
            ref_concurrency_limit(6, 32, 14_500_000_000, None, env={"GPM_REF_MAX_CONCURRENT": "3"}),
            3,
        )
        self.assertEqual(
            ref_concurrency_limit(6, 32, 1_000_000_000, 160 * GIB, env={"GPM_REF_MAX_CONCURRENT": "1"}),
            1,
        )
        # Clamped to min(pending_count, thread_budget)
        self.assertEqual(
            ref_concurrency_limit(2, 4, None, None, env={"GPM_REF_MAX_CONCURRENT": "8"}),
            2,
        )
        # Invalid override raises RunnerError
        for bad in ("0", "-2", "abc"):
            with self.subTest(bad=bad), self.assertRaises(RunnerError):
                ref_concurrency_limit(4, 16, 1_000_000_000, 160 * GIB, env={"GPM_REF_MAX_CONCURRENT": bad})

    def _build_ref_workspace(
        self,
        root: Path,
        names: list[str],
        worker_body: str,
        *,
        threads: int = 4,
        downstream: list[tuple[str, str]] | None = None,
    ) -> tuple[Path, dict[str, str]]:
        helper = _runner_tests.RunAllRunnerTests()
        server = helper.make_workspace(root, downstream or [])
        env = helper.configure_reference_inputs(server, root, names)
        env["TEST_WORKSPACE"] = str(server)
        options = server / "metadata/prepare_options.tsv"
        options.write_text(
            options.read_text(encoding="utf-8").replace("threads\t12", f"threads\t{threads}"),
            encoding="utf-8",
        )
        worker = root / "ref_worker.py"
        worker.write_text(worker_body, encoding="utf-8")

        plan_rows = ["unit_id\tcommand_relpath\tdetail_log_relpath"]
        for idx, name in enumerate(names, start=1):
            run_dir = server / f"runs/{name}_vs_ref"
            run_dir.mkdir(parents=True, exist_ok=True)
            rel = f"runs/{name}_vs_ref/command.sh"
            (run_dir / "alignment_tasks.json").write_text(
                json.dumps({"version": 3, "tasks": [{"command": rel, "priority": idx * 10, "max_threads": 1}]}),
                encoding="utf-8",
            )
            (server / rel).write_text(
                f"#!/usr/bin/env bash\nset -euo pipefail\nexec {sys.executable!r} {str(worker)!r} {name!r}\n",
                encoding="utf-8",
            )
            plan_rows.append(f"ref:{name}\t{rel}\truns/{name}_vs_ref/stderr.log")
        for unit_id, _ in downstream or []:
            plan_rows.append(f"{unit_id}\tcommands/{unit_id}.sh\tlogs/run_all.log")
        (server / ".run_all/plan.tsv").write_text("\n".join(plan_rows) + "\n", encoding="utf-8")
        return server, env

    def test_parallel_ref_respects_budget_writes_checkpoints_and_resumes(self):
        worker_code = (
            "import fcntl, json, os, sys, time\n"
            "from pathlib import Path\n"
            "root = Path(os.environ['TEST_WORKSPACE'])\n"
            "name = sys.argv[1]\n"
            "threads = int(os.environ['GPM_TASK_THREADS'])\n"
            "dispatch = json.loads(os.environ.get('GPM_REFERENCE_DISPATCH', '{}'))\n"
            "def update(delta_t, delta_c):\n"
            "    with (root / 'lock').open('w') as lk:\n"
            "        fcntl.flock(lk, fcntl.LOCK_EX)\n"
            "        p = root / 'metrics.json'\n"
            "        d = json.loads(p.read_text()) if p.exists() else {\n"
            "            'active_t': 0, 'peak_t': 0, 'active_c': 0, 'peak_c': 0, 'grants': {}, 'exclusive': {}\n"
            "        }\n"
            "        d['active_t'] += delta_t\n"
            "        d['active_c'] += delta_c\n"
            "        d['peak_t'] = max(d['peak_t'], d['active_t'])\n"
            "        d['peak_c'] = max(d['peak_c'], d['active_c'])\n"
            "        if delta_c > 0:\n"
            "            d['grants'][name] = threads\n"
            "            d['exclusive'][name] = dispatch.get('exclusive')\n"
            "        p.write_text(json.dumps(d))\n"
            "update(threads, 1)\n"
            "time.sleep(0.15)\n"
            "Path('result.paf').write_text('query\\t10\\t0\\t10\\t+\\ttarget\\t12\\t1\\t11\\t10\\t10\\t60\\tcg:Z:10M\\n')\n"
            "Path('tool_version.txt').write_text('fixture\\n')\n"
            "print(f'done:{name}:{threads}', flush=True)\n"
            "update(-threads, -1)\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            names = ["ds1", "ds2", "ds3", "ds4"]
            server, env = self._build_ref_workspace(root, names, worker_code, threads=4)
            env["GPM_REF_MAX_CONCURRENT"] = "2"

            res = subprocess.run(
                ["python3", str(RUNNER_PY), "--server-dir", str(server), "--log-style", "detailed"],
                env=env, capture_output=True, text=True, timeout=30,
            )
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
            self.assertIn("alignment_tasks=4 thread_budget=4 ref_max_concurrent=2", res.stdout)

            metrics = json.loads((server / "metrics.json").read_text(encoding="utf-8"))
            self.assertEqual(metrics["peak_c"], 2, f"expected 2 concurrent ref workers: {metrics}")
            self.assertLessEqual(metrics["peak_t"], 4, f"thread budget exceeded: {metrics}")
            self.assertEqual(metrics["peak_t"], 4)
            self.assertEqual(metrics["active_c"], 0)
            self.assertEqual(metrics["active_t"], 0)
            self.assertTrue(all(v is False for v in metrics["exclusive"].values()))

            rows = _runner_tests.read_status(server / "logs/status.tsv")
            self.assertEqual([r["state"] for r in rows], ["success"] * 4)

            # Verify valid outer checkpoints for every ref unit (using the same fake minimap2 PATH)
            with patch.dict(os.environ, env, clear=True):
                mgr = OuterCheckpointManager(server)
                for name in names:
                    prep = mgr.prepare(f"ref:{name}", f"runs/{name}_vs_ref/command.sh")
                    valid, reason = mgr.validate(prep)
                    self.assertTrue(valid, f"checkpoint invalid for {name}: {reason}")

            # Resume skips all 4 units
            resumed = subprocess.run(
                ["python3", str(RUNNER_PY), "--server-dir", str(server), "--log-style", "detailed"],
                env=env, capture_output=True, text=True, timeout=30,
            )
            self.assertEqual(resumed.returncode, 0, resumed.stdout + resumed.stderr)
            self.assertEqual(resumed.stdout.count("[SKIP_VALID]"), 4)

    def test_parallel_ref_memory_headroom_gating_in_runner(self):
        """Verify Runner gates K from ref_size + discovered memory headroom."""
        worker_code = (
            "import fcntl, json, os, sys, time\n"
            "from pathlib import Path\n"
            "root = Path(os.environ['TEST_WORKSPACE'])\n"
            "name = sys.argv[1]\n"
            "threads = int(os.environ['GPM_TASK_THREADS'])\n"
            "def update(delta):\n"
            "    with (root / 'lock').open('w') as lk:\n"
            "        fcntl.flock(lk, fcntl.LOCK_EX)\n"
            "        p = root / 'peak.json'\n"
            "        d = json.loads(p.read_text()) if p.exists() else {'active': 0, 'peak': 0, 'grants': {}}\n"
            "        d['active'] += delta\n"
            "        d['peak'] = max(d['peak'], d['active'])\n"
            "        if delta > 0: d['grants'][name] = threads\n"
            "        p.write_text(json.dumps(d))\n"
            "update(1)\n"
            "time.sleep(0.15)\n"
            "Path('result.paf').write_text('query\\t10\\t0\\t10\\t+\\ttarget\\t12\\t1\\t11\\t10\\t10\\t60\\tcg:Z:10M\\n')\n"
            "Path('tool_version.txt').write_text('fixture\\n')\n"
            "update(-1)\n"
        )
        available_cpus = len(os.sched_getaffinity(0)) if hasattr(os, "sched_getaffinity") else (os.cpu_count() or 1)
        if available_cpus < 16:
            self.skipTest("requires >=16 available CPUs for budget=16 headroom test")

        cases = [
            # (label, ref_size_bytes, headroom_bytes, expected_peak_concurrency)
            ("1Gb_160GiB_parallel", 1_000_000_000, 160 * GIB, 2),
            ("14.5Gb_160GiB_serial", 14_500_000_000, 160 * GIB, 1),
            ("unknown_headroom_serial", 1_000_000_000, None, 1),
        ]
        for label, ref_size, headroom, expected_peak in cases:
            with self.subTest(label=label), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                server, env = self._build_ref_workspace(root, ["ds1", "ds2"], worker_code, threads=16)
                env.pop("GPM_REF_MAX_CONCURRENT", None)
                with patch.dict(os.environ, env, clear=True), \
                        patch("run_all_runner._reference_fasta_size_bytes", return_value=ref_size), \
                        patch("run_all_runner._discover_memory_headroom_bytes", return_value=headroom):
                    lock = WorkspaceLock(server, f"test-{label}")
                    lock.acquire()
                    try:
                        units = load_plan(server)
                        runner = Runner(server, units, lock.run_id, log_style="detailed")
                        runner.workspace_lock = lock
                        code = runner.run()
                    finally:
                        lock.release()
                self.assertEqual(code, 0)
                peak = json.loads((server / "peak.json").read_text(encoding="utf-8"))
                self.assertEqual(peak["peak"], expected_peak, f"{label}: {peak}")
                if expected_peak == 1:
                    self.assertEqual(peak["grants"], {"ds1": 16, "ds2": 16})
                else:
                    self.assertEqual(sum(peak["grants"].values()), 16)

    def test_parallel_ref_failure_cancels_sibling_and_blocks_downstream(self):
        worker_code = (
            "import os, sys, time\n"
            "from pathlib import Path\n"
            "root = Path(os.environ['TEST_WORKSPACE'])\n"
            "name = sys.argv[1]\n"
            "if name == 'ds2':\n"
            "    (root / 'ds2.ready').touch()\n"
            "    time.sleep(30)\n"
            "    (root / 'ds2.should_not_finish').touch()\n"
            "elif name == 'ds1':\n"
            "    deadline = time.monotonic() + 10\n"
            "    while not (root / 'ds2.ready').exists():\n"
            "        if time.monotonic() > deadline:\n"
            "            raise RuntimeError('sibling ds2 never started')\n"
            "        time.sleep(0.01)\n"
            "    sys.exit(19)\n"
            "else:\n"
            "    (root / 'ds3.should_not_start').touch()\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # Priorities: ds1=30, ds2=20, ds3=10 so ds1 & ds2 launch concurrently while ds3 stays pending.
            server, env = self._build_ref_workspace(
                root, ["ds3", "ds2", "ds1"], worker_code, threads=4,
                downstream=[("assign", "touch assign_should_not_run")],
            )
            env["GPM_REF_MAX_CONCURRENT"] = "2"

            started = time.monotonic()
            res = subprocess.run(
                ["python3", str(RUNNER_PY), "--server-dir", str(server), "--log-style", "detailed"],
                env=env, capture_output=True, text=True, timeout=15,
            )
            self.assertEqual(res.returncode, 19, res.stdout + res.stderr)
            self.assertLess(time.monotonic() - started, 8.0)

            rows = {r["unit_id"]: r["state"] for r in _runner_tests.read_status(server / "logs/status.tsv")}
            self.assertEqual(rows["ref:ds1"], "failed")
            self.assertEqual(rows["ref:ds2"], "interrupted")
            self.assertEqual(rows["ref:ds3"], "pending")
            self.assertEqual(rows["assign"], "pending")
            self.assertFalse((server / "ds2.should_not_finish").exists())
            self.assertFalse((server / "ds3.should_not_start").exists())
            self.assertFalse((server / "assign_should_not_run").exists())
            self.assertFalse(list((server / ".run_all/checkpoints").glob("*.json")))


if __name__ == "__main__":
    unittest.main()
