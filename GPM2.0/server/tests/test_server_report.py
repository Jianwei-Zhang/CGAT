from __future__ import annotations

import copy
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

PROJECT = Path(__file__).resolve().parents[2]
TOOLS = PROJECT / "server/tools"
sys.path.insert(0, str(TOOLS))

from server_report import ReportSession, prepare_finish, prepare_start, record_grt_result
from server_report_collect import capture_final, final_summary, paf_summary, table as collect_report_table
from server_report_io import SCHEMA, digest, fasta_stats, read_json, write_json
from render_server_report import REPORT_PREVIEW_ROWS, project_report_facts, render
import test_run_all_runner as runner_fixture


class ServerReportTests(unittest.TestCase):
    def test_live_diagnostics_are_linked_without_hashing(self):
        from report_inventory import pickup
        from workspace_layout import WorkspaceLayout

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            layout = WorkspaceLayout(root, 1)
            (root / "logs").mkdir()
            for name in ("run_all.log", "status.tsv"):
                (root / "logs" / name).write_text("active\n")
            for verify in (False, True):
                with self.subTest(verify=verify), patch("report_inventory.sha256_file", side_effect=AssertionError):
                    rows = [r for r in pickup(layout, None, [], verify) if r["category"] == "diagnostics"]
                    self.assertEqual(len(rows), 2)
                    for row in rows:
                        self.assertEqual(row["status"], "observed")
                        self.assertTrue(row["href"])
                        self.assertEqual(row["size_bytes"], 7)
                        self.assertIsNone(row["sha256"])
                        self.assertIsNone(row["checksum_source"])

    def test_gap_legend_uses_the_same_hatching_as_path_segments(self):
        source = (TOOLS / "render_server_report.py").read_text()
        legend = re.search(r"\.legend-dot\.gap\{([^}]+)\}", source).group(1)
        segment = re.search(r"\.path-segment\.gap\{([^}]+)\}", source).group(1)
        background = lambda rule: re.search(r"background:([^;]+)", rule).group(1)
        self.assertEqual(background(legend), background(segment))
        self.assertIn("repeating-linear-gradient", background(legend))

    def test_legacy_and_current_cache_prefixes_are_reported_identically(self):
        for name in ("GRT", "LGZ"):
            with self.subTest(name=name), tempfile.TemporaryDirectory() as temporary:
                session = ReportSession(Path(temporary), [], "prefix-test")
                session.child_output(f"{name} step3 cache hit: cached artifacts", "grt_step3")
                self.assertEqual(session.cached_stages_by_unit["grt_step3"], {"step3"})

    def test_report_previews_preserve_exact_counts_and_do_not_mutate_audit(self):
        rows = [{"evidence_id": str(index), "detail": "audit-" + "x" * 2048} for index in range(1001)]
        facts = {"summary": {"event_count": len(rows)},
                 "tables": {"evidence": {"available": True, "source": "grt/evidence/step2/evidence.tsv", "rows": rows}},
                 "result": {"q_input_sha256": "original-hash", "evidence_rows": rows,
                            "events": [{"event_id": row["evidence_id"]} for row in rows],
                            "accepted_intervals": list(range(1001))}}
        original = copy.deepcopy(facts)
        projected = project_report_facts(facts)
        self.assertEqual(facts, original)
        evidence = projected["tables"]["evidence"]
        self.assertEqual(evidence["row_count"], 1001)
        self.assertEqual(len(evidence["rows"]), REPORT_PREVIEW_ROWS)
        self.assertTrue(evidence["preview_only"])
        self.assertEqual(projected["summary"]["event_count"], 1001)
        self.assertEqual(projected["result"]["report_array_counts"]["events"], 1001)
        self.assertEqual(projected["result"]["events"], facts["result"]["events"])
        self.assertEqual(projected["result"]["evidence_rows"]["row_count"], 1001)
        self.assertEqual(projected["result"]["q_input_sha256"], "original-hash")
        self.assertEqual(projected["result"]["accepted_intervals"], list(range(1001)))
        self.assertEqual(project_report_facts(projected), projected)

    def test_all_published_events_remain_available_for_final_reconciliation(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            report = root / "report"
            write_json(report / "manifest.json", {"schema_version": SCHEMA, "run_id": "many-events"})
            events = [{"event_id": f"event-{index}", "stage": "step2", "status": "rejected"} for index in range(1001)]
            write_json(report / "steps/grt-step2.json", {"facts": project_report_facts({"result": {"events": events}})})
            summary = final_summary(root, report)
            self.assertEqual(summary["process_summary"]["event_count"], 1001)
            self.assertEqual(len(summary["event_reconciliation"]), 1001)

    def test_large_legacy_report_embeds_previews_once_with_provenance(self):
        helper = runner_fixture.RunAllRunnerTests()
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            server = helper.make_workspace(root, [("one", "true")])
            self.assertEqual(helper.run_runner(server).returncode, 0)
            report = server / "report"
            manifest = read_json(report / "manifest.json")
            path = report / manifest["steps"][0]
            record = read_json(path)
            rows = [{"evidence_id": str(index), "detail": "x" * 2048} for index in range(1001)]
            record["facts"] = {"summary": {"total_evidence_rows": len(rows)},
                "tables": {"evidence": {"available": True, "source": "metadata/grt_evidence_registry.tsv", "rows": rows}},
                "result": {"evidence_rows": rows}}
            write_json(path, record)
            before = path.read_bytes()
            render(report)
            html = (report / "report.html").read_text()
            embedded = re.search(r'<script id="report-data" type="application/json">(.*?)</script>', html, re.S)
            data = json.loads(embedded[1])
            evidence = data["payload"]["steps"][0]["facts"]["tables"]["evidence"]
            self.assertEqual(evidence["row_count"], 1001)
            self.assertEqual(len(data["tables"][evidence["rows"]["table_index"]]), REPORT_PREVIEW_ROWS)
            self.assertLess((report / "report.html").stat().st_size, 700_000)
            self.assertIn("前 200 / 共 1,001 条", html)
            self.assertIn("metadata/grt_evidence_registry.tsv", html)
            self.assertIn("服务器工作目录", html)
            self.assertNotIn("下载完整 JSON", html)
            self.assertEqual(path.read_bytes(), before, "rendering must not overwrite legacy audit snapshots")

    def test_streaming_table_preview_keeps_full_counts_and_full_default(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            path = root / "evidence.tsv"
            path.write_text("id\tnote\n" + "".join(f"{index}\tvalue-{index}\n" for index in range(1001)))
            before = path.read_bytes()
            preview = collect_report_table(root, "evidence.tsv", row_limit=REPORT_PREVIEW_ROWS)
            self.assertEqual(preview["row_count"], 1001)
            self.assertEqual(len(preview["rows"]), REPORT_PREVIEW_ROWS)
            self.assertEqual(len(collect_report_table(root, "evidence.tsv")["rows"]), 1001)
            self.assertEqual(path.read_bytes(), before)

    def test_fasta_gap_boundaries_n50_and_paf_union(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            fasta = root / "input.fa"
            fasta.write_text(">a\nAA" + "N" * 60 + "\n" + "n" * 40 + "C\n>b\n" + "N" * 99 + "\n")
            value = fasta_stats(fasta)
            self.assertEqual((value["sequence_count"], value["length_bp"], value["n50_bp"]), (2, 202, 103))
            self.assertEqual((value["n_bp"], value["gap_count"], value["gap_bp"]), (199, 1, 100))
            positioned = fasta_stats(fasta, gap_positions=True)
            self.assertEqual([r["gap_intervals"] for r in positioned["sequences"]], [[[2, 102]], []])
            self.assertNotIn("gap_intervals", value["sequences"][0])
            paf = root / "x.paf"
            paf.write_text("a\t103\t0\t70\t+\tref\t200\t0\t70\t70\t70\t60\n"
                           "a\t103\t30\t100\t+\tref\t200\t30\t100\t70\t70\t60\n")
            self.assertEqual(paf_summary(paf)["queries"][0]["aligned_bp"], 100)
            self.assertFalse(paf_summary(root / "missing.paf")["available"])

    def test_failure_preserves_error_pending_stages_and_isolates_prior_results(self):
        helper = runner_fixture.RunAllRunnerTests()
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            server = helper.make_workspace(root, [("first", "echo 'specific failure' >&2; exit 17"), ("last", "true")])
            (server / "metadata/grt_final_path.json").write_text('{"chromosomes":[{"chr":"STALE"}]}')
            result = helper.run_runner(server)
            self.assertEqual(result.returncode, 17, result.stderr)
            manifest = read_json(server / "report/manifest.json")
            self.assertEqual(manifest["status"], "failed")
            records = [read_json(server / "report" / path) for path in manifest["steps"]]
            self.assertEqual([r["status"] for r in records], ["failed", "pending"])
            self.assertIn("specific failure", records[0]["output_tail"])
            html = (server / "report/report.html").read_text()
            self.assertNotIn("STALE", html)
            self.assertFalse((root / "gpm_server.report.zip").exists())
            self.assertFalse((root / "gpm_server.report.html").exists())
            self.assertIn("No delivery package is declared final for this run.", result.stdout)

    def test_outer_cache_and_independent_regeneration(self):
        helper = runner_fixture.RunAllRunnerTests()
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            server = helper.make_workspace(root, [("ref:ds", "mkdir -p runs/ds_vs_ref\n"
                "printf 'query\\t10\\t0\\t10\\t+\\ttarget\\t12\\t1\\t11\\t10\\t10\\t60\\tcg:Z:10M\\n' > runs/ds_vs_ref/result.paf\n"
                "echo fixture > runs/ds_vs_ref/tool_version.txt")])
            environment = helper.configure_reference_inputs(server, root, ["ds"])
            self.assertEqual(helper.run_runner(server, env=environment).returncode, 0)
            first_id = read_json(server / "report/manifest.json")["run_id"]
            again = helper.run_runner(server, env=environment)
            self.assertEqual(again.returncode, 0, again.stderr)
            self.assertEqual(read_json(server / "report/steps/001.json")["execution"], "cache_reused")
            self.assertNotEqual(first_id, read_json(server / "report/manifest.json")["run_id"])
            self.assertTrue(list((server / ".report_history").glob(first_id + "*")))
            copied = root / "standalone"
            shutil.copytree(server / "report", copied)
            expected = (copied / "report.html").read_bytes()
            shutil.rmtree(server)
            (copied / "report.html").unlink()
            result = subprocess.run([sys.executable, "-I", str(copied / "render_report.py")],
                                    cwd=root, capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(expected, (copied / "report.html").read_bytes())

    def test_renderer_escapes_input_and_rejects_mixed_run_and_external_paths(self):
        helper = runner_fixture.RunAllRunnerTests()
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            server = helper.make_workspace(root, [("one", "true")])
            self.assertEqual(helper.run_runner(server).returncode, 0)
            report = server / "report"
            data = read_json(report / "inputs.json")
            attack = '</script><script>window.injected=1</script><img src="https://example.org/x">'
            data["sources"] = [{"name": attack}]
            write_json(report / "inputs.json", data)
            render(report)
            html = (report / "report.html").read_text()
            self.assertNotIn(attack, html)
            self.assertNotRegex(html, r'<(?:script|link|img)\b[^>]*(?:src|href)="https?://')
            embedded = re.search(r'<script id="report-data" type="application/json">(.*?)</script>', html, re.S)
            self.assertEqual(json.loads(embedded[1])["payload"]["inputs"]["sources"][0]["name"], attack)
            manifest = read_json(report / "manifest.json")
            record = read_json(report / manifest["steps"][0])
            record["run_id"] = "other"
            write_json(report / manifest["steps"][0], record)
            with self.assertRaisesRegex(ValueError, "mixed invocation"):
                render(report)
            manifest["steps"] = ["../metadata/report_inputs.json"]
            write_json(report / "manifest.json", manifest)
            with self.assertRaisesRegex(ValueError, "escapes"):
                render(report)

    def test_preparation_records_all_typed_reads_and_legacy_reads(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            paths = [root / name for name in ("h1.fq", "h2.fq", "h3.fq", "ont.fq", "legacy.fq")]
            for i, path in enumerate(paths):
                path.write_text("A" * (i + 1))
            prepare_start(root, ["--hifi", str(paths[0]), str(paths[1]), "--hifi", str(paths[2]),
                                 "--ont", str(paths[3]), "--reads", str(paths[4]), "--threads", "4"])
            sources = read_json(root / "metadata/report_inputs.json")["sources"]
            self.assertEqual([row["original_path"] for row in sources], [str(path) for path in paths])
            self.assertEqual([row["option"] for row in sources], ["--hifi"] * 3 + ["--ont", "--reads"])
            self.assertEqual([row["size_bytes"] for row in sources], [1, 2, 3, 4, 5])

    def test_preparation_failure_invalidates_old_input_snapshot(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            write_json(root / "metadata/report_inputs.json", {"facts": {"old": True}})
            prepare_start(root, ["--ref", "ref", "missing.fa"])
            prepare_finish(root, 3)
            snapshot = read_json(root / "metadata/report_inputs.json")
            self.assertEqual(snapshot["status"], "failed")
            self.assertEqual(snapshot["facts"], {})
            self.assertEqual(read_json(root / "report/manifest.json")["status"], "failed")

    def test_delivery_archives_embed_final_portable_report(self):
        helper = runner_fixture.RunAllRunnerTests()
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            server = helper.make_workspace(root, [("package_full", "true"), ("package_light", "true")])
            (root / "gpm_server.report.zip").write_text("legacy report ZIP", encoding="utf-8")
            (root / "gpm_server.report.html").write_text("legacy report HTML", encoding="utf-8")
            shutil.copytree(PROJECT / "tests/fixtures/grt_contract_v2/valid/gpm_server", server, dirs_exist_ok=True)
            shutil.copytree(TOOLS, server / ".prepare_lib/tools", ignore=shutil.ignore_patterns("__pycache__"))
            shutil.copytree(PROJECT / "server/contracts", server / ".prepare_lib/contracts")
            for unit, name in [("package_full", "package_full_zip.sh"), ("package_light", "package_light_zip.sh")]:
                shutil.copyfile(PROJECT / "server/templates" / name, server / name)
                (server / "commands" / (unit + ".sh")).write_text("#!/bin/bash\nexec bash " + shlex.quote(str(server / name)) + "\n")
            result = helper.run_runner(server)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            for filename, archive_name in (
                ("001.json", "gpm_server.zip"),
                ("002.json", "gpm_server.light.zip"),
            ):
                record = read_json(server / "report/steps" / filename)
                facts = record["facts"]
                self.assertTrue(facts["summary"]["staging_ready"])
                self.assertGreater(facts["summary"]["payload_file_count"], 0)
                self.assertGreater(facts["summary"]["payload_size_bytes"], 0)
                self.assertIn("compressed together once", facts["notes"][0])
                path = root / archive_name
                with zipfile.ZipFile(path) as archive:
                    self.assertIsNone(archive.testzip())
                    self.assertIn("gpm_server/report/manifest.json", archive.namelist())
                    self.assertIn("gpm_server/report/report.html", archive.namelist())
                    self.assertIn("gpm_server/report/render_report.py", archive.namelist())
            self.assertFalse((root / "gpm_server.report.zip").exists())
            self.assertFalse((root / "gpm_server.report.html").exists())
            self.assertIn("Final delivery packages:", result.stdout)
            self.assertIn("Full package (FASTA + report)", result.stdout)
            self.assertIn("Light package (report included, FASTA omitted)", result.stdout)
            self.assertIn("Light 轻量包交付", (server / "report/report.html").read_text())
            self.assertIn("SHA-256:", result.stdout)
            self.assertIn("Final delivery packages:", (server / "logs/run_all.log").read_text())
            repeated = helper.run_runner(server)
            self.assertEqual(repeated.returncode, 0, repeated.stdout + repeated.stderr)
            for path in (root / "gpm_server.zip", root / "gpm_server.light.zip"):
                with zipfile.ZipFile(path) as archive:
                    self.assertEqual(archive.namelist().count("gpm_server/report/manifest.json"), 1)
            standalone = root / "unpacked"
            with zipfile.ZipFile(root / "gpm_server.zip") as archive:
                archive.extractall(standalone)
            shutil.rmtree(server)
            embedded_report = standalone / "gpm_server/report"
            (embedded_report / "report.html").unlink()
            result = subprocess.run([sys.executable, "-I", str(embedded_report / "render_report.py")], capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertTrue((embedded_report / "report.html").is_file())

    def test_process_event_is_immutable_and_final_state_is_separate(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            session = ReportSession(root, [], "run-test")
            result = {"stage": "step2", "q_input_version": "q1", "q_output_version": "q2",
                      "events": [{"event_id": "e1", "stage": "step2", "chr": "Chr1",
                                  "status": "accepted", "action": "fill", "reason": "supported"}]}
            with patch.dict(os.environ, {"GPM_REPORT_RUN_ID": "run-test", "GPM_REPORT_UNIT_ID": "grt_step23"}):
                record_grt_result(root, result)
                changed = copy.deepcopy(result)
                changed["events"][0].update(status="superseded", reason="replaced_later")
                record_grt_result(root, changed)
            write_json(root / "report/final_snapshot.json", {"schema_version": SCHEMA, "run_id": "run-test",
                                                             "available": True, "events": changed["events"]})
            summary = final_summary(root, session.report)
            row = summary["event_reconciliation"][0]
            self.assertEqual((row["process_status"], row["final_status"]), ("accepted", "superseded"))

    def test_result_first_summary_and_final_path_annotations(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            write_json(root / "metadata/grt_final_path.json", {
                "chromosomes": [{"chr": "Chr1", "q4_length": 1000, "segments": [{
                    "segment_id": "s1", "kind": "source", "length": 1000,
                    "source": {"dataset": "primary", "contig": "ctg1", "start": 1,
                               "end": 1000, "orientation": "+"},
                }]}],
            })
            (root / "metadata/grt_q_segments.tsv").write_text(
                "q_version\tsegment_kind\tdataset_name\tq_start\tq_end\n", encoding="utf-8")
            (root / "grt/q").mkdir(parents=True)
            (root / "grt/q/q0.fa").write_text(">Chr1\n" + "A" * 450 + "N" * 100 + "C" * 450 + "\n")
            (root / "grt/q/q4.fa").write_text(">Chr1\n" + "A" * 1000 + "\n")
            (root / "tel").mkdir()
            (root / "tel/rules.tsv").write_text(
                "rule_id\tmotif\tmin_repeat\treverse_complement\nrule-1\tTTAGGG\t5\ttrue\n")
            (root / "cen/chr_Chr1").mkdir(parents=True)
            (root / "cen/reference.tsv").write_text("chr_name\nChr1\n")
            (root / "cen/chr_Chr1/marks.tsv").write_text(
                "cen_id\tchr_name\tquery_name\tdataset_name\tctg_name\tctg_start\tctg_end\tstrand\talign_length\tidentity\tmapq\n"
                "cen\tChr1\tChr1_centromere\tprimary\tctg1\t400\t600\t+\t201\t99.5\t60\n")
            write_json(root / "grt/evidence/step4_telomere/result.json", {
                "terminal_rows": [
                    {"chr": "Chr1", "terminal": "5prime", "final_status": "already_present"},
                    {"chr": "Chr1", "terminal": "3prime", "final_status": "recovered"},
                ],
            })

            captured = capture_final(root)
            self.assertTrue(captured["annotations"]["telomere"]["configured"])
            marker = captured["annotations"]["centromere"]["markers"][0]
            self.assertEqual((marker["q4_start"], marker["q4_end"]), (400, 600))

            report = root / "report"
            write_json(report / "manifest.json", {
                "schema_version": SCHEMA, "run_id": "run-summary", "workspace_name": "sample",
                "status": "success", "started_at": "start", "ended_at": "end", "steps": [], "errors": [],
            })
            write_json(report / "inputs.json", {
                "schema_version": SCHEMA, "run_id": "run-summary", "status": "success",
                "facts": {"datasets": [], "parameters": {}},
            })
            write_json(report / "final_snapshot.json", {
                "schema_version": SCHEMA, "run_id": "run-summary", **captured,
            })
            summary = final_summary(root, report)
            write_json(report / "final_summary.json", summary)
            self.assertEqual(summary["outcome_summary"]["closed_gap_count"], 1)
            self.assertEqual(summary["outcome_summary"]["remaining_gap_count"], 0)
            self.assertEqual(summary["outcome_summary"]["t2t_status"], "achieved")

            with_unresolved_n = copy.deepcopy(captured)
            with_unresolved_n["sequence_versions"]["q4"]["n_bp"] = 1
            write_json(report / "final_snapshot.json", {
                "schema_version": SCHEMA, "run_id": "run-summary", **with_unresolved_n,
            })
            self.assertEqual(final_summary(root, report)["outcome_summary"]["t2t_status"], "not_achieved")
            write_json(report / "final_summary.json", summary)

            render(report)
            html = (report / "report.html").read_text()
            self.assertLess(html.index('id="summary"'), html.index('id="results"'))
            self.assertLess(html.index('id="results"'), html.index('id="workflow"'))
            self.assertIn("Gap 数净变化", html)
            self.assertIn("已达到", html)
            self.assertIn('path-marker telomere left complete', html)
            self.assertIn('path-marker centromere', html)


def make_grt_report_fixture(root: Path) -> tuple[Path, dict]:
    """Current q0 plus real stage tools; pre-q0 PAF geometry is controlled.

    This no longer calls the removed schema-2 q0 producer. The terminal donor
    gives a real accepted source event for report reconciliation and replay.
    """
    from server.tests.test_q0_admission import EvidenceFixture, dna
    from server.tests.test_q0_publication import complete_workspace
    from server.tests.test_source_structural_pipeline import RealSourceStructuralPipelineTests

    RealSourceStructuralPipelineTests.setUpClass()
    fixture = EvidenceFixture({"chr1": 60000})
    backbone = dna(50000, 601)
    source = fixture.source("primary", backbone)
    fixture.ref(source, (0, len(backbone)), (0, len(backbone)))
    fixture.source("tel", backbone[-30000:] + "TTTAGGG" * 80)
    server = complete_workspace(fixture, root)
    step_tools = {name.replace("-", "_"): Path(path) for name, path in RealSourceStructuralPipelineTests.tools.items()}
    step_tools["minimap2"] = Path(shutil.which("minimap2"))
    tel_tools = step_tools
    minimap = step_tools["minimap2"]
    runtime = server / ".prepare_lib/tools"
    shutil.copytree(TOOLS, runtime, ignore=shutil.ignore_patterns("__pycache__"))
    shutil.copytree(PROJECT / "server/contracts", server / ".prepare_lib/contracts")
    environment = os.environ.copy()
    commands = []
    for unit, tool, external in [
        ("grt_prepare", "grt_prepare_inputs.py", {}),
        ("grt_step1", "grt_step1.py", step_tools),
        ("grt_step2", "grt_step2.py", step_tools),
        ("grt_step3", "grt_step3.py", tel_tools),
        ("finalize_evidence", "grt_evidence_package.py", {"minimap2": minimap}),
    ]:
        argv = [sys.executable, str(runtime / tool), "--server-dir", str(server)]
        if unit != "grt_prepare":
            argv.extend(["--threads", "2"])
        for flag in ("minimap2", "nucmer", "delta_filter", "show_coords"):
            if flag in external:
                argv.extend(["--" + flag.replace("_", "-"), str(external[flag])])
        path = server / f"{unit}.sh"
        path.write_text("#!/bin/bash\nset -euo pipefail\n" + shlex.join(argv) + "\n")
        commands.append((unit, path.name))
    (server / ".run_all").mkdir(exist_ok=True)
    (server / ".run_all/plan.tsv").write_text("unit_id\tcommand_relpath\tdetail_log_relpath\n" + "".join(
        f"{unit}\t{path}\tlogs/run_all.log\n" for unit, path in commands))
    return server, environment


class GrtReportIntegrationTests(unittest.TestCase):
    def test_actual_grt_publication_cache_and_partial_failure(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            server, environment = make_grt_report_fixture(root)
            helper = runner_fixture.RunAllRunnerTests()
            result = helper.run_runner(server, env=environment)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            report = server / "report"
            stage_files = list((report / "steps").glob("grt-*.json"))
            self.assertEqual({path.stem for path in stage_files}, {"grt-step1", "grt-step2", "grt-step3"})
            stage1 = read_json(report / "steps/grt-step1.json")
            self.assertEqual(stage1["facts"]["result"]["q_input_version"], "q0")
            self.assertEqual(stage1["facts"]["result"]["q_output_version"], "q1")
            final = read_json(report / "final_summary.json")
            self.assertTrue(final["available"])
            self.assertEqual(final["q0_construction"]["summary"]["selected_datasets"], 1)
            self.assertEqual(final["q0_construction"]["summary"]["qc"], "not_measured")
            actual = fasta_stats(server / "grt/q/q3.fa")
            self.assertEqual(final["sequence_versions"][final.get("final_q_version", "q4")], actual)
            self.assertIn(final["final_q_version"], final["explicit_connector_segments"])
            self.assertIn("primary", final["source_contribution_bp"])
            self.assertTrue(any(row["final_path_segment_ids"] for row in final["event_reconciliation"]))
            html = (report / "report.html").read_text()
            self.assertIn('id="workflow"', html)
            self.assertIn('class="pipeline-map"', html)
            self.assertIn('class="io-flow"', html)
            self.assertIn('id="grt-flow"', html)
            self.assertIn('id="grt-final-path"', html)
            self.assertIn('class="path-segment', html)
            self.assertLess(html.index('id="grt-step1"'), html.index('id="grt-step2"'))
            self.assertLess(html.index('id="grt-step2"'), html.index('id="grt-step3"'))
            self.assertIn("q0 → q1 → q2 → q3", html)
            self.assertNotIn("q0 → q1 → q2 → q3 → q4", html)
            self.assertFalse((root / f"{server.name}.report.zip").exists())
            self.assertFalse((root / f"{server.name}.report.html").exists())
            second = helper.run_runner(server, env=environment)
            self.assertEqual(second.returncode, 0, second.stdout + second.stderr)
            records = [read_json(path) for path in (report / "steps").glob("[0-9]*.json")]
            self.assertTrue(any(row["execution"] == "cache_reused" for row in records))
            self.assertEqual(read_json(report / "steps/grt-step1.json")["execution"], "cache_reused")
            (server / "grt_step2.sh").write_text("#!/bin/bash\necho deliberate-failure >&2\nexit 19\n")
            failed = helper.run_runner(server, env=environment)
            self.assertEqual(failed.returncode, 19, failed.stdout + failed.stderr)
            self.assertTrue((server / "grt/q/q3.fa").is_file())
            self.assertFalse(read_json(report / "final_summary.json").get("available", False))
            self.assertEqual(len(list((report / "steps").glob("grt-*.json"))), 1)


if __name__ == "__main__":
    unittest.main()
