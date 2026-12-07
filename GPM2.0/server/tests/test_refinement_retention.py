"""Read sharing, native retention policy and the delivery cleanup gate."""
import json
import os
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

import compact_refinement
import post_lgz_refinement as worker
from refinement_reads import shared_cache
from refinement_recipes import prepare_native_reads, make_invocation
from refinement_scratch import capture_scratch
from refinement_tools import ToolError, fingerprint, load_lock
from workspace_layout import initialize_workspace


class RetentionTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.root = self.base / "workspace"
        self.layout = initialize_workspace(self.root, job_outputs=True, project_delivery=True)

    @unittest.skipUnless(shutil.which("seqkit"), "requires seqkit split")
    def test_share_by_technology_and_split_only_for_degap(self):
        raw = self.base / "reads.fastq"
        raw.write_text("@raw\nacgt\n+\nIIII\n")
        groups = {"hifi": [], "ont": [str(raw)]}
        with patch.dict(os.environ, CGAT_REFINEMENT_SCRATCH=str(self.base / "scratch")):
            cache = shared_cache(self.layout)
        self.assertTrue(cache.is_relative_to(self.base / "scratch"))
        inputs = [prepare_native_reads(t, groups, cache) for t in ("quartet", "tgsgapcloser", "lrgapcloser")]
        fasta = Path(inputs[0]["conversions"]["ont"]["fasta"])
        self.assertEqual([x["prepared"]["ont"] for x in inputs], [[str(fasta)]] * 3)
        self.assertFalse((fasta.parent / "degap-parts-v1").exists())
        def degap():
            return prepare_native_reads("degap", groups, cache, shared_degap=True, include_degap_parts=True)["conversions"]
        converted = degap()
        with patch("subprocess.run", side_effect=AssertionError("repeated split")):
            self.assertEqual(converted, degap())
        lock = load_lock()
        for keep, expected in (("0", "1"), ("1", "3")):
            with patch.dict(os.environ, CGAT_KEEP_NATIVE_INTERMEDIATES=keep):
                cmd = make_invocation("degap", self.root/"genome.fa", groups, self.root/"out", 2,
                                      lock=lock, runtime={"lock_sha256":fingerprint(lock)}, shared_degap=converted,
                                      include_degap_parts=True).command
                self.assertEqual(cmd[cmd.index("--remove")+1], expected)
                for flag, value in (("--ont", raw), ("--prepared-ont-fasta", fasta), ("--prepared-ont-manifest", fasta.parent/"conversion.json"),
                                    ("--prepared-ont-parts", converted["ont"]["parts"])):
                    self.assertEqual(cmd[cmd.index(flag)+1], str(value))
        chunk = next(Path(converted["ont"]["parts"]).glob("*.fa"))
        self.assertEqual(chunk.read_bytes(), fasta.read_bytes())
        for product in (chunk, fasta, Path(str(fasta) + ".fai")):
            self.assertEqual(product.stat().st_mode & 0o222, 0)
        chunk.chmod(0o600)
        chunk.write_bytes(b">changed\nAAAA\n")
        with self.assertRaisesRegex(ToolError, "parts changed"):
            degap()
        self.assertEqual(raw.read_text(), "@raw\nacgt\n+\nIIII\n")

    def test_eligible_scratch_excludes_links_and_sealed_evidence(self):
        native = self.root/"native"
        tmp = native/"output/iteration-1/tmp"
        tmp.mkdir(parents=True)
        tmp.joinpath("x00").write_bytes(b"tmp")
        retained = native/"output/LR.fasta"
        retained.write_bytes(b"receipt")
        external = self.base/"external"
        external.write_bytes(b"shared")
        native.joinpath("output/x01").symlink_to(external)
        files = capture_scratch(self.layout, "lrgapcloser", native, {str(retained.relative_to(self.root)):"digest"})["files"]
        self.assertEqual({k:v["kind"] for k,v in files.items()}, {"output/iteration-1/tmp/x00":"rebuild", "output/LR.fasta":"share"})
        self.assertEqual(external.read_bytes(), b"shared")

    def test_automatic_compaction_requires_verified_success_and_held_lock(self):
        run_id, lock = "abc", object()
        completion = self.layout.path(f".runtime/refinement/completions/{run_id}.json")
        batch = self.layout.path(".runtime/refinement/batches/b.json")
        completion.parent.mkdir(parents=True)
        batch.parent.mkdir(parents=True)
        with patch.object(compact_refinement, "compact", return_value={"state":"nothing_to_compact"}) as compact:
            worker.compact_after_delivery(self.root, run_id, lock)
            completion.write_text(json.dumps({"exit_code":1}))
            worker.compact_after_delivery(self.root, run_id, lock)
            completion.write_text(json.dumps({"exit_code":0,"batch_id":"b"}))
            with patch.dict(os.environ, CGAT_KEEP_NATIVE_INTERMEDIATES="1"):
                worker.compact_after_delivery(self.root, run_id, lock)
            with self.assertRaisesRegex(ValueError, "unverified"):
                worker.compact_after_delivery(self.root, run_id, lock)
            compact.assert_not_called()
            batch.write_text(json.dumps({"tools":{"degap":{"status":"published"}}}))
            with patch.object(worker,"validate_completion",return_value=(True,"verified")):
                worker.compact_after_delivery(self.root, run_id, lock)
            compact.assert_called_once_with(self.root,["degap"],held_lock=lock,after_delivery=True)

    @unittest.skipUnless(all(shutil.which(t) for t in ("parallel", "rg", "seqkit", "samtools", "minimap2", "hifiasm", "nucmer", "show-coords", "delta-filter")), "requires complete native DEGAP runtime")
    def test_native_checkpoint_survives_shared_reads_and_remove_one(self):
        import random
        from refinement_native_checkpoint import execute
        from refinement_degap_units import capture_units
        from run_orchestration import sha256_file
        run_id = "a" * 32
        base = self.root / self.layout.tool_relative("04_refinement", "degap")
        paths = {name:base/name/run_id for name in ("01_inputs", "02_jobs", "03_native")}
        for key in ("01_inputs", "02_jobs"):
            paths[key].mkdir(parents=True)
        baseline = paths["01_inputs"]/"baseline.fa"
        sequence = "".join(random.Random(3913).choices("ACGT", k=60000))
        baseline.write_text(">chr1\n" + sequence[:20000] + "N" * 20000 + sequence[40000:] + "\n")
        raw = self.base/"reads.fq"
        with raw.open("w") as stream:
            for i in range(0, 40001, 1000):
                stream.write(f"@original{i}\n{sequence[i:i+20000].lower()}\n+\n" + "I" * 20000 + "\n")
        groups = {"hifi":[str(raw)], "ont":[]}
        cache = self.base/"scratch"
        shared = prepare_native_reads("degap", groups, cache, shared_degap=True)["conversions"]
        lock = load_lock()
        invocation = make_invocation("degap", baseline, groups, paths["03_native"], 2, lock=lock,
                                     runtime={"lock_sha256":fingerprint(lock)}, shared_degap=shared)
        recipe = {"threads":2,"runtime_sha256":fingerprint(lock), "reads":[{"path":str(raw),"sha256":sha256_file(raw)}],
                  "baseline_sha256":sha256_file(baseline),"baseline_final_path_sha256":"fixture", "baseline_source_files":{}}
        dependencies = {str(p):sha256_file(p) for p in (baseline,raw,*cache.rglob("*")) if p.is_file()}
        result = execute(self.root,invocation,recipe,paths,{"run_id":run_id,"threads":2,"timing":{}}, {}, lambda:None,
                         chromosomes=["chr1"],parameters={},input_hashes=dependencies,prepared_files=[str(raw)])
        self.assertTrue(result["result"]["artifacts"])
        output = paths["03_native"]
        self.assertFalse((output/"01.reads_preprocessor/processed_reads").exists())
        self.assertFalse(list(output.glob("03.gap_filling/*/seqleft.fasta")))
        final = output/"04.genome_integration/genome.filled.fasta"
        self.assertEqual("".join(final.read_text().splitlines()[1:]), sequence)
        self.assertTrue(capture_units(self.root,run_id,0,required=True))
        self.assertEqual(dependencies, {name:sha256_file(Path(name)) for name in dependencies})

    @unittest.skipUnless(Path("/proc/self/fdinfo").is_dir(), "requires Linux mount identity")
    def test_journal_unlinks_only_verified_private_rebuildable_files(self):
        # Supply the publication boundary; use the real native receipt, planner,
        # alias scan, held workspace lock, quarantine, revalidation and unlink.
        import refinement_compact_plan as plan
        from run_all_runner import WorkspaceLock
        from run_orchestration import sha256_file
        tool, run = "lrgapcloser", "c" * 32
        base = self.layout.tool_relative("04_refinement", tool)
        jobs, native = [self.root/base/k/run for k in ("02_jobs","03_native")]
        jobs.mkdir(parents=True)
        output = native/"output"
        output.mkdir(parents=True)
        raw = self.base/"shared.fa"
        raw.write_bytes(b">r\nAAAA\n")
        duplicate = output/"LR.fasta"
        duplicate.write_bytes(raw.read_bytes())
        work = output/"x01"
        work.write_bytes(b"disposable intermediate")
        aliased = output/"x02"
        aliased.write_bytes(b"still referenced")
        (self.root/"another-job-link").symlink_to(aliased)
        sealed = output/"x03"
        sealed.write_bytes(b"native result")
        artifacts = {str(sealed.relative_to(self.root)):sha256_file(sealed)}
        native_name = str(native.relative_to(self.root))
        receipt = dict(schema=plan.NATIVE_SCHEMA,schema_version=1,status="completed",tool=tool,run_id=run,native_root=native_name,
                       attempt_paths={"03_native":str(native),"02_jobs":str(jobs)},result={"artifacts":artifacts},
                       input_dependencies={str(raw):sha256_file(raw)},scratch_inventory=capture_scratch(self.layout,tool,native,artifacts))
        marker = jobs/plan.NAME
        marker.write_text(json.dumps({**receipt,"payload_sha256":fingerprint(receipt)}))
        prov = plan.targets(self.layout, tool)["final"]/"provenance.json"
        prov.parent.mkdir(parents=True, exist_ok=True)
        prov.write_text(json.dumps({"execution":{"native_origin":{"run_id":run,"native_root":native_name,
                        "receipt":str(marker.relative_to(self.root)),"receipt_sha256":sha256_file(marker)}}}))
        sha = "a" * 64
        journal = {"run_id":run,"areas":{"delivery":{"new":{"files":{"light/"+plan.TOOL_MANIFEST:sha}}},
                                         "final":{"new":{"files":{"provenance.json":sha256_file(prov)}}}}}
        def assets(_layout):
            return set(), set(), {tool:journal}, {tool:fingerprint(journal)}
        lock = WorkspaceLock(self.root, "retention-fixture")
        lock.acquire()
        self.addCleanup(lock.release)
        with patch.object(plan,"protected_assets",side_effect=assets), patch.object(plan,"project_state",return_value=(
                {"tools":{tool:{"run_id":run,"light_manifest":sha}}}, {})):
            result = compact_refinement.compact(self.root,[tool],held_lock=lock,after_delivery=True)
        self.assertEqual(result["unlink_count"], 2)
        self.assertFalse(work.exists())
        self.assertFalse(duplicate.exists())
        self.assertTrue(aliased.is_file() and sealed.is_file())
        self.assertEqual(raw.read_bytes(), b">r\nAAAA\n")
