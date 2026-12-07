"""donor_locus_policy_v2: interval-local donor authorization from one frozen locality."""

import tempfile
import unittest
from pathlib import Path

from server.tests.locality_fixture import paf, write_paf
from server.tools.lgz_core import reference_locality as rl
from server.tools.lgz_core.donor_assignment_policy import (
    LOCUS_POLICY, POLICY, PROOF_REASONS_V2, AnchorProof, AssignmentPolicy, LocusAssignmentPolicy, assess_donor_v2,
    audit_rows, locality_pins, policy_class, prepare_binding, snapshot,
)
from server.tools.lgz_core.q0_sources import Q0EvidenceError

M = 1_000_000
AXES = {name: 50_000_000 for name in ("Chr09", "Chr10", "chr1", "chr2", "chr3")}
CONTIGS = {
    # MH63-style: a Chr09 exclusive arm whose MAPQ-0 secondary on Chr10 inflated v1 rows.
    "mh": (M, [paf("mh", M, 0, 700_000, "+", "Chr09", 0, 700_000),
               paf("mh", M, 50_000, 700_000, "+", "Chr10", 0, 650_000, mq=0, tp="S", de=0.02)]),
    "chimera": (2 * M, [paf("chimera", 2 * M, 0, M, "+", "chr1", 0, M),
                        paf("chimera", 2 * M, M, 2 * M, "+", "chr2", 5 * M, 6 * M)]),
    "chimera70": (2 * M, [paf("chimera70", 2 * M, 0, 1_400_000, "+", "chr1", 0, 1_400_000),
                          paf("chimera70", 2 * M, 1_400_000, 2 * M, "+", "chr2", 5 * M, 5_600_000)]),
    "partial": (M, [paf("partial", M, 0, 300_000, "+", "chr1", 0, 300_000)]),
    "tie": (M, [paf("tie", M, 0, M, "+", "chr1", 0, M, de=0.001),
                paf("tie", M, 0, M, "+", "chr2", 0, M, de=0.004)]),
    "lone": (M, [paf("lone", M, 0, M, "+", "chr3", 0, M)]),
    "absent": (M, []),
}
V1_ROWS = [
    # chr_assignments.tsv as v1 would freeze it (no MAPQ filter; >= 60%).
    dict(dataset_name="ds", seq_name="mh", seq_length_bp=str(M), assigned_chr_name="Chr09", source_orientation="+",
         orientation_source="ref_alignment", support_bp="700000"),
    dict(dataset_name="ds", seq_name="mh", seq_length_bp=str(M), assigned_chr_name="Chr10", source_orientation="+",
         orientation_source="ref_alignment", support_bp="650000"),
    dict(dataset_name="ds", seq_name="tie", seq_length_bp=str(M), assigned_chr_name="chr1", source_orientation="+",
         orientation_source="ref_alignment", support_bp=str(M)),
    dict(dataset_name="ds", seq_name="tie", seq_length_bp=str(M), assigned_chr_name="chr2", source_orientation="+",
         orientation_source="ref_alignment", support_bp=str(M)),
    dict(dataset_name="ds", seq_name="lone", seq_length_bp=str(M), assigned_chr_name="chr3", source_orientation="+",
         orientation_source="ref_alignment", support_bp=str(M)),
]


def locality():
    with tempfile.TemporaryDirectory() as d:
        path = write_paf(Path(d) / "x.paf", [line for _, rows in CONTIGS.values() for line in rows])
        return rl.build_reference_locality({"ds": path}, {("ds", q): n for q, (n, _) in CONTIGS.items()}, AXES)


def candidate(contig, chrom, start=None, end=None, **extra):
    row = dict(chr=chrom, source_dataset="ds", source_contig=contig, outcome="candidate", candidate_id=f"{contig}-{chrom}")
    if start is not None:
        row.update(source_start=start, source_end=end)
    row.update(extra)
    return row


class LocusPolicyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.locality = locality()
        doc = snapshot(V1_ROWS, {("ds", q): n for q, (n, _) in CONTIGS.items()}, sorted(AXES))
        cls.v1 = AssignmentPolicy(doc)
        cls.v2 = LocusAssignmentPolicy(doc, lambda: cls.locality)

    def check(self, policy, row, role="addition", **kwargs):
        reason = policy.check(row, role, **kwargs)
        return reason, row.get("assignment_decision")

    def test_binding_and_class_selection(self):
        self.assertEqual(self.v1.binding, {"policy": POLICY, "snapshot_sha256": self.v1.digest})
        self.assertEqual(self.v2.binding["policy"], LOCUS_POLICY)
        self.assertEqual(self.v2.binding["locality_kernel"], rl.KERNEL)
        self.assertIs(policy_class(None), AssignmentPolicy)
        self.assertIs(policy_class({"policy": POLICY}), AssignmentPolicy)
        self.assertIs(policy_class({"policy": LOCUS_POLICY}), LocusAssignmentPolicy)
        self.assertEqual(prepare_binding(self.v1, ["a"], {}), {**self.v1.binding, "axes": ["a"]})
        self.assertEqual(prepare_binding(self.v1, ["a"], {"donor_policy": POLICY}), {**self.v1.binding, "axes": ["a"]})
        self.assertEqual(prepare_binding(self.v1, ["a"], {"donor_policy": LOCUS_POLICY}),
                         {**self.v2.binding, "axes": ["a"]})
        self.assertEqual(locality_pins({"threads": "1"}), {})
        with self.assertRaises(Q0EvidenceError):
            locality_pins({"donor_policy": "v3"})

    def test_clean_arm_allowed_crossing_rejected_touching_allowed(self):
        # 70/30 chimera: majority arm (chr1) allowed up to junction; 1 bp across rejected.
        reason, d = self.check(self.v2, candidate("chimera70", "chr1", 100_001, 200_000))
        self.assertIsNone(reason)
        self.assertEqual((d["status"], d["reason"], d["locality"]["interval"]), ("allowed", "arm_local_target", [100_000, 200_000]))
        self.assertIsNone(self.check(self.v2, candidate("chimera70", "chr1", 1_300_001, 1_400_000))[0])  # touching the junction
        reason, d = self.check(self.v2, candidate("chimera70", "chr1", 1_300_001, 1_400_001))  # one base across
        self.assertEqual(reason, "donor_crosses_suspected_junction")
        self.assertEqual(d["tier"], 5)
        # Used + extracted anchor hull is what is relied on.
        reason, _ = self.check(self.v2, candidate("chimera70", "chr1", 1_200_001, 1_300_000,
                                                  extract_source_start=1_200_001, extract_source_end=1_405_000))
        self.assertEqual(reason, "donor_crosses_suspected_junction")
        # Exact 50/50 chimera treats chr1 and chr2 symmetrically (both require two-flank proof).
        self.assertEqual(self.check(self.v2, candidate("chimera", "chr1", 100_001, 200_000))[0],
                         "minority_arm_without_two_flanks")
        self.assertEqual(self.check(self.v2, candidate("chimera", "chr2", 1_100_001, 1_200_000))[0],
                         "minority_arm_without_two_flanks")

    def test_foreign_arm_guides_rejected_mh63_cross_chromosome(self):
        for action in ("delete", "replace"):
            guide = candidate("mh", "Chr10", 100_001, 200_000, action=action, mapq=0)
            self.assertIsNone(self.check(self.v1, dict(guide), "guide")[0])  # the historical false authorization
            reason, d = self.check(self.v2, guide, "guide")
            self.assertEqual((reason, d["locality"]["cls"]), ("donor_in_foreign_arm", "unique_single_arm"))
        self.assertIsNone(self.check(self.v2, candidate("mh", "Chr09", 100_001, 200_000), "guide")[0])

    def test_chimera_without_frozen_rows_has_no_blind_free_pass(self):
        self.assertIsNone(self.check(self.v1, candidate("chimera", "chr3", 100_001, 200_000))[0])  # v1: grt_promoted
        self.assertEqual(self.check(self.v2, candidate("chimera", "chr3", 100_001, 200_000))[0], "donor_in_foreign_arm")
        self.assertEqual(self.check(self.v2, candidate("chimera", "chr2", 1_500_001, 1_600_000))[0],
                         "minority_arm_without_two_flanks")

    def test_unlocalized_interval_requires_independent_proof(self):
        row = candidate("partial", "chr2", 600_001, 700_000)
        reason, d = self.check(self.v2, row)
        self.assertEqual((reason, d["locality"]["reason"]), ("unlocalized_interval_without_proof", "unlocalized_interval"))
        local = self.locality.authorize_donor_interval("ds", "partial", 600_000, 700_000, "chr2", "addition")
        profile = self.v2.profiles["ds", "partial"]
        proof = AnchorProof("chr2", "two_discriminating_target_flanks_v1", ("a", "b"))
        self.assertEqual(assess_donor_v2(profile, local, target_chr="chr2", role="addition", anchor_proof=proof).reason,
                         "unlocalized_interval_with_proof")
        terminal = AnchorProof("chr2", "terminal_unique_anchor_v1", ("a",))
        self.assertEqual(assess_donor_v2(profile, local, target_chr="chr2", role="terminal_addition",
                                         anchor_proof=terminal).status, "allowed")
        # A truly non-localized source keeps the strict v1 gate (promotion).
        self.assertIsNone(self.check(self.v2, candidate("absent", "chr2", 1, 1000))[0])

    def test_co_mapping_needs_two_flanks_never_a_terminal_flank(self):
        reason, d = self.check(self.v2, candidate("tie", "chr1", 1, 100_000))
        self.assertEqual((reason, d["tier"]), ("minority_arm_without_two_flanks", 1))
        local = self.locality.authorize_donor_interval("ds", "tie", 0, 100_000, "chr1", "addition")
        profile = self.v2.profiles["ds", "tie"]
        two = AnchorProof("chr1", "two_discriminating_target_flanks_v1", ("a", "b"))
        self.assertEqual(assess_donor_v2(profile, local, target_chr="chr1", role="addition", anchor_proof=two).status, "allowed")
        one = AnchorProof("chr1", "two_discriminating_target_flanks_v1", ("a",))
        self.assertEqual(assess_donor_v2(profile, local, target_chr="chr1", role="addition", anchor_proof=one).status, "rejected")
        self.assertEqual(self.check(self.v2, candidate("tie", "chr1", 1, 100_000), "terminal_addition")[0],
                         "ambiguous_assignment_single_terminal_anchor")
        self.assertIn("minority_arm_without_two_flanks", PROOF_REASONS_V2)

    def test_preliminary_contig_cache_defers_mixed_contigs(self):
        # repair_structural's interval-free probe.
        probe = dict(chr="chr1", source_dataset="ds", source_contig="chimera")
        self.assertIsNone(self.v2.check(probe, "guide", preliminary=True))
        self.assertEqual((probe["assignment_decision"]["status"], probe["assignment_decision"]["tier"]), ("deferred", 1))
        foreign = dict(chr="chr1", source_dataset="ds", source_contig="lone")
        self.assertEqual(self.v2.check(foreign, "guide", preliminary=True), "donor_in_foreign_arm")
        local = dict(chr="chr3", source_dataset="ds", source_contig="lone")
        self.assertIsNone(self.v2.check(local, "guide", preliminary=True))
        self.assertEqual(local["assignment_decision"]["tier"], 0)
        # A final interval-free check over a mixed contig uses the whole contig.
        final = dict(chr="chr1", source_dataset="ds", source_contig="chimera")
        self.assertEqual(self.v2.check(final, "guide"), "donor_crosses_suspected_junction")

    def test_unaxed_and_missing_profiles(self):
        self.assertIsNone(self.v2.check(candidate("lone", "chrUn", 1, 10), "addition"))
        with self.assertRaises(Q0EvidenceError):
            self.v2.check(candidate("missing", "chr1", 1, 10), "addition")

    def test_audit_rows_replay_to_the_same_decision(self):
        rows = [candidate("chimera", "chr1", 100_001, 200_000), candidate("mh", "Chr10", 1, 10_000),
                candidate("partial", "chr2", 600_001, 700_000), candidate("tie", "chr2", 1, 1000),
                candidate("absent", "chr3", 1, 1000)]
        for row in rows:
            self.v2.check(row, "guide")
        for row in audit_rows(rows):
            c = row["assignment_decision"]
            local, interval, deferred = self.v2.locality_decision(row, c["role"], row["chr"])
            self.assertFalse(deferred)
            self.assertEqual(c["locality"], dict(local.doc(), interval=list(interval)))
            replay = assess_donor_v2(self.v2.profiles[row["source_dataset"], row["source_contig"]], c["locality"],
                                     target_chr=row["chr"], role=c["role"])
            self.assertEqual((replay.status, replay.tier, replay.reason), (c["status"], c["tier"], c["reason"]))

    def test_v1_policy_never_loads_a_locality(self):
        self.assertFalse(self.v1.locality_active)
        with self.assertRaises(Q0EvidenceError):
            self.v1.locality()


if __name__ == "__main__":
    unittest.main()
