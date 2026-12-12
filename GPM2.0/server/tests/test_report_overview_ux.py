"""Focused UX & contract tests for Overview report titles, milestones, nested LGZ flowchart, and plain labels."""
from __future__ import annotations

from copy import deepcopy
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

TOOLS = Path(__file__).resolve().parents[1] / "tools"
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

from render_overview_report import render_overview
from render_final_story import final_card, _ribbons
from render_server_report import SCHEMA, render as render_lgz_report
from render_telomere_report import render_telomere_comparison_report, render_tool_telomere_report
from report_scenarios_fixture import workspace
from test_report_frontend_ui import SecurityInspector


def _make_tel_comparison(batch: str, *, accepted: int = 2, skip: str | None = None) -> dict:
    ends = [
        {
            "tool": "degap",
            "chrom": "chr1",
            "side": "L",
            "q3_status": "missing",
            "parent_present": False,
            "target": True,
            "native_status": "extended" if accepted >= 1 else "no_connections",
            "native_delta_bp": 3200 if accepted >= 1 else None,
            "accepted_delta_bp": 3200 if accepted >= 1 else None,
            "decision": "accepted" if accepted >= 1 else "no_connections",
            "reason": "accepted" if accepted >= 1 else "no_connections",
            "support_tier": "multi_molecule" if accepted >= 1 else None,
            "distinct_molecules": 4 if accepted >= 1 else None,
            "before_rule_ids": "",
            "after_rule_ids": "plant" if accepted >= 1 else "",
            "final_present": True if accepted >= 1 else False,
            "evidence_id": "chr1.L" if accepted >= 1 else None,
        },
        {
            "tool": "degap",
            "chrom": "chr1",
            "side": "R",
            "q3_status": "already_present",
            "parent_present": True,
            "target": False,
            "native_status": "extended",
            "native_delta_bp": None,
            "accepted_delta_bp": None,
            "decision": "not_targeted",
            "reason": "not_targeted",
            "support_tier": None,
            "distinct_molecules": None,
            "before_rule_ids": "plant",
            "after_rule_ids": "plant",
            "final_present": True,
            "evidence_id": None,
        },
        {
            "tool": "degap",
            "chrom": "chr2",
            "side": "L",
            "q3_status": "missing",
            "parent_present": False,
            "target": True,
            "native_status": "extended" if accepted >= 2 else "no_connections",
            "native_delta_bp": 2800 if accepted >= 2 else None,
            "accepted_delta_bp": 2800 if accepted >= 2 else None,
            "decision": "accepted" if accepted >= 2 else "no_connections",
            "reason": "accepted" if accepted >= 2 else "no_connections",
            "support_tier": "multi_molecule" if accepted >= 2 else None,
            "distinct_molecules": 3 if accepted >= 2 else None,
            "before_rule_ids": "",
            "after_rule_ids": "plant" if accepted >= 2 else "",
            "final_present": True if accepted >= 2 else False,
            "evidence_id": "chr2.L" if accepted >= 2 else None,
        },
        {
            "tool": "degap",
            "chrom": "chr2",
            "side": "R",
            "q3_status": "already_present",
            "parent_present": True,
            "target": False,
            "native_status": "extended",
            "native_delta_bp": None,
            "accepted_delta_bp": None,
            "decision": "not_targeted",
            "reason": "not_targeted",
            "support_tier": None,
            "distinct_molecules": None,
            "before_rule_ids": "plant",
            "after_rule_ids": "plant",
            "final_present": True,
            "evidence_id": None,
        },
    ]
    default_by_end = {}
    acc_by_end = {}
    if accepted >= 1:
        default_by_end["chr1.L"] = "degap"
        acc_by_end["chr1.L"] = ["degap"]
    if accepted >= 2:
        default_by_end["chr2.L"] = "degap"
        acc_by_end["chr2.L"] = ["degap"]
    return {
        "schema": "cgat.telomere-comparison",
        "schema_version": 1,
        "policy_id": "cgat_tel_policy_v1",
        "batch": batch,
        "parent": {"parent_id": "lgz", "assembly_sha256": "1" * 64},
        "census": {
            "before": {
                "chr1.L": {"present": False, "window_start": 0, "window_end": 2000, "matched_rule_ids": []},
                "chr1.R": {"present": True, "window_start": 48000, "window_end": 50000, "matched_rule_ids": ["plant"]},
                "chr2.L": {"present": False, "window_start": 0, "window_end": 2000, "matched_rule_ids": []},
                "chr2.R": {"present": True, "window_start": 38000, "window_end": 40000, "matched_rule_ids": ["plant"]},
            },
            "q3_status": {
                "chr1.L": "missing",
                "chr1.R": "already_present",
                "chr2.L": "missing",
                "chr2.R": "already_present",
            },
            "targets": ["chr1.L", "chr2.L"],
            "counts": {"CCCTAAA": 2},
            "skip": skip,
        },
        "denominator": 2,
        "motif_votes": {"CCCTAAA": 2},
        "attempted": 0 if skip else 2,
        "tools": {
            "degap": {
                "status": skip or "published",
                "new_positive": 0 if skip else accepted,
                "final_positive": 2 + (0 if skip else accepted),
                "accepted_bp": 0 if skip else (3200 if accepted == 1 else 6000 if accepted >= 2 else 0),
            }
        },
        "accepted_by_end": {} if skip else acc_by_end,
        "server_default_by_end": {} if skip else default_by_end,
        "ends": ends,
    }


def _extract_stepper_keys(html_text: str) -> list[str]:
    ov_chunk = html_text.split('id="assembly-overview"', 1)[1].split("</section>", 1)[0]
    return re.findall(r'data-ov-stage="([^"]+)"', ov_chunk)


