"""Tests for suspect_tandem_repeat_collapse extraction, Gap Story modal UI, and per-gap HTML evidence."""
from __future__ import annotations

import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

TOOLS = Path(__file__).resolve().parents[1] / "tools"
TESTS = Path(__file__).resolve().parent
for p in (str(TOOLS), str(TESTS)):
    if p not in sys.path:
        sys.path.insert(0, p)

from render_gap_story import SCRIPT as GAP_STORY_SCRIPT, STYLE as GAP_STORY_STYLE, gap_card
from render_refinement_report import (
    _collapse_flank_summary,
    _normalize_collapse_metrics,
    _summarize_reasons_html,
    render_collapse_evidence_box,
    render_tool_pages,
)
from report_gap_story import REASONS, compact_collapse_metrics, gap_evidence
from test_refinement_reports import Links, dump, fixture
from test_report_refine_local_modals import _assert_strict_csp
from server.tools import refinement_reports as reports


def _legacy_str_collapse_metrics(*, extra_triggers=()):
    return {
        "reject": True,
        "reason": "suspect_tandem_repeat_collapse",
        "triggers": [
            "intrinsic_str_or_low_complexity",
            "intrinsic_tandem_periodicity",
            "shared_motif_tandem_flank_slippage",
            *extra_triggers,
        ],
        "tool": "tgsgapcloser",
        "fill_length_bp": 1061,
        "anchored_unique_ends": False,
        "raw_sequence": "ACGTACGT" * 500,  # must never leak into compact summary
        "fill": {
            "length": 1061,
            "base_homogeneity": 0.67123,
            "top10_5mer_fraction": 0.921,
            "distinct_5mer_ratio": 0.041,
            "distinct_15mer_ratio": 0.062,
            "repetitive_window_fraction": 1.0,
            "dominant_period": 8,
            "median_period_identity": 0.9415,
            "median_period_excess": 0.55,
        },
        "left_flank": {
            "length": 1500,
            "repetitive": True,
            "shares_motif": True,
            "shared_5mer_fraction": 0.85,
            "top10_5mer_fraction": 0.88,
            "dominant_period": 8,
            "median_period_identity": 0.91,
        },
        "right_flank": {
            "length": 1500,
            "repetitive": True,
            "shares_motif": True,
            "shared_5mer_fraction": 0.81,
            "top10_5mer_fraction": 0.84,
            "dominant_period": 8,
            "median_period_identity": 0.89,
        },
        "repetitive_flanks": 2,
        "shared_motif_flanks": 2,
    }


def _macro_satellite_collapse_metrics(*, nested_macro: bool = False):
    base = {
        "reject": True,
        "reason": "suspect_tandem_repeat_collapse",
        "triggers": ["macro_satellite_tandem_slippage"],
        "tool": "quartet",
        "fill_length_bp": 3717,
        "fill": {
            "length": 3717,
            "base_homogeneity": 0.31,
            "top10_5mer_fraction": 0.24,
            "distinct_15mer_ratio": 0.055,
            "repetitive_window_fraction": 0.96,
            "dominant_period": 24,
            "median_period_identity": 0.42,
        },
        "left_flank": {
            "length": 2000,
            "repetitive": True,
            "shares_motif": True,
            "shared_5mer_fraction": 0.38,
            "shared_15mer_fraction": 0.72,
            "dominant_period": 177,
        },
        "right_flank": {
            "length": 2000,
            "repetitive": False,
            "shares_motif": False,
            "shared_5mer_fraction": 0.12,
            "shared_15mer_fraction": 0.04,
        },
        "repetitive_flanks": 1,
        "shared_motif_flanks": 1,
    }
    if nested_macro:
        base["macro"] = {
            "period": 177,
            "copies": 21.0,
            "identity": 0.962,
            "flank_shared_15mer_fraction": 0.72,
        }
    else:
        base.update(
            {
                "macro_period": 177,
                "macro_copies": 21.0,
                "macro_match_fraction": 0.962,
                "flank_shared_15mer_fraction": 0.72,
            }
        )
    return base


