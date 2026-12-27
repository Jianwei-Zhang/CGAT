"""Shared repair constants, candidate arbitration, validation and engine identity."""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from bisect import bisect_left, bisect_right
from collections import defaultdict
from dataclasses import dataclass, field
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import nullcontext
from pathlib import Path
from threading import Event, Lock

from . import *
from .common import *
from .alignment_index import AlignmentCoordinateIndex, Step1MemberIndex
from .mummer import (
    command_identity, is_header_only_mummer_delta, mummer_parameters,
    parse_mummer_coords, run_logged, write_skipped_command_logs,
)


def completed_stage_result(server_dir, stage, *, consumed_outputs=None, source_authorization=None):
    """Step2 also consumes sealed Q1 in profiles without assignment ledgers."""
    from .stage_cache import completed_stage_result as load_result
    from .structural_support import POLICY
    result = load_result(server_dir, stage, consumed_outputs=consumed_outputs, source_authorization=source_authorization)
    if stage == "step1" and (result.get("decision_policy") != POLICY["decision_policy"]
                             or result.get("patch_cut_policy") != PATCH_CUT_POLICY):
        fail("obsolete Step1 decision policy; rerun Step1 first")
    return result


def repair_engine_sha256(core_root: Path | None = None) -> str:
    """Stable wire identity for the v16 repair protocol, independent of install location."""
    return ENGINE_SHA256

ENGINE_VERSION = 16
WINDOW_POLICY = {"projection": "grt_mummer_window_projection_v1",
                 "crossing": "reject_synthetic_edge_before_pair_search",
                 "structural_cut": "reject_after_overlap_promotion",
                 "source_fence": "replace_clipped_viable_partition_with_full"}
SCOPE_FIELDS = ("requested_scope", "effective_scope", "scope_reason", "window_count",
                "window_bp", "chromosome_bp", "escalated_partitions")
MUMMER_MIN_CLUSTER = 1_000
MUMMER_MIN_MATCH = 100
MUMMER_MIN_ALIGNMENT = 10_000
MUMMER_LARGE_TARGET_BP = 1_000_000
MUMMER_SMALL_CHUNK_BP = 10_000_000
PATCH_FLANK = 10_000
PATCH_MAX_ANCHOR_DISTANCE = 1_000_000
PATCH_SEARCH_RANGE = 500_000
PATCH_MIN_SCORE = 0.70
PATCH_MIN_MATCH = 100
PATCH_MIN_MAPQ = 20
REFILL_MAX_LENGTH = 1_000_000
LEGACY_PATCH_CUT_POLICY = {
    "version": "oriented_anchor_and_retained_flanks_v1",
    "pairing": "local_joint_gap_edges_v2",
    "max_insert_length": REFILL_MAX_LENGTH,
    "max_anchor_displacement_bp": 100,
    "max_trim_per_flank_bp": 100,
    "displaced_bases": "exact_insert_ends",
}
PATCH_CUT_POLICY = dict(LEGACY_PATCH_CUT_POLICY,
    version="oriented_anchor_and_retained_flanks_v2", max_trim_per_flank_bp=20000,
    displaced_bases="all_tips_anchored_edit_distance_v2", insert_screen="exclusive_foreign_v1",
    tiers_bp=[500, 5000, 20000],
    proof="two_discriminating_target_flanks_v2")
STEP1_CONTROLLER = "per_gap_patch_then_fixer_v1"
REFILL_MIN_ALIGNMENT = 1_000
REFILL_MIN_IDENTITY = 0.40
CORRECTION_SEARCH_RANGE = 500_000
CORRECTION_MARGIN = 100
CORRECTION_LARGE_EDIT_BP = 100_000
CORRECTION_MAX_OVERLAP_EDIT_RATIO = 5.0
PRIMARY_OVERLAP_MIN_BP = 10_000
PRIMARY_OVERLAP_MAX_BP = CORRECTION_SEARCH_RANGE
PRIMARY_OVERLAP_MAX_LEFT_TRIM = CORRECTION_MARGIN
PRIMARY_OVERLAP_POLICY = "keep_left_trim_right"
DOMINATED_COMPONENT_POLICY = "drop_dominated_terminal_component"
NORMALIZED_GAP_LENGTH = 100
MINIMAP_PRESET = "asm5"
REPAIR_MODES = {"conservative", "aggressive"}
DEFAULT_REPAIR_MODE = "aggressive"
MUMMER_SCOPES = {"full", "gap-screen"}
DEFAULT_MUMMER_SCOPE = "full"
STEP1_SCREEN_GUARD_BP = 50_000
DEFAULT_STEP1_MUMMER_SCOPE = "gap-screen"
DEFAULT_STEP2_MUMMER_SCOPE = "gap-screen"
EXECUTION_PROFILES = {"baseline", "optimized"}
DEFAULT_EXECUTION_PROFILE = "optimized"
try:
    from lgz_compat import ENGINE_PROTOCOL_SHA256 as ENGINE_SHA256
