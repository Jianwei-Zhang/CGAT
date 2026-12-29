"""Composition of native, coordinate-explicit changes against one LGZ baseline.

A trace is checked against the actual native FASTA before any proposal is admitted.
Retained ranges remain LGZ sources, including negative-strand source fragments.
Every newly introduced range has a native job/source description; final FASTA is
still reconstructed by refinement_path, never copied from the native chromosome.
"""
from __future__ import annotations

import copy
from bisect import bisect_right
from collections import defaultdict
from dataclasses import replace
from pathlib import Path
import re

try:
    from refinement_path import BLOCK, Edit, PathError, identity, slice_source, source_blocks
except ModuleNotFoundError:
    from .refinement_path import BLOCK, Edit, PathError, identity, slice_source, source_blocks


FLANK_ANCHOR_BP = 31
MAX_WALKBACK_FLANK_BP = 3000
UNSEPARABLE_FLANK = "gap_and_flank_cannot_be_separated"
FLANK_RETAINED = "native_flank_change_not_independently_supported"


class TraceError(PathError):
    pass


class FlankAnchorError(TraceError):
    def __init__(self, side, detail):
        super().__init__(UNSEPARABLE_FLANK)
        self.diagnostic = {"side": side, "anchor_bp": FLANK_ANCHOR_BP, "detail": detail}


def retained(start, end, evidence=None):
    if not 0 <= start < end:
        raise TraceError("invalid retained native range")
    return {"kind": "baseline", "start": start, "length": end - start, "evidence": evidence or {}}


def inserted(source, evidence):
    return {"kind": "source", "length": source["end"] - source["start"] + 1,
            "source": source, "evidence": evidence}


def trace_slice(trace, start, end):
    rows, cursor = [], 0
    for piece in trace:
        stop = cursor + piece["length"]
        a, b = max(start, cursor), min(end, stop)
        if a < b:
            row = copy.deepcopy(piece)
            row["length"] = b - a
            if row["kind"] == "baseline":
                row["start"] += a - cursor
            elif row["kind"] == "source":
                row["source"] = slice_source(piece["source"], a - cursor, b - cursor)
            rows.append(row)
        cursor = stop
        if cursor >= end:
            break
    if sum(row["length"] for row in rows) != end - start:
        raise TraceError("native edit exceeds its preceding iteration")
    return rows


def apply_changes(trace, changes):
    """Each change is (start,end,replacement_pieces), in the preceding iteration."""
    length = sum(row["length"] for row in trace)
    result, cursor = [], 0
    for start, end, replacement in sorted(changes, key=lambda row: (row[0], row[1])):
        if not cursor <= start < end <= length:
            raise TraceError("native replacement coordinates overlap or exceed the input")
        result += trace_slice(trace, cursor, start)
        result += replacement
        cursor = end
    return result + trace_slice(trace, cursor, length)


def trace_blocks(trace, chromosome, baseline, catalog):
    for row in trace:
        if row["length"] <= 0:
            raise TraceError("zero-length native trace component")
        if row["kind"] == "baseline":
            yield from baseline.blocks(chromosome, row["start"], row["start"] + row["length"])
        elif row["kind"] == "source":
            yield from source_blocks(row["source"], catalog)
        elif row["kind"] == "gap":
            for offset in range(0, row["length"], BLOCK):
                yield b"N" * min(BLOCK, row["length"] - offset)
        else:
            raise TraceError("unknown native trace component")


def verify_trace(trace, chromosome, baseline, catalog, native):
    if sum(row["length"] for row in trace) != native.records[chromosome][0]:
        raise TraceError(f"native trace length does not reconstruct {chromosome}")
    cursor = 0
    for block in trace_blocks(trace, chromosome, baseline, catalog):
        expected = native.fetch(chromosome, cursor, cursor + len(block)).upper()
        if block.upper() != expected:
            raise TraceError(f"native trace sequence does not reconstruct {chromosome}:{cursor}")
        cursor += len(block)
    if cursor != native.records[chromosome][0]:
        raise TraceError("native trace source lengths are inconsistent")


def equal_regions(left, name, a, right, b, length):
    for offset in range(0, length, BLOCK):
        count = min(BLOCK, length - offset)
        if left.fetch(name, a + offset, a + offset + count).upper() != right.fetch(name, b + offset, b + offset + count).upper():
            return False
    return True


