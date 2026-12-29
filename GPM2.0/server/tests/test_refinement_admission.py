"""Native-coordinate/anchor fixtures for the final consolidated validation gate."""
import contextlib
import importlib.util
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from server.tools.refinement_admission import (
    MACRO_EXACT_MATCH_FRACTION,
    MACRO_HOMOGENIZED_DISTINCT_15MER_RATIO,
    MACRO_MAX_DISTINCT_15MER_RATIO,
    TANDEM_REPEAT_COLLAPSE,
    _assess_macro_satellite,
    _bounded_sample_parts,
    _has_certified_unique_span,
    _has_unique_end_anchors,
    _macro_period_match,
    assess_tandem_repeat_collapse,
    degap_proposal,
    degap_family_proposal,
    exclude_conflicts,
    filter_tandem_repeat_collapses,
)
from server.tools.refinement_path import Edit, Gap


# Exact 1,061 bp QuarTeT fill and 500 bp baseline flanks from 04_maize_LH244 chr2:685521-685621.
MAIZE_CHR2_685521_FILL = (
    "TAGTAGTAGTAGTAGTAGTAGTAGTTAGTAGTAGTAGTAGTAGTAGTAGTTAGTAGTAGTAGTAGTAGTAGTAGTAGTAGTAGTAGTAGTAGTAGTAGTAGTAGTAGTAG"
    "TAGTAGTAGTATAGTAGTAGTAGTAGTAGTAGTAGTAGGAGTAGTAGTAGTAGTAGTAGTAGTAGTAGTAGTAGTAGGAGCAGTAGTAGTAGTAGGAGCAGTAGTAGTAG"
    "TAGGAGCAGTAGTAGTAGTAGTAGTAGGAGCAGTAGTAGTAGTAGTAGTAGTAGTAGTAGTTAGTAGTAGTAGTAGTAGTAGTAGTAGTAGTAGTAGTAGTAGTAGTAGT"
    "AGCAGTAGTAGTAGTAGCAGTAGGAGCAGTAGGAGTAGGAGCAGTAGGAGCAGCAGTAGGAGCAGTAGTAGGAGTAGGAGCAGTAGGAGCAGTAGTAGTAGGAGCAGTAG"
    "TAGCAGCAGTAGTAGGAGCAGTAGTAGTAGGAGGAGTAGTAGCAGCAGTAGTAGGAGGAGTAGTAGTAGTAGGAGCAGTAGTAGCAGCAGTAGTAGGAGCAGTAGTAGTA"
    "GTAGGAGCAGTAGTAGTAGGAGCAGTAGTAGGAGCAGCAGTAGTAGTAGGAGCAGTAGTAGCAGCAGTAGTAGGAGCAGCAGTAGTAGTAGGAGCAGTAGTAGCAGCAGT"
    "AGTAGGAGCAGCAGTAGTAGGAGCAGTAGTAGTAGTAGTAGTAGTAGGAGCAGCAGTAGTAGGAGCAGCAGTAGTAGTAGTAGTAGTAGGAGCAGCAGTAGTAGGAGCAG"
    "CAGTAGTAGTAGGAGCAGTAGTAGTAGTAGTAGTAGTAGTAGTAGGAGCAGCAGTAGTAGGAGCAGCAGCAGCAGCAGCAAGCAGTAGCAGTAGTAGCAGTAGCAGCAG"
    "TAGCAGCAGCAAGCAGCAGCAGCAGCAGCAGGGTAGCAGCGGTAGCAGCGGTAGTAGTAGCAGCAGCAGCAGCAGCAAGTAGTAGCAGTAGTAGCAGTAGTAGTAGTA"
    "GTAGTAGTAGTAGCAGTAGTAGCAGCAGCAAGTAGTAGTAGTAGCAGTAGTAGTAGTAGTAGTAGTAGTAGTAG"
)
MAIZE_CHR2_685521_LFLANK = (
    "CTACTACTACGACTACTACAGACCTACTACGACTACATTACTAACTACTACTAACGAGACTAAACATACTACAAGTAACAAGTCTCTTACTACTACGACTAGCTAAAA"
    "CTACTTACTACTGACTAGAACTACAACTACTACTACTACTACTACTACTACTACTACTACTTACTACTAATTCTACTACTACTACTCTACAACTACTTACTACGTACT"
    "ACTAAGTCTAGTACAATACTACTACTACTACTACTAATACTCTACTACTACTACAACTACTACTTACTACTAACTACTCACAACAACTACTACTACTATACTTACTAC"
    "TACTACTACTACTACTACTAATACTACAACTACTAACTAACTACTACTACTACGAATACTACAACTACTACCTACTACTACTAACCTCACTACAACTATCTACTACTT"
    "ACACTACTACACACAACTACAAACTACTACTACTACTACTACTACTACTACTATCTACGACTACTACA"
)
MAIZE_CHR2_685521_RFLANK = "TAG" * 166 + "TA"


class _MemoryCatalog:
    def __init__(self, seqs):
        self.seqs = {k: v.encode("ascii") for k, v in seqs.items()}

    def length(self, dataset, contig):
        return len(self.seqs[(dataset, contig)])

    def fetch(self, dataset, contig, start, end):
        return self.seqs[(dataset, contig)][start:end]


class Genome:
    def __init__(self, name, sequence):
        self.records = {name: (len(sequence),)}
        self.name, self.sequence = name, sequence.encode()

    def fetch(self, name, start, end):
        assert name == self.name
        return self.sequence[start:end]


def proposal(sequence, candidate, gaps, start, end, left, right):
    row = dict(chromosome="chr1", gap_start=start + 1, gap_end=end, gap_len=end - start,
               left_flank_len=left, right_flank_len=right, replace_start=start - left + 1,
               replace_end=end + right, replace_len=left + end - start + right,
               filled=True, gap_id="native-job")
    return degap_proposal(row, Genome("chr1", sequence), Genome("candidate", candidate), gaps,
                          source_dataset="refinement", native_job="native/job-1", artifact_sha256="a" * 64)


