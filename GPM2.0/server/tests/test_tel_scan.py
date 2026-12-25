"""Shared literal-motif scanner; both physical layouts and frozen rules."""
import csv
import hashlib
import json
import os
from pathlib import Path
import subprocess
import shutil
import sys
import tempfile
import unittest
from concurrent.futures import ProcessPoolExecutor
from unittest.mock import patch

TOOLS = Path(__file__).resolve().parents[1] / "tools"
sys.path.insert(0, str(TOOLS))
from workspace_layout import initialize_workspace, WorkspaceLayout
from tel_scan import iter_rule_hits, scan


class TelScanTests(unittest.TestCase):
    def test_long_contig_only_scans_terminal_windows_in_source_coordinates(self):
        seq = bytearray(b"N" * 150_000)
        for offset, motif in [(49_900, b"TTAGG"), (60_000, b"TTAGG"), (100_000, b"CCTAA")]:
            seq[offset:offset + 100] = motif * 20
        hits = iter_rule_hits(seq.decode(), {"motif": "TTAGG", "min_repeat": 20})
        self.assertEqual(list(hits), [(49_901, 50_000, 20, "+"), (100_001, 100_100, 20, "-")])

    def test_short_and_touching_windows_return_one_intact_midpoint_hit(self):
        for length in (80_000, 100_000):
            with self.subTest(length=length):
                flank = length // 2 - 50
                seq = "N" * flank + "TTAGG" * 20 + "N" * flank
                hits = iter_rule_hits(seq, {"motif": "TTAGG", "min_repeat": 20})
                self.assertEqual(list(hits), [(flank + 1, flank + 100, 20, "+")])

    def test_both_layouts_preserve_literal_repeat_strands_coordinates_and_provenance(self):
        for version in (1, 2):
            with self.subTest(version=version), tempfile.TemporaryDirectory() as directory:
                root = Path(directory) / "workspace"
                root.mkdir()
                layout = initialize_workspace(root) if version == 2 else WorkspaceLayout(root, 1)
                values = {"tel/rules.tsv": "rule_id\tmotif\tmin_repeat\tprovenance\nknown\tAG\t2\t[]\n",
                          "cen/reference.tsv": "chr_name\n", "cen/library.fa": ""}
                for name, value in values.items():
                    path = layout.path(name)
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_text(value)
                snapshot = layout.path("metadata/annotation_library_snapshot.json")
                snapshot.parent.mkdir(parents=True, exist_ok=True)
                snapshot.write_text(json.dumps({"schema_version": 1, "files": {
                    name: hashlib.sha256(value.encode()).hexdigest() for name, value in values.items()}}))
                fasta = root / "new.fa"
                fasta.write_text(">p\nAGAGNNCTCT\n>negative\nACGTTGCA\n")
                before = {layout.path(name): layout.path(name).read_bytes() for name in values}
                chromosome, dataset = ("Chr1", "patch") if version == 1 else ("染色体一", "样本")
                result = subprocess.run([sys.executable, "-B", str(TOOLS / "tel_scan.py"), "--root", str(root),
                                         "--chr", chromosome, "--dataset", dataset + "=" + str(fasta)],
                                        capture_output=True, text=True)
                self.assertEqual(result.returncode, 0, result.stderr)
                output = layout.path("tel/chr_" + chromosome + "/" + dataset + ".tsv")
                with output.open() as stream:
                    rows = list(csv.DictReader(stream, delimiter="\t"))
                self.assertEqual([(r["start_bp"], r["end_bp"], r["strand"]) for r in rows],
                                 [("1", "4", "+"), ("7", "10", "-")])
                self.assertTrue(all(r["provenance"] == "[]" and r["seq_name"] == "p" for r in rows))
                for path, value in before.items():
                    self.assertEqual(path.read_bytes(), value)
                if version == 2:
                    self.assertFalse((root / "tel").exists())
                    self.assertFalse((root / "metadata").exists())
                rules = layout.path("tel/rules.tsv")
                rules.write_bytes(rules.read_bytes().replace(b"AG", b"AC"))
                with self.assertRaisesRegex(ValueError, "prepared annotation input changed"):
                    scan(root, chromosome, [dataset + "=" + str(fasta)])
                self.assertEqual(output.read_text().count("known\t"), 2)

    def test_reference_only_keeps_record_names_and_terminal_coordinates(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "tel").mkdir()
            (root / "tel/rules.tsv").write_text("rule_id\tmotif\tmin_repeat\nx\tAG\t2\n")
            fasta = root / "reference.fa"
            fasta.write_text(">a first\nAGAG\n>b\n" + "N" * 60000 + "AGAG" + "N" * 60000 + "CTCT\n")
            scan(root, "a", [], reference_fasta=fasta)
            self.assertFalse((root / "tel/chr_a").exists())
            self.assertEqual((root / "tel/reference_marks/chr_a.tsv").read_bytes(), (
                b"rule_id\treference_chr_name\tmotif\tmin_repeat\trepeat_count\tstart_bp\tend_bp\tstrand\n"
                b"x\ta\tAG\t2\t2\t1\t4\t+\n"
                b"x\tb\tAG\t2\t2\t120005\t120008\t-\n"))

    def test_actual_generated_command_executes_the_matching_numbered_runtime(self):
        from test_self_alignment_parameters import load_command_writer
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "workspace"
            layout = initialize_workspace(root, prepared_runtime=".lib")
            runtime = layout.path(".lib/tools")
            runtime.mkdir(parents=True)
            for name in ("tel_scan.py", "workspace_layout.py", "annotation_library.py"):
                shutil.copy2(TOOLS / name, runtime / name)
            rules = layout.path("tel/rules.tsv")
            rules.parent.mkdir(parents=True)
            rules.write_text("rule_id\tmotif\tmin_repeat\nx\tAG\t2\n")
            fasta = root / "patch.fa"
            fasta.write_text(">p\nAGAGNNCTCT\n")
            run = layout.path("runs/chr_chr/tel_scan")
            run.mkdir(parents=True)
            script = run / "command.sh"
            namespace = load_command_writer()
            namespace["threads"] = "10"
            datasets = [(f"-ds{i}", fasta) for i in range(12)]
            namespace["write_tel_scan_command_script"](script, run, root, "-chr", datasets)
            self.assertIn("/.lib/tools/tel_scan.py", script.read_text())
            # Generate once at -t 10; resume at -t 64 with other active scans.
            from alignment_tasks import allocate_threads
            grant = allocate_threads([len(datasets)] * 32, 64)[0]
            self.assertEqual(grant, 2)
            env = {**os.environ, "GPM_RUN_THREADS": "64", "GPM_TASK_THREADS": str(grant)}
            completed = subprocess.run(["bash", "-x", str(script)], env=env, capture_output=True, text=True)
            self.assertEqual(completed.returncode, 0, completed.stderr)
            self.assertIn("--threads 2\n", completed.stderr)
            self.assertEqual(len(list(layout.path("tel/chr_-chr").glob("*.tsv"))), len(datasets))
            self.assertFalse((root / "tel").exists())

    def test_dataset_scans_can_use_multiple_workers_without_changing_outputs(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "workspace"
            root.mkdir()
            (root / "tel").mkdir()
            (root / "tel/rules.tsv").write_text("rule_id\tmotif\tmin_repeat\nknown\tAG\t2\n")
            first = root / "first.fa"
            second = root / "second.fa"
            first.write_text(">p\nAGAGNNCTCT\n")
            second.write_text(">q\nCTCTNNAGAG\n")

            datasets = [f"first={first}", f"second={second}", f"third={first}"]
            scan(root, "Chr1", datasets, threads=1)
            expected = {p: p.read_bytes() for p in (root / "tel/chr_Chr1").glob("*.tsv")}
            with patch("tel_scan.ProcessPoolExecutor", wraps=ProcessPoolExecutor) as pool:
                scan(root, "Chr1", datasets, threads=2)
            pool.assert_called_once_with(max_workers=2)
            self.assertEqual({p: p.read_bytes() for p in expected}, expected)

            self.assertIn("known\tfirst\tp\tChr1", (root / "tel/chr_Chr1/first.tsv").read_text())
            self.assertIn("known\tsecond\tq\tChr1", (root / "tel/chr_Chr1/second.tsv").read_text())

    def test_unmarked_legacy_rules_keep_legacy_header_and_reject_path_names(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "tel").mkdir()
            (root / "tel/rules.tsv").write_text("rule_id\tmotif\tmin_repeat\nx\tA\t3\n")
            fasta = root / "source.fa"
            fasta.write_text(">u\nCCCAAAA\n")
            scan(root, "chr", ["ds=" + str(fasta)])
            self.assertNotIn("provenance", (root / "tel/chr_chr/ds.tsv").read_text())
            with self.assertRaisesRegex(ValueError, "unsafe"):
                scan(root, "chr", ["../escape=" + str(fasta)])


if __name__ == "__main__":
    unittest.main()