def trim_equal_ends(baseline, native, chromosome, a, b, x, y):
    """Retain unchanged flanks, even when a native replacement includes them."""
    while min(b - a, y - x) > 0:
        size = min(BLOCK, b - a, y - x)
        left = baseline.fetch(chromosome, a, a + size).upper()
        right = native.fetch(chromosome, x, x + size).upper()
        if left == right:
            a, x = a + size, x + size
            continue
        equal = next(i for i in range(size) if left[i] != right[i])
        a, x = a + equal, x + equal
        break
    while min(b - a, y - x) > 0:
        size = min(BLOCK, b - a, y - x)
        left = baseline.fetch(chromosome, b - size, b).upper()
        right = native.fetch(chromosome, y - size, y).upper()
        if left == right:
            b, y = b - size, y - size
            continue
        equal = next(i for i in range(size) if left[-1 - i] != right[-1 - i])
        b, y = b - equal, y - equal
        break
    return a, b, x, y


def unique_occurrence(genome, chromosome, start, end, pattern):
    """Search in bounded input blocks; memory is bounded by an internal island."""
    carry, found = b"", None
    for offset in range(start, end, BLOCK):
        block = genome.fetch(chromosome, offset, min(end, offset + BLOCK)).upper()
        data = carry + block
        origin, at = offset - len(carry), 0
        while True:
            at = data.find(pattern, at)
            if at < 0:
                break
            position = origin + at
            if found is not None and position != found:
                return "ambiguous"
            found = position
            at += 1
        carry = data[-(len(pattern) - 1):] if len(pattern) > 1 else b""
    return found


def split_retained_islands(baseline, native, chromosome, interval, gaps):
    a, b, x, y = interval
    affected = [gap for gap in gaps if gap.chromosome == chromosome and a < gap.end and gap.start < b]
    anchors = []
    for left, right in zip(affected, affected[1:]):
        start, end = left.end, right.start
        if not a <= start < end <= b or end - start > y - x:
            continue
        pattern = b"".join(baseline.blocks(chromosome, start, end)).upper()
        position = unique_occurrence(native, chromosome, x, y, pattern)
        if position == "ambiguous":
            raise TraceError("ambiguous unchanged internal island in joint native edit")
        if position is not None:
            if anchors and position < anchors[-1][3]:
                raise TraceError("native internal islands are reordered")
            anchors.append((start, end, position, position + len(pattern)))
    result, old, new = [], a, x
    for start, end, new_start, new_end in anchors:
        result.append((old, start, new, new_start))
        old, new = end, new_end
    result.append((old, b, new, y))
    return result


def exact_overlap_deletion(baseline, chromosome, left, right, gap):
    """Known sequence may be deleted only as an exact duplicate at a join."""
    if left == gap.start and right > gap.end:
        length = right - gap.end
        a, b = gap.start - length, gap.end
    elif right == gap.end and left < gap.start:
        length = gap.start - left
        a, b = left, gap.end
    else:
        return False
    if a < 0 or b + length > baseline.records[chromosome][0]:
        return False
    for offset in range(0, length, BLOCK):
        count = min(BLOCK, length - offset)
        old = baseline.fetch(chromosome, a + offset, a + offset + count).upper()
        other = baseline.fetch(chromosome, b + offset, b + offset + count).upper()
        if old != other or not old or old.strip(b"ACGT"):
            return False
    return True


def _anchor_positions(genome, chromosome, bounds, candidates):
    """Locate all candidate words in one scan, even for a long native fill."""
    width = FLANK_ANCHOR_BP
    start, end = bounds
    positions = {}
    for offset in range(start, end - width + 1, BLOCK):
        block = genome.fetch(chromosome, offset, min(end, offset + BLOCK + width - 1)).upper()
        for i in range(len(block) - width + 1):
            word = block[i:i + width]
            if word in candidates:
                positions[word] = None if word in positions else offset + i
    return positions


