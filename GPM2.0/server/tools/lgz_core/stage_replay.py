from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import tempfile
from collections import defaultdict
from pathlib import Path
from typing import Iterable

from .common import *
from .stage_schema import *
from .stage_io import *
from .stage_alignment import *

def flatten_event_supersession(events: list[dict[str, object]]) -> None:
    """Keep historical events linked directly to their final accepted successor."""
    by_id = {str(event["event_id"]): event for event in events}
    links: dict[str, list[str]] = defaultdict(list)
    for event in events:
        if event["status"] != "superseded":
            continue
        replacing_id = str(event.get("superseded_by_event_id", ""))
        seen = {str(event["event_id"])}
        while replacing_id in by_id and by_id[replacing_id]["status"] == "superseded":
            if replacing_id in seen:
                fail(f"cyclic event supersession: {event['event_id']}")
            seen.add(replacing_id)
            replacing_id = str(by_id[replacing_id].get("superseded_by_event_id", ""))
        if replacing_id not in by_id or by_id[replacing_id]["status"] != "accepted":
            fail(f"event supersession lacks an accepted successor: {event['event_id']}")
        event["superseded_by_event_id"] = replacing_id
        links[replacing_id].append(str(event["event_id"]))
    for event in events:
        event_id = str(event["event_id"])
        if event_id in links or "superseded_event_ids" in event:
            event["superseded_event_ids"] = sorted(links.get(event_id, []))


def source_assignment(
    assignments: dict[tuple[str, str], object],
    candidate: dict[str, object],
) -> tuple[str, str, str]:
    key = (str(candidate["source_dataset"]), str(candidate["source_contig"]))
    target_chr = str(candidate["chr"])
    assigned_value = assignments.get(key)
    if assigned_value is None:
        assigned_chromosomes: set[str] = set()
    elif isinstance(assigned_value, str):
        assigned_chromosomes = {assigned_value}
    else:
        assigned_chromosomes = {str(value) for value in assigned_value}
    if not assigned_chromosomes:
        original_assignment = "unplaced"
        placement_mode = "grt_promoted"
    elif target_chr in assigned_chromosomes:
        original_assignment = "assigned"
        placement_mode = "normal"
    else:
        original_assignment = "cross_chr"
        placement_mode = "cross_chr_grt_usage"
    return original_assignment, placement_mode, f"{key[0]}:{key[1]}:{target_chr}:{placement_mode}"

class Stage0Cuts:
    """Disjoint deletions, with one-based frozen intervals and zero-based working seams."""

    def __init__(self, events):
        self.by_chr = defaultdict(list)
        removed = defaultdict(int)
        for e in sorted(events, key=lambda e: e['q_before']['start']):
            chrom, before = e['chr'], e['q_before']
            a, b = before['start'], before['end']
            cuts = self.by_chr[chrom]
            if cuts and a <= cuts[-1][1]:
                fail('overlapping Stage-0 deletions')
            cuts.append((a, b, a - 1 - removed[chrom]))
            removed[chrom] += b - a + 1

    def frozen(self, chrom, pos):
        return pos + sum(b - a + 1 for a, b, seam in self.by_chr.get(chrom, ()) if seam < pos)

    def frozen_pieces(self, chrom, start, end):
        """Image of a working half-open span, excluding every deleted Q0 base."""
        edges = [start, *(seam for _, _, seam in self.by_chr.get(chrom, ()) if start < seam < end), end]
        return [[self.frozen(chrom, a + 1) - 1, self.frozen(chrom, b)] for a, b in zip(edges, edges[1:])]

    def residual(self, gaps, closed):
        for gap in gaps:
            if gap['object_id'] in closed:
                continue
            start, end = gap['start0'], gap['end0']
            cuts = self.by_chr.get(gap['chr'], ())
            if any(a <= end and start < b for a, b, _ in cuts):
                fail('Stage-0 cut overlaps another gap')
            shift = sum(b - a + 1 for a, b, _ in cuts if b <= start)
            yield dict(gap, start0=start - shift, end0=end - shift)

    def project_step1(self, events, evidence_rows):
        """Lift public coordinates; leave raw aligner artifacts on their authenticated working axis."""
        for e in events:
            for field in ('start', 'end'):
                e['q_before'][field] = self.frozen(e['chr'], e['q_before'][field])
                if edit := e.get('edit'):
                    key = 'input_' + field
                    edit[key] = self.frozen(e['chr'], edit[key])
        for r in evidence_rows:
            chrom = r['target_chr']
            if chrom in self.by_chr:
                params = json.loads(r['parameters_json'])
                params['working_axis'] = 'after_stage0_dovetail'
                r['parameters_json'] = canonical_json(params)
                for field in ('target_start', 'target_end'):
                    r[field] = self.frozen(chrom, int(r[field]))

    def protect_seams(self, candidates):
        for c in candidates:
            if c['outcome'] == 'candidate' and any(
                c['input_start'] <= seam < c['input_end'] for _, _, seam in self.by_chr.get(c['chr'], ())
            ):
                c.update(outcome='rejected', reason='edit_spans_stage0_dovetail')


