#!/usr/bin/env python3

"""Recover missing q2 telomeres from frozen Dtel and finalize traceable q3.

The remaining production body is one terminal-recovery/final-path algorithm:
candidate construction, arbitration, trace emission, and q3 reconciliation are
validated as a single atomic stage result. A later split should introduce an
explicit multi-module engine identity before moving those coupled steps behind
the entrypoint.
"""

from __future__ import annotations

try:
    from workspace_layout import WorkspaceLayout, workspace_join
except ModuleNotFoundError:
    from .workspace_layout import WorkspaceLayout, workspace_join


try:
    from run_resources import execution_threads
except ModuleNotFoundError:  # Imported through server.tools.
    from .run_resources import execution_threads

try:
    from project_minimap import project_policy, mapping_flags
except ModuleNotFoundError:
    from .project_minimap import project_policy, mapping_flags

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext, contextmanager
import json
import os

try:
    from runtime_verification import (
        load_donor_freeze_seal,
        read_stage_stamps,
        stat_stamp_matches,
        strict_verify,
        trust_upstream,
        verify_sealed_file,
        write_stage_stamps,
    )
except ModuleNotFoundError:
    from .runtime_verification import (
        load_donor_freeze_seal,
        read_stage_stamps,
        stat_stamp_matches,
        strict_verify,
        trust_upstream,
        verify_sealed_file,
        write_stage_stamps,
    )
import re
import shlex
import shutil
import tempfile
from hashlib import sha256
from collections import defaultdict
from itertools import groupby, chain
from copy import deepcopy
from pathlib import Path

try:
    from lgz_core.repair_mummer import (
        _mm2_screen_min_bp,
        effective_mm2_screen_min_bp,
        minimap2_screen_parameters,
        mummer_partition_workers,
        paf_to_mummer_coords,
        screen_aligner_for_partition,
    )
    from lgz_core import *
    from lgz_core import telomere_fallback as fallback
    from lgz_core.common import *
    from lgz_core.stage_io import cached_or_sha256, copytree_hardlink, read_cache_output_hashes
    from lgz_core.source_intervals import SourceAuthorization, attach_authorizations
    from lgz_core.structural_support import project_edge
    from lgz_core.splice import clean_window, consumed, homologous, inward_ops, matches
    from lgz_core.stage_alignment import MAX_REF_CONSISTENCY_BP, UNKNOWN_REF_DISTANCE
    from lgz_core.lgz_reads_assist import (
        WINDOW as READS_ASSAY_WINDOW,
        has_raw_reads,
        reads_sources_fingerprint,
        run_lgz_reads_assay,
    )
    from lgz_core.contract.step1_ledger import current_decision_policy
    from lgz_core.mummer import (
        command_identity,
        mummer_parameters,
        parse_mummer_coords,
        run_logged,
        write_skipped_command_logs,
    )
except ModuleNotFoundError:  # Imported as server.tools.grt_step3.
    from .lgz_core.repair_mummer import (
        _mm2_screen_min_bp,
        effective_mm2_screen_min_bp,
        minimap2_screen_parameters,
        mummer_partition_workers,
        paf_to_mummer_coords,
        screen_aligner_for_partition,
    )
    from .lgz_core import *
    from .lgz_core import telomere_fallback as fallback
    from .lgz_core.common import *
    from .lgz_core.stage_io import cached_or_sha256, copytree_hardlink, read_cache_output_hashes
    from .lgz_core.source_intervals import SourceAuthorization, attach_authorizations
    from .lgz_core.structural_support import project_edge
    from .lgz_core.splice import clean_window, consumed, homologous, inward_ops, matches
    from .lgz_core.stage_alignment import MAX_REF_CONSISTENCY_BP, UNKNOWN_REF_DISTANCE
    from .lgz_core.lgz_reads_assist import (
        WINDOW as READS_ASSAY_WINDOW,
        has_raw_reads,
        reads_sources_fingerprint,
        run_lgz_reads_assay,
    )
    from .lgz_core.contract.step1_ledger import current_decision_policy
    from .lgz_core.mummer import (
        command_identity,
        mummer_parameters,
        parse_mummer_coords,
        run_logged,
        write_skipped_command_logs,
    )


ENGINE_VERSION = 1
STEP3_PROTOCOL_SHA256 = sha256(b"step3/v4:terminal_unique_anchor_v2:fenced-extraction:interrupted-tip:sealed-q2").hexdigest()
END_SEARCH_WINDOW = 2_000
INTERRUPTED_WINDOW = 5_000
PROFILE_WINDOW = 5_000
PROFILE_BIN_BP = 200
ALIGNMENT_QUERY_WINDOW = 5_000_000
TERMINAL_REFERENCE_BATCH = mummer_parameters(1)["nucmer"]["batch"]
MAX_EXTRACT_LENGTH = 5_000_000
OVERLAP_ANCHOR_MAX_BP = 500_000
MAX_SCREEN_DIAGONAL = 100
MAX_TERMINAL_DISPLACEMENT = 5_000
MAX_VERIFIED_TERMINAL_DISPLACEMENT = 12_000
TIP_TRIM_SLOP = 20
INWARD_ANCHOR_LIMIT = 25_000
INTERNAL_TIP_WINDOW = 15_000
MUMMER_MIN_CLUSTER = 1_000
MUMMER_MIN_MATCH = 100
MUMMER_MIN_ALIGNMENT = 10_000
CANDIDATE_MIN_ALIGNMENT = 15_000
CANDIDATE_MIN_IDENTITY = 0.99
MINIMAP_PRESET = "asm5"
MINIMAP_MIN_IDENTITY = 0.99
MINIMAP_MIN_OVERLAP = 3_000
MINIMAP_MIN_MAPQ = 20

RULE_FIELDS = [
    "rule_id",
    "motif",
    "chromosome_min_repeat",
    "donor_min_repeat",
    "min_telomere_bp",
    "source",
]
TERMINAL_FIELDS = [
    "chr",
    "terminal",
    "q2_start",
    "q2_end",
    "initial_status",
    "final_status",
    "matched_rule_ids_json",
    "candidate_count",
    "accepted_event_id",
    "reason",
]
CANDIDATE_FIELDS = [
    "candidate_id",
    "chr",
    "terminal",
    "object_id",
    "rank",
    "member_id",
    "source_dataset",
    "source_contig",
    "extract_source_start",
    "extract_source_end",
    "used_source_start",
    "used_source_end",
    "orientation",
    "mummer_identity",
    "mummer_aligned_length",
    "minimap_identity",
    "minimap_overlap",
    "minimap_mapq",
    "target_start",
    "target_end",
    "extension_length",
    "telomere_bp",
    "telomere_repeat_count",
    "matched_rule_ids_json",
    "mummer_evidence_id",
    "minimap_evidence_id",
    "outcome",
    "reason",
    "event_id",
    "final_path_segment_id",
    "physical_tip",
    "alignment_failures_json",
]


def load_locked_telomere_rules(server_dir: Path) -> list[dict[str, object]]:
    try:
        from annotation_library import verify_snapshot
    except ModuleNotFoundError:  # Imported through server.tools.
        from .annotation_library import verify_snapshot
    verify_snapshot(server_dir)
    rows = read_tsv(workspace_join(server_dir, "metadata/grt_telomere_rules.tsv"))
    rules: list[dict[str, object]] = []
    seen: set[tuple[str, int, int, int]] = set()
    for row in rows:
        motif = row["motif"].upper()
        if not motif or re.search(r"[^ACGT]", motif):
            fail(f"invalid telomere motif in rule {row['rule_id']}")
        rule = {
            "rule_id": row["rule_id"],
            "motif": motif,
            "chromosome_min_repeat": int(row["chromosome_min_repeat"]),
            "donor_min_repeat": int(row["donor_min_repeat"]),
            "min_telomere_bp": int(row["min_telomere_bp"]),
            "source": row["source"],
            "provenance": row.get("provenance", "[]"),
        }
        if min(
            int(rule["chromosome_min_repeat"]),
            int(rule["donor_min_repeat"]),
            int(rule["min_telomere_bp"]),
        ) < 1:
            fail(f"telomere rule {row['rule_id']} has a non-positive threshold")
        key = (
            motif,
            int(rule["chromosome_min_repeat"]),
            int(rule["donor_min_repeat"]),
            int(rule["min_telomere_bp"]),
        )
        if key not in seen:
            seen.add(key)
            rules.append(rule)
    if not rules:
        fail("no telomere rules are available")
    return rules


def tandem_matches(
    sequence: str,
    rules: list[dict[str, object]],
    threshold_field: str,
    require_min_bp: bool,
) -> list[dict[str, object]]:
    matches: list[dict[str, object]] = []
    sequence = sequence.upper()
    for rule in rules:
        motif = str(rule["motif"])
        minimum = int(rule[threshold_field])
        for match in re.finditer(f"(?:{re.escape(motif)}){{{minimum},}}", sequence):
            length = match.end() - match.start()
            if require_min_bp and length < int(rule["min_telomere_bp"]):
                continue
            matches.append(
                {
                    "rule_id": rule["rule_id"],
                    "start0": match.start(),
                    "end0": match.end(),
                    "length": length,
                    "repeat_count": length // len(motif),
                }
            )
    return sorted(
        matches,
        key=lambda row: (
            -int(row["length"]),
            -int(row["repeat_count"]),
            str(row["rule_id"]),
            int(row["start0"]),
        ),
    )


def terminal_motif_profile(
    sequence: str,
    terminal: str,
    rules: list[dict[str, object]],
    window_bp: int = PROFILE_WINDOW,
    bin_bp: int = PROFILE_BIN_BP,
) -> dict[str, object]:
    """Bin exact motif counts across the terminal window for report histograms."""
    w = min(window_bp, len(sequence))
    offset = 0 if terminal == "5prime" else len(sequence) - w
    chunk = sequence[offset : offset + w].upper()
    fwd_motifs = list(dict.fromkeys(str(r["motif"]).upper() for r in rules if not str(r.get("rule_id", "")).endswith("-rc") and r.get("motif")))
    rev_motifs = list(dict.fromkeys(str(r["motif"]).upper() for r in rules if str(r.get("rule_id", "")).endswith("-rc") and r.get("motif")))
    fwd_pat = re.compile("|".join(re.escape(m) for m in sorted(fwd_motifs, key=len, reverse=True))) if fwd_motifs else None
    rev_pat = re.compile("|".join(re.escape(m) for m in sorted(rev_motifs, key=len, reverse=True))) if rev_motifs else None
    fwd_counts: list[int] = []
    rev_counts: list[int] = []
    for pos in range(0, w, bin_bp):
        sub = chunk[pos : pos + bin_bp]
        fwd_counts.append(len(fwd_pat.findall(sub)) if fwd_pat else 0)
        rev_counts.append(len(rev_pat.findall(sub)) if rev_pat else 0)
    return {
        "window": [offset, offset + w],
        "bin_bp": bin_bp,
        "forward": fwd_counts,
        "reverse": rev_counts,
        "forward_label": "/".join(fwd_motifs[:3]),
        "reverse_label": "/".join(rev_motifs[:3]),
    }


def _interrupted_clusters(sequence, rules, *, from_right=False):
    """Closest compact cluster per rule, with at least 75% motif bases."""
    for rule in rules:
        motif = str(rule["motif"])
        minimum = int(rule["chromosome_min_repeat"])
        bases = minimum * len(motif)
        positions = [m.start() for m in re.finditer(re.escape(motif), sequence)]
        offsets = range(len(positions) - minimum + 1)
        for i in (reversed(offsets) if from_right else offsets):
            start = positions[i]
            end = positions[i + minimum - 1] + len(motif)
            if 4 * bases >= 3 * (end - start):
                yield dict(rule_id=rule["rule_id"], start0=start, end0=end,
                           length=bases, repeat_count=minimum)
                break


def terminal_signal(
    sequence: str,
    terminal: str,
    rules: list[dict[str, object]],
) -> dict[str, object]:
    window_length = min(END_SEARCH_WINDOW, len(sequence))
    offset = 0 if terminal == "5prime" else len(sequence) - window_length
    window = sequence[offset : offset + window_length].upper()
    matches = tandem_matches(window, rules, "chromosome_min_repeat", False)
    if not matches:
        # Locked custom rules can have a lower donor count than chromosome
        # count. Honor strict donor tracts on this same physical tip in Q3.
        strict = [r for r in rules if "donor_min_repeat" in r and "min_telomere_bp" in r
                  and int(r["donor_min_repeat"]) < int(r["chromosome_min_repeat"])]
        matches = tandem_matches(window, strict, "donor_min_repeat", True)
    if not matches:
        # Perfect or interrupted: require the same number of exact motif copies
        # within a compact cluster (>=75% motif bases). Never count scattered
        # interstitial hits across the full extract as a terminal signal.
        outer_length = min(INTERRUPTED_WINDOW, len(sequence))
        outer_offset = 0 if terminal == '5prime' else len(sequence)-outer_length
        outer = sequence[outer_offset:outer_offset+outer_length].upper()
        matches = list(_interrupted_clusters(outer, rules, from_right=terminal == "3prime"))
        if matches:
            offset, window_length = outer_offset, outer_length
    return {
        "report_signal_intervals": sorted({(offset + int(r["start0"]), offset + int(r["end0"])) for r in matches}),
        "present": bool(matches),
        "window_start": offset + 1,
        "window_end": offset + window_length,
        "matched_rule_ids": sorted({str(row["rule_id"]) for row in matches}),
        "max_telomere_bp": max((int(row["length"]) for row in matches), default=0),
        "max_repeat_count": max((int(row["repeat_count"]) for row in matches), default=0),
    }


def candidate_terminal_signal(
    sequence: str,
    terminal: str,
    rules: list[dict[str, object]],
) -> dict[str, object]:
    signal = terminal_signal(sequence, terminal, rules)
    signal["report_outer_intervals"] = signal.pop("report_signal_intervals")
    # Retain full strict-tract measurements for reporting, even if a long
    # tract continues past the tip window. Never admit on an internal hit.
    if signal["present"] and len(sequence) > END_SEARCH_WINDOW:
        exact = tandem_matches(sequence, rules, "donor_min_repeat", True)
        strict = [r for r in exact if r["start0"] < signal["window_end"] and r["end0"] >= signal["window_start"]]
        if strict:
            signal["report_outer_intervals"] = sorted({(r["start0"], r["end0"]) for r in strict})
            signal["max_telomere_bp"] = max(r["length"] for r in strict)
            signal["max_repeat_count"] = max(r["repeat_count"] for r in strict)
    return signal


def oriented_interval_to_record(
    record_length: int,
    orientation: str,
    start: int,
    end: int,
) -> tuple[int, int]:
    if not (1 <= start <= end <= record_length):
        fail("invalid oriented donor interval")
    if orientation == "+":
        return start, end
    return record_length - end + 1, record_length - start + 1


def source_interval_for_oriented_record(
    member: dict[str, str],
    record_length: int,
    orientation: str,
    start: int,
    end: int,
) -> tuple[int, int, str]:
    local_start, local_end = oriented_interval_to_record(
        record_length, orientation, start, end
    )
    source_start, source_end = member_source_interval(member, local_start, local_end)
    return (
        source_start,
        source_end,
        compose_orientation(member["orientation"], orientation),
    )


def load_telomere_donors(
    server_dir: Path,
    recipe: dict[str, str],
) -> tuple[dict[str, str], list[dict[str, str]]]:
    donor_sets = read_tsv(
        workspace_join(server_dir, "metadata/grt_donor_sets.tsv"),
        [
            "donor_set_id",
            "donor_kind",
            "manifest_relpath",
            "fasta_relpath",
            "fasta_sha256",
            "member_count",
        ],
    )
    matching = [
        row
        for row in donor_sets
        if row["donor_set_id"] == recipe["tel_donor_set_id"]
        and row["donor_kind"] == "telomere"
    ]
    if len(matching) != 1:
        fail("recipe does not identify exactly one frozen telomere donor set")
    donor_set = matching[0]
    donor_path = workspace_join(server_dir, donor_set["fasta_relpath"])
    seal = load_donor_freeze_seal(server_dir, hasher=sha256_file)
    donor_stamp = seal["output_stamps"].get(donor_path.resolve()) if seal is not None else None
    if not verify_sealed_file(
        donor_path,
        donor_set["fasta_sha256"],
        stamp=donor_stamp,
        check_header=True,
        hasher=sha256_file,
    ):
        fail("frozen Dtel FASTA checksum changed")
    all_members = read_tsv(workspace_join(server_dir, "metadata/grt_donor_members.tsv"), DONOR_MEMBER_FIELDS)
    members = [row for row in all_members if row["donor_set_id"] == donor_set["donor_set_id"]]
    manifest = read_tsv(workspace_join(server_dir, donor_set["manifest_relpath"]), DONOR_MEMBER_FIELDS)
    if members != manifest or len(members) != int(donor_set["member_count"]):
        fail("frozen Dtel manifest differs from its member registry")
    # Publication proved each Dtel member is its complete, forward source.
    # Its bound registry, actual FASTA digest and the loaded sources are unchanged.
    return donor_set, members


def terminal_index_span(lengths, batch_size):
    """Largest adjacent pair of nucmer reference chunks, in frozen FASTA order."""
    previous = current = peak = 0
    for length in lengths:
        # MUMmer 4 reads the whole record (including its one-byte separator)
        # before testing the batch limit. Each finished chunk has a final sentinel.
        current += 1 + length
        if current >= batch_size:
            current += 1
            peak = max(peak, previous + current)
            previous, current = current, 0
    # FileAligner constructs the next index before releasing the previous one.
    return max(peak, previous + current + 1) if current else peak


def terminal_searches(missing, search, donor_lengths, threads):
    if not missing:
        return
    index_bp = terminal_index_span(donor_lengths.values(), TERMINAL_REFERENCE_BATCH)
    workers = mummer_partition_workers(threads, [index_bp] * len(missing), ALIGNMENT_QUERY_WINDOW)
    print(f"LGZ Step3 terminal MUMmer: missing={len(missing)} workers={workers} "
          f"nucmer_threads=1 thread_budget={execution_threads(threads)} index_budget_bp={index_bp}", flush=True)
    with ThreadPoolExecutor(workers) if workers > 1 else nullcontext() as pool:
        yield from zip(missing, pool.map(search, missing) if pool else map(search, missing))


TERMINAL_MM2_SCREEN_OUTPUTS = (
    "query.fa",
    "result.paf",
    "result.coords",
    "minimap2.command.txt",
    "minimap2.stdout.log",
    "minimap2.stderr.log",
    "nucmer.command.txt",
    "nucmer.stdout.log",
    "nucmer.stderr.log",
    "delta_filter.command.txt",
    "delta_filter.stdout.log",
    "delta_filter.stderr.log",
    "show_coords.command.txt",
    "show_coords.stdout.log",
    "show_coords.stderr.log",
)


