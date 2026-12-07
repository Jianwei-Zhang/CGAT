"""Lock/IPC, prepared layout and no-native lifecycle acceptance fixtures."""

import contextlib
import io
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

TOOLS = Path(__file__).resolve().parents[1] / "tools"
sys.path.insert(0, str(TOOLS))
import resource_telemetry as t
import run_all_runner as runner
import server_run
from workspace_layout import initialize_workspace
from test_report_resource_profile import Trace


def until(fn, seconds=6):
    until_t = time.monotonic() + seconds
    while time.monotonic() < until_t:
        value = fn()
        if value:
            return value
        time.sleep(0.025)
    raise AssertionError("observer did not publish fixture before deadline")


class LifecycleTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.parent = Path(tmp.name)
        self.root = self.parent / "job"

    def start(self, entry="full"):
        initialize_workspace(self.root, prepared_runtime=".lib", job_outputs=True, project_delivery=True)
        c = t.open_session(self.root, "trace", entry, threads=8, fresh=True)
        self.assertIsNotNone(c)
        self.addCleanup(t.close_session, c, 1)
        return c

    def test_owned_shard_includes_attached_worker_and_real_wait4_endpoint(self):
        c = self.start()
        shard = self.root / ".runtime/metrics/invocations" / c.inv
        until(lambda: (shard / "timeline.jsonl").is_file())
        a = t.begin("prepare")
        time.sleep(0.05)
        t.end(a, "success", "computed")
        # This child uses exactly the channel a verified ParentLock worker sees.
        script = """import resource_telemetry as t,sys,time
from pathlib import Path
c=t.open_session(Path(sys.argv[1]),'trace','gap_standalone',attached=True);assert c and not c.owner
x=t.begin('gap.degap',batch='a'*32,tool_attempt='b'*32);time.sleep(.1);t.end(x,'success','cache_reused',origin='older',cache='prior_hit')
y=t.begin('tel.telseeker',batch='a'*32);time.sleep(.05);t.end(y,'skipped','not_run')
assert t.live_profile(Path(sys.argv[1]),'different-run','a'*32) is None
assert t.live_profile(Path(sys.argv[1]),'trace','a'*32)['cutoff']=='pre_delivery'
t.close_session(c,0)"""
        env = {**os.environ, **t.channel(), "PYTHONPATH": str(TOOLS)}
        t.event("START", "grt_step23")
        child = subprocess.Popen([sys.executable, "-B", "-c", script, str(self.root)], env=env)
        code, _ = runner._wait_with_rusage(child)
        self.assertEqual(code, 0)
        t.event("WAIT", "grt_step23", child=child.pid)
        t.event("SUCCESS", "grt_step23")
        time.sleep(0.05)
        t.close_session(c, 0)
        f = self.root / ".runtime/metrics/stage_resources.json"
        until(f.is_file)
        p = t._json(f)["resource_profile"]
        self.assertEqual(p["cutoff"], "final")
        self.assertEqual(len(list(shard.parent.iterdir())), 1)
        self.assertEqual(p["environment"]["requested_threads"], 8)
        self.assertEqual(p["unit_metrics"]["gap.degap"][0]["execution"], "cache_reused")
        self.assertEqual(p["unit_metrics"]["tel.telseeker"][0]["status"], "skipped")
        self.assertNotIn("degap", p["unit_metrics"])
        self.assertIsNotNone(p["unit_metrics"]["step23"][0]["single_max_rss_bytes"])
        self.assertIsNotNone(p["unit_metrics"]["step23"][0]["cpu_s"])
        self.assertAlmostEqual(sum(p["summary"]["stage_share_s"].values()), p["summary"]["wall_s"])
        self.assertNotEqual(p["environment"]["run_class"], "cold_verified")
        self.assertEqual(p["environment"]["cache_scope"], "prior_reuse")

    def test_failed_prepare_keeps_scientific_code_and_releases_lock(self):
        ref = self.parent / "tiny.fa"
        ref.write_text(">x\nACGT\n")
        observed = []

        def fail(*args):
            observed.append(t._client.inv)
            self.assertTrue(t._client.owner)
            self.assertTrue((self.root / ".runtime/run_all/lock").is_dir())
            time.sleep(0.35)
            return 19

        with patch.object(server_run, "prepare_workspace", side_effect=fail):
            self.assertEqual(
                server_run.execute(["-o", str(self.root), "--ref", str(ref), "--ds", str(ref)], TOOLS.parent),
                19,
            )
        self.assertFalse((self.root / ".runtime/run_all/lock").exists())
        f = self.root / ".runtime/metrics/stage_resources.json"
        until(f.is_file)
        env = t._json(f)
        self.assertEqual(env["selection"][0]["inv"], observed[0])
        self.assertEqual(env["resource_profile"]["cutoff"], "interrupted")
        self.assertEqual(env["resource_profile"]["unit_metrics"]["prepare"][0]["status"], "failed")

    def test_prepared_lock_entry_and_numbered_runtime_packaging(self):
        layout = initialize_workspace(
            self.root, prepared_runtime=".lib", job_outputs=True, project_delivery=True
        )
        # Execute the actual preparation copy function (not a simulated glob).
        script = (TOOLS.parent / "prepare.sh").read_text()
        fn = script[script.index("write_prepare_lib() {") :].split("\n}", 1)[0] + "\n}"
        cmd = (
            'set -eu\nSCRIPT_DIR=$1\ncgat_workspace_path(){ printf "%s/%s" "$1" "$2"; }\n'
            + fn
            + '\nwrite_prepare_lib "$2"\n'
        )
        subprocess.run(["bash", "-c", cmd, "fixture", str(TOOLS.parent), str(self.root)], check=True)
        target = layout.path(".lib/tools/resource_telemetry.py")
        self.assertEqual(target.read_bytes(), (TOOLS / "resource_telemetry.py").read_bytes())
        subprocess.run(
            [
                sys.executable,
                "-B",
                "-c",
                'import resource_telemetry; assert resource_telemetry.SCHEMA=="cgat.stage-resources.v1"',
            ],
            cwd=target.parent,
            check=True,
        )
        # Preflight failure is still a prepared-plan invocation; not a fresh preparation.
        import refinement_config

        def fail(*args, **kwargs):
            time.sleep(0.35)
            raise ValueError("fixture preflight")

        with (
            patch("sys.argv", ["run_all_runner.py", "--server-dir", str(self.root)]),
            patch.object(refinement_config, "resolve", side_effect=fail),
            contextlib.redirect_stderr(io.StringIO()),
        ):
            self.assertEqual(runner.main(), 2)
        f = self.root / ".runtime/metrics/stage_resources.json"
        until(f.is_file)
        p = t._json(f)["resource_profile"]
        self.assertEqual(p["environment"]["invocations"][0]["entry"], "prepared_plan")
        self.assertNotIn("prepare", p["unit_metrics"])
        self.assertFalse(layout.path(".run_all/lock").exists())

    def test_legacy_missing_module_and_hostile_metrics_path(self):
        self.root.mkdir()
        c = t.open_session(self.root, "trace", "prepared_plan")
        t.close_session(c, 7)
        time.sleep(0.05)
        self.assertFalse((self.root / ".runtime").exists())
        initialize_workspace(self.root, job_outputs=True, project_delivery=True)
        external = self.parent / "external"
        external.mkdir()
        (self.root / ".runtime/metrics").symlink_to(external)
        c = t.open_session(self.root, "trace", "prepared_plan")
        t.close_session(c, 0)
        time.sleep(0.4)
        self.assertEqual(list(external.iterdir()), [])
        from server_report_collect import optional_resource_profile

        with patch.dict(sys.modules, {"resource_telemetry": None}):
            self.assertIsNone(optional_resource_profile(SimpleNamespace(version=2), "trace"))

    def test_broken_channel_backpressure_and_stuck_writer_cannot_hold_lock(self):
        c = self.start()
        home = self.root / ".runtime/metrics/invocations" / c.inv
        until(lambda: (home / "timeline.jsonl").exists())
        c.sock.close()
        start = time.monotonic()
        for _ in range(100):
            t.end(t.begin("q0"), "failed")
        t.close_session(c, 19)
        self.assertLess(time.monotonic() - start, 0.5)
        until(lambda: (home / "closed.json").exists())
        self.assertNotEqual(t.journal((home / "timeline.jsonl").read_bytes())[-1]["kind"], "close")
        # Nonblocking ENOSPC on the journal must be isolated in the helper.
        f = self.root / ".runtime/metrics/invocations"
        before = set(f.iterdir())
        with patch.object(t.subprocess, "Popen", side_effect=OSError(28, "fixture disk full")):
            c = t.open_session(self.root, "second", "prepared_plan")
            time.sleep(0.1)
            t.close_session(c, 0)
        self.assertEqual(before, set(f.iterdir()))

    def test_linked_retry_and_conflicting_baseline_rejected(self):
        initialize_workspace(self.root, job_outputs=True, project_delivery=True)
        a = Trace("first")
        unit = a.begin(0, "gap.degap")
        a.end(2, unit, status="failed")
        a.close(2, "failed")
        bound = dict(baseline_digest="a" * 64, completion_digest="b" * 64, request_digest="c" * 64)
        a.seal(self.root, bound)
        b = Trace("second", lineage=a.lineage, parent=a.inv)
        b.rs[0]["payload"]["baseline_digest"] = bound["baseline_digest"]
        unit = b.begin(0, "gap.degap")
        b.end(1, unit)
        b.close(1)
        b.seal(self.root)
        p = t.consolidate(self.root, b.inv, publish=False)["resource_profile"]
        self.assertEqual(p["summary"]["wall_s"], 3)
        self.assertEqual(len(p["unit_metrics"]["gap.degap"]), 2)
        fork = Trace("fork", parent=a.inv)
        fork.close(1)
        fork.seal(self.root)
        with self.assertRaisesRegex(ValueError, "lineage"):
            t.consolidate(self.root, fork.inv, publish=False)
        tr = Trace("torn")
        d = self.root / ".runtime/metrics/invocations" / tr.inv
        d.mkdir()
        (d / "timeline.jsonl").write_bytes(tr.raw() + b'{"v":')
        self.assertEqual(
            t.consolidate(self.root, tr.inv, publish=False)["resource_profile"]["cutoff"], "interrupted"
        )

    def test_parent_recovers_sealed_closed_shard_without_stage_resources_and_zero_gap_retry(self):
        import json
        from refine_report import automatic_overview_digest

        layout = initialize_workspace(self.root, job_outputs=True, project_delivery=True)
        fp = layout.path("metadata/grt_final_path.json")
        fp.parent.mkdir(parents=True, exist_ok=True)
        fp.write_text('{"schema":1}\n', encoding="utf-8")
        fp_sha = t.sha(fp.read_bytes())
        base_path = layout.path(".runtime/refinement/lgz_baseline.json")
        base_path.parent.mkdir(parents=True, exist_ok=True)
        base_path.write_text(
            json.dumps({"state": "committed", "binding": {"final_path_sha256": fp_sha}}), encoding="utf-8"
        )
        overview = layout.path("06_report/report.html")
        overview.parent.mkdir(parents=True, exist_ok=True)
        overview.write_text("<html><body>zero-gap-r2</body></html>", encoding="utf-8")
        ov_dig = automatic_overview_digest(overview)

        def write_zero_gap_run(run_id, batch_id, ov_sha):
            req = {"run_id": run_id, "selected": ["degap"]}
            req_p = layout.path(f".runtime/refinement/requests/{run_id}.json")
            req_p.parent.mkdir(parents=True, exist_ok=True)
            req_p.write_bytes(t.encode(req))
            batch = {
                "schema": "cgat.refinement-batch",
                "schema_version": 1,
                "batch_id": batch_id,
                "status": "no_remaining_gaps",
                "gap_count": 0,
                "exit_code": 0,
                "baseline_inputs": {"q3": fp_sha},
                "tools": {"degap": {"status": "no_remaining_gaps"}},
            }
            bp = layout.path(f".runtime/refinement/batches/{batch_id}.json")
            bp.parent.mkdir(parents=True, exist_ok=True)
            bp.write_bytes(t.encode(batch))
            comp = {
                "schema": "cgat.refinement-invocation",
                "schema_version": 1,
                "run_id": run_id,
                "request_sha256": t.sha(t.encode(req)),
                "batch_id": batch_id,
                "batch_sha256": t.sha(bp.read_bytes()),
                "overview_files": {"06_report/report.html": ov_sha},
                "exit_code": 0,
            }
            cp = layout.path(f".runtime/refinement/completions/{run_id}.json")
            cp.parent.mkdir(parents=True, exist_ok=True)
            cp.write_bytes(t.encode(comp))

        write_zero_gap_run("run1", "1" * 32, "0" * 64)
        write_zero_gap_run("run2", "2" * 32, ov_dig)
        idx = layout.path("04_refinement/automatic/index.json")
        idx.parent.mkdir(parents=True, exist_ok=True)
        idx.write_text(
            json.dumps({"schema": "cgat.refinement-jobs-index.v1", "completion": ".runtime/refinement/completions/run2.json"}),
            encoding="utf-8",
        )
        b1 = t._binding(self.root, "run1")
        tr1 = Trace("run1")
        tr1.rs[0]["payload"]["baseline_digest"] = b1["baseline_digest"]
        u = tr1.begin(0, "step1")
        tr1.end(5, u)
        tr1.close(5, "failed")
        tr1.seal(self.root, b1)
        # No stage_resources.json exists (scheduler killed collector mid-consolidate).
        self.assertFalse((self.root / ".runtime/metrics/stage_resources.json").exists())
        b3 = t._binding(self.root, "run3")
        self.assertEqual(t._parent(self.root, "run3", "full", b3), (tr1.lineage, tr1.inv))
        # A real non-zero-gap batch on run2 must NOT chain back to run1.
        b2_path = layout.path(f".runtime/refinement/batches/{'2' * 32}.json")
        b2_data = json.loads(b2_path.read_text())
        b2_data["status"] = "published"
        b2_data["gap_count"] = 2
        b2_path.write_bytes(t.encode(b2_data))
        c2_path = layout.path(".runtime/refinement/completions/run2.json")
        c2_data = json.loads(c2_path.read_text())
        c2_data["batch_sha256"] = t.sha(b2_path.read_bytes())
        c2_path.write_bytes(t.encode(c2_data))
        self.assertEqual(t._parent(self.root, "run3", "full", b3), (None, None))

    def test_stuck_final_writer_is_never_joined_by_lock_owner(self):
        started = threading.Event()
        release = threading.Event()
        finished = threading.Event()

        class Writer:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                finished.set()

            def wait(self):
                started.set()
                release.wait(4)

        ref = self.parent / "tiny.fa"
        ref.write_text(">x\nACGT\n")

        def failed_prepare(*args):
            self.assertTrue(started.wait(2))
            return 23

        try:
            with (
                patch.object(t.subprocess, "Popen", return_value=Writer()),
                patch.object(server_run, "prepare_workspace", side_effect=failed_prepare),
            ):
                self.assertEqual(
                    server_run.execute(
                        ["-o", str(self.root), "--ref", str(ref), "--ds", str(ref)], TOOLS.parent
                    ),
                    23,
                )
                self.assertFalse(finished.is_set())
                self.assertFalse((self.root / ".runtime/run_all/lock").exists())
        finally:
            release.set()
        self.assertTrue(finished.wait(1))

    def test_engine_and_adapter_identity_and_outer_assignment_sources(self):
        from lgz_core.repair_common import ENGINE_SHA256
        from lgz_compat import engine_source_files
        import refinement_native, refinement_degap

        import json
        golden_engine_sha = json.loads(
            Path(__file__).with_name("backbone_mode_a_golden.json").read_bytes()
        )["ENGINE_SHA256"]
        self.assertEqual(len(engine_source_files(TOOLS)), 168)
        self.assertEqual(ENGINE_SHA256, golden_engine_sha)
        self.assertNotIn(TOOLS / "resource_telemetry.py", engine_source_files(TOOLS))
        for module, h in [
            (refinement_native, "d7b80f94a6e7ac0903ca08cf461c0ae145e9f57ceca9098c248e5bb4d3f517ff"),
            (refinement_degap, "44e4530451063fc49db20584136e609fe5a6779c36add87101c27e8808ea6101"),
        ]:
            self.assertEqual(
                t.sha(t.encode({f: t.sha((TOOLS / f).read_bytes()) for f in module.ADAPTER_FILES})), h
            )
        for f, h in [
            ("alignment_tasks.py", "cf21ac20dbadeab8fb8893c4b5b83bd43f4b63b9aa60ed6cde0b2c268d8d954e"),
            ("run_outer_checkpoints.py", "f3055a19dd6baf6a6ffa2f818f93b54eb0c7dc635507dbfe5e9c97814d7c00ee"),
            ("refinement_reads.py", "0731540806c1bd3126bb26a7839d9ac1d1e13ae15e6a14f0ce196e5b2e45bec8"),
        ]:
            self.assertEqual(t.sha((TOOLS / f).read_bytes()), h)


