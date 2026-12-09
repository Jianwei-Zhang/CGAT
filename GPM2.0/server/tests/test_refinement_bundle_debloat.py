"""Regression tests proving refinement bundle/delivery debloat preserves all contracts."""
from __future__ import annotations

import gzip
import io
import json
from pathlib import Path
import shutil
import tarfile
import tempfile
import unittest
from unittest import mock

import refinement_bundle as bundle_module
import refinement_bundle_validate as validate_module
import refinement_delivery as delivery_module
from refinement_bundle import (
    BundleError,
    FINAL_FASTA,
    MANIFEST,
    build_full,
    build_light,
)
from refinement_bundle_validate import validate_payload
from refinement_delivery import _extract, build_delivery, validate_delivery
from refinement_reports import build_tool_report
from run_orchestration import sha256_file as real_digest
from runtime_verification import strict_audit
from server.tests.refinement_bundle_fixture import create


def _build_zero_edit_result(root: Path) -> tuple[dict, dict]:
    """Create a real admitted 0-edit refinement result inside an initialized workspace."""
    from post_lgz_degap import atomic_json
    from refinement_publication import prepare_publication
    from refinement_sources import FastaCatalog
    from refinement_tools import fingerprint
    from workspace_layout import TOOL_DIRECTORIES, WorkspaceLayout

    layout = WorkspaceLayout.detect(root)
    tool = "tgsgapcloser"
    code = TOOL_DIRECTORIES[tool]
    run_id = "c" * 32
    baseline = json.loads(layout.path("metadata/grt_final_path.json").read_text())
    fasta = layout.path(baseline["q4_relpath"])
    private = root / f".runtime/refinement/{code}" / run_id
    catalog = FastaCatalog(root, private / "fixture-indexes")
    catalog.load_workspace()
    jobs = layout.path(f"04_refinement/{code}/02_jobs") / run_id
    jobs.mkdir(parents=True, exist_ok=True)
    log = jobs / "native.log"
    log.write_text("Zero-edit controlled fixture.\n")
    recipe = {"name": "zero-edit-fixture", "revision": "0" * 40, "reads": []}
    execution = {
        "status": "success",
        "tool": tool,
        "run_id": run_id,
        "baseline_sha256": real_digest(fasta),
        "recipe": recipe,
        "recipe_sha256": fingerprint(recipe),
        "threads": 1,
        "native_executed": False,
        "artifacts": {log.relative_to(root).as_posix(): real_digest(log)},
    }
    staging = private / "final"
    provenance = prepare_publication(staging, baseline, fasta, catalog, [], execution, [])
    atomic_json(
        jobs / "invocation.json",
        {
            "status": "staged",
            "tool": tool,
            "run_id": run_id,
            "provenance_sha256": real_digest(staging / "provenance.json"),
        },
    )
    result = {"tool": tool, "run_id": run_id, "staging": str(staging), "provenance": provenance}
    report = build_tool_report(root, result)
    return result, report


