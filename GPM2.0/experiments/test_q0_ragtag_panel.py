import unittest

from q0_ragtag_panel import PathScore, select


class SelectorTest(unittest.TestCase):
    def test_dominance(self):
        base = PathScore("DS1", ("x", "y"), 90, 89)
        for alt in (PathScore("DS2", ("a",), 95, 85), PathScore("DS2", ("a",), 88, 88),
                    PathScore("DS2", ("a", "b", "c"), 99, 98)):
            self.assertEqual(select([base, alt], 100), base)
        better = PathScore("DS2", ("a",), 94, 92)
        self.assertEqual(select([base, better], 100), better)

    def test_empty_primary(self):
        empty = PathScore("DS1", (), 0, 0)
        alt = PathScore("DS2", ("a", "b"), 90, 80)
        self.assertEqual(select([empty, alt], 100), alt)
        self.assertEqual(select([empty], 100), empty)
