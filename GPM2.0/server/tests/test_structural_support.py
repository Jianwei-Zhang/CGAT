from __future__ import annotations

import copy
import unittest

from server.tests.test_q0_admission import dna
from server.tests.test_source_intervals import segment, gap
from server.tools.lgz_core.common import reverse_complement
from server.tools.lgz_core.q0_sources import SourceKey
from server.tools.lgz_core.repair_structural import (
    apply_corrections, build_correction_candidates, promote_direct_source_overlap_merges,
)
from server.tools.lgz_core.step1_engine import build_step1_structural_fallback_candidates
from server.tools.lgz_core.structural_support import OverlapSupport, ReferenceSupport, self_context_lines


def fixture(reverse=False, same_dataset=False):
    left_key = SourceKey("left", "same_name")
    right_key = SourceKey("left" if same_dataset else "right", "other_name" if same_dataset else "same_name")
    common, before, after = dna(12000, 232), dna(2000, 233), dna(3000, 234)
    left, right, guide = before + common, common + after, before + common + after
    orientation = "-" if reverse else "+"
    sources = {(key.dataset, key.contig): reverse_complement(text) if reverse else text
               for key, text in ((left_key, left), (right_key, right))}
    sources[("guide", "bridge")] = guide
    paths = {"chr1": [segment(left_key, 0, len(left), orientation), gap(), segment(right_key, 0, len(right), orientation)]}
    origin = {"chr": "chr1", "object_id": "gap", "start0": len(left), "end0": len(left) + 100}
    candidate = {"candidate_id": "type5", "chr": "chr1", "object_id": "gap", "outcome": "candidate",
                 "error_type": "type5", "left_line": 1, "right_line": 2,
                 "source_structural_support": dict(dL=0, dR=0, guide_end_overlap=True, applied_margin_bp=0),
                 "source_dataset": "guide", "source_contig": "bridge",
                 "source_start": 1, "source_end": len(guide), "orientation": "+"}
    return sources, paths, origin, candidate, (before, common, after)


def placement(key, size, start, *, orientation="+", chromosome="chr1", evidence="ref"):
    return {"source": {"dataset": key.dataset, "contig": key.contig}, "chromosome": chromosome,
            "orientation": orientation, "reference_blocks": [
                {"source": {"start": 0, "end": size}, "reference": {"start": start, "end": start + size}, "evidence_id": evidence}]}


def row(line, query_start, query_end, ref_start, ref_end, *, record="guide", orientation="+", query_length=29100):
    return {"chr": "chr1", "line_number": line, "ref_record": record,
            "ref_min": ref_start, "ref_max": ref_end, "query_min": query_start, "query_max": query_end,
            "query_length": query_length, "query_aligned": query_end-query_start+1,
            "ref_length": 200000, "ref_aligned": ref_end-ref_start+1, "identity": 1.0, "orientation": orientation}


def member(dataset="guide", contig="bridge", size=200000):
    return {"member_id": "member-"+dataset, "dataset_name": dataset, "contig_name": contig,
            "orientation": "+", "source_start": 1, "source_end": size}