class ReportCollapseAnnotationsTests(unittest.TestCase):
    def test_report_gap_story_preserves_reason_and_compacts_str_and_macro_metrics(self):
        self.assertIn("suspect_tandem_repeat_collapse", REASONS)

        rows = [
            {"chromosome": "chr1", "gap_id": "g-str", "start": 1000, "end": 1100, "tools": {"tgsgapcloser": "rejected"}},
            {"chromosome": "chr1", "gap_id": "g-macro", "start": 5000, "end": 5100, "tools": {"tgsgapcloser": "rejected"}},
            {"chromosome": "chr1", "gap_id": "g-nested", "start": 9000, "end": 9100, "tools": {"tgsgapcloser": "rejected"}},
            {"chromosome": "chr1", "gap_id": "g-plain", "start": 12000, "end": 12100, "tools": {"tgsgapcloser": "rejected"}},
        ]
        final = {"original_gaps": rows, "edits": []}
        prov = {
            "gap_outcomes": [
                {**r, "status": "rejected", "edit_ids": []} for r in rows
            ],
            "rejected_candidates": [
                {
                    "gap_ids": ["g-str"],
                    "baseline_interval": [1000, 1100],
                    "reason": "suspect_tandem_repeat_collapse",
                    "collapse_metrics": _legacy_str_collapse_metrics(),
                },
                {
                    "gap_ids": ["g-macro"],
                    "baseline_interval": [5000, 5100],
                    "reason": "suspect_tandem_repeat_collapse",
                    "collapse_metrics": _macro_satellite_collapse_metrics(nested_macro=False),
                },
                {
                    "gap_ids": ["g-nested"],
                    "baseline_interval": [9000, 9100],
                    "reason": "suspect_tandem_repeat_collapse",
                    "edits": [
                        {
                            "edit_id": "e-nested",
                            "baseline_interval": [9000, 9100],
                            "collapse_metrics": _macro_satellite_collapse_metrics(nested_macro=True),
                        }
                    ],
                },
                {
                    "gap_ids": ["g-plain"],
                    "baseline_interval": [12000, 12100],
                    "reason": "unproven_native_overlap",
                },
            ],
        }

        ev = gap_evidence(rows, "tgsgapcloser", prov, final)

        # 1. Legacy STR shape (05_Dm_nT2T)
        c_str = ev["g-str"]["candidates"][0]
        self.assertEqual(c_str["reason"], "suspect_tandem_repeat_collapse")
        col_str = c_str["collapse"]
        self.assertEqual(col_str["fill_length_bp"], 1061)
        self.assertEqual(col_str["dominant_period"], 8)
        self.assertAlmostEqual(col_str["period_identity"], 0.9415)
        self.assertAlmostEqual(col_str["distinct_15mer_ratio"], 0.062)
        self.assertAlmostEqual(col_str["repetitive_window_fraction"], 1.0)
        self.assertAlmostEqual(col_str["base_homogeneity"], 0.6712)
        self.assertAlmostEqual(col_str["top10_5mer_fraction"], 0.921)
        self.assertEqual(col_str["left_flank"]["repetitive"], True)
        self.assertEqual(col_str["left_flank"]["shares_motif"], True)
        self.assertAlmostEqual(col_str["left_flank"]["shared_5mer_fraction"], 0.85)
        self.assertEqual(col_str["right_flank"]["dominant_period"], 8)
        self.assertNotIn("raw_sequence", col_str)
        self.assertNotIn("macro_period", col_str)

        # 2. Macro-satellite top-level shape (06_Mishima-AB)
        c_macro = ev["g-macro"]["candidates"][0]
        self.assertEqual(c_macro["reason"], "suspect_tandem_repeat_collapse")
        col_macro = c_macro["collapse"]
        self.assertEqual(col_macro["fill_length_bp"], 3717)
        self.assertEqual(col_macro["macro_period"], 177)
        self.assertAlmostEqual(col_macro["macro_copies"], 21.0)
        self.assertAlmostEqual(col_macro["macro_match_fraction"], 0.962)
        self.assertAlmostEqual(col_macro["flank_shared_15mer_fraction"], 0.72)
        self.assertAlmostEqual(col_macro["left_flank"]["shared_15mer_fraction"], 0.72)
        self.assertEqual(col_macro["triggers"], ["macro_satellite_tandem_slippage"])

        # 3. Macro-satellite nested under collapse_metrics["macro"] inside proposal
        c_nested = ev["g-nested"]["candidates"][0]
        self.assertEqual(c_nested["reason"], "suspect_tandem_repeat_collapse")
        self.assertEqual(c_nested["collapse"]["macro_period"], 177)
        self.assertAlmostEqual(c_nested["collapse"]["macro_copies"], 21.0)
        self.assertAlmostEqual(c_nested["collapse"]["macro_match_fraction"], 0.962)
        self.assertAlmostEqual(c_nested["collapse"]["flank_shared_15mer_fraction"], 0.72)

        # 4. Absent collapse_metrics -> omit collapse cleanly
        c_plain = ev["g-plain"]["candidates"][0]
        self.assertEqual(c_plain["reason"], "unproven_native_overlap")
        self.assertNotIn("collapse", c_plain)

        # 5. Defensive sanitization bounds & non-finite rejection
        sanitized = compact_collapse_metrics(
            {
                "fill_length_bp": True,  # bool must be rejected
                "triggers": [f"trig_{i}" for i in range(25)] + ["  \n\t", 123],
                "fill": {
                    "dominant_period": -5,
                    "median_period_identity": float("nan"),
                    "distinct_15mer_ratio": float("inf"),
                    "base_homogeneity": 0.5,
                },
            }
        )
        self.assertEqual(len(sanitized["triggers"]), 16)
        self.assertNotIn("fill_length_bp", sanitized)
        self.assertNotIn("dominant_period", sanitized)
        self.assertNotIn("period_identity", sanitized)
        self.assertNotIn("distinct_15mer_ratio", sanitized)
        self.assertEqual(sanitized["base_homogeneity"], 0.5)
        self.assertIsNone(compact_collapse_metrics({}))
        self.assertIsNone(compact_collapse_metrics("not-a-dict"))

    @unittest.skipUnless(shutil.which("node"), "node required for JS syntax and DOM verification")
    def test_render_gap_story_js_syntax_and_node_dom_collapse_modal(self):
        # 1. Pure JS syntax check via `node --check`
        js_body = re.search(r"<script[^>]*>(.*)</script>", GAP_STORY_SCRIPT, re.S).group(1)
        with tempfile.NamedTemporaryFile("w", suffix=".js", encoding="utf-8") as tmp:
            tmp.write(js_body)
            tmp.flush()
            chk = subprocess.run(["node", "--check", tmp.name], capture_output=True, text=True, check=False)
            self.assertEqual(chk.returncode, 0, f"node --check failed:\n{chk.stderr}")

        evil_trigger = '<script>alert(1)</script><img src=x onerror="alert(2)">'
        str_compact = compact_collapse_metrics(_legacy_str_collapse_metrics(extra_triggers=(evil_trigger,)))
        macro_compact = compact_collapse_metrics(_macro_satellite_collapse_metrics(nested_macro=False))

        vm = {
            "lgz_summary": {
                "chromosomes": [{"chromosome": "chr1", "length_bp": 50000}],
                "inputs": {"assemblies": [{"name": "hifiasm"}]},
            },
            "refinement_summary": {
                "gap_matrix": {"total_gap_count": 2},
                "original_loci": [
                    {"gap_id": "g-str", "chromosome": "chr1", "start": 10000, "end": 10200},
                    {"gap_id": "g-macro", "chromosome": "chr1", "start": 25000, "end": 25200},
                ],
                "tools": [
                    {
                        "tool": "degap",
                        "status": "published",
                        "publication_verified": True,
                        "gap_decisions": {
                            "g-str": {
                                "state": "closed",
                                "edits": [
                                    {
                                        "id": "degap-e1",
                                        "gap_ids": ["g-str"],
                                        "before": [10000, 10200],
                                        "after": [10000, 10600],
                                        "source": None,
                                        "native": [200, 800],
                                        "anchors": [[[9800, 10000], [0, 200]], [[10200, 10400], [800, 1000]]],
                                        "method": "exact_anchors_gap_repair",
                                    }
                                ],
                                "candidates": [],
                                "incomplete": False,
                                "residual_n_bp": None,
                            },
                            "g-macro": {
                                "state": "retained",
                                "edits": [],
                                "candidates": [],
                                "incomplete": False,
                                "residual_n_bp": None,
                            },
                        },
                    },
                    {
                        "tool": "lrgapcloser",
                        "status": "published",
                        "publication_verified": True,
                        "gap_decisions": {
                            "g-str": {"state": "retained", "edits": [], "candidates": [], "incomplete": False, "residual_n_bp": None},
                            "g-macro": {"state": "retained", "edits": [], "candidates": [], "incomplete": False, "residual_n_bp": None},
                        },
                    },
                    {
                        "tool": "tgsgapcloser",
                        "status": "published",
                        "publication_verified": True,
                        "gap_decisions": {
                            "g-str": {
                                "state": "retained",
                                "edits": [],
                                "candidates": [
                                    {
                                        "before": [10000, 10200],
                                        "source": None,
                                        "reason": "suspect_tandem_repeat_collapse",
                                        "gap_ids": ["g-str"],
                                        "collapse": str_compact,
                                    }
                                ],
                                "incomplete": False,
                                "residual_n_bp": None,
                            },
                            "g-macro": {"state": "retained", "edits": [], "candidates": [], "incomplete": False, "residual_n_bp": None},
                        },
                    },
                    {
                        "tool": "quartet",
                        "status": "published",
                        "publication_verified": True,
                        "gap_decisions": {
                            "g-str": {"state": "retained", "edits": [], "candidates": [], "incomplete": False, "residual_n_bp": None},
                            "g-macro": {
                                "state": "retained",
                                "edits": [],
                                "candidates": [
                                    {
                                        "before": [25000, 25200],
                                        "source": None,
                                        "reason": "suspect_tandem_repeat_collapse",
                                        "gap_ids": ["g-macro"],
                                        "collapse": macro_compact,
                                    }
                                ],
                                "incomplete": False,
                                "residual_n_bp": None,
                            },
                        },
                    },
                ],
            },
        }
        html = gap_card(vm)
        _assert_strict_csp(self, html)
        self.assertIn("suspect_tandem_repeat_collapse", html)
        self.assertIn("Repeat-collapse rejected", html)
        self.assertIn("重复滑移/假阳性拦截", html)
        self.assertIn("门禁拦截·重复滑移", html)
        self.assertIn("Gate rejected", html)
        self.assertIn("Why CGAT Gate Rejected", html)
        self.assertIn("门禁拦截说明", html)
        self.assertIn("macro_satellite_tandem_slippage", html)
        self.assertIn("is-gate-rejected", html)
        self.assertNotIn("<script>alert(1)</script>", html)
        self.assertNotIn('<img src=x onerror="alert(2)">', html)

        gap_data = re.search(r'<script type="application/json" id="auto-gap-data">(.*?)</script>', html).group(1)
        gap_script = re.search(r'<script data-cgat-ui="1" data-gap-story-ui="1">(.*?)</script>', html, re.S).group(1)

        harness = r"""
const payload = JSON.parse(process.argv[1]);
function makeEl(tag, ns=null) {
  const el = {
    tagName: tag.toUpperCase(),
    namespaceURI: ns || 'http://www.w3.org/1999/xhtml',
    attributes: {}, style: {}, dataset: {}, children: [], listeners: {},
    _className: '', _text: '', hidden: false, type: '', href: '', target: '', rel: '', title: '',
    get className() { return this._className; },
    set className(v) { this._className = String(v || ''); },
    classList: {
      add(...cs) { const s = new Set(el._className.split(/\s+/).filter(Boolean)); cs.forEach(c => s.add(c)); el._className = [...s].join(' '); },
      remove(...cs) { const s = new Set(el._className.split(/\s+/).filter(Boolean)); cs.forEach(c => s.delete(c)); el._className = [...s].join(' '); },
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
      const walk = (n) => { for (const c of n.children || []) { if (match(c)) out.push(c); walk(c); } };
      walk(this);
      return out;
    },
  };
  return el;
}
const byId = {}, docListeners = {};
global.document = {
  documentElement: { dataset: { lang: 'en' } },
  createElement: (t) => makeEl(t),
  createElementNS: (ns, t) => makeEl(t, ns),
  createTextNode: (txt) => ({ tagName: '#TEXT', textContent: String(txt), children: [] }),
  getElementById: (id) => byId[id] || null,
  addEventListener: (t, fn) => { (docListeners[t] ||= []).push(fn); },
};
const gapStory = makeEl('div'); gapStory.id = 'auto-gap-story';
const gTabs = makeEl('div'); gTabs.setAttribute('data-gap-tool-tabs', '');
const gRows = makeEl('div'); gRows.setAttribute('data-gap-rows', '');
const gTrk = makeEl('div'); gTrk.setAttribute('data-gap-panel', 'track'); gTrk.append(gRows);
const gMat = makeEl('div'); gMat.setAttribute('data-gap-panel', 'matrix'); gMat.hidden = true;
const viewMatBtn = makeEl('button'); viewMatBtn.setAttribute('data-gap-view', 'matrix');
gapStory.append(gTabs, gTrk, gMat, viewMatBtn);
byId['auto-gap-story'] = gapStory;
const gapDataEl = makeEl('script'); gapDataEl.textContent = payload.gapData; byId['auto-gap-data'] = gapDataEl;
const gapSeed = makeEl('template'); gapSeed.content = { firstElementChild: makeEl('svg', 'svg-ns') }; byId['gap-svg-seed'] = gapSeed;

new Function(payload.gapScript)();

// Switch overview tab to quarTeT (index 3) and verify gate-rejected mark on chromosome track
gTabs.querySelectorAll('button')[3].click();
if (gRows.querySelectorAll('.is-gate-rejected').length !== 1) throw new Error('Track view missing gate-rejected mark');
// Switch to Matrix view and verify concise 177 bp ×21 pill appears in cross-tool table
viewMatBtn.click();
if (!gMat.textContent.includes('177 bp ×21')) throw new Error('Matrix view missing 177 bp ×21 pill');

const panel = makeEl('dialog');
const titleEl = makeEl('b'); titleEl.id = 'path-event-title';
const insp = makeEl('div'); insp.setAttribute('data-gap-inspector', '');
panel.append(titleEl, insp);

function openGap(gi, ti) {
  const btn = makeEl('button');
  btn.dataset.storyOpen = 'auto-gap-inspector';
  btn.dataset.gapChr = '0';
  btn.dataset.gapIndex = String(gi);
  btn.dataset.toolIndex = String(ti);
  btn.attributes['data-tool-index'] = String(ti);
  (docListeners['cgat-story-open'] || []).forEach(fn => fn({ target: panel, detail: { button: btn } }));
  return insp.textContent;
}

// 1. Legacy STR gap (#0), open on TGS-GapCloser (index 2) — all 4 tools in unified multi-track SVG
const txtStr = openGap(0, 2);
if (insp.querySelectorAll('.gap-mt-svg').length !== 1) throw new Error('Expected unified multi-tool comparison SVG');
if (insp.querySelectorAll('.gap-mt-row').length !== 4) throw new Error('Expected 4 tool tracks in multi-tool SVG');
if (insp.querySelectorAll('.gap-collapse-svg').length !== 0) throw new Error('Must NOT render redundant disconnected second schematic');
if (!txtStr.includes('Unified Multi-Tool Track Comparison')) throw new Error('Missing multi-tool header');
if (!txtStr.includes('Why CGAT Gate Rejected')) throw new Error('STR missing gate header');
if (!txtStr.includes('Repeat-collapse rejected')) throw new Error('STR missing short reason');
if (!txtStr.includes('1,061 bp')) throw new Error('STR missing fill length');
if (!txtStr.includes('8 bp')) throw new Error('STR missing dominant period');
if (!txtStr.includes('94.2%')) throw new Error('STR missing period identity');
if (!txtStr.includes('6.2%')) throw new Error('STR missing 15-mer uniqueness');
if (!txtStr.includes('Gate rejected')) throw new Error('STR missing Gate rejected badge');
if (insp.querySelectorAll('img').length !== 0 || insp.querySelectorAll('script').length !== 0) {
  throw new Error('XSS elements must not be created in DOM');
}
if (!txtStr.includes('<script>alert(1)</script>')) throw new Error('Unknown trigger fallback text missing');

// 2. Macro-satellite gap (#1), open on quarTeT (index 3)
const txtMacro = openGap(1, 3);
const mtSvg = insp.querySelectorAll('.gap-mt-svg')[0];
if (!mtSvg) throw new Error('Macro missing unified multi-tool SVG');
if (!mtSvg.textContent.includes('177 bp ×21')) throw new Error('Multi-track SVG missing concise 177 bp ×21 pill');
if (!mtSvg.textContent.includes('Gate rejected') || !mtSvg.textContent.includes('门禁拦截·重复滑移')) {
  throw new Error('Multi-track SVG missing bilingual gate-intercept badge');
}
// Verify flank repeat-motif accent pattern & repeat hatch pattern are present in multi-track SVG
const mtPats = mtSvg.querySelectorAll('pattern').map(p => p.id);
if (!mtPats.some(id => id.startsWith('cgat-rep-h-')) || !mtPats.some(id => id.startsWith('cgat-flk-h-'))) {
  throw new Error('Multi-track SVG missing repeat hatch or flank accent pattern: ' + JSON.stringify(mtPats));
}
if (!txtMacro.includes('177 bp (macro)')) throw new Error('Macro missing 177 bp (macro)');
if (!txtMacro.includes('~21.0×')) throw new Error('Macro missing ~21.0x copies');
if (!txtMacro.includes('96.2%')) throw new Error('Macro missing 96.2% self-identity');
if (!txtMacro.includes('5.5%')) throw new Error('Macro missing 5.5% 15-mer uniqueness');
if (!txtMacro.includes('72.0%')) throw new Error('Macro missing 72.0% flank shared 15-mer');
if (!txtMacro.includes('Macro-satellite tandem slippage')) throw new Error('Macro missing trigger label');
if (insp.querySelectorAll('.gap-collapse-svg').length !== 0) throw new Error('Macro must NOT render disconnected second schematic');
if (insp.querySelectorAll('a').length !== 0) throw new Error('Non-DEGAP must have zero external links');

// Clicking another tool row in the unified multi-track SVG switches the active detail view
const degapRow = mtSvg.querySelectorAll('.gap-mt-row').find(r => r.dataset.mtTool === '0');
if (!degapRow) throw new Error('Missing DEGAP row in multi-track SVG');
degapRow.click();
if (insp.querySelectorAll('.gap-gate-box').length !== 0) throw new Error('Switching to unclosed DEGAP row should clear quarTeT gate box');

console.log('COLLAPSE_MODAL_DOM_OK');
"""
        proc = subprocess.run(
            ["node", "-e", harness, json.dumps({"gapData": gap_data, "gapScript": gap_script})],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, f"node harness failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}")
        self.assertIn("COLLAPSE_MODAL_DOM_OK", proc.stdout)

    def test_refinement_report_per_gap_collapse_box_xss_and_legacy_fallback(self):
        # 1. _summarize_reasons_html covers suspect_tandem_repeat_collapse + policy reasons
        summary_html = _summarize_reasons_html(
            [
                {"gap_id": "g1", "reason": "suspect_tandem_repeat_collapse"},
                {"gap_id": "g2", "reason": "unproven_native_overlap"},
                {"gap_id": "g3", "reason": "flank_replacement_exceeds_policy_limit"},
            ]
        )
        self.assertIn("suspect_tandem_repeat_collapse", summary_html)
        self.assertIn("假阳性风险", summary_html)
        self.assertIn("false-positive risk", summary_html)
        self.assertIn("未能验证末端同源重叠", summary_html)
        self.assertIn("flank_replacement_exceeds_policy_limit", summary_html)

        # 2. Full portable per-gap report build with STR + macro + malicious trigger + empty collapse_metrics
        evil_trigger = '<script>alert(1)</script><img src=x onerror="alert(2)">'
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "workspace"
            result = fixture(root)
            staging = Path(result["staging"])
            prov = result["provenance"]
            prov["rejected_candidates"] = [
                {
                    "gap_ids": ["gap-2"],
                    "reason": "suspect_tandem_repeat_collapse",
                    "native_job": "str-job",
                    "collapse_metrics": _legacy_str_collapse_metrics(extra_triggers=(evil_trigger,)),
                },
                {
                    "gap_ids": ["gap-3"],
                    "reason": "suspect_tandem_repeat_collapse",
                    "native_job": "macro-job",
                    "collapse_metrics": _macro_satellite_collapse_metrics(nested_macro=True),
                },
                {
                    "gap_ids": ["gap-3"],
                    "reason": "unproven_native_overlap",
                    "native_job": "legacy-empty-cm",
                    "collapse_metrics": {},  # must not crash or render bogus box
                },
            ]
            dump(staging / "provenance.json", prov)
            job = root / "04_refinement/01_degap/02_jobs" / result["run_id"] / "invocation.json"
            inv = json.loads(job.read_text())
            inv["provenance_sha256"] = reports.digest(staging / "provenance.json")
            dump(job, inv)

            built = Path(reports.build_tool_report(root, result)["directory"])
            gap_html = (built / "gaps/000001.html").read_text(encoding="utf-8")

            # Strict CSP / no untrusted script tags
            parsed = Links()
            parsed.feed(gap_html)

            # Bilingual gate evidence box + KPIs + SVG present
            self.assertIn("门禁拦截依据", gap_html)
            self.assertIn("Admission Gate Rejection Evidence", gap_html)
            self.assertIn("collapse-gate-box", gap_html)
            self.assertIn("1,061 bp", gap_html)
            self.assertIn("8 bp", gap_html)
            self.assertIn("3,717 bp", gap_html)
            self.assertIn("177 bp (macro)", gap_html)
            self.assertIn("~21.0×", gap_html)
            self.assertIn("96.2%", gap_html)
            self.assertIn("5.5%", gap_html)
            self.assertIn("72.0%", gap_html)
            self.assertIn("Gate Intercepted", gap_html)
            self.assertIn("门禁拦截 · 保留原 Gap", gap_html)
            self.assertEqual(gap_html.count('class="collapse-gate-box"'), 2)

            # XSS payload strictly escaped in HTML output
            self.assertNotIn("<script>alert(1)</script>", gap_html)
            self.assertNotIn('<img src=x onerror="alert(2)">', gap_html)
            self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", gap_html)

        # 3. Missing / malformed collapse_metrics returns empty string cleanly without crashing
        self.assertEqual(render_collapse_evidence_box(None), "")
        self.assertEqual(render_collapse_evidence_box({"reason": "unproven_native_overlap"}), "")
        self.assertEqual(render_collapse_evidence_box({"collapse_metrics": "bad"}), "")
        self.assertEqual(render_collapse_evidence_box({"collapse_metrics": {"fill_length_bp": True}}), "")

    def test_p1_1_zero_and_untriggered_macro_metrics_do_not_corrupt_str_or_flank_slippage(self):
        # Sub-case A: STR dict matching b6a093a8 producer shape with top-level zero macro_* fields
        str_b6a = {
            "reject": True,
            "reason": "suspect_tandem_repeat_collapse",
            "triggers": ["intrinsic_str_or_low_complexity", "intrinsic_tandem_periodicity"],
            "fill_length_bp": 1064,
            "fill": {
                "length": 1064,
                "dominant_period": 8,
                "median_period_identity": 1.0,
                "distinct_15mer_ratio": 0.015,
                "repetitive_window_fraction": 1.0,
                "base_homogeneity": 0.75,
                "top10_5mer_fraction": 0.99,
            },
            "macro_period": 0,
            "macro_copies": 0.0,
            "macro_match_fraction": 0.0,
            "flank_shared_15mer_fraction": 0.0,
            "repetitive_flanks": 0,
            "shared_motif_flanks": 0,
        }
        col_a = compact_collapse_metrics(str_b6a)
        self.assertEqual(col_a["dominant_period"], 8)
        self.assertAlmostEqual(col_a["period_identity"], 1.0)
        self.assertNotIn("macro_period", col_a)
        self.assertNotIn("macro_copies", col_a)
        self.assertNotIn("macro_match_fraction", col_a)
        self.assertNotIn("flank_shared_15mer_fraction", col_a)

        norm_a = _normalize_collapse_metrics(str_b6a)
        self.assertFalse(norm_a["is_macro"])
        self.assertEqual(norm_a["period"], 8)
        self.assertAlmostEqual(norm_a["copies"], 133.0)
        self.assertAlmostEqual(norm_a["identity"], 1.0)
        self.assertIsNone(norm_a["flank_shared_15mer_fraction"])

        html_a = render_collapse_evidence_box(
            {"reason": "suspect_tandem_repeat_collapse", "collapse_metrics": str_b6a}, uid="subcase-a"
        )
        self.assertIn("8 bp", html_a)
        self.assertIn("~133.0×", html_a)
        self.assertIn("100.0%", html_a)
        self.assertNotRegex(html_a, r"(?<!\d)0\.0%")
        self.assertNotIn("~0.0×", html_a)
        self.assertNotIn("(macro)", html_a)

        # Sub-case B: Flank-slippage-only rejection with non-zero untriggered diagnostic macro_* peak
        flank_b = {
            "reject": True,
            "reason": "suspect_tandem_repeat_collapse",
            "triggers": ["shared_motif_tandem_flank_slippage"],
            "fill_length_bp": 1200,
            "fill": {
                "length": 1200,
                "dominant_period": 4,
                "median_period_identity": 0.806,
                "distinct_15mer_ratio": 0.12,
                "repetitive_window_fraction": 0.92,
            },
            "macro_period": 68,
            "macro_copies": 47.94,
            "macro_match_fraction": 0.6817,
            "flank_shared_15mer_fraction": 0.0,
            "repetitive_flanks": 2,
            "shared_motif_flanks": 2,
        }
        col_b = compact_collapse_metrics(flank_b)
        self.assertEqual(col_b["dominant_period"], 4)
        self.assertAlmostEqual(col_b["period_identity"], 0.806)
        self.assertNotIn("macro_period", col_b)
        self.assertNotIn("macro_copies", col_b)
        self.assertNotIn("macro_match_fraction", col_b)
        self.assertNotIn("flank_shared_15mer_fraction", col_b)

        norm_b = _normalize_collapse_metrics(flank_b)
        self.assertFalse(norm_b["is_macro"])
        self.assertEqual(norm_b["period"], 4)
        self.assertAlmostEqual(norm_b["copies"], 300.0)
        self.assertAlmostEqual(norm_b["identity"], 0.806)
        self.assertIsNone(norm_b["flank_shared_15mer_fraction"])

        html_b = render_collapse_evidence_box(
            {"reason": "suspect_tandem_repeat_collapse", "collapse_metrics": flank_b}, uid="subcase-b"
        )
        self.assertIn("4 bp", html_b)
        self.assertIn("~300.0×", html_b)
        self.assertIn("80.6%", html_b)
        self.assertIn("2/2 flanks share motif", html_b)
        self.assertNotIn("68 bp", html_b)
        self.assertNotIn("(macro)", html_b)
        self.assertNotIn("~47.9×", html_b)
        self.assertNotIn("68.2%", html_b)
        self.assertNotIn("Flank shared 15-mer 0.0%", html_b)

        # Synthetic minimal macro fixture WITHOUT triggers still activates macro mode
        synth_macro = {
            "fill_length_bp": 3540,
            "macro_period": 177,
            "macro_copies": 20.0,
            "macro_match_fraction": 0.95,
        }
        col_m = compact_collapse_metrics(synth_macro)
        self.assertEqual(col_m["macro_period"], 177)
        self.assertAlmostEqual(col_m["macro_copies"], 20.0)
        self.assertAlmostEqual(col_m["macro_match_fraction"], 0.95)
        norm_m = _normalize_collapse_metrics(synth_macro)
        self.assertTrue(norm_m["is_macro"])
        self.assertEqual(norm_m["period"], 177)
        self.assertAlmostEqual(norm_m["copies"], 20.0)
        self.assertAlmostEqual(norm_m["identity"], 0.95)

    @unittest.skipUnless(shutil.which("node"), "node required for JS DOM defense-in-depth verification")
    def test_p1_1_and_p2_2_frontend_js_collapse_eff_and_flank_fallback(self):
        # Pass raw/uncompacted collapse dicts directly into the JS frontend to verify defense-in-depth in collapseEff & flankSummaryText
        raw_str_col = {
            "fill_length_bp": 1064,
            "triggers": ["intrinsic_str_or_low_complexity", "intrinsic_tandem_periodicity"],
            "dominant_period": 8,
            "period_identity": 1.0,
            "macro_period": 0,
            "macro_copies": 0.0,
            "macro_match_fraction": 0.0,
            "flank_shared_15mer_fraction": 0.0,
            "shared_motif_flanks": 0,
        }
        raw_flank_col = {
            "fill_length_bp": 1200,
            "triggers": ["shared_motif_tandem_flank_slippage"],
            "dominant_period": 4,
            "period_identity": 0.806,
            "macro_period": 68,
            "macro_copies": 47.94,
            "macro_match_fraction": 0.6817,
            "flank_shared_15mer_fraction": 0.0,
            "shared_motif_flanks": 2,
        }
        vm = {
            "lgz_summary": {
                "chromosomes": [{"chromosome": "chr1", "length_bp": 50000}],
                "inputs": {"assemblies": [{"name": "hifiasm"}]},
            },
            "refinement_summary": {
                "gap_matrix": {"total_gap_count": 2},
                "original_loci": [
                    {"gap_id": "g-sub-a", "chromosome": "chr1", "start": 5000, "end": 5200},
                    {"gap_id": "g-sub-b", "chromosome": "chr1", "start": 15000, "end": 15200},
                ],
                "tools": [
                    {
                        "tool": "tgsgapcloser",
                        "status": "published",
                        "publication_verified": True,
                        "gap_decisions": {
                            "g-sub-a": {
                                "state": "retained",
                                "edits": [],
                                "candidates": [
                                    {
                                        "before": [5000, 5200],
                                        "source": None,
                                        "reason": "suspect_tandem_repeat_collapse",
                                        "gap_ids": ["g-sub-a"],
                                        "collapse": raw_str_col,
                                    }
                                ],
                                "incomplete": False,
                                "residual_n_bp": None,
                            },
                            "g-sub-b": {
                                "state": "retained",
                                "edits": [],
                                "candidates": [
                                    {
                                        "before": [15000, 15200],
                                        "source": None,
                                        "reason": "suspect_tandem_repeat_collapse",
                                        "gap_ids": ["g-sub-b"],
                                        "collapse": raw_flank_col,
                                    }
                                ],
                                "incomplete": False,
                                "residual_n_bp": None,
                            },
                        },
                    }
                ],
            },
        }
        html = gap_card(vm)
        gap_data = re.search(r'<script type="application/json" id="auto-gap-data">(.*?)</script>', html).group(1)
        gap_script = re.search(r'<script data-cgat-ui="1" data-gap-story-ui="1">(.*?)</script>', html, re.S).group(1)

        harness = r"""
const payload = JSON.parse(process.argv[1]);
function makeEl(tag, ns=null) {
  const el = {
    tagName: tag.toUpperCase(),
    namespaceURI: ns || 'http://www.w3.org/1999/xhtml',
    attributes: {}, style: {}, dataset: {}, children: [], listeners: {},
    _className: '', _text: '', hidden: false, type: '', href: '', target: '', rel: '', title: '',
    get className() { return this._className; },
    set className(v) { this._className = String(v || ''); },
    classList: {
      add(...cs) { const s = new Set(el._className.split(/\s+/).filter(Boolean)); cs.forEach(c => s.add(c)); el._className = [...s].join(' '); },
      remove(...cs) { const s = new Set(el._className.split(/\s+/).filter(Boolean)); cs.forEach(c => s.delete(c)); el._className = [...s].join(' '); },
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
      const walk = (n) => { for (const c of n.children || []) { if (match(c)) out.push(c); walk(c); } };
      walk(this);
      return out;
    },
  };
  return el;
}
const byId = {}, docListeners = {};
global.document = {
  documentElement: { dataset: { lang: 'en' } },
  createElement: (t) => makeEl(t),
  createElementNS: (ns, t) => makeEl(t, ns),
  createTextNode: (txt) => ({ tagName: '#TEXT', textContent: String(txt), children: [] }),
  getElementById: (id) => byId[id] || null,
  addEventListener: (t, fn) => { (docListeners[t] ||= []).push(fn); },
};
const gapStory = makeEl('div'); gapStory.id = 'auto-gap-story';
const gTabs = makeEl('div'); gTabs.setAttribute('data-gap-tool-tabs', '');
const gRows = makeEl('div'); gRows.setAttribute('data-gap-rows', '');
const gTrk = makeEl('div'); gTrk.setAttribute('data-gap-panel', 'track'); gTrk.append(gRows);
const gMat = makeEl('div'); gMat.setAttribute('data-gap-panel', 'matrix'); gMat.hidden = true;
const viewMatBtn = makeEl('button'); viewMatBtn.setAttribute('data-gap-view', 'matrix');
gapStory.append(gTabs, gTrk, gMat, viewMatBtn);
byId['auto-gap-story'] = gapStory;
const gapDataEl = makeEl('script'); gapDataEl.textContent = payload.gapData; byId['auto-gap-data'] = gapDataEl;
const gapSeed = makeEl('template'); gapSeed.content = { firstElementChild: makeEl('svg', 'svg-ns') }; byId['gap-svg-seed'] = gapSeed;

new Function(payload.gapScript)();

const panel = makeEl('dialog');
const titleEl = makeEl('b'); titleEl.id = 'path-event-title';
const insp = makeEl('div'); insp.setAttribute('data-gap-inspector', '');
panel.append(titleEl, insp);

function openGap(gi) {
  const btn = makeEl('button');
  btn.dataset.storyOpen = 'auto-gap-inspector';
  btn.dataset.gapChr = '0';
  btn.dataset.gapIndex = String(gi);
  btn.dataset.toolIndex = '0';
  btn.attributes['data-tool-index'] = '0';
  (docListeners['cgat-story-open'] || []).forEach(fn => fn({ target: panel, detail: { button: btn } }));
  return insp.textContent;
}

// Sub-case A: STR with raw 0.0 macro_* fields -> 8 bp, ~133.0×, 100.0%, never 0.0% / ~0.0×
const txtA = openGap(0);
if (!txtA.includes('8 bp')) throw new Error('Sub-case A missing 8 bp: ' + txtA);
if (!txtA.includes('~133.0×')) throw new Error('Sub-case A missing ~133.0x: ' + txtA);
if (!txtA.includes('100.0%')) throw new Error('Sub-case A missing 100.0%: ' + txtA);
if (/(?<!\d)0\.0%/.test(txtA) || txtA.includes('~0.0×') || txtA.includes('(macro)')) {
  throw new Error('Sub-case A corrupted by 0.0 macro_* fields: ' + txtA);
}

// Sub-case B: flank-slippage with untriggered macro_period=68 & flank_shared_15mer_fraction=0.0 -> 4 bp, 80.6%, 2/2 flanks share motif
const txtB = openGap(1);
if (!txtB.includes('4 bp')) throw new Error('Sub-case B missing 4 bp: ' + txtB);
if (!txtB.includes('80.6%')) throw new Error('Sub-case B missing 80.6%: ' + txtB);
if (!txtB.includes('~300.0×')) throw new Error('Sub-case B missing ~300.0x: ' + txtB);
if (!txtB.includes('2/2 flanks share motif')) throw new Error('Sub-case B missing shared_motif_flanks fallback: ' + txtB);
if (txtB.includes('68 bp') || txtB.includes('(macro)') || txtB.includes('68.2%') || txtB.includes('~47.9×')) {
  throw new Error('Sub-case B misclassified as macro-satellite: ' + txtB);
}
if (txtB.includes('Flank shared 15-mer 0.0%')) {
  throw new Error('Sub-case B 0.0% flank_shared_15mer_fraction shadowed shared_motif_flanks: ' + txtB);
}

console.log('FRONTEND_P1_P2_DOM_OK');
"""
        proc = subprocess.run(
            ["node", "-e", harness, json.dumps({"gapData": gap_data, "gapScript": gap_script})],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, f"node harness failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}")
        self.assertIn("FRONTEND_P1_P2_DOM_OK", proc.stdout)

    def test_p2_1_ignores_non_rejected_or_bypassed_diagnostic_collapse_metrics(self):
        diag_false = {
            "reject": False,
            "reason": None,
            "fill_length_bp": 480,
            "fill": {"length": 480, "dominant_period": 6, "median_period_identity": 0.9},
        }
        diag_bypass = {
            "bypass": "anchored_unique_ends",
            "fill_length_bp": 640,
            "fill": {"length": 640, "dominant_period": 8, "median_period_identity": 0.95},
        }
        self.assertIsNone(compact_collapse_metrics(diag_false))
        self.assertIsNone(compact_collapse_metrics(diag_bypass))
        self.assertIsNone(_normalize_collapse_metrics(diag_false))
        self.assertIsNone(_normalize_collapse_metrics(diag_bypass))
        self.assertEqual(
            render_collapse_evidence_box({"reason": "unproven_native_overlap", "collapse_metrics": diag_false}),
            "",
        )
        self.assertEqual(
            render_collapse_evidence_box({"reason": "unproven_native_overlap", "collapse_metrics": diag_bypass}),
            "",
        )

        # Ensure gap_evidence does NOT attach `collapse` for a non-collapse rejection carrying reject=False diagnostics
        rows = [{"chromosome": "chr1", "gap_id": "g-diag", "start": 1000, "end": 1100, "tools": {"degap": "rejected"}}]
        final = {"original_gaps": rows, "edits": []}
        prov = {
            "gap_outcomes": [{**rows[0], "status": "rejected", "edit_ids": []}],
            "rejected_candidates": [
                {
                    "gap_ids": ["g-diag"],
                    "baseline_interval": [1000, 1100],
                    "reason": "unproven_native_overlap",
                    "collapse_metrics": diag_false,
                }
            ],
        }
        ev = gap_evidence(rows, "degap", prov, final)
        cand = ev["g-diag"]["candidates"][0]
        self.assertEqual(cand["reason"], "unproven_native_overlap")
        self.assertNotIn("collapse", cand)

    def test_p2_2_flank_bounds_zero_fallback_and_zoom_css_specificity(self):
        # 1. repetitive_flanks=99 & shared_motif_flanks=99 rejected via hi=2 in both report & refinement normalizers
        bad_flanks = {
            "reject": True,
            "fill_length_bp": 500,
            "repetitive_flanks": 99,
            "shared_motif_flanks": 99,
            "flank_shared_15mer_fraction": 0.0,
        }
        col_bad = compact_collapse_metrics(bad_flanks)
        self.assertNotIn("repetitive_flanks", col_bad)
        self.assertNotIn("shared_motif_flanks", col_bad)
        self.assertNotIn("flank_shared_15mer_fraction", col_bad)

        norm_bad = _normalize_collapse_metrics(bad_flanks)
        self.assertIsNone(norm_bad["repetitive_flanks"])
        self.assertIsNone(norm_bad["shared_motif_flanks"])
        self.assertIsNone(norm_bad["flank_shared_15mer_fraction"])
        html_bad = render_collapse_evidence_box(
            {"reason": "suspect_tandem_repeat_collapse", "collapse_metrics": bad_flanks}, uid="bad-flanks"
        )
        self.assertNotIn("99/2", html_bad)

        # 2. flank_shared_15mer_fraction=0.0 does not shadow valid shared_motif_flanks=1 fallback
        fallback_cm = {
            "reject": True,
            "fill_length_bp": 500,
            "flank_shared_15mer_fraction": 0.0,
            "shared_motif_flanks": 1,
        }
        norm_fb = _normalize_collapse_metrics(fallback_cm)
        self.assertIsNone(norm_fb["flank_shared_15mer_fraction"])
        self.assertEqual(norm_fb["shared_motif_flanks"], 1)
        self.assertEqual(
            _collapse_flank_summary({"flank_shared_15mer_fraction": 0.0, "shared_motif_flanks": 1}),
            ("1/2 侧翼共享基序", "1/2 flanks share motif"),
        )
        html_fb = render_collapse_evidence_box(
            {"reason": "suspect_tandem_repeat_collapse", "collapse_metrics": fallback_cm}, uid="fb-flanks"
        )
        self.assertIn("1/2 flanks share motif", html_fb)
        self.assertNotIn("Flank shared 15-mer 0.0%", html_fb)

        # 3. Zoom-stage .gap-mark.is-gate-rejected CSS rule present and ordered after .st-retained/.st-unknown
        zoom_rule = ".story-zoom-stage .gap-mark.is-gate-rejected{height:20px;top:-1px;min-width:9px}"
        retained_rule = ".story-zoom-stage .gap-mark.st-retained,.story-zoom-stage .gap-mark.st-unknown{min-width:7px}"
        self.assertIn(zoom_rule, GAP_STORY_STYLE)
        self.assertGreater(GAP_STORY_STYLE.index(zoom_rule), GAP_STORY_STYLE.index(retained_rule))


if __name__ == "__main__":
    unittest.main()
