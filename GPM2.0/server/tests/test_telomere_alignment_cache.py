from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import gzip
import hashlib
import json
import os
from pathlib import Path
import random
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

_TESTS_DIR = str(Path(__file__).resolve().parent)
_TOOLS_DIR = str(Path(__file__).resolve().parents[1] / "tools")
for _p in (_TESTS_DIR, _TOOLS_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from refinement_reads import prepare_fasta
from telomere_alignment_cache import (
    AlignmentCacheError,
    CacheQuotaError,
    TelomereAlignmentCache,
    validate_producer_receipt,
)
from telomere_fixture import Case
from telomere_recipes import execute as execute_tel_recipe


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


class TestTelomereAlignmentCache(Case):
    def setUp(self):
        super().setUp()
        self.minimap2 = _managed_bin("minimap2")
        self.samtools = _managed_bin("samtools")
        self.chr1 = _make_dna(101, 6000)
        self.chr2 = _make_dna(202, 6000)
        self.ref_bytes = f">chr1 synthetic\n{self.chr1}\n>chr2 synthetic\n{self.chr2}\n".encode("ascii")

        # Synthetic reads: terminal overhang reads + internal read + chimeric/supplementary read.
        telo = "TTAGGG" * 30
        read1 = telo + self.chr1[:1500]
        read2 = self.chr1[-1500:] + telo
        read3 = self.chr2[:1200] + self.chr1[200:1400]
        self.raw_reads = self.dir / "synthetic_hifi.fa"
        self.raw_reads.write_text(
            f">r_left\n{read1}\n>r_right\n{read2}\n>r_supp\n{read3}\n",
            encoding="ascii",
        )
        self.conv = prepare_fasta([str(self.raw_reads)], self.dir / "conv_cache")
        self.converted_fasta = Path(self.conv["fasta"])
        self.lineage = {
            "parent_id": "lgz",
            "assembly_sha256": hashlib.sha256(self.ref_bytes).hexdigest(),
        }
        self.targets = ["chr1.L", "chr1.R", "chr2.L"]

    def _prepare_job(self, name: str, *, bed_lines: list[str] | None = None) -> tuple[Path, Path, Path, Path]:
        job = self.dir / name
        job.mkdir(parents=True, exist_ok=True)
        ref = job / "ref.fa"
        ref.write_bytes(self.ref_bytes)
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
        )

    def test_bit_exact_sam_cold_warm_and_direct_plus_receipt_validation(self):
        job_direct, _, _, _ = self._prepare_job("direct_job")
        direct_sam = self._direct_sam(job_direct)
        self.assertTrue(direct_sam.startswith(b"@HD\t"))
        self.assertIn(b"@PG\tID:minimap2\t", direct_sam)
        self.assertIn(b"@PG\tID:samtools\t", direct_sam)
        # Ensure we actually have real alignments + supplementary records in the fixture.
        non_header = [line for line in direct_sam.splitlines() if not line.startswith(b"@")]
        self.assertGreater(len(non_header), 0)

        cache_gz = TelomereAlignmentCache(self.dir / "cache_gz", compress=True)
        job1, ref1, fai1, bed1 = self._prepare_job("job_cold")
        cold = self._call_cache(cache_gz, job1, ref1, fai1, bed1)
        self.assertFalse(cold.reused)
        self.assertTrue(cold.compressed)
        self.assertEqual(cold.sam_path.name, "alignment.sam.gz")
        with cold.open_stream() as stream:
            cold_sam = stream.read()
        self.assertEqual(cold_sam, direct_sam)
        self.assertEqual(cold.uncompressed_sha256, hashlib.sha256(direct_sam).hexdigest())
        self.assertEqual(cold.stored_sha256, hashlib.sha256(cold.sam_path.read_bytes()).hexdigest())

        # Warm hit from a completely separate consumer job directory.
        job2, ref2, fai2, bed2 = self._prepare_job("job_warm")
        warm = self._call_cache(cache_gz, job2, ref2, fai2, bed2)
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
        plain = self._call_cache(cache_plain, job1, ref1, fai1, bed1)
        self.assertFalse(plain.compressed)
        self.assertEqual(plain.sam_path.name, "alignment.sam")
        self.assertEqual(plain.stored_sha256, plain.uncompressed_sha256)
        self.assertEqual(plain.uncompressed_sha256, cold.uncompressed_sha256)
        with plain.open_stream() as stream:
            self.assertEqual(stream.read(), direct_sam)

        # Producer receipt validates even after evicting the scratch SAM file.
        validated_live = validate_producer_receipt(cold.producer_receipt_path, cold.producer_receipt_sha256)
        self.assertEqual(validated_live["key"], cold.key)
        self.assertEqual(validated_live["artifact"]["uncompressed_sha256"], cold.uncompressed_sha256)
        cold.sam_path.chmod(0o600)
        cold.sam_path.unlink()
        validated_evicted = validate_producer_receipt(cold.producer_receipt_path, cold.producer_receipt_sha256)
        self.assertEqual(validated_evicted, validated_live)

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

        # 1. Different mapper_policy -> miss
        res_policy = self._call_cache(cache, job, ref, fai, bed, mapper_policy={"minimap_filter": "0.005"})
        self.assertFalse(res_policy.reused)
        self.assertNotEqual(res_policy.key, base.key)

        # 2. Different threads -> miss
        res_threads = self._call_cache(cache, job, ref, fai, bed, threads=2)
        self.assertFalse(res_threads.reused)
        self.assertNotEqual(res_threads.key, base.key)

        # 3. Different platform -> miss
        res_ont = self._call_cache(cache, job, ref, fai, bed, platform="ont")
        self.assertFalse(res_ont.reused)
        self.assertNotEqual(res_ont.key, base.key)

        # 4. Different FAI content -> miss
        job_fai, ref_fai, fai_alt, bed_fai = self._prepare_job("fai_job")
        fai_alt.write_bytes(fai_alt.read_bytes() + b" ")
        res_fai = self._call_cache(cache, job_fai, ref_fai, fai_alt, bed_fai)
        self.assertFalse(res_fai.reused)
        self.assertNotEqual(res_fai.key, base.key)

        # 5. Different mapper binary hash -> miss
        alt_mm = _write_executable(
            self.dir / "alt_minimap2",
            f"#!/usr/bin/env bash\n# variant binary hash\nexec {self.minimap2} \"$@\"\n",
        )
        res_bin = self._call_cache(cache, job, ref, fai, bed, mapper=alt_mm)
        self.assertFalse(res_bin.reused)
        self.assertNotEqual(res_bin.key, base.key)

        # 6. Different samtools binary hash -> miss
        alt_st = _write_executable(
            self.dir / "alt_samtools",
            f"#!/usr/bin/env bash\n# variant samtools hash\nexec {self.samtools} \"$@\"\n",
        )
        res_st = self._call_cache(cache, job, ref, fai, bed, samtools=alt_st)
        self.assertFalse(res_st.reused)
        self.assertNotEqual(res_st.key, base.key)

        # 7. Different conversion binding -> miss
        alt_binding = {**self.conv["binding"], "recipe": "cgat.reads-to-fasta.v2-alt"}
        res_conv = self._call_cache(cache, job, ref, fai, bed, conversion_binding=alt_binding)
        self.assertFalse(res_conv.reused)
        self.assertNotEqual(res_conv.key, base.key)

        # 8. Different parent lineage -> miss
        res_lin = self._call_cache(cache, job, ref, fai, bed, parent_lineage={**self.lineage, "parent_id": "degap"})
        self.assertFalse(res_lin.reused)
        self.assertNotEqual(res_lin.key, base.key)

        # 9. Different target_ends order -> miss
        res_ends = self._call_cache(cache, job, ref, fai, bed, target_ends=list(reversed(self.targets)))
        self.assertFalse(res_ends.reused)
        self.assertNotEqual(res_ends.key, base.key)

    def test_tampered_sam_and_producer_receipt_fail_closed(self):
        cache = TelomereAlignmentCache(self.dir / "cache_tamper")
        job, ref, fai, bed = self._prepare_job("tamper_job")
        res = self._call_cache(cache, job, ref, fai, bed)
        orig_sam_gz = res.sam_path.read_bytes()
        orig_receipt = res.producer_receipt_path.read_bytes()

        # 1. Tampered stored SAM bytes (recompressed with different level, same uncompressed SAM!)
        with res.open_stream() as stream:
            plain_sam = stream.read()
        res.sam_path.chmod(0o600)
        with res.sam_path.open("wb") as raw:
            with gzip.GzipFile(filename="", mode="wb", fileobj=raw, mtime=0, compresslevel=9) as gz:
                gz.write(plain_sam)
        self.assertNotEqual(res.sam_path.read_bytes(), orig_sam_gz)
        with self.assertRaises(ValueError):
            self._call_cache(cache, job, ref, fai, bed)
        with self.assertRaises(ValueError):
            with res.open_stream() as stream:
                stream.read()

        # 2. Tampered uncompressed SAM bytes inside valid gzip
        with res.sam_path.open("wb") as raw:
            with gzip.GzipFile(filename="", mode="wb", fileobj=raw, mtime=0, compresslevel=1) as gz:
                gz.write(plain_sam + b"@CO\ttampered\n")
        with self.assertRaises(ValueError):
            self._call_cache(cache, job, ref, fai, bed)

        # Restore SAM, tamper producer receipt
        res.sam_path.write_bytes(orig_sam_gz)
        res.producer_receipt_path.chmod(0o600)
        tampered = json.loads(orig_receipt.decode("utf-8"))
        tampered["tool_versions"]["minimap2"] = "tampered-version"
        res.producer_receipt_path.write_text(json.dumps(tampered, sort_keys=True, indent=2) + "\n", encoding="utf-8")
        with self.assertRaises(ValueError):
            validate_producer_receipt(res.producer_receipt_path, res.producer_receipt_sha256)

        # Tamper exit_codes inside producer.json -> get_or_produce also rejects fail-closed!
        tampered_ec = json.loads(orig_receipt.decode("utf-8"))
        tampered_ec["exit_codes"]["minimap2"] = 1
        res.producer_receipt_path.write_text(json.dumps(tampered_ec, sort_keys=True, indent=2) + "\n", encoding="utf-8")
        with self.assertRaises(ValueError):
            self._call_cache(cache, job, ref, fai, bed)

        # Restore receipt, inject unexpected extra file in entry dir -> fail-closed!
        res.producer_receipt_path.write_bytes(orig_receipt)
        extra = res.sam_path.parent / "injected.tmp"
        extra.write_text("rogue", encoding="utf-8")
        with self.assertRaises(ValueError):
            self._call_cache(cache, job, ref, fai, bed)
        extra.unlink()

        # Restored entry validates cleanly again.
        clean = self._call_cache(cache, job, ref, fai, bed)
        self.assertTrue(clean.reused)

    def test_interrupted_writer_cleanup(self):
        cache_root = self.dir / "cache_interrupted"
        cache = TelomereAlignmentCache(cache_root)
        job, ref, fai, bed = self._prepare_job("interrupted_job")

        # First compute key by producing into a separate cache, then simulate crashed staging in cache_root.
        probe_cache = TelomereAlignmentCache(self.dir / "probe_cache")
        key = self._call_cache(probe_cache, job, ref, fai, bed).key

        stale_stage = cache_root / f".staging-{key}-99999-deadbeef"
        stale_stage.mkdir(parents=True)
        (stale_stage / "alignment.sam.gz").write_bytes(b"partial-corrupt")

        res = self._call_cache(cache, job, ref, fai, bed)
        self.assertFalse(res.reused)
        self.assertEqual(res.key, key)
        self.assertFalse(stale_stage.exists())
        leftover_staging = [p for p in cache_root.iterdir() if p.name.startswith(".staging-")]
        self.assertEqual(leftover_staging, [])

    def test_subprocess_exit_codes_and_source_mutation_fail_closed(self):
        cache_root = self.dir / "cache_subproc_fail"
        cache = TelomereAlignmentCache(cache_root)
        job, ref, fai, bed = self._prepare_job("fail_job")

        # 1. minimap2 writes a valid header then exits 1 while samtools exits 0 -> MUST fail and not publish.
        failing_mm = _write_executable(
            self.dir / "failing_mm",
            "#!/usr/bin/env bash\n"
            "printf '@HD\\tVN:1.6\\tSO:unsorted\\n@SQ\\tSN:chr1\\tLN:6000\\n'\n"
            "exit 1\n",
        )
        with self.assertRaisesRegex(RuntimeError, "minimap2 failed"):
            self._call_cache(cache, job, ref, fai, bed, mapper=failing_mm)
        published_dirs = [p for p in cache_root.iterdir() if not p.name.startswith(".")]
        self.assertEqual(published_dirs, [])
        self.assertEqual([p for p in cache_root.iterdir() if p.name.startswith(".staging-")], [])

        # 2. minimap2 succeeds, samtools exits 2 -> MUST fail and not publish.
        failing_st = _write_executable(
            self.dir / "failing_st",
            "#!/usr/bin/env bash\ncat >/dev/null\nexit 2\n",
        )
        with self.assertRaisesRegex(RuntimeError, "samtools failed"):
            self._call_cache(cache, job, ref, fai, bed, samtools=failing_st)
        published_dirs = [p for p in cache_root.iterdir() if not p.name.startswith(".")]
        self.assertEqual(published_dirs, [])

        # 3. Source file mutated mid-execution -> MUST fail closed with ValueError and not publish.
        mutating_mm = _write_executable(
            self.dir / "mutating_mm",
            f"#!/usr/bin/env bash\n"
            f"printf 'chr1\\t0\\t100\\n' > {bed}\n"
            f"exec {self.minimap2} \"$@\"\n",
        )
        with self.assertRaises(ValueError):
            self._call_cache(cache, job, ref, fai, bed, mapper=mutating_mm)
        published_dirs = [p for p in cache_root.iterdir() if not p.name.startswith(".")]
        self.assertEqual(published_dirs, [])

    def test_header_only_zero_hit_sam_valid_and_malformed_rejected(self):
        cache = TelomereAlignmentCache(self.dir / "cache_zero_hit")
        job, ref, fai, bed = self._prepare_job("zero_hit_job")

        # Unrelated synthetic read that does not align to chr1/chr2 -> header-only SAM.
        unmapped_fa = self.dir / "unmapped.fa"
        unmapped_fa.write_text(">u1\n" + _make_dna(999, 250) + "\n", encoding="ascii")
        conv_unmapped = prepare_fasta([str(unmapped_fa)], self.dir / "conv_unmapped")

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
        with cold.open_stream() as stream:
            sam_bytes = stream.read()
        self.assertTrue(sam_bytes.startswith(b"@HD\t"))
        self.assertTrue(all(line.startswith(b"@") for line in sam_bytes.splitlines()))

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
        with warm.open_stream() as stream:
            self.assertEqual(stream.read(), sam_bytes)

        # Empty 0-byte SAM output -> rejected!
        empty_st = _write_executable(self.dir / "empty_st", "#!/usr/bin/env bash\ncat >/dev/null\nexit 0\n")
        with self.assertRaises(AlignmentCacheError):
            self._call_cache(cache, job, ref, fai, bed, samtools=empty_st)

        # Headerless alignment output -> rejected!
        headerless_st = _write_executable(
            self.dir / "headerless_st",
            "#!/usr/bin/env bash\n"
            "cat >/dev/null\n"
            "printf 'r1\\t0\\tchr1\\t1\\t60\\t10M\\t*\\t0\\t0\\tACGTACGTAC\\t*\\n'\n"
            "exit 0\n",
        )
        with self.assertRaises(AlignmentCacheError):
            self._call_cache(cache, job, ref, fai, bed, samtools=headerless_st)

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
        keys = {res.key for res, _ in outcomes}
        self.assertEqual(len(keys), 1)
        payloads = {payload for _, payload in outcomes}
        self.assertEqual(len(payloads), 1)

    def test_scratch_quota_fails_closed(self):
        job, ref, fai, bed = self._prepare_job("quota_job")
        # Huge min_free_bytes forces CacheQuotaError before producer runs.
        tight_cache = TelomereAlignmentCache(self.dir / "cache_quota_free", min_free_bytes=10**18)
        with self.assertRaises(CacheQuotaError):
            self._call_cache(tight_cache, job, ref, fai, bed)

        # Tiny max_cache_bytes allows first entry (0 bytes used initially) and blocks second distinct key.
        cap_cache = TelomereAlignmentCache(self.dir / "cache_quota_cap", max_cache_bytes=1)
        first = self._call_cache(cap_cache, job, ref, fai, bed)
        self.assertFalse(first.reused)
        with self.assertRaises(CacheQuotaError):
            self._call_cache(cap_cache, job, ref, fai, bed, threads=2)

    def test_telomere_recipes_execute_teloclip_and_telocomp_cached_vs_direct(self):
        # Build lightweight faithful synthetic teloclip & telocomp runtime overlays
        # that consume exact SAM on stdin, preserve records through samtools sort,
        # and emit valid proposal/evidence files.
        parent_fa = self.dir / "parent.fa"
        parent_fa.write_bytes(self.ref_bytes)
        from telomere_path import Genome

        parent = self.stack.enter_context(Genome(parent_fa, self.dir))
        winner_id = self.converted_fasta.read_text(encoding="ascii").splitlines()[0][1:]

        clip_home = self.dir / "fake_teloclip_home"
        (clip_home / "source/src/teloclip").mkdir(parents=True)
        (clip_home / "overlay").mkdir(parents=True)
        (clip_home / "source/src/teloclip/__init__.py").write_text("", encoding="utf-8")
        (clip_home / "source/src/teloclip/cli.py").write_text(
            "import sys\n"
            "from pathlib import Path\n"
            "def main():\n"
            "    args = sys.argv[1:]\n"
            "    if args and args[0] == 'filter':\n"
            "        data = sys.stdin.buffer.read()\n"
            "        Path('filtered_input.sam').write_bytes(data)\n"
            "        # Filter keeping headers + records overlapping chr1 (simulating motif/FAI filter)\n"
            "        out = []\n"
            "        for line in data.splitlines(True):\n"
            "            if line.startswith(b'@') or b'\\tchr1\\t' in line:\n"
            "                out.append(line)\n"
            "        sys.stdout.buffer.write(b''.join(out))\n"
            "        sys.stdout.buffer.flush()\n"
            "    elif args and args[0] == 'extend':\n"
            "        Path('proposal.fa').write_bytes(Path('ref.fa').read_bytes())\n"
            "        Path('extend.txt').write_text('ok\\n', encoding='utf-8')\n"
            "        Path('overhang.tsv').write_text('ok\\n', encoding='utf-8')\n"
            "    else:\n"
            "        raise SystemExit(2)\n",
            encoding="utf-8",
        )

        comp_home = self.dir / "fake_telocomp_home"
        (comp_home / "source/bin").mkdir(parents=True)
        (comp_home / "overlay").mkdir(parents=True)
        (comp_home / "source/bin/telocomp_Filter_1.py").write_text(
            "import sys\n"
            "from pathlib import Path\n"
            "def read_fai(path):\n"
            "    return {line.split('\\t')[0]: int(line.split('\\t')[1]) for line in Path(path).read_text().splitlines() if line}\n"
            "def processSamlines(stream, fai):\n"
            "    raw = stream.read().encode('utf-8')\n"
            "    Path('filtered_input.sam').write_bytes(raw)\n"
            "    # Keep headers + alignments whose contig is in FAI\n"
            "    out = []\n"
            "    for line in raw.splitlines(True):\n"
            "        if line.startswith(b'@'):\n"
            "            out.append(line)\n"
            "        else:\n"
            "            parts = line.split(b'\\t')\n"
            "            if len(parts) >= 3 and parts[2].decode() in fai:\n"
            "                out.append(line)\n"
            "    sys.stdout.buffer.write(b''.join(out))\n"
            "    sys.stdout.buffer.flush()\n",
            encoding="utf-8",
        )

        fake_lock = {
            "tools": {
                "teloclip": {"recipe": "cgat.tel.clip.additions.v1"},
                "telocomp": {"recipe": "cgat.tel.comp.max.v1"},
            }
        }
        fake_evidence = lambda: {"chr1.L": {"extension": b"TTAGGG" * 4, "reads": [winner_id]}}

        def fake_runtime_path(_prefix, tool, _lock):
            return clip_home if tool == "teloclip" else comp_home

        def fake_telocomp_build(cmd, **kwargs):
            # Intercept only the telocomp builder driver call; pass all real samtools/minimap2/filter calls through.
            if any("telomere_telocomp.py" in str(a) for a in cmd):
                cwd = Path(kwargs["cwd"])
                (cwd / "proposal.fa").write_bytes((cwd / "ref.fa").read_bytes())
                (cwd / "max-evidence.json").write_text(
                    json.dumps({"chr1.L": {"extension": "TTAGGG" * 4, "reads": [winner_id]}}),
                    encoding="utf-8",
                )
                return subprocess.CompletedProcess(cmd, 0)
            return orig_run(cmd, **kwargs)

        orig_run = subprocess.run
        census = {"motif": "TTAGGG", "targets": ["chr1.L", "chr1.R", "chr2.L"]}
        groups = {"hifi": [str(self.raw_reads)], "ont": []}

        class FakeProjection:
            def __init__(self, *_a, **_kw):
                pass

            def certificates(self, *_a, **_kw):
                return fake_evidence()

        def bam_records(bam_path: Path) -> bytes:
            return subprocess.check_output([str(self.samtools), "view", "-h", "--no-PG", str(bam_path)])

        with (
            patch("telomere_recipes.resolve", side_effect=lambda t: {"tool": t, "schema": "cgat.telomere-runtime.v1"}),
            patch("telomere_recipes.load_lock", return_value=fake_lock),
            patch("telomere_recipes.runtime_path", side_effect=fake_runtime_path),
            patch("telomere_recipes.prepare_native_reads", return_value={"conversions": {"hifi": self.conv}}),
            patch("telomere_teloclip.TeloclipProjection", FakeProjection),
            patch("telomere_recipes.subprocess.run", side_effect=fake_telocomp_build),
        ):
            # 1. Direct uncached runs for teloclip and telocomp
            job_clip_direct = self.dir / "recipe_clip_direct"
            job_clip_direct.mkdir()
            _, _, ev_clip_direct, meta_clip_direct = execute_tel_recipe(
                "teloclip", self.layout, job_clip_direct, parent, census, groups, 4, use_shared_cache=False
            )
            self.assertNotIn("shared_alignment_producers", meta_clip_direct)

            job_comp_direct = self.dir / "recipe_comp_direct"
            job_comp_direct.mkdir()
            _, _, ev_comp_direct, meta_comp_direct = execute_tel_recipe(
                "telocomp", self.layout, job_comp_direct, parent, census, groups, 4, use_shared_cache=False
            )
            self.assertNotIn("shared_alignment_producers", meta_comp_direct)

            # 2. Cached runs using default workspace cache dir (use_shared_cache=True):
            #    teloclip = cold miss, telocomp = warm hit!
            job_clip_cached = self.dir / "recipe_clip_cached"
            job_clip_cached.mkdir()
            _, _, ev_clip_cached, meta_clip_cached = execute_tel_recipe(
                "teloclip",
                self.layout,
                job_clip_cached,
                parent,
                census,
                groups,
                4,
                use_shared_cache=True,
                parent_lineage=self.lineage,
            )

            job_comp_cached = self.dir / "recipe_comp_cached"
            job_comp_cached.mkdir()
            _, _, ev_comp_cached, meta_comp_cached = execute_tel_recipe(
                "telocomp",
                self.layout,
                job_comp_cached,
                parent,
                census,
                groups,
                4,
                use_shared_cache=True,
                parent_lineage=self.lineage,
            )

            # Verify cold miss then warm hit metadata & receipt provenance
            prod_clip = meta_clip_cached["shared_alignment_producers"]["hifi"]
            prod_comp = meta_comp_cached["shared_alignment_producers"]["hifi"]
            self.assertFalse(prod_clip["reused"])
            self.assertTrue(prod_comp["reused"])
            self.assertEqual(prod_clip["producer_receipt_relpath"], prod_comp["producer_receipt_relpath"])
            self.assertTrue(prod_clip["producer_receipt_relpath"].startswith(".runtime/telomere/alignment_cache/"))
            self.assertEqual(prod_clip["producer_receipt_sha256"], prod_comp["producer_receipt_sha256"])
            self.assertEqual(prod_clip["uncompressed_sha256"], prod_comp["uncompressed_sha256"])
            validate_producer_receipt(
                self.layout.path(prod_clip["producer_receipt_relpath"]),
                prod_clip["producer_receipt_sha256"],
            )

            # Bit-exact filter input SAM AND sorted BAM output for BOTH teloclip and telocomp!
            self.assertEqual(
                (job_clip_cached / "filtered_input.sam").read_bytes(),
                (job_clip_direct / "filtered_input.sam").read_bytes(),
            )
            self.assertEqual(
                (job_comp_cached / "filtered_input.sam").read_bytes(),
                (job_comp_direct / "filtered_input.sam").read_bytes(),
            )
            self.assertEqual(
                bam_records(job_clip_cached / "hifi.bam"),
                bam_records(job_clip_direct / "hifi.bam"),
            )
            self.assertEqual(
                bam_records(job_comp_cached / "hifi.bam"),
                bam_records(job_comp_direct / "hifi.bam"),
            )
            # Private mapping.json and read bindings remain intact.
            self.assertEqual(
                json.loads((job_clip_cached / "mapping.json").read_text()),
                json.loads((job_clip_direct / "mapping.json").read_text()),
            )
            self.assertEqual(ev_clip_cached, ev_clip_direct)
            self.assertEqual(ev_comp_cached, ev_comp_direct)

            # 3. Quota pressure in execute() gracefully falls back to direct streaming.
            job_quota_fb = self.dir / "recipe_quota_fallback"
            job_quota_fb.mkdir()
            tight = TelomereAlignmentCache(self.dir / "tight_recipe_cache", min_free_bytes=10**18)
            _, _, _, meta_fb = execute_tel_recipe(
                "teloclip",
                self.layout,
                job_quota_fb,
                parent,
                census,
                groups,
                4,
                alignment_cache=tight,
                parent_lineage=self.lineage,
            )
            self.assertNotIn("shared_alignment_producers", meta_fb)
            self.assertEqual(
                bam_records(job_quota_fb / "hifi.bam"),
                bam_records(job_clip_direct / "hifi.bam"),
            )


if __name__ == "__main__":
    unittest.main()
