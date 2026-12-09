import tempfile
import unittest
from pathlib import Path

from server.tools.lgz_core.q0_backbone_prepare import build_backbone, place_contig
from server.tools.lgz_core.q0_dataset_backbone import PathScore, select


class SelectionTests(unittest.TestCase):
    def test_extra_components_can_restore_missing_coverage(self):
        short = PathScore("short", ('a',), 10_000, 8_430)
        longer = PathScore("long", ('b', 'c', 'd'), 9_960, 9_960)
        for paths in ([short, longer], [longer, short]):
            self.assertIs(select(paths, 10_000), longer)

    def test_inclusive_band_then_oriented_footprint_and_input_order(self):
        top = PathScore("top", ('x', 'y'), 10_000, 10_000)
        near = PathScore("near", ('a',), 9_950, 9_900)
        lower_raw = PathScore("other", ('b',), 9_900, 9_900)
        tie = PathScore("tie", ('c',), 9_950, 9_900)
        for first, second in ((near, tie), (tie, near)):
            self.assertIs(select([top, lower_raw, first, second], 10_000), first)
        outside = PathScore("outside", ('z',), 10_000, 9_899)
        self.assertIs(select([outside, top], 10_000), top)

    def test_marginal_gain_cannot_buy_pathological_fragmentation(self):
        simple = PathScore("simple", ('a',), 9_800, 9_800)
        fragments = PathScore("fragments", tuple(range(51)), 9_910, 9_910)
        scaffold = PathScore("scaffold", ('s',), 9_910, 9_910, 50)
        for fragmented in (fragments, scaffold):
            self.assertIs(select([fragmented, simple], 10_000), simple)

    def test_empty_candidates_are_fallback_only(self):
        a = PathScore("empty", (), 0, 0)
        b = PathScore("also-empty", (), 0, 0)
        c = PathScore("nonempty", ("x",), 15, 10)
        self.assertIs(select([a, b], 100), a)
        self.assertIs(select([a, c], 100), c)

    def test_split_contig_without_strict_majority_stays_unplaced(self):
        hits = [(0, 50, '+', '3L', 0, 50, 60), (50, 99, '+', '3R', 0, 49, 60)]
        self.assertIsNone(place_contig(hits, 100))


