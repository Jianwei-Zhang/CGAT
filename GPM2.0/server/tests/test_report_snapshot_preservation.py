"""Regression tests for LGZ report snapshot preservation across --from-stage / packaging runs and overview fallback."""
from __future__ import annotations

import json
import re
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

PROJECT = Path(__file__).resolve().parents[2]
TOOLS = PROJECT / "server/tools"
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

from regenerate_reports import regenerate
from render_overview_report import render_overview
from render_overview_summary import overview_summary_card
from render_server_report import render as render_lgz
from report_lgz_data import collect as collect_lgz
from report_overview_data import build_overview_view_model
from report_scenarios_fixture import AT, RUN, text, workspace
from run_all_runner import PlanUnit
from run_orchestration import sha256_file
from server_report import ReportSession
from server_report_collect import final_summary, lgz_snapshot_matches_workspace, sequence_stats
from server_report_io import SCHEMA, read_json, write_json
from workspace_layout import WorkspaceLayout


def _extract_stage_data(html: str) -> dict:
    match = re.search(r'<script type="application/json" id="ov-stage-data">(.*?)</script>', html, re.S)
    if not match:
        raise AssertionError("missing ov-stage-data script block")
    return json.loads(match.group(1).replace("<\\/", "</"))


def _attach_lgz_checkpoints(root: Path, layout: WorkspaceLayout) -> dict:
    """Attach checkpoint JSONs and final_snapshot.json matching the fixture's LGZ outputs."""
    scientific = layout.path("report")
    final_sum = read_json(scientific / "final_summary.json")
    sv = final_sum["sequence_versions"]
    q3_sha = sv["q3"]["sha256"]
    q0_sha = sv["q0"]["sha256"]

    # Stamp input_fingerprint / q_output_sha256 into steps/grt-step{1,2,3}.json and checkpoints.
    for idx in (1, 2, 3):
        stage = f"step{idx}"
        q_in = f"q{idx - 1}"
        q_out = f"q{idx}"
        fp = f"fp-{stage}-fixture"
        step_path = scientific / f"steps/grt-{stage}.json"
        rec = read_json(step_path)
        rec["facts"]["result"].update(
            stage=stage,
            input_fingerprint=fp,
            q_input_sha256=sv[q_in]["sha256"],
            q_output_sha256=sv[q_out]["sha256"],
        )
        write_json(step_path, rec)
        write_json(
            layout.path(f"grt/checkpoints/{stage}.json"),
            {
                "stage": stage,
                "status": "success",
                "input_fingerprint": fp,
                "output_hashes": {layout.relative(f"grt/q/{q_out}.fa"): sv[q_out]["sha256"]},
            },
        )

    write_json(
        layout.path("grt/checkpoints/donor_freeze.json"),
        {
            "stage": "donor_freeze",
            "status": "success",
            "output_hashes": {layout.relative("grt/q/q0.fa"): q0_sha},
        },
    )
    write_json(
        layout.path("grt/checkpoints/finalize.json"),
        {
            "stage": "finalize",
            "status": "success",
            "output_hashes": {layout.relative("grt/q/q3.fa"): q3_sha},
        },
    )

    # Also populate q_segments in lgz_prepare step so q0_scene can be built from snapshot_tracks.
    q_rows = []
    for c in final_sum["final_path"]["chromosomes"]:
        cname = c["chr"]
        clen = c["q4_length"]
        for qv in ("q0", "q3"):
            q_rows.append(
                {
                    "q_version": qv,
                    "chr": cname,
                    "q_start": "1",
                    "q_end": str(clen),
                    "segment_kind": "source",
                    "dataset_name": "A",
                    "contig_name": cname,
                    "source_start": "1",
                    "source_end": str(clen),
                    "orientation": "+",
                }
            )
    text(
        layout.path("metadata/grt_q_segments.tsv"),
        "q_version\tchr\tq_start\tq_end\tsegment_kind\tdataset_name\tcontig_name\tsource_start\tsource_end\torientation\n"
        + "".join(
            "\t".join(row[k] for k in (
                "q_version", "chr", "q_start", "q_end", "segment_kind",
                "dataset_name", "contig_name", "source_start", "source_end", "orientation",
            ))
            + "\n"
            for row in q_rows
        ),
    )

    prep_step = scientific / "steps/002.json"
    prep_rec = read_json(prep_step)
    prep_rec["facts"]["tables"]["q_segments"] = {"available": True, "rows": q_rows}
    write_json(prep_step, prep_rec)

    write_json(
        scientific / "final_snapshot.json",
        {
            "schema_version": SCHEMA,
            "run_id": final_sum["run_id"],
            "available": True,
            "final_path": final_sum["final_path"],
            "final_q_version": final_sum["final_q_version"],
            "events": [],
            "sequence_versions": {"q0": sv["q0"], "q3": sv["q3"]},
            "q0_construction": final_sum["q0_construction"],
            "annotations": final_sum["annotations"],
        },
    )
    return final_sum


