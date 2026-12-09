"""Unit tests for Q0 backbone prepare upgrades A–D."""
import tempfile
import unittest
from pathlib import Path

from server.tools.lgz_core.q0_backbone_prepare import (
    _foreign_spill_bp,
    _foreign_spill_by_target,
    _uncovered_bp,
    build_backbone,
    dataset_paths,
    place_contig,
    secondary_refs,
)
from server.tools.lgz_core.q0_sources import Interval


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
