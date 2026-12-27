#!/usr/bin/env python3

"""Publish LGZ-used source cards, display PAF evidence, and package integrity."""

from __future__ import annotations

try:
    from workspace_layout import workspace_join
except ModuleNotFoundError:
    from .workspace_layout import workspace_join


try:
    from run_resources import execution_threads
except ModuleNotFoundError:  # Imported through server.tools.
    from .run_resources import execution_threads

try:
    from project_minimap import project_policy, mapping_flags
except ModuleNotFoundError:
    from .project_minimap import project_policy, mapping_flags

import argparse
from itertools import chain
import json
import os
import re

try:
    from runtime_verification import strict_verify, paf_edges
except ModuleNotFoundError:
    from .runtime_verification import strict_verify, paf_edges
import shlex
import shutil
import subprocess
import tempfile
from collections import defaultdict
from pathlib import Path

try:
    from lgz_contract import ContractError, validate_contract
    from lgz_display_schedule import ordered_display_map, reservation
    from lgz_core.contract.validation_pass import DEFER_ENV, READY
    from lgz_core import *
    from lgz_core.common import *
except ModuleNotFoundError:  # Imported as server.tools.grt_evidence_package.
    from .lgz_contract import ContractError, validate_contract
    from .lgz_display_schedule import ordered_display_map, reservation
    from .lgz_core.contract.validation_pass import DEFER_ENV, READY
    from .lgz_core import *
    from .lgz_core.common import *


from functools import lru_cache
from contextvars import ContextVar

_prepared_hashes = ContextVar("prepared_hashes", default={})

@lru_cache(maxsize=8192)
def _digest_at(path, size, mtime, inode):
    return sha256_file(path)

def artifact_digest(path):
    st = path.stat()
    path = path.resolve()
    return (_prepared_hashes.get().get((path, st.st_size, st.st_mtime_ns))
            or _digest_at(path, st.st_size, st.st_mtime_ns, st.st_ino))

ENGINE_VERSION = 3
DISPLAY_PRESET = "asm5"
USED_CONTIG_FIELDS = [
    "source_card_key",
    "dataset_name",
    "contig_name",
    "original_assignment",
    "target_chr",
    "placement_mode",
    "ref_alignment_status",
    "anchor_start",
    "orientation",
    "ref_evidence_ids_json",
    "accepted_event_ids_json",
    "final_path_segment_ids_json",
    "pairwise_evidence_ids_json",
]
DATASET_FIELDS = [
    "dataset_name",
    "assembler",
    "assembler_version",
    "fasta_relpath",
    "fai_relpath",
    "self_alignment_available",
]


def source_length(sequence_or_length):
    return sequence_or_length if isinstance(sequence_or_length, int) else len(sequence_or_length)


def json_list(values: list[str]) -> str:
    return json.dumps(sorted(values), ensure_ascii=True, separators=(",", ":"))


def relative(server_dir: Path, path: Path) -> str:
    return path.resolve().relative_to(server_dir.resolve()).as_posix()


def read_events(path: Path) -> list[dict[str, object]]:
    if not path.is_file():
        fail(f"required event registry is missing: {path}")
    rows: list[dict[str, object]] = []
    with path.open(encoding="utf-8") as handle:
        for line_number, line in enumerate(handle, start=1):
            if not line.strip():
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError as exc:
                fail(f"invalid event JSON at {path}:{line_number}: {exc}")
            if not isinstance(row, dict):
                fail(f"event at {path}:{line_number} is not an object")
            rows.append(row)
    return rows


def path_producing(event: dict[str, object]) -> bool:
    return event.get("action") in {"fill", "patch", "refill", "extend_telomere"} or (
        event.get("action") == "replace"
        and isinstance(event.get("edit"), dict)
        and event["edit"].get("replacement_kind") == "source"
    )


def final_segment_anchors(final_path: dict[str, object]) -> dict[str, tuple[str, int]]:
    anchors: dict[str, tuple[str, int]] = {}
    chromosomes = final_path.get("chromosomes")
    if not isinstance(chromosomes, list):
        fail("grt_final_path.json lacks chromosomes")
    for chromosome in chromosomes:
        if not isinstance(chromosome, dict) or not isinstance(chromosome.get("segments"), list):
            fail("grt_final_path.json has an invalid chromosome")
        cursor = 1
        for segment in chromosome["segments"]:
            if not isinstance(segment, dict):
                fail("grt_final_path.json has an invalid segment")
            segment_id = str(segment.get("segment_id", ""))
            length = int(segment.get("length", 0))
            if not segment_id or length < 1 or segment_id in anchors:
                fail(f"invalid or duplicate Final Path segment: {segment_id}")
            anchors[segment_id] = (str(chromosome.get("chr", "")), cursor)
            cursor += length
    return anchors


