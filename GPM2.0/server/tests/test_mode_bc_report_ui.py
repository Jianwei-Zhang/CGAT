"""Comprehensive UI & contract tests for Mode A, Mode B, and Mode C across CGAT Server Report renderers."""
from __future__ import annotations

from copy import deepcopy
import json
from pathlib import Path
import re
import sys
import tempfile
import unittest

TOOLS = Path(__file__).resolve().parents[1] / "tools"
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

from render_overview_report import backbone_views, render_overview
from render_path_story import input_card, resolve_entry_overview
from render_server_report import SCHEMA, render as render_lgz_report
from report_scenarios_fixture import workspace
from test_report_frontend_ui import SecurityInspector


def _extract_story_sections(html_text: str) -> list[tuple[str, str | None]]:
    """Return ordered `(section_id, story_num_or_None)` across `.path-story` sections."""
    marker = '<section class="panel path-story" id="'
    out = []
    for chunk in html_text.split(marker)[1:]:
        sec_id = chunk.split('"', 1)[0]
        head_part = chunk.split("</section>", 1)[0]
        m = re.search(r'<small class="story-num">([^<]+)</small>', head_part)
        out.append((sec_id, m.group(1) if m else None))
    return out


def _make_backbone_comparison(reference_mode: str = "external") -> dict:
    return {
        "schema": "cgat.backbone-comparison.v1",
        "reference_mode": reference_mode,
        "target_records": [
            {"id": "ref1", "length": 60_000, "sha256": "1" * 64},
            {"id": "ref2", "length": 40_000, "sha256": "2" * 64},
        ],
        "views": [
            {
                "version_id": "initial",
                "status": "identity_by_construction" if reference_mode == "self_backbone" else "measured",
                "query_records": [
                    {"id": "chr1", "length": 55_000, "sha256": "3" * 64},
                    {"id": "chr2", "length": 42_000, "sha256": "4" * 64},
                ],
                "total_blocks": 0 if reference_mode == "self_backbone" else 4,
                "blocks": []
                if reference_mode == "self_backbone"
                else [
                    {
                        "count": 4,
                        "matches": 48_000,
                        "aligned_bp": 50_000,
                        "representative": {
                            "query": "chr1",
                            "start0": 0,
                            "end0": 50_000,
                            "target": "ref1",
                            "target_start0": 2_000,
                            "target_end0": 52_000,
                            "strand": "+",
                            "mapq": 60,
                            "block_bp": 50_000,
                        },
                    }
                ],
            },
            {
                "version_id": "baseline",
                "status": "measured",
                "query_records": [
                    {"id": "chr1", "length": 58_000, "sha256": "5" * 64},
                    {"id": "chr2", "length": 42_000, "sha256": "6" * 64},
                ],
                "total_blocks": 9,
                "blocks": [
                    {
                        "count": 6,
                        "matches": 52_000,
                        "aligned_bp": 54_000,
                        "representative": {
                            "query": "chr1",
                            "start0": 0,
                            "end0": 54_000,
                            "target": "ref1",
                            "target_start0": 1_000,
                            "target_end0": 55_000,
                            "strand": "+",
                            "mapq": 60,
                            "block_bp": 54_000,
                        },
                    },
                    {
                        "count": 3,
                        "matches": 29_000,
                        "aligned_bp": 30_000,
                        "representative": {
                            "query": "chr2",
                            "start0": 5_000,
                            "end0": 35_000,
                            "target": "ref2",
                            "target_start0": 4_000,
                            "target_end0": 34_000,
                            "strand": "-",
                            "mapq": 58,
                            "block_bp": 30_000,
                        },
                    },
                ],
            },
            {
                "version_id": "degap",
                "status": "measured",
                "query_records": [
                    {"id": "chr1", "length": 59_500, "sha256": "7" * 64},
                    {"id": "chr2", "length": 42_500, "sha256": "8" * 64},
                ],
                "total_blocks": 11,
                "blocks": [
                    {
                        "count": 8,
                        "matches": 57_000,
                        "aligned_bp": 58_000,
                        "representative": {
                            "query": "chr1",
                            "start0": 0,
                            "end0": 58_000,
                            "target": "ref1",
                            "target_start0": 500,
                            "target_end0": 58_500,
                            "strand": "+",
                            "mapq": 60,
                            "block_bp": 58_000,
                        },
                    },
                    {
                        "count": 3,
                        "matches": 30_000,
                        "aligned_bp": 31_000,
                        "representative": {
                            "query": "chr2",
                            "start0": 4_000,
                            "end0": 35_000,
                            "target": "ref2",
                            "target_start0": 4_000,
                            "target_end0": 35_000,
                            "strand": "-",
                            "mapq": 60,
                            "block_bp": 31_000,
                        },
                    },
                ],
            },
        ],
    }