def boundary_after_edits(event, events):
    """Map the first retained base at a deletion to its public output boundary."""
    start = event['q_before']['start']
    for other in events:
        edit = other.get('edit')
        if (other['chr'] == event['chr'] and edit and other['status'] in ('accepted', 'superseded')
                and edit['input_end'] < event['q_before']['start']):
            src = other['source']
            n = src['end'] - src['start'] + 1 if src else edit['replacement_length']
            start += n - (edit['input_end'] - edit['input_start'] + 1)
    return start


def replay_round_records(
    input_records: dict[str, str],
    events: list[dict[str, object]],
    sources: dict[tuple[str, str], str],
) -> dict[str, str]:
    accepted: dict[str, list[dict[str, object]]] = defaultdict(list)
    for event in events:
        if event["status"] in {"accepted", "superseded"} and event.get("edit"):
            accepted[str(event["chr"])].append(event)
    output: dict[str, str] = {}
    for chromosome, sequence in input_records.items():
        cursor = 0
        parts: list[str] = []
        for event in sorted(accepted.get(chromosome, []), key=lambda row: int(row["edit"]["input_start"])):
            edit = event["edit"]
            start = int(edit["input_start"]) - 1
            end = int(edit["input_end"])
            if start < cursor or end <= start or end > len(sequence):
                fail(f"overlapping replay edits for {chromosome}")
            parts.append(sequence[cursor:start])
            source = event["source"]
            if source is None:
                kind = edit.get("replacement_kind")
                n = edit.get("replacement_length")
                if not (edit.get("operation") == "replace_interval" and isinstance(n, int) and
                        ((kind == "none" and n == 0) or (kind == "gap" and n > 0))):
                    fail("invalid null-source replacement: " + event["event_id"])
                source_sequence = "N" * n
            else:
                source_sequence = sources[(source["dataset"], source["contig"])][
                    int(source["start"]) - 1 : int(source["end"])
                ]
                if source["orientation"] == "-":
                    source_sequence = reverse_complement(source_sequence)
            if sha256_bytes(source_sequence.encode("ascii")) != edit["replacement_sequence_sha256"]:
                fail(f"event replacement hash mismatch during replay: {event['event_id']}")
            parts.append(source_sequence)
            cursor = end
        parts.append(sequence[cursor:])
        output[chromosome] = "".join(parts)
    return output


