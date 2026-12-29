"""Normalize native proposals without adopting an unproven whole-genome output.

DEGAP v2 native reports are 1-based inclusive; CGAT edit placement is 0-based half-open.
Exact anchors establish where an edit applies, not biological correctness.
"""
from __future__ import annotations

from collections import Counter
import re
from typing import Protocol

try:
    from lgz_core.splice import homologous
    from refinement_policy import MAX_FLANK_REPLACEMENT_BP, RAW_TIP_BP
    from refinement_short_island import diagnostic, short_island, SLIPPAGE, POLISHED
    from refinement_path import BLOCK, Edit, Gap, identity, slice_source, source_blocks
except ModuleNotFoundError:
    from .lgz_core.splice import homologous
    from .refinement_policy import MAX_FLANK_REPLACEMENT_BP, RAW_TIP_BP
    from .refinement_short_island import diagnostic, short_island, SLIPPAGE, POLISHED
    from .refinement_path import BLOCK, Edit, Gap, identity, slice_source, source_blocks

TANDEM_REPEAT_COLLAPSE = "suspect_tandem_repeat_collapse"
# A long native DEGAP assembly has already passed junction verification. This
# exemption is not a span certificate for an imported contig or another tool.
DEGAP_LONG_VERIFIED_FILL_MIN_BP = 20_000
MIN_COLLAPSE_CHECK_BP = 80
SHORT_COLLAPSE_MIN_FLANK_BP = 400
SHORT_COLLAPSE_TIP_BP = 2000
SHORT_COLLAPSE_MIN_FLANK_PAIR_SHARED = 0.45
SHORT_COLLAPSE_MIN_FILL_IN_FLANKS = 0.70
MAX_COLLAPSE_PERIOD = 60
COLLAPSE_FLANK_BP = 2000
MACRO_FLANK_BP = 5000
COLLAPSE_WINDOW_BP = 400
COLLAPSE_ANCHOR_BP = 250
MACRO_MIN_PERIOD = 13
MACRO_MAX_PERIOD = 5000
MACRO_MAX_DISTINCT_15MER_RATIO = 0.65
MACRO_HOMOGENIZED_DISTINCT_15MER_RATIO = 0.22
MACRO_EXACT_MATCH_FRACTION = 0.90
MACRO_MIN_COPIES = 2.5
_MAX_FULL_INSPECT_BP = 64000
_SAMPLE_SLICE_BP = 10000
_STR_COMP = str.maketrans("ACGT", "TGCA")


class Genome(Protocol):
    records: dict
    def fetch(self, name: str, start: int, end: int) -> bytes: ...


def exact_anchor(left: Genome, name: str, start: int, right: Genome, rname: str,
                 rstart: int, length: int) -> bool:
    for offset in range(0, length, BLOCK):
        size = min(BLOCK, length - offset)
        a = left.fetch(name, start + offset, start + offset + size).upper()
        b = right.fetch(rname, rstart + offset, rstart + offset + size).upper()
        if len(a) != size or a != b or b"N" in a:
            return False
    return True


def _overlap_lengths_ok(left_len: int, right_len: int) -> bool:
    return (type(left_len) is int and type(right_len) is int and right_len > 0
            and 95 * right_len <= 100 * left_len <= 105 * right_len)


def homologous_overlap(genome: Genome, name: str, lstart: int, rstart: int,
                       left_len: int, right_len: int, *, k: int = 21, min_identity: float = 0.94) -> bool:
    """Prove a forward negative gap using unique seeds, then bounded repeats on long overlaps."""
    if (type(lstart) is not int or type(rstart) is not int or lstart < 0 or rstart < 0
            or not _overlap_lengths_ok(left_len, right_len) or min(left_len, right_len) < 500):
        return False
    s1 = genome.fetch(name, lstart, lstart + left_len).upper()
    s2 = genome.fetch(name, rstart, rstart + right_len).upper()
    if len(s1) != left_len or len(s2) != right_len or b"N" in s1 or b"N" in s2:
        return False

    left_counts = Counter(s1[i:i + k] for i in range(len(s1) - k + 1))
    pos2 = {}
    for j in range(len(s2) - k + 1):
        hits = pos2.setdefault(s2[j:j + k], [])
        if len(hits) <= 4:  # Fifth hit disqualifies this seed; stop storing offsets.
            hits.append(j)

    def anchors(limit):
        # Descending j on equal i makes the increasing subsequence strict on
        # BOTH axes. A repeated seed cannot reuse one position four times.
        pairs = []
        for i in range(len(s1) - k + 1):
            km = s1[i:i + k]
            right = pos2.get(km)
            if right and len(right) <= limit and left_counts[km] <= limit:
                pairs.extend((i, j) for j in reversed(right))
        return pairs

    if _overlap_chain_proven(s1, s2, anchors(1), k, min_identity):
        return True
    return min(left_len, right_len) >= 2000 and _overlap_chain_proven(
        s1, s2, anchors(4), k, max(0.96, min_identity)
    )