def accepted_source_cards(
    events: list[dict[str, object]],
    assignments: dict[tuple[str, str], set[str]],
    segment_anchors: dict[str, tuple[str, int]],
    assignment_baselines: dict[tuple[str, str, str], tuple[str, int]],
    *, final_path=None, q0_lineage=None,
) -> list[dict[str, object]]:
    grouped: dict[str, list[dict[str, object]]] = defaultdict(list)
    for event in events:
        if event.get("status") != "accepted" or event.get("source") is None or not path_producing(event):
            continue
        source = event["source"]
        if not isinstance(source, dict):
            fail(f"accepted event {event.get('event_id')} has invalid source")
        candidate = {
            "source_dataset": source.get("dataset"),
            "source_contig": source.get("contig"),
            "chr": event.get("chr"),
        }
        original_assignment, placement_mode, expected_key = source_assignment(assignments, candidate)
        if source.get("original_assignment") != original_assignment:
            fail(f"accepted event {event.get('event_id')} has stale original_assignment")
        if event.get("source_card_key") != expected_key:
            fail(f"accepted event {event.get('event_id')} has a non-canonical source_card_key")
        segment_id = str(event.get("final_path_segment_id", ""))
        if segment_id not in segment_anchors or segment_anchors[segment_id][0] != event.get("chr"):
            fail(f"accepted event {event.get('event_id')} lacks its Final Path segment")
        if source.get("orientation") not in {"+", "-"}:
            fail(f"accepted event {event.get('event_id')} has invalid source orientation")
        grouped[expected_key].append({**event, "_placement_mode": placement_mode,
                                      "_path_anchor": segment_anchors[segment_id][1]})

    if q0_lineage is not None:
        for chromosome in final_path["chromosomes"]:
            for segment in chromosome["segments"]:
                if segment["kind"] == "gap" or segment.get("event_id"):
                    continue
                source = segment["source"]
                if not q0_lineage.covers(chromosome["chr"], source, segment["evidence_ids"]):
                    fail(f"Final Path source {segment['segment_id']} lacks frozen q0 provenance")
                original, mode, card_key = source_assignment(assignments, {
                    "source_dataset": source["dataset"], "source_contig": source["contig"],
                    "chr": chromosome["chr"],
                })
                # A display placement is not a repair event. Keep its event link
                # empty and link the actual retained segment back to frozen q0.
                grouped[card_key].append({
                    "source": {**source, "original_assignment": original},
                    "chr": chromosome["chr"], "event_id": None,
                    "final_path_segment_id": segment["segment_id"],
                    "_placement_mode": mode,
                    "_path_anchor": segment_anchors[segment["segment_id"]][1],
                })

    cards: list[dict[str, object]] = []
    for card_key in sorted(grouped):
        card_events = sorted(grouped[card_key], key=lambda row: str(row["event_id"]))
        prototype = card_events[0]
        source = prototype["source"]
        identities = {
            (
                str(event["source"]["dataset"]),
                str(event["source"]["contig"]),
                str(event["chr"]),
                str(event["_placement_mode"]),
            )
            for event in card_events
        }
        if len(identities) != 1:
            fail(f"source card {card_key} has incompatible accepted placements")
        # A source card is a full-contig display placement, not an individual
        # Final Path slice. Inversions can legitimately use slices of one contig
        # in both directions; event/segment directions remain exact and separate.
        if prototype["_placement_mode"] == "normal":
            baseline = assignment_baselines.get(
                (str(source["dataset"]), str(source["contig"]), str(prototype["chr"]))
            )
            if baseline is None:
                fail(f"normal used source {card_key} lacks an assignment baseline")
            display_orientation = baseline[0]
        else:
            # With no target assignment, use the first retained path slice as a
            # deterministic display fallback, consistent with grt_anchor.
            first = min(card_events, key=lambda row: (int(row["_path_anchor"]), str(row["event_id"])))
            display_orientation = str(first["source"]["orientation"])
        if display_orientation not in {"+", "-"}:
            fail(f"source card {card_key} has invalid display orientation")
        cards.append(
            {
                "source_card_key": card_key,
                "dataset_name": str(source["dataset"]),
                "contig_name": str(source["contig"]),
                "original_assignment": str(source["original_assignment"]),
                "target_chr": str(prototype["chr"]),
                "placement_mode": str(prototype["_placement_mode"]),
                "orientation": display_orientation,
                "event_ids": [str(event["event_id"]) for event in card_events if event["event_id"]],
                "segment_ids": [str(event["final_path_segment_id"]) for event in card_events],
                "grt_anchor": min(int(event["_path_anchor"]) for event in card_events),
            }
        )
    return cards


