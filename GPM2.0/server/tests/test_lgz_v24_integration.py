import unittest
from pathlib import Path
import tempfile

from lgz_core.stage_alignment import _copy_disambig_allowed, _refill_pair, refill_consistency, _competition
from lgz_core.donor_assignment_policy import LocusAssignmentPolicy, reads_splice_proof
from lgz_core.lgz_reads_assist import SCHEMA as READS_SCHEMA, discover_workspace_reads
from lgz_core.common import sha256_ascii
from refinement_admission import _verified_overhang_trim
from telomere_admission import strong_anchor, conserved_tip


class FakeSeqParent:
    def __init__(self, seq: bytes):
        self._seq = seq

    def seq(self, chrom, start, end):
        return self._seq[start:end]


class TestLgzV24Integration(unittest.TestCase):
    def test_copy_disambig_bounds(self):
        left = {"ds_targets": {"t1", "t2"}, "offsets": {("t1", "+", 1000), ("t1", "+", 20000)}, "trim": 0}
        right = {"ds_targets": {"t1", "t3"}, "offsets": {("t1", "+", 70000), ("t1", "+", 90000)}, "trim": 0}
        self.assertTrue(_copy_disambig_allowed(left, right, overlap=False, reference=True, legacy=False))
        self.assertFalse(_copy_disambig_allowed(left, right, overlap=True, reference=True, legacy=False))
        self.assertFalse(_copy_disambig_allowed(left, right, overlap=False, reference=False, legacy=False))
        # Non-flush trimmed anchors must not use local copy disambiguation
        self.assertFalse(_copy_disambig_allowed({**left, "trim": 50}, right, overlap=False, reference=True, legacy=False))
        # Boundary: 15 paired targets OK, 16 blocked
        t15 = {f"t{i}" for i in range(15)}
        self.assertTrue(_copy_disambig_allowed({"ds_targets": t15, "offsets": left["offsets"], "trim": 0},
                                               {"ds_targets": t15, "offsets": right["offsets"], "trim": 0},
                                               overlap=False, reference=True, legacy=False))
        many_targets = {f"t{i}" for i in range(16)}
        left_hi = {"ds_targets": many_targets, "offsets": {("t1", "+", 1000)}, "trim": 0}
        right_hi = {"ds_targets": many_targets, "offsets": {("t1", "+", 70000)}, "trim": 0}
        self.assertFalse(_copy_disambig_allowed(left_hi, right_hi, overlap=False, reference=True, legacy=False))
        # Boundary: 1000 rival pairs OK (1001*1 - 1 = 1000), 1001 blocked
        left_1000 = {"ds_targets": {"t1"}, "offsets": {("t1", "+", i * 1000) for i in range(1001)}, "trim": 0}
        right_1 = {"ds_targets": {"t1"}, "offsets": {("t1", "+", 5000000)}, "trim": 0}
        self.assertTrue(_copy_disambig_allowed(left_1000, right_1, overlap=False, reference=True, legacy=False))
        left_1001 = {"ds_targets": {"t1"}, "offsets": {("t1", "+", i * 1000) for i in range(1002)}, "trim": 0}
        self.assertFalse(_copy_disambig_allowed(left_1001, right_1, overlap=False, reference=True, legacy=False))

    def test_local_copy_disambig_rejects_shifted_equal_and_conflicting_projection(self):
        class FakeLocus:
            def __init__(self, map_by_key):
                self.map_by_key = map_by_key
            def alignments(self, ds, contig):
                return self.map_by_key.get((ds, contig), [])

        class FakePolicy:
            def __init__(self, profiles, locus):
                self.profiles = profiles
                self.locus = locus

        def make_hit(a, b, c, d, t="chr1", strand="+", mq=60):
            return {"ops": [(b - a, "M")], "a": a, "b": b, "c": c, "d": d,
                    "t": t, "strand": strand, "mq": mq, "secondary": False, "window": False}

        path = [
            {"segment_kind": "source", "length": 10000, "dataset_name": "Q", "contig_name": "cL", "source_start": 1, "source_end": 10000, "orientation": "+", "evidence_ids": []},
            {"segment_kind": "gap", "length": 100, "evidence_ids": []},
            {"segment_kind": "source", "length": 10000, "dataset_name": "Q", "contig_name": "cR", "source_start": 1, "source_end": 10000, "orientation": "+", "evidence_ids": []},
        ]
        gap = {"chr": "chr1", "start0": 10000, "end0": 10100}
        member = {"dataset_name": "D", "contig_name": "d1", "orientation": "+", "source_start": 1, "source_end": 200000}
        # Expected ref_delta = (20000 - 9999 - 1) = 10000
        base_hits = {
            ("Q", "cL"): [make_hit(0, 10000, 0, 10000)],
            ("Q", "cR"): [make_hit(0, 10000, 20000, 30000)],
        }
        # 1. Equal-length shifted copy [23k, 33k) vs [20k, 30k): MUST reject even with donor projection!
        left = {"side": "L", "target": "t1", "strand": "+", "qlen": 10000, "qend": 10000, "tend": 20000, "tstart": 10000,
                "trim": 0, "global_rival": True, "multi": False, "other_target": False,
                "offsets": {("t1", "+", 20000), ("t1", "+", 23000)}}
        right = {"side": "R", "target": "t1", "strand": "+", "qlen": 10000, "qstart": 0, "tstart": 30000, "tend": 40000,
                 "trim": 0, "global_rival": True, "multi": False, "other_target": False,
                 "offsets": {("t1", "+", 30000), ("t1", "+", 33000)}}
        locus_eq = FakeLocus({**base_hits, ("D", "d1"): [make_hit(10000, 40000, 0, 30000)]})
        pol_ok = FakePolicy({("D", "d1"): {"targets": ["chr1"]}}, locus_eq)
        self.assertIsNone(refill_consistency(left, right, gap, member, 20000, 30000, [0, 0], pol_ok, path, 500000, local_copy_disambig=True))

        # 2. Clearly separated rival (7 kb vs 10 kb), donor projection conflicts by 80 kb: MUST reject!
        left_sep = {**left, "offsets": {("t1", "+", 20000)}}
        right_sep = {**right, "offsets": {("t1", "+", 30000), ("t1", "+", 27000)}}
        locus_conflict = FakeLocus({**base_hits, ("D", "d1"): [make_hit(10000, 40000, 80000, 110000)]})
        pol_conflict = FakePolicy({("D", "d1"): {"targets": ["chr1"]}}, locus_conflict)
        self.assertIsNone(refill_consistency(left_sep, right_sep, gap, member, 20000, 30000, [0, 0], pol_conflict, path, 500000, local_copy_disambig=True))

        # 3. Donor assigned ONLY to another chromosome ("chr2"): MUST reject!
        pol_wrong_chr = FakePolicy({("D", "d1"): {"targets": ["chr2"]}}, FakeLocus(base_hits))
        self.assertIsNone(refill_consistency(left_sep, right_sep, gap, member, 20000, 30000, [0, 0], pol_wrong_chr, path, 500000, local_copy_disambig=True))

        # 4. Clearly separated rival (7 kb vs 10 kb), right chr, consistent/absent projection: MUST accept!
        pol_good = FakePolicy({("D", "d1"): {"targets": ["chr1"]}}, locus_eq)
        self.assertEqual(refill_consistency(left_sep, right_sep, gap, member, 20000, 30000, [0, 0], pol_good, path, 500000, local_copy_disambig=True), 0)

    def test_discover_workspace_reads_scans_01_inputs_03_reads(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            reads_dir = root / "01_inputs" / "03_reads"
            reads_dir.mkdir(parents=True)
            hifi = reads_dir / "HiFi_sample.fastq.gz"
            ont = reads_dir / "ONT_sample.fq.gz"
            hifi.write_bytes(b"fake-hifi")
            ont.write_bytes(b"fake-ont")
            found = discover_workspace_reads(root)
            presets = {row["path"].name: row["preset"] for row in found}
            self.assertEqual(presets, {"HiFi_sample.fastq.gz": "map-hifi", "ONT_sample.fq.gz": "map-ont"})

    def test_verified_overhang_trim_refinement_admission(self):
        row_ok = {
            "flank_trim_proof": {"L": {"trim": 450, "authority": "reads"}},
        }
        self.assertTrue(_verified_overhang_trim(row_ok, "L", 450))
        self.assertFalse(_verified_overhang_trim(row_ok, "L", 451))
        self.assertFalse(_verified_overhang_trim(row_ok, "R", 450))
        self.assertFalse(_verified_overhang_trim({}, "L", 450))

    def test_telomere_admission_aligned_gates(self):
        bindings = [
            {"original_id": "m1/1/ccs", "input_sha256": "a" * 64},
            {"original_id": "m2/2/ccs", "input_sha256": "b" * 64},
        ]
        self.assertTrue(strong_anchor({
            "anchor_identity": 0.955,
            "anchor_aligned_bp": 3500,
            "proximal_clip_bp": 100,
            "bindings": bindings,
        }))
        self.assertFalse(strong_anchor({
            "anchor_identity": 0.949,
            "anchor_aligned_bp": 3500,
            "proximal_clip_bp": 100,
            "bindings": bindings,
        }))
        parent = FakeSeqParent(b"A" * 1000 + b"C" * 5000)
        ext = b"G" * 1000 + b"T" * 500  # non-homologous 500 bp overhang
        self.assertFalse(conserved_tip(parent, "chr1", 6000, "L", 500, ext))
        self.assertTrue(conserved_tip(parent, "chr1", 6000, "L", 500, ext, {
            "tip_trim_bp": 500,
            "support_tier": "multi_molecule",
            "bindings": bindings,
        }))
        # Single molecule must NOT unlock non-homologous overhang trim
        self.assertFalse(conserved_tip(parent, "chr1", 6000, "L", 500, ext, {
            "tip_trim_bp": 500,
            "support_tier": "multi_molecule",
            "bindings": [bindings[0]],
        }))


if __name__ == "__main__":
    unittest.main()
