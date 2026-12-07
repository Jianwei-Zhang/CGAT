"""Failure isolation and completed-content reuse, without real native aligners."""
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import refinement_batch as batch
import refinement_cache as cache
import refinement_native as native
from refinement_tools import fingerprint, load_lock
from server.tests import test_refinement_native as fixture


class RefinementBatchTests(unittest.TestCase):
    def setUp(self):
        # These fixtures simulate the producer, not subprocess resource collection.
        self.enterContext(mock.patch(
            "refinement_native_checkpoint._run_native",
            side_effect=lambda *args, **kwargs: (subprocess.run(*args, **kwargs).returncode, None),
        ))
        # This class isolates native/batch policy. Actual source measurement,
        # commands, receipts and serialization have their own focused tests.
        patch = mock.patch.object(batch, "build_source_evidence", return_value=None)
        patch.start()
        self.addCleanup(patch.stop)

    def result(self, root, tool, run_id):
        return {"tool": tool, "run_id": run_id, "staging": str(root / ".runtime" / tool / run_id / "final"),
                "provenance": {"execution": {"recipe": {"reads": []}}}}

    def test_zero_gaps_skip_all_tools_before_runtime_or_cache(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / 'workspace'
            groups, _, _ = fixture.workspace(root, gap=0, name='chrN')
            with mock.patch.object(batch, 'stage_refinement', side_effect=AssertionError), mock.patch.object(batch, 'find_completed', side_effect=AssertionError):
                result = batch.execute_batch(root, groups, 4, tools='degap,quartet,tgsgapcloser,lrgapcloser')
            self.assertEqual(result['batch']['gap_count'], 0)
            self.assertEqual(len(result['batch']['tools']), 4)
            self.assertFalse(result['staged_results'])

    def test_failed_tool_does_not_prevent_other_selected_tools(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "workspace"
            groups, _, _ = fixture.workspace(root)
            calls = []
            def stage(root, tool, groups, threads, *, run_id):
                calls.append((tool, threads))
                if tool == "degap":
                    raise RuntimeError("controlled native failure")
                return self.result(root, tool, run_id)
            with mock.patch.object(batch, "stage_refinement", side_effect=stage), mock.patch.object(batch, "build_tool_report", return_value={"fixture": "report"}), mock.patch.object(batch, "render_overview", return_value={"fixture": "overview"}):
                result = batch.execute_batch(root, groups, 3, tools="degap,tgsgapcloser,quartet")
            self.assertEqual(calls, [("degap", 3), ("tgsgapcloser", 3), ("quartet", 3)])
            self.assertEqual(result["exit_code"], 1)
            self.assertEqual(result["batch"]["status"], "partial_failure")
            self.assertEqual(set(result["staged_results"]), {"tgsgapcloser", "quartet"})
            self.assertFalse((root / "05_final").exists())

    def test_invalid_preset_does_not_stop_the_other_engines(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "workspace"
            groups, _, _ = fixture.workspace(root)
            with (mock.patch.object(batch, "sync_workspace", side_effect=ValueError("invalid gapfill.toml")),
                  mock.patch.object(batch, "stage_refinement", side_effect=lambda root, tool, groups, threads, *, run_id: self.result(root, tool, run_id)) as stage,
                  mock.patch.object(batch, "build_tool_report", return_value={}),
                  mock.patch.object(batch, "build_failure_report", return_value={}),
                  mock.patch.object(batch, "render_overview", return_value={})):
                result = batch.execute_batch(root, groups, 2, tools="degap,tgsgapcloser")
            self.assertEqual(stage.call_count, 1)
            self.assertEqual(set(result["staged_results"]), {"tgsgapcloser"})
            self.assertIn("invalid gapfill.toml", result["batch"]["tools"]["degap"]["error"])

    def test_baseline_stat_recorded_once_without_wiping_sibling_tools(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "workspace"
            groups, genome, _ = fixture.workspace(root)
            calls = []
            def stage(root, tool, groups, threads, *, run_id):
                calls.append(tool)
                return self.result(root, tool, run_id)
            with mock.patch.object(batch, "stage_refinement", side_effect=stage), mock.patch.object(batch, "build_tool_report", return_value={"fixture": "report"}), mock.patch.object(batch, "render_overview", return_value={"fixture": "overview"}):
                result = batch.execute_batch(root, groups, 2, tools="degap,tgsgapcloser")
            self.assertEqual(calls, ["degap", "tgsgapcloser"])
            self.assertEqual(result["batch"]["status"], "staged")
            self.assertEqual(set(result["staged_results"]), {"degap", "tgsgapcloser"})
            seal = result["batch"]["baseline_inputs"]
            self.assertIn(str(genome), seal)
            self.assertEqual(seal[str(genome)]["size"], genome.stat().st_size)

    def test_source_evidence_failure_keeps_native_result_and_isolates_other_tools(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "workspace"
            groups, _, _ = fixture.workspace(root)
            def stage(root, tool, groups, threads, *, run_id):
                return self.result(root, tool, run_id)
            def measure(root, result, threads):
                if result["tool"] == "degap":
                    raise RuntimeError("controlled source measurement failure")
                return {"fixture": "completed measurements"}
            with mock.patch.object(batch, "stage_refinement", side_effect=stage), mock.patch.object(batch, "build_source_evidence", side_effect=measure), mock.patch.object(batch, "build_tool_report", return_value={"fixture": "report"}), mock.patch.object(batch, "render_overview", return_value={"fixture": "overview"}):
                result = batch.execute_batch(root, groups, 2, tools="degap,tgsgapcloser")
            self.assertEqual(result["batch"]["status"], "partial_failure")
            self.assertEqual(result["batch"]["tools"]["degap"]["phase"], "source_evidence")
            self.assertEqual(result["batch"]["tools"]["tgsgapcloser"]["status"], "staged")
            self.assertIn("degap", result["staged_results"])
            self.assertEqual(result["exit_code"], 1)

    @unittest.skipUnless(shutil.which("samtools"), "real indexing required for the cache boundary")
    def test_complete_reuse_requires_current_admission_and_untampered_report(self):
        helper = fixture.NativeStageTests("test_tgs_zero_exit_without_native_artifacts_is_failure")
        helper.real_run = subprocess.run
        runtime = {"lock_sha256": fingerprint(load_lock())}
        calls = []
        def command(argv, **kwargs):
            if Path(argv[0]).name != "samtools":
                calls.append(argv)
            return helper.fake("tgsgapcloser", argv, **kwargs)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "workspace"
            groups, _, _ = fixture.workspace(root)
            with mock.patch("refinement_native_checkpoint.launch", side_effect=lambda root, invocation, *args: (invocation.command, None)), mock.patch.object(native, "validate_runtime", return_value=runtime), mock.patch.object(cache, "validate_runtime", return_value=runtime), mock.patch.object(native.subprocess, "run", side_effect=command):
                first = batch.execute_batch(root, groups, 2, tools="tgsgapcloser")
                second = batch.execute_batch(root, groups, 8, tools="tgsgapcloser")
                self.assertEqual(first["exit_code"], 0)
                self.assertEqual(second["exit_code"], 0)
                self.assertEqual(len(calls), 1)
                result = second["staged_results"]["tgsgapcloser"]
                self.assertTrue(result["cache_hit"])
                self.assertEqual(result["provenance"]["execution"]["threads"], 2)
                # Changing only the admission code must invalidate a sealed Final
                # Path cache hit; the native producer has its own binding.
                real_digest = cache.digest
                adapter = Path(cache.__file__).with_name("refinement_native_trace.py")
                with mock.patch.object(cache, "digest", side_effect=lambda path: "f" * 64 if Path(path) == adapter else real_digest(path)):
                    self.assertIsNone(cache.find_completed(root, "tgsgapcloser", groups))
                self.assertIsNotNone(cache.find_completed(root, "tgsgapcloser", groups))
                record = Path(result["staging"]) / "provenance.json"
                value = json.loads(record.read_text())
                value["counts"]["closed"] = 999
                record.write_text(json.dumps(value))
                self.assertIsNone(cache.find_completed(root, "tgsgapcloser", groups))

    def test_degap_racon_stub_uses_stat_identity_without_keyerror_or_hashing(self):
        import os
        import refinement_degap as degap_mod
        from refinement_recipes import make_invocation

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "workspace"
            groups, genome, _ = fixture.workspace(root)
            bindir = Path(directory) / "bin"
            bindir.mkdir()
            racon = bindir / "racon"
            racon.write_text("#!/bin/sh\nexit 0\n")
            racon.chmod(0o755)
            out_dir = Path(directory) / "native_out"
            out_dir.mkdir()
            env_path = str(bindir) + os.pathsep + os.environ.get("PATH", "")
            with mock.patch.dict(os.environ, {"PATH": env_path}):
                inv = make_invocation("degap", genome, groups, out_dir, 4, project_root=root, jobs_dir=out_dir)
                polisher = inv.recipe["bridge_polisher"]
                self.assertEqual(Path(polisher["path"]).resolve(), racon.resolve())
                self.assertNotIn("sha256", polisher)
                self.assertEqual(polisher["size"], racon.stat().st_size)
                self.assertEqual(polisher["mtime_ns"], racon.stat().st_mtime_ns)

                # Verify refinement_degap consumes polisher without KeyError('sha256') and without hashing racon.
                hashed_paths = []
                real_digest = degap_mod.digest

                def track_digest(path):
                    hashed_paths.append(Path(path).resolve())
                    return real_digest(path)

                captured = {}

                def fake_execute_native(root_arg, native_inv, recipe, paths, invocation, identities, verify_inputs, **kw):
                    captured["recipe"] = recipe
                    captured["identities"] = identities
                    captured["input_hashes"] = kw["input_hashes"]
                    raise RuntimeError("stop-after-binding")

                runtime = {
                    "lock_sha256": fingerprint(load_lock()),
                    "tools": {},
                    "dependencies": {},
                }
                with (
                    mock.patch.object(degap_mod, "check_environment", return_value=None),
                    mock.patch.object(degap_mod, "validate_runtime", return_value=runtime),
                    mock.patch.object(degap_mod, "prepare_native_reads", return_value={"conversions": {}}),
                    mock.patch.object(degap_mod, "unused_bridge_pool", return_value=None),
                    mock.patch.object(degap_mod, "digest", side_effect=track_digest),
                    mock.patch.object(degap_mod, "execute_native", side_effect=fake_execute_native),
                ):
                    with self.assertRaisesRegex(RuntimeError, "stop-after-binding"):
                        degap_mod._stage_degap(root, groups, 4, run_id="a" * 32)
                self.assertEqual(captured["recipe"]["bridge_polisher"], polisher)
                self.assertIn(Path(polisher["path"]), captured["identities"])
                self.assertNotIn(polisher["path"], captured["input_hashes"])
                self.assertNotIn(racon.resolve(), hashed_paths)

    def test_gap_validate_completion_and_report_only_republication(self):
        import post_lgz_refinement as plr
        from report_scenarios_fixture import workspace as scenario_workspace, RUN
        from workspace_layout import WorkspaceLayout

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "job"
            scenario_workspace(root, "success")
            self.assertTrue(plr.validate_completion(root, RUN)[0])

            # Deleting committed DEGAP publication pointer MUST fail validate_completion
            pointer = root / ".runtime/refinement/publication/degap.json"
            saved_pointer = pointer.read_bytes()
            pointer.unlink()
            self.assertFalse(plr.validate_completion(root, RUN)[0])
            pointer.write_bytes(saved_pointer)
            self.assertTrue(plr.validate_completion(root, RUN)[0])

            # On a no-gap completion, missing LGZ baseline FASTA MUST fail validate_completion
            layout = WorkspaceLayout.detect(root)
            receipt = json.loads((root / ".runtime/refinement/completions" / f"{RUN}.json").read_text())
            batch_path = root / ".runtime/refinement/batches" / f"{receipt['batch_id']}.json"
            orig_batch = batch_path.read_bytes()
            nogap = json.loads(orig_batch)
            nogap["status"] = "no_remaining_gaps"
            nogap["gap_count"] = 0
            for row in nogap["tools"].values():
                row["status"] = "no_remaining_gaps"
            batch_path.write_text(json.dumps(nogap))
            lgz_fa = layout.path(
                f"05_final/{layout.result_prefix}.lgz.fa" if layout.result_prefix else "05_final/00_lgz/assembly.fa"
            )
            saved_lgz = lgz_fa.read_bytes()
            lgz_fa.unlink()
            self.assertFalse(plr.validate_completion(root, RUN)[0])
            lgz_fa.write_bytes(saved_lgz)
            self.assertTrue(plr.validate_completion(root, RUN)[0])
            batch_path.write_bytes(orig_batch)

            # Deleting live published report manifest.json MUST fail validate_completion
            live_manifest = layout.path("06_report/02_refinement/01_degap/manifest.json")
            saved_manifest = live_manifest.read_bytes()
            live_manifest.unlink()
            self.assertFalse(plr.validate_completion(root, RUN)[0])
            live_manifest.write_bytes(saved_manifest)
            self.assertTrue(plr.validate_completion(root, RUN)[0])

            # In _publish_batch, report-only manifest change OR missing live manifest triggers republication
            live_manifest_sha = batch.digest(live_manifest)
            prev_pub = {
                "run_id": "a" * 32,
                "transaction": "b" * 32,
                "areas": {"report": {"new": {"files": {"manifest.json": live_manifest_sha}}}},
            }
            pub_fa = layout.path(
                f"05_final/{layout.result_prefix}.degap.fa" if layout.result_prefix else "05_final/01_degap/assembly.fa"
            )
            pub_fa.parent.mkdir(parents=True, exist_ok=True)
            pub_fa.write_text(">chr1\nACGT\n")
            base_batch = {
                "batch_id": "c" * 32,
                "status": "staged",
                "exit_code": 0,
                "tools": {"degap": {"status": "staged", "run_id": "a" * 32, "report": {"manifest_sha256": live_manifest_sha}}},
            }
            staged_res = {"degap": {"tool": "degap", "run_id": "a" * 32}}
            lock = mock.MagicMock()
            with (
                mock.patch("refinement_commit.layout_and_lock", return_value=layout),
                mock.patch("refinement_commit.current_publication", return_value=prev_pub),
                mock.patch("refinement_commit.release_published_stages"),
                mock.patch("refinement_delivery.build_delivery", return_value=str(root / "deliv")) as build_deliv,
                mock.patch("refinement_commit.publish_result", return_value={"transaction": "d" * 32}) as pub_res,
                mock.patch.object(batch, "render_overview", return_value={}),
            ):
                # Identical live manifest reuses without rebuilding delivery
                batch.publish_batch(root, lock, {"batch": json.loads(json.dumps(base_batch)), "staged_results": staged_res})
                build_deliv.assert_not_called()
                pub_res.assert_not_called()

                # Missing live published manifest forces republication even for unchanged candidate
                live_manifest.unlink()
                batch.publish_batch(root, lock, {"batch": json.loads(json.dumps(base_batch)), "staged_results": staged_res})
                self.assertEqual(build_deliv.call_count, 1)
                self.assertEqual(pub_res.call_count, 1)
                live_manifest.write_bytes(saved_manifest)

                # Report-only manifest change forces republication
                changed = json.loads(json.dumps(base_batch))
                changed["tools"]["degap"]["report"]["manifest_sha256"] = "2" * 64
                out = batch.publish_batch(root, lock, {"batch": changed, "staged_results": staged_res})
                self.assertEqual(build_deliv.call_count, 2)
                self.assertEqual(pub_res.call_count, 2)
                self.assertEqual(out["batch"]["tools"]["degap"]["publication_transaction"], "d" * 32)

    def test_report_final_story_accepts_legacy_and_stat_token_baseline_seal(self):
        from report_final_story import final_versions
        from report_scenarios_fixture import workspace as scenario_workspace
        from run_orchestration import sha256_file
        from workspace_layout import WorkspaceLayout

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "job"
            scenario_workspace(root, "success")
            layout = WorkspaceLayout.detect(root)
            original = str(layout.path("metadata/grt_final_path.json"))
            legacy_sha = sha256_file(layout.path("metadata/grt_final_path.json"))
            new_seal = batch.baseline_seal(root)

            # 1. Legacy SHA-256 string seal -> returns LGZ baseline version
            v_legacy = final_versions(
                layout, {}, {"tools": []}, {"status": "no_remaining_gaps", "baseline_inputs": {original: legacy_sha}}, [], "ok"
            )
            self.assertEqual([v["tool"] for v in v_legacy], ["lgz"])

            # 2. New stat-token dict seal -> returns LGZ baseline version without hashing assembly.fa
            v_stat = final_versions(
                layout, {}, {"tools": []}, {"status": "no_remaining_gaps", "baseline_inputs": new_seal}, [], "ok"
            )
            self.assertEqual([v["tool"] for v in v_stat], ["lgz"])

            # 3. Tampered stat-token size -> returns empty list
            bad_seal = {original: {"size": new_seal[original]["size"] + 1, "mtime_ns": new_seal[original]["mtime_ns"]}}
            v_bad = final_versions(
                layout, {}, {"tools": []}, {"status": "no_remaining_gaps", "baseline_inputs": bad_seal}, [], "ok"
            )
            self.assertEqual(v_bad, [])

    def test_project_layout_publish_reclaim_unchanged_reuse_preserves_transaction(self):
        from refinement_bundle_fixture import create
        from refinement_commit import current_publication
        import refinement_delivery as delivery_module
        from refinement_reports import build_tool_report
        from refinement_source_evidence import build as build_source_evidence
        from run_all_runner import WorkspaceLock

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "job"
            result, _, _ = create(root, job_outputs=True, project_delivery=True, with_source_evidence=True)
            private_final = Path(result["staging"])
            self.assertTrue(private_final.is_dir())
            report = build_tool_report(root, result)
            lock = WorkspaceLock(root, "project-reuse-fixture")
            lock.acquire()
            try:
                # 1. First publish commits and reclaims private .runtime/.../final staging
                batch1 = {
                    "batch_id": "a" * 32,
                    "status": "staged",
                    "exit_code": 0,
                    "tools": {"degap": {"status": "staged", "run_id": result["run_id"], "report": dict(report)}},
                }
                out1 = batch.publish_batch(root, lock, {"batch": batch1, "staged_results": {"degap": dict(result)}, "exit_code": 0})
                self.assertEqual(out1["exit_code"], 0, out1)
                self.assertEqual(out1["batch"]["tools"]["degap"]["status"], "published")
                tx1 = out1["batch"]["tools"]["degap"]["publication_transaction"]
                self.assertFalse(private_final.exists(), "project layout should reclaim private final stage")

                # Confirm committed Light projection contains at least one valid 0-byte member (e.g. no-hit result.paf)
                pub1 = current_publication(root, "degap", verify=False)
                self.assertIn(batch._EMPTY_FILE_SHA256, pub1["areas"]["delivery"]["new"]["files"].values())

                # 2. Second unchanged pass (after stage reclamation) MUST reuse exact same transaction without rebuilding delivery
                reused_result = dict(result, staging=str(root / "05_final/details/01_degap"))
                reused_result["source_evidence"] = build_source_evidence(root, reused_result, 1)
                reused_report = build_tool_report(root, reused_result)
                batch2 = {
                    "batch_id": "b" * 32,
                    "status": "staged",
                    "exit_code": 0,
                    "tools": {"degap": {"status": "staged", "run_id": result["run_id"], "report": reused_report}},
                }
                with mock.patch.object(delivery_module, "build_delivery", side_effect=AssertionError("unchanged project delivery rebuilt")):
                    out2 = batch.publish_batch(root, lock, {"batch": batch2, "staged_results": {"degap": reused_result}, "exit_code": 0})
                self.assertEqual(out2["exit_code"], 0, out2)
                self.assertEqual(out2["batch"]["tools"]["degap"]["status"], "published")
                self.assertEqual(out2["batch"]["tools"]["degap"]["publication_transaction"], tx1)

                # 3. Serializer-only 3rd publish with private final/ still absent refreshes delivery cleanly
                final_dna_before = batch.digest(root / "05_final/details/01_degap/assembly.fa")
                batch3 = {
                    "batch_id": "c" * 32,
                    "status": "staged",
                    "exit_code": 0,
                    "tools": {"degap": {"status": "staged", "run_id": result["run_id"], "report": dict(reused_report)}},
                }
                with (
                    mock.patch.object(batch, "stage_refinement", side_effect=AssertionError("must not rerun science")),
                    mock.patch.object(delivery_module, "GENERATOR_FILES", delivery_module.GENERATOR_FILES + ("refinement_batch.py",)),
                ):
                    out3 = batch.publish_batch(root, lock, {"batch": batch3, "staged_results": {"degap": dict(reused_result)}, "exit_code": 0})
                self.assertEqual(out3["exit_code"], 0, out3)
                self.assertEqual(out3["batch"]["tools"]["degap"]["status"], "published")
                tx3 = out3["batch"]["tools"]["degap"]["publication_transaction"]
                self.assertNotEqual(tx3, tx1)
                pub3 = current_publication(root, "degap", verify=False)
                self.assertTrue(pub3["areas"]["final"]["unchanged"])
                self.assertFalse(pub3["areas"]["delivery"]["unchanged"])
                self.assertEqual(batch.digest(root / "05_final/details/01_degap/assembly.fa"), final_dna_before)
                self.assertFalse(private_final.exists(), "private final stage must remain absent on serializer refresh")

                # 4. Truncating a non-empty-digest delivery member (delivery.json) rejects reuse and enters build_delivery
                from refinement_commit import targets as commit_targets
                from workspace_layout import WorkspaceLayout
                live_deliv_json = commit_targets(WorkspaceLayout.detect(root), "degap")["delivery"] / "delivery.json"
                live_deliv_json.write_bytes(b"")
                batch4 = {
                    "batch_id": "d" * 32,
                    "status": "staged",
                    "exit_code": 0,
                    "tools": {"degap": {"status": "staged", "run_id": result["run_id"], "report": dict(reused_report)}},
                }
                with mock.patch.object(delivery_module, "build_delivery", side_effect=RuntimeError("rebuilt-after-truncation")) as spy_build:
                    out4 = batch.publish_batch(root, lock, {"batch": batch4, "staged_results": {"degap": dict(reused_result)}, "exit_code": 0})
                self.assertEqual(spy_build.call_count, 1)
                self.assertIn("rebuilt-after-truncation", out4["batch"]["tools"]["degap"]["error"])
            finally:
                lock.release()


if __name__ == "__main__":
    unittest.main()
