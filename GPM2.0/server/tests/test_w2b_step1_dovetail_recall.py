"""Small synthetic decision tests. The dovetail fixture uses a Python mapper stub."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from server.tests.test_dovetail_fast import _build_large_dovetail_workspace
from server.tests.test_q0_admission import dna
from server.tests.test_source_intervals import A, B, candidate, gap, segment
from server.tests.test_structural_support import member, row
from server.tools.lgz_core import donor_assignment_policy as donor
from server.tools.lgz_core import repair_common as common
from server.tools.lgz_core import repair_structural as structural
from server.tools.lgz_core import stage_replay, step1_engine as step1
from server.tools.lgz_core.structural_support import paf_fields


class Step1PairTests(unittest.TestCase):
    def setUp(self):
        self.gap = dict(chr="chr1", object_id="g", start0=10000, end0=10100)
        self.members = {"guide": member(size=30000)}
        self.records = {"guide": "A" * 10000 + "C" * 10000 + "G" * 10000}
        self.left = row(1, 1, 10000, 1, 10000)
        self.right = row(2, 10101, 20100, 20001, 30000)

    def screen(self, extra=(), indexed=True):
        pool, _ = step1.build_step1_candidates(
            [self.gap], [self.left, self.right, *extra], self.members, self.records, use_index=indexed)
        return pool

    def test_expands_after_opposite_strand_and_overlap_in_both_profiles(self):
        self.right["identity"] = .98
        bad = [dict(self.right, line_number=3, orientation="-", identity=1.),
               dict(self.right, line_number=4, ref_min=9000, identity=.99)]
        for indexed in (False, True):
            pool = self.screen(bad, indexed)
            self.assertEqual([r["right_line"] for r in pool if not r["reason"]], [2])
            self.assertEqual([r["reason"] for r in pool[:2]],
                             ["mummer_anchor_orientation_conflict", "mummer_anchor_order_or_overlap_invalid"])

    def test_nearest_anchors_are_measured_at_each_inner_gap_edge(self):
        extra = [dict(self.right, query_min=10002 + i, line_number=3 + i) for i in range(4)]
        self.assertEqual(self.screen(extra)[0]["right_line"], 2)
        self.assertEqual(self.screen([dict(self.left, line_number=9, query_max=10007)])[0]["left_line"], 1)

    def test_joint_validation_skips_better_minus_and_illegal_plus(self):
        c, = self.screen()
        step1.build_validation_queries([c], self.records)
        left = dict(candidate_id=c["candidate_id"], side="L", line_number=1, strand="+", tstart=0,
                    tend=10000, qstart=0, qend=10000, block_length=10000, identity=1., mapq=60)
        right = dict(left, side="R", line_number=2, tstart=10100, tend=20100, identity=.98)
        paf = [left, dict(right, line_number=3, strand="-", identity=1.),
               dict(right, line_number=4, tstart=9999, identity=.99), right]
        step1.validate_step1_candidates([c], paf, self.members, [])
        self.assertTrue(c["validation_passed"])
        self.assertEqual(c["validation_right_line"], 2)
        self.assertEqual(c["fill_sequence"], "C" * 10000)
        self.assertNotIn("_patch_record", c)

    def test_equal_strength_different_donor_cuts_abstain(self):
        c, = self.screen()
        step1.build_validation_queries([c], self.records)
        left = dict(candidate_id=c["candidate_id"], side="L", line_number=1, strand="+", tstart=0,
                    tend=10000, qstart=0, qend=10000, block_length=10000, identity=1., mapq=60)
        right = dict(left, side="R", line_number=2, tstart=10100, tend=20100, qend=9999)
        step1.validate_step1_candidates([c], [left, right, dict(right, line_number=3, qstart=1, qend=10000)],
                                        self.members, [])
        self.assertEqual(c["reason"], "candidate_validation_ambiguous_pair")

    def test_missing_codes_each_side_and_distance_boundaries(self):
        c, = self.screen()
        c.update(target_start=600001, target_end=800000)
        for side, edge in (("L", 600000), ("R", 800000)):
            hit = dict(candidate_id=c["candidate_id"], side=side, line_number=1, strand="+", mapq=20,
                       identity=.70, qstart=0, qend=100, tstart=1300000, tend=1300100)
            if side == "L":
                hit.update(tstart=99900, tend=100000)
            self.assertEqual(step1._validation_hits([hit], side, edge), ([hit], ""))
            distant = dict(hit, tend=99999) if side == "L" else dict(hit, tstart=1300001)
            for code, rows in (("no_hit", []), ("short", [dict(hit, qend=99)]),
                               ("low_identity", [dict(hit, identity=.69)]), ("low_mapq", [dict(hit, mapq=19)]),
                               ("distance", [distant])):
                probe = c.copy()
                step1.validate_step1_candidates([probe], rows, {}, [])
                self.assertEqual(probe["reason"], "candidate_validation_missing_flank")
                self.assertEqual(probe["missing_flanks"][side], "missing_flank_" + code)

    def test_impossible_span_not_sliced_and_boundary_reads_only_two_flanks(self):
        class Record:
            def __init__(self):
                self.reads = []

            def __getitem__(self, item):
                self.reads.append(item.stop - item.start)
                return "A" * self.reads[-1]

        record = Record()
        for length in (50_000_000, 1_111_112, 1_111_110):
            c = dict(candidate_id="c", patch_orientation="-", ref_record="x", patch_start=1,
                     patch_end=length, reason="")
            queries, _ = step1.build_validation_queries([c], {"x": record})
            if length > 1_111_110:
                self.assertEqual(c["reason"], "candidate_validation_invalid_insert_interval")
                self.assertFalse(queries or record.reads)
            else:
                self.assertEqual(record.reads, [55555, 55555])
                self.assertNotIn("patch_sequence", c)
        self.records = {"guide": range(1_100_000)}
        self.right.update(ref_min=1_010_202, ref_max=1_020_201)
        self.assertEqual(self.screen()[0]["reason"], "candidate_validation_invalid_insert_interval")


class DovetailTests(unittest.TestCase):
    def test_limits_bound_batches_not_recall(self):
        plans = [(str(chrom), i) for chrom in range(6) for i in range(64)] + [("0", 64)]
        batches = list(structural._dovetail_batches(plans))
        self.assertEqual(batches, list(structural._dovetail_batches(reversed(plans))))
        self.assertEqual([p for batch in batches for p in batch], sorted(plans, reverse=True))
        self.assertEqual(len(batches[0]), 256)
        for batch in batches:
            self.assertLessEqual(len(batch), 256)
            for chrom, _ in batch:
                self.assertLessEqual(sum(c == chrom for c, _ in batch), 64)
        overflow = [("z", i) for i in range(65)] + [("a", 0)]
        first, second = structural._dovetail_batches(overflow)
        self.assertEqual(first[-1], ("a", 0))
        self.assertEqual(second, [("z", 0)])

    def test_split_batches_keep_adjacent_cut_coordinates_and_witnesses(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws = _build_large_dovetail_workspace(root, min_large_bytes=4096)

            def run(out):
                out.mkdir()
                return structural.stage0_dovetails(root, out, "run", ws["q0_paths"], ws["gaps"],
                    ws["sources"], ws["minimap"], ws["make_authorization"](), threads=1)

            expected = run(root / "together")
            out = root / "split"
            batches = structural._dovetail_batches
            with patch.object(structural, "_dovetail_batches",
                              lambda plans: ([p] for batch in batches(plans) for p in batch)):
                self.assertEqual(run(out), expected)
            stats = json.loads((out / "dovetail_diagnostics.json").read_text())
            self.assertEqual((stats["batches"], stats["capped"], stats["accepted"]), (4, 3, 4))

    def test_infeasible_early_seams_do_not_starve_later_verified_joins(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws = _build_large_dovetail_workspace(root, min_large_bytes=4096)
            selection = root / "metadata/grt_q0_selection.json"
            doc = json.loads(selection.read_bytes())
            path = doc["construction"]["searches"]["chr1"]["path"]
            original = ws["q0_paths"]["chr1"]
            prefix = []
            for i in range(70):
                name = f"no_ref_{i}"
                ws["sources"]["ds_a", name] = "A" * 13000
                prefix.extend((dict(original[0], contig_name=name), original[1]))
                path["slices"].insert(i, dict(path["slices"][0], source=dict(dataset="ds_a", contig=name)))
                path["joins"].insert(i, path["joins"][0])
            selection.write_text(json.dumps(doc))
            paths = {"chr1": prefix + original}
            gaps = step1.gap_objects("chr1", "q0", step1.path_sequence(paths["chr1"], ws["sources"]))
            out = root / "early"
            out.mkdir()
            _, events, _ = structural.stage0_dovetails(root, out, "run", paths, gaps, ws["sources"],
                                                       ws["minimap"], ws["make_authorization"](), threads=1)
            stats = json.loads((out / "dovetail_diagnostics.json").read_text())
            self.assertEqual([event["object_id"] for event in events], [g["object_id"] for g in gaps[-2:][::-1]])
            self.assertEqual((stats["eligible"], stats["failed_projection"], stats["accepted"]), (2, 70, 2))
            self.assertFalse(stats["capped"] or stats["rival"] or stats["saturated"])

    def test_saturated_remap_still_abstains(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws = _build_large_dovetail_workspace(root, min_large_bytes=4096)
            out = root / "early"
            out.mkdir()
            with patch.object(structural, "bounded_pair_records", return_value=(["stub"] * 32, {})):
                _, events, _ = structural.stage0_dovetails(root, out, "run", ws["q0_paths"], ws["gaps"],
                    ws["sources"], ws["minimap"], ws["make_authorization"](), threads=1)
            stats = json.loads((out / "dovetail_diagnostics.json").read_text())
            self.assertEqual((len(events), stats["saturated"]), (1, 3))


class ProofAndReplayTests(unittest.TestCase):
    def test_direct_consumer_rejects_pre_joint_pairing_result(self):
        result = dict(decision_policy=step1.SOURCE_SUPPORT_POLICY["decision_policy"])
        with patch("server.tools.lgz_core.stage_cache.completed_stage_result", return_value=result):
            with self.assertRaisesRegex(SystemExit, "obsolete Step1 decision policy"):
                common.completed_stage_result(None, "step1")
            result["patch_cut_policy"] = common.PATCH_CUT_POLICY
            self.assertIs(common.completed_stage_result(None, "step1"), result)

    def test_proof_subcodes_are_audit_only(self):
        text = dna(7000, 123)
        policy = donor.AssignmentPolicy(dict(axes=["A"], sources=[dict(dataset=B.dataset, contig=B.contig,
            seq_length=7000, targets=[dict(target="A", support_bp=100), dict(target="B", support_bp=6000)])]))
        locus = policy.locus = object.__new__(donor.LocusEvidence)
        locus.reference = {"A": text * 2}
        c = candidate(B, start=3000, end=4000, target=(3000, 4000), chromosome="A")
        for code in ("source_seam", "low_identity", "nonunique_kmer", "secondary_unknown",
                     "secondary_saturated", "ref_disagreement", None):
            policy.paths = {"A": [segment(A, 0, 7000)]}
            if code == "source_seam":
                policy.paths["A"] = [segment(A, 0, 1000), segment(A, 1000, 7000)]
            locus.sources = {(k.dataset, k.contig): "A" * 7000 if code == "nonunique_kmer" else text for k in (A, B)}
            if code == "low_identity":
                locus.sources[B.dataset, B.contig] = "C" * 7000
            locus.secondary_limit = lambda ds: 0 if code == "secondary_unknown" else 1

            def hits(ds, q):
                start = 7000 if code == "ref_disagreement" and ds == A.dataset else 0
                h = paf_fields(f"{q}\t7000\t0\t7000\t+\tA\t14000\t{start}\t{start+7000}\t7000\t7000\t60\tcg:Z:7000M")
                return [h, dict(h, secondary=True)] if code == "secondary_saturated" else [h]

            locus.alignments = hits
            reason = policy.check(c, "addition")
            audit, = donor.audit_rows([c])
            if code:
                self.assertEqual(reason, "ambiguous_assignment_without_two_flanks")
                self.assertEqual(audit["proof_failure"], "proof_" + code)
                self.assertNotIn("assignment_anchor_proof", audit)
            else:
                self.assertIsNone(reason)
                self.assertNotIn("proof_failure", audit)
                self.assertIn("assignment_anchor_proof", audit)

    def test_list_backed_scalar_and_legacy_fallback(self):
        ids = ["ev-step1-mummer-1", "ev-step1-validation-1"]
        c = candidate(B, outcome="accepted", trim_left=0, trim_right=0, fill_sequence="C" * 100,
                      fill_length=100, evidence_ids=ids, reason="", evidence_id="stale")
        paths, _, events, _, _ = stage_replay.apply_round("run", "step1", "q0", "q1", ["chr1"],
            {"chr1": [segment(), gap(), segment()]}, {"chr1": "A" * 100 + "N" * 100 + "A" * 100},
            [dict(chr="chr1", object_id=c["object_id"], start0=100, end0=200)], [c], {}, "hash",
            {(A.dataset, A.contig): "A" * 100, (B.dataset, B.contig): "C" * 100})
        self.assertEqual(c["evidence_id"], ids[-1])
        self.assertEqual(paths["chr1"][1]["evidence_ids"], ids)
        self.assertEqual(events[0]["evidence_ids"], ids)
        self.assertEqual(stage_replay._definitive_evidence_id({"candidate_id": "legacy"}),
                         common.stable_id("ev-step1", "legacy", 22))

    def test_index_preserves_gap_precedence_and_reverse_fragment_membership(self):
        gaps = [dict(chr="chr1", object_id=str(i), start0=i * 100, end0=i * 100 + 20) for i in range(10)]
        for inventory in (gaps, gaps[::-1]):
            c = candidate(name="5", target=(500, 901))
            common.reject_candidates_spanning_other_gaps([c], inventory)
            expected = "6" if inventory is gaps else "9"
            self.assertEqual(c["reason"], "target_interval_spans_other_gap:" + expected)
        m = dict(member(size=1000), orientation="-")
        fragments = [dict(member_id=m["member_id"], fragment_id=str(i), fragment_start=i + 1, fragment_end=i + 100)
                     for i in range(0, 1000, 100)]
        c = candidate(start=100, end=200, member_id=m["member_id"])
        common.annotate_candidate_fragments([c], [m], fragments)
        self.assertEqual(c["fragment_id"], "800")
        fragments.insert(0, dict(fragments[0], fragment_end=1000, fragment_id="first"))
        common.annotate_candidate_fragments([c], [m], fragments)
        self.assertEqual(c["fragment_id"], "first")
