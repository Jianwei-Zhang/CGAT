"""Shared structural anchor analysis and path edits used by Step1 and Step2."""

from __future__ import annotations

from bisect import bisect_right
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
import operator
from threading import Lock
from weakref import finalize

from .repair_common import *
from .structural_support import OverlapSupport, self_context_lines, equivalent_sequence_context, incident_sources


def _step2_alignment_features(
    gap_pos: int,
    left: dict[str, object],
    right: dict[str, object] | None,
) -> dict[str, object]:
    """Return the alignment feature vector used by LGZ's gap analyzer.

    MUMmer rows are already normalized to 1-based closed coordinates by
    :func:`parse_mummer_coords`.  Keeping this adapter on those rows avoids
    importing the standalone LGZ package (which would lose GPM provenance).
    """
    if right is None:
        return {
            "crossing_alignment": True,
            "query_overlap": False,
            "query_overlap_length": 0,
            "query_overlap_region": (0, 0),
            "ref_overlap": False,
            "ref_overlap_length": 0,
            "ref_overlap_region": (0, 0),
            "ref_overlap_ratio": 0.0,
            "direction_match": True,
            "ref_contig_match": True,
            "left_distance": 0,
            "right_distance": 0,
            "left_anchor_quality": int(left["query_aligned"]) * float(left["identity"]),
            "right_anchor_quality": 0.0,
            "left_anchor_length": int(left["query_aligned"]),
            "right_anchor_length": 0,
            "total_gap_size": 0,
            "ref_record": str(left["ref_record"]),
        }

    left_q_min, left_q_max = int(left["query_min"]), int(left["query_max"])
    right_q_min, right_q_max = int(right["query_min"]), int(right["query_max"])
    query_overlap_start = max(left_q_min, right_q_min)
    query_overlap_end = min(left_q_max, right_q_max)
    query_overlap = query_overlap_start <= query_overlap_end
    same_ref = str(left["ref_record"]) == str(right["ref_record"])
    ref_overlap_start = max(int(left["ref_min"]), int(right["ref_min"]))
    ref_overlap_end = min(int(left["ref_max"]), int(right["ref_max"]))
    ref_overlap = same_ref and ref_overlap_start <= ref_overlap_end
    ref_overlap_length = ref_overlap_end - ref_overlap_start + 1 if ref_overlap else 0
    min_anchor = min(
        int(left["ref_max"]) - int(left["ref_min"]) + 1,
        int(right["ref_max"]) - int(right["ref_min"]) + 1,
    )
    return {
        "crossing_alignment": False,
        "query_overlap": query_overlap,
        "query_overlap_length": query_overlap_length if query_overlap else 0,
        "query_overlap_region": (
            (query_overlap_start, query_overlap_end) if query_overlap else (0, 0)
        ),
        "ref_overlap": ref_overlap,
        "ref_overlap_length": ref_overlap_length,
        "ref_overlap_region": (
            (ref_overlap_start, ref_overlap_end) if ref_overlap else (0, 0)
        ),
        "ref_overlap_ratio": ref_overlap_length / min_anchor if ref_overlap and min_anchor else 0.0,
        "direction_match": left["orientation"] == right["orientation"],
        "ref_contig_match": same_ref,
        "left_distance": gap_pos - left_q_max,
        "right_distance": right_q_min - gap_pos,
        "left_anchor_quality": int(left["query_aligned"]) * float(left["identity"]),
        "right_anchor_quality": int(right["query_aligned"]) * float(right["identity"]),
        "left_anchor_length": int(left["query_aligned"]),
        "right_anchor_length": int(right["query_aligned"]),
        "total_gap_size": (gap_pos - left_q_max) + (right_q_min - gap_pos),
        "ref_record": str(left["ref_record"]),
    }



def _step2_classify_features(features: dict[str, object]) -> tuple[str, str, list[str], float]:
    """Classify one anchor pair using LGZ Type1--Type6 precedence."""
    if features.get("crossing_alignment"):
        return "type1", "crossing_alignment", ["crossing_alignment"], 0.0

    if features["ref_overlap"]:
        overlap = int(features["ref_overlap_length"])
        subtype = "small_ref_overlap" if overlap < 10_000 else (
            "medium_ref_overlap" if overlap < 50_000 else "large_ref_overlap"
        )
        return (
            "type5",
            subtype,
            [f"ref_overlap_{overlap}"],
            min(0.9 + overlap / 1_000_000.0, 0.99),
        )

    feature_names: list[str] = []
    if features["query_overlap"]:
        feature_names.append(f"query_overlap_{features['query_overlap_length']}")
    if not features["direction_match"]:
        feature_names.append("direction_conflict")
    if not features["ref_contig_match"]:
        feature_names.append("ref_contig_conflict")
    if int(features["left_distance"]) > 100_000:
        feature_names.append(f"large_left_gap_{features['left_distance']}")
    if int(features["right_distance"]) > 100_000:
        feature_names.append(f"large_right_gap_{features['right_distance']}")
    gap_size = int(features["total_gap_size"])
    feature_names.append(
        "small_gap" if gap_size < 1_000 else "medium_gap" if gap_size < 50_000 else "large_gap"
    )

    conflicts = sum(
        [
            not bool(features["direction_match"]),
            not bool(features["ref_contig_match"]),
            bool(features["query_overlap"]) and bool(features["ref_overlap"]),
        ]
    )
    if conflicts >= 2:
        error_type, subtype = "type6", "complex_conflict"
    elif not features["direction_match"]:
        error_type, subtype = "type2", "direction_conflict"
    elif not features["ref_contig_match"]:
        error_type, subtype = "type3", "simple_translocation"
    elif features["query_overlap"]:
        error_type, subtype = "type4", "query_overlap"
    else:
        error_type = "type1"
        subtype = "small_gap" if gap_size < 1_000 else (
            "medium_gap" if gap_size < 50_000 else "large_gap"
        )

    anchor_quality = float(features["left_anchor_quality"]) + float(features["right_anchor_quality"])
    quality_factor = min(anchor_quality / 1_000_000.0, 1.0)
    distance_factor = 1.0 if max(int(features["left_distance"]), int(features["right_distance"])) <= 10_000 else (
        0.9 if max(int(features["left_distance"]), int(features["right_distance"])) <= 100_000 else 0.5
    )
    base = {"type1": 0.55, "type2": 0.75, "type3": 0.70, "type4": 0.70, "type5": 0.85, "type6": 0.80}[error_type]
    confidence_score = min(1.0, 0.45 * base + 0.35 * quality_factor + 0.20 * distance_factor)
    if error_type in {"type2", "type3", "type5", "type6"}:
        confidence_score = max(confidence_score, 0.60)
    return error_type, subtype, sorted(set(feature_names)), confidence_score



def _step2_edit_scope_decision(
    error_type: str,
    features: dict[str, object],
    start: int,
    end: int,
) -> tuple[bool, str]:
    """A projected hull cannot localize erroneous DNA at any size.

    Retain the older ratio veto as a specific diagnostic, never permission.
    Exact source junctions have separate geometry and proof.
    """
    if features.get("crossing_alignment"):
        return False, "crossing_alignment_evidence_only"
    edit_length = max(1, end - start + 1)
    overlap_length = max(
        int(features.get("query_overlap_length", 0)),
        int(features.get("ref_overlap_length", 0)),
    )
    if (error_type in {"type4", "type5"} and edit_length > CORRECTION_LARGE_EDIT_BP
            and overlap_length > 0 and edit_length > overlap_length * CORRECTION_MAX_OVERLAP_EDIT_RATIO):
        return False, "automatic_edit_exceeds_overlap_evidence"
    return False, "no_independent_error_interval"



def _exact_suffix_prefix_by_left_trim(
    left_sequence: str,
    right_sequence: str,
    max_overlap: int,
    max_left_trim: int,
) -> list[int]:
    """Return exact terminal overlaps for every left trim in one O(n) scan."""
    maximum_trim = min(max_left_trim, max(0, len(left_sequence) - 1))
    results = [0] * (maximum_trim + 1)
    limit = min(max_overlap, len(left_sequence), len(right_sequence))
    if limit <= 0:
        return results
    pattern = right_sequence[:limit].upper()
    prefix = [0] * len(pattern)
    for index in range(1, len(pattern)):
        matched = prefix[index - 1]
        while matched and pattern[index] != pattern[matched]:
            matched = prefix[matched - 1]
        if pattern[index] == pattern[matched]:
            matched += 1
        prefix[index] = matched

    scan_start = max(0, len(left_sequence) - max_overlap - maximum_trim)
    boundaries = {
        len(left_sequence) - left_trim: left_trim
        for left_trim in range(maximum_trim + 1)
    }
    matched = 0
    for absolute_index, base in enumerate(
        left_sequence[scan_start:].upper(), start=scan_start
    ):
        while matched and base != pattern[matched]:
            matched = prefix[matched - 1]
        if base == pattern[matched]:
            matched += 1
        boundary = absolute_index + 1
        left_trim = boundaries.get(boundary)
        if left_trim is not None:
            results[left_trim] = matched
        if matched == len(pattern):
            matched = prefix[matched - 1]
    return results



def _longest_exact_suffix_prefix(
    left_sequence: str,
    right_sequence: str,
    max_overlap: int,
) -> int:
    """Return the longest exact left-suffix/right-prefix overlap in O(n)."""
    return _exact_suffix_prefix_by_left_trim(
        left_sequence, right_sequence, max_overlap, 0
    )[0]



def _adjacent_source_segments(
    path: list[dict[str, object]],
    gap: dict[str, object],
) -> tuple[dict[str, object], dict[str, object]] | None:
    """Resolve the exact source-gap-source triplet around one q gap."""
    gap_start0 = int(gap["start0"])
    gap_end0 = int(gap["end0"])
    cursor = 0
    left: dict[str, object] | None = None
    right: dict[str, object] | None = None
    exact_gap = False
    for segment in path:
        segment_end = cursor + int(segment["length"])
        if segment_end == gap_start0 and segment["segment_kind"] == "source":
            left = segment
        if (
            cursor == gap_start0
            and segment_end == gap_end0
            and segment["segment_kind"] == "gap"
        ):
            exact_gap = True
        if cursor == gap_end0 and segment["segment_kind"] == "source":
            right = segment
        cursor = segment_end
    if not exact_gap or left is None or right is None:
        return None
    if ((left["dataset_name"], left["contig_name"]) == (right["dataset_name"], right["contig_name"])
            and intervals_overlap(int(left["source_start"]), int(left["source_end"]), int(right["source_start"]), int(right["source_end"]))):
        return None
    return left, right



def _unique_outer_arms(arms, guide_arms, donor):
    """Two spaced shared 31-mers per arm, unique on the entire physical
    target in either orientation. Stream lazy donors without materializing them.
    """
    words = []
    for q, g in zip(arms, guide_arms):
        for start in (0, 1100):
            for offset in range(start, start + 850, 31):
                w = q[offset:offset+31]
                if len(set(w)) == 4 and g.count(w) == 1 and abs(g.index(w)-offset) <= 200:
                    words.append(w)
                    break
            else:
                return False
    words += [reverse_complement(w) for w in words]
    if len(set(words)) != 8:
        return False
    counts = [0]*8
    chunk = 1 << 20
    for a in range(0, len(donor), chunk):
        block = donor[a:a+chunk+30].upper()
        for i, w in enumerate(words):
            first = block.find(w)
            if first >= 0:
                if block.find(w, first+1) >= 0:
                    return False
                counts[i] += 1
        if any(counts[i]+counts[i+4] > 1 for i in range(4)):
            return False
    return all(counts[i]+counts[i+4] == 1 for i in range(4))


def _guide_witness(ql, qr, donor, start, stop, strand):
    from .splice import extra_copy, homologous, overlap_spans, repetitive
    if start < 2000 or len(donor)-stop < 2000:
        return None
    z = donor[start:stop].upper()
    before, after = donor[max(0,start-2200):start].upper(), donor[stop:stop+2200].upper()
    if strand == '-':
        z = reverse_complement(z)
        before, after = reverse_complement(after), reverse_complement(before)
    if repetitive(z):
        return None
    spans = overlap_spans(ql, qr, z)
    if not spans:
        return None
    l, r = spans
    if len(ql)-l < 2000 or len(qr)-r < 2000:
        return None
    x, y = ql[-l:], qr[:r]
    arms = ql[-l-2000:-l], qr[r:r+2000]
    if (any(repetitive(w) for w in (*arms, before[-2000:], after[:2000], x, y, arms[0]+x, y+arms[1]))
            or not homologous(arms[0][::-1], before[::-1]) or not homologous(arms[1], after)
            or not _unique_outer_arms(arms, (before[-2000:], after[:2000]), donor)):
        return None
    # Check local near-copies too; single-copy exact words alone cannot
    # distinguish a diverged tandem duplication. Discount only the two Q
    # copies and the one oriented guide interval.
    lo = max(0, start-2*len(z)-50000)
    window = donor[lo:stop+2*len(z)+50000].upper()
    origin = start-lo
    if strand == '-':
        origin = len(window)-(stop-lo)
        window = reverse_complement(window)
    for seq, pos, n in ((ql, len(ql)-l, l), (qr, 0, r), (window, origin, len(z))):
        for word, expected in ((arms[0], pos-2000), (arms[1], pos+n), (z, pos)):
            if extra_copy(word, seq, (expected,)):
                return None
    return spans, z, x, y