def _walkback(baseline, native, chromosome, side, adjacent, span, old_bounds, new_bounds, x, y):
    width = FLANK_ANCHOR_BP
    direction = -1 if side == "left" else 1
    outer = adjacent + direction * span
    start = max(old_bounds[0], min(adjacent, outer))
    stop = min(old_bounds[1], max(adjacent, outer) + width)
    flank = baseline.fetch(chromosome, start, stop).upper()
    candidates = {}
    for step in range(1, span + 1):
        anchor = adjacent + direction * step
        if not start <= anchor <= stop - width:
            break
        word = flank[anchor - start:anchor - start + width]
        if not word.strip(b"ACGT") and len(set(word)) > 1:
            candidates[word] = anchor
    if not candidates:
        raise FlankAnchorError(side, "native_anchor_absent")
    old = _anchor_positions(baseline, chromosome, old_bounds, candidates)
    new = _anchor_positions(native, chromosome, new_bounds, candidates)
    for word, anchor in candidates.items():  # insertion order: nearest first
        place = new.get(word)
        if old.get(word) != anchor or place is None:
            continue
        boundary = place + width if side == "left" else place
        if x <= boundary <= y:
            return anchor, place
    raise FlankAnchorError(side, "native_anchor_absent")


def gap_only_projection(baseline, native, chromosome, interval, affected, *, allow_walkback=True):
    """Project a gap and record decisions for any changed known flanks.

    A trace boundary or exact trimmed end is already placed. For a boundary
    covered by the native replacement, prefer a unique adjacent exact anchor.
    Only an absent (never ambiguous) anchor can move the cut into known bases.
    Do not align/guess a cut from the reported gap size.
    """
    left, right, begin, end = interval
    first, last = affected[0], affected[-1]
    if len(affected) != 1:
        # Known internal islands have already been split if uniquely recoverable.
        raise TraceError(UNSEPARABLE_FLANK)
    if begin == end and exact_overlap_deletion(baseline, chromosome, left, right, first):
        return interval, [], True
    lcut, rcut = max(left, first.start), min(right, last.end)
    x, y = begin, end
    flanks = []
    old_limit, new_limit = baseline.records[chromosome][0], native.records[chromosome][0]
    width = FLANK_ANCHOR_BP
    old_bounds = (max(0, left - width), min(old_limit, right + width))
    new_bounds = (max(0, begin - width), min(new_limit, end + width))
    for side, base_start, base_end, anchor_start in (
        ("left", left, lcut, lcut - width), ("right", rcut, right, rcut),
    ):
        if base_start == base_end:
            continue
        if not old_bounds[0] <= anchor_start <= old_bounds[1] - width:
            raise TraceError(UNSEPARABLE_FLANK)
        pattern = baseline.fetch(chromosome, anchor_start, anchor_start + width).upper()
        if (len(pattern) != width or pattern.strip(b"ACGT") or len(set(pattern)) == 1
                or unique_occurrence(baseline, chromosome, *old_bounds, pattern) != anchor_start):
            raise TraceError(UNSEPARABLE_FLANK)
        place = unique_occurrence(native, chromosome, *new_bounds, pattern)
        if place is None and allow_walkback:
            anchor_start, place = _walkback(baseline, native, chromosome, side, anchor_start,
                                            min(base_end - base_start, MAX_WALKBACK_FLANK_BP),
                                            old_bounds, new_bounds, x, y)
            if side == "left":
                lcut = anchor_start + width
                replaced = [lcut, base_end]
                base_end = lcut
            else:
                rcut = anchor_start
                replaced = [base_start, rcut]
                base_start = rcut
            flanks.append({"side": side, "decision": "bounded_flank_walkback",
                           "reason": "native_anchor_absent", "baseline_interval": replaced,
                           "flank_replaced_bp": replaced[1] - replaced[0],
                           "anchor": {"baseline_interval": [anchor_start, anchor_start + width],
                                      "native_interval": [place, place + width]}})
        if type(place) is not int:
            raise FlankAnchorError(side, "native_anchor_absent" if place is None else "native_anchor_not_unique")
        boundary = place + width if side == "left" else place
        if not begin <= boundary <= end:
            raise TraceError(UNSEPARABLE_FLANK)
        if side == "left":
            x, native_span = boundary, [begin, boundary]
        else:
            y, native_span = boundary, [boundary, end]
        if base_start == base_end and native_span[0] == native_span[1]:
            continue
        flanks.append({"side": side, "decision": "retained_lgz", "reason": FLANK_RETAINED,
                       "baseline_interval": [base_start, base_end], "native_interval": native_span,
                       "native_length_delta_bp": native_span[1] - native_span[0] - (base_end - base_start),
                       "anchor": {"baseline_interval": [anchor_start, anchor_start + width],
                                  "native_interval": [place, place + width]}})
    if x > y or (x == y and (lcut < first.start or rcut > last.end)):
        raise TraceError(UNSEPARABLE_FLANK)
    return (lcut, rcut, x, y), flanks, False