class ModeBCReportUITests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.parent = Path(tmp.name)

    def _assert_offline_safe(self, html_text: str, *, expect_single_main: bool = True):
        ins = SecurityInspector()
        ins.feed(html_text)
        self.assertTrue(ins.csp, "CSP meta tag required")
        self.assertIn("connect-src 'none'", ins.csp[0])
        self.assertEqual(ins.external_urls, [])
        self.assertNotIn("<script>", html_text)
        if expect_single_main:
            self.assertEqual(html_text.count("</main>"), 1)
            self.assertEqual(ins.main_close_count, 1)

    def _build_mode_vm(self, mode: str, *, reference_mode: str = "external", with_auto: bool = True, with_entry_overview: bool = False) -> dict:
        scenario = "success" if with_auto else "lgz_only"
        vm = workspace(self.parent / f"ws_{mode}_{reference_mode}_{with_auto}_{with_entry_overview}", scenario)
        lgz = vm["lgz_summary"]
        # Simulate schema-6 user backbone workspace inputs (reference.tsv = Initial_user_backbone + duplicate cgat_backbone in assemblies)
        backbone_stats = {
            "sequence_count": 2,
            "length_bp": 97_000,
            "n50_bp": 55_000,
            "n90_bp": 42_000,
            "n_bp": 245,
            "gap_bp": 200,
            "gap_count": 2,
        }
        lgz["inputs"]["reference"] = [{"name": "Initial_user_backbone", "role": "reference", "stats": backbone_stats}]
        if mode == "B":
            lgz["inputs"]["assemblies"] = [
                {"name": "cgat_backbone", "role": "primary", "stats": backbone_stats},
                {"name": "hifiasm_donor", "role": "support", "stats": {"sequence_count": 4, "length_bp": 95_000, "n50_bp": 48_000, "n90_bp": 22_000}},
                {"name": "verkko_donor", "role": "support", "stats": {"sequence_count": 3, "length_bp": 91_000, "n50_bp": 45_000, "n90_bp": 25_000}},
            ]
            lgz["assignment"] = {
                "min_coverage_percent": 60.0,
                "groups": [
                    {
                        "chr": "chr2",
                        "member_count": 2,
                        "sources": [
                            {"dataset": "cgat_backbone", "members": [{"name": "chr2", "multi": False, "length_bp": 42_000}]},
                            {"dataset": "hifiasm_donor", "members": [{"name": "ptg02", "multi": False, "length_bp": 40_000, "orientation": "+", "coverage_percent": 94.5}]},
                        ],
                    },
                    {
                        "chr": "chr1",
                        "member_count": 3,
                        "sources": [
                            {"dataset": "cgat_backbone", "members": [{"name": "chr1", "multi": False, "length_bp": 55_000}]},
                            {"dataset": "hifiasm_donor", "members": [{"name": "ptg01", "multi": True, "length_bp": 52_000, "orientation": "+", "coverage_percent": 98.2}]},
                            {"dataset": "verkko_donor", "members": [{"name": "utig01", "multi": False, "length_bp": 30_000, "orientation": "-", "coverage_percent": 87.0}]},
                        ],
                    },
                ],
                "unassigned": {
                    "count": 1,
                    "truncated": False,
                    "items": [{"dataset": "verkko_donor", "name": "utig_unplaced", "length_bp": 8_500}],
                },
            }
            donors = ["hifiasm_donor", "verkko_donor"]
        else:
            lgz["inputs"]["assemblies"] = [
                {"name": "__user_backbone__", "role": "primary", "stats": backbone_stats},
            ]
            lgz["assignment"] = {"min_coverage_percent": None, "groups": None}
            lgz["sequence_versions"] = {
                "q0": dict(backbone_stats),
                "q3": dict(backbone_stats),
            }
            donors = []

        cmp_obj = (
            {"role": "external", "label": "Zm-B73-v5", "records_sha256": "e" * 64}
            if reference_mode == "external"
            else {"role": "initial_backbone", "label": "Initial user backbone", "records_sha256": "f" * 64}
        )
        vm["backbone_entry"] = {
            "schema": "cgat.backbone-entry.v1",
            "backbone_mode": "user_supplied",
            "entry_mode": mode,
            "reference_mode": reference_mode,
            "working_axis": {"role": "initial_backbone", "dataset": "cgat_backbone", "records_sha256": "f" * 64},
            "comparison": cmp_obj,
            "target_order": ["chr2", "chr1"],
            "gap_policy": "user_backbone_structural_n100_v1",
            "repair_execution": "donor_lgz" if mode == "B" else "direct",
            "donor_datasets": donors,
            "records": [
                {"id": "chr2", "length": 42_000, "sha256": "4" * 64},
                {"id": "chr1", "length": 55_000, "sha256": "3" * 64},
            ],
        }
        vm["backbone_comparison"] = _make_backbone_comparison(reference_mode)
        if with_entry_overview:
            vm["entry_overview"] = {
                "entry_mode": mode,
                "backbone_mode": "user_supplied",
                "reference_mode": reference_mode,
                "target_order": ["chr2", "chr1"],
                "donor_datasets": donors,
                "gap_policy": {"id": "user_backbone_structural_n100_v1", "min_gap_bp": 100},
                "input_roles": {
                    "backbone": {"name": "UserDraft_v1.fa", "stats": backbone_stats},
                    "donors": [
                        {"name": "hifiasm_donor", "stats": {"sequence_count": 4, "length_bp": 95_000, "n50_bp": 48_000, "n90_bp": 22_000}},
                        {"name": "verkko_donor", "stats": {"sequence_count": 3, "length_bp": 91_000, "n50_bp": 45_000, "n90_bp": 25_000}},
                    ] if mode == "B" else [],
                    "external_comparison": (
                        {
                            "name": "Zm-B73-v5",
                            "label": "Zm-B73-v5",
                            "stats": {"sequence_count": 2, "length_bp": 100_000, "n50_bp": 60_000, "n90_bp": 40_000},
                        }
                        if reference_mode == "external"
                        else None
                    ),
                },
            }
        else:
            vm.pop("entry_overview", None)
        return vm

    def test_mode_a_preserves_exact_sections_ids_and_numbering(self):
        vm = workspace(self.parent / "mode_a", "success")
        html = render_overview(vm)
        self._assert_offline_safe(html)
        self.assertIn('data-entry-mode="A"', html)
        self.assertIn("Mode A · 参考引导多源构建", html)
        self.assertIn("Mode A · Reference-Guided De Novo", html)
        self.assertNotIn('id="backbone-comparison"', html)
        self.assertNotIn('id="backbone-baseline"', html)
        sections = _extract_story_sections(html)
        self.assertEqual(
            sections,
            [
                ("assembly-overview", None),
                ("inputs", "01"),
                ("chr-groups", "02"),
                ("alignment-q0", "03"),
                ("first-repair", "04"),
                ("structural-repair", "05"),
                ("terminal-process", "06"),
                ("auto-refinement", "07a"),
                ("final-path", "08"),
            ],
        )

    def test_mode_b_renders_donor_mapping_q0_baseline_synteny_and_sequential_numbers(self):
        for with_eo in (False, True):
            with self.subTest(with_entry_overview=with_eo):
                vm = self._build_mode_vm("B", reference_mode="external", with_auto=True, with_entry_overview=with_eo)
                html = render_overview(vm)
                self._assert_offline_safe(html)

                # 1. Opening overview banner & Mode B baseline clarity
                self.assertIn('data-entry-mode="B"', html)
                self.assertIn("Mode B · 自备骨架 + 供体 LGZ 修补", html)
                self.assertIn("Mode B · User Backbone + Donor LGZ", html)
                self.assertIn('data-comparison-mode="external"', html)
                self.assertIn("外部参考对照：Zm-B73-v5", html)
                self.assertIn("External comparison: Zm-B73-v5", html)
                self.assertIn('data-topo-group="lgz"', html)
                self.assertIn("Step 1 局部补洞", html)
                self.assertIn("Step 2 结构修补", html)
                self.assertIn("Step 3 端粒补齐", html)
                self.assertIn("自备骨架 → LGZ 整合", html)

                # 2. Mode B accurate 01 Input Data (no Reference mislabel, no duplicate cgat_backbone primary)
                inp_chunk = html.split('id="inputs"', 1)[1].split("</section>", 1)[0]
                inp_tbody = inp_chunk.split("<tbody>", 1)[1].split("</tbody>", 1)[0]
                self.assertIn('<span class="project-dataset-role" data-dataset-role="backbone">', inp_tbody)
                self.assertIn("自备骨架", inp_tbody)
                self.assertIn("User Backbone", inp_tbody)
                self.assertIn("供体组装", inp_tbody)
                self.assertIn("Donor Assembly", inp_tbody)
                self.assertIn("外部比较参考", inp_tbody)
                self.assertIn("External Reference", inp_tbody)
                self.assertIn("Zm-B73-v5", inp_tbody)
                self.assertNotIn("cgat_backbone", inp_tbody)
                self.assertNotIn('data-dataset-role="primary"', inp_tbody)
                self.assertIn("&lt; 100 bp 短 N 保留原掩码", inp_chunk)
                if with_eo:
                    self.assertIn("UserDraft_v1.fa", inp_tbody)

                # 3. Mode B 02 Donor Chromosome Mapping & 03 User Backbone Baseline (Q0)
                grp_chunk = html.split('id="chr-groups"', 1)[1].split("</section>", 1)[0]
                self.assertIn("供体序列分组映射", grp_chunk)
                self.assertIn("Donor Chromosome Mapping", grp_chunk)
                self.assertNotIn("cgat_backbone", grp_chunk)
                self.assertIn("hifiasm_donor", grp_chunk)
                self.assertIn("verkko_donor", grp_chunk)
                # Fixed target_order ["chr2", "chr1"] preserved
                self.assertLess(grp_chunk.index(">chr2<"), grp_chunk.index(">chr1<"))

                q0_chunk = html.split('id="alignment-q0"', 1)[1].split("</section>", 1)[0]
                self.assertIn("自备骨架基线 (Q0)", q0_chunk)
                self.assertIn("User Backbone Baseline (Q0)", q0_chunk)
                # Short-N masks preserved (245 total N - 200 gap N = 45 bp)
                self.assertIn("45 bp", q0_chunk)

                # 4. Unbroken sequential section numbering 01 .. 09
                sections = _extract_story_sections(html)
                self.assertEqual(
                    sections,
                    [
                        ("assembly-overview", None),
                        ("inputs", "01"),
                        ("chr-groups", "02"),
                        ("alignment-q0", "03"),
                        ("first-repair", "04"),
                        ("structural-repair", "05"),
                        ("terminal-process", "06"),
                        ("backbone-comparison", "07"),
                        ("auto-refinement", "08"),
                        ("final-path", "09"),
                    ],
                )
                # Verify P1 stage-data JSON jump labels match renumbered #final-path (09)
                stage_json = json.loads(re.search(r'<script type="application/json" id="ov-stage-data">(.*?)</script>', html).group(1))
                self.assertEqual(stage_json["stages"]["final"]["jump_zh"], "09 最终路径")
                self.assertEqual(stage_json["stages"]["final"]["jump_en"], "09 Final Path")

    def test_mode_c_skips_de_novo_and_lgz_cards_with_clean_sequential_numbering(self):
        for with_auto in (True, False):
            for with_eo in (False, True):
                with self.subTest(with_auto=with_auto, with_entry_overview=with_eo):
                    vm = self._build_mode_vm("C", reference_mode="self_backbone", with_auto=with_auto, with_entry_overview=with_eo)
                    html = render_overview(vm)
                    self._assert_offline_safe(html)

                    # 1. Mode C header & topology banner
                    self.assertIn('data-entry-mode="C"', html)
                    self.assertIn("Mode C · 自备骨架直通读长精修", html)
                    self.assertIn("Mode C · Direct Backbone Refinement (No LGZ)", html)
                    self.assertIn('data-comparison-mode="self_backbone"', html)
                    self.assertIn("自身骨架坐标对照（非外部独立验证）", html)
                    self.assertIn("LGZ 整合 (按 Mode C 跳过)", html)

                    # 2. P1 rail has User Backbone Input (no misleading q1/q2/q3 LGZ buttons or LGZ-only badge)
                    ov_chunk = html.split('id="assembly-overview"', 1)[1].split("</section>", 1)[0]
                    self.assertIn("自备骨架输入", ov_chunk)
                    self.assertIn("User Backbone Input", ov_chunk)
                    self.assertNotIn("LGZ-only", ov_chunk)
                    self.assertNotIn('data-ov-stage="q1"', ov_chunk)
                    self.assertNotIn('data-ov-stage="q2"', ov_chunk)
                    self.assertNotIn('data-ov-stage="q3"', ov_chunk)

                    # 3. Mode C 01 Input Data has User Backbone + No donor assemblies tag + no duplicate __user_backbone__
                    inp_chunk = html.split('id="inputs"', 1)[1].split("</section>", 1)[0]
                    inp_tbody = inp_chunk.split("<tbody>", 1)[1].split("</tbody>", 1)[0]
                    self.assertIn('<span class="project-dataset-role" data-dataset-role="backbone">', inp_tbody)
                    self.assertIn("无外部组装供体（Mode C 纯读长精修）", inp_chunk)
                    self.assertIn("No donor assemblies (Mode C read-only refinement)", inp_chunk)
                    self.assertNotIn("__user_backbone__", inp_tbody)
                    self.assertNotIn('data-dataset-role="reference"', inp_tbody)
                    self.assertNotIn('data-dataset-role="primary"', inp_tbody)

                    # 4. Inapplicable de novo grouping / Q0 / LGZ repair cards are absent; 02 Direct Backbone Baseline present
                    self.assertNotIn('id="chr-groups"', html)
                    self.assertNotIn('id="alignment-q0"', html)
                    self.assertNotIn('id="first-repair"', html)
                    self.assertNotIn('id="structural-repair"', html)
                    self.assertNotIn('id="terminal-process"', html)
                    self.assertIn('id="backbone-baseline"', html)
                    base_chunk = html.split('id="backbone-baseline"', 1)[1].split("</section>", 1)[0]
                    self.assertIn("自备骨架直通基线", base_chunk)
                    self.assertIn("Direct Backbone Baseline", base_chunk)
                    self.assertIn('class="project-dataset-scroll chr-members"', base_chunk)
                    self.assertLess(base_chunk.index(">chr2<"), base_chunk.index(">chr1<"))

                    # 5. Clean sequential numbering (no 01 -> 02 -> 03 -> 07 -> 08 jump!)
                    sections = _extract_story_sections(html)
                    expected = (
                        [
                            ("assembly-overview", None),
                            ("inputs", "01"),
                            ("backbone-baseline", "02"),
                            ("backbone-comparison", "03"),
                            ("auto-refinement", "04"),
                            ("final-path", "05"),
                        ]
                        if with_auto
                        else [
                            ("assembly-overview", None),
                            ("inputs", "01"),
                            ("backbone-baseline", "02"),
                            ("backbone-comparison", "03"),
                            ("final-path", "04"),
                        ]
                    )
                    self.assertEqual(sections, expected)

    def test_backbone_comparison_story_card_tabs_dotplot_and_identity_state(self):
        vm = self._build_mode_vm("C", reference_mode="self_backbone", with_auto=True)
        card = backbone_views(vm)
        self.assertIn('id="backbone-comparison"', card)
        self.assertIn('class="panel path-story"', card)
        # Bilingual spans used cleanly instead of raw "中文 / English" headings
        self.assertNotIn("骨架比较 / Backbone comparison", card)
        self.assertNotIn("外部比较参考 / External comparison reference", card)
        self.assertNotIn("初始骨架 / Initial backbone", card)
        # Tab switcher across initial, baseline, and DEGAP
        self.assertIn('data-bc-version="initial"', card)
        self.assertIn('data-bc-version="baseline"', card)
        self.assertIn('data-bc-version="degap"', card)
        self.assertIn(">DEGAP<", card)
        # Identity-by-construction explanation on initial tab
        self.assertIn('data-bc-status="identity_by_construction"', card)
        self.assertIn("Identical by construction (not an independent alignment)", card)
        self.assertIn("按构建序列完全一致（非独立外部比对）", card)
        # Responsive 760x320 dotplot SVG with zoom_button, chromosome gridlines, and + / - strokes
        self.assertIn('viewBox="0 0 760 320"', card)
        self.assertIn('data-zoom-frame="1"', card)
        self.assertIn('data-chart-zoom="1"', card)
        self.assertIn('class="bc-hit is-plus"', card)
        self.assertIn('stroke="var(--brand)"', card)
        self.assertIn('class="bc-hit is-minus"', card)
        self.assertIn('stroke="var(--gen-gap)"', card)
        self.assertIn('stroke-dasharray="3 3"', card)

        # Backward-compatible standalone input_card(inputs) call for Mode A
        legacy_inp = input_card(workspace(self.parent / "compat_a", "lgz_only")["lgz_summary"]["inputs"])
        legacy_tbody = legacy_inp.split("<tbody>", 1)[1].split("</tbody>", 1)[0]
        self.assertIn('<span class="project-dataset-role" data-dataset-role="reference">', legacy_tbody)
        self.assertNotIn('<span class="project-dataset-role" data-dataset-role="backbone">', legacy_tbody)

        # Standalone vs entry_overview equivalence in resolve_entry_overview
        eo_standalone = resolve_entry_overview(deepcopy(vm))
        self.assertEqual(eo_standalone["entry_mode"], "C")
        self.assertEqual(eo_standalone["reference_mode"], "self_backbone")
        self.assertEqual(eo_standalone["target_order"], ["chr2", "chr1"])

    def test_lgz_process_report_bilingual_mode_b_and_mode_c(self):
        for mode, ref_mode in (("B", "external"), ("C", "self_backbone")):
            with self.subTest(mode=mode, reference_mode=ref_mode):
                rdir = self.parent / f"lgz_report_{mode}"
                rdir.mkdir(parents=True, exist_ok=True)
                b_entry = {
                    "schema": "cgat.backbone-entry.v1",
                    "backbone_mode": "user_supplied",
                    "entry_mode": mode,
                    "reference_mode": ref_mode,
                    "target_order": ["chr2", "chr1"],
                    "donor_datasets": ["donorA"] if mode == "B" else [],
                    "comparison": {"role": ref_mode, "label": "ExtGenome" if ref_mode == "external" else "Initial user backbone"},
                    "records": [{"id": "chr2", "length": 1000}, {"id": "chr1", "length": 2000}],
                }
                (rdir / "steps").mkdir(exist_ok=True)
                (rdir / "steps/001.json").write_text(
                    json.dumps({
                        "schema_version": SCHEMA,
                        "run_id": "r1",
                        "stage_id": "backbone_q0",
                        "title": "Backbone Q0",
                        "status": "success",
                        "execution": "computed",
                        "runtime": {"elapsed_seconds": 1.2, "exit_code": 0},
                        "facts": {},
                    }),
                    encoding="utf-8",
                )
                (rdir / "manifest.json").write_text(
                    json.dumps({
                        "schema_version": SCHEMA,
                        "run_id": "r1",
                        "workspace_name": "demo_ws",
                        "status": "success",
                        "steps": ["steps/001.json"],
                        "backbone_entry": b_entry,
                    }),
                    encoding="utf-8",
                )
                (rdir / "inputs.json").write_text(
                    json.dumps({
                        "schema_version": SCHEMA,
                        "run_id": "r1",
                        "sources": [],
                        "argv": [],
                        "facts": {"backbone_entry": b_entry, "datasets": [], "parameters": {}},
                    }),
                    encoding="utf-8",
                )
                (rdir / "final_summary.json").write_text(
                    json.dumps({
                        "schema_version": SCHEMA,
                        "run_id": "r1",
                        "available": True,
                        "backbone_entry": b_entry,
                        "outcome_summary": {"chromosome_count": 2, "total_length_bp": 3000, "starting_gap_count": 0, "remaining_gap_count": 0},
                        "final_path": {"chromosomes": [{"chr": "chr2", "q4_length": 1000, "segments": [{"kind": "source", "length": 1000, "source": {"dataset": "cgat_backbone", "contig": "chr2", "start": 1, "end": 1000, "orientation": "+"}}]}]},
                    }),
                    encoding="utf-8",
                )
                out_html = render_lgz_report(rdir).read_text(encoding="utf-8")
                self._assert_offline_safe(out_html)
                self.assertNotIn("初始骨架 / Input backbone", out_html)
                self.assertIn('id="backbone-entry-mode"', out_html)
                if mode == "C":
                    self.assertIn("Mode C Direct User Backbone", out_html)
                    self.assertIn("Mode C · 自备骨架直通精修入口（跳过 LGZ）", out_html)
                    self.assertIn("Direct User Backbone Baseline (LGZ Steps 1–3 Skipped)", out_html)
                    self.assertIn("Initial backbone comparison, not independent reference validation", out_html)
                else:
                    self.assertIn("Mode B User Backbone + LGZ Integration Baseline", out_html)
                    self.assertIn("Mode B · 自备骨架 + LGZ 整合入口", out_html)
                    self.assertIn("External comparison reference: ExtGenome", out_html)

    def test_real_server_run_mode_b_and_mode_c_html_outputs(self):
        from backbone_test_support import job

        with tempfile.TemporaryDirectory() as tmp_b:
            root_b = job(Path(tmp_b), mode="B", external=True)
            ov_b = (root_b / "06_report/report.html").read_text(encoding="utf-8")
            lgz_b = (root_b / "06_report/01_lgz/report.html").read_text(encoding="utf-8")
            self._assert_offline_safe(ov_b)
            self._assert_offline_safe(lgz_b)
            self.assertIn('data-entry-mode="B"', ov_b)
            self.assertIn('id="backbone-comparison"', ov_b)
            self.assertEqual(
                _extract_story_sections(ov_b),
                [
                    ("assembly-overview", None),
                    ("inputs", "01"),
                    ("chr-groups", "02"),
                    ("alignment-q0", "03"),
                    ("first-repair", "04"),
                    ("structural-repair", "05"),
                    ("terminal-process", "06"),
                    ("backbone-comparison", "07"),
                    ("final-path", "08"),
                ],
            )
            self.assertIn("Mode B · 自备骨架 + LGZ 整合入口", lgz_b)

        with tempfile.TemporaryDirectory() as tmp_c:
            root_c = job(Path(tmp_c), mode="C", external=False)
            ov_c = (root_c / "06_report/report.html").read_text(encoding="utf-8")
            lgz_c = (root_c / "06_report/01_lgz/report.html").read_text(encoding="utf-8")
            self._assert_offline_safe(ov_c)
            self._assert_offline_safe(lgz_c)
            self.assertIn('data-entry-mode="C"', ov_c)
            self.assertIn('id="backbone-baseline"', ov_c)
            self.assertIn('id="backbone-comparison"', ov_c)
            self.assertNotIn('id="chr-groups"', ov_c)
            self.assertNotIn('id="alignment-q0"', ov_c)
            self.assertEqual(
                _extract_story_sections(ov_c),
                [
                    ("assembly-overview", None),
                    ("inputs", "01"),
                    ("backbone-baseline", "02"),
                    ("backbone-comparison", "03"),
                    ("final-path", "04"),
                ],
            )
            self.assertIn("Mode C · 自备骨架直通精修入口（跳过 LGZ）", lgz_c)


if __name__ == "__main__":
    unittest.main()
