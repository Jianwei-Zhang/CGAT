"""Frontend rendering, visual hierarchy, security boundary and 8-scenario coverage tests."""
from __future__ import annotations

from html.parser import HTMLParser
import json
from pathlib import Path
import re
import sys
import tempfile
import unittest

TOOLS = Path(__file__).resolve().parents[1] / "tools"
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

from regenerate_reports import regenerate
from render_overview_report import render_overview
from report_scenarios_fixture import PRIVATE, SCENARIOS, workspace


class SecurityInspector(HTMLParser):
    def __init__(self):
        super().__init__()
        self.csp = []
        self.scripts = []
        self.external_urls = []
        self.main_close_count = 0
        self._in_script = False
        self._buf = []

    def handle_starttag(self, tag, attrs):
        vals = dict(attrs)
        if tag == "meta" and vals.get("http-equiv", "").lower() == "content-security-policy":
            self.csp.append(vals.get("content", ""))
        for attr in ("src", "href", "action", "poster"):
            v = vals.get(attr, "")
            if isinstance(v, str) and re.match(r"^(?:https?:|//)", v, re.I):
                self.external_urls.append((tag, attr, v))
        if tag == "script":
            if "src" in vals:
                raise AssertionError("external script tag forbidden")
            if vals.get("data-cgat-ui") != "1" and vals.get("type") != "application/json":
                raise AssertionError(f"unexpected untrusted script tag: {vals}")
            self._in_script = True
            self._buf = []

    def handle_data(self, data):
        if self._in_script:
            self._buf.append(data)

    def handle_endtag(self, tag):
        if tag == "main":
            self.main_close_count += 1
        if tag == "script" and self._in_script:
            body = "".join(self._buf)
            self.scripts.append(body)
            self._in_script = False