class Step1StructuralPlan:
    """Residual objects on the same input axis as the reserved patch edits."""
    def __init__(self, candidates):
        self.winners = {}
        self.deltas = defaultdict(lambda: [(0, 0)])  # (working end0, cumulative length change)
        self.prototypes = []
        self.origins = {}
        for row in candidates:
            if row["outcome"] != "accepted":
                continue
            key = row["object_id"]
            if key in self.winners or row.get("covered_object_ids", [key]) != [key]:
                fail(f"ambiguous Step1 junction ownership: {key}")
            self.winners[key] = row

    def emit(self, gap, sequence, path, result_path, cursor):
        from .repair_common import verify_structural_edit
        chrom, key = gap["chr"], gap["object_id"]
        _, delta = self.deltas[chrom][-1]
        s, e = int(gap["start0"]), int(gap["end0"])
        if s < cursor:
            fail(f"Step1 edit overlaps another gap: {key}")
        winner = self.winners.get(key)
        if winner is None:
            self.origins[chrom, s + delta, e + delta] = {"object_id": key}
            return cursor, cursor + delta
        verify_structural_edit(winner, gap, sequence)
        result_path.extend(slice_path(path, cursor, s))
        end = winner["input_end"]
        junction = s + delta + 1
        self.prototypes.append(dict(candidate=winner, chr=chrom, object_id=key,
            input_start=s + 1, input_end=end, intermediate_start=junction,
            intermediate_end=junction, replacement_length=0))
        self.deltas[chrom].append((end, delta - (end - s)))
        return end, junction - 1


def _definitive_evidence_id(candidate):
    ids = candidate.get("evidence_ids")
    scalar = candidate.get("evidence_id")
    if ids and scalar not in ids:
        return ids[-1]  # Step1 emits screen first, definitive validation last.
    return scalar or stable_id("ev-step1", candidate["candidate_id"], 22)