except ModuleNotFoundError:
    from ..lgz_compat import ENGINE_PROTOCOL_SHA256 as ENGINE_SHA256
EXECUTION_HELPER_SHA256 = "5d347c80bb11acaf76c212770296e2b2eaf77faca38962e42088a47e452a6669"

MUMMER_ALIGNMENT_FIELDS = [
    "stage",
    "chr",
    "line_number",
    "member_id",
    "source_dataset",
    "source_contig",
    "ref_record",
    "ref_start",
    "ref_end",
    "query_start",
    "query_end",
    "orientation",
    "identity",
    "ref_length",
    "query_length",
    "raw_line",
]

CANDIDATE_FIELDS = [
    "candidate_id",
    "stage",
    "chr",
    "object_id",
    "action",
    "member_id",
    "source_dataset",
    "source_contig",
    "source_start",
    "source_end",
    "orientation",
    "target_start",
    "target_end",
    "input_start",
    "input_end",
    "trim_left",
    "trim_right",
    "fill_length",
    "identity",
    "aligned_length",
    "mapq",
    "left_line",
    "right_line",
    "validation_passed",
    "outcome",
    "reason",
    "event_id",
    "final_path_segment_id",
    "error_type",
    "error_subtype",
    "error_features_json",
    "confidence",
    "confidence_score",
    "gap_in_error_region",
    "repair_mode",
    "repair_reason",
    "fragment_id",
    "donor_reuse",
    "donor_reuse_of",
]

REJECTION_FIELDS = [
    "stage",
    "chr",
    "object_id",
    "candidate_id",
    "left_line",
    "right_line",
    "reason",
]
STRATEGY_FIELDS = [
    "chr",
    "strategy",
    "strategy_applied",
    "gap_count",
    "patch_candidate_count",
    "validated_patch_count",
    "accepted_patch_count",
    "fallback_candidate_count",
    "accepted_fallback_count",
    "reason",
]
CLASSIFICATION_FIELDS = [
    "chr",
    "object_id",
    "candidate_id",
    "error_type",
    "error_subtype",
    "error_features_json",
    "confidence",
    "confidence_score",
    "gap_in_error_region",
    "repair_mode",
    "repair_reason",
    "outcome",
    "event_id",
    "fragment_id",
    "donor_reuse",
    "donor_reuse_of",
]


def reject_candidates_spanning_other_gaps(
    candidates: list[dict[str, object]],
    gaps: list[dict[str, object]],
    rejections: list[dict[str, object]] | None = None,
    *, emit=None,
) -> None:
    """Keep one accepted edit tied to exactly one auditable gap object."""
    if rejections is not None:
        emit = rejections.append
    gaps_by_chr: dict[str, list[dict[str, object]]] = defaultdict(list)
    for gap in gaps:
        gaps_by_chr[str(gap["chr"])].append(gap)
    # A sorted, disjoint inventory admits a lower bound without changing
    # first-conflict precedence. Retain input order for irregular inventories.
    ends = {chrom: [int(g["end0"]) for g in rows]
            for chrom, rows in gaps_by_chr.items()
            if all(int(a["end0"]) <= int(b["start0"]) for a, b in zip(rows, rows[1:]))}
    for candidate in candidates:
        if candidate.get("outcome") != "candidate":
            continue
        chrom = str(candidate["chr"])
        lo, hi = int(candidate["input_start"]), int(candidate["input_end"])
        rows = gaps_by_chr[chrom]
        start = bisect_left(ends[chrom], lo) if chrom in ends else 0
        other_gap = None
        for i in range(start, len(rows)):
            gap = rows[i]
            if chrom in ends and int(gap["start0"]) >= hi:
                break
            if (str(gap["object_id"]) != str(candidate["object_id"])
                    and intervals_overlap(lo, hi, int(gap["start0"]) + 1, int(gap["end0"]))):
                other_gap = gap
                break
        if other_gap is None:
            continue
        candidate["outcome"] = "rejected"
        candidate["reason"] = f"target_interval_spans_other_gap:{other_gap['object_id']}"
        if emit is not None:
            emit(
                {
                    "stage": candidate["stage"],
                    "chr": candidate["chr"],
                    "object_id": candidate["object_id"],
                    "candidate_id": candidate["candidate_id"],
                    "left_line": candidate.get("left_line", ""),
                    "right_line": candidate.get("right_line", ""),
                    "reason": candidate["reason"],
                }
            )


