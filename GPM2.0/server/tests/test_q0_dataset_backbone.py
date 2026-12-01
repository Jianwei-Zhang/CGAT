import tempfile
import unittest
from pathlib import Path

from server.tools.lgz_core.q0_backbone_prepare import build_backbone, place_contig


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