def apply_round(
    run_id: str,
    stage: str,
    q_input_version: str,
    q_output_version: str,
    chromosome_order: list[str],
    input_paths: dict[str, list[dict[str, object]]],
    input_records: dict[str, str],
    gaps: list[dict[str, object]],
    candidates: list[dict[str, object]],
    assignments: dict[tuple[str, str], str],
    q_input_sha256: str,
    sources: dict[tuple[str, str], str],
    action: str = "fill",
    *, structural_plan: Step1StructuralPlan | None = None,
) -> tuple[
    dict[str, list[dict[str, object]]],
    dict[str, str],
    list[dict[str, object]],
    list[dict[str, object]],
    list[dict[str, object]],
]:
    candidates_by_gap: dict[str, list[dict[str, object]]] = defaultdict(list)
    accepted_by_gap: dict[str, dict[str, object]] = {}
    for candidate in candidates:
        object_id = str(candidate["object_id"])
        candidates_by_gap[object_id].append(candidate)
        if candidate["outcome"] == "accepted":
            if object_id in accepted_by_gap:
                fail(f"duplicate round winner: {object_id}")
            accepted_by_gap[object_id] = candidate

    output_paths: dict[str, list[dict[str, object]]] = {}
    output_records: dict[str, str] = {}
    event_prototypes: list[dict[str, object]] = []
    for chromosome in chromosome_order:
        path = input_paths[chromosome]
        sequence = input_records[chromosome]
        chromosome_gaps = sorted(
            (gap for gap in gaps if gap["chr"] == chromosome),
            key=lambda gap: int(gap["start0"]),
        )
        cursor = 0
        output_cursor = 0
        result_path: list[dict[str, object]] = []
        for gap in chromosome_gaps:
            object_id = str(gap["object_id"])
            candidate = accepted_by_gap.get(object_id)
            # Running cumulative delta = output_cursor - cursor. Each edit
            # consumes original working coordinates, never a prior edit's output.
            if structural_plan is not None and candidate is None:
                cursor, output_cursor = structural_plan.emit(gap, sequence, path, result_path, cursor)
                continue
            if candidate is None:
                start0, end0 = int(gap["start0"]), int(gap["end0"])
                result_path.extend(slice_path(path, cursor, end0))
                output_start = output_cursor + (start0 - cursor) + 1
                output_end = output_start + (end0 - start0) - 1
                output_cursor += end0 - cursor
                cursor = end0
                related = candidates_by_gap.get(object_id, [])
                conflict = any(row["outcome"] == "conflicted" for row in related)
                if gap.get("invalid_flank_reason"):
                    reason = str(gap["invalid_flank_reason"])
                elif conflict:
                    reason = "all_valid_candidates_conflicted"
                elif related:
                    reason = "all_valid_candidates_rejected"
                else:
                    reason = "no_valid_candidate"
                event_prototypes.append(
                    {
                        "object_id": object_id,
                        "chr": chromosome,
                        "status": "conflicted" if conflict else "unresolved",
                        "reason": reason,
                        "q_before_start": start0 + 1,
                        "q_before_end": end0,
                        "q_after_start": output_start,
                        "q_after_end": output_end,
                        "source": None,
                        "source_card_key": "",
                        "final_path_segment_id": "",
                        "candidate": None,
                    }
                )
                continue
            before_end = int(gap["start0"]) - int(candidate["trim_left"])
            after_start = int(gap["end0"]) + int(candidate["trim_right"])
            if 'overlap_bp' in candidate and (
                (candidate['input_start'], candidate['input_end']) != (before_end+1, after_start)
                or not candidate['validation_passed'] or not candidate['fill_length']
            ):
                fail(f"Step2 refill differs from its reservation: {object_id}")
            if structural_plan is not None and (
                (candidate["input_start"], candidate["input_end"]) != (before_end + 1, after_start)
                or object_id in structural_plan.winners or not candidate["validation_passed"]
            ):
                fail(f"Step1 patch differs from its reservation: {object_id}")
            if before_end < cursor or after_start > len(sequence) or before_end > int(gap["start0"]):
                fail(f"accepted candidate has invalid q trim interval: {candidate['candidate_id']}")
            result_path.extend(slice_path(path, cursor, before_end))
            output_cursor += before_end - cursor
            original_assignment, _placement_mode, source_card_key = source_assignment(assignments, candidate)
            evidence_id = _definitive_evidence_id(candidate)
            event_id = stable_id("event", [run_id, stage, object_id], 24)
            final_path_segment_id = stable_id("grt-segment", [event_id, candidate["candidate_id"]], 24)
            candidate["event_id"] = event_id
            candidate["final_path_segment_id"] = final_path_segment_id
            candidate["evidence_id"] = evidence_id
            candidate_evidence_ids = list(
                candidate.get("evidence_ids", [evidence_id])
            )
            donor_segment = {
                "segment_kind": "source",
                "length": int(candidate["fill_length"]),
                "dataset_name": candidate["source_dataset"],
                "contig_name": candidate["source_contig"],
                "source_start": int(candidate["source_start"]),
                "source_end": int(candidate["source_end"]),
                "orientation": candidate["orientation"],
                "source_card_key": source_card_key,
                "evidence_ids": candidate_evidence_ids,
            }
            if sequence_from_segment(donor_segment, sources) != candidate["fill_sequence"]:
                fail(f"accepted donor source projection mismatch: {candidate['candidate_id']}")
            result_path.append(donor_segment)
            output_start = output_cursor + 1
            output_end = output_start + int(candidate["fill_length"]) - 1
            output_cursor = output_end
            cursor = after_start
            if structural_plan is not None:
                structural_plan.deltas[chromosome].append((cursor, output_cursor - cursor))
            source = {
                "dataset": candidate["source_dataset"],
                "contig": candidate["source_contig"],
                "start": int(candidate["source_start"]),
                "end": int(candidate["source_end"]),
                "orientation": candidate["orientation"],
                "original_assignment": original_assignment,
            }
            prototype = {
                "object_id": object_id,
                "chr": chromosome,
                "status": "accepted",
                "reason": "accepted_by_global_interval_arbitration",
                "q_before_start": before_end + 1,
                "q_before_end": after_start,
                "q_after_start": output_start,
                "q_after_end": output_end,
                "source": source,
                "source_card_key": source_card_key,
                "final_path_segment_id": final_path_segment_id,
                "replaced_source_segments": [
                    segment for segment in slice_path(path, before_end, after_start)
                    if segment["segment_kind"] == "source"
                ],
                "candidate": candidate,
            }
            event_prototypes.append(prototype)
        result_path.extend(slice_path(path, cursor, len(sequence)))
        output_paths[chromosome] = result_path
        output_records[chromosome] = path_sequence(result_path, sources)

    if structural_plan is not None:
        # Step1 hashes the combined FASTA once at publication.
        q_output_sha256 = ""
        if len(structural_plan.prototypes) != len(structural_plan.winners) or len(event_prototypes) != len(accepted_by_gap):
            fail("Step1 did not compose every reserved edit")
        for proto in structural_plan.prototypes:
            chrom, pos = proto["chr"], proto["intermediate_start"] - 1
            end, k = proto["input_end"], proto["candidate"]["direct_overlap_bp"]
            if not (0 < pos < len(output_records[chrom]) and
                    output_records[chrom][pos-k:pos+1] == input_records[chrom][end-k:end+1]):
                fail(f"Step1 junction lacks its retained right base: {proto['object_id']}")
    else:
        q_output_bytes = bytearray()
        for chromosome in chromosome_order:
            q_output_bytes.extend(f">{chromosome}\n".encode("utf-8"))
            sequence = output_records[chromosome]
            for start in range(0, len(sequence), 80):
                q_output_bytes.extend((sequence[start : start + 80] + "\n").encode("utf-8"))
        q_output_sha256 = sha256_bytes(bytes(q_output_bytes))
    events: list[dict[str, object]] = []
    usage_rows: list[dict[str, object]] = []
    attempts: list[dict[str, object]] = []
    for prototype in event_prototypes:
        object_id = str(prototype["object_id"])
        candidate = prototype["candidate"]
        event_id = (
            str(candidate["event_id"])
            if candidate is not None
            else stable_id("event", [run_id, stage, object_id], 24)
        )
        related = candidates_by_gap.get(object_id, [])
        event_usage_ids: list[str] = []
        for row in related:
            candidate_usage_id = stable_id("usage-candidate", [stage, row["candidate_id"]], 22)
            usage_rows.append(
                {
                    "usage_id": candidate_usage_id,
                    "donor_set_id": "",
                    "member_id": row["member_id"],
                    "source_dataset": row["source_dataset"],
                    "source_contig": row["source_contig"],
                    "source_start": row["source_start"],
                    "source_end": row["source_end"],
                    "stage": stage,
                    "status": "candidate",
                    "event_id": event_id,
                    "final_path_segment_id": "",
                    "reason": "passed_pair_validation",
                }
            )
            outcome_usage_id = stable_id("usage-outcome", [stage, row["candidate_id"]], 22)
            outcome = str(row["outcome"])
            usage_rows.append(
                {
                    "usage_id": outcome_usage_id,
                    "donor_set_id": "",
                    "member_id": row["member_id"],
                    "source_dataset": row["source_dataset"],
                    "source_contig": row["source_contig"],
                    "source_start": row["source_start"],
                    "source_end": row["source_end"],
                    "stage": stage,
                    "status": "consumed" if outcome == "accepted" else outcome,
                    "event_id": event_id,
                    "final_path_segment_id": row.get("final_path_segment_id", ""),
                    "reason": row["reason"],
                }
            )
            event_usage_ids.extend([candidate_usage_id, outcome_usage_id])
        evidence_ids = sorted(
            {
                str(evidence_id)
                for row in related
                for evidence_id in row.get(
                    "evidence_ids",
                    [row["evidence_id"]] if row.get("evidence_id") else [],
                )
            }
        )
        event = {
            "run_id": run_id,
            "event_id": event_id,
            "stage": stage,
            "chr": prototype["chr"],
            "object_id": object_id,
            "action": action,
            "status": prototype["status"],
            "reason": prototype["reason"],
            "q_before": {
                "version": q_input_version,
                "start": prototype["q_before_start"],
                "end": prototype["q_before_end"],
                "sha256": q_input_sha256,
            },
            "q_after": {
                "version": q_output_version,
                "start": prototype["q_after_start"],
                "end": prototype["q_after_end"],
                "sha256": q_output_sha256,
            },
            "source": prototype["source"],
            "evidence_ids": evidence_ids,
            "usage_ids": event_usage_ids,
            "source_card_key": prototype["source_card_key"],
            "final_path_segment_id": prototype["final_path_segment_id"],
        }
        if candidate is not None:
            event["edit"] = {
                "operation": "replace_interval",
                "replacement_kind": "source",
                "input_start": prototype["q_before_start"],
                "input_end": prototype["q_before_end"],
                "trim_left": candidate["trim_left"],
                "trim_right": candidate["trim_right"],
                "replacement_sequence_sha256": sha256_bytes(str(candidate["fill_sequence"]).encode("ascii")),
                # Exact immutable-source slices removed from the working path.
                # Unlike public q_before, these remain meaningful after the
                # corrected/filtered query has shifted relative to q1.
                "replaced_source_segments": prototype["replaced_source_segments"],
            }
            event["fragment_id"] = candidate.get("fragment_id", "")
            if candidate.get("donor_reuse"):
                event["donor_reuse"] = {
                    "reused": True,
                    "reused_from_candidate_id": candidate.get("donor_reuse_of", ""),
                    "policy": "same_orientation_distinct_target",
                }
        events.append(event)
        attempts.append(
            {
                "attempt_id": stable_id("attempt", [run_id, stage, object_id], 22),
                "chr": prototype["chr"],
                "object_id": object_id,
                "stage": stage,
                "status": prototype["status"],
                "reason": prototype["reason"],
                "candidate_count": len(related),
                "accepted_event_id": event_id if prototype["status"] == "accepted" else "",
            }
        )
    # Mixed Step1 is replayed with the structural and Stage-0 events after projection.
    if structural_plan is None and replay_round_records(input_records, events, sources) != output_records:
        fail(f"{stage} events do not deterministically reconstruct {q_output_version}")
    return output_paths, output_records, events, usage_rows, attempts

