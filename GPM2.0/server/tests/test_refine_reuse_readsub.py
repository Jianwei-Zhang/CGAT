"""Unit tests for ReadSubtraction reuse in lrgapcloser, telomere_alignment_cache, and pigz read_ids writer."""
from __future__ import annotations

import csv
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
from unittest import mock

SERVER = Path(__file__).resolve().parents[1]
TOOLS = SERVER / "tools"
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

import refinement_batch as batch
import refinement_read_subtraction as read_sub_mod
import refinement_reads
import refinement_recipes as recipes
import telomere_alignment_cache as align_cache
from refinement_tools import ToolError, fingerprint, load_lock
from run_orchestration import sha256_file
from workspace_layout import WorkspaceLayout, initialize_workspace


def _write_fake_minimap2(bin_dir: Path, counter_file: Path) -> Path:
    """Tiny deterministic minimap2 stub emitting valid single-part stderr + PAF."""
    script = bin_dir / "minimap2"
    script.write_text(
        "#!/usr/bin/env python3\n"
        "import pathlib, sys\n"
        "args = sys.argv[1:]\n"
        "if '--version' in args:\n"
        "    print('2.28-r1209')\n"
        "    sys.exit(0)\n"
        f"counter = pathlib.Path({str(counter_file)!r})\n"
        "prev = int(counter.read_text().strip()) if counter.exists() else 0\n"
        "counter.write_text(str(prev + 1) + '\\n')\n"
        "ref_path = pathlib.Path(args[-2])\n"
        "reads_path = pathlib.Path(args[-1])\n"
        "def parse_fa(p):\n"
        "    recs, name, seq = [], None, []\n"
        "    for line in p.read_text().splitlines():\n"
        "        if line.startswith('>'):\n"
        "            if name is not None: recs.append((name, ''.join(seq)))\n"
        "            name = line[1:].split()[0]; seq = []\n"
        "        elif line.strip():\n"
        "            seq.append(line.strip())\n"
        "    if name is not None: recs.append((name, ''.join(seq)))\n"
        "    return recs\n"
        "refs = parse_fa(ref_path)\n"
        "reads = parse_fa(reads_path)\n"
        "total_bp = sum(len(s) for _, s in refs)\n"
        "print('[M::mm_idx_gen::0.001*1.00] collected minimizers', file=sys.stderr)\n"
        "print('[M::mm_idx_gen::0.001*1.00] sorted minimizers', file=sys.stderr)\n"
        "print(f'[M::main::0.001*1.00] loaded/built the index for {len(refs)} target sequence(s)', file=sys.stderr)\n"
        "print('[M::mm_mapopt_update::0.001*1.00] mid_occ = 50', file=sys.stderr)\n"
        "print(f'[M::mm_idx_stat] kmer size: 15; skip: 10; is_hpc: 0; #seq: {len(refs)}', file=sys.stderr)\n"
        "print(f'[M::mm_idx_stat::0.001*1.00] distinct minimizers: 100; total length: {total_bp}', file=sys.stderr)\n"
        "rname, rseq = refs[0]\n"
        "rlen = len(rseq)\n"
        "for qname, qseq in reads:\n"
        "    pos = rseq.find(qseq)\n"
        "    if pos >= 0:\n"
        "        ql = len(qseq)\n"
        "        print(f'{qname}\\t{ql}\\t0\\t{ql}\\t+\\t{rname}\\t{rlen}\\t{pos}\\t{pos+ql}\\t{ql}\\t{ql}\\t60\\ttp:A:P\\ts1:i:5000\\ts2:i:100\\tdv:f:0.001')\n",
        encoding="utf-8",
    )
    script.chmod(0o755)
    return script


class LrPrewarmAndInvocationTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.ws = self.base / "ws"
        self.layout = initialize_workspace(self.ws, job_outputs=True, project_delivery=True)
        q4 = self.layout.path("02_lgz/q/q3.fa")
        q4.parent.mkdir(parents=True, exist_ok=True)
        q4.write_text(">chr1\n" + "ACGT" * 60_000 + "N" * 100 + "TGCA" * 60_000 + "\n", encoding="utf-8")
        self.final = {
            "q4_relpath": "02_lgz/q/q3.fa",
            "chromosomes": [{"chr": "chr1", "q4_length": 480_100}],
        }
        self.raw_hifi = self.base / "hifi.fa"
        self.raw_hifi.write_text(">r1\n" + "ACGT" * 30 + "\n", encoding="utf-8")
        self.groups = {"hifi": [str(self.raw_hifi)], "ont": []}

    def test_prewarm_read_subtraction_runs_for_lrgapcloser_only_and_skips_quartet_only(self):
        prep_calls = []
        sub_calls = []

        def fake_prep(tool, groups, cache_dir, **kw):
            prep_calls.append((tool, kw))
            return {"conversions": {"hifi": {"fasta": str(self.raw_hifi)}}}

        def fake_sub(conversions, baseline_fasta, **kw):
            sub_calls.append((conversions, baseline_fasta, kw))
            return {}

        with (
            mock.patch.dict(os.environ, {}, clear=False),
            mock.patch("refinement_recipes.prepare_native_reads", side_effect=fake_prep),
            mock.patch("refinement_read_subtraction.prepare_read_subtraction_for_conversions", side_effect=fake_sub),
            mock.patch("refinement_presets.effective", return_value={"read_subtraction": "auto", "edge": 500}),
            mock.patch.object(batch, "bounded_affinity", return_value=mock.MagicMock(__enter__=lambda s: None, __exit__=lambda *a: False)),
        ):
            os.environ.pop("CGAT_RESOURCE_BROKER", None)
            batch._prewarm_read_subtraction(self.ws, self.layout, self.final, ["lrgapcloser"], self.groups, 8)
            self.assertEqual(len(prep_calls), 1)
            self.assertEqual(prep_calls[0][0], "lrgapcloser")
            self.assertFalse(prep_calls[0][1]["shared_degap"])
            self.assertEqual(len(sub_calls), 1)
            self.assertEqual(sub_calls[0][2]["threads"], 8)
            self.assertEqual(sub_calls[0][2]["mode"], "auto")

            # quartet-only must NOT trigger ReadSubtraction prewarm.
            prep_calls.clear()
            sub_calls.clear()
            batch._prewarm_read_subtraction(self.ws, self.layout, self.final, ["quartet"], self.groups, 8)
            self.assertEqual(prep_calls, [])
            self.assertEqual(sub_calls, [])

    def test_lrgapcloser_make_invocation_consumes_verified_residual_and_falls_back_cleanly(self):
        lock = load_lock()
        runtime = {"lock_sha256": fingerprint(lock)}
        conv = refinement_reads.prepare_fasta([str(self.raw_hifi)], self.base / "conv")
        parent_fa = Path(conv["fasta"])
        residual_fa = parent_fa.parent / "filtered_hifi.fa"
        residual_fa.write_text(">r_kept\n" + "ACGT" * 25 + "\n", encoding="utf-8")
        prefilter_fa = self.base / "lr_prefiltered_reads.fa"
        prefilter_fa.write_text(">r_pref\n" + "ACGT" * 20 + "\n", encoding="utf-8")

        auto_sub = {
            "hifi": {
                "mode": "auto",
                "receipt_sha256": "a" * 64,
                "parent_fasta": str(parent_fa),
                "output_fasta": str(residual_fa),
                "baseline_sha256": "b" * 64,
                "motif": "TTTAGGG",
                "reused_from_step3": False,
            }
        }
        # 1. Direct caller passing parent FASTA + verified auto ReadSubtraction -> swaps -l to residual FASTA!
        inv_auto = recipes.make_invocation(
            "lrgapcloser",
            self.layout.path("02_lgz/q/q3.fa"),
            {"hifi": [str(parent_fa)], "ont": []},
            self.base / "lr_auto",
            4,
            runtime=runtime,
            lock=lock,
            jobs_dir=self.base / "jobs_auto",
            read_subtraction=auto_sub,
        )
        self.assertEqual(Path(inv_auto.command[inv_auto.command.index("-l") + 1]).resolve(), residual_fa.resolve())
        self.assertEqual(inv_auto.recipe["reads"]["selected"]["hifi"], [str(residual_fa)])
        self.assertEqual(inv_auto.recipe["read_subtraction"]["hifi"]["receipt_sha256"], "a" * 64)
        self.assertEqual(inv_auto.recipe["read_subtraction"]["hifi"]["output_fasta"], str(residual_fa))

        # 2. Downstream prefiltered FASTA is preserved (never overwritten back to residual_fa).
        inv_pref = recipes.make_invocation(
            "lrgapcloser",
            self.layout.path("02_lgz/q/q3.fa"),
            {"hifi": [str(prefilter_fa)], "ont": []},
            self.base / "lr_pref",
            4,
            runtime=runtime,
            lock=lock,
            jobs_dir=self.base / "jobs_pref",
            read_subtraction=auto_sub,
        )
        self.assertEqual(Path(inv_pref.command[inv_pref.command.index("-l") + 1]).resolve(), prefilter_fa.resolve())

        # 3. Shadow mode / disabled (None) keeps parent FASTA cleanly.
        shadow_sub = {
            "hifi": {
                **auto_sub["hifi"],
                "mode": "shadow",
                "output_fasta": str(parent_fa),
            }
        }
        inv_shadow = recipes.make_invocation(
            "lrgapcloser",
            self.layout.path("02_lgz/q/q3.fa"),
            {"hifi": [str(parent_fa)], "ont": []},
            self.base / "lr_shadow",
            4,
            runtime=runtime,
            lock=lock,
            jobs_dir=self.base / "jobs_shadow",
            read_subtraction=shadow_sub,
        )
        self.assertEqual(Path(inv_shadow.command[inv_shadow.command.index("-l") + 1]).resolve(), parent_fa.resolve())

        inv_off = recipes.make_invocation(
            "lrgapcloser",
            self.layout.path("02_lgz/q/q3.fa"),
            {"hifi": [str(parent_fa)], "ont": []},
            self.base / "lr_off",
            4,
            runtime=runtime,
            lock=lock,
            jobs_dir=self.base / "jobs_off",
            read_subtraction=None,
        )
        self.assertEqual(Path(inv_off.command[inv_off.command.index("-l") + 1]).resolve(), parent_fa.resolve())
        self.assertNotIn("read_subtraction", inv_off.recipe)


class TerminalSafeResidualLookupTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        rng = random.Random(20261210)
        self.chr_seq = "".join(rng.choices("ACGT", k=300_000)) + ("N" * 100) + "".join(rng.choices("ACGT", k=300_000))
        self.baseline = self.base / "baseline.fa"
        self.baseline.write_text(f">chr1\n{self.chr_seq}\n", encoding="utf-8")
        self.other_baseline = self.base / "other_baseline.fa"
        self.other_baseline.write_text(f">chr1\n{'TTTT' + self.chr_seq[4:]}\n", encoding="utf-8")

        self.raw_reads = self.base / "reads.fa"
        self.raw_reads.write_text(
            f">interior\n{self.chr_seq[120_000:120_120]}\n"
            f">term_left\n{self.chr_seq[500:620]}\n"
            f">gap_flank\n{self.chr_seq[299_940:300_060]}\n"
            f">unmapped\n{'GATTACA' * 18}\n",
            encoding="utf-8",
        )
        self.conv = refinement_reads.prepare_fasta([str(self.raw_reads)], self.base / "converted")
        self.bin_dir = self.base / "bin"
        self.bin_dir.mkdir()
        self.mm_counter = self.base / "mm.count"
        _write_fake_minimap2(self.bin_dir, self.mm_counter)

    def _with_fake_mm(self):
        return mock.patch.dict(os.environ, {"PATH": str(self.bin_dir) + os.pathsep + os.environ.get("PATH", "")})

    def _mm_calls(self) -> int:
        return int(self.mm_counter.read_text().strip()) if self.mm_counter.exists() else 0

    def test_lookup_returns_verified_residual_and_rejects_missing_shadow_baseline_mismatch_and_corrupt(self):
        with self._with_fake_mm():
            # 1. Missing subtracted/ directory -> returns None with ZERO minimap2 calls.
            self.assertIsNone(read_sub_mod.find_verified_terminal_safe_residual(self.conv, self.baseline, "hifi"))
            self.assertEqual(self._mm_calls(), 0)

            # 2. Shadow mode receipt ONLY -> MUST refuse (returns None)!
            shadow_entry = read_sub_mod.prepare_read_subtraction(self.conv, self.baseline, "hifi", mode="shadow")
            self.assertEqual(shadow_entry["mode"], "shadow")
            self.assertEqual(self._mm_calls(), 1)
            self.assertIsNone(read_sub_mod.find_verified_terminal_safe_residual(self.conv, self.baseline, "hifi"))
            self.assertIsNone(read_sub_mod.find_verified_terminal_safe_pool(self.conv, self.baseline, "hifi"))
            self.assertEqual(self._mm_calls(), 1)

            # 3. Auto mode receipt -> returns verified residual FASTA spec with ZERO extra minimap2 calls!
            auto_entry = read_sub_mod.prepare_read_subtraction(self.conv, self.baseline, "hifi", mode="auto")
            self.assertEqual(self._mm_calls(), 2)
            self.assertEqual(auto_entry["counts"]["subtracted"], 1)
            self.assertEqual(auto_entry["counts"]["output_reads"], 3)

            spec = read_sub_mod.find_verified_terminal_safe_residual(self.conv, self.baseline, "hifi")
            self.assertIsNotNone(spec)
            self.assertEqual(self._mm_calls(), 2, "read-only lookup must never run minimap2")
            self.assertEqual(spec["pool_kind"], "filtered")
            self.assertEqual(spec["mode"], "auto")
            self.assertEqual(Path(spec["output_fasta"]).resolve(), Path(auto_entry["output_fasta"]).resolve())
            self.assertEqual(spec["read_subtraction_receipt_sha256"], auto_entry["receipt_sha256"])
            self.assertEqual(spec["reads"], 3)

            # Also accepts bare converted FASTA Path directly.
            spec_by_path = read_sub_mod.find_verified_terminal_safe_residual(Path(self.conv["fasta"]), self.baseline)
            self.assertIsNotNone(spec_by_path)
            self.assertEqual(spec_by_path["output_fasta_sha256"], spec["output_fasta_sha256"])

            # 4. Different baseline -> MUST refuse (returns None)!
            self.assertIsNone(
                read_sub_mod.find_verified_terminal_safe_residual(self.conv, self.other_baseline, "hifi")
            )
            # 5. Different policy -> MUST refuse!
            self.assertIsNone(
                read_sub_mod.find_verified_terminal_safe_residual(
                    self.conv, self.baseline, "hifi", policy={"minimap_filter": "0.005"}
                )
            )
            # 6. Wrong platform -> MUST refuse!
            self.assertIsNone(read_sub_mod.find_verified_terminal_safe_residual(self.conv, self.baseline, "ont"))

            # 7. Corrupt read-subtraction.json -> MUST refuse cleanly (no exception, returns None)!
            receipt_path = Path(auto_entry["receipt_path"])
            receipt_orig = receipt_path.read_bytes()
            receipt_path.chmod(0o644)
            receipt_path.write_text("{corrupt json", encoding="utf-8")
            self.assertIsNone(read_sub_mod.find_verified_terminal_safe_residual(self.conv, self.baseline, "hifi"))

            # 8. Tampered terminal_safe field -> MUST refuse!
            receipt_doc = json.loads(receipt_orig.decode("utf-8"))
            receipt_doc["terminal_safe"] = None
            receipt_path.write_text(json.dumps(receipt_doc, sort_keys=True), encoding="utf-8")
            self.assertIsNone(read_sub_mod.find_verified_terminal_safe_residual(self.conv, self.baseline, "hifi"))

            # Restore receipt and tamper with output_fasta -> MUST refuse!
            receipt_path.write_bytes(receipt_orig)
            out_fa = Path(auto_entry["output_fasta"])
            out_fa.chmod(0o644)
            out_fa.write_text(">tampered\nAAAA\n", encoding="utf-8")
            self.assertIsNone(read_sub_mod.find_verified_terminal_safe_residual(self.conv, self.baseline, "hifi"))