def normalized_edits(tool, traces, baseline, native, gaps, *, native_dataset, native_names, job):
    edits, rejected = [], []
    for chromosome, trace in traces.items():
        old_cursor, new_cursor, window_start, evidence = 0, 0, 0, []
        windows = []
        previous_anchor = None
        for row in trace:
            if row["kind"] == "baseline":
                if row["start"] < old_cursor:
                    raise TraceError("native retained baseline intervals are reordered or duplicated")
                if row["start"] != old_cursor or new_cursor != window_start:
                    windows.append(((old_cursor, row["start"], window_start, new_cursor),
                                    {"pieces": evidence, "left_anchor": previous_anchor, "right_anchor": row}))
                old_cursor = row["start"] + row["length"]
                new_cursor += row["length"]
                window_start, evidence, previous_anchor = new_cursor, [], row
            else:
                evidence.append(copy.deepcopy(row))
                new_cursor += row["length"]
        if old_cursor != baseline.records[chromosome][0] or window_start != new_cursor:
            windows.append(((old_cursor, baseline.records[chromosome][0], window_start, new_cursor),
                            {"pieces": evidence, "left_anchor": previous_anchor, "right_anchor": None}))
        for initial, proof in windows:
            a, b, x, y = trim_equal_ends(baseline, native, chromosome, *initial)
            if a == b and x == y:
                continue
            affected = [gap.gap_id for gap in gaps if gap.chromosome == chromosome and a < gap.end and gap.start < b]
            try:
                parts = split_retained_islands(baseline, native, chromosome, (a, b, x, y), gaps)
            except TraceError as error:
                rejected.append({"gap_ids": affected, "native_job": job, "reason": str(error),
                                 "chromosome": chromosome, "baseline_interval": [a, b], "native_interval": [x, y]})
                continue
            for part in parts:
                left, right, begin, end = trim_equal_ends(baseline, native, chromosome, *part)
                if left == right and begin == end:
                    continue
                if left == right and begin < end:
                    # A partial native extension can insert before/after retained
                    # Ns. Anchor it to one unchanged N so the existing replacement
                    # contract can represent it without losing the original gap.
                    for gap in gaps:
                        if gap.chromosome != chromosome or not gap.start <= left <= gap.end:
                            continue
                        if left < gap.end and end < native.records[chromosome][0] and native.fetch(chromosome, end, end + 1).upper() == b"N":
                            right, end = right + 1, end + 1
                            break
                        if left > gap.start and begin > 0 and native.fetch(chromosome, begin - 1, begin).upper() == b"N":
                            left, begin = left - 1, begin - 1
                            break
                part_gaps = [gap for gap in gaps if gap.chromosome == chromosome and left < gap.end and gap.start < right]
                gap_ids = tuple(gap.gap_id for gap in part_gaps)
                if not gap_ids or left >= right:
                    rejected.append({"gap_ids": list(gap_ids), "native_job": job, "chromosome": chromosome,
                                     "baseline_interval": [left, right], "native_interval": [begin, end],
                                     "reason": "native_change_not_bound_to_an_original_gap"})
                    continue
                flank_decisions, overlap = [], False
                if len(part_gaps) > 1 or left < part_gaps[0].start or part_gaps[0].end < right:
                    try:
                        (left, right, begin, end), flank_decisions, overlap = gap_only_projection(
                            baseline, native, chromosome, (left, right, begin, end), part_gaps,
                            allow_walkback=tool in ("tgsgapcloser", "lrgapcloser"))
                    except TraceError as error:
                        rejected.append({"gap_ids": list(gap_ids), "native_job": job, "chromosome": chromosome,
                                         "baseline_interval": [left, right], "native_interval": [begin, end],
                                         "reason": str(error),
                                         **({"boundary": error.diagnostic, "detail": error.diagnostic["detail"]}
                                            if isinstance(error, FlankAnchorError) else {})})
                        continue
                    if right - left == end - begin and equal_regions(baseline, chromosome, left, native, begin, end - begin):
                        rejected.append({"gap_ids": list(gap_ids), "native_job": job, "chromosome": chromosome,
                                         "reason": "projected_gap_unchanged", "flank_decisions": flank_decisions})
                        continue
                replacement = None if begin == end else {"dataset": native_dataset, "contig": native_names[chromosome],
                                                          "start": begin + 1, "end": end, "orientation": "+"}
                eid = tool + "-" + identity([job, chromosome, left, right, begin, end])[:24]
                edits.append(Edit(eid, tool, chromosome, left, right, replacement, gap_ids, job,
                                  {"method": "validated_native_trace", "native_interval": [begin, end],
                                   "native_trace": proof, "original_native_window": list(initial),
                                   "unchanged_internal_islands_retained": len(parts) > 1,
                                   **({"flank_decisions": flank_decisions} if flank_decisions else {}),
                                   **({"exact_duplicate_overlap": True} if overlap else {}),
                                   "claim": "traceable native modification; not independent biological validation"}))
    merged = []
    for edit in sorted(edits, key=lambda e: (e.chromosome, e.start, e.end)):
        if merged and merged[-1].chromosome == edit.chromosome and edit.start < merged[-1].end:
            previous = merged.pop()
            left, right = min(previous.start, edit.start), max(previous.end, edit.end)
            begin = min(previous.evidence["native_interval"][0], edit.evidence["native_interval"][0])
            end = max(previous.evidence["native_interval"][1], edit.evidence["native_interval"][1])
            source = None if begin == end else {"dataset": native_dataset, "contig": native_names[edit.chromosome],
                                               "start": begin + 1, "end": end, "orientation": "+"}
            evidence = {"method": "composed_native_trace_insertions", "native_interval": [begin, end],
                        "parents": [previous.evidence, edit.evidence]}
            decisions = previous.evidence.get("flank_decisions", []) + edit.evidence.get("flank_decisions", [])
            if decisions:
                evidence["flank_decisions"] = decisions
            merged.append(replace(previous, edit_id=tool + "-" + identity([job, edit.chromosome, left, right, begin, end])[:24],
                                  start=left, end=right, replacement=source,
                                  gap_ids=tuple(dict.fromkeys(previous.gap_ids + edit.gap_ids)), evidence=evidence))
        else:
            merged.append(edit)
    return merged, rejected


