from __future__ import annotations

import os
import contextlib
import io
from unittest.mock import patch
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

TOOLS = Path(__file__).resolve().parents[1] / "tools"
sys.path.insert(0, str(TOOLS))


def load_generator():
    source = (TOOLS / "assign_chr_groups.py").read_text(encoding="utf-8")
    namespace: dict[str, object] = {"__name__": "assign_chr_groups"}
    exec(compile(source, "assign_chr_groups.py", "exec"), namespace)
    namespace["SELF_BATCH_BASES"] = 20
    return namespace


class SelfAlignmentBatchTests(unittest.TestCase):
    def make_merge_fixture(self, root, *, complete=True):
        import self_alignment_batches as batches
        rows = []
        for i in range(3):
            directory = root / f"batch-{i}"
            directory.mkdir()
            for name in batches.OUTPUTS:
                (directory / name).write_text(f"{name}-{i}\n")
            key = f"key-{i}"
            if complete or i < 2:
                batches.publish(directory, key, batches.OUTPUTS)
            rows.append({"directory": str(directory), "key": key})
        manifest = {"output": str(root / "result.paf"), "batches": rows}
        path = root / "manifest.json"
        batches.atomic_json(path, manifest)
        return path, manifest

    def test_incomplete_merge_does_not_rehash_completed_prefix(self):
        import self_alignment_batches as batches
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            path, manifest = self.make_merge_fixture(root, complete=False)
            with patch.object(batches, "valid_outputs", wraps=batches.valid_outputs) as validate:
                self.assertFalse(batches.merge_if_complete(path, manifest))
                validate.assert_not_called()
            self.assertFalse((root / "result.paf").exists())
            self.assertFalse((root / "self_batch_result.json").exists())

    def test_complete_merge_still_validates_every_batch_in_manifest_order(self):
        import self_alignment_batches as batches
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            path, manifest = self.make_merge_fixture(root)
            with patch.object(batches, "valid_outputs", wraps=batches.valid_outputs) as validate:
                self.assertTrue(batches.merge_if_complete(path, manifest))
                self.assertEqual(validate.call_count, 3)
            self.assertEqual((root / "result.paf").read_text(),
                             "result.paf-0\nresult.paf-1\nresult.paf-2\n")
            self.assertTrue((root / "self_batch_result.json").is_file())

    def test_completion_markers_do_not_admit_corrupt_outputs(self):
        import self_alignment_batches as batches
        for name in batches.OUTPUTS:
            with self.subTest(name=name), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                path, manifest = self.make_merge_fixture(root)
                (root / "batch-1" / name).write_text("corrupt\n")
                self.assertFalse(batches.merge_if_complete(path, manifest))
                self.assertFalse((root / "result.paf").exists())
                self.assertFalse((root / "self_batch_result.json").exists())

    def test_malformed_completion_marker_does_not_admit_merge(self):
        import self_alignment_batches as batches
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            path, manifest = self.make_merge_fixture(root)
            (root / "batch-1/complete.json").write_text("not-json")
            self.assertFalse(batches.merge_if_complete(path, manifest))
            self.assertFalse((root / "result.paf").exists())

    def test_assertion_preserves_failed_batch_and_never_publishes_success(self):
        import self_alignment_batches as batches
        namespace = load_generator()
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            run_dir = root / "operation"
            run_dir.mkdir()
            binary = root / "minimap2"
            binary.write_text("#!/bin/sh\nprintf partial\necho 'minimap2: mm_update_extra: Assertion qoff and toff failed.' >&2\nexit 134\n")
            binary.chmod(0o755)
            target, query, mapping, restore = [run_dir / name for name in ("target.fa", "query.fa", "names.tsv", "restore.py")]
            target.write_text(">a\nACGT\n")
            query.write_text(">b\nACGT\n")
            mapping.write_text("a\tfirst\nb\tsecond\n")
            restore.write_text("raise RuntimeError('must not restore a failed alignment')\n")
            with patch.dict(os.environ, {"PATH": str(root) + os.pathsep + os.environ.get("PATH", "")}):
                namespace["write_self_batch_scripts"](
                    run_dir, target, query, mapping, restore, TOOLS / "self_alignment_batches.py",
                    threads="1", minimap_preset="asm10", self_min_chain_score=200, self_minimizers=100)
                with patch.object(batches, "ensure_index", return_value=root / "unused.mmi"), contextlib.redirect_stderr(io.StringIO()) as output:
                    with self.assertRaises(subprocess.CalledProcessError) as caught:
                        batches.run_batch(run_dir / "self_batch_manifest.json", 0)
                self.assertEqual(caught.exception.returncode, 134)
                self.assertIn("MINIMAP2_CIGAR_ASSERTION", output.getvalue())
            attempts = list((run_dir / "batches").glob("*/attempt-*"))
            self.assertEqual(len(attempts), 1)
            self.assertEqual((attempts[0] / "raw.paf").read_text(), "partial")
            self.assertTrue((attempts[0] / "command.json").is_file())
            self.assertTrue((attempts[0] / "stderr.log").is_file())
            self.assertFalse(list((run_dir / "batches").glob("*/complete.json")))
            self.assertFalse((run_dir / "result.paf").exists())

    def test_generated_batches_match_unbatched_and_resume_independently(self):
        namespace = load_generator()
        namespace["threads"] = "4"
        write_batches = namespace["write_self_batch_scripts"]
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            run_dir = root / "operation"
            run_dir.mkdir()
            target = run_dir / "self_target.fa"
            query = run_dir / "self_query.fa"
            name_map = run_dir / "self_name_map.tsv"
            restore = run_dir / "restore_self_paf.py"
            target.write_text(
                ">gpm_pair_000000001a\nACGTACGTACGTACGTACGTACGT\n"
                ">gpm_pair_000000002a\nTTTTACGTACGTACGTAAAAACGT\n"
                ">gpm_pair_000000003a\nGGGGACGTACGTACGTCCCCACGT\n",
                encoding="utf-8",
            )
            query.write_text(target.read_text().replace("a\n", "b\n"), encoding="utf-8")
            name_map.write_text(
                "gpm_pair_000000001a\tone\n"
                "gpm_pair_000000001b\tone\n"
                "gpm_pair_000000002a\ttwo\n"
                "gpm_pair_000000002b\ttwo\n"
                "gpm_pair_000000003a\tthree\n"
                "gpm_pair_000000003b\tthree\n",
                encoding="utf-8",
            )
            restore.write_text(
                "import sys\nfrom pathlib import Path\n"
                "m=dict(x.split(b'\\t',1) for x in Path(sys.argv[1]).read_bytes().splitlines())\n"
                "for line in sys.stdin.buffer:\n"
                " f=line.rstrip(b'\\n').split(b'\\t'); f[0]=m[f[0]]; f[5]=m[f[5]]; "
                "sys.stdout.buffer.write(b'\\t'.join(f)+b'\\n')\n",
                encoding="utf-8",
            )
            _master, tasks = write_batches(
                run_dir,
                target,
                query,
                name_map,
                restore,
                TOOLS / "self_alignment_batches.py",
                threads="4",
                minimap_preset="asm10",
                self_min_chain_score=10,
                self_minimizers=1,
            )
            self.assertEqual(len(tasks), 3)
            environment = {**os.environ, "GPM_TASK_THREADS": "2"}
            for command, *_rest in tasks:
                subprocess.run(["bash", str(command)], check=True, env=environment,
                               capture_output=True, text=True)

            baseline_raw = run_dir / "baseline.raw.paf"
            with baseline_raw.open("wb") as output:
                subprocess.run(
                    ["minimap2", "-c", "-x", "asm10", "-X", "--no-hash-name",
                     "-m", "10", "-n", "1", "-N", "5", "-t", "2", str(target), str(query)],
                    check=True, stdout=output, stderr=subprocess.DEVNULL,
                )
            baseline = subprocess.run(
                [sys.executable, str(restore), str(name_map)],
                check=True, input=baseline_raw.read_bytes(), capture_output=True,
            ).stdout
            self.assertEqual((run_dir / "result.paf").read_bytes(), baseline)

            first_dir = tasks[0][0].parent
            (first_dir / "result.paf").write_text("corrupt\n", encoding="utf-8")
            rerun = subprocess.run(
                ["bash", str(tasks[0][0])], check=True, env=environment,
                capture_output=True, text=True,
            )
            self.assertIn("SELF_BATCH_COMMITTED", rerun.stdout)
            self.assertEqual((run_dir / "result.paf").read_bytes(), baseline)
            cached = subprocess.run(
                ["bash", str(tasks[0][0])], check=True, env=environment,
                capture_output=True, text=True,
            )
            self.assertIn("SELF_BATCH_CACHE_HIT", cached.stdout)

    def test_max_secondary_manifest_key_invalidation_and_legacy_fallback(self):
        import json
        import self_alignment_batches as batches
        namespace = load_generator()
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            run_dir = root / "operation"
            run_dir.mkdir()
            binary = root / "minimap2"
            paf_row = "gpm_pair_000000001b\t8\t0\t8\t+\tgpm_pair_000000002a\t8\t0\t8\t8\t8\t60\tcg:Z:8M\n"
            binary.write_text(
                f"#!{sys.executable}\n"
                "import json, sys\n"
                f"open({str(root / 'seen_argv.json')!r}, 'w').write(json.dumps(sys.argv[1:]))\n"
                f"sys.stdout.write({paf_row!r})\n",
                encoding="utf-8",
            )
            binary.chmod(0o755)
            target = run_dir / "self_target.fa"
            query = run_dir / "self_query.fa"
            name_map = run_dir / "self_name_map.tsv"
            restore = run_dir / "restore_self_paf.py"
            target.write_text(">gpm_pair_000000001a\nACGTACGT\n>gpm_pair_000000002a\nTGCATGCA\n", encoding="utf-8")
            query.write_text(">gpm_pair_000000001b\nACGTACGT\n", encoding="utf-8")
            name_map.write_text(
                "gpm_pair_000000001a\tc1\ngpm_pair_000000001b\tc1\n"
                "gpm_pair_000000002a\tc2\ngpm_pair_000000002b\tc2\n",
                encoding="utf-8",
            )
            restore.write_text("# stub\n", encoding="utf-8")
            with patch.dict(os.environ, {"PATH": str(root) + os.pathsep + os.environ.get("PATH", ""), "GPM_TASK_THREADS": "1"}):
                namespace["write_self_batch_scripts"](
                    run_dir, target, query, name_map, restore, TOOLS / "self_alignment_batches.py",
                    threads="1", minimap_preset="asm10", self_min_chain_score=200, self_minimizers=100,
                )
                manifest_path = run_dir / "self_batch_manifest.json"
                manifest_n5 = json.loads(manifest_path.read_text(encoding="utf-8"))
                self.assertEqual(manifest_n5["max_secondary"], 5)
                key_n5 = manifest_n5["batches"][0]["key"]

                with patch.object(batches, "ensure_index", return_value=root / "unused.mmi"):
                    batches.run_batch(manifest_path, 0)
                argv = json.loads((root / "seen_argv.json").read_text(encoding="utf-8"))
                self.assertIn("-N", argv)
                self.assertEqual(argv[argv.index("-N") + 1], "5")

                # Changing max_secondary invalidates the batch cache key.
                namespace["write_self_batch_scripts"](
                    run_dir, target, query, name_map, restore, TOOLS / "self_alignment_batches.py",
                    threads="1", minimap_preset="asm10", self_min_chain_score=200, self_minimizers=100,
                    self_max_secondary=10,
                )
                manifest_n10 = json.loads(manifest_path.read_text(encoding="utf-8"))
                self.assertEqual(manifest_n10["max_secondary"], 10)
                self.assertNotEqual(manifest_n10["batches"][0]["key"], key_n5)

                # Legacy manifest without max_secondary falls back cleanly without KeyError.
                legacy_manifest = dict(manifest_n5)
                legacy_manifest.pop("max_secondary")
                manifest_path.write_text(json.dumps(legacy_manifest), encoding="utf-8")
                (root / "seen_argv.json").unlink()
                with patch.object(batches, "ensure_index", return_value=root / "unused.mmi"):
                    # Cache hit from earlier n5 run still succeeds cleanly.
                    batches.run_batch(manifest_path, 0)
                self.assertFalse((root / "seen_argv.json").exists())
                # Fresh run with legacy manifest omits KeyError and defaults to -N 5.
                (Path(legacy_manifest["batches"][0]["directory"]) / "complete.json").unlink()
                with patch.object(batches, "ensure_index", return_value=root / "unused.mmi"):
                    batches.run_batch(manifest_path, 0)
                legacy_argv = json.loads((root / "seen_argv.json").read_text(encoding="utf-8"))
                self.assertEqual(legacy_argv[legacy_argv.index("-N") + 1], "5")

    def test_self_batch_record_cap_splits_many_small_contigs(self):
        import json
        namespace = load_generator()
        namespace["SELF_BATCH_BASES"] = 20_000_000
        self.assertEqual(namespace["SELF_BATCH_MAX_RECORDS"], 64)
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            run_dir = root / "operation"
            run_dir.mkdir()
            binary = root / "minimap2"
            binary.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            binary.chmod(0o755)
            target = run_dir / "self_target.fa"
            query = run_dir / "self_query.fa"
            name_map = run_dir / "self_name_map.tsv"
            restore = run_dir / "restore_self_paf.py"
            records = [f">gpm_pair_{i:09d}a\nACGTACGTAC\n" for i in range(1, 131)]
            target.write_text("".join(records), encoding="utf-8")
            query.write_text("".join(r.replace("a\n", "b\n") for r in records), encoding="utf-8")
            name_map.write_text("gpm_pair_000000001a\tc1\n", encoding="utf-8")
            restore.write_text("# stub\n", encoding="utf-8")
            with patch.dict(os.environ, {"PATH": str(root) + os.pathsep + os.environ.get("PATH", "")}):
                _master, tasks = namespace["write_self_batch_scripts"](
                    run_dir, target, query, name_map, restore, TOOLS / "self_alignment_batches.py",
                    threads="8", minimap_preset="asm10", self_min_chain_score=200, self_minimizers=100,
                )
            manifest = json.loads((run_dir / "self_batch_manifest.json").read_text(encoding="utf-8"))
            counts = [len(batch["entries"]) for batch in manifest["batches"]]
            self.assertEqual(counts, [64, 64, 2])
            self.assertEqual(len(tasks), 3)


if __name__ == "__main__":
    unittest.main()
