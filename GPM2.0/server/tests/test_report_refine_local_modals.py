"""Tests for upgraded 07a Gap Refinement and 07b Telomere Refinement local evidence modals."""
from __future__ import annotations

from html.parser import HTMLParser
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
import unittest

TOOLS = Path(__file__).resolve().parents[1] / "tools"
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

from render_gap_story import gap_card
from render_refinement_report import workbench_page
from render_repair_story import DIALOG
from report_gap_story import gap_evidence
from telomere_report import extract_batch, overlay, strip_block


class _StrictCSPParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.anchors = []
        self.buttons = []
        self.scripts = []
        self.inline_handlers = []
        self._in_script = False
        self._buf = []

    def handle_starttag(self, tag, attrs):
        vals = dict(attrs)
        for k in vals:
            if k.lower().startswith("on"):
                self.inline_handlers.append((tag, k))
        if tag == "a":
            self.anchors.append(vals)
        elif tag == "button":
            self.buttons.append(vals)
        elif tag == "script":
            if "src" in vals:
                raise AssertionError("external script tag forbidden")
            if vals.get("data-cgat-ui") != "1" and vals.get("type") != "application/json":
                raise AssertionError(f"untrusted script tag: {vals}")
            self._in_script = True
            self._buf = []

    def handle_data(self, data):
        if self._in_script:
            self._buf.append(data)

    def handle_endtag(self, tag):
        if tag == "script" and self._in_script:
            self.scripts.append("".join(self._buf))
            self._in_script = False


def _sample_gap_vm(*, inject_non_degap_hrefs: bool = False):
    return {
        "lgz_summary": {
            "chromosomes": [{"chromosome": "chr1", "length_bp": 60000}],
            "inputs": {"assemblies": [{"name": "hifiasm"}, {"name": "verkko"}]},
            "stage_paths": {
                "q3": {
                    "tracks": [
                        {
                            "chr": "chr1",
                            "length_bp": 60000,
                            "parts": [
                                {"kind": "source", "dataset": "hifiasm", "name": "ptg1", "start": 0, "end": 20000},
                                {"kind": "gap", "start": 20000, "end": 20200},
                                {"kind": "source", "dataset": "verkko", "name": "utig2", "start": 20200, "end": 60000},
                            ],
                        }
                    ]
                }
            },
        },
        "refinement_summary": {
            "gap_matrix": {"total_gap_count": 1},
            "original_loci": [{"gap_id": "gap-1", "chromosome": "chr1", "start": 20000, "end": 20200}],
            "tools": [
                {
                    "tool": "degap",
                    "status": "published",
                    "publication_verified": True,
                    "degap_global_href": "02_refinement/01_degap/native_visualization/pages/Global.report.html",
                    "degap_jobs_by_gap": {
                        "gap-1": [
                            {
                                "name": "gap1_job",
                                "href": "02_refinement/01_degap/native_visualization/pages/gap1_job.html",
                            }
                        ]
                    },
                    "gap_decisions": {
                        "gap-1": {
                            "state": "closed",
                            "edits": [
                                {
                                    "id": "degap-e1",
                                    "gap_ids": ["gap-1"],
                                    "before": [20000, 20200],
                                    "after": [20000, 20650],
                                    "source": {
                                        "dataset": "cgat_refinement_degap",
                                        "name": "cand1",
                                        "strand": "+",
                                        "span": [0, 650],
                                    },
                                    "native": [500, 1150],
                                    "anchors": [
                                        [[19500, 20000], [0, 500]],
                                        [[20200, 20700], [1150, 1650]],
                                    ],
                                    "method": "exact_anchors_gap_repair",
                                    "left_anchor_bp": 500,
                                    "right_anchor_bp": 500,
                                    "residual_n_bp": 0,
                                    "identity": 0.999,
                                    "support": 6,
                                    "confidence_tier": "multi_molecule",
                                }
                            ],
                            "candidates": [],
                            "incomplete": False,
                            "residual_n_bp": None,
                        }
                    },
                },
                {
                    "tool": "quartet",
                    "status": "published",
                    "publication_verified": True,
                    "degap_global_href": "02_refinement/04_quartet/report.html" if inject_non_degap_hrefs else None,
                    "degap_jobs_by_gap": (
                        {"gap-1": [{"name": "bad", "href": "02_refinement/04_quartet/job.html"}]}
                        if inject_non_degap_hrefs
                        else {}
                    ),
                    "gap_decisions": {
                        "gap-1": {
                            "state": "closed",
                            "edits": [
                                {
                                    "id": "quartet-ov1",
                                    "gap_ids": ["gap-1"],
                                    "before": [20000, 20320],
                                    "after": [20000, 20000],
                                    "source": None,
                                    "native": [300, 300],
                                    "anchors": [
                                        [[19700, 20000], [0, 300]],
                                        [[20200, 20500], [180, 480]],
                                    ],
                                    "method": "exact_anchors_overlap_closure",
                                    "left_anchor_bp": 300,
                                    "right_anchor_bp": 300,
                                    "right_trim_bp": 120,
                                    "overlap_trim_bp": 120,
                                    "residual_n_bp": 0,
                                }
                            ],
                            "candidates": [],
                            "incomplete": False,
                            "residual_n_bp": None,
                        }
                    },
                },
                {
                    "tool": "tgsgapcloser",
                    "status": "published",
                    "publication_verified": True,
                    "degap_global_href": "02_refinement/03_tgs/report.html" if inject_non_degap_hrefs else None,
                    "gap_decisions": {
                        "gap-1": {
                            "state": "retained",
                            "edits": [],
                            "candidates": [
                                {
                                    "before": [19950, 20250],
                                    "source": None,
                                    "reason": "incomplete_gap_kept_original",
                                    "gap_ids": ["gap-1"],
                                    "residual_n_bp": 42,
                                }
                            ],
                            "incomplete": True,
                            "residual_n_bp": 42,
                        }
                    },
                },
                {
                    "tool": "lrgapcloser",
                    "status": "published",
                    "publication_verified": True,
                    "degap_global_href": "02_refinement/02_lr/report.html" if inject_non_degap_hrefs else None,
                    "gap_decisions": {
                        "gap-1": {
                            "state": "retained",
                            "edits": [],
                            "candidates": [],
                            "incomplete": False,
                            "residual_n_bp": None,
                        }
                    },
                },
            ],
        },
    }