def index_source_paf(path: Path, wanted):
    hits = defaultdict(list)
    if not path.is_file():
        fail(f"source-vs-reference PAF is missing: {path}")
    with path.open(encoding="utf-8") as handle:
        for line_number, raw_line in enumerate(handle, start=1):
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            fields = line.split("\t")
            if len(fields) < 12:
                fail(f"invalid PAF row at {path}:{line_number}")
            contig = fields[0]
            if contig not in wanted:
                continue
            source_length = wanted[contig]
            try:
                qlen, qstart, qend = map(int, fields[1:4])
                tlen, tstart, tend = map(int, fields[6:9])
                matches, block_length, mapq = map(int, fields[9:12])
            except ValueError:
                fail(f"non-integer PAF fields at {path}:{line_number}")
            strand = fields[4]
            if (
                qlen != source_length
                or strand not in {"+", "-"}
                or not (0 <= qstart < qend <= qlen)
                or not (0 <= tstart < tend <= tlen)
                or block_length < 1
            ):
                fail(f"inconsistent source PAF row at {path}:{line_number}")
            anchor = (
                tstart + 1 - (qstart + 1) + 1
                if strand == "+"
                else tstart + 1 - source_length + qend
            )
            hits[contig].append(
                {
                    "target": fields[5],
                    "target_start": tstart + 1,
                    "target_end": tend,
                    "matches": matches,
                    "block_length": block_length,
                    "mapq": mapq,
                    "strand": strand,
                    "anchor": max(1, anchor),
                    "line_number": line_number,
                }
            )
    return hits


@lru_cache(maxsize=256)
def alignment_profile(server_dir: Path, dataset_name: str) -> tuple[str, str, str]:
    options = {
        row["key"]: row["value"]
        for row in read_tsv(workspace_join(server_dir, "metadata/prepare_options.tsv"), ["key", "value"])
    }
    tool = options.get("alignment_engine", "unknown")
    version_path = workspace_join(server_dir, f"runs/{dataset_name}_vs_ref/tool_version.txt")
    version = version_path.read_text(encoding="utf-8").strip() if version_path.is_file() else "unknown"
    return tool, version[:200], options.get("minimap_preset", "")


def build_ref_evidence(
    server_dir: Path,
    card: dict[str, object],
    source_sequence: str,
    dataset_row: dict[str, str],
    reference_row: dict[str, str],
    hits=None,
) -> tuple[dict[str, object], str, int]:
    dataset = str(card["dataset_name"])
    contig = str(card["contig_name"])
    target_chr = str(card["target_chr"])
    paf_path = workspace_join(server_dir, f"runs/{dataset}_vs_ref/result.paf")
    if hits is None:
        hits = index_source_paf(paf_path, {contig:source_length(source_sequence)})[contig]
    target_hits = [hit for hit in hits if hit["target"] == target_chr]
    hit_chromosomes = sorted({str(hit["target"]) for hit in hits})
    if target_hits:
        status = "multi_hit" if len(hits) > 1 else (
            "hit" if card["original_assignment"] == "assigned" else "weak_hit"
        )
        best = sorted(
            target_hits,
            key=lambda hit: (
                -int(hit["block_length"]),
                -int(hit["matches"]),
                # PAF 255 means unavailable, not greater confidence than 60
                # (or a known zero). Preserve the raw field and geometry.
                int(hit["mapq"]) == 255,
                -int(hit["mapq"]),
                int(hit["target_start"]),
                int(hit["line_number"]),
            ),
        )[0]
        anchor = int(best["anchor"])
        evidence_target_chr = target_chr
        target_start = int(best["target_start"])
        target_end = int(best["target_end"])
        anchor_source = "reference_paf"
    elif hits:
        status = "other_chr_only"
        best = sorted(
            hits,
            key=lambda hit: (-int(hit["block_length"]), -int(hit["matches"]), str(hit["target"])),
        )[0]
        anchor = int(card["grt_anchor"])
        evidence_target_chr = str(best["target"])
        target_start = int(best["target_start"])
        target_end = int(best["target_end"])
        anchor_source = "grt_final_path"
    else:
        status = "no_hit"
        best = None
        anchor = int(card["grt_anchor"])
        evidence_target_chr = ""
        target_start = ""
        target_end = ""
        anchor_source = "grt_final_path"

    dataset_path = workspace_join(server_dir, dataset_row["fasta_relpath"])
    reference_path = workspace_join(server_dir, reference_row["fasta_relpath"])
    tool, version, preset = alignment_profile(server_dir, dataset)
    parameters = {
        "anchor_source": anchor_source,
        "hit_chromosomes": hit_chromosomes,
        "role": "source_ref_profile",
        "source_hit_count": len(hits),
        "target_hit_count": len(target_hits),
    }
    evidence_id = stable_id(
        "grt-ref-profile",
        [card["source_card_key"], artifact_digest(paf_path), parameters],
        24,
    )
    row = {
        "evidence_id": evidence_id,
        "stage": "assignment",
        "evidence_type": "grt_usage_ref_profile",
        "status": "accepted",
        "q_version": "",
        "q_source_sha256": "",
        "query_artifact_relpath": dataset_row["fasta_relpath"],
        "query_sha256": artifact_digest(dataset_path),
        "donor_set_id": "",
        "target_artifact_relpath": reference_row["fasta_relpath"],
        "target_sha256": artifact_digest(reference_path),
        "source_dataset": dataset,
        "source_contig": contig,
        "source_start": 1,
        "source_end": source_length(source_sequence),
        "orientation": card["orientation"],
        "target_chr": evidence_target_chr,
        "target_start": target_start,
        "target_end": target_end,
        "tool": tool,
        "tool_version": version,
        "preset": preset,
        "parameters_json": canonical_json(parameters),
        "raw_artifact_relpath": relative(server_dir, paf_path),
        "raw_artifact_sha256": artifact_digest(paf_path),
        "coordinate_system": "paf_0_based_half_open",
        "projection_status": "projected",
    }
    return row, status, max(1, anchor)