def replay_filter_records(
    input_records: dict[str, str],
    events: list[dict[str, object]],
) -> dict[str, str]:
    event_by_chr = {str(event["chr"]): event for event in events}
    output: dict[str, str] = {}
    for chromosome, sequence in input_records.items():
        event = event_by_chr[chromosome]
        if event["status"] != "accepted":
            output[chromosome] = sequence
            continue
        kept = event["edit"]["kept_intervals"]
        output[chromosome] = ("N" * int(event["edit"]["connector_length"])).join(
            sequence[int(interval[0]) - 1 : int(interval[1])] for interval in kept
        )
    return output

def filter_paths(
    chromosome_order: list[str],
    input_paths: dict[str, list[dict[str, object]]],
    input_records: dict[str, str],
    sources: dict[tuple[str, str], str],
    *, protected_intervals=None,
) -> tuple[dict[str, list[dict[str, object]]], dict[str, str], list[dict[str, object]]]:
    output_paths: dict[str, list[dict[str, object]]] = {}
    output_records: dict[str, str] = {}
    prototypes: list[dict[str, object]] = []
    for chromosome in chromosome_order:
        sequence = input_records[chromosome]
        protected = sorted((protected_intervals or {}).get(chromosome, ()))
        if any(not 0 <= start < end <= len(sequence) for start, end in protected):
            fail("q0 filter protection exceeds the current chromosome")
        gaps = list(re.finditer(r"N{100,}", sequence))
        if not gaps:
            output_paths[chromosome] = [dict(segment) for segment in input_paths[chromosome]]
            output_records[chromosome] = sequence
            prototypes.append(
                {
                    "chr": chromosome,
                    "status": "unresolved",
                    "reason": "no_isolated_components",
                    "kept": [[1, len(sequence)]],
                    "removed": [],
                }
            )
            continue
        components: list[tuple[int, int]] = []
        cursor = 0
        for gap in gaps:
            if cursor < gap.start():
                components.append((cursor, gap.start()))
            cursor = gap.end()
        if cursor < len(sequence):
            components.append((cursor, len(sequence)))
        protected0, protection_cursor = set(), 0
        for interval in components:
            while protection_cursor < len(protected) and protected[protection_cursor][1] <= interval[0]:
                protection_cursor += 1
            if protection_cursor < len(protected) and protected[protection_cursor][0] < interval[1]:
                protected0.add(interval)
        kept0 = [interval for interval in components if interval[1] - interval[0] >= MIN_COMPONENT_LENGTH or interval in protected0]
        removed0 = [interval for interval in components if interval[1] - interval[0] < MIN_COMPONENT_LENGTH and interval not in protected0]
        protected_short = [[start + 1, end] for start, end in components
                           if (start, end) in protected0 and end - start < MIN_COMPONENT_LENGTH]
        if not kept0:
            output_paths[chromosome] = [dict(segment) for segment in input_paths[chromosome]]
            output_records[chromosome] = sequence
            prototypes.append(
                {
                    "chr": chromosome,
                    "status": "rejected",
                    "reason": "filter_would_remove_entire_chromosome",
                    "kept": [[1, len(sequence)]],
                    "removed": [[start + 1, end] for start, end in removed0],
                }
            )
            continue
        if not removed0:
            output_paths[chromosome] = [dict(segment) for segment in input_paths[chromosome]]
            output_records[chromosome] = sequence
            prototypes.append(
                {
                    "chr": chromosome,
                    "status": "unresolved",
                    "reason": "q0_supported_short_components_retained" if protected_short else "no_component_lt_100000",
                    "protected_q0_components": protected_short,
                    "kept": [[start + 1, end] for start, end in kept0],
                    "removed": [],
                }
            )
            continue
        # Keep original gaps between adjacent retained components. Only a
        # removed component warrants collapsing its surrounding separation;
        # an edit elsewhere must not silently normalize an unrelated 137-N
        # input adjacency to a fresh 100-N gap. Grouped retained intervals also
        # make this exact behavior replayable with the existing event format.
        kept_groups = []
        removed_set = set(removed0)
        adjacent = False
        for start, end in components:
            if (start, end) in removed_set:
                adjacent = False
                continue
            if adjacent:
                kept_groups[-1] = (kept_groups[-1][0], end)
            else:
                kept_groups.append((start, end))
            adjacent = True
        kept0 = kept_groups
        filtered_path: list[dict[str, object]] = []
        for index, (start, end) in enumerate(kept0):
            if index:
                collapsed_start = kept0[index - 1][1]
                collapsed_segments = slice_path(
                    input_paths[chromosome], collapsed_start, start
                )
                origin_object_ids = sorted(
                    {
                        str(object_id)
                        for segment in collapsed_segments
                        for object_id in segment.get("origin_object_ids", [])
                    }
                )
                connector = {
                    "segment_kind": "gap",
                    "length": FILTER_CONNECTOR_LENGTH,
                    "dataset_name": "",
                    "contig_name": "",
                    "source_start": None,
                    "source_end": None,
                    "orientation": "",
                    "source_card_key": "",
                    "evidence_ids": [],
                }
                if origin_object_ids:
                    connector["origin_object_ids"] = origin_object_ids
                filtered_path.append(connector)
            filtered_path.extend(slice_path(input_paths[chromosome], start, end))
        output_paths[chromosome] = filtered_path
        output_records[chromosome] = path_sequence(filtered_path, sources)
        prototypes.append(
            {
                "chr": chromosome,
                "status": "accepted",
                "reason": f"removed_{len(removed0)}_isolated_components_lt_100000",
                "kept": [[start + 1, end] for start, end in kept0],
                "removed": [[start + 1, end] for start, end in removed0],
                "protected_q0_components": protected_short,
            }
        )
    return output_paths, output_records, prototypes


