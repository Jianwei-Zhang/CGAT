#!/usr/bin/env python3
"""Focused unit tests for prepare.sh preset defaults and self_alignment_batches.py speedups."""

from __future__ import annotations

import csv
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

SERVER_DIR = Path(__file__).resolve().parents[1]
TOOLS_DIR = SERVER_DIR / "tools"
PREPARE_SH = SERVER_DIR / "prepare.sh"

if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import runtime_verification as rv  # noqa: E402
import self_alignment_batches as sab  # noqa: E402
from lgz_core import repair_common, repair_structural  # noqa: E402
from run_outer_checkpoints import OuterCheckpointManager  # noqa: E402
from workspace_layout import workspace_join  # noqa: E402


def _load_assign_functions() -> dict[str, object]:
    source = (TOOLS_DIR / "assign_chr_groups.py").read_text(encoding="utf-8")
    namespace: dict[str, object] = {"__name__": "assign_chr_groups"}
    exec(compile(source, "assign_chr_groups.py", "exec"), namespace)
    namespace["SELF_BATCH_BASES"] = 20
    return namespace


def _read_options(path: Path) -> dict[str, str]:
    with path.open(newline="", encoding="utf-8") as handle:
        return {row["key"]: row["value"] for row in csv.DictReader(handle, delimiter="\t")}


def _make_fake_minimap2(path: Path, paf_body: str) -> Path:
    script = (
        f"#!{sys.executable}\n"
        "import sys\n"
        "args = sys.argv[1:]\n"
        "if '-d' in args:\n"
        "    idx = args[args.index('-d') + 1]\n"
        "    with open(idx, 'wb') as fh:\n"
        "        fh.write(b'MMI2')\n"
        "    sys.stderr.write('[M::mm_idx_stat] distinct minimizers: 42\\n')\n"
        "    sys.exit(0)\n"
        f"sys.stdout.write({paf_body!r})\n"
    )
    path.write_text(script, encoding="utf-8")
    path.chmod(0o755)
    return path


