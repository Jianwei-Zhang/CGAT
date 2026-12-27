from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import tempfile
from collections import defaultdict
from itertools import takewhile
from pathlib import Path
from typing import Iterable

from .common import *
from .stage_schema import *
from .stage_io import *
from .flank_pairs import DonorGaps, RejectionTable, RightEvidence, PairIndex

REFILL_ADMISSION = dict(policy="paired_cigar_v2", min_identity=0.90, seam_bp=100,
                        max_trim_bp=100, max_trim_fraction=0.01, intact_flush=True)


def probe_edit(frame, row):
    from copy import copy
    # Test equal rivals against the same live occupancy, without committing
    # either one. Only the four append-only ledgers of EditFrame are mutable.
    probe = copy(frame)
    for name in ("edits", "targets", "removals", "additions"):
        ledger = getattr(frame, name)
        setattr(probe, name, defaultdict(list, {k: list(v) for k, v in ledger.items()}))
    return probe.try_accept(dict(row))


def paired_cigar(line):
    """Parse one DNA cg tag; PAF endpoints alone cannot authorize a splice."""
    from .structural_support import paf_fields

    if sum(field.startswith("cg:") for field in line.split("\t")[12:]) != 1:
        raise ValueError("missing or duplicate cg")
    h = paf_fields(line)
    exact = sum(n for n, op in h["ops"] if op == "=")
    possible = exact + sum(n for n, op in h["ops"] if op == "M")
    if (h["k"] != sum(n for n, _ in h["ops"]) or not exact <= h["m"] <= possible
            or not any(op in "M=X" for _, op in h["ops"])):
        raise ValueError("inconsistent alignment columns")
    return h


def refill_flank_rejection(row, query, donor, *, strict=True):
    """Replay a flank in increasing donor coordinates, checking the actual cut base."""
    from .structural_support import project_edge

    try:
        h = paired_cigar(row.get("raw", ""))
    except ValueError:
        return "refill_cigar_invalid"
    if ((h["q"], h["t"], h["qn"], h["tn"], h["strand"], h["a"], h["b"], h["c"], h["d"]) !=
            (row["query"], row["target"], len(query), len(donor), row["strand"],
             row["qstart"], row["qend"], row["tstart"], row["tend"])):
        return "refill_cigar_invalid"
    left = row["side"] == "L"
    trim = len(query) - h["b"] if left else h["a"]
    if trim > min(REFILL_ADMISSION["max_trim_bp"], len(query) * REFILL_ADMISSION["max_trim_fraction"]):
        return "refill_excessive_flank_trim"
    if strict and trim:
        return "refill_nonflush_crossing_gap"
    floor = REFILL_ADMISSION["min_identity"]
    if h["m"] < floor * h["k"]:
        return "refill_low_identity"
    # On minus the left inner base is the *first* donor base, not the last.
    at_end = left == (h["strand"] == "+")
    base = h["b"] - 1 if left else h["a"]
    edge = h["d"] - 1 if at_end else h["c"]
    seam = REFILL_ADMISSION["seam_bp"]
    ops = h["ops"]
    inner_ops = reversed(ops) if at_end else iter(ops)
    if (project_edge(h, base) != edge or
            sum(n for n, _ in takewhile(lambda item: item[1] in "M=X", inner_ops)) < seam):
        return "refill_cigar_invalid"
    q = query[h["a"]:h["b"]].upper()
    if h["strand"] == "-":
        q = reverse_complement(q)
    t = donor[h["c"]:h["d"]].upper()
    inner = slice(-seam, None) if at_end else slice(None, seam)
    if q[inner] != t[inner] or re.search("[^ACGT]", q[inner]):
        return "refill_seam_mismatch"
    i = j = paired = matches = 0
    for n, op in ops:
        if op in "M=X":
            paired += n
            equal = sum(a == b and a in "ACGT" for a, b in zip(q[i:i+n], t[j:j+n]))
            if (op == "=" and equal != n) or (op == "X" and equal):
                return "refill_cigar_invalid"
            matches += equal
        if op != "D":
            i += n
        if op != "I":
            j += n
    if paired < MIN_ALIGNMENT_LENGTH:
        return "refill_insufficient_paired_columns"
    if matches < floor * h["k"]:
        return "refill_low_identity"
    if h["m"] > matches:
        return "refill_cigar_invalid"
    return ""