def is_terminal_component_edit(row):
    # Separate pre-existing reference-only policy, not ordinary donor Type 5.
    return (row.get("junction_policy") == DOMINATED_COMPONENT_POLICY
            and row.get("structural_target") == "reference"
            and row.get("error_subtype") == "dominated_terminal_component"
            and row.get("left_line") and row.get("right_line") and row["left_line"] != row["right_line"])


def independent_flush_pair(row):
    audit = row.get("source_structural_support") or {}
    return bool(
        row.get("left_line") and row.get("right_line") and row["left_line"] != row["right_line"]
        and audit.get("dL") == audit.get("dR") == 0 and audit.get("guide_end_overlap")
        and not any(audit.get(k) for k in ("self_left", "self_right", "self_context_only", "equivalent_sequence_context"))
    )


def proven_structural_edit(row):
    """Only the verified junction has authority, never the projected hull."""
    from .structural_support import POLICY
    proof = row.get("source_overlap_support") or {}
    audit = row.get("source_structural_support") or {}
    k = row.get("direct_overlap_bp", 0)
    return bool(
        independent_flush_pair(row)
        and row.get("error_type") == "type5" and row.get("junction_policy") == PRIMARY_OVERLAP_POLICY
        and row.get("source_consumable") is False and row.get("eligible") and row.get("validation_passed")
        and proof.get("status") == "supported" and proof.get("policy") == POLICY
        and proof.get("overlap_bp") == k and 0 < k <= PRIMARY_OVERLAP_MAX_BP
        and proof.get("overlap_sequence_sha256") and proof.get("guide_sequence_sha256")
        and proof.get("guide_source") == {"dataset": row.get("source_dataset"), "contig": row.get("source_contig")}
        and row.get("trim_left") == row.get("fill_length") == audit.get("applied_margin_bp") == 0
        and row.get("trim_right") == k and row["input_start"] == row["target_start"]
        and row["input_end"] == row["target_end"] + k
    )


def reject_unproven_structural_edits(candidates):
    for row in candidates:
        if (row.get("outcome") == "candidate" and (row.get("structural_target") or row.get("source_consumable") is False)
                and not is_terminal_component_edit(row) and not proven_structural_edit(row)):
            row.update(outcome="rejected", reason="unproven_structural_edit", eligible=False, validation_passed=False)


def verify_structural_edit(row, gap, sequence):
    s, e = int(gap["start0"]), int(gap["end0"])
    k = row.get("direct_overlap_bp", 0)
    if not (proven_structural_edit(row) and 0 < s - k < s < e < e + k < len(sequence)
            and (row["target_start"], row["target_end"]) == (s + 1, e)
            and sequence[s:e] == "N" * (e - s) and sequence[s-k:s] == sequence[e:e+k]
            and sha256_bytes(sequence[e:e+k].encode("ascii")) == row["source_overlap_support"].get("overlap_sequence_sha256")):
        fail(f"unproven structural edit: {row['candidate_id']}")


def reference_overlap_score(candidate: dict[str, object]) -> int:
    """Return the largest Type5 reference-overlap feature in base pairs."""
    overlaps = []
    for feature in candidate.get("error_features", []):
        match = re.fullmatch(r"ref_overlap_(\d+)", str(feature))
        if match:
            overlaps.append(int(match.group(1)))
    return max(overlaps, default=0)