def apply_filter(
    run_id: str,
    chromosome_order: list[str],
    input_paths: dict[str, list[dict[str, object]]],
    input_records: dict[str, str],
    q_input_sha256: str,
    sources: dict[tuple[str, str], str],
    *,
    stage: str = "step2",
    q_input_version: str = "q1",
    q_output_version: str = "q2",
    protected_intervals=None,
    protection_identity="",
) -> tuple[dict[str, list[dict[str, object]]], dict[str, str], list[dict[str, object]]]:
    output_paths, output_records, prototypes = filter_paths(
        chromosome_order,
        input_paths,
        input_records,
        sources,
        protected_intervals=protected_intervals,
    )
    q_output_bytes = bytearray()
    for chromosome in chromosome_order:
        q_output_bytes.extend(f">{chromosome}\n".encode("utf-8"))
        for start in range(0, len(output_records[chromosome]), 80):
            q_output_bytes.extend((output_records[chromosome][start : start + 80] + "\n").encode("utf-8"))
    q_output_sha256 = sha256_bytes(bytes(q_output_bytes))
    events: list[dict[str, object]] = []
    for prototype in prototypes:
        chromosome = str(prototype["chr"])
        object_id = stable_id(
            "component-filter",
            [run_id, chromosome, prototype["kept"], prototype["removed"]],
            22,
        )
        events.append(
            {
                "run_id": run_id,
                "event_id": stable_id("event", [run_id, stage, object_id], 24),
                "stage": stage,
                "chr": chromosome,
                "object_id": object_id,
                "action": "filter_component",
                "status": prototype["status"],
                "reason": prototype["reason"],
                "q_before": {
                    "version": q_input_version,
                    "start": 1,
                    "end": len(input_records[chromosome]),
                    "sha256": q_input_sha256,
                },
                "q_after": {
                    "version": q_output_version,
                    "start": 1,
                    "end": len(output_records[chromosome]),
                    "sha256": q_output_sha256,
                },
                "source": None,
                "evidence_ids": [],
                "usage_ids": [],
                "source_card_key": "",
                "final_path_segment_id": "",
                "edit": {
                    "operation": "retain_components",
                    "kept_intervals": prototype["kept"],
                    "removed_intervals": prototype["removed"],
                    "min_component_length": MIN_COMPONENT_LENGTH,
                    "connector_length": FILTER_CONNECTOR_LENGTH,
                    **({"q0_protection": {
                        "authorization_id": protection_identity,
                        "retained_components": prototype.get("protected_q0_components", []),
                    }} if protection_identity else {}),
                },
            }
        )
    if replay_filter_records(input_records, events) != output_records:
        fail(f"{stage} filter events do not deterministically reconstruct {q_output_version}")
    return output_paths, output_records, events