def _overlap_chain_proven(s1, s2, anchors, k, min_identity):
    from bisect import bisect_left

    if len(anchors) < 8:
        return False
    min_len = min(len(s1), len(s2))
    tails: list[int] = []
    tail_idx: list[int] = []
    prev = [-1] * len(anchors)
    for idx, (_, j) in enumerate(anchors):
        p = bisect_left(tails, j)
        if p == len(tails):
            tails.append(j)
            tail_idx.append(idx)
        else:
            tails[p] = j
            tail_idx[p] = idx
        if p > 0:
            prev[idx] = tail_idx[p - 1]
    chain = []
    cur = tail_idx[-1]
    while cur >= 0:
        chain.append(anchors[cur])
        cur = prev[cur]
    chain.reverse()
    if len(chain) < 8:
        return False
    max_end_clip = min(500, max(80, min_len // 20))
    if chain[0][0] > max_end_clip and chain[0][1] > max_end_clip:
        return False
    if (len(s1) - (chain[-1][0] + k)) > max_end_clip and (len(s2) - (chain[-1][1] + k)) > max_end_clip:
        return False
    matches = 0
    total = 0
    # Leading segment before first anchor
    lead = min(chain[0][0], chain[0][1])
    if lead > 0:
        a_seg = s1[chain[0][0] - lead : chain[0][0]]
        b_seg = s2[chain[0][1] - lead : chain[0][1]]
        matches += sum(x == y for x, y in zip(a_seg, b_seg))
        total += lead
    for idx, (i, j) in enumerate(chain):
        matches += k
        total += k
        if idx + 1 < len(chain):
            ni, nj = chain[idx + 1]
            di, dj = ni - (i + k), nj - (j + k)
            if di < 0 or dj < 0:
                ov = max(-di, -dj)
                matches -= min(k, ov)
                total += abs(di - dj) - min(k, ov)  # count any unpaired bases as gaps
            elif di > 0 or dj > 0:
                span = max(di, dj)
                common = min(di, dj)
                if common > 0:
                    matches += sum(
                        x == y for x, y in zip(s1[i + k : i + k + common], s2[j + k : j + k + common])
                    )
                total += span
    tail = min(len(s1) - (chain[-1][0] + k), len(s2) - (chain[-1][1] + k))
    if tail > 0:
        a_seg = s1[chain[-1][0] + k : chain[-1][0] + k + tail]
        b_seg = s2[chain[-1][1] + k : chain[-1][1] + k + tail]
        matches += sum(x == y for x, y in zip(a_seg, b_seg))
        total += tail
    return 10 * total >= 9 * min_len and matches / total >= min_identity


def degap_proposal(row: dict, baseline: Genome, candidate: Genome, gaps: list[Gap], *,
                   source_dataset: str, native_job: str, artifact_sha256: str) -> tuple[Edit | None, str]:
    if diagnostic(row):
        return None, SLIPPAGE
    fields = ("gap_start", "gap_end", "gap_len", "left_flank_len", "right_flank_len",
              "replace_start", "replace_end", "replace_len")
    if any(type(row.get(field)) is not int for field in fields):
        return None, "invalid_native_coordinates"
    # Part2 writes start/end +1; Part3 forwards them unchanged despite its
    # stale "0-based" comments. Never infer coordinates from those comments or
    # accept a legacy controlled fixture by shifting to whichever gap matches.
    name, start, end = row.get("chromosome"), row["gap_start"] - 1, row["gap_end"]
    if name not in baseline.records:
        return None, "unknown_baseline_chromosome"
    length = baseline.records[name][0]
    left, right = row["left_flank_len"], row["right_flank_len"]
    if (not 0 <= start < end <= length or left <= 0 or right <= 0 or row["gap_len"] != end - start
            or row["replace_start"] != start - left + 1 or row["replace_end"] != end + right
            or row["replace_len"] != left + end - start + right or start < left or end + right > length):
        return None, "invalid_native_coordinates"
    covered = [gap for gap in gaps if gap.chromosome == name and start <= gap.start < gap.end <= end]
    intersecting = [gap for gap in gaps if gap.chromosome == name and start < gap.end and gap.start < end]
    if (not covered or covered != intersecting or covered[0].start != start or covered[-1].end != end):
        return None, "native_interval_does_not_identify_original_gaps"
    if row.get("filled") is not True:
        return None, "native_unfilled"
    if len(candidate.records) != 1:
        return None, "ambiguous_candidate_records"
    cname, (clength, *_) = next(iter(candidate.records.items()))
    if clength < max(left, right):
        return None, "candidate_shorter_than_anchors"
    if (not exact_anchor(baseline, name, start - left, candidate, cname, 0, left)
            or not exact_anchor(baseline, name, end, candidate, cname, clength - right, right)):
        return None, "native_anchors_do_not_reconstruct_baseline"
    bridge_length = clength - left - right
    if bridge_length < 0:
        # Candidate anchors overlap. Keep the original left source and remove the
        # duplicate beginning of the right source, instead of demanding a bridge.
        end -= bridge_length
        replacement = None
        method = "exact_anchors_overlap_closure"
    elif bridge_length == 0:
        replacement = None
        method = "exact_anchors_gap_deletion"
    else:
        replacement = {"dataset": source_dataset, "contig": cname,
                       "start": left + 1, "end": clength - right, "orientation": "+"}
        method = "exact_anchors_joint_repair" if len(covered) > 1 else "exact_anchors_gap_repair"
    # Extended overlap deletion must not silently consume another unidentified gap.
    affected = [gap for gap in gaps if gap.chromosome == name and start < gap.end and gap.start < end]
    if affected != covered:
        return None, "overlap_crosses_another_gap"
    if replacement is not None:
        different, informative = bridge_length != end - start, False
        for offset in range(0, bridge_length, BLOCK):
            size = min(BLOCK, bridge_length - offset)
            block = candidate.fetch(cname, left + offset, left + offset + size).upper()
            informative |= bool(block.strip(b"N"))
            if bridge_length == end - start:
                different |= block != baseline.fetch(name, start + offset, start + offset + size).upper()
        if not informative:
            return None, "candidate_has_no_filled_bases"
        if not different:
            return None, "candidate_does_not_change_baseline"
    edit_id = "degap-" + identity([name, start, end, native_job, artifact_sha256])[:24]
    evidence = {"method": method, "candidate_sha256": artifact_sha256,
                "native_gap_id": row.get("gap_id"), "native_coordinates": {key: row[key] for key in fields},
                "anchors": {"left_bp": left, "right_bp": right},
                "claim": "traceable native edit; not independent biological validation"}
    return Edit(edit_id, "degap", name, start, end, replacement, tuple(g.gap_id for g in covered),
                native_job, evidence), "accepted"


def _verified_overhang_trim(row: dict, side: str, cut: int) -> bool:
    """Allow a bounded non-homologous soft-clip overhang trim only with explicit read/consensus proof."""
    if not (RAW_TIP_BP < cut <= MAX_FLANK_REPLACEMENT_BP):
        return False
    proof = (row.get("flank_trim_proof") or {}).get(side)
    if (isinstance(proof, dict) and proof.get("trim") == cut
            and proof.get("authority") in ("reads", "independent_clips")):
        return True
    bridge = row.get("bridge")
    if not isinstance(bridge, dict):
        return False
    assessment = bridge.get("assessment")
    if not isinstance(assessment, dict):
        return False
    locus = assessment.get("locus_proof")
    return (
        bridge.get("bridge_method") == "spanning_read_consensus"
        and bridge.get("confidence_tier") == "multi_molecule"
        and type(bridge.get("support_reads")) is int
        and bridge["support_reads"] >= 2
        and bridge.get("polish_method") in POLISHED
        and assessment.get("decision") == "pass"
        and assessment.get("severe_dispersion") is False
        and isinstance(locus, dict)
        and isinstance(locus.get("molecules"), list)
        and len(locus["molecules"]) >= 2
    )


def degap_family_proposal(row, baseline, integration, full_candidate, gaps, *, source_dataset, native_job,
                          artifact_sha256, junction_policy, max_flank_replacement_bp=MAX_FLANK_REPLACEMENT_BP):
    """Require the sealed integration slice and intact anchors outside the junction.

    GAP coordinates remain 1-based inclusive; the new integrator's replace_*
    fields are 0-based inclusive. Native read support is recorded, not inferred
    from the full candidate or reinterpreted as an independent CGAT call.
    """
    if diagnostic(row):
        return None, SLIPPAGE
    fields = ("gap_start", "gap_end", "gap_len", "left_flank_len", "right_flank_len",
              "replace_start", "replace_end", "replace_len")
    if row.get("filled") is not True:
        return None, "native_unfilled"
    junction = row.get("junction")
    if (not isinstance(junction, dict) or not isinstance(junction.get("policy"), dict)
            or junction["policy"].get("version") != junction_policy
            or any(type(row.get(k)) is not int for k in fields)
            or any(type(junction.get(k)) is not int for k in ("left_replace_bases", "right_replace_bases",
                                                             "gap_length", "flank_length_delta", "overlap_trim"))):
        return None, "invalid_native_junction_coordinates"
    name = row.get("chromosome")
    if name not in baseline.records:
        return None, "unknown_baseline_chromosome"
    size = baseline.records[name][0]
    g0, g1 = row["gap_start"] - 1, row["gap_end"]
    left, right = row["left_flank_len"], row["right_flank_len"]
    lcut, rcut = junction["left_replace_bases"], junction["right_replace_bases"]
    start, end = g0 - lcut, g1 + rcut
    if (not 0 <= g0 - left <= start <= g0 < g1 <= end <= g1 + right <= size
            or not 0 <= lcut < left or not 0 <= rcut < right or row["gap_len"] != g1 - g0
            or (row["replace_start"], row["replace_end"], row["replace_len"]) != (start, end - 1, end - start)):
        return None, "invalid_native_junction_coordinates"
    distinct = [gap for gap in gaps if gap.chromosome == name and start < gap.end and gap.start < end]
    if not distinct or distinct[0].start != g0 or distinct[-1].end != g1:
        return None, "native_junction_does_not_identify_original_gaps"
    mode, gap_len = junction.get("mode"), junction["gap_length"]
    delta, trim = junction["flank_length_delta"], junction["overlap_trim"]
    if mode == "overlap":
        # Iterative junctions and direct bridges carry the left span in
        # different records. Legacy equal-span rows may omit it altogether.
        raw_bridge = row.get("bridge")
        if raw_bridge is not None and not isinstance(raw_bridge, dict):
            return None, "unproven_native_overlap"
        bridge = raw_bridge or {}
        raw_source = bridge.get("source")
        if raw_source is not None and not isinstance(raw_source, dict):
            return None, "unproven_native_overlap"
        source = raw_source or {}
        left_spans = [v for v in (junction.get("left_overlap"), source.get("left_overlap")) if v is not None]
        l_ov = left_spans[0] if left_spans else trim
        if (lcut != 0 or delta != 0 or not 0 < trim == rcut or gap_len != -trim
                or not _overlap_lengths_ok(l_ov, trim) or l_ov > left
                or any(type(v) is not int or v != l_ov for v in left_spans)):
            return None, "unproven_native_overlap"
        exact = l_ov == trim and exact_anchor(baseline, name, g0 - l_ov, baseline, name, g1, trim)
        if not exact and not homologous_overlap(baseline, name, g0 - l_ov, g1, l_ov, trim):
            return None, "unproven_native_overlap"
    elif (mode != "gap" or trim != 0 or min(gap_len, lcut + rcut + delta) < 0
          or max(lcut, rcut) > min(max_flank_replacement_bp, MAX_FLANK_REPLACEMENT_BP)):
        return None, "native_flank_replacement_exceeds_policy"
    if row.get('bridge') and mode == 'gap' and (lcut or rcut or delta):
        return None, 'bridge_must_preserve_original_flanks'
    bridge_len = lcut + rcut + gap_len + delta
    if len(full_candidate.records) != 1 or (integration is not None and len(integration.records) != 1):
        return None, "ambiguous_candidate_records"
    full_name, (full_length, *_) = next(iter(full_candidate.records.items()))
    a, b = left - lcut, right - rcut
    if (full_length != a + bridge_len + b
            or not exact_anchor(baseline, name, g0 - left, full_candidate, full_name, 0, a)
            or not exact_anchor(baseline, name, end, full_candidate, full_name, a + bridge_len, b)):
        return None, "native_junction_exterior_does_not_reconstruct_baseline"
    replacement = None
    if integration is not None:
        cname, (length, *_) = next(iter(integration.records.items()))
        if length != bridge_len or not exact_anchor(full_candidate, full_name, a, integration, cname, 0, length):
            return None, "native_integration_slice_disagrees_with_full_candidate"
        replacement = {"dataset": source_dataset, "contig": cname, "start": 1, "end": length, "orientation": "+"}
    elif bridge_len != 0:
        return None, "missing_native_junction_sequence"
    if mode == "gap" and max(lcut, rcut) > RAW_TIP_BP:
        # Check from each intact exterior towards the gap. Never borrow the
        # central gap fill or bases reserved for the other displaced flank.
        repaired = bridge_len - gap_len
        for side, cut, opposite, reverse in (("L", lcut, rcut, False), ("R", rcut, lcut, True)):
            if cut <= RAW_TIP_BP:
                continue
            span = min(cut + cut // 10, repaired - (opposite if opposite > RAW_TIP_BP else 0))
            if span <= 0:
                if _verified_overhang_trim(row, side, cut):
                    continue
                return None, "unproven_native_flank_replacement"
            if reverse:
                tip = baseline.fetch(name, g1, end)[::-1]
                donor = full_candidate.fetch(full_name, a + bridge_len - span, a + bridge_len)[::-1]
            else:
                tip = baseline.fetch(name, start, g0)
                donor = full_candidate.fetch(full_name, a, a + span)
            if not homologous(tip.decode(), donor.decode()) and not _verified_overhang_trim(row, side, cut):
                return None, "unproven_native_flank_replacement"
    method = "sealed_family_overlap" if mode == "overlap" else "sealed_family_junction"
    edit_id = "degap-" + identity([name, start, end, native_job, artifact_sha256])[:24]
    return Edit(edit_id, "degap", name, start, end, replacement, tuple(g.gap_id for g in distinct), native_job,
                {"method": method, "candidate_sha256": artifact_sha256, "native_gap_id": row.get("gap_id"),
                 **({"bridge": row["bridge"]} if "bridge" in row else {}),
                 "native_coordinates": {key: row[key] for key in fields}, "junction": junction,
                 "anchors": {"left_bp": a, "right_bp": b},
                 "claim": "traceable native edit; not independent biological validation"}), "accepted"


def exclude_conflicts(edits: list[Edit]) -> tuple[list[Edit], list[dict]]:
    """Reject every conflicting proposal; never prefer arbitrary file/list order."""
    conflicts = set()
    grouped = {}
    for index, edit in enumerate(edits):
        grouped.setdefault(edit.chromosome, []).append((index, edit))
    for group in grouped.values():
        active = []
        for index, edit in sorted(group, key=lambda item: (item[1].start, item[1].end)):
            active = [(i, item) for i, item in active if item.end > edit.start]
            for other_index, _ in active:
                conflicts.update((index, other_index))
            active.append((index, edit))
    return ([edit for index, edit in enumerate(edits) if index not in conflicts],
            [{"edit_id": edits[index].edit_id, "gap_ids": list(edits[index].gap_ids),
              "native_job": edits[index].native_job, "reason": "conflicting_native_proposals"}
             for index in sorted(conflicts)])


def preserve_joint_sources(edits, baseline, catalog, gaps, *, island_context=None):
    """Keep uniquely unchanged original islands inside a native merged-gap job."""
    from dataclasses import replace
    try:
        from refinement_native_trace import split_retained_islands, equal_regions, TraceError, UNSEPARABLE_FLANK
    except ModuleNotFoundError:
        from .refinement_native_trace import split_retained_islands, equal_regions, TraceError, UNSEPARABLE_FLANK
    accepted, rejected = [], []
    for edit in edits:
        if diagnostic(edit.evidence):
            rejected.append({"edit_id": edit.edit_id, "gap_ids": list(edit.gap_ids), "native_job": edit.native_job,
                             "reason": SLIPPAGE})
            continue
        if edit.replacement is None and (len(edit.gap_ids) > 1 or sum(
                g.chromosome == edit.chromosome and edit.start < g.end and g.start < edit.end for g in gaps) > 1):
            rejected.append({"edit_id": edit.edit_id, "gap_ids": list(edit.gap_ids), "native_job": edit.native_job,
                             "reason": UNSEPARABLE_FLANK})
            continue
        if len(edit.gap_ids) < 2:
            accepted.append(edit)
            continue
        source = edit.replacement
        class CandidateGenome:
            records = {edit.chromosome: (catalog.length(source["dataset"], source["contig"]),)}
            def fetch(self, name, a, b):
                if name != edit.chromosome:
                    raise TraceError("joint candidate chromosome differs")
                return catalog.fetch(source["dataset"], source["contig"], a, b)
        candidate = CandidateGenome()
        if source["orientation"] != "+":
            raise TraceError("DEGAP joint candidate must be in native forward orientation")
        try:
            parts = split_retained_islands(baseline, candidate, edit.chromosome,
                                          (edit.start, edit.end, source["start"] - 1, source["end"]), gaps)
        except TraceError as error:
            rejected.append({"edit_id": edit.edit_id, "gap_ids": list(edit.gap_ids),
                             "native_job": edit.native_job, "reason": str(error)})
            continue
        for start, end, left, right in parts:
            if end - start == right - left and equal_regions(baseline, edit.chromosome, start, candidate, left, end - start):
                continue
            gap_ids = tuple(gap.gap_id for gap in gaps if gap.chromosome == edit.chromosome and start < gap.end and gap.start < end)
            if not gap_ids or start >= end:
                raise TraceError("joint candidate split is not bound to an original gap")
            if len(gap_ids) > 1:
                detail = None
                if len(parts) == 1 and len(edit.gap_ids) == 2 and edit.tool == "degap":
                    original = [g for g in gaps if g.chromosome == edit.chromosome and start < g.end and g.start < end]
                    override, detail = short_island(edit, baseline, catalog, original, island_context)
                    if override is not None:
                        accepted.append(override)
                        continue
                rejected.append({"edit_id": edit.edit_id, "gap_ids": list(gap_ids), "native_job": edit.native_job,
                                 "chromosome": edit.chromosome, "baseline_interval": [start, end],
                                 "native_interval": [left, right], **({"island_reason": detail} if detail else {}), "reason": UNSEPARABLE_FLANK})
                continue
            replacement = None if left == right else {**source, "start": left + 1, "end": right}
            accepted.append(replace(edit, edit_id="degap-" + identity([edit.edit_id, start, end, left, right])[:24],
                                    start=start, end=end, replacement=replacement, gap_ids=gap_ids,
                                    evidence={**edit.evidence, "parent_native_edit_id": edit.edit_id,
                                              "unchanged_internal_islands_retained": True}))
    accepted, collapsed = filter_tandem_repeat_collapses(accepted, baseline, catalog)
    rejected.extend(collapsed)
    return accepted, rejected


def _canonical_5mer_counts(seq: str) -> Counter:
    raw = Counter(seq[i : i + 5] for i in range(len(seq) - 4))
    canon: Counter = Counter()
    for word, count in raw.items():
        rev = word.translate(_STR_COMP)[::-1]
        canon[word if word <= rev else rev] += count
    return canon


def _best_period_identity(seq: str, *, max_period: int = MAX_COLLAPSE_PERIOD) -> tuple[int, float, float]:
    """Return (best_period, periodic_self_identity, base_homogeneity) via bit-parallel shifts."""
    m = len(seq)
    if m == 0:
        return 0, 0.0, 0.0
    bg = sum((seq.count(base) / m) ** 2 for base in "ACGT")
    max_lag = min(max_period, m // 3)
    if max_lag < 1:
        return 0, 0.0, bg
    masks = [int.from_bytes(bytes(ch == base for ch in seq), "little") for base in "ACGT"]
    bit_count = getattr(int, "bit_count", None)
    best_lag, best_id = 0, -1.0
    for lag in range(1, max_lag + 1):
        shift = 8 * lag
        if bit_count is not None:
            matches = sum(bit_count(mask & (mask >> shift)) for mask in masks)
        else:
            matches = sum(bin(mask & (mask >> shift)).count("1") for mask in masks)
        ident = matches / (m - lag)
        # Prefer the smallest primitive period when multiples tie within 2%.
        if ident > best_id + 0.02:
            best_id, best_lag = ident, lag
    return best_lag, best_id, bg


def _window_repeat_metrics(seq: str, *, max_period: int = MAX_COLLAPSE_PERIOD) -> dict:
    m = len(seq)
    if m < 20:
        return {
            "length": m,
            "base_homogeneity": 0.0,
            "top10_5mer_fraction": 0.0,
            "distinct_15mer_ratio": 1.0,
            "best_period": 0,
            "best_period_identity": 0.0,
            "repetitive": False,
        }
    c5 = Counter(seq[i : i + 5] for i in range(m - 4))
    n5 = m - 4
    top10_5 = sum(v for _, v in c5.most_common(10)) / n5
    if m >= 15:
        n15 = m - 14
        u15 = len({seq[i : i + 15] for i in range(n15)}) / n15
    else:
        u15 = 1.0
    best_p, best_id, bg = _best_period_identity(seq, max_period=max_period)
    excess = best_id - bg
    is_rep = (
        bg >= 0.65
        or top10_5 >= 0.70
        or (1 <= best_p <= 12 and best_id >= 0.72 and (excess >= 0.25 or bg >= 0.45))
        or (13 <= best_p <= max_period and best_id >= 0.75 and excess >= 0.35)
    )
    return {
        "length": m,
        "base_homogeneity": bg,
        "top10_5mer_fraction": top10_5,
        "distinct_15mer_ratio": u15,
        "best_period": best_p,
        "best_period_identity": best_id,
        "repetitive": is_rep,
    }


def _sample_windows(seq: str, *, window_bp: int = COLLAPSE_WINDOW_BP, max_windows: int = 25) -> list[str]:
    n = len(seq)
    if n <= window_bp:
        return [seq]
    step = max(1, window_bp // 2)
    starts = list(range(0, n - window_bp + 1, step))
    if starts[-1] != n - window_bp:
        starts.append(n - window_bp)
    if len(starts) > max_windows:
        # Evenly pick max_windows indices including both ends.
        picked = sorted({int(round(i * (len(starts) - 1) / (max_windows - 1))) for i in range(max_windows)})
        starts = [starts[idx] for idx in picked]
    return [seq[s : s + window_bp] for s in starts]


def _bounded_sample_parts(seq: str) -> list[str]:
    n = len(seq)
    if n > 18000:
        mid = max(0, (n - 6000) // 2)
        return [seq[:6000], seq[mid : mid + 6000], seq[-6000:]]
    return [seq]


def sequence_repeat_profile(seq: str, *, max_period: int = MAX_COLLAPSE_PERIOD) -> dict:
    """Compute deterministic low-complexity, STR, and tandem-periodicity profile."""
    clean = seq.upper()
    n = len(clean)
    if n < 20:
        return {
            "length": n,
            "base_homogeneity": 0.0,
            "top10_5mer_fraction": 0.0,
            "distinct_5mer_ratio": 1.0,
            "distinct_15mer_ratio": 1.0,
            "repetitive_window_fraction": 0.0,
            "dominant_period": 0,
            "median_period_identity": 0.0,
            "median_period_excess": 0.0,
            "top_canon_5mers": (),
        }
    # For very long sequences, compute global k-mer stats on bounded left/mid/right slices.
    kmer_parts = _bounded_sample_parts(clean)
    c5: Counter = Counter()
    canon5: Counter = Counter()
    total5 = 0
    k15_set: set[str] = set()
    total15 = 0
    for part in kmer_parts:
        m = len(part)
        if m >= 5:
            pc5 = Counter(part[i : i + 5] for i in range(m - 4))
            c5.update(pc5)
            total5 += m - 4
            for word, count in pc5.items():
                rev = word.translate(_STR_COMP)[::-1]
                canon5[word if word <= rev else rev] += count
        if m >= 15:
            k15_set.update(part[i : i + 15] for i in range(m - 14))
            total15 += m - 14
    top10_5 = sum(v for _, v in c5.most_common(10)) / max(1, total5)
    u5 = len(c5) / max(1, min(1024, total5))
    u15 = len(k15_set) / max(1, total15) if total15 else 1.0
    sample_text = "".join(kmer_parts)
    bg_global = sum((sample_text.count(b) / len(sample_text)) ** 2 for b in "ACGT")

    windows = _sample_windows(clean)
    win_stats = [_window_repeat_metrics(w, max_period=max_period) for w in windows]
    rep_frac = sum(1 for w in win_stats if w["repetitive"]) / len(win_stats)
    periods = [w["best_period"] for w in win_stats if w["best_period"] > 0]
    if periods:
        dom_period = Counter(periods).most_common(1)[0][0]
    else:
        dom_period = 0
    ids_sorted = sorted(w["best_period_identity"] for w in win_stats)
    exc_sorted = sorted(w["best_period_identity"] - w["base_homogeneity"] for w in win_stats)
    med_id = ids_sorted[len(ids_sorted) // 2]
    med_exc = exc_sorted[len(exc_sorted) // 2]
    top_canon = tuple(word for word, _ in canon5.most_common(12))
    return {
        "length": n,
        "base_homogeneity": round(bg_global, 4),
        "top10_5mer_fraction": round(top10_5, 4),
        "distinct_5mer_ratio": round(u5, 4),
        "distinct_15mer_ratio": round(u15, 4),
        "repetitive_window_fraction": round(rep_frac, 4),
        "dominant_period": dom_period,
        "median_period_identity": round(med_id, 4),
        "median_period_excess": round(med_exc, 4),
        "top_canon_5mers": top_canon,
    }


def _is_clean_unique_window(seq: str) -> bool:
    if len(seq) < COLLAPSE_ANCHOR_BP:
        return False
    m = _window_repeat_metrics(seq)
    return (
        m["base_homogeneity"] < 0.45
        and m["top10_5mer_fraction"] < 0.35
        and m["distinct_15mer_ratio"] >= 0.80
        and m["best_period_identity"] < 0.65
    )


def _has_unique_end_anchors(seq: str, *, anchor_bp: int = COLLAPSE_ANCHOR_BP) -> bool:
    """Return True if both fill ends contain a >=250 bp anchor unique both locally and across the fill."""
    n = len(seq)
    if n < 2 * anchor_bp:
        return False
    step = max(1, anchor_bp // 2)
    left_zone = seq[: min(n // 2, 1000)]
    right_zone = seq[max(n // 2, n - 1000) :]

    def _zone_starts(zone: str) -> list[int]:
        if len(zone) < anchor_bp:
            return []
        starts = list(range(0, len(zone) - anchor_bp + 1, step))
        if starts[-1] != len(zone) - anchor_bp:
            starts.append(len(zone) - anchor_bp)
        return starts

    def _first_clean(zone: str, starts: list[int]) -> tuple[int, str] | None:
        for idx, s in enumerate(starts):
            w = zone[s : s + anchor_bp]
            if _is_clean_unique_window(w):
                return idx, w
        return None

    l_starts = _zone_starts(left_zone)
    l_first = _first_clean(left_zone, l_starts)
    if l_first is None:
        return False
    r_starts = _zone_starts(right_zone)
    r_first = _first_clean(right_zone, r_starts)
    if r_first is None:
        return False

    # A locally clean 250 bp window is NOT a valid unique anchor if its 15-mers
    # are repeated across the fill (e.g. a >=250 bp macro-satellite monomer array).
    k15_counts = Counter(
        part[i : i + 15]
        for part in _bounded_sample_parts(seq)
        for i in range(len(part) - 14)
    )

    def _is_globally_unique(win: str) -> bool:
        n15 = len(win) - 14
        if n15 <= 0:
            return False
        uniq = sum(1 for i in range(n15) if k15_counts[win[i : i + 15]] == 1)
        return (uniq / n15) >= 0.80

    def _zone_has_global_unique(zone: str, starts: list[int], first: tuple[int, str]) -> bool:
        first_idx, first_win = first
        if _is_globally_unique(first_win):
            return True
        for s in starts[first_idx + 1 :]:
            w = zone[s : s + anchor_bp]
            if _is_clean_unique_window(w) and _is_globally_unique(w):
                return True
        return False

    return _zone_has_global_unique(left_zone, l_starts, l_first) and _zone_has_global_unique(right_zone, r_starts, r_first)


def _extract_adjacent_acgt(flank_seq: str, side: str, max_bp: int) -> str:
    clean = flank_seq.upper()
    match = re.search(r"[ACGT]+$", clean) if side == "left" else re.match(r"[ACGT]+", clean)
    adj = match.group(0) if match else ""
    if not adj:
        return ""
    return adj[-max_bp:] if side == "left" else adj[:max_bp]


def _macro_period_match(parts: list[str], period: int) -> tuple[float, float]:
    """Return (mean_block_identity, high_block_fraction) at lag `period` with local indel tolerance."""
    tol = min(6, max(2, period // 250))
    valid_parts = [p for p in parts if len(p) >= period + 15]
    if not valid_parts:
        return 0.0, 0.0
    blocks_per_part = max(1, 24 // len(valid_parts))
    scores: list[float] = []
    for part in valid_parts:
        m = len(part)
        block_len = min(50, max(15, m - period - tol))
        eff_tol = min(tol, max(0, m - period - block_len))
        max_start = m - period - eff_tol - block_len
        if max_start < 0:
            continue
        if max_start == 0:
            starts = [0]
        else:
            n_pts = min(blocks_per_part, max_start + 1)
            if n_pts == 1:
                starts = [0]
            else:
                starts = [int(round(k * max_start / (n_pts - 1))) for k in range(n_pts)]
        offsets = [0]
        for d in range(1, eff_tol + 1):
            offsets.append(d)
            offsets.append(-d)
        for i in starts:
            a = part[i : i + block_len]
            best = 0
            base_j = i + period
            for off in offsets:
                j = base_j + off
                if j < 0 or j + block_len > m:
                    continue
                b = part[j : j + block_len]
                matches = sum(x == y for x, y in zip(a, b))
                if matches > best:
                    best = matches
                    if best == block_len:
                        break
            scores.append(best / block_len)
    if not scores:
        return 0.0, 0.0
    mean_id = sum(scores) / len(scores)
    high_frac = sum(1 for s in scores if s >= 0.70) / len(scores)
    return mean_id, high_frac


def _flank_shared_15mer_fraction(
    flank_seq: str,
    side: str,
    fill_rep_canon: set[str],
    fill_rep_both: set[str],
) -> float:
    if not fill_rep_canon:
        return 0.0
    adj = _extract_adjacent_acgt(flank_seq, side, MACRO_FLANK_BP)
    if len(adj) < 60:
        return 0.0
    rc_adj = adj.translate(_STR_COMP)[::-1]
    n15 = len(adj) - 14
    flank_both = {adj[i : i + 15] for i in range(n15)}
    flank_both.update(rc_adj[i : i + 15] for i in range(n15))
    fill_cov = len(fill_rep_canon & flank_both) / len(fill_rep_canon)

    tip_cov = 0.0
    tip = adj[-500:] if side == "left" else adj[:500]
    if len(tip) >= 100:
        tip_n15 = len(tip) - 14
        tip_hits = sum(1 for i in range(tip_n15) if tip[i : i + 15] in fill_rep_both)
        if tip_hits >= 45:
            tip_cov = tip_hits / tip_n15
    return max(fill_cov, tip_cov)


def _assess_macro_satellite(
    clean: str,
    left_flank: str,
    right_flank: str,
    *,
    distinct_15mer_ratio: float,
    base_homogeneity: float,
) -> dict:
    """Detect O(N) macro-satellite / long-monomer (>=13..5000 bp) tandem slippage."""
    empty = {
        "triggered": False,
        "macro_period": 0,
        "macro_copies": 0.0,
        "macro_match_fraction": 0.0,
        "flank_shared_15mer_fraction": 0.0,
    }
    n = len(clean)
    if n < MIN_COLLAPSE_CHECK_BP or distinct_15mer_ratio > MACRO_MAX_DISTINCT_15MER_RATIO:
        return empty

    parts = _bounded_sample_parts(clean)
    delta_counts = [0] * (MACRO_MAX_PERIOD + 1)
    last_pos: dict[str, int] = {}
    lp_get = last_pos.get
    rep_global: set[str] = set()
    rep_add = rep_global.add
    # Separate slice coordinates by a stride > MACRO_MAX_PERIOD so a single dict
    # tracks global repetition while preventing cross-slice spacing artifacts.
    part_stride = 100000
    for p_idx, part in enumerate(parts):
        m = len(part)
        if m < 15:
            continue
        base = p_idx * part_stride
        for i in range(m - 14):
            km = part[i : i + 15]
            pos = base + i
            prev = lp_get(km)
            if prev is not None:
                rep_add(km)
                delta = pos - prev
                if MACRO_MIN_PERIOD <= delta <= MACRO_MAX_PERIOD:
                    delta_counts[delta] += 1
            last_pos[km] = pos

    if len(rep_global) < 10:
        return empty

    nonzero_deltas = [
        (cnt, d)
        for d, cnt in enumerate(delta_counts)
        if cnt > 0 and n >= MACRO_MIN_COPIES * d
    ]
    if not nonzero_deltas:
        return empty
    nonzero_deltas.sort(reverse=True)
    top_deltas = [d for _, d in nonzero_deltas[:250]]

    scored_peaks: list[tuple[int, int]] = []
    for d in top_deltas:
        bin_r = 2 if d < 750 else 4
        lo = max(MACRO_MIN_PERIOD, d - bin_r)
        hi = min(MACRO_MAX_PERIOD, d + bin_r)
        weight = sum(delta_counts[lo : hi + 1])
        scored_peaks.append((weight, d))
    scored_peaks.sort(key=lambda item: (-item[0], item[1]))

    candidates: list[int] = []
    for _, d in scored_peaks:
        sep = max(6, d // 20)
        if all(abs(d - existing) > sep for existing in candidates):
            candidates.append(d)
            if len(candidates) >= 5:
                break
    primary = candidates[0]
    for div in (2, 3, 4):
        sub = round(primary / div)
        if sub >= MACRO_MIN_PERIOD and n >= MACRO_MIN_COPIES * sub:
            lo = max(MACRO_MIN_PERIOD, sub - 4)
            hi = min(MACRO_MAX_PERIOD, sub + 4)
            if any(delta_counts[lo : hi + 1]) and all(
                abs(sub - existing) > max(4, sub // 20) for existing in candidates
            ):
                candidates.append(sub)

    evaluated: list[tuple[int, float, float]] = []
    for p in candidates:
        mean_id, high_frac = _macro_period_match(parts, p)
        evaluated.append((p, mean_id, high_frac))

    passing = [
        (p, mean_id, high_frac)
        for p, mean_id, high_frac in evaluated
        if mean_id >= 0.72 and (mean_id - base_homogeneity) >= 0.35 and high_frac >= 0.70
    ]
    if passing:
        best_p, best_mean, best_high = max(passing, key=lambda item: (item[1], -item[0]))
        for q, q_mean, _ in sorted(passing, key=lambda item: item[0]):
            if q >= best_p:
                break
            mult = round(best_p / q)
            if mult >= 2 and abs(best_p - mult * q) <= max(2, mult * 2):
                if q_mean >= best_mean - 0.05 and q_mean >= 0.75:
                    best_p, best_mean = q, q_mean
                    break
        period_ok = True
    else:
        best_p, best_mean, _ = max(evaluated, key=lambda item: (item[1], -item[0]))
        period_ok = False

    copies = n / best_p if best_p > 0 else 0.0
    homogenized = (
        distinct_15mer_ratio <= MACRO_HOMOGENIZED_DISTINCT_15MER_RATIO
        or best_mean >= MACRO_EXACT_MATCH_FRACTION
    )
    if not period_ok or not homogenized:
        return {
            "triggered": False,
            "macro_period": best_p,
            "macro_copies": round(copies, 2),
            "macro_match_fraction": round(best_mean, 4),
            "flank_shared_15mer_fraction": 0.0,
        }

    fill_rep_canon: set[str] = set()
    fill_rep_both: set[str] = set(rep_global)
    for km in rep_global:
        rc = km.translate(_STR_COMP)[::-1]
        fill_rep_both.add(rc)
        fill_rep_canon.add(km if km <= rc else rc)

    left_shared = _flank_shared_15mer_fraction(left_flank, "left", fill_rep_canon, fill_rep_both)
    right_shared = _flank_shared_15mer_fraction(right_flank, "right", fill_rep_canon, fill_rep_both)
    flank_shared = max(left_shared, right_shared)

    flank_ok = (
        flank_shared >= 0.40
        or (distinct_15mer_ratio <= 0.12 and best_mean >= 0.75 and flank_shared >= 0.25)
    )
    return {
        "triggered": bool(flank_ok),
        "macro_period": best_p,
        "macro_copies": round(copies, 2),
        "macro_match_fraction": round(best_mean, 4),
        "flank_shared_15mer_fraction": round(flank_shared, 4),
    }


def _assess_flank(flank_seq: str, side: str, fill_top_canon: set[str], fill_period: int) -> dict:
    clean = flank_seq.upper()
    match = re.search(r"[ACGT]+$", clean) if side == "left" else re.match(r"[ACGT]+", clean)
    adj = match.group(0) if match else ""
    if len(adj) < 60:
        return {
            "length": len(adj),
            "repetitive": False,
            "shares_motif": False,
            "shared_5mer_fraction": 0.0,
            "top10_5mer_fraction": 0.0,
            "dominant_period": 0,
            "median_period_identity": 0.0,
        }
    tip = adj[-500:] if side == "left" else adj[:500]
    broad = adj[-COLLAPSE_FLANK_BP:] if side == "left" else adj[:COLLAPSE_FLANK_BP]
    candidates = [tip] if len(broad) == len(tip) else [tip, broad]

    best_rep = False
    best_shared_frac = 0.0
    best_top10 = 0.0
    best_period = 0
    best_pid = 0.0
    shares = False
    for sub in candidates:
        prof = sequence_repeat_profile(sub)
        sub_rep = (
            prof["repetitive_window_fraction"] >= 0.50
            or prof["top10_5mer_fraction"] >= 0.50
            or (prof["dominant_period"] > 0 and prof["median_period_identity"] >= 0.72 and prof["median_period_excess"] >= 0.25)
        )
        c5 = _canonical_5mer_counts(sub)
        total = max(1, sum(c5.values()))
        shared_frac = sum(v for k, v in c5.items() if k in fill_top_canon) / total if fill_top_canon else 0.0
        fp = prof["dominant_period"]
        period_compat = (
            fill_period > 0
            and fp > 0
            and (abs(fill_period - fp) <= 1 or fill_period % fp == 0 or fp % fill_period == 0)
        )
        sub_shares = sub_rep and (shared_frac >= 0.35 or (period_compat and shared_frac >= 0.20))
        best_rep = best_rep or sub_rep
        shares = shares or sub_shares
        if shared_frac > best_shared_frac:
            best_shared_frac = shared_frac
        if prof["top10_5mer_fraction"] > best_top10:
            best_top10 = prof["top10_5mer_fraction"]
        if prof["median_period_identity"] > best_pid:
            best_pid = prof["median_period_identity"]
            best_period = fp
    return {
        "length": len(adj),
        "repetitive": best_rep,
        "shares_motif": shares,
        "shared_5mer_fraction": round(best_shared_frac, 4),
        "top10_5mer_fraction": round(best_top10, 4),
        "dominant_period": best_period,
        "median_period_identity": round(best_pid, 4),
    }


def _has_certified_unique_span(edit: Edit) -> bool:
    """Recognize DEGAP span evidence for the repeat screen, not authority to trim flanks."""
    if edit.tool != "degap":
        return False
    ev = edit.evidence or {}
    if ev.get("method") == "short_island_bridge" and isinstance(ev.get("short_island_bridge"), dict):
        return True
    bridge = ev.get("bridge")
    if not isinstance(bridge, dict):
        return False
    if bridge.get("bridge_method") == "external_contig_bridge":
        # The adapter verifies the selected source interval against the sealed pool.
        # DirectBridge carries its two anchors here, not in a read locus_proof.
        source = bridge.get("source")
        if bridge.get("confidence_tier") != "assembly_dual_anchor" or not isinstance(source, dict):
            return False
        anchors = source.get("anchors")
        if not isinstance(anchors, list) or len(anchors) != 2 or not all(isinstance(a, dict) for a in anchors):
            return False
        both_exact = all(a.get("clip_mode") == "exact" for a in anchors)
        return all(
            type(a.get("bp")) is int
            and type(a.get("mapq")) is int and 20 <= a["mapq"] < 255  # 255 means unavailable
            and type(a.get("identity")) in (int, float) and 0.95 <= a["identity"] <= 1
            and (
                (a["mapq"] >= 30 and a["bp"] >= 2000 and a.get("clip_mode") in ("exact", "tolerant_clip"))
                or (both_exact and a["bp"] >= 4000)
            )
            for a in anchors
        )
    assessment = bridge.get("assessment")
    if not isinstance(assessment, dict):
        return False
    proof = assessment.get("locus_proof")
    return (
        bridge.get("bridge_method") == "spanning_read_consensus"
        and bridge.get("confidence_tier") == "multi_molecule"
        and type(bridge.get("support_reads")) is int
        and bridge["support_reads"] >= 2
        and bridge.get("polish_method") in POLISHED
        and assessment.get("decision") == "pass"
        and assessment.get("severe_dispersion") is False
        and isinstance(proof, dict)
        and isinstance(proof.get("molecules"), list)
        and len(proof["molecules"]) >= 2
    )


def _assess_short_tandem_flank_collapse(
    clean: str,
    left_flank: str,
    right_flank: str,
    *,
    tool: str = "",
) -> dict:
    """Catch extreme <MIN_COLLAPSE_CHECK_BP collapses bridging two homologous tandem flanks.

    Example: a gap inside an 18 kb macro-satellite array closed with only 45 bp
    (one partial monomer) and no multi-molecule unique-anchor spanning proof.
    Unique-DNA short gaps have near-zero flank-to-flank 15-mer sharing and exit in O(1).
    """
    n = len(clean)
    bypass = {
        "reject": False,
        "reason": None,
        "bypass": "below_min_length",
        "fill_length_bp": n,
        "tool": tool,
    }
    if n <= 0 or not left_flank or not right_flank:
        return bypass
    l_match = re.search(r"[ACGT]+$", left_flank.upper())
    r_match = re.match(r"[ACGT]+", right_flank.upper())
    left_adj = l_match.group(0)[-MACRO_FLANK_BP:] if l_match else ""
    right_adj = r_match.group(0)[:MACRO_FLANK_BP] if r_match else ""
    if len(left_adj) < SHORT_COLLAPSE_MIN_FLANK_BP or len(right_adj) < SHORT_COLLAPSE_MIN_FLANK_BP:
        return bypass

    left_tip = left_adj[-SHORT_COLLAPSE_TIP_BP:]
    right_tip = right_adj[:SHORT_COLLAPSE_TIP_BP]
    l_rc = left_tip.translate(_STR_COMP)[::-1]
    r_rc = right_tip.translate(_STR_COMP)[::-1]
    l_kmers = {left_tip[i : i + 15] for i in range(len(left_tip) - 14)}
    r_kmers = {right_tip[i : i + 15] for i in range(len(right_tip) - 14)}
    if not l_kmers or not r_kmers:
        return bypass
    l_both = l_kmers | {l_rc[i : i + 15] for i in range(len(l_rc) - 14)}
    r_both = r_kmers | {r_rc[i : i + 15] for i in range(len(r_rc) - 14)}
    l_in_r = sum(1 for km in l_kmers if km in r_both) / len(l_kmers)
    r_in_l = sum(1 for km in r_kmers if km in l_both) / len(r_kmers)
    flank_pair_shared = min(l_in_r, r_in_l)
    if flank_pair_shared < SHORT_COLLAPSE_MIN_FLANK_PAIR_SHARED:
        return bypass

    fill_in_flanks = 1.0
    if n >= 15:
        flank_all_both = {left_adj[i : i + 15] for i in range(len(left_adj) - 14)}
        flank_all_both.update(right_adj[i : i + 15] for i in range(len(right_adj) - 14))
        la_rc = left_adj.translate(_STR_COMP)[::-1]
        ra_rc = right_adj.translate(_STR_COMP)[::-1]
        flank_all_both.update(la_rc[i : i + 15] for i in range(len(la_rc) - 14))
        flank_all_both.update(ra_rc[i : i + 15] for i in range(len(ra_rc) - 14))
        fill_n15 = n - 14
        fill_hits = sum(1 for i in range(fill_n15) if clean[i : i + 15] in flank_all_both)
        fill_in_flanks = fill_hits / fill_n15
        if fill_in_flanks < SHORT_COLLAPSE_MIN_FILL_IN_FLANKS:
            return bypass

    junction = left_tip + clean + right_tip
    j_prof = sequence_repeat_profile(junction)
    j_intrinsic_str = (
        j_prof["repetitive_window_fraction"] >= 0.70
        and (j_prof["top10_5mer_fraction"] >= 0.65 or j_prof["base_homogeneity"] >= 0.65)
    )
    j_intrinsic_monomer = (
        j_prof["repetitive_window_fraction"] >= 0.70
        and 1 <= j_prof["dominant_period"] <= MAX_COLLAPSE_PERIOD
        and j_prof["median_period_identity"] >= 0.75
        and (
            (j_prof["dominant_period"] <= 12 and (j_prof["median_period_excess"] >= 0.25 or j_prof["base_homogeneity"] >= 0.45))
            or (j_prof["dominant_period"] >= 13 and j_prof["median_period_excess"] >= 0.40)
        )
    )
    if j_intrinsic_str or j_intrinsic_monomer:
        j_macro = {
            "triggered": False,
            "macro_period": 0,
            "macro_copies": 0.0,
            "macro_match_fraction": 0.0,
            "flank_shared_15mer_fraction": round(flank_pair_shared, 4),
        }
    else:
        j_macro = _assess_macro_satellite(
            junction,
            left_adj,
            right_adj,
            distinct_15mer_ratio=j_prof["distinct_15mer_ratio"],
            base_homogeneity=j_prof["base_homogeneity"],
        )

    if not (j_intrinsic_str or j_intrinsic_monomer or j_macro["triggered"]):
        return bypass

    return {
        "reject": True,
        "reason": TANDEM_REPEAT_COLLAPSE,
        "triggers": ["short_fill_tandem_flank_collapse"],
        "tool": tool,
        "fill_length_bp": n,
        "anchored_unique_ends": False,
        "flank_pair_shared_15mer_fraction": round(flank_pair_shared, 4),
        "fill_in_flanks_15mer_fraction": round(fill_in_flanks, 4),
        "macro_period": j_macro["macro_period"],
        "macro_copies": j_macro["macro_copies"],
        "macro_match_fraction": j_macro["macro_match_fraction"],
        "flank_shared_15mer_fraction": j_macro["flank_shared_15mer_fraction"],
    }


def assess_tandem_repeat_collapse(
    fill_seq: str,
    left_flank: str = "",
    right_flank: str = "",
    *,
    tool: str = "",
    certified_span: bool = False,
    external_contig_bridge: bool = False,
) -> dict:
    """Assess whether an inserted gap-fill sequence is an unverified tandem-repeat / STR collapse."""
    clean = fill_seq.upper()
    n = len(clean)
    if certified_span:
        return {"reject": False, "reason": None, "bypass": "certified_multi_read_span", "fill_length_bp": n, "tool": tool}
    if any(ch not in "ACGT" for ch in clean):
        return {"reject": False, "reason": None, "bypass": "contains_non_acgt", "fill_length_bp": n, "tool": tool}
    if tool == "degap" and not external_contig_bridge and n >= DEGAP_LONG_VERIFIED_FILL_MIN_BP:
        return {"reject": False, "reason": None, "bypass": "degap_long_verified_fill", "fill_length_bp": n, "tool": tool}
    if n < MIN_COLLAPSE_CHECK_BP:
        return _assess_short_tandem_flank_collapse(clean, left_flank, right_flank, tool=tool)

    anchored_unique_ends = _has_unique_end_anchors(clean)
    if anchored_unique_ends:
        return {
            "reject": False,
            "reason": None,
            "bypass": "anchored_unique_ends",
            "fill_length_bp": n,
            "anchored_unique_ends": True,
            "tool": tool,
        }

    prof = sequence_repeat_profile(clean)
    fill_top_canon = set(prof["top_canon_5mers"])
    l_info = _assess_flank(left_flank, "left", fill_top_canon, prof["dominant_period"])
    r_info = _assess_flank(right_flank, "right", fill_top_canon, prof["dominant_period"])

    rep_flanks = int(l_info["repetitive"]) + int(r_info["repetitive"])
    shared_flanks = int(l_info["shares_motif"]) + int(r_info["shares_motif"])

    # Trigger 1: Fill itself is overwhelmingly homopolymer / STR / tandem monomer.
    intrinsic_str = (
        prof["repetitive_window_fraction"] >= 0.70
        and (prof["top10_5mer_fraction"] >= 0.65 or prof["base_homogeneity"] >= 0.65)
    )
    intrinsic_monomer = (
        prof["repetitive_window_fraction"] >= 0.70
        and 1 <= prof["dominant_period"] <= MAX_COLLAPSE_PERIOD
        and prof["median_period_identity"] >= 0.75
        and (
            (prof["dominant_period"] <= 12 and (prof["median_period_excess"] >= 0.25 or prof["base_homogeneity"] >= 0.45))
            or (prof["dominant_period"] >= 13 and prof["median_period_excess"] >= 0.40)
        )
    )

    # Trigger 2: Tandem-flank slippage bridge (moderately noisy repeat fill flanked by same tandem motif).
    flank_slippage = (
        (prof["repetitive_window_fraction"] >= 0.50 or (prof["top10_5mer_fraction"] >= 0.50 and prof["distinct_15mer_ratio"] <= 0.65))
        and shared_flanks >= 1
        and (
            rep_flanks == 2
            or shared_flanks == 2
            or (
                prof["repetitive_window_fraction"] >= 0.60
                and any(
                    f["shares_motif"] and (f["top10_5mer_fraction"] >= 0.55 or f["median_period_identity"] >= 0.75)
                    for f in (l_info, r_info)
                )
            )
        )
    )

    # Trigger 3: Macro-satellite / long-monomer tandem slippage (13..5000 bp monomers).
    if intrinsic_str or intrinsic_monomer:
        macro_info = {
            "triggered": False,
            "macro_period": 0,
            "macro_copies": 0.0,
            "macro_match_fraction": 0.0,
            "flank_shared_15mer_fraction": 0.0,
        }
    else:
        macro_info = _assess_macro_satellite(
            clean,
            left_flank,
            right_flank,
            distinct_15mer_ratio=prof["distinct_15mer_ratio"],
            base_homogeneity=prof["base_homogeneity"],
        )

    triggers = []
    if intrinsic_str:
        triggers.append("intrinsic_str_or_low_complexity")
    if intrinsic_monomer:
        triggers.append("intrinsic_tandem_periodicity")
    if flank_slippage:
        triggers.append("shared_motif_tandem_flank_slippage")
    if macro_info["triggered"]:
        triggers.append("macro_satellite_tandem_slippage")

    reject = bool(triggers)
    return {
        "reject": reject,
        "reason": TANDEM_REPEAT_COLLAPSE if reject else None,
        "triggers": triggers,
        "tool": tool,
        "fill_length_bp": n,
        "anchored_unique_ends": False,
        "fill": {k: v for k, v in prof.items() if k != "top_canon_5mers"},
        "left_flank": l_info,
        "right_flank": r_info,
        "repetitive_flanks": rep_flanks,
        "shared_motif_flanks": shared_flanks,
        "macro_period": macro_info["macro_period"],
        "macro_copies": macro_info["macro_copies"],
        "macro_match_fraction": macro_info["macro_match_fraction"],
        "flank_shared_15mer_fraction": macro_info["flank_shared_15mer_fraction"],
    }


def _extract_fill_sample(replacement: dict, catalog) -> bytes:
    length = replacement["end"] - replacement["start"] + 1
    if length <= _MAX_FULL_INSPECT_BP:
        return b"".join(source_blocks(replacement, catalog)).upper()
    mid_offset = max(0, (length - _SAMPLE_SLICE_BP) // 2)
    slices = (
        slice_source(replacement, 0, _SAMPLE_SLICE_BP),
        slice_source(replacement, mid_offset, mid_offset + _SAMPLE_SLICE_BP),
        slice_source(replacement, length - _SAMPLE_SLICE_BP, length),
    )
    return b"".join(block.upper() for part in slices for block in source_blocks(part, catalog))


def filter_tandem_repeat_collapses(
    edits: list[Edit],
    baseline: Genome,
    catalog,
    *,
    tool: str | None = None,
    flank_bp: int = MACRO_FLANK_BP,
) -> tuple[list[Edit], list[dict]]:
    """Reject uncertified gap fills dominated by tandem repeats / microsatellites."""
    if not edits:
        return edits, []
    accepted, rejected = [], []
    for edit in edits:
        if edit.replacement is None:
            accepted.append(edit)
            continue
        fill_len = edit.replacement["end"] - edit.replacement["start"] + 1
        if fill_len <= 0 or _has_certified_unique_span(edit):
            accepted.append(edit)
            continue
        raw_fill = _extract_fill_sample(edit.replacement, catalog)
        if b"N" in raw_fill:
            accepted.append(edit)
            continue
        chrom = edit.chromosome
        chr_len = baseline.records[chrom][0]
        l_start = max(0, edit.start - flank_bp)
        r_end = min(chr_len, edit.end + flank_bp)
        left_flank = baseline.fetch(chrom, l_start, edit.start).upper().decode("ascii", "replace") if edit.start > l_start else ""
        right_flank = baseline.fetch(chrom, edit.end, r_end).upper().decode("ascii", "replace") if r_end > edit.end else ""
        ev = edit.evidence or {}
        bridge = ev.get("bridge")
        external_contig_bridge = bool(ev.get("assembly_bridge_source")) or (
            bridge is not None
            and (not isinstance(bridge, dict) or bridge.get("bridge_method") == "external_contig_bridge")
        )
        assessment = assess_tandem_repeat_collapse(
            raw_fill.decode("ascii", "replace"),
            left_flank,
            right_flank,
            tool=edit.tool if tool in (None, "", "degap") else tool,
            external_contig_bridge=external_contig_bridge,
        )
        if assessment["reject"]:
            assessment["fill_length_bp"] = fill_len
            entry = {
                "edit_id": edit.edit_id,
                "gap_ids": list(edit.gap_ids),
                "native_job": edit.native_job,
                "chromosome": chrom,
                "baseline_interval": [edit.start, edit.end],
                "reason": TANDEM_REPEAT_COLLAPSE,
                "collapse_metrics": assessment,
            }
            if "native_interval" in edit.evidence:
                entry["native_interval"] = edit.evidence["native_interval"]
            rejected.append(entry)
        else:
            accepted.append(edit)
    return accepted, rejected
