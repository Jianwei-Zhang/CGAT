"""Focused unit tests for Block 1 assign_chr_groups.py & server_run.py optimizations."""
from __future__ import annotations

import contextlib
import csv
import errno
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

TOOLS = Path(__file__).resolve().parents[1] / "tools"
sys.path.insert(0, str(TOOLS))

import alignment_tasks
import server_run
from workspace_layout import WorkspaceLayout


def load_assign_namespace() -> dict[str, object]:
    source = (TOOLS / "assign_chr_groups.py").read_text(encoding="utf-8")
    namespace: dict[str, object] = {"__name__": "assign_chr_groups"}
    exec(compile(source, "assign_chr_groups.py", "exec"), namespace)
    return namespace


def _write_tsv(path: Path, header: list[str], rows: list[list[str]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle, delimiter="\t", lineterminator="\n")
        writer.writerow(header)
        writer.writerows(rows)


def _make_multi_dataset_workspace(root: Path) -> Path:
    """Create a tiny multi-chr, 4-dataset workspace with gaps, self-pairs, and unplaced contigs."""
    (root / "data/reference").mkdir(parents=True, exist_ok=True)
    (root / ".lib/tools").mkdir(parents=True, exist_ok=True)
    shutil.copy2(TOOLS / "self_alignment_batches.py", root / ".lib/tools/self_alignment_batches.py")

    chrs = {"chr1": "A" * 6000, "chr2": "C" * 6000}
    (root / "data/reference/ref.fa").write_text(
        "".join(f">{name}\n{seq}\n" for name, seq in chrs.items()),
        encoding="utf-8",
    )

    datasets_spec = {
        "ds1": [
            ("c1_a", "ACGT" * 300 + "NNN" + "TGCA" * 200, "chr1"),
            ("c1_b", "GCTA" * 250 + "nnN" + "ATCG" * 150, "chr1"),
            ("c2_a", "ACGT" * 400, "chr2"),
            ("unp_1", "TTTT" * 100 + "NN" + "AAAA" * 100, None),
        ],
        "ds2": [
            ("d2_c1_a", "CGTA" * 350, "chr1"),
            ("d2_c1_b", "TACG" * 200 + "n" * 15 + "GCAT" * 200, "chr1"),
            ("d2_c2_a", "ACGT" * 220 + "N" * 7 + "TGCA" * 180, "chr2"),
            ("d2_c2_b", "GATC" * 300, "chr2"),
        ],
        "ds3": [
            ("d3_c1", "ACGT" * 500, "chr1"),
            ("d3_c2", "TGCA" * 150 + "NnNn" + "ACGT" * 250, "chr2"),
        ],
        "ds4": [
            ("d4_c1", "AAAA" * 400, "chr1"),
            ("d4_c2", "CCCC" * 300 + "N" * 50 + "GGGG" * 100, "chr2"),
        ],
    }

    ds_rows = []
    for ds_name, contigs in datasets_spec.items():
        fa_path = root / f"data/datasets/{ds_name}.fa"
        fa_path.parent.mkdir(parents=True, exist_ok=True)
        fa_path.write_text(
            "".join(f">{name}\n{seq}\n" for name, seq, _target in contigs),
            encoding="utf-8",
        )
        paf_lines = []
        offset = 100
        for name, seq, target in contigs:
            if target is None:
                continue
            qlen = len(seq)
            tlen = len(chrs[target])
            paf_lines.append(
                f"{name}\t{qlen}\t0\t{qlen}\t+\t{target}\t{tlen}\t{offset}\t{offset + qlen}\t{qlen}\t{qlen}\t60\n"
            )
            offset += 200
        run_dir = root / f"runs/{ds_name}_vs_ref"
        run_dir.mkdir(parents=True, exist_ok=True)
        (run_dir / "result.paf").write_text("".join(paf_lines), encoding="utf-8")
        ds_rows.append([ds_name, ds_name, "1", f"data/datasets/{ds_name}.fa", "", "true"])

    _write_tsv(
        root / "metadata/datasets.tsv",
        ["dataset_name", "assembler", "assembler_version", "fasta_relpath", "fai_relpath", "self_alignment_available"],
        ds_rows,
    )
    _write_tsv(root / "metadata/reference.tsv", ["reference_name", "fasta_relpath"], [["ref", "data/reference/ref.fa"]])
    _write_tsv(
        root / "metadata/package.tsv",
        ["chr_assignment_min_coverage_percent", "self_alignment_scope"],
        [["60", "chr_partition"]],
    )
    _write_tsv(root / "metadata/prepare_options.tsv", ["key", "value"], [["threads", "1"]])
    return root


def _run_assign_subprocess(root: Path, threads: int = 1) -> subprocess.CompletedProcess[str]:
    env = {
        **os.environ,
        "GPM_FAST_WORK_ROOT": str(root),
        "GPM_FAST_THREADS": str(threads),
        "GPM_FAST_MINIMAP_PRESET": "asm10",
        "GPM_FAST_SELF_MIN_CHAIN_SCORE": "40",
        "GPM_FAST_SELF_MINIMIZERS": "3",
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    return subprocess.run(
        [sys.executable, str(TOOLS / "assign_chr_groups.py")],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


class AssignEntryOptTests(unittest.TestCase):
    def test_materialize_identical_fasta_hardlinks_and_handles_exdev_fallback(self):
        ns = load_assign_namespace()
        materialize = ns["_materialize_identical_fasta"]

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            src = base / "partition.fa"
            dst = base / "dataset.fa"
            src.write_text(">seq1\nACGTACGT\n", encoding="utf-8")
            dst.write_text("stale content\n", encoding="utf-8")

            materialize(src, dst)
            self.assertEqual(src.stat().st_ino, dst.stat().st_ino)
            self.assertEqual(src.read_bytes(), dst.read_bytes())

            # EXDEV fallback copies cleanly without failing.
            dst_exdev = base / "dataset_exdev.fa"
            with patch.object(os, "link", side_effect=OSError(errno.EXDEV, "Invalid cross-device link")):
                materialize(src, dst_exdev)
            self.assertNotEqual(src.stat().st_ino, dst_exdev.stat().st_ino)
            self.assertEqual(src.read_bytes(), dst_exdev.read_bytes())

            # Explicit allow_hardlink=False always copies (used for derived_ctg).
            dst_copy = base / "derived_ctg.fa"
            materialize(src, dst_copy, allow_hardlink=False)
            self.assertNotEqual(src.stat().st_ino, dst_copy.stat().st_ino)
            self.assertEqual(src.read_bytes(), dst_copy.read_bytes())

    def test_in_memory_query_helpers_match_alignment_tasks_parity(self):
        ns = load_assign_namespace()
        qt_from_len = ns["_query_threads_from_lengths"]
        qp_from_len = ns["_query_profile_from_lengths"]

        cases = [
            [("s1", "A" * 100)],
            [("s1", "A" * 500), ("s2", "C" * 200), ("s3", "G" * 50)],
            [("s1", "A" * 10), ("s2", "T" * 10), ("s3", "C" * 10), ("s4", "G" * 10), ("s5", "A" * 10)],
        ]
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            for idx, records in enumerate(cases):
                fa = base / f"case_{idx}.fa"
                fa.write_text("".join(f">{n}\n{s}\n" for n, s in records), encoding="utf-8")
                lengths = [len(s) for _n, s in records]
                self.assertEqual(qp_from_len(lengths, fa), alignment_tasks.query_profile(fa))
                for engine in ("minimap2", "other"):
                    for budget in (1, 2, 4, 16):
                        self.assertEqual(
                            qt_from_len(lengths, engine, budget),
                            alignment_tasks.query_threads(fa, engine, budget),
                        )

            empty_fa = base / "empty.fa"
            empty_fa.write_text("", encoding="utf-8")
            with self.assertRaises(ValueError):
                qp_from_len([], empty_fa)
            with self.assertRaises(ValueError):
                qp_from_len([0], empty_fa)

    def test_self_batch_caches_minimap2_and_runner_sha256_and_skips_batch_rereads(self):
        ns = load_assign_namespace()
        write_self_batch_scripts = ns["write_self_batch_scripts"]
        ns["threads"] = "4"

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            fake_mm2 = base / "minimap2"
            fake_mm2.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            fake_mm2.chmod(0o755)
            runner = base / "self_alignment_batches.py"
            runner.write_text("# runner\n", encoding="utf-8")
            name_map = base / "map.tsv"
            name_map.write_text("gpm_pair_000000001a\tc1\n", encoding="utf-8")
            restore = base / "restore.py"
            restore.write_text("# restore\n", encoding="utf-8")

            hash_calls: list[Path] = []
            real_sha256 = ns["sha256_file"]

            def counting_sha256(path):
                hash_calls.append(Path(path).resolve())
                return real_sha256(path)

            ns["sha256_file"] = counting_sha256
            ns["query_profile"] = lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("unexpected query_profile disk read"))
            ns["query_threads"] = lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("unexpected query_threads disk read"))
            ns["_FILE_SHA256_CACHE"].clear()

            with patch.object(shutil, "which", return_value=str(fake_mm2)):
                for i in range(4):
                    run_dir = base / f"run_{i}"
                    run_dir.mkdir()
                    target = run_dir / "self_target.fa"
                    query = run_dir / "self_query.fa"
                    content = f">gpm_pair_000000001a\n{'A' * 300}\n>gpm_pair_000000002a\n{'C' * 100}\n"
                    target.write_text(content, encoding="utf-8")
                    query.write_text(content.replace("a\n", "b\n"), encoding="utf-8")
                    _master, tasks = write_self_batch_scripts(
                        run_dir, target, query, name_map, restore, runner,
                        threads="4", minimap_preset="asm10", self_min_chain_score=40, self_minimizers=3,
                    )
                    self.assertEqual(len(tasks), 1)
                    batch_q = run_dir / "batches/batch-00000/query.fa"
                    expected_total, expected_frac = alignment_tasks.query_profile(batch_q)
                    expected_threads = alignment_tasks.query_threads(batch_q, "minimap2", 4)
                    self.assertEqual(tasks[0][1], expected_threads)
                    self.assertEqual(tasks[0][4], expected_frac)
                    self.assertEqual(tasks[0][2], expected_total * 400)

            self.assertEqual(hash_calls.count(fake_mm2.resolve()), 1)
            self.assertEqual(hash_calls.count(runner.resolve()), 1)

    @unittest.skipUnless(shutil.which("minimap2"), "assign_chr_groups writes minimap2 self-batch plans")
    def test_reference_only_chromosome_schedules_both_scans(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = _make_multi_dataset_workspace(Path(tmp))
            with (root / "data/reference/ref.fa").open("a") as handle:
                handle.write(">unassigned\nAGAGCTCT\n")
            _write_tsv(root / "tel/rules.tsv", ["rule_id", "motif", "min_repeat"], [["x", "AG", "2"]])
            _write_tsv(root / "cen/reference.tsv", ["chr_name"], [["chr1"]])
            result = _run_assign_subprocess(root)
            self.assertEqual(result.returncode, 0, result.stderr)
            for kind in ("tel", "cen"):
                for name in (f"{kind}_scan.py", "workspace_layout.py", "annotation_library.py"):
                    shutil.copy2(TOOLS / name, root / ".lib/tools" / name)
                script = root / f"runs/chr_unassigned/{kind}_scan/command.sh"
                self.assertNotIn("--dataset", script.read_text())
                self.assertIn("--reference-fasta", script.read_text())
                existing = root / kind / "chr_unassigned/marks.tsv"
                existing.parent.mkdir(parents=True, exist_ok=True)
                existing.write_text("existing\n")
                subprocess.run(["bash", str(script)], check=True, env={**os.environ, "GPM_TASK_THREADS": "1"})
                self.assertEqual(existing.read_text(), "existing\n")
                lines = (root / kind / "reference_marks/chr_unassigned.tsv").read_text().splitlines()
                self.assertEqual(len(lines), 3 if kind == "tel" else 1)
                self.assertIn("reference_chr_name", lines[0])
                self.assertNotIn("provenance", lines[0])

    @unittest.skipUnless(shutil.which("minimap2"), "assign_chr_groups writes minimap2 self-batch plans")
    def test_end_to_end_hardlinks_zero_rereads_and_multithread_determinism(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            ws1 = _make_multi_dataset_workspace(base / "ws_t1")
            ws4 = _make_multi_dataset_workspace(base / "ws_t4")

            r1 = _run_assign_subprocess(ws1, threads=1)
            self.assertEqual(r1.returncode, 0, r1.stdout + r1.stderr)
            r4 = _run_assign_subprocess(ws4, threads=4)
            self.assertEqual(r4.returncode, 0, r4.stdout + r4.stderr)

            # 1. Hard-link verification: partition and chr dataset FASTA share inode.
            for ws in (ws1, ws4):
                for part in (ws / "data/partitions/chr").rglob("*.fa"):
                    chr_name = part.parent.name
                    ds_fa = ws / f"runs/chr_{chr_name}/datasets/{part.name}"
                    self.assertTrue(ds_fa.is_file())
                    self.assertEqual(part.stat().st_ino, ds_fa.stat().st_ino)

            # 2. Byte-for-byte determinism between threads=1 and threads=4.
            rel_files = [
                "metadata/chr_assignments.tsv",
                "metadata/reference_chr_locator.tsv",
                "metadata/source_seq_locator.tsv",
                "metadata/source_seq_n_regions.tsv",
            ]
            rel_files += sorted(p.relative_to(ws1).as_posix() for p in (ws1 / "data/partitions").rglob("*.fa"))
            rel_files += sorted(p.relative_to(ws1).as_posix() for p in (ws1 / "runs").glob("chr_*/datasets/*.fa"))
            rel_files += sorted(p.relative_to(ws1).as_posix() for p in (ws1 / "runs").glob("chr_*/q0_alignment_inputs.json"))
            for rel in rel_files:
                self.assertEqual((ws1 / rel).read_bytes(), (ws4 / rel).read_bytes(), rel)

            # 3. Verify task caps/priorities/profiles in q0_alignment_tasks.json match disk query_threads/query_profile.
            for chr_name in ("chr1", "chr2"):
                manifest = json.loads((ws1 / f"runs/chr_{chr_name}/q0_alignment_tasks.json").read_text(encoding="utf-8"))
                by_cmd = {row["command"]: row for row in manifest["tasks"]}
                for left, right in (("ds1", "ds2"), ("ds1", "ds3"), ("ds1", "ds4"), ("ds2", "ds3"), ("ds2", "ds4"), ("ds3", "ds4")):
                    cmd = f"runs/chr_{chr_name}/{left}_vs_{right}/command.sh"
                    self.assertIn(cmd, by_cmd)
                    left_fa = ws1 / f"runs/chr_{chr_name}/datasets/{left}.fa"
                    right_fa = ws1 / f"runs/chr_{chr_name}/datasets/{right}.fa"
                    total, largest_fraction = alignment_tasks.query_profile(right_fa)
                    self.assertEqual(by_cmd[cmd]["max_threads"], alignment_tasks.query_threads(right_fa, "minimap2", 1))
                    self.assertEqual(by_cmd[cmd]["priority"], left_fa.stat().st_size * right_fa.stat().st_size)
                    self.assertEqual(by_cmd[cmd]["work"], total * left_fa.stat().st_size)
                    self.assertEqual(by_cmd[cmd]["largest_fraction"], largest_fraction)

            # 4. In-process verification: zero re-reads of runs/chr_*/datasets/*.fa and zero query_threads/query_profile calls.
            ws_probe = _make_multi_dataset_workspace(base / "ws_probe")
            source = (TOOLS / "assign_chr_groups.py").read_text(encoding="utf-8")
            with patch.object(
                alignment_tasks, "query_threads", side_effect=AssertionError("query_threads disk read")
            ), patch.object(
                alignment_tasks, "query_profile", side_effect=AssertionError("query_profile disk read")
            ), patch.dict(
                os.environ,
                {
                    "GPM_FAST_WORK_ROOT": str(ws_probe),
                    "GPM_FAST_THREADS": "4",
                    "GPM_FAST_MINIMAP_PRESET": "asm10",
                    "GPM_FAST_SELF_MIN_CHAIN_SCORE": "40",
                    "GPM_FAST_SELF_MINIMIZERS": "3",
                },
            ), patch.object(sys, "argv", [str(TOOLS / "assign_chr_groups.py")]):
                probe_ns: dict[str, object] = {"__name__": "__main__", "__file__": str(TOOLS / "assign_chr_groups.py")}
                # Wrap read_fasta_records after definitions by intercepting Path.open on runs/chr_*/datasets/*.fa
                real_open = Path.open

                def guarded_open(self_path, *args, **kwargs):
                    mode = args[0] if args else kwargs.get("mode", "r")
                    if "r" in mode and "/datasets/" in self_path.as_posix() and "/runs/chr_" in self_path.as_posix():
                        raise AssertionError(f"unexpected re-read of chr dataset FASTA: {self_path}")
                    return real_open(self_path, *args, **kwargs)

                with patch.object(Path, "open", guarded_open):
                    exec(compile(source, str(TOOLS / "assign_chr_groups.py"), "exec"), probe_ns)

    def test_iter_n_regions_fast_path_and_mixed_case(self):
        ns = load_assign_namespace()
        scan = ns["iter_n_regions"]
        self.assertEqual(list(scan("")), [])
        self.assertEqual(list(scan("ACGTacgt" * 1000)), [])
        self.assertEqual(list(scan("ACGTNNNtgca")), [(5, 7, 3)])
        self.assertEqual(list(scan("acgtnnnTGCA")), [(5, 7, 3)])
        self.assertEqual(list(scan("NnACGTnNNgN")), [(1, 2, 2), (7, 9, 3), (11, 11, 1)])

    def test_server_run_science_sha256_parallel_dedup_and_resume_contract(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            backbone = base / "backbone.fa"
            donor1 = base / "donor1.fa"
            donor2 = base / "donor2.fa"
            ref = base / "ref.fa"
            backbone.write_text(">chr1\nACGTACGT\n", encoding="utf-8")
            donor1.write_text(">d1\nGGGGAAAA\n", encoding="utf-8")
            donor2.write_text(">d2\nTTTTCCCC\n", encoding="utf-8")
            ref.write_text(">r1\nACGTACGT\n", encoding="utf-8")

            # Deduplicates identical paths and matches 1-worker vs 4-worker hashing.
            opts = {
                "--backbone": [[str(backbone)]],
                "--ds": [["d1", str(donor1)], ["d2", str(donor2)], ["d1_dup", str(donor1)]],
                "--ref": [["ref", str(ref)]],
            }
            called: list[Path] = []
            real_sha = server_run.sha256_file

            def spy_sha(path: Path) -> str:
                called.append(path)
                return real_sha(path)

            with patch.object(server_run, "sha256_file", side_effect=spy_sha):
                h4 = server_run._hash_science_inputs(opts, max_workers=4)
            self.assertEqual(len(called), 4)  # deduplicated from 5 entries to 4 unique paths
            h1 = server_run._hash_science_inputs(opts, max_workers=1)
            self.assertEqual(h4, h1)

            # Verify non-strict resume skips sha256_file, strict resume checks it and handles missing receipt cleanly.
            ws = base / "ws"
            argv = [
                "-b", str(backbone),
                "--ds", "d1", str(donor1),
                "--ref", "ref", str(ref),
                "-o", str(ws),
                "-t", "2",
                "-gt", "none",
                "-tt", "none",
            ]
            with patch.object(server_run, "prepare_workspace", return_value=0), \
                 patch.object(server_run, "load_plan", return_value=[]), \
                 patch.object(server_run, "update_resources"), \
                 patch.object(server_run, "save_run_requests"), \
                 patch.object(server_run, "save_request"), \
                 patch.object(server_run, "ensure_plan"), \
                 patch.object(server_run, "ensure_tel_plan"), \
                 patch.object(server_run, "run_locked_plan", return_value=0), \
                 patch.object(server_run, "resolve_refinement", return_value=(None, {})), \
                 patch.object(server_run, "refinement_preflight"), \
                 contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(server_run.execute(argv, base), 0)

                launch_path = WorkspaceLayout.detect(ws).path(".run_all/launch.json")
                saved = json.loads(launch_path.read_text(encoding="utf-8"))
                self.assertEqual(saved["science_sha256"], h1 := {
                    str(backbone.resolve()): real_sha(backbone),
                    str(donor1.resolve()): real_sha(donor1),
                    str(ref.resolve()): real_sha(ref),
                })

                # Non-strict resume must NOT call sha256_file on science inputs.
                with patch.object(server_run, "sha256_file", side_effect=AssertionError("non-strict resume should not hash")):
                    self.assertEqual(server_run.execute(argv, base), 0)

                # Strict resume detects same-size same-mtime tampering.
                st = donor1.stat()
                donor1.write_text(">d1\nGGGGTTTT\n", encoding="utf-8")
                os.utime(donor1, ns=(st.st_atime_ns, st.st_mtime_ns))
                with patch.dict(os.environ, {"CGAT_STRICT_VERIFY": "1"}):
                    with self.assertRaisesRegex(server_run.RunnerError, "--ds content changed"):
                        server_run.execute(argv, base)

                # Missing science_sha256 receipt under strict resume raises clean RunnerError (not KeyError).
                del saved["science_sha256"]
                launch_path.write_text(json.dumps(saved), encoding="utf-8")
                with patch.dict(os.environ, {"CGAT_STRICT_VERIFY": "1"}):
                    with self.assertRaisesRegex(server_run.RunnerError, "missing science_sha256 receipt"):
                        server_run.execute(argv, base)


if __name__ == "__main__":
    unittest.main()