def terminal_screen_searches(
    server_dir: Path,
    missing: list[dict[str, object]],
    input_records: dict[str, str],
    q2_sha256: str,
    donor_set: dict[str, str],
    donor_members: list[dict[str, str]],
    members_by_record: dict[str, dict[str, str]],
    donor_lengths: dict[str, int],
    tools: dict[str, dict[str, str]],
    minimap: dict[str, str],
    threads: int,
):
    """Run one batched minimap2 terminal screen for all uncached missing ends."""
    if not missing:
        return
    mm2_parameters = minimap2_screen_parameters()
    mm2_params = mm2_parameters["minimap2"]
    effective_threads = execution_threads(threads)
    plans = []
    results: dict[str, tuple[Path, bool, dict[str, object]]] = {}
    to_map = []
    for row in missing:
        chromosome = str(row["chr"])
        terminal = str(row["terminal"])
        chromosome_sequence = input_records[chromosome]
        if terminal == "5prime":
            query_offset = 0
            query_sequence = chromosome_sequence[:ALIGNMENT_QUERY_WINDOW]
        else:
            query_offset = max(0, len(chromosome_sequence) - ALIGNMENT_QUERY_WINDOW)
            query_sequence = chromosome_sequence[query_offset:]
        query_name = f"{chromosome}__{terminal}"
        query_payload = fasta_bytes([(query_name, query_sequence)])
        chrom_digest = sha256()
        for start in range(0, len(chromosome_sequence), 1 << 20):
            chrom_digest.update(chromosome_sequence[start : start + (1 << 20)].encode("ascii"))
        fingerprint_payload = {
            "workflow": WORKFLOW,
            "engine_version": ENGINE_VERSION,
            "stage": "step3",
            "chr": chromosome,
            "terminal": terminal,
            "q2_sha256": q2_sha256,
            "q2_chromosome_sha256": chrom_digest.hexdigest(),
            "query_offset0": query_offset,
            "query_sha256": sha256_bytes(query_payload),
            "donor_set_id": donor_set["donor_set_id"],
            "donor_target_sha256": donor_set["fasta_sha256"],
            "screen_aligner": "minimap2",
            "screen_version": 2,
            "tools": {"minimap2": command_identity(minimap)},
            "parameters": mm2_parameters,
            "should_align": True,
        }
        fingerprint = json_hash(fingerprint_payload)
        terminal_key = stable_id("terminal", [chromosome, terminal], 16)
        cache_parent = workspace_join(server_dir, f"grt/cache/telomere/mummer/{terminal_key}")
        cache_dir = cache_parent / fingerprint
        checkpoint_path = cache_dir / "cache.json"
        identity = {
            "terminal_key": terminal_key,
            "query_name": query_name,
            "query_offset0": query_offset,
            "query_length": len(query_sequence),
        }
        plan = {
            "row": row,
            "chr": chromosome,
            "terminal": terminal,
            "query_name": query_name,
            "query_sequence": query_sequence,
            "query_payload": query_payload,
            "fingerprint": fingerprint,
            "fingerprint_payload": fingerprint_payload,
            "terminal_key": terminal_key,
            "cache_dir": cache_dir,
            "identity": identity,
        }
        plans.append(plan)
        if checkpoint_path.is_file():
            try:
                checkpoint = json.loads(checkpoint_path.read_text(encoding="utf-8"))
                hashes = checkpoint.get("output_hashes", {})
                stamps = checkpoint.get("output_stamps") or {}
                if (
                    checkpoint.get("status") == "success"
                    and checkpoint.get("input_fingerprint") == fingerprint
                    and set(hashes) == set(TERMINAL_MM2_SCREEN_OUTPUTS)
                    and all(
                        verify_sealed_file(
                            cache_dir / name,
                            expected,
                            stamp=stamps.get(name),
                            check_header=True,
                            hasher=sha256_file,
                        )
                        for name, expected in hashes.items()
                    )
                ):
                    parse_mummer_coords(
                        cache_dir / "result.coords",
                        "step3",
                        query_name,
                        len(query_sequence),
                        members_by_record,
                        donor_lengths,
                    )
                    results[query_name] = (cache_dir, True, identity)
                    continue
            except (OSError, TypeError, ValueError, json.JSONDecodeError, SystemExit):
                pass
        to_map.append(plan)

    cached_n = len(results)
    print(
        f"LGZ Step3 terminal minimap2 screen: cached={cached_n} to_map={len(to_map)} "
        f"threads={effective_threads} donor_bp={sum(donor_lengths.values())}",
        flush=True,
    )
    if to_map:
        cache_root = workspace_join(server_dir, "grt/cache/telomere/mummer")
        cache_root.mkdir(parents=True, exist_ok=True)
        scratch = Path(tempfile.mkdtemp(prefix=".step3-mm2-screen-", dir=cache_root))
        try:
            shards: dict[str, Path] = {}
            with (scratch / "query.fa").open("wb") as queries:
                for plan in to_map:
                    qname = str(plan["query_name"])
                    leaf = scratch / str(plan["terminal_key"])
                    leaf.mkdir()
                    payload = plan["query_payload"]
                    (leaf / "query.fa").write_bytes(payload)
                    queries.write(payload)
                    shards[qname] = leaf / "result.paf"
                    shards[qname].touch()
            donor_path = workspace_join(server_dir, donor_set["fasta_relpath"])
            raw_paf = scratch / "result.paf"
            mm2_cmd = [
                minimap["resolved"],
                "-x", str(mm2_params["preset"]),
                *(["-c"] if mm2_params.get("base_alignment") else []),
                *(["-g", str(mm2_params["max_chain_gap"])] if mm2_params.get("max_chain_gap") else []),
                *(["-r", str(mm2_params["bandwidth"])] if mm2_params.get("bandwidth") else []),
                "-U", str(mm2_params["occ_bounds"]),
                "-f", str(mm2_params["repeat_fraction"]),
                "--secondary=yes" if mm2_params["secondary"] else "--secondary=no",
                "-N", str(mm2_params["max_secondary"]),
                "-p", str(mm2_params["sec_to_pri_ratio"]),
                "-t", str(effective_threads),
                str(donor_path),
                str(scratch / "query.fa"),
            ]
            run_logged(
                mm2_cmd,
                scratch,
                scratch / "minimap2.command.txt",
                scratch / "minimap2.stdout.log",
                scratch / "minimap2.stderr.log",
                raw_paf,
            )
            if not raw_paf.is_file():
                fail("minimap2 did not create step3 terminal screen PAF")
            with raw_paf.open("rb") as mapped:
                for qname_bytes, lines in groupby(
                    (line for line in mapped if line.strip()),
                    key=lambda line: line.partition(b"\t")[0],
                ):
                    qname = qname_bytes.decode("utf-8")
                    if qname not in shards:
                        fail(f"unexpected query in step3 terminal screen PAF: {qname}")
                    with shards[qname].open("ab") as out:
                        out.writelines(lines)
            record_order = {r["fasta_record_name"]: i for i, r in enumerate(donor_members)}
            batch_queries = [str(plan["query_name"]) for plan in to_map]
            for plan in to_map:
                qname = str(plan["query_name"])
                chromosome = str(plan["chr"])
                terminal = str(plan["terminal"])
                leaf = shards[qname].parent
                paf_path = shards[qname]
                coords_path = leaf / "result.coords"
                with paf_path.open(encoding="utf-8") as paf_handle:
                    paf_rows = sum(1 for raw in paf_handle if raw.strip())
                coords_rows = paf_to_mummer_coords(
                    paf_path,
                    coords_path,
                    donor_path,
                    leaf / "query.fa",
                    min_alignment=MUMMER_MIN_ALIGNMENT,
                    record_order=record_order,
                )
                if not coords_path.is_file():
                    fail(
                        f"minimap2 screen conversion did not create coordinates for "
                        f"{chromosome}:{terminal}"
                    )
                for log_name in MINIMAP_LOGS:
                    shutil.copyfile(scratch / log_name, leaf / log_name)
                (leaf / "nucmer.command.txt").write_text(
                    f"skipped: screen_aligner=minimap2_v2\nminimap2: {shlex.join(mm2_cmd)}\n",
                    encoding="utf-8",
                    newline="",
                )
                (leaf / "nucmer.stdout.log").write_text(
                    f"minimap2_screen_v2: paf_rows={paf_rows}, coords_rows={coords_rows}\n",
                    encoding="utf-8",
                    newline="",
                )
                shutil.copyfile(leaf / "minimap2.stderr.log", leaf / "nucmer.stderr.log")
                write_skipped_command_logs(
                    [
                        tools.get("delta-filter", {}).get("resolved", "delta-filter"),
                        "-r",
                        "-l",
                        str(MUMMER_MIN_ALIGNMENT),
                        str(leaf / "result.delta"),
                    ],
                    leaf / "delta_filter.command.txt",
                    leaf / "delta_filter.stdout.log",
                    leaf / "delta_filter.stderr.log",
                    "screen_aligner=minimap2_v2",
                )
                write_skipped_command_logs(
                    [
                        tools.get("show-coords", {}).get("resolved", "show-coords"),
                        "-r",
                        "-l",
                        str(leaf / "result.filtered.delta"),
                    ],
                    leaf / "show_coords.command.txt",
                    leaf / "show_coords.stdout.log",
                    leaf / "show_coords.stderr.log",
                    "screen_aligner=minimap2_v2",
                )
                parse_mummer_coords(
                    coords_path,
                    "step3",
                    qname,
                    len(str(plan["query_sequence"])),
                    members_by_record,
                    donor_lengths,
                )
                checkpoint = {
                    "workflow": WORKFLOW,
                    "engine_version": ENGINE_VERSION,
                    "stage": "step3",
                    "chr": chromosome,
                    "terminal": terminal,
                    "status": "success",
                    "screen_aligner": "minimap2",
                    "input_fingerprint": plan["fingerprint"],
                    "fingerprint_payload": plan["fingerprint_payload"],
                    "mapping_batch": {"queries": batch_queries, "threads": effective_threads},
                    "output_hashes": {
                        name: sha256_file(leaf / name) for name in TERMINAL_MM2_SCREEN_OUTPUTS
                    },
                }
                (leaf / "cache.json").write_text(
                    json.dumps(checkpoint, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
                    encoding="utf-8",
                    newline="",
                )
                cache_dir = plan["cache_dir"]
                cache_dir.parent.mkdir(parents=True, exist_ok=True)
                if cache_dir.exists():
                    shutil.rmtree(cache_dir)
                os.replace(leaf, cache_dir)
                results[qname] = (cache_dir, False, plan["identity"])
        except BaseException:
            if scratch.exists():
                failed_root = workspace_join(server_dir, "grt/failed")
                failed_root.mkdir(parents=True, exist_ok=True)
                failed_dir = failed_root / scratch.name.lstrip(".")
                if failed_dir.exists():
                    shutil.rmtree(failed_dir)
                os.replace(scratch, failed_dir)
            raise
        shutil.rmtree(scratch)

    for plan in plans:
        yield plan["row"], results[str(plan["query_name"])]


def cached_terminal_mummer(
    server_dir: Path,
    chromosome: str,
    terminal: str,
    q2_sha256: str,
    chromosome_sequence: str,
    donor_set: dict[str, str],
    members_by_record: dict[str, dict[str, str]],
    donor_lengths: dict[str, int],
    tools: dict[str, dict[str, str]],
    threads: int,
) -> tuple[Path, bool, dict[str, object]]:
    if terminal == "5prime":
        query_offset = 0
        query_sequence = chromosome_sequence[:ALIGNMENT_QUERY_WINDOW]
    else:
        query_offset = max(0, len(chromosome_sequence) - ALIGNMENT_QUERY_WINDOW)
        query_sequence = chromosome_sequence[query_offset:]
    query_name = f"{chromosome}__{terminal}"
    query_payload = fasta_bytes([(query_name, query_sequence)])
    # Keep historical leaf identities without allocating a chromosome-sized
    # ASCII copy in each concurrent terminal search.
    chrom_digest = sha256()
    for start in range(0, len(chromosome_sequence), 1 << 20):
        chrom_digest.update(chromosome_sequence[start:start + (1 << 20)].encode("ascii"))
    fingerprint_payload = {
        "workflow": WORKFLOW,
        "engine_version": ENGINE_VERSION,
        "stage": "step3",
        "chr": chromosome,
        "terminal": terminal,
        "q2_sha256": q2_sha256,
        "q2_chromosome_sha256": chrom_digest.hexdigest(),
        "query_offset0": query_offset,
        "query_sha256": sha256_bytes(query_payload),
        "donor_set_id": donor_set["donor_set_id"],
        "donor_target_sha256": donor_set["fasta_sha256"],
        "tools": {name: command_identity(identity) for name, identity in tools.items()},
        # Prepared settings are the legacy cache identity, not the live CPU grant.
        "parameters": mummer_parameters(threads),
        "should_align": True,
    }
    fingerprint = json_hash(fingerprint_payload)
    terminal_key = stable_id("terminal", [chromosome, terminal], 16)
    cache_parent = workspace_join(server_dir, f"grt/cache/telomere/mummer/{terminal_key}")
    cache_dir = cache_parent / fingerprint
    checkpoint_path = cache_dir / "cache.json"
    output_names = [
        "query.fa",
        "result.delta",
        "result.filtered.delta",
        "result.coords",
        "nucmer.command.txt",
        "nucmer.stdout.log",
        "nucmer.stderr.log",
        "delta_filter.command.txt",
        "delta_filter.stdout.log",
        "delta_filter.stderr.log",
        "show_coords.command.txt",
        "show_coords.stdout.log",
        "show_coords.stderr.log",
    ]
    if checkpoint_path.is_file():
        try:
            checkpoint = json.loads(checkpoint_path.read_text(encoding="utf-8"))
            hashes = checkpoint.get("output_hashes", {})
            stamps = checkpoint.get("output_stamps") or {}
            if (
                checkpoint.get("status") == "success"
                and checkpoint.get("input_fingerprint") == fingerprint
                and set(hashes) == set(output_names)
                and all(
                    verify_sealed_file(
                        cache_dir / name,
                        expected,
                        stamp=stamps.get(name),
                        check_header=True,
                        hasher=sha256_file,
                    )
                    for name, expected in hashes.items()
                )
            ):
                parse_mummer_coords(
                    cache_dir / "result.coords",
                    "step3",
                    query_name,
                    len(query_sequence),
                    members_by_record,
                    donor_lengths,
                )
                return cache_dir, True, {
                    "terminal_key": terminal_key,
                    "query_name": query_name,
                    "query_offset0": query_offset,
                    "query_length": len(query_sequence),
                }
        except (OSError, TypeError, ValueError, json.JSONDecodeError, SystemExit):
            pass
    cache_parent.mkdir(parents=True, exist_ok=True)
    temporary = Path(tempfile.mkdtemp(prefix=f".{fingerprint}.", dir=cache_parent))
    try:
        (temporary / "query.fa").write_bytes(query_payload)
        delta = temporary / "result.delta"
        filtered = temporary / "result.filtered.delta"
        coords = temporary / "result.coords"
        donor_path = workspace_join(server_dir, donor_set["fasta_relpath"])
        prefix = temporary / "result"
        run_logged(
            [
                tools["nucmer"]["resolved"],
                "--maxmatch",
                "-c",
                str(MUMMER_MIN_CLUSTER),
                "-l",
                str(MUMMER_MIN_MATCH),
                f"--batch={TERMINAL_REFERENCE_BATCH}",
                "-t",
                "1",  # One query record; independent ends share the CPU budget.
                "-p",
                str(prefix),
                str(donor_path),
                str(temporary / "query.fa"),
            ],
            temporary,
            temporary / "nucmer.command.txt",
            temporary / "nucmer.stdout.log",
            temporary / "nucmer.stderr.log",
        )
        if not delta.is_file() or delta.stat().st_size == 0:
            fail(f"nucmer did not create a non-empty delta for {chromosome}:{terminal}")
        run_logged(
            [
                tools["delta-filter"]["resolved"],
                "-r",
                "-l",
                str(MUMMER_MIN_ALIGNMENT),
                str(delta),
            ],
            temporary,
            temporary / "delta_filter.command.txt",
            temporary / "delta_filter.stdout.log",
            temporary / "delta_filter.stderr.log",
            filtered,
        )
        if not filtered.is_file():
            fail(f"delta-filter did not create output for {chromosome}:{terminal}")
        run_logged(
            [tools["show-coords"]["resolved"], "-r", "-l", str(filtered)],
            temporary,
            temporary / "show_coords.command.txt",
            temporary / "show_coords.stdout.log",
            temporary / "show_coords.stderr.log",
            coords,
        )
        if not coords.is_file():
            fail(f"show-coords did not create output for {chromosome}:{terminal}")
        parse_mummer_coords(
            coords,
            "step3",
            query_name,
            len(query_sequence),
            members_by_record,
            donor_lengths,
        )
        checkpoint = {
            "workflow": WORKFLOW,
            "engine_version": ENGINE_VERSION,
            "stage": "step3",
            "chr": chromosome,
            "terminal": terminal,
            "status": "success",
            "input_fingerprint": fingerprint,
            "fingerprint_payload": fingerprint_payload,
            "output_hashes": {name: sha256_file(temporary / name) for name in output_names},
        }
        (temporary / "cache.json").write_text(
            json.dumps(checkpoint, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
            newline="",
        )
        if cache_dir.exists():
            shutil.rmtree(cache_dir)
        os.replace(temporary, cache_dir)
        return cache_dir, False, {
            "terminal_key": terminal_key,
            "query_name": query_name,
            "query_offset0": query_offset,
            "query_length": len(query_sequence),
        }
    except BaseException:
        if temporary.exists():
            failed_root = workspace_join(server_dir, "grt/failed")
            failed_root.mkdir(parents=True, exist_ok=True)
            failed_dir = failed_root / f"step3-mummer-{terminal_key}-{os.getpid()}"
            if failed_dir.exists():
                shutil.rmtree(failed_dir)
            os.replace(temporary, failed_dir)
        raise


class _TerminalWindow:
    """Keep only coordinates between screening, batched mapping and splice trials."""
    def __init__(self, record, start, end, orientation):
        self.record, self.start, self.end, self.orientation = record, start, end, orientation

    def __len__(self):
        return self.end - self.start

    def __getitem__(self, key):
        a, b, step = key.indices(len(self))
        if step != 1:
            raise ValueError("invalid terminal slice")
        if self.orientation == "+":
            return self.record[self.start+a:self.start+b]
        return reverse_complement(self.record[self.end-b:self.end-a])

    def __str__(self):
        return self[:]


def _bound_terminal_context(auth, member, orientation, terminal, start, stop, anchor_start, anchor_end):
    """Re-extract on the physical-tip side BEFORE signal detection and remapping.

    Only the interior context may shrink. A junction in the extension or in
    the minimum splice witness remains in the hull for the normal hard veto.
    """
    for lo, hi in auth.terminal_fences(member['dataset_name'], member['contig_name']):
        if compose_orientation(member['orientation'], orientation) == '+':
            offset = int(member['source_start'])-1
            lo, hi = lo-offset, hi-offset
        else:
            end = int(member['source_end'])
            lo, hi = end-hi, end-lo
        if terminal == '5prime' and anchor_start-1+MINIMAP_MIN_OVERLAP <= lo < stop:
            stop = lo
        if terminal == '3prime' and start-1 < hi <= anchor_end-MINIMAP_MIN_OVERLAP:
            start = hi+1
    return start, stop


def extract_terminal_candidates(
    chromosome: str,
    terminal: str,
    object_id: str,
    alignments: list[dict[str, object]],
    members_by_record: dict[str, dict[str, str]],
    donor_records: dict[str, str],
    rules: list[dict[str, object]],
    *, lazy=False, authorization=None,
) -> list[dict[str, object]]:
    grouped: dict[str, list[dict[str, object]]] = defaultdict(list)
    for alignment in alignments:
        if (
            float(alignment["identity"]) >= CANDIDATE_MIN_IDENTITY
            and min(int(alignment["ref_aligned"]), int(alignment["query_aligned"]))
            >= CANDIDATE_MIN_ALIGNMENT
        ):
            grouped[str(alignment["ref_record"])].append(alignment)
    candidates: list[dict[str, object]] = []
    for ref_record, rows in sorted(grouped.items()):
        record_sequence = donor_records[ref_record]
        record_length = len(record_sequence)
        oriented_rows: list[tuple[dict[str, object], int, int]] = []
        for row in rows:
            if row["orientation"] == "+":
                oriented_start = int(row["ref_min"])
                oriented_end = int(row["ref_max"])
            else:
                oriented_start = record_length - int(row["ref_max"]) + 1
                oriented_end = record_length - int(row["ref_min"]) + 1
            oriented_rows.append((row, oriented_start, oriented_end))
        seen = set()
        for selected, aligned_start, aligned_end in sorted(oriented_rows, key=lambda item: (
                item[1] if terminal == "5prime" else -item[2], -float(item[0]["identity"]),
                -int(item[0]["ref_aligned"]), int(item[0]["line_number"]))):
            geometry = (selected["orientation"], aligned_start, aligned_end,
                        selected["query_min"], selected["query_max"])
            if geometry in seen:
                continue
            seen.add(geometry)
            if terminal == "5prime":
                extract_start = max(1, aligned_start - MAX_EXTRACT_LENGTH)
                extract_end = min(aligned_end, aligned_start + OVERLAP_ANCHOR_MAX_BP - 1)
            else:
                extract_start = max(aligned_start, aligned_end - OVERLAP_ANCHOR_MAX_BP + 1)
                extract_end = min(record_length, aligned_end + MAX_EXTRACT_LENGTH)
            orientation = str(selected["orientation"])
            member = members_by_record[ref_record]
            initial = extract_start, extract_end
            if authorization:
                extract_start, extract_end = _bound_terminal_context(authorization, member, orientation,
                    terminal, extract_start, extract_end, aligned_start, aligned_end)
            rebound = initial != (extract_start, extract_end)
            lo, hi = oriented_interval_to_record(record_length, orientation, extract_start, extract_end)
            window = _TerminalWindow(record_sequence, lo - 1, hi, orientation)
            reaches_tip = extract_start == 1 if terminal == "5prime" else extract_end == record_length
            # Slice the oriented tip only. In particular do not materialize or
            # scan a multi-Mb reverse extract just to reject the wrong end.
            # Recheck the actual sequence even for historical Dtel registries.
            extract_sequence = window if lazy else str(window)
            telomere = terminal_signal(extract_sequence if reaches_tip else "", terminal, rules)
            reason = ("terminal_extract_truncated_before_tip" if not reaches_tip else
                      "mummer_anchor_and_terminal_repeat" if telomere["present"] else
                      "telomere_repeat_not_at_external_end")
            source_start, source_end, source_orientation = source_interval_for_oriented_record(
                member,
                record_length,
                orientation,
                extract_start,
                extract_end,
            )
            candidate_id = stable_id(
                "tel-candidate",
                {
                    "chr": chromosome,
                    "terminal": terminal,
                    "member_id": member["member_id"],
                    "source_start": source_start,
                    "source_end": source_end,
                    "orientation": source_orientation,
                    "mummer_line": selected["line_number"],
                },
                24,
            )
            candidates.append(
                {
                    "candidate_id": candidate_id,
                    "chr": chromosome,
                    "terminal": terminal,
                    "object_id": object_id,
                    "member_id": member["member_id"],
                    "ref_record": ref_record,
                    "source_dataset": member["dataset_name"],
                    "source_contig": member["contig_name"],
                    "anchor_source_interval": (source_start, source_end) if rebound else member_source_interval(member,
                        min(lo,int(selected['ref_min'])), max(hi,int(selected['ref_max']))),
                    "extract_source_start": source_start,
                    "extract_source_end": source_end,
                    "extract_record_start": extract_start,
                    "extract_record_end": extract_end,
                    "screen_record_start": aligned_start,
                    "screen_record_end": aligned_end,
                    "orientation": source_orientation,
                    "record_alignment_orientation": orientation,
                    "extract_sequence": extract_sequence,
                    "physical_tip": "5prime" if (terminal == "5prime") == (source_orientation == "+") else "3prime",
                    "mummer_identity": float(selected["identity"]),
                    "mummer_aligned_length": min(
                        int(selected["ref_aligned"]), int(selected["query_aligned"])
                    ),
                    "mummer_line": int(selected["line_number"]),
                    "mummer_query_start": int(selected["query_min"]),
                    "mummer_query_end": int(selected["query_max"]),
                    "report_outer_intervals": telomere["report_signal_intervals"],
                    "telomere_bp": int(telomere["max_telomere_bp"]),
                    "telomere_repeat_count": int(telomere["max_repeat_count"]),
                    "matched_rule_ids": telomere["matched_rule_ids"],
                    "outcome": "candidate" if telomere["present"] else "rejected",
                    "reason": reason,
                }
            )
    return candidates


def parse_candidate_paf(
    path: Path,
    candidate: dict[str, object],
    target_name: str,
    target_length: int,
    target_offset0: int,
    chromosome_length: int,
) -> list[dict[str, object]]:
    rows: list[dict[str, object]] = []
    query_name = str(candidate["candidate_id"])
    query_length = len(candidate["extract_sequence"])
    with path.open(encoding="utf-8") as handle:
        for line_number, raw in enumerate(handle, start=1):
            line = raw.rstrip("\n")
            if not line or line.startswith("#"):
                continue
            fields = line.split("\t")
            if len(fields) < 12:
                fail(f"invalid minimap2 PAF row at {path}:{line_number}")
            try:
                parsed_query_length = int(fields[1])
                query_start0 = int(fields[2])
                query_end0 = int(fields[3])
                parsed_target_length = int(fields[6])
                target_start0 = int(fields[7])
                target_end0 = int(fields[8])
                matches = int(fields[9])
                block_length = int(fields[10])
                mapq = int(fields[11])
            except ValueError:
                fail(f"non-numeric minimap2 PAF row at {path}:{line_number}")
            if (
                fields[0] != query_name
                or parsed_query_length != query_length
                or fields[5] != target_name
                or parsed_target_length != target_length
            ):
                fail(f"minimap2 PAF identity/length mismatch at {path}:{line_number}")
            if not (
                fields[4] in {"+", "-"}
                and 0 <= query_start0 < query_end0 <= query_length
                and 0 <= target_start0 < target_end0 <= target_length
                and 0 <= matches <= block_length
                and block_length > 0
                and 0 <= mapq <= 255
            ):
                fail(f"invalid minimap2 PAF coordinates at {path}:{line_number}")
            target_start = target_offset0 + target_start0 + 1
            target_end = target_offset0 + target_end0
            if target_end > chromosome_length:
                fail(f"minimap2 PAF target projection exceeds q2 at {path}:{line_number}")
            overlap = query_end0 - query_start0
            identity = matches / block_length
            rows.append(
                {
                    "line_number": line_number,
                    "raw_line": line,
                    "query_start0": query_start0,
                    "query_end0": query_end0,
                    "strand": fields[4],
                    "target_start": target_start,
                    "target_end": target_end,
                    "identity": identity,
                    "overlap": overlap,
                    "mapq": mapq,
                    "score": identity
                    * min(1.0, overlap / 5_000.0)
                    * (0.7 + 0.3 * min(1.0, mapq / 60.0)),
                }
            )
    # Replay selects only the winning line *after* parsing. Keep contrary
    # evidence from the complete PAF attached to that line as well.
    valid = [row for row in rows if _eligible_terminal_hit(row)]
    for row in valid:
        row["duplicate_line"] = _terminal_duplicate(row, rows, candidate["terminal"] == "5prime")
        if len(valid) > 1:
            row["probe_id"] = f'{query_name}:{row["line_number"]}'
    return rows


def _eligible_terminal_hit(row):
    return (row["strand"] == "+" and float(row["identity"]) >= MINIMAP_MIN_IDENTITY
            and int(row["overlap"]) >= MINIMAP_MIN_OVERLAP and MINIMAP_MIN_MAPQ <= int(row["mapq"]) < 255)


def _terminal_duplicate(hit, rows, left):
    """A second placement of the proposed addition on retained Q2 is not gain."""
    for rival in rows:
        if (rival["line_number"] == hit["line_number"] or float(rival["identity"]) < 0.95
                or int(rival["overlap"]) < MINIMAP_MIN_OVERLAP):
            continue
        if left:
            used = min(hit["query_start0"], rival["query_end0"]) - rival["query_start0"]
            retained = rival["target_end"] - max(hit["target_start"], rival["target_start"]) + 1
        else:
            used = rival["query_end0"] - max(hit["query_end0"], rival["query_start0"])
            retained = min(hit["target_end"], rival["target_end"]) - rival["target_start"] + 1
        if min(used, retained) >= MINIMAP_MIN_OVERLAP:
            return rival["line_number"]
    return None


MINIMAP_LOGS = ("minimap2.command.txt", "minimap2.stdout.log", "minimap2.stderr.log")
CANDIDATE_FILES = ("query.fa", "target.fa", "result.paf", *MINIMAP_LOGS)


def candidate_minimap_recipe(candidate, target_sha, target_offset0, q2_sha256, minimap, threads):
    # Keep the historical per-candidate cache identity, independent of batch membership.
    return {
        "workflow": WORKFLOW,
        "engine_version": ENGINE_VERSION,
        "stage": "step3",
        "candidate_id": candidate["candidate_id"],
        "q2_sha256": q2_sha256,
        "query_sha256": wrapped_fasta_sha256([(candidate["candidate_id"], candidate["extract_sequence"])]),
        "target_sha256": target_sha,
        "target_offset0": target_offset0,
        "tool": command_identity(minimap),
        "parameters": {
            "preset": MINIMAP_PRESET,
            "secondary": False,
            "cigar": True,
            "threads": threads,
            "min_identity": MINIMAP_MIN_IDENTITY,
            "min_overlap": MINIMAP_MIN_OVERLAP,
            "min_mapq": MINIMAP_MIN_MAPQ,
        },
    }


def candidate_cache_rows(directory, candidate, target):
    try:
        checkpoint = json.loads((directory / "cache.json").read_bytes())
        hashes = checkpoint["output_hashes"]
        stamps = checkpoint.get("output_stamps") or {}
        if (checkpoint["status"] == "success" and checkpoint["input_fingerprint"] == directory.name
                and set(hashes) == set(CANDIDATE_FILES)
                and all(
                    verify_sealed_file(
                        directory / name,
                        hashes[name],
                        stamp=stamps.get(name),
                        check_header=True,
                        hasher=sha256_file,
                    )
                    for name in CANDIDATE_FILES
                )):
            return parse_candidate_paf(directory / "result.paf", candidate, *target)
    except (OSError, KeyError, ValueError, TypeError, SystemExit):
        pass
    return None  # [] is a valid cached zero-hit search.


def map_missing_end_candidates(server_dir, plans, target, target_payload, minimap, threads):
    """One mapper; publish each validated query independently, without changing its PAF line order."""
    cache_root = workspace_join(server_dir, "grt/cache/telomere/minimap")
    cache_root.mkdir(parents=True, exist_ok=True)
    scratch = Path(tempfile.mkdtemp(prefix=".step3-minimap-", dir=cache_root))
    try:
        shards = {}
        with (scratch / "query.fa").open("wb") as queries:
            for candidate, directory, _recipe in plans:
                name = candidate["candidate_id"]
                leaf = scratch / directory.parent.name
                leaf.mkdir()
                write_fasta(leaf / "query.fa", [(name, candidate["extract_sequence"])])
                with (leaf / "query.fa").open("rb") as query:
                    shutil.copyfileobj(query, queries)
                shards[name] = leaf / "result.paf"
                shards[name].touch()
        (scratch / "target.fa").write_bytes(target_payload)
        raw = scratch / "result.paf"
        effective = execution_threads(threads)
        command = [minimap["resolved"], "-x", MINIMAP_PRESET, *mapping_flags(minimap), "-c", "--secondary=no",
                   "-t", str(effective), "-o", str(raw), str(scratch / "target.fa"), str(scratch / "query.fa")]
        run_logged(command, scratch, *(scratch / name for name in MINIMAP_LOGS))
        # Preserve a query's byte order even if its rows are interleaved. Only one shard is open at a time.
        with raw.open("rb") as mapped:
            for name, lines in groupby(mapped, key=lambda line: line.partition(b"\t")[0].decode("utf-8")):
                if name not in shards:
                    fail(f"unexpected query in terminal batch PAF: {name}")
                with shards[name].open("ab") as out:
                    out.writelines(lines)
        results = {}
        members = list(shards)
        for candidate, directory, recipe in plans:
            name = candidate["candidate_id"]
            leaf = shards[name].parent
            rows = parse_candidate_paf(shards[name], candidate, *target)
            for file in ("target.fa", *MINIMAP_LOGS):
                shutil.copyfile(scratch / file, leaf / file)
            checkpoint = {
                "workflow": WORKFLOW, "engine_version": ENGINE_VERSION, "stage": "step3", "status": "success",
                "input_fingerprint": directory.name, "fingerprint_payload": recipe,
                "mapping_batch": {"queries": members, "threads": effective},
                "output_hashes": {file: sha256_file(leaf / file) for file in CANDIDATE_FILES},
            }
            (leaf / "cache.json").write_text(json.dumps(checkpoint, indent=2, sort_keys=True) + "\n", encoding="utf-8")
            directory.parent.mkdir(exist_ok=True)
            if directory.exists():
                shutil.rmtree(directory)
            os.replace(leaf, directory)
            results[name] = directory, False, rows
    except BaseException:
        failed_root = workspace_join(server_dir, "grt/failed")
        failed_root.mkdir(parents=True, exist_ok=True)
        os.replace(scratch, failed_root / scratch.name.lstrip("."))
        raise
    shutil.rmtree(scratch)
    return results


def terminal_candidate_alignments(server_dir, candidates, input_records, q2_sha256, minimap, threads):
    groups = defaultdict(list)
    for candidate in candidates:
        if candidate["outcome"] == "candidate":
            groups[candidate["chr"], candidate["terminal"]].append(candidate)
        else:
            candidate["minimap_evidence_id"] = ""
    for (chromosome, terminal), group in groups.items():
        sequence = input_records[chromosome]
        offset = 0 if terminal == "5prime" else max(0, len(sequence) - ALIGNMENT_QUERY_WINDOW)
        window = sequence[offset:offset + ALIGNMENT_QUERY_WINDOW]
        name = f"{chromosome}__{terminal}__q2"
        target = (name, len(window), offset, len(sequence))
        payload = fasta_bytes([(name, window)])
        target_sha = sha256_bytes(payload)
        results, missing = {}, []
        for candidate in group:
            recipe = candidate_minimap_recipe(candidate, target_sha, offset, q2_sha256, minimap, threads)
            key = stable_id("candidate", candidate["candidate_id"], 18)
            directory = workspace_join(server_dir, f"grt/cache/telomere/minimap/{key}/{json_hash(recipe)}")
            rows = candidate_cache_rows(directory, candidate, target)
            if rows is None:
                missing.append((candidate, directory, recipe))
            else:
                results[candidate["candidate_id"]] = directory, True, rows
        print(f"LGZ Step3 minimap2 {chromosome}:{terminal}: cached={len(results)} to_map={len(missing)}", flush=True)
        if missing:
            results.update(map_missing_end_candidates(server_dir, missing, target, payload, minimap, threads))
        for candidate in group:
            directory, hit, rows = results.pop(candidate["candidate_id"])
            yield candidate, directory, hit, rows, directory.parent.name


def _discriminating_anchor(h, query, target, left):
    """Check the near seam first, then walk only this paired transcript inward."""
    if h["strand"] != "+":
        return False
    limit = INWARD_ANCHOR_LIMIT
    if left:
        q0 = query[h["a"]:min(h["b"], h["a"] + limit)]
        t0 = target[h["c"]:min(h["d"], h["c"] + limit)]
    else:
        q0 = query[max(h["a"], h["b"] - limit):h["b"]][::-1]
        t0 = target[max(h["c"], h["d"] - limit):h["d"]][::-1]

    def clean_prefix(pairs):
        ops = inward_ops(h["ops"], pairs, reverse=not left)
        if not ops:
            return False
        nq, nt = consumed(ops)
        qseq, tseq = q0[:nq], t0[:nt]
        if pairs == MINIMAP_MIN_OVERLAP:
            return clean_window(qseq, tseq, ops, percent=95)
        # Beyond the clean seam, charge tandem-copy noise against the entire
        # walked transcript, not the seam's 30 bp cumulative gap budget.
        return (not set(qseq + tseq) - set("ACGT")
                and 100 * matches(qseq, tseq, ops) >= 95 * sum(n for n, _ in ops))

    if not clean_prefix(MINIMAP_MIN_OVERLAP):
        return False
    # Even if the mapper emitted no supplementary line, an exact inverted
    # copy of the near seam in the added bases cannot be rescued farther in.
    near = q0[:MINIMAP_MIN_OVERLAP]
    inverted = reverse_complement(near if left else near[::-1])
    if (query.find(inverted, 0, h["a"]) if left else query.find(inverted, h["b"])) >= 0:
        return False
    # Count overlapping occurrences on the full extract and Q2 search window,
    # not just the walked prefix. An inverted copy also disqualifies a word.
    q = t = paired = 0
    seen = set()
    first = None
    for n, op in (h["ops"] if left else reversed(h["ops"])):
        if op in "ID":
            if n > 50:
                return False
        elif op not in "M=X":
            return False
        else:
            size = min(n, limit - max(q, t))
            for i in range(0, size - 30, 97):
                if first and min(q + i - first[0], t + i - first[1]) < 500:
                    continue
                word = q0[q+i:q+i+31]
                if word in seen or word != t0[t+i:t+i+31] or set(word) != set("ACGT"):
                    continue
                seen.add(word)
                word = word if left else word[::-1]
                rc = reverse_complement(word)
                if all(seq.find(word) == seq.rfind(word) and rc not in seq for seq in (query, target)):
                    if first:
                        # Verify all intervening bases and gaps, not just the
                        # distant words. Never jump to a supplementary hit.
                        end = paired + i + 31
                        return end <= MINIMAP_MIN_OVERLAP or clean_prefix(end)
                    first = q+i, t+i
            paired += n
        q += 0 if op == "D" else n
        t += 0 if op == "I" else n
        if max(q, t) >= limit:
            break
    return False


def _assay_entry(reads_assay, section, key):
    if (not isinstance(reads_assay, dict) or reads_assay.get("schema") != "lgz_reads_assay_v1"
            or reads_assay.get("reads_present") is not True):
        return {}
    entries = reads_assay.get(section)
    entry = entries.get(key) if isinstance(entries, dict) else None
    return entry if isinstance(entry, dict) else {}


def _flank_trim_proof(trim, side, cut, *, slop=0):
    evidence = trim.get("evidence")
    proof = evidence.get(side) if isinstance(evidence, dict) else None
    peak = trim.get(side)
    if (type(peak) is int and peak > 0 and abs(peak - cut) <= slop and isinstance(proof, dict)
            and proof.get("reason") == "supported" and proof.get("peak_bp", peak) == peak
            and type(proof.get("spanning_reads")) is int and proof["spanning_reads"] == 0):
        return proof
    return None


def _terminal_read_proof(candidate, row, reads_assay, displaced):
    probe_id = row.get("probe_id", candidate.get("probe_id", candidate["candidate_id"]))
    support = _assay_entry(reads_assay, "terminal_support", probe_id)
    spans, trim = support.get("seam_span"), support.get("tip_trim_bp", 0)
    spanning = support.get("spanning_reads", 0)
    if (support.get("supported") is not True or type(spans) is not int or spans < 3
            or type(trim) is not int or type(spanning) is not int or spanning != 0):
        return None
    proof = {**support, "probe_id": probe_id}
    flank = _assay_entry(reads_assay, "flank_trims", candidate.get("object_id"))
    if flank:
        side = "R" if candidate["terminal"] == "5prime" else "L"
        evidence = _flank_trim_proof(flank, side, displaced, slop=TIP_TRIM_SLOP)
        if not evidence or trim not in (0, flank[side]):
            return None
        proof["flank_trim"] = evidence
    # v1 emits a positive tip_trim_bp only for zero-spanning-read trims.
    elif trim <= 0 or abs(trim - displaced) > TIP_TRIM_SLOP:
        return None
    return proof


def internal_telomere_tail(sequence, terminal, rules, object_id, *, protected=(),
                            reads_assay: dict | None = None):
    """Describe an internal signal and the exact, independently supported tail cut.

    A trim is not a donor extension. Module B names the flank by its position
    relative to the missing sequence (R at the left tip, L at the right tip).
    """
    if terminal not in ("5prime", "3prime") or terminal_signal(sequence, terminal, rules)["present"]:
        return None
    left = terminal == "5prime"
    size = INTERNAL_TIP_WINDOW + INTERRUPTED_WINDOW
    offset = 0 if left else max(0, len(sequence) - size)
    window = sequence[offset:offset+size].upper()
    hits = tandem_matches(window, rules, "chromosome_min_repeat", False)
    hits.extend(_interrupted_clusters(window, rules, from_right=not left))
    if not hits:
        return None
    hit = min(hits, key=lambda h: h["start0"] if left else -h["end0"])
    start, stop = offset + hit["start0"], offset + hit["end0"]
    tail = start if left else len(sequence) - stop
    if not 0 < tail <= INTERNAL_TIP_WINDOW:
        return None
    side = "R" if left else "L"
    info = dict(rule_id=hit["rule_id"], q2_start=start+1, q2_end=stop, tail_bp=tail,
                side=side, trim_authorized=False, reason="internal_telomere_outer_tail_unverified")
    proof = _flank_trim_proof(_assay_entry(reads_assay, "flank_trims", object_id), side, tail)
    if not proof:
        return info
    a, b = (start, len(sequence)) if left else (0, stop)
    if any(lo <= a or hi > b for lo, hi in protected):  # 1-based inclusive placements
        info["reason"] = "internal_telomere_protected_source"
        return info
    tip = sequence[a:min(b, a+INTERRUPTED_WINDOW)] if left else sequence[max(a, b-INTERRUPTED_WINDOW):b]
    # Keep the entire opposite detection window intact.
    if b-a < INTERRUPTED_WINDOW or not terminal_signal(tip, terminal, rules)["present"]:
        info["reason"] = "terminal_signal_preflight_failed"
        return info
    info.update(trim_authorized=True, retained_interval0=[a, b], proof=proof,
                reason="internal_telomere_outer_tail_reads_verified")
    return info


def trim_internal_telomere_tail(path, sequence, terminal, rules, object_id, *, protected,
                                 reads_assay: dict | None = None):
    """Coordinator hook for a working path, never mutate or relabel a sealed Q2."""
    info = internal_telomere_tail(sequence, terminal, rules, object_id, protected=protected,
                                   reads_assay=reads_assay)
    if not info or not info["trim_authorized"]:
        return path
    if sum(int(s["length"]) for s in path) != len(sequence):
        fail("internal telomere trim path length differs from assayed sequence")
    return slice_path(path, *info["retained_interval0"])


def _screen_rejection(candidate, row, left, start, end, offset):
    # Compare the same oriented donor and Q2 diagonals at the outward edge.
    # The screen can cover much more of the interior than the extract.
    if "screen_record_start" not in candidate or "screen_record_end" not in candidate:
        return "terminal_screen_locus_missing"
    q0 = int(candidate["extract_record_start"]) - 1
    qa, qb = q0 + row["query_start0"], q0 + row["query_end0"]
    sa, sb = int(candidate["screen_record_start"]) - 1, int(candidate["screen_record_end"])
    ta = int(candidate.get("mummer_target_start", candidate.get("mummer_query_start", 0) + offset)) - 1
    tb = int(candidate.get("mummer_target_end", candidate.get("mummer_query_end", 0) + offset))
    diagonal = (qa - sa) - (start - ta) if left else (qb - sb) - (end - tb)
    if (min(qb, sb) - max(qa, sa) < MINIMAP_MIN_OVERLAP
            or min(end, tb) - max(start, ta) < MINIMAP_MIN_OVERLAP
            or abs(diagonal) > MAX_SCREEN_DIAGONAL):
        return "terminal_screen_locus_disagrees"
    return None


def _tip_conserved(target, used, left, displaced):
    return displaced <= MAX_TERMINAL_DISPLACEMENT and homologous(
        target[:displaced][::-1] if left else target[-displaced:],
        used[-2*displaced:][::-1] if left else used[:2*displaced])


def _terminal_splice(candidate, row, chromosome_length, target, rules, *, reads_assay=None, provisional=False):
    left = candidate["terminal"] == "5prime"
    start, end = int(row["target_start"]) - 1, int(row["target_end"])
    displaced = start if left else chromosome_length - end
    limit = INTERNAL_TIP_WINDOW if provisional else MAX_VERIFIED_TERMINAL_DISPLACEMENT
    if not 0 <= displaced <= limit:
        return "terminal_overlap_too_internal"
    proof = _terminal_read_proof(candidate, row, reads_assay, displaced) if displaced > 100 else None
    if not provisional and displaced > MAX_TERMINAL_DISPLACEMENT and not proof:
        return "terminal_overlap_too_internal"
    query = str(candidate["extract_sequence"])
    try:
        h = paired_cigar(row.get("raw_line", ""))
    except ValueError:
        return "terminal_cigar_invalid"
    offset = 0 if left else max(0, chromosome_length - ALIGNMENT_QUERY_WINDOW)
    if (h["strand"] != "+" or h["q"] != candidate["candidate_id"] or h["qn"] != len(query)
            or h["tn"] != min(chromosome_length, ALIGNMENT_QUERY_WINDOW)
            or (h["a"], h["b"]) != (row["query_start0"], row["query_end0"])
            or (offset + h["c"], offset + h["d"]) != (start, end)
            or h["mq"] != row["mapq"] or h["m"] < MINIMAP_MIN_IDENTITY * h["k"]):
        return "terminal_cigar_invalid"
    # Project the first/last paired BASE. A terminal I or D does not
    # establish the boundary even if the two endpoint hulls look plausible.
    edge = h["a"] if left else h["b"] - 1
    projected = project_edge(h, edge)
    if projected != (h["c"] if left else h["d"] - 1):
        return "terminal_cigar_invalid"
    if target is None or len(target) != h["tn"] or rules is None:
        return "terminal_splice_evidence_missing"
    if query[edge] not in "ACGT" or query[edge] != target[projected]:
        return "terminal_boundary_mismatch"
    if reason := _screen_rejection(candidate, row, left, start, end, offset):
        return reason
    used = query[:h["a"]] if left else query[h["b"]:]
    if len(used) <= displaced:
        return "validated_overlap_does_not_extend_terminal"
    if row.get("duplicate_line"):
        return "terminal_addition_duplicates_retained_q2"
    if not _discriminating_anchor(h, query, target, left):
        return "terminal_anchor_not_discriminating"
    if not provisional and displaced > 100 and not _tip_conserved(target, used, left, displaced):
        if not proof:
            return "terminal_displaced_tip_not_conserved"
        # A clip peak for this splice cannot justify crossing a different
        # internal telomere boundary. Standalone Q2 trims remain exact.
        internal = internal_telomere_tail(target, candidate["terminal"], rules, candidate.get("object_id"))
        if internal and abs(displaced - internal["tail_bp"]) > TIP_TRIM_SLOP:
            return "internal_telomere_outer_tail_unverified"
        candidate["terminal_read_proof"] = proof
    tip = candidate_terminal_signal(used, candidate["terminal"], rules)
    if not tip["present"]:
        return "telomere_repeat_not_in_contribution"
    shift = 0 if left else h["b"]
    candidate.update(matched_rule_ids=tip["matched_rule_ids"], telomere_bp=tip["max_telomere_bp"],
                     telomere_repeat_count=tip["max_repeat_count"],
                     report_outer_intervals=[(a + shift, b + shift) for a, b in tip["report_outer_intervals"]])
    cut = offset + projected + (0 if left else 1)
    return cut, displaced, used


def validate_candidate_alignment(
    candidate: dict[str, object],
    rows: list[dict[str, object]],
    member: dict[str, str],
    record_length: int,
    chromosome_length: int,
    *, q2_sequence=None, rules=None, reads_assay: dict | None = None,
) -> None:
    left = candidate["terminal"] == "5prime"
    target = None
    if q2_sequence is not None:
        target = q2_sequence[:ALIGNMENT_QUERY_WINDOW] if left else q2_sequence[-ALIGNMENT_QUERY_WINDOW:]
    valid = [r for r in rows if _eligible_terminal_hit(r)]
    valid.sort(key=lambda r: (r["target_start"] if left else -r["target_end"], -r["identity"],
                              -r["overlap"], -r["mapq"], r["line_number"]))
    failures = []
    feasible = []
    seen = set()
    for best in valid:
        trial = dict(candidate)
        # Never share a seam proof across alternative cuts of one extract.
        if len(valid) > 1:
            trial["probe_id"] = f'{candidate["candidate_id"]}:{best["line_number"]}'
        if "duplicate_line" not in best:
            best = dict(best, duplicate_line=_terminal_duplicate(best, rows, left))
        splice = _terminal_splice(trial, best, chromosome_length, target, rules, reads_assay=reads_assay)
        if isinstance(splice, str):
            failures.append({"minimap_line": best["line_number"], "reason": splice,
                             "duplicate_line": best.get("duplicate_line")})
            continue
        _set_splice(trial, best, splice, member, record_length, left)
        geometry = (trial["q2_cut_after"], trial["used_source_start"], trial["used_source_end"])
        if geometry not in seen:
            seen.add(geometry)
            feasible.append(trial)
    if not feasible:
        candidate.update(outcome="rejected", reason=failures[0]["reason"] if failures
                         else "no_high_stringency_terminal_overlap")
    else:
        candidate.update(feasible[0])
        if len(feasible) > 1:
            candidate["_other_splices"] = feasible[1:]
    for item in [candidate, *feasible[1:]]:
        item["alignment_failures"] = failures


def _set_splice(candidate, best, splice, member, record_length, left):
    cut, displaced, used_sequence = splice
    extension_length = len(used_sequence) - displaced
    used_oriented_start = int(candidate["extract_record_start"]) + (0 if left else int(best["query_end0"]))
    used_oriented_end = used_oriented_start + len(used_sequence) - 1
    local_start, local_end = oriented_interval_to_record(
        record_length,
        str(candidate["record_alignment_orientation"]),
        used_oriented_start,
        used_oriented_end,
    )
    source_start, source_end = member_source_interval(member, local_start, local_end)
    candidate.update(
        {
            "used_record_start": used_oriented_start,
            "used_record_end": used_oriented_end,
            "used_source_start": source_start,
            "used_source_end": source_end,
            "terminal_alignment": best.get("raw_line"),
            "minimap_identity": float(best["identity"]),
            "minimap_overlap": int(best["overlap"]),
            "minimap_mapq": int(best["mapq"]),
            "minimap_line": int(best["line_number"]),
            "target_start": int(best["target_start"]),
            "target_end": int(best["target_end"]),
            "extension_length": extension_length,
            "q2_cut_after": cut,
            "q2_displaced_bp": displaced,
            "used_sequence_sha256": sha256_bytes(used_sequence.encode("ascii")),
            "outcome": "candidate",
            "reason": "passed_mummer_telomere_and_minimap_validation",
        }
    )


def _fallback_trials(candidate, rows, member, record_length, q2, rules, status, policy, protected):
    """Replay only failed cuts. Long displacements failed *before* the strict safety gates."""
    if not policy or candidate["outcome"] != "rejected":
        return
    left = candidate["terminal"] == "5prime"
    failures = {f["minimap_line"]: f for f in candidate.get("alignment_failures") or ()}
    target = q2[:ALIGNMENT_QUERY_WINDOW] if left else q2[-ALIGNMENT_QUERY_WINDOW:]
    for hit in rows:
        failure = failures.get(hit["line_number"])
        if not failure or failure["reason"] not in fallback.REASONS or failure["duplicate_line"]:
            continue
        displaced = hit["target_start"] - 1 if left else len(q2) - hit["target_end"]
        tiers = fallback.eligible_tiers(failure["reason"], displaced, status.get("internal_telomere"),
                                        MAX_TERMINAL_DISPLACEMENT)
        if not tiers:
            continue
        trial = dict(candidate, fallback_tiers=tiers)
        splice = _terminal_splice(trial, hit, len(q2), target, rules, provisional=True)
        if isinstance(splice, str) or not re.fullmatch("[ACGT]+", splice[2]):
            continue
        _set_splice(trial, hit, splice, member, record_length, left)
        if policy.check(trial, "terminal_addition") is not None:
            continue
        if terminal_preflight(trial, None, protected, q2, rules) is None:
            yield trial


def candidate_rank_key(candidate: dict[str, object]) -> tuple[object, ...]:
    return (
        int(candidate.get("q2_displaced_bp", 0)),
        -float(candidate.get("minimap_identity", 0.0)),
        -int(candidate.get("minimap_overlap", 0)),
        -int(candidate.get("minimap_mapq", 0)),
        -float(candidate.get("mummer_identity", 0.0)),
        -int(candidate.get("mummer_aligned_length", 0)),
        -int(candidate.get("telomere_bp", 0)),
        -int(candidate.get("telomere_repeat_count", 0)),
        str(candidate["source_dataset"]),
        str(candidate["source_contig"]),
        int(candidate.get("used_source_start", candidate["extract_source_start"])),
        str(candidate["candidate_id"]),
    )


def _terminal_cut(candidate):
    # Historical decisions stored the cut directly in target_end.
    return int(candidate.get("q2_cut_after", candidate["target_end"]))


def protected_q2_spans(q2_rows, events):
    """Cuts inside an exact inherited placement would require retained-fragment lineage."""
    inherited = defaultdict(list)
    for event in events:
        if event["status"] == "accepted" and event_is_path_producing(event):
            for eid in event["evidence_ids"]:
                inherited[eid].append(event)
    spans = defaultdict(list)
    for row in q2_rows:
        if row["segment_kind"] != "source":
            continue
        segment = dict(row, evidence_ids=json.loads(row["evidence_ids_json"]))
        if any(e["chr"] == row["chr"] and segment_matches_event(segment, e)
               for eid in segment["evidence_ids"] for e in inherited[eid]):
            spans[row["chr"]].append((int(row["q_start"]), int(row["q_end"])))
    return spans


def terminal_preflight(candidate, other, spans, q2, rules):
    cut = _terminal_cut(candidate)
    if any(a <= cut < b for a, b in spans):
        return "terminal_partial_accepted_source"
    left, right = (candidate, other) if candidate["terminal"] == "5prime" else (other, candidate)
    a, b = (_terminal_cut(left) if left else 0), (_terminal_cut(right) if right else len(q2))
    if not 0 <= a <= b <= len(q2):
        return "terminal_cut_out_of_bounds"
    # Only the outer windows are observed. Avoid copying a whole chromosome per hit.
    def contribution(row, end):
        if row is None:
            return ""
        start = row["used_record_start"] - row["extract_record_start"]
        stop = row["used_record_end"] - row["extract_record_start"] + 1
        if end == "5prime":
            stop = min(stop, start + INTERRUPTED_WINDOW)
        else:
            start = max(start, stop - INTERRUPTED_WINDOW)
        return row["extract_sequence"][start:stop]
    for end, edited in (("5prime", left), ("3prime", right)):
        retained = q2[a:min(b, a+INTERRUPTED_WINDOW)] if end == "5prime" else q2[max(a, b-INTERRUPTED_WINDOW):b]
        window = contribution(left, end) + retained + contribution(right, end)
        before = terminal_signal(q2, end, rules)["present"]
        after = terminal_signal(window, end, rules)["present"]
        if (edited and (before or not after)) or (not edited and before != after):
            return "terminal_signal_preflight_failed"
    return None


def _terminal_ref_distance(row, policy, chromosome, terminal):
    """Distance (bp) from this terminal donor's outer end to the frozen reference end."""
    if not policy or not policy.locus or chromosome not in policy.axes:
        return None
    ds, contig = str(row["source_dataset"]), str(row["source_contig"])
    orient = str(row.get("orientation", "+"))
    hits = policy.locus.alignments(ds, contig)
    if not hits:
        return None
    used_s = int(row.get("used_source_start", row.get("extract_source_start", 1))) - 1
    used_e = int(row.get("used_source_end", row.get("extract_source_end", 1)))
    anchor_lo = max(0, used_s - 50000)
    anchor_hi = used_e + 50000
    matching = [h for h in hits if h["t"] == chromosome and h["strand"] == orient
                and not h["secondary"] and not h["window"] and h["a"] < anchor_hi and h["b"] > anchor_lo]
    if not matching:
        return None
    hi_mq = [h for h in matching if 30 <= h["mq"] <= 254]
    pool = hi_mq or matching
    if terminal == "5prime":
        # Distance from projected outer 5' end to reference position 0.
        dists = []
        for h in pool:
            outer_q = used_s if orient == "+" else used_e
            ref_pos = (h["c"] - (h["a"] - outer_q)) if orient == "+" else (h["c"] - (outer_q - h["b"]))
            dists.append(abs(ref_pos))
        return min(dists) if dists else None
    dists = []
    for h in pool:
        outer_q = used_e if orient == "+" else used_s
        ref_pos = (h["d"] + (outer_q - h["b"])) if orient == "+" else (h["d"] + (h["a"] - outer_q))
        dists.append(abs(h["tn"] - ref_pos))
    return min(dists) if dists else None


def arbitrate_terminal_candidates(
    chromosome_order: list[str],
    candidates: list[dict[str, object]],
    *,
    source_guard=None, q2_records=None, protected=None, rules=None,
) -> list[dict[str, object]]:
    grouped: dict[tuple[str, str], list[dict[str, object]]] = defaultdict(list)
    for candidate in candidates:
        grouped[(str(candidate["chr"]), str(candidate["terminal"]))].append(candidate)
    accepted_intervals: list[dict[str, object]] = []
    accepted_by_chr: dict[str, dict[str, dict[str, object]]] = defaultdict(dict)
    policy = source_guard.authorization.assignment_policy if source_guard is not None else None
    for chromosome in chromosome_order:
        for terminal in ("5prime", "3prime"):
            rows = sorted(grouped.get((chromosome, terminal), []), key=lambda c: (c.get("assignment_decision", {}).get("tier", 0), candidate_rank_key(c)))
            for rank, candidate in enumerate(rows, start=1):
                candidate["rank"] = rank
            accepted: dict[str, object] | None = None
            for candidate in rows:
                if candidate["outcome"] != "candidate":
                    continue
                source_conflict = next(
                    (
                        row
                        for row in accepted_intervals
                        if row["source_dataset"] == candidate["source_dataset"]
                        and row["source_contig"] == candidate["source_contig"]
                        and intervals_overlap(
                            int(row["source_start"]),
                            int(row["source_end"]),
                            int(candidate["used_source_start"]),
                            int(candidate["used_source_end"]),
                        )
                    ),
                    None,
                )
                if source_conflict is not None:
                    candidate["outcome"] = "conflicted"
                    candidate["reason"] = (
                        "source_interval_conflicts_with:"
                        + str(source_conflict["candidate_id"])
                    )
                    continue
                other_terminal = "3prime" if terminal == "5prime" else "5prime"
                other = accepted_by_chr[chromosome].get(other_terminal)
                if other is not None:
                    left_cut = _terminal_cut(candidate if terminal == "5prime" else other)
                    right_cut = _terminal_cut(other if terminal == "5prime" else candidate)
                    if left_cut > right_cut:
                        candidate["outcome"] = "conflicted"
                        candidate["reason"] = f"terminal_edits_overlap:{other['candidate_id']}"
                        continue
                if q2_records is not None:
                    rejection = terminal_preflight(candidate, other, (protected or {}).get(chromosome, ()), q2_records[chromosome], rules)
                    if rejection:
                        candidate.update(outcome="rejected", reason=rejection)
                        continue
                if source_guard is not None:
                    reason = probe_edit(source_guard, dict(candidate, target_end=_terminal_cut(candidate)))
                    if reason:
                        candidate.update(outcome="conflicted", reason=reason)
            # Compare only live, feasible edits. Prefer the candidate closest to
            # the frozen reference chromosome end; break same-locus allelic ties
            # deterministically when reference-confirmed, otherwise abstain.
            feasible = [row for row in rows if row["outcome"] == "candidate"]
            if feasible:
                ref_dists = {
                    row["candidate_id"]: _terminal_ref_distance(row, policy, chromosome, terminal)
                    for row in feasible
                }
                def support(row):
                    rd = ref_dists.get(row["candidate_id"])
                    return (
                        row.get("assignment_decision", {}).get("tier", 0),
                        rd if rd is not None else UNKNOWN_REF_DISTANCE,
                        candidate_rank_key(row)[:-4],
                    )
                feasible.sort(key=lambda r: (support(r), candidate_rank_key(r)[-4:]))
                best = support(feasible[0])
                tied = [r for r in feasible if support(r) == best]
                loci = {(r["source_dataset"], r["source_contig"], r["orientation"], r["used_source_start"],
                         r["used_source_end"], _terminal_cut(r)) for r in tied}
                if len(loci) > 1:
                    ref_confirmed = (
                        policy is not None and policy.locus is not None
                        and all(
                            r.get("assignment_decision", {}).get("tier", 2) < 2
                            and ref_dists.get(r["candidate_id"]) is not None
                            and ref_dists[r["candidate_id"]] <= MAX_REF_CONSISTENCY_BP
                            for r in tied
                        )
                    )
                    if not ref_confirmed:
                        for candidate in feasible:
                            candidate.update(outcome="rejected", reason="terminal_ambiguous_rival_locus")
                        continue
            for candidate in feasible:
                if source_guard is not None:
                    # Commit only after simulating both terminal windows and live occupancy.
                    guard_row = dict(candidate, target_end=_terminal_cut(candidate))
                    rejection = source_guard.try_accept(guard_row)
                    for field in ("source_interval_authorization", "assignment_decision", "assignment_anchor_proof"):
                        if field in guard_row:
                            candidate[field] = guard_row[field]
                    if rejection:
                        candidate.update(outcome="conflicted", reason=rejection)
                        continue
                candidate["outcome"] = "accepted"
                candidate["reason"] = "accepted_by_terminal_rank_and_global_interval_arbitration"
                accepted = candidate
                accepted_intervals.append(
                    {
                        "candidate_id": candidate["candidate_id"],
                        "source_dataset": candidate["source_dataset"],
                        "source_contig": candidate["source_contig"],
                        "source_start": candidate["used_source_start"],
                        "source_end": candidate["used_source_end"],
                    }
                )
                accepted_by_chr[chromosome][terminal] = candidate
                break
            if accepted is not None:
                for candidate in rows:
                    if candidate["outcome"] == "candidate":
                        candidate["outcome"] = "rejected"
                        candidate["reason"] = f"lower_ranked_than:{accepted['candidate_id']}"
            else:
                for candidate in rows:
                    if candidate["outcome"] == "candidate":
                        candidate["outcome"] = "rejected"
                        candidate["reason"] = "no_candidate_survived_arbitration"
    return candidates


def build_candidate_segment(
    candidate: dict[str, object],
    source_card_key: str,
) -> dict[str, object]:
    return {
        "segment_kind": "source",
        "length": int(candidate["used_source_end"]) - int(candidate["used_source_start"]) + 1,
        "dataset_name": candidate["source_dataset"],
        "contig_name": candidate["source_contig"],
        "source_start": int(candidate["used_source_start"]),
        "source_end": int(candidate["used_source_end"]),
        "orientation": candidate["orientation"],
        "source_card_key": source_card_key,
        "evidence_ids": [candidate["mummer_evidence_id"], candidate["minimap_evidence_id"]],
    }


def apply_telomere_candidates(
    chromosome_order: list[str],
    input_paths: dict[str, list[dict[str, object]]],
    input_records: dict[str, str],
    candidates: list[dict[str, object]],
    assignments: dict[tuple[str, str], str],
    sources: dict[tuple[str, str], str],
) -> tuple[
    dict[str, list[dict[str, object]]],
    dict[str, str],
    dict[tuple[str, str], dict[str, object]],
]:
    accepted = {
        (str(row["chr"]), str(row["terminal"])): row
        for row in candidates
        if row["outcome"] == "accepted"
    }
    output_paths: dict[str, list[dict[str, object]]] = {}
    output_records: dict[str, str] = {}
    placements: dict[tuple[str, str], dict[str, object]] = {}
    for chromosome in chromosome_order:
        left = accepted.get((chromosome, "5prime"))
        right = accepted.get((chromosome, "3prime"))
        left_cut = _terminal_cut(left) if left is not None else 0
        right_cut = _terminal_cut(right) if right is not None else len(input_records[chromosome])
        if not 0 <= left_cut <= right_cut <= len(input_records[chromosome]):
            fail(f"terminal edits overlap or exceed q2 for {chromosome}")
        path: list[dict[str, object]] = []
        cursor = 0
        if left is not None:
            original_assignment, _placement_mode, source_card_key = source_assignment(
                assignments, left
            )
            left["original_assignment"] = original_assignment
            left["source_card_key"] = source_card_key
            segment = build_candidate_segment(left, source_card_key)
            if sha256_bytes(path_sequence([segment], sources).encode("ascii")) != left[
                "used_sequence_sha256"
            ]:
                fail(f"5prime source projection mismatch: {left['candidate_id']}")
            path.append(segment)
            placements[(chromosome, "5prime")] = {
                "q3_start": 1,
                "q3_end": int(segment["length"]),
                "source_card_key": source_card_key,
                "original_assignment": original_assignment,
            }
            cursor = int(segment["length"])
        path.extend(slice_path(input_paths[chromosome], left_cut, right_cut))
        cursor += right_cut - left_cut
        if right is not None:
            original_assignment, _placement_mode, source_card_key = source_assignment(
                assignments, right
            )
            right["original_assignment"] = original_assignment
            right["source_card_key"] = source_card_key
            segment = build_candidate_segment(right, source_card_key)
            if sha256_bytes(path_sequence([segment], sources).encode("ascii")) != right[
                "used_sequence_sha256"
            ]:
                fail(f"3prime source projection mismatch: {right['candidate_id']}")
            path.append(segment)
            placements[(chromosome, "3prime")] = {
                "q3_start": cursor + 1,
                "q3_end": cursor + int(segment["length"]),
                "source_card_key": source_card_key,
                "original_assignment": original_assignment,
            }
        output_paths[chromosome] = path
        output_records[chromosome] = path_sequence(path, sources)
    return output_paths, output_records, placements


def build_events_usage_attempts(
    run_id: str,
    chromosome_order: list[str],
    input_records: dict[str, str],
    output_records: dict[str, str],
    q2_sha256: str,
    q3_sha256: str,
    terminal_rows: list[dict[str, object]],
    candidates: list[dict[str, object]],
    placements: dict[tuple[str, str], dict[str, object]],
    donor_set_id: str,
) -> tuple[list[dict[str, object]], list[dict[str, object]], list[dict[str, object]]]:
    by_terminal: dict[tuple[str, str], list[dict[str, object]]] = defaultdict(list)
    for candidate in candidates:
        by_terminal[(str(candidate["chr"]), str(candidate["terminal"]))].append(candidate)
    terminal_map = {
        (str(row["chr"]), str(row["terminal"])): row for row in terminal_rows
    }
    events: list[dict[str, object]] = []
    usage_rows: list[dict[str, object]] = []
    attempts: list[dict[str, object]] = []
    for chromosome in chromosome_order:
        for terminal in ("5prime", "3prime"):
            terminal_row = terminal_map[(chromosome, terminal)]
            if terminal_row["initial_status"] == "present":
                continue
            related = sorted(
                by_terminal.get((chromosome, terminal), []), key=candidate_rank_key
            )
            accepted = next((row for row in related if row["outcome"] == "accepted"), None)
            object_id = str(terminal_row["object_id"])
            event_id = stable_id("event", [run_id, "step3", object_id], 24)
            final_path_segment_id = (
                stable_id("grt-segment", [event_id, accepted["candidate_id"]], 24)
                if accepted is not None
                else ""
            )
            usage_ids: list[str] = []
            for candidate in related:
                source_start = int(
                    candidate.get("used_source_start", candidate["extract_source_start"])
                )
                source_end = int(
                    candidate.get("used_source_end", candidate["extract_source_end"])
                )
                candidate_usage_id = stable_id(
                    "usage-candidate", ["step3", candidate["candidate_id"]], 22
                )
                outcome_usage_id = stable_id(
                    "usage-outcome", ["step3", candidate["candidate_id"]], 22
                )
                candidate_segment_id = (
                    final_path_segment_id if candidate is accepted else ""
                )
                usage_rows.extend(
                    [
                        {
                            "usage_id": candidate_usage_id,
                            "donor_set_id": donor_set_id,
                            "member_id": candidate["member_id"],
                            "source_dataset": candidate["source_dataset"],
                            "source_contig": candidate["source_contig"],
                            "source_start": source_start,
                            "source_end": source_end,
                            "stage": "step3",
                            "status": "candidate",
                            "event_id": event_id,
                            "final_path_segment_id": "",
                            "reason": "mummer_terminal_candidate",
                        },
                        {
                            "usage_id": outcome_usage_id,
                            "donor_set_id": donor_set_id,
                            "member_id": candidate["member_id"],
                            "source_dataset": candidate["source_dataset"],
                            "source_contig": candidate["source_contig"],
                            "source_start": source_start,
                            "source_end": source_end,
                            "stage": "step3",
                            "status": (
                                "consumed"
                                if candidate["outcome"] == "accepted"
                                else candidate["outcome"]
                            ),
                            "event_id": event_id,
                            "final_path_segment_id": candidate_segment_id,
                            "reason": candidate["reason"],
                        },
                    ]
                )
                candidate["event_id"] = event_id
                candidate["final_path_segment_id"] = candidate_segment_id
                candidate["usage_ids"] = [candidate_usage_id, outcome_usage_id]
                usage_ids.extend([candidate_usage_id, outcome_usage_id])
            evidence_ids = sorted(
                {
                    str(evidence_id)
                    for row in related
                    for evidence_id in (
                        row.get("mummer_evidence_id", ""),
                        row.get("minimap_evidence_id", ""),
                    )
                    if evidence_id
                }
            )
            terminal_task_evidence = str(terminal_row.get("task_evidence_id", ""))
            if terminal_task_evidence:
                evidence_ids.append(terminal_task_evidence)
                evidence_ids = sorted(set(evidence_ids))
            if accepted is not None:
                placement = placements[(chromosome, terminal)]
                source = {
                    "dataset": accepted["source_dataset"],
                    "contig": accepted["source_contig"],
                    "start": int(accepted["used_source_start"]),
                    "end": int(accepted["used_source_end"]),
                    "orientation": accepted["orientation"],
                    "original_assignment": placement["original_assignment"],
                }
                q_after_start = int(placement["q3_start"])
                q_after_end = int(placement["q3_end"])
                status = "accepted"
                reason = str(accepted["reason"])
                source_card_key = str(placement["source_card_key"])
                terminal_row["final_status"] = "recovered"
                terminal_row["matched_rule_ids"] = list(accepted["matched_rule_ids"])
                terminal_row["accepted_event_id"] = event_id
                terminal_row["reason"] = reason
                accepted["event_id"] = event_id
                accepted["final_path_segment_id"] = final_path_segment_id
            else:
                source = None
                source_card_key = ""
                terminal_row["candidate_failures"] = [
                    {"candidate_id": c["candidate_id"], "reason": c["reason"],
                     "alignment_failures": c.get("alignment_failures", []),
                     "splice_trials": c.get("splice_trials", [])}
                    for c in related
                ]
                status = (
                    "conflicted"
                    if related and all(row["outcome"] == "conflicted" for row in related)
                    else "unresolved"
                )
                reason = (
                    "all_terminal_candidates_conflicted"
                    if status == "conflicted"
                    else terminal_row["reason"] or "no_valid_terminal_candidate"
                )
                terminal_row["final_status"] = "unresolved"
                terminal_row["reason"] = reason
                if terminal == "5prime":
                    q_after_start = 1
                    q_after_end = min(END_SEARCH_WINDOW, len(output_records[chromosome]))
                else:
                    q_after_start = max(
                        1, len(output_records[chromosome]) - END_SEARCH_WINDOW + 1
                    )
                    q_after_end = len(output_records[chromosome])
            if terminal == "5prime":
                q_before_start = 1
                q_before_end = min(END_SEARCH_WINDOW, len(input_records[chromosome]))
            else:
                q_before_start = max(
                    1, len(input_records[chromosome]) - END_SEARCH_WINDOW + 1
                )
                q_before_end = len(input_records[chromosome])
            event = {
                "run_id": run_id,
                "event_id": event_id,
                "stage": "step3",
                "chr": chromosome,
                "object_id": object_id,
                "action": "extend_telomere",
                "status": status,
                "reason": reason,
                "q_before": {
                    "version": "q2",
                    "start": q_before_start,
                    "end": q_before_end,
                    "sha256": q2_sha256,
                },
                "q_after": {
                    "version": "q3",
                    "start": q_after_start,
                    "end": q_after_end,
                    "sha256": q3_sha256,
                },
                "source": source,
                "evidence_ids": evidence_ids,
                "usage_ids": usage_ids,
                "source_card_key": source_card_key,
                "final_path_segment_id": final_path_segment_id,
            }
            if accepted is not None:
                event["edit"] = {
                    "operation": "replace_terminal",
                    "terminal": terminal,
                    "alignment_target_start": int(accepted["target_start"]),
                    "alignment_target_end": int(accepted["target_end"]),
                    "q2_cut_after": _terminal_cut(accepted),
                    "replacement_sequence_sha256": accepted["used_sequence_sha256"],
                }
            events.append(event)
            attempts.append(
                {
                    "attempt_id": stable_id(
                        "attempt", [run_id, "step3", object_id], 22
                    ),
                    "chr": chromosome,
                    "object_id": object_id,
                    "stage": "step3",
                    "status": status,
                    "reason": reason,
                    "candidate_count": len(related),
                    "accepted_event_id": event_id if accepted is not None else "",
                }
            )
    return events, usage_rows, attempts


def evidence_status(outcome: str) -> str:
    if outcome == "accepted":
        return "accepted"
    if outcome == "conflicted":
        return "conflicted"
    return "rejected"


def common_evidence_row(
    *,
    evidence_id: str,
    evidence_type: str,
    status: str,
    q2_sha256: str,
    query_relpath: str,
    query_sha256: str,
    donor_set_id: str,
    target_relpath: str,
    target_sha256: str,
    source_dataset: str = "",
    source_contig: str = "",
    source_start: object = "",
    source_end: object = "",
    orientation: str = "",
    target_chr: str = "",
    target_start: object = "",
    target_end: object = "",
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
        "stage": "step3",
        "evidence_type": evidence_type,
        "status": status,
        "q_version": "q2",
        "q_source_sha256": q2_sha256,
        "query_artifact_relpath": query_relpath,
        "query_sha256": query_sha256,
        "donor_set_id": donor_set_id,
        "target_artifact_relpath": target_relpath,
        "target_sha256": target_sha256,
        "source_dataset": source_dataset,
        "source_contig": source_contig,
        "source_start": source_start,
        "source_end": source_end,
        "orientation": orientation,
        "target_chr": target_chr,
        "target_start": target_start,
        "target_end": target_end,
        "tool": tool,
        "tool_version": tool_version,
        "preset": preset,
        "parameters_json": canonical_json(parameters),
        "raw_artifact_relpath": raw_relpath,
        "raw_artifact_sha256": raw_sha256,
        "coordinate_system": coordinate_system,
        "projection_status": "projected",
    }


def _auto_step3_reads_assay(
    server_dir: Path,
    temporary: Path,
    terminal_rows: list[dict[str, object]],
    aligned_items: list[tuple],
    input_records: dict[str, str],
    minimap: dict[str, str] | str,
    threads: int,
) -> dict | None:
    if not aligned_items or not has_raw_reads(server_dir):
        return None
    terminal_probes = []
    flank_windows = {}
    seen_probes = set()
    for candidate, _cache_dir, _cache_hit, paf_rows, _candidate_key in aligned_items:
        if candidate.get("outcome", "candidate") != "candidate":
            continue
        left = candidate["terminal"] == "5prime"
        chrom = str(candidate["chr"])
        q2_seq = input_records[chrom]
        chrom_len = len(q2_seq)
        query = str(candidate["extract_sequence"])
        valid = [r for r in paf_rows if _eligible_terminal_hit(r)]
        for row in valid:
            start, end = int(row["target_start"]) - 1, int(row["target_end"])
            displaced = start if left else chrom_len - end
            if not (100 < displaced <= MAX_VERIFIED_TERMINAL_DISPLACEMENT) or row.get("duplicate_line"):
                continue
            offset = 0 if left else max(0, chrom_len - ALIGNMENT_QUERY_WINDOW)
            if "screen_record_start" in candidate and _screen_rejection(candidate, row, left, start, end, offset):
                continue
            qa, qb = int(row["query_start0"]), int(row["query_end0"])
            used = query[:qa] if left else query[qb:]
            if len(used) <= displaced or _tip_conserved(q2_seq, used, left, displaced):
                continue
            probe_id = f'{candidate["candidate_id"]}:{row["line_number"]}' if len(valid) > 1 else str(candidate["candidate_id"])
            if probe_id in seen_probes:
                continue
            seen_probes.add(probe_id)
            if left:
                ext_part = query[max(0, qa - READS_ASSAY_WINDOW):qa]
                ret_part = q2_seq[start:min(chrom_len, start + READS_ASSAY_WINDOW)]
                spliced = ext_part + ret_part
                seam = len(ext_part)
            else:
                ret_part = q2_seq[max(0, end - READS_ASSAY_WINDOW):end]
                ext_part = query[qb:min(len(query), qb + READS_ASSAY_WINDOW)]
                spliced = ret_part + ext_part
                seam = len(ret_part)
            if seam < 1500 or len(spliced) - seam < 1500:
                continue
            oid = str(candidate["object_id"])
            # Keep offsets relative to the physical tip, including for long
            # displacements. The assay may further cap the supplied flank.
            flank_windows[oid] = max(flank_windows.get(oid, READS_ASSAY_WINDOW), displaced + MINIMAP_MIN_OVERLAP)
            terminal_probes.append({
                "probe_id": probe_id,
                "sequence": spliced,
                "seam": seam,
                "object_id": oid,
                "side": "R" if left else "L",
            })
    if not terminal_probes:
        return None
    # Budget the probe and its tip together. A diagnostic tip alone never
    # justifies streaming libraries, even when the panel is truncated.
    tips = {str(row["object_id"]): row for row in terminal_rows if row["initial_status"] != "present"}
    flanks = {}
    bounded_probes = []
    panel_bp = 0
    for probe in terminal_probes:
        oid = probe["object_id"]
        if oid not in tips:
            continue
        seq = input_records[str(tips[oid]["chr"])]
        side = probe["side"]
        window = flank_windows[oid]
        chunk = seq[:window] if side == "R" else seq[-window:]
        cost = len(probe["sequence"]) + (0 if oid in flanks else len(chunk))
        if len(bounded_probes) >= 150 or panel_bp + cost > 4_800_000:
            break
        panel_bp += cost
        flanks[oid] = {"object_id": oid, "terminal": True, side: chunk}
        bounded_probes.append(probe)
    terminal_probes = bounded_probes
    if not terminal_probes:
        return None
    gap_flanks = list(flanks.values())
    minimap_bin = minimap["resolved"] if isinstance(minimap, dict) else str(minimap)
    try:
        assay = run_lgz_reads_assay(
            server_dir,
            gap_flanks=gap_flanks,
            terminal_probes=terminal_probes,
            threads=max(1, execution_threads(threads)),
            work_dir=temporary / "reads_assist",
            minimap2_bin=minimap_bin,
        )
    except Exception as exc:
        print(f"LGZ step3 reads_assist assay skipped ({exc})", flush=True)
        return None
    supported = sum(1 for v in assay.get("terminal_support", {}).values() if v.get("supported"))
    print(
        f"LGZ step3 reads_assist assay: tips={len(gap_flanks)}, probes={len(terminal_probes)}, supported={supported}",
        flush=True,
    )
    return assay


def run_step3(
    server_dir: Path,
    run_id: str,
    chromosome_order: list[str],
    input_paths: dict[str, list[dict[str, object]]],
    input_records: dict[str, str],
    q2_rows: list[dict[str, object]],
    donor_set: dict[str, str],
    donor_members: list[dict[str, str]],
    assignments: dict[tuple[str, str], str],
    sources: dict[tuple[str, str], str],
    rules: list[dict[str, object]],
    tools: dict[str, dict[str, str]],
    minimap: dict[str, str],
    threads: int,
    *,
    source_authorization,
    q2_sha256: str,
    reads_assay: dict | None = None,
) -> tuple[dict[str, object], bool]:
    baseline, baseline_sha = reconciled_baseline(server_dir)
    protected = protected_q2_spans(q2_rows, read_events(baseline / "grt_events.jsonl"))
    authorization = source_authorization
    if authorization.assignment_policy:
        authorization.assignment_policy.paths = input_paths
    authorization.validate_paths(input_paths)
    members_by_record = {row["fasta_record_name"]: row for row in donor_members}
    donor_records = {r["fasta_record_name"]: sources[r["dataset_name"], r["contig_name"]] for r in donor_members}
    donor_lengths = {name: len(sequence) for name, sequence in donor_records.items()}
    screen_aligner = screen_aligner_for_partition(sum(donor_lengths.values()), minimap)
    fingerprint_payload = {
        "workflow": WORKFLOW,
        "engine_version": ENGINE_VERSION,
        "stage": "step3",
        "source_authorization": authorization.fingerprint,
        **({"assignment_policy": authorization.assignment_policy.binding, "assignment_proof_inputs": authorization.assignment_policy.input_identity} if authorization.assignment_policy else {}),
        **({"reference_locality": locality} if (locality := locality_identity(authorization.assignment_policy)) else {}),
        "engine_sha256": STEP3_PROTOCOL_SHA256,
        "telomere_fallback": fallback.SCHEMA,
        "baseline_sha256": baseline_sha,
        "q_version": "q2",
        **({'suppression_sha256':authorization.mask_sha256} if authorization.assignment_policy else {}),
        "q2_sha256": q2_sha256,
        "reads_assay_sha256": json_hash(reads_assay) if reads_assay is not None else None,
        **({"reads_sources": reads_sources_fingerprint(server_dir)} if reads_assay is None and has_raw_reads(server_dir) else {}),
        "q_segments_sha256": json_hash(q2_rows),
        "tel_donor_set_id": donor_set["donor_set_id"],
        "tel_donor_sha256": donor_set["fasta_sha256"],
        "rules": rules,
        "tools": {
            name: command_identity(identity)
            for name, identity in {**tools, "minimap2": minimap}.items()
        },
        "parameters": {
            "end_search_window": END_SEARCH_WINDOW,
            "interrupted_window": INTERRUPTED_WINDOW, "max_screen_diagonal": MAX_SCREEN_DIAGONAL,
            "anchor_proof": "terminal_unique_anchor_v2",
            "inward_anchor_limit": INWARD_ANCHOR_LIMIT,
            "near_cut_min_identity": 0.95,
            "internal_tip_window": INTERNAL_TIP_WINDOW,
            "alignment_query_window": ALIGNMENT_QUERY_WINDOW,
            "max_extract_length": MAX_EXTRACT_LENGTH,
            "overlap_anchor_max_bp": OVERLAP_ANCHOR_MAX_BP,
            "max_terminal_displacement": MAX_TERMINAL_DISPLACEMENT,
            "max_verified_terminal_displacement": MAX_VERIFIED_TERMINAL_DISPLACEMENT,
            "tip_trim_slop": TIP_TRIM_SLOP,
            "candidate_min_alignment": CANDIDATE_MIN_ALIGNMENT,
            "candidate_min_identity": CANDIDATE_MIN_IDENTITY,
            "mummer": mummer_parameters(threads),
            "minimap": {
                "preset": MINIMAP_PRESET,
                "min_identity": MINIMAP_MIN_IDENTITY,
                "min_overlap": MINIMAP_MIN_OVERLAP,
                "min_mapq": MINIMAP_MIN_MAPQ,
            },
        },
        **(
            {
                "screen_aligner_v2": {
                    "aligner": "minimap2",
                    "min_bp": effective_mm2_screen_min_bp(),
                }
            }
            if screen_aligner == "minimap2"
            else {}
        ),
    }
    fingerprint = json_hash(fingerprint_payload)

    def publish_lgz_only():
        # Legacy layouts lack the joint job catalog. Named jobs resolve both families downstream.
        layout = WorkspaceLayout.detect(server_dir)
        if (not layout.result_prefix and not layout.path(".runtime/telomere/config.json").exists()
                and not layout.path(".runtime/telomere/current.json").exists()):
            fallback.publish_telomere_fallbacks(layout, dict(batch_id=fingerprint[:32], tools={}), {})

    cached = checkpoint_result(server_dir, "step3", fingerprint)
    if cached is not None:
        if authorization.assignment_policy:
            authorization.assignment_policy.verify_cached_evidence("step3")
        print(f"LGZ step3 cache hit: {fingerprint}")
        _prepare_backbone_publication(server_dir, baseline)
        publish_lgz_only()
        return cached, True
    invalidate_step3(server_dir)
    artifact_relpath = "grt/evidence/step3"
    artifact_dir = workspace_join(server_dir, artifact_relpath)
    artifact_dir.parent.mkdir(parents=True, exist_ok=True)
    temporary = Path(tempfile.mkdtemp(prefix=".step3.", dir=artifact_dir.parent))
    q3_temporary = workspace_join(server_dir, f"grt/q/.q3.fa.tmp.{os.getpid()}")
    terminal_rows: list[dict[str, object]] = []
    candidates: list[dict[str, object]] = []
    evidence_rows: list[dict[str, object]] = []
    try:
        if authorization.assignment_policy and authorization.assignment_policy.locality_active:
            # Dtel/Step3 stays on the global telomere donor set; it re-persists
            # the same frozen locality used for its interval-local authority.
            (temporary / "reference_locality.json").write_bytes(authorization.assignment_policy.locality().payload)
        missing = []
        for chromosome in chromosome_order:
            for terminal in ("5prime", "3prime"):
                signal = terminal_signal(input_records[chromosome], terminal, rules)
                object_id = stable_id(
                    "missing-telomere",
                    ["q2", chromosome, terminal, q2_sha256],
                    22,
                )
                row: dict[str, object] = {
                    "chr": chromosome,
                    "terminal": terminal,
                    "object_id": object_id,
                    "q2_start": signal["window_start"],
                    "q2_end": signal["window_end"],
                    "initial_status": "present" if signal["present"] else "missing_telomere",
                    "final_status": "already_present" if signal["present"] else "pending",
                    "matched_rule_ids": signal["matched_rule_ids"],
                    "candidate_count": 0,
                    "accepted_event_id": "",
                    "reason": "telomere_signal_already_present" if signal["present"] else "",
                }
                terminal_rows.append(row)
                if not signal["present"]:
                    row["internal_telomere"] = internal_telomere_tail(
                        input_records[chromosome], terminal, rules, object_id,
                        protected=protected.get(chromosome, ()), reads_assay=reads_assay,
                    )
                if signal["present"] or not donor_members:
                    if not signal["present"]:
                        row["reason"] = "empty_telomere_donor_set"
                    print(f"LGZ Step3 {chromosome}:{terminal}: skipped ({row['reason']})", flush=True)
                    continue
                missing.append(row)

        def search(row):
            chromosome = row["chr"]
            return cached_terminal_mummer(server_dir, chromosome, row["terminal"], q2_sha256,
                                          input_records[chromosome], donor_set, members_by_record,
                                          donor_lengths, tools, threads)

        if screen_aligner == "minimap2":
            terminal_iter = terminal_screen_searches(
                server_dir,
                missing,
                input_records,
                q2_sha256,
                donor_set,
                donor_members,
                members_by_record,
                donor_lengths,
                tools,
                minimap,
                threads,
            )
        else:
            terminal_iter = terminal_searches(missing, search, donor_lengths, threads)

        for row, (cache_dir, cache_hit, identity) in terminal_iter:
            chromosome, terminal, object_id = row["chr"], row["terminal"], row["object_id"]
            print(
                f"LGZ Step3 {'minimap2 screen' if screen_aligner == 'minimap2' else 'MUMmer'} {chromosome}:{terminal}: "
                f"{'cache hit' if cache_hit else 'computed'}"
            )
            destination = temporary / "mummer" / "by_terminal" / str(identity["terminal_key"])
            destination.parent.mkdir(parents=True, exist_ok=True)
            copytree_hardlink(cache_dir, destination)
            cache_hashes = read_cache_output_hashes(cache_dir)
            query_relpath = (
                f"{artifact_relpath}/mummer/by_terminal/{identity['terminal_key']}/query.fa"
            )
            coords_relpath = (
                f"{artifact_relpath}/mummer/by_terminal/{identity['terminal_key']}/result.coords"
            )
            task_evidence_id = stable_id(
                "ev-step3-task", [chromosome, terminal, fingerprint], 22
            )
            row["task_evidence_id"] = task_evidence_id
            nucmer_command_text = (cache_dir / "nucmer.command.txt").read_text(encoding="utf-8")
            if nucmer_command_text.startswith("skipped:"):
                row["screen_aligner"] = "minimap2"
                row["nucmer_threads"] = None
                mm2_command_path = cache_dir / "minimap2.command.txt"
                if mm2_command_path.is_file():
                    mm2_tokens = shlex.split(mm2_command_path.read_text(encoding="utf-8"))
                    row["screen_threads"] = (
                        int(mm2_tokens[mm2_tokens.index("-t") + 1])
                        if "-t" in mm2_tokens
                        else execution_threads(threads)
                    )
                else:
                    row["screen_threads"] = execution_threads(threads)
            else:
                row["screen_aligner"] = "nucmer"
                command = shlex.split(nucmer_command_text)
                # A reused leaf may have been created by the older multi-thread command.
                row["nucmer_threads"] = int(command[command.index("-t") + 1])
                row["screen_threads"] = row["nucmer_threads"]
            alignments = parse_mummer_coords(
                destination / "result.coords",
                "step3",
                str(identity["query_name"]),
                int(identity["query_length"]),
                members_by_record,
                donor_lengths,
            )
            terminal_candidates = extract_terminal_candidates(
                chromosome, terminal, object_id, alignments, members_by_record, donor_records, rules, lazy=True, authorization=authorization,
            )
            row["candidate_count"] = len(terminal_candidates)
            row["mummer_query_relpath"] = query_relpath
            row["mummer_query_sha256"] = cached_or_sha256(
                destination / "query.fa", cache_hashes, "query.fa"
            )
            row["mummer_coords_relpath"] = coords_relpath
            row["mummer_coords_sha256"] = cached_or_sha256(
                destination / "result.coords", cache_hashes, "result.coords"
            )
            row["query_offset0"] = int(identity["query_offset0"])
            for candidate in terminal_candidates:
                candidate["screen_aligner"] = row["screen_aligner"]
                candidate["nucmer_threads"] = row["nucmer_threads"]
                candidate["screen_threads"] = row["screen_threads"]
                candidate["mummer_query_relpath"] = query_relpath
                candidate["mummer_query_sha256"] = row["mummer_query_sha256"]
                candidate["mummer_coords_relpath"] = coords_relpath
                candidate["mummer_coords_sha256"] = row["mummer_coords_sha256"]
                candidate["mummer_target_start"] = int(identity["query_offset0"]) + int(
                    candidate["mummer_query_start"]
                )
                candidate["mummer_target_end"] = int(identity["query_offset0"]) + int(
                    candidate["mummer_query_end"]
                )
                candidate["mummer_evidence_id"] = stable_id(
                    "ev-step3-mummer", candidate["candidate_id"], 22
                )
            if authorization.assignment_policy:
                authorization.assignment_policy.annotate(terminal_candidates, "terminal_addition", preliminary=True)
            candidates.extend(terminal_candidates)

        aligned_items = list(
            terminal_candidate_alignments(
                server_dir, candidates, input_records, q2_sha256, minimap, threads,
            )
        )
        active_reads_assay = reads_assay
        if active_reads_assay is None:
            active_reads_assay = _auto_step3_reads_assay(
                server_dir, temporary, terminal_rows, aligned_items, input_records, minimap, threads
            )
            if active_reads_assay is not None:
                (temporary / "reads_assay.json").write_text(
                    canonical_json(active_reads_assay) + "\n", encoding="utf-8", newline=""
                )
                for row in terminal_rows:
                    if row["initial_status"] != "present":
                        row["internal_telomere"] = internal_telomere_tail(
                            input_records[str(row["chr"])], str(row["terminal"]), rules, str(row["object_id"]),
                            protected=protected.get(str(row["chr"]), ()), reads_assay=active_reads_assay,
                        )
        elif active_reads_assay is not None:
            (temporary / "reads_assay.json").write_text(
                canonical_json(active_reads_assay) + "\n", encoding="utf-8", newline=""
            )

        for candidate, cache_dir, cache_hit, paf_rows, candidate_key in aligned_items:
            print(
                f"LGZ Step3 minimap2 {candidate['candidate_id']}: "
                f"{'cache hit' if cache_hit else 'computed'}"
            )
            destination = temporary / "minimap" / "by_candidate" / candidate_key
            destination.parent.mkdir(parents=True, exist_ok=True)
            copytree_hardlink(cache_dir, destination)
            cache_hashes = read_cache_output_hashes(cache_dir)
            candidate["minimap_query_relpath"] = (
                f"{artifact_relpath}/minimap/by_candidate/{candidate_key}/query.fa"
            )
            candidate["minimap_target_relpath"] = (
                f"{artifact_relpath}/minimap/by_candidate/{candidate_key}/target.fa"
            )
            candidate["minimap_paf_relpath"] = (
                f"{artifact_relpath}/minimap/by_candidate/{candidate_key}/result.paf"
            )
            candidate["minimap_query_sha256"] = cached_or_sha256(
                destination / "query.fa", cache_hashes, "query.fa"
            )
            candidate["minimap_target_sha256"] = cached_or_sha256(
                destination / "target.fa", cache_hashes, "target.fa"
            )
            candidate["minimap_paf_sha256"] = cached_or_sha256(
                destination / "result.paf", cache_hashes, "result.paf"
            )
            candidate["minimap_evidence_id"] = stable_id(
                "ev-step3-minimap", candidate["candidate_id"], 22
            )
            member = next(
                row for row in donor_members if row["member_id"] == candidate["member_id"]
            )
            validate_candidate_alignment(
                candidate,
                paf_rows,
                member,
                donor_lengths[str(candidate["ref_record"])],
                len(input_records[str(candidate["chr"])]),
                q2_sequence=input_records[str(candidate["chr"])], rules=rules,
                reads_assay=active_reads_assay,
            )

        # Keep the original raw query/evidence identity. Competing cuts of the
        # same query are distinct trials, not independently consumed donors.
        by_query = [[c, *c.pop("_other_splices", [])] for c in candidates]
        trials = list(chain.from_iterable(by_query))
        if authorization.assignment_policy:
            authorization.assignment_policy.annotate(trials, "terminal_addition")
        guard = authorization.frame(input_paths, donor_set["donor_set_id"], "q2")
        arbitrate_terminal_candidates(
            chromosome_order, trials, q2_records=input_records, protected=protected, rules=rules,
            source_guard=guard,
        )
        candidates = []
        for group in by_query:
            chosen = min(group, key=lambda c: (c["outcome"] != "accepted", c["rank"]))
            chosen["splice_trials"] = [{k: t.get(k) for k in ("minimap_line", "q2_cut_after", "used_source_start",
                                         "used_source_end", "outcome", "reason")} for t in group]
            candidates.append(chosen)
        output_paths, output_records, placements = apply_telomere_candidates(
            chromosome_order,
            input_paths,
            input_records,
            candidates,
            assignments,
            sources,
        )
        authorization.validate_paths(output_paths)
        q3_sha256 = write_fasta_and_sha256(
            q3_temporary,
            [(chromosome, output_records[chromosome]) for chromosome in chromosome_order],
        )
        events, usage_rows, attempts = build_events_usage_attempts(
            run_id,
            chromosome_order,
            input_records,
            output_records,
            q2_sha256,
            q3_sha256,
            terminal_rows,
            candidates,
            placements,
            donor_set["donor_set_id"],
        )

        # The strict paths, decisions and Q3 bytes are now fixed. Never feed a
        # provisional trial back into strict arbitration or its evidence rows.
        pending = {r["object_id"]: r for r in terminal_rows
                   if r["initial_status"] == "missing_telomere" and r["final_status"] == "unresolved"}
        proposals = defaultdict(list)
        for c, _, _, hits, _ in aligned_items:
            oid, chrom, ref = c["object_id"], c["chr"], c["ref_record"]
            if oid in pending:
                proposals[oid].extend(_fallback_trials(
                    c, hits, members_by_record[ref], donor_lengths[ref], input_records[chrom], rules,
                    pending[oid], authorization.assignment_policy, protected.get(chrom, ())))
        sidecar = fallback.collect_telomere_fallbacks(
            pending, proposals, input_records, output_records, rules, q3_sha256, guard)
        (temporary / fallback.SIDECAR).write_text(canonical_json(sidecar) + "\n", encoding="utf-8")

        accepted_by_terminal = {
            (str(row["chr"]), str(row["terminal"])): row
            for row in candidates
            if row["outcome"] == "accepted"
        }
        def screen_provenance(item: dict[str, object]) -> tuple[str, str, str, dict[str, object]]:
            if item.get("screen_aligner") == "minimap2":
                mm2_params = minimap2_screen_parameters()
                mm2_params["minimap2"]["threads"] = int(item["screen_threads"])
                return (
                    "minimap2",
                    minimap["version"],
                    "minimap2-asm5-screen-v2",
                    {"screen_aligner": "minimap2", "screen_version": 2, **mm2_params},
                )
            return (
                "nucmer/delta-filter/show-coords",
                " | ".join(
                    tools[name]["version"]
                    for name in ("nucmer", "delta-filter", "show-coords")
                ),
                "nucmer-maxmatch-c1000-l100;delta-filter-r-l10000;show-coords-r-l",
                mummer_parameters(item["nucmer_threads"]),
            )

        for row in terminal_rows:
            if "task_evidence_id" not in row:
                continue  # No MUMmer search was performed for this end.
            if (str(row["chr"]), str(row["terminal"])) in accepted_by_terminal:
                status = "accepted"
            else:
                status = "rejected"
            screen_tool, screen_version, screen_preset, screen_params = screen_provenance(row)
            evidence_rows.append(
                common_evidence_row(
                    evidence_id=str(row["task_evidence_id"]),
                    evidence_type="mummer_terminal_search",
                    status=status,
                    q2_sha256=q2_sha256,
                    query_relpath=str(row["mummer_query_relpath"]),
                    query_sha256=str(row["mummer_query_sha256"]),
                    donor_set_id=donor_set["donor_set_id"],
                    target_relpath=donor_set["fasta_relpath"],
                    target_sha256=donor_set["fasta_sha256"],
                    target_chr=str(row["chr"]),
                    target_start=row["q2_start"],
                    target_end=row["q2_end"],
                    tool=screen_tool,
                    tool_version=screen_version,
                    preset=screen_preset,
                    parameters={
                        **screen_params,
                        "terminal": row["terminal"],
                        "query_offset0": row["query_offset0"],
                    },
                    raw_relpath=str(row["mummer_coords_relpath"]),
                    raw_sha256=str(row["mummer_coords_sha256"]),
                    coordinate_system="mummer_1_based_closed",
                )
            )
        for candidate in candidates:
            screen_tool, screen_version, screen_preset, screen_params = screen_provenance(candidate)
            evidence_rows.append(
                common_evidence_row(
                    evidence_id=str(candidate["mummer_evidence_id"]),
                    evidence_type="mummer_telomere_anchor",
                    status=evidence_status(str(candidate["outcome"])),
                    q2_sha256=q2_sha256,
                    query_relpath=str(candidate["mummer_query_relpath"]),
                    query_sha256=str(candidate["mummer_query_sha256"]),
                    donor_set_id=donor_set["donor_set_id"],
                    target_relpath=donor_set["fasta_relpath"],
                    target_sha256=donor_set["fasta_sha256"],
                    source_dataset=str(candidate["source_dataset"]),
                    source_contig=str(candidate["source_contig"]),
                    source_start=candidate["extract_source_start"],
                    source_end=candidate["extract_source_end"],
                    orientation=str(candidate["orientation"]),
                    target_chr=str(candidate["chr"]),
                    target_start=candidate["mummer_target_start"],
                    target_end=candidate["mummer_target_end"],
                    tool=screen_tool,
                    tool_version=screen_version,
                    preset=screen_preset,
                    parameters={
                        **screen_params,
                        "candidate_min_identity": CANDIDATE_MIN_IDENTITY,
                        "candidate_min_alignment": CANDIDATE_MIN_ALIGNMENT,
                        "mummer_line": candidate["mummer_line"],
                    },
                    raw_relpath=str(candidate["mummer_coords_relpath"]),
                    raw_sha256=str(candidate["mummer_coords_sha256"]),
                    coordinate_system="mummer_1_based_closed",
                )
            )
            if not candidate.get("minimap_evidence_id"):
                continue
            evidence_rows.append(
                common_evidence_row(
                    evidence_id=str(candidate["minimap_evidence_id"]),
                    evidence_type="minimap2_terminal_overlap_validation",
                    status=evidence_status(str(candidate["outcome"])),
                    q2_sha256=q2_sha256,
                    query_relpath=str(candidate["minimap_query_relpath"]),
                    query_sha256=str(candidate["minimap_query_sha256"]),
                    donor_set_id="",
                    target_relpath=str(candidate["minimap_target_relpath"]),
                    target_sha256=str(candidate["minimap_target_sha256"]),
                    source_dataset=str(candidate["source_dataset"]),
                    source_contig=str(candidate["source_contig"]),
                    source_start=candidate.get(
                        "used_source_start", candidate["extract_source_start"]
                    ),
                    source_end=candidate.get(
                        "used_source_end", candidate["extract_source_end"]
                    ),
                    orientation=str(candidate["orientation"]),
                    target_chr=str(candidate["chr"]),
                    target_start=candidate.get("target_start", candidate["mummer_target_start"]),
                    target_end=candidate.get("target_end", candidate["mummer_target_end"]),
                    tool="minimap2",
                    tool_version=minimap["version"],
                    preset=MINIMAP_PRESET,
                    parameters={
                        "secondary": False,
                        "cigar": True,
                        "min_identity": MINIMAP_MIN_IDENTITY,
                        "min_overlap": MINIMAP_MIN_OVERLAP,
                        "min_mapq": MINIMAP_MIN_MAPQ,
                        "max_terminal_displacement": MAX_TERMINAL_DISPLACEMENT,
                        "max_verified_terminal_displacement": MAX_VERIFIED_TERMINAL_DISPLACEMENT,
                        "q2_cut_after": candidate.get("q2_cut_after"),
                        "q2_displaced_bp": candidate.get("q2_displaced_bp"),
                        "splice_trials": candidate["splice_trials"],
                        "terminal_read_proof": candidate.get("terminal_read_proof"),
                        "alignment_failures": candidate.get("alignment_failures", []),
                    },
                    raw_relpath=str(candidate["minimap_paf_relpath"]),
                    raw_sha256=str(candidate["minimap_paf_sha256"]),
                    coordinate_system="paf_0_based_half_open",
                )
            )

        report_signals = []
        for chromosome in chromosome_order:
            for terminal in ("5prime", "3prime"):
                before = terminal_signal(input_records[chromosome], terminal, rules)
                after = terminal_signal(output_records[chromosome], terminal, rules)
                report_signals.append({"chr": chromosome, "terminal": terminal,
                                       "q2": before["report_signal_intervals"], "q3": after["report_signal_intervals"],
                                       "q3_profile": terminal_motif_profile(output_records[chromosome], terminal, rules)})
                accepted = accepted_by_terminal.get((chromosome, terminal))
                if accepted is not None and (before["present"] or not after["present"]):
                    fail(f"accepted telomere candidate did not restore {chromosome}:{terminal}")
                if accepted is None and before["present"] != after["present"]:
                    fail(f"unmodified terminal status drifted for {chromosome}:{terminal}")

        q_rows = q_rows_for_paths("q3", chromosome_order, output_paths)
        for candidate in candidates:
            candidate.pop("extract_sequence", None)
        write_tsv(
            temporary / "terminal_status.tsv",
            [*TERMINAL_FIELDS, "object_id", "candidate_failures_json", "internal_telomere_json"],
            [
                {
                    **{field: row.get(field, "") for field in TERMINAL_FIELDS},
                    "object_id": row["object_id"],
                    "candidate_failures_json": canonical_json(row.get("candidate_failures", [])),
                    "internal_telomere_json": canonical_json(row.get("internal_telomere")),
                    "matched_rule_ids_json": canonical_json(row["matched_rule_ids"]),
                }
                for row in terminal_rows
            ],
        )
        write_tsv(
            temporary / "candidates.tsv",
            CANDIDATE_FIELDS,
            [
                {
                    **{field: row.get(field, "") for field in CANDIDATE_FIELDS},
                    "alignment_failures_json": canonical_json(row.get("alignment_failures", [])),
                    "mummer_identity": (
                        f"{float(row['mummer_identity']):.9f}" if row.get("mummer_identity") is not None else ""
                    ),
                    "minimap_identity": (
                        f"{float(row['minimap_identity']):.9f}" if row.get("minimap_identity") is not None else ""
                    ),
                    "matched_rule_ids_json": canonical_json(row["matched_rule_ids"]),
                }
                for row in sorted(
                    candidates,
                    key=lambda value: (
                        chromosome_order.index(str(value["chr"])),
                        0 if value["terminal"] == "5prime" else 1,
                        int(value.get("rank", 999999)),
                        str(value["candidate_id"]),
                    ),
                )
            ],
        )
        write_tsv(temporary / "q_segments.tsv", Q_SEGMENT_FIELDS, q_rows)
        if authorization.assignment_policy:
            try:
                from lgz_core.donor_assignment_policy import audit_rows
            except ModuleNotFoundError:
                from .lgz_core.donor_assignment_policy import audit_rows
            atomic_write_json(temporary/'assignment_decisions.json', audit_rows(candidates))
        attach_authorizations(evidence_rows, candidates)
        write_tsv(temporary / "evidence.tsv", EVIDENCE_FIELDS, evidence_rows)
        write_tsv(temporary / "usage.tsv", USAGE_FIELDS, usage_rows)
        write_tsv(temporary / "gap_attempts.tsv", ATTEMPT_FIELDS, attempts)
        write_jsonl(temporary / "events.jsonl", events)
        result: dict[str, object] = {
            "workflow": WORKFLOW,
            "engine_version": ENGINE_VERSION,
            "stage": "step3",
            "input_fingerprint": fingerprint,
            "q_input_version": "q2",
            "q_input_sha256": q2_sha256,
            "q_output_version": "q3",
            "q_output_sha256": q3_sha256,
            "donor_set_id": donor_set["donor_set_id"],
            "target_sha256": donor_set["fasta_sha256"],
            "q_rows": q_rows,
            "evidence_rows": evidence_rows,
            "usage_rows": usage_rows,
            "events": events,
            "attempts": attempts,
            "terminal_rows": terminal_rows,
            # Diagnostic coordinates already measured by the terminal rules. Not used for ranking/admission.
            "report_signals": report_signals,
            "report_selected_paf_lines": {c["candidate_id"]: c["minimap_line"] for c in candidates if c.get("minimap_line")},
            "report_donor_signals": {c["candidate_id"]: c["report_outer_intervals"] for c in candidates},
        }
        result["baseline_sha256"] = baseline_sha
        write_result_manifest(temporary, result)
        commit_stage_directory(temporary, artifact_dir)
        os.replace(q3_temporary, workspace_join(server_dir, "grt/q/q3.fa"))
        output_relpaths = [
            path.relative_to(server_dir).as_posix()
            for path in artifact_dir.rglob("*")
            if path.is_file()
        ] + ["grt/q/q3.fa"]
        write_checkpoint(
            server_dir,
            "step3",
            fingerprint,
            fingerprint_payload,
            f"{artifact_relpath}/result.json",
            output_relpaths,
            precomputed_hashes={"grt/q/q3.fa": q3_sha256},
        )
        print(
            "LGZ step3 complete: "
            f"recovered={sum(row['outcome'] == 'accepted' for row in candidates)}, "
            f"unresolved={sum(row['final_status'] == 'unresolved' for row in terminal_rows)}"
        )
        _prepare_backbone_publication(server_dir, baseline)
        publish_lgz_only()
        return result, False
    except BaseException:
        q3_temporary.unlink(missing_ok=True)
        if temporary.exists():
            failed_root = workspace_join(server_dir, "grt/failed")
            failed_root.mkdir(parents=True, exist_ok=True)
            failed_dir = failed_root / f"step3-{os.getpid()}"
            if failed_dir.exists():
                shutil.rmtree(failed_dir)
            os.replace(temporary, failed_dir)
        raise


def event_is_path_producing(event: dict[str, object]) -> bool:
    return bool(event.get("final_path_segment_id")) and event.get("action") in {
        "fill",
        "patch",
        "refill",
        "extend_telomere",
    }


def segment_matches_event(
    segment: dict[str, object], event: dict[str, object]
) -> bool:
    source = event.get("source")
    if not isinstance(source, dict) or segment["segment_kind"] != "source":
        return False
    if not set(segment["evidence_ids"]).intersection(event.get("evidence_ids", [])):
        return False
    return (
        segment["dataset_name"] == source["dataset"]
        and segment["contig_name"] == source["contig"]
        and int(segment["source_start"]) == int(source["start"])
        and int(segment["source_end"]) == int(source["end"])
        and segment["orientation"] == source["orientation"]
        and segment["source_card_key"] == event["source_card_key"]
    )


def build_final_path(
    chromosome_order: list[str],
    q3_paths: dict[str, list[dict[str, object]]],
    q3_records: dict[str, str],
    events: list[dict[str, object]],
    q0_lineage=None,
) -> dict[str, object]:
    path_events = [
        event
        for event in events
        if event.get("status") == "accepted" and event_is_path_producing(event)
    ]
    event_by_segment_id: dict[str, dict[str, object]] = {}
    for event in path_events:
        segment_id = str(event["final_path_segment_id"])
        if segment_id in event_by_segment_id:
            fail(f"duplicate event Final Path segment ID: {segment_id}")
        event_by_segment_id[segment_id] = event
    matched_event_ids: set[str] = set()
    chromosomes: list[dict[str, object]] = []
    used_segment_ids: set[str] = set()
    for chromosome in chromosome_order:
        final_segments: list[dict[str, object]] = []
        for index, segment in enumerate(q3_paths[chromosome], start=1):
            if segment["segment_kind"] == "gap":
                segment_id = stable_id(
                    "final-gap",
                    [chromosome, index, segment["length"], segment["evidence_ids"]],
                    24,
                )
                final_segment = {
                    "segment_id": segment_id,
                    "kind": "gap",
                    "length": int(segment["length"]),
                    "orientation": None,
                    "event_id": None,
                    "source": None,
                    "evidence_ids": [],
                }
            else:
                matches = [
                    event
                    for event in path_events
                    if event["chr"] == chromosome and segment_matches_event(segment, event)
                ]
                if len(matches) > 1:
                    fail(
                        "one q3 source segment matches multiple accepted LGZ events: "
                        f"{chromosome}:{segment['dataset_name']}:{segment['contig_name']}"
                    )
                event = matches[0] if matches else None
                if event is not None:
                    segment_id = str(event["final_path_segment_id"])
                    kind = "telomere" if event["action"] == "extend_telomere" else "patch"
                    event_id: str | None = str(event["event_id"])
                    matched_event_ids.add(event_id)
                else:
                    if q0_lineage is not None:
                        if not q0_lineage.covers(chromosome, {
                            "dataset": segment["dataset_name"], "contig": segment["contig_name"],
                            "start": segment["source_start"], "end": segment["source_end"],
                            "orientation": segment["orientation"],
                        }, segment["evidence_ids"]):
                            fail("q3 source without accepted event lacks frozen q0 provenance: "
                                 f"{chromosome}:{segment['dataset_name']}:{segment['contig_name']}")
                    elif str(segment["source_card_key"]).endswith(
                        (":grt_promoted", ":cross_chr_grt_usage")
                    ):
                        fail(
                            "LGZ-derived q3 source segment lacks one exact accepted event: "
                            f"{chromosome}:{segment['dataset_name']}:{segment['contig_name']}"
                        )
                    segment_id = stable_id(
                        "final-source",
                        {
                            "chr": chromosome,
                            "index": index,
                            "dataset": segment["dataset_name"],
                            "contig": segment["contig_name"],
                            "start": segment["source_start"],
                            "end": segment["source_end"],
                            "orientation": segment["orientation"],
                            "evidence": segment["evidence_ids"],
                        },
                        24,
                    )
                    kind = "source"
                    event_id = None
                final_segment = {
                    "segment_id": segment_id,
                    "kind": kind,
                    "length": int(segment["length"]),
                    "orientation": segment["orientation"],
                    "event_id": event_id,
                    "source": {
                        "dataset": segment["dataset_name"],
                        "contig": segment["contig_name"],
                        "start": int(segment["source_start"]),
                        "end": int(segment["source_end"]),
                        "orientation": segment["orientation"],
                    },
                    "evidence_ids": list(segment["evidence_ids"]),
                }
            if segment_id in used_segment_ids:
                fail(f"duplicate generated Final Path segment ID: {segment_id}")
            used_segment_ids.add(segment_id)
            final_segments.append(final_segment)
        chromosomes.append(
            {
                "chr": chromosome,
                "q4_length": len(q3_records[chromosome]),
                "q4_sha256": sha256_ascii(q3_records[chromosome]),
                "segments": final_segments,
            }
        )
    expected_event_ids = {str(event["event_id"]) for event in path_events}
    if matched_event_ids != expected_event_ids:
        missing = sorted(expected_event_ids - matched_event_ids)
        fail(f"accepted path-producing events are absent from q3: {missing}")
    return {
        "workflow": WORKFLOW,
        "schema_version": FINAL_PATH_SCHEMA_VERSION,
        "q4_relpath": "grt/q/q3.fa",
        "chromosomes": chromosomes,
    }


def verify_final_path(
    final_path: dict[str, object],
    q3_records: dict[str, str],
    sources: dict[tuple[str, str], str],
) -> None:
    chromosomes = final_path.get("chromosomes")
    if not isinstance(chromosomes, list) or not chromosomes:
        fail("Final Path has no chromosomes")
    seen: set[str] = set()
    for chromosome in chromosomes:
        if not isinstance(chromosome, dict):
            fail("Final Path chromosome is not an object")
        name = str(chromosome.get("chr", ""))
        if name not in q3_records or name in seen:
            fail(f"Final Path has an invalid or duplicate chromosome: {name}")
        seen.add(name)
        rebuilt: list[str] = []
        segments = chromosome.get("segments")
        if not isinstance(segments, list) or not segments:
            fail(f"Final Path chromosome has no segments: {name}")
        for segment in segments:
            if segment["kind"] == "gap":
                rebuilt.append("N" * int(segment["length"]))
                continue
            source = segment.get("source")
            if not isinstance(source, dict):
                fail(f"Final Path source segment lacks source identity: {segment['segment_id']}")
            key = (str(source["dataset"]), str(source["contig"]))
            if key not in sources:
                fail(f"Final Path source is absent from immutable catalog: {key[0]}:{key[1]}")
            start = int(source["start"])
            end = int(source["end"])
            sequence = sources[key][start - 1 : end]
            if source["orientation"] == "-":
                sequence = reverse_complement(sequence)
            if len(sequence) != int(segment["length"]):
                fail(f"Final Path segment length mismatch: {segment['segment_id']}")
            rebuilt.append(sequence)
        rebuilt_sequence = "".join(rebuilt)
        expected_sequence = q3_records[name]
        expected_sha = sha256_ascii(expected_sequence)
        if (
            rebuilt_sequence != expected_sequence
            or int(chromosome.get("q4_length", -1)) != len(expected_sequence)
            or chromosome.get("q4_sha256") != expected_sha
        ):
            fail(f"Final Path does not exactly reconstruct q3 chromosome {name}")
    if seen != set(q3_records):
        fail("Final Path chromosome set differs from q3")


def apply_terminal_deltas(rows, superseded, *, usage=False):
    for row in rows:
        if usage:
            if row["event_id"] in superseded and row["status"] in ("accepted", "consumed"):
                row.update(status="superseded", final_path_segment_id="", reason="superseded_by_terminal_extension")
        elif row["evidence_id"] in superseded and row["status"] == "accepted":
            row["status"] = "superseded"
        yield row


def reconcile_terminal_supersession(
    q2_records: dict[str, str],
    q2_rows: list[dict[str, object]],
    q3_paths: dict[str, list[dict[str, object]]],
    events: list[dict[str, object]],
    evidence_rows: list[dict[str, object]],
    usage_rows: list[dict[str, object]],
) -> tuple[set, set]:
    removed_events, removed_evidence = set(), set()
    tel_events = {
        str(event["event_id"]): event
        for event in events
        if event["stage"] == "step3" and event["status"] == "accepted"
    }
    for event in events:
        replacing_id = event.get("superseded_by_event_id")
        if event.get("status") == "superseded" and replacing_id in tel_events:
            tel_events[str(replacing_id)].setdefault("superseded_event_ids", []).append(
                event["event_id"]
            )
    for event in events:
        if event.get("status") != "accepted" or not event_is_path_producing(event):
            continue
        if event.get("stage") == "step3":
            continue
        surviving = any(
            segment_matches_event(segment, event)
            for segment in q3_paths[str(event["chr"])]
        )
        if surviving:
            continue
        source = event.get("source")
        matching_q2_rows = [
            row
            for row in q2_rows
            if row["chr"] == event["chr"]
            and row["segment_kind"] == "source"
            and row["dataset_name"] == source["dataset"]
            and row["contig_name"] == source["contig"]
            and int(row["source_start"]) == int(source["start"])
            and int(row["source_end"]) == int(source["end"])
            and row["orientation"] == source["orientation"]
            and set(json.loads(str(row["evidence_ids_json"]))).intersection(
                event["evidence_ids"]
            )
        ]
        if len(matching_q2_rows) != 1:
            fail(
                "accepted event disappeared before q3 without one exact q2 segment: "
                + str(event["event_id"])
            )
        q2_row = matching_q2_rows[0]
        row_start = int(q2_row["q_start"])
        row_end = int(q2_row["q_end"])
        replacing: list[dict[str, object]] = []
        partial: list[str] = []
        for tel_event in tel_events.values():
            if tel_event["chr"] != event["chr"]:
                continue
            edit = tel_event["edit"]
            cut = int(edit["q2_cut_after"])
            if edit["terminal"] == "5prime":
                removed_start, removed_end = 1, cut
            else:
                removed_start, removed_end = cut + 1, len(q2_records[str(event["chr"])])
            if removed_start > removed_end:
                continue
            if removed_start <= row_start and row_end <= removed_end:
                replacing.append(tel_event)
            elif intervals_overlap(removed_start, removed_end, row_start, row_end):
                partial.append(str(tel_event["event_id"]))
        if partial:
            fail(
                f"telomere recovery partially removes accepted event {event['event_id']}: {partial}"
            )
        if len(replacing) != 1:
            fail(
                "accepted event absent from q3 is not fully superseded by one terminal event: "
                + str(event["event_id"])
            )
        replacement = replacing[0]
        event["status"] = "superseded"
        event["reason"] = f"superseded_by_terminal_extension:{replacement['event_id']}"
        event["superseded_by_event_id"] = replacement["event_id"]
        event["final_path_segment_id"] = ""
        replacement.setdefault("superseded_event_ids", []).append(event["event_id"])
        removed_events.add(event["event_id"])
        removed_evidence.update(event["evidence_ids"])
    # Direct callers may still supply mutable lists (including legacy Mode B).
    for _ in apply_terminal_deltas(evidence_rows, removed_evidence):
        pass
    for _ in apply_terminal_deltas(usage_rows, removed_events, usage=True):
        pass
    flatten_event_supersession(events)
    for tel_event in tel_events.values():
        if "superseded_event_ids" in tel_event:
            tel_event["superseded_event_ids"] = sorted(
                set(tel_event["superseded_event_ids"])
            )
    return removed_events, removed_evidence


def _linked_rows(rows, events, *, usage=False):
    field = "usage_id" if usage else "evidence_id"
    wanted = {v for e in events for v in e[field + "s"]}
    owners = {v: e["event_id"] for e in events for v in e["usage_ids"]} if usage else {}
    seen = set()
    for row in rows:
        key = row[field]
        if key in seen or (usage and owners.get(key) != row["event_id"]):
            fail(f"duplicate or mislinked {field}: {key}")
        seen.add(key)
        wanted.discard(key)
        yield row
    if wanted:
        fail(f"missing {field}: {min(wanted)}")


@contextmanager
def _promote_files(root, staged, metadata):
    # Invalidate the old commit marker first. Restore it last on any exception.
    checkpoint = workspace_join(root, "grt/checkpoints/finalize.json")
    destinations = [checkpoint, checkpoint.with_name("finalize.stamps.json"), metadata / "grt_stage_status.tsv"]
    files = sorted(staged.iterdir())
    destinations.extend(metadata / p.name for p in files)
    replaced = []
    try:
        for i, dst in enumerate(destinations):
            old = staged / f"old-{i}" if dst.exists() else None
            if old:
                try:
                    os.link(dst, old)
                except OSError:
                    shutil.copyfile(dst, old)
            replaced.append((old, dst))
        checkpoint.unlink(missing_ok=True)
        for path in files:
            os.replace(path, metadata / path.name)
        yield
    except BaseException:
        for old, dst in reversed(replaced):
            if old:
                os.replace(old, dst)
            else:
                dst.unlink(missing_ok=True)
        raise


def _prepare_backbone_publication(root, baseline):
    """The schema-6 caller has its own publisher which consumes public input tables.

    Reset its inputs only after successful computation, including on a cache hit.
    Ordinary Step3 instead reads the sealed files directly during publication.
    """
    metadata = workspace_join(root, "metadata")
    if read_single(metadata / "package.tsv")["schema_version"] != "6":
        return
    with tempfile.TemporaryDirectory(dir=metadata, prefix=".reconcile-") as scratch:
        staged = Path(scratch)
        for name in BASELINE_FILES:
            shutil.copyfile(baseline / name, staged / name)
        with _promote_files(root, staged, metadata):
            rows = iter_tsv(metadata / "grt_stage_status.tsv", STAGE_FIELDS)
            atomic_write_tsv(metadata / "grt_stage_status.tsv", STAGE_FIELDS,
                             (r for r in rows if r["stage"] not in ("step3", "finalize")))


def write_finalize_checkpoint(
    server_dir: Path,
    q3_sha256: str,
    final_path_sha256: str,
    events: list[dict[str, object]],
    q_rows: list[dict[str, object]],
    *, baseline_sha=None, registry_hashes=None,
) -> Path:
    fingerprint_payload = {
        "finalize_protocol": "sealed_reconciliation_v1",
        "baseline_sha256": baseline_sha,
        "registry_hashes": registry_hashes,
        "workflow": WORKFLOW,
        "engine_version": ENGINE_VERSION,
        "stage": "finalize",
        "q3_sha256": q3_sha256,
        "final_path_sha256": final_path_sha256,
        "events_sha256": json_hash(events),
        "q3_segments_sha256": json_hash(q_rows),
    }
    checkpoint = {
        "workflow": WORKFLOW,
        "engine_version": ENGINE_VERSION,
        "stage": "finalize",
        "status": "success",
        "input_fingerprint": json_hash(fingerprint_payload),
        "fingerprint_payload": fingerprint_payload,
        "output_hashes": {
            "grt/q/q3.fa": q3_sha256,
            "metadata/grt_final_path.json": final_path_sha256,
        },
    }
    path = workspace_join(server_dir, "grt/checkpoints/finalize.json")
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_json(path, checkpoint, pretty=True)
    write_stage_stamps(
        server_dir, "finalize", path, ["grt/q/q3.fa", "metadata/grt_final_path.json"], hasher=sha256_file
    )
    return path


def publish_metadata_and_finalize(
    server_dir: Path,
    result: dict[str, object],
    sources: dict[tuple[str, str], str],
    tools: dict[str, dict[str, str]],
    minimap: dict[str, str],
    *,
    q2_records: dict[str, str],
) -> dict[str, object]:
    metadata = workspace_join(server_dir, "metadata")
    q_rows: list[dict[str, object]] = [
        row
        for row in read_tsv(metadata / "grt_q_segments.tsv", Q_SEGMENT_FIELDS)
        if row["q_version"] != "q3"
    ]
    q_rows.extend(result["q_rows"])
    baseline, baseline_sha = reconciled_baseline(server_dir)
    if result.get("baseline_sha256") != baseline_sha:
        fail("Step3 and post-reconciliation baseline differ")
    events = read_events(baseline / "grt_events.jsonl")
    events.extend(deepcopy(result["events"]))
    if len({e["event_id"] for e in events}) != len(events):
        fail("duplicate event in terminal publication")
    attempts: list[dict[str, object]] = [
        row
        for row in read_tsv(metadata / "grt_gap_attempts.tsv", ATTEMPT_FIELDS)
        if row["stage"] != "step3"
    ]
    attempts.extend(result["attempts"])
    stage_rows: list[dict[str, object]] = [
        row
        for row in read_tsv(metadata / "grt_stage_status.tsv", STAGE_FIELDS)
        if row["stage"] not in {"step3", "finalize"}
    ]
    tool_rows = [
        row
        for row in read_tsv(metadata / "grt_tool_versions.tsv", TOOL_FIELDS)
        if row["tool"]
        not in {
            "grt_step3",
            "step3_nucmer",
            "step3_delta_filter",
            "step3_show_coords",
            "step3_minimap2",
        }
    ]
    tool_rows.extend(
        [
            {
                "tool": "grt_step3",
                "version": str(ENGINE_VERSION),
                "executable": ".prepare_lib/tools/lgz_step3.py",
            },
            {
                "tool": "step3_nucmer",
                "version": tools["nucmer"]["version"],
                "executable": tools["nucmer"]["resolved"],
            },
            {
                "tool": "step3_delta_filter",
                "version": tools["delta-filter"]["version"],
                "executable": tools["delta-filter"]["resolved"],
            },
            {
                "tool": "step3_show_coords",
                "version": tools["show-coords"]["version"],
                "executable": tools["show-coords"]["resolved"],
            },
            {
                "tool": "step3_minimap2",
                "version": minimap["version"],
                "executable": minimap["resolved"],
            },
        ]
    )
    q3_rows = [row for row in q_rows if row["q_version"] == "q3"]
    chromosome_order, q3_paths, q3_records = load_q_paths(
        server_dir, "q3", q3_rows, sources
    )
    q2_rows = [row for row in q_rows if row["q_version"] == "q2"]
    removed_events, removed_evidence = reconcile_terminal_supersession(
        q2_records, q2_rows, q3_paths, events, (), (),
    )
    evidence_rows = chain(apply_terminal_deltas(
        iter_tsv(baseline / "grt_evidence_registry.tsv", EVIDENCE_FIELDS), removed_evidence), result["evidence_rows"])
    usage_rows = chain(apply_terminal_deltas(
        iter_tsv(baseline / "grt_donor_usage.tsv", USAGE_FIELDS), removed_events, usage=True), result["usage_rows"])
    q0_lineage = None
    if read_single(workspace_join(server_dir, "metadata/package.tsv"))["schema_version"] in Q0_PACKAGE_SCHEMA_VERSIONS:
        try:
            from lgz_core.q0_lineage import Q0Lineage
        except ModuleNotFoundError:
            from .lgz_core.q0_lineage import Q0Lineage
        q0_lineage = Q0Lineage(q_rows)
    final_path = build_final_path(chromosome_order, q3_paths, q3_records, events, q0_lineage)

    with tempfile.TemporaryDirectory(dir=metadata, prefix=".finalize-") as scratch:
        staged = Path(scratch)
        atomic_write_tsv(staged / "grt_q_segments.tsv", Q_SEGMENT_FIELDS, q_rows)
        atomic_write_tsv(staged / "grt_evidence_registry.tsv", EVIDENCE_FIELDS, _linked_rows(evidence_rows, events))
        atomic_write_tsv(staged / "grt_donor_usage.tsv", USAGE_FIELDS, _linked_rows(usage_rows, events, usage=True))
        atomic_write_jsonl(staged / "grt_events.jsonl", events)
        atomic_write_tsv(staged / "grt_gap_attempts.tsv", ATTEMPT_FIELDS, attempts)
        atomic_write_tsv(staged / "grt_tool_versions.tsv", TOOL_FIELDS, tool_rows)
        atomic_write_json(staged / "grt_final_path.json", final_path, pretty=True)
        q3_sha256 = result["q_output_sha256"]
        hashes = {name: sha256_file(staged / name) for name in BASELINE_FILES}
        with _promote_files(server_dir, staged, metadata):
            final = metadata / "grt_final_path.json"
            if strict_verify():
                verify_final_path(json.loads(final.read_bytes()), q3_records, sources)
                if sha256_file(workspace_join(server_dir, "grt/q/q3.fa")) != q3_sha256:
                    fail("published Q3 FASTA differs from the completed Step3 result")
            final_sha = sha256_file(final)
            finalize_checkpoint = write_finalize_checkpoint(
                server_dir,
                q3_sha256,
                final_sha,
                events,
                q3_rows, baseline_sha=baseline_sha, registry_hashes=hashes,
            )
            stage_rows.append(stage_status_row(server_dir, result))
            stage_rows.append(
                {
                    "stage": "finalize",
                    "q_input_version": "q3",
                    "q_input_sha256": q3_sha256,
                    "q_output_version": "q3",
                    "q_output_sha256": q3_sha256,
                    "donor_set_id": "",
                    "status": "success",
                    "checkpoint_relpath": "grt/checkpoints/finalize.json",
                    "checkpoint_sha256": sha256_file(finalize_checkpoint),
                }
            )
            atomic_write_tsv(metadata / "grt_stage_status.tsv", STAGE_FIELDS, stage_rows)
    return final_path


def published_q2_input(server_dir, donor_set_id, authorization, q2_rows):
    """Consume only the published Q2 sequence and segment rows, not Step2 candidate diagnostics."""
    row = published_stage_row(server_dir, "step2", donor_set_id)
    checkpoint = json.loads(workspace_join(server_dir, row["checkpoint_relpath"]).read_bytes())
    if (checkpoint["stage"] != "step2" or checkpoint["status"] != "success" or
            checkpoint["fingerprint_payload"]["source_authorization"] != authorization.fingerprint):
        fail("Step2 is not complete for this frozen source authorization")
    if (
        authorization.assignment_policy
        and checkpoint["fingerprint_payload"].get("assignment_policy")
        != authorization.assignment_policy.binding
    ):
        fail("Step2 assignment authority differs from prepare")
    if (checkpoint["fingerprint_payload"].get("refill_storage") != "indexed_alternatives_v1" or
            not current_decision_policy('step2', checkpoint['fingerprint_payload'])):
        fail("obsolete Step2 decision policy; rerun Step2")
    hashes = checkpoint["output_hashes"]
    stamps = checkpoint.get("output_stamps") or read_stage_stamps(
        server_dir, "step2", checkpoint_sha256=row["checkpoint_sha256"], hasher=sha256_file
    )
    q2 = "grt/q/q2.fa"
    q2_sha = row["q_output_sha256"]
    q2_path = workspace_join(server_dir, q2)
    q2_stamp = stamps.get(q2)
    if hashes.get(q2) != q2_sha or not q2_path.is_file():
        fail("published Q2 FASTA differs from the completed Step2 result")
    if trust_upstream():
        if q2_stamp is not None and not stat_stamp_matches(q2_path, q2_stamp):
            if sha256_file(q2_path) != q2_sha:
                fail("published Q2 FASTA differs from the completed Step2 result")
    elif not verify_sealed_file(q2_path, q2_sha, stamp=q2_stamp, check_header=True, hasher=sha256_file):
        fail("published Q2 FASTA differs from the completed Step2 result")
    logical = "grt/evidence/step2/q_segments.tsv"
    segments = workspace_join(server_dir, logical)
    expected = hashes.get(logical, hashes.get(segments.relative_to(server_dir).as_posix()))
    if sha256_file(segments) != expected or read_tsv(segments, Q_SEGMENT_FIELDS) != q2_rows:
        fail("published Q2 segment registry differs from the completed Step2 result")
    if authorization.assignment_policy:
        authorization.mask_sha256 = load_published_suppression(server_dir, donor_set_id, authorization,
                                                             through="step2")
    return q2_sha


def execute(args: argparse.Namespace) -> None:
    server_dir = args.server_dir.resolve()
    package = read_single(workspace_join(server_dir, "metadata/package.tsv"))
    if (
        package.get("workflow") != WORKFLOW
        or package.get("schema_version") != CURRENT_PACKAGE_SCHEMA_VERSION
        or package.get("grt_precompute_enabled") != "true"
        or package.get("recipe_locked") != "true"
    ):
        fail("unsupported package workflow/schema; Step3 has no legacy fallback")
    recipe = read_single(
        workspace_join(server_dir, "metadata/grt_recipe.tsv"),
        [
            "recipe_id",
            "primary_dataset",
            "support_datasets_json",
            "reads_qc_enabled",
            "donor_set_id",
            "tel_donor_set_id",
            "q0_relpath",
            "final_q_relpath",
        ],
    )
    sources = source_catalog(server_dir)
    q_rows = read_tsv(workspace_join(server_dir, "metadata/grt_q_segments.tsv"), Q_SEGMENT_FIELDS)
    frozen = published_repair_freeze(
        server_dir, published_stage_row(server_dir, "donor_freeze", recipe["donor_set_id"]), recipe,
        [r for r in q_rows if r["q_version"] == "q0"], sources, execution_threads(args.threads), telomere=True,
    )
    authorization = SourceAuthorization.load(server_dir, sources, frozen=frozen)
    authorization.assignment_policy = load_assignment_policy(server_dir, frozen, "step3", sources)
    donor_set, donor_members = load_telomere_donors(server_dir, recipe)
    assignments = assignment_map(server_dir)
    q2_rows = [r for r in q_rows if r["q_version"] == "q2"]
    q2_sha256 = published_q2_input(server_dir, recipe["donor_set_id"], authorization, q2_rows)
    chromosome_order, q2_paths, q2_records = load_q_paths(
        server_dir, "q2", q2_rows, sources
    )
    rules = load_locked_telomere_rules(server_dir)
    tools = {
        "nucmer": executable_identity(args.nucmer),
        "delta-filter": executable_identity(args.delta_filter),
        "show-coords": executable_identity(args.show_coords),
    }
    minimap = {**executable_identity(args.minimap2), **project_policy(server_dir)}
    run_id = stable_id(
        "grt-run",
        {
            "recipe_id": recipe["recipe_id"],
            "tel_donor_set_id": donor_set["donor_set_id"],
            "q2_sha256": q2_sha256,
            "engine_version": ENGINE_VERSION,
            "tools": {
                name: command_identity(identity)
                for name, identity in {**tools, "minimap2": minimap}.items()
            },
        },
        24,
    )
    result, _cached = run_step3(
        server_dir,
        run_id,
        chromosome_order,
        q2_paths,
        q2_records,
        q2_rows,
        donor_set,
        donor_members,
        assignments,
        sources,
        rules,
        tools,
        minimap,
        args.threads,
        source_authorization=authorization,
        q2_sha256=q2_sha256,
    )
    final_path = publish_metadata_and_finalize(
        server_dir, result, sources, tools, minimap, q2_records=q2_records
    )
    print(
        f"LGZ q3 finalized: run={run_id}, Dtel={donor_set['donor_set_id']}, "
        f"chromosomes={len(final_path['chromosomes'])}, "
        f"q3_sha256={result['q_output_sha256']}"
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--server-dir", required=True, type=Path)
    parser.add_argument("--nucmer", default="nucmer")
    parser.add_argument("--delta-filter", dest="delta_filter", default="delta-filter")
    parser.add_argument("--show-coords", dest="show_coords", default="show-coords")
    parser.add_argument("--minimap2", default="minimap2")
    parser.add_argument("--threads", type=int, default=10)
    args = parser.parse_args()
    if args.threads < 1:
        fail("threads must be a positive integer")
    execute(args)


if __name__ == "__main__":
    main()
