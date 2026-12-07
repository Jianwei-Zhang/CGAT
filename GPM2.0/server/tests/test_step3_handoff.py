"""Step3 consumes sealed Q2/Dtel. A terminal with no search has no mapper evidence."""
import argparse
from collections import Counter
from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from server.tests import test_grt_repair_stages as stages
from server.tests.test_q0_admission import EvidenceFixture, dna
from server.tests.test_q0_publication import complete_workspace, run_prepare
from server.tools import lgz_step3 as step3
from server.tools.lgz_core.common import read_tsv


class Step3HandoffTests(unittest.TestCase):
    def prepared(self, parent, *, present):
        fixture = EvidenceFixture({"chr1": 60000})
        repeat = "TTTAGGG" * 80
        seq = dna(50000, 601)
        if present:
            seq = repeat + seq + repeat
        source = fixture.source("backbone", seq)
        fixture.ref(source, (0, len(seq)), (0, len(seq)))
        root = complete_workspace(fixture, parent)
        prepared = run_prepare(root)
        self.assertEqual(prepared.returncode, 0, prepared.stderr)
        helper = stages.GrtRepairStagesTests()
        tools = helper.make_tools(parent)
        env = dict(os.environ, FAKE_GRT_MINIMAP_LOG=str(parent/"map.log"), FAKE_GRT_MUMMER_LOG=str(parent/"mum.log"))
        result = helper.run_repair_stages(root, tools, env)
        self.assertEqual(result.returncode, 0, result.stderr)
        return root, argparse.Namespace(server_dir=root, threads=2, **{k: str(v) for k, v in tools.items()})

    def test_no_search_writes_terminal_decision_not_alignment_evidence(self):
        for present in (False, True):
            with self.subTest(present=present), tempfile.TemporaryDirectory() as directory:
                root, args = self.prepared(Path(directory), present=present)
                donors = {r["donor_kind"]: r for r in read_tsv(root/"metadata/grt_donor_sets.tsv")}
                dtel = root / donors["telomere"]["fasta_relpath"]
                self.assertEqual(int(donors["telomere"]["member_count"]) > 0, present)
                forbidden = [root/"runs", root/"grt/evidence/q0_prepare", root/"grt/q/q0.fa",
                             root/"grt/evidence/step2/result.json", root/"grt/evidence/step2/mummer",
                             root/donors["ordinary"]["fasta_relpath"]]
                counts, stdout, original_open = Counter(), io.StringIO(), Path.open
                def guard(path, *args, **kwargs):
                    self.assertFalse(any(path.is_relative_to(p) for p in forbidden), path)
                    counts[path] += 1
                    return original_open(path, *args, **kwargs)
                with patch.object(Path, "open", guard), redirect_stdout(stdout), patch.object(
                        step3, "cached_terminal_mummer", side_effect=AssertionError("no search required")):
                    step3.execute(args)
                self.assertEqual(counts[dtel], 1)  # Bind the actual Dtel bytes; use the loaded sources for its members.
                for dataset in read_tsv(root/"metadata/datasets.tsv"):
                    self.assertEqual(counts[root/dataset["fasta_relpath"]], 1)
                result = json.loads((root/"grt/evidence/step3/result.json").read_bytes())
                reason = "telomere_signal_already_present" if present else "empty_telomere_donor_set"
                rows = result["terminal_rows"]
                self.assertEqual([r["terminal"] for r in rows], ["5prime", "3prime"])
                self.assertEqual({(r["final_status"], r["reason"]) for r in rows},
                                 {("already_present" if present else "unresolved", reason)})
                self.assertEqual(stdout.getvalue().count(f"skipped ({reason})"), 2)
                self.assertFalse(any("task_evidence_id" in r for r in rows))
                self.assertEqual(result["evidence_rows"], [])
                self.assertEqual([(e["status"], e["reason"], e["evidence_ids"]) for e in result["events"]],
                                 [] if present else [("unresolved", reason, [])] * 2)
                self.assertEqual(len(result["attempts"]), 0 if present else 2)
                self.assertFalse((root/"grt/cache/telomere").exists())
                self.assertFalse((root/"grt/evidence/step3/mummer").exists())
                self.assertEqual((root/"grt/q/q2.fa").read_bytes(), (root/"grt/q/q3.fa").read_bytes())
                self.assertTrue((root/"grt/checkpoints/finalize.json").is_file())

    @patch.dict(os.environ, CGAT_STRICT_VERIFY="1")
    def test_finalize_reuses_loaded_sequences_but_reads_published_json_and_q3_digest(self):
        with tempfile.TemporaryDirectory() as directory:
            root, args = self.prepared(Path(directory), present=True)
            publish, open_path = step3.publish_metadata_and_finalize, Path.open
            reads = Counter()
            def count(path, mode="r", *args, **kwargs):
                if "r" in mode:
                    reads[path, mode] += 1
                return open_path(path, mode, *args, **kwargs)
            def observed(*args, **kwargs):
                with patch.object(Path, "open", count):
                    return publish(*args, **kwargs)
            with patch.object(step3, "publish_metadata_and_finalize", observed):
                step3.execute(args)
            q2, q3 = (root / f"grt/q/{version}.fa" for version in ("q2", "q3"))
            self.assertFalse(any(path == q2 for path, _ in reads))
            self.assertEqual((reads[q3, "r"], reads[q3, "rb"]), (1, 1))
            self.assertEqual(reads[root / "metadata/grt_final_path.json", "rb"], 2)  # parse + seal digest

    @patch.dict(os.environ, CGAT_STRICT_VERIFY="1")
    def test_finalize_does_not_seal_changed_path_or_changed_q3(self):
        for corrupt in ("path", "q3"):
            with self.subTest(corrupt=corrupt), tempfile.TemporaryDirectory() as directory:
                root, args = self.prepared(Path(directory), present=True)
                write = step3.atomic_write_json
                def change(path, payload, **kwargs):
                    write(path, payload, **kwargs)
                    if path.name != "grt_final_path.json":
                        return
                    if corrupt == "path":
                        published = json.loads(path.read_bytes())
                        published["chromosomes"][0]["q4_length"] += 1
                        path.write_text(json.dumps(published))
                    else:
                        # Simulate a different FASTA after Q3 has been parsed.
                        with (root/"grt/q/q3.fa").open("ab") as handle:
                            handle.write(b"A\n")
                message = "does not exactly reconstruct" if corrupt == "path" else "published Q3 FASTA differs"
                with patch.object(step3, "atomic_write_json", change), self.assertRaisesRegex(SystemExit, message):
                    step3.execute(args)
                self.assertFalse((root/"grt/checkpoints/finalize.json").exists())

    def test_changed_consumed_inputs_fail_before_q3(self):
        with tempfile.TemporaryDirectory() as directory:
            root, args = self.prepared(Path(directory), present=True)
            dtel = next(r for r in read_tsv(root/"metadata/grt_donor_sets.tsv") if r["donor_kind"] == "telomere")
            for path in (root/"grt/q/q2.fa", root/"grt/evidence/step2/q_segments.tsv", root/dtel["fasta_relpath"],
                         root/"grt/checkpoints/step2.json",
                         root/"metadata/grt_telomere_rules.tsv", root/"metadata/grt_q0_freeze.json",
                         root/"grt/evidence/step1/assignment_snapshot.json",
                         root/"grt/evidence/step1/suppressed_overlap_intervals.json",
                         root/"grt/evidence/step2/suppressed_overlap_intervals.json"):
                with self.subTest(path=path.name):
                    original = path.read_bytes()
                    path.write_bytes(original + b"\n")
                    try:
                        with self.assertRaises(SystemExit):
                            step3.execute(args)
                        self.assertFalse((root/"grt/q/q3.fa").exists())
                    finally:
                        path.write_bytes(original)
            path = root/"metadata/grt_q_segments.tsv"
            lines = path.read_text().splitlines()
            idx = next(i for i, row in enumerate(lines) if row.startswith("q2\t"))
            fields = lines[idx].split("\t")
            fields[lines[0].split("\t").index("segment_id")] = "foreign-segment"
            lines[idx] = "\t".join(fields)
            path.write_text("\n".join(lines) + "\n")
            with self.assertRaisesRegex(SystemExit, "Q2 segment registry"):
                step3.execute(args)
