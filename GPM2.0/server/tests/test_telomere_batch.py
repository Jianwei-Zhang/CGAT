import hashlib
import json
from unittest.mock import patch

from telomere_fixture import Case, RULES, BODY
from telomere_batch import run, _can_reuse_published_batch
from telomere_config import HOME, save
from telomere_report import overlay
from post_lgz_telomere_refinement import validate_completion
from refinement_commit import inventory
from refinement_tools import fingerprint
from run_orchestration import sha256_file
from workspace_migration import durable_json
from job_final_catalog import _encode, OWNERS


class Batch(Case):
    def test_disabled_without_parent_or_installation(self):
        groups = {"ont": ["/missing"], "hifi": []}
        save(self.layout.root, {"--telomere-tools": [["all"]]}, "first", groups)
        req = save(self.layout.root, {"--telomere-tools": [["none"]]}, "second", groups)
        self.assertEqual(run(self.layout, self.lock, req, 1), 0)
        self.assertTrue(validate_completion(self.layout.root, "second")[0])
        self.assertFalse(self.layout.path("05_final/results.tsv").exists())

    def test_cross_run_reuse_verified_published_batch_and_rejects_drift(self):
        reads = self.dir / "reads.fq"
        reads.write_text("@r1\nACGT\n+\nIIII\n", encoding="utf-8")
        groups = {"hifi": [str(reads)], "ont": []}
        req1 = save(self.layout.root, {"--telomere-tools": [["degap"]]}, "run1", groups)
        req2 = save(self.layout.root, {"--telomere-tools": [["degap"]]}, "run2", groups)

        parent_dir = self.layout.path("05_final/00_lgz")
        parent_dir.mkdir(parents=True, exist_ok=True)
        (parent_dir / "assembly.fa").write_bytes(b">chr1\n" + BODY + b"\n")
        lineage = {
            "parent_id": "lgz",
            "parent_tx": "1" * 64,
            "parent_metrics": {},
            "considered": {"degap": "no_remaining_gaps"},
            "assembly_sha256": sha256_file(parent_dir / "assembly.fa"),
            "path_sha256": "2" * 64,
            "provenance_sha256": "3" * 64,
            "lgz_sha256": sha256_file(parent_dir / "assembly.fa"),
        }
        base_seal = {str(parent_dir / "assembly.fa"): lineage["assembly_sha256"]}
        rst = reads.stat()
        full_seal = {**base_seal, str(reads): {"size": rst.st_size, "mtime_ns": rst.st_mtime_ns}}
        batch_id = "a" * 32
        attempt_id = "b" * 32
        key = "tel-lgz-degap"
        fake_runtime = {"tool": "degap", "managed": {"a": "1"}}
        rt_sha = fingerprint(fake_runtime)

        report_dir = self.layout.path("06_report/04_telomere/" + batch_id)
        report_dir.mkdir(parents=True, exist_ok=True)
        (report_dir / "summary.json").write_text("{}\n", encoding="utf-8")
        report_inv = inventory(report_dir)

        details_dir = self.layout.path("05_final/details/telomere/" + key)
        details_dir.mkdir(parents=True, exist_ok=True)
        (details_dir / "assembly.fa").write_bytes(b">chr1\n" + BODY + b"\n")
        durable_json(
            details_dir / "provenance.json",
            {
                "schema": "cgat.telomere-provenance.v1",
                "key": key,
                "parent": lineage,
                "attempt": attempt_id,
                "recipe": {"runtime_sha256": rt_sha, "mapper_policy": {"preset": "test"}, "target_ends": ["chr1.L"]},
            },
        )
        details_inv = inventory(details_dir)
        fasta_name = self.layout.result_prefix + "." + key + ".fa"
        fasta_path = self.layout.path("05_final/" + fasta_name)
        fasta_path.write_bytes((details_dir / "assembly.fa").read_bytes())
        fasta_sha = details_inv["files"]["assembly.fa"]

        imm_rel = f"{HOME}/publications/{batch_id}/{key}"
        imm_dir = self.layout.path(imm_rel)
        imm_dir.mkdir(parents=True, exist_ok=True)
        (imm_dir / "provenance.json").write_bytes((details_dir / "provenance.json").read_bytes())
        imm_inv = inventory(imm_dir)

        catalog_row = [key, attempt_id, "published", "unchanged_from_parent", "0", fasta_name, fasta_sha, batch_id]
        cat_bytes = _encode([catalog_row])
        self.layout.path("05_final/results.tsv").write_bytes(cat_bytes)
        durable_json(self.layout.path(OWNERS + "/results.tsv.json"), {"next": hashlib.sha256(cat_bytes).hexdigest()})
        overview_path = self.layout.path("06_report/report.html")
        overview_path.parent.mkdir(parents=True, exist_ok=True)
        overview_path.write_text(overlay("<html><body><main>ok</main></body></html>", batch_id, {"tools": []}), encoding="utf-8")

        proof = {
            "schema": "cgat.telomere-batch.v2",
            "batch": batch_id,
            "request_sha256": fingerprint(req1),
            "run_id": "run1",
            "parent": lineage,
            "seal": full_seal,
            "report": "06_report/04_telomere/" + batch_id,
            "report_files": report_inv,
            "collection": None,
            "archive_sha256": None,
            "anchor_certified": True,
            "immutable_variants": {
                key: {
                    "tool": "degap",
                    "attempt": attempt_id,
                    "dir": imm_rel,
                    "inventory": imm_inv,
                    "patch_rel": None,
                    "patch_sha256": None,
                    "has_anchor_certificate": True,
                    "output_fasta_sha256": fasta_sha,
                }
            },
            "catalog": {key: catalog_row},
            "publications": {
                key: {
                    "transaction": batch_id,
                    "attempt": attempt_id,
                    "tool": "degap",
                    "inventory": details_inv,
                    "parent": lineage,
                    "immutable_dir": imm_rel,
                    "immutable_inventory": imm_inv,
                    "patch_sha256": None,
                    "has_anchor_certificate": True,
                }
            },
            "tools": {"degap": {"status": "published", "attempt": attempt_id, "native_executed": True, "accepted": 0}},
            "exit_code": 0,
        }
        proof_path = self.layout.path(f"{HOME}/batch-publication/{batch_id}.json")
        durable_json(proof_path, proof)
        proof_sha = sha256_file(proof_path)
        pointer = {"batch": batch_id, "sha256": proof_sha}
        durable_json(self.layout.path(f"{HOME}/current.json"), pointer)
        durable_json(
            self.layout.path(f"{HOME}/completions/run1.json"),
            {"schema": "cgat.telomere-completion.v1", "request_sha256": fingerprint(req1), **pointer, "exit_code": 0},
        )
        counts = {"skip": None, "targets": ["chr1.L"]}

        with (
            patch("telomere_batch.resolve", return_value=(parent_dir, lineage, dict(base_seal))),
            patch("telomere_batch.census", return_value=(RULES, counts)),
            patch("telomere_batch.project_policy", return_value={"preset": "test"}),
            patch("telomere_batch.resolve_tool_runtime", return_value=fake_runtime),
            patch("telomere_batch.execute", side_effect=AssertionError("should reuse published batch")),
        ):
            self.assertEqual(run(self.layout, self.lock, req2, 1), 0)

        self.assertEqual(json.loads(self.layout.path(f"{HOME}/current.json").read_bytes()), pointer)
        done2 = json.loads(self.layout.path(f"{HOME}/completions/run2.json").read_bytes())
        self.assertEqual(done2["reused_from_run_id"], "run1")
        self.assertEqual(done2["batch"], batch_id)
        self.assertTrue(validate_completion(self.layout.root, "run1")[0])
        self.assertTrue(validate_completion(self.layout.root, "run2")[0])

        # Mutating reads invalidates reuse immediately (O(1) stat token changes).
        reads.write_text("@r1\nTTTTTTTT\n+\nIIIIIIII\n", encoding="utf-8")
        rst2 = reads.stat()
        mutated_seal = {**base_seal, str(reads): {"size": rst2.st_size, "mtime_ns": rst2.st_mtime_ns}}
        with (
            patch("telomere_batch.project_policy", return_value={"preset": "test"}),
            patch("telomere_batch.resolve_tool_runtime", return_value=fake_runtime),
        ):
            self.assertFalse(_can_reuse_published_batch(self.layout, req2, lineage, mutated_seal, counts, proof))

        # Missing declared deliverables fail BOTH reuse and validate_completion (O(1) presence checks).
        import shutil
        # 1. Missing immutable variant directory
        imm_backup = self.dir / "imm_backup"
        shutil.move(str(imm_dir), str(imm_backup))
        with patch("telomere_batch.project_policy", return_value={"preset": "test"}):
            self.assertFalse(_can_reuse_published_batch(self.layout, req2, lineage, full_seal, counts, proof))
        self.assertFalse(validate_completion(self.layout.root, "run1")[0])
        shutil.move(str(imm_backup), str(imm_dir))
        self.assertTrue(validate_completion(self.layout.root, "run1")[0])

        # 2. Missing user-facing catalog FASTA (leaving details/.../assembly.fa intact)
        saved_direct = fasta_path.read_bytes()
        fasta_path.unlink()
        with patch("telomere_batch.project_policy", return_value={"preset": "test"}):
            self.assertFalse(_can_reuse_published_batch(self.layout, req2, lineage, full_seal, counts, proof))
        self.assertFalse(validate_completion(self.layout.root, "run1")[0])
        fasta_path.write_bytes(saved_direct)
        self.assertTrue(validate_completion(self.layout.root, "run1")[0])

        # 3. Missing declared report file
        (report_dir / "summary.json").unlink()
        with patch("telomere_batch.project_policy", return_value={"preset": "test"}):
            self.assertFalse(_can_reuse_published_batch(self.layout, req2, lineage, full_seal, counts, proof))
        self.assertFalse(validate_completion(self.layout.root, "run1")[0])
        (report_dir / "summary.json").write_text("{}\n", encoding="utf-8")
        self.assertTrue(validate_completion(self.layout.root, "run1")[0])

        # 3. Declared patch_rel missing on disk
        proof_with_patch = json.loads(json.dumps(proof))
        proof_with_patch["immutable_variants"][key]["patch_rel"] = imm_rel + "/patches.fa"
        proof_with_patch["immutable_variants"][key]["patch_sha256"] = "f" * 64
        with patch("telomere_batch.project_policy", return_value={"preset": "test"}):
            self.assertFalse(_can_reuse_published_batch(self.layout, req2, lineage, full_seal, counts, proof_with_patch))
        durable_json(proof_path, proof_with_patch)
        pointer_patch = {"batch": batch_id, "sha256": sha256_file(proof_path)}
        durable_json(self.layout.path(f"{HOME}/current.json"), pointer_patch)
        self.assertFalse(validate_completion(self.layout.root, "run1")[0])

        # 4. Legacy v1 batch with missing declared collection file
        proof_v1 = json.loads(json.dumps(proof))
        proof_v1["schema"] = "cgat.telomere-batch.v1"
        proof_v1["collection"] = "07_delivery/telomere_collection.zip"
        durable_json(proof_path, proof_v1)
        pointer_v1 = {"batch": batch_id, "sha256": sha256_file(proof_path)}
        durable_json(self.layout.path(f"{HOME}/current.json"), pointer_v1)
        self.assertFalse(validate_completion(self.layout.root, "run1")[0])
