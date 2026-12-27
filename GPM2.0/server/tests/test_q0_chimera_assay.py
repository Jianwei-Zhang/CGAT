"""Comprehensive unit and end-to-end tests for automatic Q0 chimera detection and assay."""

from __future__ import annotations

import gzip
import json
import os
from pathlib import Path
import random
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from server.tests.test_q0_admission import EvidenceFixture
from server.tests.test_q0_publication import TOOL, complete_workspace
from server.tools.lgz_core.common import reverse_complement, sha256_file, write_fasta
from server.tools.lgz_core.q0_breakpoints import SCHEMA
from server.tools.lgz_core.q0_chimera_assay import (
    AssayConfig,
    ChimeraConfig,
    PafHit,
    ReadAlignment,
    TargetSpec,
    _project_ref_to_query,
    analyze_workspace_pafs,
    assess_flank_uniqueness,
    assess_opposing_assemblies,
    choose_minimap2_batch_size,
    discover_chimera_candidates,
    discover_hifi_reads,
    extract_fasta_slice,
    generate_q0_breakpoints_certificate,
    infer_assembler_method,
    is_bgzf_header,
    parse_dataset_paf,
    plan_decompressor_and_threads,
    resolve_minimap2,
    run_local_read_assay,
    score_junction_alignments,
    stream_hash_and_align_library,
)
from server.tools.lgz_core.q0_publication import FREEZE, SELECTION, validate_prepared_q0


def _fast_dna(length: int, seed: int) -> str:
    """Generate non-repetitive deterministic pseudo-random DNA quickly (even at Mb scale)."""
    rng = random.Random(seed)
    alphabet = "ACGT"
    block_size = 64
    chunks: list[str] = []
    remaining = length
    table = ["".join(rng.choices(alphabet, k=block_size)) for _ in range(1024)]
    idx = 0
    while remaining > 0:
        piece = table[rng.randrange(len(table))]
        rot = (idx * 13) % block_size
        piece = piece[rot:] + piece[:rot]
        if remaining < block_size:
            chunks.append(piece[:remaining])
            break
        chunks.append(piece)
        remaining -= block_size
        idx += 1
    return "".join(chunks)


def _write_fai(fasta_path: Path) -> Path:
    fai_path = Path(f"{fasta_path}.fai")
    rows: list[str] = []
    with fasta_path.open("rb") as fh:
        name: str | None = None
        length = 0
        offset = 0
        linebases = 0
        linewidth = 0
        while True:
            line = fh.readline()
            if not line:
                break
            if line.startswith(b">"):
                if name is not None:
                    rows.append(f"{name}\t{length}\t{offset}\t{linebases}\t{linewidth}\n")
                name = line[1:].strip().split()[0].decode()
                length = 0
                offset = fh.tell()
                linebases = 0
                linewidth = 0
            else:
                stripped = line.rstrip(b"\r\n")
                if not linebases and stripped:
                    linebases = len(stripped)
                    linewidth = len(line)
                length += len(stripped)
        if name is not None:
            rows.append(f"{name}\t{length}\t{offset}\t{linebases}\t{linewidth}\n")
    fai_path.write_text("".join(rows), encoding="utf-8")
    return fai_path


def _sample_reads(
    seqs: dict[str, str],
    intervals: list[tuple[str, int, int, str]],
    out_path: Path,
    *,
    gzip_output: bool = False,
) -> Path:
    records: list[tuple[str, str]] = []
    for idx, (name, start, end, strand) in enumerate(intervals):
        sub = seqs[name][start:end]
        if strand == "-":
            sub = reverse_complement(sub)
        records.append((f"read_{idx:04d}_{name}_{start}_{end}", sub))
    if gzip_output:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        with gzip.open(out_path, "wt", encoding="utf-8", compresslevel=1) as fh:
            for name, seq in records:
                fh.write(f">{name}\n{seq}\n")
        return out_path
    write_fasta(out_path, records)
    return out_path


class AssemblerMethodInferenceTests(unittest.TestCase):
    def test_known_assemblers_and_haplotype_deduplication(self):
        self.assertEqual(infer_assembler_method("DS1_verkko_all", "DS1_verkko_all"), "verkko")
        self.assertEqual(infer_assembler_method("DS2_hifiasm_bp_p_ctg", "DS2_hifiasm_bp_p_ctg"), "hifiasm")
        self.assertEqual(infer_assembler_method("DS3_nextdenovo", "DS3_nextdenovo"), "nextdenovo")
        self.assertEqual(infer_assembler_method("DS4_flye", "DS4_flye"), "flye")

        # 03_Solanum: DS2_hap12 and DS4_output_prefix.bp.p_ctg MUST both collapse to hifiasm
        m_hap12 = infer_assembler_method("DS2_hap12", "DS2_hap12", ["h1tg000001l", "h2tg000002l"])
        m_pctg = infer_assembler_method("DS4_output_prefix.bp.p_ctg", "DS4_output_prefix.bp.p_ctg", ["ptg000001l"])
        self.assertEqual(m_hap12, "hifiasm")
        self.assertEqual(m_pctg, "hifiasm")

        # 07_mhaESC: DS1_Dmel_hybrid.bp.p_ctg and DS3_hap2 both collapse to hifiasm
        self.assertEqual(infer_assembler_method("DS1_Dmel_hybrid.bp.p_ctg", "DS1_Dmel_hybrid.bp.p_ctg"), "hifiasm")
        self.assertEqual(infer_assembler_method("DS3_hap2", "DS3_hap2", ["h2tg000001l", "h2tg000005l"]), "hifiasm")
        self.assertEqual(infer_assembler_method("DS2_flye_ont", "DS2_flye_ont"), "flye")

        # Custom unnamed assembler haplotypes collapse together
        self.assertEqual(
            infer_assembler_method("DS1_myasm_hap1", "DS1_myasm_hap1"),
            infer_assembler_method("DS2_myasm_hap2", "DS2_myasm_hap2"),
        )
        # Single-letter synthetic fixture names stay distinct
        self.assertEqual(
            {infer_assembler_method(x, x) for x in ("a", "b", "c", "p")},
            {"a", "b", "c", "p"},
        )