def arbitrate(
    candidates: list[dict[str, object]],
    consumed: list[dict[str, object]],
    *,
    source_guard=None,
) -> list[dict[str, object]]:
    policy = getattr(getattr(source_guard, "authorization", None), "assignment_policy", None)
    if policy:
        for row in candidates:
            role = "guide" if row.get("interval_edit_kind") == "remove" else "addition"
            policy.annotate([row], role)
    reject_unproven_structural_edits(candidates)
    valid = [row for row in candidates if row.get("outcome") == "candidate"]

    def rank(row):
        return (
            -int(bool(row.get("validation_passed", False))),
            -reference_overlap_score(row),
            (int(row["input_end"]) - int(row["input_start"]) + 1 if row.get("direct_patch_anchor_pair") else 0),
            -float(row["identity"]),
            -int(row["aligned_length"]),
            -int(row.get("mapq", 0)),
            str(row["source_dataset"]),
            str(row["source_contig"]),
            int(row["source_start"]),
            int(row["source_end"]),
            str(row["chr"]),
            int(row["input_start"]),
            str(row["candidate_id"]),
        )

    ordered = sorted(valid, key=rank)
    if policy:
        # Advance only the affected object's queue after a collision. The
        # competing heads retain the original cross-object conflict priority.
        from heapq import heapify, heappop, heappush

        queues = defaultdict(list)
        for row in ordered:
            queues[row["object_id"]].append(row)
        for queue in queues.values():
            queue.sort(key=lambda r: r.get("assignment_decision", {}).get("tier", 0))
        def ranked_heads():
            heads = [(rank(queue[0]), key, 0) for key, queue in queues.items()]
            heapify(heads)
            while heads:
                _, key, index = heappop(heads)
                queue = queues[key]
                yield queue[index]
                if index+1 < len(queue):
                    heappush(heads,(rank(queue[index+1]),key,index+1))
        ordered = ranked_heads()
    # Historical usage is audit data, not the current occupancy ledger.
    occupied_sources = [dict(row) for row in consumed] if source_guard is None else []
    occupied_targets: list[dict[str, object]] = []
    accepted_objects: set[str] = set()
    for candidate in ordered:
        object_id = str(candidate["object_id"])
        if object_id in accepted_objects:
            candidate["outcome"] = "rejected"
            candidate["reason"] = "lower_ranked_candidate_for_object"
            continue
        source_consumable = bool(candidate.get("source_consumable", True))
        source_collision = next(
            (
                row
                for row in occupied_sources
                if source_consumable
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
        source_collision_same_object = (
            source_collision is not None
            and source_collision.get("object_id")
            and str(source_collision.get("object_id")) == object_id
        )
        source_collision_orientation_conflict = (
            source_collision is not None
            and source_collision.get("orientation")
            and str(source_collision.get("orientation")) != str(candidate.get("orientation"))
        )
        if source_collision is not None and (
            source_collision_same_object or source_collision_orientation_conflict
        ):
            candidate["outcome"] = "conflicted"
            blocker = source_collision.get("candidate_id") or source_collision.get("usage_id") or "prior_usage"
            candidate["reason"] = (
                "source_interval_reuse_orientation_conflict"
                if source_collision_orientation_conflict
                else f"source_interval_consumed_by:{blocker}"
            )
            continue
        target_collision = next(
            (
                row
                for row in occupied_targets
                if row["chr"] == candidate["chr"]
                and intervals_overlap(
                    int(row["input_start"]),
                    int(row["input_end"]),
                    int(candidate["input_start"]),
                    int(candidate["input_end"]),
                )
            ),
            None,
        )
        if target_collision is not None:
            candidate["outcome"] = "conflicted"
            candidate["reason"] = f"target_interval_overlaps:{target_collision['candidate_id']}"
            continue
        if source_guard is not None:
            rejection = source_guard.try_accept(candidate)
            if rejection:
                candidate["outcome"] = "conflicted"
                candidate["reason"] = rejection
                continue
        candidate["outcome"] = "accepted"
        candidate["reason"] = (
            f"accepted_with_donor_reuse_of:{source_collision.get('candidate_id', '')}"
            if source_collision is not None
            else "accepted_by_global_interval_arbitration"
        )
        if source_collision is not None:
            candidate["donor_reuse"] = True
            candidate["donor_reuse_of"] = source_collision.get("candidate_id", "")
        accepted_objects.add(object_id)
        if source_consumable and source_guard is None:
            occupied_sources.append(candidate)
        occupied_targets.append(candidate)
    return sorted(
        candidates,
        key=lambda row: (
            str(row["chr"]),
            int(row["target_start"]),
            str(row["candidate_id"]),
        ),
    )


def candidate_table_rows(candidates: Iterable[dict[str, object]]) -> Iterable[dict[str, object]]:
    for candidate in candidates:
        row = {field: candidate.get(field, "") for field in CANDIDATE_FIELDS}
        row["identity"] = f"{float(candidate['identity']):.9f}"
        row["validation_passed"] = str(bool(candidate.get("validation_passed", False))).lower()
        yield row


def consumed_intervals(
    usage_rows: list[dict[str, str]],
    event_rows: list[dict[str, object]] | None = None,
) -> list[dict[str, object]]:
    events_by_id = {
        str(row["event_id"]): row
        for row in (event_rows or [])
        if row.get("event_id")
    }
    return [
        {
            "candidate_id": row.get("event_id") or row["usage_id"],
            "usage_id": row["usage_id"],
            "source_dataset": row["source_dataset"],
            "source_contig": row["source_contig"],
            "source_start": int(row["source_start"]),
            "source_end": int(row["source_end"]),
            "stage": row["stage"],
            "object_id": str(events_by_id.get(str(row.get("event_id")), {}).get("object_id", "")),
            "chr": str(events_by_id.get(str(row.get("event_id")), {}).get("chr", "")),
            "orientation": str(events_by_id.get(str(row.get("event_id")), {}).get("source", {}).get("orientation", "")),
        }
        for row in usage_rows
        if row["status"] in {"consumed", "accepted", "superseded"}
    ]


def annotate_candidate_fragments(
    candidates: list[dict[str, object]],
    donor_members: list[dict[str, str]],
    fragment_rows: list[dict[str, str]],
) -> None:
    members_by_id = {row["member_id"]: row for row in donor_members}
    fragments_by_member = defaultdict(list)
    for row in fragment_rows:
        member = members_by_id.get(row["member_id"])
        if member is not None:
            bounds = member_source_interval(member, int(row["fragment_start"]), int(row["fragment_end"]))
            fragments_by_member[row["member_id"]].append((*bounds, row))
    indexes = {}
    for mid, rows in fragments_by_member.items():
        ordered = sorted(rows, key=lambda item: item[0])
        if all(a[1] < b[0] for a, b in zip(ordered, ordered[1:])):
            indexes[mid] = ([a for a, _, _ in ordered], ordered)
    for candidate in candidates:
        member = members_by_id.get(str(candidate.get("member_id", "")))
        if member is None:
            continue
        source_start = int(candidate["source_start"])
        source_end = int(candidate["source_end"])
        mid = member["member_id"]
        rows = fragments_by_member.get(mid, ())
        if mid in indexes and source_start <= source_end:
            starts, ordered = indexes[mid]
            stop = bisect_right(starts, source_start)
            rows = ordered[max(0, stop - 1):stop]
        fragment = next((r for a, b, r in rows if a <= source_start and source_end <= b), None)
        if fragment is None:
            if candidate.get("outcome") == "candidate":
                candidate["outcome"] = "rejected"
                candidate["reason"] = "donor_interval_not_within_fragment"
            candidate["fragment_id"] = ""
        else:
            candidate["fragment_id"] = fragment["fragment_id"]


def evidence_row(
    *,
    evidence_id: str,
    stage: str,
    evidence_type: str,
    status: str,
    q_version: str,
    q_source_sha256: str,
    query_relpath: str,
    query_sha256: str,
    donor_set_id: str,
    target_relpath: str,
    target_sha256: str,
    candidate: dict[str, object],
    tool: str,
    tool_version: str,
    preset: str,
    parameters: dict[str, object],
    raw_relpath: str,
    raw_sha256: str,
    coordinate_system: str,
) -> dict[str, object]:
    return {
        "evidence_id": evidence_id,
        "stage": stage,
        "evidence_type": evidence_type,
        "status": status,
        "q_version": q_version,
        "q_source_sha256": q_source_sha256,
        "query_artifact_relpath": query_relpath,
        "query_sha256": query_sha256,
        "donor_set_id": donor_set_id,
        "target_artifact_relpath": target_relpath,
        "target_sha256": target_sha256,
        "source_dataset": candidate["source_dataset"],
        "source_contig": candidate["source_contig"],
        "source_start": candidate["source_start"],
        "source_end": candidate["source_end"],
        "orientation": candidate["orientation"],
        "target_chr": candidate["chr"],
        "target_start": candidate["target_start"],
        "target_end": candidate["target_end"],
        "tool": tool,
        "tool_version": tool_version,
        "preset": preset,
        "parameters_json": canonical_json(parameters),
        "raw_artifact_relpath": raw_relpath,
        "raw_artifact_sha256": raw_sha256,
        "coordinate_system": coordinate_system,
        "projection_status": "projected",
    }
