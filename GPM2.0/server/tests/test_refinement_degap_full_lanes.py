"""Gap scheduling with tiny FASTAs, synthetic headroom and fake native workers."""
from contextlib import ExitStack
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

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
