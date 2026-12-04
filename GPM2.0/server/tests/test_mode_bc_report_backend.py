"""Entry projection contracts, including installed Server B/C workspaces."""

import hashlib
import json
from pathlib import Path
import tempfile
import unittest

from backbone_comparison import overview as bin_paf
from backbone_report import comparison_summary, stages
from backbone_test_support import job, load
from render_server_report import REPORT_PREVIEW_ROWS
from report_overview_data import build_overview_view_model
from report_scenarios_fixture import workspace
from server_report_q0 import collect_q0_decisions
from workspace_layout import WorkspaceLayout


class ModeReport(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)

    def test_a_and_manual_are_distinct(self):
        vm = workspace(self.base, "lgz_only")
        v = vm["entry_overview"]
        self.assertEqual(
            (v["entry_mode"], v["backbone_mode"], v["reference_mode"]),
            ("A", "de_novo", "reference_guided"),
        )
        self.assertTrue(v["lgz_executed"] and v["q0_constructed"])
        self.assertIsNone(v["initial_backbone"])
        self.assertIsNone(v["comparison_summary"])
        self.assertEqual(v["target_order"], ["chr1", "chr2"])
        roles = v["input_roles"]
        self.assertEqual(roles["reference_datasets"], vm["lgz_summary"]["inputs"]["reference"])
        self.assertEqual(roles["de_novo_assemblies"], vm["lgz_summary"]["inputs"]["assemblies"])
        self.assertEqual(v["stage_plan"]["entry_mode"], "A")
        self.assertIsNone(
            build_overview_view_model(self.base, mode="manual_only")["entry_overview"]
        )

    def verify_job(self, mode, external, gap):
        root = job(self.base, mode=mode, external=external, gap=gap)
        l = WorkspaceLayout.detect(root)
        vm = build_overview_view_model(root)
        v = vm["entry_overview"]
        cfg = load(l.path("metadata/backbone_entry.json"))
        self.assertEqual(vm["backbone_entry"], cfg)
        self.assertEqual(
            vm["backbone_comparison"], load(l.path("metadata/backbone_comparison.json"))
        )
        self.assertEqual(v["schema"], "cgat.entry-overview.v1")
        self.assertEqual(v["entry_mode"], mode)
        self.assertEqual(v["backbone_mode"], "user_supplied")
        self.assertEqual(v["reference_mode"], "external" if external else "self_backbone")
        self.assertEqual(v["comparison_label"], cfg["comparison"]["label"])
        self.assertIs(v["q0_constructed"], False)
        self.assertIs(v["lgz_executed"], mode == "B")
        self.assertEqual(v["gap_policy"], {"id": cfg["gap_policy"]})
        self.assertEqual(v["target_order"], ["z2", "A1"])
        masks, gaps = int(gap < 100), int(gap >= 100)
        rows = [
            dict(chr="z2", length_bp=4300 + gap, structural_gap_count=gaps, short_mask_count=masks),
            dict(chr="A1", length_bp=2000, structural_gap_count=0, short_mask_count=0),
        ]
        self.assertEqual(
            v["initial_backbone"],
            dict(
                name="Initial_user_backbone",
                length_bp=6300 + gap,
                sequence_count=2,
                n50_bp=4300 + gap,
                n90_bp=2000,
                structural_gap_count=gaps,
                short_mask_count=masks,
                chromosomes=rows,
            ),
        )
        self.assertEqual(v["short_mask_count"], masks)
        q0 = collect_q0_decisions(root)
        for key in (
            "entry_mode",
            "reference_mode",
            "gap_policy",
            "short_mask_count",
            "target_order",
        ):
            self.assertEqual(q0[key], v[key])
        self.assertEqual(q0["donor_datasets"], cfg["donor_datasets"])
        self.assertEqual(q0["chromosome_rows"], rows)
        self.assertEqual(q0["tables"], {})
        roles = v["input_roles"]
        self.assertEqual(roles["reference_datasets"], [])
        self.assertEqual(roles["de_novo_assemblies"], [])
        self.assertEqual(roles["working_backbone"]["name"], "Initial_user_backbone")
        self.assertEqual([r["name"] for r in roles["donor_datasets"]], cfg["donor_datasets"])
        comp = v["comparison_summary"]
        self.assertTrue(comp["available"])
        if external:
            ext = roles["external_comparison"]
            self.assertEqual(
                (ext["label"], ext["stats"]["sequence_count"], ext["stats"]["length_bp"]),
                ("external", 1, 2000),
            )
            self.assertEqual(
                comp["target_ticks"], [dict(id="different_name", offset_bp=0, length_bp=2000)]
            )
            self.assertEqual(roles["donor_datasets"][0]["stats"]["sequence_count"], 1)
        else:
            self.assertIsNone(roles["external_comparison"])
            self.assertEqual(comp["target_ticks"][1]["offset_bp"], 4300 + gap)
            self.assertEqual(comp["views"][0]["status"], "identity_by_construction")
        self.assertEqual(
            [view["role"] for view in comp["views"]],
            ["initial_backbone", "lgz_baseline" if mode == "B" else "direct_baseline"],
        )
        final = load(l.path("report/final_summary.json"))["entry_overview"]
        for key in v.keys() - {"stage_plan"}:
            self.assertEqual(v[key], final[key], key)
        plan = v["stage_plan"]
        if mode == "C":
            self.assertEqual(plan["baseline_handoff"]["unit"], "backbone_baseline")
            self.assertEqual(plan["stages"][3]["reason"], "no_explicit_donors")
        else:
            self.assertEqual(plan["stages"][3]["status"], "success")

        # A regenerated report must not borrow measurements from a different run.
        inputs_path = l.path("report/inputs.json")
        saved = load(inputs_path)
        saved["run_id"] = "other-run"
        inputs_path.write_text(json.dumps(saved))
        detached = build_overview_view_model(root, batch={}, mode="lgz_only")["entry_overview"]
        self.assertEqual(detached["initial_backbone"]["length_bp"], 6300 + gap)
        self.assertIsNone(detached["short_mask_count"])

    def test_mode_b_working_donor_and_external(self):
        self.verify_job("B", external=True, gap=137)

    def test_mode_c_short_mask_self_comparison(self):
        self.verify_job("C", external=False, gap=23)

    def test_aggregated_mixed_strands_are_not_representative_weights(self):
        l = WorkspaceLayout.detect(self.base)
        paf = b"".join(
            f"q\t50\t0\t10\t{s}\tt\t50\t0\t10\t10\t10\t60\n".encode() for s in ("-", "+", "+")
        )
        sha = hashlib.sha256(paf).hexdigest()
        path = l.path("runs/backbone_comparison/" + sha + ".paf")
        path.parent.mkdir(parents=True)
        path.write_bytes(paf)
        bins = bin_paf(path, {"q": 50}, {"t": 50}, limit=1)
        cfg = dict(entry_mode="B", comparison={"label": "x"})
        index = dict(
            reference_mode="external",
            target_records=[dict(id="t", length=50)],
            views=[
                dict(
                    **bins,
                    query_records=[dict(id="q", length=50)],
                    alignment_artifact_sha256=sha,
                    status="measured",
                    version_id="degap",
                )
            ],
        )

        def view():
            return comparison_summary(cfg, index, l)["views"][0]

        v = view()
        self.assertEqual((v["role"], v["shown_bins"], v["total_blocks"]), ("refined_tool", 1, 3))
        self.assertEqual(
            (v["plus_bins"], v["minus_bins"], v["plus_blocks"], v["minus_blocks"]), (0, 1, 2, 1)
        )
        self.assertEqual(v["version_role"], "gap_refined")
        index["views"][0]["version_id"] = "tel-lgz-degap"
        self.assertEqual(view()["version_role"], "telomere_refined")
        path.write_bytes(paf.replace(b"+", b"-"))
        self.assertIsNone(view()["minus_blocks"])
        path.unlink()
        self.assertIsNone(view()["plus_blocks"])

    def test_bounded_q0_and_standalone_stages(self):
        l = WorkspaceLayout.detect(self.base)
        n = REPORT_PREVIEW_ROWS + 2
        ids = [f"chr{i}" for i in range(n)]
        cfg = dict(
            records=[dict(id=c, length=1, structural_gaps=[], short_masks=[]) for c in ids],
            entry_mode="C",
            reference_mode="self_backbone",
            donor_datasets=[],
            target_order=ids,
        )
        for rel, text in [("metadata/backbone_entry.json", json.dumps(cfg)), ("grt/q/q0.fa", "")]:
            path = l.path(rel)
            path.parent.mkdir(parents=True)
            path.write_text(text)
        q0 = collect_q0_decisions(self.base)
        self.assertEqual(len(q0["chromosome_rows"]), REPORT_PREVIEW_ROWS)
        self.assertEqual(q0["summary"]["selected_chromosomes"], n)
        s = stages(
            {},
            [
                None,
                {},
                {"stage_id": "lgz_prepare", "status": "success"},
                {"stage_id": "step1", "status": "failed"},
            ],
            "failed",
        )
        self.assertEqual(s["stages"][2]["units"], ["lgz_prepare"])
        self.assertEqual(s["stages"][3]["status"], "failed")
        self.assertNotEqual(stages({}, {}, None)["stages"][3]["reason"], "no_explicit_donors")
