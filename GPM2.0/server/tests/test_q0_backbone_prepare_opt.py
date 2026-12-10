"""Unit tests for Q0 backbone prepare upgrades A–D."""
import tempfile
import unittest
from pathlib import Path

from server.tools.lgz_core.q0_backbone_prepare import (
    _apply_shared_spill_immunity,
    _assembler_metadata_by_ds,
    _foreign_spill_bp,
    _foreign_spill_by_target,
    _uncovered_bp,
    build_backbone,
    dataset_paths,
    place_contig,
    secondary_refs,
)
from server.tools.lgz_core.q0_dataset_backbone import PathScore
from server.tools.lgz_core.q0_sources import Interval


class _VirtualSeq:
    """Memory-light deterministic sequence stub supporting len/slicing/strip."""

    def __init__(self, length: int, base: str = 'A') -> None:
        self._length = length
        self._base = base

    def __len__(self) -> int:
        return self._length

    def __getitem__(self, item):
        if isinstance(item, slice):
            start, stop, step = item.indices(self._length)
            return self._base * max(0, (stop - start + (step - 1 if step > 0 else step + 1)) // step)
        return self._base

    def strip(self, chars=None) -> str:
        return '' if (chars and self._base in chars) else self._base


class InversionSafePlacementTests(unittest.TestCase):
    """Upgrade A: inversion-safe chromosome placement in place_contig."""

    def test_large_cultivar_inversion_mounted_on_dominant_strand(self):
        # 45% on chr1+ and 35% on chr1- => 80% combined on chr1, dominant strand '+'.
        hits = [
            (0, 4_500_000, '+', 'chr1', 10_000_000, 14_500_000, 60),
            (4_500_000, 8_000_000, '-', 'chr1', 14_500_000, 18_000_000, 60),
        ]
        self.assertEqual(place_contig(hits, 10_000_000), ('chr1', '+', 10_000_000, 14_500_000))

    def test_large_cultivar_inversion_symmetric_minus_dominant(self):
        # 35% on chr6A+ and 45% on chr6A- => 80% combined on chr6A, dominant strand '-'.
        hits = [
            (0, 3_500_000, '+', 'chr6A', 20_000_000, 23_500_000, 60),
            (3_500_000, 8_000_000, '-', 'chr6A', 23_500_000, 28_000_000, 60),
        ]
        self.assertEqual(place_contig(hits, 10_000_000), ('chr6A', '-', 23_500_000, 28_000_000))

    def test_partial_40pct_contig_still_rejected(self):
        # Single-strand or overlapping opposite-strand 40% coverage must remain unplaced.
        self.assertIsNone(place_contig([(0, 400_000, '+', 'chr1', 0, 400_000, 60)], 1_000_000))
        overlapping_inv = [
            (0, 400_000, '+', 'chr1', 0, 400_000, 60),
            (0, 350_000, '-', 'chr1', 500_000, 850_000, 60),
        ]
        self.assertIsNone(place_contig(overlapping_inv, 1_000_000))

    def test_50_50_cross_chromosome_chimera_still_rejected(self):
        hits = [
            (0, 500_000, '+', 'chr1', 0, 500_000, 60),
            (500_000, 1_000_000, '+', 'chr2', 0, 500_000, 60),
        ]
        self.assertIsNone(place_contig(hits, 1_000_000))

    def test_exact_strand_tie_preserves_abstention(self):
        # Equal '+' and '-' coverage on the same chromosome must abstain just as before.
        hits = [
            (0, 400_000, '+', 'chr1', 1_000_000, 1_400_000, 60),
            (400_000, 800_000, '-', 'chr1', 1_400_000, 1_800_000, 60),
        ]
        self.assertIsNone(place_contig(hits, 1_000_000))

    def test_inversion_contig_builds_into_backbone_with_full_raw_coverage(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            paf = root / 'ref.paf'
            paf.write_text(
                'inv_ctg\t1000\t0\t450\t+\tchr6A\t2000\t100\t550\t450\t450\t60\n'
                'inv_ctg\t1000\t450\t800\t-\tchr6A\t2000\t550\t900\t350\t350\t60\n'
            )
            seq = {('ds', 'inv_ctg'): 'A' * 1000}
            built = build_backbone(root, {'chr6A': 2000}, {'ds': paf}, seq, set(seq))
            search = built.decisions['searches']['chr6A']
            placed = [s['source']['contig'] for s in search['path']['slices']]
            self.assertEqual(placed, ['inv_ctg'])
            self.assertEqual(search['raw_ref_bp'], 800)
            self.assertEqual(search['oriented_ref_bp'], 450)


class RedundantOverlapTailPruningTests(unittest.TestCase):
    """Upgrade B: prune mostly-redundant <500 kb overlap-tail micro-shards."""

    def test_uncovered_bp_helper_matches_set_difference(self):
        merged = [(0, 100), (200, 300)]
        self.assertEqual(_uncovered_bp([(80, 250)], merged), 100)
        self.assertEqual(_uncovered_bp([(10, 90)], merged), 0)
        self.assertEqual(_uncovered_bp([(50, 90)], [(100, 200)]), 40)
        self.assertEqual(_uncovered_bp([(10, 50), (30, 70)], []), 60)

    def test_90pct_covered_100kb_tail_pruned_while_50pct_and_600kb_kept(self):
        with tempfile.TemporaryDirectory() as tmp:
            paf = Path(tmp) / 'ref.paf'
            paf.write_text(
                # Main contig 1 covers [0, 2_000_000).
                'main\t2000000\t0\t2000000\t+\tchr1\t10000000\t0\t2000000\t2000000\t2000000\t60\n'
                # 100 kb shard, 90% covered (only 10 kb new < 50 kb and < 20%): MUST be pruned.
                'tail_90pct\t100000\t0\t100000\t+\tchr1\t10000000\t1910000\t2010000\t100000\t100000\t60\n'
                # 100 kb shard, 50% covered (50 kb new >= 50 kb and >= 20%): MUST be kept.
                'tail_50pct\t100000\t0\t100000\t+\tchr1\t10000000\t1950000\t2050000\t100000\t100000\t60\n'
                # Main contig 2 covers [3_000_000, 5_000_000).
                'main2\t2000000\t0\t2000000\t+\tchr1\t10000000\t3000000\t5000000\t2000000\t2000000\t60\n'
                # 600 kb contig (>= 500 kb cap), even with only 10 kb new past 5_000_000: MUST be kept.
                'big_600kb\t600000\t0\t600000\t+\tchr1\t10000000\t4410000\t5010000\t600000\t600000\t60\n'
            )
            seqs = {
                ('ds', 'main'): range(2_000_000),
                ('ds', 'tail_90pct'): range(100_000),
                ('ds', 'tail_50pct'): range(100_000),
                ('ds', 'main2'): range(2_000_000),
                ('ds', 'big_600kb'): range(600_000),
            }
            path = dataset_paths('ds', paf, {'chr1': 10_000_000}, set(seqs), seqs)['chr1']
            mounted = [q[0] for q, _ in path.components]
            self.assertEqual(mounted, ['main', 'tail_50pct', 'main2', 'big_600kb'])
            self.assertNotIn('tail_90pct', mounted)

    def test_small_contig_boundaries_and_first_contig_never_pruned(self):
        with tempfile.TemporaryDirectory() as tmp:
            paf = Path(tmp) / 'ref.paf'
            paf.write_text(
                # First contig is only 80 kb: NEVER pruned.
                'first_80k\t80000\t0\t80000\t+\tchr1\t10000000\t0\t80000\t80000\t80000\t60\n'
                # 400 kb contig (<500 kb) with 60 kb new (15% < 20%, but >= 50 kb): MUST be kept.
                'keep_60k_new\t400000\t0\t400000\t+\tchr1\t10000000\t20000\t420000\t400000\t400000\t60\n'
                # 100 kb contig with exact 20 kb new (20% novel, not strictly <20%): MUST be kept.
                'keep_exact_20pct\t100000\t0\t100000\t+\tchr1\t10000000\t340000\t440000\t100000\t100000\t60\n'
                # 100 kb contig with 19 kb new (19% < 20% and < 50 kb): MUST be pruned.
                'prune_19pct\t100000\t0\t100000\t+\tchr1\t10000000\t359000\t459000\t100000\t100000\t60\n'
            )
            seqs = {
                ('ds', 'first_80k'): range(80_000),
                ('ds', 'keep_60k_new'): range(400_000),
                ('ds', 'keep_exact_20pct'): range(100_000),
                ('ds', 'prune_19pct'): range(100_000),
            }
            path = dataset_paths('ds', paf, {'chr1': 10_000_000}, set(seqs), seqs)['chr1']
            mounted = [q[0] for q, _ in path.components]
            self.assertEqual(mounted, ['first_80k', 'keep_60k_new', 'keep_exact_20pct'])


class SharedForeignSpillImmunityTests(unittest.TestCase):
    """Upgrade C: multi-assembly shared foreign-spill immunity."""

    def test_foreign_spill_by_target_matches_total_and_splits_per_chromosome(self):
        trusted = [
            (0, 23_000_000, '+', 'chr6', 0, 23_000_000, 60, False, 22_950_000, 23_000_000),
            (23_000_000, 40_000_000, '+', 'chr9', 0, 17_000_000, 60, False, 16_960_000, 17_000_000),
            (40_000_000, 43_000_000, '-', 'chr2', 0, 3_000_000, 60, False, 2_990_000, 3_000_000),
        ]
        self.assertEqual(_foreign_spill_by_target(trusted, 'chr6'), {'chr9': 17_000_000, 'chr2': 3_000_000})
        self.assertEqual(_foreign_spill_bp(trusted, 'chr6'), 20_000_000)

    def test_shared_17mb_translocation_exempted_while_single_dataset_chimera_penalized(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            paf_ds1 = root / 'ds1.paf'
            paf_ds2 = root / 'ds2.paf'
            paf_ds3 = root / 'ds3.paf'
            refs = {'chr6': 30_000_000, 'chr9': 30_000_000, 'chr2': 30_000_000}

            # ds1: 23.02M on chr6 + 16.98M collinear translocation to chr9 (total 40M, 0 gaps).
            paf_ds1.write_text(
                'c1\t40000000\t0\t23020000\t+\tchr6\t30000000\t0\t23020000\t23000000\t23020000\t60\n'
                'c1\t40000000\t23020000\t40000000\t+\tchr9\t30000000\t0\t16980000\t16960000\t16980000\t60\n'
            )
            # ds2: 23.03M on chr6 + 16.97M collinear translocation to chr9 (confirms ds1 within 2x!).
            paf_ds2.write_text(
                'c2\t40000000\t0\t23030000\t+\tchr6\t30000000\t0\t23030000\t23010000\t23030000\t60\n'
                'c2\t40000000\t23030000\t40000000\t+\tchr9\t30000000\t0\t16970000\t16950000\t16970000\t60\n'
            )
            # ds3: fragmented clean path on chr6 (22.90M, 1 gap) + single-assembly chimera on chr2?
            # Put a single-assembly 17M chimera to chr2 on ds3 to verify it is NOT exempted.
            paf_ds3.write_text(
                'c3\t40000000\t0\t23000000\t+\tchr6\t30000000\t0\t23000000\t22980000\t23000000\t60\n'
                'c3\t40000000\t23000000\t40000000\t+\tchr2\t30000000\t0\t17000000\t16980000\t17000000\t60\n'
            )

            seq40 = 'A' * 40_000_000
            seqs = {('ds1', 'c1'): seq40, ('ds2', 'c2'): seq40, ('ds3', 'c3'): seq40}
            informative = {k: (Interval(0, 40_000_000),) for k in seqs}
            built = build_backbone(
                root,
                refs,
                {'ds1': paf_ds1, 'ds2': paf_ds2, 'ds3': paf_ds3},
                seqs,
                set(seqs),
                informative=informative,
            )
            alts = {
                row['dataset']: row
                for row in built.decisions['searches']['chr6']['selection']['alternatives']
            }
            # Shared chr6->chr9 translocation: spill reported transparently, penalty exempted (0).
            self.assertEqual(alts['ds1']['spill_bp'], 16_980_000)
            self.assertEqual(alts['ds1']['penalty_bp'], 0)
            self.assertEqual(alts['ds2']['spill_bp'], 16_970_000)
            self.assertEqual(alts['ds2']['penalty_bp'], 0)
            # Single-dataset chr6->chr2 chimera: full 17 Mb penalty preserved!
            self.assertEqual(alts['ds3']['spill_bp'], 17_000_000)
            self.assertEqual(alts['ds3']['penalty_bp'], 17_000_000)
            self.assertEqual(built.decisions['searches']['chr6']['dataset'], 'ds2')

    def test_inconsistent_gt2x_spill_sizes_are_not_exempted(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            paf_ds1 = root / 'ds1.paf'
            paf_ds2 = root / 'ds2.paf'
            refs = {'chr6': 30_000_000, 'chr9': 30_000_000}

            # ds1 has 10M spill to chr9; ds2 has only 2M spill to chr9 (5x difference > 2x).
            paf_ds1.write_text(
                'c1\t30000000\t0\t20000000\t+\tchr6\t30000000\t0\t20000000\t19980000\t20000000\t60\n'
                'c1\t30000000\t20000000\t30000000\t+\tchr9\t30000000\t0\t10000000\t9980000\t10000000\t60\n'
            )
            paf_ds2.write_text(
                'c2\t22000000\t0\t20000000\t+\tchr6\t30000000\t0\t20000000\t19980000\t20000000\t60\n'
                'c2\t22000000\t20000000\t22000000\t+\tchr9\t30000000\t0\t2000000\t1998000\t2000000\t60\n'
            )
            seqs = {('ds1', 'c1'): 'A' * 30_000_000, ('ds2', 'c2'): 'A' * 22_000_000}
            informative = {
                ('ds1', 'c1'): (Interval(0, 30_000_000),),
                ('ds2', 'c2'): (Interval(0, 22_000_000),),
            }
            built = build_backbone(
                root, refs, {'ds1': paf_ds1, 'ds2': paf_ds2}, seqs, set(seqs), informative=informative
            )
            alts = {
                row['dataset']: row
                for row in built.decisions['searches']['chr6']['selection']['alternatives']
            }
            self.assertEqual(alts['ds1']['penalty_bp'], 10_000_000)
            self.assertEqual(alts['ds2']['penalty_bp'], 2_000_000)

    def test_shared_translocation_exempted_while_extra_chimera_on_same_contig_still_penalized(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            paf_ds1 = root / 'ds1.paf'
            paf_ds2 = root / 'ds2.paf'
            refs = {'chr6': 40_000_000, 'chr9': 30_000_000, 'chr2': 30_000_000}

            # ds1 has shared 10M chr9 translocation PLUS a unique 3M chr2 chimera.
            paf_ds1.write_text(
                'c1\t33000000\t0\t20000000\t+\tchr6\t40000000\t0\t20000000\t19980000\t20000000\t60\n'
                'c1\t33000000\t20000000\t30000000\t+\tchr9\t30000000\t0\t10000000\t9980000\t10000000\t60\n'
                'c1\t33000000\t30000000\t33000000\t+\tchr2\t30000000\t0\t3000000\t2997000\t3000000\t60\n'
            )
            # ds2 has only the shared 10M chr9 translocation.
            paf_ds2.write_text(
                'c2\t30000000\t0\t20000000\t+\tchr6\t40000000\t0\t20000000\t19980000\t20000000\t60\n'
                'c2\t30000000\t20000000\t30000000\t+\tchr9\t30000000\t0\t10000000\t9980000\t10000000\t60\n'
            )
            seqs = {('ds1', 'c1'): 'A' * 33_000_000, ('ds2', 'c2'): 'A' * 30_000_000}
            informative = {
                ('ds1', 'c1'): (Interval(0, 33_000_000),),
                ('ds2', 'c2'): (Interval(0, 30_000_000),),
            }
            built = build_backbone(
                root, refs, {'ds1': paf_ds1, 'ds2': paf_ds2}, seqs, set(seqs), informative=informative
            )
            alts = {
                row['dataset']: row
                for row in built.decisions['searches']['chr6']['selection']['alternatives']
            }
            self.assertEqual(alts['ds1']['penalty_bp'], 3_000_000)
            self.assertEqual(alts['ds2']['penalty_bp'], 0)
            self.assertEqual(built.decisions['searches']['chr6']['dataset'], 'ds2')

    def test_solanum_chr12_same_hifiasm_hap12_and_p_ctg_no_mutual_exemption(self):
        """Regression for 03_Solanum GWHFILF00000012.1 (chr12):
        DS2_hap12 (h1tg000009l) and DS4_output_prefix.bp.p_ctg (ptg000009l) are both hifiasm
        outputs and must NOT mutually exempt each other's 66.53 Mb chimera; clean DS3_nextdenovo wins.
        """
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            paf_ds2 = root / 'ds2.paf'
            paf_ds4 = root / 'ds4.paf'
            paf_ds3 = root / 'ds3.paf'
            chr12 = 'GWHFILF00000012.1'
            chr05 = 'GWHFILF00000005.1'
            refs = {chr12: 68_553_000, chr05: 70_000_000}

            paf_ds2.write_text(
                f'h1tg000009l\t136764477\t0\t68500000\t+\t{chr12}\t68553000\t0\t68500000\t68450000\t68500000\t60\n'
                f'h1tg000009l\t136764477\t70234477\t136764477\t+\t{chr05}\t70000000\t0\t66530000\t66480000\t66530000\t60\n'
            )
            paf_ds4.write_text(
                f'ptg000009l\t136764477\t0\t68500000\t+\t{chr12}\t68553000\t0\t68500000\t68450000\t68500000\t60\n'
                f'ptg000009l\t136764477\t70234477\t136764477\t+\t{chr05}\t70000000\t0\t66530000\t66480000\t66530000\t60\n'
            )
            paf_ds3.write_text(
                f'ctg000001\t68220000\t0\t68220000\t+\t{chr12}\t68553000\t0\t68220000\t68180000\t68220000\t60\n'
            )
            seqs = {
                ('DS2_hap12', 'h1tg000009l'): _VirtualSeq(136_764_477),
                ('DS4_output_prefix.bp.p_ctg', 'ptg000009l'): _VirtualSeq(136_764_477),
                ('DS3_nextdenovo', 'ctg000001'): _VirtualSeq(68_220_000),
            }
            informative = {k: (Interval(0, len(v)),) for k, v in seqs.items()}
            built = build_backbone(
                root,
                refs,
                {
                    'DS2_hap12': paf_ds2,
                    'DS4_output_prefix.bp.p_ctg': paf_ds4,
                    'DS3_nextdenovo': paf_ds3,
                },
                seqs,
                set(seqs),
                informative=informative,
            )
            alts = {
                row['dataset']: row
                for row in built.decisions['searches'][chr12]['selection']['alternatives']
            }
            self.assertEqual(alts['DS2_hap12']['spill_bp'], 66_530_000)
            self.assertEqual(alts['DS2_hap12']['penalty_bp'], 66_530_000)
            self.assertEqual(alts['DS4_output_prefix.bp.p_ctg']['spill_bp'], 66_530_000)
            self.assertEqual(alts['DS4_output_prefix.bp.p_ctg']['penalty_bp'], 66_530_000)
            self.assertEqual(alts['DS3_nextdenovo']['spill_bp'], 0)
            self.assertEqual(alts['DS3_nextdenovo']['penalty_bp'], 0)
            self.assertEqual(built.decisions['searches'][chr12]['dataset'], 'DS3_nextdenovo')

    def test_same_assembler_generic_hap1_hap2_without_hifiasm_tokens_no_mutual_exemption(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            paf_h1 = root / 'h1.paf'
            paf_h2 = root / 'h2.paf'
            paf_flye = root / 'flye.paf'
            refs = {'chr1': 30_000_000, 'chr2': 30_000_000}

            paf_h1.write_text(
                'ctg1\t30000000\t0\t20000000\t+\tchr1\t30000000\t0\t20000000\t19980000\t20000000\t60\n'
                'ctg1\t30000000\t20000000\t30000000\t+\tchr2\t30000000\t0\t10000000\t9980000\t10000000\t60\n'
            )
            paf_h2.write_text(
                'ctg2\t30000000\t0\t20000000\t+\tchr1\t30000000\t0\t20000000\t19980000\t20000000\t60\n'
                'ctg2\t30000000\t20000000\t30000000\t+\tchr2\t30000000\t0\t10000000\t9980000\t10000000\t60\n'
            )
            paf_flye.write_text(
                'fl_1\t19900000\t0\t19900000\t+\tchr1\t30000000\t0\t19900000\t19880000\t19900000\t60\n'
            )
            seqs = {
                ('DS1_hap1', 'ctg1'): _VirtualSeq(30_000_000),
                ('DS2_hap2', 'ctg2'): _VirtualSeq(30_000_000),
                ('DS3_flye', 'fl_1'): _VirtualSeq(19_900_000),
            }
            informative = {k: (Interval(0, len(v)),) for k, v in seqs.items()}
            built = build_backbone(
                root,
                refs,
                {'DS1_hap1': paf_h1, 'DS2_hap2': paf_h2, 'DS3_flye': paf_flye},
                seqs,
                set(seqs),
                informative=informative,
            )
            alts = {
                row['dataset']: row
                for row in built.decisions['searches']['chr1']['selection']['alternatives']
            }
            self.assertEqual(alts['DS1_hap1']['penalty_bp'], 10_000_000)
            self.assertEqual(alts['DS2_hap2']['penalty_bp'], 10_000_000)
            self.assertEqual(alts['DS3_flye']['penalty_bp'], 0)
            self.assertEqual(built.decisions['searches']['chr1']['dataset'], 'DS3_flye')

    def test_cross_assembler_true_translocations_preserved(self):
        # Case A (04_maize_LH244 chr6 pattern): DS1_test2 + DS2_hifiasm -> distinct methods -> exempt.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            paf_a = root / 'a.paf'
            paf_b = root / 'b.paf'
            refs = {'chr6': 30_000_000, 'chr9': 30_000_000}
            paf_a.write_text(
                'ctg1\t40000000\t0\t23020000\t+\tchr6\t30000000\t0\t23020000\t23000000\t23020000\t60\n'
                'ctg1\t40000000\t23020000\t40000000\t+\tchr9\t30000000\t0\t16980000\t16960000\t16980000\t60\n'
            )
            paf_b.write_text(
                'ptg000001l\t40000000\t0\t23030000\t+\tchr6\t30000000\t0\t23030000\t23010000\t23030000\t60\n'
                'ptg000001l\t40000000\t23030000\t40000000\t+\tchr9\t30000000\t0\t16970000\t16950000\t16970000\t60\n'
            )
            seqs = {
                ('DS1_test2', 'ctg1'): _VirtualSeq(40_000_000),
                ('DS2_hifiasm', 'ptg000001l'): _VirtualSeq(40_000_000),
            }
            informative = {k: (Interval(0, len(v)),) for k, v in seqs.items()}
            built = build_backbone(
                root,
                refs,
                {'DS1_test2': paf_a, 'DS2_hifiasm': paf_b},
                seqs,
                set(seqs),
                informative=informative,
            )
            alts = {
                row['dataset']: row
                for row in built.decisions['searches']['chr6']['selection']['alternatives']
            }
            self.assertEqual(alts['DS1_test2']['penalty_bp'], 0)
            self.assertEqual(alts['DS2_hifiasm']['penalty_bp'], 0)

        # Case B (05_Dm_nT2T CM113949.1 pattern): DS6_hap1 (h1tg...) + DS8_verkko -> hifiasm vs verkko -> exempt.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            paf_h = root / 'h.paf'
            paf_v = root / 'v.paf'
            refs = {'CM113949.1': 30_000_000, 'CM113950.1': 30_000_000}
            paf_h.write_text(
                'h1tg000001l\t30000000\t0\t20000000\t+\tCM113949.1\t30000000\t0\t20000000\t19980000\t20000000\t60\n'
                'h1tg000001l\t30000000\t20000000\t30000000\t+\tCM113950.1\t30000000\t0\t10000000\t9980000\t10000000\t60\n'
            )
            paf_v.write_text(
                'unassigned-0000001\t30000000\t0\t20000000\t+\tCM113949.1\t30000000\t0\t20000000\t19980000\t20000000\t60\n'
                'unassigned-0000001\t30000000\t20000000\t30000000\t+\tCM113950.1\t30000000\t0\t10000000\t9980000\t10000000\t60\n'
            )
            seqs = {
                ('DS6_hap1', 'h1tg000001l'): _VirtualSeq(30_000_000),
                ('DS8_verkko', 'unassigned-0000001'): _VirtualSeq(30_000_000),
            }
            informative = {k: (Interval(0, len(v)),) for k, v in seqs.items()}
            built = build_backbone(
                root,
                refs,
                {'DS6_hap1': paf_h, 'DS8_verkko': paf_v},
                seqs,
                set(seqs),
                informative=informative,
            )
            alts = {
                row['dataset']: row
                for row in built.decisions['searches']['CM113949.1']['selection']['alternatives']
            }
            self.assertEqual(alts['DS6_hap1']['penalty_bp'], 0)
            self.assertEqual(alts['DS8_verkko']['penalty_bp'], 0)

    def test_three_dataset_mix_two_hifiasm_plus_one_verkko_grants_exemption_to_all_three(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            paf_ds2 = root / 'ds2.paf'
            paf_ds4 = root / 'ds4.paf'
            paf_ds3 = root / 'ds3.paf'
            refs = {'chr1': 30_000_000, 'chr2': 30_000_000}
            paf_ds2.write_text(
                'h1tg000001l\t30000000\t0\t20000000\t+\tchr1\t30000000\t0\t20000000\t19980000\t20000000\t60\n'
                'h1tg000001l\t30000000\t20000000\t30000000\t+\tchr2\t30000000\t0\t10000000\t9980000\t10000000\t60\n'
            )
            paf_ds4.write_text(
                'ptg000001l\t30000000\t0\t20000000\t+\tchr1\t30000000\t0\t20000000\t19980000\t20000000\t60\n'
                'ptg000001l\t30000000\t20000000\t30000000\t+\tchr2\t30000000\t0\t10000000\t9980000\t10000000\t60\n'
            )
            paf_ds3.write_text(
                'vk_1\t30000000\t0\t20000000\t+\tchr1\t30000000\t0\t20000000\t19980000\t20000000\t60\n'
                'vk_1\t30000000\t20000000\t30000000\t+\tchr2\t30000000\t0\t10000000\t9980000\t10000000\t60\n'
            )
            seqs = {
                ('DS2_hap12', 'h1tg000001l'): _VirtualSeq(30_000_000),
                ('DS4_output_prefix.bp.p_ctg', 'ptg000001l'): _VirtualSeq(30_000_000),
                ('DS3_verkko', 'vk_1'): _VirtualSeq(30_000_000),
            }
            informative = {k: (Interval(0, len(v)),) for k, v in seqs.items()}
            built = build_backbone(
                root,
                refs,
                {
                    'DS2_hap12': paf_ds2,
                    'DS4_output_prefix.bp.p_ctg': paf_ds4,
                    'DS3_verkko': paf_ds3,
                },
                seqs,
                set(seqs),
                informative=informative,
            )
            alts = {
                row['dataset']: row
                for row in built.decisions['searches']['chr1']['selection']['alternatives']
            }
            self.assertEqual(alts['DS2_hap12']['penalty_bp'], 0)
            self.assertEqual(alts['DS4_output_prefix.bp.p_ctg']['penalty_bp'], 0)
            self.assertEqual(alts['DS3_verkko']['penalty_bp'], 0)

    def test_direct_apply_shared_spill_immunity_fallback_contig_name_extraction(self):
        primary = {'chr12': 68_553_000, 'chr05': 70_000_000}
        entry = ([(0, 68_500_000)], 68_500_000, {'chr05': [(70_234_477, 136_764_477)]}, {'chr05': 66_530_000})

        # Direct call WITHOUT contig_names_by_ds: fallback extracts h1tg000009l & ptg000009l -> both hifiasm -> NO exemption!
        p_hap12 = {
            'chr12': PathScore('DS2_hap12', ((('h1tg000009l', 0, 136_764_477), '+'),), 68_500_000, 68_500_000, 0, 66_530_000, 66_530_000),
            'chr05': PathScore('DS2_hap12', (), 0, 0),
        }
        p_pctg = {
            'chr12': PathScore('DS4_output_prefix.bp.p_ctg', ((('ptg000009l', 0, 136_764_477), '+'),), 68_500_000, 68_500_000, 0, 66_530_000, 66_530_000),
            'chr05': PathScore('DS4_output_prefix.bp.p_ctg', (), 0, 0),
        }
        spill_same = {
            'DS2_hap12': {'chr12': [entry]},
            'DS4_output_prefix.bp.p_ctg': {'chr12': [entry]},
        }
        exempt_same = _apply_shared_spill_immunity([p_hap12, p_pctg], spill_same, primary)
        self.assertEqual(exempt_same, {'DS2_hap12': {}, 'DS4_output_prefix.bp.p_ctg': {}})
        self.assertEqual(p_hap12['chr12'].penalty, 66_530_000)
        self.assertEqual(p_pctg['chr12'].penalty, 66_530_000)

        # Direct call WITHOUT contig_names_by_ds: DS6_hap1 (h1tg...) + DS8_verkko (vk_1) -> distinct -> exemption GRANTED!
        p_h1 = {
            'chr12': PathScore('DS6_hap1', ((('h1tg000001l', 0, 136_764_477), '+'),), 68_500_000, 68_500_000, 0, 66_530_000, 66_530_000),
            'chr05': PathScore('DS6_hap1', (), 0, 0),
        }
        p_vk = {
            'chr12': PathScore('DS8_verkko', ((('vk_1', 0, 136_764_477), '+'),), 68_500_000, 68_500_000, 0, 66_530_000, 66_530_000),
            'chr05': PathScore('DS8_verkko', (), 0, 0),
        }
        spill_diff = {'DS6_hap1': {'chr12': [entry]}, 'DS8_verkko': {'chr12': [entry]}}
        exempt_diff = _apply_shared_spill_immunity([p_h1, p_vk], spill_diff, primary)
        self.assertEqual(exempt_diff['DS6_hap1'], {'chr12': {'chr05'}})
        self.assertEqual(exempt_diff['DS8_verkko'], {'chr12': {'chr05'}})
        self.assertEqual(p_h1['chr12'].penalty, 0)
        self.assertEqual(p_vk['chr12'].penalty, 0)

        # Explicit assembler_by_ds overrides generic names/contigs to collapse same-assembler datasets.
        p_a = {
            'chr12': PathScore('DS_A', ((('scf1', 0, 136_764_477), '+'),), 68_500_000, 68_500_000, 0, 66_530_000, 66_530_000),
            'chr05': PathScore('DS_A', (), 0, 0),
        }
        p_b = {
            'chr12': PathScore('DS_B', ((('scf2', 0, 136_764_477), '+'),), 68_500_000, 68_500_000, 0, 66_530_000, 66_530_000),
            'chr05': PathScore('DS_B', (), 0, 0),
        }
        spill_meta = {'DS_A': {'chr12': [entry]}, 'DS_B': {'chr12': [entry]}}
        exempt_meta = _apply_shared_spill_immunity(
            [p_a, p_b],
            spill_meta,
            primary,
            assembler_by_ds={'DS_A': 'hifiasm', 'DS_B': 'hifiasm'},
        )
        self.assertEqual(exempt_meta, {'DS_A': {}, 'DS_B': {}})
        self.assertEqual(p_a['chr12'].penalty, 66_530_000)
        self.assertEqual(p_b['chr12'].penalty, 66_530_000)

    def test_p1_1_prepended_small_unplaced_contigs_and_near_t2t_pool_fallback(self):
        """P1-1: Length-sorted contig_names_by_ds (Case A) and pool_cnames fallback (Case B)."""
        chr12 = 'GWHFILF00000012.1'
        chr05 = 'GWHFILF00000005.1'
        refs = {chr12: 68_553_000, chr05: 70_000_000}

        def _run_case(ds2_seqs, *, assembler_by_ds=None):
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                paf_ds2 = root / 'ds2.paf'
                paf_ds4 = root / 'ds4.paf'
                paf_ds3 = root / 'ds3.paf'
                paf_ds2.write_text(
                    f'h1tg000009l\t136764477\t0\t68500000\t+\t{chr12}\t68553000\t0\t68500000\t68450000\t68500000\t60\n'
                    f'h1tg000009l\t136764477\t70234477\t136764477\t+\t{chr05}\t70000000\t0\t66530000\t66480000\t66530000\t60\n'
                )
                paf_ds4.write_text(
                    f'ptg000009l\t136764477\t0\t68500000\t+\t{chr12}\t68553000\t0\t68500000\t68450000\t68500000\t60\n'
                    f'ptg000009l\t136764477\t70234477\t136764477\t+\t{chr05}\t70000000\t0\t66530000\t66480000\t66530000\t60\n'
                )
                paf_ds3.write_text(
                    f'ctg000001\t68220000\t0\t68220000\t+\t{chr12}\t68553000\t0\t68220000\t68180000\t68220000\t60\n'
                )
                seqs = {}
                seqs.update(ds2_seqs)
                seqs[('DS4_output_prefix.bp.p_ctg', 'ptg000009l')] = _VirtualSeq(136_764_477)
                seqs[('DS3_nextdenovo', 'ctg000001')] = _VirtualSeq(68_220_000)
                informative = {k: (Interval(0, len(v)),) for k, v in seqs.items()}
                built = build_backbone(
                    root,
                    refs,
                    {
                        'DS2_hap12': paf_ds2,
                        'DS4_output_prefix.bp.p_ctg': paf_ds4,
                        'DS3_nextdenovo': paf_ds3,
                    },
                    seqs,
                    set(seqs),
                    informative=informative,
                    assembler_by_ds=assembler_by_ds,
                )
                alts = {
                    row['dataset']: row
                    for row in built.decisions['searches'][chr12]['selection']['alternatives']
                }
                return built.decisions['searches'][chr12]['dataset'], alts

        # Case A: 120 small 5 kb unplaced_* contigs inserted ahead of 119 large h1tg* contigs.
        ds2_case_a = {
            ('DS2_hap12', f'unplaced_{i:04d}'): _VirtualSeq(5_000) for i in range(120)
        }
        for i in range(1, 120):
            length = 136_764_477 if i == 9 else 2_000_000
            ds2_case_a[('DS2_hap12', f'h1tg{i:06d}l')] = _VirtualSeq(length)
        winner_a, alts_a = _run_case(ds2_case_a)
        self.assertEqual(alts_a['DS2_hap12']['penalty_bp'], 66_530_000)
        self.assertEqual(alts_a['DS4_output_prefix.bp.p_ctg']['penalty_bp'], 66_530_000)
        self.assertEqual(winner_a, 'DS3_nextdenovo')

        # Case B: 12 megabase h1tg* contigs + 180 small 5 kb unplaced_* contigs (h1tg < 50% of top 200,
        # but mounted pool is 100% h1tg*).
        ds2_case_b = {
            ('DS2_hap12', f'unplaced_{i:04d}'): _VirtualSeq(5_000) for i in range(180)
        }
        for i in range(1, 13):
            length = 136_764_477 if i == 9 else 50_000_000
            ds2_case_b[('DS2_hap12', f'h1tg{i:06d}l')] = _VirtualSeq(length)
        winner_b, alts_b = _run_case(ds2_case_b)
        self.assertEqual(alts_b['DS2_hap12']['penalty_bp'], 66_530_000)
        self.assertEqual(alts_b['DS4_output_prefix.bp.p_ctg']['penalty_bp'], 66_530_000)
        self.assertEqual(winner_b, 'DS3_nextdenovo')

        # Explicit known assembler still takes priority over pool_cnames h1tg* heuristic.
        _, alts_override = _run_case(ds2_case_b, assembler_by_ds={'DS2_hap12': 'verkko'})
        self.assertEqual(alts_override['DS2_hap12']['penalty_bp'], 0)
        self.assertEqual(alts_override['DS4_output_prefix.bp.p_ctg']['penalty_bp'], 0)

    def test_p1_2_assembler_metadata_rejects_symlinks_and_layout_error(self):
        """P1-2: Never follow symlinks or bypass LayoutError into legacy v1 fallback."""
        with tempfile.TemporaryDirectory() as tmp_root, tempfile.TemporaryDirectory() as tmp_ext:
            ext = Path(tmp_ext)
            outside_tsv = ext / 'outside.tsv'
            outside_tsv.write_text('dataset_name\tassembler\nDS1\tsnooped_external_value\n', encoding='utf-8')
            (ext / 'datasets.tsv').write_text('dataset_name\tassembler\nDS1\tsnooped_dir_value\n', encoding='utf-8')

            # 1. Symlinked metadata/datasets.tsv pointing outside root.
            root1 = Path(tmp_root) / 'case_symlink_file'
            (root1 / 'metadata').mkdir(parents=True)
            (root1 / 'metadata' / 'datasets.tsv').symlink_to(outside_tsv)
            self.assertEqual(_assembler_metadata_by_ds(root1), {})

            # 2. Symlinked metadata/ directory pointing outside root.
            root2 = Path(tmp_root) / 'case_symlink_dir'
            root2.mkdir(parents=True)
            (root2 / 'metadata').symlink_to(ext, target_is_directory=True)
            self.assertEqual(_assembler_metadata_by_ds(root2), {})

            # 3. Symlinked .runtime triggering LayoutError while legacy metadata/datasets.tsv exists.
            root3 = Path(tmp_root) / 'case_symlink_runtime'
            (root3 / 'metadata').mkdir(parents=True)
            (root3 / 'metadata' / 'datasets.tsv').write_text(
                'dataset_name\tassembler\nDS1\tbypassed_layout_error\n',
                encoding='utf-8',
            )
            (root3 / '.runtime').symlink_to(ext, target_is_directory=True)
            self.assertEqual(_assembler_metadata_by_ds(root3), {})

            # 4. Clean regular metadata/datasets.tsv inside root still reads properly.
            root4 = Path(tmp_root) / 'case_clean'
            (root4 / 'metadata').mkdir(parents=True)
            (root4 / 'metadata' / 'datasets.tsv').write_text(
                'dataset_name\tassembler\nDS1\thifiasm\n',
                encoding='utf-8',
            )
            self.assertEqual(_assembler_metadata_by_ds(root4), {'DS1': 'hifiasm'})

    def test_p2_1_assembler_metadata_comments_blank_lines_and_malformed_bytes(self):
        """P2-1: Filter blank/# comment lines and fail closed on invalid UTF-8 / NUL bytes."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            meta = root / 'metadata'
            meta.mkdir()
            tsv = meta / 'datasets.tsv'

            # Leading blank lines & # comment lines still parse cleanly.
            tsv.write_text(
                '\n'
                '   \n'
                '# generated by pipeline\n'
                '  # indented comment\n'
                'dataset_name\tassembler\n'
                '\n'
                '# mid-file comment\n'
                'DS_A\thifiasm\n',
                encoding='utf-8',
            )
            self.assertEqual(_assembler_metadata_by_ds(root), {'DS_A': 'hifiasm'})

            # Invalid UTF-8 bytes return {} without crashing.
            tsv.write_bytes(b'dataset_name\tassembler\nDS_A\t\xff\xfe\n')
            self.assertEqual(_assembler_metadata_by_ds(root), {})

            # Embedded NUL bytes return {} without crashing.
            tsv.write_bytes(b'dataset_name\tassembler\nDS_A\thifi\x00asm\n')
            self.assertEqual(_assembler_metadata_by_ds(root), {})

            # Oversized CSV field (> default 128 KiB csv.field_size_limit) triggers csv.Error -> {}.
            tsv.write_text('dataset_name\tassembler\nDS_A\t' + ('a' * 200_000) + '\n', encoding='utf-8')
            self.assertEqual(_assembler_metadata_by_ds(root), {})


class SecondaryRefsOrganelleAndOutlierTests(unittest.TestCase):
    """Upgrade D: organelle & extreme tiny unplaced reference filtering."""

    def test_organelle_name_tokens_excluded(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            refs = {
                'chr1': 50_000_000,
                'chr2': 45_000_000,
                'chrM': 16_569,
                'MT': 16_569,
                'chrMT': 16_569,
                'Pltd': 154_478,
                'Pt': 154_478,
                'chrC': 154_478,
                'chloroplast_genome': 154_478,
                'mitochondrion': 16_600,
                'plastid': 140_000,
                'chrUn_001': 200_000,
            }
            excluded = secondary_refs(root, refs)
            self.assertEqual(
                excluded,
                {
                    'chrM',
                    'MT',
                    'chrMT',
                    'Pltd',
                    'Pt',
                    'chrC',
                    'chloroplast_genome',
                    'mitochondrion',
                    'plastid',
                    'chrUn_001',
                },
            )

    def test_assembly_report_non_nuclear_and_organelle_roles_excluded(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'assembly_report.txt').write_text(
                '# Sequence-Name\tSequence-Role\tAssigned-Molecule\tAssigned-Molecule-Location/Type\tGenBank-Accn\tRelationship\tRefSeq-Accn\tAssembly-Unit\tSequence-Length\tUCSC-style-name\n'
                '1\tassembled-molecule\t1\tChromosome\tCM0001.1\t=\tNC_000001.1\tPrimary Assembly\t100000000\tchr1\n'
                'MT\tassembled-molecule\tMT\tMitochondrion\tAY0001.1\t=\tNC_002333.2\tnon-nuclear\t16616\tchrM\n'
                'Pltd\tassembled-molecule\tPltd\tChloroplast\tAP0001.1\t=\tNC_000932.1\tnon-nuclear\t154478\tchrC\n'
                'scf1\tunplaced-scaffold\tna\tna\tJB0001.1\t=\tna\tPrimary Assembly\t250000\tna\n'
            )
            refs = {
                'NC_000001.1': 100_000_000,
                'NC_002333.2': 16_616,
                'NC_000932.1': 154_478,
                'JB0001.1': 250_000,
            }
            self.assertEqual(secondary_refs(root, refs), {'NC_002333.2', 'NC_000932.1', 'JB0001.1'})

    def test_size_outlier_guard_excludes_mishima_mtdna_and_dm_tiny_wgs_without_report(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # Mirrors 06_Mishima (large chromosomes + 16.6 kb NC_002333.2) and 05_Dm (7 nuclear
            # chromosomes including 1.35 Mb chr4 + 5 unplaced WGS contigs < 100 kb).
            dm_refs = {
                'JBMFZO010000001.1': 23_500_000,
                'JBMFZO010000002.1': 25_300_000,
                'JBMFZO010000003.1': 28_100_000,
                'JBMFZO010000004.1': 32_100_000,
                'JBMFZO010000005.1': 1_350_000,
                'JBMFZO010000006.1': 23_500_000,
                'JBMFZO010000007.1': 3_670_000,
                'JBMFZO010000008.1': 50_000,
                'JBMFZO010000009.1': 42_000,
                'JBMFZO010000010.1': 31_000,
                'JBMFZO010000011.1': 22_000,
                'JBMFZO010000012.1': 18_000,
                'NC_002333.2': 16_616,
                # >= 100 kb must NOT be dropped by size-outlier guard.
                'JBMFZO010000099.1': 120_000,
            }
            excluded = secondary_refs(root, dm_refs)
            self.assertEqual(
                excluded,
                {
                    'JBMFZO010000008.1',
                    'JBMFZO010000009.1',
                    'JBMFZO010000010.1',
                    'JBMFZO010000011.1',
                    'JBMFZO010000012.1',
                    'NC_002333.2',
                },
            )

    def test_small_synthetic_test_refs_never_falsely_excluded(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # 50 kb median synthetic genome with a 500 bp ref: median < 5 Mb => NEVER excluded.
            toy_refs = {f'chr{i}': 50_000 for i in range(1, 7)}
            toy_refs['tiny_chr'] = 500
            self.assertEqual(secondary_refs(root, toy_refs), set())

            # 1 Mb median synthetic genome: still < 5 Mb => NEVER excluded.
            mid_refs = {f'chr{i}': 1_000_000 for i in range(1, 7)}
            mid_refs['tiny_chr'] = 2_000
            self.assertEqual(secondary_refs(root, mid_refs), set())

            # Large median (5 Mb) with a 50 kb ref (1.0% >= 0.5%): NOT excluded.
            border_refs = {f'chr{i}': 5_000_000 for i in range(1, 6)}
            border_refs['one_pct'] = 50_000
            border_refs['tiny_20k'] = 20_000
            self.assertEqual(secondary_refs(root, border_refs), {'tiny_20k'})


if __name__ == '__main__':
    unittest.main()
