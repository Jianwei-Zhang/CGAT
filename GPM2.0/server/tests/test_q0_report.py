"""q0 decision/report facts, publication fencing, and standalone rendering."""
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

# Report CLI modules use the installed tools directory as their import root.
sys.path.insert(0, str(Path(__file__).parents[1] / "tools"))

from server.tests.q0_delivery_fixture import materialize
from server.tests.test_q0_admission import EvidenceFixture, dna
from server.tests.test_q0_publication import complete_workspace, run_prepare
from server.tools.server_report import ReportSession
from server.tools.server_report_collect import inputs, collect_lgz_inputs, capture_final, final_summary
from server.tools.server_report_q0 import collect_q0_decisions, bounded_table, MODE
from server.tools.server_report_io import SCHEMA, write_json
from server.tools.render_server_report import render, outcome_summary_html, REPORT_PREVIEW_ROWS

FIXTURE = Path(__file__).parents[2] / "tests/fixtures/grt_contract_v3/frozen_bridge_server.json"


class Q0ReportTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.directory = Path(self.temporary.name)
        self.root = self.directory / "workspace"
        materialize(json.loads(FIXTURE.read_text()), self.root)

    def test_assignment_capture_preserves_members_beyond_portable_audit_preview(self):
        from server_report_collect import collect_assignment
        from render_server_report import project_report_facts
        from report_lgz_data import assignment_groups
        names = [f"ctg{i}" for i in range(230)]
        target = self.root / "metadata/chr_assignments.tsv"
        target.write_text("dataset_name\tseq_name\tassigned_chr_name\n" +
                          "".join(f"A\t{name}\tchr1\n" for name in names) + "A\tctg229\tchr2\n")
        snap = project_report_facts(collect_assignment(self.root, {}))
        tab = snap["tables"]["assignments"]
        self.assertEqual(len(tab["rows"]), REPORT_PREVIEW_ROWS)
        groups = assignment_groups(tab, ["chr1", "chr2"], snap["assignment_members"])
        self.assertEqual(groups[0]["member_count"], 230)
        self.assertTrue(groups[1]["sources"][0]["members"][0]["multi"])
        self.assertIsNone(assignment_groups(tab, []))  # An unbound historical preview is not complete.

    def test_overview_q0_scene_uses_bound_selection_and_shared_axis(self):
        from report_lgz_data import collect
        from render_path_story import q0_card
        from workspace_layout import WorkspaceLayout
        layout = WorkspaceLayout.detect(self.root)
        session = ReportSession(self.root, [], "q0-story-contract")
        rel = "steps/001.json"
        from render_server_report import project_report_facts
        write_json(session.report / rel, {"schema_version": SCHEMA, "run_id": session.run_id,
                   "stage_id": "grt_prepare", "status": "success", "facts": project_report_facts(collect_lgz_inputs(self.root))})
        session.manifest["steps"] = [rel]
        session.save()
        write_json(session.report / "final_summary.json", final_summary(self.root, session.report))
        data = collect(layout)
        first, second = data["q0_scene"]
        self.assertEqual((first["length_bp"], second["length_bp"]), (5000, 3737))
        self.assertEqual([(p["source_start"],p["source_end"],p["strand"]) for p in first["parts"]],
                         [(0, 2000, "+"), (200, 1000, "-"), (200, 2400, "+")])
        self.assertEqual(first["bands"][1], {"q": 2000, "ref": 2000, "bp": 800, "via": "reference"})
        self.assertEqual(second["parts"][1], {"start": 1700, "end": 1837, "kind": "input_assembly_gap"})
        self.assertEqual(len(second["bands"]), 1)  # input adjacency is not a ref match
        page = q0_card(data)
        self.assertIn('class="q0-mark input-gap" style="left:34%;width:2.74%"', page)
        self.assertEqual(page.count('<polygon '), 4)
        selection = self.root / "metadata/grt_q0_selection.json"
        selection.write_text(selection.read_text() + "\n")
        mismatch = collect(layout)
        self.assertIsNone(mismatch["q0_scene"])
        self.assertIn("q0 selection: missing_or_invalid_tracks", mismatch["diagnostics"])
        selection.unlink()
        old = collect(layout)["q0_scene"]
        self.assertTrue(all(t["status"] == "layout_only" and not t["bands"] for t in old))
        self.assertEqual(old[1]["parts"][1]["kind"], "unspecified_gap")

    def test_reverse_partial_anchor_and_unknown_join(self):
        from report_q0_tracks import project
        doc = json.loads((self.root / "metadata/grt_q0_selection.json").read_text())["construction"]
        path = doc["searches"]["chr1"]["path"]
        placement = next(p for p in doc["placements"] if p["placement_id"] == path["slices"][1]["placement_id"])
        # Clipping [0,600) to the retained [200,1000) on both negative-strand mappings.
        block = placement["reference_blocks"][0]
        block.update(source={"start":0,"end":600}, reference={"start":2400,"end":3000})
        path["joins"][0].update(kind="reference_unknown", n_bp=100)
        doc["searches"]["chr2"]["path"] = None
        next(r for r in doc["chromosomes"] if r["chromosome"] == "chr2")["status"] = "not_constructed"
        refs = {k:{"length_bp":5000,"gaps":[]} for k in ("chr1", "chr2")}
        t, other = project(doc, refs)
        self.assertEqual(t["bands"][1], {"ref":2400, "q":2500, "bp":400, "via":"reference"})
        self.assertEqual(t["parts"][1], {"start":2000,"end":2100,"kind":"reference_unknown"})
        self.assertIsNone(other["length_bp"])
        self.assertEqual(other["status"], "not_constructed")

    def test_selected_sources_original_n_and_overlap_are_distinct(self):
        result = collect_q0_decisions(self.root)
        summary = result["summary"]
        self.assertEqual(summary["selected_chromosomes"], 2)
        self.assertEqual(summary["selected_datasets"], 4)
        self.assertEqual(summary["selected_source_bp"], 8600)
        self.assertEqual((summary["input_gap_joins"], summary["input_gap_n_bp"]), (1, 137))
        self.assertEqual((summary["unknown_joins"], summary["sequence_overlap_joins"]), (0, 2))
        self.assertEqual(summary["qc"], "not_measured")
        self.assertEqual(summary["unplaced_component_count"], 0)
        unused = result["tables"]["q0_unused_source_intervals"]["rows"]
        self.assertIn({"dataset": "c", "contig": "c", "start": 0, "end": 200,
                       "coordinate_system": "source_0_based_half_open"}, unused)
        self.assertTrue(result["tables"]["q0_candidate_admission"]["rows"])
        sources = result["tables"]["q0_source_composition"]["rows"]
        self.assertEqual({row["dataset_name"]: row["source_bp"] for row in sources if row["chr"] == "chr1"},
                         {"a": 2000, "b": 2200, "c": 800})
        original = next(row for row in result["tables"]["q0_retained_joins"]["rows"] if row["kind"] == "input_assembly_gap")
        self.assertEqual(original["source_interval"], {"start": 1700, "end": 1837})
        self.assertEqual(original["source"], {"dataset": "n_scaffold", "contig": "n_scaffold"})
        ranges = result["tables"]["q0_reference_unrepresented"]["rows"]
        self.assertEqual(ranges, [{"chr": "chr2", "start": 1700, "end": 5000, "coordinate_system": "ref_0_based_half_open"}])
        searches = result["tables"]["q0_search"]["rows"]
        self.assertTrue(all(row["global_optimality_claimed"] is False for row in searches))
        self.assertEqual(searches[0]["search_operation_counts"]["bridge_replacement"], 1)

    def test_schema3_inputs_do_not_rank_primary_dataset_as_q0_baseline(self):
        facts = inputs(self.root)
        self.assertEqual(facts["q0_mode"], MODE)
        self.assertEqual({row["role"] for row in facts["datasets"] if row["role"] != "reference"}, {"assembly_candidate"})
        self.assertIsNotNone(collect_lgz_inputs(self.root)["q0_construction"])

    def test_unknown_connection_and_unconstructed_chromosome_are_explicit(self):
        fixture = EvidenceFixture({"chr1": 6000, "chr2": 3000})
        a = fixture.source("a", dna(1500, 1101), dataset="ds")
        b = fixture.source("b", dna(1600, 1102), dataset="ds")
        fixture.ref(a, (0, 1500), (0, 1500))
        fixture.ref(b, (0, 1600), (2500, 4100))
        root = complete_workspace(fixture, self.directory / "partial")
        result = run_prepare(root)
        self.assertEqual(result.returncode, 0, result.stderr)
        summary = collect_q0_decisions(root)
        self.assertEqual(summary["summary"]["not_constructed_chromosomes"], 1)
        self.assertEqual(summary["summary"]["unknown_joins"], 1)
        self.assertEqual(summary["summary"]["unknown_join_n_bp"], 100)
        self.assertEqual(summary["summary"]["input_gap_joins"], 0)
        chr2 = next(row for row in summary["tables"]["q0_chromosomes"]["rows"] if row["chr"] == "chr2")
        self.assertEqual(chr2["status"], "not_constructed")
        self.assertEqual(chr2["source_bp_by_dataset"], {})
        retained = summary["tables"]["q0_retained_joins"]["rows"]
        self.assertEqual([(row["chr"], row["kind"], row["n_bp"]) for row in retained],
                         [("chr1", "reference_unknown", 100)])
        session = ReportSession(root, [], "partial-report")
        relative = "steps/001.json"
        write_json(session.report / relative, {"schema_version": SCHEMA, "run_id": session.run_id,
            "stage_id": "grt_prepare", "title": "q0 构建", "status": "success", "facts": collect_lgz_inputs(root)})
        session.manifest["steps"] = [relative]
        session.save()
        write_json(session.report / "final_summary.json", final_summary(root, session.report))
        html = render(session.report).read_text()
        self.assertIn("挂载骨架中有 1 个参考 chr 未构建", html)
        self.assertIn('id="q0-construction"', html)

    def test_corrupt_or_missing_selection_never_falls_back_to_primary(self):
        path = self.root / "metadata/grt_q0_selection.json"
        path.write_text(path.read_text() + "\n")
        with self.assertRaisesRegex(ValueError, "differs from the published freeze"):
            collect_q0_decisions(self.root)
        path.unlink()
        with self.assertRaisesRegex(ValueError, "requires the published selection"):
            collect_q0_decisions(self.root)

    def test_failed_prepare_does_not_report_previous_workspace_q0_as_this_run(self):
        session = ReportSession(self.root, [], "failed-current-run")
        self.assertTrue((self.root / "grt/q/q0.fa").exists())
        summary = final_summary(self.root, session.report)
        self.assertIsNone(summary["outcome_summary"]["starting_gap_count"])
        self.assertNotIn("q0", summary.get("sequence_versions", {}))
        self.assertFalse(summary.get("available", False))
        write_json(session.report / "final_summary.json", summary)
        text = render(session.report).read_text()
        self.assertIn("尚无成功发布的挂载骨架构建摘要", text)
        self.assertNotIn("原始主组装", text)

    def test_successful_snapshot_and_offline_render_do_not_reread_mutated_q0(self):
        session = ReportSession(self.root, [], "successful-current-run")
        write_json(session.report / "final_snapshot.json", {"schema_version": SCHEMA, "run_id": session.run_id,
                                                            **capture_final(self.root)})
        (self.root / "grt/q/q0.fa").write_text(">wrong\nAAAA\n")
        summary = final_summary(self.root, session.report)
        self.assertEqual(summary["sequence_versions"]["q0"]["length_bp"], 8737)
        self.assertEqual(summary["outcome_summary"]["gap_count_change"], 0)
        self.assertEqual(summary["outcome_summary"]["t2t_scope"], "emitted_sequences_only")
        write_json(session.report / "final_summary.json", summary)
        html = render(session.report).read_text()
        self.assertIn("多组装候选 → q0", html)
        self.assertIn("新增未知连接数", html)
        self.assertIn("参考未被选中锚点覆盖的范围", html)
        self.assertIn("Gap 数净变化", html)
        self.assertNotIn("原始主组装", html)
        portable = self.directory / "portable_report"
        shutil.copytree(session.report, portable)
        self.root.rename(self.directory / "workspace-hidden")
        result = subprocess.run([sys.executable, str(portable / "render_report.py")], cwd=self.directory,
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((portable / "report.html").read_text(), html)

    def test_current_prepare_snapshot_survives_later_failure_without_old_q4(self):
        session = ReportSession(self.root, [], "prepare-complete-later-failed")
        facts = collect_lgz_inputs(self.root)
        relative = "steps/001.json"
        write_json(session.report / relative, {"schema_version": SCHEMA, "run_id": session.run_id,
                                               "stage_id": "lgz_prepare", "status": "success", "facts": facts})
        session.manifest["steps"] = [relative]
        session.save()
        (self.root / "grt/q/q0.fa").write_text(">changed\nAAAA\n")
        summary = final_summary(self.root, session.report)
        self.assertEqual(summary["sequence_versions"]["q0"]["length_bp"], 8737)
        self.assertEqual(summary["outcome_summary"]["starting_gap_count"], 1)
        self.assertIsNone(summary["outcome_summary"]["remaining_gap_count"])
        self.assertFalse(summary.get("available", False))
        self.assertEqual(summary["q0_construction"]["summary"]["input_gap_n_bp"], 137)

    def test_successful_q0_snapshot_from_another_invocation_is_not_accepted(self):
        session = ReportSession(self.root, [], "current-run")
        relative = "steps/001.json"
        write_json(session.report / relative, {"schema_version": SCHEMA, "run_id": "previous-run",
                                               "stage_id": "grt_prepare", "status": "success", "facts": collect_lgz_inputs(self.root)})
        session.manifest["steps"] = [relative]
        session.save()
        with self.assertRaisesRegex(ValueError, "q0 snapshot belongs to another invocation"):
            final_summary(self.root, session.report)

    def test_preview_is_bounded_but_preserves_count_and_audit_origin(self):
        rows = [{"chr": str(index)} for index in range(1001)]
        result = bounded_table(rows)
        self.assertEqual(len(result["rows"]), REPORT_PREVIEW_ROWS)
        self.assertEqual(result["row_count"], 1001)
        self.assertEqual(len(rows), 1001)
        self.assertTrue(result["preview_only"])
        self.assertEqual(result["source"], "metadata/grt_q0_selection.json")

    def test_net_gap_increase_is_not_hidden_as_zero_closures(self):
        html = outcome_summary_html({"outcome_summary": {"starting_gap_count": 1, "remaining_gap_count": 3}})
        self.assertIn("+2", html)
        self.assertIn("Gap 数净变化", html)
        self.assertNotIn("关闭 Gap", html)
        self.assertIn("减少不等于真实缺失序列闭合", html)

    def test_backbone_q0_scene_projects_paf_bands_and_handles_missing_or_tampered_paf(self):
        from report_q0_tracks import bound_tracks
        from render_path_story import q0_card
        from run_orchestration import sha256_file
        from workspace_layout import WorkspaceLayout
        from lgz_core.q0_backbone_prepare import build_backbone

        ws = self.directory / "backbone_ws"
        paf = ws / "runs/dsA_vs_ref/result.paf"
        paf.parent.mkdir(parents=True, exist_ok=True)
        # Two contigs on chr1: ctg1 (+, len 2000, ref 0..2050 -> indel width diff),
        # ctg2 (-, len 1500, ref 2150..3650); plus unconstructed chr2.
        paf.write_text(
            "ctg1\t2000\t10\t1990\t+\tchr1\t4000\t0\t2050\t1950\t2050\t60\n"
            "ctg2\t1500\t50\t1450\t-\tchr1\t4000\t2150\t3600\t1380\t1450\t60\n",
            encoding="utf-8",
        )
        seqs = {("dsA", "ctg1"): "A" * 2000, ("dsA", "ctg2"): "C" * 1500}
        refs = {"chr1": 4000, "chr2": 2000}
        built = build_backbone(ws, refs, {"dsA": paf}, seqs, set(seqs))
        sel_rel = "metadata/grt_q0_selection.json"
        sel_path = ws / sel_rel
        sel_path.parent.mkdir(parents=True, exist_ok=True)
        paf_rel = "runs/dsA_vs_ref/result.paf"
        envelope = {
            "schema": "lgz_q0_selection_artifact_v1",
            "construction": built.decisions,
            "artifact_hashes": {paf_rel: sha256_file(paf)},
        }
        sel_path.write_text(json.dumps(envelope, sort_keys=True), encoding="utf-8")

        layout = WorkspaceLayout.detect(ws)
        q0_info = {
            "source": sel_rel,
            "source_sha256": sha256_file(sel_path),
            "q0_sha256": "0" * 64,
        }
        ref_tracks = {
            "chr1": {"length_bp": 4000, "gaps": []},
            "chr2": {"length_bp": 2000, "gaps": []},
        }
        q0_stats = {
            "sha256": "0" * 64,
            "sequences": [{"sequence": "chr1", "length_bp": 3600}],
        }
        tracks = bound_tracks(layout, q0_info, ref_tracks, q0_stats)
        self.assertIsNotNone(tracks)
        chr1, chr2 = tracks
        self.assertEqual(chr1["status"], "partial_path")
        self.assertEqual(chr1["length_bp"], 3600)
        self.assertEqual(chr1["parts"][1], {"start": 2000, "end": 2100, "kind": "reference_unknown"})
        self.assertEqual(
            chr1["bands"],
            [
                {"q": 10, "ref": 0, "bp": 1980, "q_bp": 1980, "ref_bp": 2050, "via": "reference"},
                {"q": 2150, "ref": 2150, "bp": 1400, "q_bp": 1400, "ref_bp": 1450, "via": "reference"},
            ],
        )
        self.assertEqual(chr2["status"], "not_constructed")
        self.assertIsNone(chr2["length_bp"])

        html = q0_card({"q0_scene": tracks, "inputs": {"assemblies": [{"name": "dsA"}]}})
        self.assertEqual(html.count("<polygon "), 2)
        self.assertNotIn("仅有路径；未记录对应比对", html)
        self.assertIn("Ref 1–2,050 → q0 11–1,990", html)
        self.assertIn("Ref 2,151–3,600 → q0 2,151–3,550", html)

        # Tampered PAF is rejected rather than drawing unverified alignments.
        paf.write_text(paf.read_text(encoding="utf-8") + "\n", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "no longer belongs"):
            bound_tracks(layout, q0_info, ref_tracks, q0_stats)

        # Missing PAF falls back cleanly (returns None so caller can use snapshot_tracks).
        paf.unlink()
        self.assertIsNone(bound_tracks(layout, q0_info, ref_tracks, q0_stats))

    def test_excluded_unplaced_references_are_annotated_and_omitted_from_stats(self):
        from report_q0_tracks import bound_tracks
        from render_path_story import q0_card
        from render_overview_summary import overview_summary_card
        from run_orchestration import sha256_file
        from workspace_layout import WorkspaceLayout
        from lgz_core.q0_backbone_prepare import build_backbone

        ws = self.directory / "unplaced_ws"
        paf = ws / "runs/dsA_vs_ref/result.paf"
        paf.parent.mkdir(parents=True, exist_ok=True)
        paf.write_text(
            "ctg1\t2000\t0\t2000\t+\tchr1\t2000\t0\t2000\t1990\t2000\t60\n",
            encoding="utf-8",
        )
        # Declare scf_un1 as unplaced-scaffold via assembly_report.txt, matching NCBI Dm layout.
        (ws / "assembly_report.txt").write_text(
            "# Sequence-Name\tSequence-Role\tAssigned-Molecule\tAssigned-Molecule-Location/Type\tGenBank-Accn\tRelationship\tRefSeq-Accn\tAssembly-Unit\tSequence-Length\tUCSC-style-name\n"
            "chr1\tassembled-molecule\t1\tChromosome\tchr1\t=\tna\tPrimary\t2000\tna\n"
            "scf_un1\tunplaced-scaffold\tna\tna\tscf_un1\t=\tna\tPrimary\t500\tna\n",
            encoding="utf-8",
        )
        seqs = {("dsA", "ctg1"): "A" * 2000}
        refs = {"chr1": 2000, "scf_un1": 500}
        built = build_backbone(ws, refs, {"dsA": paf}, seqs, set(seqs))
        self.assertEqual(built.decisions["excluded_references"], ["scf_un1"])

        sel_rel = "metadata/grt_q0_selection.json"
        sel_path = ws / sel_rel
        sel_path.parent.mkdir(parents=True, exist_ok=True)
        paf_rel = "runs/dsA_vs_ref/result.paf"
        envelope = {
            "schema": "lgz_q0_selection_artifact_v1",
            "construction": built.decisions,
            "artifact_hashes": {paf_rel: sha256_file(paf)},
        }
        sel_path.write_text(json.dumps(envelope, sort_keys=True), encoding="utf-8")

        layout = WorkspaceLayout.detect(ws)
        q0_info = {"source": sel_rel, "source_sha256": sha256_file(sel_path), "q0_sha256": "0" * 64}
        ref_tracks = {
            "chr1": {"length_bp": 2000, "gaps": []},
            "scf_un1": {"length_bp": 500, "gaps": []},
        }
        q0_stats = {"sha256": "0" * 64, "sequences": [{"sequence": "chr1", "length_bp": 2000}]}
        tracks = bound_tracks(layout, q0_info, ref_tracks, q0_stats)
        self.assertEqual([t["status"] for t in tracks], ["partial_path", "not_required_unplaced"])

        q0_html = q0_card({"q0_scene": tracks, "inputs": {"assemblies": [{"name": "dsA"}]}})
        self.assertIn("1 条染色体", q0_html)
        self.assertNotIn("2 条染色体", q0_html)
        self.assertIn("另 1 条未定位参考未计入", q0_html)
        self.assertIn("未定位参考 · 不参与构建", q0_html)
        self.assertIn("未定位 scaffold，按策略排除（非构建失败）", q0_html)
        self.assertNotIn("q0 未记录", q0_html)
        self.assertNotIn("q0 未构建", q0_html)

        vm = {
            "meta": {"mode": "lgz_only"},
            "final_versions": [],
            "refinement_summary": {"tools": []},
            "lgz_summary": {
                "sequence_versions": {"q0": {"sequence_count": 1, "length_bp": 2000, "gap_count": 0},
                                      "q3": {"sequence_count": 1, "length_bp": 2000, "gap_count": 0}},
                "chromosomes": [],
                "q0_scene": tracks,
                "reference_tracks": ref_tracks,
                "inputs": {"assemblies": [{"name": "dsA"}]},
            },
        }
        ov_html = overview_summary_card(vm)
        self.assertIn("1 条染色体", ov_html)
        self.assertNotIn("2 条染色体", ov_html)
        self.assertNotIn("scf_un1", ov_html)
