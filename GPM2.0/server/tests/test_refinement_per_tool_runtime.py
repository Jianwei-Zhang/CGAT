"""Per-tool native runtime identity, prior-receipt archival, and cross-tool lock-bump reuse."""
from __future__ import annotations

from copy import deepcopy
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

import refinement_cache as cache
import refinement_degap as degap
import refinement_native as native
import refinement_native_checkpoint as checkpoints
import refinement_tools as tools
from refinement_reports import build_tool_report
from workspace_layout import TOOL_DIRECTORIES

import test_refinement_degap as degap_fixture
import test_refinement_native as native_fixture


def _build_full_receipt(lock: dict, *, platform: str | None = None,
                        dep_overrides: dict | None = None,
                        tool_overrides: dict | None = None) -> dict:
    arch = platform or tools.current_platform()
    all_deps = sorted({dep for deps in tools.TOOL_DEPENDENCIES.values() for dep in deps})
    dependencies = {}
    for dep in all_deps:
        row = {
            "name": dep,
            "version": "1.0.0",
            "build": "h0_0",
            "archive_sha256": hashlib.sha256(f"archive:{dep}".encode()).hexdigest(),
            "license": "MIT",
            "files_sha256": {
                f"bin/{dep}": hashlib.sha256(f"bin:{dep}".encode()).hexdigest(),
            },
        }
        if dep == "python":
            row["files_sha256"]["lib/python3.11/site.py"] = hashlib.sha256(b"site.py").hexdigest()
        if dep_overrides and dep in dep_overrides:
            row = deepcopy(dep_overrides[dep])
        dependencies[dep] = row

    tool_rows = {}
    for name in tools.TOOLS:
        defn = lock["tools"][name]
        if defn["distribution"] == "bundled":
            row = {
                "version": defn["version"],
                "revision": defn["revision"],
                "manifest_sha256": defn["manifest_sha256"],
                "license": defn.get("license", {"spdx": "NOASSERTION"}),
            }
        elif defn["distribution"] == "source":
            row = {
                "version": defn["version"],
                "revision": defn["revision"],
                "archive_sha256": defn["archive"]["sha256"],
                "files_sha256": {
                    "quartet/main.py": hashlib.sha256(b"quartet-main").hexdigest(),
                },
                "entrypoint_sha256": hashlib.sha256(tools.WRAPPER).hexdigest(),
                "patches": deepcopy(defn.get("patches", [])),
                "license": defn.get("license", {"spdx": "NOASSERTION"}),
            }
        else:
            pin = tools.package_pin(defn, arch)
            row = {
                "name": pin["name"],
                "version": pin["version"],
                "build": pin["build"],
                "archive_sha256": pin["sha256"],
                "license": "MIT",
                "files_sha256": {
                    f"bin/{pin['name']}": hashlib.sha256(f"tool:{name}".encode()).hexdigest(),
                },
            }
        if tool_overrides and name in tool_overrides:
            row = deepcopy(tool_overrides[name])
        tool_rows[name] = row

    return {
        "schema": "cgat.refinement-runtime",
        "schema_version": 1,
        "platform": arch,
        "lock_sha256": tools.fingerprint(lock),
        "tools": tool_rows,
        "dependencies": dependencies,
    }


def _prepare_fake_prefix(prefix: Path, lock: dict) -> None:
    (prefix / "conda-meta").mkdir(parents=True, exist_ok=True)
    (prefix / "bin").mkdir(parents=True, exist_ok=True)
    real_samtools = shutil.which("samtools")
    for exe_name in ("samtools", "python", "tgsgapcloser", "LR_Gapcloser.sh", "racon", "minimap2", "bwa"):
        exe = prefix / "bin" / exe_name
        if exe_name == "samtools" and real_samtools:
            if not exe.exists():
                exe.write_text(f'#!/bin/sh\nexec "{Path(real_samtools).resolve()}" "$@"\n')
        elif not exe.exists():
            exe.write_text("#!/bin/sh\nexit 0\n")
        exe.chmod(0o755)
    quartet_dir = tools.source_location(prefix, lock["tools"]["quartet"])
    quartet_dir.mkdir(parents=True, exist_ok=True)
    runner = quartet_dir / "quartet_runner.py"
    if not runner.exists():
        runner.write_bytes(tools.WRAPPER)


