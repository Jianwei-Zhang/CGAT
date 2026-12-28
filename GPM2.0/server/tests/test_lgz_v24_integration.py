import unittest
from pathlib import Path
import tempfile

from lgz_core.stage_alignment import _copy_disambig_allowed, _refill_pair, refill_consistency, _competition
from lgz_core.donor_assignment_policy import LocusAssignmentPolicy, reads_splice_proof
from lgz_core.lgz_reads_assist import SCHEMA as READS_SCHEMA, discover_workspace_reads
from lgz_core.common import sha256_ascii
from refinement_admission import _verified_overhang_trim
from telomere_admission import strong_anchor, conserved_tip


class FakeSeqParent:
    def __init__(self, seq: bytes):
        self._seq = seq

    def seq(self, chrom, start, end):
        return self._seq[start:end]


class TestLgzV24Integration(unittest.TestCase):
    def test_copy_disambig_bounds(self):
        left = {"ds_targets": {"t1", "t2"}, "offsets": {("t1", "+", 1000), ("t1", "+", 20000)}, "trim": 0}
        right = {"ds_targets": {"t1", "t3"}, "offsets": {("t1", "+", 70000), ("t1", "+", 90000)}, "trim": 0}
        self.assertTrue(_copy_disambig_allowed(left, right, overlap=False, reference=True, legacy=False))
        self.assertFalse(_copy_disambig_allowed(left, right, overlap=True, reference=True, legacy=False))
        self.assertFalse(_copy_disambig_allowed(left, right, overlap=False, reference=False, legacy=False))
        # Non-flush trimmed anchors must not use local copy disambiguation
        self.assertFalse(_copy_disambig_allowed({**left, "trim": 50}, right, overlap=False, reference=True, legacy=False))
        # Boundary: 15 paired targets OK, 16 blocked
        t15 = {f"t{i}" for i in range(15)}
        self.assertTrue(_copy_disambig_allowed({"ds_targets": t15, "offsets": left["offsets"], "trim": 0},
                                               {"ds_targets": t15, "offsets": right["offsets"], "trim": 0},
                                               overlap=False, reference=True, legacy=False))
        many_targets = {f"t{i}" for i in range(16)}
        left_hi = {"ds_targets": many_targets, "offsets": {("t1", "+", 1000)}, "trim": 0}
        right_hi = {"ds_targets": many_targets, "offsets": {("t1", "+", 70000)}, "trim": 0}
        self.assertFalse(_copy_disambig_allowed(left_hi, right_hi, overlap=False, reference=True, legacy=False))
        # Boundary: 1000 rival pairs OK (1001*1 - 1 = 1000), 1001 blocked
        left_1000 = {"ds_targets": {"t1"}, "offsets": {("t1", "+", i * 1000) for i in range(1001)}, "trim": 0}
        right_1 = {"ds_targets": {"t1"}, "offsets": {("t1", "+", 5000000)}, "trim": 0}
        self.assertTrue(_copy_disambig_allowed(left_1000, right_1, overlap=False, reference=True, legacy=False))
        left_1001 = {"ds_targets": {"t1"}, "offsets": {("t1", "+", i * 1000) for i in range(1002)}, "trim": 0}
        self.assertFalse(_copy_disambig_allowed(left_1001, right_1, overlap=False, reference=True, legacy=False))

    def test_local_copy_disambig_rejects_shifted_equal_and_conflicting_projection(self):
        class FakeLocus:
            def __init__(self, map_by_key):
                self.map_by_key = map_by_key
            def alignments(self, ds, contig):
                return self.map_by_key.get((ds, contig), [])

        class FakePolicy:
            def __init__(self, profiles, locus):
                self.profiles = profiles
                self.locus = locus

        def make_hit(a, b, c, d, t="chr1", strand="+", mq=60):
            return {"ops": [(b - a, "M")], "a": a, "b": b, "c": c, "d": d,
                    "t": t, "strand": strand, "mq": mq, "secondary": False, "window": False}

        path = [
            {"segment_kind": "source", "length": 10000, "dataset_name": "Q", "contig_name": "cL", "source_start": 1, "source_end": 10000, "orientation": "+", "evidence_ids": []},
            {"segment_kind": "gap", "length": 100, "evidence_ids": []},
            {"segment_kind": "source", "length": 10000, "dataset_name": "Q", "contig_name": "cR", "source_start": 1, "source_end": 10000, "orientation": "+", "evidence_ids": []},
        ]
        gap = {"chr": "chr1", "start0": 10000, "end0": 10100}
        member = {"dataset_name": "D", "contig_name": "d1", "orientation": "+", "source_start": 1, "source_end": 200000}
        # Expected ref_delta = (20000 - 9999 - 1) = 10000
        base_hits = {
            ("Q", "cL"): [make_hit(0, 10000, 0, 10000)],
            ("Q", "cR"): [make_hit(0, 10000, 20000, 30000)],
        }
        # 1. Equal-length shifted copy [23k, 33k) vs [20k, 30k): MUST reject even with donor projection!
        left = {"side": "L", "target": "t1", "strand": "+", "qlen": 10000, "qend": 10000, "tend": 20000, "tstart": 10000,
                "trim": 0, "global_rival": True, "multi": False, "other_target": False,
                "offsets": {("t1", "+", 20000), ("t1", "+", 23000)}}
        right = {"side": "R", "target": "t1", "strand": "+", "qlen": 10000, "qstart": 0, "tstart": 30000, "tend": 40000,
                 "trim": 0, "global_rival": True, "multi": False, "other_target": False,
                 "offsets": {("t1", "+", 30000), ("t1", "+", 33000)}}
        locus_eq = FakeLocus({**base_hits, ("D", "d1"): [make_hit(10000, 40000, 0, 30000)]})
        # Use real donor_assignment_policy.snapshot() dict-shaped targets!
        chr1_target = [{"target": "chr1", "support_bp": 150000, "orientation": "+", "provenance": "ref_alignment"}]
        chr2_target = [{"target": "chr2", "support_bp": 150000, "orientation": "+", "provenance": "ref_alignment"}]
        pol_ok = FakePolicy({("D", "d1"): {"targets": chr1_target}}, locus_eq)
        self.assertIsNone(refill_consistency(left, right, gap, member, 20000, 30000, [0, 0], pol_ok, path, 500000, local_copy_disambig=True))

        # 2. Clearly separated rival (7 kb vs 10 kb), donor projection conflicts by 80 kb: MUST reject!
        left_sep = {**left, "offsets": {("t1", "+", 20000)}}
        right_sep = {**right, "offsets": {("t1", "+", 30000), ("t1", "+", 27000)}}
        locus_conflict = FakeLocus({**base_hits, ("D", "d1"): [make_hit(10000, 40000, 80000, 110000)]})
        pol_conflict = FakePolicy({("D", "d1"): {"targets": chr1_target}}, locus_conflict)
        self.assertIsNone(refill_consistency(left_sep, right_sep, gap, member, 20000, 30000, [0, 0], pol_conflict, path, 500000, local_copy_disambig=True))

        # 3. Donor assigned ONLY to another chromosome ("chr2"): MUST reject!
        pol_wrong_chr = FakePolicy({("D", "d1"): {"targets": chr2_target}}, FakeLocus(base_hits))
        self.assertIsNone(refill_consistency(left_sep, right_sep, gap, member, 20000, 30000, [0, 0], pol_wrong_chr, path, 500000, local_copy_disambig=True))

        # 4. Clearly separated rival (7 kb vs 10 kb), right chr, consistent/absent projection: MUST accept!
        pol_good = FakePolicy({("D", "d1"): {"targets": chr1_target}}, locus_eq)
        self.assertEqual(refill_consistency(left_sep, right_sep, gap, member, 20000, 30000, [0, 0], pol_good, path, 500000, local_copy_disambig=True), 0)

    def test_discover_workspace_reads_scans_01_inputs_03_reads(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            reads_dir = root / "01_inputs" / "03_reads"
            reads_dir.mkdir(parents=True)
            hifi = reads_dir / "HiFi_sample.fastq.gz"
            ont = reads_dir / "ONT_sample.fq.gz"
            ul = reads_dir / "sample_ul.fq.gz"
            non_ont = reads_dir / "cultivar_full.fastq.gz"
            for p in (hifi, ont, ul, non_ont):
                p.write_bytes(b"fake-reads")
            found = discover_workspace_reads(root)
            presets = {row["path"].name: row["preset"] for row in found}
            self.assertEqual(presets, {
                "HiFi_sample.fastq.gz": "map-hifi",
                "ONT_sample.fq.gz": "map-ont",
                "sample_ul.fq.gz": "map-ont",
            })

    def test_auto_reads_assay_resolves_minimap_dict_and_step3_status_filter(self):
        from unittest.mock import patch
        from lgz_core import step2_engine as s2
        import lgz_step3 as s3

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            reads_dir = root / "01_inputs" / "03_reads"
            reads_dir.mkdir(parents=True)
            (reads_dir / "hifi.fq.gz").write_bytes(b"fake-hifi")
            minimap_dict = {"resolved": "/usr/bin/minimap2", "version": "2.28"}
            seen_bins = []

            def fake_assay(server_dir, **kwargs):
                seen_bins.append(kwargs.get("minimap2_bin"))
                return {"schema": READS_SCHEMA, "reads_present": True, "flank_trims": {}, "terminal_support": {}}

            # Step 2 auto flank assay must pass minimap["resolved"], not dict
            with patch.object(s2, "run_lgz_reads_assay", side_effect=fake_assay):
                s2._auto_step2_flank_assay(
                    root, root, ["chr1"], {"chr1": "A" * 5000 + "N" * 100 + "C" * 5000},
                    "q1_corrected_round1", minimap_dict, 2,
                )
            self.assertEqual(seen_bins, ["/usr/bin/minimap2"])

            # Step 3 auto assay: skip present ends and missing ends without internal_telomere/probes
            seen_bins.clear()
            rows_no_need = [
                {"chr": "chr1", "terminal": "5prime", "object_id": "o1", "initial_status": "present"},
                {"chr": "chr1", "terminal": "3prime", "object_id": "o2", "initial_status": "missing_telomere", "internal_telomere": None},
            ]
            with patch.object(s3, "run_lgz_reads_assay", side_effect=fake_assay):
                out = s3._auto_step3_reads_assay(root, root, rows_no_need, [], {"chr1": "A" * 12000}, minimap_dict, 2)
            self.assertIsNone(out)
            self.assertEqual(seen_bins, [])

            # Step 3 auto assay: run when missing end has internal_telomere, passing minimap["resolved"]
            rows_need = [
                {"chr": "chr1", "terminal": "5prime", "object_id": "o1", "initial_status": "present"},
                {"chr": "chr1", "terminal": "3prime", "object_id": "o2", "initial_status": "missing_telomere",
                 "internal_telomere": {"tail_bp": 2000, "trim_authorized": False}},
            ]
            captured = {}
            def fake_step3_assay(server_dir, **kwargs):
                captured.update(kwargs)
                return {"schema": READS_SCHEMA, "reads_present": True, "flank_trims": {}, "terminal_support": {}}

            with patch.object(s3, "run_lgz_reads_assay", side_effect=fake_step3_assay):
                out = s3._auto_step3_reads_assay(root, root, rows_need, [], {"chr1": "A" * 12000}, minimap_dict, 2)
            self.assertIsNotNone(out)
            self.assertEqual(captured["minimap2_bin"], "/usr/bin/minimap2")
            self.assertEqual([f["object_id"] for f in captured["gap_flanks"]], ["o2"])

    def test_refill_spool_promote_preserves_fill_slice(self):
        from lgz_core import step2_engine as s2
        from lgz_core.stage_alignment import materialize_fill

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            members = [{"member_id": "m1", "dataset_name": "D", "contig_name": "c1",
                        "source_start": "1", "source_end": "5000", "orientation": "+", "fasta_record_name": "c1"}]
            fragments = [{"member_id": "m1", "fragment_id": "f1", "fragment_start": "1", "fragment_end": "5000"}]
            spool = s2.RefillSpool(root, members, fragments)
            try:
                gap = {"chr": "chr1", "object_id": "g1", "start0": 1000, "end0": 1100}
                spool.prepare([gap], set(), "round1", None, None)
                row = {
                    "candidate_id": "cand1", "object_id": "g1", "chr": "chr1",
                    "target_start": 1001, "target_end": 1100, "member_id": "m1",
                    "source_dataset": "D", "source_contig": "c1",
                    "source_start": 100, "source_end": 200, "orientation": "+",
                    "trim_left": 0, "trim_right": 0, "fill_length": 101,
                    "identity": 0.99, "aligned_length": 2000, "mapq": 60,
                    "left_paf_line": 1, "right_paf_line": 2,
                    "_fill_slice": ("c1", 99, 200, "+"),
                }
                spool.add(row)
                row["outcome"] = "candidate"
                row["reason"] = "passed_refill_flank_pair"
                spool.promote(row)
                stored = list(spool.rows("g1"))
                self.assertEqual(len(stored), 1)
                self.assertEqual(stored[0]["_fill_slice"], ["c1", 99, 200, "+"])
                materialize_fill(stored[0], {"c1": "A" * 5000})
                self.assertEqual(len(stored[0]["fill_sequence"]), 101)
            finally:
                spool.close()

    def test_reads_splice_proof_producer_validator_parity_on_foreign_insert(self):
        from unittest.mock import patch
        from lgz_core.donor_assignment_policy import Decision
        from lgz_core.reference_locality import IntervalDecision
        from lgz_core.contract.validator import _replay_donor_decision

        doc = {
            "schema": "donor_assignment_policy_v1",
            "axes": ["chr1"],
            "sources": [{"dataset": "D", "contig": "c1", "seq_length": 50000,
                         "targets": [{"target": "chr1", "support_bp": 40000, "orientation": "+", "provenance": "ref_alignment"}]}],
        }
        same_axis = IntervalDecision("needs_proof", "same_axis_overlap_without_proof", "single_chr_split", True)

        class FakeLocality:
            def authorize_donor_interval(self, ds, q, lo, hi, target, role):
                return same_axis

        class FakeLocus:
            def prove(self, candidate, role, paths):
                return None

        assay = {
            "schema": READS_SCHEMA,
            "reads_present": True,
            "splice_support": {"cand1": {"supported": True, "left_span": 5, "right_span": 4, "min_span": 4, "reason": "supported"}},
        }
        policy = LocusAssignmentPolicy(doc, lambda: FakeLocality())
        policy.locus = FakeLocus()
        policy.reads_assay = assay

        # When insert_screen rejects as exclusive_foreign_insert, producer drops proof -> same_axis_overlap_without_proof,
        # matching validator replay with proof=None; and validator rejects tampered reads_splice_proof!
        cand = {
            "candidate_id": "cand1", "chr": "chr1", "source_dataset": "D", "source_contig": "c1",
            "source_start": 1000, "source_end": 5000, "orientation": "+", "outcome": "candidate",
        }
        with patch("lgz_core.splice_proof.insert_screen", return_value=None):
            reason = policy.check(cand, "addition")
            self.assertEqual(reason, "same_axis_overlap_without_proof")
            self.assertEqual(cand["assignment_decision"]["reason"], "same_axis_overlap_without_proof")
            # Validator replays with proof=None cleanly
            _replay_donor_decision(cand, policy.profiles[("D", "c1")], same_axis, None, policy.locus, self.assertTrue)
            # Tampered bundle claiming reads_splice_proof MUST fail validator replay!
            tampered = dict(cand, assignment_decision={**cand["assignment_decision"], "status": "allowed", "reason": "reads_splice_proof"})
            proof = reads_splice_proof(assay, probe_id="cand1", target_chr="chr1")
            with self.assertRaises(AssertionError):
                _replay_donor_decision(tampered, policy.profiles[("D", "c1")], same_axis, proof, policy.locus, self.assertTrue)

        # When insert_screen passes, producer and validator both allow with reads_splice_proof
        with patch("lgz_core.splice_proof.insert_screen", return_value={"interval": [999, 5000], "target": "chr1", "exclusive_foreign_bp": 0}):
            reason = policy.check(cand, "addition")
            self.assertIsNone(reason)
            self.assertEqual(cand["assignment_decision"]["reason"], "reads_splice_proof")
            proof = reads_splice_proof(assay, probe_id="cand1", target_chr="chr1")
            _replay_donor_decision(cand, policy.profiles[("D", "c1")], same_axis, proof, policy.locus, self.assertTrue)

    def test_verified_overhang_trim_refinement_admission(self):
        row_ok = {
            "flank_trim_proof": {"L": {"trim": 450, "authority": "reads"}},
        }
        self.assertTrue(_verified_overhang_trim(row_ok, "L", 450))
        self.assertFalse(_verified_overhang_trim(row_ok, "L", 451))
        self.assertFalse(_verified_overhang_trim(row_ok, "R", 450))
        self.assertFalse(_verified_overhang_trim({}, "L", 450))

    def test_telomere_admission_aligned_gates(self):
        bindings = [
            {"original_id": "m1/1/ccs", "input_sha256": "a" * 64},
            {"original_id": "m2/2/ccs", "input_sha256": "b" * 64},
        ]
        self.assertTrue(strong_anchor({
            "anchor_identity": 0.955,
            "anchor_aligned_bp": 3500,
            "proximal_clip_bp": 100,
            "bindings": bindings,
        }))
        self.assertFalse(strong_anchor({
            "anchor_identity": 0.949,
            "anchor_aligned_bp": 3500,
            "proximal_clip_bp": 100,
            "bindings": bindings,
        }))
        parent = FakeSeqParent(b"A" * 1000 + b"C" * 5000)
        ext = b"G" * 1000 + b"T" * 500  # non-homologous 500 bp overhang
        self.assertFalse(conserved_tip(parent, "chr1", 6000, "L", 500, ext))
        self.assertTrue(conserved_tip(parent, "chr1", 6000, "L", 500, ext, {
            "tip_trim_bp": 500,
            "support_tier": "multi_molecule",
            "bindings": bindings,
        }))
        # Single molecule must NOT unlock non-homologous overhang trim
        self.assertFalse(conserved_tip(parent, "chr1", 6000, "L", 500, ext, {
            "tip_trim_bp": 500,
            "support_tier": "multi_molecule",
            "bindings": [bindings[0]],
        }))


if __name__ == "__main__":
    unittest.main()