def build_flanks(
    q_version: str,
    chromosome_order: list[str],
    records: dict[str, str],
) -> tuple[list[tuple[str, str]], list[dict[str, object]], dict[str, tuple[dict[str, object], str]]]:
    fasta_records: list[tuple[str, str]] = []
    gaps: list[dict[str, object]] = []
    query_map: dict[str, tuple[dict[str, object], str]] = {}
    for chromosome in chromosome_order:
        sequence = records[chromosome]
        runs = gap_objects(chromosome, q_version, sequence)
        for i, gap in enumerate(runs):
            start, end = gap["start0"], gap["end0"]
            lower = runs[i - 1]["end0"] if i else 0
            upper = runs[i + 1]["start0"] if i + 1 < len(runs) else len(sequence)
            left = sequence[max(lower, start - FLANK_LENGTH):start]
            right = sequence[end:min(upper, end + FLANK_LENGTH)]
            invalid_reason = ""
            if not left or not right:
                invalid_reason = "missing_terminal_flank"
            elif (i and start - lower < MIN_ALIGNMENT_LENGTH) or (
                    i + 1 < len(runs) and upper - end < MIN_ALIGNMENT_LENGTH):
                invalid_reason = "neighbor_gap_in_flank"
            gap["invalid_flank_reason"] = invalid_reason
            gaps.append(gap)
            if invalid_reason:
                continue
            for side, flank in (("L", left), ("R", right)):
                query_name = f"flank__{gap['object_id']}__{side}"
                fasta_records.append((query_name, flank))
                query_map[query_name] = (gap, side)
    return fasta_records, gaps, query_map

def iter_paf(
    path: Path,
    query_map: dict[str, tuple[dict[str, object], str]],
    target_lengths: dict[str, int],
) -> Iterable[dict[str, object]]:
    with path.open(encoding="utf-8") as handle:
        for line_number, raw_line in enumerate(handle, start=1):
            line = raw_line.rstrip("\n")
            if not line:
                continue
            fields = line.split("\t")
            if len(fields) < 12:
                fail(f"invalid Step1 PAF row at {path}:{line_number}")
            query, strand, target = fields[0], fields[4], fields[5]
            if query not in query_map:
                fail(f"Step1 PAF has unknown flank query at {path}:{line_number}: {query}")
            if target not in target_lengths:
                fail(f"Step1 PAF has unknown D0 target at {path}:{line_number}: {target}")
            if strand not in {"+", "-"}:
                fail(f"Step1 PAF has invalid strand at {path}:{line_number}")
            try:
                qlen, qstart, qend = map(int, (fields[1], fields[2], fields[3]))
                tlen, tstart, tend = map(int, (fields[6], fields[7], fields[8]))
                matches, block_length, mapq = map(int, (fields[9], fields[10], fields[11]))
            except ValueError:
                fail(f"Step1 PAF has non-integer core fields at {path}:{line_number}")
            if not (0 <= qstart < qend <= qlen and 0 <= tstart < tend <= tlen):
                fail(f"Step1 PAF has invalid coordinates at {path}:{line_number}")
            if tlen != target_lengths[target] or block_length < 1 or matches < 0 or matches > block_length:
                fail(f"Step1 PAF has inconsistent lengths at {path}:{line_number}")
            gap, side = query_map[query]
            if not gap.get("refill_admission") and not any(field.startswith("cg:Z:") for field in fields[12:]):
                fail(f"Step1 PAF row lacks the required -c CIGAR tag at {path}:{line_number}")
            yield {
                "line_number": line_number,
                "raw": line,
                "query": query,
                "side": side,
                "object_id": gap["object_id"],
                "chr": gap["chr"],
                "qlen": qlen,
                "qstart": qstart,
                "qend": qend,
                "strand": strand,
                "target": target,
                "tstart": tstart,
                "tend": tend,
                "matches": matches,
                "block_length": block_length,
                "mapq": mapq,
                "identity": matches / block_length,
            }

def validate_paf(path, query_map, target_lengths):
    for _ in iter_paf(path, query_map, target_lengths):
        pass

def parse_paf(path, query_map, target_lengths) -> list[dict[str, object]]:
    return list(iter_paf(path, query_map, target_lengths))

def member_source_interval(member: dict[str, str], local_start: int, local_end: int) -> tuple[int, int]:
    if member["orientation"] == "+":
        return int(member["source_start"]) + local_start - 1, int(member["source_start"]) + local_end - 1
    return int(member["source_end"]) - local_end + 1, int(member["source_end"]) - local_start + 1

