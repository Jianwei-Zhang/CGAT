import tempfile
import unittest
from pathlib import Path

from backbone_comparison import overview


class Comparison(unittest.TestCase):
    def test_aggregate_all_alignments_and_validate_axes(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "raw.paf"
            p.write_text("q\t500\t0\t100\t-\tt\t1000\t500\t600\t90\t100\t60\n" * 5003)
            z = overview(p, {"q": 500}, {"t": 1000})
            self.assertTrue(z["aggregated"])
            self.assertEqual(len(z["blocks"]), 2000)
            self.assertEqual(sum(b["count"] for b in z["blocks"]), 5003)
            self.assertEqual(z, overview(p, {"q": 500}, {"t": 1000}))
            with self.assertRaises(ValueError):
                overview(p, {"t": 500}, {"q": 1000})
