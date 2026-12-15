import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from backbone_comparison import _default_threads, overview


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

    def test_default_threads_respects_prepare_options_and_affinity_cap(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            meta = root / "metadata"
            meta.mkdir(parents=True)
            (meta / "prepare_options.tsv").write_text("key\tvalue\nthreads\t24\n", encoding="utf-8")
            with patch("backbone_comparison.os.sched_getaffinity", return_value=set(range(4)), create=True):
                self.assertEqual(_default_threads(root), 4)
            with patch("backbone_comparison.os.sched_getaffinity", return_value=set(range(32)), create=True):
                self.assertEqual(_default_threads(root), 6)
            (meta / "prepare_options.tsv").write_text("key\tvalue\nthreads\t3\n", encoding="utf-8")
            with patch("backbone_comparison.os.sched_getaffinity", return_value=set(range(32)), create=True):
                self.assertEqual(_default_threads(root), 3)
            (meta / "prepare_options.tsv").unlink()
            with patch("backbone_comparison.os.sched_getaffinity", return_value=set(range(32)), create=True):
                self.assertEqual(_default_threads(root), 6)