def build_candidates(
    stage: str,
    paf_rows: list[dict[str, object]],
    gaps: list[dict[str, object]],
    members_by_record: dict[str, dict[str, str]],
    donor_records: dict[str, str],
    fragments_by_record: dict[str, list[dict[str, str]]] | None = None,
    *,
    max_fill_length: int = MAX_FILL_LENGTH,
    rejection_table: RejectionTable | None = None,
    defer_fills: bool = False,
    refill_queries: dict[str, str] | None = None,
    candidate_sink=None, paf_bindings=None,
    corrected_gap_ids: frozenset[str] = frozenset(),
) -> tuple[list[dict[str, object]], RejectionTable]:
    """Keep legacy encounter order without allocating a dictionary per rejected pair.

    Production passes the stage-owned evidence file and defers sequence copies
    until arbitration. Direct callers can still request concrete candidate bases.
    """
    table = rejection_table if rejection_table is not None else RejectionTable(REJECTION_FIELDS)
    candidates = []
    with table.open("ab") as out:
        groups = defaultdict(list) if candidate_sink is None else candidate_sink
        for row in paf_rows:
            if int(row["block_length"]) < MIN_ALIGNMENT_LENGTH:
                reason = "alignment_length_lt_1000"
            elif float(row["identity"]) < MIN_IDENTITY:
                reason = "alignment_identity_lt_0.40"
            elif refill_queries is not None:
                reason = refill_flank_rejection(
                    row, refill_queries[row["query"]], donor_records[row["target"]],
                    strict=row["object_id"] not in corrected_gap_ids,
                )
            else:
                reason = ""
            if not reason:
                if candidate_sink is None:
                    groups[str(row["object_id"]), str(row["side"])].append(row)
                else:
                    candidate_sink.add_hit(row)
                continue
            left = row["line_number"] if row["side"] == "L" else ""
            right = row["line_number"] if row["side"] == "R" else ""
            prefix = table.prefix(stage, row["chr"], row["object_id"])
            table.literal(out, prefix + f"{left}\t{right}\t{reason}\n".encode("ascii"))
            table.count += 1
        donor_gaps = DonorGaps(donor_records)
        for object_id, gap in {str(g["object_id"]): g for g in gaps}.items():
            rights = groups.get((object_id, "R"), [])
            if not rights:
                continue
            lefts = groups.get((object_id, "L"), [])
            if not lefts:
                continue
            by_target = defaultdict(list)
            prefix = table.prefix(stage, gap["chr"], object_id)
            if table.compact:
                index = PairIndex(rights, max_fill_length)
                index.start(out, prefix, lefts, paf_bindings[gap["chr"]])
            else:
                for i, right in enumerate(rights):
                    by_target[right["target"]].append((i, right))
                evidence = RightEvidence(rights)
            for left in lefts:
                overrides = []
                for i, right in (index.possible(left) if table.compact else by_target.get(left["target"], ())):
                    target = str(left["target"])
                    lower, upper = (left, right) if left["strand"] == "+" else (right, left)
                    local_start, local_end = int(lower["tend"]) + 1, int(upper["tstart"])
                    fragment = None
                    if left["strand"] != right["strand"]:
                        reason = "anchor_strands_disagree"
                    elif local_start > local_end:
                        reason = "empty_or_overlapping_donor_interval"
                    elif local_end - local_start + 1 > max_fill_length:
                        reason = f"fill_length_gt_{max_fill_length}"
                    else:
                        if fragments_by_record is not None:
                            fragment = next((row for row in fragments_by_record.get(target, ())
                                             if int(row["fragment_start"]) <= local_start
                                             and local_end <= int(row["fragment_end"])), None)
                        if fragments_by_record is not None and fragment is None:
                            reason = "donor_interval_not_within_fragment"
                        elif donor_gaps.crosses(target, local_start - 1, local_end):
                            reason = "donor_interval_crosses_unresolved_gap"
                        elif (refill_queries is not None and object_id not in corrected_gap_ids
                              and re.search("[^ACGTacgt]", donor_records[target][local_start - 1:local_end])):
                            reason = "refill_ambiguous_insert"
                        else:
                            reason = ""
                    if reason:
                        overrides.append((i, reason if table.compact else evidence.suffix(right, reason)))
                        continue
                    overrides.append((i, None))
                    member = members_by_record[target]
                    source_start, source_end = member_source_interval(member, local_start, local_end)
                    orientation = compose_orientation(member["orientation"], str(left["strand"]))
                    trim_left = int(left["qlen"]) - int(left["qend"])
                    trim_right = int(right["qstart"])
                    identity = (float(left["identity"]) + float(right["identity"])) / 2
                    payload = {
                        "stage": stage,
                        "object_id": object_id,
                        "member_id": member["member_id"],
                        "source_start": source_start,
                        "source_end": source_end,
                        "orientation": orientation,
                        "left_line": left["line_number"],
                        "right_line": right["line_number"],
                        "fragment_id": "" if fragment is None else fragment["fragment_id"],
                    }
                    candidate = {
                        "candidate_id": stable_id("candidate", payload, 24),
                        "stage": stage,
                        "chr": gap["chr"],
                        "object_id": object_id,
                        "target_start": int(gap["start0"]) + 1,
                        "target_end": int(gap["end0"]),
                        "member_id": member["member_id"],
                        "source_dataset": member["dataset_name"],
                        "source_contig": member["contig_name"],
                        "anchor_source_interval": member_source_interval(member,
                            min(int(left["tstart"]),int(right["tstart"]))+1,
                            max(int(left["tend"]),int(right["tend"]))),
                        "source_start": source_start,
                        "source_end": source_end,
                        "orientation": orientation,
                        "trim_left": trim_left,
                        "trim_right": trim_right,
                        "fill_length": local_end - local_start + 1,
                        "identity": identity,
                        "aligned_length": int(left["block_length"]) + int(right["block_length"]),
                        "mapq": min(int(left["mapq"]), int(right["mapq"])),
                        "left_paf_line": left["line_number"],
                        "right_paf_line": right["line_number"],
                        "fragment_id": "" if fragment is None else fragment["fragment_id"],
                        "donor_reuse": False,
                        "donor_reuse_of": "",
                    }
                    candidate["_fill_slice"] = (target, local_start - 1, local_end, left["strand"])
                    if not defer_fills:
                        materialize_fill(candidate, donor_records)
                    if candidate_sink is None:
                        candidates.append(candidate)
                    else:
                        candidate_sink.add(candidate)
                if table.compact:
                    table.count += index.write_left(out, left, overrides)
                    continue
                table.count += evidence.write(out, prefix + f"{left['line_number']}\t".encode("ascii"), overrides)
    return candidates, table


