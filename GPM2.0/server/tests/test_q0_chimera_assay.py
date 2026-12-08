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
            self.assertEqual(len(cands), 2)

            c6, c31 = cands
            self.assertEqual((c6.contig, c6.left_target, c6.left_strand, c6.left_edge, c6.left_ref_edge),
                             ("ptg000006l", "NC_141022.1", "-", 50038020, 363861))
            self.assertEqual((c6.right_target, c6.right_strand, c6.right_edge, c6.right_ref_edge, c6.bracket_bp),
                             ("NC_141042.1", "-", 50032559, 26307354, 5461))

            self.assertEqual((c31.contig, c31.left_target, c31.left_strand, c31.left_edge, c31.left_ref_edge),
                             ("ptg000031l", "NC_141036.1", "-", 16893425, 44297026))
            self.assertEqual((c31.right_target, c31.right_strand, c31.right_edge, c31.right_ref_edge, c31.bracket_bp),
                             ("NC_141024.2", "+", 16891291, 35378116, 2134))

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


if __name__ == "__main__":
    unittest.main()
