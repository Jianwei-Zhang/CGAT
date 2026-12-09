"""Focused unit tests for refine-tel performance & de-bloat optimizations (T1-T4)."""
from __future__ import annotations

import errno
import gc
import gzip
import hashlib
import json
import os
from pathlib import Path
import random
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import zipfile

TESTS_DIR = Path(__file__).resolve().parent
TOOLS_DIR = TESTS_DIR.parent / "tools"
for _path in (str(TOOLS_DIR), str(TESTS_DIR)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import runtime_verification as rv
from run_orchestration import sha256_file
import telomere_alignment_cache as tac
from telomere_alignment_cache import (
    AlignmentCacheError,
    CacheQuotaError,
    CachedSamResult,
    TelomereAlignmentCache,
    _OwnedGzipStream,
    _PigzDecompressStream,
)
import telomere_anchor as ta
from telomere_anchor import certify_parent_anchors
import telomere_batch as tb
from telomere_batch import materialize
from telomere_baseline import scan
import telomere_commit as tc
from telomere_commit import Transaction, identity
import telomere_delivery as td
from telomere_delivery import build as build_delivery, encode as encode_delivery, verify as verify_delivery
from telomere_fixture import BODY, Case, RULES, TRACT
import telomere_path as tp
from telomere_path import Genome, write_assembly, write_assembly_and_sha256
from workspace_migration import durable_json


def _make_dna(seed: int, length: int) -> str:
    rng = random.Random(seed)
    # Use chunks to build ~1.2 Mb quickly in pure Python without large memory spikes.
    alphabet = "ACGT"
    block = 8192
    parts = []
    remaining = length
    while remaining > 0:
        n = min(block, remaining)
        parts.append("".join(rng.choices(alphabet, k=n)))
        remaining -= n
    return "".join(parts)


def _write_executable(path: Path, script: str) -> Path:
    path.write_text(script, encoding="utf-8")
    path.chmod(0o755)
    return path


class TestT1AlignmentCachePerf(Case):
    def _setup_fake_tools_and_inputs(self, tag: str, *, sam_payload: bytes):
        work = self.dir / tag
        work.mkdir(parents=True, exist_ok=True)
        ref = work / "ref.fa"
        ref.write_text(">chr1\n" + "ACGT" * 250 + "\n", encoding="ascii")
        fai = work / "ref.fa.fai"
        fai.write_text("chr1\t1000\t6\t1000\t1001\n", encoding="ascii")
        bed = work / "targets.bed"
        bed.write_text("chr1\t0\t1000\n", encoding="ascii")
        reads = work / "reads.fa"
        reads.write_text(">r1\n" + "ACGT" * 50 + "\n", encoding="ascii")
        sam_src = work / "payload.sam"
        sam_src.write_bytes(sam_payload)

        fake_mm = _write_executable(
            work / "fake_minimap2",
            "#!/usr/bin/env bash\n"
            "if [ \"${1:-}\" = \"--version\" ]; then echo '2.28-r1209'; exit 0; fi\n"
            f"cat {sam_src!s}\n",
        )
        fake_st = _write_executable(
            work / "fake_samtools",
            "#!/usr/bin/env bash\n"
            "if [ \"${1:-}\" = \"--version\" ]; then echo 'samtools 1.21'; exit 0; fi\n"
            "cat\n",
        )
        return work, ref, fai, bed, reads, fake_mm, fake_st

    def _sample_sam(self, records: int = 200) -> bytes:
        header = b"@HD\tVN:1.6\tSO:unsorted\n@SQ\tSN:chr1\tLN:1000\n"
        rec = b"r1\t0\tchr1\t1\t60\t20M\t*\t0\t0\tACGTACGTACGTACGTACGT\tIIIIIIIIIIIIIIIIIIII\n"
        return header + rec * records

    def _call(self, cache, work, ref, fai, bed, reads, mm, st, *, threads=4, env=None):
        return cache.get_or_produce(
            ref_fasta=ref,
            ref_fai=fai,
            targets_bed=bed,
            converted_fasta=reads,
            conversion_binding={"inputs": [{"sha256": "a" * 64}]},
            platform="hifi",
            mapper=mm,
            samtools=st,
            mapper_policy={},
            threads=threads,
            parent_lineage={"parent_id": "lgz", "assembly_sha256": "b" * 64},
            target_ends=["chr1.L"],
            cwd=work,
            log_path=work / "commands.log",
            env=env,
        )

    def test_t1_pigz_compression_and_gzip_fallback_parity_and_errors(self):
        sam = self._sample_sam(400)
        work, ref, fai, bed, reads, mm, st = self._setup_fake_tools_and_inputs("t1_write", sam_payload=sam)

        # 1. Producer uses pigz when available (verifying -n -p <= 4 -c args and byte-exact SAM).
        pigz_bin = shutil.which("pigz")
        self.assertIsNotNone(pigz_bin, "pigz must be available in test environment")
        seen_cmds = []
        orig_popen = tac.subprocess.Popen

        def spy_popen(cmd, *args, **kwargs):
            seen_cmds.append(list(cmd))
            return orig_popen(cmd, *args, **kwargs)

        with patch.dict(os.environ, {"CGAT_STRICT_VERIFY": "0"}):
            c_pigz = TelomereAlignmentCache(self.dir / "cache_pigz", compress=True, compresslevel=1)
            with patch("telomere_alignment_cache.subprocess.Popen", side_effect=spy_popen):
                res_pigz = self._call(c_pigz, work, ref, fai, bed, reads, mm, st, threads=8)
            pigz_cmds = [c for c in seen_cmds if c and Path(c[0]).name == "pigz"]
            self.assertEqual(len(pigz_cmds), 1)
            self.assertEqual(pigz_cmds[0][1:], ["-1", "-n", "-p", "4", "-c"])
            with res_pigz.open_stream() as s:
                self.assertEqual(s.read(), sam)
            self.assertEqual(res_pigz.uncompressed_sha256, hashlib.sha256(sam).hexdigest())
            self.assertEqual(res_pigz.stored_sha256, sha256_file(res_pigz.sam_path))

            # 2. Fallback to Python gzip.GzipFile when pigz is unavailable.
            c_gz = TelomereAlignmentCache(self.dir / "cache_gz_fallback", compress=True, compresslevel=1)
            with patch("telomere_alignment_cache._resolve_pigz", return_value=None):
                res_gz = self._call(c_gz, work, ref, fai, bed, reads, mm, st, threads=4)
                with res_gz.open_stream() as s:
                    self.assertIsInstance(s, _OwnedGzipStream)
                    self.assertEqual(s.read(), sam)
            self.assertEqual(res_gz.uncompressed_sha256, res_pigz.uncompressed_sha256)

            # 3. Tight max_cache_bytes under pigz raises CacheQuotaError (never BrokenPipeError) & cleans stage.
            c_cap = TelomereAlignmentCache(self.dir / "cache_pigz_cap", compress=True, max_cache_bytes=16)
            with self.assertRaises(CacheQuotaError):
                self._call(c_cap, work, ref, fai, bed, reads, mm, st, threads=4)
            self.assertEqual([p for p in (self.dir / "cache_pigz_cap").iterdir() if p.name.startswith(".staging-")], [])

            # 4. Non-zero pigz exit code propagates cleanly as RuntimeError and cleans stage.
            bad_pigz = _write_executable(
                work / "bad_pigz",
                "#!/usr/bin/env bash\n"
                "echo 'simulated pigz crash' >&2\n"
                "exit 9\n",
            )
            c_bad = TelomereAlignmentCache(self.dir / "cache_pigz_fail", compress=True)
            with patch("telomere_alignment_cache._resolve_pigz", return_value=str(bad_pigz)):
                with self.assertRaisesRegex(RuntimeError, "pigz failed with exit code 9"):
                    self._call(c_bad, work, ref, fai, bed, reads, mm, st, threads=2)
            self.assertEqual([p for p in (self.dir / "cache_pigz_fail").iterdir() if p.name.startswith(".staging-")], [])

    def test_t1_zero_spool_streaming_pigz_dc_direct_fd_and_strict_tamper(self):
        # Build >1 MiB uncompressed SAM to exercise realistic multi-chunk streaming.
        sam = self._sample_sam(16000)
        self.assertGreater(len(sam), rv.FAST_STAT_MIN_BYTES)
        work, ref, fai, bed, reads, mm, st = self._setup_fake_tools_and_inputs("t1_read", sam_payload=sam)

        with patch.dict(os.environ, {"CGAT_STRICT_VERIFY": "0"}):
            # Compressed: zero-spool pigz -dc reader
            c_gz = TelomereAlignmentCache(self.dir / "cache_read_gz", compress=True)
            res_gz = self._call(c_gz, work, ref, fai, bed, reads, mm, st, threads=4)
            gc.collect()
            fds_before = len(os.listdir("/proc/self/fd"))
            with patch(
                "telomere_alignment_cache._materialize_authenticated_sam_snapshot",
                side_effect=AssertionError("must not spool in non-strict mode"),
            ):
                with res_gz.open_stream() as s:
                    self.assertIsInstance(s, _PigzDecompressStream)
                    self.assertGreaterEqual(s.fileno(), 0)
                    chunks = list(s)
                self.assertEqual(b"".join(chunks), sam)
                # Early close does not fail and leaks zero fds.
                with res_gz.open_stream() as s_early:
                    self.assertEqual(s_early.read(3), b"@HD")
            gc.collect()
            self.assertEqual(len(os.listdir("/proc/self/fd")), fds_before)

            # Corrupt gzip payload with same size raises AlignmentCacheError via pigz -dc non-zero exit.
            corrupt_gz = self.dir / "corrupt.sam.gz"
            orig_bytes = res_gz.sam_path.read_bytes()
            corrupt_gz.write_bytes(orig_bytes[:20] + b"\xff" * (len(orig_bytes) - 20))
            corrupt_res = CachedSamResult(
                key=res_gz.key,
                sam_path=corrupt_gz,
                compressed=True,
                uncompressed_sha256=res_gz.uncompressed_sha256,
                stored_sha256=res_gz.stored_sha256,
                producer_receipt_path=res_gz.producer_receipt_path,
                producer_receipt_sha256=res_gz.producer_receipt_sha256,
                reused=True,
                uncompressed_bytes=res_gz.uncompressed_bytes,
                stored_bytes=len(orig_bytes),
                threads=2,
            )
            with self.assertRaises(AlignmentCacheError):
                with corrupt_res.open_stream() as s_bad:
                    _ = s_bad.read()

            # Uncompressed: direct regular fd with zero spool, rejects size mismatch / bad header / symlink.
            c_plain = TelomereAlignmentCache(self.dir / "cache_read_plain", compress=False)
            res_plain = self._call(c_plain, work, ref, fai, bed, reads, mm, st, threads=2)
            with patch(
                "telomere_alignment_cache._materialize_authenticated_sam_snapshot",
                side_effect=AssertionError("must not spool plain SAM in non-strict mode"),
            ):
                with res_plain.open_stream() as s_plain:
                    self.assertEqual(s_plain.read(), sam)
            self.assertFalse((self.dir / "cache_read_plain" / ".spool").exists())

            bad_len_res = CachedSamResult(
                key=res_plain.key,
                sam_path=res_plain.sam_path,
                compressed=False,
                uncompressed_sha256=res_plain.uncompressed_sha256,
                stored_sha256=res_plain.stored_sha256,
                producer_receipt_path=res_plain.producer_receipt_path,
                producer_receipt_sha256=res_plain.producer_receipt_sha256,
                reused=True,
                uncompressed_bytes=res_plain.uncompressed_bytes,
                stored_bytes=res_plain.stored_bytes + 10,
            )
            with self.assertRaisesRegex(AlignmentCacheError, "length mismatch"):
                bad_len_res.open_stream()

        # Under CGAT_STRICT_VERIFY=1: full authenticated spool + _SamStreamValidator catches tampered bytes!
        with patch.dict(os.environ, {"CGAT_STRICT_VERIFY": "1"}):
            res_gz.sam_path.chmod(0o600)
            # Re-gzip exact same SAM at level 9 (valid gzip, valid SAM, different stored_sha256).
            with res_gz.sam_path.open("wb") as out:
                with gzip.GzipFile(filename="", mode="wb", fileobj=out, mtime=0, compresslevel=9) as gz:
                    gz.write(sam)
            with self.assertRaises(AlignmentCacheError):
                with res_gz.open_stream() as s_strict:
                    s_strict.read(1)

    def test_t1_pigz_dc_v_trailing_garbage_parity(self):
        pigz_bin = shutil.which("pigz")
        self.assertIsNotNone(pigz_bin, "pigz must be available in test environment")
        sam = self._sample_sam(40)
        gz_payload = gzip.compress(sam, compresslevel=1, mtime=0)

        # 1. Clean .sam.gz passes with zero extra I/O and invokes pigz -dc -v.
        clean_path = self.dir / "clean.sam.gz"
        clean_path.write_bytes(gz_payload)
        seen_cmds: list[list[str]] = []
        orig_popen = tac.subprocess.Popen

        def spy_popen(cmd, *args, **kwargs):
            seen_cmds.append(list(cmd))
            return orig_popen(cmd, *args, **kwargs)

        with patch("telomere_alignment_cache.subprocess.Popen", side_effect=spy_popen):
            with tac._open_fast_sam_stream(clean_path, compressed=True, threads=2) as stream:
                self.assertIsInstance(stream, _PigzDecompressStream)
                self.assertEqual(stream.read(), sam)
        self.assertEqual(len(seen_cmds), 1)
        self.assertEqual(seen_cmds[0][1:], ["-dc", "-v", "-p", "2"])

        # 2. Zero-padded .sam.gz (legal trailing NUL bytes only) is accepted.
        zero_pad_path = self.dir / "zero_padded.sam.gz"
        zero_pad_path.write_bytes(gz_payload + b"\x00" * 16)
        with tac._open_fast_sam_stream(zero_pad_path, compressed=True, threads=2) as stream:
            self.assertIsInstance(stream, _PigzDecompressStream)
            self.assertEqual(stream.read(), sam)

        # 3. Arbitrary non-zero trailing garbage is rejected with AlignmentCacheError.
        corrupt_path = self.dir / "trailing_corrupt.sam.gz"
        corrupt_path.write_bytes(gz_payload + b"CORRUPT")
        with self.assertRaises(AlignmentCacheError):
            with tac._open_fast_sam_stream(corrupt_path, compressed=True, threads=2) as stream:
                self.assertIsInstance(stream, _PigzDecompressStream)
                _ = stream.read()

        # 4. Zero-ended trailing garbage (...CORRUPT\x00\x00\x00\x00) is also rejected!
        zero_ended_corrupt_path = self.dir / "trailing_corrupt_zero_end.sam.gz"
        zero_ended_corrupt_path.write_bytes(gz_payload + b"CORRUPT\x00\x00\x00\x00")
        with self.assertRaises(AlignmentCacheError):
            with tac._open_fast_sam_stream(zero_ended_corrupt_path, compressed=True, threads=2) as stream:
                self.assertIsInstance(stream, _PigzDecompressStream)
                _ = stream.read()


class TestT2BatchHardlinkAndStreamHash(Case):
    def _make_large_parent(self, name: str = "large_parent.fa", length: int = 1_100_000):
        parent_fa = self.dir / name
        seq = _make_dna(101, length).encode("ascii")
        parent_fa.write_bytes(b">chr1\n" + seq + b"\n")
        self.assertGreater(parent_fa.stat().st_size, rv.FAST_STAT_MIN_BYTES)
        parent_sha = sha256_file(parent_fa)
        lineage = {
            "parent_id": "lgz",
            "parent_tx": "1" * 64,
            "parent_metrics": {},
            "assembly_sha256": parent_sha,
            "path_sha256": "2" * 64,
            "provenance_sha256": "3" * 64,
            "lgz_sha256": parent_sha,
        }
        return parent_fa, lineage

    def test_t2_zero_accepted_hardlink_fast_path_and_exdev_fallback(self):
        parent_fa, lineage = self._make_large_parent("t2_zero.fa")
        with patch.dict(os.environ, {"CGAT_STRICT_VERIFY": "0"}):
            with Genome(parent_fa, self.dir) as parent:
                sigs = scan(parent, RULES)
                decisions = {
                    end: {
                        "target": True,
                        "decision": "unchanged",
                        "reason": "no_candidate",
                        "before": sigs[end],
                        "after": sigs[end],
                    }
                    for end in ("chr1.L", "chr1.R")
                }
                final = self.dir / "final_zero"
                patch_fa = self.dir / "p_zero" / "patches.fa"
                known_sha = {}
                with (
                    patch("telomere_batch.write_assembly", side_effect=AssertionError("should hardlink")),
                    patch("telomere_batch.write_assembly_and_sha256", side_effect=AssertionError("should hardlink")),
                    patch("telomere_batch.sha256_file", side_effect=AssertionError("should reuse lineage sha")),
                ):
                    materialize(
                        final,
                        patch_fa,
                        parent,
                        lineage,
                        "tel-lgz-degap",
                        {},
                        decisions,
                        RULES,
                        [],
                        {},
                        "a" * 32,
                        assembly_sha_out=known_sha,
                    )
                self.assertEqual((final / "assembly.fa").stat().st_ino, parent_fa.stat().st_ino)
                self.assertEqual(known_sha["assembly.fa"], lineage["assembly_sha256"])

                # Transaction.add + commit with known_hashes skips re-hashing >=1 MiB assembly.fa!
                direct = self.dir / "direct_zero.fa"
                os.link(final / "assembly.fa", direct)
                orig_sha = tc.sha256_file
                hashed_large = []

                def spy_sha(path):
                    p = Path(path)
                    if p.stat().st_size >= rv.FAST_STAT_MIN_BYTES:
                        hashed_large.append(p.name)
                    return orig_sha(p)

                tx = Transaction(self.layout, self.lock, "a" * 32)
                with (
                    patch("telomere_commit.sha256_file", side_effect=spy_sha),
                    patch("refinement_commit.digest", side_effect=spy_sha),
                ):
                    tx.add("05_final/details/telomere/tel-lgz-degap", final, None, known_hashes=known_sha)
                    tx.add("05_final/test.tel-lgz-degap.fa", direct, None, known_hashes=known_sha["assembly.fa"])
                    tx.commit()
                self.assertEqual(hashed_large, [])
                self.assertEqual(
                    self.layout.path("05_final/details/telomere/tel-lgz-degap/assembly.fa").stat().st_ino,
                    parent_fa.stat().st_ino,
                )

                # EXDEV fallback copies cleanly without failing.
                final_exdev = self.dir / "final_exdev"
                patch_exdev = self.dir / "p_exdev" / "patches.fa"
                with patch("telomere_batch.os.link", side_effect=OSError(errno.EXDEV, "cross-device")):
                    materialize(
                        final_exdev,
                        patch_exdev,
                        parent,
                        lineage,
                        "tel-lgz-degap",
                        {},
                        decisions,
                        RULES,
                        [],
                        {},
                        "b" * 32,
                    )
                self.assertNotEqual((final_exdev / "assembly.fa").stat().st_ino, parent_fa.stat().st_ino)
                self.assertEqual(sha256_file(final_exdev / "assembly.fa"), lineage["assembly_sha256"])

    def test_t2_nonempty_accepted_stream_hash_parity_and_commit_no_rehash(self):
        parent_fa, lineage = self._make_large_parent("t2_add.fa")
        additions = {"chr1.L": TRACT * 2}
        with Genome(parent_fa, self.dir) as parent:
            out_legacy = self.dir / "legacy.fa"
            out_stream = self.dir / "stream.fa"
            write_assembly(parent, additions, out_legacy)
            stream_sha = write_assembly_and_sha256(parent, additions, out_stream)
            self.assertEqual(out_stream.read_bytes(), out_legacy.read_bytes())
            self.assertEqual(stream_sha, sha256_file(out_stream))

            with patch.dict(os.environ, {"CGAT_STRICT_VERIFY": "0"}):
                before_sigs = scan(parent, RULES)
                with Genome(out_stream, self.dir) as ext_g:
                    after_sigs = scan(ext_g, RULES)
                decisions = {
                    end: {
                        "target": True,
                        "decision": "accepted" if end == "chr1.L" else "unchanged",
                        "reason": "verified_terminal_addition" if end == "chr1.L" else "no_candidate",
                        "before": before_sigs[end],
                        "after": after_sigs[end],
                    }
                    for end in ("chr1.L", "chr1.R")
                }
                final = self.dir / "final_add"
                patch_fa = self.dir / "p_add" / "patches.fa"
                known_sha = {}
                materialize(
                    final,
                    patch_fa,
                    parent,
                    lineage,
                    "tel-lgz-teloclip",
                    additions,
                    decisions,
                    RULES,
                    [],
                    {},
                    "c" * 32,
                    assembly_sha_out=known_sha,
                )
                self.assertEqual(known_sha["assembly.fa"], stream_sha)

                orig_sha = tc.sha256_file
                hashed_large = []

                def spy_sha(path):
                    p = Path(path)
                    if p.stat().st_size >= rv.FAST_STAT_MIN_BYTES:
                        hashed_large.append(p.name)
                    return orig_sha(p)

                tx = Transaction(self.layout, self.lock, "c" * 32)
                with (
                    patch("telomere_commit.sha256_file", side_effect=spy_sha),
                    patch("refinement_commit.digest", side_effect=spy_sha),
                ):
                    tx.add("05_final/details/telomere/tel-lgz-teloclip", final, None, known_hashes=known_sha)
                    tx.commit()
                self.assertEqual(hashed_large, [])
                self.assertEqual(
                    sha256_file(self.layout.path("05_final/details/telomere/tel-lgz-teloclip/assembly.fa")),
                    stream_sha,
                )


class TestT3AnchorFastSkip(Case):
    def _build_parent_dir(self, name: str, seq_len: int, *, declared_sha: str | None = None):
        pdir = self.dir / name
        pdir.mkdir()
        seq = _make_dna(202, seq_len).encode("ascii")
        (pdir / "assembly.fa").write_bytes(b">chr1\n" + seq + b"\n")
        actual_chr_sha = hashlib.sha256(seq.upper()).hexdigest()
        fp = {
            "schema": "cgat.refined-final-path",
            "chromosomes": [
                {
                    "chr": "chr1",
                    "length": seq_len,
                    "sha256": declared_sha if declared_sha is not None else actual_chr_sha,
                    "segments": [
                        {
                            "segment_id": "seg1",
                            "kind": "contig",
                            "length": seq_len,
                            "source": {
                                "dataset": "d1",
                                "contig": "ctg1",
                                "start": 1,
                                "end": seq_len,
                                "orientation": "+",
                            },
                        }
                    ],
                }
            ],
        }
        durable_json(pdir / "final_path.json", fp)
        (pdir / "sources.tsv").write_text(
            f"dataset\tcontig\tlength\torigin\tfasta_sha256\nd1\tctg1\t{seq_len}\tprimary\t{'4'*64}\n",
            encoding="utf-8",
        )
        lineage = {
            "parent_id": "lgz",
            "parent_tx": "1" * 64,
            "path_sha256": sha256_file(pdir / "final_path.json"),
            "assembly_sha256": sha256_file(pdir / "assembly.fa"),
        }
        return pdir, lineage, actual_chr_sha

    def test_t3_large_genome_skips_interior_hash_in_nonstrict_and_verifies_in_strict(self):
        pdir, lineage, actual_chr_sha = self._build_parent_dir("t3_large", 1_100_000)
        with Genome(pdir / "assembly.fa", self.dir) as genome:
            orig_seq = genome.seq
            observed_spans = []

            def spy_seq(chrom, a, b):
                observed_spans.append((a, b))
                return orig_seq(chrom, a, b)

            with patch.dict(os.environ, {"CGAT_STRICT_VERIFY": "0"}):
                with patch.object(genome, "seq", side_effect=spy_seq):
                    cert_fast = certify_parent_anchors(pdir, genome, lineage)
            self.assertIsNotNone(cert_fast)
            self.assertEqual(cert_fast["chromosomes"][0]["parent_chr_sha256"], actual_chr_sha)
            # Every read slice must be confined to terminal windows (never interior 1 MiB chunk scan!).
            for a, b in observed_spans:
                self.assertLessEqual(b - a, ta.W)

            with patch.dict(os.environ, {"CGAT_STRICT_VERIFY": "1"}):
                cert_strict = certify_parent_anchors(pdir, genome, lineage)
            self.assertEqual(cert_fast, cert_strict)

        # Mismatched declared_sha is caught under CGAT_STRICT_VERIFY=1 on large genome and always on small genome!
        bad_sha = "f" * 64
        pdir_bad, lineage_bad, _ = self._build_parent_dir("t3_large_bad", 1_100_000, declared_sha=bad_sha)
        with Genome(pdir_bad / "assembly.fa", self.dir) as genome_bad:
            with patch.dict(os.environ, {"CGAT_STRICT_VERIFY": "1"}):
                with self.assertRaisesRegex(ValueError, "sha256 disagrees"):
                    certify_parent_anchors(pdir_bad, genome_bad, lineage_bad)

        pdir_small_bad, lineage_small_bad, _ = self._build_parent_dir("t3_small_bad", 10_000, declared_sha=bad_sha)
        with Genome(pdir_small_bad / "assembly.fa", self.dir) as genome_small:
            with patch.dict(os.environ, {"CGAT_STRICT_VERIFY": "0"}):
                with self.assertRaisesRegex(ValueError, "sha256 disagrees"):
                    certify_parent_anchors(pdir_small_bad, genome_small, lineage_small_bad)


class TestT4DeliveryScratchAndFastVerify(Case):
    def _build_bundle(self, tag: str, seq_len: int):
        base = self.dir / tag
        base.mkdir()
        parent_dir = base / "parent"
        parent_dir.mkdir()
        seq = _make_dna(303, seq_len).encode("ascii")
        (parent_dir / "assembly.fa").write_bytes(b">chr1\n" + seq + b"\n")
        durable_json(parent_dir / "final_path.json", {"schema": "cgat.refined-final-path", "chromosomes": []})
        durable_json(parent_dir / "provenance.json", {"schema": "cgat.refinement-publication"})
        (parent_dir / "sources.tsv").write_text("dataset\tcontig\n", encoding="utf-8")

        lineage = {
            "parent_id": "lgz",
            "parent_tx": "1" * 64,
            "assembly_sha256": sha256_file(parent_dir / "assembly.fa"),
            "path_sha256": sha256_file(parent_dir / "final_path.json"),
            "provenance_sha256": sha256_file(parent_dir / "provenance.json"),
        }

        key = "tel-lgz-degap"
        vdir = base / "variant"
        vdir.mkdir()
        # Unchanged variant (exact parent assembly)
        shutil.copyfile(parent_dir / "assembly.fa", vdir / "assembly.fa")
        durable_json(vdir / "final_path.json", {"schema": "cgat.telomere-path.v1", "key": key, "parent": lineage, "additions": {}})
        durable_json(vdir / "provenance.json", {"schema": "cgat.telomere-provenance.v1", "key": key, "parent": lineage})
        (vdir / "ends.tsv").write_text("chrom\tside\n", encoding="utf-8")
        (vdir / "sources.tsv").write_text("origin\tid\tsha256\n", encoding="utf-8")
        vpatch = base / "patches.fa"
        vpatch.write_bytes(b"")

        report_dir = base / "report"
        report_dir.mkdir()
        durable_json(
            report_dir / "comparison.json",
            {
                "schema": "cgat.telomere-comparison",
                "parent": lineage,
                "tools": {"degap": {"status": "published"}},
            },
        )

        zip_path = base / "bundle.zip"
        build_delivery(zip_path, parent_dir, {key: (vdir, vpatch)}, report_dir, lineage)
        return zip_path

    def test_t4_scratch_in_parent_dir_and_fast_verify_for_large_archive(self):
        # 4.2 Mb random DNA compresses to >1.1 MiB in DEFLATE so archive_size >= FAST_STAT_MIN_BYTES.
        with patch.dict(os.environ, {"CGAT_STRICT_VERIFY": "0"}):
            zip_path = self._build_bundle("t4_large", 4_300_000)
            self.assertGreaterEqual(zip_path.stat().st_size, rv.FAST_STAT_MIN_BYTES)

            seen_dirs = []
            orig_tempdir = td.tempfile.TemporaryDirectory

            def spy_tempdir(*args, **kwargs):
                seen_dirs.append(kwargs.get("dir"))
                return orig_tempdir(*args, **kwargs)

            with (
                patch("telomere_delivery.tempfile.TemporaryDirectory", side_effect=spy_tempdir),
                patch("telomere_delivery.Genome", side_effect=AssertionError("must not rebuild in fast mode")),
                patch("telomere_delivery.write_assembly", side_effect=AssertionError("must not rebuild in fast mode")),
            ):
                manifest = verify_delivery(zip_path)
            self.assertEqual(seen_dirs, [zip_path.resolve().parent])
            self.assertEqual(manifest["schema"], "cgat.telomere-server-delivery.v1")

        # Tamper variant assembly_sha256 inside large bundle -> strict mode catches via full rebuild!
        tampered_zip = self.dir / "t4_large_tampered.zip"
        with zipfile.ZipFile(zip_path, "r") as zin, zipfile.ZipFile(tampered_zip, "w", compression=zipfile.ZIP_STORED) as zout:
            for item in zin.infolist():
                data = zin.read(item.filename)
                if item.filename == "manifest.json":
                    m = json.loads(data)
                    m["variants"]["tel-lgz-degap"]["assembly_sha256"] = "0" * 64
                    data = encode_delivery(m)
                zout.writestr(item.filename, data)
        self.assertGreaterEqual(tampered_zip.stat().st_size, rv.FAST_STAT_MIN_BYTES)
        # Fast mode (>=1 MiB, non-strict) also catches 0-edit assembly_sha256 != parent_sha at zero extra I/O!
        with patch.dict(os.environ, {"CGAT_STRICT_VERIFY": "0"}):
            with (
                patch("telomere_delivery.Genome", side_effect=AssertionError("must not rebuild in fast mode")),
                patch("telomere_delivery.write_assembly", side_effect=AssertionError("must not rebuild in fast mode")),
            ):
                with self.assertRaisesRegex(ValueError, "delivered FASTA cannot be reconstructed"):
                    verify_delivery(tampered_zip)
        with patch.dict(os.environ, {"CGAT_STRICT_VERIFY": "1"}):
            with self.assertRaisesRegex(ValueError, "cannot be reconstructed"):
                verify_delivery(tampered_zip)

        # Small archive (< 1 MiB) retains full rebuild validation even in non-strict mode and still avoids /tmp.
        small_zip = self._build_bundle("t4_small", 5000)
        self.assertLess(small_zip.stat().st_size, rv.FAST_STAT_MIN_BYTES)
        seen_small_dirs = []
        orig_tempdir = td.tempfile.TemporaryDirectory

        def spy_small_tempdir(*args, **kwargs):
            seen_small_dirs.append(kwargs.get("dir"))
            return orig_tempdir(*args, **kwargs)

        with patch.dict(os.environ, {"CGAT_STRICT_VERIFY": "0"}):
            with patch("telomere_delivery.tempfile.TemporaryDirectory", side_effect=spy_small_tempdir):
                verify_delivery(small_zip)
            self.assertEqual(seen_small_dirs, [small_zip.resolve().parent])

            tampered_small = self.dir / "t4_small_tampered.zip"
            with zipfile.ZipFile(small_zip, "r") as zin, zipfile.ZipFile(tampered_small, "w") as zout:
                for item in zin.infolist():
                    data = zin.read(item.filename)
                    if item.filename == "manifest.json":
                        m = json.loads(data)
                        m["variants"]["tel-lgz-degap"]["assembly_sha256"] = "0" * 64
                        data = encode_delivery(m)
                    zout.writestr(item.filename, data)
            with self.assertRaisesRegex(ValueError, "cannot be reconstructed"):
                verify_delivery(tampered_small)


if __name__ == "__main__":
    unittest.main()