class PerToolRuntimeIdentityTests(unittest.TestCase):
    def setUp(self):
        self.lock_v1 = tools.load_lock()
        self.lock_v2 = deepcopy(self.lock_v1)
        self.lock_v2["tools"]["degap"]["revision"] = "1" * 40
        self.lock_v2["tools"]["degap"]["manifest_sha256"] = "2" * 64
        self.assertNotEqual(tools.fingerprint(self.lock_v1), tools.fingerprint(self.lock_v2))

    def test_install_runtime_archives_prior_receipt_and_rejects_symlinks_or_tampering(self):
        with tempfile.TemporaryDirectory() as tmp:
            prefix = Path(tmp) / "env"
            _prepare_fake_prefix(prefix, self.lock_v1)
            r1 = _build_full_receipt(self.lock_v1)
            r2 = _build_full_receipt(self.lock_v2)

            with mock.patch.object(tools, "install_source"):
                with mock.patch.object(tools, "collect_receipt", return_value=r1):
                    tools.install_runtime(prefix, self.lock_v1)
                receipts_dir = prefix / tools.RECEIPTS_DIR
                self.assertFalse(receipts_dir.exists())

                # Upgrading lock archives r1 before replacing live receipt with r2
                with mock.patch.object(tools, "collect_receipt", return_value=r2):
                    tools.install_runtime(prefix, self.lock_v2)
                backup_r1 = receipts_dir / f"{r1['lock_sha256']}.json"
                self.assertTrue(backup_r1.is_file() and not backup_r1.is_symlink())
                self.assertEqual(json.loads(backup_r1.read_bytes()), r1)
                self.assertEqual(json.loads((prefix / tools.RECEIPT).read_bytes()), r2)

                # Re-archiving identical normalized receipt (differing only in source-backed .pyc) leaves backup alone
                r1_with_pyc = deepcopy(r1)
                r1_with_pyc["dependencies"]["python"]["files_sha256"][
                    "lib/python3.11/__pycache__/site.cpython-311.pyc"
                ] = "c" * 64
                (prefix / tools.RECEIPT).write_text(json.dumps(r1_with_pyc))
                with mock.patch.object(tools, "collect_receipt", return_value=r2):
                    tools.install_runtime(prefix, self.lock_v2)
                self.assertEqual(json.loads(backup_r1.read_bytes()), r1)

                # Altered backup raises ToolError and does NOT overwrite live receipt
                backup_r1.write_text(json.dumps({**r1, "platform": "tampered"}))
                (prefix / tools.RECEIPT).write_text(json.dumps(r1))
                with mock.patch.object(tools, "collect_receipt", return_value=r2):
                    with self.assertRaisesRegex(tools.ToolError, "altered"):
                        tools.install_runtime(prefix, self.lock_v2)
                self.assertEqual(json.loads((prefix / tools.RECEIPT).read_bytes()), r1)

                # Symlinked backup is refused
                backup_r1.unlink()
                other = prefix / "other.json"
                other.write_text(json.dumps(r1))
                backup_r1.symlink_to(other)
                with mock.patch.object(tools, "collect_receipt", return_value=r2):
                    with self.assertRaisesRegex(tools.ToolError, "symlink"):
                        tools.install_runtime(prefix, self.lock_v2)

                # Symlinked live receipt is refused
                backup_r1.unlink()
                (prefix / tools.RECEIPT).unlink()
                (prefix / tools.RECEIPT).symlink_to(other)
                with mock.patch.object(tools, "collect_receipt", return_value=r2):
                    with self.assertRaisesRegex(tools.ToolError, "symlink"):
                        tools.install_runtime(prefix, self.lock_v2)

    def test_degap_only_lock_bump_reuses_unchanged_tools_and_excludes_degap_in_both_modes(self):
        with tempfile.TemporaryDirectory() as tmp:
            prefix = Path(tmp) / "env"
            _prepare_fake_prefix(prefix, self.lock_v1)
            r1 = _build_full_receipt(self.lock_v1)
            # Include a legacy source-backed .pyc in r1 to verify both raw and normalized hashes are returned.
            r1_legacy = deepcopy(r1)
            r1_legacy["dependencies"]["python"]["files_sha256"][
                "lib/python3.11/__pycache__/site.cpython-311.pyc"
            ] = "e" * 64
            r2 = _build_full_receipt(self.lock_v2)

            with mock.patch.object(tools, "install_source"):
                with mock.patch.object(tools, "collect_receipt", return_value=r1_legacy):
                    tools.install_runtime(prefix, self.lock_v1)
                with mock.patch.object(tools, "collect_receipt", return_value=r2):
                    tools.install_runtime(prefix, self.lock_v2)

            for strict_flag in ("0", "1"):
                with self.subTest(strict=strict_flag), mock.patch.dict(
                    os.environ, PATH=str(prefix / "bin"), CGAT_STRICT_VERIFY=strict_flag
                ):
                    for tool in ("tgsgapcloser", "quartet", "lrgapcloser"):
                        selected_r2 = tools._select(r2, tool)
                        with mock.patch.object(tools, "collect_receipt", return_value=selected_r2):
                            runtime = tools.validate_runtime(prefix, self.lock_v2, tool=tool)
                        old_raw_fp = tools.fingerprint(tools._select(r1_legacy, tool))
                        old_norm_fp = tools.fingerprint(tools._select(tools._normalized(r1_legacy), tool))
                        new_fp = tools.fingerprint(runtime)
                        tool_sha = tools.tool_runtime_sha256(runtime, tool)
                        self.assertEqual(tool_sha, tools.tool_runtime_sha256(selected_r2, tool))
                        self.assertEqual(tool_sha, tools.tool_runtime_sha256(tools._select(r1_legacy, tool), tool))
                        self.assertNotEqual(old_norm_fp, new_fp)

                        equiv = tools.equivalent_tool_runtime_sha256s(prefix, runtime, tool)
                        self.assertIn(new_fp, equiv)
                        self.assertIn(tool_sha, equiv)
                        self.assertIn(old_raw_fp, equiv)
                        self.assertIn(old_norm_fp, equiv)

                    # degap changed -> MUST NOT match old degap receipt
                    selected_degap_r2 = tools._select(r2, "degap")
                    with mock.patch.object(tools, "collect_receipt", return_value=selected_degap_r2):
                        degap_rt = tools.validate_runtime(prefix, self.lock_v2, tool="degap")
                    old_degap_raw = tools.fingerprint(tools._select(r1_legacy, "degap"))
                    old_degap_norm = tools.fingerprint(tools._select(tools._normalized(r1_legacy), "degap"))
                    degap_equiv = tools.equivalent_tool_runtime_sha256s(prefix, degap_rt, "degap")
                    self.assertIn(tools.fingerprint(degap_rt), degap_equiv)
                    self.assertIn(tools.tool_runtime_sha256(degap_rt, "degap"), degap_equiv)
                    self.assertNotIn(old_degap_raw, degap_equiv)
                    self.assertNotIn(old_degap_norm, degap_equiv)

    def test_dependency_or_tool_file_change_excludes_prior_hash_for_affected_tools_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            prefix = Path(tmp) / "env"
            _prepare_fake_prefix(prefix, self.lock_v1)
            r1 = _build_full_receipt(self.lock_v1)

            # Change minimap2 binary SHA in r2 (affects degap, tgsgapcloser, quartet; NOT lrgapcloser)
            r2 = _build_full_receipt(self.lock_v2)
            r2["dependencies"]["minimap2"]["files_sha256"]["bin/minimap2"] = "9" * 64
            # Also change quartet source file SHA
            r2["tools"]["quartet"]["files_sha256"]["quartet/main.py"] = "8" * 64

            with mock.patch.object(tools, "install_source"):
                with mock.patch.object(tools, "collect_receipt", return_value=r1):
                    tools.install_runtime(prefix, self.lock_v1)
                with mock.patch.object(tools, "collect_receipt", return_value=r2):
                    tools.install_runtime(prefix, self.lock_v2)

            with mock.patch.dict(os.environ, PATH=str(prefix / "bin"), CGAT_STRICT_VERIFY="0"):
                for affected in ("degap", "tgsgapcloser", "quartet"):
                    rt = tools.validate_runtime(prefix, self.lock_v2, tool=affected)
                    old_fp = tools.fingerprint(tools._select(r1, affected))
                    self.assertNotIn(old_fp, tools.equivalent_tool_runtime_sha256s(prefix, rt, affected))
                # lrgapcloser does not depend on minimap2 or quartet source -> still equivalent!
                lr_rt = tools.validate_runtime(prefix, self.lock_v2, tool="lrgapcloser")
                old_lr_fp = tools.fingerprint(tools._select(r1, "lrgapcloser"))
                self.assertIn(old_lr_fp, tools.equivalent_tool_runtime_sha256s(prefix, lr_rt, "lrgapcloser"))

    def test_lightweight_stub_and_missing_or_corrupt_receipts_dir_behave_safely(self):
        with tempfile.TemporaryDirectory() as tmp:
            prefix = Path(tmp) / "env"
            prefix.mkdir()
            stub = {"lock_sha256": "a" * 64}
            self.assertEqual(tools.tool_runtime_identity(stub, "tgsgapcloser"), stub)
            self.assertEqual(tools.tool_runtime_sha256(stub, "tgsgapcloser"), tools.fingerprint(stub))
            self.assertEqual(
                tools.equivalent_tool_runtime_sha256s(prefix, stub, "tgsgapcloser"),
                frozenset({tools.fingerprint(stub)}),
            )

            # Real receipt with missing receipts directory
            r1 = _build_full_receipt(self.lock_v1)
            sel = tools._select(r1, "tgsgapcloser")
            self.assertEqual(
                tools.equivalent_tool_runtime_sha256s(prefix, sel, "tgsgapcloser"),
                frozenset({tools.fingerprint(sel), tools.tool_runtime_sha256(sel, "tgsgapcloser")}),
            )

            # Corrupt JSON and symlink inside receipts dir are safely ignored
            rdir = prefix / tools.RECEIPTS_DIR
            rdir.mkdir(parents=True)
            (rdir / "corrupt.json").write_text("{not valid json")
            target = prefix / "outside.json"
            target.write_text(json.dumps(r1))
            (rdir / "linked.json").symlink_to(target)
            self.assertEqual(
                tools.equivalent_tool_runtime_sha256s(prefix, sel, "tgsgapcloser"),
                frozenset({tools.fingerprint(sel), tools.tool_runtime_sha256(sel, "tgsgapcloser")}),
            )

    def test_legacy_index_without_tool_digests_falls_back_cleanly(self):
        with tempfile.TemporaryDirectory() as tmp:
            prefix = Path(tmp) / "env"
            _prepare_fake_prefix(prefix, self.lock_v1)
            r1 = _build_full_receipt(self.lock_v1)
            r2 = _build_full_receipt(self.lock_v2)
            with mock.patch.object(tools, "install_source"):
                with mock.patch.object(tools, "collect_receipt", return_value=r1):
                    tools.install_runtime(prefix, self.lock_v1)
                with mock.patch.object(tools, "collect_receipt", return_value=r2):
                    tools.install_runtime(prefix, self.lock_v2)
            # Strip tool_digests from .index.json to simulate pre-upgrade sidecar
            idx_path = (prefix / tools.RECEIPT).with_suffix(".index.json")
            idx = json.loads(idx_path.read_bytes())
            idx.pop("tool_digests")
            idx_path.write_text(json.dumps(idx))
            tools._read_index.cache_clear()
            with mock.patch.dict(os.environ, PATH=str(prefix / "bin"), CGAT_STRICT_VERIFY="0"):
                rt = tools.validate_runtime(prefix, self.lock_v2, tool="tgsgapcloser")
                self.assertEqual(
                    tools.tool_runtime_sha256(rt, "tgsgapcloser"),
                    tools.tool_runtime_sha256(tools._select(r2, "tgsgapcloser"), "tgsgapcloser"),
                )
                self.assertIn(
                    tools.fingerprint(tools._select(r1, "tgsgapcloser")),
                    tools.equivalent_tool_runtime_sha256s(prefix, rt, "tgsgapcloser"),
                )


