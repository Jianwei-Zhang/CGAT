"""Small Step2 guide and signed-reference fixtures; no external data or mapper."""
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from server.tests import test_lgz_overlap_anchor_v24 as fixtures
from server.tests.test_lgz_fill_recovery import paf
from server.tests.test_q0_admission import dna
from server.tools.lgz_core import repair_structural as repair, stage_alignment as aln


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        self.f = fixtures.AnchorTests()
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)

    def test_tip_indel_with_gapped_anchor_replays(self):
        f = self.f
        a, z, b = dna(4000, 31), dna(16913, 32), dna(4000, 33)
        x = z[:-8] + "G" + z[-8:]
        self.assertNotEqual(x[-10:], z[-10:])
        f.locus(a+x, z+b)
        donor = a+z+b
        f.pair("ds", donor, len(a+z), len(a))
        # The last ten paired columns straddle the ambiguous placement of the I.
        matches = 9989 + sum(u == v for u, v in zip(x[-10:], z[-10:]))
        f.lines[0] = paf(f.flanks[0][0], 10000, 0, 10000, "t0", len(donor),
                         len(a+z)-9999, len(a+z), matches, "9989M1I10M")
        c, = f.build()
        self.assertEqual(c["guide_overlap"]["copy_spans"], [len(x), len(z)])
        self.assertEqual(f.replay(c), donor)

    def test_sparse_resync_needs_both_shoulders_and_bounded_edit(self):
        z = dna(12000, 34)
        for size in (11, 50, 51):
            copy = z[:4000] + dna(size, 35) + z[4000:]
            self.assertEqual(repair._sparse_guide_variants(z, copy) is not None, size <= 50)
        self.assertIsNone(repair._sparse_guide_variants(z, z[:19]+"A"*30+z[19:]))

    def test_span_consensus_uses_observed_cuts_and_rejects_disagreement(self):
        f = self.f
        a, z, b = dna(4000, 36), dna(12000, 37), dna(4000, 38)
        f.locus(a+z, z+b)
        for name in ("A", "B"):
            f.pair(name, a+z+b, len(a+z), len(a))
        # Isolate span voting from wavefront endpoint selection. Only the
        # selected guide may remove its own witnessed pair of Q copies.
        for delta in (5, 20, 21):
            exact = ((len(z), len(z)), z, z, z)
            shifted = ((len(z)+delta, len(z)), z, a[-delta:]+z, z)
            with patch.object(repair, "_guide_witness", side_effect=[shifted, exact] * 2):
                rows = f.build()
                if delta > 20:
                    self.assertFalse(rows)
                else:
                    c, = rows
                    self.assertEqual(c["member_id"], "t1")
                    self.assertEqual(f.replay(c), a+z+b)

    def policy(self, right_start, target="C"):
        f = self.f
        def alignments(ds, name):
            n = len(f.sources[ds, name])
            return [dict(t="C", strand="+", mq=60, secondary=False, window=False, a=0, b=n,
                         c=50000 + (right_start if name == "y" else 0), ops=[(n, "M")])]
        return SimpleNamespace(axes={"C"}, paths=f.paths, locus=SimpleNamespace(alignments=alignments),
                               profiles={("ds", "t0"): {"targets": [target]}})

    def test_signed_reference_disambiguation_and_replay(self):
        f = self.f
        a, z, b = dna(8000, 42), dna(18322, 43), dna(8000, 44)
        for overlap in (True, False):
            left, right, trim = (a+z, z+b, 0) if overlap else (a+dna(100, 45), b, 100)
            lcut, rcut = (len(a+z), len(a)) if overlap else (len(a), len(a+z))
            f.locus(left, right)
            # A partial competing diagonal with a bad seam counts even though
            # it is not itself a legal splice. Keep the full tract unique.
            name, query = f.flanks[1]
            start, n = rcut+48000, int(.86*len(query))
            donor = a+z+b+dna(start-len(a+z+b), 46)+fixtures.change(query[:n], 0)
            f.pair("ds", donor, lcut, rcut, trim=trim)
            f.lines.append(paf(name, len(query), 0, n, "t0", len(donor), start, start+n, n-1, f"{n}M"))
            policy = self.policy(rcut)
            c, = f.build(assignment=policy)
            self.assertEqual(c["reference_distance"], 0)
            self.assertEqual(c["overlap_bp"], 18322 if overlap else 0)
            self.assertEqual(f.replay(c, assignment=policy), a+z+b)
            self.assertFalse(f.build(assignment=self.policy(rcut, "other")))
            self.assertFalse(f.build(assignment=self.policy(2*lcut-rcut)))
            with self.assertRaisesRegex(AssertionError, "ambiguous refill reference locus"):
                f.replay(c, assignment=self.policy(rcut, "other"))

    def test_equal_negative_spans_and_high_copy_blocked(self):
        f = self.f
        a, z, b = dna(8000, 52), dna(18322, 53), dna(8000, 54)
        f.locus(a+z, z+b)
        donor = a+z+b+dna(40000, 55)
        f.pair("ds", donor, len(a+z), len(a))
        policy = self.policy(len(a))
        for (name, query), start in zip(f.flanks, (len(a+z)-10000, len(a))):
            f.lines.append(paf(name, len(query), 0, 10000, "t0", len(donor),
                               start+30000, start+40000, 10000, "10000M"))
        self.assertFalse(f.build(assignment=policy))
        for i in range(32):
            for name, query in f.flanks:
                f.lines.append(paf(name, len(query), 0, 10000, "t0", len(donor),
                                   35000+i, 45000+i, 10000, "10000M"))
        with patch.object(aln, "_refill_pair", side_effect=AssertionError("high copy reached splice")):
            self.assertFalse(f.build(assignment=policy))
        self.assertFalse(f.stats[f.obj].get("needs_flank_assay"))

    def test_negative_strand_signed_overlap_disambiguation_and_replay(self):
        f = self.f
        a, z, b = dna(8000, 62), dna(18322, 63), dna(8000, 64)
        lcut, rcut = len(a + z), len(a)
        f.locus(a + z, z + b)
        name, query = f.flanks[1]
        start, n = rcut + 48000, int(.86 * len(query))
        fwd_donor = a + z + b + dna(start - len(a + z + b), 65) + fixtures.change(query[:n], 0)
        rc_donor = aln.reverse_complement(fwd_donor)
        f.pair("ds", fwd_donor, lcut, rcut, reverse=True)
        c_rc = len(rc_donor) - start - n
        f.lines.append(paf(name, len(query), 0, n, "t0", len(rc_donor), c_rc, c_rc + n, n - 1, f"{n}M", "-"))

        def alignments(ds, cname):
            length = len(f.sources[ds, cname])
            if cname == "t0":
                return [dict(t="C", strand="-", mq=60, secondary=False, window=False, a=0, b=length,
                             c=50000, ops=[(length, "M")])]
            return [dict(t="C", strand="+", mq=60, secondary=False, window=False, a=0, b=length,
                         c=50000 + (rcut if cname == "y" else 0), ops=[(length, "M")])]

        policy = SimpleNamespace(axes={"C"}, paths=f.paths, locus=SimpleNamespace(alignments=alignments),
                                 profiles={("ds", "t0"): {"targets": ["C"]}})
        c, = f.build(assignment=policy)
        self.assertEqual(c["orientation"], "-")
        self.assertEqual(c["reference_distance"], 0)
        self.assertEqual(c["overlap_bp"], 18322)
        self.assertEqual(f.replay(c, assignment=policy), a + z + b)

    def test_same_dataset_q_arms_count_agreeing_q_side_and_guide(self):
        f = self.f
        a, z, b = dna(4000, 72), dna(14000, 73), dna(4000, 74)
        x = fixtures.change(z, 7000)
        # Both adjacent Q segments belong to the same dataset 'Q'; one non-incident guide 'ds'
        # breaks the tie 2:1 with distinct datasets ['Q', 'ds'].
        f.locus(a + x, z + b)
        self.assertEqual(f.paths["C"][0]["dataset_name"], f.paths["C"][2]["dataset_name"])
        f.pair("ds", a + z + b, len(a + z), len(a))
        c, = f.build()
        self.assertEqual(c["guide_overlap"]["snp_votes"], [[7000, z[7000], ["Q", "ds"]]])
        self.assertEqual(f.replay(c), a + z + b)

    def test_microsatellite_indel_in_long_guide_overlap_resolves_and_replays(self):
        f = self.f
        a, b = dna(4000, 81), dna(4000, 82)
        left_part, right_part = dna(11000, 83), dna(11000, 84)
        # 6-bp repeat-unit indel inside a microsatellite tract outside the 10 kb flanks (matching 07_mhaESC 82833b49).
        x = left_part + "TCTTTCTTTC" + "CTTC" * 10 + right_part
        z = left_part + "TCTTTCTTTCTTTC" + "CTTC" * 10 + right_part
        f.locus(a + x, z + b)
        f.pair("ds", a + z + b, len(a + z), len(a))
        c, = f.build()
        self.assertEqual(c["guide_overlap"]["retained_copy"], "right")
        self.assertEqual(f.replay(c), a + z + b)
