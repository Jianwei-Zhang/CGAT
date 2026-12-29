import hashlib
import json
from pathlib import Path
from unittest.mock import patch

from telomere_fixture import Case, RULES, BODY
from telomere_alignment_cache import CacheQuotaError
from telomere_baseline import scan
from telomere_batch import run, _can_reuse_published_batch, execute_consumer, native_worker
from telomere_config import HOME, save
from telomere_admission import ADMISSION_POLICY_VERSION
from telomere_report import overlay
from post_lgz_telomere_refinement import validate_completion
from refinement_commit import inventory
from refinement_tools import ToolError, fingerprint
from run_orchestration import sha256_file
from workspace_layout import initialize_workspace
from workspace_migration import durable_json
from run_all_runner import WorkspaceLock
from job_final_catalog import _encode, _owned_entry, OWNERS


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
                "schema": "cgat.telomere-provenance.v1", "admission_policy": ADMISSION_POLICY_VERSION,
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

    def test_telseeker_preset_change_invalidates_500k_and_reuses_1mb_with_sync(self):
        import refinement_presets as presets

        reads = self.dir / "reads_preset.fq"
        reads.write_text("@r1\nACGT\n+\nIIII\n", encoding="utf-8")
        groups = {"hifi": [str(reads)], "ont": []}
        req1 = save(self.layout.root, {"--telomere-tools": [["degap"]]}, "preset-run1", groups)
        req2 = save(self.layout.root, {"--telomere-tools": [["degap"]]}, "preset-run2", groups)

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
        batch_id = "c" * 32
        attempt_id = "d" * 32
        key = "tel-lgz-degap"

        report_dir = self.layout.path("06_report/04_telomere/" + batch_id)
        report_dir.mkdir(parents=True, exist_ok=True)
        (report_dir / "summary.json").write_text("{}\n", encoding="utf-8")
        report_inv = inventory(report_dir)

        details_dir = self.layout.path("05_final/details/telomere/" + key)
        details_dir.mkdir(parents=True, exist_ok=True)
        (details_dir / "assembly.fa").write_bytes(b">chr1\n" + BODY + b"\n")
        old_500k = {**presets.defaults_telomere(include_env=False), "max_extension_bp": 500000}
        new_1mb = presets.defaults_telomere(include_env=False)
        self.assertEqual(new_1mb["max_extension_bp"], 1000000)

        from telomere_batch import _current_degap_engine_identity

        def write_prov(saved_presets):
            durable_json(
                details_dir / "provenance.json",
                {
                    "schema": "cgat.telomere-provenance.v1", "admission_policy": ADMISSION_POLICY_VERSION,
                    "key": key,
                    "parent": lineage,
                    "attempt": attempt_id,
                    "recipe": {
                        "mapper_policy": {"preset": "test"},
                        "target_ends": ["chr1.L"],
                        "degap_presets": saved_presets,
                        "degap_engine": _current_degap_engine_identity(),
                    },
                },
            )

        write_prov(old_500k)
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
        overview_path = self.layout.path("06_report/report.html")
        overview_path.parent.mkdir(parents=True, exist_ok=True)
        overview_path.write_text(overlay("<html><body><main>ok</main></body></html>", batch_id, {"tools": []}), encoding="utf-8")

        proof = {
            "schema": "cgat.telomere-batch.v2",
            "batch": batch_id,
            "request_sha256": fingerprint(req1),
            "run_id": "preset-run1",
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
        counts = {"skip": None, "targets": ["chr1.L"]}

        with patch("telomere_batch.project_policy", return_value={"preset": "test"}):
            # Old 500k TelSeeker publication is invalidated against 1 Mb default.
            self.assertFalse(_can_reuse_published_batch(self.layout, req2, lineage, full_seal, counts, proof))
            # Publication matching 1 Mb default is reused.
            write_prov(new_1mb)
            self.assertTrue(_can_reuse_published_batch(self.layout, req2, lineage, full_seal, counts, proof))

        # Standalone telomere_batch.run() calls sync_workspace() so installed tools/gapfill.toml updates take effect.
        sub_layout = initialize_workspace(
            self.dir / "sync_ws", job_outputs=True, project_delivery=True
        )
        sub_lock = WorkspaceLock(sub_layout.root, "sync-owner")
        sub_lock.acquire()
        self.addCleanup(sub_lock.release)
        p_dir, p_lineage, p_seal, p_req1, p_census = self._setup_batch_fixture(
            "degap", run_id="sync-run1", layout=sub_layout
        )
        p_req2 = save(sub_layout.root, {"--telomere-tools": [["degap"]]}, "sync-run2", p_req1["groups"])
        p_req3 = save(sub_layout.root, {"--telomere-tools": [["degap"]]}, "sync-run3", p_req1["groups"])
        p_req4 = save(sub_layout.root, {"--telomere-tools": [["degap"]]}, "sync-run4", p_req1["groups"])

        installed = self.dir / "installed"
        (installed / "tools").mkdir(parents=True)
        (installed / "run.sh").touch()
        binding = sub_layout.path(".prepare_lib/server-tools.path")
        binding.parent.mkdir(parents=True, exist_ok=True)
        binding.write_text(str(installed) + "\n", encoding="utf-8")

        seen_presets = []

        def fake_execute(tool, layout, job, parent, counts_arg, groups_arg, threads, **_kw):
            eff = presets.effective_telomere(layout.root)
            seen_presets.append(eff)
            (job / "native-started").touch()
            return (
                parent.path,
                "completed",
                {},
                {
                    "mapper_policy": {"preset": "test"},
                    "target_ends": list(counts_arg["targets"]),
                    "degap_presets": eff,
                },
            )

        with (
            patch("telomere_batch.resolve", return_value=(p_dir, p_lineage, dict(p_seal))),
            patch("telomere_batch.census", side_effect=p_census),
            patch("telomere_batch.project_policy", return_value={"preset": "test"}),
            patch("telomere_batch.execute", side_effect=fake_execute),
        ):
            # Run 1: no installed gapfill.toml -> syncs template; TelSeeker gets 1 Mb, GapFiller stays 500k
            self.assertEqual(run(sub_layout, sub_lock, p_req1, 1), 0)
            self.assertEqual(len(seen_presets), 1)
            self.assertEqual(seen_presets[-1]["max_extension_bp"], 1000000)
            self.assertEqual(presets.effective(sub_layout.root)["max_extension_bp"], 500000)

            # Run 2: unchanged config -> cache hit (execute is not called again)
            self.assertEqual(run(sub_layout, sub_lock, p_req2, 1), 0)
            self.assertEqual(len(seen_presets), 1)

            # Run 3: edit installed tools/gapfill.toml -> sync invalidates reuse and applies 1.5 Mb to TelSeeker only
            (installed / "tools/gapfill.toml").write_bytes(b"[degap.telomere]\nmax_extension_bp = 1500000\n")
            self.assertEqual(run(sub_layout, sub_lock, p_req3, 1), 0)
            self.assertEqual(len(seen_presets), 2)
            self.assertEqual(seen_presets[-1]["max_extension_bp"], 1500000)
            self.assertEqual(presets.effective(sub_layout.root)["max_extension_bp"], 500000)

            # Run 4: invalid [degap.telomere] fails closed before execute
            (installed / "tools/gapfill.toml").write_bytes(b"[degap.telomere]\nunknown = 1\n")
            with self.assertRaisesRegex(ValueError, "gapfill.toml"):
                run(sub_layout, sub_lock, p_req4, 1)
            self.assertEqual(len(seen_presets), 2)

    def test_published_batch_reuses_teloclip_telocomp_in_zero_seconds_when_degap_upgrades_500k_to_1mb(self):
        import refinement_presets as presets

        parent_dir, lineage, base_seal, req1, fake_census = self._setup_batch_fixture("all", run_id="sol-run1")
        req2 = save(self.layout.root, {"--telomere-tools": [["all"]]}, "sol-run2", req1["groups"])
        req3 = save(self.layout.root, {"--telomere-tools": [["all"]]}, "sol-run3", req1["groups"])
        req4 = save(self.layout.root, {"--telomere-tools": [["all"]]}, "sol-run4", req1["groups"])

        old_500k = {**presets.defaults_telomere(include_env=False), "max_extension_bp": 500000}
        # Start with workspace pinned to 500k (simulating pre-1Mb 03_Solanum publication).
        ws_cfg = presets.workspace_file(self.layout)
        ws_cfg.parent.mkdir(parents=True, exist_ok=True)
        ws_cfg.write_bytes(b"[degap]\nmax_extension_bp = 500000\n")

        run1_origins = {}

        def supervise_run1(temp, tool_list, threads, width, prepare, finish, verify, **kwargs):
            for tool in tool_list:
                attempt = hashlib.md5(f"sol1-{tool}".encode()).hexdigest()
                task, cached = prepare(tool, attempt)
                self.assertIsNotNone(task)
                job = Path(task["job"])
                (job / "native-started").touch()
                run1_origins[tool] = attempt
                recipe = {
                    "mapper_policy": {"preset": "test"},
                    "target_ends": ["chr1.R"],
                    "threads": threads,
                }
                if tool == "degap":
                    recipe["degap_presets"] = dict(old_500k)
                else:
                    (job / "mapping.json").write_text(json.dumps({"motif": "TTAGGG", "targets": ["chr1.R"]}))
                finish(tool, [str(parent_dir / "assembly.fa"), "completed", {}, recipe], None, reused=False)

        with (
            patch("telomere_batch.resolve", return_value=(parent_dir, lineage, dict(base_seal))),
            patch("telomere_batch.census", side_effect=fake_census),
            patch("telomere_batch.project_policy", return_value={"preset": "test"}),
            patch(
                "telomere_batch.prewarm_alignment_cache",
                return_value={"warmed": True, "threads": 6, "platforms": {"hifi": {"key": "k", "reused": False}}},
            ),
            patch("telomere_batch.supervise", side_effect=supervise_run1),
        ):
            self.assertEqual(run(self.layout, self.lock, req1, 8, max_parallel_tools=3), 0)

        # Simulate legacy 03_Solanum state: batches/{batch1}.json lacks native_input_sha256,
        # native-completion.json has a legacy input_sha256, and 04_accepted/{origin} ALREADY exists.
        pointer1 = json.loads(self.layout.path(f"{HOME}/current.json").read_bytes())
        journal1 = self.layout.path(f"{HOME}/batches/{pointer1['batch']}.json")
        jdata = json.loads(journal1.read_bytes())
        jdata.pop("native_input_sha256", None)
        jdata.pop("native_inputs", None)
        durable_json(journal1, jdata)
        for tool, origin in run1_origins.items():
            self.assertTrue(
                self.layout.path(f"04_refinement/automatic/telomere/lgz/{tool}/04_accepted/{origin}/patches.fa").is_file()
            )
            nc = self.layout.path(f"04_refinement/automatic/telomere/lgz/{tool}/02_jobs/{origin}/native-completion.json")
            nc_data = json.loads(nc.read_bytes())
            nc_data["input_sha256"] = "0" * 64  # legacy sha from old inputs schema
            durable_json(nc, nc_data)

        # Upgrade workspace to 1 Mb default (remove explicit 500k override).
        ws_cfg.unlink()

        run2_phases = []

        def supervise_run2(temp, tool_list, threads, width, prepare, finish, verify, **kwargs):
            info = {}
            for tool in tool_list:
                attempt = hashlib.md5(f"sol2-{tool}".encode()).hexdigest()
                task, cached = prepare(tool, attempt)
                if task is None:
                    info[tool] = {"reused": True}
                    finish(tool, cached, None, reused=True)
                else:
                    self.assertEqual(tool, "degap", f"{tool} should have been reused in 0s")
                    job = Path(task["job"])
                    (job / "native-started").touch()
                    eff = presets.effective_telomere(self.layout.root)
                    info[tool] = {"reused": False, "width": width, "max_extension_bp": eff["max_extension_bp"]}
                    recipe = {
                        "mapper_policy": {"preset": "test"},
                        "target_ends": ["chr1.R"],
                        "degap_presets": eff,
                    }
                    finish(tool, [str(parent_dir / "assembly.fa"), "completed", {}, recipe], None, reused=False)
            run2_phases.append({"tools": list(tool_list), "width": width, "info": info})

        with (
            patch("telomere_batch.resolve", return_value=(parent_dir, lineage, dict(base_seal))),
            patch("telomere_batch.census", side_effect=fake_census),
            patch("telomere_batch.project_policy", return_value={"preset": "test"}),
            patch("telomere_batch.prewarm_alignment_cache", side_effect=AssertionError("must skip prewarm when consumers reusable")),
            patch("telomere_batch.supervise", side_effect=supervise_run2),
        ):
            self.assertEqual(run(self.layout, self.lock, req2, 8, max_parallel_tools=3), 0)

        # Phase 1 reused teloclip & telocomp in 0s; Phase 2 ran degap alone with width=1 at 1,000,000 bp.
        self.assertEqual(len(run2_phases), 2)
        self.assertEqual(run2_phases[0]["tools"], ["teloclip", "telocomp"])
        self.assertTrue(run2_phases[0]["info"]["teloclip"]["reused"])
        self.assertTrue(run2_phases[0]["info"]["telocomp"]["reused"])
        self.assertEqual(run2_phases[1]["tools"], ["degap"])
        self.assertEqual(run2_phases[1]["width"], 1)
        self.assertEqual(run2_phases[1]["info"]["degap"]["max_extension_bp"], 1000000)

        pointer2 = json.loads(self.layout.path(f"{HOME}/current.json").read_bytes())
        proof2 = json.loads(self.layout.path(f"{HOME}/batch-publication/{pointer2['batch']}.json").read_bytes())
        for consumer in ("teloclip", "telocomp"):
            self.assertEqual(proof2["tools"][consumer]["reused_from"], run1_origins[consumer])
            self.assertNotEqual(proof2["tools"][consumer]["attempt"], run1_origins[consumer])
            self.assertFalse(proof2["tools"][consumer]["native_executed"])
        self.assertTrue(proof2["tools"]["degap"]["native_executed"])
        self.assertTrue(validate_completion(self.layout.root, "sol-run2")[0])

        # Run 3 with unchanged 1 Mb config hits full batch cache reuse (0 supervise calls).
        with (
            patch("telomere_batch.resolve", return_value=(parent_dir, lineage, dict(base_seal))),
            patch("telomere_batch.census", side_effect=fake_census),
            patch("telomere_batch.project_policy", return_value={"preset": "test"}),
            patch("telomere_batch.supervise", side_effect=AssertionError("must hit batch cache")),
        ):
            self.assertEqual(run(self.layout, self.lock, req3, 8, max_parallel_tools=3), 0)
        self.assertTrue(validate_completion(self.layout.root, "sol-run3")[0])

        # Run 4 after editing [degap.telomere] to 1.5 Mb STILL reuses teloclip & telocomp via chained reused_from!
        ws_cfg.write_bytes(b"[degap.telomere]\nmax_extension_bp = 1500000\n")
        run4_executed = []

        def supervise_run4(temp, tool_list, threads, width, prepare, finish, verify, **kwargs):
            for tool in tool_list:
                attempt = hashlib.md5(f"sol4-{tool}".encode()).hexdigest()
                task, cached = prepare(tool, attempt)
                if task is None:
                    finish(tool, cached, None, reused=True)
                else:
                    run4_executed.append(tool)
                    Path(task["job"], "native-started").touch()
                    recipe = {
                        "mapper_policy": {"preset": "test"},
                        "target_ends": ["chr1.R"],
                        "degap_presets": presets.effective_telomere(self.layout.root),
                    }
                    finish(tool, [str(parent_dir / "assembly.fa"), "completed", {}, recipe], None, reused=False)

        with (
            patch("telomere_batch.resolve", return_value=(parent_dir, lineage, dict(base_seal))),
            patch("telomere_batch.census", side_effect=fake_census),
            patch("telomere_batch.project_policy", return_value={"preset": "test"}),
            patch("telomere_batch.prewarm_alignment_cache", side_effect=AssertionError("consumers still reusable")),
            patch("telomere_batch.supervise", side_effect=supervise_run4),
        ):
            self.assertEqual(run(self.layout, self.lock, req4, 8, max_parallel_tools=3), 0)
        self.assertEqual(run4_executed, ["degap"])

    def test_interrupted_resume_rejects_stale_500k_degap_native_completion_under_1mb(self):
        import refinement_presets as presets

        parent_dir, lineage, base_seal, req1, fake_census = self._setup_batch_fixture("degap,teloclip", run_id="int-500k-1")
        req2 = save(self.layout.root, {"--telomere-tools": [["degap,teloclip"]]}, "int-500k-2", req1["groups"])

        ws_cfg = presets.workspace_file(self.layout)
        ws_cfg.parent.mkdir(parents=True, exist_ok=True)
        ws_cfg.write_bytes(b"[degap]\nmax_extension_bp = 500000\n")

        def interrupt_after_degap(temp, tool_list, threads, width, prepare, finish, verify, **kwargs):
            for tool in tool_list:
                attempt = hashlib.md5(f"stale1-{tool}".encode()).hexdigest()
                task, _ = prepare(tool, attempt)
                Path(task["job"], "native-started").touch()
                if tool == "degap":
                    recipe = {
                        "mapper_policy": {"preset": "test"},
                        "target_ends": ["chr1.R"],
                        "degap_presets": presets.effective_telomere(self.layout.root),
                    }
                    finish(tool, [str(parent_dir / "assembly.fa"), "completed", {}, recipe], None, reused=False)
                else:
                    raise KeyboardInterrupt("simulated kill during teloclip")

        with (
            patch("telomere_batch.resolve", return_value=(parent_dir, lineage, dict(base_seal))),
            patch("telomere_batch.census", side_effect=fake_census),
            patch("telomere_batch.project_policy", return_value={"preset": "test"}),
            patch("telomere_batch.supervise", side_effect=interrupt_after_degap),
        ):
            with self.assertRaises(KeyboardInterrupt):
                run(self.layout, self.lock, req1, 8, max_parallel_tools=2)

        # Upgrade to 1 Mb default before resuming.
        ws_cfg.unlink()
        resumed = {}

        def resume_supervise(temp, tool_list, threads, width, prepare, finish, verify, **kwargs):
            for tool in tool_list:
                attempt = hashlib.md5(f"stale2-{tool}".encode()).hexdigest()
                task, cached = prepare(tool, attempt)
                resumed[tool] = {"reused": task is None}
                if task is None:
                    finish(tool, cached, None, reused=True)
                else:
                    Path(task["job"], "native-started").touch()
                    recipe = {"mapper_policy": {"preset": "test"}, "target_ends": ["chr1.R"]}
                    if tool == "degap":
                        eff = presets.effective_telomere(self.layout.root)
                        resumed[tool]["max_extension_bp"] = eff["max_extension_bp"]
                        recipe["degap_presets"] = eff
                    finish(tool, [str(parent_dir / "assembly.fa"), "completed", {}, recipe], None, reused=False)

        with (
            patch("telomere_batch.resolve", return_value=(parent_dir, lineage, dict(base_seal))),
            patch("telomere_batch.census", side_effect=fake_census),
            patch("telomere_batch.project_policy", return_value={"preset": "test"}),
            patch("telomere_batch.supervise", side_effect=resume_supervise),
        ):
            self.assertEqual(run(self.layout, self.lock, req2, 8, max_parallel_tools=2), 0)

        self.assertFalse(resumed["degap"]["reused"])
        self.assertEqual(resumed["degap"]["max_extension_bp"], 1000000)

    def _setup_batch_fixture(self, selected="all", *, run_id="run1", skip=None, layout=None, sequence=BODY):
        layout = layout or self.layout
        parent_dir = layout.path("05_final/00_lgz")
        parent_dir.mkdir(parents=True, exist_ok=True)
        genome = parent_dir / "assembly.fa"
        genome.write_bytes(b">chr1\n" + sequence + b"\n")
        for name in ("provenance.json", "final_path.json", "sources.tsv"):
            (parent_dir / name).write_text("{}", encoding="utf-8")
        sha = sha256_file(genome)
        cat_name = layout.result_prefix + ".lgz.fa"
        _owned_entry(layout, cat_name, sha, source=genome)
        cat_bytes = _encode([["lgz", "g", "published", "baseline", "0", cat_name, sha, "tx"]])
        _owned_entry(layout, "results.tsv", hashlib.sha256(cat_bytes).hexdigest(), contents=cat_bytes)
        overview = layout.path("06_report/report.html")
        overview.parent.mkdir(parents=True, exist_ok=True)
        overview.write_text("<main>fixture\n</main>", encoding="utf-8")
        durable_json(
            layout.path(".runtime/refinement/completions/g.json"),
            {"overview_files": {"06_report/report.html": sha256_file(overview)}},
        )
        reads = self.dir / f"reads_{run_id}.fa"
        reads.write_text(">r1\nACGT\n", encoding="utf-8")
        req = save(layout.root, {"--telomere-tools": [[selected]]}, run_id, {"hifi": [str(reads)], "ont": []})
        lineage = {
            "parent_id": "lgz",
            "parent_tx": "1" * 64,
            "parent_metrics": {},
            "considered": {},
            "assembly_sha256": sha,
            "path_sha256": sha256_file(parent_dir / "final_path.json"),
            "provenance_sha256": sha256_file(parent_dir / "provenance.json"),
            "lgz_sha256": sha,
        }
        base_seal = {str(genome): sha}

        def fake_census(_layout, _q3, parent):
            before = scan(parent, RULES)
            return RULES, {
                "motif": "TTAGGG",
                "targets": [] if skip else ["chr1.R"],
                "q3": before,
                "before": before,
                "discordant": [],
                "q3_status": {k: "unresolved" for k in before},
                "skip": skip,
                "counts": {"TTAGGG": 1},
            }

        return parent_dir, lineage, base_seal, req, fake_census

    def test_prewarm_and_two_phase_gives_degap_full_threads_and_passes_cache_threads(self):
        parent_dir, lineage, base_seal, req, fake_census = self._setup_batch_fixture("all")
        phases = []

        def fake_supervise(temp, tool_list, threads, width, prepare, finish, verify, **kwargs):
            phase_tasks = {}
            slots = threads // width
            for tool in tool_list:
                attempt = hashlib.md5(f"{tool}-phase".encode()).hexdigest()
                task, cached = prepare(tool, attempt)
                if task is None:
                    finish(tool, cached, None, reused=True)
                    phase_tasks[tool] = {"reused": True}
                else:
                    eff_threads = max(1, slots - task.get("helpers", 0))
                    job = Path(task["job"])
                    (job / "native-started").touch()
                    phase_tasks[tool] = {
                        "task": dict(task),
                        "effective_threads": eff_threads,
                        "width": width,
                    }
                    result = [str(parent_dir / "assembly.fa"), "completed", {}, {"threads": eff_threads}]
                    finish(tool, result, None, reused=False)
            phases.append({"tools": list(tool_list), "width": width, "tasks": phase_tasks})

        with (
            patch("telomere_batch.resolve", return_value=(parent_dir, lineage, dict(base_seal))),
            patch("telomere_batch.census", side_effect=fake_census),
            patch(
                "telomere_batch.prewarm_alignment_cache",
                return_value={"warmed": True, "threads": 6, "platforms": {"hifi": {"key": "k", "reused": False}}},
            ) as mock_prewarm,
            patch("telomere_batch.supervise", side_effect=fake_supervise),
        ):
            code = run(self.layout, self.lock, req, 8, max_parallel_tools=3)

        self.assertEqual(code, 0)
        self.assertEqual(mock_prewarm.call_count, 1)
        self.assertEqual(mock_prewarm.call_args.args[4], 8)
        self.assertEqual(len(phases), 2)
        # Phase 1: cached teloclip + telocomp with shared alignment_cache_threads=6
        self.assertEqual(phases[0]["tools"], ["teloclip", "telocomp"])
        self.assertEqual(phases[0]["width"], 2)
        for consumer in ("teloclip", "telocomp"):
            self.assertTrue(phases[0]["tasks"][consumer]["task"]["share_alignments"])
            self.assertEqual(phases[0]["tasks"][consumer]["task"]["alignment_cache_threads"], 6)
        # Phase 2: degap runs alone with width=1 and FULL 8 threads (not 8 // 3 = 2)!
        self.assertEqual(phases[1]["tools"], ["degap"])
        self.assertEqual(phases[1]["width"], 1)
        self.assertEqual(phases[1]["tasks"]["degap"]["effective_threads"], 8)
        self.assertNotIn("alignment_cache_threads", phases[1]["tasks"]["degap"]["task"])

    def test_worker_failures_persist_immediately_and_report_only_safe_details(self):
        parent_dir, lineage, seal, req, census = self._setup_batch_fixture("teloclip,telocomp")
        errors = {
            "teloclip": ToolError("AlignmentCacheError: failed to probe verified samtools version: "
                                  "timed out after 2 attempts; Command ['/private/bin/samtools', '--version'] timed out"),
            "telocomp": ToolError("/private/reads.fa molecule-123"),
        }

        def fail_workers(temp, tool_list, threads, width, prepare, finish, verify, **kwargs):
            for tool in tool_list:
                attempt = hashlib.md5(tool.encode()).hexdigest()
                task, _ = prepare(tool, attempt)
                Path(task["job"], "native-started").touch()
                finish(tool, None, errors[tool], reused=False)
                private = self.layout.path(f"{HOME}/errors/{attempt}.json")
                self.assertEqual(json.loads(private.read_bytes())["message"], str(errors[tool]))

        with (
            patch("telomere_batch.resolve", return_value=(parent_dir, lineage, seal)),
            patch("telomere_batch.census", side_effect=census),
            patch(
                "telomere_batch.prewarm_alignment_cache",
                return_value={"warmed": True, "threads": 6, "platforms": {"hifi": {}}},
            ),
            patch("telomere_batch.supervise", side_effect=fail_workers),
        ):
            self.assertEqual(run(self.layout, self.lock, req, 8, max_parallel_tools=2), 1)

        batch = json.loads(next(self.layout.path(f"{HOME}/batches").glob("*.json")).read_bytes())
        report = self.layout.path(f"06_report/04_telomere/{batch['batch']}")
        comparison = json.loads((report / "comparison.json").read_bytes())
        for tool in errors:
            record = batch["tools"][tool]
            self.assertEqual(record["error_type"], "ToolError")
            self.assertIn(record["attempt"], record["error"])
            self.assertEqual(comparison["tools"][tool]["error"], record["error"])
            self.assertIn(record["error"], (report / tool / "report.html").read_text())
        self.assertIn("samtools version probe timed out", batch["tools"]["teloclip"]["error"])
        for path in report.rglob("*"):
            if path.is_file():
                self.assertNotIn(b"/private/", path.read_bytes())
                self.assertNotIn(b"molecule-123", path.read_bytes())

    def test_prewarm_quota_error_falls_back_gracefully_without_cache_key_mismatch(self):
        parent_dir, lineage, base_seal, req, fake_census = self._setup_batch_fixture("all")
        phases = []

        def fake_supervise(temp, tool_list, threads, width, prepare, finish, verify, **kwargs):
            phase_tasks = {}
            for tool in tool_list:
                attempt = hashlib.md5(f"{tool}-fb".encode()).hexdigest()
                task, cached = prepare(tool, attempt)
                job = Path(task["job"])
                (job / "native-started").touch()
                phase_tasks[tool] = dict(task)
                finish(tool, [str(parent_dir / "assembly.fa"), "completed", {}, {}], None, reused=False)
            phases.append({"tools": list(tool_list), "width": width, "tasks": phase_tasks})

        with (
            patch("telomere_batch.resolve", return_value=(parent_dir, lineage, dict(base_seal))),
            patch("telomere_batch.census", side_effect=fake_census),
            patch("telomere_batch.prewarm_alignment_cache", side_effect=CacheQuotaError("quota exceeded")) as mock_prewarm,
            patch("telomere_batch.supervise", side_effect=fake_supervise),
        ):
            code = run(self.layout, self.lock, req, 8, max_parallel_tools=3)

        self.assertEqual(code, 0)
        self.assertEqual(mock_prewarm.call_count, 1)
        # Single fallback supervise phase; no alignment_cache_threads override passed!
        self.assertEqual(len(phases), 1)
        self.assertEqual(phases[0]["tools"], ["degap", "teloclip", "telocomp"])
        for tool in ("degap", "teloclip", "telocomp"):
            self.assertNotIn("alignment_cache_threads", phases[0]["tasks"][tool])

    def test_single_tool_and_skip_runs_do_not_prewarm(self):
        for idx, (selected, skip) in enumerate(
            [("teloclip", None), ("degap", None), ("degap,teloclip", None), ("all", "already_complete")]
        ):
            with self.subTest(selected=selected, skip=skip):
                sub_layout = initialize_workspace(
                    self.dir / f"single_ws_{idx}", job_outputs=True, project_delivery=True
                )
                sub_lock = WorkspaceLock(sub_layout.root, f"single-owner-{idx}")
                sub_lock.acquire()
                self.addCleanup(sub_lock.release)
                parent_dir, lineage, base_seal, req, fake_census = self._setup_batch_fixture(
                    selected, run_id=f"single-{idx}", skip=skip, layout=sub_layout
                )

                def fake_supervise(temp, tool_list, threads, width, prepare, finish, verify, **kwargs):
                    for tool in tool_list:
                        attempt = hashlib.md5(f"{tool}-{idx}".encode()).hexdigest()
                        task, _ = prepare(tool, attempt)
                        Path(task["job"], "native-started").touch()
                        finish(tool, [str(parent_dir / "assembly.fa"), "completed", {}, {}], None, reused=False)

                def fake_execute(
                    tool,
                    layout,
                    job,
                    parent,
                    counts,
                    groups,
                    threads,
                    *,
                    alignment_cache=None,
                    parent_lineage=None,
                    alignment_cache_threads=None,
                ):
                    (job / "native-started").touch()
                    return parent.path, "completed", {}, {"threads": threads}

                with (
                    patch("telomere_batch.resolve", return_value=(parent_dir, lineage, dict(base_seal))),
                    patch("telomere_batch.census", side_effect=fake_census),
                    patch("telomere_batch.prewarm_alignment_cache", side_effect=AssertionError("must not prewarm")) as mock_prewarm,
                    patch("telomere_batch.supervise", side_effect=fake_supervise),
                    patch("telomere_batch.execute", side_effect=fake_execute),
                ):
                    code = run(sub_layout, sub_lock, req, 8, max_parallel_tools=2)
                self.assertEqual(code, 0)
                mock_prewarm.assert_not_called()

    def test_interrupted_resume_reuses_native_completion_and_gives_degap_full_threads(self):
        parent_dir, lineage, base_seal, req1, fake_census = self._setup_batch_fixture("all", run_id="run-int-1")
        req2 = save(self.layout.root, {"--telomere-tools": [["all"]]}, "run-int-2", req1["groups"])

        run1_origins = {}

        def interrupt_on_degap(temp, tool_list, threads, width, prepare, finish, verify, **kwargs):
            for tool in tool_list:
                attempt = hashlib.md5(f"run1-{tool}".encode()).hexdigest()
                task, cached = prepare(tool, attempt)
                if tool == "degap":
                    Path(task["job"], "native-started").touch()
                    raise KeyboardInterrupt("simulated kill during degap")
                Path(task["job"], "native-started").touch()
                run1_origins[tool] = attempt
                finish(tool, [str(parent_dir / "assembly.fa"), "completed", {}, {"threads": threads}], None, reused=False)

        with (
            patch("telomere_batch.resolve", return_value=(parent_dir, lineage, dict(base_seal))),
            patch("telomere_batch.census", side_effect=fake_census),
            patch(
                "telomere_batch.prewarm_alignment_cache",
                return_value={"warmed": True, "threads": 6, "platforms": {"hifi": {"key": "k", "reused": False}}},
            ) as prewarm_run1,
            patch("telomere_batch.supervise", side_effect=interrupt_on_degap),
        ):
            with self.assertRaises(KeyboardInterrupt):
                run(self.layout, self.lock, req1, 8, max_parallel_tools=3)
        self.assertEqual(prewarm_run1.call_count, 1)

        resume_phases = []

        def resume_supervise(temp, tool_list, threads, width, prepare, finish, verify, **kwargs):
            slots = threads // width
            phase_info = {}
            for tool in tool_list:
                attempt = hashlib.md5(f"run2-{tool}".encode()).hexdigest()
                task, cached = prepare(tool, attempt)
                if task is None:
                    phase_info[tool] = {"reused": True}
                    finish(tool, cached, None, reused=True)
                else:
                    eff_threads = max(1, slots - task.get("helpers", 0))
                    Path(task["job"], "native-started").touch()
                    phase_info[tool] = {"reused": False, "effective_threads": eff_threads}
                    finish(tool, [str(parent_dir / "assembly.fa"), "completed", {}, {"threads": eff_threads}], None, reused=False)
            resume_phases.append({"tools": list(tool_list), "width": width, "info": phase_info})

        with (
            patch("telomere_batch.resolve", return_value=(parent_dir, lineage, dict(base_seal))),
            patch("telomere_batch.census", side_effect=fake_census),
            patch("telomere_batch.prewarm_alignment_cache", side_effect=AssertionError("consumers already reusable")),
            patch("telomere_batch.supervise", side_effect=resume_supervise),
        ):
            code = run(self.layout, self.lock, req2, 8, max_parallel_tools=3)

        self.assertEqual(code, 0)
        self.assertEqual(len(resume_phases), 2)
        self.assertEqual(resume_phases[0]["tools"], ["teloclip", "telocomp"])
        self.assertTrue(resume_phases[0]["info"]["teloclip"]["reused"])
        self.assertTrue(resume_phases[0]["info"]["telocomp"]["reused"])
        self.assertEqual(resume_phases[1]["tools"], ["degap"])
        self.assertEqual(resume_phases[1]["width"], 1)
        self.assertEqual(resume_phases[1]["info"]["degap"]["effective_threads"], 8)

        pointer = json.loads(self.layout.path(f"{HOME}/current.json").read_bytes())
        proof = json.loads(self.layout.path(f"{HOME}/batch-publication/{pointer['batch']}.json").read_bytes())
        for consumer in ("teloclip", "telocomp"):
            self.assertEqual(proof["tools"][consumer]["reused_from"], run1_origins[consumer])
            self.assertFalse(proof["tools"][consumer]["native_executed"])
        self.assertTrue(proof["tools"]["degap"]["native_executed"])

    def test_execute_consumer_forwards_alignment_cache_threads(self):
        seen = []

        def fake_exec(tool, layout, job, parent, counts, groups, threads, *, alignment_cache=None, parent_lineage=None, alignment_cache_threads=None):
            seen.append((tool, alignment_cache is not None, alignment_cache_threads))
            return Path("/tmp/p.fa"), "completed", {}, {}

        with patch("telomere_batch.execute", fake_exec):
            execute_consumer("teloclip", self.layout, self.dir, None, {}, {}, 4, True, {}, alignment_cache_threads=30)
            execute_consumer("teloclip", self.layout, self.dir, None, {}, {}, 4, True, {}, alignment_cache_threads=None)
            execute_consumer("teloclip", self.layout, self.dir, None, {}, {}, 4, False, {}, alignment_cache_threads=30)

        self.assertEqual(seen, [("teloclip", True, 30), ("teloclip", True, None), ("teloclip", False, None)])

        # Also verify native_worker forwards alignment_cache_threads from task payload.
        parent_fa = self.dir / "nw_parent.fa"
        parent_fa.write_bytes(b">chr1\n" + BODY + b"\n")
        nw_seen = []

        def fake_nw_exec(tool, layout, job, parent, counts, groups, threads, *, alignment_cache=None, parent_lineage=None, alignment_cache_threads=None):
            nw_seen.append((tool, threads, alignment_cache is not None, alignment_cache_threads))
            return parent.path, "completed", {}, {}

        nw_cwd = self.dir / "nw_cwd"
        nw_cwd.mkdir()
        orig_cwd = Path.cwd()
        import os
        try:
            os.chdir(nw_cwd)
            with patch("telomere_batch.execute", fake_nw_exec):
                native_worker(
                    {
                        "root": str(self.layout.root),
                        "tool": "telocomp",
                        "threads": 13,
                        "parent": str(parent_fa),
                        "job": str(self.dir / "nw_job"),
                        "counts": {},
                        "groups": {"hifi": [], "ont": []},
                        "share_alignments": True,
                        "lineage": {},
                        "alignment_cache_threads": 30,
                    }
                )
        finally:
            os.chdir(orig_cwd)
        self.assertEqual(nw_seen, [("telocomp", 13, True, 30)])

    def test_backfill_anchor_alignment_metrics_and_admission_policy_gate(self):
        from telomere_fixture import TRACT, SUPPORT, RULES
        from telomere_batch import _backfill_anchor_alignment_metrics
        from telomere_admission import ADMISSION_POLICY_VERSION, admit

        job = self.dir / "legacy_teloclip_job"
        job.mkdir()
        (job / "mapping.json").write_text(json.dumps({"bams": {"ont": "ont.bam"}}), encoding="utf-8")
        (job / "ont.bam").write_bytes(b"fakebam")

        sam_line = (
            "read_low_mq\t16\tchr\t58192279\t1\t1314S11254M8419S\t*\t0\t0\t"
            + ("A" * 20987)
            + "\t*\n"
        )
        evidence = {
            "chr.R": {
                "net": len(TRACT),
                "trim": 0,
                "reads": ["read_low_mq"],
                "interval": [58192278, 58203532],
                "support_tier": "tool_native_read_support",
                "bindings": SUPPORT["bindings"],
            }
        }
        with patch("telomere_batch.shutil.which", return_value="/usr/bin/samtools"), patch(
            "telomere_batch.subprocess.check_output", return_value=sam_line
        ):
            _backfill_anchor_alignment_metrics("teloclip", job, evidence)

        self.assertEqual(evidence["chr.R"]["mapping_quality"], 1)
        self.assertEqual(evidence["chr.R"]["proximal_clip_bp"], 1314)
        self.assertEqual(evidence["chr.R"]["aligned_bp"], 11254)
        self.assertEqual(evidence["chr.R"]["query_length"], 20987)

        # Backfilled metrics now fail closed in admit()
        base = self.genome("bp", BODY)
        cand = self.genome("cp", BODY + TRACT)
        rows, adds = admit(base, cand, evidence, ["chr.R"], RULES)
        self.assertFalse(adds)
        self.assertEqual(rows["chr.R"]["reason"], "unanchored_low_mapq")
        self.assertEqual(ADMISSION_POLICY_VERSION, "cgat.telomere-admission.v4")

    def test_low_mapq_native_winner_uses_bam_nm_and_aligned_pairs(self):
        from telomere_batch import _backfill_anchor_alignment_metrics
        from telomere_fixture import TRACT, SUPPORT
        from telomere_admission import admit
        job = self.dir / "winner"
        job.mkdir()
        (job / "combined.bam").touch()
        cert = dict(net=len(TRACT), extension=TRACT, reads=["r"], interval=[1100, 4100], reverse=False,
                    aligned_bp=3000, mapping_quality=0, proximal_clip_bp=10, **SUPPORT)
        evidence = {"chr.R": cert}
        sam = ("r\t0\tchr\t1101\t0\t10S1500M6I1500M24S\t*\t0\t0\t" + "C" * 3016
               + TRACT.decode() + "\t*\tNM:i:30\n")
        with patch("telomere_batch.shutil.which", return_value="samtools"), patch(
            "telomere_batch.subprocess.check_output", return_value=sam
        ):
            _backfill_anchor_alignment_metrics("teloclip", job, evidence)
        self.assertEqual(cert["anchor_aligned_bp"], 3000)
        self.assertAlmostEqual(cert["anchor_identity"], 1 - 30 / 3006)
        _, adds = admit(self.genome("a", BODY), self.genome("b", BODY + TRACT), evidence, ["chr.R"], RULES)
        self.assertEqual(adds, {"chr.R": TRACT})
