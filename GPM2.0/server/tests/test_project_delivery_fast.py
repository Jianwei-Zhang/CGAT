"""Targeted unit tests for fast project_delivery and project_delivery_publish paths."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest import mock
import zipfile

PROJECT = Path(__file__).resolve().parents[2]
TOOLS = PROJECT / "server/tools"
sys.path.insert(0, str(TOOLS))

import project_delivery as pd  # noqa: E402
import project_delivery_publish as pdp  # noqa: E402
from refinement_commit import PublicationError  # noqa: E402
from refinement_policy import (  # noqa: E402
    DEFAULT_POLICY_ID,
    GENERATION_SCHEMA,
    generation_id,
)
from refinement_tools import fingerprint  # noqa: E402
import runtime_verification as rv  # noqa: E402


def _sha_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _build_minimal_v2_staging_and_patch(
    root: Path,
    *,
    staged_shared_bytes: bytes,
    staged_mismatch_bytes: bytes,
    patch_mismatch_bytes: bytes,
) -> tuple[Path, Path, dict, str, dict[str, str]]:
    """Create a self-contained v2 staging tree + auto.patch.zip with one matching and one mismatched file."""
    staging = root / "staging"
    (staging / "metadata").mkdir(parents=True)
    (staging / "runs/ds_vs_ref").mkdir(parents=True)

    assembly_sha = _sha_bytes(b">chr1\nACGT\n")
    final_path_obj = {"workflow": "gpm_grt_app_precomputed_v2", "schema_version": "3", "chromosomes": []}
    final_path_bytes = (json.dumps(final_path_obj, sort_keys=True) + "\n").encode("utf-8")
    final_path_file = staging / pd.FINAL_PATH
    final_path_file.write_bytes(final_path_bytes)
    app_base_sha = _sha_bytes(final_path_bytes)

    app_manifest = {
        "workflow": "gpm_grt_app_precomputed_v2",
        "schema_version": "4",
        "fasta_available": True,
        "q4_artifact_sha256": assembly_sha,
        "final_path_sha256": fingerprint(final_path_obj),
    }
    (staging / pd.APP).write_text(json.dumps(app_manifest, indent=2) + "\n", encoding="utf-8")

    shared_rel = "runs/ds_vs_ref/result.paf"
    mismatch_rel = "runs/ds_vs_ref/changed.paf"
    (staging / shared_rel).write_bytes(staged_shared_bytes)
    (staging / mismatch_rel).write_bytes(staged_mismatch_bytes)

    shared_sha = _sha_bytes(staged_shared_bytes)
    patch_mismatch_sha = _sha_bytes(patch_mismatch_bytes)
    seq_bytes = b">patch1\nACGTACGT\n"
    seq_sha = _sha_bytes(seq_bytes)
    server_fp_bytes = b'{"server":true}\n'
    server_fp_sha = _sha_bytes(server_fp_bytes)

    light_manifest_obj = {
        "schema": "cgat.refinement-bundle",
        "files": {
            shared_rel: shared_sha,
            mismatch_rel: patch_mismatch_sha,
        },
    }
    light_manifest_bytes = (json.dumps(light_manifest_obj, sort_keys=True) + "\n").encode("utf-8")
    light_manifest_sha = _sha_bytes(light_manifest_bytes)

    baseline = {
        "final_path_sha256": server_fp_sha,
        "final_path_file_sha256": app_base_sha,
        "assembly_sha256": assembly_sha,
    }
    origin_desc = {
        "mode": "A",
        "backbone_mode": "reference_guided",
        "reference_mode": "reference",
    }
    descriptor = {
        "schema": GENERATION_SCHEMA,
        "policy_id": DEFAULT_POLICY_ID,
        "baseline": baseline,
        "baseline_app_path": app_base_sha,
        "origin": origin_desc,
        "gap_variants": {
            "degap": {
                "run_id": "1" * 32,
                "light_manifest": light_manifest_sha,
                "accepted_sequence_objects": [seq_sha],
            }
        },
        "tel_versions": {},
        "active_versions": {"degap": light_manifest_sha},
        "attempts": {
            "gap": {"batch_id": None, "status": "published", "tools": {}},
            "tel": {"batch_id": None, "parent_id": None, "parent_tx": None, "status": "not_requested", "tools": {}},
        },
    }
    gen = generation_id(descriptor)
    index_obj = {
        "schema": pd.PATCH_SCHEMA,
        "schema_version": 2,
        "generation": gen,
        "descriptor": descriptor,
    }

    patch = root / "auto.patch.zip"
    objects = {
        server_fp_sha: server_fp_bytes,
        app_base_sha: final_path_bytes,
        light_manifest_sha: light_manifest_bytes,
        shared_sha: staged_shared_bytes,
        patch_mismatch_sha: patch_mismatch_bytes,
        seq_sha: seq_bytes,
    }
    with zipfile.ZipFile(patch, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(pd.PATCH_INDEX, json.dumps(index_obj, sort_keys=True))
        for sha, payload in objects.items():
            zf.writestr(f"objects/{sha}", payload)

    patch_sha = _sha_bytes(patch.read_bytes())
    known_hashes = {
        pd.FINAL_PATH: app_base_sha,
        shared_rel: shared_sha,
        mismatch_rel: _sha_bytes(staged_mismatch_bytes),
    }
    return staging, patch, baseline, patch_sha, known_hashes


class ProjectDeliveryFastTests(unittest.TestCase):
    @mock.patch.dict(os.environ, CGAT_STRICT_VERIFY="0")
    def test_size_prefilter_skips_hashing_mismatched_files_and_reuses_known_hashes(self):
        shared_bytes = b"q1\t100\t0\t100\t+\tchr1\t1000\t0\t100\t100\t100\t60\n" * 200
        staged_mismatch = b"q1\t100\t0\t100\t+\tchr1\t1000\t0\t100\t100\t100\t60\n" * 500
        patch_mismatch = b"q1\t100\t0\t100\t+\tchr1\t1000\t0\t100\t100\t100\t60\n" * 10

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # 1. Default mode with known_hashes: neither mismatched nor sealed-matching staged files are hashed.
            s_fast, patch, baseline, patch_sha, known_hashes = _build_minimal_v2_staging_and_patch(
                root / "fast",
                staged_shared_bytes=shared_bytes,
                staged_mismatch_bytes=staged_mismatch,
                patch_mismatch_bytes=patch_mismatch,
            )
            hashed_fast: list[str] = []
            real_sha256 = pd.sha256_file

            def track_fast(path):
                hashed_fast.append(Path(path).name)
                return real_sha256(path)

            with mock.patch.object(pd, "sha256_file", side_effect=track_fast):
                manifest_fast = pd.project_payload(
                    s_fast,
                    "full",
                    baseline,
                    patch,
                    patch_sha=patch_sha,
                    known_hashes=known_hashes,
                )

            self.assertNotIn("result.paf", hashed_fast)
            self.assertNotIn("changed.paf", hashed_fast)
            self.assertNotIn("grt_final_path.json", hashed_fast)

            # 2. Without known_hashes: size pre-filter STILL skips hashing size-mismatched changed.paf,
            # while hashing size-matching result.paf.
            s_prefilter, patch2, baseline2, patch_sha2, _ = _build_minimal_v2_staging_and_patch(
                root / "prefilter",
                staged_shared_bytes=shared_bytes,
                staged_mismatch_bytes=staged_mismatch,
                patch_mismatch_bytes=patch_mismatch,
            )
            hashed_prefilter: list[str] = []

            def track_prefilter(path):
                hashed_prefilter.append(Path(path).name)
                return real_sha256(path)

            with mock.patch.object(pd, "sha256_file", side_effect=track_prefilter):
                manifest_prefilter = pd.project_payload(
                    s_prefilter,
                    "full",
                    baseline2,
                    patch2,
                    patch_sha=patch_sha2,
                )

            self.assertNotIn("changed.paf", hashed_prefilter)
            self.assertIn("result.paf", hashed_prefilter)

            # 3. Strict mode (CGAT_STRICT_VERIFY=1): ignores known_hashes and hashes result.paf + grt_final_path.json.
            s_strict, patch3, baseline3, patch_sha3, known_hashes3 = _build_minimal_v2_staging_and_patch(
                root / "strict",
                staged_shared_bytes=shared_bytes,
                staged_mismatch_bytes=staged_mismatch,
                patch_mismatch_bytes=patch_mismatch,
            )
            hashed_strict: list[str] = []

            def track_strict(path):
                hashed_strict.append(Path(path).name)
                return real_sha256(path)

            with rv.strict_audit(), mock.patch.object(pd, "sha256_file", side_effect=track_strict):
                manifest_strict = pd.project_payload(
                    s_strict,
                    "full",
                    baseline3,
                    patch3,
                    patch_sha=patch_sha3,
                    known_hashes=known_hashes3,
                )

            self.assertIn("result.paf", hashed_strict)
            self.assertIn("grt_final_path.json", hashed_strict)
            self.assertNotIn("changed.paf", hashed_strict)

            # Exact manifest and object-locator parity across all three modes!
            self.assertEqual(manifest_fast, manifest_prefilter)
            self.assertEqual(manifest_fast, manifest_strict)
            self.assertEqual(manifest_fast["objects"][_sha_bytes(shared_bytes)], "runs/ds_vs_ref/result.paf")
            self.assertEqual(
                manifest_fast["objects"][_sha_bytes(patch_mismatch)],
                f"project_versions/objects/{_sha_bytes(patch_mismatch)}",
            )


class ProjectDeliveryPublishBackupCheckTests(unittest.TestCase):
    def _setup_interrupted_tx(self, root: Path, *, old_bytes: bytes, new_bytes: bytes, backup_bytes: bytes):
        home = root / "home"
        dest = root / "dest"
        home.mkdir()
        dest.mkdir()
        txid = "a" * 32
        backup = home / txid
        backup.mkdir()

        names = {"full": "job.full.tar.gz", "light": "job.light.tar.gz", "auto": "job.auto.patch.zip"}
        old_full = dest / names["full"]
        old_light = dest / names["light"]
        old_full.write_bytes(old_bytes)
        old_light.write_bytes(b"old-light")
        old_full_st = old_full.stat()
        old_light_st = old_light.stat()

        old_proof = {
            "schema": pdp.SCHEMA,
            "schema_version": 2,
            "generation": "1" * 64,
            "files": {
                "full": {
                    "file": names["full"],
                    "size_bytes": old_full_st.st_size,
                    "sha256": _sha_bytes(old_bytes),
                    "mtime_ns": old_full_st.st_mtime_ns,
                },
                "light": {
                    "file": names["light"],
                    "size_bytes": old_light_st.st_size,
                    "sha256": _sha_bytes(b"old-light"),
                    "mtime_ns": old_light_st.st_mtime_ns,
                },
            },
        }
        (home / "committed.json").write_text(json.dumps(old_proof), encoding="utf-8")

        # Simulate interrupted replace: dest/full already holds new_bytes while committed.json is still old_proof.
        (backup / "full").write_bytes(backup_bytes)
        os.utime(backup / "full", ns=(old_full_st.st_atime_ns, old_full_st.st_mtime_ns))
        shutil.copy2(old_light, backup / "light")

        old_full.write_bytes(new_bytes)
        new_full_st = old_full.stat()
        new_proof = {
            "schema": pdp.SCHEMA,
            "schema_version": 2,
            "generation": "2" * 64,
            "files": {
                "full": {
                    "file": names["full"],
                    "size_bytes": new_full_st.st_size,
                    "sha256": _sha_bytes(new_bytes),
                    "mtime_ns": new_full_st.st_mtime_ns,
                },
                "light": {
                    "file": names["light"],
                    "size_bytes": old_light_st.st_size,
                    "sha256": _sha_bytes(b"new-light"),
                    "mtime_ns": old_light_st.st_mtime_ns + 1000,
                },
            },
        }
        (home / "publishing.json").write_text(
            json.dumps({"id": txid, "old": old_proof, "new": new_proof}),
            encoding="utf-8",
        )
        return home, dest, names, backup

    @mock.patch.dict(os.environ, CGAT_STRICT_VERIFY="0")
    def test_default_mode_backup_check_skips_sha_and_rejects_symlink_or_size_mismatch(self):
        old_bytes = b"O" * (rv.FAST_STAT_MIN_BYTES + 1024)
        new_bytes = b"N" * (rv.FAST_STAT_MIN_BYTES + 2048)

        # 1. Valid backup: default mode rolls back with ZERO sha256_file calls on backup or target.
        with tempfile.TemporaryDirectory() as tmp:
            home, dest, names, _ = self._setup_interrupted_tx(
                Path(tmp), old_bytes=old_bytes, new_bytes=new_bytes, backup_bytes=old_bytes
            )
            with mock.patch.object(pdp, "sha256_file", side_effect=AssertionError("unexpected hash during rollback")):
                recovered = pdp._recover(home, dest, names)
            self.assertEqual(recovered["generation"], "1" * 64)
            self.assertEqual((dest / names["full"]).read_bytes(), old_bytes)

        # 2. Size-mismatched backup is rejected even in default mode.
        with tempfile.TemporaryDirectory() as tmp:
            home, dest, names, _ = self._setup_interrupted_tx(
                Path(tmp), old_bytes=old_bytes, new_bytes=new_bytes, backup_bytes=old_bytes[:-1]
            )
            with self.assertRaisesRegex(PublicationError, "old project archive backup does not verify"):
                pdp._recover(home, dest, names)

        # 3. Symlinked backup is rejected even in default mode.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home, dest, names, backup = self._setup_interrupted_tx(
                root, old_bytes=old_bytes, new_bytes=new_bytes, backup_bytes=old_bytes
            )
            real = root / "external.tar.gz"
            real.write_bytes(old_bytes)
            (backup / "full").unlink()
            (backup / "full").symlink_to(real)
            with self.assertRaisesRegex(PublicationError, "old project archive backup does not verify"):
                pdp._recover(home, dest, names)

    def test_strict_verify_hashes_backup_and_catches_same_size_tamper(self):
        old_bytes = b"O" * (rv.FAST_STAT_MIN_BYTES + 1024)
        new_bytes = b"N" * (rv.FAST_STAT_MIN_BYTES + 2048)
        tampered_same_size = b"X" + old_bytes[1:]

        # Under CGAT_STRICT_VERIFY=1, same-size byte corruption in backup MUST fail closed via full SHA-256.
        with tempfile.TemporaryDirectory() as tmp:
            home, dest, names, _ = self._setup_interrupted_tx(
                Path(tmp), old_bytes=old_bytes, new_bytes=new_bytes, backup_bytes=tampered_same_size
            )
            real_sha = pdp.sha256_file
            hashed: list[str] = []

            def track(path):
                hashed.append(Path(path).name)
                return real_sha(path)

            with rv.strict_audit(), mock.patch.object(pdp, "sha256_file", side_effect=track):
                with self.assertRaisesRegex(PublicationError, "old project archive backup does not verify"):
                    pdp._recover(home, dest, names)
            self.assertIn("full", hashed)


if __name__ == "__main__":
    unittest.main()
