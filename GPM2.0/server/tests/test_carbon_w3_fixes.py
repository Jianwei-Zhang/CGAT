#!/usr/bin/env python3
"""Focused regression tests for all 5 verified findings from HANDOFF-carbon-review-w3.md."""

from __future__ import annotations

import gzip
import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

PROJECT = Path(__file__).resolve().parents[2]
SERVER_DIR = PROJECT / "server"
TOOLS_DIR = SERVER_DIR / "tools"
PREPARE_SH = SERVER_DIR / "prepare.sh"
DEGAP_BIN_DIR = TOOLS_DIR / "degap_core" / "bin"

if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import delivery_archive as da  # noqa: E402
import refinement_bundle as rb  # noqa: E402
import refinement_delivery as rd  # noqa: E402
import refinement_read_subtraction as rrs  # noqa: E402
import runtime_verification as rv  # noqa: E402
import self_alignment_batches as sab  # noqa: E402
import server_report as sr  # noqa: E402
import telomere_alignment_cache as tac  # noqa: E402
import telomere_recipes as tr  # noqa: E402
from lgz_core import donor_assignment_policy as dap  # noqa: E402
from lgz_core import q0_cigar_policy, q0_regional_discovery, repair_structural  # noqa: E402
from run_orchestration import sha256_file  # noqa: E402


def _load_assign_functions() -> dict[str, object]:
    source = (TOOLS_DIR / "assign_chr_groups.py").read_text(encoding="utf-8")
    prefix, marker, _rest = source.partition(
        '\nwork_root = Path(os.environ["GPM_FAST_WORK_ROOT"])'
    )
    if not marker:
        raise AssertionError("cannot isolate assign_chr_groups function definitions")
    namespace: dict[str, object] = {}
    exec(compile(prefix, "assign_chr_groups.py", "exec"), namespace)
    return namespace


