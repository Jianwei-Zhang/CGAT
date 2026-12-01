import unittest

from q0_materialize_panel import plan


def row(chrom, *, run='A', name='ctg:-', strategy='selected'):
    return dict(run=run, chr=chrom, strategy=strategy, dataset='ds', components='1',
                unknown_joins='0', oriented_contigs=name)


class PanelPlanTest(unittest.TestCase):
    def test_project_scope_and_exclusions(self):
        paths, used = plan([row('X', run='B'), row('X'), row('un', strategy='excluded_unplaced')],
                           'A', ['X', 'un'])
        self.assertEqual(paths, {'X': [(('ds', 'ctg'), '-')]})
        self.assertEqual(used, {('ds', 'ctg')})

    def test_refuse_double_occupancy_and_missing_groups(self):
        with self.assertRaisesRegex(ValueError, 'repeated source'):
            plan([row('X'), row('Y')], 'A', ['X', 'Y'])
        with self.assertRaisesRegex(ValueError, 'reference catalog'):
            plan([row('X')], 'A', ['X', 'Y'])