class ReportFrontendUITests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.parent = Path(tmp.name)

    def _assert_offline_safe(self, html_text, *, expect_single_main=False):
        ins = SecurityInspector()
        ins.feed(html_text)
        self.assertTrue(ins.csp, "CSP meta tag is required")
        self.assertIn("connect-src 'none'", ins.csp[0])
        self.assertEqual(ins.external_urls, [], f"external URLs found: {ins.external_urls}")
        self.assertNotIn("<script>", html_text)
        for body in ins.scripts:
            if body.startswith("{"):
                continue  # application/json data block
            for bad in ("fetch(", "XMLHttpRequest", "WebSocket", "EventSource", "sendBeacon", "eval(", "Function(", "http://", "https://"):
                self.assertNotIn(bad, body)
        if expect_single_main:
            self.assertEqual(html_text.count("</main>"), 1)
            self.assertEqual(ins.main_close_count, 1)

    def test_all_eight_scenarios_render_offline_safe_with_visual_sections(self):
        for scenario in SCENARIOS:
            with self.subTest(scenario=scenario):
                root = self.parent / scenario
                vm = workspace(root, scenario)
                html = render_overview(vm)
                self._assert_offline_safe(html, expect_single_main=True)
                self.assertIn('data-lang="en"', html)
                self.assertIn('data-theme="light"', html)
                self.assertIn('data-lang-btn="zh"', html)
                self.assertIn('data-lang-btn="en"', html)
                self.assertIn('data-theme-toggle="1"', html)
                self.assertNotIn('class="wb-sidebar"', html)
                self.assertNotIn('id="improvement-overview"', html)
                self.assertNotIn('id="pseudomolecule-evolution"', html)
                self.assertEqual('id="inputs"' in html, scenario!='manual')
                self.assertEqual('id="alignment-q0"' in html, scenario!='manual')
                self.assertEqual('id="manual-refinement"' in html,scenario=='manual')
                self.assertEqual('id="auto-refinement"' in html, bool(vm['refinement_summary']['tools']))
                self.assertNotIn('id="result-files"', html)
                self.assertNotIn('id="diagnostics-fold"', html)
                self.assertNotIn('id="ws-tree"', html)
                self.assertNotIn('data-tree-action="expand"', html)
                self.assertNotIn(PRIVATE, html)
                if scenario == "success":
                    self.assertIn('id="auto-gap-inspector"', html)
                    self.assertNotIn('class="gap-job-chip', html)
                # Ensure top-level directory tree nodes start collapsed (not <details class="tree-node" open>)
                self.assertNotRegex(html, r'<details class="tree-node[^"]*"\s+open\b')

    def test_input_and_assignment_cards_are_first_and_preserve_complete_membership(self):
        from report_lgz_data import assignment_groups
        from render_path_story import assignment_card
        root = self.parent / "story"
        vm = workspace(root, "success")
        model = vm["lgz_summary"]["assignment"]
        self.assertEqual(model["min_coverage_percent"], 12.5)
        self.assertEqual([group["chr"] for group in model["groups"]], ["chr1", "chr2"])
        html = render_overview(vm)
        self.assertLess(html.index('id="inputs"'), html.index('id="chr-groups"'))
        self.assertLess(html.index('id="chr-groups"'), html.index('id="auto-refinement"'))
        self.assertIn('id="assembly-overview"', html)
        self.assertLess(html.index('id="assembly-overview"'), html.index('id="inputs"'))
        self.assertIn('id="ov-stage-data"', html)
        self.assertIn('class="ov-track-frame" data-zoom-frame="1"', html)
        self.assertIn('<details class="ov-chr-row"', html)
        self.assertIn('aria-label="Gap trajectory"', html)
        self.assertIn('aria-label="Contig continuity"', html)
        self.assertIn('aria-label="Completeness gauges"', html)
        self.assertIn('aria-label="Chromosome coverage"', html)
        self.assertIn('--text-card:15px', html)
        self.assertIn('--svg-label:9.5px', html)
        # Verify clickable runtime detail modal renders duration, timeline and peak RSS charts when present
        vm["lgz_summary"]["timing"] = {
            "peak_rss_mb": 2048.0,
            "units": [
                {"unit": "ref:A", "stage": "alignment", "status": "success", "execution": "computed",
                 "elapsed_seconds": 42.0, "peak_rss_mb": 1024.0,
                 "started_at": "2026-11-26T10:00:00+08:00", "ended_at": "2026-11-26T10:00:42+08:00"},
                {"unit": "refinement", "stage": "refinement", "status": "success", "execution": "computed",
                 "elapsed_seconds": 120.0, "peak_rss_mb": 2048.0,
                 "started_at": "2026-11-26T10:00:42+08:00", "ended_at": "2026-11-26T10:02:42+08:00"},
            ],
        }
        vm["refinement_summary"]["tools"][0]["timing"] = {
            "elapsed_seconds": 75.0, "native_seconds": 70.0, "peak_rss_mb": 2048.0,
            "started_at": "2026-11-26T10:00:42+08:00", "ended_at": "2026-11-26T10:01:57+08:00",
        }
        vm["refinement_summary"]["tools"][1]["timing"] = {
            "elapsed_seconds": 40.0, "native_seconds": 36.0, "peak_rss_mb": 1024.0,
            "started_at": "2026-11-26T10:01:58+08:00", "ended_at": "2026-11-26T10:02:38+08:00",
        }
        vm["manual_summary"]["batches"] = [{
            "batch_sha256": "a" * 64, "report_status": "no_patch", "result_counts": {},
            "tool_timing": {"degap": {"elapsed_seconds": 30.0, "peak_rss_mb": 512.0}},
        }]
        html_rt = render_overview(vm)
        self._assert_offline_safe(html_rt, expect_single_main=True)
        self.assertIn('data-story-open="ov-runtime-modal"', html_rt)
        self.assertIn('<template id="ov-runtime-modal"', html_rt)
        self.assertIn('aria-label="Unit duration breakdown"', html_rt)
        self.assertIn('aria-label="Peak memory breakdown"', html_rt)
        self.assertIn('aria-label="Execution timeline"', html_rt)
        self.assertIn('refine:DEGAP', html_rt)
        self.assertIn('refine:TGS-GapCloser', html_rt)
        self.assertIn('manual:DEGAP', html_rt)
        self.assertIn('2.00 GB', html_rt)
        self.assertEqual(html.count('id="inputs"'), 1)
        self.assertIn("12.5%", html)
        def row(ds, ctg, chrom):
            return dict(dataset_name=ds, seq_name=ctg, assigned_chr_name=chrom)
        rows = [row("A", f"ctg{i}", "chr1") for i in range(202)]
        rows.extend([row("A", "ctg201", "chr2"), row("B", "ctg201", "chr1"), row("B", "<unsafe>", "chr2")])
        groups = assignment_groups(dict(rows=rows, available=True), ["chr2", "chr1", "empty"])
        self.assertEqual([g["member_count"] for g in groups], [2, 203, 0])
        page = assignment_card({"groups": groups})
        self.assertEqual(page.count('class="member multi"'), 2)
        self.assertIn('for="multi-members-only"', page)
        self.assertIn("max-height:min(500px,60vh);overflow-y:auto", page)
        self.assertIn("position:sticky;top:0", page)
        self.assertIn("&lt;unsafe&gt;", page)
        self.assertIn("本次阈值未记录", page)
        self.assertNotIn("<unsafe>", page)
        for table in ({"available": False}, {"available": True, "rows": rows, "preview_only": True},
                      {"available": True, "rows": [], "row_count": 1}):
            self.assertIsNone(assignment_groups(table, ["chr1"]))

    def test_first_repair_keeps_unchanged_chr_and_multiple_local_events_in_one_modal(self):
        from copy import deepcopy
        from render_repair_story import repair_card, DIALOG
        from render_refinement_report import workbench_page
        from report_repair_story import repair_stage
        h0, h1 = "a" * 64, "b" * 64
        def record(sha, size):
            return {"sha256":sha,"sequences":[{"sequence":"chr1","length_bp":size},{"sequence":"chr2","length_bp":50}]}
        def edit(eid, start):
            return {"event_id":eid,"stage":"step1","chr":"chr1","status":"accepted","action":"patch","reason":"selected",
                    "q_before":{"version":"q0","sha256":h0,"start":start,"end":start+9},
                    "q_after":{"version":"q1","sha256":h1,"start":start,"end":start+9},
                    "source":{"dataset":"A","contig":"ctg<1>","start":11,"end":20,"orientation":"-"}}
        facts = {"result":{"stage":"step1","q_input_version":"q0","q_output_version":"q1","q_input_sha256":h0,"q_output_sha256":h1,
                           "events":[edit("first",20),edit("later",50)]},
                 "sequence_versions":{"q0":record(h0,100),"q1":record(h1,100)}}
        scene = repair_stage(facts)
        self.assertEqual([len(row["events"]) for row in scene], [2,0])
        page = workbench_page("报告", "Report", repair_card({"inputs":{"assemblies":[]},"step1_scene":scene}) + DIALOG)
        self._assert_offline_safe(page, expect_single_main=True)
        self.assertEqual(page.count('<dialog id="path-event-dialog"'), 1)
        self.assertEqual(page.count('<template id="step1-inspect-'), 2)
        self.assertIn("未改动", page)
        self.assertIn("ctg&lt;1&gt;", page)
        self.assertNotIn("<polygon", page)  # no recorded anchors
        incomplete = deepcopy(facts)
        incomplete["result"]["report_array_counts"] = {"events":3}
        self.assertIsNone(repair_stage(incomplete))
        foreign = deepcopy(facts)
        foreign["result"]["events"][1]["q_before"]["sha256"] = h1
        with self.assertRaisesRegex(ValueError, "coordinate space"):
            repair_stage(foreign)

        # Verify Step 1 fixer events without donor source (simple_gap / delete) render rich dual-track context
        fixer_facts = {
            "result": {
                "stage": "step1",
                "q_input_version": "q0",
                "q_output_version": "q1",
                "q_input_sha256": h0,
                "q_output_sha256": h1,
                "events": [
                    {
                        "event_id": "ev-gap",
                        "stage": "step1",
                        "chr": "chr1",
                        "status": "accepted",
                        "action": "replace",
                        "reason": "simple_gap",
                        "q_before": {"version": "q0", "sha256": h0, "start": 20001, "end": 33930},
                        "q_after": {"version": "q1", "sha256": h1, "start": 20001, "end": 20100},
                        "source": None,
                        "edit": {"operation": "replace_interval", "replacement_kind": "gap", "replacement_length": 100},
                        "classification": {"error_type": "type1", "error_subtype": "simple_gap", "confidence_score": 0.72},
                    },
                    {
                        "event_id": "ev-del",
                        "stage": "step1",
                        "chr": "chr1",
                        "status": "accepted",
                        "action": "delete",
                        "reason": "reference_overlap",
                        "q_before": {"version": "q0", "sha256": h0, "start": 40001, "end": 45415},
                        "q_after": {"version": "q1", "sha256": h1, "start": 26171, "end": 26170},
                        "source": None,
                        "edit": {"operation": "replace_interval", "replacement_kind": "none", "replacement_length": 0},
                        "junction": {
                            "direct_overlap_bp": 5415,
                            "left_source": {"dataset": "hifiasm", "contig": "ptg1", "orientation": "+"},
                            "right_source": {"dataset": "verkko", "contig": "utig2", "orientation": "+"},
                            "support_sequence_inserted": False,
                        },
                    },
                ],
            },
            "sequence_versions": {"q0": record(h0, 60000), "q1": record(h1, 40755)},
        }
        fixer_scene = repair_stage(fixer_facts)
        q0_parts = [
            {"kind": "source", "dataset": "hifiasm", "name": "ptg1", "start": 0, "end": 26840},
            {"kind": "gap", "start": 26840, "end": 26940},
            {"kind": "source", "dataset": "verkko", "name": "utig2", "start": 26940, "end": 60000},
        ]
        q1_parts = [
            {"kind": "source", "dataset": "hifiasm", "name": "ptg1", "start": 0, "end": 20000},
            {"kind": "gap", "start": 20000, "end": 20100},
            {"kind": "source", "dataset": "verkko", "name": "utig2", "start": 20100, "end": 40755},
        ]
        fixer_page = workbench_page(
            "报告",
            "Report",
            repair_card({
                "inputs": {"assemblies": [{"name": "hifiasm"}, {"name": "verkko"}]},
                "step1_scene": fixer_scene,
                "q0_scene": [{"chr": "chr1", "length_bp": 60000, "parts": q0_parts}],
                "q0_scene_sha256": h0,
                "stage_paths": {"q1": {"sha256": h1, "tracks": [{"chr": "chr1", "length_bp": 40755, "parts": q1_parts}]}},
            }) + DIALOG,
        )
        self._assert_offline_safe(fixer_page, expect_single_main=True)
        self.assertIn("Before and after local repair context", fixer_page)
        self.assertIn("Δ -13,830 bp", fixer_page)
        self.assertIn("hifiasm/ptg1 裁剪 6,840 bp", fixer_page)
        self.assertIn("两侧命中在原路径上隔开", fixer_page)
        self.assertIn("重叠去重", fixer_page)
        self.assertIn("5,415 bp", fixer_page)

    def test_structural_outcomes_do_not_invent_inserted_patches(self):
        from report_structural_story import _detail
        from render_repair_story import structural_detail
        base = {"event_id":"e","action":"replace","reason":"supported","q_before":{"start":1,"end":100},"status":"accepted"}
        overlap = _detail({**base,"junction":{"direct_overlap_bp":19542,"support_sequence_inserted":False,
                        "left_source":{"contig":"a"},"right_source":{"contig":"b"}}},{})
        gap = _detail({**base,"edit":{"replacement_kind":"gap","replacement_length":100},
                            "source":{"dataset":"guide","contig":"not-an-insert"}},{})
        self.assertNotIn("source",gap);self.assertIn("100 bp N",structural_detail(gap))
        self.assertIn("19,542 bp",structural_detail(overlap)); self.assertNotIn("source",overlap)
        protected = _detail({**base,"action":"filter_component","status":"rejected","edit":{"operation":"retain_components",
            "kept_intervals":[[1,600]],"removed_intervals":[[1,50]],"q0_protection":{"retained_components":[[300,400]]}}},{})
        page=structural_detail(protected); self.assertIn("受保护",page);self.assertIn("未采用移除",page)
        self.assertEqual(protected["protected"],[[299,400]])

        # Megabase guide anchor must be clamped to a readable local window rather than crushing a 16 kb target into ~5 px
        from render_repair_story import _zoom
        mb_guide = _zoom(
            {
                "before": [109584, 126075],
                "anchors": [
                    {"q": [6679, 109584], "source": [28067, 131036], "strand": "+"},
                    {"q": [126075, 2440414], "source": [150223, 2465378], "strand": "+"},
                ],
                "source": {"start": 28067, "end": 2465378, "strand": "+"},
            },
            top_label="q1",
            bottom_label="Guide",
            is_guide=True,
        )
        self.assertIn("局部聚焦", mb_guide)
        self.assertIn("full 2,440,414", mb_guide)
        m_patch = re.search(r'<rect x="[0-9.]+" y="28" width="([0-9.]+)" height="18" rx="3" fill="var\(--gen-patch\)" fill-opacity="\.13"', mb_guide)
        self.assertIsNotNone(m_patch)
        self.assertGreater(float(m_patch.group(1)), 80.0)

        # Superseded reason prefix + anchorless Step 2 refill schematic
        superseded_gap = {**gap, "reason": "corrected_then_refilled_by:event-04df4942c0d22da538c5e799"}
        sup_html = structural_detail(superseded_gap, 1, 2)
        self.assertIn("步骤 1：边界裁剪留 100 N", sup_html)
        self.assertNotIn("event-04df4942c0d22da538c5e799", sup_html.split('<details class="story-more', 1)[0])
        refill_no_anchors = _detail(
            {
                **base,
                "action": "refill",
                "reason": "accepted_by_global_interval_arbitration",
                "q_before": {"start": 109585, "end": 109684},
                "edit": {"replacement_kind": "source"},
                "source": {"dataset": "hifiasm", "contig": "ptg000017l", "start": 112262, "end": 129106, "orientation": "+"},
                "junction": {
                    "left_source": {"dataset": "verkko", "contig": "utig1", "orientation": "+"},
                    "right_source": {"dataset": "verkko", "contig": "utig2", "orientation": "+"},
                },
            },
            {},
        )
        refill_html = structural_detail(refill_no_anchors, 2, 2)
        self.assertIn("结构示意（快照未附逐条比对）", refill_html)
        self.assertIn("hifiasm/ptg000017l (+)", refill_html)
        self.assertIn("utig1 ↔ utig2", refill_html)
        self.assertNotIn("<polygon", refill_html)

    def test_terminal_view_does_not_conflate_failed_hits_missing_or_empty_paf(self):
        import hashlib, json
        from report_terminal_story import _alignments
        from render_terminal_story import _inspection
        from workspace_layout import WorkspaceLayout
        layout=WorkspaceLayout.detect(self.parent)
        file=self.parent/"candidate.paf"
        row={"candidate_id":"test","source_dataset":"A","source_contig":"ctg","chr":"Chr1","terminal":"3prime",
             "extract_source_start":"1","extract_source_end":"5000"}
        ev={"target_chr":"Chr1","source_dataset":"A","source_contig":"ctg","coordinate_system":"paf_0_based_half_open",
            "raw_artifact_relpath":"candidate.paf","parameters_json":json.dumps({"min_identity":.99,"min_overlap":3000,"min_mapq":20})}
        def measure(paf):
            file.write_bytes(paf);sha=hashlib.sha256(paf).hexdigest();ev["raw_artifact_sha256"]=sha
            return _alignments(layout,{"candidate.paf":sha},row,ev,15000,{"alignment_query_window":5000})
        c={"status":"rejected","id":"test","name":"ctg","dataset":"A","strand":"+","source":[0,5000],"signals":[],"event":None,
           "reason":"no_high_stringency_terminal_overlap"}
        end={"count":1,"state":"unresolved","q2_signals":[],"q3_signals":[],"window":[13000,15000],"selected":None,"candidates":[c]}
        c["alignment"]=measure(b"test\t5000\t0\t2400\t+\tChr1__3prime__q2\t5000\t100\t2500\t2400\t2400\t60\n"
                               b"test\t5000\t0\t4000\t+\tChr1__3prime__q2\t5000\t0\t4000\t4000\t4000\t10\n")
        self.assertEqual([x["failed"] for x in c["alignment"]["hits"]],[["overlap"],["mapq"]]);self.assertEqual(c["alignment"]["hits"][0]["q2"],[10100,12500])
        html=_inspection(end,"3prime",15000)
        self.assertIn("2,400 bp &lt; 3,000 bp",html);self.assertIn("MAPQ 10 &lt; 20",html)
        c["alignment"]=measure(b"");self.assertIn("已核对的 PAF 无匹配记录",_inspection(end,"3prime",15000))
        c["alignment"]=None;self.assertNotIn("PAF 无匹配记录",_inspection(end,"3prime",15000))
        self.assertIn("本次未记录",_inspection(None,"3prime",15000))
        present={**end,"state":"already_present","count":0,"candidates":[],"q2_signals":[[14700,15000]]}
        view=_inspection(
            present,
            "3prime",
            15000,
            parts=[{"kind": "source", "dataset": "verkko", "name": "utig4-99", "start": 0, "end": 15000}],
            colors={"verkko": "var(--ds-0)"},
            tel_rules=[{"motif": "CCCTAAA", "min_repeat": 40}],
        )
        self.assertIn("原已具备端粒",view);self.assertNotIn("候选 PAF",view);self.assertNotIn("<polygon",view)
        self.assertIn("Terminal chromosome context", view)
        self.assertIn("verkko / utig4-99", view)
        self.assertIn("CCCTAAA (≥40× 连续重复)", view)

        scattered={
            **end,
            "state": "unresolved",
            "count": 0,
            "candidates": [],
            "window": [0, 2000],
            "motif_profile": {
                "window": [0, 5000],
                "bin_bp": 1000,
                "forward": [0, 0, 0, 0, 0],
                "reverse": [1, 2, 2, 1, 3],
                "forward_label": "TTTAGGG",
                "reverse_label": "CCCTAAA",
            },
        }
        s_view = _inspection(scattered, "5prime", 15000)
        self.assertIn("9 次零散基序匹配", s_view)
        self.assertNotIn("<polygon", s_view)

    def test_large_scenario_stays_bounded_and_preserves_full_chromosome_heatmap(self):
        root = self.parent / "large"
        vm = workspace(root, "large")
        html = render_overview(vm)
        self._assert_offline_safe(html, expect_single_main=True)
        # All 336 loci, not a table/sample of 200; one shared inspector.
        data = json.loads(re.search(r'<script type="application/json" id="auto-gap-data">(.*?)</script>', html).group(1))
        self.assertEqual(sum(len(c[2]) for c in data['chr']), 336)
        self.assertEqual(data['chr'][-1][0], 'chr21')
        self.assertEqual(html.count('id="auto-gap-inspector"'), 1)
        self.assertIn("Flanking LGZ contigs", html)
        self.assertIn("Admission verification", html)
        self.assertIn("3-track view: LGZ baseline", html)
        self.assertNotIn('data-states="', html)
        self.assertLess(len(html.encode("utf-8")), 350_000)

        # Verify partial gap outcomes retain incomplete flag and residual N count in auto-gap-data
        from render_gap_story import gap_card
        partial_vm = {
            "lgz_summary": {
                "chromosomes": [{"chromosome": "chr1", "length_bp": 50000}],
                "inputs": {"assemblies": [{"name": "hifiasm"}, {"name": "verkko"}]},
                "stage_paths": {
                    "q3": {
                        "tracks": [
                            {
                                "chr": "chr1",
                                "length_bp": 50000,
                                "parts": [
                                    {"kind": "source", "dataset": "hifiasm", "name": "ptg1", "start": 0, "end": 20000},
                                    {"kind": "gap", "start": 20000, "end": 20100},
                                    {"kind": "source", "dataset": "verkko", "name": "utig2", "start": 20100, "end": 50000},
                                ],
                            }
                        ]
                    }
                },
            },
            "refinement_summary": {
                "gap_matrix": {"total_gap_count": 1},
                "original_loci": [{"gap_id": "g1", "chromosome": "chr1", "start": 20000, "end": 20100}],
                "tools": [
                    {
                        "tool": "tgsgapcloser",
                        "status": "published",
                        "publication_verified": True,
                        "gap_decisions": {
                            "g1": {
                                "state": "partial",
                                "edits": [],
                                "candidates": [{"before": [19950, 20150], "reason": "incomplete_gap_kept_original", "gap_ids": ["g1"], "source": None}],
                                "incomplete": True,
                                "residual_n_bp": 42,
                            }
                        },
                    }
                ],
            },
        }
        p_html = gap_card(partial_vm)
        p_data = json.loads(re.search(r'<script type="application/json" id="auto-gap-data">(.*?)</script>', p_html).group(1))
        self.assertEqual(p_data["ctgs"], [["hifiasm/ptg1", 0], ["verkko/utig2", 1]])
        gap_entry = p_data["chr"][0][2][0]
        self.assertEqual(gap_entry[4], [0, 1])
        self.assertEqual(gap_entry[3][0][0], "retained")
        self.assertTrue(gap_entry[3][0][3])
        self.assertEqual(gap_entry[3][0][4], 42)

    def test_detached_regeneration_all_pages_pass_security_boundary(self):
        root = self.parent / "success"
        workspace(root, "success")
        out = self.parent / "detached_report"
        regenerate(root, out)
        overview_html = (out / "report.html").read_text(encoding="utf-8")
        self._assert_offline_safe(overview_html, expect_single_main=True)
        self.assertIn("Workspace-relative path", overview_html)
        self.assertIn("data-copy=", overview_html)
        self.assertNotIn("compact_refinement.py", overview_html)
        self.assertNotIn("../07_delivery", overview_html)
        for html_file in out.rglob("*.html"):
            if "native_visualization" in html_file.parts:
                continue
            text = html_file.read_text(encoding="utf-8")
            self.assertNotIn(PRIVATE, text)
            self._assert_offline_safe(text)

    def test_xss_escaping_in_overview_workspace_name_and_reasons(self):
        root = self.parent / "partial"
        vm = workspace(root, "partial")
        payload = '<script>alert(1)</script><img src=x onerror=alert(2)>'
        vm["meta"]["workspace_name"] = payload
        vm["refinement_summary"]["tools"][1]["reason"] = payload
        html = render_overview(vm)
        self._assert_offline_safe(html, expect_single_main=True)
        self.assertNotIn(payload, html)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", html)

    def test_detached_regeneration_redacts_legacy_native_visualization_read_paths(self):
        root = self.parent / "legacy_nv"
        workspace(root, "success")
        site = root / "06_report/02_refinement/01_degap"
        nv_page = site / "native_visualization/pages/Global.report.html"
        nv_page.parent.mkdir(parents=True, exist_ok=True)
        nv_page.write_text(f'{{"hifi":[{{"path":"{PRIVATE}"}}]}}', encoding="utf-8")
        nv_manifest = site / "native_visualization/manifest.json"
        nv_manifest.write_text(json.dumps({"schema": "cgat.native-report-view", "files": {}}), encoding="utf-8")
        # Re-seal synthetic tool manifest and publication journal for this test workspace
        import hashlib
        manifest = json.loads((site / "manifest.json").read_text())
        for rel in ("native_visualization/pages/Global.report.html", "native_visualization/manifest.json"):
            manifest["files"][rel] = hashlib.sha256((site / rel).read_bytes()).hexdigest()
        (site / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        new_msha = hashlib.sha256((site / "manifest.json").read_bytes()).hexdigest()
        tx = "3" * 32
        jpath = root / f".runtime/refinement/publications/{tx}/journal.json"
        jdata = json.loads(jpath.read_text())
        jdata["areas"]["report"]["new"]["files"]["manifest.json"] = new_msha
        jpath.write_text(json.dumps(jdata), encoding="utf-8")
        pptr = root / ".runtime/refinement/publication/degap.json"
        pdata = json.loads(pptr.read_text())
        pdata["journal_sha256"] = hashlib.sha256(jpath.read_bytes()).hexdigest()
        pptr.write_text(json.dumps(pdata), encoding="utf-8")
        out = self.parent / "legacy_nv_out"
        regenerate(root, out)
        exported_nv = (out / "02_refinement/01_degap/native_visualization/pages/Global.report.html").read_text(encoding="utf-8")
        self.assertNotIn(PRIVATE, exported_nv)
        self.assertIn("[private reads]", exported_nv)
        detached_nv_manifest = json.loads((out / "02_refinement/01_degap/native_visualization/manifest.json").read_text())
        self.assertEqual(detached_nv_manifest["schema"], "cgat.detached-native-report-view.v1")
        self.assertTrue(detached_nv_manifest["private_reads_redacted"])

    def test_gapfiller_and_telseeker_dual_entry_symmetry_and_regeneration(self):
        import hashlib

        root = self.parent / "tel_sym"
        workspace(root, "success")
        # Add native global view to degap so DEGAP (GapFiller) 报告 ↗ is rendered in 07
        site = root / "06_report/02_refinement/01_degap"
        w_rel = "native_visualization/view-" + ("a" * 20) + ".html"
        d_rel = "native_visualization/pages/Global.report.html"
        for rel in (w_rel, d_rel):
            p = site / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text("<!doctype html><html><head><meta http-equiv=\"Content-Security-Policy\" content=\"default-src 'none'\"></head><body>ok</body></html>", encoding="utf-8")
        summary = json.loads((site / "summary.json").read_text(encoding="utf-8"))
        summary["native_visualization"] = {
            "status": "available",
            "views": [{"name": "Global.report.html", "wrapper_path": w_rel, "display_path": d_rel, "sources": []}],
        }
        (site / "summary.json").write_text(json.dumps(summary), encoding="utf-8")
        manifest = json.loads((site / "manifest.json").read_text(encoding="utf-8"))
        for rel in ("summary.json", w_rel, d_rel):
            manifest["files"][rel] = hashlib.sha256((site / rel).read_bytes()).hexdigest()
        (site / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        new_msha = hashlib.sha256((site / "manifest.json").read_bytes()).hexdigest()
        jpath = root / f".runtime/refinement/publications/{'3' * 32}/journal.json"
        jdata = json.loads(jpath.read_text(encoding="utf-8"))
        jdata["areas"]["report"]["new"]["files"]["manifest.json"] = new_msha
        for rel in ("summary.json", w_rel, d_rel):
            jdata["areas"]["report"]["new"]["files"][rel] = manifest["files"][rel]
        jpath.write_text(json.dumps(jdata), encoding="utf-8")
        pptr = root / ".runtime/refinement/publication/degap.json"
        pdata = json.loads(pptr.read_text(encoding="utf-8"))
        pdata["journal_sha256"] = hashlib.sha256(jpath.read_bytes()).hexdigest()
        pptr.write_text(json.dumps(pdata), encoding="utf-8")
        for bpath in (root / ".runtime/refinement/batches").glob("*.json"):
            bdata = json.loads(bpath.read_text(encoding="utf-8"))
            deg_rec = (bdata.get("tools") or {}).get("degap")
            if isinstance(deg_rec, dict) and isinstance(deg_rec.get("report"), dict):
                deg_rec["report"]["manifest_sha256"] = new_msha
                bpath.write_text(json.dumps(bdata), encoding="utf-8")
                new_bsha = hashlib.sha256(bpath.read_bytes()).hexdigest()
                for cpath in (root / ".runtime/refinement/completions").glob("*.json"):
                    cdata = json.loads(cpath.read_text(encoding="utf-8"))
                    if cdata.get("batch_id") == bdata.get("batch_id"):
                        cdata["batch_sha256"] = new_bsha
                        cpath.write_text(json.dumps(cdata), encoding="utf-8")

        # Add 04_telomere batch with legacy unstyled HTML to verify regenerate() refreshes it
        tbatch = "9" * 32
        tdir = root / "06_report/04_telomere" / tbatch
        (tdir / "degap").mkdir(parents=True)
        comp = {
            "schema": "cgat.telomere-comparison",
            "schema_version": 1,
            "policy_id": "default",
            "batch": tbatch,
            "parent": {"parent_id": "lgz", "assembly_sha256": "1" * 64, "note": PRIVATE},
            "census": {
                "before": {"chr1.L": {"present": False, "window_start": 0, "window_end": 2000, "matched_rule_ids": []}},
                "q3_status": {"chr1.L": "missing"},
                "targets": ["chr1.L"],
                "counts": {"CCCTAAA": 2},
                "skip": None,
            },
            "denominator": 1,
            "motif_votes": {"CCCTAAA": 2},
            "attempted": 1,
            "tools": {"degap": {"status": "published", "new_positive": 1, "final_positive": 1, "accepted_bp": 2500}},
            "accepted_by_end": {"chr1.L": ["degap"]},
            "server_default_by_end": {"chr1.L": "degap"},
            "ends": [
                {
                    "batch": tbatch, "parent_id": "lgz", "parent_sha256": "1" * 64,
                    "tool": "degap", "chrom": "chr1", "side": "L", "q3_status": "missing",
                    "parent_present": False, "target": True, "native_status": "extended",
                    "native_delta_bp": 2500, "accepted_delta_bp": 2500, "decision": "accepted",
                    "reason": "accepted", "support_tier": "multi_molecule", "distinct_molecules": 2,
                    "before_rule_ids": "", "after_rule_ids": "plant", "final_present": True, "evidence_id": "chr1.L",
                }
            ],
        }
        (tdir / "comparison.json").write_text(json.dumps(comp), encoding="utf-8")
        (tdir / "telomere_comparison.tsv").write_text(f"note\t{PRIVATE}\n", encoding="utf-8")
        (tdir / "report.html").write_text("<html>legacy bare table</html>", encoding="utf-8")
        (tdir / "degap/report.html").write_text("<html>legacy degap bare table</html>", encoding="utf-8")
        ov_path = root / "06_report/report.html"
        ov_text = ov_path.read_text(encoding="utf-8")
        legacy_tel = (
            "<!-- CGAT:TELOMERE_SECTION:START -->\n"
            f'<section><h2>Telomere refinement / 端粒优化</h2><a href="04_telomere/{tbatch}/report.html">Comparison / 比较</a></section>\n'
            "<!-- CGAT:TELOMERE_SECTION:END -->\n"
        )
        ov_path.write_text(ov_text.replace("</main>", legacy_tel + "</main>"), encoding="utf-8")

        out = self.parent / "tel_sym_out"
        regenerate(root, out)
        overview_html = (out / "report.html").read_text(encoding="utf-8")
        self._assert_offline_safe(overview_html, expect_single_main=True)
        self.assertIn("DEGAP (GapFiller) 报告 ↗", overview_html)
        self.assertIn("DEGAP (TelSeeker) 报告 ↗", overview_html)
        self.assertIn('id="telomere-refinement"', overview_html)

        degap_tel_html = (out / f"04_telomere/{tbatch}/degap/report.html").read_text(encoding="utf-8")
        cmp_tel_html = (out / f"04_telomere/{tbatch}/report.html").read_text(encoding="utf-8")
        self._assert_offline_safe(degap_tel_html)
        self._assert_offline_safe(cmp_tel_html)
        self.assertIn("DEGAP (TelSeeker) 报告", degap_tel_html)
        self.assertIn("端粒精修对比报告", cmp_tel_html)
        self.assertNotIn(PRIVATE, degap_tel_html)
        self.assertNotIn(PRIVATE, (out / f"04_telomere/{tbatch}/telomere_comparison.tsv").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
