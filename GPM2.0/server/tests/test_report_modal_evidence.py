"""Unit tests for Q0->Q1, Q1->Q2 and Q2->Q3 local modal visual evidence capture and rendering."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import sys
import tempfile
import unittest

TOOLS = Path(__file__).resolve().parents[1] / "tools"
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

from lgz_core.common import stable_id
from render_repair_story import DIALOG, _analyze_guide_geometry, _zoom, repair_card
from render_refinement_report import workbench_page
from render_terminal_story import _inspection
from report_repair_story import capture_step1_anchors, capture_step1_evidence, repair_stage
from report_structural_story import capture_step2_evidence, structural_stage


def _write_sealed(root: Path, rel: str, text: str, seals: dict[str, str]) -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    data = text.encode("utf-8")
    path.write_bytes(data)
    seals[rel] = hashlib.sha256(data).hexdigest()
    return path


class ReportModalEvidenceTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def test_step1_blank_event_id_structural_guide_capture_and_overlap_visual(self):
        h0, h1, h_donor = "a" * 64, "b" * 64, "c" * 64
        run_id = "grt-run-test01"
        obj_ov = "gap-ov-001"
        obj_cross = "gap-cross-002"
        eid_ov = stable_id("event", [run_id, "step1", obj_ov, "structural"], 24)
        eid_cross = stable_id("event", [run_id, "step1", obj_cross, "structural"], 24)
        cid_ov = "cand-ov-win"
        cid_cross = "cand-cross-win"
        ev_ov = stable_id("ev-step1-mummer", cid_ov, 22)
        ev_cross = stable_id("ev-step1-mummer", cid_cross, 22)

        seals: dict[str, str] = {}
        frozen_seals: dict[str, str] = {f"grt/donors/D0.fa": h_donor}
        _write_sealed(
            self.root,
            "metadata/grt_donor_members.tsv",
            "\t".join([
                "donor_set_id", "member_id", "dataset_name", "contig_name",
                "source_start", "source_end", "orientation", "fasta_record_name",
            ]) + "\n"
            + "\t".join(["D0", "mem-1", "DS2_hybrid", "ptg000076l", "1", "171541", "+", "D0__mem1"]) + "\n",
            frozen_seals,
        )
        (self.root / "metadata/grt_q0_freeze.json").write_text(
            json.dumps({"artifacts": frozen_seals}), encoding="utf-8"
        )

        # Sealed candidates.tsv with blank event_id on structural rows + competing losers
        cand_cols = [
            "candidate_id", "stage", "chr", "object_id", "action", "member_id",
            "source_dataset", "source_contig", "source_start", "source_end", "orientation",
            "target_start", "target_end", "input_start", "input_end", "trim_left", "trim_right",
            "fill_length", "identity", "aligned_length", "mapq", "left_line", "right_line",
            "validation_passed", "outcome", "reason", "event_id",
            "error_type", "error_subtype", "error_features_json", "confidence", "confidence_score",
            "repair_mode", "repair_reason",
        ]
        cand_rows = [
            [
                cid_ov, "step1", "chr1", obj_ov, "delete", "mem-1",
                "DS2_hybrid", "ptg000076l", "1", "171541", "+",
                "28594667", "28601285", "28601186", "28689110", "0", "0",
                "0", "0.99635", "186545", "0", "25742", "25567",
                "true", "accepted", "reference_overlap_with_margin", "",
                "type5", "medium_ref_overlap", '["ref_overlap_14965"]', "high", "0.915",
                "aggressive", "conservative_conditions_met",
            ],
            [
                "cand-ov-lose1", "step1", "chr1", obj_ov, "delete", "mem-1",
                "DS2_hybrid", "ptg000076l", "1", "171541", "+",
                "28594667", "28601285", "28601186", "28689110", "0", "0",
                "0", "0.95", "10000", "0", "1", "2",
                "true", "rejected", "lower_score", "",
                "type5", "medium_ref_overlap", "[]", "medium", "0.5",
                "aggressive", "loser",
            ],
            [
                "cand-ov-lose2", "step1", "chr1", obj_ov, "delete", "mem-1",
                "DS2_hybrid", "ptg000076l", "1", "171541", "+",
                "28594667", "28601285", "28601186", "28689110", "0", "0",
                "0", "0.80", "5000", "0", "1", "2",
                "false", "rejected", "failed_validation", "",
                "type5", "medium_ref_overlap", "[]", "low", "0.2",
                "aggressive", "loser",
            ],
            [
                cid_cross, "step1", "chr1", obj_cross, "replace", "mem-1",
                "DS2_hybrid", "ptg000076l", "1", "171541", "+",
                "100000", "100100", "99500", "100600", "500", "500",
                "0", "0.999", "20000", "0", "30001", "",
                "true", "accepted", "crossing_alignment_error_region", "",
                "type1", "crossing_alignment", '["crossing_alignment"]', "high", "0.88",
                "aggressive", "conservative_conditions_met",
            ],
        ]
        _write_sealed(
            self.root,
            "grt/evidence/step1/candidates.tsv",
            "\t".join(cand_cols) + "\n" + "\n".join("\t".join(r) for r in cand_rows) + "\n",
            seals,
        )

        # Sealed evidence.tsv (compacted result.evidence_rows dict tests disk fallback too!)
        ev_cols = ["evidence_id", "stage", "coordinate_system", "q_source_sha256", "target_sha256", "target_chr"]
        ev_rows = [
            [ev_ov, "step1", "mummer_1_based_closed", h0, h_donor, "chr1"],
            [ev_cross, "step1", "mummer_1_based_closed", h0, h_donor, "chr1"],
        ]
        _write_sealed(
            self.root,
            "grt/evidence/step1/evidence.tsv",
            "\t".join(ev_cols) + "\n" + "\n".join("\t".join(r) for r in ev_rows) + "\n",
            seals,
        )

        # Sealed mummer/alignments.tsv with authentic show-coords raw_line
        aln_cols = [
            "stage", "chr", "line_number", "member_id", "source_dataset", "source_contig",
            "ref_record", "ref_start", "ref_end", "query_start", "query_end",
            "orientation", "identity", "ref_length", "query_length", "raw_line",
        ]
        aln_rows = [
            [
                "step1", "chr1", "25742", "mem-1", "DS2_hybrid", "ptg000076l",
                "D0__mem1", "72761", "87725", "28579663", "28594666",
                "+", "0.9927", "171541", "37195691",
                "72761 87725 | 28579663 28594666 | 14965 15004 | 99.27 | 171541 37195691 | D0__mem1 chr1",
            ],
            [
                "step1", "chr1", "25567", "mem-1", "DS2_hybrid", "ptg000076l",
                "D0__mem1", "1", "171541", "28601286", "28772826",
                "+", "1.0", "171541", "37195691",
                "1 171541 | 28601286 28772826 | 171541 171541 | 100.00 | 171541 37195691 | D0__mem1 chr1",
            ],
            [
                "step1", "chr1", "30001", "mem-1", "DS2_hybrid", "ptg000076l",
                "D0__mem1", "10001", "30000", "90001", "110000",
                "+", "0.999", "171541", "37195691",
                "10001 30000 | 90001 110000 | 20000 20000 | 99.90 | 171541 37195691 | D0__mem1 chr1",
            ],
        ]
        _write_sealed(
            self.root,
            "grt/evidence/step1/mummer/alignments.tsv",
            "\t".join(aln_cols) + "\n" + "\n".join("\t".join(r) for r in aln_rows) + "\n",
            seals,
        )

        ck = {
            "stage": "step1",
            "status": "success",
            "input_fingerprint": "fp-1",
            "fingerprint_payload": {"q_source_sha256": h0, "donor_target_sha256": h_donor},
            "output_hashes": seals,
        }
        ck_path = self.root / "grt/checkpoints/step1.json"
        ck_path.parent.mkdir(parents=True, exist_ok=True)
        ck_path.write_text(json.dumps(ck), encoding="utf-8")

        result = {
            "stage": "step1",
            "input_fingerprint": "fp-1",
            "q_input_version": "q0",
            "q_output_version": "q1",
            "q_input_sha256": h0,
            "q_output_sha256": h1,
            "donor_set_id": "D0",
            "target_sha256": h_donor,
            "evidence_rows": {"report_table": "evidence", "row_count": 2},
            "events": [
                {
                    "run_id": run_id,
                    "event_id": eid_ov,
                    "stage": "step1",
                    "chr": "chr1",
                    "object_id": obj_ov,
                    "action": "delete",
                    "status": "accepted",
                    "reason": "reference_overlap_with_margin",
                    "q_before": {"version": "q0", "sha256": h0, "start": 28601186, "end": 28689110},
                    "q_after": {"version": "q1", "sha256": h1, "start": 28601186, "end": 28601285},
                    "source": None,
                    "evidence_ids": [ev_ov],
                    "edit": {"replacement_kind": "gap", "replacement_length": 100},
                    "classification": {
                        "error_type": "type5",
                        "error_subtype": "medium_ref_overlap",
                        "features": ["ref_overlap_14965"],
                        "confidence": "high",
                        "confidence_score": 0.915,
                    },
                    "repair_mode": "aggressive",
                    "repair_reason": "conservative_conditions_met",
                },
                {
                    "run_id": run_id,
                    "event_id": eid_cross,
                    "stage": "step1",
                    "chr": "chr1",
                    "object_id": obj_cross,
                    "action": "replace",
                    "status": "accepted",
                    "reason": "crossing_alignment_error_region",
                    "q_before": {"version": "q0", "sha256": h0, "start": 99500, "end": 100600},
                    "q_after": {"version": "q1", "sha256": h1, "start": 99500, "end": 99599},
                    "source": None,
                    "evidence_ids": [ev_cross],
                    "edit": {"replacement_kind": "gap", "replacement_length": 100},
                },
            ],
        }

        # Backward compatibility: step1_anchors stays donor-only
        self.assertEqual(capture_step1_anchors(self.root, result), {})

        ev_map = capture_step1_evidence(self.root, result)
        self.assertEqual(set(ev_map.keys()), {eid_ov, eid_cross})
        ov_w = ev_map[eid_ov]
        self.assertEqual(ov_w["role"], "guide")
        self.assertEqual(ov_w["guide"], {"dataset": "DS2_hybrid", "name": "ptg000076l"})
        self.assertEqual([a["side"] for a in ov_w["anchors"]], ["L", "R"])
        self.assertAlmostEqual(ov_w["anchors"][0]["identity"], 0.9927, places=4)
        self.assertEqual(ov_w["anchors"][0]["aligned_length"], 15004)
        self.assertEqual(ov_w["anchors"][0]["aligned_length_basis"], "mummer_len2")
        self.assertEqual(ov_w["decision"]["candidates_evaluated"], 3)
        self.assertEqual(ov_w["decision"]["candidates_validated"], 2)

        # Crossing single-hit guide must NOT fabricate a second anchor
        self.assertEqual(len(ev_map[eid_cross]["anchors"]), 1)
        self.assertEqual(ev_map[eid_cross]["anchors"][0]["side"], "single")

        facts = {
            "result": result,
            "step1_anchors": {},
            "step1_evidence": ev_map,
            "sequence_versions": {
                "q0": {"sha256": h0, "sequences": [{"sequence": "chr1", "length_bp": 37195691}]},
                "q1": {"sha256": h1, "sequences": [{"sequence": "chr1", "length_bp": 37107866}]},
            },
        }
        scene = repair_stage(facts)
        html = workbench_page("报告", "Report", repair_card({"inputs": {"assemblies": []}, "step1_scene": scene}) + DIALOG)
        self.assertEqual(html.count("<polygon"), 3)  # 2 for overlap pair + 1 for single crossing hit
        self.assertIn("Overlap 14,965 bp", html)
        self.assertIn("引导轨同源重叠 14,965 bp", html)
        self.assertIn("99.27%", html)
        self.assertIn("100.00%", html)
        self.assertIn("1 采纳 / 3 条记录候选 · 2 通过校验", html)
        self.assertIn("不向结果序列写入引导碱基", html)

    def test_step2_multi_evidence_refill_paf_capture_and_visual(self):
        h1, h2, h_donor = "1" * 64, "2" * 64, "3" * 64
        q_work_sha = "4" * 64
        eid = "event-refill-win"
        orig_obj = "gap-origin-q1"
        work_obj = "gap-working-q1corr"
        cid_win = "cand-refill-win"
        ev_win = stable_id("ev-step2-refill", cid_win, 22)

        seals: dict[str, str] = {}
        frozen_seals: dict[str, str] = {"grt/donors/D0.fa": h_donor}
        _write_sealed(
            self.root,
            "metadata/grt_donor_members.tsv",
            "\t".join([
                "donor_set_id", "member_id", "dataset_name", "contig_name",
                "source_start", "source_end", "orientation", "fasta_record_name",
            ]) + "\n"
            + "\t".join(["D0", "mem-7", "DS7_hap2", "h2tg000074l", "1", "100000", "+", "D0__mem7"]) + "\n",
            frozen_seals,
        )
        (self.root / "metadata/grt_q0_freeze.json").write_text(
            json.dumps({"artifacts": frozen_seals}), encoding="utf-8"
        )

        paf_rel = "grt/evidence/step2/refill/round1/by_chr/chr1/result.paf"
        proj_rel = "grt/evidence/step2/refill/round1/by_chr/chr1/flank_projection.json"
        _write_sealed(
            self.root,
            proj_rel,
            json.dumps({
                "schema_version": "grt_refill_flank_projection_v1",
                "chr": "chr1",
                "q_length": 500000,
                "query_sha256": q_work_sha,
                "queries": {
                    f"flank__{work_obj}__L": {"q_start": 100001, "q_end": 110000},
                    f"flank__{work_obj}__R": {"q_start": 110101, "q_end": 120100},
                },
            }),
            seals,
        )
        _write_sealed(
            self.root,
            paf_rel,
            "\n".join([
                f"flank__{work_obj}__L\t10000\t0\t10000\t+\tD0__mem7\t100000\t2206\t12206\t9980\t10000\t60",
                f"flank__{work_obj}__R\t10000\t5102\t10000\t+\tD0__mem7\t100000\t63107\t68005\t4898\t4898\t55",
            ]) + "\n",
            seals,
        )

        params_json = json.dumps({
            "flank_projection_relpath": proj_rel,
            "flank_projection_sha256": seals[proj_rel],
        })
        ev_cols = [
            "evidence_id", "stage", "evidence_type", "coordinate_system",
            "q_source_sha256", "query_sha256", "target_sha256",
            "raw_artifact_relpath", "raw_artifact_sha256", "parameters_json",
        ]
        # Event carries 25 candidate evidence_ids (previously broke `len(matches) == 1`!)
        extra_eids = [stable_id("ev-step2-refill", f"cand-lose-{i}", 22) for i in range(24)]
        ev_rows = [
            [ev_win, "step2", "corrected_gap_flank_refill", "paf_0_based_half_open", h1, q_work_sha, h_donor, paf_rel, seals[paf_rel], params_json]
        ] + [
            [x, "step2", "corrected_gap_flank_refill", "paf_0_based_half_open", h1, q_work_sha, h_donor, paf_rel, seals[paf_rel], params_json]
            for x in extra_eids
        ]
        _write_sealed(
            self.root,
            "grt/evidence/step2/evidence.tsv",
            "\t".join(ev_cols) + "\n" + "\n".join("\t".join(r) for r in ev_rows) + "\n",
            seals,
        )

        cand_cols = [
            "candidate_id", "stage", "chr", "object_id", "action", "member_id",
            "source_dataset", "source_contig", "source_start", "source_end", "orientation",
            "target_start", "target_end", "input_start", "input_end",
            "left_line", "right_line", "validation_passed", "outcome", "event_id", "repair_reason",
        ]
        r1_rows = [
            [cid_win, "step2", "chr1", work_obj, "refill", "mem-7", "DS7_hap2", "h2tg000074l", "12207", "63107", "+", "110001", "110100", "110001", "115202", "1", "2", "true", "accepted", eid, "best_refill"],
            ["cand-lose-0", "step2", "chr1", work_obj, "refill", "mem-7", "DS7_hap2", "h2tg000074l", "1", "2000", "+", "110001", "110100", "110001", "110100", "1", "2", "true", "rejected", "", ""],
            ["cand-lose-1", "step2", "chr1", work_obj, "refill", "mem-7", "DS7_hap2", "h2tg000074l", "1", "2000", "+", "110001", "110100", "110001", "110100", "1", "2", "false", "rejected", "", ""],
        ]
        _write_sealed(
            self.root,
            "grt/evidence/step2/refill_round1_candidates.tsv",
            "\t".join(cand_cols) + "\n" + "\n".join("\t".join(r) for r in r1_rows) + "\n",
            seals,
        )
        _write_sealed(self.root, "grt/evidence/step2/refill_round2_candidates.tsv", "\t".join(cand_cols) + "\n", seals)
        _write_sealed(self.root, "grt/evidence/step2/correction_candidates.tsv", "\t".join(cand_cols) + "\n", seals)

        ck = {
            "stage": "step2",
            "status": "success",
            "input_fingerprint": "fp-2",
            "fingerprint_payload": {"q_source_sha256": h1, "donor_target_sha256": h_donor},
            "output_hashes": seals,
        }
        ck_path = self.root / "grt/checkpoints/step2.json"
        ck_path.parent.mkdir(parents=True, exist_ok=True)
        ck_path.write_text(json.dumps(ck), encoding="utf-8")

        result = {
            "stage": "step2",
            "input_fingerprint": "fp-2",
            "q_input_version": "q1",
            "q_output_version": "q2",
            "q_input_sha256": h1,
            "q_output_sha256": h2,
            "donor_set_id": "D0",
            "target_sha256": h_donor,
            "evidence_rows": {"report_table": "evidence", "row_count": len(ev_rows)},
            "events": [
                {
                    "event_id": eid,
                    "stage": "step2",
                    "chr": "chr1",
                    "object_id": orig_obj,
                    "corrected_object_id": work_obj,
                    "action": "refill",
                    "status": "accepted",
                    "reason": "accepted_by_global_interval_arbitration",
                    "q_before": {"version": "q1", "sha256": h1, "start": 110001, "end": 168000},
                    "q_after": {"version": "q2", "sha256": h2, "start": 110001, "end": 160901},
                    "source": {"dataset": "DS7_hap2", "contig": "h2tg000074l", "start": 12207, "end": 63107, "orientation": "+"},
                    "evidence_ids": [ev_win, *extra_eids],
                    "edit": {
                        "operation": "replace_interval",
                        "replacement_kind": "source",
                        "input_coordinate_space": "step2_corrected_1_based_closed",
                        "input_start": 110001,
                        "input_end": 115202,
                        "trim_left": 0,
                        "trim_right": 5102,
                    },
                }
            ],
        }

        ev2 = capture_step2_evidence(self.root, result)
        self.assertIn(eid, ev2)
        w = ev2[eid]
        self.assertEqual(w["round"], 1)
        self.assertEqual(w["before"], [110000, 110100])
        self.assertEqual(w["edit_before"], [110000, 115202])
        self.assertEqual(len(w["anchors"]), 2)
        self.assertEqual([a["side"] for a in w["anchors"]], ["L", "R"])
        self.assertAlmostEqual(w["anchors"][0]["identity"], 0.998, places=4)
        self.assertEqual(w["anchors"][0]["mapq"], 60)
        self.assertEqual(w["anchors"][1]["aligned_length"], 4898)
        self.assertEqual(w["decision"]["candidates_evaluated"], 3)
        self.assertEqual(w["decision"]["candidates_validated"], 2)

        facts = {
            "result": result,
            "step2_evidence": ev2,
            "sequence_versions": {
                "q1": {"sha256": h1, "sequences": [{"sequence": "chr1", "length_bp": 500000}]},
                "q2": {"sha256": h2, "sequences": [{"sequence": "chr1", "length_bp": 492901}]},
            },
        }
        scene = structural_stage(facts)
        html = workbench_page("报告", "Report", repair_card({"inputs": {"assemblies": []}, "step2_scene": scene}, structural=True) + DIALOG)
        self.assertEqual(html.count("<polygon"), 2)
        self.assertNotIn("Admitted donor bridge", html)
        self.assertIn("99.80%", html)
        self.assertIn("100.00%", html)
        self.assertIn("PAF 比对块", html)
        self.assertIn("工作区间替换", html)
        self.assertIn("5,202 bp → 50,901 bp", html)
        self.assertIn("1 采纳 / 3 条记录候选 · 2 通过校验", html)

    def test_guide_geometry_minus_strand_gap_orientation_conflict_and_legacy_untyped(self):
        # 1. Minus-strand collinear gap (exact 6_Mishima-AB geometry: 7,226 bp guide span)
        g_minus = _analyze_guide_geometry([
            {"side": "L", "q": [34674364, 41208232], "source": [14816359, 21350221], "strand": "-"},
            {"side": "R", "q": [41208332, 46545234], "source": [9472255, 14809133], "strand": "-"},
        ])
        self.assertIsNone(g_minus["overlap"])
        self.assertFalse(g_minus["ori_conflict"])
        self.assertEqual(g_minus["gap_bp"], 7226)
        svg_gap = _zoom(
            {
                "before": [41208232, 41208332],
                "source": {"start": 9472255, "end": 21350221, "strand": "+"},
                "anchors": [
                    {"side": "L", "q": [34674364, 41208232], "source": [14816359, 21350221], "strand": "-"},
                    {"side": "R", "q": [41208332, 46545234], "source": [9472255, 14809133], "strand": "-"},
                ],
            },
            top_label="q0",
            bottom_label="contig-197",
            is_guide=True,
        )
        self.assertIn("Guide span 7,226 bp", svg_gap)
        # All-minus guide anchors must auto-orient the guide track to (rev) so L/R ribbons do not cross
        self.assertIn("(rev)", svg_gap)

        # 2. Opposite strands -> explicit orientation conflict, stays forward '+' (no rev) and no inferred gap
        g_ori = _analyze_guide_geometry([
            {"side": "L", "q": [1000, 5000], "source": [1000, 5000], "strand": "+"},
            {"side": "R", "q": [6000, 10000], "source": [7000, 11000], "strand": "-"},
        ])
        self.assertTrue(g_ori["ori_conflict"])
        self.assertIsNone(g_ori["guide_gap"])
        svg_ori = _zoom(
            {
                "before": [5000, 6000],
                "source": {"start": 1000, "end": 11000, "strand": "+"},
                "anchors": [
                    {"side": "L", "q": [1000, 5000], "source": [1000, 5000], "strand": "+"},
                    {"side": "R", "q": [6000, 10000], "source": [7000, 11000], "strand": "-"},
                ],
            },
            top_label="q1",
            bottom_label="contig-ori",
            is_guide=True,
        )
        self.assertNotIn("(rev)", svg_ori)

        # 3. Legacy untyped anchors -> returns None (must never invent L/R conflict)
        self.assertIsNone(_analyze_guide_geometry([
            {"q": [1000, 5000], "source": [1000, 5000], "strand": "+"},
            {"q": [6000, 10000], "source": [4000, 9000], "strand": "+"},
        ]))

    def test_gapless_point_junction_renders_zero_bp_seamless_cut(self):
        h0, h1 = "a" * 64, "b" * 64
        facts = {
            "result": {
                "stage": "step1",
                "q_input_version": "q0",
                "q_output_version": "q1",
                "q_input_sha256": h0,
                "q_output_sha256": h1,
                "events": [
                    {
                        "event_id": "ev-seamless",
                        "stage": "step1",
                        "chr": "chr1",
                        "status": "accepted",
                        "action": "delete",
                        "reason": "direct_source_overlap_keep_left_trim_right",
                        "q_before": {"version": "q0", "sha256": h0, "start": 10001, "end": 15000},
                        # Point junction where start == end in 1-based closed space
                        "q_after": {"version": "q1", "sha256": h1, "start": 10001, "end": 10001},
                        "source": None,
                        "edit": {"operation": "replace_interval", "replacement_kind": "none", "replacement_length": 0},
                    }
                ],
            },
            "sequence_versions": {
                "q0": {"sha256": h0, "sequences": [{"sequence": "chr1", "length_bp": 30000}]},
                "q1": {"sha256": h1, "sequences": [{"sequence": "chr1", "length_bp": 25000}]},
            },
        }
        scene = repair_stage(facts)
        html = workbench_page("报告", "Report", repair_card({"inputs": {"assemblies": []}, "step1_scene": scene}) + DIALOG)
        self.assertIn("0 bp (seamless)", html)
        self.assertNotIn("1 bp N", html)

    def test_terminal_accepted_qc_scorecard_zorder_and_alternative_isolation(self):
        winner = {
            "id": "tel-win",
            "chr": "NC_1",
            "end": "5prime",
            "object": "obj-1",
            "rank": 1,
            "dataset": "DS3_nextdenovo",
            "name": "ctg001340",
            "source": [354109, 506164],
            "strand": "-",
            "used": [0, 152022],
            "signals": [[0, 1850]],
            "telomere_repeat_count": 260,
            "status": "accepted",
            "reason": "accepted_by_terminal_rank_and_global_interval_arbitration",
            "event": "ev-tel-1",
            "alignment": {
                "gates": {"overlap": 3000, "mapq": 20, "identity": 0.99},
                "hits": [
                    {"extract": [120945, 152022], "q2": [0, 31007], "strand": "+", "mapq": 60, "identity": 0.99537, "failed": [], "selected": True},
                    {"extract": [57767, 61588], "q2": [28816, 32638], "strand": "+", "mapq": 5, "identity": 0.92, "failed": ["mapq", "identity"], "selected": False},
                ],
            },
        }
        loser = {
            "id": "tel-lose",
            "chr": "NC_1",
            "end": "5prime",
            "object": "obj-1",
            "rank": 2,
            "dataset": "DS1_flye",
            "name": "ctg_bad",
            "source": [0, 8000],
            "strand": "+",
            "used": None,
            "signals": [],
            "status": "rejected",
            "reason": "no_high_stringency_terminal_overlap",
            "event": None,
            "alignment": {
                "gates": {"overlap": 3000, "mapq": 20, "identity": 0.99},
                "hits": [
                    {"extract": [0, 1200], "q2": [0, 1200], "strand": "+", "mapq": 12, "identity": 0.95, "failed": ["overlap", "mapq", "identity"], "selected": False},
                ],
            },
        }
        end = {
            "state": "recovered",
            "reason": "accepted_by_terminal_rank_and_global_interval_arbitration",
            "q2_length": 500000,
            "window": [0, 2000],
            "selected": {
                "span": [0, 152022],
                "cut": 31007,
                "event": "ev-tel-1",
                "dataset": "DS3_nextdenovo",
                "name": "ctg001340",
                "source": [354109, 506164],
                "strand": "-",
            },
            "count": 2,
            "candidates": [winner, loser],
            "matched_motifs": [{"motif": "CCCTAAA", "strand": "-", "base_motif": "TTTAGGG", "rule_name": "plant"}],
            "q2_signals": [],
            "q3_signals": [[0, 1850]],
        }
        html = _inspection(end, "5prime", 621015)
        self.assertIn("采纳命中质控过门证据", html)
        self.assertIn("31,077 bp", html)
        self.assertIn("≥ 3,000 bp", html)
        self.assertIn("99.54%", html)
        self.assertIn("≥ 99.00%", html)
        self.assertIn("≥ 20", html)
        self.assertIn("+121,015 bp", html)
        self.assertIn("1 采纳 / 2 条记录候选", html)
        self.assertIn("最大 1,850 bp", html)

        # Winner SVG must paint failed polygon BEFORE selected polygon (z-order)
        primary_part, alt_part = html.split('<details class="tel-cand-fold">', 1)
        self.assertLess(primary_part.index("FAIL (mapq, identity)"), primary_part.index("PASS · selected"))
        # Rejected alternative candidate must NOT superimpose winner's q3 outcome or cut line
        self.assertNotIn("q2 cut after base 31,007", alt_part)
        self.assertNotIn("Admitted q3 span", alt_part)

        # Ambiguous/mismatched selection must NOT guess hits[0]
        bad_winner = {
            **winner,
            "alignment": {
                "gates": {"overlap": 3000, "mapq": 20, "identity": 0.99},
                "hits": [
                    {"extract": [120945, 152022], "q2": [0, 29000], "strand": "+", "mapq": 60, "identity": 0.995, "failed": [], "selected": True},
                ],
            },
        }
        bad_html = _inspection({**end, "candidates": [bad_winner]}, "5prime", 621015)
        self.assertIn("未定位到唯一匹配的采纳 PAF 命中", bad_html)
        self.assertNotIn("采纳命中质控过门证据", bad_html)

        # MAPQ 255 must be honestly labeled as PAF unavailable
        na_mq = {
            **winner,
            "alignment": {
                "gates": {"overlap": 3000, "mapq": 20, "identity": 0.99},
                "hits": [
                    {"extract": [120945, 152022], "q2": [0, 31007], "strand": "+", "mapq": 255, "identity": 0.995, "failed": [], "selected": True},
                ],
            },
        }
        na_html = _inspection({**end, "candidates": [na_mq]}, "5prime", 621015)
        self.assertIn("255 (PAF 不可用)", na_html)

    def test_local_modals_use_progressive_disclosure_tooltip_and_collapsed_details(self):
        from render_gap_story import SCRIPT as GAP_SCRIPT
        from render_repair_story import structural_detail
        from render_telomere_report import TELOMERE_INSPECTOR_JS, TELOMERE_REPORT_STYLE

        # 1. LGZ structural repair: secondary reason in ? tooltip, scorecard folded in closed <details class="story-more">
        detail = {
            "kind": "gap",
            "action": "replace",
            "reason": "corrected_then_refilled",
            "before": [109584, 126075],
            "bp": 100,
            "guide": {"dataset": "DS2_nextdenovo", "name": "ctg000220"},
            "anchors": [
                {"side": "L", "q": [85986, 109584], "source": [2861412, 2884884], "strand": "-", "identity": 0.998, "aligned_length": 23598},
                {"side": "R", "q": [126075, 175648], "source": [2805662, 2861303], "strand": "-", "identity": 0.999, "aligned_length": 49573},
            ],
            "decision": {"candidates_evaluated": 3, "candidates_validated": 2},
        }
        s_html = structural_detail(detail, 1, 2)
        self.assertIn('class="story-tip"', s_html)
        self.assertIn('class="story-tip-pop"', s_html)
        self.assertIn('<details class="story-more', s_html)
        self.assertNotIn('<details class="story-more" open', s_html)
        self.assertNotIn('repair-junction-box', s_html)

        # 2. Terminal story: accepted QC gate table folded in collapsed <details class="story-more"> + ? tooltip on verdict
        end = {
            "state": "already_present",
            "reason": "telomere_already_present",
            "q2_length": 100000,
            "window": [0, 2000],
            "selected": None,
            "count": 0,
            "candidates": [],
            "matched_motifs": [],
            "q2_signals": [[0, 1400]],
            "q3_signals": [[0, 1400]],
        }
        t_html = _inspection(end, "5prime", 100000)
        self.assertIn('class="story-tip"', t_html)
        self.assertIn('class="story-tip-pop"', t_html)

        # 3. 07a gap story JS folds coordinate/verification grid in <details class="story-more"> and uses ? tooltip
        self.assertIn("node('details','story-more')", GAP_SCRIPT)
        self.assertIn("story-tip-pop", GAP_SCRIPT)

        # 4. 04_telomere detail modal uses concise summary strip + ? tooltip + collapsed <details class="story-more">
        self.assertIn(".story-tip-pop", TELOMERE_REPORT_STYLE)
        self.assertIn("tel-sum-strip", TELOMERE_INSPECTOR_JS)
        self.assertIn("story-tip", TELOMERE_INSPECTOR_JS)
        self.assertIn("det.className='story-more'", TELOMERE_INSPECTOR_JS)


if __name__ == "__main__":
    unittest.main()