def _write_reduced_from_stage_report(layout: WorkspaceLayout, run_id: str, *, include_lgz_steps: bool = True):
    """Simulate a reduced report produced by the old buggy --from-stage refinement run."""
    report = layout.path("report")
    if report.exists():
        shutil.rmtree(report)
    (report / "steps").mkdir(parents=True)
    shutil.copyfile(TOOLS / "render_server_report.py", report / "render_report.py")

    step_defs = (
        [
            ("ref:A", "skipped", "not_run", "upstream_of_breakpoint"),
            ("assign", "skipped", "not_run", "upstream_of_breakpoint"),
            ("lgz_prepare", "skipped", "not_run", "upstream_of_breakpoint"),
            ("grt_step1", "skipped", "not_run", "upstream_of_breakpoint"),
            ("grt_step2", "skipped", "not_run", "upstream_of_breakpoint"),
            ("grt_step3", "skipped", "not_run", "upstream_of_breakpoint"),
            ("finalize_evidence", "skipped", "not_run", "upstream_of_breakpoint"),
            ("refinement", "success", "computed", None),
            ("telomere_refinement", "success", "computed", None),
            ("package_full", "success", "computed", None),
        ]
        if include_lgz_steps
        else [
            ("refinement", "success", "computed", None),
            ("telomere_refinement", "success", "computed", None),
            ("package_full", "success", "computed", None),
        ]
    )
    step_files = []
    for idx, (uid, st, exe, reason) in enumerate(step_defs, 1):
        rel = f"steps/{idx:03d}.json"
        rec = {
            "schema_version": SCHEMA,
            "run_id": run_id,
            "stage_id": uid,
            "title": uid,
            "status": st,
            "execution": exe,
            "runtime": {"elapsed_seconds": "0.000" if st == "skipped" else "5.0", "started_at": AT, "ended_at": AT},
        }
        if reason:
            rec["not_executed_reason"] = reason
        write_json(report / rel, rec)
        step_files.append(rel)

    write_json(
        report / "manifest.json",
        {
            "schema_version": SCHEMA,
            "run_id": run_id,
            "status": "success",
            "trusted_prefix": True,
            "workspace_name": layout.root.name,
            "started_at": "2026-12-10T01:00:00+00:00",
            "ended_at": "2026-12-10T01:05:00+00:00",
            "steps": step_files,
            "errors": [],
        },
    )
    write_json(
        report / "inputs.json",
        {
            "schema_version": SCHEMA,
            "run_id": run_id,
            "status": "success",
            "facts": {
                "datasets": [],
                "typed_reads": [{"technology": "hifi", "file_count": 1}],
                "parameters": {},
            },
        },
    )
    write_json(
        report / "final_summary.json",
        {
            "schema_version": SCHEMA,
            "run_id": run_id,
            "available": False,
            "final_q_version": "q3",
            "sequence_versions": {},
            "outcome_summary": {},
        },
    )
    render_lgz(report)


