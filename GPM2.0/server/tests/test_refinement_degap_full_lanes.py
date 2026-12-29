"""Gap scheduling with tiny FASTAs, synthetic headroom and fake native workers."""
from contextlib import ExitStack
import json
import os
from pathlib import Path
import signal
import tempfile
import unittest
from unittest.mock import patch

import post_lgz_refinement as downstream
import resource_telemetry as telemetry
import test_refinement_batch_parallel as fixtures
import refinement_batch as batch
import refinement_recipes as recipes


class FullLaneTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())) / "job"
        self.groups, self.baseline, _ = fixtures.workspace(self.root, left_flank=("A" + "N" * 100) * 12 + "A")
        (self.root / "scenario").write_text("{}")
        self.enterContext(patch.dict(os.environ))
        for name in ("CGAT_RESOURCE_BROKER", "CGAT_REFINE_ATTEMPT_PEAK_BYTES", "CGAT_REFINE_GRANTED_CPU",
                     "CGAT_DEGAP_MAX_WORKERS", "GPM_REFINEMENT_MEMORY_BYTES"):
            os.environ.pop(name, None)
        self.enterContext(patch.object(recipes, "_available_memory_bytes", return_value=440 << 30))
        self.enterContext(patch.object(batch, "_worker_command", fixtures.worker_command))
        self.lookup = self.enterContext(patch.object(batch, "find_completed", return_value=None))
        for name in ("sync_workspace", "build_source_evidence", "build_tool_report", "build_failure_report", "render_overview"):
            self.enterContext(patch.object(batch, name, return_value={}))

    def execute(self, threads=36, tools="degap,tgsgapcloser"):
        return batch.execute_batch(self.root, self.groups, threads, tools=tools, max_parallel_tools=2,
                                   defer_outcomes=True)

    def assert_binding(self, tool, threads, helpers=0):
        expected = sorted(os.sched_getaffinity(0))[:threads]
        self.assertEqual(json.loads((self.root / (tool + ".cpus")).read_text()), expected)
        self.assertEqual(int((self.root / (tool + ".started")).read_text()), max(1, len(expected) - helpers))

    def test_worker_gain_runs_peers_first_and_folds_in_selected_order(self):
        for threads, workers in ((36, (4, 2)), (72, (9, 4))):
            with self.subTest(threads=threads), patch.object(batch, "supervise", wraps=batch.supervise) as spy:
                self.assertEqual(tuple(recipes.degap_worker_budget(self.baseline, n)[0]
                                       for n in (threads, threads // 2)), workers)
                result = self.execute(threads, "all")
                self.assertEqual(result["exit_code"], 0, result["batch"])
                self.assertEqual([c.args[1:4] for c in spy.call_args_list], [
                    (["lrgapcloser", "tgsgapcloser", "quartet"], threads, 2), (["degap"], threads, 1)])
                self.assert_binding("degap", threads)
                selected = ["degap", "tgsgapcloser", "quartet", "lrgapcloser"]
                self.assertEqual(list(result["staged_results"]), selected)
                self.assertEqual(set(result["_native_intervals"]), set(selected))
                self.assertCountEqual([c.args[1] for c in self.lookup.call_args_list], selected)
                self.lookup.reset_mock()

    def test_one_peer_gets_full_lane_and_failure_does_not_block_degap(self):
        (self.root / "scenario").write_text(json.dumps({"tgsgapcloser": {"fail": True}}))
        result = self.execute()
        self.assertEqual(result["batch"]["status"], "partial_failure")
        self.assertEqual(list(result["staged_results"]), ["degap"])
        self.assert_binding("tgsgapcloser", 36)
        self.assert_binding("degap", 36)

    def test_worker_cap_preserves_concurrent_queue(self):
        with (patch.dict(os.environ, CGAT_DEGAP_MAX_WORKERS="2"),
              patch.object(batch, "supervise", wraps=batch.supervise) as spy):
            result = self.execute()
        self.assertEqual(result["exit_code"], 0, result["batch"])
        self.assertEqual([c.args[1:4] for c in spy.call_args_list], [(["degap", "tgsgapcloser"], 36, 2)])

    def test_cached_degap_keeps_queue_and_last_native_gets_even_the_odd_cpu(self):
        hit = fixtures.staged(self.root, "degap", "a" * 32)
        self.lookup.side_effect = lambda _, tool, groups: hit if tool == "degap" else None
        with patch.object(batch, "supervise", wraps=batch.supervise) as spy:
            result = self.execute(5)
        self.assertEqual(result["exit_code"], 0, result["batch"])
        self.assertEqual([c.args[1:4] for c in spy.call_args_list], [(["degap", "tgsgapcloser"], 5, 2)])
        self.assertFalse((self.root / "degap.started").exists())
        self.assert_binding("tgsgapcloser", 5)

    def test_cached_peer_and_noop_quartet_leave_degap_the_whole_batch(self):
        self.baseline.write_text(">chr\nAANNA\n")
        hit = fixtures.staged(self.root, "tgsgapcloser", "a" * 32)
        self.lookup.side_effect = lambda _, tool, groups: hit if tool == "tgsgapcloser" else None

        def materialize(root, tool, groups, threads, *, run_id):
            self.assertEqual(tool, "quartet")
            return fixtures.staged(root, tool, run_id)

        with (patch.object(batch, "stage_refinement", side_effect=materialize),
              patch.object(batch, "supervise", wraps=batch.supervise) as spy):
            result = self.execute(5, "degap,tgsgapcloser,quartet")
        self.assertEqual(result["exit_code"], 0, result["batch"])
        self.assertEqual([c.args[1:4] for c in spy.call_args_list], [
            (["tgsgapcloser", "quartet"], 5, 1), (["degap"], 5, 1)])
        self.assertFalse(result["batch"]["tools"]["quartet"]["native_executed"])
        self.assertEqual([p.name for p in self.root.glob("*.started")], ["degap.started"])
        self.assert_binding("degap", 5)

    def test_lookup_failure_is_local_and_not_retried(self):
        self.lookup.side_effect = [ValueError("bad DEGAP receipt"), None]
        result = self.execute()
        self.assertEqual(result["batch"]["tools"]["degap"]["error"], "bad DEGAP receipt")
        self.assertEqual(list(result["staged_results"]), ["tgsgapcloser"])
        self.assertEqual(self.lookup.call_count, 2)

    @unittest.skipUnless(len(os.sched_getaffinity(0)) >= 5, "requires five CPUs")
    def test_last_native_charges_full_local_lease_but_respects_smaller_external_ledger(self):
        import dynamic_resources
        from resource_broker import ResourceBroker

        def prepare(tool, attempt):
            if tool == "degap":
                return None, {"cache_hit": True}
            return dict(root=str(self.root), groups=self.groups, helpers=1), None

        for external, capacity in ((False, 5), (True, 2)):
            with self.subTest(external=external), ExitStack() as stack:
                book = dynamic_resources.ResourceLedger(capacity, sampler=fixtures.fixture_meter(),
                                                        reserve_bytes=0, cache_margin_bytes=0)
                stack.enter_context(patch.dict(os.environ, CGAT_REFINE_ATTEMPT_PEAK_BYTES="10"))
                if external:
                    broker = stack.enter_context(ResourceBroker(book, runtime_dir=self.root / "broker"))
                    os.environ.update(broker.env_overlay("test"))
                else:
                    stack.enter_context(patch.object(dynamic_resources, "ResourceLedger", return_value=book))
                requests = stack.enter_context(patch.object(book, "_admit", wraps=book._admit))
                errors = []
                batch.supervise(self.root, ["degap", "tgsgapcloser"], 5, 2, prepare,
                                lambda tool, result, error, reused: errors.append(error), lambda: None,
                                family="gap", batch="a" * 32)
                self.assertEqual(errors, [None, None])
                request, = [c.args[0] for c in requests.call_args_list]
                self.assertEqual((request.min_cpu, request.desired_cpu, request.peak_bytes), (capacity, capacity, 10))
                self.assert_binding("tgsgapcloser", capacity, helpers=1)
                self.assertEqual(book.snapshot()["active_leases"], 0)

    def test_interrupt_in_either_phase_preserves_completed_or_unstarted_peer(self):
        for stop in ("tgsgapcloser", "degap"):
            def interrupt(root, tools, threads, width, prepare, finish, verify, **kwargs):
                tool, = tools
                attempt = "f" * 32
                prepare(tool, attempt)
                if tool == stop:
                    raise KeyboardInterrupt
                finish(tool, fixtures.staged(self.root, tool, attempt), None, False)

            with self.subTest(stop=stop), patch.object(batch, "supervise", side_effect=interrupt):
                with self.assertRaises(KeyboardInterrupt):
                    self.execute()
                path, = (self.root / ".runtime/refinement/batches").glob("*.json")
                journal = json.loads(path.read_text())
                path.unlink()
                self.assertEqual(journal["status"], "interrupted")
                rows = journal["tools"]
                self.assertEqual(rows[stop]["status"], "interrupted")
                if stop == "degap":
                    self.assertEqual(rows["tgsgapcloser"]["status"], "native_completed")
                    self.assertTrue(Path(rows["tgsgapcloser"]["completion"]).is_file())
                else:
                    self.assertEqual(rows["degap"]["status"], "not_started")

    def test_peer_lookup_failure_preserves_full_degap_lane_and_is_not_retried(self):
        # Case 1: One peer cached, another peer lookup fails, small threads -> DEGAP still gets full lane.
        hit = fixtures.staged(self.root, "tgsgapcloser", "a" * 32)

        def broken_lr(_, tool, groups):
            if tool == "tgsgapcloser":
                return hit
            if tool == "lrgapcloser":
                raise RuntimeError("corrupt lr receipt")
            return None

        self.lookup.side_effect = broken_lr
        with patch.object(batch, "supervise", wraps=batch.supervise) as spy:
            result = self.execute(5, "degap,tgsgapcloser,lrgapcloser")
        self.assertEqual(result["batch"]["status"], "partial_failure")
        self.assertEqual([c.args[1:4] for c in spy.call_args_list], [
            (["lrgapcloser", "tgsgapcloser"], 5, 2), (["degap"], 5, 1)])
        self.assertEqual(result["batch"]["tools"]["lrgapcloser"]["error"], "corrupt lr receipt")
        self.assertEqual(result["batch"]["tools"]["tgsgapcloser"]["reused_from"], "a" * 32)
        self.assertEqual(list(result["staged_results"]), ["degap", "tgsgapcloser"])
        self.assert_binding("degap", 5)
        self.assertCountEqual([c.args[1] for c in self.lookup.call_args_list],
                              ["degap", "tgsgapcloser", "lrgapcloser"])

        # Case 2: One healthy uncached peer + one broken-lookup peer at threads=36 -> DEGAP still gets full lane.
        self.lookup.reset_mock()
        for p in self.root.glob("*.started"):
            p.unlink()
        for p in self.root.glob("*.cpus"):
            p.unlink()
        self.lookup.side_effect = lambda _, tool, groups: (_ for _ in ()).throw(RuntimeError("bad lr")) if tool == "lrgapcloser" else None
        with patch.object(batch, "supervise", wraps=batch.supervise) as spy:
            result = self.execute(36, "degap,tgsgapcloser,lrgapcloser")
        self.assertEqual(result["batch"]["status"], "partial_failure")
        self.assertEqual([c.args[1:4] for c in spy.call_args_list], [
            (["lrgapcloser", "tgsgapcloser"], 36, 2), (["degap"], 36, 1)])
        self.assertEqual(result["batch"]["tools"]["lrgapcloser"]["error"], "bad lr")
        self.assertEqual(list(result["staged_results"]), ["degap", "tgsgapcloser"])
        self.assert_binding("tgsgapcloser", 36)
        self.assert_binding("degap", 36)
        self.assertCountEqual([c.args[1] for c in self.lookup.call_args_list],
                              ["degap", "tgsgapcloser", "lrgapcloser"])

    def test_budget_error_unreadable_baseline_and_zero_memory_fail_closed_cleanly(self):
        # 1. Invalid worker/memory declarations make real degap_worker_budget() raise ToolError -> falls back cleanly.
        with (patch.dict(os.environ, CGAT_DEGAP_MAX_WORKERS="0"),
              patch.object(batch, "supervise", wraps=batch.supervise) as spy):
            result = self.execute(36, "degap,tgsgapcloser")
        self.assertEqual(result["exit_code"], 0, result["batch"])
        self.assertEqual([c.args[1:4] for c in spy.call_args_list], [(["degap", "tgsgapcloser"], 36, 2)])

        with (patch.object(recipes, "_available_memory_bytes", side_effect=recipes.ToolError("corrupt memory.max")),
              patch.object(batch, "supervise", wraps=batch.supervise) as spy):
            result = self.execute(36, "degap,tgsgapcloser")
        self.assertEqual(result["exit_code"], 0, result["batch"])
        self.assertEqual([c.args[1:4] for c in spy.call_args_list], [(["degap", "tgsgapcloser"], 36, 2)])

        # 2. Unreadable baseline during gap count -> falls back cleanly without crashing siblings.
        with (patch.object(recipes, "_count_baseline_gaps", side_effect=PermissionError("unreadable baseline")),
              patch.object(batch, "supervise", wraps=batch.supervise) as spy):
            result = self.execute(36, "degap,tgsgapcloser")
        self.assertEqual(result["exit_code"], 0, result["batch"])
        self.assertEqual([c.args[1:4] for c in spy.call_args_list], [(["degap", "tgsgapcloser"], 36, 2)])

        # 3. Exhausted live memory (0 bytes) -> workers=1 for both full and split -> keeps concurrent queue.
        with (patch.object(recipes, "_available_memory_bytes", return_value=0),
              patch.object(batch, "supervise", wraps=batch.supervise) as spy):
            result = self.execute(36, "degap,tgsgapcloser")
        self.assertEqual(result["exit_code"], 0, result["batch"])
        self.assertEqual([c.args[1:4] for c in spy.call_args_list], [(["degap", "tgsgapcloser"], 36, 2)])

    def test_real_sigterm_in_phase1_and_phase2_preserves_outcomes_and_telemetry(self):
        # Phase 1 SIGTERM: lrgapcloser completes, tgsgapcloser is interrupted, degap is not_started.
        (self.root / "scenario").write_text(json.dumps({"tgsgapcloser": {"cancel": "lrgapcloser"}}))
        client1 = telemetry.open_session(self.root, "p1-term", "gap_standalone", threads=36, fresh=True)
        self.assertIsNotNone(client1)
        try:
            with patch.dict(os.environ, CGAT_TEST_OWNER=str(os.getpid())):
                with self.assertRaises(downstream.Terminated) as raised1:
                    batch.execute_batch(self.root, self.groups, 36, tools="degap,tgsgapcloser,lrgapcloser",
                                        max_parallel_tools=2)
        finally:
            telemetry.close_session(client1, 128 + signal.SIGTERM)
        self.assertEqual(raised1.exception.signal_number, signal.SIGTERM)
        batch_file1, = (self.root / ".runtime/refinement/batches").glob("*.json")
        journal1 = json.loads(batch_file1.read_bytes())
        batch_file1.unlink()
        self.assertEqual(journal1["status"], "interrupted")
        self.assertEqual(journal1["exit_code"], 128 + signal.SIGTERM)
        self.assertEqual(journal1["tools"]["lrgapcloser"]["status"], "native_completed")
        self.assertEqual(journal1["tools"]["tgsgapcloser"]["status"], "interrupted")
        self.assertEqual(journal1["tools"]["degap"]["status"], "not_started")
        self.assertFalse((self.root / "degap.started").exists())
        stat1 = Path("/proc") / (self.root / "grandchild").read_text() / "stat"
        fixtures.until(lambda: not stat1.exists() or stat1.read_text().rsplit(") ", 1)[1].startswith("Z"))
        metrics_path = self.root / ".runtime/metrics/stage_resources.json"
        fixtures.until(metrics_path.exists)
        telemetry.validate_profile(json.loads(metrics_path.read_bytes())["resource_profile"])

        # Phase 2 SIGTERM after Phase 1 partial failure: preserves both native_completed and failed peers.
        for name in ("ready", "grandchild", "degap.started", "lrgapcloser.started", "tgsgapcloser.started"):
            (self.root / name).unlink(missing_ok=True)
        (self.root / "scenario").write_text(json.dumps({
            "lrgapcloser": {"fail": True},
            "degap": {"cancel": "tgsgapcloser"},
        }))
        client2 = telemetry.open_session(self.root, "p2-term", "gap_standalone", threads=36, fresh=True)
        self.assertIsNotNone(client2)
        try:
            with patch.dict(os.environ, CGAT_TEST_OWNER=str(os.getpid())):
                with self.assertRaises(downstream.Terminated) as raised2:
                    batch.execute_batch(self.root, self.groups, 36, tools="degap,tgsgapcloser,lrgapcloser",
                                        max_parallel_tools=2)
        finally:
            telemetry.close_session(client2, 128 + signal.SIGTERM)
        self.assertEqual(raised2.exception.signal_number, signal.SIGTERM)
        batch_file2, = (self.root / ".runtime/refinement/batches").glob("*.json")
        journal2 = json.loads(batch_file2.read_bytes())
        self.assertEqual(journal2["status"], "interrupted")
        self.assertEqual(journal2["tools"]["tgsgapcloser"]["status"], "native_completed")
        self.assertTrue(Path(journal2["tools"]["tgsgapcloser"]["completion"]).is_file())
        self.assertEqual(journal2["tools"]["lrgapcloser"]["status"], "failed")
        self.assertEqual(journal2["tools"]["degap"]["status"], "interrupted")
        stat2 = Path("/proc") / (self.root / "grandchild").read_text() / "stat"
        fixtures.until(lambda: not stat2.exists() or stat2.read_text().rsplit(") ", 1)[1].startswith("Z"))
        fixtures.until(lambda: json.loads(metrics_path.read_bytes())["selection"][-1]["inv"] == client2.inv)
        profile2 = json.loads(metrics_path.read_bytes())["resource_profile"]
        telemetry.validate_profile(profile2)
        self.assertEqual(profile2["unit_metrics"]["gap.lrgapcloser"][0]["status"], "failed")
        self.assertEqual(profile2["unit_metrics"]["gap.degap"][0]["status"], "interrupted")

    def test_affinity_smaller_than_requested_threads_binds_safely_in_phase2(self):
        avail = sorted(os.sched_getaffinity(0))
        requested = max(36, len(avail) + 8)
        with patch.object(batch, "supervise", wraps=batch.supervise) as spy:
            result = self.execute(requested, "degap,tgsgapcloser")
        self.assertEqual(result["exit_code"], 0, result["batch"])
        self.assertEqual([c.args[1:4] for c in spy.call_args_list], [
            (["tgsgapcloser"], requested, 1), (["degap"], requested, 1)])
        self.assertEqual(json.loads((self.root / "degap.cpus").read_text()), avail)
        self.assertEqual(int((self.root / "degap.started").read_text()), len(avail))