@unittest.skipUnless(shutil.which("samtools"), "real indexing required")
class PerToolEndToEndReuseTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(mock.patch(
            "refinement_native_checkpoint._run_native",
            side_effect=lambda *args, **kwargs: (subprocess.run(*args, **kwargs).returncode, None),
        ))
        self.real_run = subprocess.run
        self.helper = native_fixture.NativeStageTests()
        self.helper.real_run = self.real_run
        self.lock_v1 = tools.load_lock()
        self.lock_v2 = deepcopy(self.lock_v1)
        self.lock_v2["tools"]["degap"]["revision"] = "b" * 40
        self.lock_v2["tools"]["degap"]["manifest_sha256"] = "c" * 64
        self.enterContext(mock.patch.object(
            checkpoints, "launch", side_effect=lambda root, invocation, *args: (invocation.command, None)
        ))
        self.enterContext(mock.patch.object(native, "materialize_native_driver", return_value=None))

    def _producer(self, tool, calls):
        def run(command, **kwargs):
            if Path(command[0]).name != "samtools":
                calls.append(command)
            return self.helper.fake(tool, command, **kwargs)
        return run

    def _degap_producer(self, calls):
        def run(command, **kwargs):
            if Path(command[0]).name in ("samtools", "seqkit", "minimap2"):
                return self.real_run(command, **kwargs)
            calls.append(command)
            output = Path(command[command.index("--output") + 1])
            folder = output / "03.gap_filling"
            folder.mkdir(parents=True)
            candidate = output / "candidate.fa"
            candidate.write_text(">candidate\nAAAAGTCCCC\n")
            row = {"chromosome": "chr1", "gap_id": 1, "gap_start": 5, "gap_end": 24, "gap_len": 20,
                   "left_flank_len": 4, "right_flank_len": 4, "replace_start": 1, "replace_end": 28,
                   "replace_len": 28, "filled": True, "final_sequence_file": str(candidate)}
            (folder / "gap_filling_results.json").write_text(json.dumps({"gaps": [row]}))
            final = output / "04.genome_integration/genome.filled.fasta"
            final.parent.mkdir()
            final.write_text(">chr1\nAAAAGTCCCC\n")
            config = {"jobs": [{"job_name": "chr1.left", "job_dir": str(folder / "chr1.left"), "chromosome": "chr1", "gap_id": 1, "direction": "left"}]}
            (folder / "job_manager_config.json").write_text(json.dumps(config))
            result = {"total_jobs": 1, "completed": 1, "failed": 0, "skipped": 0,
                      "skipped_jobs": [], "completed_jobs": [{"job_name": "chr1.left", "status": "success", "exit_code": 0}],
                      "failed_jobs": []}
            (output / "autogapfiller_summary.json").write_text(json.dumps({"steps": {"step3": {"result": result}}}))
            return subprocess.CompletedProcess(command, 0)
        return run

    def test_e2e_degap_lock_bump_reuses_native_checkpoints_and_cache_for_unchanged_tools(self):
        for tool in ("tgsgapcloser", "quartet", "lrgapcloser"):
            with self.subTest(tool=tool), tempfile.TemporaryDirectory() as tmp:
                base = Path(tmp)
                prefix = base / "env"
                root = base / "workspace"
                _prepare_fake_prefix(prefix, self.lock_v1)
                r1 = _build_full_receipt(self.lock_v1)
                r2 = _build_full_receipt(self.lock_v2)

                with mock.patch.object(tools, "install_source"):
                    with mock.patch.object(tools, "collect_receipt", return_value=r1):
                        tools.install_runtime(prefix, self.lock_v1)

                groups, _, _ = native_fixture.workspace(root)
                calls = []
                env_patch = {"PATH": str(prefix / "bin") + os.pathsep + os.environ.get("PATH", ""), "CGAT_STRICT_VERIFY": "0"}
                with (
                    mock.patch.dict(os.environ, env_patch),
                    mock.patch.object(sys, "prefix", str(prefix)),
                    mock.patch.object(native.subprocess, "run", side_effect=self._producer(tool, calls)),
                ):
                    # Run 1 under lock_v1
                    with (
                        mock.patch.object(native, "load_lock", return_value=self.lock_v1),
                        mock.patch.object(cache, "load_lock", return_value=self.lock_v1),
                    ):
                        first = native.stage_refinement(root, tool, groups, 2, run_id="1" * 32)
                    self.assertEqual(len(calls), 1)
                    old_rt_sha = first["provenance"]["execution"]["recipe"]["runtime_sha256"]
                    self.assertEqual(old_rt_sha, tools.fingerprint(tools._select(r1, tool)))

                    # Upgrade ONLY degap in lock_v2 and install_runtime (archives lock_v1 receipt)
                    with mock.patch.object(tools, "install_source"), mock.patch.object(tools, "collect_receipt", return_value=r2):
                        tools.install_runtime(prefix, self.lock_v2)

                    with (
                        mock.patch.object(native, "load_lock", return_value=self.lock_v2),
                        mock.patch.object(cache, "load_lock", return_value=self.lock_v2),
                    ):
                        # 1. With unchanged adapter sources, publication cache hits directly!
                        pub_hit = cache.find_completed(root, tool, groups)
                        self.assertIsNotNone(pub_hit)
                        self.assertEqual(pub_hit["run_id"], "1" * 32)

                        # 2. When adapter/admission changes AND validator_revision changes:
                        #    - publication cache misses (triggering admission re-evaluation)
                        #    - stage_refinement REUSES sealed native_complete.json via equivalent runtime
                        #    - capture() re-validates sealed artifacts cleanly
                        #    - new admission + report succeed cleanly with NEW runtime_sha256!
                        real_cache_digest = cache.digest
                        admission_adapter = Path(cache.__file__).with_name("refinement_native_trace.py")
                        with mock.patch.object(
                            cache, "digest",
                            side_effect=lambda p: "f" * 64 if Path(p) == admission_adapter else real_cache_digest(p),
                        ):
                            self.assertIsNone(cache.find_completed(root, tool, groups))

                        real_cp_digest = checkpoints.digest
                        cp_file = Path(checkpoints.__file__)
                        with mock.patch.object(
                            checkpoints, "digest",
                            side_effect=lambda p: "e" * 64 if Path(p) == cp_file else real_cp_digest(p),
                        ):
                            second = native.stage_refinement(root, tool, groups, 4, run_id="2" * 32)

                    self.assertEqual(len(calls), 1, f"{tool} must NOT re-execute native binary")
                    exec2 = second["provenance"]["execution"]
                    self.assertTrue(exec2["native_reused"])
                    self.assertFalse(exec2["native_executed"])
                    self.assertEqual(exec2["native_origin"]["run_id"], "1" * 32)
                    self.assertNotEqual(exec2["native_origin"]["validator_revision"], exec2["native_origin"]["verified_by"])
                    new_rt_sha = exec2["recipe"]["runtime_sha256"]
                    self.assertEqual(new_rt_sha, tools.fingerprint(tools._select(r2, tool)))
                    self.assertNotEqual(new_rt_sha, old_rt_sha)
                    self.assertEqual((Path(second["staging"]) / "assembly.fa").read_text(), ">chr1\nAAAAGTCCCC\n")

                    # Downstream report rendering validates origin receipt & recipe cleanly
                    report = build_tool_report(root, second)
                    self.assertTrue(Path(report["report"]).is_file())

                    # Subsequent publication cache lookup hits run 2 cleanly under lock_v2
                    with mock.patch.object(cache, "load_lock", return_value=self.lock_v2):
                        cached_v2 = cache.validate_candidate(
                            root, tool, groups, Path(second["staging"]),
                            tools.validate_runtime(prefix, self.lock_v2, tool=tool), self.lock_v2,
                        )
                    self.assertIsNotNone(cached_v2)
                    self.assertEqual(cached_v2["run_id"], "2" * 32)

    def test_find_completed_rejects_inconsistent_native_recipe_runtime_or_tampered_native_key(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            prefix = base / "env"
            root = base / "workspace"
            _prepare_fake_prefix(prefix, self.lock_v1)
            r1 = _build_full_receipt(self.lock_v1)
            r2 = _build_full_receipt(self.lock_v2)
            with mock.patch.object(tools, "install_source"):
                with mock.patch.object(tools, "collect_receipt", return_value=r1):
                    tools.install_runtime(prefix, self.lock_v1)
                with mock.patch.object(tools, "collect_receipt", return_value=r2):
                    tools.install_runtime(prefix, self.lock_v2)

            groups, _, _ = native_fixture.workspace(root)
            calls = []
            env_patch = {"PATH": str(prefix / "bin") + os.pathsep + os.environ.get("PATH", ""), "CGAT_STRICT_VERIFY": "0"}
            with (
                mock.patch.dict(os.environ, env_patch),
                mock.patch.object(sys, "prefix", str(prefix)),
                mock.patch.object(native.subprocess, "run", side_effect=self._producer("tgsgapcloser", calls)),
            ):
                # Run 1 under lock_v1 (temporarily set live receipt to r1)
                with mock.patch.object(tools, "install_source"), mock.patch.object(tools, "collect_receipt", return_value=r1):
                    tools.install_runtime(prefix, self.lock_v1)
                with mock.patch.object(native, "load_lock", return_value=self.lock_v1):
                    native.stage_refinement(root, "tgsgapcloser", groups, 2, run_id="3" * 32)

                # Switch to lock_v2
                with mock.patch.object(tools, "install_source"), mock.patch.object(tools, "collect_receipt", return_value=r2):
                    tools.install_runtime(prefix, self.lock_v2)

                # Tamper native_complete.json so native_recipe.runtime_sha256 disagrees with binding.runtime_sha256
                # (even with re-signed native_key and payload_sha256!)
                receipt_path = root / "04_refinement" / TOOL_DIRECTORIES["tgsgapcloser"] / "02_jobs" / ("3" * 32) / checkpoints.NAME
                payload = json.loads(receipt_path.read_text())
                payload.pop("payload_sha256")
                payload["binding"]["native_recipe"]["runtime_sha256"] = tools.fingerprint(tools._select(r2, "tgsgapcloser"))
                payload["native_key"] = tools.fingerprint(payload["binding"])
                payload["payload_sha256"] = tools.fingerprint(payload)
                receipt_path.write_text(json.dumps(payload))

                with mock.patch.object(native, "load_lock", return_value=self.lock_v2):
                    second = native.stage_refinement(root, "tgsgapcloser", groups, 2, run_id="4" * 32)
                self.assertEqual(len(calls), 2)
                self.assertFalse(second["provenance"]["execution"]["native_reused"])

                # Tamper native_key so it disagrees with fingerprint(binding) (even with valid payload_sha256)
                receipt_path2 = root / "04_refinement" / TOOL_DIRECTORIES["tgsgapcloser"] / "02_jobs" / ("4" * 32) / checkpoints.NAME
                payload2 = json.loads(receipt_path2.read_text())
                payload2.pop("payload_sha256")
                payload2["native_key"] = "0" * 64
                payload2["payload_sha256"] = tools.fingerprint(payload2)
                receipt_path2.write_text(json.dumps(payload2))
                with mock.patch.object(native, "load_lock", return_value=self.lock_v2):
                    third = native.stage_refinement(root, "tgsgapcloser", groups, 2, run_id="5" * 32)
                self.assertEqual(len(calls), 3)
                self.assertFalse(third["provenance"]["execution"]["native_reused"])

    def test_find_completed_prefers_exact_runtime_over_equivalent_legacy_receipt(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            prefix = base / "env"
            root = base / "workspace"
            _prepare_fake_prefix(prefix, self.lock_v1)
            r1 = _build_full_receipt(self.lock_v1)
            r2 = _build_full_receipt(self.lock_v2)
            groups, _, _ = native_fixture.workspace(root)
            calls = []
            env_patch = {"PATH": str(prefix / "bin") + os.pathsep + os.environ.get("PATH", ""), "CGAT_STRICT_VERIFY": "0"}
            with (
                mock.patch.dict(os.environ, env_patch),
                mock.patch.object(sys, "prefix", str(prefix)),
                mock.patch.object(native.subprocess, "run", side_effect=self._producer("tgsgapcloser", calls)),
            ):
                # Legacy run has lexicographically earlier run_id ("0"*32)
                with mock.patch.object(tools, "install_source"), mock.patch.object(tools, "collect_receipt", return_value=r1):
                    tools.install_runtime(prefix, self.lock_v1)
                with mock.patch.object(native, "load_lock", return_value=self.lock_v1):
                    native.stage_refinement(root, "tgsgapcloser", groups, 2, run_id="0" * 32)

                # Upgrade to lock_v2 and create a fresh exact-runtime checkpoint ("f"*32) by bypassing reuse once
                with mock.patch.object(tools, "install_source"), mock.patch.object(tools, "collect_receipt", return_value=r2):
                    tools.install_runtime(prefix, self.lock_v2)
                with (
                    mock.patch.object(native, "load_lock", return_value=self.lock_v2),
                    mock.patch.object(native, "equivalent_tool_runtime_sha256s", return_value=frozenset()),
                ):
                    native.stage_refinement(root, "tgsgapcloser", groups, 2, run_id="f" * 32)
                self.assertEqual(len(calls), 2)

                # Now with both "0"*32 (legacy equivalent) and "f"*32 (exact current) present,
                # exact match ("f"*32) MUST be chosen over lexicographically earlier legacy ("0"*32).
                with mock.patch.object(native, "load_lock", return_value=self.lock_v2):
                    reused = native.stage_refinement(root, "tgsgapcloser", groups, 2, run_id="7" * 32)
                self.assertEqual(len(calls), 2)
                self.assertTrue(reused["provenance"]["execution"]["native_reused"])
                self.assertEqual(reused["provenance"]["execution"]["native_origin"]["run_id"], "f" * 32)

    def test_degap_upgrade_misses_native_checkpoint_and_must_rerun(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            prefix = base / "env"
            root = base / "workspace"
            _prepare_fake_prefix(prefix, self.lock_v1)
            r1 = _build_full_receipt(self.lock_v1)
            r2 = _build_full_receipt(self.lock_v2)

            with mock.patch.object(tools, "install_source"):
                with mock.patch.object(tools, "collect_receipt", return_value=r1):
                    tools.install_runtime(prefix, self.lock_v1)

            groups, _, _ = degap_fixture.DegapRefinedPublicationTests().make_workspace(root)
            calls = []
            env_patch = {"PATH": str(prefix / "bin") + os.pathsep + os.environ.get("PATH", ""), "CGAT_STRICT_VERIFY": "0"}
            with (
                mock.patch.dict(os.environ, env_patch),
                mock.patch.object(sys, "prefix", str(prefix)),
                mock.patch.object(degap, "check_environment"),
                mock.patch.object(degap, "prepare_native_reads", return_value={"conversions": {}}),
                mock.patch.object(degap, "unused_bridge_pool", return_value=None),
                mock.patch.object(degap.subprocess, "run", side_effect=self._degap_producer(calls)),
            ):
                with mock.patch.object(degap, "load_lock", return_value=self.lock_v1):
                    first = degap.stage_degap(root, groups, 2, run_id="a" * 32)
                self.assertEqual(len(calls), 1)
                self.assertFalse(first["provenance"]["execution"]["native_reused"])

                # Upgrade degap in lock_v2
                with mock.patch.object(tools, "install_source"), mock.patch.object(tools, "collect_receipt", return_value=r2):
                    tools.install_runtime(prefix, self.lock_v2)

                with (
                    mock.patch.object(degap, "load_lock", return_value=self.lock_v2),
                    mock.patch.object(cache, "load_lock", return_value=self.lock_v2),
                ):
                    self.assertIsNone(cache.find_completed(root, "degap", groups))
                    second = degap.stage_degap(root, groups, 2, run_id="b" * 32)
                self.assertEqual(len(calls), 2, "upgraded degap MUST re-run")
                self.assertFalse(second["provenance"]["execution"]["native_reused"])


if __name__ == "__main__":
    unittest.main()
