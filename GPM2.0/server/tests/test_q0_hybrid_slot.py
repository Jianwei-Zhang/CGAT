"""Tests for internal collapse/deletion HiFi assay, gap penalty cap, and hybrid large-slot backfill."""
from __future__ import annotations

from dataclasses import replace
import json
import random
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

# Report CLI modules use the installed tools directory as their import root.
sys.path.insert(0, str(Path(__file__).parents[1] / "tools"))

from server.tests.test_q0_chimera_assay import _fast_dna, _sample_reads, _write_fai
from server.tests.test_q0_publication import TOOL, complete_workspace
from server.tests.test_q0_admission import EvidenceFixture
from server.tools import report_q0_tracks, server_report_q0
from server.tools.lgz_core import q0_chimera_assay
from server.tools.lgz_core.common import Q_GAP_LENGTH, read_fasta, reverse_complement, sha256_file, write_fasta
from server.tools.lgz_core.q0_backbone_prepare import (
    HYBRID_SLOT_GAP_PENALTY_PCT,
    HYBRID_SLOT_MAX_GAP_PENALTY_PCT,
    HYBRID_SLOT_MIN_GAIN_BP,
    HYBRID_SLOT_MIN_REF_BP,
    build_backbone,
)
from server.tools.lgz_core.q0_breakpoints import (
    CONSTRUCTION,
    INTERNAL_COLLAPSE_KIND,
    INTRA_REARRANGEMENT_KIND,
    MAX_INTERNAL_COLLAPSE_BRACKET_BP,
    SCHEMA,
    SELECTOR,
    WIDE_TRANSLOCATION_KIND,
    review,
)
from server.tools.lgz_core.q0_chimera_assay import (
    AssayConfig,
    AssayMetrics,
    ChimeraConfig,
    INTERNAL_JUMP_MAX_Q_GAP_BP,
    INTERNAL_JUMP_MIN_REF_GAP_BP,
    ReadAlignment,
    TargetSpec,
    _is_locus_relevant_hit,
    analyze_workspace_pafs,
    assess_opposing_assemblies,
    build_local_assay_targets,
    discover_chimera_candidates,
    discover_hifi_reads,
    discover_ont_reads,
    generate_q0_breakpoints_certificate,
    parse_dataset_paf,
    read_evidence_eligible,
    score_junction_alignments,
)
from server.tools.lgz_core.q0_dataset_backbone import (
    GAP_SCALE,
    MAX_GAP_PENALTY,
    PathScore,
    guarded_select,
    select,
)
from server.tools.lgz_core.q0_publication import FREEZE, SELECTION, validate_prepared_q0
from server.tools.lgz_core.q0_sources import Interval
from server.tools.server_report_io import fasta_stats
from server.tools.workspace_layout import WorkspaceLayout


