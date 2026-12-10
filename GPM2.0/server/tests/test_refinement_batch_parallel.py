"""Tiny process/receipt fixtures. No native alignments or resource speed claims."""
from contextlib import ExitStack
import hashlib
import json
import os
from pathlib import Path
import shutil
import socketserver
import threading
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

TESTS = Path(__file__).resolve().parent
TOOLS = TESTS.parent / "tools"
sys.path[:0] = [str(TESTS), str(TOOLS)]
import refinement_batch as batch
import post_lgz_refinement as downstream
import resource_telemetry as telemetry
from refinement_recipes import degap_worker_budget, worker_limit
from test_refinement_native import workspace
from test_report_resource_profile import Trace


def until(predicate):
    stop = time.monotonic() + 8
    while not predicate():
        if time.monotonic() >= stop:
            raise AssertionError("timed out waiting for fixture barrier")
        time.sleep(.01)


def staged(root, tool, run_id):
    raw = root / "hifi.fq"
    reads = [dict(technology="hifi", path=str(raw.resolve()), sha256=hashlib.sha256(raw.read_bytes()).hexdigest())]
    result = dict(tool=tool, run_id=run_id, staging=str(root / ".runtime/refinement" / batch.TOOL_DIRECTORIES[tool] / run_id / "final"),
                provenance={"execution": {"recipe": {"reads": reads}}})
    directory = Path(result["staging"])
    directory.mkdir(parents=True, exist_ok=True)
    (directory/"provenance.json").write_text(json.dumps(result["provenance"]))
    return result


def fake_native(root, tool, groups, threads, *, run_id):
    spec = json.loads((root / "scenario").read_text()).get(tool, {})
    assert os.getpid() == os.getpgrp() and Path.cwd().name == run_id
    assert os.environ["TMPDIR"] == str(Path.cwd()) and "CGAT_TELEMETRY_CHANNEL" not in os.environ
    if os.environ.get("CGAT_RESOURCE_BROKER"):
        assert os.environ["CGAT_RESOURCE_SCOPE"] == "gap." + tool + ":" + run_id
        assert os.environ["CGAT_RESOURCE_TOKEN"]
    if os.environ.get("CGAT_REFINE_GRANTED_CPU"):
        assert not os.environ.get("CGAT_RESOURCE_BROKER") and not os.environ.get("CGAT_RESOURCE_TOKEN")
        assert len(os.sched_getaffinity(0)) == int(os.environ["CGAT_REFINE_GRANTED_CPU"])
    (root / (tool + ".started")).write_text(str(threads))
    (root / (tool + ".cpus")).write_text(json.dumps(sorted(os.sched_getaffinity(0))))
    if spec.get("descendant"):
        subprocess.Popen([sys.executable, "-c", "import sys,time,os;from pathlib import Path;"
                          "Path(sys.argv[1]).write_text(str(os.getpid()));time.sleep(60)",
                          str(root / "detached")], start_new_session=True)
        until((root / "detached").exists)
    if layer := spec.get("kill_layer"):
        (root / "native-pid").write_text(str(os.getpid()))
        target = os.getppid()
        if layer == "owner":
            target = int(Path(f"/proc/{target}/stat").read_text().rsplit(") ", 1)[1].split()[1])
        os.kill(target, signal.SIGKILL)  # only that supervisor, never a process group
        time.sleep(60)
    if "wait" in spec:
        until(lambda: (root / spec["wait"]).exists())
    if "tamper" in spec:
        with open(spec["tamper"], "a") as f:
            f.write("N\n")
    if spec.get("cancel"):
        wait_tool = spec["cancel"] if isinstance(spec["cancel"], str) else "degap"
        journal = next((root / ".runtime/refinement/batches").glob("*.json"))
        until(lambda: json.loads(journal.read_text())["tools"][wait_tool]["status"] == "native_completed")
        stubborn = subprocess.Popen([sys.executable, "-c", "import signal,time,sys;from pathlib import Path;"
                                     "signal.signal(signal.SIGTERM,signal.SIG_IGN);"
                                     "Path(sys.argv[1]).touch();time.sleep(20)", str(root / "ready")])
        (root / "grandchild").write_text(str(stubborn.pid))
        until((root / "ready").exists)
        os.kill(int(os.environ["CGAT_TEST_OWNER"]), signal.SIGTERM)
        time.sleep(20)
    if spec.get("crash"):
        os._exit(37)
    if spec.get("bad_recipe"):
        recipe = batch.automatic_dir(root, tool)/"01_inputs"/run_id/"recipe.json"
        recipe.parent.mkdir(parents=True)
        recipe.write_text(json.dumps(dict(reads=[dict(technology="hifi", path=groups["hifi"][0], sha256="a"*64)])))
        raise ValueError("controlled failure with divergent recipe")
    if spec.get("fail"):
        raise ValueError("controlled tool failure")
    result = staged(root, tool, run_id)
    result["provenance"]["execution"]["recipe"]["reads"] = [
        dict(technology=k, path=p, sha256=hashlib.sha256(Path(p).read_bytes()).hexdigest())
        for k, paths in groups.items() for p in paths]
    (Path(result["staging"])/"provenance.json").write_text(json.dumps(result["provenance"]))
    (root / (tool + ".finished")).touch()
    return result


def fake_tel_native(tool, layout, job, parent, counts, groups, threads):
    assert os.getpid() == os.getpgrp() and Path.cwd().name == job.name
    assert not layout.path(".runtime/telomere/current.json").exists()
    (job / "native-started").touch()
    (layout.root / (tool + ".started")).touch()
    scenario = layout.root/"tel-scenario"
    mode = scenario.read_text() if scenario.exists() else "partial"
    if mode == "partial":
        until((layout.root / (("degap" if tool == "teloclip" else "teloclip") + ".started")).exists)
        if tool == "degap":
            raise RuntimeError("controlled telomere failure")
    if mode == "cancel" and tool == "degap":
        def saved():
            return any(json.loads(p.read_bytes()).get("tools", {}).get("teloclip", {}).get("status") == "native_completed"
                       for p in layout.path(".runtime/telomere/batches").glob("*.json"))
        until(saved)
        os.kill(int(os.environ["CGAT_TEST_OWNER"]), signal.SIGTERM)
        time.sleep(15)
    if mode == "resume" and tool == "teloclip":
        raise AssertionError("sealed teloclip result must be reused")
    if mode == "pipeline":
        # Four concurrently runnable child stages, not a single fake -t value.
        procs = [subprocess.Popen([sys.executable, "-Bc", "import os,sys,time,json;from pathlib import Path;"
                                  "Path(sys.argv[1]).write_text(json.dumps([time.monotonic_ns(),"
                                  "sorted(os.sched_getaffinity(0))]));time.sleep(.15)", str(job/f"stage-{i}")])
                 for i in range(4)]
        assert all(p.wait() == 0 for p in procs)
        (job/"pipeline-end").write_text(str(time.monotonic_ns()))
    return parent.path, "completed", {}, {"threads": threads, "recipe": "fixture", "runtime_sha256": "f"*64}



def worker_command():
    return [sys.executable, "-B", "-c",
            "import runpy,sys;sys.path.insert(0,sys.argv[1]);"
            "from test_refinement_batch_parallel import fake_native,fake_tel_native;"
            "import refinement_native;refinement_native.stage_refinement=fake_native;"
            "import telomere_batch;telomere_batch.execute=fake_tel_native;"
            "runpy.run_path(sys.argv[2],run_name='__main__')", str(TESTS), str(TOOLS / "refinement_batch.py")]


class ParallelTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, CGAT_TEST_OWNER=str(os.getpid())))
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())) / "job"
        self.groups, self.genome, _ = workspace(self.root)
        self.enterContext(patch.object(batch, "_worker_command", worker_command))
        self.enterContext(patch.object(batch, "find_completed", return_value=None))
        for func in ("sync_workspace", "build_source_evidence", "build_failure_report", "render_overview"):
            self.enterContext(patch.object(batch, func, return_value={}))
        self.reports = []
        self.enterContext(patch.object(batch, "build_tool_report", side_effect=self.report))

    def report(self, root, result):
        self.reports.append(result["tool"])
        return {}

    def execute(self, scenario, tools="tgsgapcloser,degap"):
        (self.root / "scenario").write_text(json.dumps(scenario))
        return batch.execute_batch(self.root, self.groups, 4, tools=tools, max_parallel_tools=2)

    def test_out_of_order_native_completion_canonical_publication_order(self):
        result = self.execute({"tgsgapcloser": {"wait": "lrgapcloser.finished"},
                               "lrgapcloser": {"wait": "tgsgapcloser.started"}},
                              tools="lrgapcloser,tgsgapcloser")
        self.assertEqual(result["exit_code"], 0, result["batch"])
        self.assertEqual(self.reports, ["tgsgapcloser", "lrgapcloser"])
        self.assertEqual(list(result["staged_results"]), self.reports)
        self.assertEqual((self.root / "tgsgapcloser.started").read_text(), "2")

    def test_isolated_failure_and_crash_leave_staging(self):
        for error in ("fail", "crash"):
            with self.subTest(error=error):
                result = self.execute({"tgsgapcloser": {error: True}})
                self.assertEqual(result["batch"]["status"], "partial_failure", result)
                self.assertEqual(list(result["staged_results"]), ["degap"])
                self.assertTrue(Path(result["staged_results"]["degap"]["staging"]).is_dir())

    def test_sibling_failure_preserves_valid_staged_outputs(self):
        result = self.execute({"lrgapcloser": {"wait": "tgsgapcloser.finished", "fail": True}},
                              tools="lrgapcloser,tgsgapcloser")
        self.assertEqual(result["batch"]["status"], "partial_failure", result)
        self.assertEqual(list(result["staged_results"]), ["tgsgapcloser"])
        self.assertTrue(Path(result["staged_results"]["tgsgapcloser"]["staging"]).is_dir())

    def test_hit_overlaps_fresh_attempt_without_worker(self):
        def cached(root, tool, groups):
            if tool == "lrgapcloser":
                until((root / "tgsgapcloser.started").exists)
                (root / "cache-checked").touch()
                return staged(root, tool, "a" * 32)
        with patch.object(batch, "find_completed", side_effect=cached):
            result = self.execute({"tgsgapcloser": {"wait": "cache-checked"}},
                                  tools="lrgapcloser,tgsgapcloser")
        self.assertFalse((self.root / "lrgapcloser.started").exists())
        self.assertEqual(result["batch"]["tools"]["lrgapcloser"]["reused_from"], "a" * 32)
        self.assertEqual(result["exit_code"], 0)

    def test_cancellation_drains_and_preserves_sealed_success(self):
        with self.assertRaises(downstream.Terminated):
            self.execute({"lrgapcloser": {"cancel": "tgsgapcloser"}},
                         tools="lrgapcloser,tgsgapcloser")
        receipt = json.loads(next((self.root / ".runtime/refinement/batches").glob("*.json")).read_text())
        self.assertEqual(receipt["status"], "interrupted")
        self.assertEqual(receipt["tools"]["lrgapcloser"]["status"], "interrupted")
        self.assertTrue(Path(receipt["tools"]["tgsgapcloser"]["final_staging"]).is_dir())
        stat = Path("/proc") / (self.root / "grandchild").read_text() / "stat"
        until(lambda: not stat.exists() or stat.read_text().rsplit(") ", 1)[1].startswith("Z"))

    def test_all_cache_hits_and_zero_gaps_allocate_nothing(self):
        cached = lambda root, tool, groups: staged(root, tool, "b" * 32)
        with (patch.object(batch, "find_completed", side_effect=cached) as lookup,
              patch.object(batch, "_broker_overlay", side_effect=AssertionError) as broker,
              patch.object(batch, "_worker_command", side_effect=AssertionError) as worker):
            self.assertEqual(self.execute({})["exit_code"], 0)
            self.assertEqual(lookup.call_count, 2)
            self.genome.write_text(">chr1\nAAAA\n")
            self.assertEqual(self.execute({})["batch"]["status"], "no_remaining_gaps")
            self.assertEqual(lookup.call_count, 2)
            broker.assert_not_called()
            worker.assert_not_called()

    def test_interrupted_cache_hit_identifies_origin_with_stat_metadata(self):
        cached = staged(self.root, "tgsgapcloser", "a" * 32)
        with patch.object(batch, "find_completed", side_effect=lambda r,t,g: cached if t == "tgsgapcloser" else None):
            with self.assertRaises(downstream.Terminated):
                self.execute({"lrgapcloser": {"cancel": "tgsgapcloser"}},
                             tools="lrgapcloser,tgsgapcloser")
        receipt = json.loads(next((self.root/".runtime/refinement/batches").glob("*.json")).read_bytes())
        hit = receipt["tools"]["tgsgapcloser"]
        self.assertNotEqual(hit["request_attempt"], hit["run_id"])
        self.assertEqual((hit["run_id"], hit["reused_from"], hit["status"]), ("a"*32, "a"*32, "native_completed"))
        raw_st = (self.root / "hifi.fq").stat()
        self.assertEqual(receipt["reads_inputs"][str(self.root/"hifi.fq")], {"size": raw_st.st_size, "mtime_ns": raw_st.st_mtime_ns})
        self.assertEqual(json.loads(Path(hit["completion"]).read_bytes())["result"], cached)

        with patch.object(batch, "find_completed", side_effect=lambda r,t,g: cached if t == "tgsgapcloser" else None):
            self.assertEqual(self.execute({}, tools="lrgapcloser,tgsgapcloser")["exit_code"], 0)

    def test_late_parent_failure_real_telemetry(self):
        def measure(_root, result, _threads):
            if result["tool"] == "degap":
                time.sleep(.25)
                raise ValueError("controlled failure after native exit")
        client = telemetry.open_session(self.root, "parallel", "gap_standalone", threads=4, fresh=True)
        self.assertIsNotNone(client)
        try:
            with patch.object(batch, "build_source_evidence", side_effect=measure):
                result = self.execute({})
        finally:
            telemetry.close_session(client, 1)
        self.assertEqual(result["batch"]["status"], "partial_failure")
        path = self.root/".runtime/metrics/stage_resources.json"
        until(path.exists)
        profile = json.loads(path.read_bytes())["resource_profile"]
        telemetry.validate_profile(profile)
        rows = profile["unit_metrics"]
        self.assertEqual(rows["gap.degap"][0]["status"], "failed")
        self.assertEqual(rows["gap.tgsgapcloser"][0]["status"], "success")
        self.assertGreater(profile["summary"]["wall_s"] - rows["gap.degap"][0]["wall_s"], .24)

    def test_real_profile_marks_cached_as_cache_reused(self):
        with ExitStack() as stack:
            client = telemetry.open_session(self.root, "reuse", "gap_standalone", threads=4, fresh=True)
            self.assertIsNotNone(client)
            cache = staged(self.root, "tgsgapcloser", "c"*32)
            stack.enter_context(patch.object(batch, "find_completed", side_effect=lambda r,t,g:
                                             cache if t == "tgsgapcloser" else None))
            try:
                result = self.execute({})
            finally:
                telemetry.close_session(client, result["exit_code"] if "result" in locals() else 1)
            shard = self.root/".runtime/metrics/invocations"/client.inv
            published = self.root/".runtime/metrics/stage_resources.json"
            until(lambda: published.exists() and json.loads(published.read_bytes())["selection"][-1]["inv"] == client.inv)
            records = telemetry.journal((shard/"timeline.jsonl").read_bytes())
            profile = telemetry.project([records], "final")
            telemetry.validate_profile(profile)
            self.assertEqual(profile["unit_metrics"]["gap.tgsgapcloser"][0]["execution"], "cache_reused")

    def test_short_quartet_no_native_admission(self):
        self.genome.write_text(">chr1\nAAANNAAA\n")
        def noop(root, tool, groups, threads, *, run_id):
            result = staged(root, tool, run_id)
            result["provenance"]["execution"]["recipe"]["reads"] = [dict(technology="hifi", path=groups["hifi"][0],
                                                                         not_consumed=True)]
            return result
        client = telemetry.open_session(self.root, "noop", "gap_standalone", threads=4, fresh=True)
        try:
            with patch.object(batch, "stage_refinement", side_effect=noop) as writer:
                result = self.execute({}, tools="tgsgapcloser,quartet")
        finally:
            telemetry.close_session(client, 0)
        path = self.root/".runtime/metrics/stage_resources.json"
        until(path.exists)
        profile = json.loads(path.read_bytes())["resource_profile"]
        telemetry.validate_profile(profile)
        row = profile["unit_metrics"]["gap.quartet"][0]
        self.assertEqual((row["status"], row["execution"]), ("skipped", "not_run"))
        self.assertIsNone(row["wall_s"])
        self.assertTrue(profile["unit_metrics"]["other"])
        self.assertEqual(result["exit_code"], 0, result["batch"])
        self.assertFalse((self.root / "quartet.started").exists())
        self.assertEqual(writer.call_count, 1)

    def test_worker_caps_and_serial_default(self):
        self.genome.write_text(">chr\n" + ("A" + "N" * 100) * 16 + "A\n")
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(batch.parallel_width(64, 4, None), 2)
            self.assertEqual(batch.parallel_width(4, 4, None), 1)
            with patch.dict(os.environ, CGAT_REFINE_PARALLEL_TOOLS="1"):
                self.assertEqual(batch.parallel_width(64, 4, None), 1)
            self.assertEqual(degap_worker_budget(self.genome, 64)[0], 4)
            with patch.dict(os.environ, CGAT_DEGAP_MAX_WORKERS="7", CGAT_TELSEEKER_MAX_WORKERS="6"):
                self.assertEqual(degap_worker_budget(self.genome, 64), (7, 9))
                self.assertEqual(worker_limit("TELSEEKER", 64), 6)
                self.assertEqual(worker_limit("TELSEEKER", 64, 2), 2)
            with patch.dict(os.environ, CGAT_RESOURCE_BROKER="/fixture/not-live"):
                # Unreachable/incomplete broker env falls back cleanly to safe local cap.
                self.assertEqual(degap_worker_budget(self.genome, 64)[0], 4)
                with patch("refinement_recipes.broker_control", return_value=dict(total_cpu=2, draining=True)):
                    with self.assertRaisesRegex(ValueError, "requires an attempt lease"):
                        degap_worker_budget(self.genome, 64)


def run_stalled_fixture(root):
    # Stall inside a parent cache lookup with signals blocked, as in a native
    # read/hash. The enclosing lock owner must not depend on its finally block.
    root = Path(root)
    def lookup(_root, tool, groups):
        if tool == "tgsgapcloser":
            until((root/"detached").exists)
            signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGTERM, signal.SIGINT})
            (root/"stalled").touch()
            time.sleep(30)
    with (patch.object(batch, "find_completed", side_effect=lookup), patch.object(batch, "sync_workspace"),
          patch.object(batch, "_worker_command", worker_command)):
        batch.execute_batch(root, {"hifi":[str(root/"hifi.fq")], "ont":[]}, 4, tools="degap,tgsgapcloser",
                            max_parallel_tools=2)


def run_layer_loss_fixture(directory, layer):
    root = Path(directory)
    (root/"scenario").write_text(json.dumps(dict(degap=dict(descendant=True, kill_layer=layer))))
    with (patch.object(batch, "sync_workspace"), patch.object(batch, "_worker_command", worker_command),
          patch.object(batch, "render_overview", return_value={}), patch.object(batch, "build_failure_report", return_value={})):
        result = batch.execute_batch(root, {"hifi": [str(root/"hifi.fq")], "ont": []}, 2, tools="degap")
    error = result["batch"]["tools"]["degap"].get("error", "")
    return result["exit_code"] if "exited -9" in error else 70