def existing_display_evidence(
    server_dir: Path,
    card: dict[str, object],
    source_sequence: str,
    dataset_rows: list[dict[str, str]],
) -> list[dict[str, object]]:
    names = [row["dataset_name"] for row in dataset_rows]
    source_dataset = str(card["dataset_name"])
    chr_name = str(card["target_chr"])
    if source_dataset not in names:
        fail(f"source card dataset is absent: {source_dataset}")
    chr_run = workspace_join(server_dir, f"runs/chr_{chr_name}")
    results: list[dict[str, object]] = []
    for other_dataset in sorted(names):
        source_fasta = chr_run / f"datasets/{source_dataset}.fa"
        other_fasta = chr_run / f"datasets/{other_dataset}.fa"
        if not source_fasta.is_file() or not other_fasta.is_file():
            continue
        if other_dataset == source_dataset:
            run_dir = chr_run / f"{source_dataset}_vs_self"
            left_fasta = right_fasta = source_fasta
            source_role = "both"
        else:
            # New q0 runs canonicalize pair direction independently of --ds
            # order. Also accept the actual reverse path in existing bundles.
            left_name, right_name = sorted((source_dataset, other_dataset))
            run_dir = chr_run / f"{left_name}_vs_{right_name}"
            reverse_dir = chr_run / f"{right_name}_vs_{left_name}"
            if not (run_dir / "result.paf").is_file() and (reverse_dir / "result.paf").is_file():
                left_name, right_name = right_name, left_name
                run_dir = reverse_dir
            left_fasta = chr_run / f"datasets/{left_name}.fa"
            right_fasta = chr_run / f"datasets/{right_name}.fa"
            source_role = "target" if source_dataset == left_name else "query"
        paf_path = run_dir / "result.paf"
        if not paf_path.is_file():
            continue
        tool, version, preset = alignment_profile(server_dir, source_dataset)
        parameters = {
            "provenance": "existing_main_view",
            "role": "display_pairwise",
            "source_paf_role": source_role,
            "target_dataset": other_dataset,
        }
        evidence_id = stable_id(
            "grt-display-existing",
            [card["source_card_key"], relative(server_dir, paf_path), artifact_digest(paf_path)],
            24,
        )
        results.append(
            {
                "evidence_id": evidence_id,
                "stage": "display_pairwise",
                "evidence_type": "grt_usage_display_pairwise",
                "status": "accepted",
                "q_version": "",
                "q_source_sha256": "",
                "query_artifact_relpath": relative(server_dir, right_fasta),
                "query_sha256": artifact_digest(right_fasta),
                "donor_set_id": "",
                "target_artifact_relpath": relative(server_dir, left_fasta),
                "target_sha256": artifact_digest(left_fasta),
                "source_dataset": source_dataset,
                "source_contig": card["contig_name"],
                "source_start": 1,
                "source_end": source_length(source_sequence),
                "orientation": card["orientation"],
                "target_chr": chr_name,
                "target_start": "",
                "target_end": "",
                "tool": tool,
                "tool_version": version,
                "preset": preset,
                "parameters_json": canonical_json(parameters),
                "raw_artifact_relpath": relative(server_dir, paf_path),
                "raw_artifact_sha256": artifact_digest(paf_path),
                "coordinate_system": "paf_0_based_half_open",
                "projection_status": "native",
            }
        )
    return results