class _VirtualSeq:
    """Memory-light deterministic sequence stub supporting len/slicing/strip for 50 Mb scale tests."""

    def __init__(self, length: int, base: str = "A") -> None:
        self._length = length
        self._base = base

    def __len__(self) -> int:
        return self._length

    def __getitem__(self, item):
        if isinstance(item, slice):
            start, stop, step = item.indices(self._length)
            return self._base * max(0, (stop - start + (step - 1 if step > 0 else step + 1)) // step)
        return self._base

    def strip(self, chars: str | None = None) -> str:
        return "" if (chars and self._base in chars) else self._base


def _components(count: int, prefix: str = "c") -> tuple[str, ...]:
    return tuple(f"{prefix}{i}" for i in range(count))


class InternalCollapseDiscoveryAndOpposingTests(unittest.TestCase):
    def test_internal_collapse_discovered_across_large_arms_both_strands(self):
        with tempfile.TemporaryDirectory() as tmp:
            paf = Path(tmp) / "ds1.paf"
            refs = {"A01": 48_420_000, "A02": 30_000_000}
            lengths = {"ptg000012l": 39_140_000, "ptg_minus": 1_220_000}
            rows = [
                # Mirrors 02_ZS11 A01 ptg000012l: 18.40 Mb + 20.74 Mb across a 4.97 Mb collapse (+ strand).
                # merge_collinear_blocks() merges these into one block; internal-collapse detection MUST catch it.
                "ptg000012l\t39140000\t0\t18400000\t+\tA01\t48420000\t0\t18400000\t18390000\t18400000\t60\tcg:Z:18400000=",
                "ptg000012l\t39140000\t18402000\t39140000\t+\tA01\t48420000\t23370000\t44108000\t20720000\t20738000\t60\tcg:Z:20738000=",
                # Reverse '-' strand internal collapse with 20 kb query gap (<= 50 kb) and 300 kb arms (>= 250 kb).
                "ptg_minus\t1220000\t0\t600000\t-\tA02\t30000000\t12000000\t12600000\t599500\t600000\t60\tcg:Z:600000=",
                "ptg_minus\t1220000\t620000\t1220000\t-\tA02\t30000000\t9000000\t9600000\t599500\t600000\t60\tcg:Z:600000=",
            ]
            paf.write_text("\n".join(rows) + "\n", encoding="utf-8")

            cands, skipped = discover_chimera_candidates("DS1_hifiasm", paf, refs, lengths)
            self.assertEqual(skipped, [])
            self.assertEqual(len(cands), 2)
            by_ctg = {c.contig: c for c in cands}

            c12 = by_ctg["ptg000012l"]
            self.assertEqual(c12.kind, INTERNAL_COLLAPSE_KIND)
            self.assertTrue(c12.is_internal_collapse)
            self.assertTrue(c12.is_intra_chromosomal)
            self.assertEqual((c12.left_target, c12.right_target), ("A01", "A01"))
            self.assertEqual((c12.left_strand, c12.right_strand), ("+", "+"))
            self.assertEqual((c12.left_edge, c12.right_edge, c12.bracket_bp), (18_400_000, 18_402_000, 2_000))
            self.assertEqual(c12.skipped_ref_interval, (18_400_000, 23_370_000))

            cm = by_ctg["ptg_minus"]
            self.assertEqual(cm.kind, INTERNAL_COLLAPSE_KIND)
            self.assertEqual((cm.left_strand, cm.right_strand), ("-", "-"))
            self.assertEqual((cm.left_edge, cm.right_edge, cm.bracket_bp), (600_000, 620_000, 20_000))
            self.assertEqual(cm.skipped_ref_interval, (9_600_000, 12_000_000))

    def test_internal_collapse_negative_controls_and_organelle_exclusion(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            paf = root / "runs" / "DS1_hifiasm_vs_ref" / "result.paf"
            paf.parent.mkdir(parents=True)
            refs = {"A01": 40_000_000, "chrM": 5_000_000}
            lengths = {
                "small_jump_800k": 1_000_000,
                "wide_qgap_80k": 1_080_000,
                "real_insertion_2m": 3_000_000,
                "unaligned_repeat_2m": 3_000_000,
                "tiny_flank_200k": 1_200_000,
                "low_mapq": 1_000_000,
                "organelle_jump": 1_000_000,
            }
            rows = [
                # 1. Small < 1 Mb ref jump (800 kb) with 500 kb arms (< 1 Mb intra arm threshold too) -> ignored
                "small_jump_800k\t1000000\t0\t500000\t+\tA01\t40000000\t1000000\t1500000\t499500\t500000\t60\tcg:Z:500000=",
                "small_jump_800k\t1000000\t501000\t1000000\t+\tA01\t40000000\t2300000\t2799000\t498500\t499000\t60\tcg:Z:499000=",
                # 2. Query gap 80 kb > 50 kb limit -> ignored
                "wide_qgap_80k\t1080000\t0\t500000\t+\tA01\t40000000\t1000000\t1500000\t499500\t500000\t60\tcg:Z:500000=",
                "wide_qgap_80k\t1080000\t580000\t1080000\t+\tA01\t40000000\t3500000\t4000000\t499500\t500000\t60\tcg:Z:500000=",
                # 3. Real 2 Mb insertion in query (ref_gap = 0) -> ignored
                "real_insertion_2m\t3000000\t0\t500000\t+\tA01\t40000000\t5000000\t5500000\t499500\t500000\t60\tcg:Z:500000=",
                "real_insertion_2m\t3000000\t2500000\t3000000\t+\tA01\t40000000\t5500000\t6000000\t499500\t500000\t60\tcg:Z:500000=",
                # 4. 2 Mb unaligned centromere in BOTH query and ref (q_gap = 2M, ref_gap = 2M) -> ignored
                "unaligned_repeat_2m\t3000000\t0\t500000\t+\tA01\t40000000\t10000000\t10500000\t499500\t500000\t60\tcg:Z:500000=",
                "unaligned_repeat_2m\t3000000\t2500000\t3000000\t+\tA01\t40000000\t12500000\t13000000\t499500\t500000\t60\tcg:Z:500000=",
                # 5. Flanking block < 250 kb (200 kb) -> ignored
                "tiny_flank_200k\t1200000\t0\t1000000\t+\tA01\t40000000\t15000000\t16000000\t999000\t1000000\t60\tcg:Z:1000000=",
                "tiny_flank_200k\t1200000\t1000000\t1200000\t+\tA01\t40000000\t19000000\t19200000\t199500\t200000\t60\tcg:Z:200000=",
                # 6. Low MAPQ (< 10) -> ignored
                "low_mapq\t1000000\t0\t500000\t+\tA01\t40000000\t20000000\t20500000\t499500\t500000\t5\tcg:Z:500000=",
                "low_mapq\t1000000\t500000\t1000000\t+\tA01\t40000000\t23000000\t23500000\t499500\t500000\t60\tcg:Z:500000=",
                # 7. Organelle chromosome chrM -> excluded by secondary_refs
                "organelle_jump\t1000000\t0\t500000\t+\tchrM\t5000000\t100000\t600000\t499500\t500000\t60\tcg:Z:500000=",
                "organelle_jump\t1000000\t500000\t1000000\t+\tchrM\t5000000\t2600000\t3100000\t499500\t500000\t60\tcg:Z:500000=",
            ]
            paf.write_text("\n".join(rows) + "\n", encoding="utf-8")

            stage12 = analyze_workspace_pafs(
                root,
                datasets=[{"dataset_name": "DS1_hifiasm", "assembler": "hifiasm"}],
                reference_lengths=refs,
                paf_paths={"DS1_hifiasm": paf},
                dataset_lengths={"DS1_hifiasm": lengths},
            )
            self.assertEqual(stage12["excluded_references"], ["chrM"])
            self.assertEqual(stage12["candidates"], [])

    def test_internal_collapse_opposing_consensus_requires_skipped_interval_coverage(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            refs = {"A01": 48_420_000}
            # DS1_hifiasm skips [18.40M, 23.37M] (4.97 Mb)
            paf_ds1 = root / "ds1.paf"
            paf_ds1.write_text(
                "ptg12\t39140000\t0\t18400000\t+\tA01\t48420000\t0\t18400000\t18390000\t18400000\t60\tcg:Z:18400000=\n"
                "ptg12\t39140000\t18402000\t39140000\t+\tA01\t48420000\t23370000\t44108000\t20720000\t20738000\t60\tcg:Z:20738000=\n",
                encoding="utf-8",
            )
            # DS2_verkko: single continuous contig spanning [15M, 28M] (covers 100% of skipped interval)
            paf_ds2 = root / "ds2.paf"
            paf_ds2.write_text(
                "vk_span\t13000000\t0\t13000000\t+\tA01\t48420000\t15000000\t28000000\t12990000\t13000000\t60\tcg:Z:13000000=\n",
                encoding="utf-8",
            )
            # DS3_flye: two contigs covering [17M, 21M] + [21.2M, 25M] (covers 4.77 Mb = 96% of skipped interval)
            paf_ds3 = root / "ds3.paf"
            paf_ds3.write_text(
                "fl_1\t4000000\t0\t4000000\t+\tA01\t48420000\t17000000\t21000000\t3995000\t4000000\t60\tcg:Z:4000000=\n"
                "fl_2\t3800000\t0\t3800000\t+\tA01\t48420000\t21200000\t25000000\t3795000\t3800000\t60\tcg:Z:3800000=\n",
                encoding="utf-8",
            )
            # DS4_canu: covers ONLY the flanks [15M, 18.45M] + [23.32M, 27M] -> only 100 kb (< 50% and < 1 Mb) inside skipped!
            paf_ds4 = root / "ds4.paf"
            paf_ds4.write_text(
                "cn_l\t3450000\t0\t3450000\t+\tA01\t48420000\t15000000\t18450000\t3445000\t3450000\t60\tcg:Z:3450000=\n"
                "cn_r\t3680000\t0\t3680000\t+\tA01\t48420000\t23320000\t27000000\t3675000\t3680000\t60\tcg:Z:3680000=\n",
                encoding="utf-8",
            )
            # DS5_nextdenovo: shares the EXACT same 4.97 Mb deletion -> biological SV veto!
            paf_ds5 = root / "ds5.paf"
            paf_ds5.write_text(
                "nd_del\t10000000\t0\t5000000\t+\tA01\t48420000\t13400000\t18400000\t4995000\t5000000\t60\tcg:Z:5000000=\n"
                "nd_del\t10000000\t5000000\t10000000\t+\tA01\t48420000\t23370000\t28370000\t4995000\t5000000\t60\tcg:Z:5000000=\n",
                encoding="utf-8",
            )

            lens = {
                "DS1_hifiasm": {"ptg12": 39_140_000},
                "DS2_verkko": {"vk_span": 13_000_000},
                "DS3_flye": {"fl_1": 4_000_000, "fl_2": 3_800_000},
                "DS4_canu": {"cn_l": 3_450_000, "cn_r": 3_680_000},
                "DS5_nextdenovo": {"nd_del": 10_000_000},
            }
            hits = {
                ds: parse_dataset_paf(ds, p, refs, lens[ds], keep_cigar=True)[0]
                for ds, p in (
                    ("DS1_hifiasm", paf_ds1),
                    ("DS2_verkko", paf_ds2),
                    ("DS3_flye", paf_ds3),
                    ("DS4_canu", paf_ds4),
                    ("DS5_nextdenovo", paf_ds5),
                )
            }
            methods = {
                "DS1_hifiasm": "hifiasm",
                "DS2_verkko": "verkko",
                "DS3_flye": "flye",
                "DS4_canu": "canu",
                "DS5_nextdenovo": "nextdenovo",
            }
            cand = discover_chimera_candidates("DS1_hifiasm", paf_ds1, refs, lens["DS1_hifiasm"])[0][0]

            # DS2 + DS3 both cover >= 50% of skipped interval -> opposing consensus achieved!
            res_ok = assess_opposing_assemblies(
                cand,
                dataset_methods={k: methods[k] for k in ("DS1_hifiasm", "DS2_verkko", "DS3_flye")},
                dataset_hits={k: hits[k] for k in ("DS1_hifiasm", "DS2_verkko", "DS3_flye")},
                dataset_lengths={k: lens[k] for k in ("DS1_hifiasm", "DS2_verkko", "DS3_flye")},
            )
            self.assertTrue(res_ok.has_opposing_consensus)
            self.assertEqual(res_ok.distinct_opposing_methods, ("flye", "verkko"))
            vk_w = next(w for w in res_ok.opposing_witnesses if w.dataset == "DS2_verkko")
            self.assertEqual(vk_w.collinear_separation_bp, 4_970_000)
            self.assertEqual(vk_w.skipped_ref_cov_bp, 4_970_000)

            # DS2 + DS4 (flanks only, 100 kb inside skipped interval) -> only 1 valid opposing method -> NO consensus!
            res_flanks_only = assess_opposing_assemblies(
                cand,
                dataset_methods={k: methods[k] for k in ("DS1_hifiasm", "DS2_verkko", "DS4_canu")},
                dataset_hits={k: hits[k] for k in ("DS1_hifiasm", "DS2_verkko", "DS4_canu")},
                dataset_lengths={k: lens[k] for k in ("DS1_hifiasm", "DS2_verkko", "DS4_canu")},
            )
            self.assertFalse(res_flanks_only.has_opposing_consensus)
            self.assertEqual(res_flanks_only.distinct_opposing_methods, ("verkko",))

            # Adding DS5_nextdenovo sharing the same 4.97 Mb deletion -> shared_junction=True veto!
            res_shared = assess_opposing_assemblies(
                cand,
                dataset_methods={k: methods[k] for k in ("DS1_hifiasm", "DS2_verkko", "DS3_flye", "DS5_nextdenovo")},
                dataset_hits={k: hits[k] for k in ("DS1_hifiasm", "DS2_verkko", "DS3_flye", "DS5_nextdenovo")},
                dataset_lengths={k: lens[k] for k in ("DS1_hifiasm", "DS2_verkko", "DS3_flye", "DS5_nextdenovo")},
            )
            self.assertTrue(res_shared.shared_junction)
            self.assertEqual(res_shared.shared_datasets, ("DS5_nextdenovo",))
            self.assertFalse(res_shared.has_opposing_consensus)


class InternalCollapseSinglePassHiFiAssayTests(unittest.TestCase):
    def test_single_pass_hifi_assay_bundles_chimera_and_collapse_and_protects_true_sv(self):
        """Real minimap2 single-pass test:
        1. Bundles BOTH a cross-chromosome chimera AND an internal_collapse_deletion into ONE
           minimap2 streaming pass (stream_hash_and_align_library called exactly once!).
        2. Collapse disproved by HiFi reads -> ADMITTED cut with kind='internal_collapse_deletion'.
        3. True biological deletion spanned by HiFi reads -> REJECTED cut ('protected', uncut!).
        """
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "ws"
            chr1_len = 2_000_000
            chr2_len = 600_000
            chr1_seq = _fast_dna(chr1_len, 9101)
            chr2_seq = _fast_dna(chr2_len, 9102)

            # Contig 1: internal collapse skipping chr1[350k..1_550k] (1.20 Mb >= 1 Mb) with 1 kb spacer
            collapse_arm1 = chr1_seq[50_000:350_000]  # 300 kb
            collapse_arm2 = chr1_seq[1_550_000:1_850_000]  # 300 kb
            collapse_spacer = _fast_dna(1_000, 9103)
            collapse_seq = collapse_arm1 + collapse_spacer + collapse_arm2
            collapse_len = len(collapse_seq)  # 601_000

            # Contig 2: cross-chromosome chimera chr1[50k..350k] + chr2[100k..400k]
            chim_spacer = _fast_dna(500, 9104)
            chim_seq = chr1_seq[50_000:350_000] + chim_spacer + chr2_seq[100_000:400_000]
            chim_len = len(chim_seq)  # 600_500

            ref_fa = root / "data/reference/ref.fa"
            write_fasta(ref_fa, [("chr1", chr1_seq), ("chr2", chr2_seq)])
            _write_fai(ref_fa)

            ds1_fa = root / "data/datasets/DS1_hifiasm.fa"
            ds2_fa = root / "data/datasets/DS2_verkko.fa"
            ds3_fa = root / "data/datasets/DS3_flye.fa"
            write_fasta(ds1_fa, [("ptg_collapse", collapse_seq), ("ptg_chim", chim_seq)])
            _write_fai(ds1_fa)
            write_fasta(ds2_fa, [("vk_chr1", chr1_seq), ("vk_chr2", chr2_seq)])
            _write_fai(ds2_fa)
            write_fasta(
                ds3_fa,
                [
                    ("fl_c1_a", chr1_seq[0:1_000_000]),
                    ("fl_c1_b", chr1_seq[950_000:2_000_000]),
                    ("fl_c2", chr2_seq),
                ],
            )
            _write_fai(ds3_fa)

            def write_paf(ds_name: str, lines: list[str]) -> None:
                p = root / "runs" / f"{ds_name}_vs_ref" / "result.paf"
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text("\n".join(lines) + "\n", encoding="utf-8")

            write_paf(
                "DS1_hifiasm",
                [
                    f"ptg_collapse\t{collapse_len}\t0\t300000\t+\tchr1\t{chr1_len}\t50000\t350000\t300000\t300000\t60\tcg:Z:300000=",
                    f"ptg_collapse\t{collapse_len}\t301000\t601000\t+\tchr1\t{chr1_len}\t1550000\t1850000\t300000\t300000\t60\tcg:Z:300000=",
                    f"ptg_chim\t{chim_len}\t0\t300000\t+\tchr1\t{chr1_len}\t50000\t350000\t300000\t300000\t60\tcg:Z:300000=",
                    f"ptg_chim\t{chim_len}\t300500\t600500\t+\tchr2\t{chr2_len}\t100000\t400000\t300000\t300000\t60\tcg:Z:300000=",
                ],
            )
            write_paf(
                "DS2_verkko",
                [
                    f"vk_chr1\t{chr1_len}\t0\t{chr1_len}\t+\tchr1\t{chr1_len}\t0\t{chr1_len}\t{chr1_len}\t{chr1_len}\t60\tcg:Z:{chr1_len}=",
                    f"vk_chr2\t{chr2_len}\t0\t{chr2_len}\t+\tchr2\t{chr2_len}\t0\t{chr2_len}\t{chr2_len}\t{chr2_len}\t60\tcg:Z:{chr2_len}=",
                ],
            )
            write_paf(
                "DS3_flye",
                [
                    f"fl_c1_a\t1000000\t0\t1000000\t+\tchr1\t{chr1_len}\t0\t1000000\t1000000\t1000000\t60\tcg:Z:1000000=",
                    f"fl_c1_b\t1050000\t0\t1050000\t+\tchr1\t{chr1_len}\t950000\t2000000\t1050000\t1050000\t60\tcg:Z:1050000=",
                    f"fl_c2\t{chr2_len}\t0\t{chr2_len}\t+\tchr2\t{chr2_len}\t0\t{chr2_len}\t{chr2_len}\t{chr2_len}\t60\tcg:Z:{chr2_len}=",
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
                min_arm_bp=250_000,
                min_subblock_bp=100_000,
                internal_jump_min_ref_gap_bp=1_000_000,
                internal_jump_min_block_bp=250_000,
                internal_jump_max_q_gap_bp=50_000,
            )

            # Scenario A: Reads from true reference chr1 + chr2 -> BOTH chimera AND collapse disproved in 1 pass!
            ref_read_ivs: list[tuple[str, int, int, str]] = []
            for i in range(8):
                off = i * 400
                st = "+" if i % 2 == 0 else "-"
                # Left control (chr1:335k) & altL spanning chr1:350k
                ref_read_ivs.append(("chr1", 328_000 + off, 343_000 + off, st))
                ref_read_ivs.append(("chr1", 342_000 + off, 357_000 + off, st))
                # Collapse right control (chr1:1_565k) & altR spanning chr1:1_550k
                ref_read_ivs.append(("chr1", 1_558_000 + off, 1_573_000 + off, st))
                ref_read_ivs.append(("chr1", 1_542_000 + off, 1_557_000 + off, st))
                # Chimera right control (chr2:115k) & altR spanning chr2:100k
                ref_read_ivs.append(("chr2", 108_000 + off, 123_000 + off, st))
                ref_read_ivs.append(("chr2", 92_000 + off, 107_000 + off, st))

            reads_disprove = _sample_reads(
                {"chr1": chr1_seq, "chr2": chr2_seq},
                ref_read_ivs,
                Path(tmp) / "HiFi_disprove.fa",
            )
            with mock.patch.object(
                q0_chimera_assay,
                "stream_hash_and_align_library",
                wraps=q0_chimera_assay.stream_hash_and_align_library,
            ) as stream_spy:
                cert_d, rep_d = generate_q0_breakpoints_certificate(
                    root,
                    [reads_disprove],
                    preset="map-hifi",
                    threads=2,
                    work_dir=Path(tmp) / "work_disprove",
                    chimera_config=cfg,
                    short_circuit_no_opposing=True,
                )
                # CRITICAL: single streaming pass over HiFi reads for BOTH candidates!
                self.assertEqual(stream_spy.call_count, 1)

            assert cert_d is not None
            self.assertEqual(rep_d["proposed_count"], 2)
            self.assertEqual(
                rep_d["admitted_contigs"],
                {
                    "DS1_hifiasm:ptg_chim": [[300_000, 300_500]],
                    "DS1_hifiasm:ptg_collapse": [[300_000, 301_000]],
                },
            )
            j_collapse = next(j for j in cert_d["junctions"] if j["contig"] == "ptg_collapse")
            self.assertEqual(j_collapse["kind"], INTERNAL_COLLAPSE_KIND)
            self.assertEqual(j_collapse["assay"]["credible_spans"], 0)
            self.assertTrue(j_collapse["assay"]["powered"])

            # Scenario B: True biological deletion — HiFi reads cleanly span ptg_collapse[300k..301k] -> REJECT cut!
            sv_ivs: list[tuple[str, int, int, str]] = []
            for i in range(8):
                off = i * 400
                st = "+" if i % 2 == 0 else "-"
                sv_ivs.append(("ptg_collapse", 278_000 + off, 293_000 + off, st))
                sv_ivs.append(("ptg_collapse", 308_000 + off, 323_000 + off, st))
                sv_ivs.append(("ptg_collapse", 293_000 + off, 308_000 + off, st))
                # Keep chimera disproved to verify both coexist cleanly in one pass
                sv_ivs.append(("chr1", 328_000 + off, 343_000 + off, st))
                sv_ivs.append(("chr1", 342_000 + off, 357_000 + off, st))
                sv_ivs.append(("chr2", 108_000 + off, 123_000 + off, st))
                sv_ivs.append(("chr2", 92_000 + off, 107_000 + off, st))

            reads_true_sv = _sample_reads(
                {"ptg_collapse": collapse_seq, "chr1": chr1_seq, "chr2": chr2_seq},
                sv_ivs,
                Path(tmp) / "HiFi_true_sv.fa",
            )
            cert_sv, rep_sv = generate_q0_breakpoints_certificate(
                root,
                [reads_true_sv],
                preset="map-hifi",
                threads=2,
                work_dir=Path(tmp) / "work_true_sv",
                chimera_config=cfg,
                short_circuit_no_opposing=True,
            )
            assert cert_sv is not None
            j_sv = next(j for j in cert_sv["junctions"] if j["contig"] == "ptg_collapse")
            self.assertGreater(j_sv["assay"]["credible_spans"], 0)
            # Only chimera is cut; true biological deletion contig is preserved untouched!
            self.assertEqual(rep_sv["admitted_contigs"], {"DS1_hifiasm:ptg_chim": [[300_000, 300_500]]})
            diag_collapse = next(d for d in rep_sv["review_diagnostics"] if d["contig"] == "ptg_collapse")
            self.assertEqual(diag_collapse["status"], "protected")

    def test_stream_hash_and_align_library_passes_integer_repeat_seed_cap_f_100(self):
        """Verify stream_hash_and_align_library() passes '-f', '100' to minimap2."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_mm2 = root / "fake_minimap2.sh"
            argv_log = root / "mm2_argv.txt"
            fake_mm2.write_text(
                f"#!/usr/bin/env bash\nprintf '%s\\n' \"$@\" > {argv_log}\ncat >/dev/null\n",
                encoding="utf-8",
            )
            fake_mm2.chmod(0o755)
            reads = root / "reads.fa"
            reads.write_text(">r1\n" + "ACGT" * 500 + "\n", encoding="utf-8")
            target = root / "targets.fa"
            target.write_text(">t1\n" + "ACGT" * 500 + "\n", encoding="utf-8")
            out_paf = root / "out.paf"

            digest = q0_chimera_assay.stream_hash_and_align_library(
                reads,
                target,
                out_paf,
                preset="map-hifi",
                threads=2,
                minimap2_bin=str(fake_mm2),
            )
            self.assertEqual(digest, sha256_file(reads))
            recorded = argv_log.read_text(encoding="utf-8").splitlines()
            self.assertIn("-f", recorded)
            f_idx = recorded.index("-f")
            self.assertLess(f_idx + 1, len(recorded))
            self.assertEqual(recorded[f_idx + 1], "100")


class GapPenaltyCapTests(unittest.TestCase):
    def test_max_gap_penalty_cap_benchmarks_and_boundary(self):
        self.assertEqual(GAP_SCALE, 100)
        self.assertEqual(MAX_GAP_PENALTY, 0.05)

        # 1. 07_mhaESC CM115055.1: 0.9% cov diff, 0g vs 9g -> picks 0g
        ref_55 = 151_000_000
        p55_0g = PathScore("DS1", _components(1, "a_"), int(ref_55 * 0.976), int(ref_55 * 0.976))
        p55_9g = PathScore("DS4", _components(10, "b_"), int(ref_55 * 0.985), int(ref_55 * 0.985))
        self.assertIs(select([p55_0g, p55_9g], ref_55), p55_0g)
        self.assertIs(select([p55_9g, p55_0g], ref_55), p55_0g)

        # 2. 07_mhaESC CM115057.1: 1.3% cov diff, 2g vs 16g -> picks 2g
        ref_57 = 142_500_000
        p57_2g = PathScore("DS1", _components(3, "a_"), int(ref_57 * 0.947), int(ref_57 * 0.947))
        p57_16g = PathScore("DS4", _components(17, "b_"), int(ref_57 * 0.960), int(ref_57 * 0.960))
        self.assertIs(select([p57_2g, p57_16g], ref_57), p57_2g)
        self.assertIs(select([p57_16g, p57_2g], ref_57), p57_2g)

        # 3. 02_ZS11 A01 without HiFi cut: 10.9% cov diff (85.8% 1g vs 96.7% 21g) -> picks 96.7% backbone!
        ref_a01 = 48_420_000
        a01_1g = PathScore("DS1", _components(2, "a_"), int(ref_a01 * 0.858), int(ref_a01 * 0.858))
        a01_21g = PathScore("DS3", _components(22, "b_"), int(ref_a01 * 0.967), int(ref_a01 * 0.967))
        self.assertIs(select([a01_1g, a01_21g], ref_a01), a01_21g)
        self.assertIs(select([a01_21g, a01_1g], ref_a01), a01_21g)

        # 4. Exact 5.00% vs 5.01% cap boundary for +20 gaps
        ref_b = 100_000
        low_gap = PathScore("low", _components(1, "l_"), 90_000, 90_000)
        at_cap = PathScore("at_cap", _components(21, "c_"), 95_000, 95_000)
        over_cap = PathScore("over_cap", _components(21, "o_"), 95_001, 95_001)
        self.assertIs(select([low_gap, at_cap], ref_b), low_gap)
        self.assertIs(select([low_gap, over_cap], ref_b), over_cap)
        win, diag = guarded_select([low_gap, over_cap], ref_b)
        self.assertIs(win, over_cap)
        self.assertIsNone(diag["reverted"])


class HybridSlotBackfillAndContractTests(unittest.TestCase):
    def test_zs11_a01_without_cut_vs_with_cut_and_hybrid_slot_backfill(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ref_len = 48_420_000
            refs = {"A01": ref_len}

            # DS1: ptg000012l (18.40M + 20.73M skipping [18.40M, 23.37M]) + ptg_tail ([46.00M, 48.42M])
            # Total DS1 raw coverage = 41.55 Mb (85.8%)
            paf_ds1 = root / "ds1.paf"
            paf_ds1.write_text(
                f"ptg000012l\t39132000\t0\t18400000\t+\tA01\t{ref_len}\t0\t18400000\t18390000\t18400000\t60\tcg:Z:18400000=\n"
                f"ptg000012l\t39132000\t18402000\t39132000\t+\tA01\t{ref_len}\t23370000\t44100000\t20720000\t20730000\t60\tcg:Z:20730000=\n"
                f"ptg_tail\t2420000\t0\t2420000\t+\tA01\t{ref_len}\t46000000\t48420000\t2419000\t2420000\t60\tcg:Z:2420000=\n",
                encoding="utf-8",
            )

            # DS3 (verkko): 22 contigs (21 gaps) covering ~46.80 Mb (96.7%), including clean contigs inside
            # [18.40M, 23.37M] (2 contigs) and [44.10M, 46.00M] (1 contig).
            ds3_rows = []
            ds3_seqs = {}
            # 9 contigs across [0, 18.0M] (each 1.9M, 100k gap)
            for i in range(9):
                rs = i * 2_000_000
                re_ = rs + 1_900_000
                name = f"vk_left_{i}"
                ds3_seqs[("DS3", name)] = _VirtualSeq(1_900_000, "C")
                ds3_rows.append(
                    f"{name}\t1900000\t0\t1900000\t+\tA01\t{ref_len}\t{rs}\t{re_}\t1899000\t1900000\t60\tcg:Z:1900000="
                )
            # Slot 1 contigs: [18.40M, 20.90M] and [20.95M, 23.37M] (net 4.92 Mb inside [18.40M, 23.37M])
            for name, rs, re_ in (
                ("vk_slot1_a", 18_400_000, 20_900_000),
                ("vk_slot1_b", 20_950_000, 23_370_000),
            ):
                ln = re_ - rs
                ds3_seqs[("DS3", name)] = _VirtualSeq(ln, "G")
                ds3_rows.append(f"{name}\t{ln}\t0\t{ln}\t+\tA01\t{ref_len}\t{rs}\t{re_}\t{ln - 1000}\t{ln}\t60\tcg:Z:{ln}=")
            # 9 contigs across [23.4M, 44.0M]
            for i in range(9):
                rs = 23_400_000 + i * 2_300_000
                re_ = min(44_050_000, rs + 2_250_000)
                ln = re_ - rs
                name = f"vk_mid_{i}"
                ds3_seqs[("DS3", name)] = _VirtualSeq(ln, "C")
                ds3_rows.append(f"{name}\t{ln}\t0\t{ln}\t+\tA01\t{ref_len}\t{rs}\t{re_}\t{ln - 1000}\t{ln}\t60\tcg:Z:{ln}=")
            # Slot 2 contig: [44.10M, 45.95M] (1.85 Mb inside [44.10M, 46.00M])
            ds3_seqs[("DS3", "vk_slot2")] = _VirtualSeq(1_850_000, "T")
            ds3_rows.append(
                f"vk_slot2\t1850000\t0\t1850000\t+\tA01\t{ref_len}\t44100000\t45950000\t1849000\t1850000\t60\tcg:Z:1850000="
            )
            # Tail contig: [46.00M, 48.42M]
            ds3_seqs[("DS3", "vk_tail")] = _VirtualSeq(2_420_000, "C")
            ds3_rows.append(
                f"vk_tail\t2420000\t0\t2420000\t+\tA01\t{ref_len}\t46000000\t48420000\t2419000\t2420000\t60\tcg:Z:2420000="
            )
            paf_ds3 = root / "ds3.paf"
            paf_ds3.write_text("\n".join(ds3_rows) + "\n", encoding="utf-8")

            seqs = {
                ("DS1", "ptg000012l"): _VirtualSeq(39_132_000, "A"),
                ("DS1", "ptg_tail"): _VirtualSeq(2_420_000, "A"),
                **ds3_seqs,
            }
            informative = {k: (Interval(0, len(v)),) for k, v in seqs.items()}

            # Case 1: WITHOUT HiFi cut -> ptg000012l is uncut -> [18.40M, 23.37M] cannot be split/filled ->
            # DS1 reaches only 43.40M (89.6%) vs DS3's 46.80M (96.7%, +7.1% > 5%) -> DS3 WINS!
            built_uncut = build_backbone(
                root, refs, {"DS1": paf_ds1, "DS3": paf_ds3}, seqs, set(seqs), informative=informative
            )
            self.assertEqual(built_uncut.decisions["searches"]["A01"]["dataset"], "DS3")

            # Case 2: WITH HiFi cut of DS1:ptg000012l at (18_400_000, 18_402_000) ->
            # Both [18.40M, 23.37M] AND [44.10M, 46.00M] open as >= 1 Mb slots ->
            # DS1 arms + DS3 slot fills wins with 5 gaps and ~99.8% coverage!
            built_cut = build_backbone(
                root,
                refs,
                {"DS1": paf_ds1, "DS3": paf_ds3},
                seqs,
                set(seqs),
                informative=informative,
                cuts={("DS1", "ptg000012l"): [(18_400_000, 18_402_000)]},
            )
            search = built_cut.decisions["searches"]["A01"]
            self.assertEqual(search["dataset"], "DS1")
            self.assertGreater(search["oriented_ref_bp"], 47_500_000)
            slices = search["path"]["slices"]
            self.assertEqual(
                [(s["source"]["dataset"], s["source"]["contig"]) for s in slices],
                [
                    ("DS1", "ptg000012l"),
                    ("DS3", "vk_slot1_a"),
                    ("DS3", "vk_slot1_b"),
                    ("DS1", "ptg000012l"),
                    ("DS3", "vk_slot2"),
                    ("DS1", "ptg_tail"),
                ],
            )
            # Primary arms are untouched exact cut intervals
            self.assertEqual(slices[0]["interval"], {"start": 0, "end": 18_400_000})
            self.assertEqual(slices[3]["interval"], {"start": 18_402_000, "end": 39_132_000})
            self.assertEqual(len(search["hybrid_slots"]), 2)
            self.assertEqual(search["hybrid_slots"][0]["slot_kind"], "interior")
            self.assertEqual(search["hybrid_slots"][0]["donor_dataset"], "DS3")
            self.assertEqual(search["hybrid_slots"][0]["ref_start"], 18_400_000)
            self.assertEqual(search["hybrid_slots"][0]["ref_end"], 23_370_000)
            self.assertEqual(search["hybrid_slots"][1]["ref_start"], 44_100_000)
            self.assertEqual(search["hybrid_slots"][1]["ref_end"], 46_000_000)

    def test_terminal_arm_backfill_hygiene_and_cross_chr_non_overlap(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            refs = {"chr1": 15_000_000, "chr2": 10_000_000}

            # DS1 on chr1:
            # - Missing left terminal arm [0, 2.0M] (2.0 Mb >= 1 Mb) -> SHOULD be backfilled!
            # - Main arm 1 [2.0M, 8.0M]
            # - Small interior gap [8.0M, 8.8M] (800 kb < 1 Mb) -> MUST NOT be backfilled!
            # - Main arm 2 [8.8M, 13.0M]
            # - Missing right terminal arm [13.0M, 15.0M] (2.0 Mb >= 1 Mb) -> ONLY noisy/overlapping/chimeric aux -> MUST NOT be backfilled!
            paf_ds1 = root / "ds1.paf"
            paf_ds1.write_text(
                "c1_a\t6000000\t0\t6000000\t+\tchr1\t15000000\t2000000\t8000000\t5995000\t6000000\t60\tcg:Z:6000000=\n"
                "c1_b\t4200000\t0\t4200000\t+\tchr1\t15000000\t8800000\t13000000\t4195000\t4200000\t60\tcg:Z:4200000=\n"
                "c2_main\t9800000\t0\t9800000\t+\tchr2\t10000000\t0\t9800000\t9795000\t9800000\t60\tcg:Z:9800000=\n",
                encoding="utf-8",
            )
            # DS2:
            # - Left arm [0, 1.8M] in 2 contigs (gain 1.75M, 2 contigs)
            # - Small gap filler [8.0M, 8.8M] (should be ignored because slot < 1 Mb!)
            # - Right arm: huge overlapping contig [10.0M, 15.0M] (overlaps primary by 3 Mb > max_flank -> REJECT!)
            #   plus tiny 400 kb fragment [13.5M, 13.9M] (< 500 kb and < 40% -> REJECT!)
            paf_ds2 = root / "ds2.paf"
            paf_ds2.write_text(
                "d2_l1\t900000\t0\t900000\t+\tchr1\t15000000\t0\t900000\t899000\t900000\t60\tcg:Z:900000=\n"
                "d2_l2\t850000\t0\t850000\t+\tchr1\t15000000\t950000\t1800000\t849000\t850000\t60\tcg:Z:850000=\n"
                "d2_small\t800000\t0\t800000\t+\tchr1\t15000000\t8000000\t8800000\t799000\t800000\t60\tcg:Z:800000=\n"
                "d2_overlap\t5000000\t0\t5000000\t+\tchr1\t15000000\t10000000\t15000000\t4995000\t5000000\t60\tcg:Z:5000000=\n"
                "d2_tiny\t400000\t0\t400000\t+\tchr1\t15000000\t13500000\t13900000\t399000\t400000\t60\tcg:Z:400000=\n",
                encoding="utf-8",
            )
            # DS3:
            # - Left arm [0, 1.75M] in 1 single clean contig (TIES DS2 on gain 1.75M, WINS tie-break on fewer gaps!)
            # - Right arm [13.0M, 14.9M] has a 1.5 Mb unexempted foreign spill to chr2 -> REJECTED by foreign-spill hygiene!
            paf_ds3 = root / "ds3.paf"
            paf_ds3.write_text(
                "d3_l_single\t1750000\t0\t1750000\t+\tchr1\t15000000\t0\t1750000\t1749000\t1750000\t60\tcg:Z:1750000=\n"
                "d3_r_chim\t3400000\t0\t1900000\t+\tchr1\t15000000\t13000000\t14900000\t1899000\t1900000\t60\tcg:Z:1900000=\n"
                "d3_r_chim\t3400000\t1900000\t3400000\t+\tchr2\t10000000\t0\t1500000\t1499000\t1500000\t60\tcg:Z:1500000=\n",
                encoding="utf-8",
            )

            seqs = {
                ("DS1", "c1_a"): _VirtualSeq(6_000_000, "A"),
                ("DS1", "c1_b"): _VirtualSeq(4_200_000, "A"),
                ("DS1", "c2_main"): _VirtualSeq(9_800_000, "A"),
                ("DS2", "d2_l1"): _VirtualSeq(900_000, "C"),
                ("DS2", "d2_l2"): _VirtualSeq(850_000, "C"),
                ("DS2", "d2_small"): _VirtualSeq(800_000, "C"),
                ("DS2", "d2_overlap"): _VirtualSeq(5_000_000, "C"),
                ("DS2", "d2_tiny"): _VirtualSeq(400_000, "C"),
                ("DS3", "d3_l_single"): _VirtualSeq(1_750_000, "G"),
                ("DS3", "d3_r_chim"): _VirtualSeq(3_400_000, "G"),
            }
            informative = {k: (Interval(0, len(v)),) for k, v in seqs.items()}

            built = build_backbone(
                root,
                refs,
                {"DS1": paf_ds1, "DS2": paf_ds2, "DS3": paf_ds3},
                seqs,
                set(seqs),
                informative=informative,
            )
            search = built.decisions["searches"]["chr1"]
            self.assertEqual(search["dataset"], "DS1")
            slices = search["path"]["slices"]
            self.assertEqual(
                [(s["source"]["dataset"], s["source"]["contig"]) for s in slices],
                [("DS3", "d3_l_single"), ("DS1", "c1_a"), ("DS1", "c1_b")],
            )
            self.assertEqual(len(search["hybrid_slots"]), 1)
            slot0 = search["hybrid_slots"][0]
            self.assertEqual(slot0["slot_kind"], "terminal_left")
            self.assertEqual(slot0["donor_dataset"], "DS3")
            self.assertEqual(slot0["net_ref_gain_bp"], 1_750_000)
            self.assertEqual(slot0["added_gaps"], 1)

            # Verify zero cross-chromosome double-occupancy across all occupied_intervals
            seen_keys = set()
            for row in built.decisions["occupied_intervals"]:
                key = (row["source"]["dataset"], row["source"]["contig"])
                self.assertNotIn(key, seen_keys)
                seen_keys.add(key)

    def test_end_to_end_certified_collapse_cut_and_hybrid_slot_passes_publication_and_tracks(self):
        """Real lgz_prepare_inputs CLI end-to-end verification:
        - Certified internal_collapse_deletion cut on DS1_hifiasm (1.20 Mb skipped Ref interval)
        - Hybrid slot backfill from DS3_verkko filling the freshly opened 1.20 Mb slot
        - Strict validate_prepared_q0, report_q0_tracks, and server_report_q0 all pass!
        """
        with tempfile.TemporaryDirectory() as tmp:
            ref_len = 2_900_000
            f = EvidenceFixture({"chr1": ref_len})
            arm1_seq = _fast_dna(750_000, 7701)
            slot_seq = _fast_dna(1_200_000, 7702)
            arm2_seq = _fast_dna(750_000, 7703)
            spacer = _fast_dna(1_000, 7704)

            # DS1_hifiasm: collapsed contig skipping [750k, 1_950k) (1.20 Mb >= 1 Mb)
            ds1_ctg = f.source("ptg000012l", arm1_seq + spacer + arm2_seq, "DS1_hifiasm")
            f.ref(ds1_ctg, (0, 750_000), (0, 750_000), chromosome="chr1", strand="+")
            f.ref(ds1_ctg, (751_000, 1_501_000), (1_950_000, 2_700_000), chromosome="chr1", strand="+")

            # DS2_flye: 10 contigs (9 gaps) covering [0, 2_700_000]
            ds2_parts = []
            for i in range(10):
                lo = i * 270_000
                hi = lo + 265_000
                piece_seq = _fast_dna(hi - lo, 7800 + i)
                s = f.source(f"fl_{i}", piece_seq, "DS2_flye")
                f.ref(s, (0, hi - lo), (lo, hi), chromosome="chr1", strand="+")
                ds2_parts.append(s)

            # DS3_verkko: 11 contigs (10 gaps) overall, WITH one clean 1.20 Mb contig covering [750k, 1_950k)
            for i in range(5):
                lo = i * 150_000
                hi = lo + 145_000
                s = f.source(f"vk_l_{i}", _fast_dna(hi - lo, 7900 + i), "DS3_verkko")
                f.ref(s, (0, hi - lo), (lo, hi), chromosome="chr1", strand="+")
            vk_slot = f.source("vk_slot_fill", slot_seq, "DS3_verkko")
            f.ref(vk_slot, (0, 1_200_000), (750_000, 1_950_000), chromosome="chr1", strand="+")
            for i in range(5):
                lo = 1_950_000 + i * 150_000
                hi = lo + 145_000
                s = f.source(f"vk_r_{i}", _fast_dna(hi - lo, 7950 + i), "DS3_verkko")
                f.ref(s, (0, hi - lo), (lo, hi), chromosome="chr1", strand="+")

            root = complete_workspace(f, Path(tmp), unassign={ds1_ctg})
            (root / "metadata/reference_chr_locator.tsv").write_text(
                "reference_chr_name\tfasta_relpath\nchr1\tdata/reference/ref.fa\n",
                encoding="utf-8",
            )
            (root / "metadata/source_seq_n_regions.tsv").write_text(
                "dataset_name\tseq_name\tstart_bp\tend_bp\tlength_bp\n",
                encoding="utf-8",
            )

            hashes = {
                ds: sha256_file(root / f"data/datasets/{ds}.fa")
                for ds in ("DS1_hifiasm", "DS2_flye", "DS3_verkko")
            }
            cert_doc = {
                "schema": SCHEMA,
                "reference_sha256": sha256_file(root / "data/reference/ref.fa"),
                "junctions": [
                    {
                        "dataset": "DS1_hifiasm",
                        "contig": "ptg000012l",
                        "source_fasta_sha256": hashes["DS1_hifiasm"],
                        "paf_sha256": sha256_file(root / "runs/DS1_hifiasm_vs_ref/result.paf"),
                        "kind": INTERNAL_COLLAPSE_KIND,
                        "left": {"target": "chr1", "strand": "+", "edge": 750_000},
                        "right": {"target": "chr1", "strand": "+", "edge": 751_000},
                        "shared_junction": False,
                        "opposing_assemblies": [
                            {
                                "dataset": "DS2_flye",
                                "method": "flye",
                                "fasta_sha256": hashes["DS2_flye"],
                                "left_contig": "fl_2",
                                "right_contig": "fl_7",
                            },
                            {
                                "dataset": "DS3_verkko",
                                "method": "verkko",
                                "fasta_sha256": hashes["DS3_verkko"],
                                "left_contig": "vk_slot_fill",
                                "right_contig": "vk_slot_fill",
                                "collinear_separation_bp": 1_200_000,
                            },
                        ],
                        "assay": {
                            "libraries": ["a" * 64],
                            "evidence_sha256": "b" * 64,
                            "powered": True,
                            "credible_spans": 0,
                            "left_controls": 8,
                            "right_controls": 8,
                            "left_alternative": 6,
                            "right_alternative": 6,
                        },
                    }
                ],
            }
            cert_path = root.parent / "collapse_cert.json"
            cert_path.write_text(json.dumps(cert_doc), encoding="utf-8")

            proc = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    str(TOOL),
                    "--server-dir",
                    str(root),
                    "--threads",
                    "1",
                    "--q0-breakpoints",
                    str(cert_path),
                ],
                capture_output=True,
                text=True,
            )
            self.assertEqual(proc.returncode, 0, msg=f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}")

            # 1. Verify exact Q0 sequence assembly: DS1 arm1 + N100 + DS3 vk_slot_fill + N100 + DS1 arm2
            q0_records = dict(read_fasta(root / "grt/q/q0.fa"))
            expected_q0 = arm1_seq + ("N" * Q_GAP_LENGTH) + slot_seq + ("N" * Q_GAP_LENGTH) + arm2_seq
            self.assertEqual(q0_records["chr1"], expected_q0)

            # 2. Strict publication validation passes!
            from server.tools.lgz_core.q0_breakpoints import HYBRID_CONSTRUCTION, HYBRID_SELECTOR
            freeze = validate_prepared_q0(root, verify_mode="strict")
            self.assertEqual(freeze["schema"], "lgz_q0_donor_freeze_v4")

            # 3. Verify selection provenance schema stays compatible and records hybrid_slots cleanly
            sel = json.loads((root / SELECTION).read_text(encoding="utf-8"))
            construction = sel["construction"]
            self.assertEqual(construction["schema"], HYBRID_CONSTRUCTION)
            self.assertEqual(construction["selector_identity"], HYBRID_SELECTOR)
            search = construction["searches"]["chr1"]
            self.assertEqual(search["dataset"], "DS1_hifiasm")
            self.assertEqual(len(search["hybrid_slots"]), 1)
            self.assertEqual(search["hybrid_slots"][0]["donor_dataset"], "DS3_verkko")

            # 4. Verify server_report_q0 and report_q0_tracks accept multi-dataset chromosome paths!
            q0_stats = fasta_stats(root / "grt/q/q0.fa")
            ref_stats = fasta_stats(root / "data/reference/ref.fa")
            q0_report = server_report_q0.collect_q0_decisions(root, q0_stats=q0_stats)
            self.assertEqual(q0_report["summary"]["selected_datasets"], 2)
            chr_row = q0_report["tables"]["q0_chromosomes"]["rows"][0]
            self.assertEqual(
                chr_row["source_bp_by_dataset"],
                {"DS1_hifiasm": 1_500_000, "DS3_verkko": 1_200_000},
            )
            tracks = report_q0_tracks.bound_tracks(
                WorkspaceLayout.detect(root),
                q0_report,
                report_q0_tracks.references(ref_stats),
                q0_stats,
            )
            assert tracks is not None
            self.assertEqual(len(tracks), 1)
            self.assertEqual(tracks[0]["length_bp"], len(expected_q0))
            source_datasets = [p["dataset"] for p in tracks[0]["parts"] if p["kind"] == "source"]
            self.assertEqual(source_datasets, ["DS1_hifiasm", "DS3_verkko", "DS1_hifiasm"])

    def test_p1_b1_fragmented_shard_pile_backfill_is_never_injected_post_select(self):
        """P1-B1 regression: 20 fragmented 60 kb shards covering 1.1 Mb (44%) of a 2.5 Mb slot
        on a 100 Mb chromosome (+1.1% cov for +20 gaps) fail select() gap-efficiency gating and
        must NEVER be re-injected after guarded_select (neither on a lower-gap winner nor on raw_leader).
        """
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ref_len = 100_000_000
            refs = {"chr1": ref_len}

            # DS1: 2 components (1 gap), 97.0 Mb oriented, with one 2.5 Mb interior slot [50.0M, 52.5M]
            paf_ds1 = root / "ds1.paf"
            paf_ds1.write_text(
                f"d1_left\t50000000\t0\t50000000\t+\tchr1\t{ref_len}\t0\t50000000\t49990000\t50000000\t60\tcg:Z:50000000=\n"
                f"d1_right\t47000000\t0\t47000000\t+\tchr1\t{ref_len}\t52500000\t99500000\t46990000\t47000000\t60\tcg:Z:47000000=\n",
                encoding="utf-8",
            )

            # DS2: 20 fragmented 60 kb shards inside [50.0M, 52.5M] (total 1.20 Mb, net 1.10+ Mb >= 500 kb & >= 40%)
            # plus fragmented flanking pieces (total 98.2 Mb, 24 gaps -> loses to DS1's 1 gap under 5% cap,
            # so DS1 has fewer gaps than raw_leader if DS2 were ahead, AND when DS1 IS raw_leader!).
            ds2_rows: list[str] = []
            ds2_seqs: dict[tuple[str, str], _VirtualSeq] = {}
            for i in range(20):
                rs = 50_050_000 + i * 115_000
                re_ = rs + 60_000
                name = f"d2_shard_{i:02d}"
                ds2_seqs[("DS2", name)] = _VirtualSeq(60_000, "C")
                ds2_rows.append(
                    f"{name}\t60000\t0\t60000\t+\tchr1\t{ref_len}\t{rs}\t{re_}\t59950\t60000\t60\tcg:Z:60000="
                )
            paf_ds2 = root / "ds2.paf"
            paf_ds2.write_text("\n".join(ds2_rows) + "\n", encoding="utf-8")

            # DS3: higher-gap dataset (10 gaps, 98.5 Mb) so DS1 (1 gap) has cand.gaps < raw_leader.gaps
            # if DS3 were ahead, and loses to DS1 (+1.5% <= 5% cap).
            ds3_rows: list[str] = []
            ds3_seqs: dict[tuple[str, str], _VirtualSeq] = {}
            for i in range(11):
                rs = i * 9_000_000
                re_ = min(ref_len, rs + 8_950_000)
                ln = re_ - rs
                name = f"d3_ctg_{i:02d}"
                ds3_seqs[("DS3", name)] = _VirtualSeq(ln, "G")
                ds3_rows.append(
                    f"{name}\t{ln}\t0\t{ln}\t+\tchr1\t{ref_len}\t{rs}\t{re_}\t{ln - 1000}\t{ln}\t60\tcg:Z:{ln}="
                )
            paf_ds3 = root / "ds3.paf"
            paf_ds3.write_text("\n".join(ds3_rows) + "\n", encoding="utf-8")

            seqs = {
                ("DS1", "d1_left"): _VirtualSeq(50_000_000, "A"),
                ("DS1", "d1_right"): _VirtualSeq(47_000_000, "A"),
                **ds2_seqs,
                **ds3_seqs,
            }
            informative = {k: (Interval(0, len(v)),) for k, v in seqs.items()}

            built = build_backbone(
                root,
                refs,
                {"DS1": paf_ds1, "DS2": paf_ds2, "DS3": paf_ds3},
                seqs,
                set(seqs),
                informative=informative,
            )
            search = built.decisions["searches"]["chr1"]
            self.assertEqual(search["dataset"], "DS1")
            self.assertNotIn("hybrid_slots", search)
            slices = search["path"]["slices"]
            self.assertEqual(
                [(s["source"]["dataset"], s["source"]["contig"]) for s in slices],
                [("DS1", "d1_left"), ("DS1", "d1_right")],
            )
            self.assertEqual(search["oriented_ref_bp"], 97_000_000)
            alt_ds1 = next(a for a in search["selection"]["alternatives"] if a["dataset"] == "DS1")
            self.assertEqual(alt_ds1["components"], 2)
            self.assertEqual(alt_ds1["gaps"], 1)
            self.assertEqual(alt_ds1["oriented_ref_bp"], 97_000_000)

    def test_p2_b1_manual_breakpoints_targeting_excluded_secondary_ref_fails_early(self):
        """P2-B1: Manual --q0-breakpoints referencing excluded chrUn must fail early in lgz_prepare_inputs."""
        with tempfile.TemporaryDirectory() as tmp:
            f = EvidenceFixture({"chr1": 1_000_000, "chrUn_001": 100_000})
            c1 = f.source("ctg1", _fast_dna(600_000, 8101), "DS1_hifiasm")
            f.ref(c1, (0, 600_000), (0, 600_000), chromosome="chr1", strand="+")
            c2 = f.source("vk1", _fast_dna(600_000, 8102), "DS2_verkko")
            f.ref(c2, (0, 600_000), (0, 600_000), chromosome="chr1", strand="+")
            c3 = f.source("fl1", _fast_dna(600_000, 8103), "DS3_flye")
            f.ref(c3, (0, 600_000), (0, 600_000), chromosome="chr1", strand="+")

            root = complete_workspace(f, Path(tmp))
            hashes = {
                ds: sha256_file(root / f"data/datasets/{ds}.fa")
                for ds in ("DS1_hifiasm", "DS2_verkko", "DS3_flye")
            }
            bad_cert = {
                "schema": SCHEMA,
                "reference_sha256": sha256_file(root / "data/reference/ref.fa"),
                "junctions": [
                    {
                        "dataset": "DS1_hifiasm",
                        "contig": "ctg1",
                        "source_fasta_sha256": hashes["DS1_hifiasm"],
                        "paf_sha256": sha256_file(root / "runs/DS1_hifiasm_vs_ref/result.paf"),
                        "left": {"target": "chr1", "strand": "+", "edge": 300_000},
                        "right": {"target": "chrUn_001", "strand": "+", "edge": 301_000},
                        "shared_junction": False,
                        "opposing_assemblies": [
                            {
                                "dataset": "DS2_verkko",
                                "method": "verkko",
                                "fasta_sha256": hashes["DS2_verkko"],
                                "left_contig": "vk1",
                                "right_contig": "vk1",
                            },
                            {
                                "dataset": "DS3_flye",
                                "method": "flye",
                                "fasta_sha256": hashes["DS3_flye"],
                                "left_contig": "fl1",
                                "right_contig": "fl1",
                            },
                        ],
                        "assay": {
                            "libraries": ["a" * 64],
                            "evidence_sha256": "b" * 64,
                            "powered": True,
                            "credible_spans": 0,
                            "left_controls": 8,
                            "right_controls": 8,
                            "left_alternative": 5,
                            "right_alternative": 5,
                        },
                    }
                ],
            }
            cert_path = root.parent / "chrun_cert.json"
            cert_path.write_text(json.dumps(bad_cert), encoding="utf-8")

            proc = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    str(TOOL),
                    "--server-dir",
                    str(root),
                    "--threads",
                    "1",
                    "--q0-breakpoints",
                    str(cert_path),
                ],
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("invalid arm", proc.stderr + proc.stdout)


class CentromericCollapseAndAllelicHiFiGateTests(unittest.TestCase):
    def _review_junction(
        self,
        *,
        kind: str | None,
        right_target: str,
        spans: int,
        lc: int,
        rc: int,
        la: int,
        ra: int,
    ):
        ref_hash = "0" * 64
        fa_hashes = {"DS1": "1" * 64, "DS2": "2" * 64, "DS3": "3" * 64}
        paf_hashes = {"DS1": "4" * 64, "DS2": "5" * 64, "DS3": "6" * 64}
        lengths = {
            ("DS1", "ptg12"): 100_000,
            ("DS2", "vk1"): 100_000,
            ("DS2", "vk2"): 100_000,
            ("DS3", "fl1"): 100_000,
            ("DS3", "fl2"): 100_000,
        }
        doc = {
            "schema": SCHEMA,
            "reference_sha256": ref_hash,
            "junctions": [
                {
                    "dataset": "DS1",
                    "contig": "ptg12",
                    "source_fasta_sha256": fa_hashes["DS1"],
                    "paf_sha256": paf_hashes["DS1"],
                    **({"kind": kind} if kind is not None else {}),
                    "left": {"target": "chr1", "strand": "+", "edge": 40_000},
                    "right": {"target": right_target, "strand": "+", "edge": 42_000},
                    "shared_junction": False,
                    "opposing_assemblies": [
                        {
                            "dataset": "DS2",
                            "method": "verkko",
                            "fasta_sha256": fa_hashes["DS2"],
                            "left_contig": "vk1",
                            "right_contig": "vk2",
                        },
                        {
                            "dataset": "DS3",
                            "method": "flye",
                            "fasta_sha256": fa_hashes["DS3"],
                            "left_contig": "fl1",
                            "right_contig": "fl2",
                        },
                    ],
                    "assay": {
                        "libraries": ["a" * 64],
                        "evidence_sha256": "b" * 64,
                        "powered": True,
                        "credible_spans": spans,
                        "left_controls": lc,
                        "right_controls": rc,
                        "left_alternative": la,
                        "right_alternative": ra,
                    },
                }
            ],
        }
        return review(doc, ref_hash, fa_hashes, paf_hashes, lengths, {"chr1", "chr2"})

    def test_review_centromeric_collapse_vs_het_deletion_weak_controls_and_translocation(self):
        # 1. Centromeric internal_collapse_deletion: 1 span vs 12 controls, one-sided alt (la=1, ra=10) -> ADMITTED!
        cuts_ok, diags_ok = self._review_junction(
            kind=INTERNAL_COLLAPSE_KIND, right_target="chr1", spans=1, lc=12, rc=12, la=1, ra=10
        )
        self.assertEqual(cuts_ok, {("DS1", "ptg12"): [(40_000, 42_000)]})
        self.assertEqual(diags_ok[0]["status"], "certified_misjoin")

        # 2. Heterozygous deletion control: 5 spans vs 10 controls -> REJECTED (protected)!
        cuts_het, diags_het = self._review_junction(
            kind=INTERNAL_COLLAPSE_KIND, right_target="chr1", spans=5, lc=10, rc=10, la=5, ra=5
        )
        self.assertEqual(cuts_het, {})
        self.assertEqual(diags_het[0]["status"], "protected")

        # 3. Single spanning read with weak controls (lc=6, rc=12 -> min < 10) -> REJECTED (protected)!
        cuts_weak, diags_weak = self._review_junction(
            kind=INTERNAL_COLLAPSE_KIND, right_target="chr1", spans=1, lc=6, rc=12, la=6, ra=6
        )
        self.assertEqual(cuts_weak, {})
        self.assertEqual(diags_weak[0]["status"], "protected")

        # 4. Cross-chromosome translocation with spans=1, lc=20, rc=20 -> STILL REJECTED (protected)!
        cuts_tr, diags_tr = self._review_junction(
            kind=None, right_target="chr2", spans=1, lc=20, rc=20, la=10, ra=10
        )
        self.assertEqual(cuts_tr, {})
        self.assertEqual(diags_tr[0]["status"], "protected")

        # 5. Cross-chromosome translocation with spans=0, one-sided alt (la=1, ra=10) -> STILL REJECTED (protected)!
        cuts_tr_alt, diags_tr_alt = self._review_junction(
            kind=None, right_target="chr2", spans=0, lc=20, rc=20, la=1, ra=10
        )
        self.assertEqual(cuts_tr_alt, {})
        self.assertEqual(diags_tr_alt[0]["status"], "protected")

    def test_allelic_hifi_is_span_tightening_preserves_short_synthetic_and_ont(self):
        from server.tools.lgz_core.q0_chimera_assay import ReadAlignment, TargetSpec, score_junction_alignments

        spec = TargetSpec(
            candidate_index=0,
            junc_id="cand0__junc",
            junc_len=104_000,
            local_a=50_000,
            local_b=52_000,
            alt_left_id=None,
            alt_left_len=0,
            local_alt_left=0,
            alt_left_source=None,
            alt_right_id=None,
            alt_right_len=0,
            local_alt_right=0,
            alt_right_source=None,
        )
        # 1. Homeologous 15 kb HiFi read with 95% identity (< 0.985) -> NOT a credible span
        r_div = ReadAlignment("r_div", 15_000, 0, 15_000, "+", "cand0__junc", 104_000, 44_000, 59_000, 14_250, 15_000, 60)
        # 2. 15 kb HiFi read with short 1 kb left anchor (< 2 kb for qlen >= 10 kb) -> NOT a credible span
        r_anch = ReadAlignment("r_anch", 15_000, 0, 15_000, "+", "cand0__junc", 104_000, 49_000, 64_000, 14_950, 15_000, 60)
        # 3. 15 kb HiFi read with 10% clip (> 5%) -> NOT a credible span
        r_clip = ReadAlignment("r_clip", 15_000, 1_500, 15_000, "+", "cand0__junc", 104_000, 44_000, 57_500, 13_450, 13_500, 60)
        m_rej = score_junction_alignments(
            spec, [r_div, r_anch, r_clip], library_hashes=["a" * 64], library_presets=["map-hifi"]
        )
        self.assertEqual(m_rej.credible_spans, 0)

        # 4. True allelic 15 kb HiFi read (99.3% identity, 6 kb anchor, 0% clip) -> credible_spans == 1
        r_true = ReadAlignment("r_true", 15_000, 0, 15_000, "+", "cand0__junc", 104_000, 44_000, 59_000, 14_900, 15_000, 60)
        m_true = score_junction_alignments(
            spec, [r_true], library_hashes=["a" * 64], library_presets=["map-hifi"]
        )
        self.assertEqual(m_true.credible_spans, 1)

        # 5. Compact synthetic < 10 kb HiFi read with 600 bp anchor (>= 500 bp) -> still credible_spans == 1
        r_short = ReadAlignment("r_short", 3_200, 0, 3_200, "+", "cand0__junc", 104_000, 49_400, 52_600, 3_190, 3_200, 60)
        m_short = score_junction_alignments(
            spec, [r_short], library_hashes=["a" * 64], library_presets=["map-hifi"]
        )
        self.assertEqual(m_short.credible_spans, 1)

        # 6. ONT 15 kb read with 85% identity, 600 bp anchor, 20% clip -> ONT thresholds unchanged (credible_spans == 1)
        r_ont = ReadAlignment("r_ont", 15_000, 3_000, 15_000, "+", "cand0__junc", 104_000, 49_400, 61_400, 10_200, 12_000, 60)
        m_ont = score_junction_alignments(
            spec, [r_ont], library_hashes=["a" * 64], library_presets=["map-ont"]
        )
        self.assertEqual(m_ont.credible_spans, 1)

    def test_centromeric_collapse_200kb_low_complexity_left_shoulder_and_one_chimeric_span(self):
        """Real minimap2 end-to-end simulation of 02_ZS11 A01 centromeric internal collapse:
        - 200 kb tandem satellite left shoulder immediately before breakpoint (low complexity < 0.35)
        - Unique cis-control sequence 225 kb outward on the left arm (rescued via cand0__ctrlL)
        - 1 chimeric spanning read vs 12 cis-controls on each side (>= 10x depletion)
        - One-sided alternative support (la <= 1 on centromeric edge, ra >= 10 on unique right edge)
        -> ADMITTED ('certified_misjoin'), whereas a 5-span heterozygous deletion is REJECTED ('protected').
        """
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "cen_ws"
            chr1_len = 2_200_000
            chr1_base = _fast_dna(chr1_len, 9401)

            # Embed a 200 kb tandem 176 bp centromeric satellite array at chr1[300k..500k]
            monomer = _fast_dna(176, 9402)
            sat_200k = (monomer * (200_000 // 176 + 2))[:200_000]
            chr1_seq = chr1_base[:300_000] + sat_200k + chr1_base[500_000:]

            # DS1_hifiasm: ptg_cen spans chr1[200k..500k] (100k unique + 200k satellite!) + 1k spacer + chr1[1_700k..2_000k]
            # Skipped Ref interval: chr1[500k..1_700k] (1.20 Mb >= 1 Mb).
            # Breakpoint on ptg_cen is [300_000, 301_000]; unique left cis-control sits at ptg_cen[50k..100k] (offset 225k).
            arm1 = chr1_seq[200_000:500_000]  # 300 kb (last 200 kb is satellite)
            spacer = _fast_dna(1_000, 9403)
            arm2 = chr1_seq[1_700_000:2_000_000]  # 300 kb unique
            ptg_seq = arm1 + spacer + arm2
            ptg_len = len(ptg_seq)  # 601_000

            ref_fa = root / "data/reference/ref.fa"
            write_fasta(ref_fa, [("chr1", chr1_seq)])
            _write_fai(ref_fa)
            ds1_fa = root / "data/datasets/DS1_hifiasm.fa"
            ds2_fa = root / "data/datasets/DS2_verkko.fa"
            ds3_fa = root / "data/datasets/DS3_flye.fa"
            write_fasta(ds1_fa, [("ptg_cen", ptg_seq)])
            _write_fai(ds1_fa)
            write_fasta(ds2_fa, [("vk_chr1", chr1_seq)])
            _write_fai(ds2_fa)
            write_fasta(
                ds3_fa,
                [("fl_1", chr1_seq[:1_150_000]), ("fl_2", chr1_seq[1_100_000:])],
            )
            _write_fai(ds3_fa)

            def write_paf(ds_name: str, lines: list[str]) -> None:
                p = root / "runs" / f"{ds_name}_vs_ref" / "result.paf"
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text("\n".join(lines) + "\n", encoding="utf-8")

            write_paf(
                "DS1_hifiasm",
                [
                    f"ptg_cen\t{ptg_len}\t0\t300000\t+\tchr1\t{chr1_len}\t200000\t500000\t300000\t300000\t60\tcg:Z:300000=",
                    f"ptg_cen\t{ptg_len}\t301000\t601000\t+\tchr1\t{chr1_len}\t1700000\t2000000\t300000\t300000\t60\tcg:Z:300000=",
                ],
            )
            write_paf(
                "DS2_verkko",
                [f"vk_chr1\t{chr1_len}\t0\t{chr1_len}\t+\tchr1\t{chr1_len}\t0\t{chr1_len}\t{chr1_len}\t{chr1_len}\t60\tcg:Z:{chr1_len}="],
            )
            write_paf(
                "DS3_flye",
                [
                    f"fl_1\t1150000\t0\t1150000\t+\tchr1\t{chr1_len}\t0\t1150000\t1150000\t1150000\t60\tcg:Z:1150000=",
                    f"fl_2\t1100000\t0\t1100000\t+\tchr1\t{chr1_len}\t1100000\t2200000\t1100000\t1100000\t60\tcg:Z:1100000=",
                ],
            )
            meta = root / "metadata"
            meta.mkdir(parents=True, exist_ok=True)
            (meta / "reference.tsv").write_text(
                "fasta_relpath\tfai_relpath\ndata/reference/ref.fa\tdata/reference/ref.fa.fai\n",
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
                min_arm_bp=250_000,
                min_subblock_bp=100_000,
                internal_jump_min_ref_gap_bp=1_000_000,
                internal_jump_min_block_bp=250_000,
                internal_jump_max_q_gap_bp=50_000,
            )

            # 12 outward left cis-control reads around chr1:275_000 (ptg:75_000 = a - 225_000),
            # 12 right control reads around chr1:1_716_000 (ptg:316_000 = b + 15_000),
            # 10 right-alternative reads spanning chr1:1_700_000 (0 left-alt reads on centromeric edge!),
            # PLUS 1 single chimeric read spanning ptg[293_000..308_000]!
            cen_ivs: list[tuple[str, int, int, str]] = []
            for i in range(12):
                off = i * 350
                st = "+" if i % 2 == 0 else "-"
                cen_ivs.append(("chr1", 267_000 + off, 282_000 + off, st))
                cen_ivs.append(("chr1", 1_708_000 + off, 1_723_000 + off, st))
            for i in range(10):
                off = i * 350
                st = "+" if i % 2 == 0 else "-"
                cen_ivs.append(("chr1", 1_692_000 + off, 1_707_000 + off, st))
            cen_ivs.append(("ptg_cen", 293_000, 308_000, "+"))

            reads_cen = _sample_reads(
                {"chr1": chr1_seq, "ptg_cen": ptg_seq},
                cen_ivs,
                Path(tmp) / "HiFi_cen_collapse.fa",
            )
            cert, report = generate_q0_breakpoints_certificate(
                root,
                [reads_cen],
                preset="map-hifi",
                threads=2,
                work_dir=Path(tmp) / "work_cen",
                chimera_config=cfg,
                short_circuit_no_opposing=True,
            )
            assert cert is not None
            self.assertEqual(report["admitted_contigs"], {"DS1_hifiasm:ptg_cen": [[300_000, 301_000]]})
            assay = cert["junctions"][0]["assay"]
            self.assertTrue(assay["powered"])
            self.assertLessEqual(assay["credible_spans"], 1)
            self.assertGreaterEqual(assay["left_controls"], 10)
            self.assertGreaterEqual(assay["right_controls"], 10)
            self.assertEqual(assay["left_alternative"], 0)
            self.assertGreaterEqual(assay["right_alternative"], 6)
            self.assertIsNone(report["assessments"][0]["assay"]["repeat_breaker_reason"])

            # Now simulate a heterozygous deletion: 5 spanning reads across ptg[293k..308k] -> MUST BE PROTECTED!
            het_ivs = list(cen_ivs) + [
                ("ptg_cen", 293_000 + i * 300, 308_000 + i * 300, "+" if i % 2 == 0 else "-")
                for i in range(1, 5)
            ]
            reads_het = _sample_reads(
                {"chr1": chr1_seq, "ptg_cen": ptg_seq},
                het_ivs,
                Path(tmp) / "HiFi_cen_het.fa",
            )
            cert_h, report_h = generate_q0_breakpoints_certificate(
                root,
                [reads_het],
                preset="map-hifi",
                threads=2,
                work_dir=Path(tmp) / "work_cen_het",
                chimera_config=cfg,
                short_circuit_no_opposing=True,
            )
            assert cert_h is not None
            self.assertGreaterEqual(cert_h["junctions"][0]["assay"]["credible_spans"], 2)
            self.assertEqual(report_h["admitted_contigs"], {})
            self.assertEqual(report_h["review_diagnostics"][0]["status"], "protected")


class HybridSlotContinuityRankingTests(unittest.TestCase):
    """Tests for capped continuity penalty in hybrid_slot_backfill() donor ranking."""

    REF_LEN = 50_000_000
    SLOT_START = 16_000_000
    SLOT_END = 33_870_000
    SLOT_WIDTH = SLOT_END - SLOT_START  # 17_870_000 bp (17.87 Mb)

    def _run_slot_competition(
        self,
        donors: list[tuple[str, list[tuple[str, int, int, int]]]],
        *,
        extra_informative: dict[tuple[str, str], tuple[Interval, ...]] | None = None,
    ) -> dict:
        """Build a 50 Mb chr1 where DS_MAIN leaves a 17.87 Mb interior slot [16.00M, 33.87M).

        ``donors`` is a list of ``(dataset_name, [(contig_name, ref_start, ref_end, contig_len), ...])``.
        """
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            refs = {"chr1": self.REF_LEN}
            paf_main = root / "ds_main.paf"
            left_len = self.SLOT_START
            right_len = self.REF_LEN - self.SLOT_END
            paf_main.write_text(
                f"m_left\t{left_len}\t0\t{left_len}\t+\tchr1\t{self.REF_LEN}\t0\t{self.SLOT_START}\t{left_len - 1000}\t{left_len}\t60\tcg:Z:{left_len}=\n"
                f"m_right\t{right_len}\t0\t{right_len}\t+\tchr1\t{self.REF_LEN}\t{self.SLOT_END}\t{self.REF_LEN}\t{right_len - 1000}\t{right_len}\t60\tcg:Z:{right_len}=\n",
                encoding="utf-8",
            )
            pafs: dict[str, Path] = {"DS_MAIN": paf_main}
            seqs: dict[tuple[str, str], _VirtualSeq] = {
                ("DS_MAIN", "m_left"): _VirtualSeq(left_len, "A"),
                ("DS_MAIN", "m_right"): _VirtualSeq(right_len, "A"),
            }
            for ds_idx, (ds_name, items) in enumerate(donors):
                base = ("C", "G", "T")[ds_idx % 3]
                rows: list[str] = []
                for ctg_name, rs, re_, ctg_len in items:
                    span = re_ - rs
                    seqs[(ds_name, ctg_name)] = _VirtualSeq(ctg_len, base)
                    rows.append(
                        f"{ctg_name}\t{ctg_len}\t0\t{span}\t+\tchr1\t{self.REF_LEN}\t{rs}\t{re_}\t{span - 1000}\t{span}\t60\tcg:Z:{span}="
                    )
                paf_path = root / f"{ds_name}.paf"
                paf_path.write_text("\n".join(rows) + "\n", encoding="utf-8")
                pafs[ds_name] = paf_path

            informative: dict[tuple[str, str], tuple[Interval, ...]] = {
                k: (Interval(0, len(v)),) for k, v in seqs.items()
            }
            if extra_informative:
                informative.update(extra_informative)

            built = build_backbone(root, refs, pafs, seqs, set(seqs), informative=informative)
            return built.decisions["searches"]["chr1"]

    def test_constants_and_single_intact_92pct_beats_13_fragment_95pct_while_79pct_does_not(self):
        self.assertEqual(HYBRID_SLOT_GAP_PENALTY_PCT, 1)
        self.assertEqual(HYBRID_SLOT_MAX_GAP_PENALTY_PCT, 5)

        # 13-fragment donor: 13 * 1.30 Mb = 16.90 Mb / 17.87 Mb = 94.57%, 13 gaps ->
        # extra_gaps = 12, capped at 5% = 893_500 bp penalty -> effective = 16_006_500
        frag13_items = []
        for i in range(13):
            rs = self.SLOT_START + i * 1_375_000
            re_ = rs + 1_300_000
            frag13_items.append((f"f13_{i:02d}", rs, re_, 1_300_000))
        frag13 = ("DS_FRAG13", frag13_items)
        expected_cap_pen = HYBRID_SLOT_MAX_GAP_PENALTY_PCT * self.SLOT_WIDTH // 100

        # 1. Single intact contig covering 92% (16.44 Mb): 16_440_000 > 16_006_500 -> intact WINS!
        intact_92 = ("DS_INTACT92", [("intact_92", self.SLOT_START, self.SLOT_START + 16_440_000, 16_440_000)])
        for order in ([frag13, intact_92], [intact_92, frag13]):
            search = self._run_slot_competition(order)
            self.assertEqual(search["dataset"], "DS_MAIN")
            self.assertEqual(len(search["hybrid_slots"]), 1)
            slot0 = search["hybrid_slots"][0]
            self.assertEqual(slot0["donor_dataset"], "DS_INTACT92")
            self.assertEqual(slot0["net_ref_gain_bp"], 16_440_000)
            self.assertEqual(slot0["gap_penalty_bp"], 0)
            self.assertEqual(slot0["effective_slot_gain_bp"], 16_440_000)
            self.assertEqual(slot0["added_gaps"], 1)

        # 2. Single intact contig covering only 79% (14.16 Mb, missing 2.74 Mb = 15.3% of the arm):
        # 5% cap ensures we NEVER sacrifice 15.3% of a chromosome arm to save gaps -> 95% donor WINS!
        intact_79 = ("DS_INTACT79", [("intact_79", self.SLOT_START, self.SLOT_START + 14_160_000, 14_160_000)])
        for order in ([frag13, intact_79], [intact_79, frag13]):
            search = self._run_slot_competition(order)
            slot0 = search["hybrid_slots"][0]
            self.assertEqual(slot0["donor_dataset"], "DS_FRAG13")
            self.assertEqual(slot0["net_ref_gain_bp"], 16_900_000)
            self.assertEqual(slot0["gap_penalty_bp"], expected_cap_pen)
            self.assertEqual(slot0["effective_slot_gain_bp"], 16_900_000 - expected_cap_pen)
            self.assertEqual(slot0["added_gaps"], 13)

    def test_multi_contig_95pct_cap_saturation_at_5pct(self):
        # 5-contig high-coverage donor: 5 * 3_395_300 = 16_976_500 bp (95.0%), 5 gaps ->
        # extra_gaps = 4 -> 4% penalty = 714_800 -> effective = 16_261_700 > 15_189_500 (85% single)
        incomplete_85 = (
            "DS_INC85",
            [("inc85_0", self.SLOT_START, self.SLOT_START + 15_189_500, 15_189_500)],
        )
        five_items = []
        for i in range(5):
            rs = self.SLOT_START + i * 3_570_000
            re_ = rs + 3_395_300
            five_items.append((f"c5_{i}", rs, re_, 3_395_300))
        five_donor = ("DS_FIVE", five_items)

        expected_five_pen = 4 * self.SLOT_WIDTH // 100
        for order in ([incomplete_85, five_donor], [five_donor, incomplete_85]):
            search = self._run_slot_competition(order)
            self.assertEqual(search["dataset"], "DS_MAIN")
            slot0 = search["hybrid_slots"][0]
            self.assertEqual(slot0["donor_dataset"], "DS_FIVE")
            self.assertEqual(slot0["net_ref_gain_bp"], 16_976_500)
            self.assertEqual(slot0["gap_penalty_bp"], expected_five_pen)
            self.assertEqual(slot0["effective_slot_gain_bp"], 16_976_500 - expected_five_pen)
            self.assertEqual(slot0["added_gaps"], 5)

        # Directly verify 5% cap saturation: a 15-contig 95% donor (extra_gaps=14, would be 14%
        # uncapped) is capped at 5% (893_500 bp) -> effective 16_082_000 > 15_189_500 (85% single),
        # whereas uncapped 14% would drop it to 14_473_700 < 15_189_500.
        fifteen_items = []
        for i in range(15):
            rs = self.SLOT_START + i * 1_190_000
            re_ = rs + 1_131_700
            fifteen_items.append((f"c15_{i:02d}", rs, re_, 1_131_700))
        fifteen_donor = ("DS_FIFTEEN", fifteen_items)
        expected_cap_pen = HYBRID_SLOT_MAX_GAP_PENALTY_PCT * self.SLOT_WIDTH // 100

        for order in ([incomplete_85, fifteen_donor], [fifteen_donor, incomplete_85]):
            search = self._run_slot_competition(order)
            slot0 = search["hybrid_slots"][0]
            self.assertEqual(slot0["donor_dataset"], "DS_FIFTEEN")
            self.assertEqual(slot0["gap_penalty_bp"], expected_cap_pen)
            self.assertEqual(slot0["effective_slot_gain_bp"], 16_975_500 - expected_cap_pen)
            self.assertEqual(slot0["added_gaps"], 15)

    def test_single_contig_16_85mb_beats_two_contig_16_90mb_by_continuity(self):
        single = ("DS_SINGLE", [("s1", self.SLOT_START, self.SLOT_START + 16_850_000, 16_850_000)])
        two = (
            "DS_TWO",
            [
                ("t1", self.SLOT_START, self.SLOT_START + 8_450_000, 8_450_000),
                ("t2", self.SLOT_START + 8_550_000, self.SLOT_START + 17_000_000, 8_450_000),
            ],
        )

        for order in ([two, single], [single, two]):
            search = self._run_slot_competition(order)
            self.assertEqual(search["dataset"], "DS_MAIN")
            slot0 = search["hybrid_slots"][0]
            self.assertEqual(slot0["donor_dataset"], "DS_SINGLE")
            self.assertEqual(slot0["net_ref_gain_bp"], 16_850_000)
            self.assertEqual(slot0["gap_penalty_bp"], 0)
            self.assertEqual(slot0["effective_slot_gain_bp"], 16_850_000)
            self.assertEqual(slot0["added_gaps"], 1)

    def test_internal_n_gaps_on_single_scaffold_penalized_identically_to_multi_contig_breaks(self):
        # Single scaffolded contig covering 16.90 Mb with 12 internal N-gaps (13 informative segments)
        # -> added_gaps = 1 + 12 = 13, capped 5% penalty (893_500 bp) -> effective 16_006_500 < 16.44 Mb intact.
        scaff12_len = 16_900_000
        scaff12 = ("DS_SCAFF12", [("scaff12", self.SLOT_START, self.SLOT_START + scaff12_len, scaff12_len)])
        scaff12_segments = tuple(
            Interval(i * 1_300_000, i * 1_300_000 + 1_299_000) for i in range(13)
        )
        intact = ("DS_INTACT92", [("intact_92", self.SLOT_START, self.SLOT_START + 16_440_000, 16_440_000)])

        for order in ([scaff12, intact], [intact, scaff12]):
            search = self._run_slot_competition(
                order,
                extra_informative={("DS_SCAFF12", "scaff12"): scaff12_segments},
            )
            slot0 = search["hybrid_slots"][0]
            self.assertEqual(slot0["donor_dataset"], "DS_INTACT92")
            self.assertEqual(slot0["added_gaps"], 1)

        # Verify exact penalty parity between a 1-contig donor with 1 internal N-gap and a 2-contig donor
        # of identical 16.90 Mb slot gain (both must have added_gaps=2 and identical penalty/effective gain).
        scaff1_len = 16_900_000
        scaff1 = ("DS_SCAFF1", [("scaff1", self.SLOT_START, self.SLOT_START + scaff1_len, scaff1_len)])
        scaff1_segments = (Interval(0, 8_449_000), Interval(8_450_000, scaff1_len))
        two = (
            "DS_TWO",
            [
                ("t1", self.SLOT_START, self.SLOT_START + 8_450_000, 8_450_000),
                ("t2", self.SLOT_START + 8_550_000, self.SLOT_START + 17_000_000, 8_450_000),
            ],
        )

        search_scaff1 = self._run_slot_competition(
            [scaff1],
            extra_informative={("DS_SCAFF1", "scaff1"): scaff1_segments},
        )
        search_two = self._run_slot_competition([two])
        slot_scaff1 = search_scaff1["hybrid_slots"][0]
        slot_two = search_two["hybrid_slots"][0]
        expected_one_extra_pen = HYBRID_SLOT_GAP_PENALTY_PCT * self.SLOT_WIDTH // 100
        self.assertEqual(slot_scaff1["added_gaps"], 2)
        self.assertEqual(slot_two["added_gaps"], 2)
        self.assertEqual(slot_scaff1["gap_penalty_bp"], expected_one_extra_pen)
        self.assertEqual(slot_scaff1["gap_penalty_bp"], slot_two["gap_penalty_bp"])
        self.assertEqual(slot_scaff1["effective_slot_gain_bp"], 16_900_000 - expected_one_extra_pen)
        self.assertEqual(slot_scaff1["effective_slot_gain_bp"], slot_two["effective_slot_gain_bp"])

        # And a gapless 16.85 Mb single contig beats the 1-internal-N-gap 16.90 Mb scaffold.
        single = ("DS_SINGLE", [("s1", self.SLOT_START, self.SLOT_START + 16_850_000, 16_850_000)])
        search_vs_single = self._run_slot_competition(
            [scaff1, single],
            extra_informative={("DS_SCAFF1", "scaff1"): scaff1_segments},
        )
        self.assertEqual(search_vs_single["hybrid_slots"][0]["donor_dataset"], "DS_SINGLE")

    def test_hybrid_slot_skips_interval_already_covered_by_opposite_strand_arm(self):
        """Opposite-strand trusted arm carried on a mounted contig must block duplicate backfill."""
        ref_len = 64_000_000
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            refs = {"chr4": ref_len}
            # DS_MAIN mirrors 06_Mishima-AB NC_141024.2:
            # - m_left covers [0, 35.0M) on '-'
            # - m_mid covers [39.0M, 48.0M) on '-'
            # - m_carry covers [48.0M, 59.0M) on '-' (primary) AND carries [35.2M, 38.8M) on '+'
            # - terminal [59.0M, 64.0M) is genuinely missing and MUST still be filled by aux_term
            paf_main = root / "ds_main.paf"
            paf_main.write_text(
                f"m_left\t35000000\t0\t35000000\t-\tchr4\t{ref_len}\t0\t35000000\t34990000\t35000000\t60\tcg:Z:35000000=\n"
                f"m_mid\t9000000\t0\t9000000\t-\tchr4\t{ref_len}\t39000000\t48000000\t8990000\t9000000\t60\tcg:Z:9000000=\n"
                f"m_carry\t14600000\t0\t3600000\t+\tchr4\t{ref_len}\t35200000\t38800000\t3590000\t3600000\t60\tcg:Z:3600000=\n"
                f"m_carry\t14600000\t3600000\t14600000\t-\tchr4\t{ref_len}\t48000000\t59000000\t10990000\t11000000\t60\tcg:Z:11000000=\n",
                encoding="utf-8",
            )
            paf_aux = root / "ds_aux.paf"
            paf_aux.write_text(
                f"aux_dup\t3600000\t0\t3600000\t-\tchr4\t{ref_len}\t35200000\t38800000\t3590000\t3600000\t60\tcg:Z:3600000=\n"
                f"aux_term\t4900000\t0\t4900000\t+\tchr4\t{ref_len}\t59000000\t63900000\t4890000\t4900000\t60\tcg:Z:4900000=\n",
                encoding="utf-8",
            )
            pafs = {"DS_MAIN": paf_main, "DS_AUX": paf_aux}
            seqs = {
                ("DS_MAIN", "m_left"): _VirtualSeq(35_000_000, "A"),
                ("DS_MAIN", "m_mid"): _VirtualSeq(9_000_000, "A"),
                ("DS_MAIN", "m_carry"): _VirtualSeq(14_600_000, "A"),
                ("DS_AUX", "aux_dup"): _VirtualSeq(3_600_000, "C"),
                ("DS_AUX", "aux_term"): _VirtualSeq(4_900_000, "C"),
            }
            informative = {k: (Interval(0, len(v)),) for k, v in seqs.items()}
            built = build_backbone(root, refs, pafs, seqs, set(seqs), informative=informative)
            search = built.decisions["searches"]["chr4"]
            self.assertEqual(search["dataset"], "DS_MAIN")
            hslots = search.get("hybrid_slots") or []
            # Only the genuinely missing terminal_right slot [59M, 64M) is filled;
            # the [35M, 39M) interior slot already covered by m_carry's '+' arm is NOT duplicated!
            self.assertEqual(len(hslots), 1)
            self.assertEqual(hslots[0]["slot_kind"], "terminal_right")
            self.assertEqual([c["contig"] for c in hslots[0]["contigs"]], ["aux_term"])


class WideBracketIntraAndOntFallbackTests(unittest.TestCase):
    """Tests for wide-bracket intra-rearrangement discovery, interior pocket filtering, and ONT fallback."""

    def test_adaptive_junction_flank_powers_proximal_ont_controls(self):
        rng = random.Random(378)
        seqs = {("asm", "q"): "".join(rng.choices("ACGT", k=400_000))}
        witnesses = []
        for ds in ("verkko", "flye"):
            for name in ("L", "R"):
                seqs[ds, name] = "".join(rng.choices("ACGT", k=100_000))
            witnesses.append(q0_chimera_assay.OpposingWitness(
                ds, ds, "L", "R", 50_000, 50_000, 100_000, 100_000,
                50_000, 50_000, 0, 0, 50_000, 50_000,
            ))
        cand = q0_chimera_assay.CandidateJunction(
            "asm", "q", 400_000, "chr", "+", 150_000, 350_000, 150_000,
            "chr", "-", 188_000, 2_000_000, 212_000, .99, INTRA_REARRANGEMENT_KIND,
        )
        assessment = q0_chimera_assay.OpposingAssessment(cand, "hifi", False, (), tuple(witnesses))
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "targets.fa"
            def build(width, cfg):
                a = replace(assessment, candidate=replace(cand, right_edge=cand.left_edge + width))
                spec, = build_local_assay_targets([a], target, fasta_paths={}, sequences=seqs,
                                                   assay_config=cfg)
                return spec

            for width, cfg, flank in (
                (10_000, AssayConfig(), 35_000),
                (75_000, AssayConfig(), 100_000),
                (75_000, AssayConfig(wide_bracket_max_flank_bp=80_000), 80_000),
                (38_000, AssayConfig(wide_bracket_flank_margin_bp=5_000), 43_000),
            ):
                with self.subTest(width=width, flank=flank):
                    spec = build(width, cfg)
                    self.assertEqual((spec.local_a, spec.junc_len - spec.local_b), (flank, flank))
                    self.assertEqual((spec.alt_left_len, spec.alt_right_len), (70_000, 70_000))
                    if width == 75_000:
                        self.assertEqual((spec.ctrl_left_len, spec.ctrl_right_len), (150_000, 150_000))
            # Five 45 kb molecules entirely on each arm and three on each alternative;
            # none crosses the 38 kb bracket. Use actual target slices and exact alignments.
            spec = build(cand.bracket_bp, AssayConfig())
            self.assertEqual((spec.local_a, spec.junc_len - spec.local_b), (63_000, 63_000))
            records = []
            targets = dict(read_fasta(target))
            for side, name, start, count in (
                ("L", spec.junc_id, spec.local_a - 50_000, 5),
                ("R", spec.junc_id, spec.local_b + 5_000, 5),
                ("altL", spec.alt_left_id, 10_000, 3),
                ("altR", spec.alt_right_id, 10_000, 3),
            ):
                for i in range(count):
                    records.append((f"{side}{i}", targets[name][start + i : start + i + 45_000]))
            reads, paf = Path(tmp) / "ont.fa", Path(tmp) / "exact.paf"
            write_fasta(reads, records)
            digest = q0_chimera_assay.stream_hash_and_align_library(reads, target, paf, preset="map-ont", threads=1)
            alns, _ = q0_chimera_assay.parse_assay_paf(paf, set(targets), min_al=1000, min_identity=.80,
                                                       specs_by_target=dict.fromkeys(targets, spec))
            # Isolate the proximal path even when the same reads also align to
            # a partially overlapping outward-control window.
            proximal = [h for h in alns if h.target_id not in (spec.ctrl_left_id, spec.ctrl_right_id)]
            metrics = score_junction_alignments(spec, proximal, library_hashes=[digest], library_presets=["map-ont"])
            self.assertTrue(metrics.powered)
            self.assertEqual((metrics.credible_spans, metrics.left_controls, metrics.right_controls,
                              metrics.left_alternative, metrics.right_alternative), (0, 5, 5, 3, 3))
            hashes = {"asm": "1" * 64, "verkko": "2" * 64, "flye": "3" * 64}
            paf_hashes = {"asm": "4" * 64}
            cert = q0_chimera_assay.build_breakpoint_certificate(
                [assessment], [metrics], reference_sha256="0" * 64, fasta_hashes=hashes, paf_hashes=paf_hashes,
            )
            cuts, diagnostics = review(cert, "0" * 64, hashes, paf_hashes,
                                       {key: len(seq) for key, seq in seqs.items()}, {"chr"})
            self.assertEqual(cuts, {("asm", "q"): [cand.bracket]})
            self.assertEqual(diagnostics[0]["status"], "certified_misjoin")

    def test_wide_outward_controls_accept_noisy_ont_at_synthetic_edges_only(self):
        seq = "".join(random.Random(17).choices("ACGT", k=450_000))
        cand = q0_chimera_assay.CandidateJunction(
            "asm", "q", len(seq), "chr", "+", 200_000, 350_000, 200_000,
            "chr", "-", 238_000, 2_000_000, 212_000, .99, INTRA_REARRANGEMENT_KIND,
        )
        a = q0_chimera_assay.OpposingAssessment(cand, "hifi", False, (), ())
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "windows.fa"
            spec, = build_local_assay_targets([a], target, fasta_paths={}, sequences={("asm", "q"): seq})
            windows = dict(read_fasta(target))
            self.assertEqual(windows[spec.ctrl_left_id], seq[62_000:188_000])
            self.assertEqual(windows[spec.ctrl_right_id], seq[250_000:376_000])
            self.assertEqual((spec.local_ctrl_left, spec.local_ctrl_right), (63_000, 63_000))
            # Each 100 kb molecule has a 36 kb target-edge overhang. Include
            # both orientations, the inclusive 2 kb boundary and two near misses.
            rows = []
            for name, strand, start, end in ((spec.ctrl_left_id, "+", 60_000, 124_000),
                                             (spec.ctrl_right_id, "-", 2_000, 66_000)):
                for i in range(7):
                    delta = (1 if strand == "-" else -1) if i == 5 else 0
                    nm = 51_199 if i == 6 else 51_200  # 0.80 * 64 kb
                    rows.append(f"{name}{i}\t100000\t0\t64000\t{strand}\t{name}\t126000\t"
                                f"{start + delta}\t{end + delta}\t{nm}\t64000\t60")
            # This junction hit would span under 2 kb slack but not the original
            # span clip budget. The ONT control relaxation must not change that test.
            rows.append(f"overhang\t220000\t70000\t220000\t+\t{spec.junc_id}\t{spec.junc_len}"
                        "\t1500\t151500\t147000\t150000\t60")
            paf = Path(tmp) / "controls.paf"
            paf.write_text("\n".join(rows) + "\n")
            hits, _ = q0_chimera_assay.parse_assay_paf(
                paf, set(windows), min_al=1000, min_identity=.80,
                specs_by_target=dict.fromkeys(windows, spec), is_ont=True,
            )
            self.assertEqual(len(hits), 11)
            metrics = score_junction_alignments(spec, hits, library_hashes=["a" * 64], library_presets=["map-ont"])
            self.assertTrue(metrics.powered)
            self.assertEqual((metrics.credible_spans, metrics.left_controls, metrics.right_controls), (0, 5, 5))
            strict_hits, _ = q0_chimera_assay.parse_assay_paf(
                paf, set(windows), min_al=1000, min_identity=.80, specs_by_target=dict.fromkeys(windows, spec),
            )
            self.assertEqual(strict_hits, [])  # HiFi retains 500 bp edge slack

    def test_exact_assay_preserves_seed_poor_ont_span(self):
        # The central 2.6 kb seeds a chain. DP can extend into the error-rich tails.
        # A filter on the unextended query interval alone can discard a real span.
        ref = "".join(random.Random(25).choices("ACGT", k=71_000))
        query = list(ref[27_500:43_500])
        substitution = str.maketrans("ACGT", "CGTA")
        for i in range(0, len(query), 10):
            if not 6700 <= i < 9300:
                query[i] = query[i].translate(substitution)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tgt, reads, paf = root / "target.fa", root / "ont.fa", root / "out.paf"
            spec = TargetSpec(0, "cand0__junc", len(ref), 35_000, 36_000,
                              None, 0, 0, None, None, 0, 0, None)
            write_fasta(tgt, [(spec.junc_id, ref)])
            write_fasta(reads, [("ont-span", "".join(query))])
            digest = q0_chimera_assay.stream_hash_and_align_library(
                reads, tgt, paf, preset="map-ont", threads=1, min_chain_score=200, min_dp_score=400,
            )
            alns, _ = q0_chimera_assay.parse_assay_paf(paf, {spec.junc_id}, min_al=1000, min_identity=.80,
                                                       specs_by_target={spec.junc_id: spec})
            metrics = score_junction_alignments(spec, alns, library_hashes=[digest], library_presets=["map-ont"])
            self.assertEqual(metrics.credible_spans, 1)
            self.assertEqual(metrics.libraries, (sha256_file(reads),))

    def test_wide_bracket_opposite_strand_intra_rearrangement_and_review(self):
        self.assertEqual(MAX_INTERNAL_COLLAPSE_BRACKET_BP, 75_000)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            paf = root / "ds_hifi.paf"
            refs = {"chr4": 82_000_000}
            lengths = {"ptg000031l": 31_680_000}
            # Mirrors 06_Mishima-AB NC_141024.2 ptg000031l: 3.37 Mb (+) -> 38 kb gap -> 11.38 Mb (-) jumping 9.3 Mb
            paf.write_text(
                "ptg000031l\t31680000\t16890000\t20260000\t+\tchr4\t82000000\t35380000\t38770000\t3360000\t3370000\t60\tcg:Z:3370000=\n"
                "ptg000031l\t31680000\t20298000\t31680000\t-\tchr4\t82000000\t48060000\t59442000\t11370000\t11382000\t60\tcg:Z:11382000=\n",
                encoding="utf-8",
            )
            cands, skipped = discover_chimera_candidates("DS2_hifiasm", paf, refs, lengths)
            self.assertEqual(skipped, [])
            self.assertEqual(len(cands), 1)
            c = cands[0]
            self.assertEqual(c.kind, INTRA_REARRANGEMENT_KIND)
            self.assertTrue(c.is_intra_rearrangement)
            self.assertTrue(c.is_wide_intra)
            self.assertEqual(c.bracket_bp, 38_000)
            self.assertEqual(c.skipped_ref_interval, (38_770_000, 59_442_000))

            # Validate certificate review admits wide-bracket intra_rearrangement with 2 opposing methods + powered ONT
            h_ref = "0" * 64
            h_fa = {"DS2_hifiasm": "1" * 64, "DS1_verkko": "2" * 64, "DS4_flye": "3" * 64}
            h_paf = {"DS2_hifiasm": "4" * 64}
            cert = {
                "schema": SCHEMA,
                "reference_sha256": h_ref,
                "junctions": [
                    {
                        "dataset": "DS2_hifiasm",
                        "contig": "ptg000031l",
                        "source_fasta_sha256": h_fa["DS2_hifiasm"],
                        "paf_sha256": h_paf["DS2_hifiasm"],
                        "kind": INTRA_REARRANGEMENT_KIND,
                        "left": {"target": "chr4", "strand": "+", "edge": 20_260_000},
                        "right": {"target": "chr4", "strand": "-", "edge": 20_298_000},
                        "shared_junction": False,
                        "opposing_assemblies": [
                            {"dataset": "DS1_verkko", "method": "verkko", "fasta_sha256": h_fa["DS1_verkko"], "left_contig": "vk1", "right_contig": "vk2"},
                            {"dataset": "DS4_flye", "method": "flye", "fasta_sha256": h_fa["DS4_flye"], "left_contig": "fl1", "right_contig": "fl2"},
                        ],
                        "assay": {
                            "libraries": ["a" * 64],
                            "evidence_sha256": "b" * 64,
                            "powered": True,
                            "credible_spans": 0,
                            "left_controls": 20,
                            "right_controls": 15,
                            "left_alternative": 0,
                            "right_alternative": 12,
                        },
                    }
                ],
            }
            all_lens = {
                ("DS2_hifiasm", "ptg000031l"): 31_680_000,
                ("DS1_verkko", "vk1"): 5_000_000,
                ("DS1_verkko", "vk2"): 5_000_000,
                ("DS4_flye", "fl1"): 5_000_000,
                ("DS4_flye", "fl2"): 5_000_000,
            }
            cuts, _ = review(cert, h_ref, h_fa, h_paf, all_lens, {"chr4"})
            self.assertEqual(cuts, {("DS2_hifiasm", "ptg000031l"): [(20_260_000, 20_298_000)]})

    def test_discover_ont_reads_and_interior_pocket_filter(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_dir = root / ".runtime" / "refinement"
            cfg_dir.mkdir(parents=True)
            hifi = root / "hifi.fq.gz"
            ont = root / "ont.fq.gz"
            hifi.write_bytes(b"h")
            ont.write_bytes(b"o")
            (cfg_dir / "config.json").write_text(
                json.dumps({"groups": {"hifi": [str(hifi)], "ont": [str(ont)]}}),
                encoding="utf-8",
            )
            self.assertEqual(discover_hifi_reads(root), [hifi.resolve()])
            self.assertEqual(discover_ont_reads(root), [ont.resolve()])

        cfg = AssayConfig()
        spec = TargetSpec(
            candidate_index=0,
            junc_id="cand0__junc",
            junc_len=264_000,
            local_a=100_000,
            local_b=164_000,
            alt_left_id=None,
            alt_left_len=0,
            local_alt_left=0,
            alt_left_source=None,
            alt_right_id=None,
            alt_right_len=0,
            local_alt_right=0,
            alt_right_source=None,
            left_shoulder_complexity=0.8,
            right_shoulder_complexity=0.8,
            cross_shoulder_overlap=0.0,
            pre_breaker_reason=None,
        )
        interior_noise = ReadAlignment("r_sat", 10_000, 0, 10_000, "+", "cand0__junc", 264_000, 125_000, 135_000, 9_500, 10_000, 60)
        true_span = ReadAlignment("r_span", 80_000, 0, 80_000, "+", "cand0__junc", 264_000, 92_000, 172_000, 76_000, 80_000, 60)
        left_arm = ReadAlignment("r_left", 70_000, 0, 70_000, "+", "cand0__junc", 264_000, 30_000, 100_000, 66_000, 70_000, 60)
        self.assertFalse(_is_locus_relevant_hit(interior_noise, spec, min_al=1_000, min_identity=0.80, cfg=cfg))
        self.assertTrue(_is_locus_relevant_hit(true_span, spec, min_al=1_000, min_identity=0.80, cfg=cfg))
        self.assertTrue(_is_locus_relevant_hit(left_arm, spec, min_al=1_000, min_identity=0.80, cfg=cfg))

    def test_minus_strand_reordering_and_wide_bracket_translocation(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            paf = root / "ds2.paf"
            refs = {"CM113954.1": 6_300_000, "chr4": 280_000_000, "chr6": 204_000_000}
            lengths = {"ptg000019l_05": 2_615_000, "ptg000019l_04": 50_542_000}
            paf.write_text(
                # Mirrors 05_Dm_nT2T CM113954.1 ptg000019l: minus-strand same-strand teleport (64.1 kb gap, 2.14 Mb jump)
                "ptg000019l_05\t2615000\t282832\t912905\t-\tCM113954.1\t6300000\t0\t633362\t629000\t633500\t60\tcg:Z:633500=\n"
                "ptg000019l_05\t2615000\t976995\t2451558\t-\tCM113954.1\t6300000\t2769937\t4187556\t1460000\t1474700\t60\tcg:Z:1474700=\n"
                # Mirrors 04_maize_LH244 chr4-chr6 ptg000019l: 16.98 Mb chr4 + 53.1 kb pocket + 32.7 Mb chr6
                "ptg000019l_04\t50542000\t0\t16980026\t+\tchr4\t280000000\t3434\t16951713\t16900000\t16980000\t60\tcg:Z:16980000=\n"
                "ptg000019l_04\t50542000\t17033099\t49734612\t-\tchr6\t204000000\t38143471\t70835630\t32680000\t32701900\t60\tcg:Z:32701900=\n",
                encoding="utf-8",
            )
            cands, skipped = discover_chimera_candidates("DS2_hifiasm", paf, refs, lengths)
            self.assertEqual(skipped, [])
            by_ctg = {c.contig: c for c in cands}
            self.assertIn("ptg000019l_05", by_ctg)
            self.assertIn("ptg000019l_04", by_ctg)

            c05 = by_ctg["ptg000019l_05"]
            self.assertEqual(c05.kind, INTRA_REARRANGEMENT_KIND)
            self.assertEqual(c05.bracket_bp, 64_090)

            c04 = by_ctg["ptg000019l_04"]
            self.assertEqual(c04.kind, WIDE_TRANSLOCATION_KIND)
            self.assertTrue(c04.is_wide_translocation)
            self.assertTrue(c04.is_wide_bracket)
            self.assertFalse(read_evidence_eligible(c04))
            self.assertEqual(c04.bracket_bp, 53_073)

            h_ref = "0" * 64
            h_fa = {"DS2_hifiasm": "1" * 64, "DS3_nextdenovo": "2" * 64, "DS4_verkko": "3" * 64}
            h_paf = {"DS2_hifiasm": "4" * 64}
            cert = {
                "schema": SCHEMA,
                "reference_sha256": h_ref,
                "junctions": [
                    {
                        "dataset": "DS2_hifiasm",
                        "contig": "ptg000019l_04",
                        "source_fasta_sha256": h_fa["DS2_hifiasm"],
                        "paf_sha256": h_paf["DS2_hifiasm"],
                        "kind": WIDE_TRANSLOCATION_KIND,
                        "left": {"target": "chr4", "strand": "+", "edge": 16_980_026},
                        "right": {"target": "chr6", "strand": "-", "edge": 17_033_099},
                        "shared_junction": False,
                        "opposing_assemblies": [
                            {"dataset": "DS3_nextdenovo", "method": "nextdenovo", "fasta_sha256": h_fa["DS3_nextdenovo"], "left_contig": "nd1", "right_contig": "nd2"},
                            {"dataset": "DS4_verkko", "method": "verkko", "fasta_sha256": h_fa["DS4_verkko"], "left_contig": "vk1", "right_contig": "vk2"},
                        ],
                        "assay": {
                            "libraries": ["a" * 64],
                            "evidence_sha256": "b" * 64,
                            "powered": True,
                            "credible_spans": 0,
                            "left_controls": 18,
                            "right_controls": 22,
                            "left_alternative": 0,
                            "right_alternative": 14,
                        },
                    }
                ],
            }
            all_lens = {
                ("DS2_hifiasm", "ptg000019l_04"): 50_542_000,
                ("DS3_nextdenovo", "nd1"): 5_000_000,
                ("DS3_nextdenovo", "nd2"): 5_000_000,
                ("DS4_verkko", "vk1"): 5_000_000,
                ("DS4_verkko", "vk2"): 5_000_000,
            }
            cuts, _ = review(cert, h_ref, h_fa, h_paf, all_lens, {"chr4", "chr6"})
            self.assertEqual(cuts, {("DS2_hifiasm", "ptg000019l_04"): [(16_980_026, 17_033_099)]})

    def test_homologous_repeat_shoulders_rescue_and_ont_fallback_for_05_dm_style_intra_chimera(self):
        """05_Dm_nT2T CM113954.1 ptg000019l-style rescue:
        - Minus-strand intra_rearrangement with bracket_bp = 9_586 (<= MAX_BRACKET_BP)
        - Unique left shoulder (l_comp >= 0.80) vs 35 kb local repeat at right edge
          (r_comp ~ 0.35-0.45, x_ovl > 0.50 -> proximal 'homologous_repeat_shoulders')
        - Unique non-homologous sequence 60 kb outward on the right arm
        -> Rescued via mutually non-homologous outward ctrlL/ctrlR (pre_reason=None,
           altL/altR emitted), and triggers ONT fallback when HiFi is unpowered!
        """
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "dm05_ws"
            # Build a 2.5 Mb reference chromosome with distinct unique arms and a 55 kb local repeat
            # at the right-arm entry that shares ~68% of its 11-mers with the left shoulder.
            # Reference layout on CM113954.1 (2_500_000 bp):
            # - [0 .. 450_000): left region (left arm aligns to [100_000 .. 400_000] on '-')
            # - [450_000 .. 1_750_000): skipped interior (1.30 Mb >= 1 Mb)
            # - [1_750_000 .. 2_145_000): unique right arm (395 kb)
            # - [2_145_000 .. 2_200_000): 55 kb local repeat block (proximal right edge on '-')
            # - [2_200_000 .. 2_500_000): distal unique tail (for opposing witnesses spanning 2_200_000)
            left_ref = _fast_dna(450_000, 5101)
            mid_ref = _fast_dna(1_300_000, 5102)
            right_unique = _fast_dna(395_000, 5103)
            tail_ref = _fast_dna(300_000, 5104)

            # On '-' strand, ptg left arm [0..300_000] = reverse_complement(left_ref[100_000:400_000]).
            # Its proximal left shoulder [290_000..300_000] corresponds to revcomp(left_ref[100_000:110_000]).
            left_arm_ctg = reverse_complement(left_ref[100_000:400_000])
            left_shoulder = left_arm_ctg[-10_000:]
            # Build a 3_800 bp repeat motif mixing 2_600 bp from left_shoulder + 1_200 bp unique:
            # -> r_comp ~ 3800/9990 = 0.38 (in [0.35, 0.45]), x_ovl ~ 2600/3800 = 0.68 (> 0.50).
            motif = left_shoulder[2_000:4_600] + _fast_dna(1_200, 5105)
            local_rep_ctg = (motif * 16)[:55_000]  # 35+ kb local repeat block on right edge
            local_rep_ref = reverse_complement(local_rep_ctg)

            chr_seq = left_ref + mid_ref + right_unique + local_rep_ref + tail_ref
            chr_len = len(chr_seq)  # 2_500_000
            self.assertEqual(chr_len, 2_500_000)

            # Chimeric contig ptg000019l:
            # - q[0 .. 300_000]: CM113954.1[100_000 .. 400_000] (-) (unique left arm)
            # - q[300_000 .. 309_586]: 9_586 bp unaligned pocket (bracket_bp = 9_586 <= MAX_BRACKET_BP)
            # - q[309_586 .. 344_586]: 35 kb local repeat fragment -> CM113954.1[2_165_000 .. 2_200_000] (-)
            # - q[344_586 .. 364_586]: 20 kb repeat gap -> CM113954.1[2_145_000 .. 2_165_000] (-)
            # - q[364_586 .. 759_586]: 395 kb unique right arm -> CM113954.1[1_750_000 .. 2_145_000] (-)
            pocket = _fast_dna(9_586, 5106)
            right_arm_ctg = reverse_complement(chr_seq[1_750_000:2_200_000])  # 55 kb local_rep_ctg + 395 kb unique
            ptg_seq = left_arm_ctg + pocket + right_arm_ctg
            ptg_len = len(ptg_seq)  # 759_586
            left_edge = 300_000
            right_edge = 309_586

            ref_fa = root / "data/reference/ref.fa"
            write_fasta(ref_fa, [("CM113954.1", chr_seq)])
            _write_fai(ref_fa)
            ds_hi_fa = root / "data/datasets/DS2_hifiasm.fa"
            ds_vk_fa = root / "data/datasets/DS3_verkko.fa"
            ds_fl_fa = root / "data/datasets/DS4_flye.fa"
            write_fasta(ds_hi_fa, [("ptg000019l", ptg_seq)])
            _write_fai(ds_hi_fa)
            write_fasta(ds_vk_fa, [("vk_chr", chr_seq)])
            _write_fai(ds_vk_fa)
            write_fasta(ds_fl_fa, [("fl_1", chr_seq[:1_300_000]), ("fl_2", chr_seq[1_200_000:])])
            _write_fai(ds_fl_fa)

            def write_paf(ds_name: str, lines: list[str]) -> None:
                p = root / "runs" / f"{ds_name}_vs_ref" / "result.paf"
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text("\n".join(lines) + "\n", encoding="utf-8")

            # Model the 35 kb repeat fragment merged into the 395 kb unique right block (like 05_Dm_nT2T).
            write_paf(
                "DS2_hifiasm",
                [
                    f"ptg000019l\t{ptg_len}\t0\t{left_edge}\t-\tCM113954.1\t{chr_len}\t100000\t400000\t300000\t300000\t60\tcg:Z:300000=",
                    f"ptg000019l\t{ptg_len}\t{right_edge}\t{right_edge + 35_000}\t-\tCM113954.1\t{chr_len}\t2165000\t2200000\t35000\t35000\t60\tcg:Z:35000=",
                    f"ptg000019l\t{ptg_len}\t{right_edge + 55_000}\t{ptg_len}\t-\tCM113954.1\t{chr_len}\t1750000\t2145000\t395000\t395000\t60\tcg:Z:395000=",
                ],
            )
            write_paf(
                "DS3_verkko",
                [f"vk_chr\t{chr_len}\t0\t{chr_len}\t+\tCM113954.1\t{chr_len}\t0\t{chr_len}\t{chr_len}\t{chr_len}\t60\tcg:Z:{chr_len}="],
            )
            write_paf(
                "DS4_flye",
                [
                    f"fl_1\t1300000\t0\t1300000\t+\tCM113954.1\t{chr_len}\t0\t1300000\t1300000\t1300000\t60\tcg:Z:1300000=",
                    f"fl_2\t1300000\t0\t1300000\t+\tCM113954.1\t{chr_len}\t1200000\t2500000\t1300000\t1300000\t60\tcg:Z:1300000=",
                ],
            )

            meta = root / "metadata"
            meta.mkdir(parents=True, exist_ok=True)
            (meta / "reference.tsv").write_text(
                "fasta_relpath\tfai_relpath\ndata/reference/ref.fa\tdata/reference/ref.fa.fai\n",
                encoding="utf-8",
            )
            (meta / "datasets.tsv").write_text(
                "dataset_name\tfasta_relpath\tfai_relpath\tassembler\n"
                "DS2_hifiasm\tdata/datasets/DS2_hifiasm.fa\tdata/datasets/DS2_hifiasm.fa.fai\thifiasm\n"
                "DS3_verkko\tdata/datasets/DS3_verkko.fa\tdata/datasets/DS3_verkko.fa.fai\tverkko\n"
                "DS4_flye\tdata/datasets/DS4_flye.fa\tdata/datasets/DS4_flye.fa.fai\tflye\n",
                encoding="utf-8",
            )

            cfg = ChimeraConfig(
                min_arm_bp=250_000,
                min_subblock_bp=100_000,
                internal_jump_min_ref_gap_bp=1_000_000,
                internal_jump_min_block_bp=250_000,
                internal_jump_max_q_gap_bp=75_000,
            )

            # 1. Verify Stage 1+2 discovery and Stage 3 build_local_assay_targets() rescue directly.
            stage12 = analyze_workspace_pafs(root, config=cfg)
            self.assertEqual(len(stage12["assessments"]), 1)
            assessment = stage12["assessments"][0]
            self.assertEqual(assessment.candidate.kind, INTRA_REARRANGEMENT_KIND)
            self.assertEqual(assessment.candidate.bracket_bp, 9_586)
            self.assertTrue(assessment.has_opposing_consensus)

            target_fa = Path(tmp) / "direct_targets.fa"
            specs = build_local_assay_targets(
                [assessment],
                target_fa,
                fasta_paths={"DS2_hifiasm": ds_hi_fa, "DS3_verkko": ds_vk_fa, "DS4_flye": ds_fl_fa},
            )
            self.assertEqual(len(specs), 1)
            spec = specs[0]
            self.assertGreaterEqual(spec.left_shoulder_complexity, 0.80)
            self.assertGreaterEqual(spec.right_shoulder_complexity, 0.35)
            self.assertLessEqual(spec.right_shoulder_complexity, 0.45)
            self.assertGreater(spec.cross_shoulder_overlap, 0.50)
            self.assertIsNone(spec.pre_breaker_reason)
            self.assertTrue(spec.outward_control_rescued)
            self.assertEqual(spec.ctrl_left_id, "cand0__ctrlL")
            self.assertEqual(spec.ctrl_right_id, "cand0__ctrlR")
            self.assertEqual(spec.alt_left_id, "cand0__altL")
            self.assertEqual(spec.alt_right_id, "cand0__altR")
            written_ids = {name for name, _seq in read_fasta(target_fa)}
            self.assertEqual(
                written_ids,
                {"cand0__junc", "cand0__ctrlL", "cand0__ctrlR", "cand0__altL", "cand0__altR"},
            )

            # 2. End-to-end: short 10 kb HiFi reads (< min_capable_len 11_586 bp) leave HiFi unpowered ->
            # ONT fallback MUST trigger for rescued wide-bracket intra_rearrangement (bracket_bp=9_586 <= 10 kb)!
            hifi_ivs = [("CM113954.1", 120_000 + i * 200, 130_000 + i * 200, "+") for i in range(6)]
            hifi_reads = _sample_reads({"CM113954.1": chr_seq}, hifi_ivs, Path(tmp) / "HiFi_short.fa")

            # ONT 20 kb reads from true CM113954.1:
            # - Left outward ctrlL (ptg 250k..300k -> ref 100k..150k, midpoint ref 125k)
            # - Right outward ctrlR (ptg b+50k..b+100k -> ref 2_100k..2_150k, midpoint ref 2_125k)
            # - Left alternative spanning ref 100k (altL)
            ont_ivs: list[tuple[str, int, int, str]] = []
            for i in range(10):
                off = i * 300
                st = "+" if i % 2 == 0 else "-"
                ont_ivs.append(("CM113954.1", 114_000 + off, 134_000 + off, st))
                ont_ivs.append(("CM113954.1", 2_114_000 + off, 2_134_000 + off, st))
                ont_ivs.append(("CM113954.1", 89_000 + off, 109_000 + off, st))
            ont_reads = _sample_reads({"CM113954.1": chr_seq}, ont_ivs, Path(tmp) / "ONT_ul.fa")

            with mock.patch.object(
                q0_chimera_assay,
                "stream_hash_and_align_library",
                wraps=q0_chimera_assay.stream_hash_and_align_library,
            ) as stream_spy:
                cert, report = generate_q0_breakpoints_certificate(
                    root,
                    [hifi_reads],
                    ont_reads=[ont_reads],
                    preset="map-hifi",
                    threads=2,
                    work_dir=Path(tmp) / "work_dm05",
                    chimera_config=cfg,
                    short_circuit_no_opposing=True,
                )
                # HiFi pass (unpowered) + ONT fallback pass (powered) = 2 calls!
                self.assertEqual(stream_spy.call_count, 2)
                self.assertEqual(stream_spy.call_args_list[0].kwargs.get("min_read_len", 0), 0)
                self.assertEqual(stream_spy.call_args_list[1].kwargs.get("min_read_len"), 10_586)

            assert cert is not None
            self.assertEqual(
                report["admitted_contigs"],
                {"DS2_hifiasm:ptg000019l": [[left_edge, right_edge]]},
            )
            assay = cert["junctions"][0]["assay"]
            self.assertTrue(assay["powered"])
            self.assertEqual(assay["credible_spans"], 0)
            self.assertGreaterEqual(assay["left_controls"], 8)
            self.assertGreaterEqual(assay["right_controls"], 8)
            self.assertGreaterEqual(assay["left_alternative"], 6)
            self.assertEqual(assay["libraries"], [sha256_file(ont_reads)])
            self.assertTrue(report["assessments"][0]["assay"]["outward_control_rescued"])
            self.assertIsNone(report["assessments"][0]["assay"]["repeat_breaker_reason"])

            # 3. Biological SV protection: if ONT reads cleanly span ptg000019l[left_edge..right_edge],
            # credible_spans MUST veto the cut ('protected') even after homologous_repeat_shoulders rescue!
            ont_sv_ivs = list(ont_ivs) + [
                ("ptg000019l", left_edge - 6_000 + i * 200, right_edge + 6_000 + i * 200, "+" if i % 2 == 0 else "-")
                for i in range(4)
            ]
            ont_sv_reads = _sample_reads(
                {"CM113954.1": chr_seq, "ptg000019l": ptg_seq},
                ont_sv_ivs,
                Path(tmp) / "ONT_true_sv.fa",
            )
            cert_sv, report_sv = generate_q0_breakpoints_certificate(
                root,
                [hifi_reads],
                ont_reads=[ont_sv_reads],
                preset="map-hifi",
                threads=2,
                work_dir=Path(tmp) / "work_dm05_sv",
                chimera_config=cfg,
                short_circuit_no_opposing=True,
            )
            assert cert_sv is not None
            self.assertTrue(cert_sv["junctions"][0]["assay"]["powered"])
            self.assertGreaterEqual(cert_sv["junctions"][0]["assay"]["credible_spans"], 3)
            self.assertEqual(report_sv["admitted_contigs"], {})
            self.assertEqual(report_sv["review_diagnostics"][0]["status"], "protected")

    def test_true_homologous_tandem_repeat_locus_remains_strictly_blocked(self):
        """Negative control: when outward arms remain homologous (x_ovl >= 0.50) or stay
        low-complexity beyond outward_control_max_dist_bp, homologous_repeat_shoulders stays
        strictly blocked (powered=False, no targets emitted, no ONT fallback triggered).
        """
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "tandem_ws"
            # Case A: High-complexity 8 kb repeat monomer repeated across 300 kb on BOTH arms
            # -> every 10 kb shoulder has complexity ~0.80 (>= 0.50), but EVERY outward pair
            #    (ctrlL, ctrlR) shares 100% of 11-mers (x_ovl = 1.0 >= 0.50) -> MUST stay blocked!
            monomer_8k = _fast_dna(8_000, 5201)
            tandem_300k = (monomer_8k * 40)[:300_000]
            mid_unique = _fast_dna(1_300_000, 5202)
            chr_seq = tandem_300k + mid_unique + tandem_300k
            chr_len = len(chr_seq)  # 1_900_000

            pocket = _fast_dna(9_500, 5203)
            # Align left arm to [0..300k] (+) and right arm to [1_600k..1_900k] (+) (1.30 Mb collapse)
            ptg_seq = tandem_300k + pocket + tandem_300k
            ptg_len = len(ptg_seq)

            ref_fa = root / "data/reference/ref.fa"
            write_fasta(ref_fa, [("chr1", chr_seq)])
            _write_fai(ref_fa)
            ds_hi_fa = root / "data/datasets/DS1_hifiasm.fa"
            ds_vk_fa = root / "data/datasets/DS2_verkko.fa"
            ds_fl_fa = root / "data/datasets/DS3_flye.fa"
            write_fasta(ds_hi_fa, [("ptg_rep", ptg_seq)])
            _write_fai(ds_hi_fa)
            write_fasta(ds_vk_fa, [("vk_chr", chr_seq)])
            _write_fai(ds_vk_fa)
            write_fasta(ds_fl_fa, [("fl_1", chr_seq[:1_000_000]), ("fl_2", chr_seq[900_000:])])
            _write_fai(ds_fl_fa)

            def write_paf(ds_name: str, lines: list[str]) -> None:
                p = root / "runs" / f"{ds_name}_vs_ref" / "result.paf"
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text("\n".join(lines) + "\n", encoding="utf-8")

            write_paf(
                "DS1_hifiasm",
                [
                    f"ptg_rep\t{ptg_len}\t0\t300000\t+\tchr1\t{chr_len}\t0\t300000\t300000\t300000\t60\tcg:Z:300000=",
                    f"ptg_rep\t{ptg_len}\t309500\t{ptg_len}\t+\tchr1\t{chr_len}\t1600000\t1900000\t300000\t300000\t60\tcg:Z:300000=",
                ],
            )
            write_paf(
                "DS2_verkko",
                [f"vk_chr\t{chr_len}\t0\t{chr_len}\t+\tchr1\t{chr_len}\t0\t{chr_len}\t{chr_len}\t{chr_len}\t60\tcg:Z:{chr_len}="],
            )
            write_paf(
                "DS3_flye",
                [
                    f"fl_1\t1000000\t0\t1000000\t+\tchr1\t{chr_len}\t0\t1000000\t1000000\t1000000\t60\tcg:Z:1000000=",
                    f"fl_2\t1000000\t0\t1000000\t+\tchr1\t{chr_len}\t900000\t1900000\t1000000\t1000000\t60\tcg:Z:1000000=",
                ],
            )
            meta = root / "metadata"
            meta.mkdir(parents=True, exist_ok=True)
            (meta / "reference.tsv").write_text(
                "fasta_relpath\tfai_relpath\ndata/reference/ref.fa\tdata/reference/ref.fa.fai\n",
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
                min_arm_bp=250_000,
                min_subblock_bp=100_000,
                internal_jump_min_ref_gap_bp=1_000_000,
                internal_jump_min_block_bp=250_000,
                internal_jump_max_q_gap_bp=75_000,
            )
            stage12 = analyze_workspace_pafs(root, config=cfg)
            self.assertEqual(len(stage12["assessments"]), 1)
            assessment = stage12["assessments"][0]

            target_fa = Path(tmp) / "blocked_targets.fa"
            specs = build_local_assay_targets(
                [assessment],
                target_fa,
                fasta_paths={"DS1_hifiasm": ds_hi_fa, "DS2_verkko": ds_vk_fa, "DS3_flye": ds_fl_fa},
            )
            self.assertEqual(len(specs), 1)
            spec = specs[0]
            self.assertEqual(spec.pre_breaker_reason, "homologous_repeat_shoulders")
            self.assertFalse(spec.outward_control_rescued)
            self.assertIsNone(spec.ctrl_left_id)
            self.assertIsNone(spec.ctrl_right_id)
            self.assertEqual(target_fa.read_text(encoding="utf-8"), "")

            # End-to-end with BOTH HiFi and ONT reads: remains blocked with 0 minimap2 calls!
            dummy_reads = _sample_reads(
                {"chr1": chr_seq},
                [("chr1", 100_000, 120_000, "+")],
                Path(tmp) / "reads_hifi.fa",
            )
            dummy_ont = _sample_reads(
                {"chr1": chr_seq},
                [("chr1", 100_000, 130_000, "+")],
                Path(tmp) / "reads_ont.fa",
            )
            with mock.patch.object(
                q0_chimera_assay,
                "stream_hash_and_align_library",
                wraps=q0_chimera_assay.stream_hash_and_align_library,
            ) as stream_spy:
                cert, report = generate_q0_breakpoints_certificate(
                    root,
                    [dummy_reads],
                    ont_reads=[dummy_ont],
                    preset="map-hifi",
                    threads=2,
                    work_dir=Path(tmp) / "work_blocked",
                    chimera_config=cfg,
                    short_circuit_no_opposing=True,
                )
                self.assertEqual(stream_spy.call_count, 0)

            assert cert is not None
            self.assertFalse(cert["junctions"][0]["assay"]["powered"])
            self.assertEqual(
                report["assessments"][0]["assay"]["repeat_breaker_reason"],
                "homologous_repeat_shoulders",
            )
            self.assertFalse(report["assessments"][0]["assay"]["outward_control_rescued"])
            self.assertEqual(report["admitted_contigs"], {})

            # Case B: Unique left arm + 300 kb low-complexity right arm (r_comp ~ 0.38, x_ovl > 0.50,
            # never recovers >= 0.50 complexity within outward_control_max_dist_bp=250_000) -> blocked!
            unique_left_300k = _fast_dna(300_000, 5210)
            motif_3800 = unique_left_300k[-8_000:-5_400] + _fast_dna(1_200, 5211)
            lowcomp_right_300k = (motif_3800 * 80)[:300_000]
            ptg_lc = unique_left_300k + pocket + lowcomp_right_300k
            target_lc = Path(tmp) / "blocked_lc_targets.fa"
            specs_lc = build_local_assay_targets(
                [assessment],
                target_lc,
                fasta_paths={"DS1_hifiasm": ds_hi_fa, "DS2_verkko": ds_vk_fa, "DS3_flye": ds_fl_fa},
                sequences={("DS1_hifiasm", "ptg_rep"): ptg_lc},
            )
            self.assertEqual(specs_lc[0].pre_breaker_reason, "homologous_repeat_shoulders")
            self.assertFalse(specs_lc[0].outward_control_rescued)
            m_lc = score_junction_alignments(
                specs_lc[0], [], library_hashes=["a" * 64], library_presets=["map-hifi"]
            )
            self.assertFalse(m_lc.powered)
            self.assertEqual(m_lc.repeat_breaker_reason, "homologous_repeat_shoulders")

    def test_ont_fallback_short_read_prefilter_preserves_full_sha_and_drops_short_reads(self):
        """Streaming min_read_len pre-filter (both Python fallback and sibling seqkit path)
        must drop reads shorter than min_read_len before minimap2 while preserving the exact
        SHA-256 of the full raw read file and passing min_read_len during ONT fallback.
        """
        import gzip
        import shlex
        import stat
        from server.tools.lgz_core.q0_chimera_assay import (
            _FastxLengthFilter,
            stream_hash_and_align_library,
        )

        # 1. Incremental _FastxLengthFilter handles arbitrary chunk splits for both FASTQ & multi-line FASTA
        fq_raw = (
            b"@short_fq\n" + (b"A" * 50) + b"\n+\n" + (b"I" * 50) + b"\n"
            b"@long_fq\n" + (b"C" * 120) + b"\n+\n" + (b"I" * 120) + b"\n"
        )
        flt_fq = _FastxLengthFilter(100)
        chunks_fq = [flt_fq.feed(fq_raw[i : i + 17]) for i in range(0, len(fq_raw), 17)]
        chunks_fq.append(flt_fq.flush())
        filtered_fq = b"".join(chunks_fq)
        self.assertNotIn(b"@short_fq", filtered_fq)
        self.assertIn(b"@long_fq", filtered_fq)

        fa_raw = (
            b">short_fa\n" + (b"A" * 40) + b"\n" + (b"G" * 40) + b"\n"
            b">long_fa\n" + (b"T" * 60) + b"\n" + (b"C" * 60) + b"\n"
        )
        flt_fa = _FastxLengthFilter(100)
        chunks_fa = [flt_fa.feed(fa_raw[i : i + 13]) for i in range(0, len(fa_raw), 13)]
        chunks_fa.append(flt_fa.flush())
        filtered_fa = b"".join(chunks_fa)
        self.assertNotIn(b">short_fa", filtered_fa)
        self.assertIn(b">long_fa", filtered_fa)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target_fa = root / "target.fa"
            target_fa.write_text(">t1\n" + ("A" * 200) + "\n", encoding="utf-8")

            # Fake minimap2 that records exact stdin bytes received into a capture file
            seen_py = root / "seen_py.txt"
            fake_mm2 = root / "bin_py" / "minimap2"
            fake_mm2.parent.mkdir(parents=True, exist_ok=True)
            fake_mm2.write_text(
                f"#!/bin/sh\ncat > {shlex.quote(str(seen_py))}\n",
                encoding="utf-8",
            )
            fake_mm2.chmod(fake_mm2.stat().st_mode | stat.S_IXUSR)

            # Test both uncompressed FASTQ and gzipped FASTA via Python fallback (no seqkit)
            raw_fq = root / "reads.fq"
            raw_fq.write_bytes(fq_raw)
            gz_fa = root / "reads.fa.gz"
            with gzip.open(gz_fa, "wb") as gz_out:
                gz_out.write(fa_raw)

            with mock.patch.object(q0_chimera_assay, "_resolve_seqkit", return_value=None):
                digest_fq = stream_hash_and_align_library(
                    raw_fq,
                    target_fa,
                    root / "out_fq.paf",
                    preset="map-ont",
                    threads=2,
                    minimap2_bin=str(fake_mm2),
                    min_read_len=100,
                )
                self.assertEqual(digest_fq, sha256_file(raw_fq))
                self.assertEqual(seen_py.read_bytes(), filtered_fq)

                digest_gz = stream_hash_and_align_library(
                    gz_fa,
                    target_fa,
                    root / "out_gz.paf",
                    preset="map-ont",
                    threads=2,
                    minimap2_bin=str(fake_mm2),
                    min_read_len=100,
                )
                self.assertEqual(digest_gz, sha256_file(gz_fa))
                self.assertEqual(seen_py.read_bytes(), filtered_fa)

            # Test sibling seqkit resolution & invocation path (uses fake seqkit next to fake minimap2)
            seen_sk = root / "seen_sk.txt"
            sk_args = root / "sk_args.txt"
            bin_sk = root / "bin_sk"
            bin_sk.mkdir(parents=True, exist_ok=True)
            fake_mm2_sk = bin_sk / "minimap2"
            fake_mm2_sk.write_text(
                f"#!/bin/sh\ncat > {shlex.quote(str(seen_sk))}\n",
                encoding="utf-8",
            )
            fake_mm2_sk.chmod(fake_mm2_sk.stat().st_mode | stat.S_IXUSR)
            fake_seqkit = bin_sk / "seqkit"
            fake_seqkit.write_text(
                f"#!/bin/sh\nprintf '%s\\n' \"$@\" > {shlex.quote(str(sk_args))}\ncat\n",
                encoding="utf-8",
            )
            fake_seqkit.chmod(fake_seqkit.stat().st_mode | stat.S_IXUSR)

            digest_sk = stream_hash_and_align_library(
                raw_fq,
                target_fa,
                root / "out_sk.paf",
                preset="map-ont",
                threads=16,
                minimap2_bin=str(fake_mm2_sk),
                min_read_len=15_000,
            )
            self.assertEqual(digest_sk, sha256_file(raw_fq))
            self.assertEqual(seen_sk.read_bytes(), fq_raw)
            self.assertEqual(sk_args.read_text(encoding="utf-8").splitlines(), ["seq", "-m", "15000", "-j", "2"])

    def test_ultra_wide_ont_control_floor_2_each_4_total_with_strong_bilateral_alt(self):
        """For >30 kb wide-bracket ONT assays with 0 spans and strong bilateral alternatives
        (>=5 each) + 2 opposing methods, 2/2 ultra-long controls (sum>=4) must be powered and
        admitted, while <=30 kb, HiFi-only, weak-alt, 1-span, or <2 controls remain rejected.
        """
        from server.tools.lgz_core.q0_breakpoints import is_junction_admitted

        # Build a 38,010 bp wide-bracket TargetSpec mirroring 06_Mishima-AB ptg000031l
        flank = 63_010
        bracket = 38_010
        junc_len = flank + bracket + flank
        spec = TargetSpec(
            candidate_index=0,
            junc_id="cand0__junc",
            junc_len=junc_len,
            local_a=flank,
            local_b=flank + bracket,
            alt_left_id="cand0__altL",
            alt_left_len=70_000,
            local_alt_left=35_000,
            alt_left_source=("DS1_verkko", "vk1", 500_000),
            alt_right_id="cand0__altR",
            alt_right_len=70_000,
            local_alt_right=35_000,
            alt_right_source=("DS4_flye", "fl1", 500_000),
        )
        # 2 left controls (>=40,010 bp), 2 right controls (>=40,010 bp), 12 altL, 10 altR, 0 spans
        alns = []
        for i in range(2):
            alns.append(ReadAlignment(f"lc{i}", 45_000, 0, 45_000, "+", "cand0__junc", junc_len, 18_000, flank, 40_000, 45_000, 60))
        for i in range(2):
            alns.append(ReadAlignment(f"rc{i}", 45_000, 0, 45_000, "+", "cand0__junc", junc_len, flank + bracket, flank + bracket + 45_000, 40_000, 45_000, 60))
        for i in range(12):
            alns.append(ReadAlignment(f"al{i}", 20_000, 0, 20_000, "+", "cand0__altL", 70_000, 25_000, 45_000, 18_000, 20_000, 60))
        for i in range(10):
            alns.append(ReadAlignment(f"ar{i}", 20_000, 0, 20_000, "+", "cand0__altR", 70_000, 25_000, 45_000, 18_000, 20_000, 60))

        m_ont = score_junction_alignments(spec, alns, library_hashes=["a" * 64], library_presets=["map-ont"])
        self.assertTrue(m_ont.powered)
        self.assertEqual((m_ont.credible_spans, m_ont.left_controls, m_ont.right_controls), (0, 2, 2))
        self.assertEqual((m_ont.left_alternative, m_ont.right_alternative), (12, 10))
        self.assertTrue(
            is_junction_admitted(
                read_evidence=False,
                is_internal_collapse=False,
                is_intra_rearrangement=True,
                is_wide_translocation=False,
                shared_junction=False,
                opposing_method_count=2,
                powered=m_ont.powered,
                credible_spans=m_ont.credible_spans,
                left_controls=m_ont.left_controls,
                right_controls=m_ont.right_controls,
                left_alternative=m_ont.left_alternative,
                right_alternative=m_ont.right_alternative,
                bracket_bp=bracket,
            )
        )

        # Negative 1: HiFi-only with 2/2 controls must stay unpowered!
        m_hifi = score_junction_alignments(spec, alns, library_hashes=["a" * 64], library_presets=["map-hifi"])
        self.assertFalse(m_hifi.powered)

        # Negative 2: weak alt (min < 5) must stay unpowered & rejected!
        alns_weak_alt = [a for a in alns if not a.read_id.startswith("ar")] + [
            ReadAlignment(f"ar{i}", 20_000, 0, 20_000, "+", "cand0__altR", 70_000, 25_000, 45_000, 18_000, 20_000, 60)
            for i in range(4)
        ]
        m_weak = score_junction_alignments(spec, alns_weak_alt, library_hashes=["a" * 64], library_presets=["map-ont"])
        self.assertFalse(m_weak.powered)
        self.assertFalse(
            is_junction_admitted(
                read_evidence=False, is_internal_collapse=False, is_intra_rearrangement=True,
                shared_junction=False, opposing_method_count=2, powered=True,
                credible_spans=0, left_controls=2, right_controls=2,
                left_alternative=12, right_alternative=4, bracket_bp=bracket,
            )
        )

        # Negative 3: 1 spanning read or <=30 kb bracket or <2 controls each must stay rejected!
        self.assertFalse(
            is_junction_admitted(
                read_evidence=False, is_internal_collapse=False, is_intra_rearrangement=True,
                shared_junction=False, opposing_method_count=2, powered=True,
                credible_spans=1, left_controls=2, right_controls=2,
                left_alternative=26, right_alternative=15, bracket_bp=bracket,
            )
        )
        self.assertFalse(
            is_junction_admitted(
                read_evidence=False, is_internal_collapse=False, is_intra_rearrangement=True,
                shared_junction=False, opposing_method_count=2, powered=True,
                credible_spans=0, left_controls=2, right_controls=2,
                left_alternative=26, right_alternative=15, bracket_bp=25_000,
            )
        )
        self.assertFalse(
            is_junction_admitted(
                read_evidence=False, is_internal_collapse=False, is_intra_rearrangement=True,
                shared_junction=False, opposing_method_count=2, powered=True,
                credible_spans=0, left_controls=1, right_controls=5,
                left_alternative=26, right_alternative=15, bracket_bp=bracket,
            )
        )


if __name__ == "__main__":
    unittest.main()
