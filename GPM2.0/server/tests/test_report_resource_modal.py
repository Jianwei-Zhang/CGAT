"""Frontend unit and Node stub-DOM tests for Layer C Runtime & Resource Details modal."""
from __future__ import annotations

import json
import math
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
import render_overview_summary as ros
from render_overview_summary import STYLE, SCRIPT, _runtime_bar_html
from report_scenarios_fixture import workspace
from test_report_frontend_ui import SecurityInspector


EXPECTED_CSV_HEADER = (
    "profile_version,invocation_id,attempt_id,unit_id,stage_group,status,execution,product,"
    "start_s,end_s,wall_s,cpu_s,avg_effective_cores,peak_effective_cores,"
    "peak_tree_rss_bytes,single_process_max_rss_bytes,peak_storage_bytes,peak_scratch_bytes,"
    "delivery_bytes,requested_threads,memory_limit_gib,cpu_meter,rss_meter,storage_basis,"
    "quality,flags"
)

GIB = 1024 ** 3
MIB = 1024 ** 2


def _make_realistic_8tool_profile(n_rows: int = 480, *, cutoff: str = "final", flags: list[str] | None = None) -> dict:
    rows = []
    for i in range(n_rows):
        t_ms = i * 30000
        tree = round(4096.0 + 12000.0 * abs(math.sin(i / 25.0)), 3)
        cores = round(2.0 + 26.0 * abs(math.cos(i / 18.0)), 3)
        thr = int(12 + 80 * abs(math.sin(i / 10.0)))
        procs = int(4 + (i % 12))
        ws = round(10240.0 + i * 25.5, 3) if i % 10 == 0 else None
        sc = round(2048.0 + 4096.0 * abs(math.sin(i / 15.0)), 3) if i % 10 == 0 else None
        rows.append([0, t_ms, tree, cores, thr, procs, ws, sc])

    unit_defs = [
        ("prepare", "prepare"),
        ("alignment", "alignment"),
        ("q0", "q0"),
        ("step1", "lgz"),
        ("step2", "lgz"),
        ("step3", "lgz"),
        ("lgz_finalize", "lgz"),
        ("gap.degap", "gap"),
        ("gap.quartet", "gap"),
        ("gap.tgsgapcloser", "gap"),
        ("gap.lrgapcloser", "gap"),
        ("tel.telseeker", "tel"),
        ("tel.teloclip", "tel"),
        ("tel.telocomp", "tel"),
        ("delivery", "delivery"),
    ]
    unit_metrics = {
        u: [{
            "attempt_id": f"a{idx + 1}",
            "inv_id": "i1",
            "segment": 0,
            "group": g,
            "status": "success",
            "execution": "computed",
            "product": "current",
            "start_s": float(idx * 900),
            "end_s": float((idx + 1) * 900),
            "wall_s": 900.0,
            "cpu_s": 12000.0,
            "avg_cores": 13.33,
            "peak_cores": 24.0,
            "tree_peak_bytes": 10 * GIB,
            "single_max_rss_bytes": 7 * GIB,
            "storage_peak_bytes": 20 * GIB,
            "scratch_peak_bytes": 4 * GIB,
            "delivery_bytes": 4 * GIB if u == "delivery" else None,
            "rss_meter": "proc_cgroup_members",
            "cpu_meter": "cgroup2_usage",
            "quality": "measured",
            "flags": [],
        }]
        for idx, (u, g) in enumerate(unit_defs)
    }

    tool_ids = [
        "lgz",
        "gap.degap",
        "gap.quartet",
        "gap.tgsgapcloser",
        "gap.lrgapcloser",
        "tel.telseeker",
        "tel.teloclip",
        "tel.telocomp",
    ]
    tool_comparison = [
        {
            "id": tid,
            "wall_s": 1800.0 + i * 300.0,
            "cpu_s": 18000.0 + i * 2500.0,
            "tree_peak_bytes": (8 + i) * GIB,
            "storage_peak_bytes": (16 + i * 2) * GIB,
            "quality": "measured",
            "flags": [],
        }
        for i, tid in enumerate(tool_ids)
    ]

    return {
        "version": 1,
        "cutoff": cutoff,
        "environment": {
            "architecture": "x86_64",
            "platform": "linux",
            "requested_threads": 32,
            "effective_cpu_limit": 32.0,
            "memory_limit_gib": 128.0,
            "declared_memory_bytes": 128 * GIB,
            "enforced_memory_bytes": 128 * GIB,
            "quota_source": "cgroup",
            "cpu_meter": "cgroup2_usage",
            "rss_meter": "proc_cgroup_members",
            "storage_basis": "allocated",
            "run_class": "cold_verified",
            "cache_scope": "none_verified",
            "invocations": [{
                "id": "i1",
                "entry": "full",
                "started_utc": "2026-12-01T00:00:00Z",
                "ended_utc": "2026-12-01T04:00:00Z",
                "architecture": "x86_64",
                "platform": "linux",
                "requested_threads": 32,
                "effective_cpu_limit": 32.0,
                "declared_memory_bytes": 128 * GIB,
                "enforced_memory_bytes": 128 * GIB,
                "memory_limit_gib": 128.0,
                "quota_source": "cgroup",
                "cpu_meter": "cgroup2_usage",
                "rss_meter": "proc_cgroup_members",
                "storage_basis": "allocated",
                "run_class": "cold_verified",
                "cache_scope": "none_verified",
            }],
        },
        "summary": {
            "wall_s": 14400.0,
            "elapsed_span_s": 14400.0,
            "cpu_s": 210000.0,
            "avg_cores": 14.58,
            "peak_cores": 29.4,
            "cpu_util_pct": 45.6,
            "tree_peak_bytes": 18 * GIB,
            "tree_peak_pct": 14.1,
            "single_max_rss_bytes": 12 * GIB,
            "storage_peak_bytes": 30 * GIB,
            "scratch_peak_bytes": 8 * GIB,
            "delivery_full_bytes": 4 * GIB if cutoff == "final" else None,
            "delivery_light_bytes": 512 * MIB if cutoff == "final" else None,
            "delivery_bytes": (4 * GIB + 512 * MIB) if cutoff == "final" else None,
            "stage_share_s": {
                "prepare": 120.0,
                "alignment": 2400.0,
                "q0": 300.0,
                "lgz": 1800.0,
                "gap": 6000.0,
                "tel": 3200.0,
                "delivery": 580.0,
            },
            "expected_units": 15,
            "executed_units": 15,
            "measured_units": 15,
            "rss_covered_s": 14400.0,
            "cpu_covered_s": 14400.0,
            "disk_scans": 48,
        },
        "segments": [{"id": 0, "inv_id": "i1", "start_s": 0.0, "end_s": 14400.0, "axis": "elapsed", "quality": "measured"}],
        "bands": [
            {"segment": 0, "start_s": 0.0, "end_s": 120.0, "group": "prepare", "unit_id": "prepare"},
            {"segment": 0, "start_s": 120.0, "end_s": 2520.0, "group": "alignment", "unit_id": "alignment"},
            {"segment": 0, "start_s": 2520.0, "end_s": 2820.0, "group": "q0", "unit_id": "q0"},
            {"segment": 0, "start_s": 2820.0, "end_s": 4620.0, "group": "lgz", "unit_id": "step1"},
            {"segment": 0, "start_s": 4620.0, "end_s": 10620.0, "group": "gap", "unit_id": "gap.degap"},
            {"segment": 0, "start_s": 10620.0, "end_s": 13820.0, "group": "tel", "unit_id": "tel.telseeker"},
            {"segment": 0, "start_s": 13820.0, "end_s": 14400.0, "group": "delivery", "unit_id": "delivery"},
        ],
        "series": {
            "columns": ["segment", "t_ms", "tree_mib", "cores", "threads", "procs", "workspace_mib", "scratch_mib"],
            "rows": rows,
        },
        "unit_metrics": unit_metrics,
        "tool_comparison": tool_comparison,
        "flags": list(flags or []),
    }


def _extract_embedded_json(html_text: str) -> dict:
    m = re.search(r'<script type="application/json" data-rt-json="1">(.*?)</script>', html_text, re.S)
    assert m is not None, "embedded resource profile JSON script missing"
    return json.loads(m.group(1))


