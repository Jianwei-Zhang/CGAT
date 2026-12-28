"""Demand-driven flank assays on short synthetic windows only."""
from pathlib import Path
import unittest

from server.tests import test_lgz_overlap_anchor_v24 as fixtures
from server.tests.test_lgz_reads_assist import assay, dna, hit


class FlankDemandTests(unittest.TestCase):
    def test_repetitive_tip_is_discardable_but_shoulder_is_not(self):
        tail = "C"*700 + "A"*600 + "T"*500
        for shoulder, expected in [(dna(1500), 1800), ("G"*1500, 0)]:
            row = dict(object_id="g", L=dna(6700, 71)+shoulder+tail)
            lines = [hit(i, "flank:g:L", 10000, 0, 8200, clip_r=500) for i in range(5)]
            result = assay.run_lgz_reads_assay(Path("."), gap_flanks=[row], _paf_stream=lines)
            entry = result["flank_trims"]["g"]
            self.assertEqual(entry["L"], expected)
            evidence = entry["evidence"]["L"]
            self.assertEqual((evidence["clip_reads"], evidence["spanning_reads"]), (5, 0))
            self.assertEqual(evidence["reason"], "supported" if expected else "repetitive_flank")

    def test_short_overlap_tips_request_assay_only_with_strong_nondense_anchors(self):
        f = fixtures.AnchorTests()
        f.setUp()
        self.addCleanup(f.doCleanups)
        a, z, b = dna(7000, 72), dna(500, 73), dna(7000, 74)
        for trim, length, targets, expected in [(100, 7000, 1, False), (101, 7000, 1, True),
                (1000, 7000, 1, True), (190, 4000, 1, False), (190, 7000, 16, False)]:
            left = a[:length]+z
            # A single mismatch inside the 10-base seam passes the initial
            # CIGAR gate, but the overlap still needs an exact anchor.
            f.locus(fixtures.change(left, len(left)-3)+dna(trim, 75), z+b)
            for _ in range(targets):
                f.pair("ds", left+b, len(left), length, trim=trim)
            self.assertFalse(f.build())
            self.assertEqual(bool(f.stats[f.obj].get("needs_flank_assay")), expected)
            self.assertEqual(f.stats[f.obj]["dense_array"], targets == 16)
            if expected:
                self.assertIn("refill_overlap_weak_anchor", f.failures)
                self.assertFalse(f.build(f.assay(trim)))  # Reads cannot excuse a bad seam.