def run_display_minimap(
    executable: dict[str, str],
    threads: int,
    run_dir: Path,
    target_records: list[tuple[str, str]],
    query_record: tuple[str, str],
    *, mapper_threads: int | None = None,
) -> tuple[Path, Path, Path]:
    run_dir.mkdir(parents=True, exist_ok=True)
    target_path = run_dir / "target.fa"
    query_path = run_dir / "query.fa"
    result_path = run_dir / "result.paf"
    checkpoint_path = run_dir / "checkpoint.json"
    write_fasta(target_path, target_records)
    write_fasta(query_path, [query_record])
    command = [
        executable["resolved"],
        "-x",
        DISPLAY_PRESET,
        *mapping_flags(executable),
        "-c",
        "--secondary=no",
        "-t",
        str(threads),
        "-o",
        str(result_path),
        str(target_path),
        str(query_path),
    ]
    fingerprint = stable_id(
        "display-pairwise",
        {
            "engine_version": ENGINE_VERSION,
            "query_sha256": artifact_digest(query_path),
            "target_sha256": artifact_digest(target_path),
            "tool_sha256": executable["sha256"],
            "command": command[1:],
        },
        40,
    )
    cached = False
    if checkpoint_path.is_file() and result_path.is_file():
        try:
            checkpoint = json.loads(checkpoint_path.read_text(encoding="utf-8"))
            cached = (
                checkpoint.get("fingerprint") == fingerprint
                and checkpoint.get("result_sha256") == artifact_digest(result_path)
            )
        except json.JSONDecodeError:
            cached = False
    if not cached:
        # Preserve the prepared command in the historical cache identity.
        command[command.index("-t") + 1] = str(execution_threads(threads) if mapper_threads is None else mapper_threads)
        # A killed mapper cannot replace a previously committed PAF or turn
        # a partial new stream into an apparent zero-exit cache hit.
        with tempfile.TemporaryDirectory(prefix=".mapping-", dir=run_dir) as temporary:
            staged = Path(temporary) / "result.paf"
            command[command.index("-o") + 1] = str(staged)
            (run_dir / "command.txt").write_text(shlex.join(command) + "\n", encoding="utf-8", newline="")
            with (run_dir / "stdout.log").open("w", encoding="utf-8") as stdout_handle, (
                run_dir / "stderr.log"
            ).open("w", encoding="utf-8") as stderr_handle:
                completed = subprocess.run(
                    command,
                    check=False,
                    cwd=run_dir,
                    stdout=stdout_handle,
                    stderr=stderr_handle,
                    text=True,
                )
            if completed.returncode != 0 or not staged.is_file():
                fail(f"display minimap2 failed ({completed.returncode}): {run_dir}")
            paf_edges(staged, allow_empty=True)
            os.replace(staged, result_path)
        atomic_write_json(
            checkpoint_path,
            {
                "workflow": WORKFLOW,
                "engine_version": ENGINE_VERSION,
                "fingerprint": fingerprint,
                "result_sha256": artifact_digest(result_path),
            },
        )
    return query_path, target_path, result_path


def supplemental_rows_by_card(server_dir, cards, sources, dataset_rows, visible, minimap, threads):
    jobs = []
    for card in cards:
        if card["placement_mode"] == "normal":
            continue
        source_key = (card["dataset_name"], card["contig_name"])
        for dataset_row in dataset_rows:
            dataset = dataset_row["dataset_name"]
            targets = [(name, seq) for name, seq in visible.get((card["target_chr"], dataset), ())
                       if (dataset, name) != source_key]
            if targets:
                jobs.append((card, sources[source_key], dataset, targets))

    def cost(job):
        return reservation(len(job[1]), sum(len(seq) for _, seq in job[3]))

    def run(job):
        return supplemental_pair(server_dir, minimap, threads, *job)

    by_card = defaultdict(list)
    for job, row in zip(jobs, ordered_display_map(jobs, cost, run, execution_threads(threads))):
        by_card[job[0]["source_card_key"]].append(row)
    return by_card