class SourceOverlapTests(unittest.TestCase):
    def promote(self, sources, paths, origin, candidate, *, reference=None):
        promote_direct_source_overlap_merges([origin], [candidate], paths, sources,
                                              support=OverlapSupport(sources, reference))
        return candidate

    def test_cross_dataset_same_contig_name_joins_with_actual_sequence_guide(self):
        for reverse in (False, True):
            with self.subTest(reverse=reverse):
                sources, paths, origin, candidate, (before, common, after) = fixture(reverse)
                self.promote(sources, paths, origin, candidate)
                self.assertEqual(candidate["source_overlap_support"]["status"], "supported")
                self.assertEqual((candidate["trim_left"], candidate["trim_right"], candidate["fill_length"]), (0, len(common), 0))
                candidate["outcome"] = "accepted"
                _, records, _, _ = apply_corrections(["chr1"], paths,
                    {"chr1": before + common + "N"*100 + common + after}, [origin], [candidate], sources)
                self.assertEqual(records["chr1"], before + common + after)

    def test_reverse_guide_support_uses_original_source_coordinates(self):
        sources, paths, origin, candidate, parts = fixture()
        guide = sources[("guide", "bridge")]
        sources[("guide", "bridge")] = reverse_complement(guide)
        candidate["orientation"] = "-"
        self.promote(sources, paths, origin, candidate)
        proof = candidate["source_overlap_support"]
        self.assertEqual(proof["status"], "supported")
        self.assertEqual(proof["guide_interval"], {"start": 2900, "end": 15100})

    def test_original_n_split_fragments_can_merge_with_an_independent_guide(self):
        sources, paths, origin, candidate, (before, common, after) = fixture()
        source = SourceKey("assembly", "scaffold")
        original = before + common + "N" * 137 + common + after
        sources = {("assembly", "scaffold"): original, ("guide", "bridge"): before + common + after}
        paths = {"chr1": [segment(source, 0, 14000), gap(137), segment(source, 14137, 29137)]}
        origin.update(start0=14000, end0=14137)
        self.promote(sources, paths, origin, candidate)
        self.assertEqual(candidate["source_overlap_support"]["status"], "supported")
        candidate["outcome"] = "accepted"
        output, records, _, _ = apply_corrections(["chr1"], paths, {"chr1": original}, [origin], [candidate], sources)
        self.assertEqual(records["chr1"], before + common + after)
        self.assertEqual(output["chr1"][-1]["source_start"], 26138)

    def test_tandem_repeat_cannot_supply_overlap_identity(self):
        sources, paths, origin, candidate, (before, _, after) = fixture()
        common = "ACGT" * 3000
        sources[("left", "same_name")] = before + common
        sources[("right", "same_name")] = common + after
        sources[("guide", "bridge")] = before + common + after
        self.promote(sources, paths, origin, candidate)
        self.assertEqual(candidate["outcome"], "rejected")
        self.assertEqual(candidate["source_overlap_support"]["reason"], "low_complexity_overlap_or_flank")

    def test_reference_blocks_must_name_the_same_locus_for_shared_bases(self):
        for reverse in (False, True):
            for shift, chromosome, accepted in ((0, "chr1", True), (1, "chr1", False), (0, "chr2", False)):
                with self.subTest(reverse=reverse, shift=shift, chromosome=chromosome):
                    sources, paths, origin, candidate, parts = fixture(reverse)
                    left, right = paths["chr1"][0], paths["chr1"][2]
                    placements = [placement(SourceKey("left", "same_name"), left["length"], 0, orientation=left["orientation"], evidence="left-ref"),
                                  placement(SourceKey("right", "same_name"), right["length"], 2000 + shift,
                                            orientation=right["orientation"], chromosome=chromosome, evidence="right-ref")]
                    self.promote(sources, paths, origin, candidate, reference=ReferenceSupport(placements))
                    proof = candidate["source_overlap_support"]
                    self.assertEqual(proof["status"] == "supported", accepted)
                    self.assertEqual(proof["reference_evidence_ids"], ["left-ref", "right-ref"])
                    if not accepted:
                        self.assertEqual(candidate["outcome"], "rejected")
                        self.assertEqual(proof["reason"], "different_reference_loci")

    def test_repeated_original_source_not_just_selected_slice_is_rejected(self):
        sources, paths, origin, candidate, (before, common, after) = fixture()
        sources[("left", "same_name")] += dna(200, 600) + common
        self.promote(sources, paths, origin, candidate)
        self.assertEqual(candidate["source_overlap_support"]["reason"], "repeated_overlap_in_original_source")
        self.assertEqual(candidate["outcome"], "rejected")

    def test_low_complexity_and_repeated_guide_flanks_cannot_prove_junction(self):
        for mode in ("repeat_flank", "guide_gap", "wrong_spacing", "absent_guide", "wrong_scope"):
            with self.subTest(mode=mode):
                sources, paths, origin, candidate, (before, common, after) = fixture()
                if mode == "repeat_flank":
                    sources[("guide", "bridge")] += before[-100:]
                elif mode == "guide_gap":
                    sources[("guide", "bridge")] = before + "N" * len(common) + after
                elif mode == "wrong_spacing":
                    sources[("guide", "bridge")] = before + common + "A" + after
                elif mode == "absent_guide":
                    del sources[("guide", "bridge")]
                else:
                    candidate["source_start"] = 2001
                self.promote(sources, paths, origin, candidate)
                self.assertEqual(candidate["outcome"], "rejected")
                self.assertNotIn("junction_policy", candidate)

    def test_nonflush_overlap_never_drops_unproven_left_tail(self):
        sources, paths, origin, candidate, parts = fixture()
        sources[("left", "same_name")] += "TTT"
        paths["chr1"][0]["length"] += 3
        paths["chr1"][0]["source_end"] += 3
        origin["start0"] += 3; origin["end0"] += 3
        self.promote(sources, paths, origin, candidate)
        self.assertIn("nonflush_overlap", candidate["reason"])
        self.assertEqual(candidate["outcome"], "rejected")

    def test_each_candidate_requires_its_own_guide_not_previous_candidates_proof(self):
        sources, paths, origin, first, parts = fixture()
        second = {**first, "candidate_id": "different-guide", "source_contig": "missing"}
        promote_direct_source_overlap_merges([origin], [first, second], paths, sources)
        self.assertEqual(first["source_overlap_support"]["status"], "supported")
        self.assertEqual(second["outcome"], "rejected")

    def test_step1_structural_fallback_uses_same_cross_dataset_proof(self):
        sources, paths, origin, _, parts = fixture()
        rows = [row(1, 1, 14000, 1, 14000), row(2, 14101, 29100, 2001, 17000)]
        candidates = build_step1_structural_fallback_candidates([origin], rows, {"guide": member(size=17000)},
                                                              input_paths=paths, sources=sources)
        accepted = [candidate for candidate in candidates if candidate["outcome"] == "accepted"]
        self.assertEqual(len(accepted), 1)
        self.assertEqual(accepted[0]["source_overlap_support"]["status"], "supported")
        self.assertEqual(accepted[0]["trim_right"], 12000)