def _sparse_guide_variants(z, copy):
    """Only isolated SNPs or short indels with an exact resynchronizing
    suffix. This is an extra allele gate *after* the three gapped alignments.
    The coordinate of each difference is on the candidate guide.
    """
    edits = []
    if z == copy:
        return edits
    i = j = 0
    while i < len(z) and j < len(copy):
        if z[i] == copy[j]:
            i += 1
            j += 1
            continue
        if (min(i, j) < 20 or z[i-20:i] != copy[j-20:j] or
                min(len(z)-i, len(copy)-j) < 20 or len(edits) >= min(300, max(32, len(z)//1000))):
            return None
        if len(z)-i >= 21 and z[i+1:i+21] == copy[j+1:j+21]:
            edits.append((i, 1, True))
            i, j = i+1, j+1
            continue
        # Refuse uncertain or clustered edits; never align through an SV.
        # Expand resync window up to 200 bp so short microsatellite indels
        # (e.g. a 6 bp CTTC unit difference) resolve uniquely past the repeat.
        shifts = [(a,b) for n in range(1,51) for a,b in ((0,n),(n,0))
                  if len(z)-i-a >= 20 and z[i+a:i+a+20] == copy[j+b:j+b+20]]
        if len(shifts) > 1:
            long_shifts = [(a,b) for a,b in shifts
                           if (sync := min(200, len(z)-i-a, len(copy)-j-b)) >= 40
                           and z[i+a:i+a+sync] == copy[j+b:j+b+sync]]
            if len(long_shifts) == 1:
                shifts = long_shifts
        if len(shifts) != 1:
            return None
        a,b = shifts[0]
        edits.append((i, a, False))
        i, j = i+a, j+b
    return edits if i == len(z) and j == len(copy) else None


def _tip_indel(z, copy):
    # At a broken end there cannot be 20 bases beyond the edit. Only allow
    # a single tiny gap when the other Q copy matches the entire guide.
    short, long = sorted((z, copy), key=len)
    n = len(long) - len(short)
    return 1 <= n <= 6 and any(long[:i] + long[i+n:] == short for i in range(10))


def guided_overlap_proofs(gap, path, working, lefts, rights, donors, members, diagnostics, assignment=None):
    """Re-nominate signed guide intersections on the live axis, independent
    of Correction's type1/type5 classification. Never use a historical hull
    as a cut. Both endpoints must have actual flush paired CIGARs here.
    """
    from .stage_alignment import REANCHOR_POLICY, refill_anchor_interval, guide_anchor
    from .flank_pairs import PairIndex
    adjacent = _adjacent_source_segments(path, gap)
    if not adjacent:
        return {}
    incident = {s['dataset_name'] for s in adjacent}
    live = {(s['dataset_name'], s['contig_name']) for s in path if s['segment_kind'] == 'source'}

    def strong(h):
        return guide_anchor(h) and members[h['target']]['dataset_name'] not in incident

    index = PairIndex([h for h in rights if strong(h)], 0)
    witnesses = {}
    seq = working[gap['chr']]
    a, b = gap['start0'], gap['end0']
    for left in lefts:
        if not strong(left):
            continue
        for _, right in index.possible(left, overlap=REANCHOR_POLICY['guide_max_bp']):
            target, strand = left['target'], left['strand']
            m = members[target]
            if (m['dataset_name'], m['contig_name']) in live:
                continue
            lower, upper = (left, right) if strand == '+' else (right, left)
            start, stop = upper['tstart'], lower['tend']
            k = stop-start
            if k < REANCHOR_POLICY['guide_min_bp']:
                continue
            key = target, strand, start, stop
            if key not in witnesses:
                if len(witnesses) >= 32:
                    diagnostics['guide_saturated'] = True
                    return {}
                if assignment:
                    probe = dict(chr=gap['chr'], source_dataset=m['dataset_name'], source_contig=m['contig_name'],
                                 anchor_source_interval=refill_anchor_interval(m, left, right, True))
                    if assignment.check(probe, 'guide', preliminary=True):
                        continue
                radius = 2*k+50000
                ql = seq[max(a-int(adjacent[0]['length']), a-radius):a].upper()
                qr = seq[b:b+min(int(adjacent[1]['length']), radius)].upper()
                witnesses[key] = _guide_witness(ql, qr, donors[target], start, stop, strand)
    diagnostics['guide_intersections'] = len(witnesses)
    valid = {key: w for key, w in witnesses.items() if w}
    diagnostics['guide_continuous_unique'] = len(valid)
    if not valid:
        return {}
    # Choose an observed pair, never a synthetic cut between two witnesses.
    groups = defaultdict(list)
    for (target, *_), (pair, z, x, y) in valid.items():
        groups[pair].append((members[target]['dataset_name'], (z == x) + (z == y)))
    if any(max(axis)-min(axis) > 20 for axis in zip(*groups)):
        return {}

    def rank(pair):
        votes = groups[pair]
        distance = sum(abs(pair[0]-p[0]) + abs(pair[1]-p[1]) for p, *_ in valid.values())
        return (-len(votes), -len({ds for ds, _ in votes}), distance,
                -sum(exact for _, exact in votes), pair)

    spans = min(groups, key=rank)
    # No private guide allele: at each discrepancy a local word must be
    # carried by the other Q copy. SNP votes are by dataset, not PAF line.
    result = {}
    for key, (pair, z, x, y) in valid.items():
        if pair != spans:
            continue
        changes = [_sparse_guide_variants(z, q) for q in (x, y)]
        if None in changes:
            if not ((z == y and _tip_indel(z[::-1], x[::-1])) or (z == x and _tip_indel(z, y))):
                continue
            changes = [[], []]
        edits = [(i, n, snp, other, source['dataset_name'])
                 for group, other, source in zip(changes, (y, x), reversed(adjacent))
                 for i, n, snp in group]
        votes = []
        for i, n, snp, other, agreeing_ds in edits:
            allele = z[i-20:i+n+20]
            if other.count(allele) != 1:
                if snp or not any(
                        i >= pad and i + n + pad <= len(z) and other.count(z[i-pad:i+n+pad]) == 1
                        for pad in (60, 120)):
                    break
            if not snp:
                continue
            # A third base in the same context is dissent too, not an abstention.
            rivals = [allele[:20] + base + allele[21:] for base in 'ACGT' if base != z[i]]
            support, dissent = {agreeing_ds}, set()
            for (t, *_), (_, witness, _, _) in valid.items():
                ds = members[t]['dataset_name']
                if witness.count(allele) == 1:
                    support.add(ds)
                if any(word in witness for word in rivals):
                    dissent.add(ds)
            if len(support) < 2 or dissent:
                break
            votes.append([i, z[i], sorted(support)])
        else:
            retained = 'left' if z == x else 'right' if z == y else 'guide'
            result[key] = dict(schema='guide_three_way_v1', copy_spans=list(spans),
                               retained_copy=retained, snp_votes=votes,
                               guide_sha256=sha256_ascii(z))
    diagnostics['guide_allele_supported'] = len(result)
    return result


def promote_direct_source_overlap_merges(
    gaps, candidates, input_paths, sources, *, support=None,
    min_overlap=PRIMARY_OVERLAP_MIN_BP, max_overlap=PRIMARY_OVERLAP_MAX_BP,
    max_left_trim=PRIMARY_OVERLAP_MAX_LEFT_TRIM,
):
    """Merge exact terminal overlaps only with source-aware junction evidence.

    Dataset order is irrelevant. A nonflush match cannot erase a left tail;
    repetition, incompatible ref loci or an unsupported bridge cannot be
    converted back into a generic Type5 deletion by this same candidate.
    """
    support = support or OverlapSupport(sources)
    gaps_by_key = {(str(row["chr"]), str(row["object_id"])): row for row in gaps}
    geometry = {}
    for candidate in candidates:
        if candidate.get("outcome") != "candidate" or candidate.get("error_type") != "type5":
            continue
        key = (str(candidate["chr"]), str(candidate["object_id"]))
        gap = gaps_by_key[key]
        if key not in geometry:
            adjacent = _adjacent_source_segments(input_paths[key[0]], gap)
            geometry[key] = None
            if adjacent is not None:
                left, right = adjacent
                left_sequence = path_sequence(slice_path([left], max(0, int(left["length"]) - max_overlap - max_left_trim), int(left["length"])), sources)
                right_sequence = path_sequence(slice_path([right], 0, min(int(right["length"]), max_overlap)), sources)
                lengths = _exact_suffix_prefix_by_left_trim(left_sequence, right_sequence, max_overlap,
                                                            min(max_left_trim, max(0, int(left["length"]) - 1)))
                geometry[key] = (left, right, lengths)
        if geometry[key] is None:
            candidate["source_overlap_support"] = {"status": "rejected", "reason": "missing_source_triplet"}
            continue
        left, right, lengths = geometry[key]
        overlap = lengths[0]
        if overlap < min_overlap:
            reason = ("nonflush_overlap_would_discard_left_tail" if any(length >= min_overlap for length in lengths[1:])
                      else "missing_exact_terminal_overlap")
            proof = {"status": "rejected", "reason": reason}
        elif overlap >= int(left["length"]) or overlap >= int(right["length"]):
            proof = {"status": "rejected", "reason": "overlap_consumes_a_source_component"}
        elif not independent_flush_pair(candidate):
            proof = {"status": "rejected", "reason": "missing_flush_anchor_pair"}
        else:
            proof = support.prove(left, right, overlap, candidate)
        candidate["source_overlap_support"] = proof
        if proof["status"] != "supported":
            reason = "source_overlap_not_proven:" + proof["reason"]
            candidate.update(outcome="rejected", eligible=False, validation_passed=False, reason=reason, repair_reason=reason)
            continue
        features = sorted(set([*candidate.get("error_features", []), f"direct_source_overlap_{overlap}",
                               f"junction_policy_{PRIMARY_OVERLAP_POLICY}", "left_trim_0", f"right_trim_{overlap}"]))
        candidate.update(
            input_start=int(gap["start0"]) + 1, input_end=int(gap["end0"]) + overlap,
            trim_left=0, trim_right=overlap, fill_length=0,
            target_start=int(gap["start0"]) + 1, target_end=int(gap["end0"]),
            eligible=True, validation_passed=True, source_consumable=False, gap_in_error_region=True,
            repair_reason="direct_source_overlap_keep_left_trim_right",
            reason="direct_source_overlap_keep_left_trim_right", classification_reason="direct_source_overlap_keep_left_trim_right",
            error_features=features, error_features_json=canonical_json(features), direct_source_overlap=True,
            direct_overlap_bp=overlap, junction_policy=PRIMARY_OVERLAP_POLICY,
            # Retain legacy record keys for event readers; never use them as
            # an eligibility restriction or a first-dataset preference.
            primary_left_dataset=left["dataset_name"], primary_left_contig=left["contig_name"], primary_left_orientation=left["orientation"],
            primary_right_dataset=right["dataset_name"], primary_right_contig=right["contig_name"], primary_right_orientation=right["orientation"],
        )
    _finalize_structural(candidates)


def promote_direct_primary_overlap_merges(gaps, candidates, input_paths, sources, primary_dataset, **kwargs):
    """Historical import signature forwarding to the same source-aware policy."""
    return promote_direct_source_overlap_merges(gaps, candidates, input_paths, sources, **kwargs)



def _step2_project_ref_interval(row: dict[str, object], ref_start: int, ref_end: int) -> tuple[int, int]:
    ref_min, ref_max = int(row["ref_min"]), int(row["ref_max"])
    query_min, query_max = int(row["query_min"]), int(row["query_max"])
    ref_span = max(1, ref_max - ref_min)
    query_span = max(1, query_max - query_min)
    if row["orientation"] == "+":
        start = query_min + int((ref_start - ref_min) * query_span / ref_span)
        end = query_min + int((ref_end - ref_min) * query_span / ref_span)
    else:
        start = query_max - int((ref_end - ref_min) * query_span / ref_span)
        end = query_max - int((ref_start - ref_min) * query_span / ref_span)
    return min(start, end), max(start, end)



def _step2_replace_region(
    gap_pos: int,
    gap_end: int,
    left: dict[str, object],
    right: dict[str, object] | None,
    error_type: str,
) -> tuple[int, int, str]:
    if right is None:
        fail("crossing observation has no replacement region")
    if error_type in {"type1", "type6"}:
        return int(left["query_max"]) + 1, int(right["query_min"]) - 1, (
            "complex_conflict" if error_type == "type6" else "simple_gap"
        )
    if error_type == "type2":
        reverse_anchor = left if left["orientation"] == "-" else right
        return int(reverse_anchor["query_min"]), int(reverse_anchor["query_max"]), "direction_conflict"
    if error_type in {"type3", "type4"}:
        shorter = left if int(left["query_aligned"]) <= int(right["query_aligned"]) else right
        return int(shorter["query_min"]), int(shorter["query_max"]), (
            "reference_contig_conflict" if error_type == "type3" else "reference_overlap"
        )
    if error_type == "type5":
        overlap_start = max(int(left["ref_min"]), int(right["ref_min"]))
        overlap_end = min(int(left["ref_max"]), int(right["ref_max"]))
        overlap_row = right
        query_start, query_end = _step2_project_ref_interval(overlap_row, overlap_start, overlap_end)
        if overlap_row["orientation"] == "+":
            return query_start, query_end + CORRECTION_MARGIN, "reference_overlap_with_margin"
        return query_start, query_end + CORRECTION_MARGIN, "reference_overlap_with_margin"
    return gap_pos, gap_end, "unclassified_structural_error"



def _step2_repair_decision(
    error_type: str,
    confidence_score: float,
    left: dict[str, object],
    right: dict[str, object] | None,
    start: int,
    end: int,
    repair_mode: str,
) -> tuple[bool, str]:
    if repair_mode not in REPAIR_MODES:
        fail(f"unsupported Step2 repair mode: {repair_mode}")
    if right is None:
        return False, "crossing_alignment_evidence_only"
    anchor_distance = int(right["query_min"]) - int(left["query_max"])
    large_distance = anchor_distance > CORRECTION_SEARCH_RANGE
    if not large_distance and confidence_score >= 0.40:
        return True, "conservative_conditions_met"
    if repair_mode == "aggressive":
        anchor_length = int(left["query_aligned"]) + int(right["query_aligned"])
        replacement_length = max(1, end - start + 1)
        if anchor_length > replacement_length:
            return True, "aggressive_sufficient_anchors"
    return False, "repair_mode_conditions_not_met"



def _step2_anchor_pairs(
    gap_pos: int,
    chromosome_alignments: list[dict[str, object]],
    coordinate_index: AlignmentCoordinateIndex | None = None,
) -> list[tuple[dict[str, object], dict[str, object]]]:
    lefts: list[dict[str, object]] = []
    rights: list[dict[str, object]] = []
    for window in range(100_000, CORRECTION_SEARCH_RANGE + 100_000, 100_000):
        if coordinate_index is not None:
            lefts, rights = coordinate_index.anchors(gap_pos, window)
        else:
            lefts = [
                row
                for row in chromosome_alignments
                if int(row["query_max"]) < gap_pos
                and (
                    abs(int(row["query_min"]) - gap_pos) <= window
                    or abs(int(row["query_max"]) - gap_pos) <= window
                )
            ]
            rights = [
                row
                for row in chromosome_alignments
                if int(row["query_min"]) > gap_pos
                and (
                    abs(int(row["query_min"]) - gap_pos) <= window
                    or abs(int(row["query_max"]) - gap_pos) <= window
                )
            ]
        if lefts and rights:
            break
    if not lefts or not rights:
        return []
    pairs: list[tuple[dict[str, object], dict[str, object]]] = []
    grouped_left: dict[str, list[dict[str, object]]] = defaultdict(list)
    grouped_right: dict[str, list[dict[str, object]]] = defaultdict(list)
    for row in lefts:
        grouped_left[str(row["ref_record"])].append(row)
    for row in rights:
        grouped_right[str(row["ref_record"])].append(row)
    # Dict insertion order follows the merged coords stream, matching the
    # upstream analyzer's first-supporting-record boundary choice.
    for ref_record in grouped_left:
        if ref_record not in grouped_right:
            continue
        left = max(grouped_left[ref_record], key=lambda row: int(row["query_max"]))
        right = min(grouped_right[ref_record], key=lambda row: int(row["query_min"]))
        pairs.append((left, right))
    return pairs



def clipped_window_anchor(row):
    return row.get('synthetic_edge_left', False) or row.get('synthetic_edge_right', False)


def reject_window_cuts(candidates):
    """Check the final edit, including type5 margin, gap inclusion and promoted overlap."""
    for candidate in candidates:
        bounds = candidate.get('_gap_window')
        if not bounds or candidate.get('reason', '').startswith('source_overlap_not_proven:'):
            continue
        start, end, length = bounds
        if ((start > 1 and candidate['input_start'] <= start) or
                (end < length and candidate['input_end'] >= end)):
            reason = 'structural_cut_at_window_edge'
            features = sorted(set([*candidate['error_features'], reason]))
            candidate.update(outcome='rejected', eligible=False, reason=reason, repair_reason=reason,
                             error_features=features, error_features_json=canonical_json(features))


def _finalize_structural(candidates):
    reject_window_cuts(candidates)
    for row in candidates:
        if row.get("outcome") == "candidate" and not proven_structural_edit(row):
            detail = row.get("source_overlap_support", {}).get("reason", "missing_exact_junction_proof")
            reason = "source_overlap_not_proven:" + detail
            row.update(outcome="rejected", reason=reason, repair_reason=reason)
        if row.get("outcome") != "candidate":
            row.update(eligible=False, validation_passed=False, gap_in_error_region=False)


def build_correction_candidates(
    gaps: list[dict[str, object]],
    alignments: list[dict[str, object]],
    members_by_record: dict[str, dict[str, str]],
    repair_mode: str = DEFAULT_REPAIR_MODE,
    *,
    structural_target: str = "ordinary_donor",
    use_index: bool = False,
    input_paths=None,
    sources=None,
    input_records=None, defer_window_cuts=False, assignment_policy=None,
) -> list[dict[str, object]]:
    """Build Server-native Type1--Type6 CorrectRefill candidates.

    The standalone LGZ analyzer operates on implicit files.  This adapter uses
    the already parsed, hash-bound MUMmer rows so source cards and donor-set
    coordinates remain owned by GPM.
    """
    if repair_mode not in REPAIR_MODES:
        fail(f"unsupported Step2 repair mode: {repair_mode}")
    self_lines = self_context_lines(alignments, input_paths, members_by_record, identity_only=False) if input_paths is not None else set()
    incident = incident_sources(input_paths, gaps) if input_paths is not None else {}
    context_cache = {}
    by_chr: dict[str, list[dict[str, object]]] = defaultdict(list)
    for alignment in alignments:
        by_chr[str(alignment["chr"])].append(alignment)
    coordinate_indexes = {chromosome: AlignmentCoordinateIndex(rows) for chromosome, rows in by_chr.items()} if use_index else {}
    legal_by_chr = by_chr
    legal_indexes = coordinate_indexes
    forbidden = set()
    row_tiers = {}
    tier_indexes = {}
    if assignment_policy and structural_target == "ordinary_donor":
        legal_by_chr = defaultdict(list)
        eligibility = {}
        for chrom, rows in by_chr.items():
            for row in rows:
                member = members_by_record[row["ref_record"]]
                key = chrom, member["dataset_name"], member["contig_name"]
                if key not in eligibility:
                    probe = dict(chr=chrom, source_dataset=key[1], source_contig=key[2])
                    rejected = assignment_policy.check(probe, "guide", preliminary=True)
                    # donor_locus_policy_v2 returns a *deferred* decision for a
                    # mixed/split-arm contig: this contig-level cache neither
                    # allows nor rejects it; the final interval-level check does.
                    eligibility[key] = None if rejected else probe.get("assignment_decision", {}).get("tier", 0)
                if eligibility[key] is not None:
                    legal_by_chr[chrom].append(row)
                    row_tiers[id(row)] = eligibility[key]
                else:
                    forbidden.add(id(row))
        legal_indexes={chrom:AlignmentCoordinateIndex(rows) for chrom,rows in legal_by_chr.items()} if use_index else {}
    candidates: list[dict[str, object]] = []
    for gap in gaps:
        chromosome = str(gap["chr"])
        gap_pos = (int(gap["start0"]) + int(gap["end0"]) + 1) // 2
        chromosome_alignments = by_chr.get(chromosome, [])
        coordinate_index = coordinate_indexes.get(chromosome)
        crossing = coordinate_index.crossing(gap_pos) if coordinate_index is not None else [
            row for row in chromosome_alignments
            if int(row["query_min"]) <= gap_pos <= int(row["query_max"])
        ]
        prototypes: list[tuple[dict[str, object], dict[str, object] | None]] = []
        if crossing:
            prototypes.extend((row, None) for row in sorted(
                crossing, key=lambda row: (-float(row["identity"]), -int(row["query_aligned"]), int(row["line_number"]))))
        # Observations never take precedence over independent paired guides.
        prototypes.extend(_step2_anchor_pairs(gap_pos, legal_by_chr.get(chromosome, []), legal_indexes.get(chromosome)))
        if forbidden:
            prototypes.extend((l, r) for l, r in _step2_anchor_pairs(gap_pos, chromosome_alignments, coordinate_index)
                              if id(l) in forbidden or id(r) in forbidden)
        if row_tiers and crossing:
            # A lower-tier crossing cannot hide higher-tier paired flanks.
            crossing_tier = min((row_tiers[id(row)] for row in crossing if id(row) in row_tiers), default=0)
            for tier in range(crossing_tier):
                cache_key = chromosome, tier
                if cache_key not in tier_indexes:
                    subset = [row for row in legal_by_chr[chromosome] if row_tiers[id(row)] == tier]
                    tier_indexes[cache_key] = (
                        subset,
                        AlignmentCoordinateIndex(subset) if use_index and subset else None,
                    )
                subset, index = tier_indexes[cache_key]
                prototypes.extend(_step2_anchor_pairs(gap_pos,subset,index))
        for left, right in prototypes:
            features = _step2_alignment_features(gap_pos, left, right)
            error_type, subtype, feature_names, confidence_score = _step2_classify_features(features)
            s, e = int(gap["start0"]), int(gap["end0"])
            query_length = int(left["query_length"])
            guide_lines = [int(left["line_number"])]
            audit = {"alignment_lines": guide_lines, "applied_margin_bp": 0,
                     "query_hull": [int(left["query_min"]), int(left["query_max"])],
                     "guide_hull": [int(left["ref_min"]), int(left["ref_max"])]}
            if right is None:
                start, end, reason = s + 1, e, "crossing_alignment_evidence_only"
            else:
                guide_lines.append(int(right["line_number"]))
                start, end, reason = _step2_replace_region(gap_pos, e, left, right, error_type)
                # Projection is historical diagnostic geometry, NOT a cut.
                audit.update(projected_query_span=[start, end],
                             query_hull=[int(left["query_min"]), int(right["query_max"])],
                             guide_hull=[min(int(left["ref_min"]), int(right["ref_min"])),
                                         max(int(left["ref_max"]), int(right["ref_max"]))])
                start, end = max(1, min(start, s + 1)), min(query_length, max(end, e))
                a, b = int(left["ref_min"]), int(left["ref_max"])
                c, d = int(right["ref_min"]), int(right["ref_max"])
                if left["orientation"] == "-":
                    a, b, c, d = -b, -a, -d, -c
                audit.update(dL=s - int(left["query_max"]), dR=int(right["query_min"]) - (e + 1),
                             guide_end_overlap=bool(features["ref_contig_match"] and features["direction_match"]
                                                    and a < c <= b < d),
                             oriented_guide_intervals=[[a, b], [c, d]])
            eligible, repair_reason = _step2_repair_decision(
                error_type, confidence_score, left, right, start, end, repair_mode
            )
            _, audit["projection_rejection"] = _step2_edit_scope_decision(error_type, features, start, end)
            if right is not None:
                if not features["ref_contig_match"] or not features["direction_match"]:
                    eligible, repair_reason = False, "anchor_pair_source_or_orientation_conflict"
                elif error_type != "type5":
                    eligible, repair_reason = False, audit["projection_rejection"]
                elif audit["dL"] or audit["dR"]:
                    eligible, repair_reason = False, "nonflush_query_anchors"
                elif not audit["guide_end_overlap"]:
                    eligible, repair_reason = False, "not_guide_suffix_prefix_overlap"
            member = members_by_record[str(left["ref_record"])]
            guide = (member["dataset_name"], member["contig_name"])
            left_source, right_source = incident.get(gap["object_id"], (None, None))
            audit.update(self_left=guide == left_source, self_right=guide == right_source)
            self_only = (audit["self_left"] or audit["self_right"] or
                         any((chromosome, line) in self_lines for line in guide_lines))
            if self_only:
                eligible = False
                repair_reason = "self_context_is_not_independent_structural_evidence"
                feature_names = [*feature_names, "self_context_only"]
            ref_start = int(left["ref_min"])
            ref_end = int(left["ref_max"])
            if right is not None and str(left["ref_record"]) == str(right["ref_record"]):
                ref_start = min(ref_start, int(right["ref_min"]))
                ref_end = max(ref_end, int(right["ref_max"]))
            source_start, source_end = member_source_interval(member, ref_start, ref_end)
            equivalent = None
            if not self_only and sources is not None and input_records is not None:
                equivalent = equivalent_sequence_context(left, right, member, source_start, source_end,
                                                          input_records, sources, context_cache)
                if equivalent:
                    eligible = False
                    repair_reason = "guide_confirms_existing_sequence_context"
                    feature_names = [*feature_names, "equivalent_sequence_context"]
            if id(left) in forbidden or id(right) in forbidden:
                eligible, repair_reason = False, "forbidden_structural_guide"
            if right is None and clipped_window_anchor(left):
                eligible, repair_reason = False, 'crossing_cut_at_window_edge'
                feature_names = [*feature_names, repair_reason]
            payload = {
                "stage": "step2",
                "alignment_lines": guide_lines,
                "object_id": gap["object_id"],
                "action": "replace" if error_type in {"type1", "type3"} else (
                    "delete" if error_type in {"type4", "type5"} else "correct_boundary"
                ),
                "member_id": member["member_id"],
                "source_start": source_start,
                "source_end": source_end,
                "input_start": start,
                "input_end": end,
                "error_type": error_type,
                "error_subtype": subtype,
                "orientation": left["orientation"],
                "repair_mode": repair_mode,
            }
            action = str(payload["action"])
            candidates.append(
                {
                    "candidate_id": stable_id("step2-correction", payload, 24),
                    "stage": "step2",
                    "chr": chromosome,
                    "object_id": gap["object_id"],
                    "action": action,
                    "member_id": member["member_id"],
                    "ref_record": left["ref_record"],
                    "source_dataset": member["dataset_name"],
                    "source_contig": member["contig_name"],
                    "source_start": source_start,
                    "source_end": source_end,
                    "orientation": left["orientation"],
                    "target_start": int(gap["start0"]) + 1,
                    "target_end": int(gap["end0"]),
                    "input_start": start,
                    "input_end": end,
                    "trim_left": int(gap["start0"]) - (start - 1),
                    "trim_right": end - int(gap["end0"]),
                    "fill_length": 0,
                    "identity": (
                        float(left["identity"])
                        if right is None
                        else (float(left["identity"]) + float(right["identity"])) / 2
                    ),
                    "aligned_length": int(left["query_aligned"])
                    + (0 if right is None else int(right["query_aligned"])),
                    "mapq": 0,
                    "left_line": left["line_number"],
                    "right_line": "" if right is None else right["line_number"],
                    "validation_passed": False,
                    "outcome": "candidate" if eligible else "rejected",
                    "reason": reason if eligible else repair_reason,
                    "classification_reason": reason,
                    "error_type": error_type,
                    "error_subtype": subtype,
                    "error_features": feature_names,
                    "error_features_json": canonical_json(feature_names),
                    "confidence": "high" if confidence_score >= 0.70 else "medium" if confidence_score >= 0.40 else "low",
                    "confidence_score": confidence_score,
                    "gap_in_error_region": False,
                    "repair_mode": repair_mode,
                    "repair_reason": repair_reason,
                    # A pending pair may enter proof, never arbitration as-is.
                    "eligible": False,
                    "structural_target": structural_target,
                    "source_structural_support": {**audit, "self_context_only": self_only,
                        "equivalent_sequence_context": equivalent},
                    # The guide is never a donor.
                    "source_consumable": False,
                    "event_id": "",
                    "final_path_segment_id": "",
                }
            )
            if right is not None:
                for row in (left, right):
                    if (row.get('raw_query_kind') == 'gap_windows' and
                            row['window_start'] <= gap_pos <= row['window_end']):
                        candidates[-1]['_gap_window'] = (row['window_start'], row['window_end'], query_length)
                        break
    if not defer_window_cuts:
        _finalize_structural(candidates)
    unique = {}
    for candidate in candidates:
        unique.setdefault(candidate["candidate_id"], candidate)
    return list(unique.values())


def build_structural_pool(gaps, rows, members, repair_mode, *, use_index, input_paths, sources,
                          input_records, overlap_support, assignment_policy=None):
    """Same pre-arbitration pool for deciding Rule C and for the final edit."""
    promote = input_paths is not None and sources is not None
    pool = build_correction_candidates(
        gaps,
        rows,
        members,
        repair_mode,
        use_index=use_index,
        input_paths=input_paths,
        sources=sources,
        input_records=input_records,
        defer_window_cuts=promote,
        assignment_policy=assignment_policy,
    )
    if assignment_policy:
        assignment_policy.annotate(pool, 'guide')
    if promote:
        promote_direct_source_overlap_merges(gaps, pool, input_paths, sources, support=overlap_support)
    if assignment_policy:
        assignment_policy.annotate(pool, "guide")
    _finalize_structural(pool)
    return pool


def reject_ambiguous_reference_anchors(
    candidates: list[dict[str, object]],
    alignments: list[dict[str, object]],
    *,
    minimum_query_overlap_ratio: float = 0.50,
    minimum_span_ratio: float = 0.80,
    maximum_identity_drop: float = 0.01,
) -> None:
    """Reject structural edits whose selected reference anchor is non-unique.

    Upstream exposes all Type1--Type6 proposals, but a repeat-supported anchor
    must not authorize a destructive edit.  An anchor is ambiguous when a
    comparable alignment covers the same query interval on another reference
    record, or on a disjoint locus of the same record.
    """
    rows_by_chr_line = {
        (str(row["chr"]), int(row["line_number"])): row for row in alignments
    }
    rows_by_chr: dict[str, list[dict[str, object]]] = defaultdict(list)
    for row in alignments:
        rows_by_chr[str(row["chr"])].append(row)
    for candidate in candidates:
        if (
            candidate.get("outcome") != "candidate"
            or candidate.get("structural_target") != "reference"
        ):
            continue
        selected = [
            rows_by_chr_line.get((str(candidate["chr"]), int(line_number)))
            for line_number in (candidate.get("left_line"), candidate.get("right_line"))
            if str(line_number).strip()
        ]
        ambiguity: dict[str, object] | None = None
        for anchor in (row for row in selected if row is not None):
            anchor_start = int(anchor["query_min"])
            anchor_end = int(anchor["query_max"])
            anchor_span = max(1, anchor_end - anchor_start + 1)
            for alternative in rows_by_chr[str(candidate["chr"])]:
                if int(alternative["line_number"]) == int(anchor["line_number"]):
                    continue
                overlap = max(
                    0,
                    min(anchor_end, int(alternative["query_max"]))
                    - max(anchor_start, int(alternative["query_min"]))
                    + 1,
                )
                if overlap / anchor_span < minimum_query_overlap_ratio:
                    continue
                if int(alternative["query_aligned"]) < anchor_span * minimum_span_ratio:
                    continue
                if float(alternative["identity"]) < float(anchor["identity"]) - maximum_identity_drop:
                    continue
                different_record = str(alternative["ref_record"]) != str(anchor["ref_record"])
                disjoint_locus = not intervals_overlap(
                    int(anchor["ref_min"]),
                    int(anchor["ref_max"]),
                    int(alternative["ref_min"]),
                    int(alternative["ref_max"]),
                )
                if different_record or disjoint_locus:
                    ambiguity = alternative
                    break
            if ambiguity is not None:
                break
        if ambiguity is None:
            continue
        candidate["outcome"] = "rejected"
        candidate["eligible"] = False
        candidate["validation_passed"] = False
        candidate["reason"] = (
            "non_unique_reference_anchor:"
            f"{ambiguity['ref_record']}:{ambiguity['line_number']}"
        )
        candidate["repair_reason"] = candidate["reason"]
        features = sorted(
            set([*candidate.get("error_features", []), "non_unique_reference_anchor"])
        )
        candidate["error_features"] = features
        candidate["error_features_json"] = canonical_json(features)



def _covered_length(intervals: list[tuple[int, int]]) -> int:
    if not intervals:
        return 0
    total = 0
    current_start, current_end = sorted(intervals)[0]
    for start, end in sorted(intervals)[1:]:
        if start <= current_end + 1:
            current_end = max(current_end, end)
            continue
        total += current_end - current_start + 1
        current_start, current_end = start, end
    return total + current_end - current_start + 1



def build_dominated_terminal_component_candidates(
    gaps: list[dict[str, object]],
    alignments: list[dict[str, object]],
    reference_lengths: dict[str, int],
    input_records: dict[str, str],
    repair_mode: str = DEFAULT_REPAIR_MODE,
) -> list[dict[str, object]]:
    """Build safe component drops backed by a near-complete reference backbone.

    This handles the case where a terminal repeat-bearing prefix/suffix is
    attached to an independently near-complete chromosome component.  The
    ambiguous repeat is evidence that the small terminal component is not a
    trustworthy extension; it is never used as a boundary anchor into the
    full backbone.
    """
    rows_by_chr: dict[str, list[dict[str, object]]] = defaultdict(list)
    gaps_by_chr: dict[str, list[dict[str, object]]] = defaultdict(list)
    for row in alignments:
        if float(row["identity"]) >= 0.90 and int(row["query_aligned"]) >= MUMMER_MIN_ALIGNMENT:
            rows_by_chr[str(row["chr"])].append(row)
    for gap in gaps:
        gaps_by_chr[str(gap["chr"])].append(gap)

    candidates: list[dict[str, object]] = []
    for chromosome, chromosome_gaps in gaps_by_chr.items():
        reference_length = reference_lengths.get(chromosome)
        if not reference_length:
            continue
        ordered_gaps = sorted(chromosome_gaps, key=lambda row: int(row["start0"]))
        sequence_length = len(input_records[chromosome])
        components: list[tuple[int, int]] = []
        cursor = 0
        for gap in ordered_gaps:
            components.append((cursor, int(gap["start0"])))
            cursor = int(gap["end0"])
        components.append((cursor, sequence_length))

        def metrics(component: tuple[int, int]) -> dict[str, object]:
            start0, end0 = component
            component_length = max(1, end0 - start0)
            target_rows = []
            cross_rows = []
            query_intervals: list[tuple[int, int]] = []
            reference_intervals: list[tuple[int, int]] = []
            for row in rows_by_chr.get(chromosome, []):
                query_start = max(start0 + 1, int(row["query_min"]))
                query_end = min(end0, int(row["query_max"]))
                if query_end < query_start:
                    continue
                overlap = query_end - query_start + 1
                if overlap < MUMMER_MIN_ALIGNMENT:
                    continue
                if str(row["ref_record"]) == chromosome:
                    target_rows.append(row)
                    query_intervals.append((query_start, query_end))
                    reference_intervals.append((int(row["ref_min"]), int(row["ref_max"])))
                else:
                    cross_rows.append(row)
            best = max(
                target_rows,
                key=lambda row: (
                    int(row["query_aligned"]),
                    float(row["identity"]),
                    -int(row["line_number"]),
                ),
                default=None,
            )
            return {
                "length": component_length,
                "query_coverage": _covered_length(query_intervals) / component_length,
                "reference_coverage": _covered_length(reference_intervals) / reference_length,
                "target_rows": target_rows,
                "cross_rows": cross_rows,
                "best": best,
                "ref_min": min((int(row["ref_min"]) for row in target_rows), default=0),
                "ref_max": max((int(row["ref_max"]) for row in target_rows), default=0),
            }

        component_metrics = [metrics(component) for component in components]
        for gap_index, gap in enumerate(ordered_gaps):
            possibilities = []
            if gap_index == 0:
                possibilities.append(("left", components[0], component_metrics[0], component_metrics[1]))
            if gap_index == len(ordered_gaps) - 1:
                possibilities.append(
                    (
                        "right",
                        components[-1],
                        component_metrics[-1],
                        component_metrics[-2],
                    )
                )
            for side, dominated_component, dominated, backbone in possibilities:
                dominated_best = dominated["best"]
                backbone_best = backbone["best"]
                if dominated_best is None or backbone_best is None:
                    continue
                if (
                    int(backbone["length"]) < 0.70 * reference_length
                    or float(backbone["query_coverage"]) < 0.75
                    or float(backbone["reference_coverage"]) < 0.75
                    or int(dominated["length"]) > 0.25 * reference_length
                    or not dominated["cross_rows"]
                ):
                    continue
                containment_tolerance = max(100_000, int(0.01 * reference_length))
                if (
                    int(dominated["ref_min"]) < int(backbone["ref_min"]) - containment_tolerance
                    or int(dominated["ref_max"]) > int(backbone["ref_max"]) + containment_tolerance
                ):
                    continue
                if side == "left":
                    input_start, input_end = 1, int(gap["end0"])
                    trim_left, trim_right = int(gap["start0"]), 0
                else:
                    input_start, input_end = int(gap["start0"]) + 1, sequence_length
                    trim_left, trim_right = 0, sequence_length - int(gap["end0"])
                payload = {
                    "stage": "step2",
                    "object_id": gap["object_id"],
                    "policy": DOMINATED_COMPONENT_POLICY,
                    "side": side,
                    "input_start": input_start,
                    "input_end": input_end,
                    "backbone_line": backbone_best["line_number"],
                }
                features = [
                    "ambiguous_terminal_component",
                    "near_complete_reference_backbone",
                    f"dominated_{side}_component",
                    f"junction_policy_{DOMINATED_COMPONENT_POLICY}",
                ]
                candidates.append(
                    {
                        "candidate_id": stable_id("step2-dominated-component", payload, 24),
                        "stage": "step2",
                        "chr": chromosome,
                        "object_id": gap["object_id"],
                        "action": "delete",
                        "member_id": f"reference:{chromosome}",
                        "ref_record": chromosome,
                        "source_dataset": "__reference__",
                        "source_contig": chromosome,
                        "source_start": int(dominated["ref_min"]),
                        "source_end": int(dominated["ref_max"]),
                        "orientation": dominated_best["orientation"],
                        "target_start": int(gap["start0"]) + 1,
                        "target_end": int(gap["end0"]),
                        "input_start": input_start,
                        "input_end": input_end,
                        "trim_left": trim_left,
                        "trim_right": trim_right,
                        "fill_length": 0,
                        "identity": min(
                            float(dominated_best["identity"]),
                            float(backbone_best["identity"]),
                        ),
                        "aligned_length": int(dominated_best["query_aligned"])
                        + int(backbone_best["query_aligned"]),
                        "mapq": 0,
                        "left_line": dominated_best["line_number"],
                        "right_line": backbone_best["line_number"],
                        "validation_passed": True,
                        "outcome": "candidate",
                        "reason": "reference_dominated_terminal_component",
                        "classification_reason": "reference_dominated_terminal_component",
                        "error_type": "type5",
                        "error_subtype": "dominated_terminal_component",
                        "error_features": features,
                        "error_features_json": canonical_json(features),
                        "confidence": "high",
                        "confidence_score": 0.95,
                        "gap_in_error_region": True,
                        "repair_mode": repair_mode,
                        "repair_reason": "near_complete_backbone_with_ambiguous_terminal_repeat",
                        "eligible": True,
                        "structural_target": "reference",
                        "source_consumable": False,
                        "junction_policy": DOMINATED_COMPONENT_POLICY,
                        "dominated_side": side,
                        "event_id": "",
                        "final_path_segment_id": "",
                    }
                )
    return candidates



def correction_usage_rows(
    run_id: str,
    donor_set_id: str,
    candidates: list[dict[str, object]],
) -> list[dict[str, object]]:
    rows: list[dict[str, object]] = []
    for candidate in candidates:
        event_id = stable_id("event", [run_id, "step2", candidate["object_id"], "correction"], 24)
        candidate["event_id"] = event_id
        if not candidate.get("source_consumable", True):
            candidate["usage_ids"] = []
            continue
        candidate_usage_id = stable_id("usage-candidate", ["step2", candidate["candidate_id"]], 22)
        outcome_usage_id = stable_id("usage-outcome", ["step2", candidate["candidate_id"]], 22)
        rows.extend(
            [
                {
                    "usage_id": candidate_usage_id,
                    "donor_set_id": donor_set_id,
                    "member_id": candidate["member_id"],
                    "source_dataset": candidate["source_dataset"],
                    "source_contig": candidate["source_contig"],
                    "source_start": candidate["source_start"],
                    "source_end": candidate["source_end"],
                    "stage": "step2",
                    "status": "candidate",
                    "event_id": event_id,
                    "final_path_segment_id": "",
                    "reason": "mummer_structural_candidate",
                },
                {
                    "usage_id": outcome_usage_id,
                    "donor_set_id": donor_set_id,
                    "member_id": candidate["member_id"],
                    "source_dataset": candidate["source_dataset"],
                    "source_contig": candidate["source_contig"],
                    "source_start": candidate["source_start"],
                    "source_end": candidate["source_end"],
                    "stage": "step2",
                    "status": "accepted" if candidate["outcome"] == "accepted" else candidate["outcome"],
                    "event_id": event_id,
                    "final_path_segment_id": "",
                    "reason": candidate["reason"],
                },
            ]
        )
        candidate["usage_ids"] = [candidate_usage_id, outcome_usage_id]
    return rows



def apply_corrections(
    chromosome_order: list[str],
    input_paths: dict[str, list[dict[str, object]]],
    input_records: dict[str, str],
    gaps: list[dict[str, object]],
    candidates: list[dict[str, object]],
    sources: dict[tuple[str, str], str],
    *,
    require_structural_proof: bool = True,
) -> tuple[
    dict[str, list[dict[str, object]]],
    dict[str, str],
    list[dict[str, object]],
    dict[tuple[str, int, int], dict[str, object]],
]:
    accepted_by_chr: dict[str, list[dict[str, object]]] = defaultdict(list)
    for candidate in candidates:
        if candidate["outcome"] == "accepted":
            accepted_by_chr[str(candidate["chr"])].append(candidate)
    output_paths: dict[str, list[dict[str, object]]] = {}
    output_records: dict[str, str] = {}
    prototypes: list[dict[str, object]] = []
    gap_origin_by_output: dict[tuple[str, int, int], dict[str, object]] = {}
    for chromosome in chromosome_order:
        sequence = input_records[chromosome]
        path = input_paths[chromosome]
        accepted = sorted(accepted_by_chr.get(chromosome, []), key=lambda row: int(row["input_start"]))
        chromosome_gaps = [gap for gap in gaps if gap["chr"] == chromosome]
        gaps_by_object = {str(gap["object_id"]): gap for gap in chromosome_gaps}
        cursor = 0
        output_cursor = 0
        result_path: list[dict[str, object]] = []
        # This writer is shared by Step1 and Step2. Reject incomplete or
        # ambiguous provenance before creating paths/origins, rather than
        # silently overwriting a repaired GAP with a supposedly untouched one.
        accepted_by_object: dict[str, dict[str, object]] = {}
        for candidate in accepted:
            primary = str(candidate["object_id"])
            start, end = int(candidate["input_start"]), int(candidate["input_end"])
            associated_gap = gaps_by_object.get(primary)
            if associated_gap is None:
                fail(f"Step2 correction references an unknown q1 gap: {candidate['candidate_id']}")
            if start > int(associated_gap["start0"]) + 1 or end < int(associated_gap["end0"]):
                fail(f"Step2 correction edit does not cover associated q1 gap: {candidate['candidate_id']}")
            actual = []
            for gap in chromosome_gaps:
                if not intervals_overlap(start, end, int(gap["start0"]) + 1, int(gap["end0"])):
                    continue
                if start > int(gap["start0"]) + 1 or end < int(gap["end0"]):
                    fail(f"correction partially overlaps origin gap: {candidate['candidate_id']}:{gap['object_id']}")
                actual.append(str(gap["object_id"]))
            declared = [str(value) for value in candidate.get("covered_object_ids", [primary])]
            if len(declared) != len(set(declared)) or set(declared) != set(actual):
                fail(f"invalid correction gap coverage: {candidate['candidate_id']}; declared={declared}; actual={actual}")
            if require_structural_proof and not is_terminal_component_edit(candidate):
                verify_structural_edit(candidate, associated_gap, sequence)
            for object_id in declared:
                if object_id in accepted_by_object:
                    fail(f"multiple accepted corrections claim origin gap: {object_id}")
                accepted_by_object[object_id] = candidate
        edit_deltas: list[tuple[int, int]] = []
        for candidate in accepted:
            start0 = int(candidate["input_start"]) - 1
            end0 = int(candidate["input_end"])
            covered_object_ids = [
                str(value)
                for value in candidate.get(
                    "covered_object_ids", [str(candidate["object_id"])]
                )
            ]
            primary = str(candidate["object_id"])
            covered_object_ids = [primary, *[value for value in covered_object_ids if value != primary]]
            if start0 < cursor or end0 < start0 or end0 > len(sequence):
                fail(f"overlapping or invalid Step2 correction edit: {candidate['candidate_id']}")
            result_path.extend(slice_path(path, cursor, start0))
            output_cursor += start0 - cursor
            gapless_junction = candidate.get("junction_policy") in {
                PRIMARY_OVERLAP_POLICY,
                DOMINATED_COMPONENT_POLICY,
            }
            replacement_length = 0 if gapless_junction else NORMALIZED_GAP_LENGTH
            edit_deltas.append((end0, replacement_length - (end0 - start0)))
            output_start = output_cursor + 1
            if gapless_junction:
                # Anchor at the first retained right-side base, or the last
                # retained left-side base when deleting a terminal component.
                # The edit inserts no sequence and creates no corrected gap.
                if end0 == len(sequence):
                    if output_cursor < 1:
                        fail(f"gapless correction would remove the entire chromosome: {candidate['candidate_id']}")
                    output_start = output_cursor
                output_end = output_start
            else:
                gap_segment = {
                    "segment_kind": "gap",
                    "length": NORMALIZED_GAP_LENGTH,
                    "dataset_name": "",
                    "contig_name": "",
                    "source_start": None,
                    "source_end": None,
                    "orientation": "",
                    "source_card_key": "",
                    # Gap path segments are sequence placeholders, not evidence
                    # carriers.  The correction event owns the supporting
                    # evidence and keeps the audit link without violating the
                    # q-segment contract.
                    "evidence_ids": [],
                    "origin_object_ids": covered_object_ids,
                }
                result_path.append(gap_segment)
                output_end = output_start + NORMALIZED_GAP_LENGTH - 1
                output_cursor = output_end
            cursor = end0
            prototype = {
                "candidate": candidate,
                "chr": chromosome,
                "object_id": candidate["object_id"],
                "input_start": int(candidate["input_start"]),
                "input_end": int(candidate["input_end"]),
                "intermediate_start": output_start,
                "intermediate_end": output_end,
                "replacement_length": replacement_length,
            }
            prototypes.append(prototype)
            if not gapless_junction:
                key = (chromosome, output_start - 1, output_end)
                if key in gap_origin_by_output:
                    fail(f"correction output gap origins collide: {key}")
                gap_origin_by_output[key] = {
                    "object_id": candidate["object_id"],
                    "q1_start": int(candidate["input_start"]),
                    "q1_end": int(candidate["input_end"]),
                    "correction_candidate_id": candidate["candidate_id"],
                    "coalesced_object_ids": covered_object_ids[1:],
                }
        result_path.extend(slice_path(path, cursor, len(sequence)))
        output_paths[chromosome] = result_path
        output_records[chromosome] = path_sequence(result_path, sources)
        for gap in chromosome_gaps:
            if str(gap["object_id"]) in accepted_by_object:
                continue
            # Use the bytes actually emitted above, not a candidate's fill
            # hint (which can differ for gapless/normalized structural edits).
            shift = sum(delta for end, delta in edit_deltas if end <= int(gap["start0"]))
            output_start0 = int(gap["start0"]) + shift
            output_end0 = int(gap["end0"]) + shift
            key = (chromosome, output_start0, output_end0)
            if key in gap_origin_by_output:
                fail(f"correction output gap origins collide: {key}")
            gap_origin_by_output[key] = {
                "object_id": gap["object_id"],
                "q1_start": int(gap["start0"]) + 1,
                "q1_end": int(gap["end0"]),
                "correction_candidate_id": "",
            }
    # Coalesce adjacent gap segments that now touch (end0 == next start0) after
    # structural edits removed all intervening non-N bases, so gap_objects() on
    # the merged N-run maps cleanly back to its combined q1 gap origins.
    coalesced_origins: dict[tuple[str, int, int], dict[str, object]] = {}
    for chromosome in chromosome_order:
        chr_items = sorted(
            ((k[1], k[2], v) for k, v in gap_origin_by_output.items() if k[0] == chromosome),
            key=lambda item: (item[0], item[1]),
        )
        for start0, end0, origin in chr_items:
            prev_key = next(
                (k for k in reversed(coalesced_origins) if k[0] == chromosome),
                None,
            )
            if prev_key is not None and prev_key[2] == start0:
                prev = coalesced_origins.pop(prev_key)
                merged_ids = list(dict.fromkeys([
                    str(prev["object_id"]),
                    *map(str, prev.get("coalesced_object_ids", [])),
                    str(origin["object_id"]),
                    *map(str, origin.get("coalesced_object_ids", [])),
                ]))
                coalesced_origins[(chromosome, prev_key[1], end0)] = {
                    "object_id": merged_ids[0],
                    "q1_start": min(int(prev["q1_start"]), int(origin["q1_start"])),
                    "q1_end": max(int(prev["q1_end"]), int(origin["q1_end"])),
                    "correction_candidate_id": (
                        str(prev.get("correction_candidate_id", ""))
                        or str(origin.get("correction_candidate_id", ""))
                    ),
                    "coalesced_object_ids": merged_ids[1:],
                }
            else:
                coalesced_origins[(chromosome, start0, end0)] = origin
    return output_paths, output_records, prototypes, coalesced_origins


def fenced_edge_rows(rows, fences):
    from .q0_sources import SourceKey
    return {row['line_number']: (row['partition'], edges) for row in rows
            if clipped_window_anchor(row) and
            (edges := fences.get(SourceKey(row['source_dataset'], row['source_contig'])))}


def fence_resolution_partitions(candidates, clipped, needed=None):
    """Every otherwise viable clipped candidate matters, not just an arbitration winner."""
    from .q0_breakpoints import crosses
    needed = {} if needed is None else needed
    for c in candidates:
        if c['outcome'] != 'candidate' or (c.get('structural_target') and not proven_structural_edit(c)):
            continue
        witness = clipped.get(c['left_line']) or clipped.get(c['right_line'])
        if witness is None:
            continue
        partition, edges = witness
        addition = c['source_start'], c['source_end']
        hull = c.get('anchor_source_interval') or addition
        if not any(crosses(start-1, end, edges) for start, end in (hull, addition)):
            needed.setdefault(partition, []).append({
                'candidate_id': c['candidate_id'], 'object_id': c['object_id'], 'action': c['action'],
                'dataset': c['source_dataset'], 'contig': c['source_contig'], 'source_hull': list(hull),
                'addition': list(addition) if c.get('source_consumable') is not False else None,
                'forbidden_edges': list(edges),
                'provisional_lines': [int(c[k]) for k in ('left_line', 'right_line') if c.get(k)],
            })
    return needed


def _guideless_inputs_and_sizes(root, freeze_cp):
    """Digests and optional recorded sizes from the prepare receipt, never new authority."""
    manifest = workspace_join(root, "metadata/grt_q0_evidence.json")
    matrix = {}
    sizes = {}
    if digest := freeze_cp.get("repair_matrix_manifest_sha256"):
        if sha256_file(manifest) != digest:
            fail("bound chromosome alignment manifest changed")
        for r in json.loads(manifest.read_bytes())["inputs"]:
            p = workspace_join(root, r["path"])
            matrix[p] = r["sha256"]
            if type(r.get("size")) is int and r["size"] >= 0:
                sizes[p.resolve()] = r["size"]
    inputs = {workspace_join(root, r["path"]): r["sha256"] for r in freeze_cp["inputs"]}
    return inputs, matrix, sizes


def guideless_inputs(root, freeze_cp):
    """Digests are from the prepare receipt, not calculated as new authority on resume."""
    inputs, matrix, _ = _guideless_inputs_and_sizes(root, freeze_cp)
    return inputs, matrix


_COMPAT_BATCH_RUNNER_SHAS = frozenset({
    "915a56b2e307a2ed6c9bb1c2ac116b9dcaa7f15823ae3f79e746242581e7bc71",
    "330730916f39c0485f5139ddaeeb81a42a77bc49a4de0951fb13a7bf29509a8a",
    "3bd8cc419708cb751d3ea9fafe3343f999be83794a464b392e536c1edd2c1e99",
    "14dfb9c0f92c2b356946b93ba9ede5d15fff3f8ece3f9afde8a1fd008ba57f55",
})


def _load_repair_stamps(root, matrix=None, *, base_stamps=None):
    """Load verified (size, mtime_ns) stamps from authenticated donor_freeze and bound q0_chr checkpoints."""
    try:
        from runtime_verification import is_valid_stat_stamp, load_donor_freeze_seal
    except ModuleNotFoundError:
        from ..runtime_verification import is_valid_stat_stamp, load_donor_freeze_seal
    root_resolved = Path(root).resolve()
    stamps = {}
    if base_stamps is not None:
        stamps.update(base_stamps)
    else:
        seal = load_donor_freeze_seal(root, hasher=sha256_file)
        if seal is not None:
            stamps.update(seal.get("input_stamps") or {})
            for resolved, stamp in (seal.get("output_stamps") or {}).items():
                stamps.setdefault(resolved, stamp)
    if matrix:
        cp_dir = workspace_join(root, ".runtime/run_all/checkpoints").resolve()
        matrix_resolved = {p.resolve() for p in matrix}
        for cp_path, expected_sha in matrix.items():
            try:
                cp_resolved = cp_path.resolve()
            except OSError:
                continue
            if cp_resolved.parent != cp_dir or cp_resolved.suffix != ".json":
                continue
            if not cp_path.is_file() or cp_path.is_symlink():
                continue
            try:
                if sha256_file(cp_path) != expected_sha:
                    continue
                cp = json.loads(cp_path.read_bytes())
            except (OSError, UnicodeError, ValueError):
                continue
            if (
                not isinstance(cp, dict)
                or cp.get("status") != "success"
                or cp.get("kind") != "q0_chromosome_alignments"
            ):
                continue
            for rec in cp.get("outputs") or ():
                if not isinstance(rec, dict):
                    continue
                rel = rec.get("path")
                stamp = [rec.get("size"), rec.get("mtime_ns")]
                if not isinstance(rel, str) or not is_valid_stat_stamp(stamp):
                    continue
                try:
                    target = workspace_join(root, rel).resolve()
                except (OSError, ValueError):
                    continue
                if target.is_relative_to(root_resolved) and target in matrix_resolved:
                    stamps.setdefault(target, stamp)
    return stamps


def _dovetail_workers(threads=None, *, cap=16):
    if threads is None:
        try:
            from run_resources import execution_threads
        except ModuleNotFoundError:
            from ..run_resources import execution_threads
        available = len(os.sched_getaffinity(0)) if hasattr(os, "sched_getaffinity") else (os.cpu_count() or 1)
        budget = execution_threads(available)
    else:
        budget = int(threads)
    return max(1, min(budget, cap))


def bound_file(path, inventory, *, stamps=None, verified=None, sizes=None):
    try:
        from runtime_verification import verify_sealed_file
    except ModuleNotFoundError:
        from ..runtime_verification import verify_sealed_file
    if path not in inventory:
        fail(f"missing or changed repair evidence: {path.name}")
    expected = inventory[path]
    resolved = path.resolve()
    cache_key = (resolved, expected)
    if verified is not None and cache_key in verified:
        return path
    stamp = None
    if stamps:
        stamp = stamps.get(resolved)
        if stamp is None:
            stamp = stamps.get(path)
    if stamp is None and sizes:
        expected_size = sizes.get(resolved)
        if expected_size is None:
            expected_size = sizes.get(path)
        if type(expected_size) is int:
            try:
                if path.stat().st_size != expected_size:
                    stamp = [expected_size, -1]
            except OSError:
                fail(f"missing or changed repair evidence: {path.name}")
    if not verify_sealed_file(
        path, expected, stamp=stamp, check_header=True, hasher=sha256_file
    ):
        fail(f"missing or changed repair evidence: {path.name}")
    if verified is not None:
        verified.add(cache_key)
    return path


def _verify_bound_files(paths, inventory, *, stamps=None, verified=None, sizes=None, workers=1):
    """Verify unique paths in deterministic order, parallelizing only under strict hashing."""
    try:
        from runtime_verification import strict_verify
    except ModuleNotFoundError:
        from ..runtime_verification import strict_verify
    unique = []
    seen = set()
    for p in paths:
        if p not in inventory:
            fail(f"missing or changed repair evidence: {p.name}")
        key = (p.resolve(), inventory[p])
        if key in seen or (verified is not None and key in verified):
            continue
        seen.add(key)
        unique.append((p, key))
    if not unique:
        return
    if workers > 1 and len(unique) > 1 and strict_verify():
        with ThreadPoolExecutor(max_workers=min(len(unique), workers)) as pool:
            list(
                pool.map(
                    lambda item: bound_file(
                        item[0], inventory, stamps=stamps, verified=None, sizes=sizes
                    ),
                    unique,
                )
            )
        if verified is not None:
            for _, key in unique:
                verified.add(key)
    else:
        for p, _ in unique:
            bound_file(p, inventory, stamps=stamps, verified=verified, sizes=sizes)


def _pread_exact(fd: int, size: int, offset: int) -> bytes:
    if size <= 0:
        return b""
    chunks = []
    remaining = size
    pos = offset
    while remaining > 0:
        chunk = os.pread(fd, min(remaining, 1 << 24), pos)
        if not chunk:
            break
        chunks.append(chunk)
        got = len(chunk)
        remaining -= got
        pos += got
    return chunks[0] if len(chunks) == 1 else b"".join(chunks)


class _FdHolder:
    __slots__ = ("path", "fd", "__weakref__")

    def __init__(self, path: Path):
        self.path = path
        self.fd = os.open(path, os.O_RDONLY)
        finalize(self, os.close, self.fd)


class _LazyReferenceSeq:
    """Read-only FAI-backed chromosome view with str-compatible slicing and find()."""

    __slots__ = ("_fd_holder", "length", "offset", "linebases", "linewidth", "_full", "_lock")

    def __init__(self, fd_holder: _FdHolder, length: int, offset: int, linebases: int, linewidth: int):
        self._fd_holder = fd_holder
        self.length = length
        self.offset = offset
        self.linebases = linebases
        self.linewidth = linewidth
        self._full: str | None = None
        self._lock = Lock()

    def __len__(self) -> int:
        return self.length

    def _read_slice(self, start: int, end: int) -> str:
        if start >= end:
            return ""
        lo, hi = start, end - 1
        a = self.offset + (lo // self.linebases) * self.linewidth + (lo % self.linebases)
        z = self.offset + (hi // self.linebases) * self.linewidth + (hi % self.linebases) + 1
        raw = _pread_exact(self._fd_holder.fd, z - a, a)
        data = raw.translate(None, b"\r\n")
        if len(data) != end - start or b">" in data or b" " in data or b"\t" in data:
            fail(f"invalid reference FASTA line geometry: {self._fd_holder.path}")
        try:
            return data.decode("ascii").upper()
        except UnicodeDecodeError:
            fail(f"invalid reference FASTA encoding: {self._fd_holder.path}")

    def _materialize(self) -> str:
        full = self._full
        if full is None:
            with self._lock:
                full = self._full
                if full is None:
                    full = self._read_slice(0, self.length)
                    self._full = full
        return full

    def __getitem__(self, index):
        full = self._full
        if full is not None:
            return full[index]
        if not isinstance(index, slice):
            i = operator.index(index)
            if i < 0:
                i += self.length
            if not 0 <= i < self.length:
                raise IndexError("reference index out of range")
            return self._read_slice(i, i + 1)
        start, end, step = index.indices(self.length)
        if step == 1:
            return self._read_slice(start, end)
        if step == -1:
            if start <= end:
                return ""
            return self._read_slice(end + 1, start + 1)[::-1]
        return self._materialize()[index]

    def find(self, sub: str, start: int = 0, end: int | None = None) -> int:
        return self._materialize().find(sub, start, self.length if end is None else end)

    def __contains__(self, sub: str) -> bool:
        return self.find(sub) >= 0

    def __str__(self) -> str:
        return self._materialize()

    def __eq__(self, other) -> bool:
        if isinstance(other, str):
            return len(other) == self.length and self._materialize() == other
        if isinstance(other, _LazyReferenceSeq):
            return self.length == other.length and self._materialize() == other._materialize()
        return NotImplemented


class _LazyReferenceFasta(Mapping):
    def __init__(self, records: dict[str, _LazyReferenceSeq]):
        self._records = records

    def __getitem__(self, key: str) -> _LazyReferenceSeq:
        return self._records[key]

    def __iter__(self):
        return iter(self._records)

    def __len__(self) -> int:
        return len(self._records)


def _open_reference_fasta(path: Path, fai_path: Path | None = None, *, min_bytes: int | None = None):
    """Open large FAI-indexed reference lazily; fall back to eager dict(read_fasta) on any anomaly."""
    if min_bytes is None:
        try:
            from runtime_verification import FAST_STAT_MIN_BYTES
        except ModuleNotFoundError:
            from ..runtime_verification import FAST_STAT_MIN_BYTES
        min_bytes = FAST_STAT_MIN_BYTES
    path = Path(path)
    try:
        file_size = path.stat().st_size
    except OSError:
        return dict(read_fasta(path))
    if file_size < min_bytes:
        return dict(read_fasta(path))
    fai = Path(fai_path) if (fai_path is not None and Path(fai_path).is_file()) else path.with_name(path.name + ".fai")
    if not fai.is_file():
        return dict(read_fasta(path))
    parsed = []
    seen = set()
    try:
        with fai.open(encoding="utf-8") as handle:
            for line in handle:
                stripped = line.rstrip("\r\n")
                if not stripped:
                    continue
                fields = stripped.split("\t")
                if len(fields) != 5:
                    return dict(read_fasta(path))
                name = fields[0]
                if not name or name in seen:
                    return dict(read_fasta(path))
                seen.add(name)
                length, offset, linebases, linewidth = map(int, fields[1:])
                if length <= 0 or offset <= 0 or not (0 < linebases <= linewidth <= linebases + 2):
                    return dict(read_fasta(path))
                full_lines, rem = divmod(length, linebases)
                data_bytes = full_lines * linewidth + rem if rem else (full_lines - 1) * linewidth + linebases
                end_offset = offset + data_bytes
                if end_offset > file_size:
                    return dict(read_fasta(path))
                parsed.append((name, length, offset, linebases, linewidth, end_offset))
    except (OSError, UnicodeError, ValueError):
        return dict(read_fasta(path))
    if not parsed:
        return dict(read_fasta(path))
    fd_holder = _FdHolder(path)
    expected_header_start = 0
    for idx, (name, length, offset, linebases, linewidth, end_offset) in enumerate(parsed):
        header_len = offset - expected_header_start
        if header_len <= 2 or header_len > 65536:
            return dict(read_fasta(path))
        header = _pread_exact(fd_holder.fd, header_len, expected_header_start)
        if (
            len(header) != header_len
            or not header.startswith(b">")
            or not header.endswith(b"\n")
            or b"\n" in header[:-1]
            or header[1:].split()[:1] != [name.encode("utf-8")]
        ):
            return dict(read_fasta(path))
        if idx + 1 < len(parsed):
            tail = _pread_exact(fd_holder.fd, min(2, file_size - end_offset), end_offset)
            if tail.startswith(b"\r\n"):
                expected_header_start = end_offset + 2
            elif tail.startswith(b"\n"):
                expected_header_start = end_offset + 1
            else:
                return dict(read_fasta(path))
        else:
            rem_bytes = file_size - end_offset
            if rem_bytes > 2:
                return dict(read_fasta(path))
            tail = _pread_exact(fd_holder.fd, rem_bytes, end_offset)
            if tail not in (b"", b"\n", b"\r\n"):
                return dict(read_fasta(path))
    return _LazyReferenceFasta(
        {
            name: _LazyReferenceSeq(fd_holder, length, offset, linebases, linewidth)
            for name, length, offset, linebases, linewidth, _ in parsed
        }
    )


def _scan_ref_table_paf(path, names):
    from .structural_support import paf_fields

    wanted_bytes = {name.encode("utf-8"): name for name in names}
    rows = defaultdict(list)
    if not wanted_bytes:
        return rows
    with path.open("rb") as f:
        for raw in f:
            t0 = raw.find(b"\t")
            qbytes = raw if t0 < 0 else raw[:t0]
            name = wanted_bytes.get(qbytes)
            if name is not None:
                rows[name].append(paf_fields(raw.decode("utf-8")))
    return rows


def _scan_rival_placements_paf(ds, path, windows_bytes):
    from .structural_support import paf_fields

    hits = defaultdict(list)
    with path.open("rb") as stream:
        for raw in stream:
            t0 = raw.find(b"\t")
            if t0 < 0:
                continue
            t1 = raw.find(b"\t", t0 + 1)
            if t1 < 0:
                continue
            t2 = raw.find(b"\t", t1 + 1)
            if t2 < 0:
                continue
            t3 = raw.find(b"\t", t2 + 1)
            if t3 < 0:
                continue
            t4 = raw.find(b"\t", t3 + 1)
            if t4 < 0:
                continue
            t5 = raw.find(b"\t", t4 + 1)
            if t5 < 0:
                continue
            win = windows_bytes.get(raw[t4 + 1 : t5])
            if win is None:
                continue
            t6 = raw.find(b"\t", t5 + 1)
            if t6 < 0:
                continue
            t7 = raw.find(b"\t", t6 + 1)
            if t7 < 0:
                continue
            t8 = raw.find(b"\t", t7 + 1)
            start = int(raw[t6 + 1 : t7])
            end = int(raw[t7 + 1 : t8] if t8 >= 0 else raw[t7 + 1 :])
            chrom, intervals = win
            if any(start < hi and lo < end for lo, hi in intervals):
                qname = raw[:t0].decode("utf-8")
                hits[chrom].append(((ds, qname), paf_fields(raw.decode("utf-8"))))
    return hits


def _scan_one_matrix_paf(path, qds, tds, rival_keys, self_pairs):
    paf_fields = None
    if rival_keys:
        from .structural_support import paf_fields as _paf_fields

        paf_fields = _paf_fields
        q_rival = {contig.encode("utf-8"): contig for ds, contig in rival_keys if ds == qds}
        t_rival = {contig.encode("utf-8"): contig for ds, contig in rival_keys if ds == tds}
    else:
        q_rival = {}
        t_rival = {}
    if self_pairs:
        self_pair_map = {}
        self_names = {}
        for pair in self_pairs:
            encoded = frozenset(name.encode("utf-8") for name in pair)
            self_pair_map[encoded] = pair
            for name in pair:
                self_names[name.encode("utf-8")] = name
    else:
        self_pair_map = {}
        self_names = {}
    need_t_only = bool(t_rival)
    q_any = set(q_rival) | set(self_names)
    local_hits = []
    local_pairs = defaultdict(list)
    if not q_any and not need_t_only:
        return local_hits, local_pairs
    with path.open("rb") as stream:
        for raw in stream:
            t0 = raw.find(b"\t")
            if t0 < 0:
                continue
            qb = raw[:t0]
            if not need_t_only and qb not in q_any:
                continue
            t1 = raw.find(b"\t", t0 + 1)
            if t1 < 0:
                continue
            t2 = raw.find(b"\t", t1 + 1)
            if t2 < 0:
                continue
            t3 = raw.find(b"\t", t2 + 1)
            if t3 < 0:
                continue
            t4 = raw.find(b"\t", t3 + 1)
            if t4 < 0:
                continue
            t5 = raw.find(b"\t", t4 + 1)
            tb = raw[t4 + 1 : t5] if t5 >= 0 else raw[t4 + 1 :]
            pair_obj = None
            if self_pair_map and qb in self_names and tb in self_names:
                pair_obj = self_pair_map.get(frozenset((qb, tb)))
            q_r = q_rival.get(qb) if q_rival else None
            t_r = t_rival.get(tb) if t_rival else None
            if pair_obj is None and q_r is None and t_r is None:
                continue
            line = raw.decode("utf-8")
            if pair_obj is not None:
                local_pairs[pair_obj].append(line.rstrip())
            if q_r is not None or t_r is not None:
                q_name = q_r if q_r is not None else qb.decode("utf-8")
                t_name = t_r if t_r is not None else tb.decode("utf-8")
                q_key, t_key = (qds, q_name), (tds, t_name)
                if q_key != t_key:
                    matched = rival_keys.intersection((q_key, t_key))
                    if matched:
                        local_hits.append((matched, (q_key, t_key, paf_fields(line))))
    return local_hits, local_pairs


def _trusted_self_route(
    root, matrix, desc, p, *, stamps=None, verified=None, sizes=None,
    allowed_runners_cache=None, pair=None, contig_lengths=None,
):
    manifest = p.parent / "self_batch_manifest.json"
    if manifest not in matrix:
        return None
    manifest_key = ("manifest", manifest)
    if allowed_runners_cache is not None and manifest_key in allowed_runners_cache:
        batch = allowed_runners_cache[manifest_key]
    else:
        batch = json.loads(bound_file(manifest, matrix, stamps=stamps, verified=verified, sizes=sizes).read_bytes())
        if allowed_runners_cache is not None:
            allowed_runners_cache[manifest_key] = batch
    # Only legacy unbounded -X batch manifests guarantee complete incident self
    # coverage. Capped (--dual=no -N) or fast_shard tiered manifests are display-
    # oriented and must fall back to Step 1/2's targeted bounded search so a
    # saturated third-party query can never hide a competing rival.
    if allowed_runners_cache is not None and "runners" in allowed_runners_cache:
        allowed_runners = allowed_runners_cache["runners"]
    else:
        runner = Path(__file__).resolve().parents[1] / "self_alignment_batches.py"
        allowed_runners = {sha256_file(runner), *_COMPAT_BATCH_RUNNER_SHAS}
        if allowed_runners_cache is not None:
            allowed_runners_cache["runners"] = allowed_runners
    if batch.get("version") == 1 and batch.get("identities", {}).get("batch_runner") in allowed_runners:
        if p not in matrix:
            fail(f"missing or changed repair evidence: {p.name}")
        if (
            batch.get("max_secondary") is not None
            or int(batch.get("fast_shard_max_bp") or batch.get("min_contig_bp") or 0) > 0
            or any(b.get("tier") is not None for b in batch.get("batches", ()))
        ):
            return None
        return dict(
            kind="bound_self",
            manifest_sha256=matrix[manifest],
            paf_sha256=matrix[p],
            descriptor_sha256=matrix[desc],
            mapper_sha256=batch["identities"]["tool"],
        )
    return None


def _scan_matrix_evidence(root, matrix, endpoints, wanted_pairs, *, stamps=None, verified=None, sizes=None, threads=None):
    """Single-pass parallel scan of frozen matrix PAFs serving both incident rivals and self pairs."""
    workers = _dovetail_workers(threads)
    routes = {}
    pair_rows = defaultdict(list)
    incident = defaultdict(list)
    allowed_runners_cache = {}
    tasks = []
    chrom_order = list(dict.fromkeys([*endpoints, *(chrom for chrom, _ in sorted(wanted_pairs))]))
    for chrom in chrom_order:
        desc = workspace_join(root, f"runs/chr_{chrom}/q0_alignment_inputs.json")
        if desc not in matrix:
            continue
        doc = json.loads(bound_file(desc, matrix, stamps=stamps, verified=verified, sizes=sizes).read_bytes())
        if doc["chromosome"] != chrom or doc["version"] != 1:
            fail("wrong chromosome pair descriptor")
        ep_keys = endpoints.get(chrom)
        ep_datasets = {k[0] for k in ep_keys} if ep_keys else set()
        for entry in doc["alignments"]:
            qds, tds = entry["query_dataset"], entry["target_dataset"]
            want_rival = bool(ep_keys) and (qds in ep_datasets or tds in ep_datasets)
            want_self = entry["kind"] == "self" and qds == tds and (chrom, qds) in wanted_pairs
            if not want_rival and not want_self:
                continue
            p = workspace_join(root, entry["paf"])
            if want_self:
                if p != workspace_join(root, f"runs/chr_{chrom}/{qds}_vs_self/result.paf"):
                    fail("misdirected self alignment")
                for pair in wanted_pairs[chrom, qds]:
                    routes[chrom, qds, pair] = _trusted_self_route(
                        root, matrix, desc, p,
                        stamps=stamps, verified=verified, sizes=sizes,
                        allowed_runners_cache=allowed_runners_cache,
                        pair=pair,
                    )
            tasks.append((chrom, qds, tds, p, ep_keys if want_rival else None, wanted_pairs[chrom, qds] if want_self else None))
    if not tasks:
        return incident, pair_rows, routes
    _verify_bound_files(
        [t[3] for t in tasks], matrix, stamps=stamps, verified=verified, sizes=sizes, workers=workers
    )
    if len(tasks) > 1 and workers > 1:
        with ThreadPoolExecutor(max_workers=min(len(tasks), workers)) as pool:
            results = list(
                pool.map(lambda t: _scan_one_matrix_paf(t[3], t[1], t[2], t[4], t[5]), tasks)
            )
    else:
        results = [_scan_one_matrix_paf(t[3], t[1], t[2], t[4], t[5]) for t in tasks]
    for (chrom, qds, _tds, _p, _ep_keys, _self_pairs), (local_hits, local_pairs) in zip(tasks, results, strict=True):
        for matched, hit in local_hits:
            for source in matched:
                incident[chrom, source].append(hit)
        for pair, rows in local_pairs.items():
            pair_rows[chrom, qds, pair].extend(rows)
    return incident, pair_rows, routes


def bounded_pair_records(directory, minimap, left, right, sources, predicted):
    from .structural_support import forward_slice, paf_fields

    directory.mkdir(parents=True)
    ends = []
    for label, seg in [("left", left), ("right", right)]:
        length = seg["length"]
        w = min(length, 400000, predicted + 100000)
        a, b = (length - w, length) if label == "left" else (0, w)
        lo, hi = forward_slice(seg, a, b)
        sequence = sources[seg["dataset_name"], seg["contig_name"]]
        write_fasta(directory / f"{label}.fa", [(label, sequence[lo:hi])])
        ends.append((lo, w, len(sequence)))
    flags = ["-x", "asm5", "-c", "--secondary=yes", "-N", "32", "-p", "0.5", "-t", "1"]
    paf = directory / "result.paf"
    subprocess.run(
        [minimap["resolved"], *flags, "-o", str(paf), str(directory / "right.fa"), str(directory / "left.fa")],
        check=True,
        stdout=subprocess.DEVNULL,
    )
    rows = []
    for line in paf.read_text().splitlines():
        h = paf_fields(line)
        if (h["q"], h["t"], h["qn"], h["tn"]) != ("left", "right", ends[0][1], ends[1][1]):
            fail("bounded overlap PAF does not match named windows")
        f = line.split("\t")
        for i, seg, (offset, w, n) in zip((0, 5), (left, right), ends):
            f[i : i + 4] = [
                seg["contig_name"],
                str(n),
                str(offset + int(f[i + 2])),
                str(offset + int(f[i + 3])),
            ]
        rows.append("\t".join(f))
    return rows, dict(
        kind="bounded", flags=flags, windows=ends, mapper=command_identity(minimap), paf_sha256=sha256_file(paf)
    )


def matrix_pairs(root, matrix, wanted, *, stamps=None, verified=None, sizes=None, threads=None, verify_only=False):
    workers = _dovetail_workers(threads) if threads is not None else 1
    routes = {}
    pair_rows = defaultdict(list)
    allowed_runners_cache = {}
    tasks = []
    for chrom, ds in sorted(wanted):
        desc = workspace_join(root, f"runs/chr_{chrom}/q0_alignment_inputs.json")
        if desc not in matrix:
            continue
        doc = json.loads(bound_file(desc, matrix, stamps=stamps, verified=verified, sizes=sizes).read_bytes())
        if doc["chromosome"] != chrom or doc["version"] != 1:
            fail("wrong chromosome pair descriptor")
        for entry in doc["alignments"]:
            if (entry["kind"], entry["query_dataset"], entry["target_dataset"]) != ("self", ds, ds):
                continue
            p = workspace_join(root, entry["paf"])
            if p != workspace_join(root, f"runs/chr_{chrom}/{ds}_vs_self/result.paf"):
                fail("misdirected self alignment")
            pairs = wanted[chrom, ds]
            for pair in pairs:
                routes[chrom, ds, pair] = _trusted_self_route(
                    root, matrix, desc, p,
                    stamps=stamps, verified=verified, sizes=sizes,
                    allowed_runners_cache=allowed_runners_cache,
                    pair=pair,
                )
            tasks.append((chrom, ds, p, pairs))
    if not tasks:
        return pair_rows, routes
    _verify_bound_files(
        [t[2] for t in tasks], matrix, stamps=stamps, verified=verified, sizes=sizes, workers=workers
    )
    if verify_only:
        return pair_rows, routes
    if len(tasks) > 1 and workers > 1:
        with ThreadPoolExecutor(max_workers=min(len(tasks), workers)) as pool:
            results = list(
                pool.map(lambda t: _scan_one_matrix_paf(t[2], t[1], t[1], None, t[3]), tasks)
            )
    else:
        results = [_scan_one_matrix_paf(t[2], t[1], t[1], None, t[3]) for t in tasks]
    for (chrom, ds, _p, _pairs), (_, local_pairs) in zip(tasks, results, strict=True):
        for pair, rows in local_pairs.items():
            pair_rows[chrom, ds, pair].extend(rows)
    return pair_rows, routes


def rival_pair_files(root, matrix, chrom, datasets, *, stamps=None, verified=None, sizes=None):
    """Follow only frozen matrix descriptors that involve a candidate endpoint dataset."""
    desc = workspace_join(root, f'runs/chr_{chrom}/q0_alignment_inputs.json')
    if desc not in matrix:
        return
    doc = json.loads(bound_file(desc, matrix, stamps=stamps, verified=verified, sizes=sizes).read_bytes())
    if doc['version'] != 1 or doc['chromosome'] != chrom:
        fail('invalid rival matrix descriptor')
    for entry in doc['alignments']:
        qds, tds = entry['query_dataset'], entry['target_dataset']
        if qds in datasets or tds in datasets:
            yield qds, tds, bound_file(
                workspace_join(root, entry['paf']), matrix, stamps=stamps, verified=verified, sizes=sizes
            )


def rival_pair_index(root, matrix, endpoints, *, stamps=None, verified=None, sizes=None, threads=None):
    workers = _dovetail_workers(threads) if threads is not None else 1
    hits = defaultdict(list)
    tasks = []
    for chrom, keys in endpoints.items():
        for qds, tds, path in rival_pair_files(
            root, matrix, chrom, {k[0] for k in keys}, stamps=stamps, verified=verified, sizes=sizes
        ):
            tasks.append((chrom, qds, tds, path, keys))
    if not tasks:
        return hits
    if len(tasks) > 1 and workers > 1:
        with ThreadPoolExecutor(max_workers=min(len(tasks), workers)) as pool:
            results = list(
                pool.map(lambda t: _scan_one_matrix_paf(t[3], t[1], t[2], t[4], None), tasks)
            )
    else:
        results = [_scan_one_matrix_paf(t[3], t[1], t[2], t[4], None) for t in tasks]
    for (chrom, _qds, _tds, _path, _keys), (local_hits, _) in zip(tasks, results, strict=True):
        for matched, hit in local_hits:
            for source in matched:
                hits[chrom, source].append(hit)
    return hits


def rival_placements(root, selection, inputs, windows, *, stamps=None, verified=None, threads=None):
    """Stream the frozen reference PAFs once; retain only hits in candidate loci."""
    hits = defaultdict(list)
    if not windows:
        return hits
    workers = _dovetail_workers(threads) if threads is not None else 1
    windows_bytes = {
        chrom.encode("utf-8"): (chrom, tuple((a - 2000, b + 2000) for a, b in bounds))
        for chrom, bounds in windows.items()
    }
    tasks = [
        (ds, workspace_join(root, evidence["artifact"]))
        for ds, evidence in selection["evidence"].items()
    ]
    _verify_bound_files(
        [path for _, path in tasks], inputs, stamps=stamps, verified=verified, workers=workers
    )
    if len(tasks) > 1 and workers > 1:
        with ThreadPoolExecutor(max_workers=min(len(tasks), workers)) as pool:
            results = list(
                pool.map(lambda item: _scan_rival_placements_paf(item[0], item[1], windows_bytes), tasks)
            )
    else:
        results = [_scan_rival_placements_paf(ds, path, windows_bytes) for ds, path in tasks]
    for local_hits in results:
        for chrom, rows in local_hits.items():
            hits[chrom].extend(rows)
    return hits


def stage0_dovetails(root, temporary, run_id, q0_paths, gaps, sources, minimap, authorization, *, threads=None):
    """Make a private working path and reserve discarded bases before any donor decision."""
    paths = dict(q0_paths)  # plan_dovetails replaces paths, never mutates their input segments
    events, evidence = plan_dovetails(root, temporary, run_id, paths, q0_paths, gaps, set(), sources,
                                      minimap, authorization, stage="step1", threads=threads)
    masks = [dict(**e["suppressed"], event_id=e["event_id"], witness_sha256=r["raw_artifact_sha256"])
             for e, r in zip(events, evidence, strict=True)]
    atomic_write_json(temporary / "suppressed_overlap_intervals.json", masks)
    authorization.load_suppression(masks)
    authorization.assignment_policy.paths = paths
    return paths, events, evidence


def late_dovetails(
    root, temporary, run_id, paths, input_paths, gaps, excluded, sources, minimap, authorization, *, threads=None
):
    """Plan and apply on the post-round2 paths; coordinates in each witness precede that cut."""
    return plan_dovetails(root, temporary, run_id, paths, input_paths, gaps, excluded, sources,
                          minimap, authorization, stage="step2", threads=threads)


def _dovetail_batches(plans):
    """Limits bound a work set, not recall. Preserve descending cut indices."""
    pending = defaultdict(list)
    for plan in plans:
        pending[plan[0]].append(plan)
    for rows in pending.values():
        rows.sort(key=lambda p: p[1])
    while pending:
        batch = []
        for chrom in sorted(pending, reverse=True):
            rows = pending[chrom]
            for _ in range(min(len(rows), 64, 256 - len(batch))):
                batch.append(rows.pop())
            if not rows:
                del pending[chrom]
            if len(batch) == 256:
                break
        yield batch


def plan_dovetails(root, temporary, run_id, paths, input_paths, gaps, excluded, sources,
                   minimap, authorization, *, stage, threads=None):
    """Apply verified cuts right-to-left. Only the late adapter consults prior edits."""
    q_from, q_to, space = {
        "step1": ("q0", "q1", "q0_1_based_closed"),
        "step2": ("q1", "q2", "after_refills_1_based_closed"),
    }[stage]
    from .structural_support import DOVETAIL, verify_dovetail

    stats = dict(eligible=0, capped=0, failed_projection=0, saturated=0, rival=0,
                 batches=0, no_mapping=0, unverified=0, blocked_cut=0, accepted=0)
    events, evidence = [], []

    def finish():
        stats["accepted"] = len(events)
        atomic_write_json(temporary / "dovetail_diagnostics.json", dict(stage=stage, **stats))
        print(f"LGZ {stage} dovetail: " + " ".join(f"{k}={v}" for k, v in stats.items()))
        return events, evidence

    selection_doc = json.loads(workspace_join(root, "metadata/grt_q0_selection.json").read_bytes())
    selection = selection_doc.get("construction")
    if not selection:
        return finish()
    origins = {}

    def adjacencies(path):
        pos = 0
        for i, seg in enumerate(path):
            if seg["segment_kind"] == "gap" and i and i + 1 < len(path):
                yield i, pos, path[i - 1], seg, path[i + 1]
            pos += seg["length"]

    def edge(seg, left):
        hi = (seg["orientation"] == "+") == left
        return (
            seg["dataset_name"],
            seg["contig_name"],
            seg["orientation"],
            int(seg["source_end"] if hi else seg["source_start"]),
        )

    def origin(s, left):
        hi = (s["orientation"] == "+") == left
        return (
            s["source"]["dataset"],
            s["source"]["contig"],
            s["orientation"],
            s["interval"]["end"] if hi else s["interval"]["start"] + 1,
        )

    for chr_name, search in selection["searches"].items():
        path = search["path"]
        if not path:
            continue
        for a, j, b in zip(path["slices"], path["joins"], path["slices"][1:]):
            if (j["kind"] != "reference_unknown" or j["n_bp"] != 100 or a["source"] == b["source"]
                    or a["source"]["dataset"] != b["source"]["dataset"]):
                continue

            origins[chr_name, origin(a, True), origin(b, False)] = (a, b, j)
    gaps_at = {(g["chr"], g["start0"]): g for g in gaps}
    if not origins:
        return finish()
    # An edit which normalized an original gap back to N100 is not an untouched join.
    if stage == "step2":
        events_file = workspace_join(root, "grt/evidence/step1/events.jsonl")
        changes = defaultdict(list)
        for event in (json.loads(line) for line in events_file.read_text().splitlines() if line):
            if event["status"] in ("accepted", "superseded") and event.get("edit"):
                changes[event["chr"]].append((event["q_before"]["start"] - 1, event["q_before"]["end"]))
        for chrom, search in selection["searches"].items():
            selected = search["path"]
            pos = 0
            if not selected or not changes[chrom]:
                continue
            for left, j, right in zip(selected["slices"], selected["joins"], selected["slices"][1:]):
                pos += left["interval"]["end"] - left["interval"]["start"]
                if j["kind"] == "reference_unknown" and any(
                    a < pos + j["n_bp"] and pos < b for a, b in changes[chrom]
                ):
                    origins.pop((chrom, origin(left, True), origin(right, False)), None)
                pos += j["n_bp"]
    input_joins = {}
    for chrom, path in input_paths.items():
        for _, pos, l, g, r in adjacencies(path):
            if l["segment_kind"] != r["segment_kind"] or l["segment_kind"] != "source" or g["length"] != 100:
                continue
            key = (chrom, edge(l, True), edge(r, False))
            gap = gaps_at.get((chrom, pos))
            if (
                key in origins
                and gap
                and gap["end0"] == pos + 100
                and gap["object_id"] not in excluded
                and not g["evidence_ids"]
            ):
                input_joins[key] = (pos, gap["object_id"])
    starts_by_chr = defaultdict(list)
    for chrom, start in sorted(gaps_at):
        starts_by_chr[chrom].append(start)
    plans = []
    for chrom in sorted(paths):
        for i, pos, l, g, r in adjacencies(paths[chrom]):
            if l["segment_kind"] != "source" or r["segment_kind"] != "source" or g["length"] != 100:
                continue
            key = (chrom, edge(l, True), edge(r, False))
            if key not in input_joins or (stage == "step2" and g.get("origin_object_ids") != [input_joins[key][1]]):
                continue
            # Both ends need >=2 kb overlap plus >=2 kb retained outer flank.
            if min(l["length"], r["length"]) < 4000:
                stats["failed_projection"] += 1
                continue
            plans.append((chrom, i, key))
    if not plans:
        return finish()
    receipt = json.loads(workspace_join(root, "grt/checkpoints/donor_freeze.json").read_bytes())[
        "fingerprint_payload"
    ]
    inputs, matrix, matrix_sizes = _guideless_inputs_and_sizes(root, receipt)
    stamps = _load_repair_stamps(root, matrix=matrix)
    verified = set()
    workers = _dovetail_workers(threads)
    ref_row = read_single(workspace_join(root, "metadata/reference.tsv"))
    reference_path = workspace_join(root, ref_row["fasta_relpath"])
    reference_fai_path = (
        workspace_join(root, ref_row["fai_relpath"])
        if ref_row.get("fai_relpath")
        else reference_path.with_name(reference_path.name + ".fai")
    )
    wanted = defaultdict(set)
    table = defaultdict(list)
    for chrom, i, key in plans:
        for ds, q, _, _ in key[1:]:
            wanted[ds].add(q)
    table_tasks = [
        (ds, workspace_join(root, selection["evidence"][ds]["artifact"]), names)
        for ds, names in wanted.items()
    ]
    _verify_bound_files(
        [path for _, path, _ in table_tasks],
        inputs,
        stamps=stamps,
        verified=verified,
        workers=workers,
    )
    if len(table_tasks) > 1 and workers > 1:
        with ThreadPoolExecutor(max_workers=min(len(table_tasks), workers)) as pool:
            table_results = list(
                pool.map(lambda item: _scan_ref_table_paf(item[1], item[2]), table_tasks)
            )
    else:
        table_results = [_scan_ref_table_paf(path, names) for _, path, names in table_tasks]
    for (ds, _, _), rows_by_name in zip(table_tasks, table_results, strict=True):
        for name, rows in rows_by_name.items():
            table[ds, name].extend(rows)

    def _projection_hits(chrom, ds, seg):
        return [
            h
            for h in table[ds, seg["contig_name"]]
            if h["t"] == chrom and h["strand"] == seg["orientation"] and 30 <= h["mq"] <= 254
        ]

    active_plans = []
    for chrom, i, key in plans:
        path = paths[chrom]
        l, _g, r = path[i - 1 : i + 2]
        ds = l["dataset_name"]
        left_hits = _projection_hits(chrom, ds, l)
        right_hits = _projection_hits(chrom, ds, r)
        predicted = 0
        feasible = False
        for a in left_hits:
            for b in right_hits:
                if not a["c"] < b["c"] < a["d"] < b["d"]:
                    continue
                overlap = a["d"] - b["c"]
                # Never shrink the bounded remap's competition window. Only
                # primary, non-window projections can establish feasibility.
                predicted = max(predicted, overlap)
                if 1000 <= overlap <= 351000 and not any(h["window"] or h["secondary"] for h in (a, b)):
                    feasible = True
        if not feasible:
            stats["failed_projection"] += 1
            continue
        active_plans.append((chrom, i, key, predicted))
    stats["eligible"] = len(active_plans)
    if not active_plans:
        return finish()
    refs = _open_reference_fasta(
        bound_file(reference_path, inputs, stamps=stamps, verified=verified),
        fai_path=reference_fai_path,
    )
    authorization.assignment_policy.locus.reference = refs

    def process_batch(ordered_active):
        wanted_pairs = defaultdict(set)
        windows = defaultdict(set)
        endpoints = defaultdict(set)
        for chrom, _i, key, _predicted in ordered_active:
            _, left, right = key
            wanted_pairs[chrom, left[0]].add(frozenset((left[1], right[1])))
            endpoints[chrom].update((left[:2], right[:2]))
            for a in table[left[:2]]:
                for b in table[right[:2]]:
                    if a['t'] == b['t'] == chrom and a['c'] < b['c'] < a['d'] < b['d'] and 1000 <= a['d']-b['c'] <= 351000:
                        windows[chrom].add((b['c'], a['d']))
        incident, pair_rows, routes = _scan_matrix_evidence(
            root,
            matrix,
            endpoints,
            wanted_pairs,
            stamps=stamps,
            verified=verified,
            sizes=matrix_sizes,
            threads=workers,
        )
        rivals = rival_placements(
            root,
            selection,
            inputs,
            windows,
            stamps=stamps,
            verified=verified,
            threads=workers,
        )
        base_proofs = {}
        needed = []
        for idx, (chrom, i, key, predicted) in enumerate(ordered_active):
            path = paths[chrom]
            l, _g, r = path[i - 1 : i + 2]
            ds = l["dataset_name"]
            q = l["contig_name"]
            t = r["contig_name"]
            base = pair_rows[chrom, ds, frozenset((q, t))]
            local = {name: table[ds, name] for name in (q, t)}
            # A restored self PAF can prove geometry, but unknown secondary limits cannot prove offset uniqueness.
            route = routes.get((chrom, ds, frozenset((q, t))))
            proof = (
                verify_dovetail(
                    l, r, pair_hits=base, ref_hits=local, sources=sources, reference=refs, chromosome=chrom,
                    secondary_limit=authorization.assignment_policy.locus.secondary_limit(ds), rival_hits=rivals[chrom],
                    incident_hits=(*incident[chrom, (ds, q)], *incident[chrom, (ds, t)]),
                )
                if route and base
                else None
            )
            if proof:
                base_proofs[idx] = (proof, route)
            else:
                oid = input_joins[key][1]
                needed.append((idx, temporary / "dovetail" / oid, l, r, predicted))
        precomputed = {}
        if len(needed) > 1 and workers > 1:
            (temporary / "dovetail").mkdir(parents=True, exist_ok=True)
            with ThreadPoolExecutor(max_workers=min(len(needed), workers)) as pool:
                mapped_results = list(
                    pool.map(
                        lambda item: bounded_pair_records(item[1], minimap, item[2], item[3], sources, item[4]),
                        needed,
                    )
                )
            for item, res in zip(needed, mapped_results, strict=True):
                precomputed[item[0]] = res
        # Right to left keeps each pending gap index stable. Resolve final Q2 positions after all cuts.
        for idx, (chrom, i, key, predicted) in enumerate(ordered_active):
            path = paths[chrom]
            l, g, r = path[i - 1 : i + 2]
            ds = l["dataset_name"]
            q = l["contig_name"]
            t = r["contig_name"]
            base = pair_rows[chrom, ds, frozenset((q, t))]
            local = {name: table[ds, name] for name in (q, t)}
            oid = input_joins[key][1]
            directory = temporary / "dovetail" / oid
            mapped = []
            if idx in base_proofs:
                proof, route = base_proofs[idx]
                directory.mkdir(parents=True)
            else:
                if idx in precomputed:
                    mapped, route = precomputed[idx]
                else:
                    mapped, route = bounded_pair_records(directory, minimap, l, r, sources, predicted)
                if not mapped or len(mapped) >= 32:
                    stats["saturated" if mapped else "no_mapping"] += 1
                    continue
                proof = verify_dovetail(
                    l, r, pair_hits=[*base, *mapped], diagnostics=stats, ref_hits=local, sources=sources, reference=refs, chromosome=chrom,
                    secondary_limit=authorization.assignment_policy.locus.secondary_limit(ds), rival_hits=rivals[chrom],
                    incident_hits=(*incident[chrom, (ds, q)], *incident[chrom, (ds, t)]),
                )
            if not proof:
                stats["unverified"] += 1
                continue
            for seg in (l, r):
                k = (ds, seg["contig_name"])
                domain = (seg["source_start"] - 1, seg["source_end"])
                proof.setdefault("source_slices", []).append(
                    dict(source=k, domain=domain, sha256=sha256_interval(sources[k], *domain))
                )
            n = proof["right_span"]
            start = sum(s["length"] for s in path[:i])
            frozen_start = input_joins[key][0]
            if stage == "step1":
                # Never absorb a second Q0 gap object inside the discarded prefix.
                starts = starts_by_chr[chrom]
                following = bisect_right(starts, frozen_start)
                if following < len(starts) and starts[following] < frozen_start + 100 + n:
                    stats["blocked_cut"] += 1
                    continue
            proposed = path[:i] + [slice_segment(r, n, r["length"])] + path[i + 2 :]
            if authorization.rejoins(proposed):
                stats["blocked_cut"] += 1
                continue
            before = json_hash(q_rows_for_paths("late", [chrom], {chrom: path}))
            paths[chrom] = proposed
            proof.update(
                chr=chrom,
                origin=origins[key],
                left=l,
                right=r,
                gap=g,
                source_dataset=ds,
                source_contig=t,
                pre_edit_path_sha256=before,
                route=route,
                working_cut=[start, start + 100 + n],
                object_id=oid,
                reference_sha256=inputs[reference_path],
                full_reference_paf_sha256=inputs[workspace_join(root, selection["evidence"][ds]["artifact"])],
                pair_records=[*base, *mapped],
            )
            raw = directory / "witness.json"
            atomic_write_json(raw, proof)
            digest = sha256_file(raw)
            eid = stable_id(f"ev-{stage}-dovetail", digest)
            event_id = stable_id(f"{stage}-dovetail", [run_id, oid, digest])
            events.append(
                dict(
                    run_id=run_id,
                    event_id=event_id,
                    stage=stage,
                    chr=chrom,
                    object_id=oid,
                    action="correct_boundary",
                    status="accepted",
                    reason=DOVETAIL,
                    source=None,
                    source_card_key="",
                    final_path_segment_id="",
                    usage_ids=[],
                    evidence_ids=[eid],
                    q_before=dict(version=q_from, start=frozen_start + 1, end=frozen_start + 100 + n),
                    q_after=dict(version=q_to, start=start + 1, end=start + 1),
                    edit=dict(
                        operation="replace_interval",
                        input_coordinate_space=space,
                        input_start=start + 1,
                        input_end=start + 100 + n,
                        replacement_length=0,
                        replacement_kind="none",
                        replacement_sequence_sha256=sha256_bytes(b""),
                    ),
                    suppressed=dict(dataset=ds, contig=t, start=proof["discarded"][0], end=proof["discarded"][1]),
                )
            )
            row = dict.fromkeys(EVIDENCE_FIELDS, "")
            row.update(
                evidence_id=eid,
                stage=stage,
                evidence_type=DOVETAIL,
                status="accepted",
                q_version=q_from,
                target_chr=chrom,
                target_start=frozen_start + 1,
                target_end=frozen_start + 100 + n,
                tool="lgz",
                tool_version="1",
                preset=DOVETAIL,
                parameters_json=canonical_json({"witness_sha256": digest}),
                raw_artifact_relpath=f"grt/evidence/{stage}/" + raw.relative_to(temporary).as_posix(),
                raw_artifact_sha256=digest,
                coordinate_system="paf_0_based_half_open",
                projection_status="projected",
            )
            evidence.append(row)

    for batch in _dovetail_batches(active_plans):
        if stats["batches"]:
            stats["capped"] += len(batch)  # deferred beyond first batch, never discarded
        stats["batches"] += 1
        process_batch(batch)
    shifts = defaultdict(int)
    for e in reversed(events):
        e["q_after"]["start"] -= shifts[e["chr"]]
        e["q_after"]["end"] -= shifts[e["chr"]]
        shifts[e["chr"]] += e["edit"]["input_end"] - e["edit"]["input_start"] + 1
    return finish()