def _attach_q0_tracks(vm: dict) -> None:
    """Attach q0 segment tracks so all milestones (including Backbone) have live track rails."""
    lgz = vm["lgz_summary"]
    lgz.setdefault("version_tracks", {})["q0"] = {
        "chromosomes": {
            "chr1": {
                "length_bp": 50_000,
                "gap_count": 2,
                "segments": [
                    {"kind": "source", "source": "hifiasm", "start": 0, "end": 20_000},
                    {"kind": "gap", "start": 20_000, "end": 20_200},
                    {"kind": "source", "source": "hifiasm", "start": 20_200, "end": 35_000},
                    {"kind": "gap", "start": 35_000, "end": 35_200},
                    {"kind": "source", "source": "verkko", "start": 35_200, "end": 50_000},
                ],
            },
            "chr2": {
                "length_bp": 40_000,
                "gap_count": 1,
                "segments": [
                    {"kind": "source", "source": "hifiasm", "start": 0, "end": 18_000},
                    {"kind": "gap", "start": 18_000, "end": 18_200},
                    {"kind": "source", "source": "verkko", "start": 18_200, "end": 40_000},
                ],
            },
        }
    }


def _extract_stage_json(html_text: str) -> dict:
    m = re.search(r'<script type="application/json" id="ov-stage-data">(.*?)</script>', html_text, re.S)
    if not m:
        raise AssertionError("ov-stage-data JSON block not found")
    return json.loads(m.group(1))


def _final_synteny_fixture(root):
    vm = workspace(root, 'success')
    vm['lgz_summary']['reference_tracks'] = {'chr1': dict(length_bp=200, gaps=[[80, 90]])}
    src = dict(dataset='A', name='ctg', length=80, strand='+', span=[0, 80])
    patch = dict(dataset='cgat_refinement_degap', name='patch', length=10, strand='+', span=[0, 10])
    parts = [dict(start=0, end=80, kind='source', source=src, edit=None, gaps=[]),
             dict(start=80, end=90, kind='source', source=patch, edit='E', gaps=['gap-chr1-0']),
             dict(start=90, end=100, kind='gap', source=None, edit=None, gaps=[])]
    bands = [dict(q=0, ref=40, bp=60, ref_bp=55, q_bp=60, via='reference'),
             dict(q=60, ref=100, bp=20, inverted=True, via='reference')]
    for v in vm['final_versions']:
        v['tracks'] = [dict(chr='chr1', length=100, parts=parts, bands=bands)]
    return vm


class ReportOverviewUXTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.parent = Path(tmp.name)

    def _assert_js_valid(self, html_text: str):
        node_bin = shutil.which("node")
        if not node_bin:
            return
        ins = SecurityInspector()
        ins.feed(html_text)
        for idx, body in enumerate(ins.scripts):
            if body.lstrip().startswith("{"):
                continue
            with tempfile.NamedTemporaryFile("w", suffix=".js", encoding="utf-8", delete=False) as tf:
                tf.write(body)
                tmp_js = Path(tf.name)
            try:
                res = subprocess.run([node_bin, "--check", str(tmp_js)], capture_output=True, text=True, timeout=15)
                self.assertEqual(res.returncode, 0, f"Script #{idx} syntax check failed:\n{res.stderr}")
            finally:
                tmp_js.unlink(missing_ok=True)

    def test_final_synteny_tabs_offset_inversion_inspector_and_fallbacks(self):
        vm = _final_synteny_fixture(self.parent / 'synteny')
        page = render_overview(vm)
        self._assert_js_valid(page)
        card = final_card(vm)
        self.assertIn('data-stage-btn="0" data-stage-target="final-synteny"', page)
        self.assertIn('data-stage-btn="1" data-stage-target="final-tracks"', page)
        syn, source = card.split('class="final-view-panel is-hidden" data-stage-panel="final-tracks"')
        for text in ('Ref 共线视图', 'Ref Synteny', 'Source Tracks', 'Collinear projection', 'Inverted projection',
                     '+1 closed', 'Refined patch', 'class="preview-part ref-gap"', 'class="preview-part final-syn-gap"',
                     'data-story-open="auto-gap-inspector" data-gap-chr="0" data-gap-index="0" data-tool-index="0"',
                     'class="final-syn-frame" data-zoom-frame="1"', 'Ref Synteny Enlarged',
                     '<polygon points="20,0 47.5,0 50,1 20,1">', '<polygon class="is-inv" points="50,0 60,0 50,1 60,1">',
                     'Ref 101–120 → Final 61–80', 'left:60%;width:5%;'):
            self.assertIn(text, syn)
        self.assertIn('<details class="final-preview-row">', source)
        self.assertIn('class="final-frame" data-zoom-frame="1"', source)
        for mode in ('B', 'C'):
            other = final_card(dict(vm, entry_overview={'entry_mode': mode}))
            self.assertNotIn('final-synteny', other)
            self.assertIn('<details class="final-preview-row">', other)
        for tool in vm['refinement_summary']['tools']:
            tool['gap_decisions']['gap-chr1-0']['state'] = 'partial'
        syn = final_card(vm).split('data-stage-panel="final-tracks"')[0]
        self.assertNotIn('Refined patch', syn)
        self.assertNotIn('data-story-open="auto-gap-inspector"', syn)
        self.assertEqual(syn.count('class="preview-part final-syn-gap"'), 2)
        vm['lgz_summary']['reference_tracks']['other'] = vm['lgz_summary']['reference_tracks'].pop('chr1')
        self.assertNotIn('final-synteny', final_card(vm))
        for v in vm['final_versions']:
            v['tracks'][0].pop('bands')
        vm['lgz_summary']['reference_tracks']['chr1'] = vm['lgz_summary']['reference_tracks'].pop('other')
        self.assertNotIn('final-synteny', final_card(vm))

    def test_final_ribbons_coalesce_only_dense_collinear_runs_without_changing_snapshot(self):
        bands = [dict(q=i*10, ref=i*10, bp=10) for i in range(250)]
        self.assertEqual(len(list(_ribbons(bands, 100_000, 0))), 250)
        bands.extend([dict(q=4000, ref=2500, bp=10, inverted=True),
                      dict(q=3985, ref=2515, bp=10, inverted=True),
                      dict(q=3975, ref=8000, bp=10, inverted=True),
                      dict(q=10000, ref=8010, bp=10, inverted=True)])
        original = deepcopy(bands)
        ribbons = list(_ribbons(bands, 100_000, 0))
        self.assertEqual(len(ribbons), 4)
        self.assertIn('Ref 1–2,500 → Final 1–2,500 · 250 blocks', ribbons[0])
        self.assertIn('Ref 2,501–2,525 → Final 3,986–4,010 · 2 blocks', ribbons[1])
        self.assertEqual(bands, original)

    def test_selection_identity_from_lgz_summary_only_for_bound_selection(self):
        from report_lgz_data import collect
        from report_q0_tracks import SELECTION
        from workspace_layout import WorkspaceLayout
        root = self.parent / 'selection'
        workspace(root, 'success')
        layout = WorkspaceLayout.detect(root)
        path = layout.path('report/final_summary.json')
        summary = json.loads(path.read_text())
        for source, sha, expected in [(SELECTION, 'a'*64, 'a'*64), (SELECTION, 'bad', None), ('other', 'b'*64, None)]:
            summary['q0_construction'].update(source=source, source_sha256=sha)
            path.write_text(json.dumps(summary))
            self.assertEqual(collect(layout).get('q0_selection_sha256'), expected)

    def test_publication_grade_titles_for_refined_and_lgz_only_runs(self):
        vm_ref = workspace(self.parent / "rice_full", "success")
        ws_ref = vm_ref["meta"]["workspace_name"]
        html_ref = render_overview(vm_ref)
        self.assertIn(f"CGAT 自动化基因组组装与精修报告：{ws_ref}", html_ref)
        self.assertIn(f"CGAT Automated Genome Assembly &amp; Refinement Report: ", html_ref)
        self.assertNotIn("CGAT Server 报告", html_ref)
        self.assertNotIn("CGAT Server Report", html_ref)

        vm_lgz = workspace(self.parent / "wheat_lgz", "lgz_only")
        ws_lgz = vm_lgz["meta"]["workspace_name"]
        html_lgz = render_overview(vm_lgz)
        self.assertIn(f"CGAT 自动化基因组组装报告：{ws_lgz}", html_lgz)
        self.assertIn("CGAT Automated Genome Assembly Report: ", html_lgz)
        self.assertNotIn("CGAT 自动化基因组组装与精修报告", html_lgz)
        self.assertNotIn("CGAT Server 报告", html_lgz)
        self.assertNotIn("CGAT Server Report", html_lgz)

        # LGZ + Telomere-only (no gap tools) should still use the "& Refinement" title
        vm_tel = deepcopy(vm_lgz)
        batch = "a" * 32
        vm_tel["telomere_batch"] = batch
        vm_tel["telomere_summary"] = _make_tel_comparison(batch, accepted=1)
        html_tel = render_overview(vm_tel)
        self.assertIn(f"CGAT 自动化基因组组装与精修报告：{ws_lgz}", html_tel)
        self.assertIn("CGAT Automated Genome Assembly &amp; Refinement Report: ", html_tel)

    def test_mode_a_full_milestones_charts_and_nested_lgz_flowchart(self):
        vm = workspace(self.parent / "mode_a_full", "success")
        _attach_q0_tracks(vm)
        batch = "b" * 32
        vm["telomere_batch"] = batch
        vm["telomere_summary"] = _make_tel_comparison(batch, accepted=2)
        html = render_overview(vm)
        self._assert_js_valid(html)

        ov_chunk = html.split('id="assembly-overview"', 1)[1].split("</section>", 1)[0]
        sdata = _extract_stage_json(html)

        # 4 crisp milestones: q0 (Backbone) -> q3 (LGZ, merging q1-q3!) -> gap_refine -> final (Tel Refine)
        self.assertEqual(_extract_stepper_keys(html), ["q0", "q3", "gap_refine", "final"])
        self.assertEqual(sdata["order"], ["q0", "q3", "gap_refine", "final"])
        self.assertNotIn("q1", sdata["stages"])
        self.assertNotIn("q2", sdata["stages"])
        self.assertEqual(sdata["active"], "final")
        self.assertEqual(sdata["stages"]["q0"]["tag_zh"], "挂载骨架")
        self.assertEqual(sdata["stages"]["q0"]["tag_en"], "Backbone")
        self.assertEqual(sdata["stages"]["q3"]["tag_zh"], "LGZ 整合")
        self.assertEqual(sdata["stages"]["q3"]["tag_en"], "LGZ")
        self.assertEqual(sdata["stages"]["gap_refine"]["tag_zh"], "补洞精修")
        self.assertEqual(sdata["stages"]["gap_refine"]["tag_en"], "Gap Refine")
        self.assertEqual(sdata["stages"]["final"]["tag_zh"], "端粒精修")
        self.assertEqual(sdata["stages"]["final"]["tag_en"], "Tel Refine")
        self.assertTrue(sdata["stages"]["final"]["is_final"])

        # Stepper displays plain names and telomere recovery subtitle
        self.assertIn("染色体挂载骨架", ov_chunk)
        self.assertIn("Chromosome Backbone", ov_chunk)
        self.assertIn("LGZ 整合", ov_chunk)
        self.assertIn("LGZ Integration", ov_chunk)
        self.assertIn("补洞精修 · ", ov_chunk)
        self.assertIn("Gap Refine · ", ov_chunk)
        self.assertIn("端粒精修 · DEGAP", ov_chunk)
        self.assertIn("Telomere Refine · DEGAP", ov_chunk)
        self.assertIn("+2 端粒", ov_chunk)
        self.assertIn("+2 telomeres", ov_chunk)

        # Dynamic workflow flowchart: nested LGZ Integration parent group with 3 biological sub-blocks (NO 供体/Donor!)
        topo = ov_chunk.split('class="ov-topo-banner"', 1)[1].split("</div>\n", 1)[0] if "</div>\n" in ov_chunk else ov_chunk
        self.assertIn('data-topo-group="lgz"', topo)
        self.assertIn('href="#inputs"', topo)
        self.assertIn('href="#alignment-q0"', topo)
        self.assertIn('href="#first-repair"', topo)
        self.assertIn('href="#structural-repair"', topo)
        self.assertIn('href="#terminal-process"', topo)
        self.assertIn('href="#auto-refinement"', topo)
        self.assertIn('href="#telomere-refinement"', topo)
        self.assertIn('href="#final-path"', topo)
        self.assertIn("Step 1 局部补洞", topo)
        self.assertIn("Step 1 Local Gap Filling", topo)
        self.assertIn("Step 2 结构修补", topo)
        self.assertIn("Step 2 Structural Repair", topo)
        self.assertIn("Step 3 端粒补齐", topo)
        self.assertIn("Step 3 Telomere Recovery", topo)
        self.assertNotIn("供体局部", topo)
        self.assertNotIn("Local Donor", topo)

        # Quality charts merge q1/q2/q3 and use bilingual Backbone / LGZ / Gap Refine / Tel Refine labels
        gap_svg = ov_chunk.split('aria-label="Gap trajectory"', 1)[1].split("</svg>", 1)[0]
        self.assertIn(">挂载骨架<", gap_svg)
        self.assertIn(">Backbone<", gap_svg)
        self.assertIn(">LGZ 整合<", gap_svg)
        self.assertIn(">LGZ<", gap_svg)
        self.assertIn(">补洞精修<", gap_svg)
        self.assertIn(">Gap Refine<", gap_svg)
        self.assertNotIn(">q1<", gap_svg)
        self.assertNotIn(">q2<", gap_svg)

        ctg_svg = ov_chunk.split('aria-label="Contig continuity"', 1)[1].split("</svg>", 1)[0]
        self.assertIn(">挂载骨架<", ctg_svg)
        self.assertIn(">LGZ 整合<", ctg_svg)
        self.assertIn(">补洞精修<", ctg_svg)
        self.assertIn(">端粒精修<", ctg_svg)
        self.assertIn(">Tel Refine<", ctg_svg)

    def test_lgz_only_gap_only_zero_edit_and_skipped_telomere_modes(self):
        # 1. Mode A LGZ-only: 2 milestones (Backbone -> LGZ Integration (Final))
        vm_lgz = workspace(self.parent / "lgz_only_ux", "lgz_only")
        _attach_q0_tracks(vm_lgz)
        html_lgz = render_overview(vm_lgz)
        sdata_lgz = _extract_stage_json(html_lgz)
        self.assertEqual(_extract_stepper_keys(html_lgz), ["q0", "q3"])
        self.assertEqual(sdata_lgz["order"], ["q0", "q3"])
        self.assertTrue(sdata_lgz["stages"]["q3"]["is_final"])
        self.assertEqual(sdata_lgz["stages"]["q3"]["zh"], "LGZ 整合（最终）")
        self.assertEqual(sdata_lgz["stages"]["q3"]["en"], "LGZ Integration (Final)")
        ov_lgz = html_lgz.split('id="assembly-overview"', 1)[1].split("</section>", 1)[0]
        self.assertNotIn('href="#auto-refinement"', ov_lgz)
        self.assertNotIn('href="#telomere-refinement"', ov_lgz)

        # 2. Mode A Gap-only with skipped Telomere: 3 milestones (Gap Refine is final!)
        vm_skip_tel = workspace(self.parent / "gap_skip_tel", "success")
        _attach_q0_tracks(vm_skip_tel)
        batch = "c" * 32
        vm_skip_tel["telomere_batch"] = batch
        vm_skip_tel["telomere_summary"] = _make_tel_comparison(batch, accepted=0, skip="all_ends_already_positive")
        html_skip = render_overview(vm_skip_tel)
        sdata_skip = _extract_stage_json(html_skip)
        self.assertEqual(_extract_stepper_keys(html_skip), ["q0", "q3", "final"])
        self.assertEqual(sdata_skip["order"], ["q0", "q3", "final"])
        self.assertEqual(sdata_skip["stages"]["final"]["tag_en"], "Gap Refine")
        self.assertTrue(sdata_skip["stages"]["final"]["is_final"])

        # 3. Mode A Gap Refine with 0 accepted edits + Telomere Refine with 0 extended ends
        vm_zero = workspace(self.parent / "zero_edits", "success")
        _attach_q0_tracks(vm_zero)
        # Force zero edits on gap tools
        for t in vm_zero["refinement_summary"]["tools"]:
            t["gap_decisions"] = {}
            t["counts"] = {"closed": 0, "partial": 0, "rejected": 0, "unfilled": 2}
        vm_zero["final_versions"] = [v for v in vm_zero["final_versions"] if v["tool"] == "lgz"]
        html_zero_gap = render_overview(vm_zero)
        ov_zg = html_zero_gap.split('id="assembly-overview"', 1)[1].split("</section>", 1)[0]
        self.assertEqual(_extract_stepper_keys(html_zero_gap), ["q0", "q3", "final"])
        self.assertIn("补洞精修（最终）", ov_zg)
        self.assertIn("Gap Refine (Final)", ov_zg)
        self.assertIn("已执行 · 维持 LGZ 基线", ov_zg)
        self.assertIn("Executed · LGZ retained", ov_zg)

        # Now add 0-extension executed Telomere Refine
        batch2 = "d" * 32
        vm_zero["telomere_batch"] = batch2
        vm_zero["telomere_summary"] = _make_tel_comparison(batch2, accepted=0, skip=None)
        html_zero_both = render_overview(vm_zero)
        ov_zb = html_zero_both.split('id="assembly-overview"', 1)[1].split("</section>", 1)[0]
        sdata_zb = _extract_stage_json(html_zero_both)
        self.assertEqual(_extract_stepper_keys(html_zero_both), ["q0", "q3", "gap_refine", "final"])
        self.assertEqual(sdata_zb["order"], ["q0", "q3", "gap_refine", "final"])
        self.assertIn("端粒精修（最终）", ov_zb)
        self.assertIn("Telomere Refine (Final)", ov_zb)
        self.assertIn("已执行 · 维持基线", ov_zb)
        self.assertIn("Executed · baseline retained", ov_zb)

        # 4. Mode B & Mode C with Gap + Telomere Refine
        for mode_code in ("B", "C"):
            vm_bc = workspace(self.parent / f"mode_{mode_code}_full", "success")
            _attach_q0_tracks(vm_bc)
            vm_bc.pop("entry_overview", None)
            vm_bc["backbone_entry"] = {
                "schema": "cgat.backbone-entry.v1",
                "backbone_mode": "user_supplied",
                "entry_mode": mode_code,
                "reference_mode": "self_backbone",
                "target_order": ["chr1", "chr2"],
                "donor_datasets": ["hifiasm"] if mode_code == "B" else [],
                "records": [{"id": "chr1", "length": 50_000}, {"id": "chr2", "length": 40_000}],
            }
            vm_bc["telomere_batch"] = batch2
            vm_bc["telomere_summary"] = _make_tel_comparison(batch2, accepted=1, skip=None)
            html_bc = render_overview(vm_bc)
            self._assert_js_valid(html_bc)
            expected_keys = ["q0", "q3", "gap_refine", "final"] if mode_code == "B" else ["q0", "gap_refine", "final"]
            self.assertEqual(_extract_stepper_keys(html_bc), expected_keys)
            if mode_code == "B":
                self.assertIn('data-topo-group="lgz"', html_bc)
            else:
                self.assertIn('data-topo-group="lgz-skipped"', html_bc)

    def test_lgz_baseline_report_uses_publication_title_and_plain_step_names(self):
        rdir = self.parent / "lgz_mode_a"
        rdir.mkdir(parents=True)
        (rdir / "steps").mkdir()
        (rdir / "steps/001.json").write_text(
            json.dumps({
                "schema_version": SCHEMA,
                "run_id": "r1",
                "stage_id": "step1",
                "title": "Step 1",
                "status": "success",
                "execution": "computed",
                "runtime": {"elapsed_seconds": 5.0, "exit_code": 0},
                "facts": {
                    "result": {"q_input_version": "q0", "q_output_version": "q1"},
                    "sequence_versions": {
                        "q0": {"sequence_count": 2, "length_bp": 10000, "n_bp": 200, "gap_count": 2, "gap_bp": 200, "n50_bp": 6000},
                        "q1": {"sequence_count": 2, "length_bp": 10000, "n_bp": 100, "gap_count": 1, "gap_bp": 100, "n50_bp": 6000},
                    },
                },
            }),
            encoding="utf-8",
        )
        (rdir / "manifest.json").write_text(
            json.dumps({
                "schema_version": SCHEMA,
                "run_id": "r1",
                "workspace_name": "oryza_demo",
                "status": "success",
                "steps": ["steps/001.json"],
            }),
            encoding="utf-8",
        )
        (rdir / "inputs.json").write_text(
            json.dumps({"schema_version": SCHEMA, "run_id": "r1", "sources": [], "argv": [], "facts": {"datasets": [], "parameters": {}}}),
            encoding="utf-8",
        )
        (rdir / "final_summary.json").write_text(
            json.dumps({
                "schema_version": SCHEMA,
                "run_id": "r1",
                "available": True,
                "final_q_version": "q3",
                "sequence_versions": {
                    "q0": {"sequence_count": 2, "length_bp": 10000, "n_bp": 200, "gap_count": 2, "gap_bp": 200, "n50_bp": 6000},
                    "q1": {"sequence_count": 2, "length_bp": 10000, "n_bp": 100, "gap_count": 1, "gap_bp": 100, "n50_bp": 6000},
                    "q2": {"sequence_count": 2, "length_bp": 10000, "n_bp": 0, "gap_count": 0, "gap_bp": 0, "n50_bp": 6000},
                    "q3": {"sequence_count": 2, "length_bp": 10200, "n_bp": 0, "gap_count": 0, "gap_bp": 0, "n50_bp": 6100},
                },
                "outcome_summary": {"chromosome_count": 2, "total_length_bp": 10200, "starting_gap_count": 2, "remaining_gap_count": 0},
                "final_path": {"chromosomes": []},
            }),
            encoding="utf-8",
        )
        html = render_lgz_report(rdir).read_text(encoding="utf-8")
        self._assert_js_valid(html)
        self.assertIn("CGAT 自动化组装基线报告", html)
        self.assertIn("CGAT Automated Assembly Baseline Report", html)
        self.assertIn("LGZ 基线（未精修）", html)
        self.assertIn("LGZ Step 1 · 局部补洞", html)
        self.assertIn("LGZ Step 2 · 结构修补", html)
        self.assertIn("LGZ Step 3 · 端粒补齐", html)
        self.assertNotIn("供体局部修补", html)

    def test_telomere_reports_replace_q3_jargon_while_preserving_raw_q3_status_field(self):
        batch = "e" * 32
        comp = _make_tel_comparison(batch, accepted=1)
        tool_html = render_tool_telomere_report(
            "degap",
            comp["parent"],
            comp["census"],
            comp["tools"]["degap"],
            comp["ends"],
            batch=batch,
            sibling_tools=["degap"],
        )
        cmp_html = render_telomere_comparison_report(comp)
        self._assert_js_valid(tool_html)
        self._assert_js_valid(cmp_html)

        for html in (tool_html, cmp_html):
            self.assertIn("精修前状态", html)
            self.assertIn("Pre-Refinement Status", html)
            self.assertIn("精修前已有端粒", html)
            self.assertIn("Present Pre-Refine", html)
            self.assertIn("精修前缺失待补", html)
            self.assertIn("Missing Pre-Refine", html)
            self.assertNotIn("Q3 初始状态", html)
            self.assertNotIn("Q3 Status", html)
            self.assertNotIn("Q3 已有端粒", html)
            self.assertNotIn("Q3 缺失待补", html)
            # Raw JSON field key preserved untouched
            self.assertIn('"q3_status":"missing"', html)

        self.assertIn("待修补目标端数", tool_html)
        self.assertIn("Target Ends to Extend", tool_html)
        self.assertNotIn("Q3 待修补目标端数", tool_html)
        self.assertNotIn("Q3 Target Ends", tool_html)

        # Also verify overview telomere overlay replaces q3 jargon
        vm = workspace(self.parent / "tel_ov_labels", "success")
        vm["telomere_batch"] = batch
        vm["telomere_summary"] = comp
        ov_html = render_overview(vm)
        self._assert_js_valid(ov_html)
        self.assertIn("精修前基线 → 端粒精修", ov_html)
        self.assertIn("Pre-Refine Baseline → Telomere Refine", ov_html)
        self.assertNotIn("q3 → Telomere", ov_html)
        self.assertNotIn("基线 (q3)", ov_html)

    def test_p1_1_lgz_step3_recovered_telomeres_across_overview_and_telomere_reports(self):
        vm = workspace(self.parent / "p1_1_recovered", "success")
        _attach_q0_tracks(vm)
        lgz = vm["lgz_summary"]
        # Real LGZ Step 3 uses "recovered" (never "extended")
        from render_overview_summary import _telomere_summary
        ts_summary = _telomere_summary(
            {
                "terminal_scene": [
                    {"chr": "chr1", "ends": {"5prime": {"state": "recovered"}, "3prime": {"state": "already_present"}}},
                    {"chr": "chr2", "ends": {"5prime": {"state": "unresolved"}, "3prime": {"state": "already_present"}}},
                ]
            },
            ["chr1", "chr2"],
        )
        self.assertEqual((ts_summary["present"], ts_summary["extended"], ts_summary["missing"]), (2, 1, 1))
        for row in lgz.get("chromosomes") or []:
            row["remaining_gap_count"] = 0
            if row.get("chromosome") == "chr1":
                row["telomeres"] = {"5prime": "recovered", "3prime": "already_present"}
            elif row.get("chromosome") == "chr2":
                row["telomeres"] = {"5prime": "unresolved", "3prime": "already_present"}
        for fv in vm.get("final_versions") or []:
            for tr in (fv.get("tracks") or {}).values():
                if isinstance(tr, dict):
                    tr["gap_count"] = 0
                    tr["segments"] = [s for s in (tr.get("segments") or []) if s.get("kind") != "gap"]

        batch = "1" * 32
        comp = _make_tel_comparison(batch, accepted=0)
        # chr1.L was recovered in LGZ Step 3 -> present before post-LGZ telomere refine, not targeted
        comp["census"]["before"]["chr1.L"]["present"] = True
        comp["census"]["before"]["chr1.L"]["matched_rule_ids"] = ["plant"]
        comp["census"]["q3_status"]["chr1.L"] = "recovered"
        comp["census"]["targets"] = ["chr2.L"]
        comp["ends"][0].update({
            "q3_status": "recovered",
            "parent_present": True,
            "target": False,
            "decision": "not_targeted",
            "reason": "not_targeted",
            "final_present": True,
        })
        # degap extends chr2.L
        comp["ends"][2].update({
            "q3_status": "unresolved",
            "native_status": "extended",
            "native_delta_bp": 2800,
            "accepted_delta_bp": 2800,
            "decision": "accepted",
            "reason": "accepted",
            "support_tier": "multi_molecule",
            "distinct_molecules": 3,
            "after_rule_ids": "plant",
            "final_present": True,
            "evidence_id": "chr2.L",
        })
        comp["tools"]["degap"].update({"status": "published", "new_positive": 1, "final_positive": 4, "accepted_bp": 2800})
        comp["accepted_by_end"] = {"chr2.L": ["degap"]}
        comp["server_default_by_end"] = {"chr2.L": "degap"}

        vm["telomere_batch"] = batch
        vm["telomere_summary"] = comp
        html = render_overview(vm)
        self._assert_js_valid(html)

        ov_chunk = html.split('id="assembly-overview"', 1)[1].split("</section>", 1)[0]
        sdata = _extract_stage_json(html)
        # LGZ Integration subtitle counts "recovered" (+1 端粒 / +1 tel)
        self.assertIn("+1 端粒", ov_chunk)
        self.assertIn("+1 tel", ov_chunk)
        # Pre- and post-Telomere-Refine rails encode LGZ "recovered" as 2 (never 0 / is-miss)
        self.assertEqual(sdata["stages"]["q3"]["tel"]["chr1"], [2, 1])
        self.assertEqual(sdata["stages"]["q3"]["tel"]["chr2"], [0, 1])
        self.assertEqual(sdata["stages"]["gap_refine"]["tel"]["chr1"], [2, 1])
        self.assertEqual(sdata["stages"]["gap_refine"]["tel"]["chr2"], [0, 1])
        self.assertEqual(sdata["stages"]["final"]["tel"]["chr1"], [2, 1])
        self.assertEqual(sdata["stages"]["final"]["tel"]["chr2"], [2, 1])
        self.assertEqual(sdata["tel"]["chr1"], [2, 1])
        self.assertEqual(sdata["tel"]["chr2"], [2, 1])
        # Initial SSR rail for chr1 has is-ext and no is-miss
        chr1_row = ov_chunk.split('data-ov-chr="chr1"', 1)[1].split("</details>", 1)[0]
        self.assertIn("ov-tel is-ext", chr1_row)
        self.assertNotIn("ov-tel is-miss", chr1_row)
        # Structural Completeness header T2T count includes gap-free chr1 with LGZ Step 3 "recovered" telomere
        sc_card = ov_chunk.split("Structural Completeness", 1)[1].split("</article>", 1)[0]
        sc_head = sc_card.split("</div>", 1)[0]
        self.assertIn("T2T 2/2", sc_head)
        self.assertNotIn("T2T 1/2", sc_head)
        # Donut 2 reflects all 4/4 ends (2 already_present + 1 recovered + 1 extended)
        donut_svg = ov_chunk.split('aria-label="Completeness gauges"', 1)[1].split("</svg>", 1)[0]
        self.assertIn(">4/4<", donut_svg)
        self.assertIn(">100%<", donut_svg)
        self.assertIn("补齐 +2 · 双端 2/2", donut_svg)
        self.assertIn("+2 ext · 2/2 both", donut_svg)

        # Telomere standalone reports and overview overlay map q3_status == "recovered"
        tool_html = render_tool_telomere_report(
            "degap", comp["parent"], comp["census"], comp["tools"]["degap"], comp["ends"],
            batch=batch, sibling_tools=["degap"],
        )
        cmp_html = render_telomere_comparison_report(comp)
        self._assert_js_valid(tool_html)
        self._assert_js_valid(cmp_html)
        for rep in (tool_html, cmp_html, html):
            self.assertIn("LGZ Step 3 已补齐", rep)
            self.assertIn("Recovered in LGZ Step 3", rep)

    def test_p1_2_skipped_telomere_batch_on_lgz_only_uses_non_refined_title(self):
        for case_name, skip_val, tool_status in (
            ("skip_canonical", "skipped_no_canonical_hits", "skipped_no_canonical_hits"),
            ("skip_tool_prefix_only", None, "skipped_no_unresolved_ends"),
            ("skip_all_positive", "all_ends_already_positive", "all_ends_already_positive"),
        ):
            vm = workspace(self.parent / f"p1_2_{case_name}", "lgz_only")
            _attach_q0_tracks(vm)
            ws_name = vm["meta"]["workspace_name"]
            batch = "2" * 32
            comp = _make_tel_comparison(batch, accepted=0, skip=skip_val)
            comp["tools"]["degap"]["status"] = tool_status
            comp["tools"]["degap"]["new_positive"] = 0
            comp["accepted_by_end"] = {}
            comp["server_default_by_end"] = {}
            vm["telomere_batch"] = batch
            vm["telomere_summary"] = comp

            html = render_overview(vm)
            self._assert_js_valid(html)
            self.assertIn(f"CGAT 自动化基因组组装报告：{ws_name}", html, msg=case_name)
            self.assertIn("CGAT Automated Genome Assembly Report: ", html, msg=case_name)
            self.assertNotIn("CGAT 自动化基因组组装与精修报告", html, msg=case_name)
            self.assertNotIn("Refinement Report", html, msg=case_name)
            ov_chunk = html.split('id="assembly-overview"', 1)[1].split("</section>", 1)[0]
            self.assertIn("LGZ-only", ov_chunk, msg=case_name)
            self.assertEqual(_extract_stepper_keys(html), ["q0", "q3"], msg=case_name)

    def test_p1_3_mode_c_gap_refine_no_telomere_leak_and_donut2_reflects_telomere_refine(self):
        batch = "3" * 32
        # Mode C: LGZ skipped -> terminal_scene=None & chromosomes[*].telomeres={}
        vm_c = workspace(self.parent / "p1_3_mode_c", "success")
        _attach_q0_tracks(vm_c)
        vm_c.pop("entry_overview", None)
        vm_c["backbone_entry"] = {
            "schema": "cgat.backbone-entry.v1",
            "backbone_mode": "user_supplied",
            "entry_mode": "C",
            "reference_mode": "self_backbone",
            "target_order": ["chr1", "chr2"],
            "donor_datasets": [],
            "records": [{"id": "chr1", "length": 50_000}, {"id": "chr2", "length": 40_000}],
        }
        vm_c["lgz_summary"]["terminal_scene"] = None
        for row in vm_c["lgz_summary"].get("chromosomes") or []:
            row["telomeres"] = {}
        vm_c["telomere_batch"] = batch
        vm_c["telomere_summary"] = _make_tel_comparison(batch, accepted=1)

        html_c = render_overview(vm_c)
        self._assert_js_valid(html_c)
        sdata_c = _extract_stage_json(html_c)
        self.assertEqual(sdata_c["order"], ["q0", "gap_refine", "final"])
        # gap_refine carries explicit pre-telomere-refine [0, 1] markers (zero leak of green 2!)
        self.assertEqual(sdata_c["stages"]["gap_refine"]["tel"], {"chr1": [0, 1], "chr2": [0, 1]})
        self.assertEqual(sdata_c["stages"]["final"]["tel"], {"chr1": [2, 1], "chr2": [0, 1]})
        self.assertEqual(sdata_c["tel"], {"chr1": [2, 1], "chr2": [0, 1]})
        # Donut 2 reflects post-Telomere-Refine 3/4 (75%), NOT "未扫描 / Not scanned"
        ov_c = html_c.split('id="assembly-overview"', 1)[1].split("</section>", 1)[0]
        donut_c = ov_c.split('aria-label="Completeness gauges"', 1)[1].split("</svg>", 1)[0]
        self.assertNotIn("未扫描", donut_c)
        self.assertNotIn("Not scanned", donut_c)
        self.assertIn(">3/4<", donut_c)
        self.assertIn(">75%<", donut_c)
        self.assertIn("补齐 +1 · 双端 1/2", donut_c)
        self.assertIn("+1 ext · 1/2 both", donut_c)

        # Mode A & Mode B: Donut 2 updates from pre-refine 2/4 (50%) to post-Telomere-Refine 4/4 (100%)
        for mode_code in ("A", "B"):
            vm_ab = workspace(self.parent / f"p1_3_mode_{mode_code}", "success")
            _attach_q0_tracks(vm_ab)
            for row in vm_ab["lgz_summary"].get("chromosomes") or []:
                row["telomeres"] = {"5prime": "missing", "3prime": "already_present"}
            if mode_code == "B":
                vm_ab.pop("entry_overview", None)
                vm_ab["backbone_entry"] = {
                    "schema": "cgat.backbone-entry.v1",
                    "backbone_mode": "user_supplied",
                    "entry_mode": "B",
                    "reference_mode": "self_backbone",
                    "target_order": ["chr1", "chr2"],
                    "donor_datasets": ["hifiasm"],
                    "records": [{"id": "chr1", "length": 50_000}, {"id": "chr2", "length": 40_000}],
                }
            vm_ab["telomere_batch"] = batch
            vm_ab["telomere_summary"] = _make_tel_comparison(batch, accepted=2)
            html_ab = render_overview(vm_ab)
            self._assert_js_valid(html_ab)
            ov_ab = html_ab.split('id="assembly-overview"', 1)[1].split("</section>", 1)[0]
            donut_ab = ov_ab.split('aria-label="Completeness gauges"', 1)[1].split("</svg>", 1)[0]
            self.assertIn(">4/4<", donut_ab, msg=f"Mode {mode_code}")
            self.assertIn(">100%<", donut_ab, msg=f"Mode {mode_code}")
            self.assertIn("补齐 +2 · 双端 2/2", donut_ab, msg=f"Mode {mode_code}")
            self.assertIn("+2 ext · 2/2 both", donut_ab, msg=f"Mode {mode_code}")

    def test_p2_1_zero_gap_baseline_does_not_plot_lgz_branch_in_gap_combo(self):
        vm = workspace(self.parent / "p2_1_zero_gap", "success")
        _attach_q0_tracks(vm)
        # Simulate 0-gap baseline where gap refinement short-circuits with status == "no_remaining_gaps"
        vm["lgz_summary"]["sequence_versions"]["q3"]["gap_count"] = 0
        vm["lgz_summary"]["sequence_versions"]["q3"]["gap_bp"] = 0
        vm["lgz_summary"]["sequence_versions"]["q3"]["n_bp"] = 0
        for t in vm["refinement_summary"]["tools"]:
            t["gap_decisions"] = {}
            t["counts"] = {"closed": 0, "partial": 0, "rejected": 0, "unfilled": 0}
        base_fv = deepcopy(vm["final_versions"][0])
        base_fv["tool"] = "lgz"
        base_fv["edits"] = None
        for tr in (base_fv.get("tracks") or {}).values():
            if isinstance(tr, dict):
                tr["gap_count"] = 0
                tr["segments"] = [s for s in (tr.get("segments") or []) if s.get("kind") != "gap"]
        vm["final_versions"] = [base_fv]
        self.assertEqual([v["tool"] for v in vm["final_versions"]], ["lgz"])

        html = render_overview(vm)
        self._assert_js_valid(html)
        ov_chunk = html.split('id="assembly-overview"', 1)[1].split("</section>", 1)[0]
        gap_svg = ov_chunk.split('aria-label="Gap trajectory"', 1)[1].split("</svg>", 1)[0]
        self.assertNotIn("★ lgz", gap_svg)
        self.assertNotIn(">lgz ", gap_svg)
        self.assertIn("DEGAP", gap_svg)


if __name__ == "__main__":
    unittest.main()
