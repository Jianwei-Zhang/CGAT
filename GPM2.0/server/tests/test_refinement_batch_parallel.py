"""Tiny process/receipt fixtures. No native alignments or resource speed claims."""
from contextlib import ExitStack
import hashlib
import json
import os
from pathlib import Path
import shutil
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
    return dict(tool=tool, run_id=run_id, staging=str(root / ".runtime" / tool / run_id / "final"),
                provenance={"execution": {"recipe": {"reads": []}}})


def fake_native(root, tool, groups, threads, *, run_id):
    spec = json.loads((root / "scenario").read_text()).get(tool, {})
    assert os.getpid() == os.getpgrp() and Path.cwd().name == run_id
    assert os.environ["TMPDIR"] == str(Path.cwd()) and "CGAT_TELEMETRY_CHANNEL" not in os.environ
    if os.environ.get("CGAT_RESOURCE_BROKER"):
        assert os.environ["CGAT_RESOURCE_SCOPE"] == "gap." + tool + ":" + run_id
        assert os.environ["CGAT_RESOURCE_TOKEN"]
    (root / (tool + ".started")).write_text(str(threads))
    if "wait" in spec:
        until(lambda: (root / spec["wait"]).exists())
    if "tamper" in spec:
        with open(spec["tamper"], "a") as f:
            f.write("N\n")
    if spec.get("cancel"):
        journal = next((root / ".runtime/refinement/batches").glob("*.json"))
        until(lambda: json.loads(journal.read_text())["tools"]["degap"]["status"] == "staged")
        stubborn = subprocess.Popen([sys.executable, "-c", "import signal,time,sys;from pathlib import Path;"
                                     "signal.signal(signal.SIGTERM,signal.SIG_IGN);"
                                     "Path(sys.argv[1]).touch();time.sleep(20)", str(root / "ready")])
        (root / "grandchild").write_text(str(stubborn.pid))
        until((root / "ready").exists)
        os.kill(os.getppid(), signal.SIGTERM)
        time.sleep(20)
    if spec.get("crash"):
        os._exit(37)
    if spec.get("fail"):
        raise ValueError("controlled tool failure")
    result = staged(root, tool, run_id)
    Path(result["staging"]).mkdir(parents=True)
    (root / (tool + ".finished")).touch()
    return result


def fake_tel_native(tool, layout, job, parent, counts, groups, threads):
    assert os.getpid() == os.getpgrp() and Path.cwd().name == job.name
    assert not layout.path(".runtime/telomere/current.json").exists()
    (job / "native-started").touch()
    (layout.root / (tool + ".started")).touch()
    until((layout.root / (("degap" if tool == "teloclip" else "teloclip") + ".started")).exists)
    if tool == "degap":
        raise RuntimeError("controlled telomere failure")
    return parent.path, "completed", {}, {"threads": threads, "recipe": "fixture"}


def worker_command():
    return [sys.executable, "-B", "-c",
            "import runpy,sys;sys.path.insert(0,sys.argv[1]);"
            "from test_refinement_batch_parallel import fake_native,fake_tel_native;"
            "import refinement_native;refinement_native.stage_refinement=fake_native;"
            "import telomere_batch;telomere_batch.execute=fake_tel_native;"
            "runpy.run_path(sys.argv[2],run_name='__main__')", str(TESTS), str(TOOLS / "refinement_batch.py")]


class ParallelTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())) / "job"
        self.groups, self.genome, _ = workspace(self.root)
        self.enterContext(patch.object(batch, "_worker_command", worker_command))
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
        result = self.execute({"degap": {"wait": "tgsgapcloser.finished"},
                               "tgsgapcloser": {"wait": "degap.started"}})
        self.assertEqual(result["exit_code"], 0, result["batch"])
        self.assertEqual(self.reports, ["degap", "tgsgapcloser"])
        self.assertEqual(list(result["staged_results"]), self.reports)
        self.assertEqual((self.root / "degap.started").read_text(), "2")

    def test_isolated_failure_and_crash_leave_staging(self):
        for error in ("fail", "crash"):
            with self.subTest(error=error):
                result = self.execute({"tgsgapcloser": {error: True}})
                self.assertEqual(result["batch"]["status"], "partial_failure", result)
                self.assertEqual(list(result["staged_results"]), ["degap"])
                self.assertTrue(Path(result["staged_results"]["degap"]["staging"]).is_dir())

    def test_tamper_during_failed_attempt_invalidates_every_result(self):
        for path in (str(self.genome), self.groups["hifi"][0]):
            with self.subTest(path=path):
                result = self.execute({"tgsgapcloser": {"wait": "degap.finished", "tamper": path, "fail": True}})
                self.assertEqual(result["batch"]["status"], "invalidated", result)
                self.assertFalse(result["staged_results"])

    def test_hit_overlaps_fresh_attempt_without_worker(self):
        def cached(root, tool, groups):
            if tool == "tgsgapcloser":
                until((root / "degap.started").exists)
                (root / "cache-checked").touch()
                return staged(root, tool, "a" * 32)
        with patch.object(batch, "find_completed", side_effect=cached):
            result = self.execute({"degap": {"wait": "cache-checked"}})
        self.assertFalse((self.root / "tgsgapcloser.started").exists())
        self.assertEqual(result["batch"]["tools"]["tgsgapcloser"]["reused_from"], "a" * 32)
        self.assertEqual(result["exit_code"], 0)

    def test_cancellation_drains_and_preserves_sealed_success(self):
        with self.assertRaises(downstream.Terminated):
            self.execute({"tgsgapcloser": {"cancel": True}})
        receipt = json.loads(next((self.root / ".runtime/refinement/batches").glob("*.json")).read_text())
        self.assertEqual(receipt["status"], "interrupted")
        self.assertEqual(receipt["tools"]["tgsgapcloser"]["status"], "interrupted")
        self.assertTrue(Path(receipt["tools"]["degap"]["final_staging"]).is_dir())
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

    def test_changed_seal_before_delivery_blocks_all_publication(self):
        from run_all_runner import WorkspaceLock
        result = self.execute({})
        self.assertEqual(result["exit_code"], 0)
        self.genome.write_text(">chr1\nAAAA\n")
        lock = WorkspaceLock(self.root, "verify-publication")
        lock.acquire()
        self.addCleanup(lock.release)
        with self.assertRaisesRegex(ValueError, "shared refinement input changed"):
            batch.publish_batch(self.root, lock, result)
        self.assertEqual(result["batch"]["status"], "invalidated")
        self.assertFalse(result["staged_results"])
        self.assertFalse((self.root / "05_final").exists())

    def test_worker_caps_and_serial_default(self):
        self.genome.write_text(">chr\n" + ("A" + "N" * 100) * 16 + "A\n")
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(batch.parallel_width(64, 4, None), 1)
            self.assertEqual(degap_worker_budget(self.genome, 64)[0], 4)
            with patch.dict(os.environ, CGAT_DEGAP_MAX_WORKERS="7", CGAT_TELSEEKER_MAX_WORKERS="6"):
                self.assertEqual(degap_worker_budget(self.genome, 64), (7, 9))
                self.assertEqual(worker_limit("TELSEEKER", 64), 6)
                self.assertEqual(worker_limit("TELSEEKER", 64, 2), 2)
            with patch.dict(os.environ, CGAT_RESOURCE_BROKER="/fixture/not-live"):
                with patch("refinement_recipes.broker_control", return_value=dict(total_cpu=64, draining=False)):
                    self.assertEqual(degap_worker_budget(self.genome, 64), (8, 8))
                with patch("refinement_recipes.broker_control", return_value=dict(total_cpu=64, draining=True)):
                    self.assertEqual(degap_worker_budget(self.genome, 64), (4, 16))
                with self.assertRaisesRegex(ValueError, "incomplete resource broker environment"):
                    worker_limit("TELSEEKER", 64)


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


class ContinuationTests(unittest.TestCase):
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
    def test_optional_producer_binding_does_not_require_scratch_sam(self):
        import telomere_batch as tel
        from types import SimpleNamespace
        from workspace_layout import initialize_workspace
        layout = initialize_workspace(Path(self.enterContext(tempfile.TemporaryDirectory())) / "job")
        self.assertTrue(tel._producer_receipts_match(layout, {}))
        rel = ".runtime/producer.json"
        path = layout.path(rel)
        sam_sha = "c" * 64
        path.write_text(json.dumps(dict(binding=dict(platform="hifi"), artifact=dict(uncompressed_sha256=sam_sha))))
        row = dict(producer_receipt_relpath=rel, producer_receipt_sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
                   uncompressed_sha256=sam_sha, reused=True)
        recipe = dict(shared_alignment_producers={"hifi": row})

        def validate(p, expected):
            self.assertEqual(hashlib.sha256(p.read_bytes()).hexdigest(), expected)
            return json.loads(p.read_text())

        with patch.dict(sys.modules, telomere_alignment_cache=SimpleNamespace(validate_producer_receipt=validate)):
            self.assertTrue(tel._producer_receipts_match(layout, recipe))
            row["uncompressed_sha256"] = "0" * 64
            self.assertFalse(tel._producer_receipts_match(layout, recipe))
        with patch.dict(sys.modules, telomere_alignment_cache=None):
            self.assertFalse(tel._producer_receipts_match(layout, recipe))

    def test_partial_publication_one_parent_transaction(self):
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
        req = save(layout.root, {"--telomere-tools": [["degap,teloclip"]]}, "tel-parallel",
                   {"hifi": [str(reads)], "ont": []})

        def census(layout, q3, parent):
            before = scan(parent, RULES)
            return RULES, dict(motif="TTAGGG", targets=["chr.R"], q3=before, before=before, discordant=[],
                               q3_status={k: "unresolved" for k in before}, skip=None, counts={"TTAGGG": 1})

        with (patch.object(tel, "resolve", return_value=(parent, lineage, {str(genome): sha})),
              patch.object(tel, "census", side_effect=census), patch.object(batch, "_worker_command", worker_command)):
            code = tel.run(layout, lock, req, 4, max_parallel_tools=2)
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
        children = [subprocess.Popen([sys.executable, "-Bc", script, str(root), t], stdout=subprocess.PIPE,
                                     text=True) for t in ("quartet", "tgsgapcloser")]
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
