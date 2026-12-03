import tempfile
import unittest
from pathlib import Path

from backbone_test_support import job, load


class Report(unittest.TestCase):
    def test_skips_have_no_time_or_cache_claim(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = job(Path(tmp))
            final = load(root / "06_report/01_lgz/final_summary.json")
            self.assertEqual(final["reference_mode"], "self_backbone")
            self.assertEqual(final["final_q_version"], "q3")
            self.assertTrue(final["final_path"]["chromosomes"])
            self.assertEqual(final["backbone_stages"]["stages"][3]["status"], "skipped")
            rows = final["stage_timing_summary"]["units"]
            skipped = [r for r in rows if r["reason"] == "no_explicit_donors"]
            self.assertEqual(len(skipped), 3)
            self.assertTrue(
                all(
                    r["execution"] == "not_run"
                    and r["elapsed_seconds"] is None
                    and r["peak_rss_mb"] is None
                    for r in skipped
                )
            )
            self.assertTrue(
                any(
                    r["unit"] == "backbone_baseline" and r["execution"] == "computed"
                    for r in rows
                )
            )
            html = (root / "06_report/report.html").read_text()
            self.assertIn("Input backbone", html)
            self.assertIn("no_explicit_donors", html)