class PrepareDefaultPresetTests(unittest.TestCase):
    def test_help_hides_internal_and_legacy_flags_while_keeping_core_cli(self):
        result = subprocess.run(
            ["bash", str(PREPARE_SH), "--help"],
            capture_output=True,
            text=True,
            check=True,
        )
        for hidden in (
            "--minimap-preset",
            "--minimap-batch",
            "--minimap-filter",
            "--score",
            "--max-fill",
            "--from-stage",
            "--strict-verify",
            "--archive-format",
            "--skip-self",
            "--chr-assignment-policy",
            "--donor-policy",
            "--donor-scope",
            "--lgz-execution-profile",
            "--lgz-step1-mummer-scope",
            "--lgz-step2-mummer-scope",
            "--lgz-kmer-size",
            "--lgz-qc-memory-gb",
            "--cen-min-len",
            "--cen-min-identity",
        ):
            self.assertNotIn(hidden, result.stdout)
        for visible in (
            "--ref",
            "--ds",
            "-b|--backbone",
            "-o|--out",
            "--threads|-t",
            "--hifi",
            "--ont",
            "--gap-tools|-gt",
            "--tel-tools|-tt",
            "--tel",
            "--cen",
        ):
            self.assertIn(visible, result.stdout)

    def test_prepare_defaults_to_asm10_and_honors_explicit_asm5(self):
        for tool in ("samtools", "minimap2", "nucmer", "delta-filter", "show-coords", "zip", "gzip"):
            if not shutil.which(tool):
                self.skipTest(f"prepare.sh test requires {tool}")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ref = root / "ref.fa"
            ds = root / "ds1.fa"
            ref.write_text(">chr1\n" + "ACGT" * 50 + "\n", encoding="utf-8")
            ds.write_text(">ctg1\n" + "ACGT" * 50 + "\n", encoding="utf-8")

            out_default = root / "ws_default"
            res_default = subprocess.run(
                [
                    "bash",
                    str(PREPARE_SH),
                    "--ref",
                    "myref",
                    str(ref),
                    "--ds",
                    "ds1",
                    str(ds),
                    "--threads",
                    "2",
                    "--archive-format",
                    "zip",
                    "-o",
                    str(out_default),
                ],
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(res_default.returncode, 0, res_default.stdout + res_default.stderr)
            opts_default = _read_options(workspace_join(out_default, "metadata/prepare_options.tsv"))
            self.assertEqual(opts_default["minimap_preset"], "asm10")
            ref_cmd_default = workspace_join(out_default, "runs/ds1_vs_ref/command.sh").read_text(
                encoding="utf-8"
            )
            self.assertIn("long_cigar_recovery/server_alignment.py", ref_cmd_default)
            self.assertIn("--preset asm10", ref_cmd_default)
            assign_default = workspace_join(out_default, "assign_chr_groups.sh").read_text(
                encoding="utf-8"
            )
            self.assertIn("GPM_FAST_MINIMAP_PRESET=asm10", assign_default)

            out_asm5 = root / "ws_asm5"
            res_asm5 = subprocess.run(
                [
                    "bash",
                    str(PREPARE_SH),
                    "--ref",
                    "myref",
                    str(ref),
                    "--ds",
                    "ds1",
                    str(ds),
                    "--minimap-preset",
                    "asm5",
                    "--threads",
                    "2",
                    "--archive-format",
                    "zip",
                    "-o",
                    str(out_asm5),
                ],
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(res_asm5.returncode, 0, res_asm5.stdout + res_asm5.stderr)
            opts_asm5 = _read_options(workspace_join(out_asm5, "metadata/prepare_options.tsv"))
            self.assertEqual(opts_asm5["minimap_preset"], "asm5")
            ref_cmd_asm5 = workspace_join(out_asm5, "runs/ds1_vs_ref/command.sh").read_text(
                encoding="utf-8"
            )
            self.assertIn("minimap2 -c -x asm5", ref_cmd_asm5)
            self.assertNotIn("long_cigar_recovery/server_alignment.py", ref_cmd_asm5)
            assign_asm5 = workspace_join(out_asm5, "assign_chr_groups.sh").read_text(
                encoding="utf-8"
            )
            self.assertIn("GPM_FAST_MINIMAP_PRESET=asm5", assign_asm5)

            # Verify plan order: assign -> lgz_prepare -> q0_chr:* -> grt_step1.
            with workspace_join(out_default, ".run_all/plan.tsv").open(newline="", encoding="utf-8") as fh:
                plan_units = [row["unit_id"] for row in csv.DictReader(fh, delimiter="\t")]
            self.assertLess(plan_units.index("assign"), plan_units.index("lgz_prepare"))
            self.assertLess(plan_units.index("lgz_prepare"), plan_units.index("q0_chr:chr1"))
            self.assertLess(plan_units.index("q0_chr:chr1"), plan_units.index("grt_step1"))
            # Printed command indices match TOTAL_COMMANDS (1 ds + 9 + 2*1 chr = 12).
            self.assertIn("[1/12] ds1_vs_ref", res_default.stdout)
            self.assertIn("[3/12] prepare_lgz_inputs", res_default.stdout)
            self.assertIn("[4/12] q0_alignments_chr1", res_default.stdout)
            self.assertIn("[12/12] package_light_zip", res_default.stdout)


class SelfAlignmentBatchesSpeedupTests(unittest.TestCase):
    def test_validate_and_restore_matches_restore_script_byte_for_byte(self):
        ns = _load_assign_functions()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "source.fa"
            source.write_text(">ctgA\nACGTACGTAC\n>ctgB\nTTTTGGGGCC\n>ctgC\nAAAACCCCGG\n", encoding="utf-8")
            target, query, name_map, restore = ns["write_self_pair_inputs"](root, source)
            queries = sab.fasta_lengths(query)
            targets = sab.fasta_lengths(target)
            q_names = list(queries)
            t_names = list(targets)

            raw_paf = root / "raw.paf"
            raw_content = (
                f"{q_names[0]}\t10\t0\t10\t+\t{t_names[1]}\t10\t0\t10\t10\t10\t60\ttp:A:P\tcg:Z:10M\r\n"
                f"{q_names[0]}\t10\t1\t9\t-\t{t_names[2]}\t10\t1\t9\t8\t8\t60\tcg:Z:8M\tnm:i:0\n"
                f"{q_names[1]}\t10\t0\t8\t+\t{t_names[2]}\t10\t2\t10\t8\t8\t60\ttp:A:P\tcg:Z:8M\n"
            )
            raw_paf.write_bytes(raw_content.encode("utf-8"))

            fused_out = root / "fused.paf"
            raw_sha, result_sha = sab.validate_and_restore_raw(
                raw_paf, fused_out, queries, targets, name_map
            )
            expected = subprocess.run(
                [sys.executable, str(restore), str(name_map)],
                input=raw_paf.read_bytes(),
                capture_output=True,
                check=True,
            ).stdout
            self.assertEqual(fused_out.read_bytes(), expected)
            self.assertEqual(raw_sha, sab.sha256(raw_paf))
            self.assertEqual(result_sha, sab.sha256(fused_out))

            # Empty raw.paf must also succeed cleanly.
            empty_raw = root / "empty.raw.paf"
            empty_res = root / "empty.result.paf"
            empty_raw.write_bytes(b"")
            e_raw_sha, e_res_sha = sab.validate_and_restore_raw(
                empty_raw, empty_res, queries, targets, name_map
            )
            self.assertEqual(empty_res.read_bytes(), b"")
            self.assertEqual(e_raw_sha, rv.EMPTY_SHA256)
            self.assertEqual(e_res_sha, rv.EMPTY_SHA256)

    def test_validate_and_restore_rejects_invalid_rows_and_aliases(self):
        queries = {"q1": 100, "q2": 100}
        targets = {"t1": 100, "t2": 100}
        valid_map = "q1\tctg1\nt1\tctg1\nq2\tctg2\nt2\tctg2\n"

        bad_cases = [
            ("too_few_fields", "q1\t100\t0\t50\t+\tt2\t100\t0\t50\t50\t50\n", valid_map),
            ("unknown_query", "q9\t100\t0\t50\t+\tt2\t100\t0\t50\t50\t50\t60\tcg:Z:50M\n", valid_map),
            ("unknown_target", "q1\t100\t0\t50\t+\tt9\t100\t0\t50\t50\t50\t60\tcg:Z:50M\n", valid_map),
            (
                "out_of_order_query",
                "q2\t100\t0\t50\t+\tt1\t100\t0\t50\t50\t50\t60\tcg:Z:50M\n"
                "q1\t100\t0\t50\t+\tt2\t100\t0\t50\t50\t50\t60\tcg:Z:50M\n",
                valid_map,
            ),
            ("wrong_qlen", "q1\t99\t0\t50\t+\tt2\t100\t0\t50\t50\t50\t60\tcg:Z:50M\n", valid_map),
            ("wrong_tlen", "q1\t100\t0\t50\t+\tt2\t101\t0\t50\t50\t50\t60\tcg:Z:50M\n", valid_map),
            ("bad_qcoords", "q1\t100\t60\t50\t+\tt2\t100\t0\t50\t50\t50\t60\tcg:Z:50M\n", valid_map),
            ("bad_tcoords", "q1\t100\t0\t50\t+\tt2\t100\t0\t105\t50\t50\t60\tcg:Z:50M\n", valid_map),
            ("bad_strand", "q1\t100\t0\t50\t*\tt2\t100\t0\t50\t50\t50\t60\tcg:Z:50M\n", valid_map),
            ("missing_cigar", "q1\t100\t0\t50\t+\tt2\t100\t0\t50\t50\t50\t60\ttp:A:P\n", valid_map),
            ("same_contig_self", "q1\t100\t0\t50\t+\tt1\t100\t0\t50\t50\t50\t60\tcg:Z:50M\n", valid_map),
            ("missing_query_alias", "q1\t100\t0\t50\t+\tt2\t100\t0\t50\t50\t50\t60\tcg:Z:50M\n", "t2\tctg2\n"),
            ("missing_target_alias", "q1\t100\t0\t50\t+\tt2\t100\t0\t50\t50\t50\t60\tcg:Z:50M\n", "q1\tctg1\n"),
            (
                "duplicate_alias",
                "q1\t100\t0\t50\t+\tt2\t100\t0\t50\t50\t50\t60\tcg:Z:50M\n",
                valid_map + "q1\tctg_other\n",
            ),
        ]
        for label, raw_text, map_text in bad_cases:
            with self.subTest(case=label), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                raw_path = root / "raw.paf"
                res_path = root / "result.paf"
                map_path = root / "name_map.tsv"
                raw_path.write_text(raw_text, encoding="utf-8")
                map_path.write_text(map_text, encoding="utf-8")
                with self.assertRaises(ValueError):
                    sab.validate_and_restore_raw(raw_path, res_path, queries, targets, map_path)

    def test_ensure_index_uses_up_to_8_threads(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = root / "target.fa"
            target.write_text(">t1\nACGTACGT\n", encoding="utf-8")
            fake_tool = root / "minimap2"
            fake_tool.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            fake_tool.chmod(0o755)
            manifest = {
                "preset": "asm5",
                "identities": {
                    "tool": sab.sha256(fake_tool),
                    "target": sab.fast_digest(target),
                },
            }
            for requested, expected in ((1, "1"), (4, "4"), (8, "8"), (32, "8")):
                with self.subTest(threads=requested):
                    cache = root / f"cache_{requested}"
                    seen_cmds: list[list[str]] = []

                    def fake_run(cmd, **kwargs):
                        seen_cmds.append(list(cmd))
                        out_idx = Path(cmd[cmd.index("-d") + 1])
                        out_idx.write_bytes(b"MMI2")
                        kwargs["stderr"].write(b"[M::mm_idx_stat] distinct minimizers: 10\n")
                        return subprocess.CompletedProcess(cmd, 0)

                    with patch.object(sab.subprocess, "run", side_effect=fake_run):
                        sab.ensure_index(manifest, fake_tool, target, cache, requested)
                    self.assertEqual(len(seen_cmds), 1)
                    cmd = seen_cmds[0]
                    self.assertEqual(cmd[cmd.index("-t") + 1], expected)

    def test_run_batch_skips_restore_subprocess_and_query_fasta_rescan_and_checks_restore_identity(self):
        ns = _load_assign_functions()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            run_dir = root / "ds_vs_self"
            run_dir.mkdir()
            source = root / "source.fa"
            source.write_text(">ctg1\n" + "ACGT" * 6 + "\n>ctg2\n" + "TGCA" * 6 + "\n", encoding="utf-8")
            target, query, name_map, restore = ns["write_self_pair_inputs"](run_dir, source)
            paf_row = "gpm_pair_000000001b\t24\t0\t24\t+\tgpm_pair_000000002a\t24\t0\t24\t24\t24\t60\tcg:Z:24M\n"
            fake_bin = root / "bin"
            fake_bin.mkdir()
            _make_fake_minimap2(fake_bin / "minimap2", paf_row)

            env = {
                **os.environ,
                "PATH": str(fake_bin) + os.pathsep + os.environ.get("PATH", ""),
                "GPM_TASK_THREADS": "2",
            }
            with patch.dict(os.environ, env, clear=True):
                ns["write_self_batch_scripts"](
                    run_dir,
                    target,
                    query,
                    name_map,
                    restore,
                    TOOLS_DIR / "self_alignment_batches.py",
                    threads="2",
                    minimap_preset="asm5",
                    self_min_chain_score=200,
                    self_minimizers=100,
                )
                manifest_path = run_dir / "self_batch_manifest.json"
                real_run = subprocess.run
                spawned: list[list[str]] = []

                def spy_run(cmd, *args, **kwargs):
                    spawned.append([str(part) for part in cmd])
                    return real_run(cmd, *args, **kwargs)

                with (
                    patch.object(sab.subprocess, "run", side_effect=spy_run),
                    patch.object(sab, "fasta_lengths", side_effect=AssertionError("must not rescan query.fa")) as _,
                ):
                    sab.run_batch(manifest_path, 0)

                # Subprocess calls should only be minimap2 (index + align), never python restore_self_paf.py.
                self.assertEqual(len(spawned), 2)
                self.assertTrue(all(Path(cmd[0]).name == "minimap2" for cmd in spawned))
                self.assertFalse(any("restore_self_paf.py" in " ".join(cmd) for cmd in spawned))

                batch0 = run_dir / "batches/batch-00000"
                self.assertEqual(
                    (batch0 / "result.paf").read_text(encoding="utf-8"),
                    "ctg1\t24\t0\t24\t+\tctg2\t24\t0\t24\t24\t24\t60\tcg:Z:24M\n",
                )
                complete = json.loads((batch0 / "complete.json").read_text(encoding="utf-8"))
                self.assertEqual(complete["outputs"]["raw.paf"], sab.sha256(batch0 / "raw.paf"))
                self.assertEqual(complete["outputs"]["result.paf"], sab.sha256(batch0 / "result.paf"))
                self.assertTrue(sab.valid_outputs(batch0, json.loads(manifest_path.read_text())["batches"][0]["key"], sab.OUTPUTS))
                with rv.strict_audit():
                    self.assertTrue(sab.valid_outputs(batch0, json.loads(manifest_path.read_text())["batches"][0]["key"], sab.OUTPUTS))

                # Strict mode must still rescan query.fa via fasta_lengths.
                with rv.strict_audit(), patch.object(sab, "fasta_lengths", wraps=sab.fasta_lengths) as spy_fl:
                    sab.run_batch(manifest_path, 0)
                    spy_fl.assert_called_once()

                # Tampering with restore_self_paf.py must still be rejected by require_identity.
                restore.write_text("# tampered\n", encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "self-alignment input changed"):
                    sab.run_batch(manifest_path, 0)

    def test_merge_if_complete_stream_hashes_without_readback_and_passes_fast_and_strict(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            row = "ctg1\t1000\t0\t1000\t+\tctg2\t1000\t0\t1000\t1000\t1000\t60\tcg:Z:1000M\n"
            # Make merged output exceed FAST_STAT_MIN_BYTES (1 MiB) to test fast vs strict paths.
            chunk = row * ((rv.FAST_STAT_MIN_BYTES // len(row)) // 2 + 20)
            batches = []
            for idx in range(2):
                bdir = root / f"batch-{idx}"
                bdir.mkdir()
                (bdir / "raw.paf").write_text(chunk, encoding="utf-8")
                (bdir / "result.paf").write_text(chunk, encoding="utf-8")
                (bdir / "stderr.log").write_text("", encoding="utf-8")
                key = f"k-{idx}"
                sab.publish(
                    bdir,
                    key,
                    sab.OUTPUTS,
                    digests={
                        "raw.paf": hashlib.sha256(chunk.encode("utf-8")).hexdigest(),
                        "result.paf": hashlib.sha256(chunk.encode("utf-8")).hexdigest(),
                    },
                )
                batches.append({"directory": str(bdir), "key": key})

            output = root / "result.paf"
            manifest = {"output": str(output), "batches": batches}
            manifest_path = root / "self_batch_manifest.json"
            sab.atomic_json(manifest_path, manifest)

            with patch.object(sab, "fast_digest", side_effect=AssertionError("merge must not call fast_digest on output")):
                self.assertTrue(sab.merge_if_complete(manifest_path, manifest))

            marker = json.loads((root / "self_batch_result.json").read_text(encoding="utf-8"))
            expected_sha = hashlib.sha256((chunk * 2).encode("utf-8")).hexdigest()
            self.assertEqual(marker["result_sha256"], expected_sha)
            self.assertGreaterEqual(output.stat().st_size, rv.FAST_STAT_MIN_BYTES)

            # Fast cache hit must not re-hash >=1 MiB merged output.
            real_sha = sab.sha256
            hashed: list[str] = []

            def spy_sha(p: Path) -> str:
                hashed.append(p.name)
                return real_sha(p)

            with patch.object(sab, "sha256", side_effect=spy_sha):
                self.assertTrue(sab.merge_if_complete(manifest_path, manifest))
            self.assertNotIn("result.paf", hashed)

            # Strict audit also passes because result_sha256 is the exact byte SHA-256.
            with rv.strict_audit():
                self.assertTrue(sab.merge_if_complete(manifest_path, manifest))

    def test_trusted_self_route_and_outer_checkpoint_accept_optimized_self_batches(self):
        if not shutil.which("minimap2"):
            self.skipTest("requires minimap2")
        ns = _load_assign_functions()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for rel in ("metadata", "runs/chr_Chr1/ds1_vs_self", "runs/chr_Chr1/datasets", ".prepare_lib/tools"):
                (root / rel).mkdir(parents=True, exist_ok=True)
            for mod in (
                "self_alignment_batches.py",
                "runtime_verification.py",
                "project_minimap.py",
                "minimap2_diagnostics.py",
                "run_orchestration.py",
                "workspace_layout.py",
            ):
                shutil.copy2(TOOLS_DIR / mod, root / ".prepare_lib/tools" / mod)

            (root / "metadata/prepare_options.tsv").write_text(
                "key\tvalue\nalignment_engine\tminimap2\nthreads\t2\nminimap_preset\tasm5\n"
                "skip_self\tfalse\ntel_enabled\tfalse\ncen_enabled\tfalse\n",
                encoding="utf-8",
            )
            (root / "metadata/chr_assignments.tsv").write_text("dataset\tcontig\tchr\n", encoding="utf-8")
            (root / "metadata/track_member_orders.tsv").write_text("chr\tdataset\tcontig\n", encoding="utf-8")

            chr_dir = root / "runs/chr_Chr1"
            self_dir = chr_dir / "ds1_vs_self"
            ds_fa = chr_dir / "datasets/ds1.fa"
            ds_fa.write_text(
                ">c1\nACGTACGTACGTACGTACGTACGT\n>c2\nTTTTACGTACGTACGTAAAAACGT\n",
                encoding="utf-8",
            )
            target, query, name_map, restore = ns["write_self_pair_inputs"](self_dir, ds_fa)
            _master, tasks = ns["write_self_batch_scripts"](
                self_dir,
                target,
                query,
                name_map,
                restore,
                root / ".prepare_lib/tools/self_alignment_batches.py",
                threads="2",
                minimap_preset="asm5",
                self_min_chain_score=10,
                self_minimizers=1,
            )
            env = {**os.environ, "GPM_TASK_THREADS": "2"}
            for cmd, *_ in tasks:
                subprocess.run(["bash", str(cmd)], check=True, env=env, capture_output=True, text=True)

            result_paf = self_dir / "result.paf"
            manifest_path = self_dir / "self_batch_manifest.json"
            self.assertTrue(result_paf.is_file())
            self.assertTrue((self_dir / "self_batch_result.json").is_file())

            desc = chr_dir / "q0_alignment_inputs.json"
            desc.write_text(
                json.dumps(
                    {
                        "version": 1,
                        "chromosome": "Chr1",
                        "alignments": [
                            {
                                "kind": "self",
                                "query_dataset": "ds1",
                                "target_dataset": "ds1",
                                "run_dir": "runs/chr_Chr1/ds1_vs_self",
                                "paf": "runs/chr_Chr1/ds1_vs_self/result.paf",
                            }
                        ],
                    }
                )
                + "\n",
                encoding="utf-8",
            )

            # 1) Verify repair_structural._trusted_self_route falls back to bounded search (None)
            #    for capped (--dual=no -N) display manifests, while legacy unbounded -X manifests
            #    still yield bound_self.
            matrix = {
                manifest_path: repair_common.sha256_file(manifest_path),
                result_paf: repair_common.sha256_file(result_paf),
                desc: repair_common.sha256_file(desc),
            }
            route = repair_structural._trusted_self_route(root, matrix, desc, result_paf)
            self.assertIsNone(route)
            orig_manifest_bytes = manifest_path.read_bytes()
            legacy_m = json.loads(orig_manifest_bytes)
            legacy_m.pop("max_secondary", None)
            legacy_m.pop("fast_shard_max_bp", None)
            for b in legacy_m.get("batches", []):
                b.pop("tier", None)
            manifest_path.write_text(json.dumps(legacy_m), encoding="utf-8")
            matrix[manifest_path] = repair_common.sha256_file(manifest_path)
            legacy_route = repair_structural._trusted_self_route(root, matrix, desc, result_paf)
            self.assertIsNotNone(legacy_route)
            self.assertEqual(legacy_route["kind"], "bound_self")
            self.assertEqual(legacy_route["paf_sha256"], matrix[result_paf])
            manifest_path.write_bytes(orig_manifest_bytes)

            # 2) Verify OuterCheckpointManager prepares, commits, and validates q0_chr:Chr1.
            (chr_dir / "q0_command.sh").write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
            (chr_dir / "q0_generated_command.sh").write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
            (chr_dir / "q0_alignment_tasks.json").write_text(
                json.dumps({"version": 3, "tasks": []}) + "\n", encoding="utf-8"
            )
            mgr = OuterCheckpointManager(root)
            prepared = mgr.prepare("q0_chr:Chr1", "runs/chr_Chr1/q0_command.sh")
            mgr.commit(prepared)
            valid, reason = mgr.validate(prepared)
            self.assertTrue(valid, f"OuterCheckpointManager rejected q0_chr:Chr1: {reason}")


class Tier50kAlignmentSpeedupTests(unittest.TestCase):
    def test_assign_tiers_50kb_on_large_chr_preserves_full_v1_and_passes_outer_checkpoint(self):
        if not shutil.which("minimap2"):
            self.skipTest("requires minimap2")
        import random

        rng = random.Random(50_000)
        # Compact deterministic sequences: 520 kb big chr (>= 500 kb) and 20 kb small chr (< 500 kb).
        big_ref = "".join(rng.choices("ACGT", k=520_000))
        small_ref = "".join(rng.choices("ACGT", k=20_000))

        # ds1 on chr_big: two >=50 kb contigs + two <50 kb shards (sharing sequence so alignments exist).
        long_a = big_ref[10_000:64_000]  # 54 kb
        long_b = big_ref[54_000:108_000]  # 54 kb (10 kb overlap with long_a)
        shard_a = big_ref[12_000:20_000]  # 8 kb (< 50 kb, overlaps long_a)
        shard_b = big_ref[15_000:23_000]  # 8 kb (< 50 kb, overlaps shard_a & long_a)
        # ds2 on chr_big: one >=50 kb contig + one <50 kb shard (mixed cross query).
        ds2_long = big_ref[10_000:62_000]  # 52 kb
        ds2_shard = big_ref[14_000:22_000]  # 8 kb
        # ds3 on chr_big: two <50 kb shards only (all-shard self + all-shard cross query).
        ds3_s1 = big_ref[11_000:19_000]  # 8 kb
        ds3_s2 = big_ref[13_000:21_000]  # 8 kb
        # Small chr contigs (< 50 kb, but chr_small < 500 kb so must stay standard tier).
        sm_1 = small_ref[0:8_000]
        sm_2 = small_ref[4_000:12_000]
        sm_d2 = small_ref[2_000:10_000]

        def write_tsv(path: Path, header: list[str], rows: list[list[str]]) -> None:
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("w", encoding="utf-8", newline="") as fh:
                writer = csv.writer(fh, delimiter="\t", lineterminator="\n")
                writer.writerow(header)
                writer.writerows(rows)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for rel in (
                "data/reference",
                "data/datasets",
                "metadata",
                ".lib/tools",
                ".prepare_lib/tools",
            ):
                (root / rel).mkdir(parents=True, exist_ok=True)
            for mod in (
                "self_alignment_batches.py",
                "runtime_verification.py",
                "project_minimap.py",
                "minimap2_diagnostics.py",
                "run_orchestration.py",
                "workspace_layout.py",
                "annotation_library.py",
            ):
                shutil.copy2(TOOLS_DIR / mod, root / ".lib/tools" / mod)
                shutil.copy2(TOOLS_DIR / mod, root / ".prepare_lib/tools" / mod)

            (root / "data/reference/ref.fa").write_text(
                f">chr_big\n{big_ref}\n>chr_small\n{small_ref}\n",
                encoding="utf-8",
            )
            datasets_spec = {
                "ds1": [
                    ("ds1_long_a", long_a, "chr_big", 10_000),
                    ("ds1_long_b", long_b, "chr_big", 54_000),
                    ("ds1_shard_a", shard_a, "chr_big", 12_000),
                    ("ds1_shard_b", shard_b, "chr_big", 15_000),
                    ("ds1_sm1", sm_1, "chr_small", 0),
                    ("ds1_sm2", sm_2, "chr_small", 4_000),
                ],
                "ds2": [
                    ("ds2_long", ds2_long, "chr_big", 10_000),
                    ("ds2_shard", ds2_shard, "chr_big", 14_000),
                    ("ds2_sm", sm_d2, "chr_small", 2_000),
                ],
                "ds3": [
                    ("ds3_s1", ds3_s1, "chr_big", 11_000),
                    ("ds3_s2", ds3_s2, "chr_big", 13_000),
                ],
            }
            ref_lens = {"chr_big": len(big_ref), "chr_small": len(small_ref)}
            ds_rows = []
            for ds_name, contigs in datasets_spec.items():
                (root / f"data/datasets/{ds_name}.fa").write_text(
                    "".join(f">{n}\n{s}\n" for n, s, _c, _off in contigs),
                    encoding="utf-8",
                )
                paf_dir = root / f"runs/{ds_name}_vs_ref"
                paf_dir.mkdir(parents=True, exist_ok=True)
                paf_lines = [
                    f"{n}\t{len(s)}\t0\t{len(s)}\t+\t{c}\t{ref_lens[c]}\t{off}\t{off + len(s)}\t{len(s)}\t{len(s)}\t60\tcg:Z:{len(s)}M\n"
                    for n, s, c, off in contigs
                ]
                (paf_dir / "result.paf").write_text("".join(paf_lines), encoding="utf-8")
                ds_rows.append([ds_name, ds_name, "1", f"data/datasets/{ds_name}.fa", "", "true"])

            write_tsv(
                root / "metadata/datasets.tsv",
                ["dataset_name", "assembler", "assembler_version", "fasta_relpath", "fai_relpath", "self_alignment_available"],
                ds_rows,
            )
            write_tsv(root / "metadata/reference.tsv", ["reference_name", "fasta_relpath"], [["ref", "data/reference/ref.fa"]])
            write_tsv(
                root / "metadata/package.tsv",
                ["chr_assignment_min_coverage_percent", "self_alignment_scope"],
                [["60", "chr_partition"]],
            )
            write_tsv(
                root / "metadata/prepare_options.tsv",
                ["key", "value"],
                [
                    ["alignment_engine", "minimap2"],
                    ["threads", "2"],
                    ["minimap_preset", "asm10"],
                    ["skip_self", "false"],
                    ["tel_enabled", "false"],
                    ["cen_enabled", "false"],
                ],
            )
            write_tsv(root / "metadata/track_member_orders.tsv", ["chr", "dataset", "contig"], [])

            env = {
                **os.environ,
                "GPM_FAST_WORK_ROOT": str(root),
                "GPM_FAST_THREADS": "2",
                "GPM_FAST_MINIMAP_PRESET": "asm10",
                "GPM_FAST_SELF_MIN_CHAIN_SCORE": "200",
                "GPM_FAST_SELF_MINIMIZERS": "50",
                "PYTHONDONTWRITEBYTECODE": "1",
            }
            res = subprocess.run(
                [sys.executable, str(TOOLS_DIR / "assign_chr_groups.py")],
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)

            # 1) Full v1 contig set preserved in chr_assignments.tsv and chr_big datasets/*.fa.
            with (root / "metadata/chr_assignments.tsv").open(newline="", encoding="utf-8") as fh:
                assigned_big = {
                    (r["dataset_name"], r["seq_name"])
                    for r in csv.DictReader(fh, delimiter="\t")
                    if r["assigned_chr_name"] == "chr_big"
                }
            self.assertEqual(
                assigned_big,
                {
                    ("ds1", "ds1_long_a"), ("ds1", "ds1_long_b"),
                    ("ds1", "ds1_shard_a"), ("ds1", "ds1_shard_b"),
                    ("ds2", "ds2_long"), ("ds2", "ds2_shard"),
                    ("ds3", "ds3_s1"), ("ds3", "ds3_s2"),
                },
            )
            ds1_fa_headers = [
                line[1:].strip()
                for line in (root / "runs/chr_chr_big/datasets/ds1.fa").read_text(encoding="utf-8").splitlines()
                if line.startswith(">")
            ]
            self.assertEqual(ds1_fa_headers, ["ds1_long_a", "ds1_long_b", "ds1_shard_a", "ds1_shard_b"])

            # 2) On chr_big (>= 500 kb), ds1_vs_self keeps all 4 records and splits into standard + fast_shard tiers.
            ds1_self_manifest = json.loads(
                (root / "runs/chr_chr_big/ds1_vs_self/self_batch_manifest.json").read_text(encoding="utf-8")
            )
            self.assertEqual(ds1_self_manifest["fast_shard_max_bp"], 50_000)
            self.assertEqual(ds1_self_manifest["max_secondary"], 10)
            self.assertEqual(len(ds1_self_manifest["target_lengths"]), 4)
            self.assertEqual([b["tier"] for b in ds1_self_manifest["batches"]], ["standard", "fast_shard"])
            self.assertEqual(len(ds1_self_manifest["batches"][0]["entries"]), 2)
            self.assertEqual(len(ds1_self_manifest["batches"][1]["entries"]), 2)

            # ds3_vs_self (all < 50 kb on chr_big) runs all contigs via fast_shard tier.
            ds3_self_manifest = json.loads(
                (root / "runs/chr_chr_big/ds3_vs_self/self_batch_manifest.json").read_text(encoding="utf-8")
            )
            self.assertEqual(ds3_self_manifest["fast_shard_max_bp"], 50_000)
            self.assertEqual([b["tier"] for b in ds3_self_manifest["batches"]], ["fast_shard"])

            # Cross-dataset on chr_big: ds1_vs_ds2 is mixed (split FASTAs), ds1_vs_ds3 is all-shard (single asm20).
            mixed_dir = root / "runs/chr_chr_big/ds1_vs_ds2"
            self.assertTrue((mixed_dir / "query_standard.fa").is_file())
            self.assertTrue((mixed_dir / "query_fast_shard.fa").is_file())
            mixed_cmd = (mixed_dir / "command.sh").read_text(encoding="utf-8")
            self.assertIn("-x asm10", mixed_cmd)
            self.assertIn("-x asm20 --secondary=no", mixed_cmd)

            all_shard_dir = root / "runs/chr_chr_big/ds1_vs_ds3"
            self.assertFalse((all_shard_dir / "query_standard.fa").exists())
            self.assertFalse((all_shard_dir / "query_fast_shard.fa").exists())
            self.assertIn("-x asm20 --secondary=no", (all_shard_dir / "command.sh").read_text(encoding="utf-8"))

            # 3) On chr_small (< 500 kb), everything remains standard tier (no fast_shard split).
            small_self_manifest = json.loads(
                (root / "runs/chr_chr_small/ds1_vs_self/self_batch_manifest.json").read_text(encoding="utf-8")
            )
            self.assertEqual(small_self_manifest["fast_shard_max_bp"], 0)
            self.assertEqual([b["tier"] for b in small_self_manifest["batches"]], ["standard"])
            small_cross_dir = root / "runs/chr_chr_small/ds1_vs_ds2"
            self.assertFalse((small_cross_dir / "query_standard.fa").exists())
            self.assertNotIn("--secondary=no", (small_cross_dir / "command.sh").read_text(encoding="utf-8"))

            # 4) Execute chr_big q0_generated_command.sh end-to-end and verify PAFs + OuterCheckpointManager.
            run_env = {**os.environ, "GPM_TASK_THREADS": "2"}
            subprocess.run(
                ["bash", str(root / "runs/chr_chr_big/q0_generated_command.sh")],
                check=True,
                env=run_env,
                capture_output=True,
                text=True,
            )
            for rel_paf in (
                "runs/chr_chr_big/ds1_vs_self/result.paf",
                "runs/chr_chr_big/ds2_vs_self/result.paf",
                "runs/chr_chr_big/ds3_vs_self/result.paf",
                "runs/chr_chr_big/ds1_vs_ds2/result.paf",
                "runs/chr_chr_big/ds1_vs_ds3/result.paf",
                "runs/chr_chr_big/ds2_vs_ds3/result.paf",
            ):
                paf_path = root / rel_paf
                self.assertTrue(paf_path.is_file(), rel_paf)
                rows = [l.split("\t") for l in paf_path.read_text(encoding="utf-8").splitlines() if l]
                self.assertTrue(rows, f"expected hits in {rel_paf}")
                self.assertTrue(all(any(t.startswith("cg:Z:") for t in f[12:]) for f in rows), rel_paf)
            self.assertEqual([p.name for p in mixed_dir.glob("result*.paf")], ["result.paf"])

            # Verify OuterCheckpointManager accepts the tiered chr_big q0_chr unit.
            (root / "runs/chr_chr_big/q0_command.sh").write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
            mgr = OuterCheckpointManager(root)
            prepared = mgr.prepare("q0_chr:chr_big", "runs/chr_chr_big/q0_command.sh")
            mgr.commit(prepared)
            valid, reason = mgr.validate(prepared)
            self.assertTrue(valid, f"OuterCheckpointManager rejected tiered chr_big: {reason}")

            # 5) Verify repair_structural._trusted_self_route, _scan_matrix_evidence, and matrix_pairs:
            #    capped/tiered display manifests must return None (falling back to targeted bounded search
            #    so a saturated third-party query cannot hide a rival), while legacy unbounded -X manifests
            #    keep bound_self trust.
            desc = root / "runs/chr_chr_big/q0_alignment_inputs.json"
            self_manifest = root / "runs/chr_chr_big/ds1_vs_self/self_batch_manifest.json"
            self_paf = root / "runs/chr_chr_big/ds1_vs_self/result.paf"
            self_name_map = root / "runs/chr_chr_big/ds1_vs_self/self_name_map.tsv"
            matrix = {
                path: repair_common.sha256_file(path)
                for path in (desc, self_manifest, self_paf, self_name_map)
            }
            long_pair = frozenset(("ds1_long_a", "ds1_long_b"))
            mixed_pair = frozenset(("ds1_long_a", "ds1_shard_a"))
            shard_pair = frozenset(("ds1_shard_a", "ds1_shard_b"))

            self.assertIsNone(
                repair_structural._trusted_self_route(root, matrix, desc, self_paf, pair=long_pair)
            )
            self.assertIsNone(
                repair_structural._trusted_self_route(root, matrix, desc, self_paf, pair=mixed_pair)
            )
            self.assertIsNone(
                repair_structural._trusted_self_route(root, matrix, desc, self_paf, pair=shard_pair)
            )

            wanted = {("chr_big", "ds1"): {long_pair, mixed_pair, shard_pair}}
            _inc, _pr1, routes_scan = repair_structural._scan_matrix_evidence(
                root, matrix, {}, wanted, threads=1
            )
            _pr2, routes_mp = repair_structural.matrix_pairs(root, matrix, wanted, threads=1)
            self.assertEqual(routes_scan, routes_mp)
            self.assertIsNone(routes_scan["chr_big", "ds1", long_pair])
            self.assertIsNone(routes_scan["chr_big", "ds1", mixed_pair])
            self.assertIsNone(routes_scan["chr_big", "ds1", shard_pair])

            # Legacy unbounded -X manifest (no max_secondary, no fast_shard_max_bp, no batch tier)
            # continues to yield bound_self.
            legacy_manifest_data = json.loads(self_manifest.read_text(encoding="utf-8"))
            legacy_manifest_data.pop("max_secondary", None)
            legacy_manifest_data.pop("fast_shard_max_bp", None)
            for b in legacy_manifest_data.get("batches", []):
                b.pop("tier", None)
            legacy_manifest_data["identities"]["batch_runner"] = (
                "14dfb9c0f92c2b356946b93ba9ede5d15fff3f8ece3f9afde8a1fd008ba57f55"
            )
            self_manifest.write_text(json.dumps(legacy_manifest_data), encoding="utf-8")
            matrix[self_manifest] = repair_common.sha256_file(self_manifest)
            self.assertEqual(
                repair_structural._trusted_self_route(root, matrix, desc, self_paf, pair=long_pair)["kind"],
                "bound_self",
            )

            # Legacy pre-tiering runner SHA remains in _COMPAT_BATCH_RUNNER_SHAS.
            self.assertIn(
                "14dfb9c0f92c2b356946b93ba9ede5d15fff3f8ece3f9afde8a1fd008ba57f55",
                repair_structural._COMPAT_BATCH_RUNNER_SHAS,
            )


if __name__ == "__main__":
    unittest.main()
