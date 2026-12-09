"""Focused unit tests for Block 5 report & delivery optimizations (B5-1 ~ B5-3)."""
from __future__ import annotations

import gzip
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest
from unittest.mock import patch

PROJECT = Path(__file__).resolve().parents[2]
TOOLS = PROJECT / "server/tools"
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

import delivery_archive as da  # noqa: E402
import run_orchestration as contract  # noqa: E402
import runtime_verification as rv  # noqa: E402
import server_report_collect as collect  # noqa: E402
import server_report_io as report_io  # noqa: E402


def _reference_fasta_stats(path: Path, *, gap_positions=False, short_masks=False) -> dict:
    """Reference implementation matching the original line-by-line text-mode fasta_stats."""
    records = []
    current = None
    n_run = 0

    def finish_gap(end):
        nonlocal n_run
        if current is not None and n_run >= 100:
            current["gap_count"] += 1
            current["gap_bp"] += n_run
            if gap_positions:
                current["gap_intervals"].append([end - n_run, end])
        elif short_masks and n_run:
            current["short_mask_count"] += 1
        n_run = 0

    with path.open(encoding="ascii") as handle:
        for raw in handle:
            if raw.startswith(">"):
                finish_gap(current["length_bp"] if current else 0)
                name = raw[1:].split()[0]
                current = {"sequence": name, "length_bp": 0, "n_bp": 0,
                           "gap_count": 0, "gap_bp": 0}
                if short_masks:
                    current["short_mask_count"] = 0
                if gap_positions:
                    current["gap_intervals"] = []
                records.append(current)
                continue
            sequence = "".join(raw.split()).upper()
            if not sequence:
                continue
            if current is None:
                raise ValueError(f"FASTA sequence has no header: {path}")
            offset = current["length_bp"]
            current["length_bp"] += len(sequence)
            current["n_bp"] += sequence.count("N")
            for match in re.finditer(r"N+|[^N]+", sequence):
                if match[0][0] == "N":
                    n_run += len(match[0])
                else:
                    finish_gap(offset + match.start())
    finish_gap(current["length_bp"] if current else 0)
    lengths = sorted((row["length_bp"] for row in records), reverse=True)
    total = sum(lengths)
    cumulative = 0
    n50 = 0
    for length in lengths:
        cumulative += length
        if cumulative * 2 >= total:
            n50 = length
            break
    return {
        "sequence_count": len(records),
        "length_bp": total,
        "n_bp": sum(row["n_bp"] for row in records),
        "gap_count": sum(row["gap_count"] for row in records),
        "gap_bp": sum(row["gap_bp"] for row in records),
        "n50_bp": n50,
        "gap_definition": "maximal consecutive N/n runs of at least 100 bp",
        "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
        "sequences": records,
    }