@unittest.skipUnless(shutil.which("samtools") and shutil.which("minimap2"), "fixture requires samtools/minimap2")
class RefinementBundleDebloatTests(unittest.TestCase):
    def test_build_full_and_light_deduplicate_final_fasta_hashing_and_match_strict_manifest(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "workspace"
            result, _, _ = create(root, with_source_evidence=True)
            report = build_tool_report(root, result)

            fast_full = root / ".runtime/debloat-check/fast-full"
            fast_light = root / ".runtime/debloat-check/fast-light"
            strict_full = root / ".runtime/debloat-check/strict-full"
            strict_light = root / ".runtime/debloat-check/strict-light"

            full_calls: list[Path] = []
            light_calls: list[Path] = []

            def spy_full(path):
                p = Path(path).resolve()
                full_calls.append(p)
                return real_digest(path)

            def spy_light(path):
                p = Path(path).resolve()
                light_calls.append(p)
                return real_digest(path)

            full_stats = {}
            with mock.patch.object(bundle_module, "digest", side_effect=spy_full):
                build_full(root, result, report, fast_full, file_stats=full_stats)

            final_fasta_resolved = (fast_full / FINAL_FASTA).resolve()
            admitted_fasta_resolved = (Path(result["staging"]) / "assembly.fa").resolve()
            self.assertEqual(full_calls.count(final_fasta_resolved), 1, "FINAL_FASTA must be hashed at most once in build_full")
            self.assertEqual(full_calls.count(admitted_fasta_resolved), 1, "admitted assembly.fa must not be re-hashed at end of build_full")

            with mock.patch.object(bundle_module, "digest", side_effect=spy_light):
                build_light(fast_full, fast_light)

            self.assertEqual(light_calls.count(final_fasta_resolved), 0, "build_light must never hash FINAL_FASTA")
            self.assertFalse(
                any(p.suffix.lower() in {".fa", ".fasta", ".fna", ".fq", ".fastq"} for p in light_calls),
                f"build_light unexpectedly hashed sequence files: {light_calls}",
            )

            # Build under strict mode and confirm manifest["files"] is byte-for-byte identical.
            with strict_audit():
                build_full(root, result, report, strict_full)
                build_light(strict_full, strict_light)

            self.assertEqual(
                (fast_full / MANIFEST).read_bytes(),
                (strict_full / MANIFEST).read_bytes(),
                "full manifest.json must be byte-identical between default and strict mode",
            )
            self.assertEqual(
                (fast_light / MANIFEST).read_bytes(),
                (strict_light / MANIFEST).read_bytes(),
                "light manifest.json must be byte-identical between default and strict mode",
            )

            # Standalone validate_payload hashes FINAL_FASTA once (not twice); with known_files, 0 times.
            val_standalone_calls: list[Path] = []
            with mock.patch.object(
                validate_module,
                "digest",
                side_effect=lambda p: (val_standalone_calls.append(Path(p).resolve()), real_digest(p))[1],
            ):
                validate_payload(fast_full, full=True)
            self.assertEqual(val_standalone_calls.count(final_fasta_resolved), 1)

            val_known_calls: list[Path] = []
            with mock.patch.object(
                validate_module,
                "digest",
                side_effect=lambda p: (val_known_calls.append(Path(p).resolve()), real_digest(p))[1],
            ):
                validate_payload(fast_full, full=True, known_files=full_stats)
            self.assertEqual(val_known_calls.count(final_fasta_resolved), 0)

            # Mutating a file invalidates stat_key in known_files and still triggers BundleError.
            (fast_full / "report/report.html").write_text("tampered after build_full\n")
            with self.assertRaisesRegex(BundleError, "inventory/hash mismatch"):
                validate_payload(fast_full, full=True, known_files=full_stats)

    def test_zero_edit_build_full_copies_admitted_fasta_without_write_assembly(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "workspace"
            create(root, with_source_evidence=False)
            result, report = _build_zero_edit_result(root)

            fast_target = root / ".runtime/debloat-zero/fast-full"
            strict_target = root / ".runtime/debloat-zero/strict-full"

            calls: list[Path] = []
            with (
                mock.patch.object(bundle_module, "FAST_VERIFY_MIN_BYTES", 1),
                mock.patch.object(bundle_module, "write_assembly", side_effect=AssertionError("zero-edit build_full should copy admitted assembly.fa")),
                mock.patch.object(bundle_module, "digest", side_effect=lambda p: (calls.append(Path(p).resolve()), real_digest(p))[1]),
            ):
                build_full(root, result, report, fast_target)

            self.assertEqual(calls.count((fast_target / FINAL_FASTA).resolve()), 0)
            self.assertEqual((fast_target / FINAL_FASTA).read_bytes(), (Path(result["staging"]) / "assembly.fa").read_bytes())

            with strict_audit():
                build_full(root, result, report, strict_target)
            self.assertEqual((fast_target / MANIFEST).read_bytes(), (strict_target / MANIFEST).read_bytes())

    def test_build_light_still_catches_tampered_metadata_while_skipping_fasta_hashes(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "workspace"
            _, full, _ = create(root)

            tampered_meta = root / ".runtime/tampered-meta"
            shutil.copytree(full, tampered_meta)
            (tampered_meta / "report/report.html").write_text("tampered report html\n")
            with self.assertRaisesRegex(BundleError, "changed before light derivation"):
                build_light(tampered_meta, root / ".runtime/tampered-meta-light")

            missing_fa = root / ".runtime/missing-fa"
            shutil.copytree(full, missing_fa)
            (missing_fa / FINAL_FASTA).unlink()
            with self.assertRaises((BundleError, ValueError)):
                build_light(missing_fa, root / ".runtime/missing-fa-light")

    def test_validate_project_view_fast_path_skips_rewrite_and_strict_mode_stays_outside_tmp(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "workspace"
            result, _, _ = create(root, with_source_evidence=True, job_outputs=True, project_delivery=True, sequence="GTTTAC")
            report = build_tool_report(root, result)
            delivery = build_delivery(root, result, report)
            final = Path(result["staging"])

            # 1. Under default mode with threshold <= total_bp, skip write_assembly and assembly.fa hashing.
            digest_calls: list[Path] = []
            with (
                mock.patch.object(delivery_module, "FAST_VERIFY_MIN_BYTES", 1),
                mock.patch.object(delivery_module, "digest", side_effect=lambda p: (digest_calls.append(Path(p).resolve()), real_digest(p))[1]),
                mock.patch("refinement_path.write_assembly", side_effect=AssertionError("fast _validate_project_view must not rewrite verified.fa")),
            ):
                proof = validate_delivery(delivery, final)
            self.assertEqual(proof["validator"], "cgat.project-tool-view-and-bound-sources.v1")
            self.assertNotIn((final / "assembly.fa").resolve(), digest_calls)

            # Fast path still rejects truncated assembly.fa.
            original_assembly = (final / "assembly.fa").read_bytes()
            try:
                (final / "assembly.fa").write_bytes(original_assembly[:-2])
                with mock.patch.object(delivery_module, "FAST_VERIFY_MIN_BYTES", 1):
                    with self.assertRaisesRegex(BundleError, "no longer binds"):
                        validate_delivery(delivery, final)
            finally:
                (final / "assembly.fa").write_bytes(original_assembly)

            # Fast path still rejects mismatched .fai length for a source FASTA.
            _, source_rows = bundle_module.read_table(final / "sources.tsv")
            first_source = root / source_rows[0]["fasta_path"]
            fai_path = Path(str(first_source) + ".fai")
            had_fai = fai_path.exists()
            original_fai = fai_path.read_text() if had_fai else None
            try:
                fai_path.write_text(f"{source_rows[0]['contig']}\t999999999\t0\t60\t61\n")
                with mock.patch.object(delivery_module, "FAST_VERIFY_MIN_BYTES", 1):
                    with self.assertRaisesRegex(BundleError, "changed project tool FASTA source"):
                        validate_delivery(delivery, final)
            finally:
                if had_fai and original_fai is not None:
                    fai_path.write_text(original_fai)
                else:
                    fai_path.unlink(missing_ok=True)

            # 2. Under CGAT_STRICT_VERIFY=1, even with threshold=1, run full reconstruction
            #    AND verify scratch dir is placed under delivery.parent (not system /tmp).
            scratch_dirs: list[Path | None] = []
            real_tmpdir = tempfile.TemporaryDirectory

            def spy_tmpdir(*args, **kwargs):
                scratch_dirs.append(Path(kwargs["dir"]) if kwargs.get("dir") is not None else None)
                return real_tmpdir(*args, **kwargs)

            with (
                strict_audit(),
                mock.patch.object(delivery_module, "FAST_VERIFY_MIN_BYTES", 1),
                mock.patch("refinement_path.write_assembly", wraps=__import__("refinement_path").write_assembly) as spy_write,
                mock.patch.object(delivery_module.tempfile, "TemporaryDirectory", side_effect=spy_tmpdir),
            ):
                strict_proof = validate_delivery(delivery, final)
            self.assertEqual(strict_proof["validator"], "cgat.project-tool-view-and-bound-sources.v1")
            self.assertEqual(spy_write.call_count, 1)
            self.assertEqual(scratch_dirs, [delivery.parent])

    def test_tar_gz_extract_works_with_subprocess_and_python_fallback_and_rejects_bad_trailer(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            archive = root / "payload.tar.gz"
            with tarfile.open(archive, "w:gz") as output:
                entry = tarfile.TarInfo("tool/metadata/sample.txt")
                payload_bytes = b"hello-tar-gz\n"
                entry.size = len(payload_bytes)
                output.addfile(entry, io.BytesIO(payload_bytes))

            # Subprocess path (pigz or gzip)
            out_sub = root / "sub"
            out_sub.mkdir()
            extracted_sub = _extract(archive, out_sub)
            self.assertEqual((extracted_sub / "metadata/sample.txt").read_bytes(), payload_bytes)

            # Python gzip.open fallback path
            out_py = root / "py"
            out_py.mkdir()
            with mock.patch.object(delivery_module.shutil, "which", return_value=None):
                extracted_py = _extract(archive, out_py)
            self.assertEqual((extracted_py / "metadata/sample.txt").read_bytes(), payload_bytes)

            # Corrupt gzip trailer rejected on BOTH paths
            bad = bytearray(archive.read_bytes())
            bad[-8] ^= 1
            archive.write_bytes(bad)
            out_bad_sub = root / "bad-sub"
            out_bad_sub.mkdir()
            with self.assertRaises((gzip.BadGzipFile, OSError)):
                _extract(archive, out_bad_sub)

            out_bad_py = root / "bad-py"
            out_bad_py.mkdir()
            with mock.patch.object(delivery_module.shutil, "which", return_value=None):
                with self.assertRaises((gzip.BadGzipFile, OSError)):
                    _extract(archive, out_bad_py)

            # Unsafe member in tar.gz rejected on subprocess path
            unsafe = root / "unsafe.tar.gz"
            with tarfile.open(unsafe, "w:gz") as output:
                entry = tarfile.TarInfo("tool/../../escape.txt")
                entry.size = 3
                output.addfile(entry, io.BytesIO(b"bad"))
            out_unsafe = root / "unsafe-out"
            out_unsafe.mkdir()
            with self.assertRaises(BundleError):
                _extract(unsafe, out_unsafe)
            self.assertFalse((root / "escape.txt").exists())


if __name__ == "__main__":
    unittest.main()
