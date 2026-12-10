"""Cross-chromosome large-arm junctions are decided by raw reads, not by assembly agreement."""

from __future__ import annotations

import copy
import tempfile
from pathlib import Path
import unittest

from server.tools.lgz_core.q0_breakpoints import (
    INTERNAL_COLLAPSE_KIND,
    READ_EVIDENCE_ADMISSION,
    review,
)
from server.tools.lgz_core.q0_sources import Q0EvidenceError
from server.tools.lgz_core.q0_chimera_assay import (
    AssayMetrics,
    CandidateJunction,
    ChimeraConfig,
    CollinearBlock,
    OpposingAssessment,
    READ_EVIDENCE_ADMISSION as ASSAY_READ_EVIDENCE_ADMISSION,
    ReadAlignment,
    TargetSpec,
    _build_collinear_blocks,
    _expose_embedded_foreign_blocks,
    _filter_nonredundant_blocks,
    _split_block_at_foreign_pocket,
    build_breakpoint_certificate,
    discover_chimera_candidates,
    parse_dataset_paf,
    read_evidence_eligible,
    score_junction_alignments,
    select_proposed_parent_assessments,
)

EVIDENCE = "a" * 64
LIBRARY = "b" * 64


def _metrics(**overrides) -> AssayMetrics:
    base = dict(
        libraries=(LIBRARY,),
        evidence_sha256=EVIDENCE,
        powered=True,
        credible_spans=0,
        left_controls=20,
        right_controls=20,
        left_alternative=30,
        right_alternative=30,
    )
    base.update(overrides)
    return AssayMetrics(**base)


def _candidate(**overrides) -> CandidateJunction:
    base = dict(
        dataset="DS1_test2",
        contig="chr6",
        contig_length=210_317_888,
        left_target="chr6",
        left_strand="+",
        left_edge=61_083_304,
        left_ref_edge=60_900_000,
        left_arm_bp=61_000_000,
        right_target="chr4",
        right_strand="-",
        right_edge=61_083_304,
        right_ref_edge=16_863_393,
        right_arm_bp=16_860_000,
        primary_identity=0.999,
        kind="translocation",
    )
    base.update(overrides)
    return CandidateJunction(**base)


def _assessment(candidate, *, shared=False, witnesses=()) -> OpposingAssessment:
    return OpposingAssessment(
        candidate=candidate,
        candidate_method="test2",
        shared_junction=shared,
        shared_datasets=("DS2_hifiasm_bp_p_ctg",) if shared else (),
        opposing_witnesses=tuple(witnesses),
    )