def materialize_fill(candidate, records):
    """Only a selected refill needs bases for replay and the replacement digest."""
    target, start, end, strand = candidate.pop("_fill_slice")
    seq = records[target][start:end]
    candidate["fill_sequence"] = seq if strand == "+" else reverse_complement(seq)


def arbitrate_candidates(
    candidates: list[dict[str, object]],
    consumed: list[dict[str, object]],
) -> list[dict[str, object]]:
    ordered = sorted(
        candidates,
        key=lambda row: (
            -float(row["identity"]),
            -int(row["aligned_length"]),
            -int(row["mapq"]),
            str(row["source_dataset"]),
            str(row["source_contig"]),
            int(row["source_start"]),
            int(row["source_end"]),
            str(row["chr"]),
            str(row["object_id"]),
            str(row["candidate_id"]),
        ),
    )
    accepted_gaps: set[str] = set()
    occupied = [dict(row) for row in consumed]
    for candidate in ordered:
        object_id = str(candidate["object_id"])
        if object_id in accepted_gaps:
            candidate["outcome"] = "rejected"
            candidate["reason"] = "lower_ranked_candidate_for_gap"
            continue
        collision = next(
            (
                row
                for row in occupied
                if (row["source_dataset"], row["source_contig"])
                == (candidate["source_dataset"], candidate["source_contig"])
                and intervals_overlap(
                    int(row["source_start"]),
                    int(row["source_end"]),
                    int(candidate["source_start"]),
                    int(candidate["source_end"]),
                )
            ),
            None,
        )
        collision_same_object = (
            collision is not None
            and collision.get("object_id")
            and str(collision.get("object_id")) == object_id
        )
        collision_orientation_conflict = (
            collision is not None
            and collision.get("orientation")
            and str(collision.get("orientation")) != str(candidate.get("orientation"))
        )
        if collision is not None and (collision_same_object or collision_orientation_conflict):
            candidate["outcome"] = "conflicted"
            candidate["reason"] = (
                "source_interval_reuse_orientation_conflict"
                if collision_orientation_conflict
                else f"source_interval_consumed_by:{collision['candidate_id']}"
            )
            continue
        candidate["outcome"] = "accepted"
        candidate["reason"] = (
            f"accepted_with_donor_reuse_of:{collision['candidate_id']}"
            if collision is not None
            else "accepted_by_global_interval_arbitration"
        )
        if collision is not None:
            candidate["donor_reuse"] = True
            candidate["donor_reuse_of"] = collision.get("candidate_id", "")
        accepted_gaps.add(object_id)
        occupied.append(candidate)
    return ordered