class WorkspaceDiscoveryAndResolverTests(unittest.TestCase):
    def test_discover_hifi_reads_ignores_ont_and_prefers_explicit(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_path = root / ".runtime" / "refinement" / "config.json"
            cfg_path.parent.mkdir(parents=True)
            hifi_a = root / "reads_hifi.fq.gz"
            hifi_b = root / "reads_hifi2.fq.gz"
            ont_a = root / "reads_ont.fq.gz"
            cfg_path.write_text(
                json.dumps(
                    {
                        "schema": "cgat.refinement-config",
                        "schema_version": 1,
                        "groups": {"hifi": [str(hifi_a)], "ont": [str(ont_a)]},
                    }
                ),
                encoding="utf-8",
            )
            self.assertEqual(discover_hifi_reads(root), [hifi_a.resolve()])
            self.assertEqual(discover_hifi_reads(root, [hifi_b]), [hifi_b.resolve()])

            # ONT-only config yields empty list (never scans ONT automatically)
            cfg_path.write_text(
                json.dumps({"groups": {"ont": [str(ont_a)]}}),
                encoding="utf-8",
            )
            self.assertEqual(discover_hifi_reads(root), [])

    def test_resolve_minimap2_falls_back_to_command_sh(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_bin = root / "custom_bin" / "minimap2"
            fake_bin.parent.mkdir(parents=True)
            fake_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            fake_bin.chmod(0o755)

            run_dir = root / "runs" / "DS1_vs_ref"
            run_dir.mkdir(parents=True)
            (run_dir / "command.sh").write_text(
                f"#!/usr/bin/env bash\nPATH={fake_bin.parent}:$PATH\nminimap2 -x asm10 ref.fa q.fa\n",
                encoding="utf-8",
            )
            old_path = os.environ.get("PATH", "")
            try:
                os.environ["PATH"] = str(root / "empty_path")
                resolved = resolve_minimap2(root, paf_paths={"DS1": run_dir / "result.paf"})
                self.assertEqual(resolved, str(fake_bin.resolve()))
                self.assertIsNone(resolve_minimap2(root, explicit="/no/such/minimap2"))
            finally:
                os.environ["PATH"] = old_path


class Stage1CandidateDiscoveryTests(unittest.TestCase):
    def test_mishima_style_overlapping_and_inversion_chimeras(self):
        with tempfile.TemporaryDirectory() as tmp:
            paf = Path(tmp) / "ds2.paf"
            refs = {
                "NC_141022.1": 63_929_756,
                "NC_141042.1": 42_385_672,
                "NC_141036.1": 61_199_468,
                "NC_141024.2": 81_415_375,
            }
            lengths = {"ptg000006l": 76_328_920, "ptg000031l": 31_678_158}
            rows = [
                "ptg000006l\t76328920\t41\t24255651\t-\tNC_141022.1\t63929756\t26219652\t50474595\t24250000\t24255000\t60\tcg:Z:24255610=",
                "ptg000006l\t76328920\t24255857\t38024451\t-\tNC_141022.1\t63929756\t12385158\t26188716\t13766807\t13805248\t60\tcg:Z:13768594=",
                "ptg000006l\t76328920\t38026016\t50038020\t-\tNC_141022.1\t63929756\t363861\t12383651\t12010287\t12021416\t60\tcg:Z:12012004=",
                "ptg000006l\t76328920\t50032559\t66513749\t-\tNC_141042.1\t42385672\t9827235\t26307354\t16478663\t16482562\t60\tcg:Z:16481190=",
                "ptg000006l\t76328920\t66514230\t76328915\t-\tNC_141042.1\t42385672\t12351\t9826754\t9813246\t9815736\t60\tcg:Z:9814685=",
                "ptg000031l\t31678158\t49\t16893425\t-\tNC_141036.1\t61199468\t44297026\t61184998\t16884174\t16897007\t60\tcg:Z:16893376=",
                "ptg000031l\t31678158\t16891291\t18008329\t+\tNC_141024.2\t81415375\t35378116\t36496339\t1116854\t1118277\t60\tcg:Z:1117038=",
                "ptg000031l\t31678158\t18011851\t20228801\t+\tNC_141024.2\t81415375\t36501866\t38743146\t2216537\t2241582\t60\tcg:Z:2216950=",
                "ptg000031l\t31678158\t20297869\t31678158\t-\tNC_141024.2\t81415375\t48057469\t59446923\t11380099\t11389626\t60\tcg:Z:11380289=",
            ]
            paf.write_text("\n".join(rows) + "\n", encoding="utf-8")

            cands, skipped = discover_chimera_candidates("DS2_hifiasm", paf, refs, lengths)
            self.assertEqual(skipped, [])
            self.assertEqual(len(cands), 3)

            c6, c31, c31_intra = cands
            self.assertEqual((c6.contig, c6.left_target, c6.left_strand, c6.left_edge, c6.left_ref_edge),
                             ("ptg000006l", "NC_141022.1", "-", 50038020, 363861))
            self.assertEqual((c6.right_target, c6.right_strand, c6.right_edge, c6.right_ref_edge, c6.bracket_bp),
                             ("NC_141042.1", "-", 50032559, 26307354, 5461))

            self.assertEqual((c31.contig, c31.left_target, c31.left_strand, c31.left_edge, c31.left_ref_edge),
                             ("ptg000031l", "NC_141036.1", "-", 16893425, 44297026))
            self.assertEqual((c31.right_target, c31.right_strand, c31.right_edge, c31.right_ref_edge, c31.bracket_bp),
                             ("NC_141024.2", "+", 16891291, 35378116, 2134))

            self.assertEqual(
                (
                    c31_intra.contig,
                    c31_intra.left_target,
                    c31_intra.left_strand,
                    c31_intra.right_target,
                    c31_intra.right_strand,
                    c31_intra.bracket_bp,
                    c31_intra.kind,
                ),
                ("ptg000031l", "NC_141024.2", "+", "NC_141024.2", "-", 69068, "intra_rearrangement"),
            )

    def test_dispersed_satellite_repeats_produce_zero_candidates_and_zero_skipped(self):
        """Mirrors 07_mhaESC acrocentric satellites: must produce 0 candidates and drop all multi-mappers."""
        with tempfile.TemporaryDirectory() as tmp:
            paf = Path(tmp) / "mhaesc.paf"
            qlen = 172_579_888
            refs = {"CM115053.1": 170_000_000, **{f"CM11506{i}.1": 120_000_000 for i in range(6)}}
            rows = [
                f"ptg000002l\t{qlen}\t15000000\t{qlen}\t+\tCM115053.1\t170000000\t0\t157579888\t157400000\t157579888\t255\tzw:Z:gpm_window_00000001\tcg:Z:157579888="
            ]
            for idx in range(200):
                qs = idx * 60_000
                qe = qs + 30_000
                ft = f"CM11506{idx % 6}.1"
                rs = (idx // 6) * 70_000
                rows.append(
                    f"ptg000002l\t{qlen}\t{qs}\t{qe}\t+\t{ft}\t120000000\t{rs}\t{rs + 30000}\t26400\t30000\t255\tzw:Z:gpm_window_00000002\tcg:Z:30000="
                )
            for i in range(6):
                rows.append(
                    f"ptg000002l\t{qlen}\t12000000\t14500000\t+\tCM11506{i}.1\t120000000\t1000000\t3500000\t2480000\t2500000\t255\tzw:Z:gpm_window_00000003\tcg:Z:2500000="
                )
            paf.write_text("\n".join(rows) + "\n", encoding="utf-8")

            cands, skipped = discover_chimera_candidates("DS1", paf, refs, {"ptg000002l": qlen})
            self.assertEqual(cands, [])
            self.assertEqual(skipped, [])

    def test_wide_spacer_and_missing_cigar_are_cleanly_skipped(self):
        with tempfile.TemporaryDirectory() as tmp:
            paf = Path(tmp) / "wide.paf"
            refs = {"chr10": 70_000_000, "chr12": 70_000_000}
            lengths = {"h1tg000009l": 136_764_477, "nocigar_ctg": 10_000_000}
            rows = [
                "h1tg000009l\t136764477\t375417\t66878371\t-\tchr10\t70000000\t250653\t66779992\t66501896\t66530000\t60\tcg:Z:66502954=",
                "h1tg000009l\t136764477\t67414924\t135858324\t+\tchr12\t70000000\t7642\t68405912\t68394446\t68447000\t60\tcg:Z:68443400=",
                "nocigar_ctg\t10000000\t0\t5002000\t+\tchr10\t70000000\t0\t5002000\t5000000\t5002000\t60",
                "nocigar_ctg\t10000000\t5000000\t10000000\t+\tchr12\t70000000\t0\t5000000\t4998000\t5000000\t60",
            ]
            paf.write_text("\n".join(rows) + "\n", encoding="utf-8")

            cands, skipped = discover_chimera_candidates("DS2", paf, refs, lengths)
            self.assertEqual(cands, [])
            reasons = {s.contig: s.reason for s in skipped}
            self.assertEqual(reasons, {"h1tg000009l": "bracket_exceeds_limit", "nocigar_ctg": "missing_cigar_for_clip"})

    def test_sub_megabase_front_inversion_and_three_way_chimera(self):
        with tempfile.TemporaryDirectory() as tmp:
            paf = Path(tmp) / "multi.paf"
            refs = {"chr1": 20_000_000, "chr2": 20_000_000, "chr3": 20_000_000}
            lengths = {"tri": 15_000_000}
            rows = [
                "tri\t15000000\t0\t5000000\t+\tchr1\t20000000\t0\t5000000\t4995000\t5000000\t60\tcg:Z:5000000=",
                "tri\t15000000\t5001000\t5401000\t+\tchr2\t20000000\t1000000\t1400000\t399000\t400000\t60\tcg:Z:400000=",
                "tri\t15000000\t5402000\t10000000\t-\tchr2\t20000000\t2000000\t6598000\t4595000\t4598000\t60\tcg:Z:4598000=",
                "tri\t15000000\t10002000\t15000000\t+\tchr3\t20000000\t0\t4998000\t4995000\t4998000\t60\tcg:Z:4998000=",
            ]
            paf.write_text("\n".join(rows) + "\n", encoding="utf-8")
            cands, skipped = discover_chimera_candidates("DS1", paf, refs, lengths)
            self.assertEqual(skipped, [])
            self.assertEqual(len(cands), 2)
            self.assertEqual(cands[0].bracket, (5_000_000, 5_001_000))
            self.assertEqual((cands[0].right_target, cands[0].right_strand), ("chr2", "+"))
            self.assertEqual(cands[1].bracket, (10_000_000, 10_002_000))
            self.assertEqual((cands[1].left_target, cands[1].left_strand), ("chr2", "-"))

    def test_intrachromosomal_large_jump_discovery_and_small_jump_filter(self):
        with tempfile.TemporaryDirectory() as tmp:
            paf = Path(tmp) / "intra.paf"
            refs = {"NC_141024.2": 81_415_375, "NC_141036.1": 61_199_468}
            lengths = {
                "ptg000051l": 3_807_558,
                "ptg000031l_tight": 31_678_158,
                "small_inv": 4_000_000,
            }
            rows = [
                # ptg000051l: same-strand 30 Mb jump on NC_141024.2 with 575 bp bracket
                "ptg000051l\t3807558\t23450\t2345924\t-\tNC_141024.2\t81415375\t76970381\t79292861\t2322416\t2322529\t60\tcg:Z:2322474=",
                "ptg000051l\t3807558\t2346499\t3803423\t-\tNC_141024.2\t81415375\t45491823\t46982161\t1456325\t1490732\t60\tcg:Z:1456924=",
                # ptg000031l_tight: cross-chr junction + intra-chr strand-flip 20.7 Mb jump (2 kb bracket)
                "ptg000031l_tight\t31678158\t49\t16893425\t-\tNC_141036.1\t61199468\t44297026\t61184998\t16884174\t16897007\t60\tcg:Z:16893376=",
                "ptg000031l_tight\t31678158\t16891291\t20259859\t+\tNC_141024.2\t81415375\t35378116\t38774184\t3360000\t3368568\t60\tcg:Z:3368568=",
                "ptg000031l_tight\t31678158\t20261859\t31678158\t-\tNC_141024.2\t81415375\t48057469\t59446923\t11400000\t11416299\t60\tcg:Z:11416299=",
                # small_inv: adjacent local opposite-strand junction with ref_jump=100 kb (< 500 kb) -> ignored
                "small_inv\t4000000\t0\t2000000\t+\tNC_141024.2\t81415375\t10000000\t12000000\t1999000\t2000000\t60\tcg:Z:2000000=",
                "small_inv\t4000000\t2000500\t4000000\t-\tNC_141024.2\t81415375\t10100000\t12099500\t1998000\t1999500\t60\tcg:Z:1999500=",
            ]
            paf.write_text("\n".join(rows) + "\n", encoding="utf-8")

            cands, skipped = discover_chimera_candidates("DS2_hifiasm", paf, refs, lengths)
            self.assertEqual(skipped, [])
            self.assertEqual(len(cands), 3)
            by_key = {(c.contig, c.left_target, c.right_target): c for c in cands}

            c51 = by_key[("ptg000051l", "NC_141024.2", "NC_141024.2")]
            self.assertTrue(c51.is_intra_chromosomal)
            self.assertEqual((c51.left_edge, c51.right_edge, c51.bracket_bp), (2345924, 2346499, 575))
            self.assertEqual((c51.left_ref_edge, c51.right_ref_edge), (76970381, 46982161))
            self.assertGreater(c51.ref_jump_bp, 29_000_000)

            c31_cross = by_key[("ptg000031l_tight", "NC_141036.1", "NC_141024.2")]
            c31_intra = by_key[("ptg000031l_tight", "NC_141024.2", "NC_141024.2")]
            self.assertFalse(c31_cross.is_intra_chromosomal)
            self.assertTrue(c31_intra.is_intra_chromosomal)
            self.assertEqual((c31_intra.left_edge, c31_intra.right_edge, c31_intra.bracket_bp), (20259859, 20261859, 2000))
            self.assertEqual((c31_intra.left_strand, c31_intra.right_strand), ("+", "-"))


class Stage2OpposingAndSharedTests(unittest.TestCase):
    def test_cigar_projection_both_strands(self):
        hit_plus = PafHit(100, 110, "+", "chr1", 1000, 1010, 60, False, 8, 10, True, "4=2I1X2D3=")
        self.assertEqual(_project_ref_to_query(hit_plus, 1000), 100)
        self.assertEqual(_project_ref_to_query(hit_plus, 1004), 104)
        self.assertEqual(_project_ref_to_query(hit_plus, 1005), 107)
        self.assertEqual(_project_ref_to_query(hit_plus, 1006), 107)
        self.assertEqual(_project_ref_to_query(hit_plus, 1008), 108)
        self.assertEqual(_project_ref_to_query(hit_plus, 1010), 110)

        hit_minus = PafHit(100, 110, "-", "chr1", 1000, 1010, 60, False, 8, 10, True, "4=2I1X2D3=")
        self.assertEqual(_project_ref_to_query(hit_minus, 1000), 110)
        self.assertEqual(_project_ref_to_query(hit_minus, 1004), 106)
        self.assertEqual(_project_ref_to_query(hit_minus, 1008), 102)
        self.assertEqual(_project_ref_to_query(hit_minus, 1010), 100)

    def test_opposing_consensus_hap12_guard_and_shared_translocation_veto(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            refs = {"chr1": 20_000_000, "chr2": 20_000_000}
            paf_hi = root / "hi.paf"
            paf_hi.write_text(
                "ptg1\t10000000\t0\t5001000\t-\tchr1\t20000000\t5000000\t10001000\t5000000\t5001000\t60\tcg:Z:5001000=\n"
                "ptg1\t10000000\t4999000\t10000000\t+\tchr2\t20000000\t8000000\t13001000\t5000000\t5001000\t60\tcg:Z:5001000=\n",
                encoding="utf-8",
            )
            paf_vk = root / "vk.paf"
            paf_vk.write_text(
                "vk_c1\t10000000\t0\t10000000\t+\tchr1\t20000000\t1000000\t11000000\t9995000\t10000000\t60\tcg:Z:10000000=\n"
                "vk_c2\t10000000\t0\t10000000\t-\tchr2\t20000000\t4000000\t14000000\t9995000\t10000000\t60\tcg:Z:10000000=\n",
                encoding="utf-8",
            )
            paf_fl = root / "fl.paf"
            paf_fl.write_text(
                "fl_c1\t8000000\t0\t8000000\t+\tchr1\t20000000\t2000000\t10000000\t7995000\t8000000\t60\tcg:Z:8000000=\n"
                "fl_c2\t8000000\t0\t8000000\t+\tchr2\t20000000\t5000000\t13000000\t7995000\t8000000\t60\tcg:Z:8000000=\n",
                encoding="utf-8",
            )
            paf_hi2 = root / "hi2.paf"
            paf_hi2.write_text(
                "h2tg1\t8000000\t0\t8000000\t+\tchr1\t20000000\t2000000\t10000000\t7995000\t8000000\t60\tcg:Z:8000000=\n"
                "h2tg2\t8000000\t0\t8000000\t+\tchr2\t20000000\t5000000\t13000000\t7995000\t8000000\t60\tcg:Z:8000000=\n",
                encoding="utf-8",
            )

            lens = {
                "DS_hifiasm": {"ptg1": 10_000_000},
                "DS_verkko": {"vk_c1": 10_000_000, "vk_c2": 10_000_000},
                "DS_flye": {"fl_c1": 8_000_000, "fl_c2": 8_000_000},
                "DS_hifiasm_hap2": {"h2tg1": 8_000_000, "h2tg2": 8_000_000},
            }
            hits = {
                "DS_hifiasm": parse_dataset_paf("DS_hifiasm", paf_hi, refs, lens["DS_hifiasm"], keep_cigar=True)[0],
                "DS_verkko": parse_dataset_paf("DS_verkko", paf_vk, refs, lens["DS_verkko"], keep_cigar=True)[0],
                "DS_flye": parse_dataset_paf("DS_flye", paf_fl, refs, lens["DS_flye"], keep_cigar=True)[0],
                "DS_hifiasm_hap2": parse_dataset_paf("DS_hifiasm_hap2", paf_hi2, refs, lens["DS_hifiasm_hap2"], keep_cigar=True)[0],
            }
            methods = {
                "DS_hifiasm": "hifiasm",
                "DS_verkko": "verkko",
                "DS_flye": "flye",
                "DS_hifiasm_hap2": "hifiasm",
            }
            cands, _ = discover_chimera_candidates("DS_hifiasm", paf_hi, refs, lens["DS_hifiasm"])
            cand = cands[0]

            res = assess_opposing_assemblies(cand, dataset_methods=methods, dataset_hits=hits, dataset_lengths=lens)
            self.assertFalse(res.shared_junction)
            self.assertTrue(res.has_opposing_consensus)
            self.assertEqual(res.distinct_opposing_methods, ("flye", "verkko"))
            vk_w = next(w for w in res.opposing_witnesses if w.dataset == "DS_verkko")
            self.assertEqual(vk_w.left_q_pos, 4_000_000)
            self.assertEqual(vk_w.right_q_pos, 6_000_000)

            # hap2 (same method hifiasm) + flye -> only 1 independent opposing method -> fails consensus
            res_insufficient = assess_opposing_assemblies(
                cand,
                dataset_methods={k: v for k, v in methods.items() if k != "DS_verkko"},
                dataset_hits={k: v for k, v in hits.items() if k != "DS_verkko"},
                dataset_lengths={k: v for k, v in lens.items() if k != "DS_verkko"},
            )
            self.assertFalse(res_insufficient.has_opposing_consensus)
            self.assertEqual(res_insufficient.distinct_opposing_methods, ("flye",))

            # Reverse-complement shared translocation in DS_nextdenovo -> shared_junction=True!
            paf_nd = root / "nd.paf"
            paf_nd.write_text(
                "nd_bio\t10000000\t0\t5000000\t-\tchr2\t20000000\t8000000\t13000000\t4995000\t5000000\t60\tcg:Z:5000000=\n"
                "nd_bio\t10000000\t5000000\t10000000\t+\tchr1\t20000000\t5000000\t10000000\t4995000\t5000000\t60\tcg:Z:5000000=\n",
                encoding="utf-8",
            )
            lens["DS_nextdenovo"] = {"nd_bio": 10_000_000}
            hits["DS_nextdenovo"] = parse_dataset_paf("DS_nextdenovo", paf_nd, refs, lens["DS_nextdenovo"])[0]
            methods["DS_nextdenovo"] = "nextdenovo"
            res_shared = assess_opposing_assemblies(cand, dataset_methods=methods, dataset_hits=hits, dataset_lengths=lens)
            self.assertTrue(res_shared.shared_junction)
            self.assertEqual(res_shared.shared_datasets, ("DS_nextdenovo",))
            self.assertFalse(res_shared.has_opposing_consensus)

    def test_intrachromosomal_opposing_t2t_witness_and_shared_sv_veto(self):
        from server.tools.lgz_core.q0_chimera_assay import select_proposed_parent_assessments

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            refs = {"chr1": 80_000_000, "chr2": 40_000_000}
            # DS_hifiasm: ptg51 has intra-chr jump chr1[70M..72M -] -> chr1[40M..42M -] (bracket 500 bp)
            paf_hi = root / "hi.paf"
            paf_hi.write_text(
                "ptg51\t4000500\t0\t2000000\t-\tchr1\t80000000\t70000000\t72000000\t1999000\t2000000\t60\tcg:Z:2000000=\n"
                "ptg51\t4000500\t2000500\t4000500\t-\tchr1\t80000000\t40000000\t42000000\t1999000\t2000000\t60\tcg:Z:2000000=\n",
                encoding="utf-8",
            )
            # DS_verkko: single continuous T2T contig covering all 80 Mb of chr1 collinearly!
            paf_vk = root / "vk.paf"
            paf_vk.write_text(
                "vk_t2t\t80000000\t0\t80000000\t+\tchr1\t80000000\t0\t80000000\t79950000\t80000000\t60\tcg:Z:80000000=\n",
                encoding="utf-8",
            )
            # DS_flye: two separate normal contigs covering 40M..45M and 68M..74M
            paf_fl = root / "fl.paf"
            paf_fl.write_text(
                "fl_up\t5000000\t0\t5000000\t+\tchr1\t80000000\t40000000\t45000000\t4995000\t5000000\t60\tcg:Z:5000000=\n"
                "fl_dn\t6000000\t0\t6000000\t+\tchr1\t80000000\t68000000\t74000000\t5995000\t6000000\t60\tcg:Z:6000000=\n",
                encoding="utf-8",
            )
            lens = {
                "DS_hifiasm": {"ptg51": 4_000_500},
                "DS_verkko": {"vk_t2t": 80_000_000},
                "DS_flye": {"fl_up": 5_000_000, "fl_dn": 6_000_000},
            }
            hits = {
                ds: parse_dataset_paf(ds, p, refs, lens[ds], keep_cigar=True)[0]
                for ds, p in (("DS_hifiasm", paf_hi), ("DS_verkko", paf_vk), ("DS_flye", paf_fl))
            }
            methods = {"DS_hifiasm": "hifiasm", "DS_verkko": "verkko", "DS_flye": "flye"}
            cands, _ = discover_chimera_candidates("DS_hifiasm", paf_hi, refs, lens["DS_hifiasm"])
            self.assertEqual(len(cands), 1)
            cand = cands[0]

            res = assess_opposing_assemblies(cand, dataset_methods=methods, dataset_hits=hits, dataset_lengths=lens)
            self.assertFalse(res.shared_junction)
            self.assertTrue(res.has_opposing_consensus)
            self.assertEqual(res.distinct_opposing_methods, ("flye", "verkko"))
            vk_w = next(w for w in res.opposing_witnesses if w.dataset == "DS_verkko")
            self.assertEqual((vk_w.left_contig, vk_w.right_contig), ("vk_t2t", "vk_t2t"))
            self.assertEqual(vk_w.collinear_separation_bp, 28_000_000)

            # Shared reverse-complement intra-chr rearrangement in DS_nextdenovo -> shared_junction=True veto!
            paf_nd = root / "nd.paf"
            paf_nd.write_text(
                "nd_sv\t4000000\t0\t2000000\t+\tchr1\t80000000\t40000000\t42000000\t1998000\t2000000\t60\tcg:Z:2000000=\n"
                "nd_sv\t4000000\t2000000\t4000000\t+\tchr1\t80000000\t70000000\t72000000\t1998000\t2000000\t60\tcg:Z:2000000=\n",
                encoding="utf-8",
            )
            lens["DS_nextdenovo"] = {"nd_sv": 4_000_000}
            hits["DS_nextdenovo"] = parse_dataset_paf("DS_nextdenovo", paf_nd, refs, lens["DS_nextdenovo"], keep_cigar=True)[0]
            methods["DS_nextdenovo"] = "nextdenovo"
            res_shared = assess_opposing_assemblies(cand, dataset_methods=methods, dataset_hits=hits, dataset_lengths=lens)
            self.assertTrue(res_shared.shared_junction)
            self.assertEqual(res_shared.shared_datasets, ("DS_nextdenovo",))
            self.assertFalse(res_shared.has_opposing_consensus)
            self.assertEqual(select_proposed_parent_assessments([res_shared]), [])


class Stage3ScoringAndRepeatBreakerTests(unittest.TestCase):
    def _spec(self, *, alt_spans: bool = True, pre_breaker: str | None = None) -> TargetSpec:
        return TargetSpec(
            candidate_index=0,
            junc_id="cand0__junc",
            junc_len=104_000,
            local_a=50_000,
            local_b=54_000,
            alt_left_id="cand0__altL",
            alt_left_len=100_000 if alt_spans else 50_000,
            local_alt_left=50_000,
            alt_left_source=("DS_verkko", "vk_c1", 50_000),
            alt_right_id="cand0__altR",
            alt_right_len=100_000 if alt_spans else 50_000,
            local_alt_right=50_000 if alt_spans else 0,
            alt_right_source=("DS_verkko", "vk_c2", 50_000),
            pre_breaker_reason=pre_breaker,
        )

    def test_clean_chimera_passes_and_is_order_deterministic(self):
        spec = self._spec(alt_spans=True)
        alns: list[ReadAlignment] = []
        for i in range(6):
            st = "+" if i % 2 == 0 else "-"
            alns.append(ReadAlignment(f"lc_{i}", 15_000, 0, 15_000, st, "cand0__junc", 104_000, 28_000, 43_000, 14_950, 15_000, 0))
            alns.append(ReadAlignment(f"lc_{i}", 15_000, 0, 15_000, st, "cand0__altL", 100_000, 28_000, 43_000, 14_950, 15_000, 0))
        for i in range(6):
            st = "+" if i % 2 == 0 else "-"
            alns.append(ReadAlignment(f"rc_{i}", 15_000, 0, 15_000, st, "cand0__junc", 104_000, 62_000, 77_000, 14_950, 15_000, 0))
        for i in range(4):
            alns.append(ReadAlignment(f"la_{i}", 15_000, 0, 15_000, "+", "cand0__altL", 100_000, 42_000, 57_000, 14_950, 15_000, 60))
            alns.append(ReadAlignment(f"la_{i}", 15_000, 0, 8_000, "+", "cand0__junc", 104_000, 42_000, 50_000, 7_950, 8_000, 0))
        for i in range(4):
            alns.append(ReadAlignment(f"ra_{i}", 15_000, 0, 15_000, "-", "cand0__altR", 100_000, 43_000, 58_000, 14_950, 15_000, 60))
            alns.append(ReadAlignment(f"ra_{i}", 15_000, 0, 7_000, "-", "cand0__junc", 104_000, 54_000, 61_000, 6_950, 7_000, 0))

        m1 = score_junction_alignments(spec, alns, library_hashes=["a" * 64], library_presets=["map-hifi"])
        m2 = score_junction_alignments(spec, list(reversed(alns)), library_hashes=["a" * 64], library_presets=["map-hifi"])
        self.assertEqual(m1, m2)
        self.assertTrue(m1.powered)
        self.assertIsNone(m1.repeat_breaker_reason)
        self.assertEqual(m1.credible_spans, 0)
        self.assertEqual((m1.left_controls, m1.right_controls), (6, 6))
        self.assertEqual((m1.left_alternative, m1.right_alternative), (4, 4))

    def test_short_reads_are_unpowered_and_spanning_read_vetoes(self):
        spec = self._spec(alt_spans=True)
        short_alns = [
            ReadAlignment(f"s_{i}", 4_500, 0, 4_500, "+", "cand0__junc", 104_000, 33_000, 37_500, 4_490, 4_500, 0)
            for i in range(10)
        ] + [
            ReadAlignment(f"sr_{i}", 4_500, 0, 4_500, "+", "cand0__junc", 104_000, 67_000, 71_500, 4_490, 4_500, 0)
            for i in range(10)
        ]
        m_unpow = score_junction_alignments(spec, short_alns, library_hashes=["a" * 64], library_presets=["map-hifi"])
        self.assertFalse(m_unpow.powered)
        self.assertEqual((m_unpow.left_controls, m_unpow.right_controls), (0, 0))

        span_read = ReadAlignment("span_0", 15_000, 0, 15_000, "+", "cand0__junc", 104_000, 45_000, 60_000, 14_900, 15_000, 60)
        m_span = score_junction_alignments(spec, [span_read], library_hashes=["a" * 64], library_presets=["map-hifi"])
        self.assertEqual(m_span.credible_spans, 1)

    def test_repeat_circuit_breaker_layer1_and_layer2(self):
        cfg = AssayConfig()
        # Unique flanking shoulders pass cleanly
        unique_seq = _fast_dna(30_000, 901)
        l_comp, r_comp, x_ovl, reason = assess_flank_uniqueness(unique_seq, 14_000, 16_000, cfg)
        self.assertIsNone(reason)
        self.assertGreater(l_comp, 0.85)
        self.assertGreater(r_comp, 0.85)
        self.assertLess(x_ovl, 0.1)

        # Tandem satellite repeat monomer (234 bp repeated) trips Layer-1 low_complexity_repeat_flank
        monomer = _fast_dna(234, 902)
        sat_left = (monomer * 65)[:14_000]
        sat_seq = sat_left + unique_seq[14_000:]
        _, _, _, sat_reason = assess_flank_uniqueness(sat_seq, 14_000, 16_000, cfg)
        self.assertEqual(sat_reason, "low_complexity_repeat_flank")

        # Identical homologous repeat shoulders on both sides trip Layer-1 homologous_repeat_shoulders
        dup = _fast_dna(14_000, 903)
        hom_seq = dup + _fast_dna(2_000, 904) + dup
        _, _, hom_ovl, hom_reason = assess_flank_uniqueness(hom_seq, 14_000, 16_000, cfg)
        self.assertEqual(hom_reason, "homologous_repeat_shoulders")
        self.assertGreaterEqual(hom_ovl, 0.50)

        # Layer-1 tripped spec yields powered=False
        tripped = score_junction_alignments(
            self._spec(pre_breaker="low_complexity_repeat_flank"),
            [],
            library_hashes=["a" * 64],
            library_presets=["map-hifi"],
        )
        self.assertFalse(tripped.powered)
        self.assertEqual(tripped.repeat_breaker_reason, "low_complexity_repeat_flank")

        # Layer-2 excessive hit saturation trips powered=False even with valid controls
        spec = self._spec(alt_spans=True)
        alns = [
            ReadAlignment(f"lc_{i}", 15_000, 0, 15_000, "+", "cand0__junc", 104_000, 28_000, 43_000, 14_950, 15_000, 0)
            for i in range(6)
        ] + [
            ReadAlignment(f"rc_{i}", 15_000, 0, 15_000, "+", "cand0__junc", 104_000, 62_000, 77_000, 14_950, 15_000, 0)
            for i in range(6)
        ]
        saturated = score_junction_alignments(
            spec,
            alns,
            library_hashes=["a" * 64],
            library_presets=["map-hifi"],
            assay_config=AssayConfig(max_candidate_hits=10),
            total_hits_override=50,
        )
        self.assertFalse(saturated.powered)
        self.assertEqual(saturated.repeat_breaker_reason, "excessive_hit_saturation")

    def test_terminal_opposing_clipped_read_fallback(self):
        spec = self._spec(alt_spans=False)
        alns = [
            ReadAlignment(f"cl_{i}", 15_000, 0, 10_000, "+", "cand0__junc", 104_000, 40_000, 50_000, 9_950, 10_000, 60)
            for i in range(4)
        ] + [
            ReadAlignment(f"cr_{i}", 15_000, 0, 10_000, "-", "cand0__junc", 104_000, 54_000, 64_000, 9_950, 10_000, 60)
            for i in range(4)
        ]
        m = score_junction_alignments(spec, alns, library_hashes=["a" * 64], library_presets=["map-hifi"])
        self.assertEqual((m.left_alternative, m.right_alternative), (4, 4))

    def test_off_locus_te_fragments_are_filtered_without_tripping_saturation(self):
        from server.tools.lgz_core.q0_chimera_assay import parse_assay_paf

        spec = self._spec(alt_spans=True)
        with tempfile.TemporaryDirectory() as tmp:
            paf = Path(tmp) / "te_noise.paf"
            lines = []
            # 100 off-locus 20 kb reads with only a 1.5 kb BovB LINE hit in the middle (18.5 kb clipped)
            for i in range(100):
                lines.append(f"te_{i}\t20000\t9000\t10500\t+\tcand0__junc\t104000\t20000\t21500\t1480\t1500\t0")
            # 10 genuine full-length locus reads
            for i in range(10):
                lines.append(f"ok_{i}\t15000\t0\t15000\t+\tcand0__junc\t104000\t28000\t43000\t14950\t15000\t0")
            paf.write_text("\n".join(lines) + "\n", encoding="utf-8")

            alns, counts = parse_assay_paf(
                paf,
                {"cand0__junc"},
                max_hits_per_candidate=25,
                specs_by_target={"cand0__junc": spec},
                min_al=1_000,
                min_identity=0.90,
            )
            self.assertEqual(counts.get(0, 0), 10)
            self.assertEqual(len(alns), 10)

    def test_non_scoring_flank_ltr_hits_do_not_saturate_wide_bracket_controls(self):
        from server.tools.lgz_core.q0_chimera_assay import parse_assay_paf

        # 53 kb wide bracket (04_maize_LH244 ptg000019l geometry): min_capable_len = 55_000
        spec = TargetSpec(
            candidate_index=0,
            junc_id="cand0__junc",
            junc_len=153_000,
            local_a=50_000,
            local_b=103_000,
            alt_left_id="cand0__altL",
            alt_left_len=100_000,
            local_alt_left=50_000,
            alt_left_source="DS3:c1",
            alt_right_id="cand0__altR",
            alt_right_len=100_000,
            local_alt_right=50_000,
            alt_right_source="DS3:c2",
            ctrl_left_id="cand0__ctrlL",
            ctrl_left_len=150_000,
            local_ctrl_left=75_000,
            ctrl_right_id="cand0__ctrlR",
            ctrl_right_len=150_000,
            local_ctrl_right=75_000,
        )
        valid_targets = {
            spec.junc_id,
            spec.alt_left_id,
            spec.alt_right_id,
            spec.ctrl_left_id,
            spec.ctrl_right_id,
        }
        specs_by_target = {tid: spec for tid in valid_targets}
        with tempfile.TemporaryDirectory() as tmp:
            paf = Path(tmp) / "maize_ltr.paf"
            lines = []
            # 120 full-length 15 kb maize LTR reads hitting non-scoring flank regions
            # (far from local_alt, too short for ctrlL/ctrlR, off-junction on junc).
            for i in range(40):
                lines.append(f"ltr_altL_{i}\t15000\t0\t15000\t+\tcand0__altL\t100000\t5000\t20000\t14200\t15000\t0")
                lines.append(f"ltr_ctrlL_{i}\t15000\t0\t15000\t+\tcand0__ctrlL\t150000\t65000\t80000\t14200\t15000\t0")
                lines.append(f"ltr_junc_{i}\t15000\t0\t15000\t+\tcand0__junc\t153000\t5000\t20000\t14200\t15000\t0")
            # Genuine >=55 kb ultra-long ONT control reads appearing AFTER all LTR noise
            for i in range(3):
                lines.append(f"ul_ctrlL_{i}\t60000\t0\t60000\t+\tcand0__ctrlL\t150000\t45000\t105000\t54000\t60000\t60")
                lines.append(f"ul_ctrlR_{i}\t60000\t0\t60000\t+\tcand0__ctrlR\t150000\t45000\t105000\t54000\t60000\t60")
            # Genuine direct altL/altR reads
            for i in range(4):
                lines.append(f"altL_{i}\t15000\t0\t15000\t+\tcand0__altL\t100000\t42000\t57000\t14500\t15000\t60")
                lines.append(f"altR_{i}\t15000\t0\t15000\t+\tcand0__altR\t100000\t42000\t57000\t14500\t15000\t60")
            # Genuine wide-bracket shifted_span altR read (+20 kb away from local_alt_right=50k,
            # paired with a shorter junc hit so altR wins by >=500 bp — 06 ptg000031l regression!)
            lines.append("shift_altR_0\t20000\t0\t20000\t+\tcand0__altR\t100000\t65000\t85000\t18500\t20000\t60")
            lines.append("shift_altR_0\t20000\t0\t10000\t+\tcand0__junc\t153000\t118000\t128000\t9200\t10000\t60")
            # Equal-score off-locus LTR read hitting both junc and altL far from breakpoint (no +500 advantage)
            lines.append("ltr_tie_0\t15000\t0\t15000\t+\tcand0__altL\t100000\t10000\t25000\t14200\t15000\t0")
            lines.append("ltr_tie_0\t15000\t0\t15000\t+\tcand0__junc\t153000\t10000\t25000\t14200\t15000\t0")
            paf.write_text("\n".join(lines) + "\n", encoding="utf-8")

            alns, counts = parse_assay_paf(
                paf,
                valid_targets,
                max_hits_per_candidate=25,
                specs_by_target=specs_by_target,
                min_al=1_000,
                min_identity=0.80,
                is_ont=True,
            )
            self.assertEqual(counts.get(0, 0), 16)
            self.assertEqual(len(alns), 16)
            m = score_junction_alignments(
                spec,
                alns,
                library_hashes=["o" * 64],
                library_presets=["map-ont"],
                total_hits_override=counts.get(0, 0),
            )
            self.assertIsNone(m.repeat_breaker_reason)
            self.assertEqual((m.left_controls, m.right_controls), (3, 3))
            self.assertEqual((m.left_alternative, m.right_alternative), (4, 5))

    def test_merge_hifi_and_ont_metrics_combines_alt_controls_and_preserves_spans(self):
        from server.tools.lgz_core.q0_chimera_assay import AssayMetrics, _merge_hifi_and_ont_metrics

        cfg = AssayConfig()
        hifi = AssayMetrics(
            libraries=("h" * 64,),
            evidence_sha256="1" * 64,
            powered=False,
            credible_spans=0,
            left_controls=0,
            right_controls=0,
            left_alternative=35,
            right_alternative=28,
        )
        ont = AssayMetrics(
            libraries=("o" * 64,),
            evidence_sha256="2" * 64,
            powered=False,
            credible_spans=0,
            left_controls=3,
            right_controls=2,
            left_alternative=1,
            right_alternative=0,
        )
        merged = _merge_hifi_and_ont_metrics(hifi, ont, bracket_bp=53_073, cfg=cfg)
        self.assertTrue(merged.powered)
        self.assertEqual((merged.left_controls, merged.right_controls), (3, 2))
        self.assertEqual((merged.left_alternative, merged.right_alternative), (35, 28))
        self.assertEqual(merged.credible_spans, 0)
        self.assertEqual(merged.libraries, ("h" * 64, "o" * 64))

        # Any ONT span read must be preserved and prevent ultra-wide powering
        ont_span = AssayMetrics(
            libraries=("o" * 64,),
            evidence_sha256="3" * 64,
            powered=False,
            credible_spans=1,
            left_controls=3,
            right_controls=2,
            left_alternative=0,
            right_alternative=0,
        )
        merged_span = _merge_hifi_and_ont_metrics(hifi, ont_span, bracket_bp=53_073, cfg=cfg)
        self.assertEqual(merged_span.credible_spans, 1)
        self.assertFalse(merged_span.powered)

    def test_wide_bracket_outward_control_centers_away_from_breakpoint_and_ont_control_clip(self):
        from server.tools.lgz_core.q0_chimera_assay import (
            CandidateJunction,
            _find_nonhomologous_outward_cis_controls,
            _find_outward_cis_control,
            score_junction_alignments,
        )

        # Wide 53 kb bracket on a 600 kb contig: centered outward control should land at
        # offset=75_000 (local_mid=75_000 inside the 150 kb window), NOT 25_000 in the
        # chimera breakpoint shadow.
        rng = random.Random(1234)
        seq = "".join(rng.choices("ACGT", k=600_000))
        cand = CandidateJunction(
            dataset="DS1_hifiasm",
            contig="ptg_wide",
            contig_length=len(seq),
            left_target="chr4",
            left_strand="+",
            left_edge=250_000,
            left_ref_edge=16_980_000,
            left_arm_bp=250_000,
            right_target="chr6",
            right_strand="-",
            right_edge=303_073,
            right_ref_edge=37_570_000,
            right_arm_bp=len(seq) - 303_073,
            primary_identity=0.99,
            kind="wide_bracket_translocation",
        )
        cfg = AssayConfig()
        seqs = {("DS1_hifiasm", "ptg_wide"): seq}
        found_l = _find_outward_cis_control(
            cand, "left", arm_bound=0, cfg=cfg, sequences=seqs, fasta_paths={}, fai_paths=None, fai_cache={}
        )
        found_r = _find_outward_cis_control(
            cand, "right", arm_bound=len(seq), cfg=cfg, sequences=seqs, fasta_paths={}, fai_paths=None, fai_cache={}
        )
        assert found_l is not None and found_r is not None
        w_l, mid_l = found_l
        w_r, mid_r = found_r
        self.assertEqual(len(w_l), 150_000)
        self.assertEqual(mid_l, 75_000)
        self.assertEqual(len(w_r), 150_000)
        self.assertEqual(mid_r, 75_000)

        # Paired non-homologous outward control rescue (triggered by homologous_repeat_shoulders)
        # must also prefer centered (75k, 75k) over uncentered (25k, 25k) in the breakpoint shadow.
        paired = _find_nonhomologous_outward_cis_controls(
            cand, left_bound=0, right_bound=len(seq), cfg=cfg, sequences=seqs, fasta_paths={}, fai_paths=None, fai_cache={}
        )
        assert paired is not None
        self.assertEqual((paired[0][1], paired[1][1]), (75_000, 75_000))

        # Short arm fallback (< half_win) must still locate an outward control without failing.
        short_cand = CandidateJunction(
            dataset="DS1_hifiasm",
            contig="ptg_short",
            contig_length=140_000,
            left_target="chr4",
            left_strand="+",
            left_edge=40_000,
            left_ref_edge=100_000,
            left_arm_bp=40_000,
            right_target="chr6",
            right_strand="-",
            right_edge=93_073,
            right_ref_edge=200_000,
            right_arm_bp=140_000 - 93_073,
            primary_identity=0.99,
            kind="wide_bracket_translocation",
        )
        found_short = _find_outward_cis_control(
            short_cand,
            "left",
            arm_bound=0,
            cfg=cfg,
            sequences={("DS1_hifiasm", "ptg_short"): seq[:140_000]},
            fasta_paths={},
            fai_paths=None,
            fai_cache={},
        )
        assert found_short is not None
        self.assertEqual(found_short[1], 15_000)

        # ONT outward control reads with ~21% distant-end clip (<= max_span_clip_fraction=0.25,
        # > max_clip_fraction=0.15) must count for ONT controls while HiFi stays strict at 0.15.
        spec = TargetSpec(
            candidate_index=0,
            junc_id="cand0__junc",
            junc_len=209_219,
            local_a=78_073,
            local_b=131_146,
            alt_left_id="cand0__altL",
            alt_left_len=70_000,
            local_alt_left=35_000,
            alt_left_source=None,
            alt_right_id="cand0__altR",
            alt_right_len=70_000,
            local_alt_right=35_000,
            alt_right_source=None,
            left_shoulder_complexity=0.8,
            right_shoulder_complexity=0.8,
            cross_shoulder_overlap=0.0,
            pre_breaker_reason=None,
            ctrl_left_id="cand0__ctrlL",
            ctrl_left_len=150_000,
            local_ctrl_left=75_000,
            ctrl_right_id="cand0__ctrlR",
            ctrl_right_len=150_000,
            local_ctrl_right=75_000,
        )
        ont_alns = [
            # 3 zero-clip left controls (>=55k)
            *[
                ReadAlignment(
                    read_id=f"ont_l{i}", qlen=68_000, qs=20, qe=67_980, strand="+",
                    target_id="cand0__ctrlL", tlen=150_000, ts=40_000, te=108_000,
                    nm=60_000, al=68_000, mq=60, library_idx=0,
                )
                for i in range(3)
            ],
            # 3 right controls with 21% distant clip (qs=16800 on 80kb read, aligned 63.2kb across mid=75k)
            *[
                ReadAlignment(
                    read_id=f"ont_r{i}", qlen=80_000, qs=16_800, qe=79_990, strand="+",
                    target_id="cand0__ctrlR", tlen=150_000, ts=38_000, te=101_200,
                    nm=56_000, al=63_200, mq=60, library_idx=0,
                )
                for i in range(3)
            ],
            # 5 left + 5 right alternative reads
            *[
                ReadAlignment(
                    read_id=f"alt_l{i}", qlen=30_000, qs=10, qe=29_990, strand="+",
                    target_id="cand0__altL", tlen=70_000, ts=20_000, te=50_000,
                    nm=26_000, al=30_000, mq=60, library_idx=0,
                )
                for i in range(5)
            ],
            *[
                ReadAlignment(
                    read_id=f"alt_r{i}", qlen=30_000, qs=10, qe=29_990, strand="+",
                    target_id="cand0__altR", tlen=70_000, ts=20_000, te=50_000,
                    nm=26_000, al=30_000, mq=60, library_idx=0,
                )
                for i in range(5)
            ],
        ]
        m_ont = score_junction_alignments(
            spec, ont_alns, library_hashes=["o" * 64], library_presets=["map-ont"]
        )
        self.assertEqual((m_ont.left_controls, m_ont.right_controls), (3, 3))
        self.assertTrue(m_ont.powered)

        # Under HiFi preset, 21% clip must still be rejected (> max_clip_fraction=0.15)
        hifi_ctrl_r = [
            ReadAlignment(
                read_id="hifi_r0", qlen=80_000, qs=16_800, qe=79_990, strand="+",
                target_id="cand0__ctrlR", tlen=150_000, ts=38_000, te=101_200,
                nm=62_000, al=63_200, mq=60, library_idx=0,
            )
        ]
        m_hifi = score_junction_alignments(
            spec, hifi_ctrl_r, library_hashes=["h" * 64], library_presets=["map-hifi"]
        )
        self.assertEqual(m_hifi.right_controls, 0)


class Section5StreamingAndScalingTests(unittest.TestCase):
    def test_bgzf_header_detection_and_memory_aware_k_scaling(self):
        # Standard RFC 1952 BGZF header (FEXTRA=0x04, XLEN=6, SI1='B', SI2='C', SLEN=2, BSIZE=0x001b)
        bgzf_hdr = b"\x1f\x8b\x08\x04\x00\x00\x00\x00\x00\xff\x06\x00BC\x02\x00\x1b\x00extra"
        self.assertTrue(is_bgzf_header(bgzf_hdr))

        # Plain gzip (FNAME=0x08, no FEXTRA)
        plain_gz = b"\x1f\x8b\x08\x08\x00\x00\x00\x00\x00\x03reads.fq\x00"
        self.assertFalse(is_bgzf_header(plain_gz))

        # Gzip with FEXTRA but non-BC subfield
        other_extra = b"\x1f\x8b\x08\x04\x00\x00\x00\x00\x00\xff\x06\x00XY\x02\x00\x1b\x00"
        self.assertFalse(is_bgzf_header(other_extra))

        # Raw FASTA
        self.assertFalse(is_bgzf_header(b">read1\nACGTACGTACGTACGT\n"))

        # Memory-aware minimap2 -K scaling
        self.assertEqual(choose_minimap2_batch_size(None), "500M")
        self.assertEqual(choose_minimap2_batch_size(8), "500M")
        self.assertEqual(choose_minimap2_batch_size(15.9), "500M")
        self.assertEqual(choose_minimap2_batch_size(16), "1G")
        self.assertEqual(choose_minimap2_batch_size(47.5), "1G")
        self.assertEqual(choose_minimap2_batch_size(48), "2G")
        self.assertEqual(choose_minimap2_batch_size(256), "2G")

    def test_decompressor_plan_and_thread_partitioning(self):
        from unittest import mock

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_bin = root / "bin"
            fake_bin.mkdir()
            for name in ("bgzip", "rapidgzip", "igzip", "pigz", "gzip", "samtools"):
                p = fake_bin / name
                p.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
                p.chmod(0o755)

            bgzf_hdr = b"\x1f\x8b\x08\x04\x00\x00\x00\x00\x00\xff\x06\x00BC\x02\x00\x1b\x00"
            plain_gz = b"\x1f\x8b\x08\x08\x00\x00\x00\x00\x00\x03reads.fq\x00"

            def fake_which_factory(present: set[str]):
                return lambda cmd: str(fake_bin / cmd) if cmd in present else None

            # BGZF prefers bgzip -@ N on seekable file path and splits threads cleanly
            with mock.patch("shutil.which", side_effect=fake_which_factory({"bgzip", "rapidgzip", "pigz", "gzip"})):
                mode, cmd, uses_file, mm2_t = plan_decompressor_and_threads(root / "r.fq.gz", bgzf_hdr, threads=30)
                self.assertEqual(mode, "bgzip")
                self.assertTrue(uses_file)
                assert cmd is not None
                decomp_t = int(cmd[cmd.index("-@") + 1])
                self.assertEqual(decomp_t, 10)
                self.assertEqual(decomp_t + mm2_t, 30)

            # Plain gzip prefers rapidgzip -P N when available, else igzip, else pigz
            with mock.patch("shutil.which", side_effect=fake_which_factory({"rapidgzip", "igzip", "pigz", "gzip"})):
                mode, cmd, uses_file, mm2_t = plan_decompressor_and_threads(root / "r.fq.gz", plain_gz, threads=24)
                self.assertEqual(mode, "rapidgzip")
                self.assertTrue(uses_file)
                assert cmd is not None
                decomp_t = int(cmd[cmd.index("-P") + 1])
                self.assertEqual(decomp_t + mm2_t, 24)

            with mock.patch("shutil.which", side_effect=fake_which_factory({"igzip", "pigz", "gzip"})):
                mode, _, uses_file, mm2_t = plan_decompressor_and_threads(root / "r.fq.gz", plain_gz, threads=16)
                self.assertEqual(mode, "igzip")
                self.assertFalse(uses_file)
                self.assertEqual(mm2_t, 15)

            # BAM uses samtools fasta -@ N scaling up to 16 (no hardcoded cap of 4)
            with mock.patch("shutil.which", side_effect=fake_which_factory({"samtools"})):
                mode, cmd, uses_file, mm2_t = plan_decompressor_and_threads(root / "r.bam", b"\x1f\x8b", threads=36)
                self.assertEqual(mode, "samtools")
                self.assertFalse(uses_file)
                assert cmd is not None
                decomp_t = int(cmd[cmd.index("-@") + 1])
                self.assertEqual(decomp_t, 12)
                self.assertEqual(decomp_t + mm2_t, 36)

    def test_async_stream_error_propagation_and_multichunk_sha256(self):
        from server.tools.lgz_core.q0_sources import Q0EvidenceError

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = root / "target.fa"
            seq = _fast_dna(20_000, 555)
            write_fasta(target, [("t1", seq)])

            # Multi-chunk uncompressed & gzipped streaming with small 4 KiB chunks to exercise bounded queues
            reads_fa = _sample_reads({"t1": seq}, [("t1", i * 500, i * 500 + 4_000, "+") for i in range(20)], root / "r.fa")
            reads_gz = _sample_reads({"t1": seq}, [("t1", i * 500, i * 500 + 4_000, "+") for i in range(20)], root / "r.fa.gz", gzip_output=True)

            sha_raw = stream_hash_and_align_library(
                reads_fa, target, root / "raw.paf", preset="map-hifi", threads=2, memory_gb=32, chunk_bytes=4096, queue_chunks=2
            )
            self.assertEqual(sha_raw, sha256_file(reads_fa))

            sha_gz = stream_hash_and_align_library(
                reads_gz, target, root / "gz.paf", preset="map-hifi", threads=2, memory_gb=64, chunk_bytes=4096, queue_chunks=2
            )
            self.assertEqual(sha_gz, sha256_file(reads_gz))

            # Corrupt gzip file must raise Q0EvidenceError cleanly without hanging
            bad_gz = root / "corrupt.fa.gz"
            bad_gz.write_bytes(b"\x1f\x8b\x08\x00" + b"\xff" * 2048)
            with self.assertRaises(Q0EvidenceError):
                stream_hash_and_align_library(
                    bad_gz, target, root / "bad.paf", preset="map-hifi", threads=2, chunk_bytes=512, queue_chunks=2
                )

    def test_send_sentinel_never_drops_chunks_under_backpressure(self):
        import queue as pyqueue
        import threading
        import time
        from server.tools.lgz_core.q0_chimera_assay import _send_sentinel

        q: pyqueue.Queue[bytes | None] = pyqueue.Queue(maxsize=2)
        abort = threading.Event()
        received: list[bytes] = []

        def slow_consumer() -> None:
            while True:
                time.sleep(0.12)  # slower than _send_sentinel's 0.05s poll timeout!
                item = q.get()
                if item is None:
                    break
                received.append(item)

        t = threading.Thread(target=slow_consumer)
        t.start()
        expected = [b"chunk0", b"chunk1", b"chunk2", b"chunk3"]
        for c in expected:
            q.put(c)
        _send_sentinel(q, abort)
        t.join(timeout=5.0)
        self.assertFalse(t.is_alive())
        self.assertEqual(received, expected)


class EndToEndMinimap2AndCLITests(unittest.TestCase):
    """Real minimap2 + single-pass streaming + lgz_prepare_inputs default auto-HiFi tests."""

    def _build_two_chr_workspace(
        self,
        directory: str,
        *,
        chr_len: int,
        overlap_bp: int = 2_000,
        satellite_left_shoulder: bool = False,
    ) -> tuple[Path, dict[str, str], dict[str, str]]:
        """Create a complete workspace with a cross-chr chimera in DS1_hifiasm and 2 opposing assemblers.

        Geometry:
          chr1[0 : half]               matches fusion[0 : half] on '+' (left_edge = half, left_ref_edge = half)
          reverse_complement(chr2[0 : half]) matches fusion[half - overlap_bp : 2*half - overlap_bp] on '-'
                                       (right_edge = half - overlap_bp, right_ref_edge = half)
        """
        half = chr_len // 2
        chr1_seq = _fast_dna(chr_len, 101)
        chr2_seq = _fast_dna(chr_len, 202)

        if satellite_left_shoulder:
            monomer = _fast_dna(234, 777)
            sat = (monomer * 80)[:15_000]
            chr1_seq = chr1_seq[: half - overlap_bp - 15_000] + sat + chr1_seq[half - overlap_bp :]

        if overlap_bp > 0:
            shared = _fast_dna(overlap_bp, 303)
            chr1_seq = chr1_seq[: half - overlap_bp] + shared + chr1_seq[half:]
            chr2_seq = chr2_seq[: half - overlap_bp] + reverse_complement(shared) + chr2_seq[half:]

        left_arm = chr1_seq[:half]
        right_tail = reverse_complement(chr2_seq[: half - overlap_bp])
        fusion_seq = left_arm + right_tail
        left_edge = half
        right_edge = half - overlap_bp

        f = EvidenceFixture({"chr1": len(chr1_seq), "chr2": len(chr2_seq)})
        f.references = {"chr1": chr1_seq, "chr2": chr2_seq}

        # DS1_hifiasm: fusion contig + remaining halves of chr1 and chr2
        p_fus = f.source("ptg000001l", fusion_seq, "DS1_hifiasm")
        f.ref(p_fus, (0, left_edge), (0, half), chromosome="chr1", strand="+")
        f.ref(p_fus, (right_edge, len(fusion_seq)), (0, half), chromosome="chr2", strand="-")

        p_c1_rest = f.source("ptg000002l", chr1_seq[half:], "DS1_hifiasm")
        f.ref(p_c1_rest, (0, len(chr1_seq) - half), (half, len(chr1_seq)), chromosome="chr1", strand="+")
        p_c2_rest = f.source("ptg000003l", chr2_seq[half:], "DS1_hifiasm")
        f.ref(p_c2_rest, (0, len(chr2_seq) - half), (half, len(chr2_seq)), chromosome="chr2", strand="+")

        # DS2_verkko and DS3_flye: separate unbroken contigs spanning across `half` (3 contigs per chr)
        for ds, prefix in (("DS2_verkko", "vk"), ("DS3_flye", "fl")):
            for chrom, seq in (("chr1", chr1_seq), ("chr2", chr2_seq)):
                b1 = len(seq) // 5
                b2 = (4 * len(seq)) // 5
                s0 = f.source(f"{prefix}_{chrom}_0", seq[:b1], ds)
                s1 = f.source(f"{prefix}_{chrom}_1", seq[b1:b2], ds)
                s2 = f.source(f"{prefix}_{chrom}_2", seq[b2:], ds)
                f.ref(s0, (0, b1), (0, b1), chromosome=chrom, strand="+")
                f.ref(s1, (0, b2 - b1), (b1, b2), chromosome=chrom, strand="+")
                f.ref(s2, (0, len(seq) - b2), (b2, len(seq)), chromosome=chrom, strand="+")

        root = complete_workspace(f, Path(directory), unassign={p_fus})
        write_fasta(root / "data/reference/ref.fa", [("chr1", chr1_seq), ("chr2", chr2_seq)])
        _write_fai(root / "data/reference/ref.fa")
        for ds in ("DS1_hifiasm", "DS2_verkko", "DS3_flye"):
            _write_fai(root / f"data/datasets/{ds}.fa")
        (root / "metadata/reference_chr_locator.tsv").write_text(
            "reference_chr_name\tfasta_relpath\nchr1\tdata/reference/ref.fa\nchr2\tdata/reference/ref.fa\n",
            encoding="utf-8",
        )
        (root / "metadata/source_seq_n_regions.tsv").write_text(
            "dataset_name\tseq_name\tstart_bp\tend_bp\tlength_bp\n",
            encoding="utf-8",
        )
        return root, {"chr1": chr1_seq, "chr2": chr2_seq}, {"fusion": fusion_seq}

    def _true_misjoin_intervals(self, half: int, overlap_bp: int = 2_000, n: int = 8) -> list[tuple[str, int, int, str]]:
        intervals: list[tuple[str, int, int, str]] = []
        for i in range(n):
            off = i * 400
            st = "+" if i % 2 == 0 else "-"
            # Left controls on chr1 near half - 15_000
            intervals.append(("chr1", half - 22_000 + off, half - 7_000 + off, st))
            # Right controls on chr2 near half - overlap_bp - 15_000 (which maps to fusion[half + 15_000] on '-')
            intervals.append(("chr2", half - overlap_bp - 22_000 + off, half - overlap_bp - 7_000 + off, st))
            # Left alternative reads spanning across chr1:half
            intervals.append(("chr1", half - 8_000 + off, half + 7_000 + off, st))
            # Right alternative reads spanning across chr2:half
            intervals.append(("chr2", half - 8_000 + off, half + 7_000 + off, st))
        return intervals

    def test_single_pass_gzip_stream_hash_and_real_minimap2_verdicts(self):
        with tempfile.TemporaryDirectory() as tmp:
            root, true_chrs, extra = self._build_two_chr_workspace(tmp, chr_len=300_000, overlap_bp=2_000)
            half = 150_000

            self.assertEqual(
                extract_fasta_slice(root / "data/datasets/DS1_hifiasm.fa", "ptg000001l", 148_000, 152_000),
                extra["fusion"][148_000:152_000],
            )

            # Gzipped HiFi reads test single-pass SHA-256 + pigz/gzip decompression -> minimap2
            reads_gz = _sample_reads(
                true_chrs,
                self._true_misjoin_intervals(half, overlap_bp=2_000, n=8),
                Path(tmp) / "HiFi_misjoin.fa.gz",
                gzip_output=True,
            )
            expected_gz_sha = sha256_file(reads_gz)

            # Verify stream_hash_and_align_library produces exact file SHA-256 on gzipped input
            direct_target = Path(tmp) / "direct_target.fa"
            write_fasta(direct_target, [("chr1_win", true_chrs["chr1"][100_000:200_000])])
            streamed_sha = stream_hash_and_align_library(
                reads_gz,
                direct_target,
                Path(tmp) / "direct.paf",
                preset="map-hifi",
                threads=2,
            )
            self.assertEqual(streamed_sha, expected_gz_sha)

            small_chim = ChimeraConfig(
                min_arm_bp=100_000,
                min_subblock_bp=50_000,
                witness_ref_tol_bp=50_000,
                min_witness_arm_bp=20_000,
                shared_ref_tol_bp=50_000,
                min_shared_arm_bp=20_000,
            )
            cert, report = generate_q0_breakpoints_certificate(
                root,
                [reads_gz],
                preset="map-hifi",
                threads=2,
                work_dir=Path(tmp) / "work_misjoin",
                chimera_config=small_chim,
            )
            assert cert is not None
            self.assertEqual(cert["schema"], SCHEMA)
            self.assertEqual(len(cert["junctions"]), 1)
            j = cert["junctions"][0]
            self.assertEqual(j["assay"]["libraries"], [expected_gz_sha])
            self.assertFalse(j["shared_junction"])
            self.assertEqual(j["assay"]["credible_spans"], 0)
            self.assertTrue(j["assay"]["powered"])
            self.assertGreaterEqual(j["assay"]["left_controls"], 5)
            self.assertGreaterEqual(j["assay"]["right_controls"], 5)
            self.assertGreaterEqual(j["assay"]["left_alternative"], 3)
            self.assertGreaterEqual(j["assay"]["right_alternative"], 3)
            self.assertEqual(report["admitted_contigs"], {"DS1_hifiasm:ptg000001l": [[148_000, 150_000]]})

            # True biological translocation reads spanning fusion[148_000, 150_000] -> protected!
            trans_intervals = [
                ("fusion", 128_000 + i * 300, 143_000 + i * 300, "+") for i in range(8)
            ] + [
                ("fusion", 158_000 + i * 300, 173_000 + i * 300, "-") for i in range(8)
            ] + [
                ("fusion", 141_000 + i * 300, 156_000 + i * 300, "+" if i % 2 == 0 else "-") for i in range(8)
            ]
            reads_trans = _sample_reads(extra, trans_intervals, Path(tmp) / "HiFi_translocation.fa")
            cert_t, report_t = generate_q0_breakpoints_certificate(
                root,
                [reads_trans],
                preset="map-hifi",
                threads=2,
                work_dir=Path(tmp) / "work_trans",
                chimera_config=small_chim,
            )
            assert cert_t is not None
            self.assertGreater(cert_t["junctions"][0]["assay"]["credible_spans"], 0)
            self.assertEqual(report_t["admitted_contigs"], {})
            self.assertEqual(report_t["review_diagnostics"][0]["status"], "protected")

            # Repeat circuit breaker end-to-end on tandem satellite flank -> abstains (powered=False, protected)
            sat_root, _, _ = self._build_two_chr_workspace(
                str(Path(tmp) / "sat_ws"), chr_len=300_000, overlap_bp=2_000, satellite_left_shoulder=True
            )
            cert_s, report_s = generate_q0_breakpoints_certificate(
                sat_root,
                [reads_gz],
                preset="map-hifi",
                threads=2,
                work_dir=Path(tmp) / "work_sat",
                chimera_config=small_chim,
            )
            assert cert_s is not None
            self.assertFalse(cert_s["junctions"][0]["assay"]["powered"])
            self.assertEqual(report_s["admitted_contigs"], {})
            self.assertEqual(report_s["assessments"][0]["assay"]["repeat_breaker_reason"], "low_complexity_repeat_flank")

    def test_parallel_multilibrary_assay_is_bit_identical_to_serial(self):
        with tempfile.TemporaryDirectory() as tmp:
            root, true_chrs, _ = self._build_two_chr_workspace(tmp, chr_len=300_000, overlap_bp=2_000)
            half = 150_000
            all_ivs = self._true_misjoin_intervals(half, overlap_bp=2_000, n=9)
            # Partition across 3 separate libraries (mix of gzipped and uncompressed)
            lib0 = _sample_reads(true_chrs, all_ivs[0::3], Path(tmp) / "HiFi_lib0.fa.gz", gzip_output=True)
            lib1 = _sample_reads(true_chrs, all_ivs[1::3], Path(tmp) / "HiFi_lib1.fa", gzip_output=False)
            lib2 = _sample_reads(true_chrs, all_ivs[2::3], Path(tmp) / "HiFi_lib2.fa.gz", gzip_output=True)
            libs = [lib0, lib1, lib2]
            expected_hashes = [sha256_file(p) for p in libs]

            small_chim = ChimeraConfig(
                min_arm_bp=100_000,
                min_subblock_bp=50_000,
                witness_ref_tol_bp=50_000,
                min_witness_arm_bp=20_000,
                shared_ref_tol_bp=50_000,
                min_shared_arm_bp=20_000,
            )
            cert_serial, report_serial = generate_q0_breakpoints_certificate(
                root,
                libs,
                preset="map-hifi",
                threads=1,
                memory_gb=16,
                work_dir=Path(tmp) / "work_serial",
                chimera_config=small_chim,
                assay_config=AssayConfig(stream_chunk_bytes=4096, stream_queue_chunks=2),
            )
            cert_parallel, report_parallel = generate_q0_breakpoints_certificate(
                root,
                libs,
                preset="map-hifi",
                threads=6,
                memory_gb=96,
                work_dir=Path(tmp) / "work_parallel",
                chimera_config=small_chim,
                assay_config=AssayConfig(stream_chunk_bytes=4096, stream_queue_chunks=2),
            )
            assert cert_serial is not None and cert_parallel is not None
            self.assertEqual(cert_serial, cert_parallel)
            self.assertEqual(cert_parallel["junctions"][0]["assay"]["libraries"], expected_hashes)
            self.assertEqual(
                report_serial["assessments"][0]["assay"]["evidence_sha256"],
                report_parallel["assessments"][0]["assay"]["evidence_sha256"],
            )
            self.assertEqual(report_parallel["admitted_contigs"], {"DS1_hifiasm:ptg000001l": [[148_000, 150_000]]})

    def test_zero_overhead_short_circuit_never_touches_hifi_when_no_candidates(self):
        with tempfile.TemporaryDirectory() as tmp:
            # Build 300 kb workspace (below default 1 Mb arm threshold -> 0 candidates)
            root, _, _ = self._build_two_chr_workspace(tmp, chr_len=300_000, overlap_bp=2_000)
            missing_hifi = Path(tmp) / "does_not_exist_hifi.fq.gz"
            cert, report = generate_q0_breakpoints_certificate(
                root,
                [missing_hifi],
                preset="map-hifi",
                threads=1,
                short_circuit_no_opposing=True,
            )
            self.assertIsNone(cert)
            self.assertTrue(report["short_circuited"])
            self.assertEqual(report["proposed_count"], 0)

    def test_default_auto_enable_via_refinement_config_and_idempotent_resume(self):
        """Fresh workspace with .runtime/refinement/config.json auto-runs HiFi assay by default."""
        with tempfile.TemporaryDirectory() as tmp:
            chr_len = 2_200_000
            half = chr_len // 2
            root, true_chrs, _ = self._build_two_chr_workspace(tmp, chr_len=chr_len, overlap_bp=2_000)

            reads_gz = _sample_reads(
                true_chrs,
                self._true_misjoin_intervals(half, overlap_bp=2_000, n=8),
                Path(tmp) / "HiFi_reads.fa.gz",
                gzip_output=True,
            )
            # Configure .runtime/refinement/config.json (as written by prepare.sh --hifi)
            cfg_path = root / ".runtime" / "refinement" / "config.json"
            cfg_path.parent.mkdir(parents=True)
            cfg_path.write_text(
                json.dumps(
                    {
                        "schema": "cgat.refinement-config",
                        "schema_version": 1,
                        "groups": {"hifi": [str(reads_gz)], "ont": ["/nonexistent/ont.fq.gz"]},
                    }
                ),
                encoding="utf-8",
            )

            # Default run (NO extra CLI flags!) auto-discovers HiFi from config.json and cuts the chimera
            res = subprocess.run(
                [sys.executable, "-B", str(TOOL), "--server-dir", str(root), "--threads", "2"],
                check=True,
                capture_output=True,
                text=True,
            )
            self.assertIn("auto HiFi chimera assay: proposed=1 admitted_contigs=1", res.stdout)

            freeze = validate_prepared_q0(root)
            row = next(
                r
                for r in freeze["sources"]
                if r["source"]["dataset"] == "DS1_hifiasm" and r["source"]["contig"] == "ptg000001l"
            )
            self.assertEqual(row["forbidden_edges"], [[half - 2_000, half]])

            sel = json.loads((root / SELECTION).read_text(encoding="utf-8"))
            self.assertEqual(sel["construction"]["searches"]["chr1"]["dataset"], "DS1_hifiasm")
            self.assertEqual(sel["construction"]["searches"]["chr2"]["dataset"], "DS1_hifiasm")
            self.assertEqual(sel["construction"]["breakpoint_reviews"][0]["status"], "certified_misjoin")

            # Idempotent resume preserves validated frozen Q0 byte-identically
            before_freeze = (root / FREEZE).read_bytes()
            resume = subprocess.run(
                [sys.executable, "-B", str(TOOL), "--server-dir", str(root), "--threads", "2"],
                check=True,
                capture_output=True,
                text=True,
            )
            self.assertIn("Preserved validated frozen Q0", resume.stdout)
            self.assertEqual((root / FREEZE).read_bytes(), before_freeze)

    def test_opt_out_immutability_fail_closed_and_explicit_precedence(self):
        with tempfile.TemporaryDirectory() as tmp:
            chr_len = 2_200_000
            half = chr_len // 2
            root, true_chrs, _ = self._build_two_chr_workspace(tmp, chr_len=chr_len, overlap_bp=2_000)
            reads_gz = _sample_reads(
                true_chrs,
                self._true_misjoin_intervals(half, overlap_bp=2_000, n=8),
                Path(tmp) / "HiFi_reads.fa.gz",
                gzip_output=True,
            )

            # 1. --no-auto-q0-breakpoints disables auto assay even when --hifi is passed
            res_optout = subprocess.run(
                [
                    sys.executable, "-B", str(TOOL),
                    "--server-dir", str(root),
                    "--threads", "2",
                    "--hifi", str(reads_gz),
                    "--no-auto-q0-breakpoints",
                ],
                check=True,
                capture_output=True,
                text=True,
            )
            self.assertNotIn("auto HiFi chimera assay", res_optout.stdout)
            sel = json.loads((root / SELECTION).read_text(encoding="utf-8"))
            self.assertIsNone(sel["construction"]["certificate"])
            before_freeze = (root / FREEZE).read_bytes()
            before_q0 = (root / "grt/q/q0.fa").read_bytes()

            # 2. Published-workspace immutability: later appending --hifi NEVER runs auto-assay or alters Q0!
            res_append = subprocess.run(
                [
                    sys.executable, "-B", str(TOOL),
                    "--server-dir", str(root),
                    "--threads", "2",
                    "--hifi", str(reads_gz),
                ],
                check=True,
                capture_output=True,
                text=True,
            )
            self.assertNotIn("auto HiFi chimera assay", res_append.stdout)
            self.assertEqual((root / FREEZE).read_bytes(), before_freeze)
            self.assertEqual((root / "grt/q/q0.fa").read_bytes(), before_q0)

            # 3. Fail-closed on environment issue (missing minimap2) in automatic mode on fresh workspace
            root2, _, _ = self._build_two_chr_workspace(str(Path(tmp) / "ws_failclosed"), chr_len=chr_len, overlap_bp=2_000)
            res_fc = subprocess.run(
                [
                    sys.executable, "-B", str(TOOL),
                    "--server-dir", str(root2),
                    "--threads", "2",
                    "--hifi", str(reads_gz),
                    "--minimap2", "/no/such/minimap2",
                ],
                check=True,
                capture_output=True,
                text=True,
            )
            self.assertIn("auto HiFi chimera assay skipped", res_fc.stdout)
            sel2 = json.loads((root2 / SELECTION).read_text(encoding="utf-8"))
            self.assertIsNone(sel2["construction"]["certificate"])

            # 4. Explicit --q0-breakpoints takes strict fail-fast precedence over --hifi
            root3, _, _ = self._build_two_chr_workspace(str(Path(tmp) / "ws_precedence"), chr_len=chr_len, overlap_bp=2_000)
            bad_cert = Path(tmp) / "bad_cert.json"
            bad_cert.write_text(json.dumps({"schema": "wrong_schema", "reference_sha256": "0" * 64, "junctions": []}), encoding="utf-8")
            res_prec = subprocess.run(
                [
                    sys.executable, "-B", str(TOOL),
                    "--server-dir", str(root3),
                    "--threads", "2",
                    "--hifi", str(reads_gz),
                    "--q0-breakpoints", str(bad_cert),
                ],
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(res_prec.returncode, 0)

    def test_intrachromosomal_misjoin_vs_real_inversion_and_unpowered_end_to_end(self):
        """Real minimap2 end-to-end verification for intra-chromosomal junctions:
        1. Certified misjoin (credible_spans=0, powered, 2 independent opposing methods incl. T2T contig) -> cut!
        2. Real biological intra-chromosomal inversion (credible_spans > 0) -> protected uncut!
        3. Unpowered read assay (insufficient read depth) -> fail-closed protected uncut!
        """
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "intra_ws"
            chr_len = 1_200_000
            chr1_seq = _fast_dna(chr_len, 5151)
            # Arm 1: chr1[100k..220k] (+), Arm 2: RC(chr1[800k..920k]) (-) -> ref_jump = 700 kb, bracket = 1000 bp
            arm1 = chr1_seq[100_000:220_000]
            arm2_ref = chr1_seq[800_000:920_000]
            spacer = _fast_dna(1_000, 5152)
            misjoin_seq = arm1 + spacer + reverse_complement(arm2_ref)
            qlen = len(misjoin_seq)

            ref_fa = root / "data/reference/ref.fa"
            write_fasta(ref_fa, [("chr1", chr1_seq)])
            _write_fai(ref_fa)
            ds1_fa = root / "data/datasets/DS1_hifiasm.fa"
            ds2_fa = root / "data/datasets/DS2_verkko.fa"
            ds3_fa = root / "data/datasets/DS3_flye.fa"
            write_fasta(ds1_fa, [("ptg000051l", misjoin_seq)])
            _write_fai(ds1_fa)
            # DS2_verkko: single continuous T2T contig spanning all of chr1
            write_fasta(ds2_fa, [("vk_chr1_t2t", chr1_seq)])
            _write_fai(ds2_fa)
            # DS3_flye: two distinct normal contigs spanning the left and right loci
            write_fasta(
                ds3_fa,
                [("fl_left", chr1_seq[0:400_000]), ("fl_right", chr1_seq[700_000:1_100_000])],
            )
            _write_fai(ds3_fa)

            def write_paf(ds_name: str, lines: list[str]) -> None:
                p = root / "runs" / f"{ds_name}_vs_ref" / "result.paf"
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text("\n".join(lines) + "\n", encoding="utf-8")

            write_paf(
                "DS1_hifiasm",
                [
                    f"ptg000051l\t{qlen}\t0\t120000\t+\tchr1\t{chr_len}\t100000\t220000\t120000\t120000\t60\tcg:Z:120000=",
                    f"ptg000051l\t{qlen}\t121000\t241000\t-\tchr1\t{chr_len}\t800000\t920000\t120000\t120000\t60\tcg:Z:120000=",
                ],
            )
            write_paf(
                "DS2_verkko",
                [f"vk_chr1_t2t\t{chr_len}\t0\t{chr_len}\t+\tchr1\t{chr_len}\t0\t{chr_len}\t{chr_len}\t{chr_len}\t60\tcg:Z:{chr_len}="],
            )
            write_paf(
                "DS3_flye",
                [
                    f"fl_left\t400000\t0\t400000\t+\tchr1\t{chr_len}\t0\t400000\t400000\t400000\t60\tcg:Z:400000=",
                    f"fl_right\t400000\t0\t400000\t+\tchr1\t{chr_len}\t700000\t1100000\t400000\t400000\t60\tcg:Z:400000=",
                ],
            )

            meta = root / "metadata"
            meta.mkdir(parents=True, exist_ok=True)
            (meta / "reference.tsv").write_text(
                "fasta_relpath\tfai_relpath\n"
                "data/reference/ref.fa\tdata/reference/ref.fa.fai\n",
                encoding="utf-8",
            )
            (meta / "datasets.tsv").write_text(
                "dataset_name\tfasta_relpath\tfai_relpath\tassembler\n"
                "DS1_hifiasm\tdata/datasets/DS1_hifiasm.fa\tdata/datasets/DS1_hifiasm.fa.fai\thifiasm\n"
                "DS2_verkko\tdata/datasets/DS2_verkko.fa\tdata/datasets/DS2_verkko.fa.fai\tverkko\n"
                "DS3_flye\tdata/datasets/DS3_flye.fa\tdata/datasets/DS3_flye.fa.fai\tflye\n",
                encoding="utf-8",
            )

            cfg = ChimeraConfig(
                min_arm_bp=100_000,
                min_subblock_bp=50_000,
                min_intra_ref_jump_bp=500_000,
                min_same_contig_witness_sep_bp=500_000,
                witness_ref_tol_bp=50_000,
                min_witness_arm_bp=20_000,
                shared_ref_tol_bp=50_000,
                min_shared_arm_bp=20_000,
            )

            # 1. Reads from true reference chr1 (no spanning reads across misjoin, controls & alts supported)
            misjoin_ivs: list[tuple[str, int, int, str]] = []
            for i in range(8):
                off = i * 400
                st = "+" if i % 2 == 0 else "-"
                # Left controls near chr1:205_000 (ptg:105_000)
                misjoin_ivs.append(("chr1", 198_000 + off, 213_000 + off, st))
                # Right controls near chr1:905_000 (ptg:136_000 on '-')
                misjoin_ivs.append(("chr1", 898_000 + off, 913_000 + off, st))
                # Left alternative spanning chr1:220_000
                misjoin_ivs.append(("chr1", 212_000 + off, 227_000 + off, st))
                # Right alternative spanning chr1:920_000
                misjoin_ivs.append(("chr1", 912_000 + off, 927_000 + off, st))
            reads_misjoin = _sample_reads({"chr1": chr1_seq}, misjoin_ivs, Path(tmp) / "HiFi_intra_misjoin.fa")
            cert_m, rep_m = generate_q0_breakpoints_certificate(
                root,
                [reads_misjoin],
                preset="map-hifi",
                threads=2,
                work_dir=Path(tmp) / "work_intra_misjoin",
                chimera_config=cfg,
            )
            assert cert_m is not None
            self.assertEqual(rep_m["admitted_contigs"], {"DS1_hifiasm:ptg000051l": [[120_000, 121_000]]})
            j_m = cert_m["junctions"][0]
            self.assertEqual((j_m["left"]["target"], j_m["right"]["target"]), ("chr1", "chr1"))
            self.assertEqual(j_m["assay"]["credible_spans"], 0)
            self.assertTrue(j_m["assay"]["powered"])

            # 2. True biological intra-chromosomal inversion: reads span across ptg[120k..121k] -> PROTECTED UNCUT!
            bio_ivs = [
                ("ptg", 98_000 + i * 300, 113_000 + i * 300, "+") for i in range(8)
            ] + [
                ("ptg", 128_000 + i * 300, 143_000 + i * 300, "-") for i in range(8)
            ] + [
                ("ptg", 113_000 + i * 300, 128_000 + i * 300, "+" if i % 2 == 0 else "-") for i in range(8)
            ]
            reads_bio = _sample_reads({"ptg": misjoin_seq}, bio_ivs, Path(tmp) / "HiFi_intra_bio.fa")
            cert_b, rep_b = generate_q0_breakpoints_certificate(
                root,
                [reads_bio],
                preset="map-hifi",
                threads=2,
                work_dir=Path(tmp) / "work_intra_bio",
                chimera_config=cfg,
            )
            assert cert_b is not None
            self.assertGreater(cert_b["junctions"][0]["assay"]["credible_spans"], 0)
            self.assertEqual(rep_b["admitted_contigs"], {})
            self.assertEqual(rep_b["review_diagnostics"][0]["status"], "protected")

            # 3. Unpowered read assay (only 2 reads on each side, below min_controls=5) -> FAIL-CLOSED PROTECTED!
            low_ivs = [
                ("chr1", 198_000 + i * 400, 213_000 + i * 400, "+") for i in range(2)
            ] + [
                ("chr1", 898_000 + i * 400, 913_000 + i * 400, "-") for i in range(2)
            ]
            reads_low = _sample_reads({"chr1": chr1_seq}, low_ivs, Path(tmp) / "HiFi_intra_low.fa")
            cert_u, rep_u = generate_q0_breakpoints_certificate(
                root,
                [reads_low],
                preset="map-hifi",
                threads=2,
                work_dir=Path(tmp) / "work_intra_unpowered",
                chimera_config=cfg,
            )
            assert cert_u is not None
            self.assertFalse(cert_u["junctions"][0]["assay"]["powered"])
            self.assertEqual(rep_u["admitted_contigs"], {})
            self.assertEqual(rep_u["review_diagnostics"][0]["status"], "protected")


class OntTuningAndStage12ReuseTests(unittest.TestCase):
    def test_run_local_read_assay_tunes_map_ont_flags_by_min_span_len(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            reads = root / "ont_reads.fq"
            reads.write_text("@r1\nACGTACGT\n+\nIIIIIIII\n", encoding="utf-8")
            fake_mm2 = root / "fake_minimap2.sh"
            argv_log = root / "mm2_argv.txt"
            fake_mm2.write_text(
                f"#!/bin/sh\nprintf '%s\\n' \"$@\" > {argv_log}\nexit 0\n",
                encoding="utf-8",
            )
            fake_mm2.chmod(0o755)

            spec = TargetSpec(
                candidate_index=0,
                junc_id="c0|junc",
                junc_len=4_000,
                local_a=2_000,
                local_b=2_000,
                alt_left_id=None,
                alt_left_len=0,
                local_alt_left=0,
                alt_left_source=None,
                alt_right_id=None,
                alt_right_len=0,
                local_alt_right=0,
                alt_right_source=None,
            )
            dummy_assessment = object()
            seam_panel = {"seam1": ("A" * 200, "C" * 200)}

            def _fake_stream(
                _lib_path,
                _target_fa,
                out_paf,
                *,
                secondary_out_paf=None,
                **_kwargs,
            ) -> str:
                Path(out_paf).write_text("", encoding="utf-8")
                if secondary_out_paf is not None:
                    Path(secondary_out_paf).write_text("", encoding="utf-8")
                return "a" * 64

            # 1) Production/wide-bracket ONT (min_span_len >= 1_000): tuned -k 19 -w 19 -m 600 -s 600 -N 2
            with (
                mock.patch(
                    "server.tools.lgz_core.q0_chimera_assay.build_local_assay_targets",
                    return_value=[spec],
                ),
                mock.patch(
                    "server.tools.lgz_core.q0_chimera_assay.stream_hash_and_align_library",
                    side_effect=_fake_stream,
                ) as mock_stream,
            ):
                run_local_read_assay(
                    [dummy_assessment],
                    [reads],
                    fasta_paths={},
                    preset="map-ont",
                    threads=2,
                    work_dir=root / "w_prod",
                    assay_config=AssayConfig(min_anchor_bp=1_000, min_span_anchor_bp=500),
                    minimap2_bin=str(fake_mm2),
                    seam_panel=seam_panel,
                )
                kwargs = mock_stream.call_args.kwargs
                self.assertEqual(kwargs["preset"], "map-ont")
                self.assertEqual(kwargs["min_chain_score"], 600)
                self.assertEqual(kwargs["min_dp_score"], 600)
                self.assertEqual(kwargs["kmer_size"], 19)
                self.assertEqual(kwargs["window_size"], 19)
                self.assertEqual(kwargs["max_secondary"], 2)
                self.assertEqual(kwargs["secondary_min_chain_score"], 600)
                self.assertEqual(kwargs["secondary_min_dp_score"], 600)

            # Verify exact minimap2 CLI flags emitted for tuned ONT pass (-c, -k 19, -w 19, -m 600, -s 600, -N 2, -p 0.5)
            with mock.patch(
                "server.tools.lgz_core.q0_chimera_assay.build_local_assay_targets",
                return_value=[spec],
            ):
                run_local_read_assay(
                    [dummy_assessment],
                    [reads],
                    fasta_paths={},
                    preset="map-ont",
                    threads=2,
                    work_dir=root / "w_cli",
                    assay_config=AssayConfig(min_anchor_bp=1_000, min_span_anchor_bp=500),
                    minimap2_bin=str(fake_mm2),
                )
            cli_args = argv_log.read_text(encoding="utf-8").splitlines()
            self.assertIn("-c", cli_args)
            self.assertIn("--secondary=yes", cli_args)
            for flag, expected in (
                ("-x", "map-ont"),
                ("-k", "19"),
                ("-w", "19"),
                ("-m", "600"),
                ("-s", "600"),
                ("-N", "2"),
                ("-p", "0.5"),
            ):
                self.assertIn(flag, cli_args)
                self.assertEqual(cli_args[cli_args.index(flag) + 1], expected)

            # 2) Short synthetic ONT (min_span_len < 1_000): preserve conservative defaults
            with (
                mock.patch(
                    "server.tools.lgz_core.q0_chimera_assay.build_local_assay_targets",
                    return_value=[spec],
                ),
                mock.patch(
                    "server.tools.lgz_core.q0_chimera_assay.stream_hash_and_align_library",
                    side_effect=_fake_stream,
                ) as mock_stream,
            ):
                run_local_read_assay(
                    [dummy_assessment],
                    [reads],
                    fasta_paths={},
                    preset="map-ont",
                    threads=2,
                    work_dir=root / "w_short",
                    assay_config=AssayConfig(min_anchor_bp=300, min_span_anchor_bp=300),
                    minimap2_bin=str(fake_mm2),
                    seam_panel=seam_panel,
                )
                kwargs = mock_stream.call_args.kwargs
                self.assertEqual(kwargs["preset"], "map-ont")
                self.assertEqual(kwargs["min_chain_score"], 120)
                self.assertEqual(kwargs["min_dp_score"], 240)
                self.assertIsNone(kwargs["kmer_size"])
                self.assertIsNone(kwargs["window_size"])
                self.assertEqual(kwargs["max_secondary"], 5)
                self.assertEqual(kwargs["secondary_min_chain_score"], 200)
                self.assertEqual(kwargs["secondary_min_dp_score"], 400)

    def test_generate_q0_breakpoints_certificate_reuses_precomputed_stage12(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "server"
            ref_fa = root / "data" / "reference" / "ref.fa"
            ds_fa = root / "data" / "datasets" / "DS1_hifiasm.fa"
            write_fasta(ref_fa, [("chr1", "ACGT" * 250)])
            write_fasta(ds_fa, [("ctg1", "ACGT" * 250)])
            _write_fai(ref_fa)
            _write_fai(ds_fa)
            paf_path = root / "runs" / "DS1_hifiasm_vs_ref" / "result.paf"
            paf_path.parent.mkdir(parents=True, exist_ok=True)
            paf_path.write_text("", encoding="utf-8")
            meta = root / "metadata"
            meta.mkdir(parents=True, exist_ok=True)
            (meta / "reference.tsv").write_text(
                "fasta_relpath\tfai_relpath\n"
                "data/reference/ref.fa\tdata/reference/ref.fa.fai\n",
                encoding="utf-8",
            )
            (meta / "datasets.tsv").write_text(
                "dataset_name\tfasta_relpath\tfai_relpath\tassembler\n"
                "DS1_hifiasm\tdata/datasets/DS1_hifiasm.fa\tdata/datasets/DS1_hifiasm.fa.fai\thifiasm\n",
                encoding="utf-8",
            )

            precomputed = analyze_workspace_pafs(
                root,
                flank_cap=AssayConfig().flank_bp,
                keep_cigar=True,
            )

            with mock.patch(
                "server.tools.lgz_core.q0_chimera_assay.analyze_workspace_pafs",
                wraps=analyze_workspace_pafs,
            ) as spy:
                cert, report = generate_q0_breakpoints_certificate(
                    root,
                    [],
                    short_circuit_no_opposing=True,
                    precomputed_stage12=precomputed,
                )
                self.assertIsNone(cert)
                self.assertTrue(report["short_circuited"])
                self.assertEqual(report["dataset_methods"], precomputed["dataset_methods"])
                spy.assert_not_called()

                # Clean fallback when precomputed_stage12 is None
                cert2, report2 = generate_q0_breakpoints_certificate(
                    root,
                    [],
                    short_circuit_no_opposing=True,
                    precomputed_stage12=None,
                )
                self.assertIsNone(cert2)
                self.assertTrue(report2["short_circuited"])
                spy.assert_called_once()


if __name__ == "__main__":
    unittest.main()