class BackboneTests(unittest.TestCase):
    def test_indexed_overlap_checks_reverse_mapping_across_indels(self):
        from server.tools.lgz_core.reference_rows import ReferenceRows
        from server.tools.lgz_core.structural_support import ReferenceSupport
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            paf = root / 'result.paf'
            # After the insertion and deletion, both tails map to [17,20).
            paf.write_text('a\t10\t0\t10\t+\tchr\t100\t10\t20\t8\t12\t60\tcg:Z:4=2I1X2D3=\n'
                           'b\t6\t0\t6\t-\tchr\t100\t17\t23\t6\t6\t60\tcg:Z:6=\n')
            seq = {('ds','a'):'A'*10, ('ds','b'):'T'*6}
            built = build_backbone(root, {'chr':100}, {'ds':paf}, seq, set(seq))
            support = ReferenceSupport(ReferenceRows({'ds':paf}, built.decisions['reference_row_index']))
            left = dict(dataset_name='ds',contig_name='a',orientation='+',source_start=1,source_end=10)
            right = dict(dataset_name='ds',contig_name='b',orientation='-',source_start=1,source_end=6)
            agrees, evidence = support.compare(left,right,3)
            self.assertTrue(agrees)
            self.assertEqual(len(evidence),2)
            self.assertFalse(support.compare(left,dict(right,source_end=5),3)[0])

    def test_duplicate_hits_do_not_turn_sparse_support_into_whole_source_placement(self):
        hit = (0, 17, '+', 'chr', 0, 17, 60)
        self.assertIsNone(place_contig([hit] * 10, 100))

    def test_internal_candidate_is_not_a_terminal_join(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            paf = root / 'ref.paf'
            paf.write_text('main\t100\t0\t60\t+\tchr\t100\t0\t60\t60\t60\t60\n'
                           'main\t100\t80\t100\t+\tchr\t100\t80\t100\t20\t20\t60\n'
                           'inside\t30\t0\t30\t-\tchr\t100\t55\t85\t30\t30\t60\n')
            seq = {('ds', 'main'): 'A'*100, ('ds', 'inside'): 'G'*30}
            result = build_backbone(root, {'chr': 100}, {'ds': paf}, seq, set(seq))
            self.assertEqual(result.records, {'chr': 'A'*100})
            self.assertEqual(result.decisions['internal_candidates'], [dict(dataset='ds', chromosome='chr',
                             contig='inside', orientation='-', enclosing_contig='main', additional_ref_bp=20,
                             host_intervals=[dict(reference=[60,80], source=[60,80], source_gaps=[])])])
            self.assertEqual(len(result.decisions['occupied_intervals']), 1)

    def test_distant_split_tail_does_not_swallow_intermediate_contigs(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            paf = root / 'ref.paf'
            # Mirrors 6_Mishima-AB NC_141024.2: a small contig with a distant 2.5 kb tail
            # must place at its primary collinear block and never swallow intermediate contigs.
            paf.write_text(
                'left\t1200\t0\t1200\t-\tchr\t80000000\t45780000\t46982000\t1200\t1200\t60\n'
                'small_split\t220\t0\t200\t+\tchr\t80000000\t46961000\t46982000\t200\t200\t60\n'
                'small_split\t220\t195\t220\t+\tchr\t80000000\t76970000\t76972500\t25\t25\t49\n'
                'mid1\t1000\t0\t1000\t+\tchr\t80000000\t48019000\t58493000\t1000\t1000\t60\n'
                'mid2\t800\t0\t800\t-\tchr\t80000000\t59473000\t67967000\t800\t800\t60\n'
                'right\t500\t0\t500\t+\tchr\t80000000\t76970000\t79292000\t500\t500\t60\n'
            )
            seq = {
                ('ds', 'left'): 'A' * 1200,
                ('ds', 'small_split'): 'C' * 220,
                ('ds', 'mid1'): 'G' * 1000,
                ('ds', 'mid2'): 'T' * 800,
                ('ds', 'right'): 'A' * 500,
            }
            result = build_backbone(root, {'chr': 80_000_000}, {'ds': paf}, seq, set(seq))
            placed = [s['source']['contig'] for s in result.decisions['searches']['chr']['path']['slices']]
            self.assertEqual(placed, ['left', 'mid1', 'mid2', 'right'])

    def test_reverse_strand_collinear_blocks_merge_symmetrically_without_far_tail(self):
        # Reverse-strand collinear hits: as ref increases, query decreases.
        hits = [
            (800_000, 1_500_000, '-', 'chr', 10_000_000, 10_700_000, 60),
            (0, 750_000, '-', 'chr', 10_750_000, 11_500_000, 60),
            (0, 5_000, '-', 'chr', 50_000_000, 50_005_000, 45),
        ]
        self.assertEqual(place_contig(hits, 1_500_000), ('chr', '-', 10_000_000, 11_500_000))

    def test_gpm_window_mapq_255_is_trusted_while_generic_mapq_255_is_ignored(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            paf = root / 'ref.paf'
            paf.write_text(
                'win_ctg\t2000\t0\t1000\t+\tchr\t5000\t0\t1000\t1000\t1000\t255\tzw:Z:gpm_window_00000000\n'
                'win_ctg\t2000\t1000\t2000\t+\tchr\t5000\t1000\t2000\t1000\t1000\t255\tzw:Z:gpm_window_00000001\n'
                'raw_255\t1000\t0\t1000\t+\tchr\t5000\t3000\t4000\t1000\t1000\t255\n'
            )
            seq = {('ds', 'win_ctg'): 'A' * 2000, ('ds', 'raw_255'): 'G' * 1000}
            result = build_backbone(root, {'chr': 5000}, {'ds': paf}, seq, set(seq))
            placed = [s['source']['contig'] for s in result.decisions['searches']['chr']['path']['slices']]
            self.assertEqual(placed, ['win_ctg'])
            self.assertEqual(len(result.decisions['reference_row_index']['ds']['win_ctg']), 2)

    def test_large_deletion_in_continuous_contig_stays_merged_and_absorbs_internal_repeat(self):
        # Mirrors 2_ZS11 A01 ptg000012l (18.4 Mb + 20.7 Mb across a 5 Mb centromere contraction):
        # both large collinear arms must merge so a small internal repeat at 21.6 Mb is not
        # mis-ordered before position 0.
        hits = [
            (0, 18_400_000, '+', 'A01', 0, 18_400_000, 60),
            (18_402_000, 39_140_000, '+', 'A01', 23_370_000, 44_100_000, 60),
        ]
        self.assertEqual(place_contig(hits, 39_140_000), ('A01', '+', 0, 44_100_000))

    def test_wrapped_contig_secondary_block_prunes_enclosed_backtracking_contig(self):
        # Mirrors 06_Mishima-AB NC_141024.2: ptg000048c has two same-strand '-' blocks
        # covering [38.77M, 42.80M] and [42.80M, 45.30M]. ptg000063l at [44.81M, 44.88M]
        # is 100% enclosed inside ptg000048c's second block and must be pruned, along with
        # any contig straddling the seam [42.75M, 42.85M], while ptg000060l extending past
        # 45.30M to 45.49M must be retained.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            paf = root / 'ref.paf'
            paf.write_text(
                'ptg000028l\t2000\t0\t2000\t-\tNC_141024.2\t81415375\t0\t35418319\t2000\t2000\t60\n'
                'ptg000048c\t6525\t0\t4023\t-\tNC_141024.2\t81415375\t38774214\t42797361\t4023\t4023\t60\n'
                'ptg000048c\t6525\t4003\t6525\t-\tNC_141024.2\t81415375\t42797361\t45301534\t2500\t2522\t60\n'
                'seam_dup\t100\t0\t100\t-\tNC_141024.2\t81415375\t42750000\t42850000\t100\t100\t60\n'
                'ptg000063l\t71\t0\t71\t-\tNC_141024.2\t81415375\t44807982\t44878976\t71\t71\t60\n'
                'ptg000060l\t232\t0\t221\t+\tNC_141024.2\t81415375\t45264776\t45485633\t221\t221\t60\n'
            )
            seq = {
                ('ds', 'ptg000028l'): 'A' * 2000,
                ('ds', 'ptg000048c'): 'C' * 6525,
                ('ds', 'seam_dup'): 'T' * 100,
                ('ds', 'ptg000063l'): 'G' * 71,
                ('ds', 'ptg000060l'): 'A' * 232,
            }
            result = build_backbone(root, {'NC_141024.2': 81_415_375}, {'ds': paf}, seq, set(seq))
            placed = [s['source']['contig'] for s in result.decisions['searches']['NC_141024.2']['path']['slices']]
            self.assertEqual(placed, ['ptg000028l', 'ptg000048c', 'ptg000060l'])
            self.assertEqual(result.decisions['internal_candidates'], [])

    def test_secondary_block_with_internal_hole_records_internal_candidate_without_mounting(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            paf = root / 'ref.paf'
            # host has primary [0, 600] and dense secondary [1000, 1200] with an internal hole [1080, 1120]
            # (80% covered >= 50% density). filler covers [1075, 1125], filling the 40 bp hole.
            paf.write_text(
                'host\t800\t0\t600\t-\tchr\t2000\t0\t600\t600\t600\t60\n'
                'host\t800\t720\t800\t-\tchr\t2000\t1000\t1080\t80\t80\t60\n'
                'host\t800\t600\t680\t-\tchr\t2000\t1120\t1200\t80\t80\t60\n'
                'filler\t50\t0\t50\t+\tchr\t2000\t1075\t1125\t50\t50\t60\n'
            )
            seq = {('ds', 'host'): 'A' * 800, ('ds', 'filler'): 'G' * 50}
            result = build_backbone(root, {'chr': 2000}, {'ds': paf}, seq, set(seq))
            placed = [s['source']['contig'] for s in result.decisions['searches']['chr']['path']['slices']]
            self.assertEqual(placed, ['host'])
            self.assertEqual(len(result.decisions['internal_candidates']), 1)
            ic = result.decisions['internal_candidates'][0]
            self.assertEqual((ic['contig'], ic['enclosing_contig'], ic['additional_ref_bp']), ('filler', 'host', 40))

    def test_sparse_distant_repeat_pair_does_not_swallow_legitimate_intermediate_contig(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            paf = root / 'ref.paf'
            # host has primary [0, 10M] plus two tiny 5 kb same-strand repeats spanning a 55 kb hull
            # (density 10kb/55kb < 50%): legitimate 40 kb contig inside [50.005M, 50.045M] must stay.
            paf.write_text(
                'host\t1000\t0\t980\t+\tchr\t60000000\t0\t10000000\t980\t980\t60\n'
                'host\t1000\t980\t985\t+\tchr\t60000000\t50000000\t50005000\t5\t5\t60\n'
                'host\t1000\t990\t995\t+\tchr\t60000000\t50050000\t50055000\t5\t5\t60\n'
                'legit\t400\t0\t400\t+\tchr\t60000000\t50005000\t50045000\t400\t400\t60\n'
            )
            seq = {('ds', 'host'): 'A' * 1000, ('ds', 'legit'): 'C' * 400}
            result = build_backbone(root, {'chr': 60_000_000}, {'ds': paf}, seq, set(seq))
            placed = [s['source']['contig'] for s in result.decisions['searches']['chr']['path']['slices']]
            self.assertEqual(placed, ['host', 'legit'])