def _attach_telomere_batch(layout: WorkspaceLayout, batch: str = "9" * 32) -> None:
    """Attach a valid post-gap telomere refinement summary so overview renders Q0 + LGZ + Gap + Telomere."""
    comp = {
        "schema": "cgat.telomere-comparison.v1",
        "batch": batch,
        "status": "completed",
        "parent": {"parent_id": "degap", "tool": "degap"},
        "census": {
            "before": {
                "chr1.L": {"present": True},
                "chr1.R": {"present": False},
                "chr2.L": {"present": True},
                "chr2.R": {"present": False},
            }
        },
        "tools": {"degap": {"status": "published", "new_positive": 1}},
        "server_default_by_end": {"chr1.R": "degap"},
        "accepted_by_end": {"chr1.R": ["degap"]},
        "ends": [{"chrom": "chr1", "side": "R", "tool": "degap", "decision": "accepted", "parent_present": False}],
    }
    write_json(layout.path(f"06_report/04_telomere/{batch}/comparison.json"), comp)
    proof_path = layout.path(f".runtime/telomere/batch-publication/{batch}.json")
    write_json(
        proof_path,
        {
            "batch": batch,
            "catalog": {},
            "publications": {},
            "delivery": {},
        },
    )
    write_json(layout.path(".runtime/telomere/current.json"), {"batch": batch, "sha256": sha256_file(proof_path)})


def _make_plan_units(root: Path, unit_ids: list[str]) -> list[PlanUnit]:
    units = []
    for uid in unit_ids:
        safe = uid.replace(":", "_")
        rel = f"commands/{safe}.sh"
        cmd = root / rel
        cmd.parent.mkdir(parents=True, exist_ok=True)
        cmd.write_text("#!/bin/bash\ntrue\n", encoding="utf-8")
        units.append(PlanUnit(uid, rel, "logs/run_all.log"))
    return units


class ReportSnapshotPreservationTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.parent = Path(self._tmp.name)
        self.root = self.parent / "ws"

    def test_from_stage_refinement_preserves_full_lgz_snapshot_and_overview(self):
        workspace(self.root, "success")
        layout = WorkspaceLayout.detect(self.root)
        _attach_lgz_checkpoints(self.root, layout)
        _attach_telomere_batch(layout)

        unit_ids = [
            "ref:A", "assign", "lgz_prepare", "grt_step1", "grt_step2", "grt_step3",
            "finalize_evidence", "refinement", "telomere_refinement", "package_full",
        ]
        units = _make_plan_units(self.root, unit_ids)
        session = ReportSession(self.root, units, "run-from-refinement", trust_prefix=True)
        for u in units[:7]:
            session.event("SKIP_BREAKPOINT", u, "elapsed=0.000s; not verified or executed",
                          {"state": "skipped", "elapsed_seconds": "0.000"})
        for u in units[7:]:
            session.event("START", u, "starting", {"state": "running"})
            session.event("SUCCESS", u, "done", {"state": "success", "elapsed_seconds": "1.0"})
        session.event("SUCCESS", None, "pipeline completed", None)
        session.finish()

        report = layout.path("report")
        snap = read_json(report / "final_snapshot.json")
        self.assertEqual(snap["run_id"], "run-from-refinement")
        self.assertEqual(snap["facts_source_run_id"], RUN)
        self.assertTrue(snap["available"])

        for stage in ("step1", "step2", "step3"):
            srec = read_json(report / f"steps/grt-{stage}.json")
            self.assertEqual(srec["run_id"], "run-from-refinement")
            self.assertEqual(srec["execution"], "cache_reused")
            self.assertEqual(srec["facts_source_run_id"], RUN)

        summary = read_json(report / "final_summary.json")
        self.assertTrue(summary["available"])
        self.assertIn("q0", summary["sequence_versions"])
        self.assertIn("q3", summary["sequence_versions"])
        self.assertTrue((report / "report.html").is_file())

        vm = build_overview_view_model(self.root)
        lgz = vm["lgz_summary"]
        self.assertEqual(lgz["run_id"], "run-from-refinement")
        self.assertEqual(set(lgz["sequence_versions"]), {"q0", "q1", "q2", "q3"})
        self.assertEqual(set(lgz["stage_events"]), {"step1", "step2", "step3"})
        self.assertTrue(lgz["chromosomes"])
        self.assertIsNotNone(lgz["q0_scene"])

        html = render_overview(vm)
        self.assertNotIn("暂无阶段 Gap 数据", html)
        self.assertNotIn("No stage gap data", html)
        sdata = _extract_stage_data(html)
        self.assertEqual(sdata["order"], ["q0", "q3", "gap_refine", "final"])
        self.assertIn('aria-label="Gap trajectory"', html)

    def test_chained_from_stage_after_old_reduced_run_recovers_from_history(self):
        workspace(self.root, "success")
        layout = WorkspaceLayout.detect(self.root)
        _attach_lgz_checkpoints(self.root, layout)

        # Archive Run 1 (complete LGZ) into .runtime/history/reports/ and leave an OLD buggy reduced Run 2 as current.
        hist_r1 = layout.path(".report_history") / f"{RUN}-11111111"
        hist_r1.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(layout.path("report"), hist_r1)
        _write_reduced_from_stage_report(layout, "run-2-reduced-old")

        # Now Run 3 runs --from-stage telomere_refinement with the fixed ReportSession.
        unit_ids = [
            "ref:A", "assign", "lgz_prepare", "grt_step1", "grt_step2", "grt_step3",
            "finalize_evidence", "refinement", "telomere_refinement", "package_full",
        ]
        units = _make_plan_units(self.root, unit_ids)
        session = ReportSession(self.root, units, "run-3-telomere", trust_prefix=True)
        for u in units[:8]:
            session.event("SKIP_BREAKPOINT", u, "elapsed=0.000s; not verified or executed",
                          {"state": "skipped", "elapsed_seconds": "0.000"})
        for u in units[8:]:
            session.event("START", u, "starting", {"state": "running"})
            session.event("SUCCESS", u, "done", {"state": "success", "elapsed_seconds": "1.0"})
        session.event("SUCCESS", None, "pipeline completed", None)
        session.finish()

        report = layout.path("report")
        snap = read_json(report / "final_snapshot.json")
        self.assertEqual(snap["run_id"], "run-3-telomere")
        self.assertEqual(snap["facts_source_run_id"], RUN)
        self.assertEqual(
            {p.stem for p in (report / "steps").glob("grt-*.json")},
            {"grt-step1", "grt-step2", "grt-step3"},
        )
        summary = read_json(report / "final_summary.json")
        self.assertTrue(summary["available"])
        self.assertIn("q0", summary["sequence_versions"])
        self.assertIn("q3", summary["sequence_versions"])

    def test_downstream_only_package_plan_preserves_verified_lgz_snapshot(self):
        workspace(self.root, "success")
        layout = WorkspaceLayout.detect(self.root)
        _attach_lgz_checkpoints(self.root, layout)

        units = _make_plan_units(self.root, ["package_full", "package_light"])
        session = ReportSession(self.root, units, "run-package-only", trust_prefix=True)
        for u in units:
            session.event("START", u, "starting", {"state": "running"})
            session.event("SUCCESS", u, "done", {"state": "success", "elapsed_seconds": "0.5"})
        session.event("SUCCESS", None, "pipeline completed", None)
        session.finish()

        report = layout.path("report")
        summary = read_json(report / "final_summary.json")
        self.assertTrue(summary["available"])
        self.assertEqual(summary["run_id"], "run-package-only")
        self.assertIn("q0", summary["sequence_versions"])
        self.assertIn("q3", summary["sequence_versions"])
        self.assertEqual(
            {p.stem for p in (report / "steps").glob("grt-*.json")},
            {"grt-step1", "grt-step2", "grt-step3"},
        )

    def test_regenerate_existing_reduced_workspace_recovers_from_history_without_fasta_reads(self):
        workspace(self.root, "success")
        layout = WorkspaceLayout.detect(self.root)
        _attach_lgz_checkpoints(self.root, layout)
        _attach_telomere_batch(layout)

        # Simulate an already-affected workspace (like 03_Solanum / 04_maize_LH244):
        # archive the earlier complete LGZ report, then place a reduced refinement-only snapshot in 06_report/01_lgz.
        hist_r1 = layout.path(".report_history") / f"{RUN}-22222222"
        hist_r1.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(layout.path("report"), hist_r1)
        _write_reduced_from_stage_report(layout, "run-reduced-current")

        orig_open = Path.open

        def no_fasta_guard(path_self, *args, **kwargs):
            if path_self.is_relative_to(self.root) and path_self.suffix in (".fa", ".fasta", ".fq", ".zip", ".gz"):
                self.fail(f"must not open source sequence/archive during recovery: {path_self}")
            return orig_open(path_self, *args, **kwargs)

        out_dir = self.parent / "regenerated"
        with patch.object(Path, "open", no_fasta_guard):
            regenerate(self.root, out_dir)
            vm = build_overview_view_model(self.root)

        lgz = vm["lgz_summary"]
        self.assertEqual(lgz["run_id"], "run-reduced-current")
        self.assertEqual(lgz["snapshot_source_run_id"], RUN)
        self.assertEqual(set(lgz["sequence_versions"]), {"q0", "q1", "q2", "q3"})
        self.assertEqual(set(lgz["stage_events"]), {"step1", "step2", "step3"})
        self.assertTrue(lgz["chromosomes"])
        self.assertIsNotNone(lgz["q0_scene"])

        html = (out_dir / "report.html").read_text(encoding="utf-8")
        self.assertNotIn("暂无阶段 Gap 数据", html)
        self.assertNotIn("No stage gap data", html)
        sdata = _extract_stage_data(html)
        self.assertEqual(sdata["order"], ["q0", "q3", "gap_refine", "final"])
        self.assertIn('aria-label="Gap trajectory"', html)

    def test_regenerate_existing_reduced_workspace_recovers_from_published_metadata_when_history_absent(self):
        workspace(self.root, "success")
        layout = WorkspaceLayout.detect(self.root)
        _attach_lgz_checkpoints(self.root, layout)
        # Seed persistent report-statistics cache for q0.fa and q3.fa before removing history.
        q0_fa = layout.path("grt/q/q0.fa")
        q0_fa.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(layout.path("grt/q/q3.fa"), q0_fa)
        sequence_stats(self.root, q0_fa, gap_positions=True)
        sequence_stats(self.root, layout.path("grt/q/q3.fa"), gap_positions=True)

        # Replace 06_report/01_lgz with reduced snapshot and ensure .report_history is empty.
        hist_dir = layout.path(".report_history")
        if hist_dir.exists():
            shutil.rmtree(hist_dir)
        _write_reduced_from_stage_report(layout, "run-reduced-no-history")

        orig_open = Path.open

        def no_fasta_guard(path_self, *args, **kwargs):
            if path_self.is_relative_to(self.root) and path_self.suffix in (".fa", ".fasta", ".fq", ".zip", ".gz"):
                self.fail(f"must not open source sequence/archive during metadata fallback: {path_self}")
            return orig_open(path_self, *args, **kwargs)

        with patch.object(Path, "open", no_fasta_guard):
            vm = build_overview_view_model(self.root)

        lgz = vm["lgz_summary"]
        self.assertEqual(lgz["run_id"], "run-reduced-no-history")
        self.assertIn("q0", lgz["sequence_versions"])
        self.assertIn("q3", lgz["sequence_versions"])
        self.assertTrue(lgz["chromosomes"])
        self.assertIsNotNone(lgz["q0_scene"])

        html = render_overview(vm)
        self.assertNotIn("暂无阶段 Gap 数据", html)
        sdata = _extract_stage_data(html)
        self.assertEqual(sdata["order"], ["q0", "q3", "final"])
        self.assertIn('aria-label="Gap trajectory"', html)

    def test_failed_lgz_run_never_leaks_stale_q4_or_historical_snapshot(self):
        workspace(self.root, "success")
        layout = WorkspaceLayout.detect(self.root)
        _attach_lgz_checkpoints(self.root, layout)

        # Run 2 fails at grt_step2 (grt_step3 remains pending) while Run 1 sits in .report_history.
        units = _make_plan_units(self.root, ["lgz_prepare", "grt_step1", "grt_step2", "grt_step3"])
        session = ReportSession(self.root, units, "run-failed-step2", trust_prefix=True)
        session.event("SKIP_VALID", units[0], "cached", {"state": "success", "elapsed_seconds": "0.000"})
        session.event("SKIP_VALID", units[1], "cached", {"state": "success", "elapsed_seconds": "0.000"})
        session.event("START", units[2], "starting", {"state": "running"})
        session.event("FAILED", units[2], "deliberate step2 failure", {"state": "failed", "exit_code": "19"})
        session.finish("step2 failed")

        report = layout.path("report")
        self.assertFalse((report / "final_snapshot.json").exists())
        summary = read_json(report / "final_summary.json")
        self.assertFalse(summary.get("available", False))
        self.assertNotIn("q3", summary.get("sequence_versions", {}))
        self.assertNotIn("q4", summary.get("sequence_versions", {}))

        lgz = collect_lgz(layout)
        self.assertEqual(lgz["status"], "failed")
        self.assertEqual(lgz["chromosomes"], [])
        self.assertNotIn("q3", lgz["sequence_versions"])
        self.assertNotIn("snapshot_source_run_id", lgz)

        vm = build_overview_view_model(self.root, mode="lgz_failed")
        self.assertEqual(vm["meta"]["mode"], "lgz_failed")
        self.assertEqual(vm["final_versions"], [])

    def test_mismatched_history_snapshot_is_rejected_by_workspace_binding(self):
        workspace(self.root, "success")
        layout = WorkspaceLayout.detect(self.root)
        _attach_lgz_checkpoints(self.root, layout)

        hist_r1 = layout.path(".report_history") / f"{RUN}-33333333"
        hist_r1.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(layout.path("report"), hist_r1)

        # Mutate published metadata/grt_final_path.json so historical snapshot no longer matches workspace.
        fp_path = layout.path("metadata/grt_final_path.json")
        mutated = read_json(fp_path)
        mutated["chromosomes"][0]["q4_sha256"] = "0" * 64
        write_json(fp_path, mutated)

        hist_final = read_json(hist_r1 / "final_summary.json")
        self.assertFalse(lgz_snapshot_matches_workspace(self.root, hist_final, layout=layout))

        _write_reduced_from_stage_report(layout, "run-reduced-mismatched")
        lgz = collect_lgz(layout)
        self.assertNotIn("snapshot_source_run_id", lgz)

    def test_tampered_final_summary_refuses_historical_fallback(self):
        workspace(self.root, "success")
        layout = WorkspaceLayout.detect(self.root)
        _attach_lgz_checkpoints(self.root, layout)

        hist_r1 = layout.path(".report_history") / f"{RUN}-44444444"
        hist_r1.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(layout.path("report"), hist_r1)
        _write_reduced_from_stage_report(layout, "run-tampered")

        # Tamper run_id inside current final_summary.json.
        fsum_path = layout.path("report") / "final_summary.json"
        fsum = read_json(fsum_path)
        fsum["run_id"] = "different-run"
        write_json(fsum_path, fsum)

        lgz = collect_lgz(layout)
        self.assertIn("final_summary.json: missing_or_invalid", lgz["diagnostics"])
        self.assertEqual(lgz["chromosomes"], [])
        self.assertNotIn("snapshot_source_run_id", lgz)

    def test_render_overview_summary_handles_q4_and_original_loci_fallback(self):
        vm = {
            "meta": {"mode": "full_pipeline"},
            "final_versions": [
                {
                    "tool": "degap",
                    "edits": 1,
                    "tracks": [
                        {
                            "chr": "chr1",
                            "length": 1000,
                            "parts": [
                                {"start": 0, "end": 400, "kind": "source", "source": {"dataset": "A"}},
                                {"start": 400, "end": 500, "kind": "source", "edit": "e1", "gaps": ["g1"]},
                                {"start": 500, "end": 1000, "kind": "source", "source": {"dataset": "A"}},
                            ],
                        }
                    ],
                }
            ],
            "refinement_summary": {
                "original_loci": [{"gap_id": "g1", "chromosome": "chr1", "start": 400, "end": 500}],
                "tools": [
                    {
                        "tool": "degap",
                        "status": "published",
                        "counts": {"closed": 1, "partial": 0, "rejected": 0, "unfilled": 0},
                        "gap_decisions": {"g1": {"state": "closed"}},
                    }
                ],
            },
            "lgz_summary": {
                "sequence_versions": {},
                "chromosomes": [],
                "inputs": {"assemblies": [{"name": "A"}]},
            },
        }
        html = overview_summary_card(vm)
        self.assertNotIn("暂无阶段 Gap 数据", html)
        self.assertIn('aria-label="Gap trajectory"', html)

        # Legacy q4 key in sequence_versions also renders cleanly.
        vm["lgz_summary"]["sequence_versions"] = {
            "q0": {"sequence_count": 1, "length_bp": 1000, "gap_count": 3, "gap_bp": 300, "n50_bp": 1000},
            "q4": {"sequence_count": 1, "length_bp": 1000, "gap_count": 1, "gap_bp": 100, "n50_bp": 1000},
        }
        html_q4 = overview_summary_card(vm)
        self.assertNotIn("暂无阶段 Gap 数据", html_q4)
        self.assertIn('aria-label="Gap trajectory"', html_q4)

    def test_partial_refinement_failure_reduced_report_still_recovers_verified_lgz_history(self):
        workspace(self.root, "partial")
        layout = WorkspaceLayout.detect(self.root)
        _attach_lgz_checkpoints(self.root, layout)

        hist_r1 = layout.path(".report_history") / f"{RUN}-55555555"
        hist_r1.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(layout.path("report"), hist_r1)
        _write_reduced_from_stage_report(layout, "run-partial-ref-fail")

        # Mark refinement as failed and manifest as failed (partial refinement tool failure).
        report = layout.path("report")
        m = read_json(report / "manifest.json")
        m["status"] = "failed"
        write_json(report / "manifest.json", m)
        ref_step = read_json(report / "steps/008.json")
        self.assertEqual(ref_step["stage_id"], "refinement")
        ref_step["status"] = "failed"
        write_json(report / "steps/008.json", ref_step)

        vm = build_overview_view_model(self.root)
        self.assertEqual(vm["meta"]["mode"], "full_pipeline")
        lgz = vm["lgz_summary"]
        self.assertEqual(lgz["snapshot_source_run_id"], RUN)
        self.assertEqual(set(lgz["sequence_versions"]), {"q0", "q1", "q2", "q3"})
        html = render_overview(vm)
        self.assertNotIn("暂无阶段 Gap 数据", html)
        self.assertIn('aria-label="Gap trajectory"', html)

    def test_cache_reused_reduced_report_after_prior_reduced_run_recovers_history(self):
        workspace(self.root, "success")
        layout = WorkspaceLayout.detect(self.root)
        _attach_lgz_checkpoints(self.root, layout)

        hist_r1 = layout.path(".report_history") / f"{RUN}-66666666"
        hist_r1.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(layout.path("report"), hist_r1)
        _write_reduced_from_stage_report(layout, "run-cache-reused-reduced")

        # Simulate a normal fast-prefix resume (SKIP_VALID -> status="success", execution="cache_reused")
        # that inherited nothing from an immediately preceding buggy reduced run.
        report = layout.path("report")
        for idx in range(1, 8):
            p = report / f"steps/{idx:03d}.json"
            rec = read_json(p)
            rec["status"] = "success"
            rec["execution"] = "cache_reused"
            rec.pop("not_executed_reason", None)
            write_json(p, rec)

        lgz = collect_lgz(layout)
        self.assertEqual(lgz["snapshot_source_run_id"], RUN)
        self.assertEqual(set(lgz["sequence_versions"]), {"q0", "q1", "q2", "q3"})
        self.assertTrue(lgz["chromosomes"])

    def test_skipped_assign_recovers_chr_groups_from_metadata_on_collect_and_session(self):
        workspace(self.root, "success")
        layout = WorkspaceLayout.detect(self.root)
        _attach_lgz_checkpoints(self.root, layout)
        text(
            layout.path("metadata/chr_assignments.tsv"),
            "dataset_name\tseq_name\tassigned_chr_name\tseq_length_bp\tsource_orientation\tsupport_percent\n"
            "A\tchr1\tchr1\t1000\t+\t100.0\n",
        )

        # Simulate a --from-stage resume where assign was upstream_of_breakpoint with no prior facts
        # (and no .report_history snapshot to fall back to), while metadata/chr_assignments.tsv is intact.
        report = layout.path("report")
        assign_step = None
        for p in sorted((report / "steps").glob("*.json")):
            rec = read_json(p)
            if rec.get("stage_id") == "assign":
                assign_step = p
                rec["status"] = "skipped"
                rec["execution"] = "not_run"
                rec["not_executed_reason"] = "upstream_of_breakpoint"
                rec.pop("facts", None)
                write_json(p, rec)
                break
        self.assertIsNotNone(assign_step)

        lgz = collect_lgz(layout)
        self.assertIsInstance(lgz["assignment"]["groups"], list)
        self.assertTrue(lgz["assignment"]["groups"])
        self.assertEqual(lgz["assignment"]["groups"][0]["chr"], "chr1")
        html = render_lgz(report).read_text(encoding="utf-8")
        self.assertNotIn("未记录完整的分组成员表", html)
        self.assertIn("chr1", html)

        # Also verify cache_reused assign step without facts recovers from metadata/chr_assignments.tsv.
        rec = read_json(assign_step)
        rec["status"] = "success"
        rec["execution"] = "cache_reused"
        rec.pop("not_executed_reason", None)
        write_json(assign_step, rec)
        lgz_reused = collect_lgz(layout)
        self.assertIsInstance(lgz_reused["assignment"]["groups"], list)
        self.assertTrue(lgz_reused["assignment"]["groups"])

        # Verify ReportSession populates assign facts on SKIP_BREAKPOINT and trusted SKIP_VALID
        # even when prior report history has no assign facts.
        units = _make_plan_units(self.root, ["assign"])
        for ev, trust in (("SKIP_BREAKPOINT", False), ("SKIP_VALID", True)):
            session = ReportSession(self.root, units, f"run-assign-{ev.lower()}", trust_prefix=trust)
            session.event(
                ev,
                units[0],
                "skipped",
                {"state": "skipped" if ev == "SKIP_BREAKPOINT" else "success", "elapsed_seconds": "0.000"},
            )
            step_rec = read_json(report / "steps/001.json")
            self.assertIn("facts", step_rec)
            self.assertTrue(step_rec["facts"]["tables"]["assignments"]["rows"])


if __name__ == "__main__":
    unittest.main()