CLOSED_GAP_POLICY = "closed_original_gaps_only"
UNANCHORED_PARTIAL_CLOSURE = "unanchored_partial_closure"


def lr_pieces_anchored(pieces) -> bool:
    """Return False when LR_Gapcloser pieces leave an outer flank or internal seam unanchored."""
    annotated = [p for p in pieces if isinstance(p.get("evidence"), dict) and "lr_anchored_flanks" in p["evidence"]]
    if not annotated:
        return True
    if len(annotated) != len(pieces) or any(p.get("kind") == "gap" for p in pieces):
        return False
    anchors = [(bool(p["evidence"]["lr_anchored_flanks"].get("left")),
                bool(p["evidence"]["lr_anchored_flanks"].get("right"))) for p in annotated]
    if not anchors[0][0] or not anchors[-1][1]:
        return False
    return all(anchors[i][1] or anchors[i + 1][0] for i in range(len(anchors) - 1))


def _lr_evidence_anchored(evidence) -> bool:
    if not isinstance(evidence, dict):
        return True
    if "parents" in evidence:
        return all(_lr_evidence_anchored(parent) for parent in evidence["parents"])
    native_trace = evidence.get("native_trace")
    if isinstance(native_trace, dict) and isinstance(native_trace.get("pieces"), list):
        return lr_pieces_anchored(native_trace["pieces"])
    return True


