"""Pure native trace composition, independent of aligners or installed runtimes."""
import hashlib
from pathlib import Path
import random
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from server.tools import refinement_path as paths
from server.tools.refinement_admission import filter_tandem_repeat_collapses, TANDEM_REPEAT_COLLAPSE
from server.tools.refinement_native_trace import (
    closed_gap_edits, filter_unanchored_lr_edits, retained, inserted, normalized_edits,
    verify_trace, trace_slice, TraceError, UNANCHORED_PARTIAL_CLOSURE,
)
from server.tools import refinement_native_formats as native_formats
from server.tools.refinement_native_formats import ReadLookup, parse_lr_rows, apply_lr_round, parse_quartet, lr_manual_closure_anchored
from server.tools.refinement_reads import prepare_fasta
from server.tests.test_refinement_path import MemoryCatalog, source, segment, baseline


class Genome:
    def __init__(self, sequence):
        self.sequence = sequence.encode()
        self.records = {"chr1": (len(sequence),)}

    def fetch(self, name, a, b):
        assert name == "chr1"
        return self.sequence[a:b]

    def blocks(self, name, a, b):
        for offset in range(a, b, paths.BLOCK):
            yield self.fetch(name, offset, min(b, offset + paths.BLOCK))


class Store:
    def __init__(self, catalog):
        self.catalog = catalog

    def add(self, name, sequence):
        cid = paths.identity(name)
        self.catalog.values["candidate", cid] = sequence
        return source("candidate", cid, 1, len(sequence))


