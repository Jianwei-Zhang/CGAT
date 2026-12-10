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
                backup_r1 = receipts_dir / f"{r1['lock_sha256']}-{tools.fingerprint(tools._normalized(r1))[:16]}.json"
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

    def test_version_only_conda_rebuild_under_same_lock_archives_without_collision(self):
        with tempfile.TemporaryDirectory() as tmp:
            prefix = Path(tmp) / "env"
            _prepare_fake_prefix(prefix, self.lock_v1)
            r1_build_a = _build_full_receipt(self.lock_v1)
            r1_build_b = deepcopy(r1_build_a)
            r1_build_b["dependencies"]["samtools"]["build"] = "h0_rebuilt"
            r1_build_b["dependencies"]["samtools"]["files_sha256"]["bin/samtools"] = "7" * 64
            r2 = deepcopy(_build_full_receipt(self.lock_v2))
            r2["dependencies"]["samtools"] = deepcopy(r1_build_b["dependencies"]["samtools"])

            with mock.patch.object(tools, "install_source"):
                with mock.patch.object(tools, "collect_receipt", return_value=r1_build_a):
                    tools.install_runtime(prefix, self.lock_v1)
                with mock.patch.object(tools, "collect_receipt", return_value=r1_build_b):
                    tools.install_runtime(prefix, self.lock_v1)
                # Upgrading to lock_v2 after a version-only rebuild under lock_v1 must NOT fail.
                with mock.patch.object(tools, "collect_receipt", return_value=r2):
                    tools.install_runtime(prefix, self.lock_v2)

            receipts_dir = prefix / tools.RECEIPTS_DIR
            archived = sorted(p.name for p in receipts_dir.glob("*.json"))
            self.assertEqual(len(archived), 2)
            with mock.patch.dict(os.environ, PATH=str(prefix / "bin"), CGAT_STRICT_VERIFY="0"):
                rt = tools.validate_runtime(prefix, self.lock_v2, tool="tgsgapcloser")
                equiv = tools.equivalent_tool_runtime_sha256s(prefix, rt, "tgsgapcloser")
                self.assertIn(tools.fingerprint(tools._select(r1_build_b, "tgsgapcloser")), equiv)
                self.assertNotIn(tools.fingerprint(tools._select(r1_build_a, "tgsgapcloser")), equiv)

            # Pre-existing legacy <lock_sha256>.json archive filenames also remain readable.
            legacy_file = receipts_dir / f"{r1_build_a['lock_sha256']}.json"
            legacy_file.write_text(json.dumps(r1_build_b))
            for name in archived:
                (receipts_dir / name).unlink()
            with mock.patch.dict(os.environ, PATH=str(prefix / "bin"), CGAT_STRICT_VERIFY="0"):
                rt = tools.validate_runtime(prefix, self.lock_v2, tool="tgsgapcloser")
                self.assertIn(
                    tools.fingerprint(tools._select(r1_build_b, "tgsgapcloser")),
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

                        # 2. When refinement_admission.py changes AND validator_revision changes:
                        #    - publication cache misses (triggering admission re-evaluation)
                        #    - stage_refinement REUSES sealed native_complete.json via equivalent runtime
                        #    - capture() re-validates sealed artifacts cleanly
                        #    - new admission + report succeed cleanly with NEW runtime_sha256!
                        self.assertIn("refinement_admission.py", native.ADAPTER_FILES)
                        self.assertIn("refinement_presets.py", native.ADAPTER_FILES)
                        self.assertIn("refinement_read_subtraction.py", native.ADAPTER_FILES)
                        real_cache_digest = cache.digest
                        admission_adapter = Path(cache.__file__).with_name("refinement_admission.py")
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

    def test_cache_invalidates_when_locked_tool_parameters_or_driver_patch_change(self):
        # 1. tgsgapcloser parameter edit in lock -> cache MUST miss even though binaries are unchanged
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            prefix = base / "env"
            root = base / "workspace"
            _prepare_fake_prefix(prefix, self.lock_v1)
            r1 = _build_full_receipt(self.lock_v1)
            lock_tgs_param = deepcopy(self.lock_v1)
            lock_tgs_param["tools"]["tgsgapcloser"]["parameters"]["hifi"]["minimap"] = "-x asm20 -I 4G"
            r_tgs_param = _build_full_receipt(lock_tgs_param)
            with mock.patch.object(tools, "install_source"), mock.patch.object(tools, "collect_receipt", return_value=r1):
                tools.install_runtime(prefix, self.lock_v1)
            groups, _, _ = native_fixture.workspace(root)
            calls = []
            env_patch = {"PATH": str(prefix / "bin") + os.pathsep + os.environ.get("PATH", ""), "CGAT_STRICT_VERIFY": "0"}
            with (
                mock.patch.dict(os.environ, env_patch),
                mock.patch.object(sys, "prefix", str(prefix)),
                mock.patch.object(native.subprocess, "run", side_effect=self._producer("tgsgapcloser", calls)),
            ):
                with mock.patch.object(native, "load_lock", return_value=self.lock_v1):
                    staged = native.stage_refinement(root, "tgsgapcloser", groups, 2, run_id="1" * 32)
                with mock.patch.object(tools, "install_source"), mock.patch.object(tools, "collect_receipt", return_value=r_tgs_param):
                    tools.install_runtime(prefix, lock_tgs_param)
                with mock.patch.object(cache, "load_lock", return_value=lock_tgs_param):
                    self.assertIsNone(cache.find_completed(root, "tgsgapcloser", groups))

        # 2. lrgapcloser driver_patch edit in lock -> cache MUST miss
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            prefix = base / "env"
            root = base / "workspace"
            _prepare_fake_prefix(prefix, self.lock_v1)
            r1 = _build_full_receipt(self.lock_v1)
            lock_lr_patch = deepcopy(self.lock_v1)
            lock_lr_patch["tools"]["lrgapcloser"]["driver_patch"]["id"] = "cgat-lr-helper-directory-v2"
            r_lr_patch = _build_full_receipt(lock_lr_patch)
            with mock.patch.object(tools, "install_source"), mock.patch.object(tools, "collect_receipt", return_value=r1):
                tools.install_runtime(prefix, self.lock_v1)
            groups, _, _ = native_fixture.workspace(root)
            calls = []
            env_patch = {"PATH": str(prefix / "bin") + os.pathsep + os.environ.get("PATH", ""), "CGAT_STRICT_VERIFY": "0"}
            with (
                mock.patch.dict(os.environ, env_patch),
                mock.patch.object(sys, "prefix", str(prefix)),
                mock.patch.object(native.subprocess, "run", side_effect=self._producer("lrgapcloser", calls)),
            ):
                with mock.patch.object(native, "load_lock", return_value=self.lock_v1):
                    native.stage_refinement(root, "lrgapcloser", groups, 2, run_id="2" * 32)
                with mock.patch.object(tools, "install_source"), mock.patch.object(tools, "collect_receipt", return_value=r_lr_patch):
                    tools.install_runtime(prefix, lock_lr_patch)
                with mock.patch.object(cache, "load_lock", return_value=lock_lr_patch):
                    self.assertIsNone(cache.find_completed(root, "lrgapcloser", groups))

        # 3. degap lock parameters edit -> cache MUST miss
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            prefix = base / "env"
            root = base / "workspace"
            _prepare_fake_prefix(prefix, self.lock_v1)
            r1 = _build_full_receipt(self.lock_v1)
            lock_degap_param = deepcopy(self.lock_v1)
            lock_degap_param["tools"]["degap"]["parameters"]["max_flank_replacement_bp"] = 4000
            r_degap_param = _build_full_receipt(lock_degap_param)
            with mock.patch.object(tools, "install_source"), mock.patch.object(tools, "collect_receipt", return_value=r1):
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
                    staged = degap.stage_degap(root, groups, 2, run_id="3" * 32)
                self.assertEqual(
                    staged["provenance"]["execution"]["recipe"]["lock_parameters"],
                    self.lock_v1["tools"]["degap"]["parameters"],
                )
                with mock.patch.object(tools, "install_source"), mock.patch.object(tools, "collect_receipt", return_value=r_degap_param):
                    tools.install_runtime(prefix, lock_degap_param)
                with mock.patch.object(cache, "load_lock", return_value=lock_degap_param):
                    self.assertIsNone(cache.find_completed(root, "degap", groups))

    def test_validate_candidate_respects_runtime_prefix_without_patching_sys_prefix(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            custom_prefix = base / "custom_env"
            root = base / "workspace"
            _prepare_fake_prefix(custom_prefix, self.lock_v1)
            r1 = _build_full_receipt(self.lock_v1)
            r2 = _build_full_receipt(self.lock_v2)

            with mock.patch.object(tools, "install_source"), mock.patch.object(tools, "collect_receipt", return_value=r1):
                tools.install_runtime(custom_prefix, self.lock_v1)

            groups, _, _ = native_fixture.workspace(root)
            calls = []
            env_patch = {"PATH": str(custom_prefix / "bin") + os.pathsep + os.environ.get("PATH", ""), "CGAT_STRICT_VERIFY": "0"}
            with (
                mock.patch.dict(os.environ, env_patch),
                mock.patch.object(native.subprocess, "run", side_effect=self._producer("tgsgapcloser", calls)),
                mock.patch.object(native, "load_lock", return_value=self.lock_v1),
                mock.patch.object(native, "validate_runtime", side_effect=lambda **kw: tools.validate_runtime(prefix=custom_prefix, **kw)),
            ):
                staged = native.stage_refinement(root, "tgsgapcloser", groups, 2, run_id="1" * 32)

            with mock.patch.object(tools, "install_source"), mock.patch.object(tools, "collect_receipt", return_value=r2):
                tools.install_runtime(custom_prefix, self.lock_v2)

            # Without patching sys.prefix, validate_candidate uses runtime._prefix (both fast and strict modes) and explicit prefix=
            for strict_flag in ("0", "1"):
                with self.subTest(strict=strict_flag), mock.patch.dict(
                    os.environ, {"PATH": str(custom_prefix / "bin") + os.pathsep + os.environ.get("PATH", ""), "CGAT_STRICT_VERIFY": strict_flag}
                ):
                    with mock.patch.object(tools, "collect_receipt", return_value=tools._select(r2, "tgsgapcloser")):
                        rt = tools.validate_runtime(prefix=custom_prefix, lock=self.lock_v2, tool="tgsgapcloser")
                    self.assertEqual(getattr(rt, "_prefix", None), custom_prefix.resolve())
                    hit = cache.validate_candidate(root, "tgsgapcloser", groups, Path(staged["staging"]), rt, self.lock_v2)
                    self.assertIsNotNone(hit)
                    self.assertEqual(hit["run_id"], "1" * 32)

            # Plain dict runtime with explicit prefix= also works without patching sys.prefix
            hit_explicit = cache.validate_candidate(
                root, "tgsgapcloser", groups, Path(staged["staging"]),
                tools._select(r2, "tgsgapcloser"), self.lock_v2, prefix=custom_prefix,
            )
            self.assertIsNotNone(hit_explicit)
            self.assertEqual(hit_explicit["run_id"], "1" * 32)

    def test_large_windowed_baseline_reuses_native_checkpoint_in_nonstrict_mode(self):
        from runtime_verification import FAST_STAT_MIN_BYTES
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            prefix = base / "env"
            root = base / "workspace"
            _prepare_fake_prefix(prefix, self.lock_v1)
            r1 = _build_full_receipt(self.lock_v1)
            r2 = _build_full_receipt(self.lock_v2)
            with mock.patch.object(tools, "install_source"), mock.patch.object(tools, "collect_receipt", return_value=r1):
                tools.install_runtime(prefix, self.lock_v1)

            # Build a workspace whose windowed baseline.fa exceeds FAST_STAT_MIN_BYTES (1 MiB)
            left_flank = "ACGT" * 135_000   # 540,000 bp
            right_flank = "TGCA" * 135_000  # 540,000 bp
            gap_n = "N" * 100
            chr1_seq = left_flank + gap_n + right_flank
            self.assertGreater(len(chr1_seq), FAST_STAT_MIN_BYTES)
            groups, _, _ = native_fixture.workspace(root)
            layout = native.WorkspaceLayout.detect(root)
            orig_fa = layout.path("data/datasets/original.fa")
            q3_fa = layout.path("grt/q/q3.fa")
            orig_fa.write_text(f">original\n{chr1_seq}\n")
            q3_fa.write_text(f">chr1\n{chr1_seq}\n")
            fp_path = layout.path("metadata/grt_final_path.json")
            fp_val = json.loads(fp_path.read_text())
            fp_val["chromosomes"][0].update(
                q4_length=len(chr1_seq),
                q4_sha256=hashlib.sha256(chr1_seq.encode()).hexdigest(),
            )
            fp_val["chromosomes"][0]["segments"][0]["length"] = len(chr1_seq)
            fp_val["chromosomes"][0]["segments"][0]["source"]["end"] = len(chr1_seq)
            fp_path.write_text(json.dumps(fp_val))

            # Build a window plan that produces a >= 1 MiB windowed baseline.fa
            window_plan = {
                "schema": "cgat.tgs-gap-windows",
                "schema_version": 1,
                "flank_bp": 540_000,
                "skipped_chromosomes": [],
                "windows": [{
                    "window_id": 1,
                    "native_name": "cgat_tgs_w000001",
                    "chromosome": "chr1",
                    "start": 0,
                    "end": len(chr1_seq),
                    "length": len(chr1_seq),
                    "gap_ids": ["chr1:gap:1"],
                }],
            }
            calls = []
            def fake_tgs_windowed(command, **kwargs):
                if Path(command[0]).name == "samtools":
                    return self.real_run(command, **kwargs)
                calls.append(command)
                out = Path(command[command.index("--output") + 1]).parent
                filled_seq = left_flank + "GGTTCCAA" + right_flank
                (out / "tgs.scaff_seqs").write_text(f">cgat_tgs_w000001\n{filled_seq}\n")
                (out / "tgs.name_map").write_text("1\tcgat_tgs_w000001\n")
                first = f"1\t+\t100\t{len(left_flank)}\t1\t1\t1\n"
                second = f"2\t+\t0\t{len(right_flank)}\t{len(left_flank) + 101}\t2\t1\n"
                (out / "tgs.orignial_scaff_infos").write_text(">scaffold 1\n" + first + second)
                (out / "tgs.updated_scaff_infos").write_text(
                    f">scaffold 1\n1\t+\t8\t{len(left_flank)}\t1\t1\t1\tONT_FILL=GGTTCCAA\n" + second
                )
                (out / "tgs.gap_fill_detail").write_text(
                    f">cgat_tgs_w000001\n"
                    f"1\t{len(left_flank)}\tS\t1\t{len(left_flank)}\n"
                    f"{len(left_flank) + 1}\t{len(left_flank) + 8}\tF\n"
                    f"{len(left_flank) + 9}\t{len(filled_seq)}\tS\t{len(left_flank) + 101}\t{len(chr1_seq)}\n"
                )
                return subprocess.CompletedProcess(command, 0)

            env_patch = {
                "PATH": str(prefix / "bin") + os.pathsep + os.environ.get("PATH", ""),
                "CGAT_STRICT_VERIFY": "0",
                "CGAT_DEGAP_READ_SUBTRACTION": "off",
            }
            with (
                mock.patch.dict(os.environ, env_patch),
                mock.patch.object(sys, "prefix", str(prefix)),
                mock.patch.object(native, "plan_tgs_windows", return_value=window_plan),
                mock.patch.object(native.subprocess, "run", side_effect=fake_tgs_windowed),
            ):
                with mock.patch.object(native, "load_lock", return_value=self.lock_v1):
                    first = native.stage_refinement(root, "tgsgapcloser", groups, 2, run_id="1" * 32)
                wfa = root / "04_refinement/02_tgsgapcloser/01_inputs" / ("1" * 32) / "baseline.fa"
                self.assertGreaterEqual(wfa.stat().st_size, FAST_STAT_MIN_BYTES)

                with mock.patch.object(tools, "install_source"), mock.patch.object(tools, "collect_receipt", return_value=r2):
                    tools.install_runtime(prefix, self.lock_v2)

                with mock.patch.object(native, "load_lock", return_value=self.lock_v2):
                    second = native.stage_refinement(root, "tgsgapcloser", groups, 2, run_id="2" * 32)
            self.assertEqual(len(calls), 1, ">= 1 MiB windowed baseline MUST reuse native_complete.json under CGAT_STRICT_VERIFY=0")
            self.assertTrue(second["provenance"]["execution"]["native_reused"])
            self.assertEqual(second["provenance"]["execution"]["native_origin"]["run_id"], "1" * 32)

    def test_lr_window_prefilter_reuses_native_checkpoint_for_new_and_legacy_180_checkpoints(self):
        from runtime_verification import FAST_STAT_MIN_BYTES, fast_digest
        # Verify BOTH (a) new attempt-neutral exact-SHA prefilter (reused & fresh) and
        # (b) simulated legacy 34b1c5bf 180 checkpoint (>= 1 MiB prefiltered reads, per-attempt output_fasta, stat-v1 output_sha256).
        for legacy_34b1c5bf in (False, True):
            with self.subTest(legacy_34b1c5bf=legacy_34b1c5bf), tempfile.TemporaryDirectory() as tmp:
                base = Path(tmp)
                prefix = base / "env"
                root = base / "workspace"
                _prepare_fake_prefix(prefix, self.lock_v1)
                r1 = _build_full_receipt(self.lock_v1)
                r2 = _build_full_receipt(self.lock_v2)
                with mock.patch.object(tools, "install_source"), mock.patch.object(tools, "collect_receipt", return_value=r1):
                    tools.install_runtime(prefix, self.lock_v1)

                groups, _, _ = native_fixture.workspace(root)
                # Build >= 1 MiB kept read + 2 decoy reads so kept ratio = 1/3 <= 0.65 and prefiltered FASTA >= 1 MiB
                big_kept_seq = "AAAAGTCCCC" + ("ACGT" * 270_000)  # ~1.08 MiB
                decoy_seq = "TTTTTTTTTT" * 100
                reads_fa = Path(groups["hifi"][0]).with_suffix(".fa")
                reads_fa.write_text(
                    f">r_kept\n{big_kept_seq}\n"
                    f">r_decoy1\n{decoy_seq}\n"
                    f">r_decoy2\n{decoy_seq}\n"
                )
                groups = {"hifi": [str(reads_fa)], "ont": []}

                fake_mm = base / "fake_minimap2"
                fake_mm.write_text(
                    "#!/bin/bash\n"
                    'src="${@: -1}"\n'
                    'rid=$(head -n 1 "$src" | sed "s/^>//; s/[[:space:]].*//")\n'
                    f"printf '%s\\t{len(big_kept_seq)}\\t0\\t2000\\t+\\tcgat_lr_w000001\\t108\\t0\\t108\\t1900\\t2000\\t60\\n' \"$rid\"\n"
                )
                fake_mm.chmod(0o755)

                window_plan = {
                    "schema": "cgat.lr-gap-windows",
                    "schema_version": 1,
                    "flank_bp": 4,
                    "skipped_chromosomes": [],
                    "windows": [{
                        "window_id": 1,
                        "native_name": "cgat_lr_w000001",
                        "chromosome": "chr1",
                        "start": 0,
                        "end": 108,
                        "length": 108,
                        "gap_ids": ["chr1:gap:1"],
                    }],
                }
                lr_calls = []
                def fake_lr_windowed(command, **kwargs):
                    if Path(command[0]).name == "samtools":
                        return self.real_run(command, **kwargs)
                    lr_calls.append(command)
                    out = Path(command[command.index("-o", 5) + 1])
                    it = out / "iteration-1"
                    (it / "tmp").mkdir(parents=True)
                    (it / "gapclosed.fasta").write_text(">cgat_lr_w000001\nAAAAGTCCCC\n")
                    (it / "tmp/info_filter2").write_text(
                        "cgat_lr_w000001(:5-104\tLR1(:4-7(:+\tcgat_lr_w000001(:4-105\n"
                    )
                    return subprocess.CompletedProcess(command, 0)

                env_patch = {
                    "PATH": str(prefix / "bin") + os.pathsep + os.environ.get("PATH", ""),
                    "CGAT_STRICT_VERIFY": "0",
                    "CGAT_LR_WINDOW_READ_PREFILTER": "1",
                    "CGAT_LR_WINDOW_PREFILTER_MIN_BYTES": "0",
                }
                with (
                    mock.patch.dict(os.environ, env_patch),
                    mock.patch.object(sys, "prefix", str(prefix)),
                    mock.patch.object(native, "plan_lr_windows", return_value=window_plan),
                    mock.patch.object(native, "_find_prefilter_minimap2", return_value=str(fake_mm)),
                    mock.patch.object(native.subprocess, "run", side_effect=fake_lr_windowed),
                ):
                    with mock.patch.object(native, "load_lock", return_value=self.lock_v1):
                        first = native.stage_refinement(root, "lrgapcloser", groups, 2, run_id="1" * 32)
                    self.assertEqual(len(lr_calls), 1)
                    r1_in = root / "04_refinement/04_lrgapcloser/01_inputs" / ("1" * 32)
                    r1_pref_fa = r1_in / "lr_prefiltered_reads.fa"
                    r1_pref_fai = r1_in / "lr_prefiltered_reads.fa.fai"
                    r1_pref_json = r1_in / "lr_window_prefilter.json"
                    self.assertGreaterEqual(r1_pref_fa.stat().st_size, FAST_STAT_MIN_BYTES)

                    # Verify new-format on-disk receipt is attempt-neutral with exact SHA-256
                    on_disk = json.loads(r1_pref_json.read_text())
                    self.assertEqual(on_disk["output_fasta"], "@01_inputs/lr_prefiltered_reads.fa")
                    self.assertEqual(on_disk["output_sha256"], native.digest(r1_pref_fa))
                    self.assertEqual(on_disk["output_fai_sha256"], native.digest(r1_pref_fai))

                    if legacy_34b1c5bf:
                        # Rewrite R1's lr_window_prefilter.json and native_complete.json into exact 34b1c5bf legacy format
                        legacy_meta = dict(on_disk)
                        legacy_meta.pop("output_fai_sha256", None)
                        legacy_meta["output_fasta"] = str(r1_pref_fa)
                        legacy_meta["output_sha256"] = fast_digest(r1_pref_fa)
                        r1_pref_json.write_text(json.dumps(legacy_meta, sort_keys=True, indent=2) + "\n")
                        cp_path = root / "04_refinement/04_lrgapcloser/02_jobs" / ("1" * 32) / checkpoints.NAME
                        cp = json.loads(cp_path.read_text())
                        cp.pop("payload_sha256")
                        legacy_fa_fast = fast_digest(r1_pref_fa)
                        legacy_fai_fast = fast_digest(r1_pref_fai)
                        legacy_receipt_sha = native.digest(r1_pref_json)
                        cp["input_dependencies"][str(r1_pref_fa)] = legacy_fa_fast
                        cp["input_dependencies"][str(r1_pref_fai)] = legacy_fai_fast
                        cp["input_dependencies"][str(r1_pref_json)] = legacy_receipt_sha
                        cp["binding"]["native_inputs"]["@01_inputs/lr_prefiltered_reads.fa"] = legacy_fa_fast
                        cp["binding"]["native_inputs"]["@01_inputs/lr_prefiltered_reads.fa.fai"] = legacy_fai_fast
                        cp["binding"]["native_inputs"]["@01_inputs/lr_window_prefilter.json"] = legacy_receipt_sha
                        cp["native_key"] = tools.fingerprint(cp["binding"])
                        cp["payload_sha256"] = tools.fingerprint(cp)
                        cp_path.write_text(json.dumps(cp, sort_keys=True, indent=2) + "\n")

                    # Upgrade ONLY degap in lock_v2
                    with mock.patch.object(tools, "install_source"), mock.patch.object(tools, "collect_receipt", return_value=r2):
                        tools.install_runtime(prefix, self.lock_v2)

                    # Run 2 MUST skip minimap2 prefilter AND hit R1's native_complete.json!
                    with (
                        mock.patch.object(native, "load_lock", return_value=self.lock_v2),
                        mock.patch.object(native, "_find_prefilter_minimap2", side_effect=AssertionError("minimap2 prefilter must not rerun")),
                    ):
                        second = native.stage_refinement(root, "lrgapcloser", groups, 2, run_id="2" * 32)
                    self.assertEqual(len(lr_calls), 1, "lrgapcloser MUST reuse native_complete.json")
                    self.assertTrue(second["provenance"]["execution"]["native_reused"])
                    self.assertEqual(second["provenance"]["execution"]["native_origin"]["run_id"], "1" * 32)
                    self.assertEqual(
                        second["provenance"]["execution"]["recipe"]["lr_read_prefilter"]["reused_from_run_id"],
                        "1" * 32,
                    )

                    if not legacy_34b1c5bf:
                        # Even if prior prefilter reuse is bypassed and minimap2 runs fresh, attempt-neutral
                        # lr_window_prefilter.json + exact content SHA-256 STILL hits native_complete.json!
                        with (
                            mock.patch.object(native, "load_lock", return_value=self.lock_v2),
                            mock.patch.object(native, "_reuse_prior_lr_prefilter", return_value=None),
                        ):
                            third = native.stage_refinement(root, "lrgapcloser", groups, 2, run_id="3" * 32)
                        self.assertEqual(len(lr_calls), 1)
                        self.assertTrue(third["provenance"]["execution"]["native_reused"])
                        self.assertEqual(third["provenance"]["execution"]["native_origin"]["run_id"], "1" * 32)


if __name__ == "__main__":
    unittest.main()
