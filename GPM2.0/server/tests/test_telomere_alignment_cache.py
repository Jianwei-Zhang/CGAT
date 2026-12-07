from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import errno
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
from telomere_admission import admit
from telomere_alignment_cache import (
    AlignmentCacheError,
    CacheQuotaError,
    TelomereAlignmentCache,
    validate_producer_receipt,
)
from telomere_fixture import Case, RULES
from telomere_path import Genome
from telomere_recipes import _run_consumer_pipeline, execute as execute_tel_recipe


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

        # Measure actual entry size (SAM + receipt) first.
        probe_cache = TelomereAlignmentCache(self.dir / "f5_probe")
        probe = self._call_cache(probe_cache, job, ref, fai, bed)
        sam_size = probe.sam_path.stat().st_size
        receipt_size = probe.producer_receipt_path.stat().st_size
        full_entry_size = sam_size + receipt_size

        # 1. First-entry oversize: max_cache_bytes=1 MUST reject the very first entry and leave nothing published!
        cap1_root = self.dir / "f5_cap1"
        cap1_cache = TelomereAlignmentCache(cap1_root, max_cache_bytes=1)
        with self.assertRaises(CacheQuotaError):
            self._call_cache(cap1_cache, job, ref, fai, bed)
        self.assertEqual([p for p in cap1_root.iterdir() if not p.name.startswith(".")], [])
        self.assertEqual([p for p in cap1_root.iterdir() if p.name.startswith(".staging-")], [])

        # 2. Cap equal to SAM bytes alone (excluding receipt bytes) MUST reject!
        cap_no_rcpt_root = self.dir / "f5_cap_no_rcpt"
        cap_no_rcpt = TelomereAlignmentCache(cap_no_rcpt_root, max_cache_bytes=sam_size)
        with self.assertRaises(CacheQuotaError):
            self._call_cache(cap_no_rcpt, job, ref, fai, bed)
        self.assertEqual([p for p in cap_no_rcpt_root.iterdir() if not p.name.startswith(".")], [])

        # 3. Concurrent DIFFERENT keys racing a cap that fits only ONE entry -> exactly 1 commits, 1 gets CacheQuotaError!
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

        def run_key(thread_arg: int):
            barrier.wait()
            try:
                r = self._call_cache(race_cache, job, ref, fai, bed, threads=thread_arg, mapper=slow_mm)
                return ("ok", r.key)
            except CacheQuotaError:
                return ("quota", None)

        with ThreadPoolExecutor(max_workers=2) as pool:
            f1 = pool.submit(run_key, 1)
            f2 = pool.submit(run_key, 2)
            outcomes = [f1.result(), f2.result()]
        statuses = sorted(o[0] for o in outcomes)
        self.assertEqual(statuses, ["ok", "quota"])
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

        # 6. Post-rename sync failure -> AlignmentCacheError (NOT CacheQuotaError!), entry already visible!
        sync_root = self.dir / "f5_post_rename_sync"
        sync_cache = TelomereAlignmentCache(sync_root)
        orig_sync = __import__("telomere_alignment_cache").sync_directories

        def fail_post_rename_sync(*paths):
            # Fail only once an entry directory (non-dot) is visible under sync_root!
            if sync_root.is_dir() and any(not p.name.startswith(".") for p in sync_root.iterdir()):
                raise OSError(errno.EIO, "fsync failed after rename")
            return orig_sync(*paths)

        with patch("telomere_alignment_cache.sync_directories", side_effect=fail_post_rename_sync):
            with self.assertRaises(AlignmentCacheError) as ctx:
                self._call_cache(sync_cache, job, ref, fai, bed)
            self.assertNotIsInstance(ctx.exception, CacheQuotaError)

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
            "import re, subprocess, sys\n"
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
            "        sam_txt = subprocess.check_output([str(Path(sys.prefix) / 'bin/samtools'), 'view', bam], text=True)\n"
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

            # Verify genuine non-trivial terminal extensions were proposed, bound, and ADMITTED!
            self.assertEqual(set(clip_direct["accepted"].keys()), {"chr1.L", "chr1.R"})
            self.assertEqual(set(comp_direct["accepted"].keys()), {"chr1.L", "chr1.R"})
            for end, expected_mol in (("chr1.L", "m1/100/ccs"), ("chr1.R", "m2/200/ccs")):
                self.assertEqual(clip_direct["decisions"][end]["decision"], "accepted")
                self.assertEqual(clip_direct["decisions"][end]["reason"], "verified_terminal_addition")
                self.assertTrue(clip_direct["decisions"][end]["after"]["present"])
                self.assertEqual(clip_direct["evidence"][end]["bindings"][0]["original_id"], expected_mol)
                self.assertEqual(comp_direct["evidence"][end]["bindings"][0]["original_id"], expected_mol)

            # Verify cold vs warm cache reuse & provenance binding
            self.assertFalse(clip_cold["meta"]["shared_alignment_producers"]["hifi"]["reused"])
            self.assertTrue(comp_warm["meta"]["shared_alignment_producers"]["hifi"]["reused"])
            self.assertTrue(clip_warm["meta"]["shared_alignment_producers"]["hifi"]["reused"])
            self.assertEqual(
                clip_cold["meta"]["shared_alignment_producers"]["hifi"]["producer_receipt_sha256"],
                comp_warm["meta"]["shared_alignment_producers"]["hifi"]["producer_receipt_sha256"],
            )

            # Exact parity across Direct vs Cold vs Warm for teloclip AND Direct vs Warm for telocomp!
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
                with self.subTest(tool="telocomp", compare="warm_vs_direct", field=field):
                    self.assertEqual(comp_warm[field], comp_direct[field])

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


if __name__ == "__main__":
    unittest.main()