class NativeTraceTests(unittest.TestCase):
    def setup_case(self, old, new):
        catalog = MemoryCatalog({("old", "original"): old, ("native", "chr1"): new})
        payload = baseline(catalog, [segment("old", source("old", "original", 1, len(old)))])
        gaps, _ = paths.inspect_baseline(payload, catalog)
        return catalog, payload, gaps, Genome(old), Genome(new)

    def project(self, catalog, payload, gaps, old, new, trace, *, expected=None, rejection=None, tool="lrgapcloser"):
        verify_trace(trace, "chr1", old, catalog, new)
        edits, rejected = normalized_edits(tool, {"chr1": trace}, old, new, gaps,
                                          native_dataset="native", native_names={"chr1": "chr1"}, job="native/job")
        final = paths.build_final_path(payload, catalog, edits, tool=tool, recipe_sha256="a" * 64, baseline_artifact_sha256="b" * 64)
        actual = b"".join(block for row in final["chromosomes"][0]["segments"] for block in paths.segment_blocks(row, catalog))
        self.assertEqual(actual, new.sequence if expected is None else expected.encode())
        if rejection:
            self.assertEqual([row["reason"] for row in rejected], [rejection])
        else:
            self.assertFalse(rejected)
        return edits, final

    def test_lr_whole_gap_decision_for_split_edits_and_joint_candidates(self):
        # A and B close separately; C is covered by two edits, one containing N;
        # D loses only part of its N run. A fifth gap has no proposal at all.
        catalog, payload, gaps, _, _ = self.setup_case("ANNAANNAANNAANNAANNAA", "ACGTN")
        def edit(key, left, right, a, b, *owners):
            src = None if not a else source("native", "chr1", a, b)
            return paths.Edit(key, "lrgapcloser", "chr1", left, right, src,
                              tuple(gaps[i].gap_id for i in owners), "native/test", {"method": "trace"})
        edits = [edit("a1", 1, 2, 1, 1, 0), edit("a2", 2, 3, 2, 2, 0),
                 edit("b", 5, 7, 0, 0, 1), edit("c1", 9, 10, 2, 2, 2),
                 edit("c2", 10, 11, 4, 5, 2), edit("d", 13, 14, 1, 1, 3)]
        applied, withheld = closed_gap_edits(edits, gaps, catalog, tool="lrgapcloser")
        self.assertEqual([e.edit_id for e in applied], ["a1", "a2", "b"])
        self.assertEqual([g["residual_n_bp"] for g in withheld], [1, 1])
        final = paths.build_final_path(payload, catalog, applied, tool="lrgapcloser",
                                      recipe_sha256="a" * 64, baseline_artifact_sha256="b" * 64)
        self.assertEqual(b"".join(v for seg in final["chromosomes"][0]["segments"]
                                 for v in paths.segment_blocks(seg, catalog)), b"AACAAAANNAANNAANNAA")
        # A joint edit covers one gap and part of another; neither it nor a
        # second edit connected through that gap may leak into the delivered path.
        kept, held = closed_gap_edits([edit("joint", 1, 6, 1, 1, 0, 1), edit("c", 9, 11, 1, 1, 2)], gaps, catalog, tool="lrgapcloser")
        self.assertEqual([e.edit_id for e in kept], ["c"])
        self.assertEqual(set(held[0]["gap_ids"]), {g.gap_id for g in gaps[:2]})
        kept, held = closed_gap_edits([edit("joint", 1, 6, 1, 1, 0, 1), edit("end", 6, 7, 5, 5, 1)], gaps, catalog, tool="lrgapcloser")
        self.assertEqual(kept, [])
        self.assertEqual(len(held[0]["edits"]), 2)
        with self.assertRaisesRegex(TraceError, "original gaps"):
            closed_gap_edits([edit("undeclared", 1, 6, 1, 1, 0)], gaps, catalog, tool="lrgapcloser")

    def test_closed_only_is_tool_independent_including_new_adapters(self):
        catalog, _, gaps, _, _ = self.setup_case("AANNCCNNGG", "ANT")
        for tool in ("degap", "quartet", "tgsgapcloser", "lrgapcloser", "future_adapter"):
            with self.subTest(tool=tool):
                def proposal(key, gap, replacement):
                    return paths.Edit(key, tool, "chr1", gap.start, gap.end, replacement,
                                      (gap.gap_id,), "job", {})
                incomplete = proposal("partial", gaps[0], source("native", "chr1", 1, 2))
                direct_join = proposal("overlap", gaps[1], None)
                kept, held = closed_gap_edits([incomplete, direct_join], gaps, catalog, tool=tool)
                self.assertEqual(kept, [direct_join])
                self.assertEqual(held[0]["gap_ids"], [gaps[0].gap_id])
                self.assertEqual(held[0]["residual_n_bp"], 1)

    def test_joint_native_edit_retains_a_unique_unchanged_internal_island(self):
        data = self.setup_case("AANNCCNNGG", "AATCCAGG")
        trace = [retained(0, 2), inserted(source("native", "chr1", 3, 6), {"native": "joint"}), retained(8, 10)]
        edits, final = self.project(*data, trace)
        self.assertEqual(len(edits), 2)
        retained_sources = [s["source"] for s in final["chromosomes"][0]["segments"] if s.get("source", {}).get("dataset") == "old"]
        self.assertIn(source("old", "original", 5, 6), retained_sources)
        self.assertEqual(len({gid for edit in edits for gid in edit.gap_ids}), 2)

    def test_overlap_closure_can_delete_without_a_positive_bridge(self):
        data = self.setup_case("AACCNNCCGG", "AACCGG")
        edits, _ = self.project(*data, [retained(0, 2), retained(6, 10)])
        self.assertEqual((edits[0].start, edits[0].end, edits[0].replacement), (2, 6, None))

    def test_partial_insertion_before_remaining_n_preserves_original_gap_identity(self):
        data = self.setup_case("AANNGG", "AATNNGG")
        edits, final = self.project(*data, [retained(0, 2), inserted(source("native", "chr1", 3, 3), {"native": "partial"}), retained(2, 6)])
        self.assertEqual((edits[0].start, edits[0].end), (2, 3))
        self.assertEqual(paths.remaining_gaps(final, data[0])[0]["original_gap_ids"], [data[2][0].gap_id])

    def test_degap_merged_job_keeps_original_internal_source_island(self):
        try:
            from refinement_admission import preserve_joint_sources
        except ModuleNotFoundError:
            from server.tools.refinement_admission import preserve_joint_sources
        data = self.setup_case("AANNCCNNGG", "AATCCAGG")
        catalog, payload, gaps, original, native = data
        edit = paths.Edit("native-job", "degap", "chr1", 2, 8, source("native", "chr1", 3, 6),
                          tuple(g.gap_id for g in gaps), "native/merged", {"anchors": "validated"})
        edits, rejected = preserve_joint_sources([edit], original, catalog, gaps)
        self.assertFalse(rejected)
        self.assertEqual([(e.start, e.end) for e in edits], [(2, 4), (6, 8)])
        final = paths.build_final_path(payload, catalog, edits, tool="degap", recipe_sha256="a" * 64, baseline_artifact_sha256="b" * 64)
        reconstructed = b"".join(block for row in final["chromosomes"][0]["segments"] for block in paths.segment_blocks(row, catalog))
        self.assertEqual(reconstructed, native.sequence)

    flank_anchor = "CTCGTAGACTGCAGCTGTCCATAGGACTCGT"

    def replacement_trace(self, old, new, left_keep, right_keep):
        return [retained(0, left_keep),
                inserted(source("native", "chr1", left_keep + 1, len(new) - right_keep), {"native": "mixed"}),
                retained(len(old) - right_keep, len(old))]

    def test_replace_n_only_in_a_native_lrgapcloser_fill_with_extra_flank_base(self):
        anchor = self.flank_anchor
        tail = "A" * 18 + "GGCTA"
        old = "ATCG" + "N" * 7 + anchor + tail
        new = "ATCGCCGTA" + anchor + "A" + tail
        data = self.setup_case(old, new)
        trace = self.replacement_trace(old, new, 4, len(tail) - 2)
        edits, final = self.project(*data, trace, expected="ATCGCCGTA" + anchor + tail)
        edit, = edits
        self.assertEqual((edit.start, edit.end), (4, 11))
        proof, = edit.evidence["flank_decisions"]
        self.assertEqual((proof["side"], proof["decision"], proof["native_length_delta_bp"]), ("right", "retained_lgz", 1))
        self.assertEqual(proof["anchor"]["baseline_interval"], [11, 42])
        self.assertEqual(final["chromosomes"][0]["segments"][-1]["source"], source("old", "original", 12, len(old)))
        self.assertEqual(paths.remaining_gaps(final, data[0]), [])

    def test_missing_and_repeated_native_boundaries_are_reported_without_relaxing_anchor(self):
        from server.tools.refinement_native_trace import gap_only_projection, FlankAnchorError
        anchor = self.flank_anchor
        old = "CC" + anchor + "NNNN" + "TG"
        gs = 2 + len(anchor)
        for middle, expected in (("C" * len(anchor), "native_anchor_absent"),
                                 (anchor + anchor, "native_anchor_not_unique")):
            new = "CC" + middle + "AGTTG"
            _, _, gaps, original, native = self.setup_case(old, new)
            with self.assertRaises(FlankAnchorError) as error:
                gap_only_projection(original, native, "chr1", (gs-1, gs+4, 2, len(new)-2), gaps)
            self.assertEqual(error.exception.diagnostic, {"side": "left", "anchor_bp": 31, "detail": expected})

    def test_verified_adjacent_anchors_on_both_sides_keep_existing_flanks(self):
        left = "GATTACAGGTTCAATGCTTATCCGTGACTGG"
        right = self.flank_anchor
        old = "CCAGAA" + left + "NNNN" + right + "CGAGTC"
        new = "CCTGAA" + left + "ACTGC" + right + "TGAGTC"
        edits, _ = self.project(*self.setup_case(old, new), self.replacement_trace(old, new, 2, 5),
                                expected=old.replace("NNNN", "ACTGC"))
        self.assertEqual([r["side"] for r in edits[0].evidence["flank_decisions"]], ["left", "right"])

    def test_repeated_native_anchors_or_no_exact_anchor_do_not_guess(self):
        anchor = self.flank_anchor
        tail = "A" * 18 + "CGCA"
        old = "GGTA" + "NNNN" + anchor + tail
        for proposal in (anchor + "GTT" + anchor, "GTT" + "G" * len(anchor)):
            new = "GGTA" + proposal + "A" + tail
            with self.subTest(proposal=proposal):
                edits, _ = self.project(*self.setup_case(old, new), self.replacement_trace(old, new, 4, 20),
                                        expected=old, rejection="gap_and_flank_cannot_be_separated")
                self.assertFalse(edits)

    def test_nearest_walkback_preserves_outer_lgz_and_projects_exact_polish(self):
        left = ''.join(random.Random(12).choices('ACGT', k=140))
        right = self.flank_anchor + 'GTTA'
        old = left + 'NNNN' + right
        polished = left[:-10] + ('A' if left[-10] != 'A' else 'C') + left[-9:]
        want = polished + 'TCGA' + right
        for outer_change in (False, True):
            # A second, more distant edit must not pull the new cut past the nearest anchor.
            new = want if not outer_change else want[:30] + ('A' if want[30] != 'A' else 'C') + want[31:]
            data = self.setup_case(old, new)
            edits, final = self.project(*data, self.replacement_trace(old, new, 20, 20), expected=want)
            edit, = edits
            self.assertEqual((edit.start, edit.end), (130, 144))
            proof = edit.evidence['flank_decisions'][0]
            self.assertEqual(proof['decision'], 'bounded_flank_walkback')
            self.assertEqual(proof['flank_replaced_bp'], 10)
            self.assertEqual(proof['anchor'], {'baseline_interval': [99, 130], 'native_interval': [99, 130]})
            self.assertEqual(final['chromosomes'][0]['segments'][0]['source'], source('old', 'original', 1, 130))
            self.assertEqual(closed_gap_edits(edits, data[2], data[0], tool=edit.tool), (edits, []))
            self.assertEqual(filter_tandem_repeat_collapses(edits, data[3], data[0]), (edits, []))

    def test_right_walkback_keeps_unrelated_outer_insertion_out_of_projection(self):
        anchor = self.flank_anchor
        tail = 'A' * 18 + 'CGCA'
        old = 'GGTA' + 'NNNN' + anchor + tail
        # The adjacent word is missing, but offset one has an exact 31-mer.
        prefix = 'GGTAGTTG' + anchor[1:]
        new = prefix + 'A' + tail
        edits, _ = self.project(*self.setup_case(old, new), self.replacement_trace(old, new, 4, 20),
                                expected=prefix + tail)
        proof, retained_flank = edits[0].evidence['flank_decisions']
        self.assertEqual((proof['side'], proof['flank_replaced_bp']), ('right', 1))
        self.assertEqual(retained_flank['decision'], 'retained_lgz')
        self.assertEqual(retained_flank['native_length_delta_bp'], 1)

    def test_tgs_walkback_both_sides_and_span_limit(self):
        rng = random.Random(77)
        outer = self.flank_anchor + 'TACCGT'
        right = ''.join(rng.choices('ACGT', k=96))
        for span in (2142, 2568, 3000, 3001, 5000):
            with self.subTest(span=span):
                old = outer + 'A' + ''.join(rng.choices('ACGT', k=span - 1)) + 'NNNN' + right
                new = outer + 'CGA' + ('A' if right[9] != 'A' else 'G') + right[10:]
                ok = span <= 3000
                data = self.setup_case(old, new)
                edits, _ = self.project(*data, self.replacement_trace(old, new, 30, 50), tool='tgsgapcloser',
                                        expected=new if ok else old,
                                        rejection=None if ok else 'gap_and_flank_cannot_be_separated')
                if ok:
                    edit, = edits
                    self.assertEqual((edit.start, edit.end), (len(outer), len(outer) + span + 14))
                    self.assertEqual([d['flank_replaced_bp'] for d in edit.evidence['flank_decisions']], [span, 10])
                    self.assertEqual(filter_tandem_repeat_collapses(edits, data[3], data[0]), (edits, []))

    def test_distant_outer_mismatch_still_rescues_small_inner_walkback_and_blocks_quartet_degap(self):
        rng = random.Random(99)
        left = ''.join(rng.choices('ACGT', k=4500))
        right = self.flank_anchor + 'GTTA'
        old = left + 'NNNN' + right
        # Distant SNP 4,000 bp from gap (>3,000 bp) + tiny 10 bp polish next to gap.
        mut_far = 'A' if left[500] != 'A' else 'C'
        mut_near = 'A' if left[-10] != 'A' else 'C'
        want = left[:-10] + mut_near + left[-9:] + 'TCGA' + right
        new = left[:500] + mut_far + left[501:-10] + mut_near + left[-9:] + 'TCGA' + right
        data = self.setup_case(old, new)
        trace = self.replacement_trace(old, new, 20, 20)
        edits, final = self.project(*data, trace, tool='tgsgapcloser', expected=want)
        edit, = edits
        self.assertEqual((edit.start, edit.end), (4490, 4504))
        walk, kept_flank = edit.evidence['flank_decisions']
        self.assertEqual((walk['decision'], walk['flank_replaced_bp']), ('bounded_flank_walkback', 10))
        self.assertEqual((kept_flank['decision'], kept_flank['baseline_interval']), ('retained_lgz', [500, 4490]))
        self.assertEqual(final['chromosomes'][0]['segments'][0]['source'], source('old', 'original', 1, 4490))
        for disallowed in ('quartet', 'degap'):
            with self.subTest(tool=disallowed):
                edits_bad, _ = self.project(*data, trace, tool=disallowed, expected=old,
                                            rejection='gap_and_flank_cannot_be_separated')
                self.assertFalse(edits_bad)

    def test_walkback_does_not_bypass_closure_or_repeat_screen(self):
        left = self.flank_anchor + 'GCGATACGAT'
        old = left + 'NNNN' + 'T' * 40
        for fill in ('ACNG', 'AC' * 500):
            new = left[:-10] + 'A' + left[-9:] + fill + 'T' * 40
            data = self.setup_case(old, new)
            edits, _ = self.project(*data, self.replacement_trace(old, new, 20, 25))
            kept, held = closed_gap_edits(edits, data[2], data[0], tool='lrgapcloser')
            if 'N' in fill:
                self.assertFalse(kept)
                self.assertEqual(held[0]['residual_n_bp'], 1)
            else:
                accepted, rejected = filter_tandem_repeat_collapses(kept, data[3], data[0])
                self.assertFalse(accepted)
                self.assertEqual(rejected[0]['reason'], TANDEM_REPEAT_COLLAPSE)

    def test_native_cannot_discard_known_nonoverlap_or_unresolved_internal_sequence(self):
        for old, new, trace in [
            ("AACCNNTTGG", "AACCGG", [retained(0, 4), retained(8, 10)]),
            ("AANNCCNNGG", "AATTGG", [retained(0, 2), inserted(source("native", "chr1", 3, 4), {}), retained(8, 10)]),
        ]:
            with self.subTest(old=old):
                edits, _ = self.project(*self.setup_case(old, new), trace, expected=old,
                                        rejection="gap_and_flank_cannot_be_separated")
                self.assertFalse(edits)

    def test_even_sealed_degap_joint_edit_cannot_discard_unplaced_known_island(self):
        from server.tools.refinement_admission import preserve_joint_sources
        catalog, _, gaps, original, _ = self.setup_case("AANNCCNNGG", "AATTCGG")
        edit = paths.Edit("native-job", "degap", "chr1", 2, 8, source("native", "chr1", 3, 5),
                          tuple(g.gap_id for g in gaps), "native/merged", {"anchors": "validated"})
        edits, rejected = preserve_joint_sources([edit], original, catalog, gaps)
        self.assertEqual(edits, [])
        self.assertEqual(rejected[0]["gap_ids"], [g.gap_id for g in gaps])
        self.assertEqual(rejected[0]["reason"], "gap_and_flank_cannot_be_separated")

    def test_negative_read_source_slicing_retains_direction_and_interval(self):
        catalog = MemoryCatalog({("read", "r"): "AAGC"})
        piece = inserted(source("read", "r", 1, 4, "-"), {"native": "read"})
        sliced = trace_slice([retained(0, 2), piece], 3, 5)
        self.assertEqual(sliced[0]["source"], source("read", "r", 2, 3, "-"))
        self.assertEqual(b"".join(paths.source_blocks(sliced[0]["source"], catalog)), b"CT")

    def test_unexplained_native_change_cannot_be_treated_as_retained_sequence(self):
        data = self.setup_case("AANNGG", "TANNGG")
        with self.assertRaisesRegex(TraceError, "does not reconstruct"):
            verify_trace([retained(0, 6)], "chr1", data[3], data[0], data[4])

    def test_lr_partial_pair_then_second_iteration_composes_to_original_coordinates(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            raw = root / "reads.fa"
            raw.write_text(">a\nATT\n>b\nCCG\n>c\nTAGC\n")
            converted = Path(prepare_fasta([str(raw)], root / "cache")["fasta"])
            first, second = root / "first.tsv", root / "second.tsv"
            first.write_text("chr1(:3-6\tLR1(:1-3(:+\tchr1(:2-4\nchr1(:3-6\tLR2(:1-3(:+\tchr1(:5-7\n")
            second.write_text("chr1(:5-104\tLR3(:1-4(:+\tchr1(:4-105\n")
            rounds, lookup = parse_lr_rows([first, second], {"chr1": "chr1"}, converted)
            data = self.setup_case("AANNNNGG", "AATTAGCCGG")
            catalog, _, gaps, original, final_native = data
            store = Store(catalog)
            trace = {"chr1": [retained(0, 8)]}
            trace = apply_lr_round(trace, rounds[0], original, original, {}, lookup, store, 1)
            intermediate = Genome("AATT" + "N" * 100 + "CCGG")
            verify_trace(trace["chr1"], "chr1", original, catalog, intermediate)
            trace = apply_lr_round(trace, rounds[1], original, intermediate, {}, lookup, store, 2)
            edits, final = self.project(*data, trace["chr1"])
            kept, unanchored = filter_unanchored_lr_edits(edits, tool="lrgapcloser")
            self.assertEqual(len(kept), 1)
            self.assertEqual(unanchored, [])
            self.assertEqual((edits[0].start, edits[0].end), (2, 6))
            self.assertEqual(len(final["original_gaps"]), 1)

    def test_lr_unanchored_close1_close2_and_two_round_partial_are_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            raw = root / "reads.fa"
            # LR1="ATT"(3), LR2="CAG"(3, rc="CTG"), LR3="CGG"(3), LR4="TGG"(3)
            raw.write_text(">r1\nATT\n>r2\nCAG\n>r3\nCGG\n>r4\nTGG\n")
            converted = Path(prepare_fasta([str(raw)], root / "cache")["fasta"])
            fixed_cases = [
                ("close1_left", ["chr1(:3-6\tLR1(:1-3(:+\tchr1(:2-6\n"], "AATTGG", None),
                ("close1_right", ["chr1(:3-6\tLR3(:1-3(:+\tchr1(:3-7\n"], "AACGGG", None),
                ("close2_neg", ["chr1(:3-6\tLR1(:1-3(:+\tchr1(:2-4\nchr1(:3-6\tLR2(:1-3(:-\tchr1(:5-7\n"], "AATTCTGG", None),
                ("two_round_open_then_close1", [
                    "chr1(:3-6\tLR1(:1-3(:+\tchr1(:2-4\n",
                    "chr1(:5-6\tLR4(:1-2(:+\tchr1(:4-6\n",
                ], "AATTGGG", "AATTNNGG"),
            ]
            for label, round_texts, final_seq, mid_seq in fixed_cases:
                with self.subTest(case=label):
                    files = []
                    for idx, text in enumerate(round_texts, 1):
                        p = root / f"{label}_{idx}.tsv"
                        p.write_text(text)
                        files.append(p)
                    rounds, lookup = parse_lr_rows(files, {"chr1": "chr1"}, converted)
                    catalog, _, gaps, original, final_native = self.setup_case("AANNNNGG", final_seq)
                    store = Store(catalog)
                    trace = {"chr1": [retained(0, 8)]}
                    prev = original
                    for idx, rows in enumerate(rounds, 1):
                        trace = apply_lr_round(trace, rows, original, prev, {}, lookup, store, idx)
                        if idx < len(rounds):
                            prev = Genome(mid_seq)
                            verify_trace(trace["chr1"], "chr1", original, catalog, prev)
                    verify_trace(trace["chr1"], "chr1", original, catalog, final_native)
                    edits, _ = normalized_edits("lrgapcloser", trace, original, final_native, gaps,
                                                native_dataset="native", native_names={"chr1": "chr1"}, job="job")
                    edits, withheld = closed_gap_edits(edits, gaps, catalog, tool="lrgapcloser")
                    self.assertEqual(withheld, [])
                    self.assertEqual(len(edits), 1)
                    kept, unanchored = filter_unanchored_lr_edits(edits, tool="lrgapcloser")
                    self.assertEqual(kept, [])
                    self.assertEqual(len(unanchored), 1)
                    self.assertEqual(unanchored[0]["reason"], UNANCHORED_PARTIAL_CLOSURE)

            # Manual helper check: complete_all passes, close1 fails
            locus = {"gap_bp": 4, "witnesses": {"seqleft": {"start": 1, "end": 2}, "seqright": {"start": 1, "end": 2}}}
            for name, info, expected in (
                ("complete", "locus(:3-6\tLR1(:1-4(:+\tlocus(:2-7\n", True),
                ("close1", "locus(:3-6\tLR1(:1-3(:+\tlocus(:2-6\n", False),
            ):
                d = root / f"manual_{name}"
                (d / "iteration-1/tmp").mkdir(parents=True)
                (d / "iteration-1/gapclosed.fasta").write_text(">locus\nAATTGG\n")
                (d / "iteration-1/tmp/info_filter2").write_text(info)
                self.assertEqual(lr_manual_closure_anchored(d, 3, locus), expected)

    def test_quartet_small_gap_numbering_mismatch_is_not_silently_adopted(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            raw = root / "reads.fa"
            raw.write_text(">r\nAAAAGTCCCC\n")
            converted = Path(prepare_fasta([str(raw)], root / "cache")["fasta"])
            rid = converted.read_text().splitlines()[0][1:]
            src = str(converted) + "@" + rid
            data = self.setup_case("AANNCC" + "N" * 100 + "GG", "AANNCCGTGG")
            (root / "quartet.genome.filled.detail").write_text(f"chr1\t1\tClosed\t{src}\t5-6\t2\t+\t1.0\nchr1\t2\tNot_closed\n")
            (root / "quartet.genome.filled.modified.agp").write_text(
                f"chr1\t1\t6\t1\tP\tchr1\t1\t6\t+\nchr1\t7\t8\t2\tW\t{src}\t5\t6\t+\nchr1\t9\t10\t3\tP\tchr1\t107\t108\t+\n")
            with self.assertRaisesRegex(native_formats.TraceError, "gap/detail identity"):
                parse_quartet(root, data[3], data[2], {"chr1": "chr1"}, [str(converted)], Store(data[0]))


if __name__ == "__main__":
    unittest.main()