class WireBroker:
    """Controlled wire peer for denial/disconnect/protocol-path tests, not a resource meter."""
    def __init__(self, directory, mode="grant"):
        self.mode, self.ops = mode, []
        owner = self
        class Handler(socketserver.StreamRequestHandler):
            def handle(self):
                req = json.loads(self.rfile.readline())
                op = req["op"]
                owner.ops.append((op, req["scope"]))
                if op == "request":
                    reply = dict(status="grant", cpu=req["desired_cpu"], lease_id="test-lease")
                    if owner.mode == "refused":
                        reply = dict(status="denied")
                elif op == "status":
                    reply = dict(status="ok", draining=owner.mode == "draining", cancelled=False)
                else:
                    reply = dict(status="ok")
                self.wfile.write(json.dumps(reply).encode()+b"\n")
        self.path = str(directory/"broker.sock")
        self.server = socketserver.UnixStreamServer(self.path, Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval":.02})
        self.thread.start()

    def env(self):
        return dict(CGAT_RESOURCE_BROKER=self.path, CGAT_RESOURCE_TOKEN="fixture", CGAT_RESOURCE_SCOPE="outer",
                    CGAT_REFINE_ATTEMPT_PEAK_BYTES="10", CGAT_REFINE_ADMISSION_TIMEOUT="1")

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()


class GuardianTests(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.root = self.folder/"job"
        self.groups, _, _ = workspace(self.root)
        self.enterContext(patch.object(batch, "sync_workspace"))
        self.enterContext(patch.object(batch, "render_overview", return_value={}))
        self.enterContext(patch.object(batch, "build_failure_report", return_value={}))
        self.enterContext(patch.object(batch, "_worker_command", worker_command))

    def execute(self, spec=None):
        (self.root/"scenario").write_text(json.dumps(dict(degap=spec or {})))
        return batch.execute_batch(self.root, self.groups, 2, tools="degap", max_parallel_tools=1)

    def test_wrapper_drains_before_return_even_if_coordinator_cannot_handle_signal(self):
        broker = WireBroker(self.folder)
        self.addCleanup(broker.close)
        env = dict(os.environ, **broker.env())
        (self.root/"scenario").write_text(json.dumps(dict(degap=dict(descendant=True, wait="never"))))
        worker = [sys.executable, "-Bc", "from test_refinement_batch_parallel import run_stalled_fixture;"
                  "import sys;run_stalled_fixture(sys.argv[1])", str(self.root)]
        env["PYTHONPATH"] = os.pathsep.join([str(TESTS), str(TOOLS), env.get("PYTHONPATH", "")])
        wrapper = "import sys,os,json;from post_lgz_refinement import run_child_group;" \
                  "sys.exit(run_child_group(json.loads(sys.argv[1]),environment=dict(os.environ)))"
        for sig in (signal.SIGINT, signal.SIGTERM):
            with self.subTest(sig=sig):
                for name in ("detached", "stalled"):
                    (self.root/name).unlink(missing_ok=True)
                proc = subprocess.Popen([sys.executable, "-Bc", wrapper, json.dumps(worker)], env=env)
                try:
                    until((self.root/"stalled").exists)
                    leaf = int((self.root/"detached").read_text())
                    proc.send_signal(sig)
                    self.assertEqual(proc.wait(timeout=9), 128+sig)
                    self.assertFalse(Path(f"/proc/{leaf}").exists())
                    self.assertIn("cancel", [op for op, _ in broker.ops])
                finally:
                    if proc.poll() is None:
                        proc.terminate(); proc.wait(timeout=10)

    def assert_layer_drained(self, layer, overlay):
        command = [sys.executable, "-Bc", "import sys; from test_refinement_batch_parallel import run_layer_loss_fixture;"
                   "sys.exit(run_layer_loss_fixture(*sys.argv[1:]))", str(self.root), layer]
        files = [self.root/name for name in ("native-pid", "detached")]
        for path in files:
            path.unlink(missing_ok=True)
        env = {**os.environ, "CGAT_REFINE_ATTEMPT_TIMEOUT": "20", **overlay}
        env["PYTHONPATH"] = os.pathsep.join([str(TESTS), str(TOOLS), env.get("PYTHONPATH", "")])
        try:
            self.assertEqual(downstream.run_child_group(command, environment=env), 1)
            for path in files:
                self.assertFalse(Path("/proc", path.read_text()).exists(), path.name)
        except BaseException:
            for path in files:
                if path.exists():
                    try:
                        os.kill(int(path.read_text()), signal.SIGKILL)
                    except ProcessLookupError:
                        pass
            raise

    def test_guard_sigkill_drains_native_and_detached_child_before_wrapper_returns(self):
        broker = WireBroker(self.folder)
        self.addCleanup(broker.close)
        for layer in ("guard", "owner"):
            for configured in (False, True):
                with self.subTest(layer=layer, broker=configured):
                    self.assert_layer_drained(layer, broker.env() if configured else {})
        self.assertIn("started", [op for op, _ in broker.ops])

    def test_guard_loss_with_real_broker(self):
        try:
            from dynamic_resources import ResourceLedger
            from resource_broker import ResourceBroker
        except ImportError:
            self.skipTest("sibling broker is not on this verification path")
        book = ResourceLedger(2, sampler=fixture_meter(), reserve_bytes=0, cache_margin_bytes=0)
        with ResourceBroker(book, runtime_dir=self.folder/"ledger") as broker:
            self.assert_layer_drained("guard", {**broker.env_overlay("test"), "CGAT_REFINE_ATTEMPT_PEAK_BYTES": "10"})
            until(lambda: book.snapshot()["active_leases"] == 0)

    def test_draining_denied_dead_socket_and_no_double_charge(self):
        broker = WireBroker(self.folder, "draining")
        self.enterContext(patch.dict(os.environ, broker.env()))
        try:
            for mode in ("draining", "refused"):
                broker.mode = mode
                self.assertEqual(self.execute()["exit_code"], 1)
                self.assertFalse((self.root/"degap.started").exists())
            broker.mode = "grant"
            self.assertEqual(self.execute(dict(fail=True))["exit_code"], 1)
            self.assertTrue((self.root/"degap.started").is_file())
            self.assertIn("cancel", [op for op, _ in broker.ops])
        finally:
            broker.close()
        # Dead broker socket falls back cleanly to safe local cap (unless strict).
        self.assertEqual(degap_worker_budget(self.root/"unused", 8), (1, 8))

    def test_broker_loss_and_attempt_timeout_reap_detached_native(self):
        for timeout in (False, True):
            with self.subTest(timeout=timeout), ExitStack() as stack:
                (self.root/"detached").unlink(missing_ok=True)
                broker = WireBroker(self.folder)
                stack.callback(Path(broker.path).unlink, missing_ok=True)
                stack.enter_context(patch.dict(os.environ, broker.env()))
                if timeout:
                    stack.enter_context(patch.dict(os.environ, CGAT_REFINE_ATTEMPT_TIMEOUT="1.5"))
                    stack.callback(broker.close)
                else:
                    def disconnect():
                        until((self.root/"detached").exists)
                        broker.close()
                    thread = threading.Thread(target=disconnect)
                    thread.start()
                    stack.callback(thread.join, 10)
                result = self.execute(dict(descendant=True, wait="never"))
                self.assertEqual(result["exit_code"], 1)
                self.assertFalse(Path("/proc", (self.root/"detached").read_text()).exists())
                self.assertIn("started", [op for op, _ in broker.ops])

    def test_protocol_failures_each_cancel_scope(self):
        broker = WireBroker(self.folder)
        self.addCleanup(broker.close)
        self.enterContext(patch.dict(os.environ, broker.env()))
        for script in ("import os;os._exit(7)", "pass", "open('result.json','w').write('invalid')",
                       "import json;json.dump({'error':'fixture'},open('result.json','w'))",
                       "import json;json.dump({'result':{'tool':'degap','run_id':'wrong'}},open('result.json','w'))"):
            broker.ops.clear()
            with patch.object(batch, "_worker_command", return_value=[sys.executable, "-Bc", script]):
                self.assertEqual(self.execute()["exit_code"], 1)
            self.assertIn("cancel", [op for op, _ in broker.ops])
            self.assertIn("finished", [op for op, _ in broker.ops])

    def test_real_broker_process_death_during_native_group(self):
        try:
            import resource_broker
        except ImportError:
            self.skipTest("sibling broker is not on this verification path")
        code = """import json,sys,time
from pathlib import Path
from dynamic_resources import ResourceLedger
from resource_broker import ResourceBroker
from test_refinement_batch_parallel import fixture_meter
with ResourceBroker(ResourceLedger(2,sampler=fixture_meter(),reserve_bytes=0,cache_margin_bytes=0),runtime_dir=Path(sys.argv[1])) as b:
 print(json.dumps(b.env_overlay('fixture')),flush=True)
 time.sleep(30)
"""
        broker_env = {**os.environ, "PYTHONPATH": os.pathsep.join([str(TESTS), str(TOOLS), os.environ.get("PYTHONPATH", "")])}
        proc = subprocess.Popen([sys.executable, "-Bc", code, str(self.folder/"real")], stdout=subprocess.PIPE, text=True, env=broker_env)
        try:
            env = json.loads(proc.stdout.readline())
            def kill_broker():
                until((self.root/"detached").exists)
                proc.kill()
            killer = threading.Thread(target=kill_broker)
            killer.start()
            with patch.dict(os.environ, **env, CGAT_REFINE_ATTEMPT_PEAK_BYTES="10"):
                result = self.execute(dict(descendant=True, wait="never"))
            killer.join(timeout=10)
            self.assertEqual(result["exit_code"], 1)
            self.assertEqual(proc.wait(timeout=2), -signal.SIGKILL)
            self.assertFalse(Path("/proc", (self.root/"detached").read_text()).exists())
        finally:
            proc.kill(); proc.wait(); proc.stdout.close()

    def test_real_sibling_occupied_and_draining_ledger(self):
        try:
            from dynamic_resources import ResourceLedger, ResourceRequest
            from resource_broker import ResourceBroker
        except ImportError:
            self.skipTest("sibling broker is not on this verification path")
        book = ResourceLedger(2, sampler=fixture_meter(), reserve_bytes=0, cache_margin_bytes=0)
        with ResourceBroker(book, runtime_dir=self.folder/"ledger") as broker:
            env = broker.env_overlay("test")
            with patch.dict(os.environ, **env, CGAT_REFINE_ADMISSION_TIMEOUT=".4", CGAT_REFINE_ATTEMPT_PEAK_BYTES="10"):
                status, held = book.request(ResourceRequest("busy", "other", "test", 2, 2, 10))
                self.assertEqual(status, "grant")
                try:
                    self.assertEqual(self.execute()["exit_code"], 1)
                    self.assertFalse((self.root/"degap.started").exists())
                finally:
                    book.finished(held.lease_id)
                with patch.object(broker, "_draining", True):
                    self.assertEqual(self.execute()["exit_code"], 1)
                    self.assertFalse((self.root/"degap.started").exists())
                # Now a real grant is available; native fails intentionally AFTER exec.
                result = self.execute(dict(fail=True))
                self.assertTrue((self.root/"degap.started").exists(), result["batch"])
                self.assertEqual(book.snapshot()["active_leases"], 0)


def fixture_meter():
    # Newer brokers explicitly bind owner-authored observations. Older siblings
    # accept the same synthetic observation via a callable sampler.
    import resource_broker
    if hasattr(resource_broker, "OwnerSamples"):
        return resource_broker.OwnerSamples(fixture_headroom())
    return fixture_headroom


def fixture_headroom():
    from dynamic_resources import job_headroom
    return job_headroom.FastSample(time.monotonic(), 100, 90, 88, 86, 0, "/fixture")


class PublicationBarrierTests(unittest.TestCase):
    def test_publish_batch_reuses_same_run_id_and_preserves_interrupt_boundary(self):
        import refinement_commit as commit
        import refinement_delivery as delivery
        from test_refinement_commit import RefinementCommitTests, fixture_delivery_validator
        with ExitStack() as stack:
            h = RefinementCommitTests("test_commit_requires_all_three_areas_and_preserves_private_native_result")
            h.setUp()
            stack.callback(h.doCleanups)
            old = h.publish()
            tools = {name: dict(status="staged", run_id=h.result["run_id"], report=h.report)
                     for name in ("degap", "quartet")}
            run = dict(batch=dict(status="staged", batch_id="a"*32, tools=tools),
                       staged_results={name: h.result for name in tools})
            def build(*_):
                if tools["degap"]["status"] == "published":
                    raise KeyboardInterrupt
                return h.delivery
            stack.enter_context(patch.object(delivery, "build_delivery", side_effect=build))
            stack.enter_context(patch.object(delivery, "validate_delivery", fixture_delivery_validator))
            ends = stack.enter_context(patch.object(telemetry, "end"))
            with self.assertRaises(KeyboardInterrupt):
                batch.publish_batch(h.root, h.lock, run)
            self.assertEqual([c.args[1:] for c in ends.call_args_list],
                             [("success", "cache_reused"), ("interrupted", "unknown")])
            self.assertEqual(commit.current_publication(h.root, "degap"), old)

    def test_undo_crash_at_every_durable_write_restores_previous_publication(self):
        import refinement_commit as commit
        from test_refinement_commit import RefinementCommitTests, ProcessStopped, fixture_delivery_validator
        h = RefinementCommitTests()
        h.setUp()
        self.addCleanup(h.doCleanups)
        old = h.publish()
        # Change every area so all six destructive/restore renames are exercised.
        (Path(h.result["staging"])/"extra").touch()
        report = Path(h.report["directory"])
        (report/"extra").touch()
        manifest = json.loads((report/"manifest.json").read_bytes())
        manifest["files"]["extra"] = batch.digest(report/"extra")
        commit.durable_json(report/"manifest.json", manifest)
        h.report["manifest_sha256"] = batch.digest(report/"manifest.json")
        (h.delivery/"report.sha256").write_text(h.report["manifest_sha256"])
        steps = ["rolling_back", *("rename" for _ in range(6)), "rolled_back", "committed"]
        for boundary in range(len(steps)):
            with self.subTest(after=boundary), ExitStack() as stack:
                new = h.publish()
                if boundary == 0:
                    # Before intent is durable nothing has changed; retry undo.
                    with patch.object(commit, "durable_json", side_effect=ProcessStopped), self.assertRaises(ProcessStopped):
                        commit.undo_batch_publication(h.root, h.lock, new)
                    self.assertEqual(commit.current_publication(h.root, "degap"), new)
                writes = []
                def interrupt(fn, kind):
                    def wrapped(*args):
                        fn(*args)
                        writes.append(kind(*args))
                        if len(writes) == boundary + 1:
                            raise ProcessStopped()
                    return wrapped
                stack.enter_context(patch.object(commit, "rename_synced", interrupt(commit.rename_synced, lambda *_: "rename")))
                stack.enter_context(patch.object(commit, "durable_json", interrupt(commit.durable_json,
                    lambda path, row: row.get("status") or row["state"])))
                with self.assertRaises(ProcessStopped):
                    commit.undo_batch_publication(h.root, h.lock, new)
                self.assertEqual(writes, steps[:boundary + 1])
                stack.close()
                if boundary < len(steps) - 1:
                    with self.assertRaisesRegex(commit.PublicationError, "rollback is incomplete"):
                        commit.current_publication(h.root, "degap")
                for _ in range(2):
                    commit.recover_publication(h.root, h.lock, "degap", fixture_delivery_validator)
                    self.assertEqual(commit.current_publication(h.root, "degap"), old)


class AccountingTests(unittest.TestCase):
    def test_sibling_intervals_do_not_duplicate_job_counters(self):
        trace = Trace()
        a = trace.begin(0, "gap.degap")
        trace.sample(0, 2, 0)
        b = trace.begin(1, "gap.quartet")
        trace.sample(2, 72, 4)
        c = trace.begin(3, "tel.telseeker")
        trace.sample(4, 100, 8)
        trace.end(5, b)
        trace.end(6, a)
        trace.sample(7, 3, 14)
        trace.end(7, c)
        trace.close(7)
        profile = telemetry.project([trace.rs], "final")
        telemetry.validate_profile(profile)
        summary = profile["summary"]
        self.assertEqual(summary["stage_share_s"], {"gap": 3, "parallel": 3, "tel": 1})
        self.assertEqual((summary["wall_s"], summary["cpu_s"], summary["tree_peak_bytes"]), (7, 14, 100))
        for unit, span in (("gap.degap", 6), ("gap.quartet", 4), ("tel.telseeker", 4)):
            row, = profile["unit_metrics"][unit]
            compare = next(r for r in profile["tool_comparison"] if r["id"] == unit)
            for measured in (row, compare):
                self.assertEqual(measured["wall_s"], span)
                self.assertIsNone(measured["cpu_s"])
                self.assertIsNone(measured["tree_peak_bytes"])
                self.assertIn("scope_partial", measured["flags"])


def frozen_worker():
    """Real native staging/publication contracts, with only native computation substituted."""
    import runpy
    import refinement_native as native
    from refinement_recipes import Invocation
    popen = subprocess.Popen
    def launch(command, **kwargs):
        if (Path(command[0]).name, command[1]) != ("samtools", "faidx"):
            raise AssertionError(f"forbidden scientific execution: {command}")
        return popen(command, **kwargs)
    def native_result(root, invocation, recipe, paths, record, identities, verify, **kwargs):
        verify()
        log = paths["02_jobs"]/"native.log"
        log.write_text("Controlled no-candidate outcome; native engine not executed.\n")
        rendezvous = root.parent / invocation.tool
        rendezvous.touch()
        until(lambda: all((root.parent/t).exists() for t in ("tgsgapcloser", "lrgapcloser")))
        return dict(reused=False, execution=dict(returncode=0),
                    result=dict(outcome="no_candidates", artifacts={str(log.relative_to(root)): batch.digest(log)}))
    with (patch.object(subprocess, "Popen", side_effect=launch), patch.object(native, "validate_runtime", return_value={}),
          patch.object(native, "make_invocation", side_effect=lambda tool, baseline, reads, cwd, threads, **kw:
                       Invocation(tool, ("fixture-only",), cwd, {}, (), dict(name="fixture", threads=threads))),
          patch.object(native, "execute_native", side_effect=native_result)):
        runpy.run_path(str(TOOLS/"refinement_batch.py"), run_name="__main__")


class ExplicitReadOptionTests(unittest.TestCase):
    def test_both_configure_prepare_clis_keep_relative_read_aliases(self):
        from refinement_config import CONFIG
        from telomere_config import HOME, load_record
        from workspace_layout import initialize_workspace

        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        layout = initialize_workspace(folder/"project", job_outputs=True, project_delivery=True)
        for kind in ("hifi", "ont"):
            target = folder/(kind + ".fa")
            target.write_text(">r\nACGT\n")
            (folder/kind).symlink_to(target.name)
        expected = {kind: [str(folder/kind)] for kind in ("hifi", "ont")}
        for script, option, config in (("post_lgz_refinement.py", "--gap-tools", CONFIG),
                                       ("post_lgz_telomere_refinement.py", "--tel-tools", HOME + "/config.json")):
            with self.subTest(script=script):
                subprocess.run([sys.executable, "-B", str(TOOLS/script), "--server-dir", str(layout.root),
                                "--configure-prepare", option, "degap", "--hifi", "hifi", "--ont", "ont"],
                               cwd=folder, check=True)
                self.assertEqual(json.loads(layout.path(config).read_bytes())["groups"], expected)
        request, = layout.path(HOME + "/requests").glob("*.json")
        self.assertEqual(load_record(layout, request.stem)["groups"], expected)


class ContinuationTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which("samtools"), "tiny indexing fixture required")
    def test_parallel_frozen_continuation_only_downstream_native_boundaries(self):
        for kind in ("hifi", "ont"):
            with self.subTest(kind=kind):
                self.check_explicit_gap_continuation(kind)

    def check_explicit_gap_continuation(self, kind):
        from refinement_bundle_fixture import FIXTURE
        from run_all_runner import WorkspaceLock
        from workspace_layout import initialize_workspace
        import lgz_contract
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        layout = initialize_workspace(folder/"frozen")
        root = layout.root
        for rel, text in json.loads(FIXTURE.read_bytes())["files"].items():
            path = layout.path(rel); path.parent.mkdir(parents=True, exist_ok=True); path.write_text(text)
        layout.path("metadata/prepare_options.tsv").write_text("key\tvalue\nthreads\t2\n")
        lock = WorkspaceLock(root, "parallel-fixture"); lock.acquire(); self.addCleanup(lock.release)
        downstream.publish_baseline(root, lock)
        before = {p:batch.digest(p) for p in root.rglob("*") if p.is_file()}
        proof = lgz_contract.validate_contract(root)
        reads = folder/"reads"; reads.write_text(">one\nACGT\n")
        alias = folder/"selected-reads"; alias.symlink_to(reads)
        popen = subprocess.Popen
        def owner_launch(command, **kwargs):
            if ("--attempt-owner" not in command and
                    (Path(command[0]).name, command[1]) not in {("samtools", "faidx"), ("zip", "-rq")}):
                raise AssertionError(f"forbidden continuation subprocess: {command}")
            return popen(command, **kwargs)
        worker = [sys.executable, "-Bc", "import sys;sys.path.insert(0,sys.argv[1]);"
                  "from test_refinement_batch_parallel import frozen_worker;frozen_worker()", str(TESTS)]
        tools = ["tgsgapcloser", "lrgapcloser"]
        from refinement_config import save_request
        options = {"--gapfill-tools": [[",".join(tools)]], "--" + kind: [[str(alias)]]}
        req = save_request(root, options, "parallel")
        self.assertEqual(req["groups"][kind], [str(alias)])
        with (patch.object(batch, "_worker_command", return_value=worker),
              patch.dict(os.environ, CGAT_REFINEMENT_SCRATCH=str(folder/"scratch")),
              patch.object(subprocess, "Popen", side_effect=owner_launch)):
            code = downstream.run(root, lock, req, max_parallel_tools=2)
        state = json.loads(next(layout.path(".runtime/refinement/batches").glob("*.json")).read_bytes())
        self.assertEqual(code, 0, state["tools"])
        self.assertEqual(state["read_aliases"], {str(alias): str(reads)})
        reads_st = reads.stat()
        for tool in tools:
            self.assertEqual(state["read_manifests"][tool], [dict(technology=kind, path=str(reads), size=reads_st.st_size, mtime_ns=reads_st.st_mtime_ns)])
        self.assertEqual({r["status"] for r in state["tools"].values()}, {"published"})
        self.assertEqual(lgz_contract.validate_contract(root), proof)
        self.assertEqual({p:batch.digest(p) for p in before}, before)
        added = [str(p.relative_to(root)) for p in root.rglob("*") if p.is_file() and p not in before]
        self.assertFalse([p for p in added if not p.startswith(("04_refinement/", ".runtime/refinement/", "05_final/",
                                                               "06_report/", "07_delivery/", "08_refinement_jobs/"))])

        # Exercise both the original and a reused production completion. Identical
        # replacement bytes cannot hide a change of the requested alias target.
        twin = folder/"twin"; twin.write_bytes(reads.read_bytes())
        def check_alias(run):
            ok, why = downstream.validate_completion(root, run)
            self.assertTrue(ok, why)
            alias.unlink(); alias.symlink_to(twin)
            ok, why = downstream.validate_completion(root, run)
            self.assertFalse(ok); self.assertIn("alias changed", why)
            alias.unlink(); alias.symlink_to(reads)
        check_alias("parallel")
        prior = {tool: json.loads(Path(row["completion"]).read_bytes())["result"] for tool, row in state["tools"].items()}
        reuse = save_request(root, options, "reuse")
        with (patch.object(batch, "find_completed", side_effect=lambda _, tool, groups: prior[tool]),
              patch.object(batch, "_worker_command", side_effect=AssertionError("unexpected native on reuse"))):
            self.assertEqual(downstream.run(root, lock, reuse, max_parallel_tools=2), 0)
        check_alias("reuse")

    @unittest.skipUnless(shutil.which("samtools"), "tiny samtools faidx fixture required")
    def test_frozen_lgz_proof_is_read_only_during_downstream_publication(self):
        import lgz_contract
        from refinement_bundle_fixture import FIXTURE, create
        from run_all_runner import WorkspaceLock
        from workspace_layout import initialize_workspace

        root = Path(self.enterContext(tempfile.TemporaryDirectory())) / "completed"
        layout = initialize_workspace(root)
        for rel, text in json.loads(FIXTURE.read_text())["files"].items():
            p = layout.path(rel)
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(text)
        layout.path("metadata/prepare_options.tsv").write_text("key\tvalue\nthreads\t2\n")
        reads = root.parent / "reads.fa"
        reads.write_text(">one\nACGT\n")
        lock = WorkspaceLock(root, "fixture-owner")
        lock.acquire()
        self.addCleanup(lock.release)
        contract = lgz_contract.validate_contract(root)
        downstream.publish_baseline(root, lock)
        def hashes():
            return {p.relative_to(root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
                    for p in root.rglob("*") if p.is_file()}
        before = hashes()
        self.assertFalse(layout.path("05_final/02_tgsgapcloser").exists())
        forbidden = []
        # Empty PAF is an intentional no-hit result for this downstream-only
        # measurement. Do not run any alignment engine in the continuation test.
        mapper = root.parent / "minimap2"
        mapper.write_text('#!/bin/sh\nif [ "$1" = --version ]; then echo fixture; fi\n')
        mapper.chmod(0o700)
        real_popen = subprocess.Popen

        def launch(command, **kwargs):
            # Allow only source FASTA indexing and downstream packaging. No shell,
            # python driver, mapper, LGZ step, or fallback run_all can launch.
            if Path(command[0]) != mapper and (Path(command[0]).name, command[1]) not in {
                    ("samtools", "faidx"), ("samtools", "--version"), ("zip", "-rq")}:
                forbidden.append(command)
                raise AssertionError(f"unexpected continuation subprocess: {command}")
            return real_popen(command, **kwargs)

        def fake_stage(root, tool, groups, threads, *, run_id):
            return create(root, tool=tool, sequence="GTTTAC", reuse_workspace=True)[0]

        with ExitStack() as stack:
            for f in ("lgz_step1.execute_step1", "lgz_step2.execute_step2", "lgz_step3.run_step3",
                      "lgz_core.step1_engine.execute_step1", "lgz_core.step2_engine.execute_step2"):
                stack.enter_context(patch(f, side_effect=AssertionError("LGZ execution forbidden")))
            stack.enter_context(patch.object(subprocess, "Popen", side_effect=launch))
            stack.enter_context(patch.object(batch, "stage_refinement", side_effect=fake_stage))
            stack.enter_context(patch.dict(os.environ, PATH=str(mapper.parent) + os.pathsep + os.environ["PATH"]))
            code = downstream.run(root, lock, dict(run_id="continuation", groups={"hifi": [str(reads)], "ont": []},
                                                   selected=["tgsgapcloser"], tools="tgsgapcloser"))
        self.assertEqual(forbidden, [])
        self.assertEqual(code, 0, [p.read_text() for p in (root / ".runtime/refinement/batches").glob("*.json")])
        self.assertEqual(lgz_contract.validate_contract(root), contract)
        after = hashes()
        self.assertEqual({k: after.get(k) for k in before}, before)
        allowed = ("04_refinement/", "05_final/02_tgsgapcloser/", "06_report/", "07_delivery/",
                   ".runtime/refinement/", ".runtime/app-fixture/", "08_refinement_jobs/")
        self.assertFalse([k for k in after.keys() - before.keys() if not k.startswith(allowed)])
        self.assertTrue(layout.path("05_final/02_tgsgapcloser/provenance.json").is_file())
        self.assertTrue(layout.path(".runtime/refinement/completions/continuation.json").is_file())


class TelomereParallelTests(unittest.TestCase):
    def fixture(self, selected="degap,teloclip"):
        import telomere_batch as tel
        from telomere_baseline import scan
        from telomere_config import save
        from telomere_fixture import BODY, RULES
        from unified_refinement_e2e_fixture import _setup_report
        from run_all_runner import WorkspaceLock
        from workspace_layout import initialize_workspace

        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        layout = initialize_workspace(folder / "project", job_outputs=True, project_delivery=True)
        _setup_report(layout)
        lock = WorkspaceLock(layout.root, "tel-test")
        lock.acquire()
        self.addCleanup(lock.release)
        parent = layout.path("05_final/00_lgz")
        parent.mkdir(parents=True)
        from job_final_catalog import _encode, _owned_entry
        data = _encode([])
        _owned_entry(layout, "results.tsv", hashlib.sha256(data).hexdigest(), contents=data)
        genome = parent / "assembly.fa"
        genome.write_bytes(b">chr\n" + BODY + b"\n")
        sha = hashlib.sha256(genome.read_bytes()).hexdigest()
        lineage = dict(parent_id="lgz", parent_tx="1" * 64, assembly_sha256=sha, lgz_sha256=sha,
                       path_sha256="2" * 64, provenance_sha256="3" * 64, considered={}, parent_metrics={})
        reads = folder / "reads.fa"
        reads.write_text(">one\nACGT\n")
        req = save(layout.root, {"--telomere-tools": [[selected]]}, "tel-parallel",
                   {"hifi": [str(reads)], "ont": []})

        def census(layout, q3, parent):
            before = scan(parent, RULES)
            return RULES, dict(motif="TTAGGG", targets=["chr.R"], q3=before, before=before, discordant=[],
                               q3_status={k: "unresolved" for k in before}, skip=None, counts={"TTAGGG": 1})

        self.enterContext(patch.object(tel, "resolve", return_value=(parent, lineage, {str(genome): sha})))
        self.enterContext(patch.object(tel, "census", side_effect=census))
        self.enterContext(patch.object(batch, "_worker_command", worker_command))
        return tel, layout, lock, req

    def test_published_cache_binds_order_platform_and_live_alias(self):
        from telomere_config import save_run_requests, HOME
        from post_lgz_telomere_refinement import validate_completion
        tel, layout, lock, _ = self.fixture("teloclip")
        a, b, alias, ont_alias = [layout.root.parent/name for name in ("A", "B", "link", "ont-link")]
        a.write_text(">r\nAAA\n"); b.write_bytes(a.read_bytes()); alias.symlink_to(a); ont_alias.symlink_to(b)
        opts = {"--telomere-tools": [["teloclip"]]}
        policy = {"preset": "controlled"}
        runtime = {"tool": "teloclip"}
        def native(tool, layout, job, parent, counts, groups, threads):
            return parent.path, "completed", {}, dict(mapper_policy=policy, target_ends=counts["targets"],
                                                     runtime_sha256=batch.fingerprint(runtime))
        with (patch.object(tel, "execute", side_effect=native) as worker,
              patch.object(tel, "project_policy", return_value=policy),
              patch.object(tel, "resolve_tool_runtime", return_value=runtime)):
            for run, hifi, ont, calls in (("original", [alias,ont_alias], [], 1), ("identical", [alias,ont_alias], [], 1),
                                          ("reorder", [ont_alias,alias], [], 2), ("retype", [alias], [ont_alias], 3),
                                          ("mixed-hit", [alias], [ont_alias], 3)):
                groups = {"hifi": list(map(str, hifi)), "ont": list(map(str, ont))}
                explicit = {"--" + k: [[path] for path in paths] for k, paths in groups.items() if paths}
                req = save_run_requests(layout.root, {**opts, **explicit}, run)
                self.assertEqual(req["groups"], groups)
                if run in ("reorder", "retype"):
                    # Simulate the incorrect hit the old lookup would have issued:
                    # the independent completion validator must reject it too.
                    done_path = layout.path(f"{HOME}/completions/{run}.json")
                    wrong = dict(json.loads(layout.path(f"{HOME}/current.json").read_bytes()),
                                 request_sha256=batch.fingerprint(req), exit_code=0,
                                 reused_from_run_id=tel.current(layout)["run_id"])
                    tel.durable_json(done_path, wrong)
                    ok, reason = validate_completion(layout.root, run)
                    self.assertFalse(ok); self.assertIn("ordered typed", reason)
                    done_path.unlink()
                self.assertEqual(tel.run(layout, lock, req, 1), 0)
                self.assertEqual(worker.call_count, calls)
                proof = tel.current(layout)
                self.assertEqual(proof["read_manifest"], [
                    dict(technology=kind, path=str(path.resolve()), size=path.stat().st_size, mtime_ns=path.stat().st_mtime_ns)
                    for kind, paths in (("hifi", hifi), ("ont", ont)) for path in paths])
                if run == "original":
                    legacy = dict(proof)
                    del legacy["read_manifest"]
                    tel.validate_read_binding(layout, req, legacy)
                    with self.assertRaisesRegex(ValueError, "ordered typed"):
                        tel.validate_read_binding(layout, dict(req, groups=dict(hifi=[str(ont_alias), str(alias)], ont=[])), legacy)
                    with self.assertRaisesRegex(ValueError, "authenticate original"):
                        tel.validate_read_binding(layout, req, dict(legacy, request_sha256="0" * 64))
                done = json.loads(layout.path(f"{HOME}/completions/{run}.json").read_bytes())
                self.assertEqual(done.get("reused_from_run_id"), {"identical": "original", "mixed-hit": "retype"}.get(run))
                ok, reason = validate_completion(layout.root, run)
                self.assertTrue(ok, reason)
                if run in ("identical", "mixed-hit"):
                    link, old, new = (alias, a, b) if run == "identical" else (ont_alias, b, a)
                    link.unlink(); link.symlink_to(new)
                    for prior in (done["reused_from_run_id"], run):
                        ok, reason = validate_completion(layout.root, prior)
                        self.assertFalse(ok); self.assertIn("alias", reason)
                    link.unlink(); link.symlink_to(old)

    def test_cancel_and_resume_verified_native_without_early_publication(self):
        tel, layout, lock, req = self.fixture()
        mode = layout.root/"tel-scenario"
        mode.write_text("cancel")
        with patch.dict(os.environ, CGAT_TEST_OWNER=str(os.getpid())):
            with self.assertRaises(downstream.Terminated):
                tel.run(layout, lock, req, 8, max_parallel_tools=2)
        self.assertIsNone(tel.current(layout))
        journal = json.loads(next(layout.path(".runtime/telomere/batches").glob("*.json")).read_bytes())
        old = journal["tools"]["teloclip"]
        self.assertEqual((journal["status"], old["status"]), ("interrupted", "native_completed"))
        mode.write_text("resume")
        with patch.object(tel, "_matching_tool_runtime", return_value=True):
            self.assertEqual(tel.run(layout, lock, dict(req,run_id="resume"), 8, max_parallel_tools=2), 0)
        hit = tel.current(layout)["tools"]["teloclip"]
        self.assertEqual(hit["reused_from"], old["attempt"])
        self.assertNotEqual(hit["request_attempt"], hit["attempt"])
        self.assertFalse(hit["native_executed"])

    def test_two_cpu_pipeline_minima_serialize_and_bound_descendants(self):
        tel, layout, lock, req = self.fixture("teloclip,telocomp")
        (layout.root/"tel-scenario").write_text("pipeline")
        self.assertEqual(tel.run(layout, lock, req, 2, max_parallel_tools=2), 0)
        last = 0
        for tool in ("teloclip", "telocomp"):
            job, = layout.path(f"04_refinement/automatic/telomere/lgz/{tool}/02_jobs").iterdir()
            for file in job.glob("stage-*"):
                ns, cpus = json.loads(file.read_bytes())
                self.assertGreaterEqual(ns, last)
                self.assertLessEqual(len(cpus), 2)
            self.assertEqual(len(list(job.glob("stage-*"))),4)
            last = int((job/"pipeline-end").read_text())

    def test_partial_publication_one_parent_transaction(self):
        tel, layout, lock, req = self.fixture()
        client = telemetry.open_session(layout.root, "tel-parallel", "tel_standalone", threads=8, fresh=True)
        try:
            code = tel.run(layout, lock, req, 8, max_parallel_tools=2)
        finally:
            telemetry.close_session(client, 1)
        path = layout.path(".runtime/metrics/stage_resources.json")
        until(path.exists)
        row = json.loads(path.read_bytes())["resource_profile"]["unit_metrics"]["tel.telseeker"][0]
        self.assertEqual((row["status"], row["execution"]), ("failed", "computed"))
        self.assertEqual(code, 1)
        state = tel.current(layout)
        self.assertEqual(state["tools"]["degap"]["status"], "failed")
        self.assertEqual(state["tools"]["teloclip"]["status"], "published", state)
        self.assertEqual(list(state["publications"]), ["tel-lgz-teloclip"])
        self.assertEqual(len(list(layout.path(".runtime/telomere/batch-publication").glob("*.json"))), 1)


class ConversionTests(unittest.TestCase):
    def test_same_platform_two_processes_one_converted_identity(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        read = root / "raw.fa"
        read.write_text(">original\nACGT\n")
        script = """from pathlib import Path
import json,sys,time
from refinement_recipes import prepare_native_reads
root=Path(sys.argv[1]); tool=sys.argv[2]; (root/tool).touch()
while not (root/"go").exists(): time.sleep(.01)
conv=prepare_native_reads(tool, {"hifi":[str(root/"raw.fa")], "ont":[]}, root/"cache")["conversions"]["hifi"]
print(json.dumps([conv["fasta"],conv["cache_hit"]]))"""
        child_env = {**os.environ, "PYTHONPATH": os.pathsep.join([str(TESTS), str(TOOLS), os.environ.get("PYTHONPATH", "")])}
        children = [subprocess.Popen([sys.executable, "-Bc", script, str(root), t], stdout=subprocess.PIPE,
                                     text=True, env=child_env) for t in ("quartet", "tgsgapcloser")]
        try:
            until(lambda: all((root / t).exists() for t in ("quartet", "tgsgapcloser")))
            (root / "go").touch()
            results = [json.loads(p.communicate(timeout=8)[0]) for p in children]
            self.assertEqual(results[0][0], results[1][0])
            self.assertEqual(sorted(r[1] for r in results), [False, True])
        finally:
            for child in children:
                child.kill()
                child.communicate()


class WorkerLimitTests(unittest.TestCase):
    def test_worker_limit_refuses_wrong_token_and_clamps_unreachable_fallback(self):
        from refinement_recipes import worker_limit
        from refinement_tools import ToolError
        import resource_broker as rb
        from test_dynamic_resources import ledger as make_ledger

        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        book = make_ledger(cpu=16)
        with rb.ResourceBroker(book, runtime_dir=root) as broker:
            env = broker.env_overlay("bad-token-scope")
            env["CGAT_RESOURCE_TOKEN"] = "wrong-token"
            with patch.dict(os.environ, env, clear=False):
                with self.assertRaises(ToolError):
                    worker_limit("DEGAP", 16, None)

        missing = str(root / "missing-broker.sock")
        with patch.dict(os.environ, {"CGAT_RESOURCE_BROKER": missing, "CGAT_RESOURCE_TOKEN": "tok", "CGAT_RESOURCE_SCOPE": "s"}, clear=False):
            self.assertEqual(worker_limit("DEGAP", 16, None), 4)
            self.assertEqual(worker_limit("DEGAP", 16, 12), 4)
            self.assertEqual(worker_limit("DEGAP", 16, 2), 2)
            self.assertEqual(worker_limit("DEGAP", 2, None), 2)


class TwoPhaseDegapTests(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.root = self.folder / "job"
        self.groups, self.genome, _ = workspace(self.root)
        clean_env = {
            k: v for k, v in os.environ.items()
            if k not in ("CGAT_RESOURCE_BROKER", "CGAT_REFINE_ATTEMPT_TIMEOUT", "CGAT_REFINE_PARALLEL_TOOLS")
        }
        clean_env["CGAT_TEST_OWNER"] = str(os.getpid())
        self.enterContext(patch.dict(os.environ, clean_env, clear=True))
        self.enterContext(patch.object(batch, "_worker_command", worker_command))
        self.enterContext(patch.object(batch, "find_completed", return_value=None))
        for func in ("sync_workspace", "build_source_evidence", "build_failure_report", "render_overview"):
            self.enterContext(patch.object(batch, func, return_value={}))
        self.reports = []
        self.enterContext(patch.object(batch, "build_tool_report", side_effect=self._record_report))

    def _record_report(self, _root, result):
        self.reports.append(result["tool"])
        return {}

    def _run_batch(self, scenario, *, tools="all", threads=6, max_parallel_tools=3):
        (self.root / "scenario").write_text(json.dumps(scenario))
        return batch.execute_batch(
            self.root, self.groups, threads, tools=tools, max_parallel_tools=max_parallel_tools
        )

    def test_two_phase_all_tools_runs_fast_tools_then_full_node_degap(self):
        avail = len(os.sched_getaffinity(0))
        threads = 6 if avail >= 6 else max(2, avail)
        width = 3 if threads >= 6 else 2
        expected_fast_width = min(width, 3)
        expected_fast_slots = threads // expected_fast_width
        calls = []
        real_supervise = batch.supervise

        def spy_supervise(tmp_root, tool_list, t, w, prepare, finish, verify, **kwargs):
            calls.append((list(tool_list), t, w))
            return real_supervise(tmp_root, tool_list, t, w, prepare, finish, verify, **kwargs)

        with patch.object(batch, "supervise", side_effect=spy_supervise):
            result = self._run_batch({}, tools="all", threads=threads, max_parallel_tools=width)

        self.assertEqual(result["exit_code"], 0, result["batch"])
        self.assertEqual(
            calls,
            [
                (["tgsgapcloser", "quartet", "lrgapcloser"], threads, expected_fast_width),
                (["degap"], threads, 1),
            ],
        )
        # Canonical publication/report order is preserved despite Phase 1 finishing first.
        expected_order = ["degap", "tgsgapcloser", "quartet", "lrgapcloser"]
        self.assertEqual(self.reports, expected_order)
        self.assertEqual(list(result["staged_results"]), expected_order)

        # Verify actual worker subprocesses received full threads & full CPU affinity for degap,
        # and Phase-1 fast tools split threads/CPUs cleanly across expected_fast_width lanes.
        self.assertEqual(int((self.root / "degap.started").read_text()), threads)
        degap_cpus = json.loads((self.root / "degap.cpus").read_text())
        self.assertEqual(len(degap_cpus), threads)
        self.assertEqual(degap_cpus, sorted(os.sched_getaffinity(0))[:threads])
        for fast in ("tgsgapcloser", "quartet", "lrgapcloser"):
            self.assertEqual(int((self.root / f"{fast}.started").read_text()), expected_fast_slots)
            fast_cpus = json.loads((self.root / f"{fast}.cpus").read_text())
            self.assertEqual(len(fast_cpus), expected_fast_slots)
            # Phase-1 fast tools finished before degap started.
            self.assertLessEqual(
                (self.root / f"{fast}.finished").stat().st_mtime_ns,
                (self.root / "degap.started").stat().st_mtime_ns,
            )

        # Two-tool case (degap + one fast tool): Phase 1 uses min(width, 1)=1 so both get full threads.
        calls.clear()
        self.reports.clear()
        for p in self.root.glob("*.started"):
            p.unlink()
        for p in self.root.glob("*.cpus"):
            p.unlink()
        t2 = 4 if avail >= 4 else max(2, avail)
        with patch.object(batch, "supervise", side_effect=spy_supervise):
            res2 = self._run_batch({}, tools="degap,tgsgapcloser", threads=t2, max_parallel_tools=2)
        self.assertEqual(res2["exit_code"], 0, res2["batch"])
        self.assertEqual(calls, [(["tgsgapcloser"], t2, 1), (["degap"], t2, 1)])
        self.assertEqual(int((self.root / "tgsgapcloser.started").read_text()), t2)
        self.assertEqual(int((self.root / "degap.started").read_text()), t2)
        self.assertEqual(len(json.loads((self.root / "degap.cpus").read_text())), t2)
        self.assertEqual(self.reports, ["degap", "tgsgapcloser"])

    def test_two_phase_phase1_failure_isolation_runs_degap_at_full_threads(self):
        avail = len(os.sched_getaffinity(0))
        threads = 4 if avail >= 4 else max(2, avail)
        calls = []
        real_supervise = batch.supervise

        def spy_supervise(tmp_root, tool_list, t, w, prepare, finish, verify, **kwargs):
            calls.append((list(tool_list), t, w))
            return real_supervise(tmp_root, tool_list, t, w, prepare, finish, verify, **kwargs)

        client = telemetry.open_session(self.root, "phase1-fail", "gap_standalone", threads=threads, fresh=True)
        self.assertIsNotNone(client)
        try:
            with patch.object(batch, "supervise", side_effect=spy_supervise):
                result = self._run_batch(
                    {"tgsgapcloser": {"fail": True}},
                    tools="all",
                    threads=threads,
                    max_parallel_tools=2,
                )
        finally:
            telemetry.close_session(client, result["exit_code"] if "result" in locals() else 1)

        self.assertEqual(result["exit_code"], 1)
        self.assertEqual(result["batch"]["status"], "partial_failure")
        self.assertEqual(
            calls,
            [(["tgsgapcloser", "quartet", "lrgapcloser"], threads, 2), (["degap"], threads, 1)],
        )
        # Canonical order preserved for surviving tools; degap ran at full threads & full affinity.
        self.assertEqual(self.reports, ["degap", "quartet", "lrgapcloser"])
        self.assertEqual(list(result["staged_results"]), ["degap", "quartet", "lrgapcloser"])
        self.assertEqual(result["batch"]["tools"]["tgsgapcloser"]["status"], "failed")
        self.assertEqual(int((self.root / "degap.started").read_text()), threads)
        self.assertEqual(len(json.loads((self.root / "degap.cpus").read_text())), threads)

        # Shared telemetry intervals emit complete outcomes across both phases.
        metrics_path = self.root / ".runtime/metrics/stage_resources.json"
        until(metrics_path.exists)
        profile = json.loads(metrics_path.read_bytes())["resource_profile"]
        telemetry.validate_profile(profile)
        rows = profile["unit_metrics"]
        self.assertEqual(rows["gap.tgsgapcloser"][0]["status"], "failed")
        for ok_tool in ("gap.degap", "gap.quartet", "gap.lrgapcloser"):
            self.assertEqual(rows[ok_tool][0]["status"], "success")

        # Phase-2 failure also preserves Phase-1 staged outputs.
        self.reports.clear()
        res_p2_fail = self._run_batch(
            {"degap": {"fail": True}},
            tools="degap,tgsgapcloser",
            threads=threads,
            max_parallel_tools=2,
        )
        self.assertEqual(res_p2_fail["exit_code"], 1)
        self.assertEqual(res_p2_fail["batch"]["status"], "partial_failure")
        self.assertEqual(list(res_p2_fail["staged_results"]), ["tgsgapcloser"])
        self.assertTrue(Path(res_p2_fail["staged_results"]["tgsgapcloser"]["staging"]).is_dir())

    def test_broker_env_keeps_single_concurrent_supervise(self):
        avail = len(os.sched_getaffinity(0))
        threads = 4 if avail >= 4 else 2
        broker = WireBroker(self.folder)
        self.addCleanup(broker.close)
        calls = []
        real_supervise = batch.supervise

        def spy_supervise(tmp_root, tool_list, t, w, prepare, finish, verify, **kwargs):
            calls.append((list(tool_list), t, w))
            return real_supervise(tmp_root, tool_list, t, w, prepare, finish, verify, **kwargs)

        with (
            patch.dict(os.environ, broker.env()),
            patch.object(batch, "supervise", side_effect=spy_supervise),
        ):
            # Mutual wait barrier proves degap and tgsgapcloser run concurrently under the broker.
            result = self._run_batch(
                {"degap": {"wait": "tgsgapcloser.finished"}, "tgsgapcloser": {"wait": "degap.started"}},
                tools="degap,tgsgapcloser",
                threads=threads,
                max_parallel_tools=2,
            )

        self.assertEqual(result["exit_code"], 0, result["batch"])
        self.assertEqual(calls, [(["degap", "tgsgapcloser"], threads, 2)])
        self.assertEqual(int((self.root / "degap.started").read_text()), threads // 2)
        self.assertEqual(int((self.root / "tgsgapcloser.started").read_text()), threads // 2)
        self.assertEqual(self.reports, ["degap", "tgsgapcloser"])

    def test_single_tool_non_degap_width_one_and_quartet_noop_edge_cases(self):
        avail = len(os.sched_getaffinity(0))
        threads = 4 if avail >= 4 else max(2, avail)
        calls = []
        real_supervise = batch.supervise

        def spy_supervise(tmp_root, tool_list, t, w, prepare, finish, verify, **kwargs):
            calls.append((list(tool_list), t, w))
            return real_supervise(tmp_root, tool_list, t, w, prepare, finish, verify, **kwargs)

        # 1. Single-tool ["degap"] (supervised via timeout): single supervise call.
        with (
            patch.dict(os.environ, CGAT_REFINE_ATTEMPT_TIMEOUT="30"),
            patch.object(batch, "supervise", side_effect=spy_supervise),
        ):
            res_single = self._run_batch({}, tools="degap", threads=threads, max_parallel_tools=2)
        self.assertEqual(res_single["exit_code"], 0, res_single["batch"])
        self.assertEqual(calls, [(["degap"], threads, 1)])

        # 2. Non-degap ["tgsgapcloser", "quartet"]: single concurrent supervise call.
        calls.clear()
        with patch.object(batch, "supervise", side_effect=spy_supervise):
            res_non_degap = self._run_batch({}, tools="tgsgapcloser,quartet", threads=threads, max_parallel_tools=2)
        self.assertEqual(res_non_degap["exit_code"], 0, res_non_degap["batch"])
        self.assertEqual(calls, [(["tgsgapcloser", "quartet"], threads, 2)])

        # 3. width == 1 (supervised via timeout): identical single supervise call.
        calls.clear()
        with (
            patch.dict(os.environ, CGAT_REFINE_ATTEMPT_TIMEOUT="30"),
            patch.object(batch, "supervise", side_effect=spy_supervise),
        ):
            res_w1 = self._run_batch({}, tools="degap,tgsgapcloser", threads=threads, max_parallel_tools=1)
        self.assertEqual(res_w1["exit_code"], 0, res_w1["batch"])
        self.assertEqual(calls, [(["degap", "tgsgapcloser"], threads, 1)])

        # 4. quartet_noop + degap: Phase 1 skips spawning quartet worker; Phase 2 runs degap at full threads.
        calls.clear()
        self.reports.clear()
        for name in ("quartet.started", "degap.started", "degap.cpus"):
            (self.root / name).unlink(missing_ok=True)
        self.genome.write_text(">chr1\nAAANNAAA\n")

        def quartet_noop_stage(root, tool, groups, t, *, run_id):
            self.assertEqual(tool, "quartet")
            result = staged(root, tool, run_id)
            result["provenance"]["execution"]["recipe"]["reads"] = [
                dict(technology="hifi", path=groups["hifi"][0], not_consumed=True)
            ]
            return result

        client = telemetry.open_session(self.root, "qnoop-degap", "gap_standalone", threads=threads, fresh=True)
        self.assertIsNotNone(client)
        try:
            with (
                patch.object(batch, "supervise", side_effect=spy_supervise),
                patch.object(batch, "stage_refinement", side_effect=quartet_noop_stage) as noop_writer,
            ):
                res_noop = self._run_batch({}, tools="degap,quartet", threads=threads, max_parallel_tools=2)
        finally:
            telemetry.close_session(client, res_noop["exit_code"] if "res_noop" in locals() else 1)

        self.assertEqual(res_noop["exit_code"], 0, res_noop["batch"])
        self.assertEqual(calls, [(["quartet"], threads, 1), (["degap"], threads, 1)])
        self.assertFalse((self.root / "quartet.started").exists())
        self.assertEqual(noop_writer.call_count, 1)
        self.assertFalse(res_noop["batch"]["tools"]["quartet"]["native_executed"])
        self.assertEqual(int((self.root / "degap.started").read_text()), threads)
        self.assertEqual(len(json.loads((self.root / "degap.cpus").read_text())), threads)
        self.assertEqual(self.reports, ["degap", "quartet"])
        metrics_path = self.root / ".runtime/metrics/stage_resources.json"
        until(metrics_path.exists)
        profile = json.loads(metrics_path.read_bytes())["resource_profile"]
        telemetry.validate_profile(profile)
        self.assertEqual(
            (profile["unit_metrics"]["gap.quartet"][0]["status"], profile["unit_metrics"]["gap.quartet"][0]["execution"]),
            ("skipped", "not_run"),
        )
        self.assertEqual(profile["unit_metrics"]["gap.degap"][0]["status"], "success")

    def test_phase2_interrupt_and_resume_reuses_phase1_and_gives_degap_full_threads(self):
        avail = len(os.sched_getaffinity(0))
        threads = 4 if avail >= 4 else max(2, avail)

        # Part A: Real subprocess SIGTERM during Phase 2 after Phase 1 completed, then resume.
        with self.assertRaises(downstream.Terminated):
            self._run_batch(
                {"degap": {"cancel": "tgsgapcloser"}},
                tools="degap,tgsgapcloser",
                threads=threads,
                max_parallel_tools=2,
            )
        receipts = sorted((self.root / ".runtime/refinement/batches").glob("*.json"))
        self.assertEqual(len(receipts), 1)
        interrupted = json.loads(receipts[0].read_bytes())
        self.assertEqual(interrupted["status"], "interrupted")
        self.assertEqual(interrupted["tools"]["tgsgapcloser"]["status"], "native_completed")
        self.assertEqual(interrupted["tools"]["degap"]["status"], "interrupted")
        self.assertEqual(int((self.root / "degap.started").read_text()), threads)
        stat = Path("/proc") / (self.root / "grandchild").read_text() / "stat"
        until(lambda: not stat.exists() or stat.read_text().rsplit(") ", 1)[1].startswith("Z"))

        prior_tgs = json.loads(Path(interrupted["tools"]["tgsgapcloser"]["completion"]).read_bytes())["result"]
        for name in ("tgsgapcloser.started", "degap.started", "degap.cpus"):
            (self.root / name).unlink(missing_ok=True)
        calls = []
        real_supervise = batch.supervise

        def spy_supervise(tmp_root, tool_list, t, w, prepare, finish, verify, **kwargs):
            calls.append((list(tool_list), t, w))
            return real_supervise(tmp_root, tool_list, t, w, prepare, finish, verify, **kwargs)

        with (
            patch.object(batch, "find_completed", side_effect=lambda _r, tool, _g: prior_tgs if tool == "tgsgapcloser" else None),
            patch.object(batch, "supervise", side_effect=spy_supervise),
        ):
            resumed = self._run_batch({}, tools="degap,tgsgapcloser", threads=threads, max_parallel_tools=2)

        self.assertEqual(resumed["exit_code"], 0, resumed["batch"])
        self.assertEqual(calls, [(["tgsgapcloser"], threads, 1), (["degap"], threads, 1)])
        self.assertFalse((self.root / "tgsgapcloser.started").exists(), "Phase-1 completed tool must be reused")
        self.assertEqual(resumed["batch"]["tools"]["tgsgapcloser"]["reused_from"], prior_tgs["run_id"])
        self.assertEqual(int((self.root / "degap.started").read_text()), threads)
        self.assertEqual(len(json.loads((self.root / "degap.cpus").read_text())), threads)
        self.assertEqual(self.reports, ["degap", "tgsgapcloser"])

        # Part B: Direct KeyboardInterrupt during Phase 2 persists interrupted journal & resumes cleanly;
        # KeyboardInterrupt during Phase 1 marks degap not_started and never invokes Phase 2.
        for path in (self.root / ".runtime/refinement/batches").glob("*.json"):
            path.unlink()

        def interrupt_phase2(tmp_root, tool_list, t, w, prepare, finish, verify, **kwargs):
            for tool in tool_list:
                attempt = hashlib.md5(f"p2ki-{tool}".encode()).hexdigest()
                task, cached = prepare(tool, attempt)
                if tool == "degap":
                    raise KeyboardInterrupt("simulated Phase-2 interrupt")
                res = cached if task is None else staged(self.root, tool, attempt)
                finish(tool, res, None, task is None)

        with patch.object(batch, "supervise", side_effect=interrupt_phase2):
            with self.assertRaises(KeyboardInterrupt):
                self._run_batch({}, tools="degap,tgsgapcloser,lrgapcloser", threads=8, max_parallel_tools=2)

        p2_journal = json.loads(next((self.root / ".runtime/refinement/batches").glob("*.json")).read_bytes())
        self.assertEqual(p2_journal["status"], "interrupted")
        self.assertEqual(p2_journal["tools"]["tgsgapcloser"]["status"], "native_completed")
        self.assertEqual(p2_journal["tools"]["lrgapcloser"]["status"], "native_completed")
        self.assertEqual(p2_journal["tools"]["degap"]["status"], "interrupted")

        cached_phase1 = {
            t: json.loads(Path(p2_journal["tools"][t]["completion"]).read_bytes())["result"]
            for t in ("tgsgapcloser", "lrgapcloser")
        }
        resumed_phases = []

        def resume_supervise(tmp_root, tool_list, t, w, prepare, finish, verify, **kwargs):
            launched = []
            for tool in tool_list:
                attempt = hashlib.md5(f"resume-{tool}".encode()).hexdigest()
                task, cached = prepare(tool, attempt)
                if task is None:
                    finish(tool, cached, None, True)
                else:
                    launched.append((tool, t, w))
                    finish(tool, staged(self.root, tool, attempt), None, False)
            resumed_phases.append((list(tool_list), t, w, launched))

        with (
            patch.object(batch, "find_completed", side_effect=lambda _r, tool, _g: cached_phase1.get(tool)),
            patch.object(batch, "supervise", side_effect=resume_supervise),
        ):
            resumed_p2 = self._run_batch({}, tools="degap,tgsgapcloser,lrgapcloser", threads=8, max_parallel_tools=2)

        self.assertEqual(resumed_p2["exit_code"], 0, resumed_p2["batch"])
        self.assertEqual(
            resumed_phases,
            [
                (["tgsgapcloser", "lrgapcloser"], 8, 2, []),
                (["degap"], 8, 1, [("degap", 8, 1)]),
            ],
        )

        # Phase-1 KeyboardInterrupt must NOT enter Phase 2 and must mark degap not_started.
        for path in (self.root / ".runtime/refinement/batches").glob("*.json"):
            path.unlink()
        p1_calls = []

        def interrupt_phase1(tmp_root, tool_list, t, w, prepare, finish, verify, **kwargs):
            p1_calls.append(list(tool_list))
            attempt = hashlib.md5(b"p1ki").hexdigest()
            prepare(tool_list[0], attempt)
            raise KeyboardInterrupt("simulated Phase-1 interrupt")

        with patch.object(batch, "supervise", side_effect=interrupt_phase1):
            with self.assertRaises(KeyboardInterrupt):
                self._run_batch({}, tools="degap,tgsgapcloser", threads=8, max_parallel_tools=2)

        self.assertEqual(p1_calls, [["tgsgapcloser"]])
        p1_journal = json.loads(next((self.root / ".runtime/refinement/batches").glob("*.json")).read_bytes())
        self.assertEqual(p1_journal["status"], "interrupted")
        self.assertEqual(p1_journal["tools"]["tgsgapcloser"]["status"], "interrupted")
        self.assertEqual(p1_journal["tools"]["degap"]["status"], "not_started")