class SelfContextTests(unittest.TestCase):
    def test_forward_and_reverse_geometry_preserve_original_n_adjacency(self):
        for orientation in ("+", "-"):
            source = SourceKey("assembly", "ctg")
            pieces = [segment(source, 0, 1200, orientation), gap(137), segment(source, 1337, 2837, orientation)]
            if orientation == "-": pieces.reverse()
            paths = {"chr1": pieces}
            rows = [row(1, 1, 2837, 1, 2837, orientation=orientation, query_length=2837)]
            members = {"guide": member("assembly", "ctg", 2837)}
            self.assertEqual(self_context_lines(rows, paths, members), {("chr1", 1)})
            origins = [{"chr": "chr1", "object_id": "gap", "start0": pieces[0]["length"], "end0": pieces[0]["length"]+137}]
            candidates = build_correction_candidates(origins, rows, members, input_paths=paths)
            self.assertTrue(candidates)
            self.assertTrue(all(c["outcome"] == "rejected" and "self_context" in c["reason"] for c in candidates))
            fallback = build_step1_structural_fallback_candidates(origins, rows, members, input_paths=paths)
            self.assertTrue(all(c["outcome"] == "rejected" for c in fallback))

    def test_self_crossing_cannot_hide_an_independent_guides_flanks(self):
        source = SourceKey("assembly", "ctg")
        paths = {"chr1": [segment(source, 0, 1200), gap(137), segment(source, 1337, 2837)]}
        rows = [row(1, 1, 2837, 1, 2837, record="self", query_length=2837),
                row(2, 1, 1200, 1, 1200, query_length=2837), row(3, 1338, 2837, 1301, 2800, query_length=2837)]
        members = {"self": member("assembly", "ctg", 2837), "guide": member(size=2800)}
        origins = [{"chr": "chr1", "object_id": "gap", "start0": 1200, "end0": 1337}]
        candidates = build_correction_candidates(origins, rows, members, input_paths=paths)
        self.assertTrue(any(c["source_dataset"] == "assembly" and c["outcome"] == "rejected" for c in candidates))
        self.assertTrue(any(c["source_dataset"] == "guide" and c["right_line"] == 3 and c["reason"] == "no_independent_error_interval" for c in candidates))

    def test_other_repeat_of_same_source_is_not_independent_structural_support(self):
        source = SourceKey("assembly", "ctg")
        paths = {"chr1": [segment(source, 100, 700), gap(100), segment(source, 700, 1300)]}
        rows = [row(1, 1, 1300, 1, 1300, query_length=1300)]
        members = {"guide": member("assembly", "ctg", 2000)}
        self.assertEqual(self_context_lines(rows, paths, members), set())
        origins = [{"chr": "chr1", "object_id": "gap", "start0": 600, "end0": 700}]
        candidates = build_correction_candidates(origins, rows, members, input_paths=paths)
        self.assertTrue(all(c["outcome"] == "rejected" and "self_context" in c["reason"] for c in candidates))

    def test_renamed_equivalent_assembly_does_not_gain_structural_edit_authority(self):
        source = SourceKey("assembly", "ctg")
        first, last = dna(1200, 910), dna(1500, 911)
        original = first + "N" * 137 + last
        paths = {"chr1": [segment(source, 0, 1200), gap(137), segment(source, 1337, 2837)]}
        origins = [{"chr": "chr1", "object_id": "gap", "start0": 1200, "end0": 1337}]
        for middle, equivalent in (("N" * 137, True), ("N" * 100, True), (dna(137, 912), False)):
            with self.subTest(equivalent=equivalent, length=len(middle)):
                guide = first + middle + last
                rows = [row(1, 1, len(original), 1, len(guide), query_length=len(original))]
                candidates = build_correction_candidates(origins, rows, {"guide": member(size=len(guide))},
                    input_paths=paths, sources={(source.dataset, source.contig): original, ("guide", "bridge"): guide},
                    input_records={"chr1": original})
                self.assertEqual(len(candidates), 1)
                self.assertEqual(candidates[0]["source_structural_support"]["equivalent_sequence_context"], equivalent)
                self.assertEqual(candidates[0]["outcome"], "rejected")
                if equivalent:
                    self.assertEqual(candidates[0]["reason"], "guide_confirms_existing_sequence_context")

    def test_equivalent_crossing_copy_does_not_hide_independent_anchor_pair(self):
        source = SourceKey("assembly", "ctg")
        first, last = dna(1200, 920), dna(1500, 921)
        original, guide = first + "N"*137 + last, first + dna(1000, 922) + last
        paths = {"chr1": [segment(source, 0, 1200), gap(137), segment(source, 1337, 2837)]}
        origins = [{"chr": "chr1", "object_id": "gap", "start0": 1200, "end0": 1337}]
        rows = [row(1, 1, 2837, 1, 2837, record="clone", query_length=2837),
                row(2, 1, 1200, 1, 1200, query_length=2837), row(3, 1338, 2837, 2201, 3700, query_length=2837)]
        members = {"clone": member("clone", "clone", 2837), "guide": member(size=3700)}
        sources = {(source.dataset, source.contig): original, ("clone", "clone"): original, ("guide", "bridge"): guide}
        candidates = build_correction_candidates(origins, rows, members, input_paths=paths, sources=sources,
                                                  input_records={"chr1": original})
        self.assertTrue(any(c["source_dataset"] == "clone" and c["reason"] == "guide_confirms_existing_sequence_context" for c in candidates))
        self.assertTrue(any(c["source_dataset"] == "guide" and c["right_line"] == 3 and c["reason"] == "no_independent_error_interval" for c in candidates))

    def test_equal_hulls_with_different_source_offsets_are_not_self_identity(self):
        paths = {"chr1": [segment(SourceKey("assembly", "ctg"), 100, 1300)]}
        rows = [row(1, 1, 1200, 1, 1200, query_length=1200)]
        self.assertEqual(self_context_lines(rows, paths, {"guide": member("assembly", "ctg", 1300)}), set())
        rows[0]["ref_min"], rows[0]["ref_max"] = 101, 1300
        self.assertEqual(self_context_lines(rows, paths, {"guide": member("assembly", "ctg", 1300)}), {("chr1", 1)})


