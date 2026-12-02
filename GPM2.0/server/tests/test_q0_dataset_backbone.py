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