class ReportResourceModalTests(unittest.TestCase):
    def _legacy_vm(self) -> dict:
        return {
            "lgz_summary": {
                "timing": {
                    "peak_rss_mb": 2048.0,
                    "units": [
                        {
                            "unit": "ref:A",
                            "stage": "alignment",
                            "status": "success",
                            "execution": "computed",
                            "elapsed_seconds": 42.0,
                            "peak_rss_mb": 1024.0,
                            "started_at": "2026-12-01T00:00:00Z",
                            "ended_at": "2026-12-01T00:00:42Z",
                        },
                        {
                            "unit": "step1",
                            "stage": "lgz",
                            "status": "success",
                            "execution": "computed",
                            "elapsed_seconds": 120.0,
                            "peak_rss_mb": 2048.0,
                            "started_at": "2026-12-01T00:00:42Z",
                            "ended_at": "2026-12-01T00:02:42Z",
                        },
                    ],
                }
            }
        }

    def test_absent_malformed_or_unsupported_version_preserves_exact_legacy_output(self):
        base_vm = self._legacy_vm()
        legacy_html = _runtime_bar_html(base_vm)
        self.assertIn('aria-label="Unit duration breakdown"', legacy_html)
        self.assertNotIn("ov-rt-profile", legacy_html)

        bad_profiles = [
            None,
            "not-a-dict",
            123,
            {},
            {"version": 2, "environment": {}, "summary": {}},
            {"version": 0, "environment": {}, "summary": {}},
            {"version": True, "environment": {}, "summary": {}},
            {"version": "1", "environment": {}, "summary": {}},
            {"version": 1, "environment": {}},
            {"version": 1, "summary": {}},
            {"version": 1, "environment": [], "summary": {}},
            {"version": 1, "environment": {}, "summary": {}, "segments": "bad"},
            {"version": 1, "environment": {}, "summary": {}, "unit_metrics": []},
            {"version": 1, "environment": {}, "summary": {}, "series": {"rows": "bad"}},
            {"version": 1, "environment": {"invocations": "bad"}, "summary": {}},
            {"version": 1, "cutoff": 99, "environment": {}, "summary": {}},
        ]
        for bad in bad_profiles:
            with self.subTest(bad=bad):
                vm = self._legacy_vm()
                vm["lgz_summary"]["timing"]["resource_profile"] = bad
                self.assertEqual(_runtime_bar_html(vm), legacy_html)

    def test_valid_v1_with_empty_legacy_units_still_renders_bar_and_modal(self):
        rp = _make_realistic_8tool_profile(n_rows=20, cutoff="pre_delivery", flags=["pre_delivery"])
        vm = {"lgz_summary": {"timing": {"units": [], "resource_profile": rp}}}
        html = _runtime_bar_html(vm)
        self.assertIn('button type="button" class="ov-runtime-bar ov-rt-card-btn is-profile-v1" data-story-open="ov-runtime-modal"', html)
        self.assertIn('<template id="ov-runtime-modal" data-title-zh="运行耗时与资源详情" data-title-en="Runtime &amp; Resource Details">', html)
        self.assertIn('class="ov-rt-profile" data-rt-profile="1"', html)
        self.assertIn("Pre-delivery snapshot", html)
        self.assertIn("交付前快照", html)
        self.assertIn("viewBox=\"0 0 960 356\"", html)
        self.assertEqual(html.count('viewBox="0 0 464 276"'), 2)

    def test_partial_no_samples_and_budget_limited_fallbacks(self):
        # Empty series.rows
        rp_empty = _make_realistic_8tool_profile(n_rows=0, cutoff="interrupted", flags=["scope_partial"])
        html_empty = _runtime_bar_html({"lgz_summary": {"timing": {"resource_profile": rp_empty}}})
        self.assertIn('data-rt-empty-timeline="1"', html_empty)
        self.assertIn("No time-series samples recorded", html_empty)
        self.assertIn("Interrupted", html_empty)
        self.assertNotIn('viewBox="0 0 960 356"', html_empty)

        # Explicit budget_limited with no unit rows disables CSV export cleanly
        rp_bl = _make_realistic_8tool_profile(n_rows=40, flags=["budget_limited"])
        rp_bl["unit_metrics"] = {}
        html_bl = _runtime_bar_html({"lgz_summary": {"timing": {"resource_profile": rp_bl}}})
        self.assertIn('data-rt-empty-timeline="1"', html_bl)
        self.assertIn("Summary-only mode (size-budget limited)", html_bl)
        self.assertIn('data-rt-csv="1" disabled', html_bl)

        # Extreme >2500-row stream triggers automatic budget guard to stay within byte cap
        rp_huge = _make_realistic_8tool_profile(n_rows=2500)
        html_huge = _runtime_bar_html({"lgz_summary": {"timing": {"resource_profile": rp_huge}}})
        self.assertIn('data-rt-empty-timeline="1"', html_huge)
        self.assertLess(len(html_huge.encode("utf-8")), 60_000)

    def test_true_zero_vs_null_and_no_wait4_backfilling(self):
        rp = {
            "version": 1,
            "cutoff": "final",
            "environment": {
                "architecture": "aarch64",
                "platform": "linux",
                "requested_threads": 16,
                "effective_cpu_limit": 8.0,
                "memory_limit_gib": 32.0,
                "declared_memory_bytes": 64 * GIB,
                "enforced_memory_bytes": 32 * GIB,
                "quota_source": "combined",
                "cpu_meter": "wait_endpoint",
                "rss_meter": "unavailable",
                "storage_basis": "unavailable",
                "run_class": "fresh_unverified",
                "cache_scope": "unknown",
                "invocations": [],
            },
            "summary": {
                "wall_s": 0.0,
                "elapsed_span_s": 0.0,
                "cpu_s": 0.0,
                "avg_cores": 0.0,
                "peak_cores": 0.0,
                "cpu_util_pct": 0.0,
                "tree_peak_bytes": None,
                "tree_peak_pct": None,
                "single_max_rss_bytes": 2 * GIB,
                "storage_peak_bytes": 0,
                "scratch_peak_bytes": None,
                "delivery_full_bytes": 0,
                "delivery_light_bytes": None,
                "delivery_bytes": 0,
                "stage_share_s": {},
                "expected_units": 0,
                "executed_units": 0,
                "measured_units": 0,
                "rss_covered_s": 0.0,
                "cpu_covered_s": 0.0,
                "disk_scans": 0,
            },
            "segments": [],
            "bands": [],
            "series": {"columns": ["segment", "t_ms", "tree_mib", "cores", "threads", "procs", "workspace_mib", "scratch_mib"], "rows": []},
            "unit_metrics": {
                "prepare": [{
                    "attempt_id": "a1",
                    "inv_id": "i1",
                    "segment": 0,
                    "group": "prepare",
                    "status": "success",
                    "execution": "computed",
                    "product": "current",
                    "start_s": 0.0,
                    "end_s": 0.0,
                    "wall_s": 0.0,
                    "cpu_s": 0.0,
                    "avg_cores": 0.0,
                    "peak_cores": 0.0,
                    "tree_peak_bytes": None,
                    "single_max_rss_bytes": 2 * GIB,
                    "storage_peak_bytes": 0,
                    "scratch_peak_bytes": None,
                    "delivery_bytes": None,
                    "rss_meter": "unavailable",
                    "cpu_meter": "wait_endpoint",
                    "quality": "partial",
                    "flags": [],
                }]
            },
            "tool_comparison": [],
            "flags": [],
        }
        html = _runtime_bar_html({"lgz_summary": {"timing": {"resource_profile": rp}}})
        # Collapsed 4th-card trigger must label single-proc RSS distinctly and NOT claim Peak tree RSS
        bar = html.split("</button>", 1)[0]
        self.assertIn("Single-proc RSS", bar)
        self.assertNotIn("Peak RSS", bar)
        self.assertIn("0s", bar)
        self.assertIn("0 CPU-h", bar)
        # KPI 2: Peak concurrent tree RSS is Not recorded, while wait4 max is 2.00 GiB
        kpi_rss = html.split("Peak concurrent tree RSS", 1)[1].split("</article>", 1)[0]
        self.assertIn("Not recorded", kpi_rss)
        self.assertIn("Single-proc wait4 max", kpi_rss)
        self.assertIn("2.00 GiB", kpi_rss)
        # True zero coverage 0 / 0 / 0 and true zero storage 0 GiB
        self.assertIn("0 / 0 / 0", html)
        self.assertIn("0 GiB", html)
        # Effective ceiling and declared vs enforced disclosed distinctly
        self.assertIn("eff ceiling 8.0", html)
        self.assertIn("64.00 GiB", html)
        self.assertIn("32.00 GiB", html)

    def test_tree_peak_pct_over_100_not_clamped_and_skipped_cached_tools_and_manual_history(self):
        rp = _make_realistic_8tool_profile(n_rows=10)
        rp["summary"]["tree_peak_bytes"] = 150 * GIB
        rp["summary"]["tree_peak_pct"] = 117.2
        # Mark quartet skipped, telseeker cached, telocomp not_requested
        rp["unit_metrics"]["gap.quartet"][0]["status"] = "skipped"
        rp["unit_metrics"]["gap.quartet"][0]["execution"] = "not_run"
        rp["unit_metrics"]["tel.telseeker"][0]["execution"] = "cache_reused"
        rp["unit_metrics"]["tel.telocomp"][0]["status"] = "not_requested"
        rp["unit_metrics"]["tel.telocomp"][0]["execution"] = "not_run"
        for row in rp["tool_comparison"]:
            if row["id"] in ("gap.quartet", "tel.telseeker", "tel.telocomp"):
                row["wall_s"] = None
                row["cpu_s"] = None
                row["tree_peak_bytes"] = None
                row["storage_peak_bytes"] = None

        vm = {
            "lgz_summary": {"timing": {"resource_profile": rp}},
            "manual_summary": {
                "batches": [{"tool_timing": {"degap": {"elapsed_seconds": 75.0, "peak_rss_mb": 512.0}}}]
            },
        }
        html = _runtime_bar_html(vm)
        self.assertIn("117.2%", html)
        # All 8 canonical tools in fixed order
        cmp_part = html.split("ov-rt-cmp-grid", 1)[1].split("</section>", 1)[0]
        labels = ["LGZ workflow", "DEGAP", "QuarTeT", "TGS-GapCloser", "LR_GapCloser", "TelSeeker", "Teloclip", "TeloComp"]
        positions = [cmp_part.index(lbl) for lbl in labels]
        self.assertEqual(positions, sorted(positions))
        # Skipped / cached / not requested show em dash + reason, never fake bars
        self.assertIn("— (skipped)", cmp_part)
        self.assertIn("— (cached)", cmp_part)
        self.assertIn("— (not requested)", cmp_part)
        self.assertIn("not incremental disk demand", cmp_part)
        # Separately labeled manual history preserved
        self.assertIn("ov-rt-manual-hist", html)
        self.assertIn("manual:DEGAP", html)

    def test_heterogeneous_quotas_overlapping_parallel_bands_gaps_and_svg_scales(self):
        rp = _make_realistic_8tool_profile(n_rows=0, cutoff="final", flags=["quota_mismatch", "clock_gap"])
        rp["environment"]["requested_threads"] = None
        rp["environment"]["effective_cpu_limit"] = None
        rp["environment"]["memory_limit_gib"] = None
        rp["environment"]["invocations"] = [
            {
                "id": "i1", "entry": "prepared_plan", "started_utc": "2026-12-01T00:00:00Z", "ended_utc": "2026-12-01T01:00:00Z",
                "requested_threads": 16, "effective_cpu_limit": 12.0, "memory_limit_gib": 64.0, "quota_source": "allocation",
                "cpu_meter": "cgroup2_usage", "rss_meter": "proc_cgroup_members", "storage_basis": "allocated",
                "run_class": "fresh_unverified", "cache_scope": "in_run_shared",
            },
            {
                "id": "i2", "entry": "gap_standalone", "started_utc": "2026-12-01T02:00:00Z", "ended_utc": "2026-12-01T03:00:00Z",
                "requested_threads": 32, "effective_cpu_limit": 32.0, "memory_limit_gib": 128.0, "quota_source": "cgroup",
                "cpu_meter": "cgroup2_usage", "rss_meter": "proc_cgroup_members", "storage_basis": "logical",
                "run_class": "resume", "cache_scope": "prior_reuse",
            },
        ]
        rp["segments"] = [
            {"id": 0, "inv_id": "i1", "start_s": 0.0, "end_s": 100.0, "axis": "active_concatenated", "quality": "measured"},
            {"id": 1, "inv_id": "i2", "start_s": 150.0, "end_s": 250.0, "axis": "active_concatenated", "quality": "estimated"},
        ]
        rp["bands"] = [
            {"segment": 0, "start_s": 0.0, "end_s": 50.0, "group": "alignment", "unit_id": "alignment"},
            {"segment": 0, "start_s": 50.0, "end_s": 100.0, "group": "parallel", "unit_id": None},
            {"segment": 1, "start_s": 150.0, "end_s": 250.0, "group": "gap", "unit_id": "gap.degap"},
        ]
        # Threads = 4000 must NOT inflate CPU cores axis (cores max = 20)!
        # Half-null disk scan at t=50s breaks storage run cleanly.
        rp["series"]["rows"] = [
            [0, 0, 2048.0, 10.0, 4000, 12, 10240.0, 1024.0],
            [0, 30000, 4096.0, 16.0, 4000, 14, None, None],
            [0, 50000, 6144.0, 20.0, 3500, 14, 12000.0, None],  # half-null disk scan
            [0, 70000, None, None, None, None, None, None],    # explicit all-null separator
            [0, 90000, 3072.0, 12.0, 100, 6, 11000.0, 2048.0],
            [1, 160000, 8192.0, 18.0, 200, 8, 15000.0, 3072.0],
            [1, 240000, 9216.0, 14.0, 180, 7, 16000.0, 1024.0],
        ]
        rp["summary"]["peak_cores"] = 20.0
        rp["summary"]["tree_peak_bytes"] = 9 * GIB
        rp["summary"]["storage_peak_bytes"] = 17 * GIB

        html = _runtime_bar_html({"lgz_summary": {"timing": {"resource_profile": rp}}})
        self.assertIn("ov-rt-inv-details", html)
        self.assertIn("Varies by invocation", html)
        self.assertIn("Active time (inter-job gaps omitted)", html)
        self.assertIn("url(#ov-rt-hatch-par)", html)
        self.assertIn("5000 thr", html)
        # Check geom: CPU y_max stays small (< 50), while Threads y_max covers 4000
        payload = _extract_embedded_json(html)
        y_max_cpu = payload["geom"][3]
        y_max_thr = payload["geom"][4]
        self.assertLess(y_max_cpu, 50.0)
        self.assertGreaterEqual(y_max_thr, 4000.0)
        # No disk quota line
        self.assertNotIn("data-rt-disk-quota", html)

    def test_unknown_flags_ignored_malicious_strings_escaped_and_csp_clean(self):
        rp = _make_realistic_8tool_profile(n_rows=12)
        rp["flags"] = ["retry", "unknown_future_flag", "<img src=x onerror=alert(1)>"]
        rp["environment"]["architecture"] = "x86_64</script><script>alert(1)</script>"
        rp["unit_metrics"]["prepare"][0]["flags"] = ["drop", "evil_flag_<svg onload=1>"]
        rp["unit_metrics"]["=CMD|'/C calc'!A0"] = [{
            **rp["unit_metrics"]["prepare"][0],
            "attempt_id": "a99",
            "group": "other",
            "flags": ["retry", "not_a_known_v1_flag"],
        }]
        # Also include U+2028 / U+2029 in an ID
        rp["unit_metrics"]["bad\u2028line\u2029sep"] = [{
            **rp["unit_metrics"]["prepare"][0],
            "attempt_id": "a100",
            "group": "other",
        }]

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        vm = workspace(Path(tmp.name) / "sc", "success")
        vm["lgz_summary"]["timing"]["resource_profile"] = rp
        page = render_overview(vm)

        # Unknown flags must NEVER appear anywhere in HTML or embedded JSON
        self.assertNotIn("unknown_future_flag", page)
        self.assertNotIn("not_a_known_v1_flag", page)
        self.assertNotIn("evil_flag_", page)
        self.assertNotIn("onerror=alert", page)
        self.assertNotIn("<script>alert(1)</script>", page)
        # Embedded JSON must escape <, >, &, U+2028, U+2029
        m = re.search(r'<script type="application/json" data-rt-json="1">(.*?)</script>', page, re.S)
        self.assertIsNotNone(m)
        raw_json_text = m.group(1)
        self.assertNotIn("<", raw_json_text)
        self.assertNotIn(">", raw_json_text)
        self.assertNotIn("&", raw_json_text)
        self.assertNotIn("\u2028", raw_json_text)
        self.assertNotIn("\u2029", raw_json_text)
        # Zero inline event handlers in HTML
        self.assertIsNone(re.search(r'\son[a-z]+\s*=', page, re.I))

        # Full SecurityInspector offline CSP check
        ins = SecurityInspector()
        ins.feed(page)
        self.assertTrue(ins.csp)
        self.assertIn("connect-src 'none'", ins.csp[0])
        self.assertEqual(ins.external_urls, [])
        for body in ins.scripts:
            if body.startswith("{"):
                continue
            for bad in ("fetch(", "XMLHttpRequest", "WebSocket", "EventSource", "sendBeacon", "eval(", "Function(", "http://", "https://"):
                self.assertNotIn(bad, body)

        # Dark tokens & scoped wide dialog styles present
        self.assertIn("#path-event-dialog:has(.ov-rt-profile)", STYLE)
        self.assertIn("#path-event-dialog.is-rt-profile", STYLE)
        for token in ("--surface-panel", "--surface-subtle", "--border-subtle", "--ink", "--text-secondary", "--accent", "--focus-ring", "--ds-0", "--gen-closed"):
            self.assertIn(token, STYLE)

    def test_incremental_byte_budget_under_60000_on_realistic_8tool_480row_fixture(self):
        legacy_units = [
            {"unit": u, "stage": st, "status": "success", "execution": "computed", "elapsed_seconds": 900.0, "peak_rss_mb": 10240.0,
             "started_at": "2026-12-01T00:00:00Z", "ended_at": "2026-12-01T00:15:00Z"}
            for u, st in [
                ("ref:A", "alignment"), ("assign", "alignment"), ("q0", "q0"),
                ("step1", "lgz"), ("step2", "lgz"), ("step3", "lgz"),
                ("refinement", "refinement"), ("package_full", "delivery"),
            ]
        ]
        vm_legacy = {"lgz_summary": {"timing": {"units": legacy_units}}}
        legacy_bytes = len(_runtime_bar_html(vm_legacy).encode("utf-8"))

        rp = _make_realistic_8tool_profile(n_rows=480)
        vm_new = {"lgz_summary": {"timing": {"units": legacy_units, "resource_profile": rp}}}
        new_html = _runtime_bar_html(vm_new)
        new_bytes = len(new_html.encode("utf-8"))
        incremental_bytes = new_bytes - legacy_bytes

        # Must NOT degrade to summary-only on a realistic 480-point 8-tool fixture
        self.assertNotIn('data-rt-empty-timeline="1"', new_html)
        self.assertIn('viewBox="0 0 960 356"', new_html)
        self.assertLess(incremental_bytes, 60_000, f"incremental bytes {incremental_bytes} >= 60,000")
        self.assertLess(new_bytes, 60_000, f"total modal bytes {new_bytes} >= 60,000")

    def test_js_interactive_filters_csv_export_and_crosshair_via_node_harness(self):
        node_bin = shutil.which("node")
        if not node_bin:
            self.skipTest("node not available in PATH")

        rp = _make_realistic_8tool_profile(n_rows=0)
        rp["environment"]["requested_threads"] = None
        rp["environment"]["memory_limit_gib"] = None
        rp["environment"]["storage_basis"] = "allocated"
        rp["environment"]["invocations"] = [
            {"id": "i1", "entry": "full", "started_utc": "2026-12-01T00:00:00Z", "requested_threads": 16, "memory_limit_gib": 64.0, "storage_basis": "allocated"},
            {"id": "i2", "entry": "gap_standalone", "started_utc": "2026-12-01T02:00:00Z", "requested_threads": 32, "memory_limit_gib": 128.0, "storage_basis": "logical"},
        ]
        rp["segments"] = [
            {"id": 0, "inv_id": "i1", "start_s": 0.0, "end_s": 100.0, "axis": "elapsed", "quality": "measured"},
            {"id": 1, "inv_id": "i2", "start_s": 200.0, "end_s": 300.0, "axis": "elapsed", "quality": "estimated"},
        ]
        rp["bands"] = [
            {"segment": 0, "start_s": 0.0, "end_s": 100.0, "group": "alignment", "unit_id": "alignment"},
            {"segment": 1, "start_s": 200.0, "end_s": 300.0, "group": "gap", "unit_id": "gap.degap"},
        ]
        rp["series"]["rows"] = [
            [0, 0, 1024.0, 4.0, 20, 4, 5120.0, 1024.0],
            [0, 40000, 2048.0, 8.0, 40, 6, None, None],       # disk age should be +40s
            [0, 60000, None, None, None, None, None, None],   # separator inside seg 0
            [0, 90000, 3072.0, 12.0, 60, 8, None, None],      # after separator: disk must NOT carry over!
            [1, 210000, 0.0, 0.0, 0, 0, 0.0, 0.0],            # true zeros in seg 1
            [1, 290000, 4096.0, 16.0, 80, 10, 8192.0, 2048.0],
        ]
        rp["unit_metrics"] = {
            "alignment": [{
                "attempt_id": "a1", "inv_id": "i1", "segment": 0, "group": "alignment",
                "status": "success", "execution": "computed", "product": "current",
                "start_s": 0.0, "end_s": 100.0, "wall_s": 100.0, "cpu_s": 800.0,
                "avg_cores": 8.0, "peak_cores": 12.0, "tree_peak_bytes": 3 * GIB,
                "single_max_rss_bytes": 2 * GIB, "storage_peak_bytes": 6 * GIB,
                "scratch_peak_bytes": 1 * GIB, "delivery_bytes": None,
                "rss_meter": "proc_cgroup_members", "cpu_meter": "cgroup2_usage",
                "quality": "measured", "flags": ["retry", "in_run_shared"],
            }],
            "gap.degap": [{
                "attempt_id": "a2", "inv_id": "i2", "segment": 1, "group": "gap",
                "status": "success", "execution": "computed", "product": "current",
                "start_s": 200.0, "end_s": 300.0, "wall_s": 0.0, "cpu_s": 0.0,
                "avg_cores": 0.0, "peak_cores": 0.0, "tree_peak_bytes": 0,
                "single_max_rss_bytes": None, "storage_peak_bytes": 0,
                "scratch_peak_bytes": None, "delivery_bytes": None,
                "rss_meter": "proc_cgroup_members", "cpu_meter": "cgroup2_usage",
                "quality": "measured", "flags": [],
            }],
            '=SUM(A1:A2),"quoted"': [{
                "attempt_id": "  +cmd", "inv_id": "i1", "segment": 0, "group": "parallel",
                "status": "success", "execution": "computed", "product": "none",
                "start_s": 10.0, "end_s": 20.0, "wall_s": 10.0, "cpu_s": None,
                "avg_cores": None, "peak_cores": None, "tree_peak_bytes": None,
                "single_max_rss_bytes": None, "storage_peak_bytes": None,
                "scratch_peak_bytes": None, "delivery_bytes": None,
                "rss_meter": "unavailable", "cpu_meter": "unavailable",
                "quality": "partial", "flags": [],
            }],
            "\t-malicious\rline": [{
                "attempt_id": "@evil", "inv_id": "i2", "segment": 1, "group": "other",
                "status": "failed", "execution": "computed", "product": "superseded",
                "start_s": 220.0, "end_s": 230.0, "wall_s": 10.0, "cpu_s": None,
                "avg_cores": None, "peak_cores": None, "tree_peak_bytes": None,
                "single_max_rss_bytes": None, "storage_peak_bytes": None,
                "scratch_peak_bytes": None, "delivery_bytes": None,
                "rss_meter": "unavailable", "cpu_meter": "unavailable",
                "quality": "partial", "flags": ["drop"],
            }],
        }

        html = _runtime_bar_html({"lgz_summary": {"timing": {"resource_profile": rp}}})
        payload_json = re.search(r'<script type="application/json" data-rt-json="1">(.*?)</script>', html, re.S).group(1)
        script_js = re.search(r"<script[^>]*>(.*)</script>", SCRIPT, re.S).group(1)

        # Lightweight Node stub DOM that executes the EXACT extracted SCRIPT from render_overview_summary.py
        harness = r"""
const assert = require('assert');
const payloadText = process.env.RT_PAYLOAD;
const scriptSrc = process.env.RT_SCRIPT;

class ClassList {
  constructor(init=[]) { this.set = new Set(init); }
  add(...cs) { cs.forEach(c => this.set.add(c)); }
  remove(...cs) { cs.forEach(c => this.set.delete(c)); }
  contains(c) { return this.set.has(c); }
  toggle(c, force) {
    const on = force === undefined ? !this.set.has(c) : !!force;
    if (on) this.set.add(c); else this.set.delete(c);
    return on;
  }
}

class El {
  constructor(tag, attrs={}) {
    this.tagName = tag.toUpperCase();
    this.attrs = {};
    this.dataset = {};
    this.classList = new ClassList();
    this.children = [];
    this.parentNode = null;
    this.listeners = {};
    this.style = {};
    this.hidden = false;
    this.disabled = false;
    this._text = '';
    for (const [k, v] of Object.entries(attrs)) this.setAttribute(k, v);
  }
  setAttribute(k, v) {
    v = String(v);
    this.attrs[k] = v;
    if (k === 'class') this.classList = new ClassList(v.split(/\s+/).filter(Boolean));
    if (k.startsWith('data-')) {
      const camel = k.slice(5).replace(/-([a-z])/g, (_, c) => c.toUpperCase());
      this.dataset[camel] = v;
    }
  }
  getAttribute(k) { return Object.prototype.hasOwnProperty.call(this.attrs, k) ? this.attrs[k] : null; }
  set className(v) { this.setAttribute('class', v); }
  get className() { return Array.from(this.classList.set).join(' '); }
  set textContent(v) { this._text = String(v); this.children = []; }
  get textContent() {
    if (!this.children.length) return this._text;
    return this.children.map(c => c.textContent).join('');
  }
  append(...nodes) {
    for (const n of nodes) {
      if (n && n._isFrag) { this.append(...n.children); continue; }
      n.parentNode = this;
      this.children.push(n);
    }
  }
  appendChild(n) { this.append(n); return n; }
  replaceChildren(...nodes) { this.children = []; this._text = ''; this.append(...nodes); }
  addEventListener(ev, fn) { (this.listeners[ev] ||= []).push(fn); }
  dispatchEvent(ev) {
    ev.target = ev.target || this;
    for (const fn of (this.listeners[ev.type] || [])) fn(ev);
    if (ev.bubbles && this.parentNode) this.parentNode.dispatchEvent(ev);
  }
  matches(sel) {
    if (sel.startsWith('.')) return this.classList.contains(sel.slice(1));
    const mAttr = sel.match(/^([a-z]*)\[([^=\]]+)(?:="([^"]*)")?\]$/i);
    if (mAttr) {
      const [, tag, attr, val] = mAttr;
      if (tag && this.tagName !== tag.toUpperCase()) return false;
      const cur = this.getAttribute(attr);
      return val === undefined ? cur !== null : cur === val;
    }
    return false;
  }
  closest(sel) {
    let cur = this;
    while (cur) { if (cur.matches && cur.matches(sel)) return cur; cur = cur.parentNode; }
    return null;
  }
  querySelectorAll(sel) {
    const out = [];
    const parts = sel.trim().split(/\s+/);
    const leaf = parts[parts.length - 1];
    const walk = (n) => {
      for (const c of n.children) {
        if (c.matches && c.matches(leaf)) out.push(c);
        walk(c);
      }
    };
    walk(this);
    return out;
  }
  querySelector(sel) { return this.querySelectorAll(sel)[0] || null; }
  get nextElementSibling() {
    if (!this.parentNode) return null;
    const i = this.parentNode.children.indexOf(this);
    return i >= 0 ? (this.parentNode.children[i + 1] || null) : null;
  }
}

const downloads = [];
const revoked = [];
global.Blob = class Blob {
  constructor(parts, opts) { this.parts = parts; this.type = opts && opts.type; }
  text() { return this.parts.join(''); }
};
global.URL = {
  _blobs: new Map(),
  createObjectURL(b) { const u = 'blob:stub-' + (this._blobs.size + 1); this._blobs.set(u, b); return u; },
  revokeObjectURL(u) { revoked.push(u); }
};

const docListeners = {};
const dialog = new El('dialog', { id: 'path-event-dialog' });
const storyContent = new El('div', { 'data-story-content': '' });
dialog.append(storyContent);

// Mount cloned .ov-rt-profile inside dialog
const prof = new El('div', { class: 'ov-rt-profile', 'data-rt-profile': '1' });
const jsonScript = new El('script', { type: 'application/json', 'data-rt-json': '1' });
jsonScript.textContent = payloadText;
const filters = new El('div', { class: 'ov-rt-filters' });
const pillMap = {};
for (const k of ['all','prepare','alignment','q0','lgz','gap','tel','delivery','other']) {
  const b = new El('button', { 'data-rt-filter': k, 'aria-pressed': k === 'all' ? 'true' : 'false' });
  pillMap[k] = b;
  filters.append(b);
}
const countEl = new El('span', { 'data-rt-count': '1' });
const csvBtn = new El('button', { 'data-rt-csv': '1' });
const tbody = new El('tbody');
const rowsByGroup = [];
for (const g of ['alignment', 'parallel', 'gap', 'other']) {
  const tr = new El('tr', { 'data-rt-group': g });
  rowsByGroup.push(tr);
  tbody.append(tr);
}
const svg = new El('svg', { class: 'ov-svg ov-rt-timeline-svg', 'data-rt-svg': '1' });
// Simulate CTM with 2x scale + 100px offset
svg.createSVGPoint = () => ({
  x: 0, y: 0,
  matrixTransform(inv) { return { x: (this.x - inv.ox) / inv.sx, y: this.y }; }
});
svg.getScreenCTM = () => ({ inverse: () => ({ sx: 2, ox: 100 }) });

const xLine = new El('line', { 'data-rt-xhair-line': '1', visibility: 'hidden' });
const ptMem = new El('circle', { 'data-rt-xpt': 'mem', visibility: 'hidden' });
const ptCpu = new El('circle', { 'data-rt-xpt': 'cpu', visibility: 'hidden' });
const ptThr = new El('circle', { 'data-rt-xpt': 'thr', visibility: 'hidden' });
const ptDsk = new El('circle', { 'data-rt-xpt': 'dsk', visibility: 'hidden' });
const hit = new El('rect', { 'data-rt-hit': '1' });
const areaEl = new El('path', { 'data-rt-area': '1', 'data-base': '108', 'data-x0': '78' });
const lineEl = new El('path', { 'data-rt-line': '1', d: 'M78,90l100,-20' });
const thrPath = new El('path', { 'data-rt-thr-path': '1' });
svg.append(areaEl, lineEl, thrPath, xLine, ptMem, ptCpu, ptThr, ptDsk, hit);
const readout = new El('div', { 'data-rt-readout': '1' });
const thrBtn = new El('button', { 'data-rt-toggle-threads': '1', 'aria-pressed': 'false' });
prof.append(jsonScript, filters, countEl, csvBtn, tbody, svg, readout, thrBtn);
storyContent.append(prof);

global.document = {
  activeElement: null,
  getElementById(id) { return id === 'path-event-dialog' ? dialog : null; },
  querySelector(sel) { return dialog.querySelector(sel); },
  createDocumentFragment() { const f = new El('frag'); f._isFrag = true; return f; },
  createElement(tag) {
    const el = new El(tag);
    if (tag === 'a') {
      el.click = () => downloads.push({ href: el.href, download: el.download, blob: global.URL._blobs.get(el.href) });
    }
    return el;
  },
  addEventListener(ev, fn) { (docListeners[ev] ||= []).push(fn); },
  dispatchEvent(ev) { for (const fn of (docListeners[ev.type] || [])) fn(ev); },
};

// Execute the exact production SCRIPT
const run = new Function(scriptSrc);
run();

// 1. Scoped dialog class fallback & idempotent re-init
assert.strictEqual(dialog.classList.contains('is-rt-profile'), true);
assert.strictEqual(areaEl.getAttribute('d'), 'M78,90l100,-20V108H78Z');
document.dispatchEvent({ type: 'cgat-story-open' }); // must be idempotent

// 2. CSV export (All filter) -> BOM, CRLF including final line, 26-col header, per-inv quotas, true 0 vs null, RFC4180 + formula neutralization
csvBtn.dispatchEvent({ type: 'click' });
assert.strictEqual(downloads.length, 1);
assert.strictEqual(downloads[0].download, 'cgat-runtime-resources.csv');
assert.strictEqual(downloads[0].blob.type, 'text/csv;charset=utf-8');
const csvAll = downloads[0].blob.text();
assert.strictEqual(csvAll.charCodeAt(0), 0xFEFF, 'must start with UTF-8 BOM');
assert.ok(csvAll.endsWith('\r\n'), 'must end with CRLF');
const linesAll = csvAll.slice(1).split('\r\n');
assert.strictEqual(linesAll[linesAll.length - 1], '');
linesAll.pop();
assert.strictEqual(linesAll.length, 5, 'header + 4 rows');
assert.strictEqual(linesAll[0], process.env.EXPECTED_HDR);

// Row 1: alignment (inv i1 -> 16, 64, allocated; flags retry|in_run_shared)
assert.ok(linesAll[1].startsWith('1,i1,a1,alignment,alignment,success,computed,current,0,100,100,800,8,12,'));
assert.ok(linesAll[1].endsWith(',16,64,cgroup2_usage,proc_cgroup_members,allocated,measured,retry|in_run_shared'));
// Row 2: formula + quote + comma in unit_id and leading whitespace + '+' in attempt_id (canonical order: seg 0 start 10)
assert.ok(linesAll[2].includes(",'  +cmd,"), 'leading whitespace + plus neutralization failed: ' + linesAll[2]);
const expectedQuoted = '"\'=SUM(A1:A2),""quoted""' + '"';
assert.ok(linesAll[2].includes(expectedQuoted), 'formula + quote + comma must be neutralized & RFC4180 quoted: ' + linesAll[2]);
// Row 3: gap.degap (inv i2 -> 32, 128, logical; true zeros 0 preserved, nulls empty)
assert.ok(linesAll[3].startsWith('1,i2,a2,gap.degap,gap,success,computed,current,200,300,0,0,0,0,0,,0,,,32,128,cgroup2_usage,proc_cgroup_members,logical,measured,'));
// Row 4: tab + '-' + CR in unit_id and '@' in attempt_id
assert.ok(linesAll[4].includes(",'@evil,\"'\t-malicious\rline\",other,"), 'tab/CR/@ neutralization failed: ' + linesAll[4]);

// 3. Filter pill 'other' includes BOTH 'parallel' and 'other', updates aria-pressed & CSV export
filters.dispatchEvent({ type: 'click', target: pillMap['other'] });
assert.strictEqual(pillMap['other'].getAttribute('aria-pressed'), 'true');
assert.strictEqual(pillMap['all'].getAttribute('aria-pressed'), 'false');
assert.deepStrictEqual(rowsByGroup.map(r => r.hidden), [true, false, true, false]);
assert.strictEqual(countEl.textContent, '(2/4)');
csvBtn.dispatchEvent({ type: 'click' });
assert.strictEqual(downloads.length, 2);
const linesOther = downloads[1].blob.text().slice(1).trimEnd().split('\r\n');
assert.strictEqual(linesOther.length, 3, 'header + 2 filtered rows (parallel + other)');

// 4. Threads overlay toggle builds path and toggles class + aria-pressed
thrBtn.dispatchEvent({ type: 'click' });
assert.strictEqual(svg.classList.contains('show-threads'), true);
assert.strictEqual(thrBtn.getAttribute('aria-pressed'), 'true');
assert.ok(thrPath.getAttribute('d').startsWith('M'), 'threads path should be hydrated');

// 5. Crosshair pointermove using inverse CTM:
// t_s = 40s in [0, 300] -> svgX = 78 + 860 * (40/300) = 192.67 -> clientX = 100 + 2 * 192.67 = 485.3
hit.dispatchEvent({ type: 'pointermove', clientX: 100 + 2 * (78 + 860 * (40 / 300)), clientY: 80 });
assert.strictEqual(xLine.getAttribute('visibility'), 'visible');
assert.ok(readout.textContent.includes('+40s'), 'disk scan age should be +40s: ' + readout.textContent);
assert.ok(readout.textContent.includes('00:00:40Z'), 'UTC wall time should be shown: ' + readout.textContent);

// Pointer in inter-segment gap (t_s = 150s, between seg 0 [0..100] and seg 1 [200..300]) MUST NOT snap!
hit.dispatchEvent({ type: 'pointermove', clientX: 100 + 2 * (78 + 860 * (150 / 300)), clientY: 80 });
assert.strictEqual(xLine.getAttribute('visibility'), 'hidden');
assert.ok(readout.textContent.includes('not snapping across gap'), 'must report gap without snapping: ' + readout.textContent);

// Pointer in separator-row gap inside seg 0 (t_s = 65s, between 40s and 90s around separator at 60s) MUST NOT snap!
hit.dispatchEvent({ type: 'pointermove', clientX: 100 + 2 * (78 + 860 * (65 / 300)), clientY: 80 });
assert.strictEqual(xLine.getAttribute('visibility'), 'hidden');

// Point at t_s = 90s (after separator): disk must NOT carry over from before separator!
hit.dispatchEvent({ type: 'pointermove', clientX: 100 + 2 * (78 + 860 * (90 / 300)), clientY: 80 });
assert.strictEqual(xLine.getAttribute('visibility'), 'visible');
assert.ok(readout.textContent.includes('Disk —'), 'disk must not carry over across separator: ' + readout.textContent);

// 6. Keyboard navigation: Home, ArrowRight, End, Escape untouched
let prevented = false;
svg.dispatchEvent({ type: 'keydown', key: 'Home', preventDefault() { prevented = true; } });
assert.strictEqual(prevented, true);
assert.ok(readout.textContent.includes('0s'), readout.textContent);
svg.dispatchEvent({ type: 'keydown', key: 'End', preventDefault() {} });
assert.ok(readout.textContent.includes('4.8m'), readout.textContent);
let escPrevented = false;
svg.dispatchEvent({ type: 'keydown', key: 'Escape', preventDefault() { escPrevented = true; } });
assert.strictEqual(escPrevented, false, 'Escape must leave native dialog close untouched');

// 7. Dialog close removes scoped class
dialog.dispatchEvent({ type: 'close' });
assert.strictEqual(dialog.classList.contains('is-rt-profile'), false);

// 8. Verify URL.revokeObjectURL called after download tick
setTimeout(() => {
  assert.strictEqual(revoked.length, 2, 'URL.revokeObjectURL must be called for each CSV download');
  console.log('NODE_HARNESS_OK');
}, 20);
"""
        env = {
            **dict(
                PATH=str(Path(node_bin).parent),
                RT_PAYLOAD=payload_json,
                RT_SCRIPT=script_js,
                EXPECTED_HDR=EXPECTED_CSV_HEADER,
            )
        }
        proc = subprocess.run([node_bin, "-e", harness], env=env, text=True, capture_output=True, timeout=15)
        self.assertEqual(proc.returncode, 0, f"Node harness failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}")
        self.assertIn("NODE_HARNESS_OK", proc.stdout)

    def test_option_a_fourth_card_replaces_chr_coverage_and_folds_t2t_and_ref_pct(self):
        # Dead helper removed
        self.assertFalse(hasattr(ros, "_svg_chr_coverage_t2t"))

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)

        # 1) Layer C v1 mode inside 2x2 .ov-charts-grid
        vm_v1 = workspace(Path(tmp.name) / "v1", "success")
        vm_v1["lgz_summary"]["timing"]["resource_profile"] = _make_realistic_8tool_profile(n_rows=24)
        page_v1 = render_overview(vm_v1)

        # Exactly 4 chart cards inside .ov-charts-grid (excluding inert <template> modal cards); Runtime & Resources replaces Chr Coverage & T2T
        grid_block = page_v1.split('<div class="ov-charts-grid">', 1)[1].split('<script type="application/json" id="ov-stage-data">', 1)[0]
        grid_visible = re.sub(r'<template id="ov-runtime-modal".*?</template>', "", grid_block, flags=re.S)
        self.assertEqual(grid_visible.count('<article class="ov-chart-card'), 4)
        self.assertNotIn("Chr Coverage &amp; T2T", grid_visible)
        self.assertNotIn("染色体覆盖与 T2T", grid_visible)
        self.assertIn("Runtime &amp; Resources", grid_visible)
        self.assertIn("运行耗时与资源", grid_visible)
        self.assertIn("Details &amp; Curves ↗", grid_visible)
        self.assertIn("详情 &amp; 曲线 ↗", grid_visible)
        self.assertIn("ov-rt-mini-grid", grid_visible)
        self.assertIn("Peak Storage", grid_visible)
        # Standalone bottom runtime bar removed (runtime opener is inside the 4th <article class="ov-chart-card ov-rt-card">)
        after_grid = grid_visible.split("</article>")[-1]
        self.assertNotIn("ov-runtime-bar", after_grid)

        # Whole-genome T2T & Avg coverage folded into Chart 3 (Structural Completeness) header meta
        c3_card = grid_block.split("Structural Completeness", 1)[1].split("</article>", 1)[0]
        c3_head = c3_card.split("<svg", 1)[0]
        self.assertTrue("T2T " in c3_head or "Gap-free " in c3_head, c3_head)
        self.assertIn("Avg ", c3_head)
        self.assertIn("均覆盖 ", c3_head)

        # Per-chromosome vs Ref % folded into P1 .ov-chr-stats and stage_payload
        self.assertIn('class="ov-track-list" aria-label="Chromosome coverage"', page_v1)
        self.assertIn('data-ov-cov', page_v1)
        self.assertIn('title="Assembly / Ref:', page_v1)
        m_stage = re.search(r'<script type="application/json" id="ov-stage-data">(.*?)</script>', page_v1, re.S)
        self.assertIsNotNone(m_stage)
        stage_data = json.loads(m_stage.group(1))
        self.assertIn("ref", stage_data)
        self.assertTrue(all(v > 0 for v in stage_data["ref"].values()))
        first_stage = stage_data["stages"][stage_data["order"][0]]
        self.assertTrue(all("bp" in r for r in first_stage["rows"].values()))

        # 2) Legacy mode renders inside 4th card with legacy modal and zero fabricated v1 metrics
        vm_leg = workspace(Path(tmp.name) / "leg", "success")
        vm_leg["lgz_summary"]["timing"] = {
            "peak_rss_mb": 1024.0,
            "units": [{"unit": "q0", "stage": "q0", "status": "success", "execution": "computed", "elapsed_seconds": 35.0, "peak_rss_mb": 1024.0}],
        }
        page_leg = render_overview(vm_leg)
        self.assertIn("ov-rt-card-btn is-legacy", page_leg)
        self.assertIn('aria-label="Unit duration breakdown"', page_leg)
        self.assertNotIn('data-rt-profile="1"', page_leg)

        # 3) No timing data at all renders symmetric empty-state inside 4th card
        vm_empty = workspace(Path(tmp.name) / "empty", "success")
        vm_empty["lgz_summary"]["timing"] = {}
        vm_empty["refinement_summary"]["tools"] = []
        vm_empty["manual_summary"] = {"batches": []}
        page_empty = render_overview(vm_empty)
        self.assertIn("ov-rt-card-empty", page_empty)
        self.assertIn("No runtime or resource telemetry recorded", page_empty)
        self.assertIn("暂无运行耗时与资源记录", page_empty)

        # 4) No reference tracks (e.g., Mode B/C without external reference) omits vs Ref % and Avg coverage cleanly
        vm_noref = workspace(Path(tmp.name) / "noref", "success")
        vm_noref["lgz_summary"]["reference_tracks"] = {}
        page_noref = render_overview(vm_noref)
        p1_noref = page_noref.split('class="ov-track-list"', 1)[1].split('<div class="ov-subblock">', 1)[0]
        self.assertNotIn("data-ov-cov", p1_noref)
        self.assertNotIn('class="ov-chr-cov', page_noref)
        c3_noref = page_noref.split("Structural Completeness", 1)[1].split("<svg", 1)[0]
        self.assertNotIn("Avg ", c3_noref)
        self.assertNotIn("均覆盖 ", c3_noref)

        # 5) Dynamic stage switching updates data-ov-cov via Node harness
        node_bin = shutil.which("node")
        if node_bin:
            script_js = re.search(r"<script[^>]*>(.*)</script>", SCRIPT, re.S).group(1)
            stage_data_custom = {
                "domain": 1000,
                "active": "q3",
                "order": ["q0", "q3"],
                "ref": {"chr1": 1000},
                "stages": {
                    "q0": {"tag": "q0", "zh": "q0", "en": "q0", "href": "#q0", "jump_zh": "q0", "jump_en": "q0", "show_tel": False, "is_final": False,
                           "rows": {"chr1": {"l": "600 bp", "bp": 600, "g": 2, "s": [[0, 600, 0]]}}},
                    "q3": {"tag": "q3", "zh": "q3", "en": "q3", "href": "#q3", "jump_zh": "q3", "jump_en": "q3", "show_tel": True, "is_final": True,
                           "rows": {"chr1": {"l": "985 bp", "bp": 985, "g": 0, "s": [[0, 985, 0]]}}},
                },
                "tel": {},
                "cen": {},
            }
            js_test = r"""
const assert = require('assert');
class CL { constructor(a=[]) { this.s = new Set(a); } contains(c){return this.s.has(c);} toggle(c,f){const on=f===undefined?!this.s.has(c):!!f;if(on)this.s.add(c);else this.s.delete(c);return on;} }
class E {
  constructor(t, a={}) { this.tagName=t.toUpperCase(); this.attrs={}; this.dataset={}; this.classList=new CL(); this.children=[]; this.listeners={}; this.style={}; this.textContent=''; this.title=''; for (const [k,v] of Object.entries(a)) this.setAttribute(k,v); }
  setAttribute(k,v){ v=String(v); this.attrs[k]=v; if(k==='class') this.classList=new CL(v.split(/\s+/).filter(Boolean)); if(k.startsWith('data-')) this.dataset[k.slice(5).replace(/-([a-z])/g,(_,c)=>c.toUpperCase())]=v; }
  getAttribute(k){ return this.attrs[k] ?? null; }
  append(...ns){ for(const n of ns){ if(n&&n._f)this.append(...n.children); else this.children.push(n); } }
  appendChild(n){ this.append(n); return n; }
  replaceChildren(...ns){ this.children=[]; this.append(...ns); }
  addEventListener(ev,fn){ (this.listeners[ev]||=[]).push(fn); }
  dispatchEvent(ev){ for(const fn of (this.listeners[ev.type]||[])) fn(ev); }
  matches(sel){ const m=sel.match(/^\[([^=\]]+)(?:="([^"]*)")?\]$/); if(!m) return false; const cur=this.getAttribute(m[1]); return m[2]===undefined?cur!==null:cur===m[2]; }
  querySelectorAll(sel){ const out=[]; const w=n=>{ for(const c of n.children){ if(c.matches(sel)) out.push(c); w(c); } }; w(this); return out; }
  querySelector(sel){ return this.querySelectorAll(sel)[0]||null; }
}
const card = new E('section', { id: 'assembly-overview' });
const btnQ0 = new E('button', { 'data-ov-stage': 'q0', 'data-ov-idx': '0' });
const btnQ3 = new E('button', { 'data-ov-stage': 'q3', 'data-ov-idx': '1' });
const row = new E('details', { 'data-ov-chr': 'chr1' });
const lenEl = new E('small', { 'data-ov-len': '' });
const covEl = new E('small', { 'data-ov-cov': '' });
const gapEl = new E('small', { 'data-ov-gap': '' });
const rail = new E('span', { 'data-ov-rail': '' });
row.append(lenEl, covEl, gapEl, rail);
card.append(btnQ0, btnQ3, row);
const raw = new E('script', { id: 'ov-stage-data' });
raw.textContent = process.env.STAGE_JSON;
global.document = {
  getElementById(id){ return id==='assembly-overview'?card:(id==='ov-stage-data'?raw:null); },
  querySelector(){ return null; },
  createDocumentFragment(){ const f=new E('frag'); f._f=true; return f; },
  createElement(t){ return new E(t); },
  addEventListener(){},
};
new Function(process.env.RT_SCRIPT)();
btnQ0.dispatchEvent({ type: 'click' });
assert.strictEqual(covEl.textContent, '60.0%');
assert.strictEqual(covEl.classList.contains('is-low'), true);
assert.ok(covEl.title.includes('600 / 1,000 bp (60.0%)'), covEl.title);
btnQ3.dispatchEvent({ type: 'click' });
assert.strictEqual(covEl.textContent, '98.5%');
assert.strictEqual(covEl.classList.contains('is-low'), false);
assert.ok(covEl.title.includes('985 / 1,000 bp (98.5%)'), covEl.title);
console.log('STAGE_COV_OK');
"""
            p = subprocess.run(
                [node_bin, "-e", js_test],
                env={"PATH": str(Path(node_bin).parent), "STAGE_JSON": json.dumps(stage_data_custom), "RT_SCRIPT": script_js},
                text=True, capture_output=True, timeout=15,
            )
            self.assertEqual(p.returncode, 0, f"Stage cov Node test failed:\n{p.stdout}\n{p.stderr}")
            self.assertIn("STAGE_COV_OK", p.stdout)

    def test_coarse_card_and_fine_modal_stage_resource_profiles_with_node_hydration(self):
        rp = _make_realistic_8tool_profile(n_rows=120)
        # Simulate parallel q0 stage where per-attempt tree_peak_bytes/peak_cores are None,
        # verifying band x series hydration still populates Mem, Disk, Peak Cores & OS Threads.
        rp["unit_metrics"]["q0"][0]["tree_peak_bytes"] = None
        rp["unit_metrics"]["q0"][0]["single_max_rss_bytes"] = None
        rp["unit_metrics"]["q0"][0]["storage_peak_bytes"] = None
        rp["unit_metrics"]["q0"][0]["peak_cores"] = None
        rp["unit_metrics"]["q0"][0]["avg_cores"] = None
        rp["unit_metrics"]["q0"][0]["cpu_s"] = None
        html = _runtime_bar_html({"lgz_summary": {"timing": {"resource_profile": rp}}})
        self.assertIn('data-rt-stage-chart="coarse"', html)
        self.assertIn('data-rt-stage-profile="1"', html)
        self.assertIn('data-rt-stage-fine="1"', html)
        # Verify compact sf array in embedded JSON
        m = re.search(r'<script type="application/json" data-rt-json="1">(.*?)</script>', html)
        self.assertIsNotNone(m)
        payload = json.loads(m.group(1))
        sf = payload.get("sf") or []
        keys = [row[0] for row in sf]
        self.assertIn("q0", keys)
        self.assertIn("step1", keys)
        self.assertIn("gap.degap", keys)
        self.assertIn("tel.telseeker", keys)
        q0_row = next(row for row in sf if row[0] == "q0")
        # q0 row must have hydrated mem_gib (idx 2), peak_cores (idx 4), and peak_threads (idx 6) from series x bands
        self.assertIsNotNone(q0_row[2])
        self.assertGreater(q0_row[2], 0)
        self.assertIsNotNone(q0_row[4])
        self.assertGreater(q0_row[4], 0)
        self.assertGreaterEqual(len(q0_row), 7)
        self.assertGreater(q0_row[6], 0)

        node_bin = shutil.which("node")
        if node_bin:
            script_js = re.sub(r"</?script[^>]*>", "", SCRIPT).strip()
            js_test = r"""
const assert = require('assert');
class E {
  constructor(tag, attrs={}){ this.tag=tag; this.attrs={...attrs}; this.dataset={}; this.children=[]; this.innerHTML=''; this.textContent=''; this.listeners={};
    for(const [k,v] of Object.entries(attrs)){ if(k.startsWith('data-')) this.dataset[k.slice(5).replace(/-([a-z])/g,(_,c)=>c.toUpperCase())]=String(v); } }
  getAttribute(k){ return this.attrs[k] ?? null; }
  setAttribute(k,v){ this.attrs[k]=String(v); }
  append(...ns){ this.children.push(...ns); }
  addEventListener(ev,fn){ (this.listeners[ev]||=[]).push(fn); }
  matches(sel){
    if(sel.startsWith('script[')) sel=sel.slice(6);
    const m=sel.match(/^\[([^=\]]+)(?:="([^"]*)")?\]$/);
    if(!m) return false;
    const cur=this.getAttribute(m[1]);
    return m[2]===undefined ? cur!==null : cur===m[2];
  }
  querySelectorAll(sel){ const out=[]; const w=n=>{ for(const c of n.children){ if(c.matches(sel)) out.push(c); w(c); } }; w(this); return out; }
  querySelector(sel){ return this.querySelectorAll(sel)[0]||null; }
}
const root = new E('div', { 'data-rt-profile': '1' });
const fineHost = new E('div', { 'data-rt-stage-fine': '1' });
const raw = new E('script', { 'data-rt-json': '1' });
raw.textContent = process.env.PAYLOAD_JSON;
root.append(fineHost, raw);
global.document = {
  getElementById(){ return null; },
  querySelector(sel){ return sel === '.ov-rt-profile' ? root : null; },
  querySelectorAll(){ return []; },
  addEventListener(){},
};
new Function(process.env.RT_SCRIPT)();
assert.ok(fineHost.innerHTML.includes('data-rt-stage-chart="fine"'), 'missing fine SVG');
assert.ok(fineHost.innerHTML.includes('viewBox="0 0 960 '), 'missing 960 viewBox');
assert.ok(fineHost.innerHTML.includes('LGZ Step 1'), 'missing fine LGZ Step 1 row');
assert.ok(fineHost.innerHTML.includes('T)'), 'missing OS threads annotation in fine SVG');
console.log('FINE_STAGE_SVG_OK');
"""
            p = subprocess.run(
                [node_bin, "-e", js_test],
                env={"PATH": str(Path(node_bin).parent), "PAYLOAD_JSON": m.group(1), "RT_SCRIPT": script_js},
                text=True, capture_output=True, timeout=15,
            )
            self.assertEqual(p.returncode, 0, f"Fine stage SVG Node test failed:\n{p.stdout}\n{p.stderr}")
            self.assertIn("FINE_STAGE_SVG_OK", p.stdout)

    def test_legacy_gantt_39_units_covers_full_right_span_without_truncating_late_stages(self):
        # 5 ref + assign + 12 q0_chr in first 10m, then LGZ/telomere/package spanning to 1h46m
        import datetime as _dt
        t0 = _dt.datetime(2026, 12, 5, 19, 50, 0, tzinfo=_dt.timezone.utc)
        def _iso(sec):
            return (t0 + _dt.timedelta(seconds=sec)).strftime("%Y-%m-%dT%H:%M:%SZ")

        units = []
        for i in range(5):
            units.append({"unit": f"ref:DS{i+1}", "stage": "alignment", "status": "success", "execution": "computed",
                          "elapsed_seconds": 60.0, "peak_rss_mb": 12000.0, "started_at": _iso(i * 40), "ended_at": _iso(i * 40 + 60)})
        units.append({"unit": "assign", "stage": "alignment", "status": "success", "execution": "computed",
                      "elapsed_seconds": 30.0, "peak_rss_mb": 4000.0, "started_at": _iso(220), "ended_at": _iso(250)})
        for i in range(12):
            units.append({"unit": f"q0_chr:Chr{i+1:02d}", "stage": "q0", "status": "success", "execution": "computed",
                          "elapsed_seconds": 180.0, "peak_rss_mb": 18000.0, "started_at": _iso(260), "ended_at": _iso(440)})
        for i in range(12):
            units.append({"unit": f"chr:Chr{i+1:02d}", "stage": "lgz", "status": "success", "execution": "computed",
                          "elapsed_seconds": 30.0, "peak_rss_mb": 2000.0, "started_at": _iso(3200), "ended_at": _iso(3230)})
        late = [
            ("lgz_prepare", "lgz", 450, 600, 15000.0),
            ("grt_step1", "lgz", 600, 1800, 22000.0),
            ("grt_step2", "lgz", 1800, 2400, 19000.0),
            ("grt_step3", "lgz", 2400, 3200, 16000.0),
            ("telomere_refinement", "refinement", 3250, 6000, 14000.0),
            ("package_full", "delivery", 6000, 6360, 4000.0),
        ]
        for name, st, a, b, rss in late:
            units.append({"unit": name, "stage": st, "status": "success", "execution": "computed",
                          "elapsed_seconds": float(b - a), "peak_rss_mb": rss, "started_at": _iso(a), "ended_at": _iso(b)})
        html = _runtime_bar_html({"lgz_summary": {"timing": {"units": units}}})
        self.assertIn('data-rt-stage-chart="legacy"', html)
        self.assertIn("ref:* (5)", html)
        self.assertIn("q0_chr:* (12)", html)
        for late_name in ("grt_step1", "telomere_refinement", "package_full"):
            self.assertIn(late_name, html)
        # Verify the rightmost Gantt bar reaches the right edge (bx_g=128 + bw_g=312 = 440)
        gantt_m = re.search(r'aria-label="Execution timeline">(.*?)</svg>', html)
        self.assertIsNotNone(gantt_m)
        rects = re.findall(r'<rect x="([0-9.]+)" y="[0-9.]+" width="([0-9.]+)"', gantt_m.group(1))
        max_right = max(float(x) + float(w) for x, w in rects)
        self.assertGreaterEqual(max_right, 435.0, f"Gantt bars did not span right half (max_right={max_right})")

    def test_modal_decluttered_4kpi_sleek_envbar_and_default_collapsed_secondary_sections(self):
        rp = _make_realistic_8tool_profile(
            n_rows=40,
            cutoff="final",
            flags=["cache_unknown", "scope_partial", "storage_timeout"],
        )
        rp["environment"]["run_class"] = "fresh_unverified"
        rp["environment"]["cache_scope"] = "unknown"
        html = _runtime_bar_html({"lgz_summary": {"timing": {"resource_profile": rp}}})

        # Card #4 omits redundant quota/fresh_unverified footer on normal final runs
        card_btn = html.split("</button>", 1)[0]
        self.assertNotIn("ov-rt-card-foot", card_btn)

        # Modal top envbar is clean with zero routine telemetry badge spam
        env_row = html.split('<div class="ov-rt-env-row">', 1)[1].split("</div><details", 1)[0]
        self.assertNotIn("badge", env_row)
        self.assertNotIn("缓存状态未知", html)  # deduplicated against cache_scope == "unknown"

        # Routine notes & meters live cleanly inside default-collapsed audit disclosure
        self.assertIn('<details class="ov-rt-audit-details">', html)
        self.assertNotIn('<details class="ov-rt-audit-details" open', html)

        # Exactly 4 crisp KPI cards (no redundant Stage share or Pipeline coverage KPI cards)
        kpi_block = html.split('<div class="ov-rt-kpi-grid">', 1)[1].split("</div><section", 1)[0]
        self.assertEqual(kpi_block.count('<article class="ov-rt-kpi">'), 4)
        self.assertNotIn("Stage share", kpi_block)
        self.assertNotIn("Pipeline coverage", kpi_block)

        # Tool Comparison and Unit Details are default-collapsed <details class="ov-rt-fold">
        self.assertIn('<details class="ov-rt-fold" data-rt-fold="tools">', html)
        self.assertIn('<details class="ov-rt-fold" data-rt-fold="units">', html)
        self.assertNotIn('data-rt-fold="tools" open', html)
        self.assertNotIn('data-rt-fold="units" open', html)


if __name__ == "__main__":
    unittest.main()