def filter_unanchored_lr_edits(edits, *, tool):
    """Reject LR_Gapcloser close1/close2 fills that erased Ns without anchoring both flanks."""
    if tool != "lrgapcloser" or not edits:
        return edits, []
    links = defaultdict(list)
    for i, edit in enumerate(edits):
        for gid in edit.gap_ids:
            links[gid].append(i)
    kept, rejected, seen = set(), [], set()
    for i, edit in enumerate(edits):
        if i in seen:
            continue
        queue, indices, comp_gaps = [i], set(), set()
        while queue:
            idx = queue.pop()
            if idx in indices:
                continue
            indices.add(idx)
            for gid in edits[idx].gap_ids:
                comp_gaps.add(gid)
                for neighbor in links[gid]:
                    if neighbor not in indices:
                        queue.append(neighbor)
        seen.update(indices)
        comp_edits = [edits[idx] for idx in sorted(indices)]
        if all(_lr_evidence_anchored(item.evidence) for item in comp_edits):
            kept.update(indices)
        else:
            rejected.append({
                "gap_ids": sorted(comp_gaps),
                "native_job": comp_edits[0].native_job,
                "chromosome": comp_edits[0].chromosome,
                "baseline_interval": [min(item.start for item in comp_edits), max(item.end for item in comp_edits)],
                "native_interval": [min(item.evidence["native_interval"][0] for item in comp_edits),
                                    max(item.evidence["native_interval"][1] for item in comp_edits)],
                "reason": UNANCHORED_PARTIAL_CLOSURE,
            })
    return [edit for i, edit in enumerate(edits) if i in kept], rejected


def closed_gap_edits(edits, gaps, catalog, *, tool):
    """Decide on original N runs, not individual reads, native rounds or replacement lengths.

    Edits are already trace-validated, projected onto the LGZ baseline and normalized.
    Connected edits/gaps are indivisible unless normalization has already proved a split.
    """
    by_chr, by_gap, links = defaultdict(list), {}, defaultdict(list)
    for gap in gaps:
        by_chr[gap.chromosome].append(gap)
        by_gap[gap.gap_id] = gap
    for rows in by_chr.values():
        rows.sort(key=lambda g: g.start)
    ends = {chrom: [g.end for g in rows] for chrom, rows in by_chr.items()}
    covered, previous_end = defaultdict(int), {}
    for i, edit in sorted(enumerate(edits), key=lambda pair: (pair[1].chromosome, pair[1].start)):
        chrom = edit.chromosome
        if edit.tool != tool or edit.start < previous_end.get(chrom, 0) or edit.end <= edit.start:
            raise TraceError("invalid or overlapping normalized gap edits")
        previous_end[chrom] = edit.end
        rows = by_chr[chrom]
        pos = bisect_right(ends.get(chrom, []), edit.start)
        affected = []
        while pos < len(rows) and rows[pos].start < edit.end:
            gap = rows[pos]
            affected.append(gap.gap_id)
            covered[gap.gap_id] += min(gap.end, edit.end) - max(gap.start, edit.start)
            links[gap.gap_id].append(i)
            pos += 1
        if not affected or sorted(affected) != sorted(edit.gap_ids):
            raise TraceError("gap candidate does not identify its original gaps")

    kept, withheld, seen = set(), [], set()
    for gid in links:
        if gid in seen:
            continue
        queue, component, indices = [gid], set(), set()
        while queue:
            key = queue.pop()
            if key in component:
                continue
            component.add(key)
            for i in links[key]:
                if i not in indices:
                    indices.add(i)
                    queue.extend(edits[i].gap_ids)
        seen.update(component)
        untouched_n = sum(by_gap[key].end - by_gap[key].start - covered[key] for key in component)
        replacement_n = sum(block.count(b"N") for i in indices if edits[i].replacement is not None
                            for block in source_blocks(edits[i].replacement, catalog))
        if untouched_n == 0 and replacement_n == 0:
            kept.update(indices)
        else:
            withheld.append({"reason": "incomplete_gap_kept_original", "gap_ids": sorted(component),
                             "residual_n_bp": untouched_n + replacement_n,
                             "edits": [{"edit_id": edits[i].edit_id, "native_job": edits[i].native_job,
                                        "baseline_interval": [edits[i].start, edits[i].end],
                                        "replacement": edits[i].replacement} for i in sorted(indices)]})
    return [edit for i, edit in enumerate(edits) if i in kept], withheld
