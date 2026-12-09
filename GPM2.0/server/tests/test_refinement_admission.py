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
    TANDEM_REPEAT_COLLAPSE,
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


if __name__ == "__main__":
    unittest.main()