def _paf_row(
    q: str,
    qlen: int,
    qs: int,
    qe: int,
    strand: str,
    t: str,
    tlen: int,
    rs: int,
    re_: int,
) -> str:
    alen = max(qe - qs, re_ - rs)
    nm = max(1, alen - max(1, alen // 1000))
    return f"{q}\t{qlen}\t{qs}\t{qe}\t{strand}\t{t}\t{tlen}\t{rs}\t{re_}\t{nm}\t{alen}\t60\tcg:Z:{qe - qs}="


class CrossChromosomeBlockRetentionTests(unittest.TestCase):
    def test_embedded_foreign_block_survives_plus_strand_host(self):
        """A chr4 block inside a merged + strand chr6 mega-block exposes both junctions."""
        with tempfile.TemporaryDirectory() as tmp:
            paf = Path(tmp) / "ds1_plus.paf"
            qlen = 150_000_000
            refs = {"chr6": 210_000_000, "chr4": 200_000_000}
            paf.write_text(
                "\n".join(
                    [
                        _paf_row("chr6", qlen, 0, 61_000_000, "+", "chr6", 210_000_000, 0, 61_000_000),
                        _paf_row("chr6", qlen, 61_000_000, 77_900_000, "-", "chr4", 200_000_000, 3_000, 16_903_000),
                        _paf_row("chr6", qlen, 77_900_000, 150_000_000, "+", "chr6", 210_000_000, 70_000_000, 142_100_000),
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            lengths = {"chr6": qlen}
            hits = parse_dataset_paf("DS1_test2", paf, refs, lengths, keep_cigar=False)[0]
            blocks = _build_collinear_blocks(hits["chr6"], min_identity=0.95, min_block_bp=250_000)
            self.assertTrue(any(b.target == "chr4" for b in blocks))
            nonredundant = _filter_nonredundant_blocks(blocks, min_exclusive_fraction=0.50)
            self.assertTrue(any(b.target == "chr4" for b in nonredundant))

            candidates, skipped = discover_chimera_candidates("DS1_test2", paf, refs, lengths)
            self.assertEqual(skipped, [])
            cross = [c for c in candidates if c.left_target != c.right_target]
            self.assertEqual(len(cross), 2)
            c_left, c_right = cross
            self.assertEqual(
                (c_left.left_target, c_left.left_strand, c_left.left_edge, c_left.left_ref_edge),
                ("chr6", "+", 61_000_000, 61_000_000),
            )
            self.assertEqual(
                (c_left.right_target, c_left.right_strand, c_left.right_edge, c_left.right_ref_edge),
                ("chr4", "-", 61_000_000, 16_903_000),
            )
            self.assertEqual(
                (c_right.left_target, c_right.left_strand, c_right.left_edge, c_right.left_ref_edge),
                ("chr4", "-", 77_900_000, 3_000),
            )
            self.assertEqual(
                (c_right.right_target, c_right.right_strand, c_right.right_edge, c_right.right_ref_edge),
                ("chr6", "+", 77_900_000, 70_000_000),
            )
            self.assertTrue(all(c.bracket_bp == 0 for c in cross))

    def test_embedded_foreign_block_minus_strand_host_preserves_exact_ref_edges(self):
        """A minus-strand merged host block splits with exact strand-aware ref_at_q_start/end."""
        with tempfile.TemporaryDirectory() as tmp:
            paf = Path(tmp) / "ds1_minus.paf"
            qlen = 150_000_000
            refs = {"chr6": 210_000_000, "chr4": 200_000_000}
            # Multi-hit minus-strand host:
            #   left flank:  q[0..30M] -> r[170M..200M] (-), q[30M..61M] -> r[139M..170M] (-)
            #   foreign:     q[61M..77.9M] -> chr4 r[3k..16.903M] (+)
            #   right flank: q[77.9M..115M] -> r[85M..122.1M] (-), q[115M..150M] -> r[50M..85M] (-)
            paf.write_text(
                "\n".join(
                    [
                        _paf_row("chr6", qlen, 0, 30_000_000, "-", "chr6", 210_000_000, 170_000_000, 200_000_000),
                        _paf_row("chr6", qlen, 30_000_000, 61_000_000, "-", "chr6", 210_000_000, 139_000_000, 170_000_000),
                        _paf_row("chr6", qlen, 61_000_000, 77_900_000, "+", "chr4", 200_000_000, 3_000, 16_903_000),
                        _paf_row("chr6", qlen, 77_900_000, 115_000_000, "-", "chr6", 210_000_000, 85_000_000, 122_100_000),
                        _paf_row("chr6", qlen, 115_000_000, 150_000_000, "-", "chr6", 210_000_000, 50_000_000, 85_000_000),
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            lengths = {"chr6": qlen}
            hits = parse_dataset_paf("DS1_test2", paf, refs, lengths, keep_cigar=False)[0]
            blocks = _build_collinear_blocks(hits["chr6"], min_identity=0.95, min_block_bp=250_000)
            # Confirm merge_collinear_blocks genuinely merged the minus-strand host arms first.
            chr6_blocks = [b for b in blocks if b.target == "chr6"]
            self.assertEqual(len(chr6_blocks), 1)
            self.assertEqual((chr6_blocks[0].q_start, chr6_blocks[0].q_end), (0, 150_000_000))

            candidates, skipped = discover_chimera_candidates("DS1_test2", paf, refs, lengths)
            self.assertEqual(skipped, [])
            self.assertEqual(len(candidates), 2)
            c_left, c_right = candidates
            # On '-' strand: q=61M corresponds to r=139M (min of left flank), NOT 200M!
            self.assertEqual(
                (c_left.left_target, c_left.left_strand, c_left.left_edge, c_left.left_ref_edge),
                ("chr6", "-", 61_000_000, 139_000_000),
            )
            self.assertEqual(
                (c_left.right_target, c_left.right_strand, c_left.right_edge, c_left.right_ref_edge),
                ("chr4", "+", 61_000_000, 3_000),
            )
            # On '-' strand: q=77.9M corresponds to r=122.1M (max of right flank), NOT 50M!
            self.assertEqual(
                (c_right.left_target, c_right.left_strand, c_right.left_edge, c_right.left_ref_edge),
                ("chr4", "+", 77_900_000, 16_903_000),
            )
            self.assertEqual(
                (c_right.right_target, c_right.right_strand, c_right.right_edge, c_right.right_ref_edge),
                ("chr6", "-", 77_900_000, 122_100_000),
            )

    def test_embedded_foreign_block_with_nonzero_gap_and_small_overlap(self):
        """Real PAF junctions have small gaps or micro-homology overlaps (<= max_bracket_bp)."""
        with tempfile.TemporaryDirectory() as tmp:
            paf = Path(tmp) / "ds1_tol.paf"
            qlen = 150_000_000
            refs = {"chr6": 210_000_000, "chr4": 200_000_000}
            # Left junction: 500 bp unaligned gap (host ends at 60_999_500, chr4 starts at 61_000_000)
            # Right junction: 200 bp micro-homology overlap (chr4 ends at 77_900_000, host starts at 77_899_800)
            paf.write_text(
                "\n".join(
                    [
                        _paf_row("chr6", qlen, 0, 60_999_500, "+", "chr6", 210_000_000, 0, 60_999_500),
                        _paf_row("chr6", qlen, 61_000_000, 77_900_000, "-", "chr4", 200_000_000, 3_000, 16_903_000),
                        _paf_row("chr6", qlen, 77_899_800, 150_000_000, "+", "chr6", 210_000_000, 70_000_000, 142_100_200),
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            candidates, skipped = discover_chimera_candidates("DS1_test2", paf, refs, {"chr6": qlen})
            self.assertEqual(skipped, [])
            self.assertEqual(len(candidates), 2)
            c_left, c_right = candidates
            self.assertEqual((c_left.left_edge, c_left.right_edge, c_left.bracket_bp), (60_999_500, 61_000_000, 500))
            self.assertEqual((c_right.left_edge, c_right.right_edge, c_right.bracket_bp), (77_900_000, 77_899_800, 200))

    def test_host_hit_spanning_pocket_interior_does_not_fabricate_split(self):
        """A host hit spanning across or protruding deep into the foreign pocket must veto splitting."""
        spanning_host = CollinearBlock(
            target="chr6",
            strand="+",
            q_start=0,
            q_end=150_000_000,
            r_start=0,
            r_end=150_000_000,
            q_cov=150_000_000,
            r_cov=150_000_000,
            ref_at_q_start=0,
            ref_at_q_end=150_000_000,
            q_ivs=((0, 61_000_000), (60_500_000, 78_500_000), (77_900_000, 150_000_000)),
            r_ivs=((0, 61_000_000), (60_500_000, 78_500_000), (77_900_000, 150_000_000)),
        )
        foreign = CollinearBlock(
            target="chr4",
            strand="-",
            q_start=61_000_000,
            q_end=77_900_000,
            r_start=3_000,
            r_end=16_903_000,
            q_cov=16_900_000,
            r_cov=16_900_000,
            ref_at_q_start=16_903_000,
            ref_at_q_end=3_000,
            q_ivs=((61_000_000, 77_900_000),),
            r_ivs=((3_000, 16_903_000),),
        )
        self.assertEqual(_split_block_at_foreign_pocket(spanning_host, 61_000_000, 77_900_000), [])
        exposed = _expose_embedded_foreign_blocks([spanning_host, foreign])
        self.assertEqual([b.target for b in exposed], ["chr6", "chr4"])
        self.assertEqual((exposed[0].q_start, exposed[0].q_end), (0, 150_000_000))

        # Deep protrusion (> max_boundary_tol_bp) into pocket is also refused.
        deep_protrusion_host = CollinearBlock(
            target="chr6",
            strand="+",
            q_start=0,
            q_end=150_000_000,
            r_start=0,
            r_end=150_000_000,
            q_cov=133_150_000,
            r_cov=133_150_000,
            ref_at_q_start=0,
            ref_at_q_end=150_000_000,
            q_ivs=((0, 61_050_000), (77_900_000, 150_000_000)),
            r_ivs=((0, 61_050_000), (77_900_000, 150_000_000)),
        )
        self.assertEqual(_split_block_at_foreign_pocket(deep_protrusion_host, 61_000_000, 77_900_000), [])

    def test_two_embedded_foreign_pockets_expose_all_four_cross_chr_junctions(self):
        """Iterative splitting exposes multiple non-overlapping embedded foreign pockets."""
        with tempfile.TemporaryDirectory() as tmp:
            paf = Path(tmp) / "ds1_two_pockets.paf"
            qlen = 150_000_000
            refs = {"chr6": 210_000_000, "chr4": 200_000_000, "chr5": 200_000_000}
            paf.write_text(
                "\n".join(
                    [
                        _paf_row("chr6", qlen, 0, 30_000_200, "+", "chr6", 210_000_000, 0, 30_000_200),
                        _paf_row("chr6", qlen, 30_000_000, 45_000_000, "-", "chr4", 200_000_000, 1_000_000, 16_000_000),
                        _paf_row("chr6", qlen, 45_000_500, 79_999_500, "+", "chr6", 210_000_000, 45_000_500, 79_999_500),
                        _paf_row("chr6", qlen, 80_000_000, 95_000_000, "+", "chr5", 200_000_000, 5_000_000, 20_000_000),
                        _paf_row("chr6", qlen, 94_999_800, 150_000_000, "+", "chr6", 210_000_000, 94_999_800, 150_000_000),
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            candidates, skipped = discover_chimera_candidates("DS1_test2", paf, refs, {"chr6": qlen})
            self.assertEqual(skipped, [])
            self.assertEqual(len(candidates), 4)
            self.assertEqual(
                [(c.left_target, c.right_target, c.bracket, c.bracket_bp) for c in candidates],
                [
                    ("chr6", "chr4", (30_000_000, 30_000_200), 200),
                    ("chr4", "chr6", (45_000_000, 45_000_500), 500),
                    ("chr6", "chr5", (79_999_500, 80_000_000), 500),
                    ("chr5", "chr6", (94_999_800, 95_000_000), 200),
                ],
            )

    def test_same_chromosome_opposite_strand_embedded_inversion_does_not_regress(self):
        """An embedded same-chromosome opposite-strand inversion must stay contained, not create bogus pairs."""
        with tempfile.TemporaryDirectory() as tmp:
            paf = Path(tmp) / "same_chr_inv.paf"
            qlen = 100_000_000
            refs = {"chr6": 120_000_000}
            paf.write_text(
                "\n".join(
                    [
                        _paf_row("ctg1", qlen, 0, 40_000_000, "+", "chr6", 120_000_000, 0, 40_000_000),
                        _paf_row("ctg1", qlen, 40_000_000, 50_000_000, "-", "chr6", 120_000_000, 40_000_000, 50_000_000),
                        _paf_row("ctg1", qlen, 50_000_000, 100_000_000, "+", "chr6", 120_000_000, 50_000_000, 100_000_000),
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            candidates, skipped = discover_chimera_candidates("DS1", paf, refs, {"ctg1": qlen})
            self.assertEqual(candidates, [])
            self.assertEqual(skipped, [])

    def test_multiblock_inverted_foreign_insertion_exposes_outer_pocket_junctions(self):
        """An embedded foreign segment split across + and - blocks still exposes the host flanks."""
        with tempfile.TemporaryDirectory() as tmp:
            paf = Path(tmp) / "ds1_inv_foreign.paf"
            qlen = 150_000_000
            refs = {"chr6": 210_000_000, "chr4": 200_000_000}
            paf.write_text(
                "\n".join(
                    [
                        _paf_row("chr6", qlen, 0, 61_000_000, "+", "chr6", 210_000_000, 0, 61_000_000),
                        _paf_row("chr6", qlen, 61_000_000, 69_000_000, "+", "chr4", 200_000_000, 1_000_000, 9_000_000),
                        _paf_row("chr6", qlen, 69_000_000, 77_900_000, "-", "chr4", 200_000_000, 9_000_000, 17_900_000),
                        _paf_row("chr6", qlen, 77_900_000, 150_000_000, "+", "chr6", 210_000_000, 70_000_000, 142_100_000),
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            candidates, skipped = discover_chimera_candidates("DS1_test2", paf, refs, {"chr6": qlen})
            self.assertEqual(skipped, [])
            cross = [c for c in candidates if c.left_target != c.right_target]
            self.assertEqual(len(cross), 2)
            self.assertEqual(
                [(c.left_target, c.right_target, c.left_edge, c.right_edge) for c in cross],
                [
                    ("chr6", "chr4", 61_000_000, 61_000_000),
                    ("chr4", "chr6", 77_900_000, 77_900_000),
                ],
            )


class ReadEvidenceEligibilityTests(unittest.TestCase):
    def test_two_large_cross_chromosome_arms_are_eligible(self):
        self.assertTrue(read_evidence_eligible(_candidate()))

    def test_ineligible_arms_intra_collapse_bracket_and_bounds(self):
        self.assertFalse(read_evidence_eligible(_candidate(right_arm_bp=999_999)))
        self.assertFalse(read_evidence_eligible(_candidate(left_arm_bp=999_999)))
        self.assertFalse(read_evidence_eligible(_candidate(right_target="chr6")))
        self.assertFalse(read_evidence_eligible(_candidate(kind=INTERNAL_COLLAPSE_KIND, right_target="chr6")))
        self.assertFalse(read_evidence_eligible(_candidate(kind=INTERNAL_COLLAPSE_KIND)))
        self.assertFalse(read_evidence_eligible(_candidate(), ChimeraConfig(min_arm_bp=64_000_000)))
        # Bracket > 10 kb is never eligible even if ChimeraConfig raises max_bracket_bp.
        wide = _candidate(right_edge=61_093_305)
        self.assertEqual(wide.bracket_bp, 10_001)
        self.assertFalse(read_evidence_eligible(wide, ChimeraConfig(max_bracket_bp=20_000)))
        # Geometrically impossible arm lengths exceeding contig flanks are rejected.
        self.assertFalse(read_evidence_eligible(_candidate(left_arm_bp=61_083_305)))
        self.assertFalse(read_evidence_eligible(_candidate(right_arm_bp=210_317_888 - 61_083_304 + 1)))

    def test_agreeing_assemblies_still_reach_the_read_assay(self):
        """Zero opposing consensus used to short-circuit; a large cross-chromosome join must not."""
        agreeing = _assessment(_candidate(), shared=True)
        self.assertFalse(agreeing.has_opposing_consensus)
        self.assertEqual(select_proposed_parent_assessments([agreeing], ChimeraConfig()), [agreeing])

        # The same absence of dissent still short-circuits when an arm is below the 1 Mb floor.
        small = _assessment(_candidate(right_arm_bp=999_999), shared=True)
        self.assertEqual(select_proposed_parent_assessments([small], ChimeraConfig()), [])

    def test_parent_atomicity_keeps_sibling_small_cross_junction_but_not_shared_intra(self):
        """When a parent has a large-arm eligible cross-chr join plus a small cross-chr join, both go to Stage 3."""
        large_cross = _assessment(_candidate(), shared=True)
        small_cross = _assessment(
            _candidate(
                left_edge=120_000_000,
                right_edge=120_000_000,
                left_arm_bp=10_000_000,
                right_arm_bp=500_000,
                right_target="chr5",
            ),
            shared=True,
        )
        shared_intra = _assessment(
            _candidate(
                left_edge=150_000_000,
                right_edge=150_000_000,
                right_target="chr6",
                kind="intra_rearrangement",
            ),
            shared=True,
        )
        selected = select_proposed_parent_assessments([large_cross, small_cross, shared_intra], ChimeraConfig())
        self.assertEqual(selected, [large_cross, small_cross])

    def test_intra_chromosomal_shared_veto_is_unchanged(self):
        intra = _candidate(right_target="chr6", left_target="chr6", kind="intra_rearrangement")
        row = _assessment(intra, shared=True)
        self.assertEqual(select_proposed_parent_assessments([row], ChimeraConfig()), [])

    def test_single_source_clipped_reads_provide_alternative_support_without_opposing_witness(self):
        """When alt_left_id/alt_right_id are None (no opposing assembly), breakpoint-clipped reads count."""
        spec = TargetSpec(
            candidate_index=0,
            junc_id="cand0__junc",
            junc_len=100_000,
            local_a=50_000,
            local_b=50_000,
            alt_left_id=None,
            alt_left_len=0,
            local_alt_left=0,
            alt_left_source=None,
            alt_right_id=None,
            alt_right_len=0,
            local_alt_right=0,
            alt_right_source=None,
        )
        alns = (
            # Left controls (5 reads spanning ctrl_L = 35_000)
            [
                ReadAlignment(f"lc_{i}", 15_000, 0, 15_000, "+", "cand0__junc", 100_000, 28_000, 43_000, 14_950, 15_000, 60)
                for i in range(5)
            ]
            # Right controls (5 reads spanning ctrl_R = 65_000)
            + [
                ReadAlignment(f"rc_{i}", 15_000, 0, 15_000, "-", "cand0__junc", 100_000, 57_000, 72_000, 14_950, 15_000, 60)
                for i in range(5)
            ]
            # Left breakpoint-clipped reads (4 reads anchored [40k..50k] with 5 kb right clip)
            + [
                ReadAlignment(f"la_{i}", 15_000, 0, 10_000, "+", "cand0__junc", 100_000, 40_000, 50_000, 9_950, 10_000, 60)
                for i in range(4)
            ]
            # Right breakpoint-clipped reads (4 reads anchored [50k..60k] with 5 kb left clip)
            + [
                ReadAlignment(f"ra_{i}", 15_000, 5_000, 15_000, "+", "cand0__junc", 100_000, 50_000, 60_000, 9_950, 10_000, 60)
                for i in range(4)
            ]
        )
        metrics = score_junction_alignments(spec, alns, library_hashes=[LIBRARY], library_presets=["map-hifi"])
        self.assertTrue(metrics.powered)
        self.assertEqual(metrics.credible_spans, 0)
        self.assertGreaterEqual(metrics.left_controls, 5)
        self.assertGreaterEqual(metrics.right_controls, 5)
        self.assertEqual(metrics.left_alternative, 4)
        self.assertEqual(metrics.right_alternative, 4)

        # Coverage dropout alone (controls only, no clipped reads) yields 0 alternatives.
        dropout = score_junction_alignments(spec, alns[:10], library_hashes=[LIBRARY], library_presets=["map-hifi"])
        self.assertEqual(dropout.left_alternative, 0)
        self.assertEqual(dropout.right_alternative, 0)


class ReadEvidenceCertificateTests(unittest.TestCase):
    def _certificate(self, candidate=None, *, only_admitted=False, **metric_overrides):
        candidate = candidate or _candidate()
        assessment = _assessment(candidate, shared=True)
        return build_breakpoint_certificate(
            [assessment],
            [_metrics(**metric_overrides)],
            reference_sha256=EVIDENCE,
            fasta_hashes={"DS1_test2": EVIDENCE},
            paf_hashes={"DS1_test2": EVIDENCE},
            only_admitted=only_admitted,
            config=ChimeraConfig(),
        )

    def _review(self, certificate, contig_length=210_317_888):
        return review(
            certificate,
            EVIDENCE,
            {"DS1_test2": EVIDENCE},
            {"DS1_test2": EVIDENCE},
            {("DS1_test2", "chr6"): contig_length},
            {"chr6": 210_000_000, "chr4": 200_000_000, "chr5": 200_000_000},
        )

    def test_certificate_records_admission_mode_and_arm_sizes(self):
        self.assertEqual(READ_EVIDENCE_ADMISSION, ASSAY_READ_EVIDENCE_ADMISSION)
        item = self._certificate()["junctions"][0]
        self.assertEqual(item["admission"], READ_EVIDENCE_ADMISSION)
        self.assertEqual(item["arms_bp"], {"left": 61_000_000, "right": 16_860_000})

    def test_zero_spanning_reads_cut_despite_assembly_agreement_and_only_admitted_parity(self):
        full_cert = self._certificate(only_admitted=False)
        admitted_cert = self._certificate(only_admitted=True)
        self.assertEqual(len(admitted_cert["junctions"]), 1)

        cuts_full, diag_full = self._review(full_cert)
        cuts_adm, diag_adm = self._review(admitted_cert)
        self.assertEqual(cuts_full, {("DS1_test2", "chr6"): [(61_083_304, 61_083_304)]})
        self.assertEqual(cuts_adm, cuts_full)
        self.assertEqual(diag_full[0]["status"], "certified_misjoin")
        self.assertEqual(diag_adm[0]["status"], "certified_misjoin")

    def test_spanning_read_support_protects_the_join_with_parity(self):
        full_cert = self._certificate(only_admitted=False, credible_spans=1)
        admitted_cert = self._certificate(only_admitted=True, credible_spans=1)
        self.assertEqual(admitted_cert["junctions"], [])

        cuts, diagnostics = self._review(full_cert)
        self.assertEqual(cuts, {})
        self.assertEqual(diagnostics[0]["status"], "protected")

    def test_unpowered_low_control_low_alt_do_not_cut_with_parity(self):
        for overrides in (
            {"powered": False},
            {"left_controls": 4},
            {"right_controls": 4},
            {"left_alternative": 2},
            {"right_alternative": 2},
        ):
            full_cert = self._certificate(only_admitted=False, **overrides)
            admitted_cert = self._certificate(only_admitted=True, **overrides)
            self.assertEqual(admitted_cert["junctions"], [], overrides)
            cuts, _ = self._review(full_cert)
            self.assertEqual(cuts, {}, overrides)

    def test_overlapping_microhomology_bracket_at_full_flank_coverage_is_accepted(self):
        cand = _candidate(
            contig_length=10_000_000,
            left_edge=5_001_000,
            right_edge=4_999_000,
            left_arm_bp=5_001_000,
            right_arm_bp=5_001_000,
        )
        cert = self._certificate(cand)
        cuts, diags = self._review(cert, contig_length=10_000_000)
        self.assertEqual(cuts, {("DS1_test2", "chr6"): [(4_999_000, 5_001_000)]})
        self.assertEqual(diags[0]["status"], "certified_misjoin")

    def test_parent_atomicity_parity_between_only_admitted_and_review(self):
        """A failing sibling cross-chr junction on the same parent vetoes both review() and only_admitted=True."""
        passing = _assessment(_candidate(), shared=True)
        failing = _assessment(
            _candidate(
                left_edge=120_000_000,
                right_edge=120_000_000,
                left_arm_bp=10_000_000,
                right_arm_bp=500_000,
                right_target="chr5",
            ),
            shared=True,
        )
        full_cert = build_breakpoint_certificate(
            [passing, failing],
            [_metrics(), _metrics()],
            reference_sha256=EVIDENCE,
            fasta_hashes={"DS1_test2": EVIDENCE},
            paf_hashes={"DS1_test2": EVIDENCE},
            only_admitted=False,
            config=ChimeraConfig(),
        )
        admitted_cert = build_breakpoint_certificate(
            [passing, failing],
            [_metrics(), _metrics()],
            reference_sha256=EVIDENCE,
            fasta_hashes={"DS1_test2": EVIDENCE},
            paf_hashes={"DS1_test2": EVIDENCE},
            only_admitted=True,
            config=ChimeraConfig(),
        )
        self.assertEqual(admitted_cert["junctions"], [])
        cuts_full, diags_full = self._review(full_cert)
        self.assertEqual(cuts_full, {})
        self.assertEqual([d["status"] for d in diags_full], ["protected"])

    def test_wide_bracket_with_read_evidence_admission_is_protected(self):
        cert = self._certificate()
        cert["junctions"][0]["right"]["edge"] = 61_093_305  # bracket_bp = 10_001 > MAX_BRACKET_BP
        cuts, diags = self._review(cert)
        self.assertEqual(cuts, {})
        self.assertEqual(diags[0]["status"], "protected")

    def test_forged_and_malformed_arms_bp_or_admission_all_raise(self):
        base = self._certificate()
        bad_cases: list[tuple[str, object]] = [
            ("small_arm", lambda j: j.update(arms_bp={"left": 61_000_000, "right": 999_999})),
            ("bool_left", lambda j: j.update(arms_bp={"left": True, "right": 1_000_000})),
            ("bool_right", lambda j: j.update(arms_bp={"left": 1_000_000, "right": True})),
            ("float_arm", lambda j: j.update(arms_bp={"left": 1_000_000.0, "right": 1_000_000})),
            ("extra_key", lambda j: j.update(arms_bp={"left": 1_000_000, "right": 1_000_000, "extra": 0})),
            ("missing_key", lambda j: j.update(arms_bp={"left": 1_000_000})),
            ("non_dict", lambda j: j.update(arms_bp=[1_000_000, 1_000_000])),
            ("missing_arms_bp", lambda j: j.pop("arms_bp")),
            ("left_exceeds_edge", lambda j: j.update(arms_bp={"left": 61_083_305, "right": 1_000_000})),
            (
                "right_exceeds_flank",
                lambda j: j.update(arms_bp={"left": 1_000_000, "right": 210_317_888 - 61_083_304 + 1}),
            ),
            ("exceeds_contig_len", lambda j: j.update(arms_bp={"left": 210_317_889, "right": 1_000_000})),
            ("same_chromosome", lambda j: j["right"].update(target="chr6")),
            ("internal_collapse", lambda j: j.update(kind=INTERNAL_COLLAPSE_KIND)),
            ("unknown_admission", lambda j: j.update(admission="invented_mode_v9")),
            ("non_str_admission", lambda j: j.update(admission=123)),
            ("arms_without_admission", lambda j: j.pop("admission")),
        ]
        for label, mutate in bad_cases:
            with self.subTest(case=label):
                cert = copy.deepcopy(base)
                mutate(cert["junctions"][0])
                with self.assertRaises(Q0EvidenceError):
                    self._review(cert)

    def test_read_first_admission_adjudicates_shared_and_low_opposing_strictly_by_reads(self):
        from server.tools.lgz_core.q0_breakpoints import (
            INTRA_REARRANGEMENT_KIND,
            READ_FIRST_ADMISSION,
            WIDE_TRANSLOCATION_KIND,
        )

        # Shared wide-bracket intra-chromosomal rearrangement (e.g. 06 ptg000048c geometry)
        shared_intra = _candidate(
            contig_length=6_525_683,
            left_target="chr6",
            right_target="chr6",
            left_edge=4_023_130,
            right_edge=4_003_550,
            left_arm_bp=4_000_000,
            right_arm_bp=2_500_000,
            kind=INTRA_REARRANGEMENT_KIND,
        )
        assess_shared = _assessment(shared_intra, shared=True, witnesses=())

        # DS-only mode (no reads) skips shared intra; read-first mode selects it for Stage 3
        self.assertEqual(select_proposed_parent_assessments([assess_shared], read_first=False), [])
        self.assertEqual(select_proposed_parent_assessments([assess_shared], read_first=True), [assess_shared])

        def _mk_assay(**kw):
            return AssayMetrics(libraries=(EVIDENCE,), evidence_sha256=EVIDENCE, **kw)

        # Strictly powered 0-span assay cuts even when shared_junction=True
        cert_cut = build_breakpoint_certificate(
            [assess_shared],
            [_mk_assay(powered=True, credible_spans=0, left_controls=6, right_controls=7, left_alternative=12, right_alternative=9)],
            reference_sha256=EVIDENCE,
            fasta_hashes={"DS1_test2": EVIDENCE},
            paf_hashes={"DS1_test2": EVIDENCE},
            read_first=True,
        )
        self.assertEqual(cert_cut["junctions"][0]["admission"], READ_FIRST_ADMISSION)
        cuts, diags = self._review(cert_cut, contig_length=6_525_683)
        self.assertEqual(cuts, {("DS1_test2", "chr6"): [(4_003_550, 4_023_130)]})
        self.assertEqual(diags[0]["status"], "certified_misjoin")

        # Spanning ONT read (e.g. real biological circular/tandem SV) protects it uncut
        cert_bio = build_breakpoint_certificate(
            [assess_shared],
            [_mk_assay(powered=True, credible_spans=5, left_controls=6, right_controls=7, left_alternative=0, right_alternative=2)],
            reference_sha256=EVIDENCE,
            fasta_hashes={"DS1_test2": EVIDENCE},
            paf_hashes={"DS1_test2": EVIDENCE},
            read_first=True,
        )
        cuts_bio, diags_bio = self._review(cert_bio, contig_length=6_525_683)
        self.assertEqual(cuts_bio, {})
        self.assertEqual(diags_bio[0]["status"], "protected")

        # Relaxed ultra-wide 2/2 floor must NOT apply to READ_FIRST_ADMISSION (strict >=5/5 required)
        wide_low_opp = _candidate(
            contig_length=10_000_000,
            left_target="chr6",
            right_target="chr4",
            left_edge=5_000_000,
            right_edge=5_040_000,
            left_arm_bp=5_000_000,
            right_arm_bp=4_960_000,
            kind=WIDE_TRANSLOCATION_KIND,
        )
        cert_weak = build_breakpoint_certificate(
            [_assessment(wide_low_opp, shared=False, witnesses=())],
            [_mk_assay(powered=True, credible_spans=0, left_controls=3, right_controls=4, left_alternative=25, right_alternative=20)],
            reference_sha256=EVIDENCE,
            fasta_hashes={"DS1_test2": EVIDENCE},
            paf_hashes={"DS1_test2": EVIDENCE},
            read_first=True,
        )
        cuts_weak, diags_weak = self._review(cert_weak, contig_length=10_000_000)
        self.assertEqual(cuts_weak, {})
        self.assertEqual(diags_weak[0]["status"], "protected")


if __name__ == "__main__":
    unittest.main()