class PipelineBoundaryTests(unittest.TestCase):
    """Exercise the real batch/lock entrypoints with tiny, fake science."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "job"
        self.messages = []
        self.trace = SimpleNamespace(
            parent_attempt=None,
            batches=set(),
            conversions=set(),
            send=lambda k, p: self.messages.append((k, p)),
            receive=lambda: None,
        )

    def result(self):
        units = {p["attempt"]: p["unit_id"] for k, p in self.messages if k == "begin"}
        return [(units[p["attempt"]], p) for k, p in self.messages if k == "end"]

    def test_actual_gap_batch_zero_gap_and_previous_native_origin(self):
        import refinement_batch as batch
        from server.tests.test_refinement_native import workspace

        groups, _, _ = workspace(self.root, gap=0, name="chrN")
        with (
            patch.object(t, "_client", self.trace),
            patch.object(batch, "find_completed", side_effect=AssertionError),
        ):
            batch.execute_batch(self.root, groups, 2, tools="degap,quartet")
        outcomes = {k: p["status"] for k, p in self.result()}
        self.assertEqual(outcomes["gap.degap"], "skipped")
        self.assertEqual(outcomes["gap.quartet"], "skipped")
        self.assertEqual(outcomes["gap.lrgapcloser"], "not_requested")
        self.messages.clear()
        root = self.root.parent / "second"
        groups, _, _ = workspace(root)
        origin = "c" * 32
        previous = dict(
            tool="quartet",
            run_id=origin,
            staging=str(root / "stage"),
            provenance={
                "execution": {"recipe": {"reads": []}, "native_reused": True, "native_origin": origin}
            },
        )
        with (
            patch.object(t, "_client", self.trace),
            patch.object(batch, "find_completed", return_value=previous),
            patch.object(batch, "stage_refinement", side_effect=AssertionError),
            patch.object(batch, "build_source_evidence", return_value=None),
            patch.object(batch, "build_tool_report", return_value={"fixture": "report"}),
            patch.object(batch, "render_overview", return_value={"fixture": "overview"}),
        ):
            res = batch.execute_batch(root, groups, 2, tools="quartet")
        begin = next(p for k, p in self.messages if k == "begin" and p["unit_id"] == "gap.quartet")
        end = next(p for u, p in self.result() if u == "gap.quartet")
        self.assertEqual((end["execution"], end["origin_ref"]), ("cache_reused", origin))
        self.assertNotEqual(begin["tool_attempt"], origin)
        self.assertNotIn(begin["attempt"], str(res))

    def test_actual_tel_batch_alias_blocked_parent_and_nothing_requested(self):
        from telomere_batch import run

        l = initialize_workspace(self.root, job_outputs=True, project_delivery=True)
        lock = runner.WorkspaceLock(self.root, "tel-run")
        lock.acquire()
        self.addCleanup(lock.release)
        req = {"run_id": "tel-run", "selected": ["telseeker"], "groups": {"ont": [], "hifi": []}}
        with (
            patch.object(t, "_client", self.trace),
            patch("telomere_batch.resolve", side_effect=ValueError("blocked parent")),
        ):
            with self.assertRaisesRegex(ValueError, "blocked parent"):
                run(l, lock, req, 2)
            self.assertEqual(run(l, lock, dict(req, selected=[]), 2), 0)
        rows = self.result()
        self.assertIn(("tel.telseeker", "skipped"), [(k, p["status"]) for k, p in rows])
        self.assertNotIn("gap.degap", [k for k, _ in rows])
        self.assertIn(("tel.teloclip", "not_requested"), [(k, p["status"]) for k, p in rows])

    def test_standalone_parents_propagate_only_bounded_worker_capability(self):
        import post_lgz_refinement as gap, post_lgz_telomere_refinement as tel

        l = initialize_workspace(self.root, job_outputs=True, project_delivery=True)
        observed = []

        def child(command, *, environment):
            c = t._client
            observed.append(c)
            self.assertEqual(environment["GPM_REPORT_RUN_ID"], c.run)
            self.assertEqual(t.channel()[t._token_env], environment[t._token_env])
            self.assertNotIn(str(l.root), environment[t._token_env])
            time.sleep(0.3)
            return 17

        with (
            patch("sys.argv", ["post_lgz_refinement.py", "--server-dir", str(self.root)]),
            patch.object(gap, "resolve", return_value=({}, {})),
            patch.object(gap, "preflight"),
            patch.object(gap, "save_request", return_value={}),
            patch.object(gap, "run_child_group", side_effect=child),
        ):
            self.assertEqual(gap.main(), 17)
        with (
            patch.object(tel, "reads_config", return_value=({}, {})),
            patch.object(tel, "save", return_value={}),
            patch.object(tel, "run_child_group", side_effect=child),
        ):
            self.assertEqual(tel.main(["--server-dir", str(self.root)]), 17)
        self.assertFalse(l.path(".run_all/lock").exists())
        self.assertEqual([c.entry for c in observed], ["gap_standalone", "tel_standalone"])
        self.assertEqual(len({c.inv for c in observed}), 2)
        self.assertIsNone(t._client)
        self.assertNotIn(t._token_env, os.environ)