@unittest.skipUnless(shutil.which("minimap2") and shutil.which("samtools"), "requires minimap2 and samtools")
class TelomereAlignmentCacheResidualReuseTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        rng = random.Random(20261211)
        self.chr_seq = "".join(rng.choices("ACGT", k=800_000))
        self.ref_fa = self.base / "ref.fa"
        self.ref_fa.write_text(f">chr1\n{self.chr_seq}\n", encoding="utf-8")
        subprocess.run(["samtools", "faidx", str(self.ref_fa)], check=True)
        self.bed = self.base / "targets.bed"
        self.bed.write_text("chr1\t0\t50000\nchr1\t750000\t800000\n", encoding="utf-8")

        raw_reads = self.base / "reads.fa"
        raw_reads.write_text(
            f">term_left\n{'TTTAGGG' * 40}{self.chr_seq[0:5000]}\n"
            f">term_right\n{self.chr_seq[795000:800000]}{'CCCTAAA' * 40}\n"
            f">deep_interior\n{self.chr_seq[400000:406000]}\n",
            encoding="utf-8",
        )
        self.conv = refinement_reads.prepare_fasta([str(raw_reads)], self.base / "conv")
        self.policy = {"minimap_filter": "0.005"}
        self.lineage = {"parent_path": str(self.ref_fa), "reference_fai_sha256": sha256_file(self.base / "ref.fa.fai")}
        self.common = dict(
            ref_fasta=self.ref_fa,
            ref_fai=self.base / "ref.fa.fai",
            targets_bed=self.bed,
            converted_fasta=Path(self.conv["fasta"]),
            conversion_binding=self.conv["binding"],
            platform="ont",
            mapper=Path(shutil.which("minimap2")),
            samtools=Path(shutil.which("samtools")),
            mapper_policy=self.policy,
            threads=2,
            parent_lineage=self.lineage,
            target_ends=["chr1.L", "chr1.R"],
            cwd=self.base,
            log_path=self.base / "cache.log",
        )

    def test_cache_uses_verified_residual_fasta_with_distinct_v2_key_and_falls_back_when_absent(self):
        cache = align_cache.TelomereAlignmentCache(self.base / "tel_cache")

        # 1. Before any ReadSubtraction exists, reuse_read_subtraction=True transparently falls back to v1 full FASTA!
        res_v1 = cache.get_or_produce(**self.common, reuse_read_subtraction=True)
        r1 = json.loads(res_v1.producer_receipt_path.read_text(encoding="utf-8"))
        self.assertEqual(r1["binding"]["schema"], align_cache.KEY_SCHEMA)
        self.assertNotIn("subset_pool", r1["binding"])
        self.assertEqual(r1["binding"]["minimap2_argv"][-1], self.conv["fasta"])

        # 2. Populate verified ReadSubtraction (auto mode, drops deep_interior).
        sub_entry = read_sub_mod.prepare_read_subtraction(self.conv, self.ref_fa, "ont", mode="auto", policy=self.policy)
        self.assertEqual(sub_entry["counts"]["subtracted"], 1)
        self.assertEqual(sub_entry["counts"]["output_reads"], 2)

        # 3. Now reuse_read_subtraction=True automatically routes exclusively through lossless
        #    terminal_safe indexed streaming (pool_kind="terminal_safe", never pool_kind="filtered")!
        res_v2 = cache.get_or_produce(**self.common, reuse_read_subtraction=True)
        self.assertFalse(res_v2.reused)
        self.assertNotEqual(res_v2.key, res_v1.key)
        r2 = json.loads(res_v2.producer_receipt_path.read_text(encoding="utf-8"))
        self.assertEqual(r2["binding"]["schema"], align_cache.KEY_SCHEMA_V2)
        self.assertEqual(r2["binding"]["minimap2_argv"][-1], "-")
        sp = r2["binding"]["subset_pool"]
        self.assertEqual(sp["pool_kind"], "terminal_safe")
        self.assertEqual(sp["read_subtraction_receipt_sha256"], sub_entry["receipt_sha256"])
        self.assertEqual(sp["parent_fai_sha256"], sha256_file(Path(self.conv["fasta"] + ".fai")))
        align_cache.validate_producer_receipt(res_v2.producer_receipt_path, res_v2.producer_receipt_sha256)

        # 4. Subsequent call hits v2 cache directly!
        res_v2_hit = cache.get_or_produce(**self.common, reuse_read_subtraction=True)
        self.assertTrue(res_v2_hit.reused)
        self.assertEqual(res_v2_hit.key, res_v2.key)

        # 5. Terminal alignments from lossless terminal_safe pool match full-library v1 exactly!
        def sam_records(res):
            with res.open_stream() as st:
                return [line.decode("utf-8").split("\t")[:10] for line in st.read().splitlines() if not line.startswith(b"@")]

        self.assertEqual(sam_records(res_v2), sam_records(res_v1))
        self.assertEqual(len(sam_records(res_v2)), 2)

        # 6. Passing non-lossless pool_kind="filtered" fails closed with AlignmentCacheError.
        filtered_spec = read_sub_mod.find_verified_terminal_safe_residual(
            self.conv, self.ref_fa, "ont", policy=self.policy
        )
        self.assertIsNotNone(filtered_spec)
        with self.assertRaisesRegex(align_cache.AlignmentCacheError, "unsupported subset_spec"):
            cache.get_or_produce(**self.common, subset_spec=filtered_spec)

        # 7. Tampered terminal_safe spec fails closed with AlignmentCacheError.
        bad_spec = read_sub_mod.find_verified_terminal_safe_pool(self.conv, self.ref_fa, "ont", policy=self.policy)
        self.assertIsNotNone(bad_spec)
        bad_spec["ids_gz_sha256"] = "0" * 64
        with self.assertRaisesRegex(align_cache.AlignmentCacheError, "SHA-256 mismatch"):
            cache.get_or_produce(**self.common, subset_spec=bad_spec)


