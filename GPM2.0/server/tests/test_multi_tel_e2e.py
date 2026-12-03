from telomere_fixture import Case, BODY, TRACT, RULES, SUPPORT
from unittest.mock import patch
from hashlib import sha256
from telomere_config import save
from telomere_batch import run
from post_lgz_telomere_refinement import validate_completion
from telomere_catalog import current
from telomere_delivery import verify
from job_final_catalog import _encode, _owned_entry, validate_catalog, refresh_manual_catalog
from workspace_migration import durable_json
from run_orchestration import sha256_file


class Pipeline(Case):
    def setup_job(self):
        layout = self.layout
        parent = layout.path("05_final/00_lgz")
        parent.mkdir(parents=True)
        (parent / "assembly.fa").write_bytes(b">chr description\n" + TRACT + BODY + b"\n")
        for n in ("provenance.json", "final_path.json", "sources.tsv"):
            (parent / n).write_text("{}")
        sha = sha256_file(parent / "assembly.fa")
        name = layout.result_prefix + ".lgz.fa"
        _owned_entry(layout, name, sha, source=parent / "assembly.fa")
        catalog = _encode([["lgz", "g", "published", "baseline", "0", name, sha, "tx"]])
        gapsha = sha256(catalog).hexdigest()
        _owned_entry(layout, "results.tsv", gapsha, contents=catalog)
        page = layout.path("06_report/report.html")
        page.parent.mkdir(exist_ok=True)
        page.write_text("<main>fixture\n</main>")
        durable_json(
            layout.path(".runtime/refinement/completions/g.json"),
            {"overview_files": {"06_report/report.html": sha256_file(page)}},
        )
        rows = layout.path("grt/evidence/step3/terminal_status.tsv")
        rows.parent.mkdir(parents=True)
        rows.write_text(
            'chr\tterminal\tfinal_status\tmatched_rule_ids_json\nchr\t5prime\talready_present\t["animal"]\nchr\t3prime\tunresolved\t[]\n'
        )
        read = self.dir / "reads.fa"
        read.write_text(">read\nACGT\n")
        req = save(layout.root, {"--telomere-tools": [["all"]]}, "mock", {"hifi": [str(read)], "ont": []})
        lin = dict(
            parent_id="lgz",
            parent_tx="tx",
            assembly_sha256=sha,
            path_sha256=sha256_file(parent / "final_path.json"),
            lgz_sha256=sha,
            provenance_sha256=sha256_file(parent / "provenance.json"),
            parent_metrics={},
        )
        self.stack.enter_context(
            patch("telomere_batch.resolve", return_value=(parent, lin, {str(parent / "assembly.fa"): sha}))
        )
        return parent, req, gapsha

    def test_three_tools_accept_reject_failure_and_reconstruct(self):
        parent, req, gapsha = self.setup_job()

        def engine(tool, layout, job, g, *args):
            if tool == "telocomp":
                raise ValueError("native failure")
            ext = TRACT if tool == "degap" else b"C" * 500
            f = job / "native.fa"
            f.write_bytes(g.path.read_bytes().rstrip() + ext + b"\n")
            return f, "completed", {"chr.R": dict(net=len(ext), **SUPPORT)}, {}

        with (
            patch("telomere_baseline.load_locked_telomere_rules", return_value=RULES),
            patch("telomere_batch.execute", side_effect=engine),
        ):
            self.assertEqual(run(self.layout, self.lock, req, 1), 1)
        proof = current(self.layout)
        self.assertEqual(proof["tools"]["degap"]["new_positive"], 1)
        self.assertEqual(proof["tools"]["teloclip"]["accepted_bp"], 0)
        self.assertEqual(proof["schema"], "cgat.telomere-batch.v2")
        self.assertIsNone(proof["collection"])
        self.assertEqual(list(self.layout.path("07_delivery").glob("*.telomere.*")), [])
        self.assertEqual(set(proof["immutable_variants"]), {"tel-lgz-degap", "tel-lgz-teloclip"})
        self.assertEqual(
            self.layout.path("05_final/job.tel-lgz-teloclip.fa").read_bytes(),
            (parent / "assembly.fa").read_bytes(),
        )
        refresh_manual_catalog(self.layout)
        validate_catalog(self.layout, gapsha)
        self.assertFalse(validate_completion(self.layout.root, "mock")[0])

    def test_no_motif_no_native(self):
        parent, req, gapsha = self.setup_job()
        # A frozen canonical rule exists but no end in the verified assembly supports it.
        rules = [dict(RULES[0], motif="GGGGG")]
        with (
            patch("telomere_baseline.load_locked_telomere_rules", return_value=rules),
            patch("telomere_batch.execute", side_effect=AssertionError) as native,
        ):
            self.assertEqual(run(self.layout, self.lock, req, 1), 0)
            native.assert_not_called()
        self.assertTrue(validate_completion(self.layout.root, "mock")[0])
        validate_catalog(self.layout, gapsha)
        proof = current(self.layout)
        self.assertEqual(proof["schema"], "cgat.telomere-batch.v2")
        self.assertIsNone(proof["collection"])
        self.assertFalse(proof["immutable_variants"])

    def test_successful_three_way_and_rerun(self):
        parent, req, gapsha = self.setup_job()
        a = {k: 0 for k in req["selected"]}

        def engine(tool, layout, job, g, *args):
            a[tool] += 1
            if tool == "teloclip":
                return g.path, "no_candidates", {}, {}
            candidate = job / "candidate.fa"
            candidate.write_bytes(g.path.read_bytes().strip() + TRACT + b"\n")
            return candidate, "completed", {"chr.R": dict(net=len(TRACT), **SUPPORT)}, {}

        with (
            patch("telomere_baseline.load_locked_telomere_rules", return_value=RULES),
            patch("telomere_batch.execute", side_effect=engine),
        ):
            self.assertEqual(run(self.layout, self.lock, req, 1), 0)
            self.assertTrue(validate_completion(self.layout.root, "mock")[0])
            first = current(self.layout)
            second = save(self.layout.root, {}, "again", req["groups"])
            self.assertEqual(run(self.layout, self.lock, second, 1), 0)
            self.assertEqual(a, dict.fromkeys(req["selected"], 2))
            self.assertTrue(validate_completion(self.layout.root, "again")[0])
            self.assertNotEqual(current(self.layout)["batch"], first["batch"])
            self.assertEqual(len(first["immutable_variants"]), 3)
            self.assertEqual(list(self.layout.path("07_delivery").glob("*.telomere.*")), [])
        validate_catalog(self.layout, gapsha)

    def test_input_drift_cannot_publish_good_sibling(self):
        parent, req, _ = self.setup_job()

        def engine(tool, layout, job, g, *args):
            g.path.write_bytes(b">chr changed\nAAAA\n")
            return g.path, "no_candidates", {}, {}

        with (
            patch("telomere_baseline.load_locked_telomere_rules", return_value=RULES),
            patch("telomere_batch.execute", side_effect=engine),
            self.assertRaisesRegex(ValueError, "input changed"),
        ):
            run(self.layout, self.lock, req, 1)
        self.assertIsNone(current(self.layout))
        self.assertFalse(list(self.layout.path("07_delivery").glob("*.telomere.*")))