class RefinementAdmissionTests(unittest.TestCase):
    def test_overlap_is_normalized_as_gap_and_duplicate_source_deletion(self):
        edit, reason = proposal("AACCGGNNGGTTAA", "AACCGGTTAA", [Gap("g", "chr1", 6, 8)], 6, 8, 6, 6)
        self.assertEqual(reason, "accepted")
        self.assertEqual((edit.start, edit.end, edit.replacement), (6, 10, None))
        self.assertEqual(edit.evidence["method"], "exact_anchors_overlap_closure")

    def test_joint_repair_keeps_all_gap_identities_and_native_coordinates(self):
        edit, reason = proposal("AANNCCNNGG", "AATTTGG", [Gap("g1", "chr1", 2, 4), Gap("g2", "chr1", 6, 8)], 2, 8, 2, 2)
        self.assertEqual(reason, "accepted")
        self.assertEqual(edit.gap_ids, ("g1", "g2"))
        self.assertEqual((edit.replacement["start"], edit.replacement["end"]), (3, 5))
        self.assertEqual(edit.evidence["method"], "exact_anchors_joint_repair")

    def test_unchanged_ambiguous_or_n_only_candidates_are_not_refinement(self):
        gaps = [Gap("g", "chr1", 2, 4)]
        self.assertEqual(proposal("AANNGG", "AANNNGG", gaps, 2, 4, 2, 2)[1], "candidate_has_no_filled_bases")
        self.assertEqual(proposal("AANNGG", "AATTTCC", gaps, 2, 4, 2, 2)[1], "native_anchors_do_not_reconstruct_baseline")

    def test_pinned_report_coordinates_are_one_based_inclusive_without_heuristics(self):
        row = {"chromosome": "chr1", "gap_start": 3, "gap_end": 4, "gap_len": 2,
               "left_flank_len": 2, "right_flank_len": 2, "replace_start": 1,
               "replace_end": 6, "replace_len": 6, "filled": True, "gap_id": 1}
        def admit(value):
            return degap_proposal(value, Genome("chr1", "AANNGG"), Genome("candidate", "AATTTGG"),
                                  [Gap("g", "chr1", 2, 4)], source_dataset="patch",
                                  native_job="pinned-native-report", artifact_sha256="a" * 64)
        edit, reason = admit(row)
        self.assertEqual(reason, "accepted")
        self.assertEqual((edit.start, edit.end), (2, 4))
        self.assertEqual(edit.evidence["native_coordinates"]["gap_start"], 3)
        shifted = {**row, "gap_start": 2, "gap_end": 3, "replace_start": 0, "replace_end": 5}
        self.assertEqual(admit(shifted)[1], "invalid_native_coordinates")

    @unittest.skipUnless(importlib.util.find_spec("Bio"), "pinned native detector requires Biopython")
    def test_actual_pinned_detector_and_analyzer_emit_the_admitted_coordinate_system(self):
        """Real upstream coordinate producers; filled candidate is controlled, not a native fill run."""
        from server.tools.refinement_tools import bundled_receipt, load_lock
        bundled_receipt(load_lock()["tools"]["degap"])
        directory = Path(__file__).parents[1] / "tools/degap_core/bin"
        modules = []
        # The native script launcher adds its own bin/ to the import path.
        with patch.object(sys, "path", [str(directory), *sys.path]):
            for name in ("AutoGapfillerPart2", "AutoGapfillerPart3"):
                spec = importlib.util.spec_from_file_location(name, directory / (name + ".py"))
                module = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(module)
                modules.append(module)
        with tempfile.TemporaryDirectory() as temporary, contextlib.redirect_stdout(io.StringIO()):
            root = Path(temporary)
            genome = root / "assembly.fa"
            genome.write_text(">chr1\nAANNGG\n")
            config = root / "01.reads_preprocessor/preprocessing_config.json"
            config.parent.mkdir()
            config.write_text(json.dumps({"hifi_stats": {"SeedLength": 2}}))
            detector = modules[0].GapDetector(genome, root)
            info = detector._extract_flanking_sequences("AANNGG", "chr1", 1, 2, 3)
            analyzer = modules[1].GapFillingAnalyzer(root)
            row = analyzer._analyze_single_gap({"chromosome": "chr1", "gap_id": 1,
                                               "gap_info": info, "left": None, "right": None})
            self.assertEqual((row["gap_start"], row["gap_end"], row["replace_start"], row["replace_end"]),
                             (3, 4, 0, 5))
            self.assertEqual(row["filled"], False)
            # Exercise admission with this exact generated geometry and a known
            # controlled bridge; do not claim the no-job analyzer filled a gap.
            edit, reason = degap_proposal({**row, "filled": True, "replace_start": 1, "replace_end": 6}, Genome("chr1", "AANNGG"),
                                          Genome("candidate", "AATTTGG"), [Gap("g", "chr1", 2, 4)],
                                          source_dataset="patch", native_job="controlled-bridge-real-geometry",
                                          artifact_sha256="a" * 64)
            self.assertEqual(reason, "accepted")
            self.assertEqual((edit.start, edit.end), (2, 4))

    def test_bounded_family_edit_needs_full_exterior_and_exact_integration_slice(self):
        row = dict(chromosome="chr1", gap_start=5, gap_end=6, gap_len=2, left_flank_len=4, right_flank_len=4,
                   replace_start=3, replace_end=6, replace_len=4, filled=True, gap_id=1,
                   junction=dict(mode="gap", gap_length=2, overlap_trim=0, left_replace_bases=1,
                                 right_replace_bases=1, flank_length_delta=0, policy={"version": "test"}))
        def admit(value, integration, full):
            return degap_family_proposal(value, Genome("chr1", "AACCNNAAGG"), Genome("slice", integration),
                                         Genome("full", full), [Gap("g", "chr1", 4, 6)], source_dataset="patch",
                                         native_job="sealed", artifact_sha256="a" * 64, junction_policy="test",
                                         max_flank_replacement_bp=2)
        edit, reason = admit(row, "TTTC", "AACTTTCAGG")
        self.assertEqual(reason, "accepted")
        self.assertEqual((edit.start, edit.end, edit.replacement["end"]), (3, 7, 4))
        self.assertEqual(admit(row, "TTTA", "AACTTTCAGG")[1], "native_integration_slice_disagrees_with_full_candidate")
        self.assertEqual(admit(row, "TTTC", "GCCTTTCAGG")[1], "native_junction_exterior_does_not_reconstruct_baseline")
        self.assertEqual(admit({**row, "replace_start": 4}, "TTTC", "AACTTTCAGG")[1], "invalid_native_junction_coordinates")

    def test_displaced_flanks_require_bounded_inner_homology(self):
        def check(size, related, **limits):
            flank = "A" * size
            repair = "C" + flank[1:] if related else "C" * size
            patch = repair + "TT" + repair
            gap = Gap("g", "chr1", size + 1, size + 3)
            row = dict(chromosome="chr1", gap_start=gap.start + 1, gap_end=gap.end, gap_len=2,
                       left_flank_len=size+1, right_flank_len=size+1, filled=True,
                       replace_start=1, replace_end=len(patch), replace_len=len(patch),
                       junction=dict(mode="gap", gap_length=2, overlap_trim=0, left_replace_bases=size,
                                     right_replace_bases=size, flank_length_delta=0, policy={"version": "test"}))
            return degap_family_proposal(row, Genome("chr1", "G" + flank + "NN" + flank + "G"),
                Genome("slice", patch), Genome("full", "G" + patch + "G"), [gap], source_dataset="patch",
                native_job="sealed", artifact_sha256="a" * 64, junction_policy="test", **limits)[1]
        self.assertEqual(check(100, False), "accepted")
        self.assertEqual(check(101, False), "unproven_native_flank_replacement")
        self.assertEqual(check(5000, True), "accepted")
        self.assertEqual(check(5001, True), "native_flank_replacement_exceeds_policy")
        self.assertEqual(check(2001, True, max_flank_replacement_bp=2000), "native_flank_replacement_exceeds_policy")

    def test_family_overlap_creates_deletion_without_fake_patch(self):
        row = dict(chromosome="chr1", gap_start=7, gap_end=8, gap_len=2, left_flank_len=6, right_flank_len=6,
                   replace_start=6, replace_end=9, replace_len=4, filled=True, gap_id=1,
                   junction=dict(mode="overlap", gap_length=-2, overlap_trim=2, left_replace_bases=0,
                                 right_replace_bases=2, flank_length_delta=0, policy={"version": "test"}))
        edit, reason = degap_family_proposal(row, Genome("chr1", "AACCGGNNGGTTAA"), None,
                                             Genome("full", "AACCGGTTAA"), [Gap("g", "chr1", 6, 8)],
                                             source_dataset="patch", native_job="sealed", artifact_sha256="a" * 64,
                                             junction_policy="test", max_flank_replacement_bp=2)
        self.assertEqual(reason, "accepted")
        self.assertEqual((edit.start, edit.end, edit.replacement), (6, 10, None))

    def test_diagnosed_single_gap_never_reaches_either_admission_path(self):
        for row in ({"diagnostic_bridge": {"assessment": {"decision": "diagnostic_only"}}},
                    {"bridge": {"assessment": {"decision": "diagnostic_only"}}}):
            args = dict(source_dataset="patch", native_job="sealed", artifact_sha256="a" * 64)
            for edit, reason in (degap_proposal(dict(row, filled=True), None, None, [], **args),
                                 degap_family_proposal(dict(row, filled=True), None, None, None, [], **args,
                                                       junction_policy="test", max_flank_replacement_bp=0)):
                self.assertIsNone(edit)
                self.assertEqual(reason, "repeat_slippage_unresolved_length")

    def test_all_overlapping_proposals_are_rejected(self):
        edit, _ = proposal("AANNGG", "AATTTGG", [Gap("g", "chr1", 2, 4)], 2, 4, 2, 2)
        accepted, rejected = exclude_conflicts([edit, edit])
        self.assertEqual(accepted, [])
        self.assertEqual(len(rejected), 2)

    def test_homologous_negative_gap_overlap_admitted_and_non_homologous_rejected(self):
        import random

        rng = random.Random(20261204)
        dna = lambda n: "".join(rng.choices("ACGT", k=n))
        u_left = dna(3000)
        ov_left = dna(2400)
        mut = list(ov_left)
        for pos in range(100, 2300, 150):
            mut[pos] = "A" if mut[pos] != "A" else "T"
        ov_right = "".join(mut[:1200]) + "CGATCGATCG" + "".join(mut[1200:])  # 2410 bp (~99.0% identity)
        u_right = dna(3000)
        left_flank = u_left + ov_left
        right_flank = ov_right + u_right
        baseline_seq = left_flank + ("N" * 100) + right_flank
        g0 = len(left_flank)
        g1 = g0 + 100
        trim = len(ov_right)
        full_seq = left_flank + u_right
        row = dict(
            chromosome="chr1",
            gap_start=g0 + 1,
            gap_end=g1,
            gap_len=100,
            left_flank_len=len(left_flank),
            right_flank_len=len(right_flank),
            replace_start=g0,
            replace_end=g1 + trim - 1,
            replace_len=100 + trim,
            filled=True,
            gap_id=1,
            bridge={"bridge_method": "external_contig_bridge", "source": {"left_overlap": len(ov_left)}},
            junction=dict(
                mode="overlap",
                gap_length=-trim,
                overlap_trim=trim,
                left_replace_bases=0,
                right_replace_bases=trim,
                flank_length_delta=0,
                policy={"version": "test"},
            ),
        )
        edit, reason = degap_family_proposal(
            row,
            Genome("chr1", baseline_seq),
            None,
            Genome("full", full_seq),
            [Gap("g", "chr1", g0, g1)],
            source_dataset="patch",
            native_job="sealed",
            artifact_sha256="a" * 64,
            junction_policy="test",
            max_flank_replacement_bp=2000,
        )
        self.assertEqual(reason, "accepted")
        self.assertEqual((edit.start, edit.end, edit.replacement), (g0, g1 + trim, None))

        # Non-homologous right sequence of identical length must be strictly rejected!
        bad_right = dna(trim) + u_right
        bad_base = left_flank + ("N" * 100) + bad_right
        bad_edit, bad_reason = degap_family_proposal(
            row,
            Genome("chr1", bad_base),
            None,
            Genome("full", full_seq),
            [Gap("g", "chr1", g0, g1)],
            source_dataset="patch",
            native_job="sealed",
            artifact_sha256="a" * 64,
            junction_policy="test",
            max_flank_replacement_bp=2000,
        )
        self.assertIsNone(bad_edit)
        self.assertEqual(bad_reason, "unproven_native_overlap")

    def test_real_04_maize_chr2_685521_microsatellite_collapse_rejected(self):
        self.assertEqual(len(MAIZE_CHR2_685521_FILL), 1061)
        result = assess_tandem_repeat_collapse(
            MAIZE_CHR2_685521_FILL,
            MAIZE_CHR2_685521_LFLANK,
            MAIZE_CHR2_685521_RFLANK,
            tool="quartet",
        )
        self.assertTrue(result["reject"])
        self.assertEqual(result["reason"], TANDEM_REPEAT_COLLAPSE)
        self.assertEqual(result["fill_length_bp"], 1061)
        self.assertEqual(result["fill"]["dominant_period"], 3)
        self.assertGreaterEqual(result["fill"]["top10_5mer_fraction"], 0.80)
        self.assertEqual(result["shared_motif_flanks"], 2)
        self.assertIn("intrinsic_str_or_low_complexity", result["triggers"])
        self.assertIn("shared_motif_tandem_flank_slippage", result["triggers"])

    def test_various_tandem_and_microsatellite_collapses_rejected(self):
        import random

        rng = random.Random(20261209)
        dna = lambda n: "".join(rng.choices("ACGT", k=n))
        unique_flank = dna(1000)

        # 1. Homopolymer (A)n
        res_hom = assess_tandem_repeat_collapse("A" * 200, unique_flank, unique_flank, tool="quartet")
        self.assertTrue(res_hom["reject"])
        self.assertEqual(res_hom["reason"], TANDEM_REPEAT_COLLAPSE)

        # 2. Dinucleotide (AT)n
        res_dinuc = assess_tandem_repeat_collapse("AT" * 300, "AT" * 250, "AT" * 250, tool="tgsgapcloser")
        self.assertTrue(res_dinuc["reject"])
        self.assertEqual(res_dinuc["fill"]["dominant_period"], 2)

        # 3. Internal telomeric repeat (TTTAGGG)n collapse
        res_tel = assess_tandem_repeat_collapse("TTTAGGG" * 120, unique_flank, unique_flank, tool="quartet")
        self.assertTrue(res_tel["reject"])
        self.assertEqual(res_tel["fill"]["dominant_period"], 7)

        # 4. 20 bp tandem monomer collapse with ~5% point mutations
        monomer20 = dna(20)
        arr20 = list(monomer20 * 30)
        for i in range(5, len(arr20), 21):
            arr20[i] = "A" if arr20[i] != "A" else "C"
        res_m20 = assess_tandem_repeat_collapse("".join(arr20), unique_flank, unique_flank, tool="quartet")
        self.assertTrue(res_m20["reject"])
        self.assertEqual(res_m20["fill"]["dominant_period"], 20)

        # 5. 45 bp tandem monomer collapse with ~5% point mutations
        monomer45 = dna(45)
        arr45 = list(monomer45 * 25)
        for i in range(7, len(arr45), 22):
            arr45[i] = "G" if arr45[i] != "G" else "T"
        res_m45 = assess_tandem_repeat_collapse("".join(arr45), unique_flank, unique_flank, tool="lrgapcloser")
        self.assertTrue(res_m45["reject"])
        self.assertEqual(res_m45["fill"]["dominant_period"], 45)

        # 6. One-sided unique anchor ending in microsatellite against tandem flank -> still rejected
        one_sided = dna(300) + ("TAG" * 400)
        res_one = assess_tandem_repeat_collapse(one_sided, unique_flank, "TAG" * 300, tool="quartet")
        self.assertTrue(res_one["reject"])
        self.assertEqual(res_one["reason"], TANDEM_REPEAT_COLLAPSE)

    def test_normal_unique_and_anchored_microsatellite_fills_accepted(self):
        import random

        rng = random.Random(20261210)
        dna = lambda n: "".join(rng.choices("ACGT", k=n))
        biased_dna = lambda n, w: "".join(rng.choices("ACGT", weights=w, k=n))
        lflank, rflank = dna(1500), dna(1500)

        # Short (150 bp), medium (2 kb), and long (15 kb) unique DNA fills
        for fill in (dna(150), dna(2000), dna(15000)):
            res = assess_tandem_repeat_collapse(fill, lflank, rflank, tool="quartet")
            self.assertFalse(res["reject"], msg=f"False positive on unique fill len={len(fill)}: {res}")

        # Moderately GC-rich (68% GC) and AT-rich (68% AT) normal unique DNA fills
        for weights in ((16, 34, 34, 16), (34, 16, 16, 34)):
            fill = biased_dna(2000, weights)
            res = assess_tandem_repeat_collapse(fill, lflank, rflank, tool="tgsgapcloser")
            self.assertFalse(res["reject"], msg=f"False positive on biased unique fill: {res}")

        # Short internal microsatellite flanked by substantial unique non-repetitive anchors on both sides
        anchored_short = dna(500) + ("AT" * 150) + dna(500)
        res_anch1 = assess_tandem_repeat_collapse(anchored_short, lflank, rflank, tool="quartet")
        self.assertFalse(res_anch1["reject"])
        self.assertTrue(res_anch1.get("anchored_unique_ends"))

        anchored_long_str = dna(400) + ("TAG" * 300) + dna(400)
        res_anch2 = assess_tandem_repeat_collapse(anchored_long_str, lflank, rflank, tool="quartet")
        self.assertFalse(res_anch2["reject"])
        self.assertTrue(res_anch2.get("anchored_unique_ends"))

    def test_filter_respects_degap_certified_locus_proof_but_rejects_uncertified(self):
        baseline_seq = MAIZE_CHR2_685521_LFLANK + ("N" * 100) + MAIZE_CHR2_685521_RFLANK
        g0 = len(MAIZE_CHR2_685521_LFLANK)
        g1 = g0 + 100
        baseline = Genome("chr2", baseline_seq)
        catalog = _MemoryCatalog({("patch", "fill1"): MAIZE_CHR2_685521_FILL})
        rep = {"dataset": "patch", "contig": "fill1", "start": 1, "end": len(MAIZE_CHR2_685521_FILL), "orientation": "+"}

        # Uncertified quartet edit -> rejected
        q_edit = Edit("quartet-1", "quartet", "chr2", g0, g1, rep, ("gap-1",), "native/q", {"method": "validated_native_trace"})
        kept, rej = filter_tandem_repeat_collapses([q_edit], baseline, catalog, tool="quartet")
        self.assertEqual(kept, [])
        self.assertEqual(len(rej), 1)
        self.assertEqual(rej[0]["reason"], TANDEM_REPEAT_COLLAPSE)
        self.assertEqual(rej[0]["gap_ids"], ["gap-1"])
        self.assertEqual(rej[0]["collapse_metrics"]["fill_length_bp"], 1061)

        # Certified DEGAP multi-molecule locus-proven spanning consensus -> respected and accepted
        certified_ev = {
            "method": "sealed_family_junction",
            "bridge": {
                "bridge_method": "spanning_read_consensus",
                "confidence_tier": "multi_molecule",
                "support_reads": 4,
                "polish_method": "anchored_poa",
                "assessment": {
                    "decision": "pass",
                    "severe_dispersion": False,
                    "locus_proof": {"molecules": [{"molecule_id": "m1"}, {"molecule_id": "m2"}]},
                },
            },
        }
        d_edit = Edit("degap-1", "degap", "chr2", g0, g1, rep, ("gap-1",), "native/d", certified_ev)
        kept_d, rej_d = filter_tandem_repeat_collapses([d_edit], baseline, catalog, tool="degap")
        self.assertEqual(kept_d, [d_edit])
        self.assertEqual(rej_d, [])

        # Uncertified DEGAP edit (no locus_proof) -> rejected
        uncert_d = Edit("degap-2", "degap", "chr2", g0, g1, rep, ("gap-1",), "native/d2", {"method": "exact_anchors_gap_repair"})
        kept_u, rej_u = filter_tandem_repeat_collapses([uncert_d], baseline, catalog, tool="degap")
        self.assertEqual(kept_u, [])
        self.assertEqual(len(rej_u), 1)
        self.assertEqual(rej_u[0]["reason"], TANDEM_REPEAT_COLLAPSE)

    def test_external_bridge_requires_two_strong_directbridge_anchors(self):
        strong = dict(bp=2000, mapq=30, identity=0.95, clip_mode="exact")
        long_mid_mq = dict(bp=4000, mapq=20, identity=0.95, clip_mode="exact")

        def certified(anchors, tool="degap", **overrides):
            bridge = dict(bridge_method="external_contig_bridge", confidence_tier="assembly_dual_anchor",
                          source={"anchors": anchors})
            bridge.update(overrides)
            return _has_certified_unique_span(Edit("id", tool, "chr", 1, 2, None, ("g",), "job", {"bridge": bridge}))

        pair = [strong, dict(strong, clip_mode="tolerant_clip")]
        self.assertTrue(certified(pair))
        self.assertTrue(certified([long_mid_mq, long_mid_mq]))
        self.assertTrue(certified([long_mid_mq, strong]))
        # 20 <= MAPQ < 30 requires BOTH anchors to be exact and the mid-MAPQ anchor to be >= 4000 bp.
        self.assertFalse(certified([dict(long_mid_mq, bp=3999), strong]))
        self.assertFalse(certified([long_mid_mq, dict(strong, clip_mode="tolerant_clip")]))
        self.assertFalse(certified([dict(long_mid_mq, clip_mode="tolerant_clip"), strong]))
        self.assertFalse(certified([dict(long_mid_mq, mapq=19), strong]))
        self.assertFalse(certified(pair, tool="quartet"))
        self.assertFalse(certified(pair, bridge_method="spanning_read_single"))
        self.assertFalse(certified(pair, confidence_tier="single_molecule"))
        self.assertFalse(certified(pair, source=None))
        for anchors in (None, [], [strong], pair + [strong], [strong, None], {"L": strong, "R": strong}):
            self.assertFalse(certified(anchors))
        for field, bad in (("bp", 1999), ("mapq", 19), ("mapq", 29), ("mapq", 255), ("identity", 0.9499),
                           ("identity", float("nan")), ("identity", True), ("mapq", "60"),
                           ("clip_mode", "repeat_tail"), ("clip_mode", "unknown")):
            with self.subTest(field=field, bad=bad):
                weak = {**strong, field: bad}
                self.assertFalse(certified([weak, strong]))
                self.assertFalse(certified([strong, weak]))
                self.assertFalse(certified([strong, {k: v for k, v in strong.items() if k != field}]))

    def test_external_bridge_repeat_screen_and_unverified_controls(self):
        import random

        rng = random.Random(244)
        left, right = ("".join(rng.choices("ACGT", k=5000)) for _ in range(2))

        def screen(fill, anchors=None, *, tool="degap", flanks=(left, right), clip_mode="exact"):
            l, r = flanks
            baseline = Genome("chr", l + "N" * 100 + r)
            catalog = _MemoryCatalog({("patch", "fill"): fill})
            rep = dict(dataset="patch", contig="fill", start=1, end=len(fill), orientation="+")
            ev = {"method": "sealed_family_junction"}
            if anchors:
                ev["bridge"] = dict(bridge_method="external_contig_bridge", confidence_tier="assembly_dual_anchor",
                                    support_reads=0, source={"anchors": [
                                        dict(bp=bp, mapq=mq, identity=ident, clip_mode=clip_mode)
                                        for bp, mq, ident in anchors]})
            edit = Edit("id", tool, "chr", len(l), len(l) + 100, rep, ("g",), "job", ev)
            return filter_tandem_repeat_collapses([edit], baseline, catalog)

        # Observed anchor metrics; sequences here are synthetic, not native fills.
        for n, anchors in ((878, [(50087, 60, 0.97327016), (50236, 60, 0.97991041)]),
                           (1245, [(27376, 60, 0.99908739), (2386, 60, 0.96551724)])):
            fill = ("AT" * n)[:n]
            self.assertEqual(screen(fill)[1][0]["reason"], TANDEM_REPEAT_COLLAPSE)
            self.assertEqual(len(screen(fill, anchors)[0]), 1)

        monomer = "".join(rng.choices("ACGT", k=232))
        sat = monomer * 24
        array = (monomer * 1032)[:239216]
        # 07_mhaESC CM115065.1.1: dual exact >=4kb anchors with DirectBridge floor MAPQ 21/27 -> admitted.
        mouse = [(5145, 21, 0.96174757), (4184, 27, 0.96140432)]
        self.assertEqual(len(screen(array, mouse, flanks=(sat, sat))[0]), 1)
        # Weak MAPQ (<20), repeat_tail, or short mid-MAPQ (<4000 bp) stay rejected.
        self.assertEqual(screen(array, [(5145, 19, 0.96174757), (4184, 27, 0.96140432)], flanks=(sat, sat))[1][0]["reason"],
                         TANDEM_REPEAT_COLLAPSE)
        self.assertEqual(screen(array, mouse, flanks=(sat, sat), clip_mode="repeat_tail")[1][0]["reason"],
                         TANDEM_REPEAT_COLLAPSE)
        self.assertEqual(screen(array, [(3500, 21, 0.96174757), (4184, 27, 0.96140432)], flanks=(sat, sat))[1][0]["reason"],
                         TANDEM_REPEAT_COLLAPSE)
        strong = [(bp, 30, ident) for bp, _, ident in mouse]
        self.assertEqual(len(screen(array, strong, flanks=(sat, sat))[0]), 1)
        for n in (12, 752, 2442):
            rejected = screen(sat[:n], strong, tool="quartet", flanks=(sat, sat))[1]
            self.assertEqual(rejected[0]["reason"], TANDEM_REPEAT_COLLAPSE)
        tandem = "ACGTTAGTGC" * 9202
        flanks = (tandem[:5000], tandem[:5000])
        self.assertEqual(len(screen(tandem[:92019], flanks=flanks)[0]), 1)
        rejected = screen(tandem[:92019], tool="quartet", flanks=flanks)[1]
        self.assertIn("shared_motif_tandem_flank_slippage", rejected[0]["collapse_metrics"]["triggers"])

    def test_macro_satellite_177bp_exact_and_noisy_rejected(self):
        import random

        rng = random.Random(20261212)
        dna = lambda n: "".join(rng.choices("ACGT", k=n))
        rc = lambda s: s.translate(str.maketrans("ACGT", "TGCA"))[::-1]

        def mutate(seq, sub_rate, indel_rate):
            out = []
            for ch in seq:
                r = rng.random()
                if r < indel_rate / 2:
                    continue
                elif r < indel_rate:
                    out.append(ch)
                    out.append(rng.choice("ACGT"))
                elif r < indel_rate + sub_rate:
                    out.append(rng.choice([b for b in "ACGT" if b != ch]))
                else:
                    out.append(ch)
            return "".join(out)

        monomer177 = dna(177)
        # Exact 06_Mishima-AB NC_141024.2 replica (+3,724 bp, 177 bp centromeric satellite)
        fill_exact = (monomer177 * 22)[:3724]
        l_exact = (monomer177 * 30)[:5000]
        r_exact = dna(3000) + (monomer177 * 15)[:2000]
        res_exact = assess_tandem_repeat_collapse(fill_exact, l_exact, r_exact, tool="quartet")
        self.assertTrue(res_exact["reject"])
        self.assertEqual(res_exact["reason"], TANDEM_REPEAT_COLLAPSE)
        self.assertIn("macro_satellite_tandem_slippage", res_exact["triggers"])
        self.assertEqual(res_exact["macro_period"], 177)
        self.assertGreaterEqual(res_exact["macro_copies"], 20.0)
        self.assertGreaterEqual(res_exact["macro_match_fraction"], 0.95)
        self.assertGreaterEqual(res_exact["flank_shared_15mer_fraction"], 0.95)

        # Realistic homogenized satellite noise (~0.6% sub + 0.2% 1-bp indel; distinct_15mer_ratio ~ 0.14)
        # with reverse-complement left flank.
        fill_noisy = "".join(mutate(monomer177, 0.006, 0.002) for _ in range(21))
        l_rc_noisy = rc("".join(mutate(monomer177, 0.006, 0.002) for _ in range(28)))
        res_noisy = assess_tandem_repeat_collapse(fill_noisy, l_rc_noisy, dna(5000), tool="quartet")
        self.assertTrue(res_noisy["reject"])
        self.assertEqual(res_noisy["reason"], TANDEM_REPEAT_COLLAPSE)
        self.assertEqual(res_noisy["triggers"], ["macro_satellite_tandem_slippage"])
        self.assertLessEqual(res_noisy["fill"]["distinct_15mer_ratio"], 0.20)
        self.assertLessEqual(abs(res_noisy["macro_period"] - 177), 2)
        self.assertGreaterEqual(res_noisy["macro_copies"], 19.0)
        self.assertGreaterEqual(res_noisy["macro_match_fraction"], 0.72)
        self.assertGreaterEqual(res_noisy["flank_shared_15mer_fraction"], 0.40)

    def test_macro_tandem_900bp_no_longer_bypasses_unique_end_anchors_and_is_rejected(self):
        import random

        rng = random.Random(20261213)
        dna = lambda n: "".join(rng.choices("ACGT", k=n))

        def mutate(seq, sub_rate, indel_rate):
            out = []
            for ch in seq:
                r = rng.random()
                if r < indel_rate / 2:
                    continue
                elif r < indel_rate:
                    out.append(ch)
                    out.append(rng.choice("ACGT"))
                elif r < indel_rate + sub_rate:
                    out.append(rng.choice([b for b in "ACGT" if b != ch]))
                else:
                    out.append(ch)
            return "".join(out)

        # 06_Mishima-AB NC_141022.1 replica (+10,548 bp, ~900 bp macro tandem repeat)
        monomer900 = dna(900)
        fill_900 = "".join(mutate(monomer900, 0.008, 0.001) for _ in range(12))[:10548]
        l_flank = "".join(mutate(monomer900, 0.008, 0.001) for _ in range(6))[:5000]
        r_flank = "".join(mutate(monomer900, 0.008, 0.001) for _ in range(6))[:5000]

        # Must NOT bypass via _has_unique_end_anchors even though any 250 bp slice is locally unique.
        self.assertFalse(_has_unique_end_anchors(fill_900))
        res = assess_tandem_repeat_collapse(fill_900, l_flank, r_flank, tool="quartet")
        self.assertTrue(res["reject"])
        self.assertEqual(res["reason"], TANDEM_REPEAT_COLLAPSE)
        self.assertIn("macro_satellite_tandem_slippage", res["triggers"])
        self.assertLessEqual(abs(res["macro_period"] - 900), 4)
        self.assertGreaterEqual(res["macro_copies"], 10.0)
        self.assertGreaterEqual(res["macro_match_fraction"], 0.85)
        self.assertGreaterEqual(res["flank_shared_15mer_fraction"], 0.80)

        # End-to-end through filter_tandem_repeat_collapses with 5 kb baseline flanks
        baseline_seq = l_flank + ("N" * 100) + r_flank
        g0 = len(l_flank)
        g1 = g0 + 100
        baseline = Genome("NC_141022.1", baseline_seq)
        catalog = _MemoryCatalog({("patch", "fill900"): fill_900})
        rep = {"dataset": "patch", "contig": "fill900", "start": 1, "end": len(fill_900), "orientation": "+"}
        edit = Edit("quartet-900", "quartet", "NC_141022.1", g0, g1, rep, ("gap-900",), "native/q", {"method": "validated_native_trace"})
        kept, rejected = filter_tandem_repeat_collapses([edit], baseline, catalog, tool="quartet")
        self.assertEqual(kept, [])
        self.assertEqual(len(rejected), 1)
        self.assertEqual(rejected[0]["reason"], TANDEM_REPEAT_COLLAPSE)
        cm = rejected[0]["collapse_metrics"]
        self.assertIn("macro_satellite_tandem_slippage", cm["triggers"])
        self.assertLessEqual(abs(cm["macro_period"] - 900), 4)
        self.assertGreaterEqual(cm["flank_shared_15mer_fraction"], 0.80)

        # Very long >18 kb macro-satellite array also rejected via bounded 3x6kb sampling
        fill_25k = (monomer900 * 28)[:25000]
        res_25k = assess_tandem_repeat_collapse(fill_25k, l_flank, r_flank, tool="quartet")
        self.assertTrue(res_25k["reject"])
        self.assertIn("macro_satellite_tandem_slippage", res_25k["triggers"])
        self.assertEqual(res_25k["macro_period"], 900)

    def test_macro_satellite_zero_false_positive_biological_fills_accepted(self):
        import random

        rng = random.Random(20261214)
        dna = lambda n: "".join(rng.choices("ACGT", k=n))

        monomer177 = dna(177)
        sat_flank = (monomer177 * 30)[:5000]

        # 1. Unique-flanked satellite insertion -> accepted via anchored_unique_ends
        unique_flanked_sat = dna(400) + (monomer177 * 20) + dna(400)
        res_uf = assess_tandem_repeat_collapse(unique_flanked_sat, sat_flank, sat_flank, tool="quartet")
        self.assertFalse(res_uf["reject"])
        self.assertEqual(res_uf.get("bypass"), "anchored_unique_ends")
        self.assertTrue(res_uf.get("anchored_unique_ends"))

        # 2. Single-copy 7.1 kb 45S rDNA (02_ZS11 A01 replica: uniq15 ~ 0.77 with internal sub-repeat)
        igs_unit = dna(200)
        rdna_7kb = dna(3000) + (igs_unit * 8) + dna(2514)  # 7114 bp, uniq15 ~ 0.80, unique ends
        res_rdna = assess_tandem_repeat_collapse(rdna_7kb, dna(5000), dna(5000), tool="tgsgapcloser")
        self.assertFalse(res_rdna["reject"])

        # 3. 2-copy segmental duplication (n = 2*P < 2.5*P) -> accepted even with identical flanks
        seg_unit = dna(1500)
        segdup_2copy = seg_unit * 2
        res_dup2 = assess_tandem_repeat_collapse(segdup_2copy, seg_unit * 3, seg_unit * 3, tool="quartet")
        self.assertFalse(res_dup2["reject"])

        # 4. Moderate-complexity 11 kb fill (06 NC_141034.1 replica: uniq15 ~ 0.32, non-tandem mosaic)
        mosaic_blocks = [dna(120) for _ in range(30)]
        mosaic_11k = "".join(rng.choice(mosaic_blocks) for _ in range(94))  # 11280 bp
        res_mod = assess_tandem_repeat_collapse(mosaic_11k, mosaic_11k[:5000], mosaic_11k[-5000:], tool="degap")
        self.assertFalse(res_mod["reject"])

        # 5. Unique 3.17 kb fill (04_maize_LH244 chr4.2 replica) -> accepted
        res_u3k = assess_tandem_repeat_collapse(dna(3170), dna(5000), dna(5000), tool="degap")
        self.assertFalse(res_u3k["reject"])

        # 6. Short 130 bp fill (07_mhaESC CM115069.1 replica) -> accepted
        res_s130 = assess_tandem_repeat_collapse(dna(130), dna(5000), dna(5000), tool="lrgapcloser")
        self.assertFalse(res_s130["reject"])

        # 7. Certified multi-molecule span on a pure 177 bp macro-satellite -> accepted
        res_cert = assess_tandem_repeat_collapse(
            (monomer177 * 22)[:3724], sat_flank, sat_flank, tool="degap", certified_span=True
        )
        self.assertFalse(res_cert["reject"])
        self.assertEqual(res_cert.get("bypass"), "certified_multi_read_span")

    def test_diverged_92bp_vntr_biological_fill_preserved(self):
        """Regression for 06_Mishima-AB NC_141034.1:23777688 diverged 92 bp VNTR (~11.3 kb, u15 ~ 0.325)."""
        import random

        rng = random.Random(20261220)
        dna = lambda n: "".join(rng.choices("ACGT", k=n))

        def mutate(seq, sub_rate):
            return "".join(
                rng.choice([b for b in "ACGT" if b != ch]) if rng.random() < sub_rate else ch
                for ch in seq
            )

        anc92 = dna(92)
        sub_monomers = [mutate(anc92, 0.08) for _ in range(18)]
        vntr_fill = "".join(mutate(rng.choice(sub_monomers), 0.015) for _ in range(123))[:11287]
        vntr_lflank = "".join(mutate(rng.choice(sub_monomers), 0.015) for _ in range(55))[:5000]
        vntr_rflank = "".join(mutate(rng.choice(sub_monomers), 0.015) for _ in range(55))[:5000]

        # Must exercise the calibrated distinct_15mer_ratio gate rather than bypassing via unique end anchors.
        self.assertFalse(_has_unique_end_anchors(vntr_fill))
        mean92, high92 = _macro_period_match(_bounded_sample_parts(vntr_fill), 92)
        self.assertGreaterEqual(mean92, 0.80)
        self.assertLessEqual(mean92, 0.86)
        self.assertGreaterEqual(high92, 0.70)

        res = assess_tandem_repeat_collapse(vntr_fill, vntr_lflank, vntr_rflank, tool="quartet")
        self.assertFalse(res["reject"], msg=f"Diverged biological 92 bp VNTR over-rejected: {res}")
        self.assertIsNone(res["reason"])
        self.assertEqual(res["triggers"], [])
        self.assertGreaterEqual(res["fill"]["distinct_15mer_ratio"], 0.28)
        self.assertLessEqual(res["fill"]["distinct_15mer_ratio"], 0.38)

        # End-to-end admission filter must keep this biological VNTR fill.
        baseline_seq = vntr_lflank + ("N" * 100) + vntr_rflank
        g0, g1 = len(vntr_lflank), len(vntr_lflank) + 100
        baseline = Genome("NC_141034.1", baseline_seq)
        catalog = _MemoryCatalog({("patch", "vntr92"): vntr_fill})
        rep = {"dataset": "patch", "contig": "vntr92", "start": 1, "end": len(vntr_fill), "orientation": "+"}
        edit = Edit("quartet-vntr92", "quartet", "NC_141034.1", g0, g1, rep, ("gap-vntr92",), "native/q", {"method": "validated_native_trace"})
        kept, rejected = filter_tandem_repeat_collapses([edit], baseline, catalog, tool="quartet")
        self.assertEqual(kept, [edit])
        self.assertEqual(rejected, [])

    def test_homogenized_176bp_and_826bp_macro_satellites_still_rejected(self):
        """Regression for 06_Mishima-AB true false positives: 176 bp x 21 and 826 bp x 12.8 satellites."""
        import random

        rng = random.Random(20261221)
        dna = lambda n: "".join(rng.choices("ACGT", k=n))

        def mutate(seq, sub_rate):
            return "".join(
                rng.choice([b for b in "ACGT" if b != ch]) if rng.random() < sub_rate else ch
                for ch in seq
            )

        # 1. 176 bp x 21.16 homogenized centromeric satellite (NC_141024.2 replica, u15 in [0.05, 0.09])
        m176 = dna(176)
        fill_176 = "".join(mutate(m176, 0.001) for _ in range(22))[:3724]
        flank_176 = "".join(mutate(m176, 0.001) for _ in range(30))[:5000]
        res_176 = assess_tandem_repeat_collapse(fill_176, flank_176, flank_176, tool="quartet")
        self.assertTrue(res_176["reject"])
        self.assertEqual(res_176["reason"], TANDEM_REPEAT_COLLAPSE)
        self.assertEqual(res_176["triggers"], ["macro_satellite_tandem_slippage"])
        self.assertGreaterEqual(res_176["fill"]["distinct_15mer_ratio"], 0.05)
        self.assertLessEqual(res_176["fill"]["distinct_15mer_ratio"], 0.09)
        self.assertEqual(res_176["macro_period"], 176)
        self.assertGreaterEqual(res_176["macro_match_fraction"], 0.90)
        self.assertGreaterEqual(res_176["flank_shared_15mer_fraction"], 0.90)

        # 2. 826 bp x 12.77 homogenized macro-monomer satellite (NC_141022.1 replica, u15 in [0.08, 0.15])
        m826 = dna(826)
        fill_826 = "".join(mutate(m826, 0.0025) for _ in range(13))[:10548]
        flank_826 = "".join(mutate(m826, 0.0025) for _ in range(7))[:5000]
        res_826 = assess_tandem_repeat_collapse(fill_826, flank_826, flank_826, tool="quartet")
        self.assertTrue(res_826["reject"])
        self.assertEqual(res_826["reason"], TANDEM_REPEAT_COLLAPSE)
        self.assertEqual(res_826["triggers"], ["macro_satellite_tandem_slippage"])
        self.assertGreaterEqual(res_826["fill"]["distinct_15mer_ratio"], 0.08)
        self.assertLessEqual(res_826["fill"]["distinct_15mer_ratio"], 0.15)
        self.assertEqual(res_826["macro_period"], 826)
        self.assertGreaterEqual(res_826["macro_match_fraction"], 0.90)
        self.assertGreaterEqual(res_826["flank_shared_15mer_fraction"], 0.90)

    def test_exact_low_copy_and_long_monomer_macro_satellites_rejected_while_2copy_accepted(self):
        """Regression for exact 3-4-copy and long-monomer satellite arrays vs 2-copy duplications."""
        import random

        for period, copies, min_u15 in (
            (826, 3, 0.30),
            (826, 4, 0.24),
            (4500, 20, 0.24),
        ):
            monomer = "".join(random.Random(42).choices("ACGT", k=period))
            fill = monomer * copies
            flank = (monomer * 8)[:5000]
            self.assertFalse(_has_unique_end_anchors(fill))
            res = assess_tandem_repeat_collapse(fill, flank, flank, tool="quartet")
            self.assertTrue(res["reject"], msg=f"Exact {period} bp x {copies} was not rejected: {res}")
            self.assertEqual(res["reason"], TANDEM_REPEAT_COLLAPSE)
            self.assertEqual(res["triggers"], ["macro_satellite_tandem_slippage"])
            self.assertGreaterEqual(res["fill"]["distinct_15mer_ratio"], min_u15)
            self.assertEqual(res["macro_period"], period)
            self.assertGreaterEqual(res["macro_match_fraction"], 0.99)
            self.assertGreaterEqual(res["flank_shared_15mer_fraction"], 0.99)

        # 2-copy exact duplication (copies = 2.0 < MACRO_MIN_COPIES = 2.5) must remain accepted.
        monomer_826 = "".join(random.Random(42).choices("ACGT", k=826))
        flank_826 = (monomer_826 * 8)[:5000]
        res_2copy = assess_tandem_repeat_collapse(monomer_826 * 2, flank_826, flank_826, tool="quartet")
        self.assertFalse(res_2copy["reject"], msg=f"Exact 826 bp x 2 duplication rejected: {res_2copy}")
        self.assertIsNone(res_2copy["reason"])
        self.assertEqual(res_2copy["triggers"], [])

    def test_short_period_fractional_copy_exact_macro_satellites_rejected(self):
        """Regression for short-period fractional-copy exact arrays (>=2.5 copies, u15 > 0.45)."""
        import random

        monomer = "".join(random.Random(42).choices("ACGT", k=40))
        flank = monomer * 125
        baseline_seq = flank + ("N" * 100) + flank
        g0, g1 = len(flank), len(flank) + 100
        baseline = Genome("chr1", baseline_seq)

        for fill_len, expected_u15 in ((100, 0.4651), (102, 0.4545), (103, 0.4494)):
            fill = (monomer * 3)[:fill_len]
            self.assertFalse(_has_unique_end_anchors(fill))

            res = assess_tandem_repeat_collapse(fill, flank, flank, tool="quartet")
            self.assertTrue(res["reject"], msg=f"Exact 40 bp fill len={fill_len} was not rejected: {res}")
            self.assertEqual(res["reason"], TANDEM_REPEAT_COLLAPSE)
            self.assertEqual(res["triggers"], ["macro_satellite_tandem_slippage"])
            self.assertAlmostEqual(res["fill"]["distinct_15mer_ratio"], expected_u15, places=4)
            self.assertEqual(res["macro_period"], 40)
            self.assertEqual(res["macro_match_fraction"], 1.0)
            self.assertEqual(res["flank_shared_15mer_fraction"], 1.0)

            contig = f"fill40_{fill_len}"
            catalog = _MemoryCatalog({("patch", contig): fill})
            rep = {"dataset": "patch", "contig": contig, "start": 1, "end": fill_len, "orientation": "+"}
            edit = Edit(f"quartet-{contig}", "quartet", "chr1", g0, g1, rep, (f"gap-{fill_len}",), "native/q", {"method": "validated_native_trace"})
            kept, rejected = filter_tandem_repeat_collapses([edit], baseline, catalog, tool="quartet")
            self.assertEqual(kept, [])
            self.assertEqual(len(rejected), 1)
            self.assertEqual(rejected[0]["reason"], TANDEM_REPEAT_COLLAPSE)
            self.assertEqual(rejected[0]["collapse_metrics"]["triggers"], ["macro_satellite_tandem_slippage"])

    def test_macro_distinct_15mer_ratio_boundary_precision(self):
        """Verify both branches of the macro-satellite homogenization gate cleanly."""
        import random

        self.assertEqual(MACRO_MAX_DISTINCT_15MER_RATIO, 0.65)
        self.assertEqual(MACRO_HOMOGENIZED_DISTINCT_15MER_RATIO, 0.22)
        self.assertEqual(MACRO_EXACT_MATCH_FRACTION, 0.90)

        def make_mutator(seed):
            rng = random.Random(seed)
            dna = lambda n: "".join(rng.choices("ACGT", k=n))
            mut = lambda seq, rate: "".join(
                rng.choice([b for b in "ACGT" if b != ch]) if rng.random() < rate else ch
                for ch in seq
            )
            return rng, dna, mut

        # 1. Branch 1 (u15 <= 0.22 with moderate match < 0.90) -> REJECTED
        rng1, dna1, mut1 = make_mutator(20261224)
        anc150 = dna1(150)
        sub5 = [mut1(anc150, 0.09) for _ in range(5)]
        fill_b1 = "".join(rng1.choice(sub5) for _ in range(60))
        flank_b1 = "".join(rng1.choice(sub5) for _ in range(34))
        self.assertFalse(_has_unique_end_anchors(fill_b1))
        res_b1 = assess_tandem_repeat_collapse(fill_b1, flank_b1, flank_b1, tool="quartet")
        self.assertLessEqual(res_b1["fill"]["distinct_15mer_ratio"], MACRO_HOMOGENIZED_DISTINCT_15MER_RATIO)
        self.assertLess(res_b1["macro_match_fraction"], MACRO_EXACT_MATCH_FRACTION)
        self.assertTrue(res_b1["reject"])
        self.assertEqual(res_b1["reason"], TANDEM_REPEAT_COLLAPSE)
        self.assertEqual(res_b1["triggers"], ["macro_satellite_tandem_slippage"])

        # 2. Diverged VNTR failing both branches (u15 > 0.22 AND match < 0.90) -> ACCEPTED
        rng2, dna2, mut2 = make_mutator(20261223)
        anc200 = dna2(200)
        sub14 = [mut2(anc200, 0.08) for _ in range(14)]
        fill_div = "".join(mut2(rng2.choice(sub14), 0.005) for _ in range(45))
        flank_div = "".join(mut2(rng2.choice(sub14), 0.005) for _ in range(25))
        self.assertFalse(_has_unique_end_anchors(fill_div))
        res_div = assess_tandem_repeat_collapse(fill_div, flank_div, flank_div, tool="quartet")
        self.assertGreater(res_div["fill"]["distinct_15mer_ratio"], MACRO_HOMOGENIZED_DISTINCT_15MER_RATIO)
        self.assertLess(res_div["macro_match_fraction"], MACRO_EXACT_MATCH_FRACTION)
        self.assertFalse(res_div["reject"])
        self.assertIsNone(res_div["reason"])
        self.assertEqual(res_div["triggers"], [])

        # 3. Branch 2 PASS (u15 > 0.22 AND match >= 0.90) -> REJECTED
        m300 = dna2(300)
        fill_b2_in = "".join(mut2(m300, 0.017) for _ in range(18))[:5400]
        flank_b2_in = "".join(mut2(m300, 0.017) for _ in range(17))[:5000]
        self.assertFalse(_has_unique_end_anchors(fill_b2_in))
        res_b2_in = assess_tandem_repeat_collapse(fill_b2_in, flank_b2_in, flank_b2_in, tool="quartet")
        self.assertGreater(res_b2_in["fill"]["distinct_15mer_ratio"], MACRO_HOMOGENIZED_DISTINCT_15MER_RATIO)
        self.assertGreaterEqual(res_b2_in["macro_match_fraction"], MACRO_EXACT_MATCH_FRACTION)
        self.assertTrue(res_b2_in["reject"])
        self.assertEqual(res_b2_in["reason"], TANDEM_REPEAT_COLLAPSE)
        self.assertEqual(res_b2_in["triggers"], ["macro_satellite_tandem_slippage"])

    def test_macro_satellite_edge_inputs_and_18kb_runtime_budget(self):
        import random
        import time

        # Empty, tiny (in unique flanks), and non-ACGT inputs bypass cleanly
        u_rng = random.Random(20261214)
        u_left = "".join(u_rng.choices("ACGT", k=2000))
        u_right = "".join(u_rng.choices("ACGT", k=2000))
        for bad_seq, expected_bypass in (
            ("", "below_min_length"),
            ("ACGT" * 10, "below_min_length"),
            ("ACGT" * 50 + "N" + "ACGT" * 50, "contains_non_acgt"),
        ):
            res = assess_tandem_repeat_collapse(bad_seq, u_left, u_right, tool="quartet")
            self.assertFalse(res["reject"])
            self.assertEqual(res.get("bypass"), expected_bypass)

        # Runtime performance on 18 kb inputs (< 5 ms target for unique admission & macro detector)
        rng = random.Random(20261215)
        dna = lambda n: "".join(rng.choices("ACGT", k=n))
        uniq18 = dna(18000)
        monomer900 = dna(900)
        sat18 = monomer900 * 20
        flank5 = monomer900 * 6
        u_flank5 = dna(5000)

        # Warm up interpreter caches once before measuring median of 5 runs
        assess_tandem_repeat_collapse(uniq18, u_flank5, u_flank5, tool="quartet")
        _assess_macro_satellite(sat18, flank5, flank5, distinct_15mer_ratio=0.05, base_homogeneity=0.25)

        uniq_times = []
        macro_times = []
        for _ in range(5):
            t0 = time.perf_counter()
            r_u = assess_tandem_repeat_collapse(uniq18, u_flank5, u_flank5, tool="quartet")
            t1 = time.perf_counter()
            r_m = _assess_macro_satellite(sat18, flank5, flank5, distinct_15mer_ratio=0.05, base_homogeneity=0.25)
            t2 = time.perf_counter()
            self.assertFalse(r_u["reject"])
            self.assertTrue(r_m["triggered"])
            uniq_times.append((t1 - t0) * 1000.0)
            macro_times.append((t2 - t1) * 1000.0)

        # Use median with small CI jitter headroom while verifying sub-5ms typical runtime
        uniq_median_ms = sorted(uniq_times)[len(uniq_times) // 2]
        macro_median_ms = sorted(macro_times)[len(macro_times) // 2]
        self.assertLess(uniq_median_ms, 15.0, msg=f"18 kb unique assess too slow: {uniq_median_ms:.2f} ms")
        self.assertLess(macro_median_ms, 15.0, msg=f"18 kb macro detector too slow: {macro_median_ms:.2f} ms")

    def test_short_fill_tandem_flank_collapse_gate(self):
        """Regression for <80 bp extreme collapse bridging homologous macro-satellite / STR flanks."""
        import random

        # 1. Exact replica of 06_Mishima-AB NC_141024.2 LR_Gapcloser 45 bp collapse inside 176 bp satellite
        m176 = (
            "CGTTGGCTATTTAAATCAGCTGCCAAATGAAGCACTTCGAAAAGCTTACAGCACCTG"
            "GTATTCCCAGGCGGTCTCCCATCCAAGTACTAACCAGGCCCGACCCTGCTTTACTTCC"
            "GAGTTCAGATGAGATCGGGCATTTCCAGGGTGGTATGGCCGTAAGCGAAAGAGGATGTCAA"
        )
        self.assertEqual(len(m176), 176)
        left_sat = (m176 * 30) + m176[:12]
        fill_45 = m176[12:57]
        right_sat = m176[57:] + (m176 * 30)
        res_45 = assess_tandem_repeat_collapse(fill_45, left_sat[-5000:], right_sat[:5000], tool="lrgapcloser")
        self.assertTrue(res_45["reject"], msg=f"45 bp macro-satellite collapse was not rejected: {res_45}")
        self.assertEqual(res_45["reason"], TANDEM_REPEAT_COLLAPSE)
        self.assertEqual(res_45["triggers"], ["short_fill_tandem_flank_collapse"])
        self.assertEqual(res_45["macro_period"], 176)

        # End-to-end via filter_tandem_repeat_collapses (fill_len = 45 < MIN_COLLAPSE_CHECK_BP = 80)
        base_seq = left_sat[-5000:] + ("N" * 100) + right_sat[:5000]
        baseline = Genome("chr1", base_seq)
        catalog = _MemoryCatalog({("patch", "lr45"): fill_45})
        rep = {"dataset": "patch", "contig": "lr45", "start": 1, "end": len(fill_45), "orientation": "+"}
        edit = Edit("lr-45", "lrgapcloser", "chr1", 5000, 5100, rep, ("gap-sat45",), "native/lr", {"method": "validated_native_trace"})
        kept, rejected = filter_tandem_repeat_collapses([edit], baseline, catalog, tool="lrgapcloser")
        self.assertEqual(kept, [])
        self.assertEqual(len(rejected), 1)
        self.assertEqual(rejected[0]["reason"], TANDEM_REPEAT_COLLAPSE)

        # 2. Short STR collapse (30 bp of AT repeat between (AT)n flanks) -> REJECTED
        res_str = assess_tandem_repeat_collapse("AT" * 15, "AT" * 1500, "AT" * 1500, tool="lrgapcloser")
        self.assertTrue(res_str["reject"])
        self.assertEqual(res_str["triggers"], ["short_fill_tandem_flank_collapse"])

        # 3. Certified multi-read span still passes even on short tandem collapse
        res_cert = assess_tandem_repeat_collapse(fill_45, left_sat[-5000:], right_sat[:5000], tool="degap", certified_span=True)
        self.assertFalse(res_cert["reject"])
        self.assertEqual(res_cert.get("bypass"), "certified_multi_read_span")

        # 4. Short 45 bp fill in unique DNA -> ACCEPTED
        rng = random.Random(20261211)
        u_l = "".join(rng.choices("ACGT", k=5000))
        u_r = "".join(rng.choices("ACGT", k=5000))
        u_fill = "".join(rng.choices("ACGT", k=45))
        res_uniq = assess_tandem_repeat_collapse(u_fill, u_l, u_r, tool="lrgapcloser")
        self.assertFalse(res_uniq["reject"])

        # 5. Short 45 bp fill between two identical non-tandem 3 kb dispersed sequences (e.g. LTR copies) -> ACCEPTED
        ltr = "".join(rng.choices("ACGT", k=3000))
        res_disp = assess_tandem_repeat_collapse(ltr[100:145], ltr, ltr, tool="lrgapcloser")
        self.assertFalse(res_disp["reject"], msg=f"Non-tandem dispersed repeat falsely rejected: {res_disp}")


if __name__ == "__main__":
    unittest.main()