class PigzReadIdsWriterTests(unittest.TestCase):
    def test_pigz_and_python_gzip_fallback_produce_readable_deterministic_read_ids(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            raw = root / "ont.fq"
            # > 64 KiB so pigz streaming path is triggered (not tiny-fixture in-process path).
            raw.write_text(
                "".join(f"@read_{i} desc\n{'ACGT' * 15}\n+\n{'I' * 60}\n" for i in range(1000)),
                encoding="utf-8",
            )
            self.assertGreaterEqual(raw.stat().st_size, refinement_reads._PIGZ_MIN_INPUT_BYTES)

            # 1. Default path invokes pigz -1 -n -p <min(threads, 4)> and is deterministic across caches.
            seen_cmds = []
            real_popen = subprocess.Popen

            def spy_popen(cmd, *a, **kw):
                seen_cmds.append(list(cmd))
                return real_popen(cmd, *a, **kw)

            with mock.patch.object(refinement_reads.subprocess, "Popen", side_effect=spy_popen):
                res1 = refinement_reads.prepare_fasta([str(raw)], root / "cache1", threads=8)
                res2 = refinement_reads.prepare_fasta([str(raw)], root / "cache2", threads=8)
            if shutil.which("pigz"):
                self.assertEqual(len(seen_cmds), 2)
                for cmd in seen_cmds:
                    self.assertEqual(Path(cmd[0]).name, "pigz")
                    self.assertEqual(cmd[1:], ["-1", "-n", "-p", "4"])
            gz1 = Path(res1["fasta"]).parent / "read_ids.tsv.gz"
            gz2 = Path(res2["fasta"]).parent / "read_ids.tsv.gz"
            self.assertEqual(gz1.read_bytes(), gz2.read_bytes())
            with gzip.open(gz1, "rt", encoding="utf-8") as fh:
                rows1 = list(csv.DictReader(fh, delimiter="\t"))
            self.assertEqual(len(rows1), 1000)
            self.assertEqual(rows1[0]["original_id"], "read_0")
            self.assertEqual(rows1[-1]["original_id"], "read_999")

            # 2. Fallback when pigz is unavailable produces identical decompressed TSV content.
            real_which = shutil.which
            def which_no_pigz(cmd, *a, **kw):
                return None if cmd == "pigz" else real_which(cmd, *a, **kw)

            with mock.patch.object(shutil, "which", side_effect=which_no_pigz):
                res_fb = refinement_reads.prepare_fasta([str(raw)], root / "cache_fb", threads=4)
            gz_fb = Path(res_fb["fasta"]).parent / "read_ids.tsv.gz"
            with gzip.open(gz_fb, "rt", encoding="utf-8") as fh:
                rows_fb = list(csv.DictReader(fh, delimiter="\t"))
            self.assertEqual(rows_fb, rows1)

            # 3. Corrupt input inside pigz writer raises ToolError cleanly without masking error.
            bad = root / "bad.fq"
            bad.write_text(
                "".join(f"@ok_{i}\n{'ACGT' * 15}\n+\n{'I' * 60}\n" for i in range(600))
                + "@r_bad\nACGT\n+\nII\n",
                encoding="utf-8",
            )
            self.assertGreaterEqual(bad.stat().st_size, refinement_reads._PIGZ_MIN_INPUT_BYTES)
            with self.assertRaises(ToolError):
                refinement_reads.prepare_fasta([str(bad)], root / "cache_bad", threads=4)


if __name__ == "__main__":
    unittest.main()
