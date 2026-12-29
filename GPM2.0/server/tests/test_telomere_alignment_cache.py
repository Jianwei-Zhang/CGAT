from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import errno
import fcntl
import gc
import gzip
import hashlib
import json
import os
from pathlib import Path
import random
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import types
import unittest
from unittest.mock import patch

_TESTS_DIR = str(Path(__file__).resolve().parent)
_TOOLS_DIR = str(Path(__file__).resolve().parents[1] / "tools")
for _p in (_TESTS_DIR, _TOOLS_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from refinement_reads import prepare_fasta
from refinement_read_subtraction import _load_degap_modules, prepare_read_subtraction
from telomere_admission import admit
from telomere_alignment_cache import (
    AlignmentCacheError,
    CacheQuotaError,
    TelomereAlignmentCache,
    validate_producer_receipt,
)
from telomere_fixture import Case, RULES
from telomere_path import Genome
from telomere_recipes import (
    _cleanup_consumer_partials,
    _persist_durable_producer_receipt,
    _run_consumer_pipeline,
    alignment_cache_producer_threads,
    execute as execute_tel_recipe,
    prewarm_alignment_cache,
    verify_committed_bam_pair,
)
from workspace_layout import initialize_workspace


def _make_dna(seed: int, length: int) -> str:
    rng = random.Random(seed)
    return "".join(rng.choices("ACGT", k=length))


def _write_executable(path: Path, script: str) -> Path:
    path.write_text(script, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


def _managed_bin(name: str) -> Path:
    candidate = Path(sys.prefix) / "bin" / name
    if candidate.is_file():
        return candidate
    found = shutil.which(name)
    if not found:
        raise RuntimeError(f"required test binary not found: {name}")
    return Path(found)


def _samtools_pysam_shim(samtools_bin: Path):
    """Minimal read-only pysam.AlignmentFile backed by real `samtools view` when pysam is absent."""
    cigar_ops = {"M": 0, "I": 1, "D": 2, "N": 3, "S": 4, "H": 5, "P": 6, "=": 7, "X": 8}
    cigar_re = re.compile(r"(\d+)([MIDNSHP=X])")

    class _Record:
        def __init__(self, fields: list[str]):
            self.query_name = fields[0]
            flag = int(fields[1])
            self.is_reverse = bool(flag & 0x10)
            self.is_secondary = bool(flag & 0x100)
            self.is_supplementary = bool(flag & 0x800)
            self.reference_start = int(fields[3]) - 1
            self.mapping_quality = int(fields[4])
            self.cigartuples = [(cigar_ops[op], int(n)) for n, op in cigar_re.findall(fields[5])]
            ref_consumed = sum(length for op, length in self.cigartuples if op in (0, 2, 3, 7, 8))
            self.reference_end = self.reference_start + ref_consumed
            self.query_sequence = None if fields[9] == "*" else fields[9]

    class _AlignmentFile:
        def __init__(self, bam_path, _mode="rb"):
            self._bam = str(bam_path)

        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return None

        def fetch(self, chrom: str, start: int, end: int):
            region = f"{chrom}:{start + 1}-{end}"
            out = subprocess.check_output([str(samtools_bin), "view", self._bam, region], text=True)
            for line in out.splitlines():
                if line:
                    yield _Record(line.split("\t"))

    mod = types.ModuleType("pysam")
    mod.AlignmentFile = _AlignmentFile
    return mod


class TestTelomereAlignmentCache(Case):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        # Consumer overlays restore sys.modules. Import the real read store
        # before those overlays so NumPy extensions are never reinitialized.
        _load_degap_modules()

    def setUp(self):
        super().setUp()
        self.minimap2 = _managed_bin("minimap2")
        self.samtools = _managed_bin("samtools")
        self.chr1 = _make_dna(101, 6000)
        self.chr2 = _make_dna(202, 6000)
        self.ref_bytes = f">chr1 synthetic\n{self.chr1}\n>chr2 synthetic\n{self.chr2}\n".encode("ascii")

        # Synthetic reads: terminal overhang reads + internal/chimeric supplementary read.
        telo = "TTAGGG" * 30
        read1 = telo + self.chr1[:1500]
        read2 = self.chr1[-1500:] + telo
        read3 = self.chr2[:1200] + self.chr1[200:1400]
        self.raw_reads = self.dir / "synthetic_hifi.fa"
        self.raw_reads.write_text(
            f">m1/100/ccs\n{read1}\n>m2/200/ccs\n{read2}\n>m3/300/ccs\n{read3}\n",
            encoding="ascii",
        )
        self.conv = prepare_fasta([str(self.raw_reads)], self.dir / "conv_cache")
        self.converted_fasta = Path(self.conv["fasta"])
        self.lineage = {
            "parent_id": "lgz",
            "assembly_sha256": hashlib.sha256(self.ref_bytes).hexdigest(),
        }
        self.targets = ["chr1.L", "chr1.R", "chr2.L"]

    def _prepare_job(self, name: str, *, bed_lines: list[str] | None = None, ref_bytes: bytes | None = None) -> tuple[Path, Path, Path, Path]:
        job = self.dir / name
        job.mkdir(parents=True, exist_ok=True)
        ref = job / "ref.fa"
        ref.write_bytes(self.ref_bytes if ref_bytes is None else ref_bytes)
        # Consumer copies of the same parent preserve its timestamp.
        os.utime(ref, ns=(123456789, 123456789))
        subprocess.run([str(self.samtools), "faidx", "ref.fa"], cwd=job, check=True)
        fai = job / "ref.fa.fai"
        bed = job / "targets.bed"
        lines = bed_lines if bed_lines is not None else ["chr1\t0\t6000\n", "chr2\t0\t6000\n"]
        bed.write_text("".join(lines), encoding="ascii")
        return job, ref, fai, bed

    def _direct_sam(self, job: Path, *, platform: str = "hifi", extra_flags: list[str] | None = None, threads: int = 1) -> bytes:
        flags = extra_flags or []
        p1 = subprocess.Popen(
            [
                str(self.minimap2),
                "-ax",
                "map-" + platform,
                "-I",
                "8G",
                *flags,
                "-t",
                str(threads),
                "ref.fa",
                str(self.converted_fasta),
            ],
            cwd=job,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        assert p1.stdout is not None
        p2 = subprocess.Popen(
            [str(self.samtools), "view", "-h", "-L", "targets.bed", "-"],
            cwd=job,
            stdin=p1.stdout,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        p1.stdout.close()
        out, _ = p2.communicate()
        p1.communicate()
        self.assertEqual(p1.returncode, 0)
        self.assertEqual(p2.returncode, 0)
        return out

    def _call_cache(
        self,
        cache: TelomereAlignmentCache,
        job: Path,
        ref: Path,
        fai: Path,
        bed: Path,
        *,
        platform: str = "hifi",
        mapper: Path | None = None,
        samtools: Path | None = None,
        mapper_policy: dict | None = None,
        threads: int = 1,
        conversion_binding: dict | None = None,
        parent_lineage: dict | None = None,
        target_ends: list[str] | None = None,
        converted_fasta: Path | None = None,
        env: dict[str, str] | None = None,
        expected_receipt_sha256: str | None = None,
    ):
        return cache.get_or_produce(
            ref_fasta=ref,
            ref_fai=fai,
            targets_bed=bed,
            converted_fasta=converted_fasta or self.converted_fasta,
            conversion_binding=conversion_binding if conversion_binding is not None else self.conv["binding"],
            platform=platform,
            mapper=mapper or self.minimap2,
            samtools=samtools or self.samtools,
            mapper_policy=mapper_policy if mapper_policy is not None else {},
            threads=threads,
            parent_lineage=parent_lineage if parent_lineage is not None else self.lineage,
            target_ends=target_ends if target_ends is not None else self.targets,
            cwd=job,
            log_path=job / "commands.log",
            env=env,
            expected_receipt_sha256=expected_receipt_sha256,
        )

    def test_warm_cache_retries_slow_version_probe_but_never_skips_verification(self):
        cache = TelomereAlignmentCache(self.dir / "cache")
        job = self._prepare_job("consumer")
        cold = self._call_cache(cache, *job)
        run = subprocess.run
        timeouts = []
        failures = 1

        def slow_samtools(cmd, **kwargs):
            if cmd == [str(self.samtools.resolve()), "--version"]:
                timeouts.append(kwargs["timeout"])
                if len(timeouts) <= failures:
                    raise subprocess.TimeoutExpired(cmd, kwargs["timeout"])
            return run(cmd, **kwargs)

        with patch("telomere_alignment_cache.subprocess.run", side_effect=slow_samtools):
            warm = self._call_cache(cache, *job)
        self.assertTrue(warm.reused)
        self.assertEqual(warm.sam_path, cold.sam_path)
        self.assertEqual(len(timeouts), 2)
        self.assertGreater(timeouts[0], 5)
        self.assertGreater(timeouts[1], timeouts[0])

        timeouts.clear()
        failures = 2
        with patch("telomere_alignment_cache.subprocess.run", side_effect=slow_samtools):
            with self.assertRaisesRegex(AlignmentCacheError, "samtools version: timed out after 2 attempts"):
                self._call_cache(cache, *job)
        self.assertEqual(len(timeouts), 2)
        self.assertTrue(self._call_cache(cache, *job).reused)

    def test_fast_stream_uses_linked_scratch_without_spooling_or_directory_census(self):
        with patch.dict(os.environ, {"CGAT_STRICT_VERIFY": "0"}):
            physical = self.dir / "real-scratch"
            physical.mkdir()
            scratch = self.dir / "linked-scratch"
            scratch.symlink_to(physical, target_is_directory=True)
            cache = TelomereAlignmentCache(scratch)
            job, ref, fai, bed = self._prepare_job("linked")
            cold = self._call_cache(cache, job, ref, fai, bed)
            (cold.sam_path.parent / ".nfs123").touch()
            with patch("telomere_alignment_cache._materialize_authenticated_sam_snapshot", side_effect=AssertionError("spool")):
                warm = self._call_cache(cache, job, ref, fai, bed)
                self.assertTrue(warm.reused)
                with warm.open_stream() as stream:
                    self.assertEqual(stream.read(), self._direct_sam(job))
            self.assertFalse((physical / ".spool").exists())

    def test_bit_exact_sam_cold_warm_and_direct_plus_receipt_validation(self):
        for platform in ("hifi", "ont"):
            job_direct, _, _, _ = self._prepare_job(f"direct_job_{platform}")
            direct_sam = self._direct_sam(job_direct, platform=platform)
            self.assertTrue(direct_sam.startswith(b"@HD\t"))
            self.assertIn(b"@PG\tID:minimap2\t", direct_sam)
            self.assertIn(b"@PG\tID:samtools\t", direct_sam)
            non_header = [line for line in direct_sam.splitlines() if not line.startswith(b"@")]
            self.assertGreater(len(non_header), 0)

            cache_gz = TelomereAlignmentCache(self.dir / f"cache_gz_{platform}", compress=True)
            job1, ref1, fai1, bed1 = self._prepare_job(f"job_cold_{platform}")
            cold = self._call_cache(cache_gz, job1, ref1, fai1, bed1, platform=platform)
            self.assertFalse(cold.reused)
            self.assertTrue(cold.compressed)
            self.assertEqual(cold.sam_path.name, "alignment.sam.gz")
            with cold.open_stream() as stream:
                cold_sam = stream.read()
            self.assertEqual(cold_sam, direct_sam)
            self.assertEqual(cold.uncompressed_sha256, hashlib.sha256(direct_sam).hexdigest())
            self.assertEqual(cold.stored_sha256, hashlib.sha256(cold.sam_path.read_bytes()).hexdigest())

            job2, ref2, fai2, bed2 = self._prepare_job(f"job_warm_{platform}")
            warm = self._call_cache(cache_gz, job2, ref2, fai2, bed2, platform=platform)
            self.assertTrue(warm.reused)
            self.assertEqual(warm.key, cold.key)
            self.assertEqual(warm.uncompressed_sha256, cold.uncompressed_sha256)
            self.assertEqual(warm.stored_sha256, cold.stored_sha256)
            self.assertEqual(warm.producer_receipt_sha256, cold.producer_receipt_sha256)
            with warm.open_stream() as stream:
                warm_sam = stream.read()
            self.assertEqual(warm_sam, direct_sam)

        # Uncompressed storage mode produces identical uncompressed SAM bytes & digest.
        cache_plain = TelomereAlignmentCache(self.dir / "cache_plain", compress=False)
        job_p, ref_p, fai_p, bed_p = self._prepare_job("job_plain")
        plain = self._call_cache(cache_plain, job_p, ref_p, fai_p, bed_p)
        self.assertFalse(plain.compressed)
        self.assertEqual(plain.sam_path.name, "alignment.sam")
        self.assertEqual(plain.stored_sha256, plain.uncompressed_sha256)
        with plain.open_stream() as stream:
            plain_sam = stream.read()
        self.assertEqual(plain_sam, self._direct_sam(job_p))

        # Producer receipt validates even after evicting the scratch SAM file.
        validated_live = validate_producer_receipt(plain.producer_receipt_path, plain.producer_receipt_sha256)
        self.assertEqual(validated_live["key"], plain.key)
        plain.sam_path.chmod(0o600)
        plain.sam_path.unlink()
        validated_evicted = validate_producer_receipt(plain.producer_receipt_path, plain.producer_receipt_sha256)
        self.assertEqual(validated_evicted, validated_live)

    @patch.dict(os.environ, CGAT_STRICT_VERIFY="1")
    def test_finding1_partial_read_and_early_close_reject_tampered_plain_and_regzipped_sam(self):
        # 1. Plain SAM: mutating 1st byte MUST fail BEFORE exposing a single byte on read(1) or early break!
        cache_plain = TelomereAlignmentCache(self.dir / "cache_f1_plain", compress=False)
        job_p, ref_p, fai_p, bed_p = self._prepare_job("f1_plain")
        res_plain = self._call_cache(cache_plain, job_p, ref_p, fai_p, bed_p)
        orig_plain = res_plain.sam_path.read_bytes()

        # Valid bounded reads & snapshot isolation (mutating pathname AFTER open_stream does not corrupt snapshot)
        with res_plain.open_stream() as s:
            first_byte = s.read(1)
            self.assertEqual(first_byte, b"@")
            res_plain.sam_path.chmod(0o600)
            res_plain.sam_path.write_bytes(b"X" + orig_plain[1:])
            rest = s.read()
            self.assertEqual(first_byte + rest, orig_plain)

        # Now opening the tampered plain SAM fails immediately BEFORE any byte is returned.
        with self.assertRaises(AlignmentCacheError):
            with res_plain.open_stream() as s:
                s.read(1)
        with self.assertRaises(AlignmentCacheError):
            with res_plain.open_stream() as s:
                for _chunk in s:
                    break

        # 2. Compressed SAM: valid re-gzip of exact same SAM (different stored digest) MUST fail upfront!
        cache_gz = TelomereAlignmentCache(self.dir / "cache_f1_gz", compress=True, compresslevel=1)
        job_g, ref_g, fai_g, bed_g = self._prepare_job("f1_gz")
        res_gz = self._call_cache(cache_gz, job_g, ref_g, fai_g, bed_g)
        with res_gz.open_stream() as s:
            logical_sam = s.read()
        orig_gz = res_gz.sam_path.read_bytes()
        res_gz.sam_path.chmod(0o600)
        with res_gz.sam_path.open("wb") as raw:
            with gzip.GzipFile(filename="", mode="wb", fileobj=raw, mtime=0, compresslevel=9) as gz:
                gz.write(logical_sam)
        self.assertNotEqual(res_gz.sam_path.read_bytes(), orig_gz)

        with self.assertRaises(AlignmentCacheError):
            with res_gz.open_stream() as s:
                s.read(1)
        with self.assertRaises(AlignmentCacheError):
            self._call_cache(cache_gz, job_g, ref_g, fai_g, bed_g)

    @patch.dict(os.environ, CGAT_STRICT_VERIFY="1")
    def test_finding1_failed_consumer_leaves_no_partial_bam_or_bai(self):
        cache = TelomereAlignmentCache(self.dir / "cache_f1_consumer")
        job, ref, fai, bed = self._prepare_job("f1_consumer")
        res = self._call_cache(cache, job, ref, fai, bed)
        log = job / "commands.log"
        bam = "hifi.bam"

        # 1. Sorter creates output file then exits non-zero -> final BAM/BAI must NOT exist!
        bad_sorter = _write_executable(
            self.dir / "bad_sorter",
            "#!/usr/bin/env bash\n"
            "cat >/dev/null\n"
            "printf 'partial-bam' > hifi.bam\n"
            "exit 2\n",
        )
        with self.assertRaises(subprocess.CalledProcessError):
            _run_consumer_pipeline(
                cached=res,
                sam=str(self.samtools),
                bam=bam,
                filt_cmd=[sys.executable, "-c", "import sys; sys.stdout.buffer.write(sys.stdin.buffer.read())"],
                sort_cmd=[str(bad_sorter), "sort", "-m", "256M", "-o", bam, "-"],
                cwd=job,
                log_path=log,
                env=dict(os.environ),
            )
        self.assertFalse((job / bam).exists())
        self.assertFalse((job / (bam + ".bai")).exists())
        self.assertEqual([p for p in job.iterdir() if p.name.startswith(".bam-stage-")], [])

        # 2. Filter fails after emitting valid SAM so real samtools sort creates a BAM -> final BAM must NOT exist!
        with self.assertRaises(subprocess.CalledProcessError):
            _run_consumer_pipeline(
                cached=res,
                sam=str(self.samtools),
                bam=bam,
                filt_cmd=[
                    sys.executable,
                    "-c",
                    "import sys; sys.stdout.buffer.write(sys.stdin.buffer.read()); sys.stdout.buffer.flush(); sys.exit(3)",
                ],
                sort_cmd=[str(self.samtools), "sort", "-m", "256M", "-o", bam, "-"],
                cwd=job,
                log_path=log,
                env=dict(os.environ),
            )
        self.assertFalse((job / bam).exists())
        self.assertFalse((job / (bam + ".bai")).exists())

        # 3. Tampered cached SAM -> fails BEFORE spawning filter/sorter, leaving no BAM and no filter marker.
        marker = job / "filter_ran.flag"
        res.sam_path.chmod(0o600)
        res.sam_path.write_bytes(b"corrupt")
        with self.assertRaises(AlignmentCacheError):
            _run_consumer_pipeline(
                cached=res,
                sam=str(self.samtools),
                bam=bam,
                filt_cmd=[sys.executable, "-c", f"from pathlib import Path; Path({str(marker)!r}).write_text('ran')"],
                sort_cmd=[str(self.samtools), "sort", "-m", "256M", "-o", bam, "-"],
                cwd=job,
                log_path=log,
                env=dict(os.environ),
            )
        self.assertFalse(marker.exists())
        self.assertFalse((job / bam).exists())

    @patch.dict(os.environ, CGAT_STRICT_VERIFY="1")
    def test_finding2_relative_paths_resolve_against_job_cwd_and_bare_executable_via_env_path(self):
        # Create conflicting ref.fa in caller's process CWD vs job CWD!
        caller_dir = self.dir / "caller_cwd"
        caller_dir.mkdir()
        caller_ref_bytes = f">caller_chr\n{_make_dna(777, 4000)}\n".encode("ascii")
        (caller_dir / "ref.fa").write_bytes(caller_ref_bytes)
        subprocess.run([str(self.samtools), "faidx", "ref.fa"], cwd=caller_dir, check=True)
        (caller_dir / "targets.bed").write_text("caller_chr\t0\t4000\n", encoding="ascii")

        job_dir, job_ref, job_fai, job_bed = self._prepare_job("job_cwd_target")
        cache = TelomereAlignmentCache(self.dir / "cache_f2")

        prev_cwd = os.getcwd()
        os.chdir(caller_dir)
        try:
            res = cache.get_or_produce(
                ref_fasta=Path("ref.fa"),
                ref_fai=Path("ref.fa.fai"),
                targets_bed=Path("targets.bed"),
                converted_fasta=self.converted_fasta,
                conversion_binding=self.conv["binding"],
                platform="hifi",
                mapper=self.minimap2,
                samtools=self.samtools,
                mapper_policy={},
                threads=1,
                parent_lineage=self.lineage,
                target_ends=self.targets,
                cwd=job_dir,
                log_path=Path("commands.log"),
            )
        finally:
            os.chdir(prev_cwd)

        receipt = validate_producer_receipt(res.producer_receipt_path, res.producer_receipt_sha256)
        self.assertEqual(receipt["binding"]["ref_fasta_sha256"], hashlib.sha256(job_ref.read_bytes()).hexdigest())
        self.assertNotEqual(receipt["binding"]["ref_fasta_sha256"], hashlib.sha256(caller_ref_bytes).hexdigest())
        self.assertEqual(receipt["binding"]["ref_fai_sha256"], hashlib.sha256(job_fai.read_bytes()).hexdigest())
        self.assertEqual(receipt["binding"]["targets_bed_sha256"], hashlib.sha256(job_bed.read_bytes()).hexdigest())
        with res.open_stream() as s:
            sam = s.read()
        self.assertIn(b"@SQ\tSN:chr1\tLN:6000", sam)
        self.assertNotIn(b"caller_chr", sam)
        self.assertIn(b"ref.fa", sam)

        # Bare executable resolution via env["PATH"]
        bin_a = self.dir / "path_a"
        bin_b = self.dir / "path_b"
        bin_a.mkdir()
        bin_b.mkdir()
        mm_a = _write_executable(bin_a / "minimap2", f"#!/usr/bin/env bash\n# path A\nexec {self.minimap2} \"$@\"\n")
        st_a = _write_executable(bin_a / "samtools", f"#!/usr/bin/env bash\n# path A\nexec {self.samtools} \"$@\"\n")
        mm_b = _write_executable(bin_b / "minimap2", f"#!/usr/bin/env bash\n# path B\nexec {self.minimap2} \"$@\"\n")
        _write_executable(bin_b / "samtools", f"#!/usr/bin/env bash\n# path A\nexec {self.samtools} \"$@\"\n")

        env_a = {**os.environ, "PATH": f"{bin_a}:{os.environ.get('PATH', '')}"}
        env_b = {**os.environ, "PATH": f"{bin_b}:{os.environ.get('PATH', '')}"}
        res_a = self._call_cache(
            cache, job_dir, job_ref, job_fai, job_bed, mapper=Path("minimap2"), samtools=Path("samtools"), env=env_a
        )
        res_b = self._call_cache(
            cache, job_dir, job_ref, job_fai, job_bed, mapper=Path("minimap2"), samtools=Path("samtools"), env=env_b
        )
        self.assertFalse(res_a.reused)
        self.assertFalse(res_b.reused)
        self.assertNotEqual(res_a.key, res_b.key)
        rec_a = validate_producer_receipt(res_a.producer_receipt_path, res_a.producer_receipt_sha256)
        rec_b = validate_producer_receipt(res_b.producer_receipt_path, res_b.producer_receipt_sha256)
        self.assertEqual(rec_a["binding"]["mapper_binary_sha256"], hashlib.sha256(mm_a.read_bytes()).hexdigest())
        self.assertEqual(rec_a["binding"]["samtools_binary_sha256"], hashlib.sha256(st_a.read_bytes()).hexdigest())
        self.assertEqual(rec_b["binding"]["mapper_binary_sha256"], hashlib.sha256(mm_b.read_bytes()).hexdigest())

    @patch.dict(os.environ, CGAT_STRICT_VERIFY="1")
    def test_finding3_preserved_mtime_same_size_rewrite_rejected_for_ref_and_reads(self):
        cache_root = self.dir / "cache_f3"
        cache = TelomereAlignmentCache(cache_root)

        # 1. In-place same-size rewrite of ref.fa with restored mtime during execution!
        job1, ref1, fai1, bed1 = self._prepare_job("f3_ref_job")
        mutate_ref_mm = _write_executable(
            self.dir / "mutate_ref_mm",
            f"#!/usr/bin/env bash\n"
            f"if [ \"${{1:-}}\" = \"--version\" ]; then exec {self.minimap2} \"$@\"; fi\n"
            f"{sys.executable} -c \""
            f"import os; p = {str(ref1)!r}; st = os.stat(p); "
            f"data = bytearray(open(p, 'rb').read()); "
            f"i = data.index(b'\\n') + 1; data[i] = ord('A') if data[i] != ord('A') else ord('T'); "
            f"open(p, 'wb').write(data); os.utime(p, ns=(st.st_atime_ns, st.st_mtime_ns))\"\n"
            f"exec {self.minimap2} \"$@\"\n",
        )
        with self.assertRaisesRegex(AlignmentCacheError, "ref_fasta"):
            self._call_cache(cache, job1, ref1, fai1, bed1, mapper=mutate_ref_mm)
        self.assertEqual([p for p in cache_root.iterdir() if not p.name.startswith(".")], [])

        # 2. In-place same-size rewrite of converted_fasta with restored mtime during execution!
        job2, ref2, fai2, bed2 = self._prepare_job("f3_reads_job")
        local_reads = job2 / "local_converted.fa"
        local_reads.write_bytes(self.converted_fasta.read_bytes())
        mutate_reads_mm = _write_executable(
            self.dir / "mutate_reads_mm",
            f"#!/usr/bin/env bash\n"
            f"if [ \"${{1:-}}\" = \"--version\" ]; then exec {self.minimap2} \"$@\"; fi\n"
            f"{sys.executable} -c \""
            f"import os; p = {str(local_reads)!r}; st = os.stat(p); "
            f"data = bytearray(open(p, 'rb').read()); "
            f"i = data.index(b'\\n') + 1; data[i] = ord('G') if data[i] != ord('G') else ord('C'); "
            f"open(p, 'wb').write(data); os.utime(p, ns=(st.st_atime_ns, st.st_mtime_ns))\"\n"
            f"exec {self.minimap2} \"$@\"\n",
        )
        with self.assertRaisesRegex(AlignmentCacheError, "converted_fasta"):
            self._call_cache(cache, job2, ref2, fai2, bed2, converted_fasta=local_reads, mapper=mutate_reads_mm)
        self.assertEqual([p for p in cache_root.iterdir() if not p.name.startswith(".")], [])

    def test_finding4_version_binding_bool_exit_code_and_atomic_receipt_validation(self):
        cache_root = self.dir / "cache_f4"
        cache = TelomereAlignmentCache(cache_root)
        job, ref, fai, bed = self._prepare_job("f4_job")
        res = self._call_cache(cache, job, ref, fai, bed)
        orig_receipt_bytes = res.producer_receipt_path.read_bytes()

        # 1. Version-only mutation on a warm hit MUST be rejected (even by a fresh cache instance!).
        res.producer_receipt_path.chmod(0o600)
        mutated_ver = json.loads(orig_receipt_bytes.decode("utf-8"))
        mutated_ver["tool_versions"]["minimap2"] = "9.99-fake"
        res.producer_receipt_path.write_text(json.dumps(mutated_ver, sort_keys=True, indent=2) + "\n", encoding="utf-8")
        fresh_cache = TelomereAlignmentCache(cache_root)
        with self.assertRaises(AlignmentCacheError):
            self._call_cache(fresh_cache, job, ref, fai, bed)

        # 2. Non-canonical whitespace mutation on a warm hit MUST be rejected!
        res.producer_receipt_path.write_bytes(orig_receipt_bytes + b"\n")
        with self.assertRaises(AlignmentCacheError):
            self._call_cache(fresh_cache, job, ref, fai, bed)

        # 3. Boolean False exit_codes and True schema_version MUST be rejected by validate_producer_receipt!
        bool_ec = json.loads(orig_receipt_bytes.decode("utf-8"))
        bool_ec["exit_codes"]["minimap2"] = False
        bool_ec_bytes = (json.dumps(bool_ec, sort_keys=True, indent=2) + "\n").encode("utf-8")
        bool_path = self.dir / "bool_ec.json"
        bool_path.write_bytes(bool_ec_bytes)
        with self.assertRaises(AlignmentCacheError):
            validate_producer_receipt(bool_path, hashlib.sha256(bool_ec_bytes).hexdigest())

        bool_sv = json.loads(orig_receipt_bytes.decode("utf-8"))
        bool_sv["schema_version"] = True
        bool_sv_bytes = (json.dumps(bool_sv, sort_keys=True, indent=2) + "\n").encode("utf-8")
        bool_sv_path = self.dir / "bool_sv.json"
        bool_sv_path.write_bytes(bool_sv_bytes)
        with self.assertRaises(AlignmentCacheError):
            validate_producer_receipt(bool_sv_path, hashlib.sha256(bool_sv_bytes).hexdigest())

        # 4. Unverified/failing --version probe MUST fail closed (never silently store "unknown")!
        unverified_mm = _write_executable(
            self.dir / "unverified_mm",
            f"#!/usr/bin/env bash\n"
            f"if [ \"${{1:-}}\" = \"--version\" ]; then exit 1; fi\n"
            f"exec {self.minimap2} \"$@\"\n",
        )
        with self.assertRaises(AlignmentCacheError):
            self._call_cache(fresh_cache, job, ref, fai, bed, mapper=unverified_mm)

        unknown_mm = _write_executable(
            self.dir / "unknown_mm",
            f"#!/usr/bin/env bash\n"
            f"if [ \"${{1:-}}\" = \"--version\" ]; then echo unknown; exit 0; fi\n"
            f"exec {self.minimap2} \"$@\"\n",
        )
        with self.assertRaises(AlignmentCacheError):
            self._call_cache(fresh_cache, job, ref, fai, bed, mapper=unknown_mm)

        # 5. Changed runtime version (same binary script reading env var) -> distinct cache key / miss!
        env_ver_mm = _write_executable(
            self.dir / "env_ver_mm",
            f"#!/usr/bin/env bash\n"
            f"if [ \"${{1:-}}\" = \"--version\" ]; then echo \"${{MOCK_MM_VER:-2.31-r1302}}\"; exit 0; fi\n"
            f"exec {self.minimap2} \"$@\"\n",
        )
        r_v1 = self._call_cache(
            fresh_cache, job, ref, fai, bed, mapper=env_ver_mm, env={**os.environ, "MOCK_MM_VER": "2.31-a"}
        )
        r_v2 = self._call_cache(
            fresh_cache, job, ref, fai, bed, mapper=env_ver_mm, env={**os.environ, "MOCK_MM_VER": "2.31-b"}
        )
        self.assertFalse(r_v1.reused)
        self.assertFalse(r_v2.reused)
        self.assertNotEqual(r_v1.key, r_v2.key)

        # 6. Receipt replacement during validate_producer_receipt cannot cause hash/parse mismatch (single read!).
        res.producer_receipt_path.write_bytes(orig_receipt_bytes)
        expected_sha = hashlib.sha256(orig_receipt_bytes).hexdigest()
        orig_os_open = os.open

        def replace_right_after_open(path, flags, *args, **kwargs):
            fd = orig_os_open(path, flags, *args, **kwargs)
            if Path(path) == res.producer_receipt_path:
                # Atomically replace pathname with a different JSON AFTER fd is opened!
                tmp = res.producer_receipt_path.with_name("swap.tmp")
                tmp.write_text('{"replaced": true}\n', encoding="utf-8")
                os.replace(tmp, res.producer_receipt_path)
            return fd

        with patch("telomere_alignment_cache.os.open", side_effect=replace_right_after_open):
            parsed = validate_producer_receipt(res.producer_receipt_path, expected_sha)
        # Returned object MUST match the original authenticated bytes, NOT {"replaced": true}!
        self.assertEqual(parsed["key"], res.key)
        self.assertNotIn("replaced", parsed)

    def test_finding5_strict_quota_first_entry_concurrent_keys_enospc_edquot_and_post_rename_sync(self):
        job, ref, fai, bed = self._prepare_job("f5_job")

        # Measure actual entry size (SAM + receipt + .durable + pin) first.
        probe_cache = TelomereAlignmentCache(self.dir / "f5_probe")
        probe = self._call_cache(probe_cache, job, ref, fai, bed)
        sam_size = probe.sam_path.stat().st_size
        entry_dir_size = sum(p.stat().st_size for p in probe.sam_path.parent.iterdir() if p.is_file())
        pin_size = (self.dir / "f5_probe" / ".pins" / f"{probe.key}.json").stat().st_size
        full_entry_size = entry_dir_size + pin_size

        # 1. First-entry oversize: max_cache_bytes=1 MUST reject the very first entry and leave nothing published!
        cap1_root = self.dir / "f5_cap1"
        cap1_cache = TelomereAlignmentCache(cap1_root, max_cache_bytes=1)
        with self.assertRaises(CacheQuotaError):
            self._call_cache(cap1_cache, job, ref, fai, bed)
        self.assertEqual([p for p in cap1_root.iterdir() if not p.name.startswith(".")], [])
        self.assertEqual([p for p in cap1_root.iterdir() if p.name.startswith(".staging-")], [])

        # 2. Cap equal to SAM bytes alone (excluding receipt + pin bytes) MUST reject!
        cap_no_rcpt_root = self.dir / "f5_cap_no_rcpt"
        cap_no_rcpt = TelomereAlignmentCache(cap_no_rcpt_root, max_cache_bytes=sam_size)
        with self.assertRaises(CacheQuotaError):
            self._call_cache(cap_no_rcpt, job, ref, fai, bed)
        self.assertEqual([p for p in cap_no_rcpt_root.iterdir() if not p.name.startswith(".")], [])

        # 3. Concurrent DIFFERENT keys racing a cap that fits only ONE entry:
        #    monitor PEAK bytes (staged + committed + pins) throughout execution!
        race_root = self.dir / "f5_race"
        race_cap = full_entry_size + 512  # enough for 1 entry, strictly less than 2 entries
        self.assertLess(race_cap, full_entry_size * 2)
        race_cache = TelomereAlignmentCache(race_root, max_cache_bytes=race_cap)
        slow_mm = _write_executable(
            self.dir / "f5_slow_mm",
            f"#!/usr/bin/env bash\n"
            f"if [ \"${{1:-}}\" = \"--version\" ]; then exec {self.minimap2} \"$@\"; fi\n"
            f"sleep 0.15\n"
            f"exec {self.minimap2} \"$@\"\n",
        )
        barrier = threading.Barrier(2)
        stop_monitor = threading.Event()
        peak_observed = [0]

        def monitor_peak():
            while not stop_monitor.is_set():
                total = 0
                if race_root.is_dir():
                    for r, _, files in os.walk(race_root, followlinks=False):
                        for fn in files:
                            p = Path(r) / fn
                            if not p.is_symlink():
                                try:
                                    total += p.stat().st_size
                                except FileNotFoundError:
                                    pass
                if total > peak_observed[0]:
                    peak_observed[0] = total
                stop_monitor.wait(0.005)

        def run_key(thread_arg: int):
            barrier.wait()
            try:
                r = self._call_cache(race_cache, job, ref, fai, bed, threads=thread_arg, mapper=slow_mm)
                return ("ok", r.key)
            except CacheQuotaError:
                return ("quota", None)

        mon_thread = threading.Thread(target=monitor_peak, daemon=True)
        mon_thread.start()
        try:
            with ThreadPoolExecutor(max_workers=2) as pool:
                f1 = pool.submit(run_key, 1)
                f2 = pool.submit(run_key, 2)
                outcomes = [f1.result(), f2.result()]
        finally:
            stop_monitor.set()
            mon_thread.join(timeout=2)

        statuses = sorted(o[0] for o in outcomes)
        self.assertEqual(statuses, ["ok", "quota"])
        self.assertLessEqual(peak_observed[0], race_cap)
        committed = [p for p in race_root.iterdir() if not p.name.startswith(".")]
        self.assertEqual(len(committed), 1)
        committed_bytes = sum(f.stat().st_size for f in committed[0].iterdir() if f.is_file())
        self.assertLessEqual(committed_bytes, race_cap)

        # 4. ENOSPC and EDQUOT at receipt write (durable_json) -> translated to CacheQuotaError & staging cleaned!
        for err_no in (errno.ENOSPC, getattr(errno, "EDQUOT", errno.ENOSPC)):
            err_root = self.dir / f"f5_err_receipt_{err_no}"
            err_cache = TelomereAlignmentCache(err_root)
            with patch("telomere_alignment_cache.durable_json", side_effect=OSError(err_no, "no space")):
                with self.assertRaises(CacheQuotaError):
                    self._call_cache(err_cache, job, ref, fai, bed)
            self.assertEqual([p for p in err_root.iterdir() if not p.name.startswith(".")], [])
            self.assertEqual([p for p in err_root.iterdir() if p.name.startswith(".staging-")], [])

        # 5. ENOSPC at lock/staging creation -> translated to CacheQuotaError!
        lock_err_root = self.dir / "f5_err_lock"
        lock_err_cache = TelomereAlignmentCache(lock_err_root)
        orig_os_open = os.open

        def fail_lock_open(path, flags, *args, **kwargs):
            if str(path).endswith(".lock"):
                raise OSError(errno.ENOSPC, "no space for lock")
            return orig_os_open(path, flags, *args, **kwargs)

        with patch("telomere_alignment_cache.os.open", side_effect=fail_lock_open):
            with self.assertRaises(CacheQuotaError):
                self._call_cache(lock_err_cache, job, ref, fai, bed)

        # 6. Post-rename sync failure -> AlignmentCacheError (NOT CacheQuotaError!),
        #    AND the NEXT caller (fresh cache instance) MUST NOT reuse the un-fenced entry!
        sync_root = self.dir / "f5_post_rename_sync"
        sync_cache = TelomereAlignmentCache(sync_root)
        orig_sync = __import__("telomere_alignment_cache").sync_directories

        def fail_post_rename_sync(*paths):
            if sync_root.is_dir() and any(not p.name.startswith(".") for p in sync_root.iterdir()):
                raise OSError(errno.EIO, "fsync failed after rename")
            return orig_sync(*paths)

        with patch("telomere_alignment_cache.sync_directories", side_effect=fail_post_rename_sync):
            with self.assertRaises(AlignmentCacheError) as ctx:
                self._call_cache(sync_cache, job, ref, fai, bed)
            self.assertNotIsInstance(ctx.exception, CacheQuotaError)

        # Next caller with a brand-new TelomereAlignmentCache instance MUST fail closed!
        next_cache = TelomereAlignmentCache(sync_root)
        with self.assertRaisesRegex(AlignmentCacheError, "durability|provenance pin"):
            self._call_cache(next_cache, job, ref, fai, bed)

    @patch.dict(os.environ, CGAT_STRICT_VERIFY="1")
    def test_finding6_malformed_newline_terminated_sam_rejected_and_genuine_no_hit_accepted(self):
        cache = TelomereAlignmentCache(self.dir / "cache_f6")
        job, ref, fai, bed = self._prepare_job("f6_job")

        # 1. Genuine header-only zero-hit SAM from real minimap2 | samtools -> ACCEPTED!
        unmapped_fa = self.dir / "unmapped_f6.fa"
        unmapped_fa.write_text(">u1\n" + _make_dna(999, 250) + "\n", encoding="ascii")
        conv_unmapped = prepare_fasta([str(unmapped_fa)], self.dir / "conv_unmapped_f6")
        cold = self._call_cache(
            cache,
            job,
            ref,
            fai,
            bed,
            converted_fasta=Path(conv_unmapped["fasta"]),
            conversion_binding=conv_unmapped["binding"],
        )
        self.assertFalse(cold.reused)
        receipt = validate_producer_receipt(cold.producer_receipt_path, cold.producer_receipt_sha256)
        self.assertEqual(receipt["artifact"]["alignment_records"], 0)
        self.assertGreaterEqual(receipt["artifact"]["header_lines"], 3)
        warm = self._call_cache(
            cache,
            job,
            ref,
            fai,
            bed,
            converted_fasta=Path(conv_unmapped["fasta"]),
            conversion_binding=conv_unmapped["binding"],
        )
        self.assertTrue(warm.reused)

        # 2. Malformed SAM streams MUST ALL be rejected!
        malformed_cases = {
            "empty": b"",
            "headerless": b"r1\t0\tchr1\t1\t60\t10M\t*\t0\t0\tACGTACGTAC\t*\n",
            "hd_empty_tab": b"@HD\t\n@SQ\tSN:chr1\tLN:6000\n",
            "hd_missing_vn": b"@HD\tSO:unsorted\n@SQ\tSN:chr1\tLN:6000\n",
            "sq_empty_ln": b"@HD\tVN:1.6\n@SQ\tSN:chr1\tLN:\n",
            "sq_nonint_ln": b"@HD\tVN:1.6\n@SQ\tSN:chr1\tLN:abc\n",
            "no_sq_line": b"@HD\tVN:1.6\tSO:unsorted\n",
            "empty_final_field": b"@HD\tVN:1.6\n@SQ\tSN:chr1\tLN:6000\nr1\t0\tchr1\t1\t60\t10M\t*\t0\t0\tACGTACGTAC\t\n",
            "mid_record_truncation": b"@HD\tVN:1.6\n@SQ\tSN:chr1\tLN:6000\nr1\t0\tchr1\t1\t60",
            "bad_flag": b"@HD\tVN:1.6\n@SQ\tSN:chr1\tLN:6000\nr1\t70000\tchr1\t1\t60\t10M\t*\t0\t0\tACGTACGTAC\t*\n",
            "bad_opt_tag": b"@HD\tVN:1.6\n@SQ\tSN:chr1\tLN:6000\nr1\t0\tchr1\t1\t60\t10M\t*\t0\t0\tACGTACGTAC\t*\tBADTAG\n",
        }
        for name, payload in malformed_cases.items():
            fake_st = _write_executable(
                self.dir / f"malformed_st_{name}",
                f"#!/usr/bin/env bash\n"
                f"if [ \"${{1:-}}\" = \"--version\" ]; then echo 'samtools 1.23.1'; exit 0; fi\n"
                f"cat >/dev/null\n"
                f"{sys.executable} -c \"import sys; sys.stdout.buffer.write({payload!r})\"\n"
                f"exit 0\n",
            )
            with self.subTest(malformed=name):
                with self.assertRaises(AlignmentCacheError):
                    self._call_cache(cache, job, ref, fai, bed, samtools=fake_st)

    def test_cache_miss_on_wrong_bed_order(self):
        cache = TelomereAlignmentCache(self.dir / "cache_bed")
        job1, ref1, fai1, bed1 = self._prepare_job(
            "bed_ab", bed_lines=["chr1\t0\t6000\n", "chr2\t0\t6000\n"]
        )
        job2, ref2, fai2, bed2 = self._prepare_job(
            "bed_ba", bed_lines=["chr2\t0\t6000\n", "chr1\t0\t6000\n"]
        )
        res1 = self._call_cache(cache, job1, ref1, fai1, bed1)
        res2 = self._call_cache(cache, job2, ref2, fai2, bed2)
        self.assertFalse(res1.reused)
        self.assertFalse(res2.reused)
        self.assertNotEqual(res1.key, res2.key)

    def test_cache_miss_on_stale_policy_fai_binary_threads_conversion_lineage(self):
        cache = TelomereAlignmentCache(self.dir / "cache_keys")
        job, ref, fai, bed = self._prepare_job("base_job")
        base = self._call_cache(cache, job, ref, fai, bed)
        self.assertFalse(base.reused)

        res_policy = self._call_cache(cache, job, ref, fai, bed, mapper_policy={"minimap_filter": "0.005"})
        self.assertFalse(res_policy.reused)
        self.assertNotEqual(res_policy.key, base.key)

        res_threads = self._call_cache(cache, job, ref, fai, bed, threads=2)
        self.assertFalse(res_threads.reused)
        self.assertNotEqual(res_threads.key, base.key)

        res_ont = self._call_cache(cache, job, ref, fai, bed, platform="ont")
        self.assertFalse(res_ont.reused)
        self.assertNotEqual(res_ont.key, base.key)

        job_fai, ref_fai, fai_alt, bed_fai = self._prepare_job("fai_job")
        fai_alt.write_bytes(fai_alt.read_bytes() + b" ")
        res_fai = self._call_cache(cache, job_fai, ref_fai, fai_alt, bed_fai)
        self.assertFalse(res_fai.reused)
        self.assertNotEqual(res_fai.key, base.key)

        alt_mm = _write_executable(
            self.dir / "alt_minimap2",
            f"#!/usr/bin/env bash\n# variant binary hash\nexec {self.minimap2} \"$@\"\n",
        )
        res_bin = self._call_cache(cache, job, ref, fai, bed, mapper=alt_mm)
        self.assertFalse(res_bin.reused)
        self.assertNotEqual(res_bin.key, base.key)

        alt_st = _write_executable(
            self.dir / "alt_samtools",
            f"#!/usr/bin/env bash\n# variant samtools hash\nexec {self.samtools} \"$@\"\n",
        )
        res_st = self._call_cache(cache, job, ref, fai, bed, samtools=alt_st)
        self.assertFalse(res_st.reused)
        self.assertNotEqual(res_st.key, base.key)

        alt_binding = {**self.conv["binding"], "recipe": "cgat.reads-to-fasta.v2-alt"}
        res_conv = self._call_cache(cache, job, ref, fai, bed, conversion_binding=alt_binding)
        self.assertFalse(res_conv.reused)
        self.assertNotEqual(res_conv.key, base.key)

        res_lin = self._call_cache(cache, job, ref, fai, bed, parent_lineage={**self.lineage, "parent_id": "degap"})
        self.assertFalse(res_lin.reused)
        self.assertNotEqual(res_lin.key, base.key)

        res_ends = self._call_cache(cache, job, ref, fai, bed, target_ends=list(reversed(self.targets)))
        self.assertFalse(res_ends.reused)
        self.assertNotEqual(res_ends.key, base.key)

    def test_interrupted_writer_cleanup(self):
        cache_root = self.dir / "cache_interrupted"
        cache = TelomereAlignmentCache(cache_root)
        job, ref, fai, bed = self._prepare_job("interrupted_job")

        probe_cache = TelomereAlignmentCache(self.dir / "probe_cache")
        key = self._call_cache(probe_cache, job, ref, fai, bed).key

        stale_stage = cache_root / f".staging-{key}-99999-deadbeef"
        stale_stage.mkdir(parents=True)
        (stale_stage / "alignment.sam.gz").write_bytes(b"partial-corrupt")

        res = self._call_cache(cache, job, ref, fai, bed)
        self.assertFalse(res.reused)
        self.assertEqual(res.key, key)
        self.assertFalse(stale_stage.exists())
        self.assertEqual([p for p in cache_root.iterdir() if p.name.startswith(".staging-")], [])

    def test_subprocess_exit_codes_and_stderr_streaming(self):
        cache_root = self.dir / "cache_subproc_fail"
        cache = TelomereAlignmentCache(cache_root)
        job, ref, fai, bed = self._prepare_job("fail_job")

        # 1. minimap2 writes a valid header + large multi-chunk stderr then exits 1 while samtools exits 0.
        failing_mm = _write_executable(
            self.dir / "failing_mm",
            f"#!/usr/bin/env bash\n"
            f"if [ \"${{1:-}}\" = \"--version\" ]; then echo '2.31-r1302'; exit 0; fi\n"
            f"{sys.executable} -c \"import sys; sys.stderr.write(('stderr-line\\n') * 12000)\"\n"
            f"printf '@HD\\tVN:1.6\\tSO:unsorted\\n@SQ\\tSN:chr1\\tLN:6000\\n'\n"
            f"exit 1\n",
        )
        with self.assertRaisesRegex(RuntimeError, "minimap2 failed"):
            self._call_cache(cache, job, ref, fai, bed, mapper=failing_mm)
        self.assertEqual([p for p in cache_root.iterdir() if not p.name.startswith(".")], [])
        self.assertEqual([p for p in cache_root.iterdir() if p.name.startswith(".staging-")], [])
        # Verify streamed stderr reached commands.log intact (> 128 KB).
        self.assertGreater((job / "commands.log").stat().st_size, 128 * 1024)

        # 2. minimap2 succeeds, samtools exits 2 -> MUST fail and not publish.
        failing_st = _write_executable(
            self.dir / "failing_st",
            "#!/usr/bin/env bash\n"
            "if [ \"${1:-}\" = \"--version\" ]; then echo 'samtools 1.23.1'; exit 0; fi\n"
            "cat >/dev/null\n"
            "exit 2\n",
        )
        with self.assertRaisesRegex(RuntimeError, "samtools failed"):
            self._call_cache(cache, job, ref, fai, bed, samtools=failing_st)
        self.assertEqual([p for p in cache_root.iterdir() if not p.name.startswith(".")], [])

    def test_concurrent_misses_same_key_single_producer_execution(self):
        cache = TelomereAlignmentCache(self.dir / "cache_concurrent")
        counter_file = self.dir / "producer_calls.log"
        counting_mm = _write_executable(
            self.dir / "counting_mm",
            f"#!/usr/bin/env bash\n"
            f"if [ \"${{1:-}}\" = \"--version\" ]; then exec {self.minimap2} \"$@\"; fi\n"
            f"echo call >> {counter_file}\n"
            f"sleep 0.25\n"
            f"exec {self.minimap2} \"$@\"\n",
        )

        jobs = [self._prepare_job(f"conc_job_{i}") for i in range(3)]
        barrier = threading.Barrier(len(jobs))

        def worker(idx: int):
            job, ref, fai, bed = jobs[idx]
            barrier.wait()
            res = self._call_cache(cache, job, ref, fai, bed, mapper=counting_mm)
            with res.open_stream() as stream:
                payload = stream.read()
            return res, payload

        with ThreadPoolExecutor(max_workers=len(jobs)) as pool:
            futures = [pool.submit(worker, i) for i in range(len(jobs))]
            outcomes = [f.result() for f in futures]

        calls = counter_file.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(calls), 1, f"expected single producer run, got {len(calls)}")
        reused_flags = [res.reused for res, _ in outcomes]
        self.assertEqual(reused_flags.count(False), 1)
        self.assertEqual(reused_flags.count(True), len(jobs) - 1)
        self.assertEqual(len({res.key for res, _ in outcomes}), 1)
        self.assertEqual(len({payload for _, payload in outcomes}), 1)

    def _build_realistic_consumer_overlays(self) -> tuple[Path, Path]:
        """Build BAM-driven teloclip & telocomp consumer overlays that parse real alignments,
        emit real soft-clipped terminal proposals, and work with real TeloclipProjection & admit()."""
        clip_home = self.dir / "real_flow_teloclip_home"
        (clip_home / "source/src/teloclip").mkdir(parents=True, exist_ok=True)
        (clip_home / "overlay").mkdir(parents=True, exist_ok=True)
        (clip_home / "source/src/teloclip/__init__.py").write_text("", encoding="utf-8")
        (clip_home / "source/src/teloclip/cli.py").write_text(
            "import re, shutil, subprocess, sys\n"
            "from pathlib import Path\n"
            "CIGAR_RE = re.compile(r'(\\d+)([MIDNSHP=X])')\n"
            "def _rc(s):\n"
            "    return s.translate(str.maketrans('ACGTacgt', 'TGCAtgca'))[::-1]\n"
            "def main():\n"
            "    args = sys.argv[1:]\n"
            "    if args and args[0] == 'filter':\n"
            "        fai_path = args[args.index('--ref-idx') + 1]\n"
            "        motif = args[args.index('--motifs') + 1].upper()\n"
            "        rc = _rc(motif)\n"
            "        fai = {l.split('\\t')[0]: int(l.split('\\t')[1]) for l in Path(fai_path).read_text().splitlines() if l}\n"
            "        raw = sys.stdin.buffer.read()\n"
            "        Path('filtered_input.sam').write_bytes(raw)\n"
            "        kept = []\n"
            "        for line in raw.splitlines(True):\n"
            "            if line.startswith(b'@'):\n"
            "                kept.append(line)\n"
            "                continue\n"
            "            f = line.decode('ascii').rstrip('\\n').split('\\t')\n"
            "            flag = int(f[1])\n"
            "            if flag & 0x904:\n"
            "                continue\n"
            "            chrom, pos1, cigar, seq = f[2], int(f[3]), f[5], f[9]\n"
            "            if chrom not in fai or cigar == '*' or seq == '*':\n"
            "                continue\n"
            "            ops = [(op, int(n)) for n, op in CIGAR_RE.findall(cigar)]\n"
            "            ref_len = sum(n for op, n in ops if op in 'MDN=X')\n"
            "            end1 = pos1 + ref_len - 1\n"
            "            keep = False\n"
            "            if pos1 == 1 and ops[0][0] == 'S':\n"
            "                clip = seq[:ops[0][1]].upper()\n"
            "                if motif in clip or rc in clip:\n"
            "                    keep = True\n"
            "            if end1 == fai[chrom] and ops[-1][0] == 'S':\n"
            "                clip = seq[-ops[-1][1]:].upper()\n"
            "                if motif in clip or rc in clip:\n"
            "                    keep = True\n"
            "            if keep:\n"
            "                kept.append(line)\n"
            "        out = b''.join(kept)\n"
            "        Path('filtered_output.sam').write_bytes(out)\n"
            "        sys.stdout.buffer.write(out)\n"
            "        sys.stdout.buffer.flush()\n"
            "    elif args and args[0] == 'extend':\n"
            "        bam = args[1]\n"
            "        ref = args[2]\n"
            "        out_fa = args[args.index('--output-fasta') + 1]\n"
            "        report = args[args.index('--stats-report') + 1]\n"
            "        ov_log = args[args.index('--overhang-log') + 1]\n"
            "        contigs = []\n"
            "        cur_h, cur_s = None, []\n"
            "        for l in Path(ref).read_text().splitlines():\n"
            "            if l.startswith('>'):\n"
            "                if cur_h is not None: contigs.append((cur_h, ''.join(cur_s)))\n"
            "                cur_h, cur_s = l, []\n"
            "            else:\n"
            "                cur_s.append(l.strip())\n"
            "        if cur_h is not None: contigs.append((cur_h, ''.join(cur_s)))\n"
            "        lengths = {h[1:].split()[0]: len(s) for h, s in contigs}\n"
            "        prefix_sam = Path(sys.prefix) / 'bin/samtools'\n"
            "        sam_bin = str(prefix_sam) if prefix_sam.is_file() else (shutil.which('samtools') or str(prefix_sam))\n"
            "        sam_txt = subprocess.check_output([sam_bin, 'view', bam], text=True)\n"
            "        best = {}\n"
            "        overhang_rows = []\n"
            "        for line in sam_txt.splitlines():\n"
            "            f = line.split('\\t')\n"
            "            read, chrom, pos1, cigar, seq = f[0], f[2], int(f[3]), f[5], f[9]\n"
            "            ops = [(op, int(n)) for n, op in CIGAR_RE.findall(cigar)]\n"
            "            ref_len = sum(n for op, n in ops if op in 'MDN=X')\n"
            "            end1 = pos1 + ref_len - 1\n"
            "            n = lengths[chrom]\n"
            "            if pos1 == 1 and ops[0][0] == 'S':\n"
            "                cl = ops[0][1]\n"
            "                overhang_rows.append((chrom, 'L', read, n, pos1, end1, 0, cl, cl))\n"
            "                if (chrom, 'L') not in best or cl > len(best[(chrom, 'L')][1]):\n"
            "                    best[(chrom, 'L')] = (read, seq[:cl])\n"
            "            if end1 == n and ops[-1][0] == 'S':\n"
            "                cl = ops[-1][1]\n"
            "                overhang_rows.append((chrom, 'R', read, n, pos1, end1, 0, cl, cl))\n"
            "                if (chrom, 'R') not in best or cl > len(best[(chrom, 'R')][1]):\n"
            "                    best[(chrom, 'R')] = (read, seq[-cl:])\n"
            "        with Path(ov_log).open('w', encoding='utf-8') as fh:\n"
            "            fh.write('contig\\tend\\tread\\tcontig_length\\taln_start\\taln_end\\tgap_from_end\\tclip_length\\toverhang_length\\n')\n"
            "            for r in overhang_rows:\n"
            "                fh.write('\\t'.join(map(str, r)) + '\\n')\n"
            "        rows_md = []\n"
            "        out_lines = []\n"
            "        for hdr, seq in contigs:\n"
            "            cid = hdr[1:].split()[0]\n"
            "            n = len(seq)\n"
            "            lr, lseq = best.get((cid, 'L'), ('-', ''))\n"
            "            rr, rseq = best.get((cid, 'R'), ('-', ''))\n"
            "            new_seq = lseq + seq + rseq\n"
            "            out_lines.append(hdr + '\\n' + new_seq + '\\n')\n"
            "            if lseq or rseq:\n"
            "                rows_md.append(f'| {cid} | {n} | {len(new_seq)} | {len(lseq)} | {len(rseq)} | {len(lseq)+len(rseq)} | {lr} | {rr} | 0 | 0 |')\n"
            "        Path(out_fa).write_text(''.join(out_lines), encoding='ascii')\n"
            "        md = [\n"
            "            f'| Contigs extended | {len(rows_md)} |',\n"
            "            '',\n"
            "            '## Extensions Applied',\n"
            "            '| Contig | Original bp | Final bp | Left +bp | Right +bp | Total +bp | Left read | Right read | Left trim | Right trim |',\n"
            "            '|---|---|---|---|---|---|---|---|---|---|',\n"
            "            *rows_md,\n"
            "        ]\n"
            "        Path(report).write_text('\\n'.join(md) + '\\n', encoding='utf-8')\n"
            "    else:\n"
            "        raise SystemExit(2)\n",
            encoding="utf-8",
        )

        comp_home = self.dir / "real_flow_telocomp_home"
        (comp_home / "source/bin").mkdir(parents=True, exist_ok=True)
        (comp_home / "overlay").mkdir(parents=True, exist_ok=True)
        (comp_home / "source/bin/telocomp_Filter_1.py").write_text(
            "import re, sys\n"
            "from pathlib import Path\n"
            "CIGAR_RE = re.compile(r'(\\d+)([MIDNSHP=X])')\n"
            "def read_fai(path):\n"
            "    return {line.split('\\t')[0]: int(line.split('\\t')[1]) for line in Path(path).read_text().splitlines() if line}\n"
            "def processSamlines(stream, fai):\n"
            "    raw = stream.read().encode('utf-8')\n"
            "    Path('filtered_input.sam').write_bytes(raw)\n"
            "    kept = []\n"
            "    for line in raw.splitlines(True):\n"
            "        if line.startswith(b'@'):\n"
            "            kept.append(line)\n"
            "            continue\n"
            "        f = line.decode('ascii').rstrip('\\n').split('\\t')\n"
            "        if int(f[1]) & 0x904:\n"
            "            continue\n"
            "        chrom, pos1, cigar = f[2], int(f[3]), f[5]\n"
            "        if chrom not in fai or cigar == '*':\n"
            "            continue\n"
            "        ops = [(op, int(n)) for n, op in CIGAR_RE.findall(cigar)]\n"
            "        ref_len = sum(n for op, n in ops if op in 'MDN=X')\n"
            "        end1 = pos1 + ref_len - 1\n"
            "        if (pos1 == 1 and ops[0][0] == 'S') or (end1 == fai[chrom] and ops[-1][0] == 'S'):\n"
            "            kept.append(line)\n"
            "    out = b''.join(kept)\n"
            "    Path('filtered_output.sam').write_bytes(out)\n"
            "    sys.stdout.buffer.write(out)\n"
            "    sys.stdout.buffer.flush()\n",
            encoding="utf-8",
        )
        return clip_home, comp_home

    def _run_bam_driven_telocomp_builder(self, cwd: Path) -> None:
        """BAM-driven TeloComp Max builder extracting genuine overhangs from mapping.json + real BAM."""
        cigar_re = re.compile(r"(\d+)([MIDNSHP=X])")
        spec = json.loads((cwd / "mapping.json").read_text(encoding="utf-8"))
        contigs: list[tuple[str, str]] = []
        cur_h, cur_s = None, []
        for line in (cwd / "ref.fa").read_text(encoding="ascii").splitlines():
            if line.startswith(">"):
                if cur_h is not None:
                    contigs.append((cur_h, "".join(cur_s)))
                cur_h, cur_s = line, []
            else:
                cur_s.append(line.strip())
        if cur_h is not None:
            contigs.append((cur_h, "".join(cur_s)))
        lengths = {h[1:].split()[0]: len(s) for h, s in contigs}
        targets = set(spec["targets"])
        best: dict[str, tuple[str, str, str, bool, int, int]] = {}
        for platform, bam in spec["bams"].items():
            sam_txt = subprocess.check_output([str(self.samtools), "view", str(cwd / bam)], text=True)
            for line in sam_txt.splitlines():
                f = line.split("\t")
                read, flag, chrom, pos1, cigar, seq = f[0], int(f[1]), f[2], int(f[3]), f[5], f[9]
                if flag & 0x904:
                    continue
                ops = [(op, int(n)) for n, op in cigar_re.findall(cigar)]
                ref_len = sum(n for op, n in ops if op in "MDN=X")
                start0, end0 = pos1 - 1, pos1 - 1 + ref_len
                n = lengths[chrom]
                if start0 == 0 and ops[0][0] == "S" and f"{chrom}.L" in targets:
                    ext = seq[: ops[0][1]]
                    k = f"{chrom}.L"
                    if k not in best or len(ext) > len(best[k][1]):
                        best[k] = (read, ext, platform, bool(flag & 0x10), start0, end0)
                if end0 == n and ops[-1][0] == "S" and f"{chrom}.R" in targets:
                    ext = seq[-ops[-1][1] :]
                    k = f"{chrom}.R"
                    if k not in best or len(ext) > len(best[k][1]):
                        best[k] = (read, ext, platform, bool(flag & 0x10), start0, end0)
        evidence = {}
        out_lines = []
        for hdr, seq in contigs:
            cid = hdr[1:].split()[0]
            l_ext = best[f"{cid}.L"][1] if f"{cid}.L" in best else ""
            r_ext = best[f"{cid}.R"][1] if f"{cid}.R" in best else ""
            out_lines.append(hdr + "\n" + l_ext + seq + r_ext + "\n")
        for key, (read, ext, platform, rev, start0, end0) in best.items():
            evidence[key] = {
                "platform": platform,
                "reverse": rev,
                "interval": [start0, end0],
                "trim": 0,
                "net": len(ext),
                "extension": ext,
                "reads": [read],
                "method": "TeloComp.Max_length",
                "support_tier": "tool_native_read_support",
            }
        (cwd / "proposal.fa").write_text("".join(out_lines), encoding="ascii")
        (cwd / "max-evidence.json").write_text(json.dumps(evidence), encoding="utf-8")

    def test_finding7_portable_durable_receipt_external_cache_eviction_and_relocation(self):
        parent_fa = self.dir / "parent_f7.fa"
        parent_fa.write_bytes(self.ref_bytes)
        parent = self.stack.enter_context(Genome(parent_fa, self.dir))
        clip_home, _ = self._build_realistic_consumer_overlays()
        fake_lock = {"tools": {"teloclip": {"recipe": "cgat.tel.clip.additions.v1"}}}
        census = {"motif": "TTAGGG", "targets": ["chr1.L", "chr1.R", "chr2.L"]}
        groups = {"hifi": [str(self.raw_reads)], "ont": []}
        pysam_mod = _samtools_pysam_shim(self.samtools)

        # 1. External ABSOLUTE cache_root outside layout.root!
        ext_abs_cache_root = Path(self.stack.enter_context(tempfile.TemporaryDirectory())) / "ext_abs_cache"
        ext_abs_cache = TelomereAlignmentCache(ext_abs_cache_root)
        job_in_ws = self.layout.path("04_refinement/automatic/telomere/lgz/teloclip/02_jobs/attempt_ext_abs")
        job_in_ws.mkdir(parents=True)

        with (
            patch("telomere_recipes.resolve", return_value={"tool": "teloclip", "schema": "cgat.telomere-runtime.v1"}),
            patch("telomere_recipes.load_lock", return_value=fake_lock),
            patch("telomere_recipes.runtime_path", return_value=clip_home),
            patch("telomere_recipes.prepare_native_reads", return_value={"conversions": {"hifi": self.conv}}),
            patch.dict(sys.modules, {"pysam": pysam_mod}),
        ):
            _, _, _, meta_abs = execute_tel_recipe(
                "teloclip",
                self.layout,
                job_in_ws,
                parent,
                census,
                groups,
                4,
                alignment_cache=ext_abs_cache,
                parent_lineage=self.lineage,
            )

            # 2. External RELATIVE cache_root outside layout.root!
            rel_base = Path(self.stack.enter_context(tempfile.TemporaryDirectory()))
            prev_cwd = os.getcwd()
            os.chdir(rel_base)
            try:
                ext_rel_cache = TelomereAlignmentCache(Path("relative_ext_cache"))
                job_rel = self.layout.path("04_refinement/automatic/telomere/lgz/teloclip/02_jobs/attempt_ext_rel")
                job_rel.mkdir(parents=True)
                _, _, _, meta_rel = execute_tel_recipe(
                    "teloclip",
                    self.layout,
                    job_rel,
                    parent,
                    census,
                    groups,
                    4,
                    alignment_cache=ext_rel_cache,
                    parent_lineage=self.lineage,
                )
            finally:
                os.chdir(prev_cwd)

        for meta in (meta_abs, meta_rel):
            prod = meta["shared_alignment_producers"]["hifi"]
            relpath = prod["producer_receipt_relpath"]
            self.assertFalse(relpath.startswith("/"))
            self.assertNotIn("..", Path(relpath).parts)
            durable_path = self.layout.path(relpath)
            self.assertTrue(durable_path.is_file())
            self.assertTrue(durable_path.resolve().is_relative_to(self.layout.root.resolve()))

        # Delete the ENTIRE external scratch cache directory (SAM + scratch producer.json)!
        shutil.rmtree(ext_abs_cache_root)
        shutil.rmtree(rel_base / "relative_ext_cache")

        # Durable receipt inside workspace MUST still validate cleanly!
        prod_abs = meta_abs["shared_alignment_producers"]["hifi"]
        validated_after_eviction = validate_producer_receipt(
            self.layout.path(prod_abs["producer_receipt_relpath"]),
            prod_abs["producer_receipt_sha256"],
        )
        self.assertEqual(validated_after_eviction["artifact"]["uncompressed_sha256"], prod_abs["uncompressed_sha256"])

        # Relocate/copy entire workspace to a brand new path and remove original workspace!
        relocated_root = Path(self.stack.enter_context(tempfile.TemporaryDirectory())) / "relocated_ws"
        shutil.copytree(self.layout.root, relocated_root)
        validated_relocated = validate_producer_receipt(
            relocated_root / prod_abs["producer_receipt_relpath"],
            prod_abs["producer_receipt_sha256"],
        )
        self.assertEqual(validated_relocated, validated_after_eviction)

    def test_finding8_paired_direct_cold_warm_downstream_acceptance_gate(self):
        parent_fa = self.dir / "parent_f8.fa"
        parent_fa.write_bytes(self.ref_bytes)
        parent = self.stack.enter_context(Genome(parent_fa, self.dir))
        clip_home, comp_home = self._build_realistic_consumer_overlays()
        fake_lock = {
            "tools": {
                "teloclip": {"recipe": "cgat.tel.clip.additions.v1"},
                "telocomp": {"recipe": "cgat.tel.comp.max.v1"},
            }
        }
        census = {"motif": "TTAGGG", "targets": ["chr1.L", "chr1.R", "chr2.L"]}
        groups = {"hifi": [str(self.raw_reads)], "ont": []}
        pysam_mod = _samtools_pysam_shim(self.samtools)

        orig_run = subprocess.run

        def intercept_telocomp_driver(cmd, **kwargs):
            if any("telomere_telocomp.py" in str(a) for a in cmd):
                self._run_bam_driven_telocomp_builder(Path(kwargs["cwd"]))
                return subprocess.CompletedProcess(cmd, 0)
            return orig_run(cmd, **kwargs)

        def fake_runtime_path(_prefix, tool, _lock):
            return clip_home if tool == "teloclip" else comp_home

        def bam_sam_dump(bam_path: Path) -> bytes:
            return subprocess.check_output([str(self.samtools), "view", "-h", "--no-PG", str(bam_path)])

        def bam_idxstats(bam_path: Path) -> bytes:
            return subprocess.check_output([str(self.samtools), "idxstats", str(bam_path)])

        def run_one(tool: str, label: str, **extra_kwargs):
            job = self.layout.path(f"04_refinement/automatic/telomere/lgz/{tool}/02_jobs/{label}")
            job.mkdir(parents=True)
            proposal, status, evidence, meta = execute_tel_recipe(
                tool, self.layout, job, parent, census, groups, 4, **extra_kwargs
            )
            with Genome(proposal, self.dir) as cand:
                decisions, accepted = admit(parent, cand, evidence, census["targets"], RULES)
            return {
                "job": job,
                "proposal_bytes": proposal.read_bytes(),
                "status": status,
                "evidence": evidence,
                "meta": meta,
                "decisions": decisions,
                "accepted": accepted,
                "filter_in": (job / "filtered_input.sam").read_bytes(),
                "filter_out": (job / "filtered_output.sam").read_bytes(),
                "bam_sam": bam_sam_dump(job / "hifi.bam"),
                "bam_bytes": (job / "hifi.bam").read_bytes(),
                "bai_bytes": (job / "hifi.bam.bai").read_bytes(),
                "idxstats": bam_idxstats(job / "hifi.bam"),
                "mapping_json": json.loads((job / "mapping.json").read_text(encoding="utf-8")),
            }

        with (
            patch("telomere_recipes.resolve", side_effect=lambda t: {"tool": t, "schema": "cgat.telomere-runtime.v1"}),
            patch("telomere_recipes.load_lock", return_value=fake_lock),
            patch("telomere_recipes.runtime_path", side_effect=fake_runtime_path),
            patch("telomere_recipes.prepare_native_reads", return_value={"conversions": {"hifi": self.conv}}),
            patch("telomere_recipes.subprocess.run", side_effect=intercept_telocomp_driver),
            patch.dict(sys.modules, {"pysam": pysam_mod}),
        ):
            # Verify Minor Cleanup #1: direct mode does NOT hash parent.path for fallback lineage!
            with patch("telomere_recipes.sha256_file", side_effect=AssertionError("must not hash parent when cache disabled")):
                clip_direct = run_one("teloclip", "clip_direct", use_shared_cache=False)
                comp_direct = run_one("telocomp", "comp_direct", use_shared_cache=False)

            self.assertNotIn("shared_alignment_producers", clip_direct["meta"])
            self.assertNotIn("shared_alignment_producers", comp_direct["meta"])

            # Paired cold-cache (teloclip) -> warm-cache (telocomp) -> warm-cache (teloclip)
            clip_cold = run_one("teloclip", "clip_cold", use_shared_cache=True, parent_lineage=self.lineage)
            comp_warm = run_one("telocomp", "comp_warm", use_shared_cache=True, parent_lineage=self.lineage)
            clip_warm = run_one("teloclip", "clip_warm", use_shared_cache=True, parent_lineage=self.lineage)

            # Separate fresh cache so telocomp ALSO runs its own cold miss followed by warm reuse!
            comp_fresh_cache = TelomereAlignmentCache(self.dir / "comp_cold_cache")
            comp_cold = run_one("telocomp", "comp_cold", alignment_cache=comp_fresh_cache, parent_lineage=self.lineage)
            comp_warm2 = run_one("telocomp", "comp_warm2", alignment_cache=comp_fresh_cache, parent_lineage=self.lineage)

            # Verify genuine non-trivial terminal extensions were proposed, bound, and ADMITTED!
            self.assertEqual(set(clip_direct["accepted"].keys()), {"chr1.L", "chr1.R"})
            self.assertEqual(set(comp_direct["accepted"].keys()), {"chr1.L", "chr1.R"})
            for end, expected_mol in (("chr1.L", "m1/100/ccs"), ("chr1.R", "m2/200/ccs")):
                self.assertEqual(clip_direct["decisions"][end]["decision"], "accepted")
                self.assertEqual(clip_direct["decisions"][end]["reason"], "verified_terminal_addition")
                self.assertTrue(clip_direct["decisions"][end]["after"]["present"])
                self.assertEqual(clip_direct["evidence"][end]["bindings"][0]["original_id"], expected_mol)
                self.assertEqual(comp_direct["evidence"][end]["bindings"][0]["original_id"], expected_mol)

            # Verify cold vs warm cache reuse & provenance binding for BOTH tools!
            self.assertFalse(clip_cold["meta"]["shared_alignment_producers"]["hifi"]["reused"])
            self.assertTrue(comp_warm["meta"]["shared_alignment_producers"]["hifi"]["reused"])
            self.assertTrue(clip_warm["meta"]["shared_alignment_producers"]["hifi"]["reused"])
            self.assertFalse(comp_cold["meta"]["shared_alignment_producers"]["hifi"]["reused"])
            self.assertTrue(comp_warm2["meta"]["shared_alignment_producers"]["hifi"]["reused"])
            self.assertEqual(
                clip_cold["meta"]["shared_alignment_producers"]["hifi"]["producer_receipt_sha256"],
                comp_warm["meta"]["shared_alignment_producers"]["hifi"]["producer_receipt_sha256"],
            )
            self.assertEqual(
                comp_cold["meta"]["shared_alignment_producers"]["hifi"]["producer_receipt_sha256"],
                comp_warm2["meta"]["shared_alignment_producers"]["hifi"]["producer_receipt_sha256"],
            )

            # Exact parity across Direct vs Cold vs Warm for BOTH teloclip AND telocomp!
            parity_fields = (
                "filter_in",
                "filter_out",
                "bam_sam",
                "bam_bytes",
                "bai_bytes",
                "idxstats",
                "mapping_json",
                "proposal_bytes",
                "status",
                "evidence",
                "decisions",
                "accepted",
            )
            for field in parity_fields:
                with self.subTest(tool="teloclip", compare="cold_vs_direct", field=field):
                    self.assertEqual(clip_cold[field], clip_direct[field])
                with self.subTest(tool="teloclip", compare="warm_vs_direct", field=field):
                    self.assertEqual(clip_warm[field], clip_direct[field])
                with self.subTest(tool="telocomp", compare="cold_vs_direct", field=field):
                    self.assertEqual(comp_cold[field], comp_direct[field])
                with self.subTest(tool="telocomp", compare="warm_vs_direct", field=field):
                    self.assertEqual(comp_warm[field], comp_direct[field])
                with self.subTest(tool="telocomp", compare="warm2_vs_direct", field=field):
                    self.assertEqual(comp_warm2[field], comp_direct[field])

            # Quota fallback in execute() succeeds when sources stay intact and produces exact parity!
            tight = TelomereAlignmentCache(self.dir / "tight_f8_cache", min_free_bytes=10**18)
            clip_fb = run_one("teloclip", "clip_quota_fb", alignment_cache=tight, parent_lineage=self.lineage)
            self.assertNotIn("shared_alignment_producers", clip_fb["meta"])
            self.assertEqual(clip_fb["proposal_bytes"], clip_direct["proposal_bytes"])
            self.assertEqual(clip_fb["accepted"], clip_direct["accepted"])

            # Quota fallback MUST fail closed if a source mutates during cache attempt!
            job_mut_fb = self.layout.path("04_refinement/automatic/telomere/lgz/teloclip/02_jobs/clip_mut_fb")
            job_mut_fb.mkdir(parents=True)

            class _MutatingQuotaCache(TelomereAlignmentCache):
                def get_or_produce(self, **kwargs):
                    bed = kwargs["targets_bed"]
                    bed.write_text("chr2\t0\t10\n", encoding="ascii")
                    raise CacheQuotaError("injected quota pressure after mutation")

            with self.assertRaisesRegex(AlignmentCacheError, "changed during cache quota fallback"):
                execute_tel_recipe(
                    "teloclip",
                    self.layout,
                    job_mut_fb,
                    parent,
                    census,
                    groups,
                    4,
                    alignment_cache=_MutatingQuotaCache(self.dir / "mut_fb_cache"),
                    parent_lineage=self.lineage,
                )

    def test_item1_interrupted_bam_bai_replace_fence_and_recovery(self):
        cache = TelomereAlignmentCache(self.dir / "cache_item1")
        job, ref, fai, bed = self._prepare_job("item1_job")
        res = self._call_cache(cache, job, ref, fai, bed)
        log = job / "commands.log"
        bam = "hifi.bam"
        pass_filt = [sys.executable, "-c", "import sys; sys.stdout.buffer.write(sys.stdin.buffer.read())"]
        sort_cmd = [str(self.samtools), "sort", "-m", "256M", "-o", bam, "-"]

        # Simulate abrupt interruption right between first os.replace(bam) and second os.replace(bai),
        # bypassing Python exception cleanup (as on SIGKILL): leave hifi.bam present, bai absent,
        # ready marker absent, and an orphaned .bam-stage-* dir.
        orig_replace = os.replace
        calls = [0]

        def simulate_sigkill_after_bam_replace(src, dst):
            calls[0] += 1
            orig_replace(src, dst)
            if calls[0] == 1:
                raise SystemExit(99)

        with patch("telomere_recipes.os.replace", side_effect=simulate_sigkill_after_bam_replace):
            with self.assertRaises(SystemExit):
                _run_consumer_pipeline(
                    cached=res,
                    sam=str(self.samtools),
                    bam=bam,
                    filt_cmd=pass_filt,
                    sort_cmd=sort_cmd,
                    cwd=job,
                    log_path=log,
                    env=dict(os.environ),
                )
        # Re-create an orphaned half-published state (SIGKILL leaves bam + stage without cleanup).
        (job / bam).write_bytes(b"half-published-bam")
        orphan_stage = job / f".bam-stage-{bam}-orphan"
        orphan_stage.mkdir()
        (orphan_stage / "hifi.bam.bai").write_bytes(b"orphan-bai")

        # Reader MUST reject the incomplete pair lacking a verified completion marker!
        with self.assertRaises(AlignmentCacheError):
            verify_committed_bam_pair(job, bam)

        # Restarting _run_consumer_pipeline cleans up attempt-owned partials and commits a verified pair!
        _run_consumer_pipeline(
            cached=res,
            sam=str(self.samtools),
            bam=bam,
            filt_cmd=pass_filt,
            sort_cmd=sort_cmd,
            cwd=job,
            log_path=log,
            env=dict(os.environ),
        )
        self.assertFalse(orphan_stage.exists())
        marker = verify_committed_bam_pair(job, bam)
        self.assertEqual(marker["bam"], bam)
        self.assertEqual(marker["bam_sha256"], hashlib.sha256((job / bam).read_bytes()).hexdigest())
        self.assertEqual(marker["bai_sha256"], hashlib.sha256((job / (bam + ".bai")).read_bytes()).hexdigest())

    def test_item2_relative_path_env_anchored_to_job_cwd(self):
        caller_dir = self.dir / "item2_caller"
        job_dir, ref, fai, bed = self._prepare_job("item2_job")
        (caller_dir / "bin").mkdir(parents=True)
        (job_dir / "bin").mkdir(parents=True)

        caller_mm = _write_executable(
            caller_dir / "bin/minimap2",
            f"#!/usr/bin/env bash\n"
            f"if [ \"${{1:-}}\" = \"--version\" ]; then echo '2.31-caller'; exit 0; fi\n"
            f"exec {self.minimap2} \"$@\"\n",
        )
        _write_executable(
            caller_dir / "bin/samtools",
            f"#!/usr/bin/env bash\n"
            f"if [ \"${{1:-}}\" = \"--version\" ]; then echo 'samtools-caller'; exit 0; fi\n"
            f"exec {self.samtools} \"$@\"\n",
        )
        job_mm = _write_executable(
            job_dir / "bin/minimap2",
            f"#!/usr/bin/env bash\n"
            f"if [ \"${{1:-}}\" = \"--version\" ]; then echo \"2.31-job-$(basename $PWD)\"; exit 0; fi\n"
            f"exec {self.minimap2} \"$@\"\n",
        )
        job_st = _write_executable(
            job_dir / "bin/samtools",
            f"#!/usr/bin/env bash\n"
            f"if [ \"${{1:-}}\" = \"--version\" ]; then echo \"samtools-job-$(basename $PWD)\"; exit 0; fi\n"
            f"exec {self.samtools} \"$@\"\n",
        )

        cache = TelomereAlignmentCache(self.dir / "cache_item2")
        prev_cwd = os.getcwd()
        os.chdir(caller_dir)
        try:
            for rel_path_val in ("bin", ":bin"):
                env_rel = {**os.environ, "PATH": f"{rel_path_val}:{os.environ.get('PATH', '')}"}
                res = self._call_cache(
                    cache,
                    job_dir,
                    ref,
                    fai,
                    bed,
                    mapper=Path("minimap2"),
                    samtools=Path("samtools"),
                    env=env_rel,
                )
                rec = validate_producer_receipt(res.producer_receipt_path, res.producer_receipt_sha256)
                self.assertEqual(rec["binding"]["mapper_binary_sha256"], hashlib.sha256(job_mm.read_bytes()).hexdigest())
                self.assertNotEqual(
                    rec["binding"]["mapper_binary_sha256"], hashlib.sha256(caller_mm.read_bytes()).hexdigest()
                )
                self.assertEqual(rec["binding"]["samtools_binary_sha256"], hashlib.sha256(job_st.read_bytes()).hexdigest())
                self.assertEqual(rec["tool_versions"]["minimap2"], "2.31-job-item2_job")
                self.assertEqual(rec["tool_versions"]["samtools"], "samtools-job-item2_job")
        finally:
            os.chdir(prev_cwd)

    def test_item3_cross_instance_pin_and_cold_expected_digest_pre_rename(self):
        job, ref, fai, bed = self._prepare_job("item3_job")

        # (a) Cross-instance provenance pin detects substitution of a genuinely produced entry
        #     with a different storage encoding / receipt digest!
        cache_root = self.dir / "cache_item3_main"
        alt_root = self.dir / "cache_item3_alt"
        c_gz = TelomereAlignmentCache(cache_root, compress=True)
        c_plain = TelomereAlignmentCache(alt_root, compress=False)
        r_gz = self._call_cache(c_gz, job, ref, fai, bed)
        r_plain = self._call_cache(c_plain, job, ref, fai, bed)
        self.assertEqual(r_gz.key, r_plain.key)
        self.assertNotEqual(r_gz.producer_receipt_sha256, r_plain.producer_receipt_sha256)

        # Substitute entry_dir in cache_root with the genuinely produced uncompressed entry
        # while leaving .pins/<key>.json untouched.
        target_entry = cache_root / r_gz.key
        for p in target_entry.iterdir():
            p.chmod(0o600)
        shutil.rmtree(target_entry)
        shutil.copytree(alt_root / r_plain.key, target_entry)

        # A BRAND-NEW TelomereAlignmentCache instance MUST reject the substituted entry!
        fresh = TelomereAlignmentCache(cache_root, compress=True)
        with self.assertRaisesRegex(AlignmentCacheError, "persisted pin"):
            self._call_cache(fresh, job, ref, fai, bed)

        # (b) Cold call with an intentionally wrong expected_receipt_sha256 MUST fail BEFORE rename
        #     and leave NO published entry on disk for a subsequent unpinned call!
        cold_root = self.dir / "cache_item3_cold_pin"
        cold_cache = TelomereAlignmentCache(cold_root)
        with self.assertRaisesRegex(AlignmentCacheError, "expected_receipt_sha256"):
            self._call_cache(cold_cache, job, ref, fai, bed, expected_receipt_sha256="0" * 64)
        self.assertEqual([p for p in cold_root.iterdir() if not p.name.startswith(".")], [])
        self.assertEqual(list((cold_root / ".pins").iterdir()), [])

        # Subsequent unpinned call runs a fresh cold miss (NOT a reuse of a leaked entry!).
        unpinned = self._call_cache(TelomereAlignmentCache(cold_root), job, ref, fai, bed)
        self.assertFalse(unpinned.reused)

    @patch.dict(os.environ, CGAT_STRICT_VERIFY="1")
    def test_item4_spool_cap_fd_cleanup_error_priority_and_spool_fallback(self):
        job, ref, fai, bed = self._prepare_job("item4_job")

        # 1. Spool cap: entry fits compressed under max_cache_bytes, but uncompressed spool exceeds remaining cap!
        probe_cache = TelomereAlignmentCache(self.dir / "item4_probe")
        probe = self._call_cache(probe_cache, job, ref, fai, bed)
        entry_total = (
            sum(p.stat().st_size for p in probe.sam_path.parent.iterdir() if p.is_file())
            + (self.dir / "item4_probe" / ".pins" / f"{probe.key}.json").stat().st_size
        )
        tight_spool_cap = entry_total + 128
        self.assertLess(tight_spool_cap - entry_total, probe.uncompressed_bytes)
        capped_cache = TelomereAlignmentCache(self.dir / "item4_spool_cap", max_cache_bytes=tight_spool_cap)
        r_capped = self._call_cache(capped_cache, job, ref, fai, bed)
        with self.assertRaises(CacheQuotaError):
            r_capped.open_stream()

        # 2. ENOSPC at TemporaryFile() during open_stream() -> CacheQuotaError (not raw OSError) + ZERO fd leak!
        open_fds_before = len(os.listdir("/proc/self/fd"))
        with patch("telomere_alignment_cache.tempfile.TemporaryFile", side_effect=OSError(errno.ENOSPC, "no space")):
            with self.assertRaises(CacheQuotaError):
                probe.open_stream()
        open_fds_after = len(os.listdir("/proc/self/fd"))
        self.assertEqual(open_fds_before, open_fds_after)

        # 3. Spool dir creation failure with ENOSPC raises CacheQuotaError (never silently relocates to /tmp!).
        spool_root = self.dir / "item4_spool_mkdir_fail"
        spool_cache = TelomereAlignmentCache(spool_root)
        r_spool = self._call_cache(spool_cache, job, ref, fai, bed)
        orig_mkdir = Path.mkdir

        def fail_spool_mkdir(self_p, *args, **kwargs):
            if self_p.name == ".spool":
                raise OSError(errno.ENOSPC, "no space for spool dir")
            return orig_mkdir(self_p, *args, **kwargs)

        with patch.object(Path, "mkdir", autospec=True, side_effect=fail_spool_mkdir):
            with self.assertRaises(CacheQuotaError):
                r_spool.open_stream()

        # 4. Error priority: minimap2 exits 7 AND commands.log open raises ENOSPC ->
        #    MUST preserve RuntimeError("minimap2 failed with exit code 7"), NEVER CacheQuotaError!
        mm_exit7 = _write_executable(
            self.dir / "item4_mm_exit7",
            "#!/usr/bin/env bash\n"
            "if [ \"${1:-}\" = \"--version\" ]; then echo '2.31-r1302'; exit 0; fi\n"
            "echo 'mapper failed stderr' >&2\n"
            "printf '@HD\\tVN:1.6\\tSO:unsorted\\n@SQ\\tSN:chr1\\tLN:6000\\n'\n"
            "exit 7\n",
        )
        orig_path_open = Path.open

        def fail_log_open(self_p, *args, **kwargs):
            if self_p.name == "commands.log":
                raise OSError(errno.ENOSPC, "log filesystem full")
            return orig_path_open(self_p, *args, **kwargs)

        prio_cache = TelomereAlignmentCache(self.dir / "item4_err_prio")
        with patch.object(Path, "open", autospec=True, side_effect=fail_log_open):
            with self.assertRaisesRegex(RuntimeError, "minimap2 failed with exit code 7"):
                self._call_cache(prio_cache, job, ref, fai, bed, mapper=mm_exit7)

        # 5. Pre-child spool CacheQuotaError inside execute() triggers source+binary-revalidated direct fallback!
        parent_fa = self.dir / "parent_item4.fa"
        parent_fa.write_bytes(self.ref_bytes)
        parent = self.stack.enter_context(Genome(parent_fa, self.dir))
        clip_home, _ = self._build_realistic_consumer_overlays()
        fake_lock = {"tools": {"teloclip": {"recipe": "cgat.tel.clip.additions.v1"}}}
        census = {"motif": "TTAGGG", "targets": ["chr1.L", "chr1.R", "chr2.L"]}
        groups = {"hifi": [str(self.raw_reads)], "ont": []}
        pysam_mod = _samtools_pysam_shim(self.samtools)

        job_spool_fb = self.layout.path("04_refinement/automatic/telomere/lgz/teloclip/02_jobs/item4_spool_fb")
        job_spool_fb.mkdir(parents=True)
        with (
            patch("telomere_recipes.resolve", return_value={"tool": "teloclip", "schema": "cgat.telomere-runtime.v1"}),
            patch("telomere_recipes.load_lock", return_value=fake_lock),
            patch("telomere_recipes.runtime_path", return_value=clip_home),
            patch("telomere_recipes.prepare_native_reads", return_value={"conversions": {"hifi": self.conv}}),
            patch.dict(sys.modules, {"pysam": pysam_mod}),
        ):
            _, status, _, meta = execute_tel_recipe(
                "teloclip",
                self.layout,
                job_spool_fb,
                parent,
                census,
                groups,
                4,
                alignment_cache=capped_cache,
                parent_lineage=self.lineage,
            )
            self.assertEqual(status, "completed")
            self.assertNotIn("shared_alignment_producers", meta)

            # Binary change during quota fallback MUST fail closed (NOT silently retry direct)!
            job_bin_mut = self.layout.path("04_refinement/automatic/telomere/lgz/teloclip/02_jobs/item4_bin_mut")
            job_bin_mut.mkdir(parents=True)
            orig_sig = __import__("telomere_recipes")._source_signature
            sig_calls = [0]

            def mutated_mapper_on_recheck(p: Path):
                sig_calls[0] += 1
                ident, sha = orig_sig(p)
                if sig_calls[0] > 6 and p.name == "minimap2":
                    return ident, "f" * 64
                return ident, sha

            with patch("telomere_recipes._source_signature", side_effect=mutated_mapper_on_recheck):
                with self.assertRaisesRegex(AlignmentCacheError, "changed during cache quota fallback"):
                    execute_tel_recipe(
                        "teloclip",
                        self.layout,
                        job_bin_mut,
                        parent,
                        census,
                        groups,
                        4,
                        alignment_cache=capped_cache,
                        parent_lineage=self.lineage,
                    )

    @patch.dict(os.environ, CGAT_STRICT_VERIFY="1")
    def test_item5_utf8_pg_cl_parity_and_strict_hd_vn_and_duplicate_sq_tags(self):
        # 1. Real managed minimap2 | samtools with UTF-8 pathname in converted FASTA -> exact parity!
        utf8_dir = self.dir / "café_测试_reads"
        utf8_dir.mkdir()
        utf8_reads = utf8_dir / "reads.fa"
        utf8_reads.write_bytes(self.converted_fasta.read_bytes())

        job, ref, fai, bed = self._prepare_job("item5_utf8_job")
        # Direct native output
        p1 = subprocess.Popen(
            [str(self.minimap2), "-ax", "map-hifi", "-I", "8G", "-t", "1", "ref.fa", str(utf8_reads)],
            cwd=job,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        assert p1.stdout is not None
        p2 = subprocess.Popen(
            [str(self.samtools), "view", "-h", "-L", "targets.bed", "-"],
            cwd=job,
            stdin=p1.stdout,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        p1.stdout.close()
        direct_utf8_sam, _ = p2.communicate()
        p1.communicate()
        self.assertEqual(p1.returncode, 0)
        self.assertEqual(p2.returncode, 0)
        self.assertIn("café_测试_reads".encode("utf-8"), direct_utf8_sam)

        cache = TelomereAlignmentCache(self.dir / "cache_item5")
        cached = self._call_cache(cache, job, ref, fai, bed, converted_fasta=utf8_reads)
        with cached.open_stream() as s:
            self.assertEqual(s.read(), direct_utf8_sam)

        # 2. Negative header grammar checks: VN:nonsense and duplicate SN/LN tags in @SQ!
        bad_headers = {
            "hd_vn_nonsense": b"@HD\tVN:nonsense\tSO:unsorted\n@SQ\tSN:chr1\tLN:6000\n",
            "sq_dup_sn": b"@HD\tVN:1.6\n@SQ\tSN:chr1\tSN:chr2\tLN:6000\n",
            "sq_dup_ln": b"@HD\tVN:1.6\n@SQ\tSN:chr1\tLN:6000\tLN:6000\n",
            "hd_dup_vn": b"@HD\tVN:1.6\tVN:1.6\n@SQ\tSN:chr1\tLN:6000\n",
        }
        for name, payload in bad_headers.items():
            fake_st = _write_executable(
                self.dir / f"item5_bad_{name}",
                f"#!/usr/bin/env bash\n"
                f"if [ \"${{1:-}}\" = \"--version\" ]; then echo 'samtools 1.23.1'; exit 0; fi\n"
                f"cat >/dev/null\n"
                f"{sys.executable} -c \"import sys; sys.stdout.buffer.write({payload!r})\"\n"
                f"exit 0\n",
            )
            with self.subTest(bad_header=name):
                with self.assertRaises(AlignmentCacheError):
                    self._call_cache(cache, job, ref, fai, bed, samtools=fake_st)

    def test_item6_symlinked_alignment_producers_writes_nothing_outside_workspace(self):
        parent_fa = self.dir / "parent_item6.fa"
        parent_fa.write_bytes(self.ref_bytes)
        parent = self.stack.enter_context(Genome(parent_fa, self.dir))
        clip_home, _ = self._build_realistic_consumer_overlays()
        fake_lock = {"tools": {"teloclip": {"recipe": "cgat.tel.clip.additions.v1"}}}
        census = {"motif": "TTAGGG", "targets": ["chr1.L", "chr1.R", "chr2.L"]}
        groups = {"hifi": [str(self.raw_reads)], "ont": []}
        pysam_mod = _samtools_pysam_shim(self.samtools)

        outside_dir = Path(self.stack.enter_context(tempfile.TemporaryDirectory())) / "outside_target"
        outside_dir.mkdir()
        job = self.layout.path("04_refinement/automatic/telomere/lgz/teloclip/02_jobs/item6_symlink_job")
        job.mkdir(parents=True)
        (job / "alignment_producers").symlink_to(outside_dir)

        with (
            patch("telomere_recipes.resolve", return_value={"tool": "teloclip", "schema": "cgat.telomere-runtime.v1"}),
            patch("telomere_recipes.load_lock", return_value=fake_lock),
            patch("telomere_recipes.runtime_path", return_value=clip_home),
            patch("telomere_recipes.prepare_native_reads", return_value={"conversions": {"hifi": self.conv}}),
            patch.dict(sys.modules, {"pysam": pysam_mod}),
        ):
            with self.assertRaisesRegex(AlignmentCacheError, "symlink"):
                execute_tel_recipe(
                    "teloclip",
                    self.layout,
                    job,
                    parent,
                    census,
                    groups,
                    4,
                    use_shared_cache=True,
                    parent_lineage=self.lineage,
                )

        # ZERO files or temporary files may have been written into outside_dir!
        self.assertEqual(list(outside_dir.iterdir()), [])

    @patch.dict(os.environ, CGAT_STRICT_VERIFY="1")
    def test_r3_finding1_live_spool_reservations_across_streams_producers_and_stale_cleanup(self):
        job, ref, fai, bed = self._prepare_job("r3_f1_job")

        # Measure exact committed bytes for one entry and its uncompressed spool bytes.
        probe_root = self.dir / "r3_f1_probe"
        probe = self._call_cache(TelomereAlignmentCache(probe_root), job, ref, fai, bed)
        committed_one = (
            sum(p.stat().st_size for p in probe.sam_path.parent.iterdir() if p.is_file())
            + (probe_root / ".pins" / f"{probe.key}.json").stat().st_size
        )
        spool_bytes = probe.uncompressed_bytes

        # (a) Two concurrent open streams across fresh cache instances exceeding max_cache_bytes:
        #     cap fits committed_one + EXACTLY ONE live spool!
        cap_one_spool = committed_one + spool_bytes
        root_a = self.dir / "r3_f1_streams"
        c1 = TelomereAlignmentCache(root_a, max_cache_bytes=cap_one_spool)
        r1 = self._call_cache(c1, job, ref, fai, bed)
        c2 = TelomereAlignmentCache(root_a, max_cache_bytes=cap_one_spool)
        r2 = self._call_cache(c2, job, ref, fai, bed)
        self.assertTrue(r2.reused)

        s1 = r1.open_stream()
        try:
            # While s1 is live, a second stream via a fresh instance MUST be rejected!
            with self.assertRaises(CacheQuotaError):
                r2.open_stream()
            data1 = s1.read()
        finally:
            s1.close()

        # Once s1 closes and releases its reservation, r2.open_stream() MUST succeed!
        with r2.open_stream() as s2:
            self.assertEqual(s2.read(), data1)

        # (b) One open stream + concurrent second-key producer exceeding max_cache_bytes:
        #     cap fits (entry1 + spool1) AND fits (entry1 + entry2), but NOT (entry1 + spool1 + entry2)!
        cap_two_entries = committed_one + spool_bytes + 512
        self.assertGreaterEqual(cap_two_entries, committed_one * 2 + 256)
        self.assertGreater(committed_one * 2 + spool_bytes, cap_two_entries)
        root_b = self.dir / "r3_f1_producer"
        cb1 = TelomereAlignmentCache(root_b, max_cache_bytes=cap_two_entries)
        rb1 = self._call_cache(cb1, job, ref, fai, bed, threads=1)
        sb1 = rb1.open_stream()
        try:
            cb2 = TelomereAlignmentCache(root_b, max_cache_bytes=cap_two_entries)
            with self.assertRaises(CacheQuotaError):
                self._call_cache(cb2, job, ref, fai, bed, threads=2)
        finally:
            sb1.close()

        # After closing sb1, producing the second key MUST succeed!
        rb2 = self._call_cache(TelomereAlignmentCache(root_b, max_cache_bytes=cap_two_entries), job, ref, fai, bed, threads=2)
        self.assertFalse(rb2.reused)

        # (c) Stale unlocked reservation file from a dead process is reclaimed cleanly!
        stale_res = root_a / ".reservations" / "999999-stale.json"
        stale_res.parent.mkdir(parents=True, exist_ok=True)
        stale_res.write_text(json.dumps({"pid": 999999, "reserved_bytes": 999_999_999}) + "\n", encoding="utf-8")
        with r1.open_stream() as s_reclaimed:
            self.assertEqual(s_reclaimed.read(), data1)
        self.assertFalse(stale_res.exists())

    def test_r3_finding2_eviction_and_refill_durability_fence_with_surviving_pin(self):
        job, ref, fai, bed = self._prepare_job("r3_f2_job")
        root = self.dir / "r3_f2_evict_refill"
        c1 = TelomereAlignmentCache(root)

        # 1. Initial fill succeeds -> entry_dir + .durable + .pins/<key>.json exist.
        first = self._call_cache(c1, job, ref, fai, bed)
        self.assertFalse(first.reused)
        entry_dir = root / first.key
        pin_file = root / ".pins" / f"{first.key}.json"
        self.assertTrue((entry_dir / ".durable").is_file())
        self.assertTrue(pin_file.is_file())

        # 2. Evict ONLY entry_dir, leaving historical .pins/<key>.json intact!
        for p in entry_dir.iterdir():
            p.chmod(0o600)
        shutil.rmtree(entry_dir)
        self.assertFalse(entry_dir.exists())
        self.assertTrue(pin_file.is_file())

        # 3. Refill with injected post-rename sync_directories(root) failure!
        orig_sync = __import__("telomere_alignment_cache").sync_directories

        def fail_refill_root_sync(*paths):
            if entry_dir.exists():
                raise OSError(errno.EIO, "fsync failed after refill rename")
            return orig_sync(*paths)

        with patch("telomere_alignment_cache.sync_directories", side_effect=fail_refill_root_sync):
            with self.assertRaises(AlignmentCacheError) as ctx:
                self._call_cache(TelomereAlignmentCache(root), job, ref, fai, bed)
            self.assertNotIsInstance(ctx.exception, CacheQuotaError)

        # entry_dir became visible, pin_file is STILL preserved, but .durable was NOT written!
        self.assertTrue(entry_dir.is_dir())
        self.assertTrue(pin_file.is_file())
        self.assertFalse((entry_dir / ".durable").exists())

        # 4. Fresh TelomereAlignmentCache instance MUST fail closed (NOT return reused=True)!
        with self.assertRaisesRegex(AlignmentCacheError, "durability marker"):
            self._call_cache(TelomereAlignmentCache(root), job, ref, fai, bed)

    def test_r3_finding3_concurrent_first_use_durable_receipt_persistence(self):
        job, ref, fai, bed = self._prepare_job("r3_f3_job")
        ext_cache = TelomereAlignmentCache(self.dir / "r3_f3_ext_cache")
        cached = self._call_cache(ext_cache, job, ref, fai, bed)

        fresh_layout = initialize_workspace(self.dir / "r3_f3_fresh_ws", job_outputs=True, project_delivery=True)
        # Ensure .runtime/telomere/producer_receipts does NOT exist yet before the 8-way race!
        self.assertFalse(fresh_layout.path(".runtime/telomere/producer_receipts").exists())

        ext_jobs = []
        for i in range(8):
            d = self.dir / f"r3_f3_ext_attempt_{i}"
            d.mkdir()
            ext_jobs.append(d)

        barrier = threading.Barrier(len(ext_jobs))

        def persist_worker(attempt_dir: Path) -> str:
            barrier.wait()
            return _persist_durable_producer_receipt(fresh_layout, attempt_dir, "hifi", cached)

        with ThreadPoolExecutor(max_workers=len(ext_jobs)) as pool:
            futures = [pool.submit(persist_worker, d) for d in ext_jobs]
            relpaths = [f.result() for f in futures]

        self.assertEqual(len(relpaths), 8)
        self.assertEqual(len(set(relpaths)), 1)
        rel = relpaths[0]
        self.assertTrue(rel.startswith(".runtime/telomere/producer_receipts/"))
        self.assertFalse(rel.startswith("/"))
        self.assertNotIn("..", Path(rel).parts)
        validated = validate_producer_receipt(fresh_layout.path(rel), cached.producer_receipt_sha256)
        self.assertEqual(validated["key"], cached.key)

    @patch.dict(os.environ, CGAT_STRICT_VERIFY="1")
    def test_r4_1a_reservation_read_error_and_corrupt_metadata_fail_closed(self):
        job, ref, fai, bed = self._prepare_job("r4_1a_job")
        root = self.dir / "r4_1a_cache"
        probe = self._call_cache(TelomereAlignmentCache(root), job, ref, fai, bed)
        committed_one = (
            sum(p.stat().st_size for p in probe.sam_path.parent.iterdir() if p.is_file())
            + (root / ".pins" / f"{probe.key}.json").stat().st_size
        )
        cap_one_spool = committed_one + probe.uncompressed_bytes

        c1 = TelomereAlignmentCache(root, max_cache_bytes=cap_one_spool)
        r1 = self._call_cache(c1, job, ref, fai, bed)
        c2 = TelomereAlignmentCache(root, max_cache_bytes=cap_one_spool)
        r2 = self._call_cache(c2, job, ref, fai, bed)

        with r1.open_stream() as _live_s1:
            res_files = list((root / ".reservations").glob("*.json"))
            self.assertEqual(len(res_files), 1)
            live_res_path = res_files[0]

            # Inject EIO when opening the existing live reservation for inspection:
            # BOTH stream and producer admission MUST raise AlignmentCacheError (NOT CacheQuotaError, NOT succeed!).
            orig_os_open = os.open

            def fail_eio_on_res(path, flags, *args, **kwargs):
                if Path(path) == live_res_path:
                    raise OSError(errno.EIO, "injected reservation EIO")
                return orig_os_open(path, flags, *args, **kwargs)

            with patch("telomere_alignment_cache.os.open", side_effect=fail_eio_on_res):
                with self.assertRaises(AlignmentCacheError) as s_ctx:
                    r2.open_stream()
                self.assertNotIsInstance(s_ctx.exception, CacheQuotaError)

                with self.assertRaises(AlignmentCacheError) as p_ctx:
                    self._call_cache(c2, job, ref, fai, bed, threads=2)
                self.assertNotIsInstance(p_ctx.exception, CacheQuotaError)

        # Also verify a live LOCKED reservation with corrupt JSON fails closed on both paths!
        corrupt_res = root / ".reservations" / "corrupt-live.json"
        corrupt_fd = os.open(corrupt_res, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(corrupt_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            os.write(corrupt_fd, b"{corrupt json")
            with self.assertRaises(AlignmentCacheError) as sc_ctx:
                r2.open_stream()
            self.assertNotIsInstance(sc_ctx.exception, CacheQuotaError)
            with self.assertRaises(AlignmentCacheError) as pc_ctx:
                self._call_cache(c2, job, ref, fai, bed, threads=2)
            self.assertNotIsInstance(pc_ctx.exception, CacheQuotaError)
        finally:
            corrupt_res.unlink(missing_ok=True)
            fcntl.flock(corrupt_fd, fcntl.LOCK_UN)
            os.close(corrupt_fd)

    @patch.dict(os.environ, CGAT_STRICT_VERIFY="1")
    def test_r4_1b_min_free_bytes_protected_across_concurrent_admissions_without_max_cap(self):
        job, ref, fai, bed = self._prepare_job("r4_1b_job")
        root = self.dir / "r4_1b_cache"
        # Populate cache once with default headroom.
        base = self._call_cache(TelomereAlignmentCache(root), job, ref, fai, bed)
        spool_bytes = base.uncompressed_bytes
        self.assertGreater(spool_bytes, 1000)

        floor = 20_000
        # Room for 1 spool (floor + spool_bytes), strictly NOT room for 2 spools (floor + 2*spool_bytes)!
        sim_free = floor + spool_bytes + (spool_bytes // 2)
        self.assertLess(sim_free, floor + 2 * spool_bytes)
        fake_usage = shutil._ntuple_diskusage(10**9, 10**9 - sim_free, sim_free)

        c1 = TelomereAlignmentCache(root, min_free_bytes=floor, max_cache_bytes=None)
        r1 = self._call_cache(c1, job, ref, fai, bed)
        c2 = TelomereAlignmentCache(root, min_free_bytes=floor, max_cache_bytes=None)
        r2 = self._call_cache(c2, job, ref, fai, bed)

        orig_temp = tempfile.TemporaryFile
        entered_temp = threading.Event()
        release_temp = threading.Event()
        temp_calls = [0]

        def synchronized_temp(*args, **kwargs):
            temp_calls[0] += 1
            if temp_calls[0] == 1:
                entered_temp.set()
                release_temp.wait(timeout=5)
            return orig_temp(*args, **kwargs)

        def open_first():
            with r1.open_stream() as s:
                return s.read()

        with (
            patch("telomere_alignment_cache.shutil.disk_usage", return_value=fake_usage),
            patch("telomere_alignment_cache.tempfile.TemporaryFile", side_effect=synchronized_temp),
        ):
            with ThreadPoolExecutor(max_workers=1) as pool:
                fut1 = pool.submit(open_first)
                self.assertTrue(entered_temp.wait(timeout=5))
                try:
                    # While caller 1 holds a pending (not-yet-written) spool reservation:
                    # 1. Second concurrent stream MUST raise CacheQuotaError!
                    with self.assertRaises(CacheQuotaError):
                        r2.open_stream()
                    # 2. Competing producer with floor = sim_free - spool_bytes + 100 MUST raise CacheQuotaError!
                    c_prod = TelomereAlignmentCache(
                        root, min_free_bytes=sim_free - spool_bytes + 100, max_cache_bytes=None
                    )
                    with self.assertRaises(CacheQuotaError):
                        self._call_cache(c_prod, job, ref, fai, bed, threads=2)
                finally:
                    release_temp.set()
                data1 = fut1.result()

            # After caller 1 finishes and closes, caller 2 MUST succeed!
            with r2.open_stream() as s2:
                self.assertEqual(s2.read(), data1)

    @patch.dict(os.environ, CGAT_STRICT_VERIFY="1")
    def test_r4_1c_stale_reservation_reclaimed_in_default_uncapped_mode(self):
        job, ref, fai, bed = self._prepare_job("r4_1c_job")
        root = self.dir / "r4_1c_cache"
        res = self._call_cache(TelomereAlignmentCache(root), job, ref, fai, bed)

        # Spawn a real child process that opens an uncapped stream and crashes via os._exit(0)
        # without running Python cleanup, leaving an unlocked stale reservation file on disk.
        crash_script = (
            f"import os, sys\n"
            f"sys.path.insert(0, {_TOOLS_DIR!r})\n"
            f"from pathlib import Path\n"
            f"from telomere_alignment_cache import CachedSamResult\n"
            f"r = CachedSamResult(\n"
            f"    key={res.key!r}, sam_path=Path({str(res.sam_path)!r}), compressed={res.compressed!r},\n"
            f"    uncompressed_sha256={res.uncompressed_sha256!r}, stored_sha256={res.stored_sha256!r},\n"
            f"    producer_receipt_path=Path({str(res.producer_receipt_path)!r}),\n"
            f"    producer_receipt_sha256={res.producer_receipt_sha256!r}, reused=True,\n"
            f"    uncompressed_bytes={res.uncompressed_bytes!r}, stored_bytes={res.stored_bytes!r},\n"
            f"    cache_root=Path({str(root)!r}),\n"
            f")\n"
            f"s = r.open_stream()\n"
            f"assert s.read(3) == b'@HD'\n"
            f"os._exit(0)\n"
        )
        subprocess.run([sys.executable, "-c", crash_script], check=True)

        res_dir = root / ".reservations"
        stale_files = list(res_dir.glob("*.json"))
        self.assertEqual(len(stale_files), 1)

        # Normal uncapped (max_cache_bytes=None) reuse + read + explicit close MUST reclaim the stale file!
        warm = self._call_cache(TelomereAlignmentCache(root), job, ref, fai, bed)
        with warm.open_stream() as s:
            self.assertTrue(s.read().startswith(b"@HD"))
        self.assertEqual(list(res_dir.glob("*.json")), [])

    @patch.dict(os.environ, CGAT_STRICT_VERIFY="1")
    def test_r4_lifecycle_discarded_stream_finalizer_reclaims_fd_and_capacity(self):
        job, ref, fai, bed = self._prepare_job("r4_life_job")
        root = self.dir / "r4_life_cache"
        probe = self._call_cache(TelomereAlignmentCache(root), job, ref, fai, bed)
        committed_one = (
            sum(p.stat().st_size for p in probe.sam_path.parent.iterdir() if p.is_file())
            + (root / ".pins" / f"{probe.key}.json").stat().st_size
        )
        cap_one_spool = committed_one + probe.uncompressed_bytes

        capped = TelomereAlignmentCache(root, max_cache_bytes=cap_one_spool)
        handle = self._call_cache(capped, job, ref, fai, bed)

        gc.collect()
        fds_before = len(os.listdir("/proc/self/fd"))

        # Discard stream without calling .close() or using a context manager!
        prefix = handle.open_stream().read(3)
        self.assertEqual(prefix, b"@HD")
        gc.collect()

        fds_after = len(os.listdir("/proc/self/fd"))
        self.assertEqual(fds_before, fds_after)
        self.assertEqual(list((root / ".reservations").glob("*.json")), [])

        # Subsequent capped open MUST succeed!
        with handle.open_stream() as s:
            self.assertTrue(s.read().startswith(b"@HD"))

    def test_prewarm_reuses_verified_original_lgz_pool_for_published_copy(self):
        from refinement_reads import shared_cache

        # Tiny fixture just long enough for a unique hit outside both 200 kb margins.
        seq = _make_dna(927, 430_000)
        source = self.layout.path("grt/q/q3.fa")
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_text(f">chr1\n{seq}\n")
        metadata = self.layout.path("metadata/grt_final_path.json")
        metadata.parent.mkdir(parents=True, exist_ok=True)
        metadata.write_text(json.dumps({"q4_relpath": "grt/q/q3.fa"}))
        published = self.layout.path("05_final/00_lgz/assembly.fa")
        published.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, published)
        reads = self.dir / "pool.fa"
        reads.write_text(f">left\n{'TTAGGG' * 30}{seq[:3000]}\n>interior\n{seq[210000:215000]}\n"
                         f">right\n{seq[-3000:]}{'CCCTAA' * 30}\n>unmapped\n{'A' * 2000}\n")
        cache = TelomereAlignmentCache(self.dir / "pool-cache")
        parent = self.stack.enter_context(Genome(published, self.dir))

        def warm():
            info = prewarm_alignment_cache(
                self.layout, parent, {"targets": ["chr1.L", "chr1.R"]},
                {"hifi": [str(reads)], "ont": []}, 3, work_dir=self.dir, alignment_cache=cache,
            )["platforms"]["hifi"]
            path = cache.cache_root / info["key"]
            receipt = json.loads((path / "producer.json").read_bytes())
            artifact = receipt["artifact"]
            opener = gzip.open if artifact["compressed"] else open
            with opener(path / artifact["filename"], "rb") as stream:
                records = [line for line in stream if not line.startswith(b"@")]
            return info, receipt["binding"], records

        full, full_binding, full_records = warm()
        self.assertEqual(full["pool"], "full")
        self.assertNotIn("subset_pool", full_binding)
        self.assertEqual(len(full_records), 2)
        conv = prepare_fasta([str(reads)], shared_cache(self.layout))
        sub = prepare_read_subtraction(conv, source, "hifi", mode="auto")
        self.assertEqual(sub["terminal_safe"]["reads"], 3)  # overhangs + unmapped; no interior
        reduced, binding, records = warm()
        self.assertNotEqual(reduced["key"], full["key"])
        self.assertEqual(reduced["pool"], "terminal_safe")
        self.assertEqual(binding["minimap2_argv"][-1], "-")
        self.assertEqual(binding["subset_pool"]["ids_gz_sha256"], sub["terminal_safe"]["sha256"])
        self.assertEqual(binding["subset_pool"]["read_subtraction_receipt_sha256"], sub["receipt_sha256"])
        self.assertEqual(records, full_records)
        self.assertEqual(warm()[0], dict(reduced, reused=True))
        # Content-addressed binding survives rewriting the original source file as long
        # as the published assembly still matches the sealed subtraction digest.
        source.write_text(f">chr1\n{seq[::-1]}\n")
        self.assertEqual(warm()[0], dict(reduced, reused=True))
        # Equal path labels and lengths are NOT proof of equal assemblies: a subtraction
        # pool bound to a different same-length sequence must NOT be reused for published.
        shutil.rmtree(Path(sub["directory"]))
        prepare_read_subtraction(conv, source, "hifi", mode="auto")
        self.assertEqual(warm()[0], dict(full, reused=True))

    def test_legacy_180_subtracted_cache_adopted_by_prewarm_and_telseeker_parts(self):
        from refinement_read_subtraction import _set_readonly_tree
        from refinement_reads import prepare_degap_parts_for_subtraction, shared_cache
        from refinement_tools import fingerprint
        from run_orchestration import sha256_file
        from telomere_recipes import _canonical_lgz_baseline
        from workspace_migration import durable_json

        seq = _make_dna(928, 430_000)
        source = self.layout.path("grt/q/q3.fa")
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_text(f">chr1\n{seq}\n")
        metadata = self.layout.path("metadata/grt_final_path.json")
        metadata.parent.mkdir(parents=True, exist_ok=True)
        metadata.write_text(json.dumps({"q4_relpath": "grt/q/q3.fa"}))
        published = self.layout.path("05_final/00_lgz/assembly.fa")
        published.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, published)
        reads = self.dir / "legacy_pool.fa"
        reads.write_text(
            f">left\n{'TTAGGG' * 30}{seq[:3000]}\n>interior\n{seq[210000:215000]}\n"
            f">right\n{seq[-3000:]}{'CCCTAA' * 30}\n>unmapped\n{'A' * 2000}\n"
        )
        conv = prepare_fasta([str(reads)], shared_cache(self.layout))
        sub = prepare_read_subtraction(conv, source, "hifi", mode="auto")

        # Rewrite the sealed pool into an exact 180 legacy refinev2 layout:
        # engine_sha256 + baseline_path=q3.fa, no algo_version, and NO status field.
        orig_dir = Path(sub["directory"])
        saved = json.loads((orig_dir / "cache-binding.json").read_text())
        binding = saved["binding"]
        binding.pop("algo_version")
        binding.update(engine_sha256="e" * 64, baseline_path=str(source.resolve()))
        legacy_dir = orig_dir.with_name(fingerprint(binding))
        orig_dir.rename(legacy_dir)
        receipt_path = legacy_dir / "read-subtraction.json"
        receipt = json.loads(receipt_path.read_text().replace(str(orig_dir), str(legacy_dir)))
        receipt.pop("status", None)
        durable_json(receipt_path, receipt)
        saved["receipt_sha256"] = sha256_file(receipt_path)
        durable_json(legacy_dir / "cache-binding.json", saved)
        _set_readonly_tree(legacy_dir)

        # 1. Step 3 DEGAP prepares degap-parts-v1 sealed to the legacy read-subtraction.json.
        step3_sub = prepare_read_subtraction(conv, source, "hifi", mode="auto")
        self.assertTrue(step3_sub["cache_hit"])
        self.assertEqual(step3_sub["sub_key"], legacy_dir.name)
        self.assertEqual(Path(step3_sub["receipt_path"]).name, "read-subtraction.json")
        if shutil.which("seqkit"):
            parts_s3 = prepare_degap_parts_for_subtraction(step3_sub)
            self.assertIsNotNone(parts_s3)

        # 2. Step 4 TelSeeker on copied 05_final/00_lgz/assembly.fa resolves canonical source,
        # adopts the legacy pool directly, and reuses degap-parts-v1 with zero collision.
        sub_baseline = _canonical_lgz_baseline(self.layout, published)
        self.assertEqual(sub_baseline, source)
        step4_sub = prepare_read_subtraction(conv, sub_baseline, "hifi", mode="auto", allow_step3_reuse=True)
        self.assertTrue(step4_sub["cache_hit"])
        self.assertEqual(step4_sub["sub_key"], legacy_dir.name)
        self.assertEqual(step4_sub["receipt_sha256"], saved["receipt_sha256"])
        if shutil.which("seqkit"):
            parts_s4 = prepare_degap_parts_for_subtraction(step4_sub)
            self.assertEqual(parts_s4, parts_s3)

        # 3. TelomereAlignmentCache prewarm on copied 05_final/00_lgz/assembly.fa adopts
        # the exact same legacy pool (terminal_safe v2, never falling back to raw-read v1 full).
        cache = TelomereAlignmentCache(self.dir / "legacy-pool-cache")
        parent = self.stack.enter_context(Genome(published, self.dir))
        info = prewarm_alignment_cache(
            self.layout, parent, {"targets": ["chr1.L", "chr1.R"]},
            {"hifi": [str(reads)], "ont": []}, 3, work_dir=self.dir, alignment_cache=cache,
        )["platforms"]["hifi"]
        self.assertEqual(info["pool"], "terminal_safe")
        prod_binding = json.loads((cache.cache_root / info["key"] / "producer.json").read_bytes())["binding"]
        self.assertEqual(prod_binding["minimap2_argv"][-1], "-")
        self.assertEqual(prod_binding["subset_pool"]["read_subtraction_receipt_sha256"], saved["receipt_sha256"])

    def test_terminal_pool_must_cover_bed_and_match_mapper(self):

        job, ref, fai, bed = self._prepare_job("coverage")
        cache = TelomereAlignmentCache(self.dir / "coverage-cache")
        prepare_read_subtraction(self.conv, ref, "hifi", mode="auto")
        args = dict(ref_fasta=ref, ref_fai=fai, targets_bed=bed, converted_fasta=self.converted_fasta,
                    conversion_binding=self.conv["binding"], platform="hifi", mapper=self.minimap2,
                    samtools=self.samtools, mapper_policy={}, threads=1, parent_lineage=self.lineage,
                    target_ends=self.targets, cwd=job, log_path=job / "cache.log")
        # Narrow the engine's recorded margin for this fixture, not the production window.
        import ReadSubtraction
        with patch.object(ReadSubtraction, "TERMINAL_SAFE_DIST", 100):
            other = prepare_fasta([str(self.raw_reads)], self.dir / "narrow")
            prepare_read_subtraction(other, ref, "hifi", mode="auto")
        narrow = dict(args, converted_fasta=Path(other["fasta"]), conversion_binding=other["binding"])
        for request in (narrow, dict(args, mapper=_write_executable(job / "other-mm", f'#!/bin/sh\nexec {self.minimap2} "$@"\n'))):
            raw = cache.get_or_produce(**request)
            auto = cache.get_or_produce(**request, reuse_read_subtraction=True)
            self.assertEqual(auto.key, raw.key)
            self.assertTrue(auto.reused)
            self.assertNotIn("subset_pool", json.loads(auto.producer_receipt_path.read_bytes())["binding"])

    def test_prewarm_alignment_cache_key_exact_match_for_teloclip_and_telocomp(self):
        self.assertEqual(alignment_cache_producer_threads(1), 1)
        self.assertEqual(alignment_cache_producer_threads(2), 1)
        self.assertEqual(alignment_cache_producer_threads(3), 2)
        self.assertEqual(alignment_cache_producer_threads(4), 2)
        self.assertEqual(alignment_cache_producer_threads(8), 6)
        self.assertEqual(alignment_cache_producer_threads(32), 30)
        for bad in (0, -2, True, "8"):
            with self.assertRaises(ValueError):
                alignment_cache_producer_threads(bad)

        clip_home, comp_home = self._build_realistic_consumer_overlays()
        fake_lock = {
            "tools": {
                "teloclip": {"recipe": "cgat.tel.clip.additions.v1"},
                "telocomp": {"recipe": "cgat.tel.comp.max.v1"},
            }
        }
        census = {"motif": "TTAGGG", "targets": ["chr1.L", "chr1.R", "chr2.L"]}
        groups = {"hifi": [str(self.raw_reads)], "ont": []}
        pysam_mod = _samtools_pysam_shim(self.samtools)
        orig_run = subprocess.run

        def intercept_telocomp_driver(cmd, **kwargs):
            if any("telomere_telocomp.py" in str(a) for a in cmd):
                self._run_bam_driven_telocomp_builder(Path(kwargs["cwd"]))
                return subprocess.CompletedProcess(cmd, 0)
            return orig_run(cmd, **kwargs)

        def fake_runtime_path(_prefix, tool, _lock):
            return clip_home if tool == "teloclip" else comp_home

        for strict_mode in ("0", "1"):
            with self.subTest(strict_verify=strict_mode):
                parent_fa = self.dir / f"parent_prewarm_{strict_mode}.fa"
                parent_fa.write_bytes(self.ref_bytes)
                parent = self.stack.enter_context(Genome(parent_fa, self.dir))

                invocations_log = self.dir / f"mm2_calls_{strict_mode}.log"
                bin_dir = self.dir / f"counting_{strict_mode}"
                bin_dir.mkdir()
                counting_mm2 = _write_executable(
                    bin_dir / "minimap2",
                    "#!/bin/sh\n"
                    f"if [ \"$1\" != \"--version\" ]; then echo \"$*\" >> {invocations_log}; fi\n"
                    f"exec {self.minimap2} \"$@\"\n",
                )
                cache = TelomereAlignmentCache(self.dir / f"prewarm_cache_{strict_mode}")
                work_dir = self.dir / f"prewarm_work_{strict_mode}"
                work_dir.mkdir()

                with (
                    patch.dict(os.environ, CGAT_STRICT_VERIFY=strict_mode, PATH=f"{bin_dir}:{os.environ['PATH']}"),
                    patch("telomere_recipes._resolve_mapping_binaries", return_value=(str(self.samtools), str(counting_mm2))),
                    patch("telomere_recipes.resolve", side_effect=lambda t: {"tool": t, "schema": "cgat.telomere-runtime.v1"}),
                    patch("telomere_recipes.load_lock", return_value=fake_lock),
                    patch("telomere_recipes.runtime_path", side_effect=fake_runtime_path),
                    patch("telomere_recipes.prepare_native_reads", return_value={"conversions": {"hifi": self.conv}}),
                    patch("telomere_recipes.subprocess.run", side_effect=intercept_telocomp_driver),
                    patch.dict(sys.modules, {"pysam": pysam_mod}),
                ):
                    if strict_mode == "1":
                        prepare_read_subtraction(self.conv, parent_fa, "hifi", mode="auto")
                        invocations_log.unlink()  # count alignment cache producers only
                    info = prewarm_alignment_cache(
                        self.layout,
                        parent,
                        census,
                        groups,
                        8,
                        parent_lineage=self.lineage,
                        work_dir=work_dir,
                        alignment_cache=cache,
                    )
                    self.assertTrue(info["warmed"])
                    self.assertEqual(info["threads"], 6)
                    self.assertFalse(info["platforms"]["hifi"]["reused"])
                    self.assertEqual(info["platforms"]["hifi"]["pool"], "terminal_safe" if strict_mode == "1" else "full")
                    # Prewarm temp dir must be cleaned up completely.
                    self.assertEqual(list(work_dir.iterdir()), [])
                    calls_after_prewarm = invocations_log.read_text(encoding="utf-8").splitlines()
                    self.assertEqual(len(calls_after_prewarm), 1)
                    self.assertIn("-t 6", calls_after_prewarm[0])

                    clip_job = self.layout.path(f"04_refinement/automatic/telomere/lgz/teloclip/02_jobs/prewarm_{strict_mode}")
                    clip_job.mkdir(parents=True)
                    clip_prop, clip_status, clip_ev, clip_meta = execute_tel_recipe(
                        "teloclip",
                        self.layout,
                        clip_job,
                        parent,
                        census,
                        groups,
                        4,
                        alignment_cache=cache,
                        parent_lineage=self.lineage,
                        alignment_cache_threads=info["threads"],
                    )
                    comp_job = self.layout.path(f"04_refinement/automatic/telomere/lgz/telocomp/02_jobs/prewarm_{strict_mode}")
                    comp_job.mkdir(parents=True)
                    comp_prop, comp_status, comp_ev, comp_meta = execute_tel_recipe(
                        "telocomp",
                        self.layout,
                        comp_job,
                        parent,
                        census,
                        groups,
                        4,
                        alignment_cache=cache,
                        parent_lineage=self.lineage,
                        alignment_cache_threads=info["threads"],
                    )
                    self.assertEqual(clip_status, "completed")
                    self.assertEqual(comp_status, "completed")
                    self.assertTrue(clip_meta["shared_alignment_producers"]["hifi"]["reused"])
                    self.assertTrue(comp_meta["shared_alignment_producers"]["hifi"]["reused"])
                    self.assertEqual(
                        clip_meta["shared_alignment_producers"]["hifi"]["producer_receipt_sha256"],
                        comp_meta["shared_alignment_producers"]["hifi"]["producer_receipt_sha256"],
                    )
                    # ZERO extra minimap2 runs after prewarm!
                    self.assertEqual(len(invocations_log.read_text(encoding="utf-8").splitlines()), 1)
                    with Genome(clip_prop, self.dir) as cand_clip, Genome(comp_prop, self.dir) as cand_comp:
                        _, clip_acc = admit(parent, cand_clip, clip_ev, census["targets"], RULES)
                        _, comp_acc = admit(parent, cand_comp, comp_ev, census["targets"], RULES)
                    self.assertEqual(set(clip_acc), {"chr1.L", "chr1.R"})
                    self.assertEqual(set(comp_acc), {"chr1.L", "chr1.R"})

                    # Invalid alignment_cache_threads fails closed.
                    bad_job = self.layout.path(f"04_refinement/automatic/telomere/lgz/teloclip/02_jobs/bad_t_{strict_mode}")
                    bad_job.mkdir(parents=True)
                    with self.assertRaises(ValueError):
                        execute_tel_recipe(
                            "teloclip",
                            self.layout,
                            bad_job,
                            parent,
                            census,
                            groups,
                            4,
                            alignment_cache=cache,
                            parent_lineage=self.lineage,
                            alignment_cache_threads=0,
                        )


if __name__ == "__main__":
    unittest.main()