class P0PresetAndKFlagTests(unittest.TestCase):
    """[P0-1] prepare.sh asm10 default + donor_assignment_policy -K flag parsing."""

    def test_prepare_default_preset_is_asm10_and_downstream_policies_enabled(self):
        text = PREPARE_SH.read_text(encoding="utf-8")
        self.assertIn('MINIMAP_PRESET="asm10"', text)
        self.assertNotIn("default: asm5", text)
        self.assertTrue(q0_regional_discovery.enabled({"chr1": 100_000_000}, "asm10"))
        self.assertFalse(q0_regional_discovery.enabled({"chr1": 100_000_000}, "asm5"))
        work = q0_cigar_policy.ChainWork(chains=10, weak_chains=0, weak_span_product=0)
        profile = q0_cigar_policy.select_cigar_profile(
            50_000_000,
            1_000_000,
            work,
            complete=True,
            preset="asm10",
        )
        self.assertNotEqual(profile["reason"], "unvalidated_preset")
        profile_asm5 = q0_cigar_policy.select_cigar_profile(
            50_000_000,
            1_000_000,
            work,
            complete=True,
            preset="asm5",
        )
        self.assertEqual(profile_asm5["reason"], "unvalidated_preset")

    def test_legacy_secondary_limit_accepts_dash_K_with_asm5(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ref = root / "inputs/ref/ref.fa"
            ref.parent.mkdir(parents=True)
            ref.write_text(">chr1\n" + "ACGT" * 25 + "\n", encoding="utf-8")
            cmd_path = root / "runs/ds1_vs_ref/command.sh"
            cmd_path.parent.mkdir(parents=True)

            # Default -N (5) with -K 1G and explicit asm5 preset.
            cmd_path.write_text(
                f"#!/usr/bin/env bash\n"
                f"minimap2 -c -x asm5 -K 1G -f 0.005 -t 4 -o result.paf {ref} ds1.fa\n",
                encoding="utf-8",
            )
            stub = SimpleNamespace(
                root=root,
                refpath=ref,
                reference={"chr1": "ACGT" * 25},
                inputs={cmd_path: sha256_file(cmd_path)},
                competition={},
            )
            self.assertEqual(dap.LocusEvidence._legacy_secondary_limit(stub, "ds1"), 5)

            # Explicit -N 9 after -K 500M must also be parsed accurately (not zeroed out!).
            cmd_path.write_text(
                f"#!/usr/bin/env bash\n"
                f"minimap2 -c -x asm5 -K 500M -N 9 -f 0.005 -t 4 -o result.paf {ref} ds1.fa\n",
                encoding="utf-8",
            )
            stub2 = SimpleNamespace(
                root=root,
                refpath=ref,
                reference={"chr1": "ACGT" * 25},
                inputs={cmd_path: sha256_file(cmd_path)},
                competition={},
            )
            self.assertEqual(dap.LocusEvidence._legacy_secondary_limit(stub2, "ds1"), 9)


class P1LosslessTerminalSafeRoutingTests(unittest.TestCase):
    """[P1-1] Preserve secondary terminal alignments via terminal_safe pool only."""

    def test_paf_accumulator_secondary_terminal_divergence_and_telomere_rejection_of_filtered_pool(self):
        if str(DEGAP_BIN_DIR) not in sys.path:
            sys.path.insert(0, str(DEGAP_BIN_DIR))
        import ReadSubtraction  # type: ignore[import-not-found]

        # Reproduce the exact Carbon Review divergence:
        # Read 0 has a confident interior primary hit AND a secondary hit within 50 kb of chr1 start.
        ctx = {
            "lengths": {"chr1": 10_000_000},
            "gaps": {"chr1": []},
            "protected": {"chr1": bytearray(10_000_000 // ReadSubtraction.BIN + 2)},
            "ont_dv": 0.025,
        }
        limits = ReadSubtraction.thresholds("hifi", ctx, 500, 500, 100_000, None)
        acc = ReadSubtraction.PAFAccumulator({"read0": 20_000}, ctx, limits)
        # Interior primary hit: chr1:5,000,000-5,020,000, MAPQ=60, s1=20000, dv=0.001
        acc.add(
            {
                "q": "read0",
                "ql": 20_000,
                "qs": 0,
                "qe": 20_000,
                "strand": "+",
                "t": "chr1",
                "tl": 10_000_000,
                "ts": 5_000_000,
                "te": 5_020_000,
                "mq": 60,
                "tags": {"tp": "P", "s1": 20_000, "s2": 1_000, "dv": 0.001},
            }
        )
        # Secondary terminal hit: chr1:1,000-21,000, tp:A:S, s1=1000 (< score_ratio * 20000)
        acc.add(
            {
                "q": "read0",
                "ql": 20_000,
                "qs": 0,
                "qe": 20_000,
                "strand": "+",
                "t": "chr1",
                "tl": 10_000_000,
                "ts": 1_000,
                "te": 21_000,
                "mq": 0,
                "tags": {"tp": "S", "s1": 1_000, "dv": 0.001},
            }
        )

        # terminal_safe_ids.txt.gz keeps the read, whereas filtered_<platform>.fa subtracts it!
        self.assertTrue(acc.is_terminal_safe_idx(0))
        self.assertEqual(acc.paf_verdict_idx(0), (True, "interior"))

        # Verify telomere_recipes no longer imports or references find_verified_terminal_safe_residual.
        self.assertFalse(hasattr(tr, "find_verified_terminal_safe_residual"))
        recipes_src = (TOOLS_DIR / "telomere_recipes.py").read_text(encoding="utf-8")
        self.assertNotIn("find_verified_terminal_safe_residual", recipes_src)

        # Verify TelomereAlignmentCache.validate_producer_receipt rejects pool_kind="filtered".
        with tempfile.TemporaryDirectory() as tmp:
            receipt_path = Path(tmp) / "producer.json"
            receipt = {
                "schema": tac.RECEIPT_SCHEMA,
                "schema_version": 1,
                "key": "a" * 64,
                "binding": {
                    "schema": tac.KEY_SCHEMA_V2,
                    "platform": "ont",
                    "minimap2_argv": ["minimap2", "ref.fa", "filtered_ont.fa"],
                    "samtools_argv": ["samtools", "view", "-h", "-L", "targets.bed", "-"],
                    "threads": 2,
                    "mapper_policy": {},
                    "ref_fasta_sha256": "b" * 64,
                    "converted_fasta_sha256": "c" * 64,
                    "ref_fai_sha256": "d" * 64,
                    "targets_bed_sha256": "e" * 64,
                    "conversion_binding_sha256": "f" * 64,
                    "mapper_binary_sha256": "1" * 64,
                    "samtools_binary_sha256": "2" * 64,
                    "tool_versions": {"minimap2": "2.28", "samtools": "1.20"},
                    "parent_lineage": {},
                    "target_ends": ["chr1.L"],
                    "subset_pool": {
                        "pool_kind": "filtered",
                        "output_fasta_sha256": "3" * 64,
                        "ids_gz_sha256": "4" * 64,
                        "read_subtraction_receipt_sha256": "5" * 64,
                        "read_subtraction_policy": {},
                    },
                },
                "tool_versions": {"minimap2": "2.28", "samtools": "1.20"},
                "artifact": {
                    "filename": "alignments.sam.gz",
                    "compressed": True,
                    "stored_sha256": "6" * 64,
                    "stored_bytes": 100,
                    "uncompressed_sha256": "7" * 64,
                    "uncompressed_bytes": 200,
                    "header_lines": 2,
                    "alignment_records": 1,
                },
                "exit_codes": {"minimap2": 0, "samtools": 0},
            }
            payload = json.dumps(receipt, sort_keys=True, separators=(",", ":")).encode("utf-8")
            receipt_path.write_bytes(payload)
            with self.assertRaisesRegex(tac.AlignmentCacheError, "invalid subset_pool"):
                tac.validate_producer_receipt(receipt_path, hashlib.sha256(payload).hexdigest())

        # Verify docstring of find_verified_terminal_safe_residual warns against telomere misuse.
        doc = rrs.find_verified_terminal_safe_residual.__doc__ or ""
        self.assertIn("find_verified_terminal_safe_pool", doc)
        self.assertNotIn("100% of chromosome-end terminal reads provably retained", doc)


class P1CompatBatchRunnerShaTests(unittest.TestCase):
    """[P1-2] Wave-2 self_alignment_batches.py SHA-256 retains bound_self trust on resume."""

    WAVE2_SHA = "330730916f39c0485f5139ddaeeb81a42a77bc49a4de0951fb13a7bf29509a8a"
    WAVE3_PRE_FIX_SHA = "3bd8cc419708cb751d3ea9fafe3343f999be83794a464b392e536c1edd2c1e99"

    def test_wave2_and_wave3_runner_shas_trusted_for_bound_self_route(self):
        self.assertIn(self.WAVE2_SHA, repair_structural._COMPAT_BATCH_RUNNER_SHAS)
        self.assertIn(self.WAVE3_PRE_FIX_SHA, repair_structural._COMPAT_BATCH_RUNNER_SHAS)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            run_dir = root / "runs/chr_chr1/ds1_vs_self"
            run_dir.mkdir(parents=True)
            desc = root / "runs/chr_chr1/q0_alignment_inputs.json"
            desc.write_text("{}", encoding="utf-8")
            paf = run_dir / "result.paf"
            paf.write_text("", encoding="utf-8")
            manifest = run_dir / "self_batch_manifest.json"

            for runner_sha in (self.WAVE2_SHA, self.WAVE3_PRE_FIX_SHA):
                with self.subTest(runner_sha=runner_sha):
                    manifest.write_text(
                        json.dumps(
                            {
                                "version": 1,
                                "identities": {
                                    "batch_runner": runner_sha,
                                    "tool": "a" * 64,
                                },
                            }
                        ),
                        encoding="utf-8",
                    )
                    matrix = {
                        manifest: sha256_file(manifest),
                        paf: sha256_file(paf),
                        desc: sha256_file(desc),
                    }
                    route = repair_structural._trusted_self_route(root, matrix, desc, paf)
                    self.assertIsNotNone(route)
                    self.assertEqual(route["kind"], "bound_self")
                    self.assertEqual(route["manifest_sha256"], matrix[manifest])


class P1StrictVerifyDigestTests(unittest.TestCase):
    """[P1-3] Real byte SHA-256 in self_batch_manifest/complete.json + legacy stat-v1 strict compatibility."""

    def test_assign_and_publish_store_real_sha256_for_large_files_in_default_mode(self):
        ns = _load_assign_functions()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            run_dir = root / "ds_vs_self"
            run_dir.mkdir()
            # Two records totalling > 1 MiB so fast_digest would have emitted stat-v1 previously!
            seq1 = "ACGT" * 150_000  # 600,000 bp
            seq2 = "TGCA" * 150_000  # 600,000 bp
            source = root / "source.fa"
            source.write_text(f">ctg1\n{seq1}\n>ctg2\n{seq2}\n", encoding="utf-8")

            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("CGAT_STRICT_VERIFY", None)
                digests_out: dict[str, str] = {}
                target, query, name_map, restore = ns["write_self_pair_inputs"](
                    run_dir, source, digests_out=digests_out
                )
                self.assertGreaterEqual(target.stat().st_size, rv.FAST_STAT_MIN_BYTES)
                self.assertEqual(digests_out["target"], sab.sha256(target))
                self.assertEqual(digests_out["query"], sab.sha256(query))
                self.assertEqual(digests_out["name_map"], sab.sha256(name_map))
                self.assertEqual(digests_out["restore"], sab.sha256(restore))

                fake_bin = root / "bin"
                fake_bin.mkdir()
                fake_mm = fake_bin / "minimap2"
                fake_mm.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
                fake_mm.chmod(0o755)
                ns["write_self_batch_scripts"](
                    run_dir,
                    target,
                    query,
                    name_map,
                    restore,
                    TOOLS_DIR / "self_alignment_batches.py",
                    threads="2",
                    minimap_preset="asm10",
                    self_min_chain_score=200,
                    self_minimizers=100,
                    tool_sha256=sab.sha256(fake_mm),
                    batch_runner_sha256=sab.sha256(TOOLS_DIR / "self_alignment_batches.py"),
                    target_sha256=digests_out["target"],
                    query_sha256=digests_out["query"],
                    name_map_sha256=digests_out["name_map"],
                    restore_sha256=digests_out["restore"],
                )
                manifest = json.loads((run_dir / "self_batch_manifest.json").read_text(encoding="utf-8"))
                self.assertEqual(manifest["identities"]["target"], sab.sha256(target))
                self.assertEqual(manifest["identities"]["query"], sab.sha256(query))
                batch0_query = Path(manifest["batches"][0]["query"])
                self.assertGreaterEqual(batch0_query.stat().st_size, rv.FAST_STAT_MIN_BYTES)
                self.assertEqual(manifest["batches"][0]["query_sha256"], sab.sha256(batch0_query))

                # Also verify publish() stores real SHA-256 for >= 1 MiB target.mmi in default mode.
                cache_dir = root / "cache"
                cache_dir.mkdir()
                mmi = cache_dir / "target.mmi"
                mmi.write_bytes(b"MMI2" + b"\x00" * rv.FAST_STAT_MIN_BYTES)
                err = cache_dir / "index.stderr.log"
                err.write_text("distinct minimizers: 10\n", encoding="utf-8")
                sab.publish(cache_dir, "idx-key", ("target.mmi", "index.stderr.log"))
                complete = json.loads((cache_dir / "complete.json").read_text(encoding="utf-8"))
                self.assertEqual(complete["outputs"]["target.mmi"], sab.sha256(mmi))

            # Auditing under CGAT_STRICT_VERIFY=1 succeeds cleanly!
            with rv.strict_audit():
                sab.require_identity(manifest, "target", target)
                sab.require_identity(manifest, "query", query)
                self.assertTrue(sab._matches_digest(batch0_query, manifest["batches"][0]["query_sha256"]))
                self.assertTrue(sab.valid_outputs(cache_dir, "idx-key", ("target.mmi", "index.stderr.log")))

    def test_strict_verify_accepts_unmodified_legacy_stat_v1_and_catches_all_tampering(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            large_fa = root / "reads.fa"
            large_fa.write_bytes(b">r1\n" + b"ACGT" * 280_000 + b"\n")
            self.assertGreaterEqual(large_fa.stat().st_size, rv.FAST_STAT_MIN_BYTES)

            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("CGAT_STRICT_VERIFY", None)
                legacy_token = rv.fast_digest(large_fa)
            real_sha = sab.sha256(large_fa)
            self.assertNotEqual(legacy_token, real_sha)

            with rv.strict_audit():
                # 1. Unmodified regular non-symlink >= 1 MiB file sealed with legacy stat-v1 passes!
                self.assertTrue(sab._matches_digest(large_fa, legacy_token))
                self.assertTrue(rb._matches_legacy_stat_v1(large_fa, legacy_token))

                # 2. Symlink to the same file is rejected!
                link = root / "reads_link.fa"
                link.symlink_to(large_fa)
                self.assertFalse(sab._matches_digest(link, legacy_token))
                self.assertFalse(rb._matches_legacy_stat_v1(link, legacy_token))

                # 3. Same-size content tamper with restored mtime on a REAL SHA-256 sealed file is STILL rejected!
                st_before = large_fa.stat()
                orig = large_fa.read_bytes()
                tampered = bytearray(orig)
                tampered[10] = ord("T") if tampered[10] != ord("T") else ord("A")
                large_fa.write_bytes(tampered)
                os.utime(large_fa, ns=(st_before.st_atime_ns, st_before.st_mtime_ns))
                self.assertFalse(sab._matches_digest(large_fa, real_sha))
                self.assertFalse(rb._matches_legacy_stat_v1(large_fa, real_sha))

                # 4. Size/mtime tamper on a legacy stat-v1 file is rejected!
                os.utime(large_fa, ns=(st_before.st_atime_ns, st_before.st_mtime_ns + 5_000_000))
                self.assertFalse(sab._matches_digest(large_fa, legacy_token))
                self.assertFalse(rb._matches_legacy_stat_v1(large_fa, legacy_token))

                # 5. Corrupt FASTA header with matching stat-v1 fails framing check!
                bad_fa = root / "bad.fa"
                bad_fa.write_bytes(b"NOT_FASTA" + b"A" * rv.FAST_STAT_MIN_BYTES)
                bad_st = bad_fa.stat()
                bad_token = hashlib.sha256(f"stat-v1:{bad_st.st_size}:{bad_st.st_mtime_ns}".encode()).hexdigest()
                self.assertFalse(sab._matches_digest(bad_fa, bad_token))
                self.assertFalse(rb._matches_legacy_stat_v1(bad_fa, bad_token))


class P1TrailingGarbagePigzTests(unittest.TestCase):
    """[P1-4] Reject corrupt non-zero trailing garbage under pigz -dc while permitting zero padding."""

    def _make_valid_tar_gz(self, path: Path, root_name: str = "sample") -> set[str]:
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w") as tf:
            info = tarfile.TarInfo(f"{root_name}/payload.txt")
            data = b"delivery payload\n"
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
        path.write_bytes(gzip.compress(buf.getvalue()))
        return {f"{root_name}/payload.txt"}

    def test_validate_attach_and_extract_reject_corrupt_trailing_bytes_and_accept_zero_padding(self):
        real_pigz = shutil.which("pigz")
        real_gzip = shutil.which("gzip")
        self.assertIsNotNone(real_pigz, "pigz must be installed to test pigz -dc trailing-byte rejection")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws = root / "sample"
            report_dir = ws / "report"
            report_dir.mkdir(parents=True)
            rep_file = report_dir / "manifest.json"
            rep_file.write_text('{"status":"success"}\n', encoding="utf-8")

            clean = root / "clean.tar.gz"
            required = self._make_valid_tar_gz(clean, root_name="sample")
            clean_bytes = clean.read_bytes()

            zero_padded = root / "zero_padded.tar.gz"
            zero_padded.write_bytes(clean_bytes + bytes(1024))

            corrupt_tail = root / "corrupt_tail.tar.gz"
            corrupt_tail.write_bytes(clean_bytes + b"CORRUPT_NON_GZIP_TRAILING_BYTES")

            # Sneaky corruption: non-zero garbage followed by 4 zero bytes (ISIZE == 0 % 512 == 0!).
            corrupt_zero_ended = root / "corrupt_zero_ended.tar.gz"
            corrupt_zero_ended.write_bytes(clean_bytes + b"CORRUPT" + b"\x00" * 4)

            # 1. validate_tar_archive & server_report._validate_delivery_archive (pigz AND python fallback)
            for label, which_ret in (("pigz", real_pigz), ("python_fallback", None)):
                with self.subTest(path="validate", mode=label), mock.patch.object(
                    da.shutil, "which", return_value=which_ret
                ):
                    self.assertEqual(da.validate_tar_archive(clean, required), sha256_file(clean))
                    self.assertEqual(da.validate_tar_archive(zero_padded, required), sha256_file(zero_padded))
                    for bad in (corrupt_tail, corrupt_zero_ended):
                        with self.assertRaises(gzip.BadGzipFile):
                            da.validate_tar_archive(bad, required)

                    with rv.strict_audit():
                        sr._validate_delivery_archive(zero_padded, required, "tar.gz")
                        for bad in (corrupt_tail, corrupt_zero_ended):
                            with self.assertRaises((gzip.BadGzipFile, ValueError)):
                                sr._validate_delivery_archive(bad, required, "tar.gz")

            # Default (non-strict) mode also rejects corrupt_tail via validate_frame.
            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("CGAT_STRICT_VERIFY", None)
                sr._validate_delivery_archive(zero_padded, required, "tar.gz")
                with self.assertRaisesRegex(ValueError, "frame"):
                    sr._validate_delivery_archive(corrupt_tail, required, "tar.gz")

            # 2. attach_tar_report (pigz AND fallback)
            for label, decompress_which in (("pigz", real_pigz), ("fallback", None)):
                with self.subTest(path="attach", mode=label):
                    def make_which(first_ret):
                        calls = 0
                        def _which(name):
                            nonlocal calls
                            if name == "pigz":
                                calls += 1
                                return first_ret if calls == 1 else real_pigz
                            return shutil.which(name)
                        return _which

                    out_ok = root / f"attached_{label}_ok.tar.gz"
                    with mock.patch.object(da.shutil, "which", side_effect=make_which(decompress_which)):
                        da.attach_tar_report(zero_padded, out_ok, ws, [rep_file], threads=2)
                    self.assertTrue(out_ok.is_file())

                    for idx, bad in enumerate((corrupt_tail, corrupt_zero_ended)):
                        out_bad = root / f"attached_{label}_bad_{idx}.tar.gz"
                        with mock.patch.object(da.shutil, "which", side_effect=make_which(decompress_which)):
                            with self.assertRaises((gzip.BadGzipFile, ValueError)):
                                da.attach_tar_report(bad, out_bad, ws, [rep_file], threads=2)

            # 3. refinement_delivery._extract (pigz, gzip, and python fallback)
            extract_modes = [("pigz", lambda n: real_pigz if n == "pigz" else None)]
            if real_gzip:
                extract_modes.append(("gzip", lambda n: real_gzip if n == "gzip" else None))
            extract_modes.append(("python_fallback", lambda _n: None))

            for label, which_fn in extract_modes:
                with self.subTest(path="extract", mode=label), mock.patch.object(
                    rd.shutil, "which", side_effect=which_fn
                ):
                    dst_clean = root / f"ext_{label}_clean"
                    dst_clean.mkdir()
                    rd._extract(clean, dst_clean)
                    self.assertEqual((dst_clean / "sample/payload.txt").read_bytes(), b"delivery payload\n")

                    dst_pad = root / f"ext_{label}_pad"
                    dst_pad.mkdir()
                    rd._extract(zero_padded, dst_pad)
                    self.assertEqual((dst_pad / "sample/payload.txt").read_bytes(), b"delivery payload\n")

                    for idx, bad in enumerate((corrupt_tail, corrupt_zero_ended)):
                        dst_bad = root / f"ext_{label}_bad_{idx}"
                        dst_bad.mkdir()
                        with self.assertRaises(gzip.BadGzipFile):
                            rd._extract(bad, dst_bad)


if __name__ == "__main__":
    unittest.main()