def _sample_tel_comp(batch: str, *, include_degap: bool = True, xss_chrom: str | None = None):
    c1 = xss_chrom or "Chr01"
    tools = {}
    if include_degap:
        tools["degap"] = {"status": "published", "new_positive": 1, "final_positive": 2, "accepted_bp": 3400}
    tools["teloclip"] = {"status": "published", "new_positive": 0, "final_positive": 1, "accepted_bp": 0}
    tools["telocomp"] = {"status": "published", "new_positive": 0, "final_positive": 1, "accepted_bp": 0}

    ends = []
    if include_degap:
        ends.extend(
            [
                {
                    "tool": "degap",
                    "chrom": c1,
                    "side": "L",
                    "q3_status": "missing",
                    "parent_present": False,
                    "target": True,
                    "native_status": "extended",
                    "native_delta_bp": 3400,
                    "accepted_delta_bp": 3400,
                    "decision": "accepted",
                    "reason": "accepted",
                    "support_tier": "multi_molecule",
                    "distinct_molecules": 4,
                    "before_rule_ids": "",
                    "after_rule_ids": "plant",
                    "final_present": True,
                    "evidence_id": f"{c1}.L",
                },
                {
                    "tool": "degap",
                    "chrom": c1,
                    "side": "R",
                    "q3_status": "already_present",
                    "parent_present": True,
                    "target": False,
                    "native_status": "extended",
                    "native_delta_bp": 0,
                    "accepted_delta_bp": 0,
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
        )
    ends.extend(
        [
            {
                "tool": "teloclip",
                "chrom": c1,
                "side": "L",
                "q3_status": "missing",
                "parent_present": False,
                "target": True,
                "native_status": "extended",
                "native_delta_bp": 1800,
                "accepted_delta_bp": 0,
                "decision": "rejected",
                "reason": "anchor_mismatch",
                "support_tier": "single_molecule_best",
                "distinct_molecules": 1,
                "before_rule_ids": "",
                "after_rule_ids": "",
                "final_present": False,
                "evidence_id": f"{c1}.L",
            },
            {
                "tool": "teloclip",
                "chrom": c1,
                "side": "R",
                "q3_status": "already_present",
                "parent_present": True,
                "target": False,
                "native_status": "extended",
                "native_delta_bp": 0,
                "accepted_delta_bp": 0,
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
                "tool": "telocomp",
                "chrom": c1,
                "side": "L",
                "q3_status": "missing",
                "parent_present": False,
                "target": True,
                "native_status": "no_connections",
                "native_delta_bp": None,
                "accepted_delta_bp": None,
                "decision": "no_connections",
                "reason": "no_connections",
                "support_tier": None,
                "distinct_molecules": None,
                "before_rule_ids": "",
                "after_rule_ids": "",
                "final_present": False,
                "evidence_id": None,
            },
            {
                "tool": "telocomp",
                "chrom": c1,
                "side": "R",
                "q3_status": "already_present",
                "parent_present": True,
                "target": False,
                "native_status": "no_connections",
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
    )

    return {
        "batch": batch,
        "denominator": 1,
        "parent": {"parent_id": "lgz", "assembly_sha256": "1" * 64},
        "motif_votes": {"CCCTAAA": 5},
        "census": {
            "before": {
                f"{c1}.L": {"present": False, "window_start": 0, "window_end": 2000, "matched_rule_ids": []},
                f"{c1}.R": {"present": True, "window_start": 48000, "window_end": 50000, "matched_rule_ids": ["plant"]},
            },
            "targets": [f"{c1}.L"],
        },
        "tools": tools,
        "ends": ends,
    }


def _assert_strict_csp(test: unittest.TestCase, html: str) -> _StrictCSPParser:
    parser = _StrictCSPParser()
    parser.feed(html)
    test.assertEqual(parser.inline_handlers, [])
    for script_body in parser.scripts:
        if script_body.startswith("{"):
            continue
        for bad in ("fetch(", "XMLHttpRequest", "eval(", "Function(", "http://", "https://"):
            test.assertNotIn(bad, script_body)
    return parser


class RefineLocalModalsTests(unittest.TestCase):
    def test_07a_gap_modal_scorecard_degap_only_links_and_legacy_snapshot_compat(self):
        vm = _sample_gap_vm(inject_non_degap_hrefs=True)
        html = gap_card(vm)
        parser = _assert_strict_csp(self, html)

        # Only DEGAP keeps external report links in HTML and embedded JSON payload.
        hrefs = [a.get("href", "") for a in parser.anchors]
        self.assertEqual(hrefs, ["02_refinement/01_degap/native_visualization/pages/Global.report.html"])
        self.assertNotIn("04_quartet", html)
        self.assertNotIn("03_tgs", html)
        self.assertNotIn("02_lr", html)

        data = json.loads(re.search(r'<script type="application/json" id="auto-gap-data">(.*?)</script>', html).group(1))
        tools_by_name = {t[0]: t for t in data["tools"]}
        self.assertIsNotNone(tools_by_name["DEGAP"][2])
        for non_degap in ("quarTeT", "TGS-GapCloser", "LR_Gapcloser"):
            self.assertIsNone(tools_by_name[non_degap][2])
        # Non-DEGAP tool attempts must have zero degap jobs
        attempts = data["chr"][0][2][0][3]
        for idx, tinfo in enumerate(data["tools"]):
            if tinfo[0] != "DEGAP" and len(attempts[idx]) > 5:
                self.assertEqual(attempts[idx][5], [])

        # Upgraded QC scorecard & 0 bp seamless / withheld markers present in script & CSS
        self.assertIn("gap-qc-card", html)
        self.assertIn("Admission QC Gate Scorecard", html)
        self.assertIn("0 bp (seamless)", html)
        self.assertIn("0 bp (无缝接合)", html)
        self.assertIn("Withheld candidate", html)
        self.assertIn("seamMark", html)

        # Minimal legacy snapshot without anchors/method/optional fields still renders cleanly
        legacy_vm = {
            "lgz_summary": {"chromosomes": [{"chromosome": "chr1", "length_bp": 10000}]},
            "refinement_summary": {
                "gap_matrix": {"total_gap_count": 1},
                "original_loci": [{"gap_id": "g1", "chromosome": "chr1", "start": 1000, "end": 1100}],
                "tools": [
                    {
                        "tool": "quartet",
                        "status": "published",
                        "publication_verified": True,
                        "gap_decisions": {
                            "g1": {
                                "state": "closed",
                                "edits": [],
                                "candidates": [],
                                "incomplete": False,
                                "residual_n_bp": None,
                            }
                        },
                    }
                ],
            },
        }
        legacy_html = gap_card(legacy_vm)
        legacy_parser = _assert_strict_csp(self, legacy_html)
        self.assertEqual(legacy_parser.anchors, [])
        self.assertIn('id="auto-gap-inspector"', legacy_html)

    def test_07a_report_gap_story_additive_candidate_fields(self):
        rows = [{"chromosome": "chr1", "gap_id": "g1", "start": 100, "end": 200, "tools": {"tgsgapcloser": "unfilled"}}]
        final = {"original_gaps": rows, "edits": []}
        withheld = {
            "reason": "incomplete_gap_kept_original",
            "method": "validated_native_trace",
            "gap_ids": ["g1"],
            "candidate_residual_n_bp": 35,
            "identity": 0.982,
            "support": 2,
            "edits": [{"edit_id": "c1", "baseline_interval": [90, 210], "replacement": None}],
        }
        prov = {
            "gap_outcomes": [
                {
                    **rows[0],
                    "status": "unfilled",
                    "reason": "incomplete_gap_kept_original",
                    "candidate_residual_n_bp": 35,
                    "candidate_count": 2,
                    "edit_ids": [],
                }
            ],
            "execution": {"withheld_candidates": [withheld]},
        }
        d = gap_evidence(rows, "tgsgapcloser", prov, final)["g1"]
        self.assertEqual(d["state"], "retained")
        self.assertEqual(d["candidate_count"], 2)
        self.assertEqual(d["candidates"][0]["residual_n_bp"], 35)
        self.assertEqual(d["candidates"][0]["method"], "validated_native_trace")
        self.assertAlmostEqual(d["candidates"][0]["identity"], 0.982)
        self.assertEqual(d["candidates"][0]["support"], 2)

    def test_07b_telomere_card_and_modal_strict_degap_only_links_and_contracts(self):
        batch = "a" * 32
        base_html = (
            "<main>"
            '<section class="panel path-story" id="auto-refinement">gap</section>'
            '<section class="panel path-story" id="final-path">final</section>'
            "</main>"
        )
        comp = _sample_tel_comp(batch, include_degap=True)
        out = overlay(base_html, batch, comp)
        parser = _assert_strict_csp(self, out)

        # Strict external link policy: ONLY DEGAP (TelSeeker) report link in HTML!
        hrefs = [a.get("href", "") for a in parser.anchors]
        self.assertEqual(hrefs, [f"04_telomere/{batch}/degap/report.html"])
        self.assertNotIn(f'href="04_telomere/{batch}/report.html"', out)
        self.assertNotIn(f'href="04_telomere/{batch}/teloclip/report.html"', out)
        self.assertNotIn(f'href="04_telomere/{batch}/telocomp/report.html"', out)

        # Tool switcher tabs, view switch, zoom frame, and 14px chromosome track end marks are in-page <button> controls
        tab_btns = [b for b in parser.buttons if "data-tel-tool-tab" in b]
        self.assertEqual([b["data-tel-tool-tab"] for b in tab_btns], ["degap", "teloclip", "telocomp"])
        view_btns = [b for b in parser.buttons if "data-tel-view" in b]
        self.assertEqual([b["data-tel-view"] for b in view_btns], ["track", "matrix"])
        self.assertIn('data-zoom-frame="1"', out)
        self.assertIn('class="tel-track"', out)
        self.assertIn('data-tel-rows', out)
        end_btns = [b for b in parser.buttons if b.get("data-story-open") == "auto-tel-inspector"]
        self.assertEqual(len(end_btns), 2)
        self.assertEqual({(b["data-tel-chr"], b["data-tel-side"]) for b in end_btns}, {("Chr01", "L"), ("Chr01", "R")})

        # Embedded modal payload has DEGAP href ONLY for degap, null for teloclip/telocomp
        data = json.loads(re.search(r'<script type="application/json" id="auto-tel-data">(.*?)</script>', out).group(1))
        tools_by_key = {t["key"]: t for t in data["tools"]}
        self.assertEqual(tools_by_key["degap"]["global_href"], f"04_telomere/{batch}/degap/report.html")
        self.assertIsNone(tools_by_key["teloclip"]["global_href"])
        self.assertIsNone(tools_by_key["telocomp"]["global_href"])
        by_tool_l = data["ends"]["Chr01.L"]["by_tool"]
        self.assertEqual(by_tool_l["degap"]["href"], f"04_telomere/{batch}/degap/report.html#end-Chr01.L")
        self.assertIsNone(by_tool_l["teloclip"]["href"])
        self.assertIsNone(by_tool_l["telocomp"]["href"])

        # extract_batch / overlay / strip_block contracts hold
        self.assertEqual(extract_batch(out), batch)
        self.assertEqual(overlay(out, batch, comp), out)
        self.assertEqual(strip_block(out), base_html)

        # Bilingual & theme token hygiene
        self.assertIn("t-zh", out)
        self.assertIn("t-en", out)
        for token in ("var(--surface-panel)", "var(--surface-subtle)", "var(--border-subtle)", "var(--tone-ok-bg)"):
            self.assertIn(token, out)

    def test_07b_non_degap_batch_and_comp_none_preserve_extract_batch_without_non_degap_links(self):
        batch = "b" * 32
        base_html = "<main><section id=\"final-path\"></section></main>"

        # Non-DEGAP batch (teloclip + telocomp only): ZERO external <a> links, extract_batch still succeeds!
        comp_no_degap = _sample_tel_comp(batch, include_degap=False)
        out_no_degap = overlay(base_html, batch, comp_no_degap)
        parser = _assert_strict_csp(self, out_no_degap)
        self.assertEqual(parser.anchors, [])
        self.assertEqual(extract_batch(out_no_degap), batch)
        self.assertEqual(strip_block(out_no_degap), base_html)

        # comp=None legacy fallback: ONLY DEGAP external link, NO comparison link, extract_batch intact!
        out_none = overlay(base_html, batch, None)
        parser_none = _assert_strict_csp(self, out_none)
        self.assertEqual([a.get("href") for a in parser_none.anchors], [f"04_telomere/{batch}/degap/report.html"])
        self.assertNotIn(f"04_telomere/{batch}/report.html", out_none)
        self.assertEqual(extract_batch(out_none), batch)

    def test_07b_embedded_json_escaping_blocks_script_breakout(self):
        batch = "c" * 32
        evil = "</script><img src=x onerror=alert(1)>&\u2028\u2029"
        comp = _sample_tel_comp(batch, include_degap=True, xss_chrom=evil)
        out = overlay("<main></main>", batch, comp)
        _assert_strict_csp(self, out)
        self.assertNotIn("</script><img", out)
        m = re.search(r'<script type="application/json" id="auto-tel-data">(.*?)</script>', out)
        self.assertIsNotNone(m)
        raw_json = m.group(1)
        self.assertNotIn("<", raw_json)
        self.assertNotIn(">", raw_json)
        self.assertNotIn("&", raw_json)
        self.assertNotIn("\u2028", raw_json)
        self.assertNotIn("\u2029", raw_json)
        parsed = json.loads(raw_json)
        self.assertEqual(parsed["chroms"], [evil])

    @unittest.skipUnless(shutil.which("node"), "node required for JS DOM verification")
    def test_node_dom_execution_for_07a_and_07b_local_modals(self):
        batch = "d" * 32
        gap_html = gap_card(_sample_gap_vm(inject_non_degap_hrefs=True))
        tel_html = overlay("<main></main>", batch, _sample_tel_comp(batch, include_degap=True))
        full_html = workbench_page("报告", "Report", gap_html + DIALOG)
        full_html = overlay(full_html, batch, _sample_tel_comp(batch, include_degap=True))

        gap_data = re.search(r'<script type="application/json" id="auto-gap-data">(.*?)</script>', gap_html).group(1)
        gap_script = re.search(r'<script data-cgat-ui="1" data-gap-story-ui="1">(.*?)</script>', gap_html, re.S).group(1)
        tel_data = re.search(r'<script type="application/json" id="auto-tel-data">(.*?)</script>', tel_html).group(1)
        tel_script = re.search(r'<script data-cgat-ui="1" data-tel-story-ui="1">(.*?)</script>', tel_html, re.S).group(1)
        self.assertIn('id="path-event-dialog"', full_html)

        harness = r"""
const payload = JSON.parse(process.argv[1]);

function makeEl(tag, ns=null) {
  const el = {
    tagName: tag.toUpperCase(),
    namespaceURI: ns || 'http://www.w3.org/1999/xhtml',
    attributes: {},
    style: {},
    dataset: {},
    children: [],
    listeners: {},
    _className: '',
    _text: '',
    hidden: false,
    type: '',
    href: '',
    target: '',
    rel: '',
    title: '',
    get className() { return this._className; },
    set className(v) { this._className = String(v || ''); },
    classList: {
      add(...cs) { const s = new Set(el._className.split(/\s+/).filter(Boolean)); cs.forEach(c => s.add(c)); el._className = [...s].join(' '); },
      remove(...cs) { const s = new Set(el._className.split(/\s+/).filter(Boolean)); cs.forEach(c => s.delete(c)); el._className = [...s].join(' '); },
      toggle(c, f) { const s = new Set(el._className.split(/\s+/).filter(Boolean)); const on = f === undefined ? !s.has(c) : !!f; if (on) s.add(c); else s.delete(c); el._className = [...s].join(' '); return on; },
    },
    get textContent() {
      if (this.children.length === 0) return this._text;
      return this._text + this.children.map(c => c.textContent).join('');
    },
    set textContent(v) { this.children = []; this._text = String(v ?? ''); },
    get childElementCount() { return this.children.filter(c => c.tagName !== '#TEXT').length; },
    append(...nodes) {
      for (const n of nodes) {
        if (typeof n === 'string') this.children.push({ tagName: '#TEXT', textContent: n, children: [] });
        else if (n) this.children.push(n);
      }
    },
    appendChild(n) { this.append(n); return n; },
    replaceChildren(...nodes) { this.children = []; this._text = ''; this.append(...nodes); },
    setAttribute(k, v) {
      const sv = String(v);
      this.attributes[k] = sv;
      if (k === 'class') this._className = sv;
      if (k === 'id') this.id = sv;
      if (k.startsWith('data-')) {
        const camel = k.slice(5).replace(/-([a-z])/g, (_, c) => c.toUpperCase());
        this.dataset[camel] = sv;
      }
    },
    getAttribute(k) { return this.attributes[k]; },
    hasAttribute(k) { return Object.prototype.hasOwnProperty.call(this.attributes, k); },
    addEventListener(type, fn) { (this.listeners[type] ||= []).push(fn); },
    click() { (this.listeners['click'] || []).forEach(fn => fn({ target: this })); },
    querySelector(sel) { return this.querySelectorAll(sel)[0] || null; },
    querySelectorAll(sel) {
      const out = [];
      const match = (n) => {
        if (!n || n.tagName === '#TEXT') return false;
        if (sel.startsWith('#')) return n.id === sel.slice(1);
        if (sel.startsWith('.')) return (n._className || '').split(/\s+/).includes(sel.slice(1));
        const m = sel.match(/^\[([^=\]]+)(?:="([^"]*)")?\]$/);
        if (m) {
          const [, attr, val] = m;
          const camel = attr.startsWith('data-') ? attr.slice(5).replace(/-([a-z])/g, (_, c) => c.toUpperCase()) : null;
          const actual = attr in n.attributes ? n.attributes[attr] : (camel && camel in n.dataset ? String(n.dataset[camel]) : undefined);
          return val === undefined ? actual !== undefined : actual === val;
        }
        return n.tagName.toLowerCase() === sel.toLowerCase();
      };
      const walk = (n) => {
        for (const c of n.children || []) {
          if (match(c)) out.push(c);
          walk(c);
        }
      };
      walk(this);
      return out;
    },
  };
  return el;
}

const byId = {};
const docListeners = {};
global.document = {
  documentElement: { dataset: { lang: 'en' } },
  createElement: (t) => makeEl(t),
  createElementNS: (ns, t) => makeEl(t, ns),
  createTextNode: (txt) => ({ tagName: '#TEXT', textContent: String(txt), children: [] }),
  getElementById: (id) => byId[id] || null,
  addEventListener: (t, fn) => { (docListeners[t] ||= []).push(fn); },
};

// --- 1. Test 07a auto-gap-story + auto-gap-inspector ---
const gapStory = makeEl('div'); gapStory.id = 'auto-gap-story';
const gTabs = makeEl('div'); gTabs.setAttribute('data-gap-tool-tabs', '');
const gRows = makeEl('div'); gRows.setAttribute('data-gap-rows', '');
const gMat = makeEl('div'); gMat.setAttribute('data-gap-panel', 'matrix');
const gTrk = makeEl('div'); gTrk.setAttribute('data-gap-panel', 'track');
gapStory.append(gTabs, gTrk, gMat); gTrk.append(gRows);
byId['auto-gap-story'] = gapStory;
const gapDataEl = makeEl('script'); gapDataEl.textContent = payload.gapData; byId['auto-gap-data'] = gapDataEl;
const gapSeed = makeEl('template'); gapSeed.content = { firstElementChild: makeEl('svg', 'svg-ns') }; byId['gap-svg-seed'] = gapSeed;

new Function(payload.gapScript)();

const gapPanel = makeEl('dialog');
const gTitle = makeEl('b'); gTitle.id = 'path-event-title';
const gInsp = makeEl('div'); gInsp.setAttribute('data-gap-inspector', '');
gapPanel.append(gTitle, gInsp);

const triggerGap = makeEl('button');
triggerGap.dataset.storyOpen = 'auto-gap-inspector';
triggerGap.dataset.gapChr = '0';
triggerGap.dataset.gapIndex = '0';
triggerGap.dataset.toolIndex = '0';
triggerGap.attributes['data-tool-index'] = '0';

(docListeners['cgat-story-open'] || []).forEach(fn => fn({ target: gapPanel, detail: { button: triggerGap } }));

const degapText = gInsp.textContent;
if (!degapText.includes('Admission QC Gate Scorecard')) throw new Error('07a missing scorecard');
if (!degapText.includes('Closed ✓')) throw new Error('07a missing Closed chip');
if (!degapText.includes('Anchors L 500 bp · R 500 bp')) throw new Error('07a missing L/R anchor chip');
if (!degapText.includes('Residual N 0 bp ✓')) throw new Error('07a missing Residual N 0 bp chip');
const degapAnchors = gInsp.querySelectorAll('a');
if (degapAnchors.length !== 1 || !degapAnchors[0].href.includes('gap1_job.html')) {
  throw new Error('07a DEGAP link mismatch: ' + JSON.stringify(degapAnchors.map(a => a.href)));
}
const degapPolys = gInsp.querySelectorAll('polygon');
if (degapPolys.length < 4) throw new Error('07a expected Track1<->2 and Track2<->3 anchor bands, got ' + degapPolys.length);

// Switch to quarTeT (0 bp seamless overlap closure)
const modalBtns = gInsp.querySelectorAll('.gap-tools')[0].querySelectorAll('button');
const quartetBtn = modalBtns.find(b => b.textContent.includes('quarTeT'));
if (!quartetBtn) throw new Error('07a missing quarTeT modal tab');
quartetBtn.click();
if (gInsp.querySelectorAll('a').length !== 0) throw new Error('07a quarTeT must have ZERO external links');
if (!gInsp.textContent.includes('0 bp (seamless)')) throw new Error('07a quarTeT missing 0 bp (seamless) annotation');
if (!gInsp.textContent.includes('Overlap trim -120 bp')) throw new Error('07a quarTeT missing overlap trim chip');

// Switch to TGS-GapCloser (withheld candidate with residual N)
const tgsBtn = modalBtns.find(b => b.textContent.includes('TGS-GapCloser'));
if (!tgsBtn) throw new Error('07a missing TGS-GapCloser modal tab');
tgsBtn.click();
if (gInsp.querySelectorAll('a').length !== 0) throw new Error('07a TGS-GapCloser must have ZERO external links');
if (!gInsp.textContent.includes('Withheld ✗')) throw new Error('07a TGS-GapCloser missing Withheld chip');
if (!gInsp.textContent.includes('Residual N 42 bp ✗')) throw new Error('07a TGS-GapCloser missing Residual N 42 bp chip');
if (!gInsp.textContent.includes('Candidate still has 42 bp N (withheld; original gap retained)')) {
  throw new Error('07a TGS-GapCloser missing clear candidate residual N top verdict');
}
// Verify 07a verdict sits BEFORE the 3-track evidence frame inside body
const gBody = gInsp.children[2];
const gVerdictIdx = gBody.children.findIndex(c => (c.className || '').includes('story-verdict'));
const gEvidenceIdx = gBody.children.findIndex(c => (c.className || '').includes('gap-evidence'));
if (gVerdictIdx < 0 || gEvidenceIdx < 0 || gVerdictIdx >= gEvidenceIdx) {
  throw new Error(`07a verdict must precede evidence SVG (verdict=${gVerdictIdx}, evidence=${gEvidenceIdx})`);
}

// --- 2. Test 07b auto-tel-story (tracks + matrix switch) + auto-tel-inspector ---
const telStory = makeEl('div'); telStory.id = 'auto-tel-story';
const tTabs = makeEl('div'); tTabs.setAttribute('data-tel-tool-tabs', '');
['degap', 'teloclip', 'telocomp'].forEach((k, idx) => {
  const b = makeEl('button'); b.setAttribute('data-tel-tool-tab', k); b.setAttribute('aria-pressed', String(idx === 0));
  tTabs.append(b);
});
const tMatLbl = makeEl('span'); tMatLbl.setAttribute('data-tel-matrix-lbl', ''); tMatLbl.hidden = true;
const tViewTrack = makeEl('button'); tViewTrack.setAttribute('data-tel-view', 'track'); tViewTrack.setAttribute('aria-pressed', 'true');
const tViewMatrix = makeEl('button'); tViewMatrix.setAttribute('data-tel-view', 'matrix'); tViewMatrix.setAttribute('aria-pressed', 'false');
const tKpi = makeEl('div'); tKpi.setAttribute('data-tel-kpi-strip', '');
const tTrackPanel = makeEl('div'); tTrackPanel.setAttribute('data-tel-panel', 'track');
const tRows = makeEl('div'); tRows.setAttribute('data-tel-rows', '');
tTrackPanel.append(tRows);
const tMat = makeEl('div'); tMat.setAttribute('data-tel-panel', 'matrix'); tMat.setAttribute('data-tel-matrix', ''); tMat.hidden = true;
telStory.append(tTabs, tMatLbl, tViewTrack, tViewMatrix, tKpi, tTrackPanel, tMat);
byId['auto-tel-story'] = telStory;
const telDataEl = makeEl('script'); telDataEl.textContent = payload.telData; byId['auto-tel-data'] = telDataEl;
const telSeed = makeEl('template'); telSeed.content = { firstElementChild: makeEl('svg', 'svg-ns') }; byId['tel-ov-svg-seed'] = telSeed;

new Function(payload.telScript)();

// Click Teloclip overview tab -> chromosome tracks update with data-tel-tool="teloclip" buttons
tTabs.querySelectorAll('button')[1].click();
const trkBtns = tRows.querySelectorAll('button');
if (trkBtns.length !== 2 || trkBtns[0].dataset.telTool !== 'teloclip') {
  throw new Error('07b overview tab switch did not update chromosome track buttons');
}
if (!tKpi.textContent.includes('Admitted')) throw new Error('07b KPI strip missing Admitted');

// Switch to Matrix view -> cross-tool table renders clickable buttons for all 3 tools
tViewMatrix.click();
if (!tTrackPanel.hidden || tMat.hidden) throw new Error('07b view switch to matrix failed');
const matBtns = tMat.querySelectorAll('button');
if (matBtns.length !== 6) throw new Error('07b matrix expected 2 ends x 3 tools = 6 buttons, got ' + matBtns.length);
tViewTrack.click();
if (tTrackPanel.hidden || !tMat.hidden) throw new Error('07b view switch back to tracks failed');

// Open modal on Chr01.L with DEGAP selected
const telPanel = makeEl('dialog');
const tTitle = makeEl('b'); tTitle.id = 'path-event-title';
const tInsp = makeEl('div'); tInsp.setAttribute('data-tel-inspector', '');
telPanel.append(tTitle, tInsp);

const triggerTelL = makeEl('button');
triggerTelL.dataset.storyOpen = 'auto-tel-inspector';
triggerTelL.dataset.telChr = 'Chr01';
triggerTelL.dataset.telSide = 'L';
triggerTelL.dataset.telTool = 'degap';

(docListeners['cgat-story-open'] || []).forEach(fn => fn({ target: telPanel, detail: { button: triggerTelL } }));
if (!tTitle.textContent.includes("Chr01 · 5' (L)")) throw new Error('07b title mismatch: ' + tTitle.textContent);
if (!tInsp.textContent.includes('Admission QC Gate Scorecard')) throw new Error('07b missing QC scorecard');
if (!tInsp.textContent.includes('4 distinct molecules')) throw new Error('07b missing molecule support');
if (!tInsp.textContent.includes('(accepted)')) throw new Error('07b missing accepted reason code in audit drawer');
// Verify 07b top verdict banner sits BEFORE plot, has NO raw snake_case code, and schematic has NO fake certified anchor polygons
const tBody = tInsp.children[2];
if (!(tBody.children[0].className || '').includes('story-verdict')) throw new Error('07b verdict must be first child of tool body');
if (tBody.children[0].textContent.includes('(accepted)')) throw new Error('07b primary verdict must not leak raw code (accepted)');
if (!tInsp.textContent.includes('Structural schematic (per-hit coords unavailable)')) throw new Error('07b missing honest schematic label');
if (tInsp.querySelectorAll('polygon').length !== 0) throw new Error('07b must NOT draw certified anchor polygons without per-hit coords');
if (tInsp.querySelectorAll('details').length !== 1) throw new Error('07b expected 1 collapsed audit details drawer');
const telDegapLinks = tInsp.querySelectorAll('a');
if (telDegapLinks.length !== 1 || !telDegapLinks[0].href.endsWith('/degap/report.html#end-Chr01.L')) {
  throw new Error('07b DEGAP modal link mismatch: ' + JSON.stringify(telDegapLinks.map(a => a.href)));
}
if (tInsp.querySelectorAll('svg').length !== 1) throw new Error('07b expected 1 SVG');

// Switch inside modal to Teloclip -> ZERO external links, rejected anchor_mismatch shown in audit drawer only
const telModalBtns = tInsp.querySelectorAll('.tel-modal-tools')[0].querySelectorAll('button');
const tcBtn = telModalBtns.find(b => b.textContent.includes('Teloclip'));
if (!tcBtn) throw new Error('07b missing Teloclip modal tab');
tcBtn.click();
if (tInsp.querySelectorAll('a').length !== 0) throw new Error('07b Teloclip modal must have ZERO external links');
if (!tInsp.textContent.includes('Decision: Rejected')) throw new Error('07b Teloclip missing Rejected chip');
if (!tInsp.textContent.includes('(anchor_mismatch)')) throw new Error('07b Teloclip missing anchor_mismatch reason in audit drawer');
if (tBody.children[0].textContent.includes('anchor_mismatch')) throw new Error('07b primary verdict must not leak raw anchor_mismatch code');
if (tInsp.querySelectorAll('polygon').length !== 0) throw new Error('07b rejected end must NOT draw certified anchor polygons');

// Open Chr01.R (3' R retained end)
const triggerTelR = makeEl('button');
triggerTelR.dataset.storyOpen = 'auto-tel-inspector';
triggerTelR.dataset.telChr = 'Chr01';
triggerTelR.dataset.telSide = 'R';
triggerTelR.dataset.telTool = 'telocomp';
(docListeners['cgat-story-open'] || []).forEach(fn => fn({ target: telPanel, detail: { button: triggerTelR } }));
if (!tTitle.textContent.includes("Chr01 · 3' (R)")) throw new Error('07b R title mismatch: ' + tTitle.textContent);
if (tInsp.querySelectorAll('a').length !== 0) throw new Error('07b TeloComp must have ZERO external links');
if (!tInsp.textContent.includes('Decision: Retained +')) throw new Error('07b R end missing Retained + chip');

console.log('NODE_DOM_OK');
"""
        proc = subprocess.run(
            ["node", "-e", harness, json.dumps({"gapData": gap_data, "gapScript": gap_script, "telData": tel_data, "telScript": tel_script})],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, f"node harness failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}")
        self.assertIn("NODE_DOM_OK", proc.stdout)


if __name__ == "__main__":
    unittest.main()