class GuidelessKernelTests(unittest.TestCase):
    @staticmethod
    def kernel(indel=0, sub=0, orientation="+", competitor=False, overhang=False, distinct=None, split=(), misjoin=None, spans=None, substitutions=(), selected_cigar=None, insertion=None):
        from server.tests.test_q0_admission import dna
        from server.tools.lgz_core.structural_support import verify_dovetail, paf_fields
        from server.tools.lgz_core.common import reverse_complement

        ov = dna(25000 - indel, 42)
        left = dna(3000, 45) + ov[:8000] + "G" * indel + ov[8000:]
        after = dna(3200, 46)
        right = "".join(("A" if b != "A" else "C") if i < sub else b for i, b in enumerate(ov)) + after
        ref = left + after
        sources = {
            ("ds", "l"): left,
            ("ds", "r"): right if orientation == "+" else reverse_complement(right),
        }

        def segment(q):
            return dict(
                dataset_name="ds",
                contig_name=q,
                source_start=1,
                source_end=len(sources["ds", q]),
                length=len(sources["ds", q]),
                orientation="+" if q == "l" else orientation,
            )

        def hit(q, ql, a, b, st, t, tl, c, d, m, k, cg, mq=60):
            return "\t".join(map(str, (q, ql, a, b, st, t, tl, c, d, m, k, mq, "cg:Z:" + cg)))

        l, r = segment("l"), segment("r")
        n = len(ov)
        f = len(ref)
        rl = len(right)
        flip = orientation == "-"
        # Reference forward includes the extra left allele; right has a deletion.
        ops = f"8000M{indel}D{rl - 8000}M" if indel else f"{rl}M"
        refs = {
            "l": [
                paf_fields(
                    hit(
                        "l",
                        len(left),
                        0,
                        len(left),
                        "+",
                        "chr",
                        f,
                        0,
                        len(left),
                        len(left),
                        len(left),
                        f"{len(left)}M",
                    )
                )
            ],
            "r": [paf_fields(hit("r", rl, 0, rl, orientation, "chr", f, 3000, f, rl-sub, rl + indel, selected_cigar or ops))],
        }
        x, y = (rl - n, rl) if flip else (0, n)
        ops = [(8000 - overhang, "M")] + ([(indel, "I")] if indel else []) + [(n - 8000, "M")]
        if flip:
            ops.reverse()
        pair = hit(
            "l",
            len(left),
            3000,
            len(left) - overhang,
            orientation,
            "r",
            rl,
            x,
            y - overhang,
            n - sub - overhang,
            n + indel - overhang,
            "".join(f"{i}{op}" for i, op in ops),
            0,
        )
        rows = [pair]
        if distinct:
            sources['ds', 'other'] = sources['ds', 'r']
            if distinct == 'pair':
                rows.append(pair.replace('\tr\t', '\tother\t'))
            if distinct == 'reference':
                refs['other'] = [dict(refs['r'][0], q='other')]

        if competitor:
            rows.append(
                hit(
                    "l",
                    len(left),
                    3001,
                    len(left),
                    orientation,
                    "r",
                    rl,
                    x + 1,
                    y,
                    n - 1,
                    n - 1,
                    f"{n - 1}M",
                    0,
                )
            )
        incident, rivals = [], []
        if insertion is not None:
            pos, variant = insertion
            bases = list(ov + after)
            for i in substitutions:
                bases[i] = 'C' if bases[i] == 'A' else 'A'
            # Choose a base different from its predecessor so the off-by-one
            # control describes a different insertion column on the frozen donor.
            bases.insert(pos, 'C' if bases[pos-1] == 'A' else 'A')
            seq = ''.join(bases)
            for name in ('other', 'other2'):
                sources['ds', name] = reverse_complement(seq) if flip else seq
            for start, end in spans:
                stop = rl if 'ref' in split and end == n else end
                name = 'other2' if start == pos and variant == 'owner' else 'other'
                a, b = start + (start > pos), stop + (stop >= pos)
                if start == pos and variant == 'offset':
                    a, b = a-1, b-1
                ops = [(min(stop, pos)-start, 'M'), (int(start <= pos <= stop), 'I'),
                       (stop-max(start, pos), 'M')]
                cigar = ''.join(f'{k}{op}' for k, op in ops if k > 0)
                a, b = (len(seq)-b, len(seq)-a) if flip else (a, b)
                target, length = ('l', len(left)) if 'pair' in split else ('chr', f)
                row = paf_fields(hit(name, len(seq), a, b, orientation, target, length, 3000+start, 3000+stop,
                                     stop-start-sum(start <= i < stop for i in substitutions), b-a, cigar))
                if 'pair' in split:
                    incident.append((('ds', name), ('ds', 'l'), row))
                else:
                    rivals.append((('ds', name), row))
        elif split:
            # Same frozen sequences and orientation as the right endpoint. Split the
            # 25 kb overlap in half; the second reference piece also covers its flank.
            variant = list(right)
            for pos in substitutions:
                variant[pos] = 'C' if variant[pos] == 'A' else 'A'
            variant = ''.join(variant)
            sources['ds', 'other'] = reverse_complement(variant) if flip else variant
            if misjoin == 'weak_duplicate':
                sources['ds', 'other'] = 'A' * rl
            sources['ds', 'other2'] = sources['ds', 'r']
            for start, end in spans or ((0, 12500), (12500, n)):
                name = 'other2' if start and misjoin == 'source' else 'other'
                shift = int(bool(start and misjoin == 'offset'))
                def source_span(stop):
                    a, b = start-shift, stop-shift
                    return (rl-b, rl-a) if flip else (a, b)
                if 'pair' in split:
                    size = end-start
                    row = paf_fields(hit('l', len(left), 3000+start, 3000+end, orientation,
                                         name, rl, *source_span(end), size, size, f'{size}M'))
                    incident.append((('ds', 'l'), ('ds', name), row))
                if 'ref' in split:
                    stop = rl if end == n else end
                    size = stop-start
                    row = paf_fields(hit(name, rl, *source_span(stop), orientation, 'chr', f,
                                         3000+start, 3000+stop, size, size, f'{size}M'))
                    rivals.append((('ds', name), row))
            if misjoin in ('strand', 'discordant'):
                for records in (incident, rivals):
                    if records:
                        row = records[-1][-1]
                        if misjoin == 'strand':
                            row['strand'] = '-' if row['strand'] == '+' else '+'
                        else:
                            n = row['d'] - row['c']
                            row['ops'] = [(1, 'D'), (1, 'I'), (n-2, 'M'), (1, 'D'), (1, 'I')]
            if misjoin in ('conflicting_claims', 'branching'):
                for records in (incident, rivals):
                    for *keys, row in records.copy():
                        size = row['d'] - row['c']
                        alternatives = ([[(size, '=')], [(size, 'X')]] if misjoin == 'conflicting_claims' else
                                        [[(1, 'M'), (1, 'I'), (size-2, 'M'), (1, 'D')]])
                        records.extend((*keys, dict(row, ops=ops)) for ops in alternatives)
            if misjoin == 'weak_duplicate':
                incident *= 2
                rivals *= 2
        return verify_dovetail(
            l, r, pair_hits=rows, ref_hits=refs, sources=sources, reference={"chr": ref}, chromosome="chr",
            incident_hits=incident, rival_hits=rivals if split else None
        )

    def test_integer_indels_and_offset_or_overhang_veto(self):
        run = self.kernel
        self.assertIsNone(run(distinct='pair'))
        self.assertIsNone(run(distinct='reference'))
        self.assertIsNotNone(run(distinct='no_hit'))
        self.assertIsNotNone(run(indel=50))
        self.assertIsNone(run(indel=51))
        self.assertIsNotNone(run(sub=125))
        self.assertIsNone(run(sub=126))
        self.assertIsNotNone(run(orientation='-'))
        self.assertIsNone(run(overhang=True))
        self.assertIsNone(run(competitor=True))

    def test_split_collinear_rivals_veto_but_incompatible_halves_do_not(self):
        for strand in ('+', '-'):
            for split in (('pair',), ('ref',), ('pair','ref')):
                with self.subTest(strand=strand, split=split):
                    self.assertIsNone(self.kernel(orientation=strand, split=split))
                    for misjoin in ('offset', 'source', 'weak_duplicate'):
                        self.assertIsNotNone(self.kernel(orientation=strand, split=split, misjoin=misjoin))

    def test_selected_reference_claims_include_the_entire_outer_flank(self):
        from server.tools.lgz_core.q0_sources import Q0EvidenceError

        for strand in ('+', '-'):
            for route in ((), ('ref',)):
                args = dict(orientation=strand, split=route, sub=1, substitutions=range(50, 25000, 50))
                self.assertIsNotNone(self.kernel(selected_cigar='1X28199=', **args))
                for cigar in ('1M28197=1X1M', '28200X'):
                    with self.subTest(strand=strand, route=route, cigar=cigar), self.assertRaisesRegex(Q0EvidenceError, 'contradicts'):
                        self.kernel(selected_cigar=cigar, **args)

    def test_overlapping_rivals_share_only_agreeing_columns(self):
        for strand in ('+', '-'):
            for route in ('pair', 'ref'):
                for redundant in (1, 1000):
                    args = dict(orientation=strand, split=(route,), spans=((0, 12500+redundant), (12500, 25000)))
                    with self.subTest(strand=strand, route=route, redundant=redundant):
                        self.assertIsNone(self.kernel(**args))
                        self.assertIsNotNone(self.kernel(**args, substitutions=range(0, 25000, 50)))
                        for incompatible in ('source', 'strand', 'offset', 'discordant'):
                            with self.subTest(incompatible=incompatible):
                                self.assertIsNotNone(self.kernel(**args, misjoin=incompatible))

    def test_shared_insertion_at_target_contact_requires_same_source_column(self):
        for strand in ('+', '-'):
            for route in ('pair', 'ref'):
                for variant in ('shared', 'owner', 'offset'):
                    with self.subTest(strand=strand, route=route, variant=variant):
                        result = self.kernel(orientation=strand, split=(route,), spans=((0, 12500), (12500, 25000)),
                                             insertion=(12500, variant))
                        self.assertEqual(result is None, variant == 'shared')

    def test_nested_starts_of_one_weak_gapped_rival_are_not_branches(self):
        for strand in ('+', '-'):
            for route in ('pair', 'ref'):
                for extra in (0, 1):
                    spans = [(i, min(i+250+extra, 25000)) for i in range(0, 25000, 250)]
                    with self.subTest(strand=strand, route=route, overlap=extra):
                        self.assertIsNotNone(self.kernel(orientation=strand, split=(route,), spans=spans,
                                                         substitutions=range(0, 25000, 50), insertion=(12547, None)))

    def test_overlapping_chain_preserves_gapped_transcript_once(self):
        from server.tools.lgz_core.structural_support import _rival_chains
        owner = ('ds', 'rival')
        for strand in ('+', '-'):
            def row(a, b, ops):
                return owner, dict(q='rival', t='t', qn=100, tn=100, strand=strand,
                                   a=a if strand=='+' else 100-b, b=b if strand=='+' else 100-a,
                                   c=a, d=b, ops=ops)
            shared = [(3, 'M'), (2, 'I'), (2, 'D'), (5, 'M')]
            rows = [row(0,40, [(40,'M')]), row(35,75, [(33,'M'), *shared[1:]]),
                    row(65,100, [*shared, (25,'M')])]
            (_, chain), = _rival_chains(rows, 0, 100, {owner:'A'*100}, 'A'*100)
            self.assertEqual((chain['a'], chain['b'], chain['c'], chain['d']), (0, 100, 0, 100))
            self.assertEqual(chain['ops'], [(68,'M'), (2,'I'), (2,'D'), (30,'M')])

    def test_weak_prefix_does_not_hide_a_strong_internal_rival(self):
        for strand in ('+', '-'):
            for route in ('pair', 'ref'):
                for spans in (((0, 1000), (1000, 25000)), ((0, 1000), (1000, 13000), (13000, 25000)),
                              ((0, 25000),)):
                    with self.subTest(strand=strand, route=route, spans=spans):
                        self.assertIsNone(self.kernel(orientation=strand, split=(route,), spans=spans,
                                                      substitutions=range(0, 1000, 4)))

    def test_whole_and_split_weak_rival_remains_noncompetitive(self):
        whole, halves = ((0, 25000),), ((0, 12500), (12500, 25000))
        for strand in ('+', '-'):
            for route in ('pair', 'ref'):
                for spans in (whole, halves, whole + halves):
                    with self.subTest(strand=strand, route=route, spans=spans):
                        self.assertIsNotNone(self.kernel(orientation=strand, split=(route,), spans=spans,
                                                         substitutions=range(0, 25000, 50)))

    def test_equivalent_cigar_spellings_collapse_to_one_transcript(self):
        from server.tools.lgz_core.structural_support import _rival_chains, MAX_LOCUS_TRANSCRIPTS
        from server.tools.lgz_core.q0_sources import Q0EvidenceError

        owner = ('other', 'contig')
        size = 2 * (MAX_LOCUS_TRANSCRIPTS + 1)  # long but unambiguous after normalization
        rows = [(owner, dict(q='contig', t='left', qn=size, tn=size, strand='+',
                             a=i, b=i+2, c=i, d=i+2, ops=ops))
                for i in range(0, size, 2) for ops in ([(2, 'M')], [(1, '='), (1, 'X')])]
        args = 0, size, {owner: 'AC' * (size // 2)}, 'A' * size
        (_, rival), = _rival_chains(rows, *args)
        self.assertEqual(rival['ops'], [(size, 'M')])
        with self.assertRaisesRegex(Q0EvidenceError, 'contradicts'):
            list(_rival_chains(rows + [(owner, dict(rows[0][1], ops=[(2, '=')]))], *args))

    def test_contradictory_explicit_rival_claims_cannot_authorize_closure(self):
        from server.tools.lgz_core.q0_sources import Q0EvidenceError

        for strand in ('+', '-'):
            for route in ('pair', 'ref'):
                with self.subTest(strand=strand, route=route), self.assertRaisesRegex(Q0EvidenceError, 'contradicts'):
                    self.kernel(orientation=strand, split=(route,), spans=[(0, 25000)],
                                substitutions=range(0, 25000, 50), misjoin='conflicting_claims')

    def test_branching_locus_is_bounded_and_conservatively_vetoes(self):
        from time import perf_counter
        from unittest.mock import patch
        from server.tools.lgz_core import structural_support as support

        owner = ('ds', 'rival')
        rows = [(owner, dict(q='rival', t='left', qn=24000, tn=24000, strand='+',
                             a=i, b=i+2000, c=i, d=i+2000, ops=ops))
                for i in range(0, 24000, 2000)
                for ops in ([(2000, 'M')], [(1, 'M'), (1, 'I'), (1998, 'M'), (1, 'D')])]
        with patch.object(support, '_extend_rival_path', wraps=support._extend_rival_path) as expand:
            start = perf_counter()
            result = list(support._rival_chains(rows, 0, 24000, {owner: 'A'*24000}, 'C'*24000))
            elapsed = perf_counter() - start
        self.assertEqual(result, [(owner, None)])
        self.assertLessEqual(expand.call_count, support.MAX_LOCUS_TRANSCRIPTS)
        self.assertLess(elapsed, 0.05)
        cuts = [*range(0, 24000, 2000), 25000]
        for strand in ('+', '-'):
            for route in ('pair', 'ref'):
                with self.subTest(strand=strand, route=route):
                    self.assertIsNone(self.kernel(orientation=strand, split=(route,), spans=list(zip(cuts, cuts[1:])),
                                                  substitutions=range(0, 25000, 50), misjoin='branching'))

    def test_alternative_transcripts_are_scored_on_their_own_columns(self):
        from server.tools.lgz_core.common import reverse_complement
        from server.tools.lgz_core.structural_support import competing_placement

        # Every transcript has identical endpoints. Shifting the interior by a
        # base in either direction produces a weak rival, not an unknown one.
        reference = 'ACGT' * 3500
        selected, rival = ('ds', 'selected'), ('ds', 'rival')
        base = dict(q='selected', t='chr', qn=14000, tn=14000, a=0, b=14000, c=0, d=14000,
                    strand='+', ops=[(14000, 'M')])
        for strand in ('+', '-'):
            sources = {selected: reference, rival: reference if strand == '+' else reverse_complement(reference)}
            exact = dict(base, q='rival', strand=strand)
            weak = [(rival, dict(exact, ops=[(2000, 'M'), (1, op), (9999, 'M'), (1, other), (2000, 'M')]))
                    for op, other in [('I', 'D'), ('D', 'I')]]
            for left in (True, False):
                with self.subTest(strand=strand, left=left):
                    args = sources, reference, 2000, 12000, left, {selected}
                    self.assertFalse(competing_placement((selected, base), weak, *args))
                    self.assertTrue(competing_placement((selected, base), weak + [(rival, exact)], *args))


if __name__ == "__main__":
    unittest.main()