class FastFastaStatsTests(unittest.TestCase):
    """B5-1a: single-pass binary fasta_stats parity & zero second-read digest."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def test_parity_across_gaps_short_masks_crlf_mixed_case_and_chunk_boundaries(self):
        fasta = self.root / "complex.fa"
        payload = (
            b"   \r\n"
            b">chr1 desc with > symbol\r\n"
            b"ACGTACGT acgt\tACGT\r\n"
            b"AA" + b"N" * 60 + b"\r\n"
            b"n" * 40 + b"CC" + b"n" * 15 + b"GG\n"
            b"ACGTACGTACGTACGT\n"
            b"N" * 100 + b"\n"
            b"N" * 20 + b"\n"
            b">empty_seq\n"
            b">chr2\n"
            + b"N" * 99 + b"A" + b"n" * 100 + b"T\n"
            b">chr3\n"
            b"acgtacgt\n"
            b"ACGTACGT"  # no trailing newline
        )
        fasta.write_bytes(payload)

        for gap_positions in (False, True):
            for short_masks in (False, True):
                expected = _reference_fasta_stats(
                    fasta, gap_positions=gap_positions, short_masks=short_masks
                )
                for chunk_size in (report_io._FASTA_CHUNK_BYTES, 37, 13, 7):
                    with self.subTest(
                        gap_positions=gap_positions,
                        short_masks=short_masks,
                        chunk_size=chunk_size,
                    ):
                        with (
                            patch.object(report_io, "_FASTA_CHUNK_BYTES", chunk_size),
                            patch.object(
                                report_io,
                                "digest",
                                side_effect=AssertionError("fasta_stats must not call digest()"),
                            ),
                        ):
                            actual = report_io.fasta_stats(
                                fasta, gap_positions=gap_positions, short_masks=short_masks
                            )
                        self.assertEqual(actual, expected)

    def test_n_free_fast_path_and_error_parity(self):
        n_free = self.root / "nfree.fa"
        n_free.write_bytes(b">c1\n" + (b"ACGTACGTACGTACGT\n" * 200))
        with patch.object(
            report_io, "digest", side_effect=AssertionError("second pass digest called")
        ):
            actual = report_io.fasta_stats(n_free, gap_positions=True, short_masks=True)
        self.assertEqual(actual, _reference_fasta_stats(n_free, gap_positions=True, short_masks=True))

        no_header = self.root / "no_header.fa"
        no_header.write_bytes(b"ACGT\n>c1\nACGT\n")
        with self.assertRaisesRegex(ValueError, "no header"):
            report_io.fasta_stats(no_header)

        non_ascii = self.root / "non_ascii.fa"
        non_ascii.write_bytes(b">c1\nACGT\xff\n")
        with self.assertRaises(UnicodeDecodeError):
            report_io.fasta_stats(non_ascii)

        empty = self.root / "empty.fa"
        empty.write_bytes(b"")
        self.assertEqual(report_io.fasta_stats(empty), _reference_fasta_stats(empty))
        self.assertIsNone(report_io.fasta_stats(self.root / "missing.fa"))


class StampCachedSequenceStatsTests(unittest.TestCase):
    """B5-1b: O(1) stamp-cached sequence_stats on >= 1 MiB FASTA & single-pass miss."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        contract._SHA256_CACHE.clear()
        self.large_fasta = self.root / "genome.fa"
        # > 1 MiB FASTA with a multi-line N gap
        body = (b"ACGT" * 20 + b"\n") * 14000
        self.large_fasta.write_bytes(
            b">chr1\n" + body + b"N" * 60 + b"\n" + b"n" * 50 + b"ACGT\n"
        )
        self.assertGreaterEqual(self.large_fasta.stat().st_size, rv.FAST_STAT_MIN_BYTES)

    def test_single_pass_miss_and_zero_read_hit_in_non_strict_mode(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("CGAT_STRICT_VERIFY", None)
            # First call (miss): zero digest() calls, single fasta_stats() pass.
            with (
                patch.object(collect, "digest", side_effect=AssertionError("miss must not call digest()")),
                patch.object(collect, "fasta_stats", wraps=collect.fasta_stats) as parse,
            ):
                first = collect.sequence_stats(self.root, self.large_fasta, gap_positions=True)
            self.assertEqual(parse.call_count, 1)
            self.assertEqual(first["sha256"], hashlib.sha256(self.large_fasta.read_bytes()).hexdigest())
            self.assertEqual(first["gap_count"], 1)

            # Second call (hit) after clearing process hash memo: ZERO digest & ZERO fasta_stats!
            contract._SHA256_CACHE.clear()
            with (
                patch.object(collect, "digest", side_effect=AssertionError("O(1) hit called digest()")),
                patch.object(contract, "_sha256_read", side_effect=AssertionError("O(1) hit hashed file")),
                patch.object(collect, "fasta_stats", side_effect=AssertionError("O(1) hit reparsed FASTA")),
            ):
                second = collect.sequence_stats(self.root, self.large_fasta, gap_positions=True)
            self.assertEqual(second, first)

    def test_invalidation_on_mtime_and_size_change_and_strict_verify_tamper(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("CGAT_STRICT_VERIFY", None)
            first = collect.sequence_stats(self.root, self.large_fasta)

            # mtime-only change: re-hashes content, reuses stats without reparsing, updates stamp.
            st = self.large_fasta.stat()
            os.utime(self.large_fasta, ns=(st.st_atime_ns, st.st_mtime_ns + 2_000_000))
            contract._SHA256_CACHE.clear()
            with (
                patch.object(collect, "fasta_stats", side_effect=AssertionError("content-equal FASTA reparsed")),
                patch.object(contract, "_sha256_read", wraps=contract._sha256_read) as reads,
            ):
                reused = collect.sequence_stats(self.root, self.large_fasta)
            self.assertEqual(reused, first)
            self.assertEqual(reads.call_count, 1)

            # Subsequent call hits updated stamp with zero reads.
            contract._SHA256_CACHE.clear()
            with (
                patch.object(collect, "digest", side_effect=AssertionError("hit called digest")),
                patch.object(collect, "fasta_stats", side_effect=AssertionError("hit called fasta_stats")),
            ):
                self.assertEqual(collect.sequence_stats(self.root, self.large_fasta), first)

            # Content & size change invalidates cache and recomputes.
            with self.large_fasta.open("ab") as handle:
                handle.write(b"ACGTACGT\n")
            with patch.object(collect, "fasta_stats", wraps=collect.fasta_stats) as parse:
                updated = collect.sequence_stats(self.root, self.large_fasta)
            self.assertEqual(parse.call_count, 1)
            self.assertEqual(updated["length_bp"], first["length_bp"] + 8)
            self.assertNotEqual(updated["sha256"], first["sha256"])

            # Strict verify mode: always verifies SHA-256 and catches same-size tamper even if stamp matches.
            st2 = self.large_fasta.stat()
            raw = self.large_fasta.read_bytes()
            tampered = raw.replace(b"N" * 60, b"A" * 60, 1)
            self.assertEqual(len(tampered), len(raw))
            self.large_fasta.write_bytes(tampered)
            os.utime(self.large_fasta, ns=(st2.st_atime_ns, st2.st_mtime_ns))
            # Force cached source_stamp to match the tampered file's signature so ONLY strict SHA check catches it.
            cache_file = next((self.root / ".run_all/report-statistics").glob("*.json"))
            record = json.loads(cache_file.read_text(encoding="utf-8"))
            record["source_stamp"] = list(contract.file_signature(self.large_fasta))
            cache_file.write_text(json.dumps(record), encoding="utf-8")

            contract._SHA256_CACHE.clear()
            with patch.dict(os.environ, {"CGAT_STRICT_VERIFY": "1"}):
                with (
                    patch.object(contract, "_sha256_read", wraps=contract._sha256_read) as reads,
                    patch.object(collect, "fasta_stats", wraps=collect.fasta_stats) as parse,
                ):
                    strict_res = collect.sequence_stats(self.root, self.large_fasta)
            self.assertEqual(reads.call_count, 1)
            self.assertEqual(parse.call_count, 1)
            self.assertEqual(strict_res["gap_count"], 0)
            self.assertNotEqual(strict_res["sha256"], updated["sha256"])


class PigzDecompressionTests(unittest.TestCase):
    """B5-2: pigz -dc parallel decompression + fallback in attach_tar_report & validate_tar_archive."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def _make_source_archive(self) -> tuple[Path, Path, list[Path]]:
        ws = self.root / "sample_ws"
        staging = self.root / "staging" / ws.name
        staging.mkdir(parents=True)
        (staging / "assembly.fa").write_bytes(b">chr1\n" + (b"ACGT" * 20000) + b"\n")
        (staging / "notes.txt").write_text("payload ok\n", encoding="utf-8")
        source = self.root / "sample_ws.tar.gz"
        da.create_archive(staging, source, "tar.gz", 2)

        report_dir = ws / "report"
        report_dir.mkdir(parents=True)
        report_files = []
        for name in ("manifest.json", "report.html"):
            p = report_dir / name
            p.write_text(f"content:{name}\n", encoding="utf-8")
            report_files.append(p)
        return ws, source, report_files

    def test_attach_tar_report_pigz_and_fallback(self):
        real_pigz = shutil.which("pigz")
        self.assertIsNotNone(real_pigz, "pigz must be installed in test environment")
        ws, source, report_files = self._make_source_archive()

        # 1. pigz -dc path
        out_pigz = self.root / "attached_pigz.tar.gz"
        seen_cmds = []
        real_popen = subprocess.Popen

        def spy_popen(cmd, *args, **kwargs):
            seen_cmds.append(list(cmd))
            return real_popen(cmd, *args, **kwargs)

        with patch.object(da.subprocess, "Popen", side_effect=spy_popen):
            sha_pigz = da.attach_tar_report(source, out_pigz, ws, report_files, threads=8)

        self.assertEqual(sha_pigz, hashlib.sha256(out_pigz.read_bytes()).hexdigest())
        self.assertTrue(
            any(cmd[0] == real_pigz and "-dc" in cmd and "-p" in cmd and cmd[cmd.index("-p") + 1] == "4" for cmd in seen_cmds),
            f"expected pigz -dc -p 4 invocation, got {seen_cmds}",
        )
        required = {
            f"{ws.name}/assembly.fa",
            f"{ws.name}/notes.txt",
            f"{ws.name}/report/manifest.json",
            f"{ws.name}/report/report.html",
        }
        self.assertEqual(da.validate_tar_archive(out_pigz, required), sha_pigz)

        # 2. Fallback path in attach_tar_report (pigz=None for decompress, real pigz for _write_tar_gz)
        out_fallback = self.root / "attached_fallback.tar.gz"
        which_calls = 0

        def selective_which(name):
            nonlocal which_calls
            if name == "pigz":
                which_calls += 1
                return None if which_calls == 1 else real_pigz
            return shutil.which(name)

        with patch.object(da.shutil, "which", side_effect=selective_which):
            sha_fb = da.attach_tar_report(source, out_fallback, ws, report_files, threads=2)
        self.assertEqual(sha_fb, hashlib.sha256(out_fallback.read_bytes()).hexdigest())
        self.assertEqual(da.validate_tar_archive(out_fallback, required), sha_fb)

        # 3. Corrupt source archive raises gzip.BadGzipFile during attach_tar_report
        corrupt = self.root / "corrupt.tar.gz"
        data = bytearray(source.read_bytes())
        data[-8] ^= 1
        corrupt.write_bytes(data)
        with self.assertRaises(gzip.BadGzipFile):
            da.attach_tar_report(corrupt, self.root / "should_fail.tar.gz", ws, report_files, threads=2)

    def test_validate_tar_archive_pigz_and_fallback_and_errors(self):
        real_pigz = shutil.which("pigz")
        self.assertIsNotNone(real_pigz)
        ws, source, _ = self._make_source_archive()

        # Append legal trailing zero padding after gzip trailer; SHA must include all bytes.
        padded = self.root / "padded.tar.gz"
        padded.write_bytes(source.read_bytes() + bytes(1024))
        expected_sha = contract.sha256_file(padded)
        required = {f"{ws.name}/assembly.fa", f"{ws.name}/notes.txt"}

        # pigz -dc path (2-arg signature AND explicit threads arg)
        seen_cmds = []
        real_popen = subprocess.Popen

        def spy_popen(cmd, *args, **kwargs):
            seen_cmds.append(list(cmd))
            return real_popen(cmd, *args, **kwargs)

        with patch.object(da.subprocess, "Popen", side_effect=spy_popen):
            sha_default = da.validate_tar_archive(padded, required)
            sha_threaded = da.validate_tar_archive(padded, required, threads=2)
        self.assertEqual(sha_default, expected_sha)
        self.assertEqual(sha_threaded, expected_sha)
        self.assertTrue(any(cmd[0] == real_pigz and "-dc" in cmd for cmd in seen_cmds))

        # Python gzip fallback path
        with patch.object(da.shutil, "which", return_value=None):
            sha_fb = da.validate_tar_archive(padded, required)
        self.assertEqual(sha_fb, expected_sha)

        # Corrupt CRC, truncated archive, missing required member, duplicate member — on BOTH paths
        corrupt_crc = self.root / "corrupt_crc.tar.gz"
        crc_bytes = bytearray(source.read_bytes())
        crc_bytes[-8] ^= 1
        corrupt_crc.write_bytes(crc_bytes)

        truncated = self.root / "truncated.tar.gz"
        truncated.write_bytes(source.read_bytes()[: max(32, source.stat().st_size // 2)])

        dup_tar = self.root / "dup.tar.gz"
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w") as tf:
            for _ in range(2):
                info = tarfile.TarInfo("dup/file.txt")
                payload = b"hello"
                info.size = len(payload)
                tf.addfile(info, io.BytesIO(payload))
        dup_tar.write_bytes(gzip.compress(buf.getvalue()))

        for mode, which_ret in (("pigz", real_pigz), ("fallback", None)):
            with self.subTest(mode=mode), patch.object(da.shutil, "which", return_value=which_ret):
                with self.assertRaises(gzip.BadGzipFile):
                    da.validate_tar_archive(corrupt_crc, required)
                with self.assertRaises((gzip.BadGzipFile, OSError, EOFError)):
                    da.validate_tar_archive(truncated, required)
                with self.assertRaisesRegex(ValueError, "missing embedded report"):
                    da.validate_tar_archive(source, required | {f"{ws.name}/does_not_exist"})
                with self.assertRaisesRegex(ValueError, "duplicate delivery member"):
                    da.validate_tar_archive(dup_tar, {"dup/file.txt"})


class CachedPafSummaryTests(unittest.TestCase):
    """B5-3: stamp-cached persistent paf_summary."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.paf = self.root / "runs/ds_vs_ref/result.paf"
        self.paf.parent.mkdir(parents=True)
        self.paf.write_text(
            "q1\t200\t0\t70\t+\tref1\t500\t0\t70\t70\t70\t60\n"
            "q1\t200\t30\t100\t+\tref1\t500\t30\t100\t70\t70\t60\n"
            "q2\t100\t10\t60\t-\tref1\t500\t100\t150\t50\t50\t60\n",
            encoding="utf-8",
        )

    def test_cache_hit_parity_invalidation_and_strict_mode(self):
        expected = collect.paf_summary(self.paf)
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("CGAT_STRICT_VERIFY", None)
            # First call populates cache
            with patch.object(collect, "paf_summary", wraps=collect.paf_summary) as scan:
                first = collect.cached_paf_summary(self.root, self.paf)
            self.assertEqual(scan.call_count, 1)
            self.assertEqual(first, expected)

            rel = "runs/ds_vs_ref/result.paf"
            cache_file = (
                self.root
                / ".run_all/report-statistics"
                / f"paf-{hashlib.sha256(rel.encode()).hexdigest()}.json"
            )
            self.assertTrue(cache_file.is_file())

            # Second call hits cache with ZERO paf_summary reads!
            with patch.object(collect, "paf_summary", side_effect=AssertionError("cached PAF was re-read")):
                second = collect.cached_paf_summary(self.root, self.paf)
            self.assertEqual(second, expected)

            # Mutating returned dict must not poison future cache hits.
            second["unaligned_query_count"] = 99
            with patch.object(collect, "paf_summary", side_effect=AssertionError("cached PAF was re-read")):
                third = collect.cached_paf_summary(self.root, self.paf)
            self.assertEqual(third, expected)
            self.assertNotIn("unaligned_query_count", third)

            # Modification (size / mtime change) invalidates cache.
            self.paf.write_text(
                self.paf.read_text(encoding="utf-8")
                + "q2\t100\t50\t90\t+\tref1\t500\t150\t190\t40\t40\t60\n",
                encoding="utf-8",
            )
            expected_after = collect.paf_summary(self.paf)
            with patch.object(collect, "paf_summary", wraps=collect.paf_summary) as scan:
                fourth = collect.cached_paf_summary(self.root, self.paf)
            self.assertEqual(scan.call_count, 1)
            self.assertEqual(fourth, expected_after)

            # Strict verify mode bypasses stamp cache and re-reads PAF.
            with patch.dict(os.environ, {"CGAT_STRICT_VERIFY": "1"}):
                with patch.object(collect, "paf_summary", wraps=collect.paf_summary) as scan:
                    strict_val = collect.cached_paf_summary(self.root, self.paf)
            self.assertEqual(scan.call_count, 1)
            self.assertEqual(strict_val, expected_after)

    def test_empty_missing_and_workspace_escape(self):
        self.assertEqual(
            collect.cached_paf_summary(self.root, self.root / "missing.paf"),
            {"available": False, "alignment_count": None},
        )
        empty_paf = self.root / "runs/empty.paf"
        empty_paf.write_bytes(b"")
        expected_empty = collect.paf_summary(empty_paf)
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("CGAT_STRICT_VERIFY", None)
            self.assertEqual(collect.cached_paf_summary(self.root, empty_paf), expected_empty)
            with patch.object(collect, "paf_summary", side_effect=AssertionError("empty PAF re-read")):
                self.assertEqual(collect.cached_paf_summary(self.root, empty_paf), expected_empty)

        # Workspace escape check
        with tempfile.TemporaryDirectory() as outside:
            other_root = self.root / "escaped_ws"
            (other_root / "runs").mkdir(parents=True)
            paf_file = other_root / "runs/a.paf"
            paf_file.write_bytes(b"")
            (other_root / ".run_all").symlink_to(outside, target_is_directory=True)
            with self.assertRaisesRegex(ValueError, "escapes"):
                collect.cached_paf_summary(other_root, paf_file)


if __name__ == "__main__":
    unittest.main()