def supplemental_pair(server_dir, minimap, threads, card, source_sequence, target_dataset, target_records):
    card_dir = stable_id("card", card["source_card_key"], 20)
    run_dir = workspace_join(server_dir, f"grt/evidence/display/by_card/{card_dir}/{target_dataset}")
    query_path, target_path, paf_path = run_display_minimap(
        minimap,
        threads,
        run_dir,
        target_records,
        (str(card["contig_name"]), source_sequence), mapper_threads=1,
    )
    parameters = {
        "provenance": "grt_supplement",
        "role": "display_pairwise",
        "target_dataset": target_dataset,
        "target_members": [name for name, _sequence in target_records],
    }
    evidence_id = stable_id(
        "grt-display-supplement",
        [card["source_card_key"], target_dataset, artifact_digest(paf_path)],
        24,
    )
    return {
        "evidence_id": evidence_id,
        "stage": "display_pairwise",
        "evidence_type": "grt_usage_display_pairwise",
        "status": "accepted",
        "q_version": "",
        "q_source_sha256": "",
        "query_artifact_relpath": relative(server_dir, query_path),
        "query_sha256": artifact_digest(query_path),
        "donor_set_id": "",
        "target_artifact_relpath": relative(server_dir, target_path),
        "target_sha256": artifact_digest(target_path),
        "source_dataset": card["dataset_name"],
        "source_contig": card["contig_name"],
        "source_start": 1,
        "source_end": source_length(source_sequence),
        "orientation": card["orientation"],
        "target_chr": card["target_chr"],
        "target_start": "",
        "target_end": "",
        "tool": "minimap2",
        "tool_version": minimap["version"],
        "preset": DISPLAY_PRESET,
        "parameters_json": canonical_json(parameters),
        "raw_artifact_relpath": relative(server_dir, paf_path),
        "raw_artifact_sha256": artifact_digest(paf_path),
        "coordinate_system": "paf_0_based_half_open",
        "projection_status": "native",
    }


