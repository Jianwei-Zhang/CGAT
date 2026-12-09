"""Targeted unit tests for fast sealed verification in lgz_app_package."""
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

REPO_ROOT = Path(__file__).resolve().parents[2]
SERVER_TOOLS = REPO_ROOT / "server/tools"
FIXTURE_ROOT = REPO_ROOT / "tests/fixtures/grt_contract_v2/valid/gpm_server"
sys.path.insert(0, str(SERVER_TOOLS))

import lgz_app_package as pkg  # noqa: E402
import runtime_verification as rv  # noqa: E402


def _write_large_paf(path: Path) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    row = "ctg1\t1000\t0\t1000\t+\tchr1\t10000\t0\t1000\t1000\t1000\t60\n"
    repeats = (rv.FAST_STAT_MIN_BYTES // len(row)) + 64
    with path.open("w", encoding="utf-8", newline="") as handle:
        for _ in range(repeats):
            handle.write(row)
    return hashlib.sha256(path.read_bytes()).hexdigest()


class LgzAppPackageFastTests(unittest.TestCase):
    def test_delivered_alignment_policy_uses_outer_or_seal_stamps_and_enforces_strict(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source_paf = root / "runs/ds_vs_ref/result.paf"
            staged_paf = root / "staging/runs/ds_vs_ref/result.paf"
            staged_paf.parent.mkdir(parents=True)
            sha = _write_large_paf(source_paf)
            shutil.copy2(source_paf, staged_paf)
            stamp = rv.file_stat_stamp(source_paf)
            sidecar = source_paf.with_suffix(".alignment.json")
            receipt = {
                "schema": 1,
                "status": "complete",
                "scope": "initial_reference_asm10",
                "policy": "native_complete_unchanged",
                "output_sha256": sha,
            }
            sidecar.write_text(json.dumps(receipt), encoding="utf-8")

            # 1. Default mode with matching stamp + hash skips hashing >=1 MiB PAF.
            with mock.patch.object(pkg, "sha256_file", side_effect=AssertionError("unexpected PAF hash")):
                got = pkg.delivered_alignment_policy(
                    sidecar,
                    staged_paf,
                    source_paf=source_paf,
                    input_stamps={source_paf.resolve(): stamp},
                    input_hashes={source_paf.resolve(): sha},
                )
            self.assertEqual(got, receipt)

            # 2. Bogus sidecar output_sha256 that disagrees with sealed hash fails closed even on >=1 MiB PAF!
            bad_sidecar = root / "bad.alignment.json"
            bad_sidecar.write_text(json.dumps({**receipt, "output_sha256": "0" * 64}), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "does not bind"):
                pkg.delivered_alignment_policy(
                    bad_sidecar,
                    staged_paf,
                    source_paf=source_paf,
                    input_stamps={source_paf.resolve(): stamp},
                    input_hashes={source_paf.resolve(): sha},
                )

            # 3. Outer ref:* checkpoint stamps are discovered automatically.
            cp_dir = root / ".run_all/checkpoints"
            cp_dir.mkdir(parents=True)
            (cp_dir / "ref__ds.json").write_text(
                json.dumps(
                    {
                        "status": "success",
                        "kind": "reference_alignment",
                        "outputs": [
                            {
                                "path": "runs/ds_vs_ref/result.paf",
                                "size": stamp[0],
                                "mtime_ns": stamp[1],
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            outer_stamps, _ = pkg._outer_ref_alignment_seals(root)
            self.assertEqual(outer_stamps.get(source_paf.resolve()), stamp)

            # 4. Strict mode hashes staged_paf directly and catches same-size copy corruption.
            raw = bytearray(staged_paf.read_bytes())
            raw[100] = ord("9") if raw[100] != ord("9") else ord("8")
            st = staged_paf.stat()
            staged_paf.write_bytes(bytes(raw))
            os.utime(staged_paf, ns=(st.st_atime_ns, st.st_mtime_ns))
            with rv.strict_audit():
                with self.assertRaisesRegex(ValueError, "does not bind"):
                    pkg.delivered_alignment_policy(
                        sidecar,
                        staged_paf,
                        source_paf=source_paf,
                        input_stamps={source_paf.resolve(): stamp},
                        input_hashes={source_paf.resolve(): sha},
                    )

    def test_build_reuses_freeze_seal_for_server_sources_and_matches_strict_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "source"
            shutil.copytree(FIXTURE_ROOT, source)
            ds_fa = source / "data/datasets/primary.fa"
            # Expand dataset FASTA above FAST_STAT_MIN_BYTES while updating its FAI length consistently.
            seq_line = "ACGT" * 20 + "\n"
            repeats = (rv.FAST_STAT_MIN_BYTES // len(seq_line)) + 64
            with ds_fa.open("w", encoding="utf-8", newline="") as handle:
                handle.write(">primary1\n")
                for _ in range(repeats):
                    handle.write(seq_line)
            seq_len = 80 * repeats
            (source / "data/datasets/primary.fa.fai").write_text(f"primary1\t{seq_len}\t10\t80\t81\n", encoding="utf-8")
            ds_sha = hashlib.sha256(ds_fa.read_bytes()).hexdigest()
            ds_stamp = rv.file_stat_stamp(ds_fa)

            # Write an authenticated donor_freeze checkpoint sealing primary.fa.
            cp_path = source / "grt/checkpoints/donor_freeze.json"
            cp_path.parent.mkdir(parents=True, exist_ok=True)
            cp_payload = {
                "stage": "donor_freeze",
                "status": "success",
                "fingerprint_payload": {
                    "inputs": [{"path": "data/datasets/primary.fa", "sha256": ds_sha}],
                },
                "input_stamps": {"data/datasets/primary.fa": ds_stamp},
                "output_hashes": {},
                "output_stamps": {},
            }
            cp_path.write_text(json.dumps(cp_payload, indent=2) + "\n", encoding="utf-8")
            cp_sha = hashlib.sha256(cp_path.read_bytes()).hexdigest()
            status_path = source / "metadata/grt_stage_status.tsv"
            status_text = status_path.read_text(encoding="utf-8")
            lines = [line for line in status_text.splitlines() if not line.startswith("donor_freeze\t")]
            header_cols = lines[0].split("\t")
            row_map = {col: "" for col in header_cols}
            row_map.update(
                stage="donor_freeze",
                status="success",
                checkpoint_relpath="grt/checkpoints/donor_freeze.json",
                checkpoint_sha256=cp_sha,
            )
            lines.append("\t".join(row_map[col] for col in header_cols))
            status_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

            real_sha = pkg.sha256_file
            hashed_default: list[Path] = []

            def track_default(path):
                hashed_default.append(Path(path).resolve())
                return real_sha(path)

            fast_stage = root / "fast_stage"
            with mock.patch.object(pkg, "sha256_file", side_effect=track_default):
                pkg.build(source, fast_stage, include_fasta=False)
            self.assertNotIn(ds_fa.resolve(), hashed_default)

            strict_stage = root / "strict_stage"
            with rv.strict_audit():
                pkg.build(source, strict_stage, include_fasta=False)

            self.assertEqual(
                (fast_stage / "metadata/server_sources.json").read_bytes(),
                (strict_stage / "metadata/server_sources.json").read_bytes(),
            )


if __name__ == "__main__":
    unittest.main()