def candidate_public_row(candidate: dict[str, object]) -> dict[str, object]:
    row = {field: candidate.get(field, "") for field in CANDIDATE_FIELDS}
    row["identity"] = f"{float(candidate['identity']):.9f}"
    return row

def stage_evidence_rows(
    stage: str,
    q_input_version: str,
    q_input_sha256: str,
    donor_set: dict[str, str],
    tool: dict[str, str],
    artifact_identity_by_chr: dict[str, dict[str, str]],
    candidates: list[dict[str, object]],
) -> list[dict[str, object]]:
    rows: list[dict[str, object]] = []
    parameters = {
        "flank_length": FLANK_LENGTH,
        "min_gap_length": MIN_GAP_LENGTH,
        "min_alignment_length": MIN_ALIGNMENT_LENGTH,
        "min_identity": MIN_IDENTITY,
        "max_fill_length": MAX_FILL_LENGTH,
        "preset": PRESET,
        "cigar": True,
    }
    for candidate in candidates:
        artifacts = artifact_identity_by_chr[str(candidate["chr"])]
        evidence_id = _definitive_evidence_id(candidate)
        candidate["evidence_id"] = evidence_id
        rows.append(
            {
                "evidence_id": evidence_id,
                "stage": stage,
                "evidence_type": "flank_pair_alignment",
                "status": candidate["outcome"],
                "q_version": q_input_version,
                "q_source_sha256": q_input_sha256,
                "query_artifact_relpath": artifacts["query_relpath"],
                "query_sha256": artifacts["query_sha256"],
                "donor_set_id": donor_set["donor_set_id"],
                "target_artifact_relpath": donor_set["fasta_relpath"],
                "target_sha256": donor_set["fasta_sha256"],
                "source_dataset": candidate["source_dataset"],
                "source_contig": candidate["source_contig"],
                "source_start": candidate["source_start"],
                "source_end": candidate["source_end"],
                "orientation": candidate["orientation"],
                "target_chr": candidate["chr"],
                "target_start": candidate["target_start"],
                "target_end": candidate["target_end"],
                "tool": "minimap2",
                "tool_version": tool["version"],
                "preset": PRESET,
                "parameters_json": canonical_json(parameters),
                "raw_artifact_relpath": artifacts["raw_relpath"],
                "raw_artifact_sha256": artifacts["raw_sha256"],
                "coordinate_system": "paf_0_based_half_open",
                "projection_status": "projected",
            }
        )
    return rows