def indexed_sources(root, datasets, wanted):
    """Read only supplemental contigs; FAI offsets count bytes including wrapped line endings."""
    result = {}
    for row in datasets:
        ds = row["dataset_name"]
        with workspace_join(root, row["fai_relpath"]).open() as index, workspace_join(root, row["fasta_relpath"]).open("rb") as fa:
            for line in index:
                name, length, offset, bases, width, *_ = line.rstrip().split("\t")
                if (ds, name) not in wanted:
                    continue
                length, offset, bases, width = map(int, (length, offset, bases, width))
                if length <= 0 or bases <= 0 or width < bases or offset < 0:
                    fail(f"invalid FAI for {ds}:{name}")
                fa.seek(offset)
                raw = fa.read(length + (length - 1) // bases * (width - bases))
                sequence = raw.translate(None, b"\r\n").decode("ascii").upper()
                if len(sequence) != length or ">" in sequence:
                    fail(f"inconsistent indexed sequence for {ds}:{name}")
                result[ds, name] = sequence
    if result.keys() != wanted:
        fail("missing supplemental source in FASTA index")
    return result


def visible_members(
    cards: list[dict[str, object]],
    assignment_rows: list[dict[str, str]],
    sources: dict[tuple[str, str], str],
) -> dict[tuple[str, str], list[tuple[str, str]]]:
    members: dict[tuple[str, str], set[tuple[str, str]]] = defaultdict(set)
    for row in assignment_rows:
        members[(row["assigned_chr_name"], row["dataset_name"])].add(
            (row["seq_name"], sources[(row["dataset_name"], row["seq_name"])])
        )
    for card in cards:
        if card["placement_mode"] in {"grt_promoted", "cross_chr_grt_usage"}:
            key = (str(card["dataset_name"]), str(card["contig_name"]))
            members[(str(card["target_chr"]), str(card["dataset_name"]))].add(
                (key[1], sources[key])
            )
    return {key: sorted(values) for key, values in members.items()}


def cleanup_stale_display_dirs(server_dir: Path, cards: list[dict[str, object]]) -> None:
    root = workspace_join(server_dir, "grt/evidence/display/by_card")
    if not root.is_dir():
        return
    expected = {
        stable_id("card", card["source_card_key"], 20)
        for card in cards
        if card["placement_mode"] in {"grt_promoted", "cross_chr_grt_usage"}
    }
    for child in root.iterdir():
        if child.name in expected:
            continue
        if child.is_dir():
            shutil.rmtree(child)
        else:
            child.unlink()


def execute(args: argparse.Namespace) -> None:
    root = args.server_dir.resolve()
    receipt = workspace_join(root, "grt/checkpoints/donor_freeze.json")
    known = {}
    if not strict_verify() and receipt.is_file():
        cp = json.loads(receipt.read_bytes())
        stamps = cp.get("input_stamps", {})
        if cp.get("status") == "success" and stamps:
            for r in cp["fingerprint_payload"]["inputs"]:
                name = r["path"]
                stamp, digest = stamps.get(name), r.get("sha256")
                if (isinstance(stamp, list) and len(stamp) == 2 and all(type(n) is int for n in stamp)
                        and isinstance(digest, str) and re.fullmatch(r"[0-9a-f]{64}", digest)):
                    known[((root / name).resolve(), *stamp)] = digest
    token = _prepared_hashes.set(known)
    try:
        _execute(args)
    finally:
        _prepared_hashes.reset(token)
        _digest_at.cache_clear()
        alignment_profile.cache_clear()


def _execute(args: argparse.Namespace) -> None:
    server_dir = args.server_dir.resolve()
    package = read_single(workspace_join(server_dir, "metadata/package.tsv"))
    if (
        package.get("workflow") != WORKFLOW
        or package.get("schema_version") not in {SCHEMA_VERSION, "3", "4", "6"}
        or package.get("grt_precompute_enabled") != "true"
        or package.get("recipe_locked") != "true"
    ):
        fail("unsupported package workflow/schema; evidence packaging has no legacy fallback")

    defer_validation = (os.environ.get(DEFER_ENV) == "1" and os.environ.get("GPM_REPORT_UNIT_ID") == "finalize_evidence"
            and os.environ.get("GPM_REPORT_RUN_ID"))
    dataset_rows = read_tsv(workspace_join(server_dir, "metadata/datasets.tsv"), DATASET_FIELDS)
    datasets = {row["dataset_name"]: row for row in dataset_rows}
    reference = read_single(
        workspace_join(server_dir, "metadata/reference.tsv"),
        ["reference_name", "species_name", "assembly_label", "fasta_relpath", "fai_relpath"],
    )
    assignment_rows = read_tsv(
        workspace_join(server_dir, "metadata/chr_assignments.tsv"), CHR_ASSIGNMENT_FIELDS
    )
    assignments: dict[tuple[str, str], set[str]] = defaultdict(set)
    assignment_baselines: dict[tuple[str, str, str], tuple[str, int]] = {}
    for row_number, row in enumerate(assignment_rows, start=2):
        source_key = (row["dataset_name"], row["seq_name"])
        chromosome = row["assigned_chr_name"]
        baseline_key = (*source_key, chromosome)
        if baseline_key in assignment_baselines:
            fail(
                f"duplicate chr assignment for {source_key[0]}:{source_key[1]}:"
                f"{chromosome} at row {row_number}"
            )
        try:
            anchor_start = int(row["anchor_start"])
        except ValueError:
            fail(
                f"invalid chr assignment anchor_start at row {row_number}: "
                f"{row['anchor_start']!r}"
            )
        assignments[source_key].add(chromosome)
        assignment_baselines[baseline_key] = (row["source_orientation"], anchor_start)
    events = read_events(workspace_join(server_dir, "metadata/grt_events.jsonl"))
    final_path = json.loads(
        (workspace_join(server_dir, "metadata/grt_final_path.json")).read_text(encoding="utf-8")
    )
    q0_lineage = None
    if package["schema_version"] in {"3", "4", "6"}:
        try:
            from lgz_core.q0_lineage import Q0Lineage, display_peer_keys
        except ModuleNotFoundError:
            from .lgz_core.q0_lineage import Q0Lineage, display_peer_keys
        q0_lineage = Q0Lineage(read_tsv(workspace_join(server_dir, "metadata/grt_q_segments.tsv"), Q_SEGMENT_FIELDS))
    cards = accepted_source_cards(
        events, assignments, final_segment_anchors(final_path), assignment_baselines,
        final_path=final_path, q0_lineage=q0_lineage,
    )
    needs_supplement = any(card["placement_mode"] != "normal" for card in cards)
    try:
        from lgz_app_package import validate_source_locators
    except ModuleNotFoundError:
        from .lgz_app_package import validate_source_locators
    lengths = validate_source_locators(server_dir)
    sources, visible = {}, {}
    if needs_supplement:
        supplement = [c for c in cards if c["placement_mode"] != "normal"]
        targets = {c["target_chr"] for c in supplement}
        members = [r for r in assignment_rows if r["assigned_chr_name"] in targets]
        required = {(r["dataset_name"], r["seq_name"]) for r in members}
        required.update((c["dataset_name"], c["contig_name"]) for c in supplement)
        sources = indexed_sources(server_dir, dataset_rows, required)
        visible = visible_members(supplement, members, sources)
    cleanup_stale_display_dirs(server_dir, cards)

    evidence_rows = []
    retained = (
        row
        for row in iter_tsv(workspace_join(server_dir, "metadata/grt_evidence_registry.tsv"), EVIDENCE_FIELDS)
        if row["evidence_type"] not in {"grt_usage_ref_profile", "grt_usage_display_pairwise"}
    )
    minimap = {**executable_identity(args.minimap2), **project_policy(server_dir)} if needs_supplement else None
    supplements = supplemental_rows_by_card(server_dir, cards, sources, dataset_rows, visible, minimap, args.threads)
    wanted = defaultdict(dict)
    for card in cards:
        d, c = card["dataset_name"], card["contig_name"]
        wanted[d][c] = lengths[d, c]
    indexed = {d:index_source_paf(workspace_join(server_dir, f"runs/{d}_vs_ref/result.paf"), lengths)
               for d, lengths in wanted.items()}
    output_cards: list[dict[str, object]] = []
    for card in cards:
        source_key = (str(card["dataset_name"]), str(card["contig_name"]))
        source_sequence = lengths[source_key]
        ref_row, ref_status, evidence_anchor = build_ref_evidence(
            server_dir,
            card,
            source_sequence,
            datasets[source_key[0]],
            reference,
            indexed[source_key[0]][source_key[1]],
        )
        evidence_rows.append(ref_row)
        if card["placement_mode"] == "normal":
            baseline = assignment_baselines.get(
                (*source_key, str(card["target_chr"]))
            )
            if baseline is None:
                fail(
                    f"normal used source {card['source_card_key']} lacks an assignment baseline"
                )
            baseline_orientation, anchor = baseline
            if card["orientation"] != baseline_orientation:
                fail(
                    f"normal used source {card['source_card_key']} orientation "
                    "disagrees with chr_assignments.tsv"
                )
            pairwise_rows = existing_display_evidence(
                server_dir, card, source_sequence, dataset_rows
            )
        else:
            anchor = evidence_anchor
            pairwise_rows = supplements[card["source_card_key"]]
        if not pairwise_rows and (q0_lineage is None or display_peer_keys(card, assignments, cards)):
            fail(
                f"used source {card['source_card_key']} has no display-pairwise target; "
                "the main-view alignment set is incomplete"
            )
        evidence_rows.extend(pairwise_rows)
        output_cards.append(
            {
                "source_card_key": card["source_card_key"],
                "dataset_name": card["dataset_name"],
                "contig_name": card["contig_name"],
                "original_assignment": card["original_assignment"],
                "target_chr": card["target_chr"],
                "placement_mode": card["placement_mode"],
                "ref_alignment_status": ref_status,
                "anchor_start": anchor,
                "orientation": card["orientation"],
                "ref_evidence_ids_json": json_list([str(ref_row["evidence_id"])]),
                "accepted_event_ids_json": json_list(card["event_ids"]),
                "final_path_segment_ids_json": json_list(card["segment_ids"]),
                "pairwise_evidence_ids_json": json_list(
                    [str(row["evidence_id"]) for row in pairwise_rows]
                ),
            }
        )

    metadata = workspace_join(server_dir, "metadata")
    atomic_write_tsv(metadata / "grt_evidence_registry.tsv", EVIDENCE_FIELDS, chain(retained, evidence_rows))
    atomic_write_tsv(metadata / "grt_used_contigs.tsv", USED_CONTIG_FIELDS, output_cards)
    tool_rows = [
        row
        for row in read_tsv(metadata / "grt_tool_versions.tsv", TOOL_FIELDS)
        if row["tool"] not in {"grt_evidence_package", "display_minimap2"}
    ]
    tool_rows.append(
        {
            "tool": "grt_evidence_package",
            "version": str(ENGINE_VERSION),
            "executable": ".prepare_lib/tools/lgz_evidence_package.py",
        }
    )
    if minimap is not None:
        tool_rows.append(
            {
                "tool": "display_minimap2",
                "version": minimap["version"],
                "executable": minimap["resolved"],
            }
        )
    atomic_write_tsv(metadata / "grt_tool_versions.tsv", TOOL_FIELDS, tool_rows)
    # The caller still validates everything before reporting success. Standalone
    # calls (including add_dataset) validate and publish their own summary.
    if defer_validation:
        print(READY, flush=True)
        return
    try:
        summary = validate_contract(server_dir, publication=True, runtime=True)
    except ContractError as exc:
        fail(str(exc))
    atomic_write_json(metadata / "grt_contract_summary.json", summary)
    print(canonical_json(summary))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--server-dir", required=True, type=Path)
    parser.add_argument("--minimap2", default="minimap2")
    parser.add_argument("--threads", type=int, default=10)
    parser.add_argument("--strict-verify", action="store_true")
    args = parser.parse_args()
    if args.strict_verify:
        os.environ["CGAT_STRICT_VERIFY"] = "1"
    if args.threads < 1:
        fail("threads must be a positive integer")
    execute(args)


if __name__ == "__main__":
    main()
