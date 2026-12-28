"""LGZ Step2 classification, correction, refill and Q2 publication."""

from __future__ import annotations

from heapq import heappop, heappush
from itertools import chain, groupby

try:
    from workspace_layout import workspace_join
except ModuleNotFoundError:
    from ..workspace_layout import workspace_join

try:
    from run_resources import execution_threads
except ModuleNotFoundError:
    from ..run_resources import execution_threads


from .repair_common import *
from .source_store import IndexedSourceCatalog, LazyDonorRecords
from .source_intervals import SourceAuthorization, attach_authorizations, retained_context
from .structural_support import OverlapSupport, ReferenceSupport, POLICY as SOURCE_SUPPORT_POLICY
from .refill_batch import RefillBatchAlignment, rebind_runner
from .stage_cache import materialize_chromosome_alignment, plan_chromosome_alignment
from .donor_assignment_policy import LOCALITY_NAME
from .stage_io import (
    cached_or_sha256,
    copytree_hardlink,
    locality_identity,
    read_cache_output_hashes,
)
from .repair_mummer import (
    build_donor_scope, collect_mummer, mummer_evidence, mummer_screen_provenance,
    lgz_mummer_parameters, step12_screen_aligner_fingerprint,
)
from .repair_runtime import (
    execution_context,
    publish_repair_metadata,
)
from .repair_structural import (
    apply_corrections, late_dovetails,
    build_correction_candidates, build_structural_pool, fenced_edge_rows, fence_resolution_partitions,
    correction_usage_rows,
    promote_direct_source_overlap_merges,
)
from .lgz_reads_assist import (
    ANCHOR as READS_ANCHOR,
    MAX_PANEL_BP,
    SCHEMA as READS_ASSAY_SCHEMA,
    WINDOW as READS_ASSAY_WINDOW,
    has_raw_reads,
    reads_sources_fingerprint,
    run_lgz_reads_assay,
)


def _splice_probe(row, gap, working_records, donor_records):
    seq = working_records[gap["chr"]]
    left = max(0, gap["start0"] - row["trim_left"])
    right = min(len(seq), gap["end0"] + row["trim_right"])
    arm_l = seq[max(0, left - READS_ASSAY_WINDOW):left]
    arm_r = seq[right:right + READS_ASSAY_WINDOW]
    if min(len(arm_l), len(arm_r)) < READS_ANCHOR:
        return None
    if row.get("_fill_slice"):
        target, start, end, strand = row["_fill_slice"]
        fill = donor_records[target][start:end]
        if strand == "-":
            fill = reverse_complement(fill)
    else:
        fill = row.get("fill_sequence", "")
    if not fill:
        return None
    return dict(probe_id=row["candidate_id"], sequence=arm_l + fill + arm_r,
                left_seam=len(arm_l), right_seam=len(arm_l) + len(fill))


def _assay_refill_demand(server_dir, temporary, spool, objects, flanks, records, donor_records,
                          minimap, threads, bundle, cache):
    """One panel per round. Rebind previously measured (including negative) results
    only to the same Q1 locus and identical physical targets, not round-specific IDs.
    """
    gap_panel, probes = [], []
    budget = MAX_PANEL_BP
    requested = {}

    def locus(obj):
        gap = objects[obj]
        origin = gap.get("origin", {})
        return (gap["chr"], origin.get("object_id", gap["start0"]), tuple(origin.get("coalesced_object_ids", ())))

    for obj, flank in flanks.items():
        key = ("flank_trims", locus(obj), sha256_ascii(flank["L"]), sha256_ascii(flank["R"]))
        cost = len(flank["L"]) + len(flank["R"])
        if key not in cache:
            if cost > budget or len(gap_panel) >= 240:
                continue
            budget -= cost
            gap_panel.append(flank)
        requested["flank_trims", obj] = key
    # Do not transfer one candidate's result to a second, duplicate target
    # in the same panel. Match repeated physical targets in encounter order.
    occurrences = defaultdict(int)
    for row in chain(spool.same_axis_pending, spool.conditional_splices):
        obj = row["object_id"]
        probe = _splice_probe(row, objects[obj], records, donor_records)
        if not probe:
            continue
        key = ("splice_support", locus(obj), row["member_id"], row["source_start"], row["source_end"],
               row["orientation"], row["trim_left"], row["trim_right"],
               probe["left_seam"], probe["right_seam"], sha256_ascii(probe["sequence"]))
        occurrences[key] += 1
        key = (*key, occurrences[key])
        if key not in cache:
            cost = min(len(probe["sequence"]), 4 * READS_ASSAY_WINDOW)
            if cost > budget or len(probes) >= 100:
                continue
            probes.append(probe)
            budget -= cost
        requested["splice_support", probe["probe_id"]] = key
    if gap_panel or probes:
        try:
            assay = run_lgz_reads_assay(
                server_dir, gap_flanks=gap_panel, splice_probes=probes,
                threads=max(1, execution_threads(threads)), work_dir=temporary / "reads_assist",
                minimap2_bin=minimap["resolved"] if isinstance(minimap, dict) else str(minimap),
            )
        except Exception as exc:
            print(f"LGZ step2 reads_assist skipped ({exc})", flush=True)
        else:
            if assay.get("schema") == READS_ASSAY_SCHEMA and assay.get("reads_present") is True:
                bundle["reads_present"] = True
                for (kind, identifier), key in requested.items():
                    if key not in cache:
                        cache[key] = assay.get(kind, {}).get(identifier)
                print(f"LGZ step2 reads_assist: gaps={len(gap_panel)}, probes={len(probes)}", flush=True)
    for (kind, identifier), key in requested.items():
        if cache.get(key) is not None:
            bundle[kind][identifier] = cache[key]
    bundle["reads_flank_trims"] = assay_trims(bundle)


def _promote_same_axis(spool, policy, assay, attempts):
    if not spool.same_axis_pending or not policy or not assay or not assay.get("splice_support"):
        return
    previous = getattr(policy, "reads_assay", None)
    policy.reads_assay = assay
    try:
        for row in spool.same_axis_pending:
            if row["candidate_id"] not in assay["splice_support"]:
                continue
            row.update(outcome="candidate", reason="passed_refill_flank_pair")
            policy.annotate([row], "addition")
            if row.get("outcome") == "candidate":
                spool.promote(row)
                attempts[row.get('flank_width', PATCH_FLANK)][row['object_id']]['status'] = 'eligible'
    finally:
        policy.reads_assay = previous


def _remove_pair_blocks(table, blocks):
    """Discard superseded pair records, not single-hit rejections or other gaps.

    Each block is a complete compact PairIndex (or plain TSV) segment. Move the
    remaining bytes forward in bounded chunks before appending replacement blocks.
    """
    with table.open("r+b") as stream:
        end = stream.seek(0, 2)
        src = dst = blocks[0][0]
        for start, stop, count, _ in [*blocks, (end, end, 0, None)]:
            while src < start:
                stream.seek(src)
                data = stream.read(min(1 << 20, start - src))
                if not data:
                    raise OSError("truncated refill rejection table")
                stream.seek(dst)
                stream.write(data)
                dst += len(data)
                src += len(data)
            src = stop
            table.count -= count
        stream.truncate(dst)


MIN_ISOLATED_MICRO_FRAGMENT_BP = 1000
ISOLATED_MICRO_FRAGMENT_PRUNE_POLICY = "isolated_micro_fragment_prune_v1"


def _is_protected_micro_fragment(segment: dict[str, object]) -> bool:
    return bool(
        segment.get("locked")
        or segment.get("protected_anchor")
        or segment.get("centromere")
        or segment.get("telomere")
    )


def replay_micro_fragment_prune_records(
    input_records: dict[str, str],
    events: list[dict[str, object]],
) -> dict[str, str]:
    event_by_chr = {str(event["chr"]): event for event in events}
    output: dict[str, str] = {}
    for chromosome, sequence in input_records.items():
        event = event_by_chr.get(chromosome)
        if event is None or event["status"] != "accepted":
            output[chromosome] = sequence
            continue
        kept = event["edit"]["kept_intervals"]
        output[chromosome] = ("N" * int(event["edit"]["connector_length"])).join(
            sequence[int(interval[0]) - 1 : int(interval[1])] for interval in kept
        )
    return output


def prune_isolated_micro_fragments(
    run_id: str,
    chromosome_order: list[str],
    input_paths: dict[str, list[dict[str, object]]],
    input_records: dict[str, str],
    q_input_sha256: str,
    sources: dict[tuple[str, str], str],
    *,
    pass_name: str,
    stage: str = "step2",
    q_input_version: str = "q1",
    q_output_version: str = "q2",
    min_fragment_bp: int = MIN_ISOLATED_MICRO_FRAGMENT_BP,
    protected_intervals=None,
) -> tuple[dict[str, list[dict[str, object]]], dict[str, str], list[dict[str, object]]]:
    """Remove strictly interior <1 kb non-gap segments flanked by gaps on both sides.

    Coalesces each collapsed ``gap + (<1 kb seq) + gap`` span (including
    consecutive isolated micro-fragments) into a single canonical 100-N gap
    segment while preserving ``origin_object_ids`` and untouched gaps elsewhere.
    """
    output_paths: dict[str, list[dict[str, object]]] = {}
    output_records: dict[str, str] = {}
    prototypes: list[dict[str, object]] = []
    for chromosome in chromosome_order:
        path = input_paths[chromosome]
        sequence = input_records[chromosome]
        protected = (protected_intervals or {}).get(chromosome, ())
        spans: list[tuple[int, int]] = []
        cursor = 0
        for segment in path:
            length = int(segment["length"])
            spans.append((cursor, cursor + length))
            cursor += length
        if cursor != len(sequence):
            fail(f"Step2 micro-fragment prune path length disagrees with sequence for {chromosome}")

        pruned_set = {
            index
            for index in range(1, len(path) - 1)
            if path[index]["segment_kind"] != "gap"
            and int(path[index]["length"]) < min_fragment_bp
            and path[index - 1]["segment_kind"] == "gap"
            and path[index + 1]["segment_kind"] == "gap"
            and not _is_protected_micro_fragment(path[index])
            and not any(lo < spans[index][1] and spans[index][0] < hi for lo, hi in protected)
        }
        while pruned_set:
            retained_seq = [
                index
                for index, segment in enumerate(path)
                if segment["segment_kind"] != "gap" and index not in pruned_set
            ]
            if len(retained_seq) < 2:
                pruned_set.clear()
                break
            first_seq, last_seq = retained_seq[0], retained_seq[-1]
            interior = {index for index in pruned_set if first_seq < index < last_seq}
            if interior == pruned_set:
                break
            pruned_set = interior

        if not pruned_set:
            output_paths[chromosome] = [dict(segment) for segment in path]
            output_records[chromosome] = sequence
            continue

        collapsed = [False] * len(path)
        for index in sorted(pruned_set):
            collapsed[index] = True
            left = index - 1
            while left >= 0 and path[left]["segment_kind"] == "gap":
                collapsed[left] = True
                left -= 1
            right = index + 1
            while right < len(path) and path[right]["segment_kind"] == "gap":
                collapsed[right] = True
                right += 1
        if collapsed[0] or collapsed[-1]:
            fail(f"Step2 micro-fragment prune attempted to collapse chromosome terminus for {chromosome}")

        working_segment_ids = [
            str(row["segment_id"])
            for row in q_rows_for_paths(
                f"step2_micro_prune_{pass_name}", [chromosome], {chromosome: path}
            )
        ]
        new_path: list[dict[str, object]] = []
        kept_intervals: list[list[int]] = []
        removed_intervals: list[list[int]] = []
        replaced_source_segments: list[dict[str, object]] = []
        pruned_micro_fragments: list[dict[str, object]] = []
        out_cursor = 0
        idx = 0
        while idx < len(path):
            is_collapsed = collapsed[idx]
            run_end = idx
            while run_end + 1 < len(path) and collapsed[run_end + 1] == is_collapsed:
                run_end += 1
            if not is_collapsed:
                kept_intervals.append([spans[idx][0] + 1, spans[run_end][1]])
                for pos in range(idx, run_end + 1):
                    new_path.append(dict(path[pos]))
                out_cursor += spans[run_end][1] - spans[idx][0]
            else:
                origin_object_ids = list(
                    dict.fromkeys(
                        str(object_id)
                        for pos in range(idx, run_end + 1)
                        for object_id in path[pos].get("origin_object_ids", [])
                    )
                )
                merged_gap_start = out_cursor + 1
                merged_gap_end = out_cursor + FILTER_CONNECTOR_LENGTH
                connector: dict[str, object] = {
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
                new_path.append(connector)
                out_cursor += FILTER_CONNECTOR_LENGTH
                for pos in range(idx, run_end + 1):
                    if pos not in pruned_set:
                        continue
                    seg = path[pos]
                    seg_start0, seg_end0 = spans[pos]
                    removed_intervals.append([seg_start0 + 1, seg_end0])
                    pruned_micro_fragments.append(
                        {
                            "segment_id": working_segment_ids[pos],
                            "segment_index": pos,
                            "segment_kind": str(seg["segment_kind"]),
                            "dataset_name": str(seg.get("dataset_name", "")),
                            "contig_name": str(seg.get("contig_name", "")),
                            "source_start": None if seg.get("source_start") is None else int(seg["source_start"]),
                            "source_end": None if seg.get("source_end") is None else int(seg["source_end"]),
                            "orientation": str(seg.get("orientation", "")),
                            "source_card_key": str(seg.get("source_card_key", "")),
                            "length": int(seg["length"]),
                            "working_start": seg_start0 + 1,
                            "working_end": seg_end0,
                            "merged_gap_start": merged_gap_start,
                            "merged_gap_end": merged_gap_end,
                            "merged_origin_object_ids": list(origin_object_ids),
                        }
                    )
                    if seg["segment_kind"] == "source":
                        replaced_source_segments.append(
                            {
                                "segment_kind": "source",
                                "dataset_name": str(seg["dataset_name"]),
                                "contig_name": str(seg["contig_name"]),
                                "source_start": int(seg["source_start"]),
                                "source_end": int(seg["source_end"]),
                                "orientation": str(seg["orientation"]),
                                "source_card_key": str(seg.get("source_card_key", "")),
                                "evidence_ids": [str(value) for value in seg.get("evidence_ids", [])],
                                "length": int(seg["length"]),
                            }
                        )
            idx = run_end + 1

        output_paths[chromosome] = new_path
        output_records[chromosome] = path_sequence(new_path, sources)
        prototypes.append(
            {
                "chr": chromosome,
                "kept": kept_intervals,
                "removed": removed_intervals,
                "replaced_source_segments": replaced_source_segments,
                "pruned_micro_fragments": pruned_micro_fragments,
            }
        )

    if not prototypes:
        return output_paths, output_records, []

    q_output_sha256 = wrapped_fasta_sha256((c, output_records[c]) for c in chromosome_order)
    events: list[dict[str, object]] = []
    for prototype in prototypes:
        chromosome = str(prototype["chr"])
        object_id = stable_id(
            "micro-fragment-prune",
            [run_id, pass_name, chromosome, prototype["kept"], prototype["removed"]],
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
                "status": "accepted",
                "reason": "pruned_isolated_micro_fragment",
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
                    "policy": ISOLATED_MICRO_FRAGMENT_PRUNE_POLICY,
                    "pass": pass_name,
                    "min_isolated_micro_fragment_bp": min_fragment_bp,
                    "kept_intervals": prototype["kept"],
                    "removed_intervals": prototype["removed"],
                    "connector_length": FILTER_CONNECTOR_LENGTH,
                    "replaced_source_segments": prototype["replaced_source_segments"],
                    "pruned_micro_fragments": prototype["pruned_micro_fragments"],
                },
            }
        )
    if replay_micro_fragment_prune_records(input_records, events) != output_records:
        fail(f"{stage} micro-fragment prune events ({pass_name}) do not deterministically reconstruct {q_output_version}")
    return output_paths, output_records, events


def attach_gap_origins(
    gaps: list[dict[str, object]],
    origins: dict[tuple[str, int, int], dict[str, object]],
) -> None:
    for gap in gaps:
        key = (str(gap["chr"]), int(gap["start0"]), int(gap["end0"]))
        origin = origins.get(key)
        if origin is None:
            fail(f"cannot map corrected Step2 gap back to q1: {key}")
        gap["origin"] = origin



def annotate_gap_path_origins(
    paths: dict[str, list[dict[str, object]]],
    gaps: list[dict[str, object]],
) -> None:
    gaps_by_chr: dict[str, list[dict[str, object]]] = defaultdict(list)
    for gap in gaps:
        gaps_by_chr[str(gap["chr"])].append(gap)
    for chromosome, path in paths.items():
        # Sequence gaps can lie inside a source contig or span several path
        # segments. Split at the actual N-run boundaries without changing the
        # source coordinates, sequence, or segment kind.
        annotated: list[dict[str, object]] = []
        cursor = 0
        for gap in sorted(gaps_by_chr[chromosome], key=lambda row: int(row["start0"])):
            start, end = int(gap["start0"]), int(gap["end0"])
            annotated.extend(slice_path(path, cursor, start))
            gap_segments = slice_path(path, start, end)
            if gap.get("origin"):
                origin_ids = [
                    str(gap["origin"]["object_id"]),
                    *map(str, gap["origin"].get("coalesced_object_ids", [])),
                ]
                for segment in gap_segments:
                    segment["origin_object_ids"] = list(dict.fromkeys(origin_ids))
            annotated.extend(gap_segments)
            cursor = end
        annotated.extend(slice_path(path, cursor, sum(int(segment["length"]) for segment in path)))
        paths[chromosome] = annotated



def attach_gap_origins_from_paths(
    paths: dict[str, list[dict[str, object]]],
    gaps: list[dict[str, object]],
    original_gaps: list[dict[str, object]],
) -> None:
    originals = {str(gap["object_id"]): gap for gap in original_gaps}
    for gap in gaps:
        key = (str(gap["chr"]), int(gap["start0"]), int(gap["end0"]))
        segments = slice_path(paths[key[0]], key[1], key[2])
        if not segments or any(not segment.get("origin_object_ids") for segment in segments):
            fail(f"cannot map filtered Step2 gap back to q1: {key}")
        origin_ids = list(dict.fromkeys(
            str(value)
            for segment in segments
            for value in segment["origin_object_ids"]
        ))
        if any(object_id not in originals for object_id in origin_ids):
            fail(f"filtered Step2 gap references unknown q1 origins: {key}")
        primary = originals[origin_ids[0]]
        gap["origin"] = {
            "object_id": origin_ids[0],
            "q1_start": int(primary["start0"]) + 1,
            "q1_end": int(primary["end0"]),
            "correction_candidate_id": "",
            "coalesced_object_ids": origin_ids[1:],
        }



def final_gap_coordinates(
    paths: dict[str, list[dict[str, object]]],
) -> dict[str, tuple[int, int]]:
    coordinates: dict[str, tuple[int, int]] = {}
    for path in paths.values():
        cursor = 0
        for segment in path:
            segment_end = cursor + int(segment["length"])
            if segment["segment_kind"] == "gap":
                for object_id in segment.get("origin_object_ids", []):
                    coordinates[str(object_id)] = (cursor + 1, segment_end)
            cursor = segment_end
    return coordinates



def write_refill_projection(
    destination: Path,
    chromosome: str,
    sequence: str,
    q_rows: list[dict[str, object]],
    flank_records: list[tuple[str, str]],
    query_map: dict[str, tuple[dict[str, object], str]],
    *,
    chromosome_sha256: str | None = None,
    query_sha256: str | None = None,
) -> Path:
    """Freeze the real pre-edit path used by these flank queries, not q1/q2."""
    queries = {}
    for name, flank in flank_records:
        gap, side = query_map[name]
        start = int(gap["start0"]) - len(flank) + 1 if side == "L" else int(gap["end0"]) + 1
        end = start + len(flank) - 1
        if gap["chr"] != chromosome or start < 1 or sequence[start - 1:end] != flank:
            fail(f"refill flank {name} disagrees with its working query path")
        queries[name] = {"q_start": start, "q_end": end}
    payload = {
        "schema_version": "grt_refill_flank_projection_v1",
        "chr": chromosome,
        "query_sha256": query_sha256 or sha256_file(destination / "flanks.fa"),
        "q_chromosome_sha256": chromosome_sha256 or sha256_ascii(sequence),
        "q_length": len(sequence),
        "queries": queries,
        "working_q_rows": q_rows,
    }
    path = destination / "flank_projection.json"
    path.write_text(canonical_json(payload) + "\n", encoding="utf-8", newline="")
    return path


def run_refill_alignment(
    server_dir: Path,
    temporary: Path,
    artifact_relpath: str,
    q_source_sha256: str,
    chromosome_order: list[str],
    records: dict[str, str],
    internal_q_rows: list[dict[str, object]],
    donor_set: dict[str, str],
    donor_members: list[dict[str, str]],
    minimap: dict[str, str],
    threads: int,
    *,
    assignment_policy=None,
    resolve_origins=None,
    corrected_origins=frozenset(),
    loaded_donor_records: dict[str, str] | None = None,
    rejection_table: RejectionTable | None = None,
    round_name: str = "round1",
    max_fill_length: int = REFILL_MAX_LENGTH,
    execution_profile: str = DEFAULT_EXECUTION_PROFILE,
    raw_round1=None, candidate_sink=None, unchanged_round=False, highcopy=None,
    working_paths=None, reads_assay: dict | None = None, reads_bundle=None, assay_cache=None,
    chromosome_sha256_cache: dict[tuple[str, int, int], str] | None = None,
) -> tuple[
    list[dict[str, object]],
    list[dict[str, object]],
    dict[str, dict[str, str]],
    Iterable[dict[str, object]],
]:
    round_dir = temporary / "refill" / round_name
    round_dir.mkdir(parents=True, exist_ok=True)
    if round_name == 'round2' and unchanged_round:
        # No new occupancy, sequence, or origin changes. Retain the first
        # round's actual attempts; _compact_round seals an empty second archive.
        atomic_write_json(round_dir / 'status.json', dict(status='skipped', reason='unchanged_after_round1'))
        print(f"LGZ step2 refill {round_name}: skipped (unchanged_after_round1)", flush=True)
        return [], [], {}, rejection_table if rejection_table is not None else []
    working_q_version = f"q1_corrected_{round_name}"
    flank_records, gaps, query_map = build_flanks(
        working_q_version, chromosome_order, records
    )
    if resolve_origins:
        resolve_origins(gaps)
    # Crossings and coalesced origins retain the flush-only guard in both rounds.
    corrected_gap_ids = set()
    flush_only = set()
    for gap in gaps:
        gap["refill_admission"] = True
        origin = gap.get("origin", {})
        if flush_only_gap(gap):
            flush_only.add(gap['object_id'])
        elif origin.get('object_id') in corrected_origins:
            corrected_gap_ids.add(gap['object_id'])
    if not flank_records or not donor_members:
        reason = "no_valid_flank_queries" if not flank_records else "empty_donor_set"
        (round_dir / "status.json").write_text(canonical_json({
            "status": "skipped", "reason": reason, "gaps": len(gaps), "queries": len(flank_records),
        }) + "\n", encoding="utf-8")
        print(f"LGZ step2 refill {round_name}: skipped ({reason}, gaps={len(gaps)})", flush=True)
        return gaps, [], {}, rejection_table if rejection_table is not None else []
    if rejection_table is None:
        rejection_table = RejectionTable(REJECTION_FIELDS, round_dir / "rejections.tsv")
    donor_records = (loaded_donor_records if loaded_donor_records is not None else
                     dict(read_fasta_allow_empty(workspace_join(server_dir, donor_set["fasta_relpath"]))))
    members_by_record = {row["fasta_record_name"]: row for row in donor_members}
    target_lengths = {name: len(sequence) for name, sequence in donor_records.items()}
    if candidate_sink is not None:
        candidate_sink.prepare(gaps, flush_only, round_name, assignment_policy, rejection_table)
    objects = {g['object_id']: g for g in gaps}
    pending = set(objects)
    attempts, candidates, artifact_identities = {}, [], {}
    auto = (candidate_sink is not None and reads_bundle is not None and reads_assay is None
            and has_raw_reads(server_dir))
    pair_ranges, query_slices, demand = {}, {}, set()

    def flank_sequences(width, obj):
        # Retrieve only these two original queries, even for source-bounded
        # wide anchors. Do not rescan chromosome N-runs or retain every FASTA.
        seq = records[objects[obj]['chr']]
        for side, (name, start, stop) in query_slices[width][obj].items():
            yield side, name, seq[start:stop]

    def score(width, selected, rows, bindings, queries, stats, *, overrides=None, ranges=None, highcopy_axes=None):
        built, _ = build_candidates(
            'step2', rows, selected, members_by_record, donor_records,
            max_fill_length=max_fill_length, rejection_table=rejection_table, defer_fills=True,
            refill_queries=queries, corrected_gap_ids=frozenset(corrected_gap_ids),
            candidate_sink=candidate_sink, paf_bindings=bindings, working_records=records,
            assignment_policy=assignment_policy, working_paths=working_paths, reads_assay=reads_assay,
            flank_width=width, diagnostics=stats, flank_trim_overrides=overrides, pair_ranges=ranges,
            highcopy_axes=highcopy_axes)
        candidates.extend(built)
        return built

    for width in (PATCH_FLANK, *REANCHOR_POLICY['flank_bp']):
        suffix = '' if width == PATCH_FLANK else f'/wide_{width}'
        if suffix:
            if not working_paths or not pending:
                break
            flank_records, _, query_map = build_flanks(working_q_version, chromosome_order, records,
                                                        width=width, paths=working_paths, selected=pending)
            if not flank_records:
                break
            # Preserve the base round's origins, flush policy and object IDs.
            query_map = {n: (objects[g['object_id']], side) for n, (g, side) in query_map.items()}
        if auto:
            slices = query_slices[width] = defaultdict(dict)
            for name, seq in flank_records:
                gap, side = query_map[name]
                start = gap['start0'] - len(seq) if side == 'L' else gap['end0']
                slices[gap['object_id']][side] = (name, start, start + len(seq))
        if candidate_sink is not None:
            if suffix and not auto:
                candidate_sink.clear_hits()
            candidate_sink.width = width
        active = {g['object_id']: g for g, _ in query_map.values()}
        paf_rows, bindings = _map_refill_pass(
            server_dir, temporary / 'refill' / (round_name+suffix), artifact_relpath, round_name,
            suffix, width, working_q_version, q_source_sha256, chromosome_order, records, internal_q_rows,
            donor_set, minimap, threads, flank_records, query_map, target_lengths, max_fill_length,
            execution_profile, chromosome_sha256_cache, None if suffix else raw_round1)
        stats = attempts[width] = {}
        ranges = pair_ranges[width] = {}
        axes = {} if highcopy is not None else None
        rows = score(width, list(active.values()), paf_rows, bindings, dict(flank_records), stats,
                     ranges=ranges if auto else None, highcopy_axes=axes)
        for obj, hits in (axes or {}).items():
            gap = active[obj]
            seq = records[gap['chr']]
            a, b = gap['start0'], gap['end0']
            # Keep the 600 bp gap identity check for every tier. A deep cut also
            # relies on more distant query bases, which may change in round two.
            if not stats[obj]['dense_array']:
                for side, arm in enumerate(hits):
                    n = arm[0]['qlen']
                    digest = sha256_ascii(seq[b:b+n] if side else seq[a-n:a])
                    for hit in arm:
                        if not hit['rival']:
                            hit['query_sha256'] = digest
            highcopy[gap['origin']['object_id']].append((
                seq[max(0, a-600):a], seq[b:b+600], stats[obj]['dense_array'], width, hits))
        demand.update(obj for obj, info in stats.items() if info.get('needs_flank_assay'))
        if not suffix:
            artifact_identities.update(bindings)
        else:
            for chrom, binding in bindings.items():
                artifact_identities[chrom, width] = binding
        eligible = (candidate_sink.eligible_objects() if candidate_sink is not None else
                    {c['object_id'] for c in rows})
        pending = {obj for obj in active if obj not in eligible and not stats[obj].get('dense_array')}
        for obj, info in stats.items():
            info['status'] = ('eligible' if obj in eligible else 'rejected' if info['candidates'] else 'no_span')
    if auto and (demand or candidate_sink.same_axis_pending):
        flanks = {}
        for obj in objects:
            if obj in demand:
                arms = {side: seq for side, _, seq in flank_sequences(PATCH_FLANK, obj)}
                flanks[obj] = dict(object_id=obj, **arms)
        _assay_refill_demand(server_dir, temporary, candidate_sink, objects, flanks, records,
                             donor_records, minimap, threads, reads_bundle, assay_cache if assay_cache is not None else {})
        overrides = reads_bundle["reads_flank_trims"]
        affected = demand.intersection(overrides)
        if affected:
            # The spool contains both CIGAR-validated hits and all competitors
            # for each width. Replay only the pair phase, retaining original PAF
            # line numbers, single-hit rejects, and the first eligible width rule.
            blocks = [block for ranges in pair_ranges.values() for obj, block in ranges.items() if obj in affected]
            _remove_pair_blocks(rejection_table, blocks)
            candidate_sink.reset_pairs(affected)
            eligible = set()
            for width, ranges in pair_ranges.items():
                stats = attempts[width]
                selected = []
                for obj in ranges:
                    if obj not in affected:
                        continue
                    if obj in eligible:
                        stats[obj]['status'] = 'superseded_by_narrower_anchor'
                        continue
                    stats[obj] = ranges[obj][3]
                    selected.append(objects[obj])
                if not selected:
                    continue
                queries = {name: seq for g in selected for _, name, seq in flank_sequences(width, g['object_id'])}
                bindings = {g['chr']: artifact_identities[g['chr'] if width == PATCH_FLANK else (g['chr'], width)]
                            for g in selected}
                candidate_sink.width = width
                score(width, selected, (), bindings, queries, stats, overrides=overrides)
                eligible = candidate_sink.eligible_objects()
                for gap in selected:
                    obj = gap['object_id']
                    stats[obj]['status'] = ('eligible' if obj in eligible else 'rejected'
                                            if stats[obj]['candidates'] else 'no_span')
    if candidate_sink is not None:
        _promote_same_axis(candidate_sink, assignment_policy, reads_bundle if auto else reads_assay, attempts)
    atomic_write_json(round_dir / 'anchor_attempts.json', {str(k): v for k,v in attempts.items()})
    for candidate in candidates:
        _initialize_refill(candidate, round_name, flush_only)
    if assignment_policy:
        assignment_policy.annotate(candidates,"addition",preliminary=True)
    return gaps, candidates, artifact_identities, rejection_table


def _map_refill_pass(server_dir, round_dir, artifact_relpath, round_name, suffix, width, working_q_version,
                     q_source_sha256, chromosome_order, records, internal_q_rows, donor_set, minimap, threads,
                     flank_records, query_map, target_lengths, max_fill_length, execution_profile,
                     chromosome_sha256_cache, raw_round1):
    round_dir.mkdir(parents=True, exist_ok=True)
    parameters = {
        "preset": MINIMAP_PRESET,
        "cigar": True,
        # Fully occupied contexts must not hide another source's usable chain.
        # Source authorization, not primary/secondary designation, decides reuse.
        "keep_all_chains": True,
        "threads": threads,
        "flank_length": width,
        "min_gap_length": NORMALIZED_GAP_LENGTH,
        "min_alignment_length": REFILL_MIN_ALIGNMENT,
        "min_identity": REFILL_MIN_IDENTITY,
        "max_fill_length": max_fill_length,
        "q_source": working_q_version,
    }
    artifact_identities: dict[str, dict[str, str]] = {}
    paf_inputs = []
    flanks_by_chr = defaultdict(list)
    rows_by_chr = defaultdict(list)
    for name, sequence in flank_records:
        flanks_by_chr[query_map[name][0]["chr"]].append((name, sequence))
    for row in internal_q_rows:
        rows_by_chr[row["chr"]].append(row)
    stage = f"step2_refill_{round_name}"
    plans = {}
    for chromosome in chromosome_order:
        flanks = flanks_by_chr.get(chromosome)
        if not flanks:
            continue
        query_subset = {name: query_map[name] for name, _seq in flanks}
        seq = records[chromosome]
        cache_key = (chromosome, id(seq), len(seq))
        if (
            not strict_verify()
            and chromosome_sha256_cache is not None
            and cache_key in chromosome_sha256_cache
        ):
            q_chromosome_sha256 = chromosome_sha256_cache[cache_key]
        else:
            q_chromosome_sha256 = sha256_ascii(seq) if len(seq) > 4 << 20 else sha256_bytes(seq.encode("ascii"))
            if chromosome_sha256_cache is not None:
                chromosome_sha256_cache[cache_key] = q_chromosome_sha256
        plan = plan_chromosome_alignment(
            server_dir, stage, chromosome, q_source_sha256, q_chromosome_sha256,
            rows_by_chr[chromosome], flanks, query_subset, donor_set, target_lengths, minimap, parameters, "step12",
        )
        plans[chromosome] = (plan, query_subset)
    # Only mapping inputs are reusable. Origin, policy and occupancy are deliberately
    # absent: all three are evaluated anew on the rebound PAF below.
    raw_recipe = json_hash([donor_set["fasta_sha256"], donor_set["donor_set_id"], minimap,
                            {k: parameters[k] for k in ("preset", "threads", "cigar", "keep_all_chains")}])
    rebound = {}
    if round_name == "round2" and raw_round1:
        for chrom, (plan, _) in plans.items():
            if not plan.hit and (chrom, raw_recipe) in raw_round1:
                runner = rebind_runner(raw_round1[chrom, raw_recipe], flanks_by_chr[chrom])
                if runner:
                    rebound[chrom] = runner
    missing = [chrom for chrom, (plan, _) in plans.items() if not plan.hit and chrom not in rebound]
    hits = len(plans) - len(missing) - len(rebound)
    print(f"LGZ step2 refill {round_name}: {hits}/{len(plans)} active chromosomes cached, "
          f"{len(rebound)} rebound", flush=True)
    with tempfile.TemporaryDirectory(dir=round_dir, prefix=".split-") as split, (round_dir / "result.paf").open("wb") as merged:
        batch = None
        if missing and execution_profile == "optimized":
            batch = RefillBatchAlignment(server_dir, stage, donor_set, minimap, threads,
                                         flank_records, query_map, target_lengths, round_dir / "batch")
            batch.prepare_missing(missing, Path(split))
        for chromosome, (plan, query_subset) in plans.items():
            flanks = flanks_by_chr[chromosome]
            cache_dir, cache_hit, chromosome_key = materialize_chromosome_alignment(
                plan, server_dir, flanks, query_subset, donor_set, True, target_lengths, minimap, threads,
                alignment_runner=rebound.get(chromosome) or (batch.runner_for(chromosome) if not plan.hit and batch else None),
            )
            status = "cache hit" if cache_hit else "rebound round1" if chromosome in rebound else "computed"
            print(f"LGZ step2 refill {round_name} {chromosome}: {status}")
            destination = round_dir / "by_chr" / chromosome_key
            copytree_hardlink(cache_dir, destination)
            cache_hashes = read_cache_output_hashes(cache_dir)
            projection = write_refill_projection(
                destination, chromosome, records[chromosome], rows_by_chr[chromosome], flanks, query_subset,
                chromosome_sha256=plan.payload["q_chromosome_sha256"],
                query_sha256=cached_or_sha256(destination / "flanks.fa", cache_hashes, "flanks.fa"),
            )
            paf = destination / "result.paf"
            with paf.open("rb") as raw:
                shutil.copyfileobj(raw, merged)
            paf_inputs.append((paf, query_subset))
            prefix = f"{artifact_relpath}/refill/{round_name}{suffix}/by_chr/{chromosome_key}"
            artifact_identities[chromosome] = {
                "query_relpath": f"{prefix}/flanks.fa",
                "query_sha256": plan.payload["flank_query_sha256"],
                "raw_relpath": f"{prefix}/result.paf",
                "raw_sha256": cached_or_sha256(paf, cache_hashes, "result.paf"),
                "flank_projection_relpath": f"{prefix}/flank_projection.json",
                "flank_projection_sha256": sha256_file(projection),
            }
            if round_name == "round1" and raw_round1 is not None:
                raw_round1[chromosome, raw_recipe] = paf, artifact_identities[chromosome]["raw_sha256"], flanks
    write_fasta(round_dir / "flanks.fa", flank_records)
    paf_rows = chain.from_iterable(iter_paf(path, subset, target_lengths) for path, subset in paf_inputs)
    return paf_rows, artifact_identities


def _initialize_refill(candidate, round_name, flush_only):
    candidate.update(
        {
            "action": "refill",
            "refill_round": round_name,
            "input_start": int(candidate["target_start"]) - int(candidate["trim_left"]),
            "input_end": int(candidate["target_end"]) + int(candidate["trim_right"]),
            "left_line": candidate["left_paf_line"],
            "right_line": candidate["right_paf_line"],
            # Pair evidence alone does not resolve competition or occupancy.
            "validation_passed": False,
            "flush_required": candidate["object_id"] in flush_only,
            "outcome": "candidate",
            "reason": "",
            "event_id": "",
            "final_path_segment_id": "",
        }
    )


def refill_rank_key(row):
    # Within assignment tier, compare both projected cuts before pair quality.
    identity = float(row["identity"])
    mapq = int(row["mapq"])
    return (
        # A proven signed overlap beats a competing positive repeat unit
        # locally. Globally all overlaps still wait for ordinary fills.
        -1 if row.get('guide_overlap') else bool(row.get("overlap_bp")),
        row.get("assignment_decision", {}).get("tier", 0),
        row.get('reference_distance', UNKNOWN_REF_DISTANCE),
        row["trim_left"] + row["trim_right"] - sum(row.get('copy_spans', (0, 0))),
        -identity, -int(row["aligned_length"]), -(mapq if mapq < 255 else 0),
    )


def arbitrate_refills(candidates, source_guard, rejection_table):
    """Rank one head per gap; never resolve a biological tie by donor name."""
    policy = source_guard.authorization.assignment_policy
    if policy:
        policy.annotate(candidates, "addition")
    groups = defaultdict(list)
    for row in candidates:
        if row["outcome"] == "candidate":
            groups[row["object_id"]].append(row)
    heads = []

    def advance(key, queue):
        item = next(queue, None)
        if item:
            score, rivals = item
            # Assignment tier is local; overlaps and clips wait globally.
            row = groups[key][0]
            heappush(heads, ((bool(score[0]), *score[2:], row['chr'], row['target_start']), key, list(rivals), queue))

    for key, rows in groups.items():
        rows.sort(key=lambda r: (refill_rank_key(r), r["candidate_id"]))
        advance(key, groupby(rows, key=refill_rank_key))
    with rejection_table.append_late() as emit:
        while heads:
            _, key, rivals, queue = heappop(heads)
            winner, ambiguous = _select_refill(iter(rivals), source_guard)
            if ambiguous:
                for row in groups[key]:
                    if row["outcome"] == "candidate":
                        row.update(outcome="rejected", validation_passed=False, reason="refill_ambiguous_rival_locus")
                        emit(row)
                continue
            if winner:
                reason = source_guard.try_accept(winner)
                if not reason:
                    winner.update(outcome="accepted", validation_passed=True,
                                  reason="accepted_by_global_interval_arbitration")
                    for row in groups[key]:
                        if row["outcome"] == "candidate":
                            row.update(outcome="rejected", reason="lower_ranked_candidate_for_object")
                    continue
                winner.update(outcome="conflicted", reason=reason)
            advance(key, queue)
    return sorted(candidates, key=lambda r: (r["chr"], int(r["target_start"]), r["candidate_id"]))



def finalize_refill_origins(
    refill_events: list[dict[str, object]],
    gaps: list[dict[str, object]],
) -> dict[str, dict[str, object]]:
    origins = {str(gap["object_id"]): gap["origin"] for gap in gaps}
    by_origin_object: dict[str, dict[str, object]] = {}
    for event in refill_events:
        corrected_object_id = str(event["object_id"])
        origin = origins[corrected_object_id]
        event["q_before"]["start"] = origin["q1_start"]
        event["q_before"]["end"] = origin["q1_end"]
        event["corrected_object_id"] = corrected_object_id
        event["object_id"] = origin["object_id"]
        event["edit_coordinate_space"] = "step2_corrected_1_based_closed"
        event["origin_q1_object_id"] = origin["object_id"]
        if "edit" in event:
            event["edit"]["input_coordinate_space"] = "step2_corrected_1_based_closed"
        by_origin_object[str(origin["object_id"])] = event
        for coalesced_id in origin.get("coalesced_object_ids", []):
            by_origin_object[str(coalesced_id)] = event
    return by_origin_object



def project_interval_after_refills(
    chromosome: str,
    start: int,
    end: int,
    refill_events: list[dict[str, object]],
) -> tuple[int, int]:
    """Project a corrected-q1 interval through accepted refill edits into q2."""
    shift = 0
    for event in sorted(
        (
            row
            for row in refill_events
            if row["status"] == "accepted" and row["chr"] == chromosome
        ),
        key=lambda row: int(row["edit"]["input_start"]),
    ):
        edit_start = int(event["edit"]["input_start"])
        edit_end = int(event["edit"]["input_end"])
        if edit_end < start:
            replacement_length = int(event["q_after"]["end"]) - int(event["q_after"]["start"]) + 1
            shift += replacement_length - (edit_end - edit_start + 1)
            continue
        if edit_start > end:
            break
        fail(
            "cannot project a Step2 correction interval through an overlapping refill: "
            f"{chromosome}:{start}-{end} vs {event['event_id']}:{edit_start}-{edit_end}"
        )
    return start + shift, end + shift



def build_correction_events(
    run_id: str,
    q1_sha256: str,
    q2_sha256: str,
    gaps: list[dict[str, object]],
    corrected_gaps: list[dict[str, object]],
    candidates: list[dict[str, object]],
    prototypes: list[dict[str, object]],
    refill_events: list[dict[str, object]],
    refill_by_origin: dict[str, dict[str, object]],
    assignments: dict[tuple[str, str], str],
) -> tuple[list[dict[str, object]], list[dict[str, object]]]:
    candidates_by_object: dict[str, list[dict[str, object]]] = defaultdict(list)
    accepted = {}
    for candidate in candidates:
        candidates_by_object[str(candidate["object_id"])].append(candidate)
        if candidate["outcome"] == "accepted":
            accepted[str(candidate["object_id"])] = candidate
    prototype_by_object = {str(row["object_id"]): row for row in prototypes}
    corrected_gap_by_origin = {}
    for row in corrected_gaps:
        corrected_gap_by_origin[str(row["origin"]["object_id"])] = row
        for coalesced_id in row["origin"].get("coalesced_object_ids", []):
            corrected_gap_by_origin[str(coalesced_id)] = row
    events: list[dict[str, object]] = []
    attempts: list[dict[str, object]] = []
    for gap in gaps:
        object_id = str(gap["object_id"])
        candidate = accepted.get(object_id)
        related = candidates_by_object.get(object_id, [])
        refill_event = refill_by_origin.get(object_id)
        event_id = stable_id("event", [run_id, "step2", object_id, "correction"], 24)
        if candidate is None:
            conflict = any(row["outcome"] == "conflicted" for row in related)
            status = "conflicted" if conflict else "unresolved"
            reason = "all_structural_candidates_conflicted" if conflict else (
                "structural_candidates_rejected" if related else "no_structural_error_detected"
            )
            action = "correct_boundary"
            source = None
            evidence_ids = sorted(
                evidence_id for row in related for evidence_id in row.get("evidence_ids", [])
            )
            usage_ids = sorted(usage_id for row in related for usage_id in row.get("usage_ids", []))
            source_card_key = ""
            if refill_event is not None and refill_event["status"] == "accepted":
                q_after_start = int(refill_event["q_after"]["start"])
                q_after_end = int(refill_event["q_after"]["end"])
            else:
                corrected_gap = corrected_gap_by_origin[object_id]
                q_after_start, q_after_end = project_interval_after_refills(
                    str(gap["chr"]),
                    int(corrected_gap["start0"]) + 1,
                    int(corrected_gap["end0"]),
                    refill_events,
                )
            event = {
                "run_id": run_id,
                "event_id": event_id,
                "stage": "step2",
                "chr": gap["chr"],
                "object_id": object_id,
                "action": action,
                "status": status,
                "reason": reason,
                "q_before": {
                    "version": "q1",
                    "start": int(gap["start0"]) + 1,
                    "end": int(gap["end0"]),
                    "sha256": q1_sha256,
                },
                "q_after": {
                    "version": "q2",
                    "start": q_after_start,
                    "end": q_after_end,
                    "sha256": q2_sha256,
                },
                "source": source,
                "evidence_ids": evidence_ids,
                "usage_ids": usage_ids,
                "source_card_key": source_card_key,
                "final_path_segment_id": "",
            }
        else:
            prototype = prototype_by_object[object_id]
            source_card_key = ""
            source = None
            if candidate.get("source_consumable", True):
                original_assignment, _placement_mode, _source_card_key = source_assignment(assignments, candidate)
                source = {
                    "dataset": candidate["source_dataset"],
                    "contig": candidate["source_contig"],
                    "start": int(candidate["source_start"]),
                    "end": int(candidate["source_end"]),
                    "orientation": candidate["orientation"],
                    "original_assignment": original_assignment,
                }
            superseded = refill_event is not None and refill_event["status"] == "accepted"
            status = "superseded" if superseded else "accepted"
            if refill_event is not None and refill_event["status"] == "accepted":
                q_after_start = int(refill_event["q_after"]["start"])
                q_after_end = int(refill_event["q_after"]["end"])
            else:
                q_after_start, q_after_end = project_interval_after_refills(
                    str(candidate["chr"]),
                    int(prototype["intermediate_start"]),
                    int(prototype["intermediate_end"]),
                    refill_events,
                )
            event = {
                "run_id": run_id,
                "event_id": event_id,
                "stage": "step2",
                "chr": candidate["chr"],
                "object_id": object_id,
                "action": candidate["action"],
                "status": status,
                "reason": (
                    f"corrected_then_refilled_by:{refill_event['event_id']}"
                    if superseded
                    else candidate["classification_reason"]
                ),
                "q_before": {
                    "version": "q1",
                    "start": int(candidate["input_start"]),
                    "end": int(candidate["input_end"]),
                    "sha256": q1_sha256,
                },
                "q_after": {
                    "version": "q2",
                    "start": q_after_start,
                    "end": q_after_end,
                    "sha256": q2_sha256,
                },
                "source": source,
                "evidence_ids": list(candidate["evidence_ids"]),
                "usage_ids": list(candidate["usage_ids"]),
                "source_card_key": source_card_key,
                "final_path_segment_id": "",
                "edit": {
                    "operation": "replace_interval",
                    "replacement_kind": (
                        "none"
                        if candidate.get("junction_policy")
                        in {PRIMARY_OVERLAP_POLICY, DOMINATED_COMPONENT_POLICY}
                        else "gap"
                    ),
                    "input_coordinate_space": "q1_1_based_closed",
                    "input_start": int(candidate["input_start"]),
                    "input_end": int(candidate["input_end"]),
                    "intermediate_output_start": prototype["intermediate_start"],
                    "intermediate_output_end": prototype["intermediate_end"],
                    "replacement_length": int(prototype["replacement_length"]),
                    "replacement_sequence_sha256": sha256_bytes(
                        ("N" * int(prototype["replacement_length"])).encode("ascii")
                    ),
                },
            }
            if candidate.get("junction_policy") == PRIMARY_OVERLAP_POLICY:
                event["junction"] = {
                    "policy": PRIMARY_OVERLAP_POLICY,
                    "left_trim": int(candidate["trim_left"]),
                    "right_trim": int(candidate["trim_right"]),
                    "direct_overlap_bp": int(candidate["direct_overlap_bp"]),
                    "left_source": {
                        "dataset": candidate["primary_left_dataset"],
                        "contig": candidate["primary_left_contig"],
                        "orientation": candidate["primary_left_orientation"],
                    },
                    "right_source": {
                        "dataset": candidate["primary_right_dataset"],
                        "contig": candidate["primary_right_contig"],
                        "orientation": candidate["primary_right_orientation"],
                    },
                    "support_sequence_inserted": False,
                    "source_overlap_support": candidate.get("source_overlap_support"),
                }
            elif candidate.get("junction_policy") == DOMINATED_COMPONENT_POLICY:
                event["junction"] = {
                    "policy": DOMINATED_COMPONENT_POLICY,
                    "dominated_side": candidate["dominated_side"],
                    "support_sequence_inserted": False,
                }
            if superseded:
                event["superseded_by_event_id"] = refill_event["event_id"]
                refill_event.setdefault("superseded_event_ids", []).append(event_id)
        classification = candidate or (related[0] if related else None)
        if classification is not None:
            event["classification"] = {
                "error_type": classification.get("error_type", "unknown"),
                "error_subtype": classification.get("error_subtype", "unspecified"),
                "features": classification.get("error_features", []),
                "confidence": classification.get("confidence", "low"),
                "confidence_score": classification.get("confidence_score", 0.0),
                "gap_in_error_region": bool(classification.get("gap_in_error_region", False)),
            }
            event["repair_mode"] = classification.get("repair_mode", DEFAULT_REPAIR_MODE)
            event["repair_reason"] = classification.get("repair_reason", "")
            event["fragment_id"] = classification.get("fragment_id", "")
            if classification.get("donor_reuse"):
                event["donor_reuse"] = {
                    "reused": True,
                    "reused_from_candidate_id": classification.get("donor_reuse_of", ""),
                    "policy": "same_orientation_distinct_target",
                }
        events.append(event)
        attempts.append(
            {
                "attempt_id": stable_id("attempt", [run_id, "step2", object_id, "correction"], 22),
                "chr": gap["chr"],
                "object_id": object_id,
                "stage": "step2",
                "status": event["status"],
                "reason": event["reason"],
                "candidate_count": len(related),
                "accepted_event_id": event_id if event["status"] in {"accepted", "superseded"} else "",
            }
        )
    return events, attempts



def replay_step2(
    input_records: dict[str, str],
    correction_events: list[dict[str, object]],
    refill_events: list[dict[str, object]],
    sources: dict[tuple[str, str], str],
    filter_events: list[dict[str, object]] | None = None,
    second_refill_events: list[dict[str, object]] | None = None,
    pre_round2_prune_events: list[dict[str, object]] | None = None,
    post_round2_prune_events: list[dict[str, object]] | None = None,
) -> dict[str, str]:
    corrections_by_chr: dict[str, list[dict[str, object]]] = defaultdict(list)
    for event in correction_events:
        if event["status"] in {"accepted", "superseded"}:
            corrections_by_chr[str(event["chr"])].append(event)
    corrected: dict[str, str] = {}
    for chromosome, sequence in input_records.items():
        cursor = 0
        parts: list[str] = []
        for event in sorted(corrections_by_chr.get(chromosome, []), key=lambda row: int(row["edit"]["input_start"])):
            start0 = int(event["edit"]["input_start"]) - 1
            end0 = int(event["edit"]["input_end"])
            if start0 < cursor or end0 < start0:
                fail(f"overlapping Step2 correction replay edits for {chromosome}")
            parts.append(sequence[cursor:start0])
            parts.append("N" * int(event["edit"]["replacement_length"]))
            cursor = end0
        parts.append(sequence[cursor:])
        corrected[chromosome] = "".join(parts)
    def replay_refills(
        records: dict[str, str],
        events: list[dict[str, object]],
    ) -> dict[str, str]:
        refill_by_chr: dict[str, list[dict[str, object]]] = defaultdict(list)
        for event in events:
            if event["status"] in {"accepted", "superseded"}:
                refill_by_chr[str(event["chr"])].append(event)
        output: dict[str, str] = {}
        for chromosome, sequence in records.items():
            cursor = 0
            parts = []
            for event in sorted(
                refill_by_chr.get(chromosome, []),
                key=lambda row: int(row["edit"]["input_start"]),
            ):
                start0 = int(event["edit"]["input_start"]) - 1
                end0 = int(event["edit"]["input_end"])
                if start0 < cursor or end0 < start0:
                    fail(f"overlapping Step2 refill replay edits for {chromosome}")
                parts.append(sequence[cursor:start0])
                source = event["source"]
                replacement = sources[(source["dataset"], source["contig"])][
                    int(source["start"]) - 1 : int(source["end"])
                ]
                if source["orientation"] == "-":
                    replacement = reverse_complement(replacement)
                if sha256_bytes(replacement.encode("ascii")) != event["edit"]["replacement_sequence_sha256"]:
                    fail(f"Step2 refill replacement checksum mismatch: {event['event_id']}")
                parts.append(replacement)
                cursor = end0
            parts.append(sequence[cursor:])
            output[chromosome] = "".join(parts)
        return output

    round1 = replay_refills(corrected, refill_events)
    filtered = (
        replay_filter_records(round1, filter_events)
        if filter_events is not None
        else round1
    )
    if pre_round2_prune_events:
        filtered = replay_micro_fragment_prune_records(filtered, pre_round2_prune_events)
    round2 = replay_refills(filtered, second_refill_events or [])
    if post_round2_prune_events:
        round2 = replay_micro_fragment_prune_records(round2, post_round2_prune_events)
    return round2



def mark_refills_removed_by_filter(
    refill_events: list[dict[str, object]],
    filter_events: list[dict[str, object]],
    refill_usage: list[dict[str, object]],
    refill_evidence: list[dict[str, object]],
) -> None:
    filter_by_chr = {
        str(event["chr"]): event
        for event in filter_events
        if event["status"] == "accepted"
    }
    superseded: dict[str, str] = {}
    for event in refill_events:
        if event["status"] != "accepted":
            continue
        filter_event = filter_by_chr.get(str(event["chr"]))
        if filter_event is None:
            continue
        start, end = int(event["q_after"]["start"]), int(event["q_after"]["end"])
        if not any(
            intervals_overlap(start, end, int(left), int(right))
            for left, right in filter_event["edit"]["removed_intervals"]
        ):
            continue
        event["status"] = "superseded"
        event["reason"] = "accepted_then_removed_by_step2_filter"
        event["superseded_by_event_id"] = filter_event["event_id"]
        event["final_path_segment_id"] = ""
        filter_event.setdefault("superseded_event_ids", []).append(event["event_id"])
        superseded[str(event["event_id"])] = str(filter_event["event_id"])
    if not superseded:
        return
    superseded_evidence = {
        str(evidence_id)
        for event in refill_events
        if event.get("event_id") in superseded
        for evidence_id in event["evidence_ids"]
    }
    for row in refill_evidence:
        if row["evidence_id"] in superseded_evidence:
            row["status"] = "superseded"
    for row in refill_usage:
        if row["event_id"] not in superseded:
            continue
        if row["status"] == "consumed":
            row["status"] = "superseded"
        row["final_path_segment_id"] = ""
        row["reason"] = "accepted_then_removed_by_step2_filter"



def finalize_step2_public_coordinates(
    events: list[dict[str, object]],
    q1_records: dict[str, str],
    q2_records: dict[str, str],
    q1_sha256: str,
    q2_sha256: str,
    output_paths: dict[str, list[dict[str, object]]],
) -> None:
    gap_coordinates = final_gap_coordinates(output_paths)
    evidence_coordinates: dict[str, tuple[int, int]] = {}
    for path in output_paths.values():
        cursor = 0
        for segment in path:
            segment_end = cursor + int(segment["length"])
            for evidence_id in segment.get("evidence_ids", []):
                evidence_coordinates[str(evidence_id)] = (cursor + 1, segment_end)
            cursor = segment_end
    for event in events:
        chromosome = str(event["chr"])
        q1_length = len(q1_records[chromosome])
        q2_length = len(q2_records[chromosome])
        if event["action"] == "filter_component":
            event["q_before"] = {
                "version": "q1",
                "start": 1,
                "end": q1_length,
                "sha256": q1_sha256,
            }
            q_after = (1, q2_length)
            projection = "whole_chromosome_filter"
        else:
            event["q_before"]["version"] = "q1"
            event["q_before"]["sha256"] = q1_sha256
            event["q_before"]["start"] = min(
                max(1, int(event["q_before"]["start"])), q1_length
            )
            event["q_before"]["end"] = min(
                max(int(event["q_before"]["start"]), int(event["q_before"]["end"])),
                q1_length,
            )
            q_after = next(
                (
                    evidence_coordinates[str(evidence_id)]
                    for evidence_id in event["evidence_ids"]
                    if str(evidence_id) in evidence_coordinates
                ),
                None,
            )
            if q_after is not None:
                projection = "final_path_evidence_segment"
            elif str(event["object_id"]) in gap_coordinates:
                q_after = gap_coordinates[str(event["object_id"])]
                projection = "surviving_origin_gap"
            else:
                point = min(max(1, int(event["q_before"]["start"])), q2_length)
                q_after = (point, point)
                projection = "resolved_or_removed_boundary"
        event["q_after"] = {
            "version": "q2",
            "start": int(q_after[0]),
            "end": int(q_after[1]),
            "sha256": q2_sha256,
        }
        event["q_after_projection"] = projection



def reference_alignment_target(
    server_dir: Path,
) -> tuple[dict[str, str], list[dict[str, str]], dict[str, int]]:
    from .reference_locality import reference_lengths
    try:
        from runtime_verification import load_donor_freeze_seal, resolve_sealed_sha256
    except ModuleNotFoundError:
        from ..runtime_verification import load_donor_freeze_seal, resolve_sealed_sha256

    reference = read_single(
        workspace_join(server_dir, "metadata/reference.tsv"),
        ["reference_name", "species_name", "assembly_label", "fasta_relpath", "fai_relpath"],
    )
    ref_path = workspace_join(server_dir, reference["fasta_relpath"])
    lengths = reference_lengths(ref_path)
    seal = load_donor_freeze_seal(server_dir, hasher=sha256_file)
    target = {
        "donor_set_id": f"reference:{reference['reference_name']}",
        "fasta_relpath": reference["fasta_relpath"],
        "fasta_sha256": resolve_sealed_sha256(ref_path, seal=seal, hasher=sha256_file),
    }
    members = [
        {
            "member_id": f"reference:{name}",
            "dataset_name": "__reference__",
            "contig_name": name,
            "source_start": "1",
            "source_end": str(length),
            "orientation": "+",
            "fasta_record_name": name,
        }
        for name, length in lengths.items()
    ]
    return target, members, lengths



def run_step2(
    server_dir: Path,
    run_id: str,
    chromosome_order: list[str],
    input_paths: dict[str, list[dict[str, object]]],
    input_records: dict[str, str],
    input_q_rows: list[dict[str, object]],
    donor_set: dict[str, str],
    donor_members: list[dict[str, str]],
    assignments: dict[tuple[str, str], str],
    sources: dict[tuple[str, str], str],
    primary_dataset: str,
    consumed: list[dict[str, object]],
    tools: dict[str, dict[str, str]],
    minimap: dict[str, str],
    threads: int,
    repair_mode: str = DEFAULT_REPAIR_MODE,
    refill_max_length: int = REFILL_MAX_LENGTH,
    mummer_scope: str = DEFAULT_MUMMER_SCOPE,
    execution_profile: str = DEFAULT_EXECUTION_PROFILE,
    source_authorization=None,
    reads_assay: dict | None = None,
) -> tuple[dict[str, object], bool]:
    stage = "step2"
    authorization = source_authorization or SourceAuthorization.load(server_dir, sources, stage="step2")
    stage0_mask = None
    if authorization.assignment_policy:
        stage0_mask = load_published_suppression(server_dir, donor_set["donor_set_id"], authorization, through="step1")
        authorization.assignment_policy.paths = input_paths
    authorization.validate_paths(input_paths)
    if refill_max_length < 1:
        fail("max-fill must be a positive integer")
    if repair_mode not in REPAIR_MODES:
        fail(f"unsupported Step2 repair mode: {repair_mode}")
    if mummer_scope not in MUMMER_SCOPES:
        fail(f"unsupported MUMmer scope: {mummer_scope}")
    from .stage_metadata import published_stage_row, trust_upstream
    try:
        from runtime_verification import load_stage_checkpoint_seal, resolve_sealed_sha256
    except ModuleNotFoundError:
        from ..runtime_verification import load_stage_checkpoint_seal, resolve_sealed_sha256
    q1_path = workspace_join(server_dir, "grt/q/q1.fa")
    if trust_upstream():
        q_input_sha256 = published_stage_row(server_dir, "step1", donor_set["donor_set_id"])["q_output_sha256"]
    else:
        step1_seal = load_stage_checkpoint_seal(server_dir, "step1", hasher=sha256_file)
        q_input_sha256 = resolve_sealed_sha256(q1_path, seal=step1_seal, hasher=sha256_file)
    if execution_profile not in EXECUTION_PROFILES:
        fail(f"unsupported execution profile: {execution_profile}")
    fingerprint_payload = {
        "workflow": WORKFLOW,
        "engine_version": ENGINE_VERSION,
        "engine_sha256": ENGINE_SHA256,
        "stage": stage,
        "source_authorization": authorization.fingerprint,
        **({"dovetail_competition": DOVETAIL_COMPETITION} if authorization.assignment_policy else {}),
        **({"stage0_mask_sha256": stage0_mask} if stage0_mask is not None else {}),
        **({"assignment_policy": authorization.assignment_policy.binding, "assignment_proof_inputs": authorization.assignment_policy.input_identity} if authorization.assignment_policy else {}),
        **({"reference_locality": locality} if (locality := locality_identity(authorization.assignment_policy)) else {}),
        "q_version": "q1",
        "q_source_sha256": q_input_sha256,
        "q_segments_sha256": json_hash(input_q_rows),
        "donor_set_id": donor_set["donor_set_id"],
        "donor_target_sha256": donor_set["fasta_sha256"],
        "donor_fragment_index_sha256": sha256_file(
            workspace_join(server_dir, "metadata/grt_donor_fragments.tsv")
        ),
        "structural_target": {
            "kind": "ordinary_donor",
            "target_id": donor_set["donor_set_id"],
            "target_relpath": donor_set["fasta_relpath"],
            "target_sha256": donor_set["fasta_sha256"],
        },
        "tools": {name: command_identity(value) for name, value in {**tools, "minimap2": minimap}.items()},
        "mummer_parameters": lgz_mummer_parameters(threads),
        "mummer_scope": mummer_scope,
        "window_policy": WINDOW_POLICY if mummer_scope == "gap-screen" else None,
        **step12_screen_aligner_fingerprint(mummer_scope, donor_members, minimap),
        "execution_profile": execution_profile,
        "execution_helper_sha256": EXECUTION_HELPER_SHA256 if execution_profile == "optimized" else None,
        "correction_parameters": {
            "repair_mode": repair_mode,
            "max_search_distance": CORRECTION_SEARCH_RANGE,
            "normalized_gap_length": NORMALIZED_GAP_LENGTH,
            "reference_overlap_margin": CORRECTION_MARGIN,
            "any_reference_overlap_is_type5": True,
            "large_edit_bp": CORRECTION_LARGE_EDIT_BP,
            "max_overlap_edit_ratio": CORRECTION_MAX_OVERLAP_EDIT_RATIO,
            "source_structural_support": SOURCE_SUPPORT_POLICY,
            "direct_source_overlap": {
                "minimum_bp": PRIMARY_OVERLAP_MIN_BP,
                "maximum_bp": PRIMARY_OVERLAP_MAX_BP,
                "maximum_left_trim": 0,
                "policy": PRIMARY_OVERLAP_POLICY,
                "matching": "exact_oriented_suffix_prefix",
                "support_sequence_inserted": False,
            },
        },
        "refill_storage": "indexed_alternatives_v1",
        "reads_flank_trims": assay_trims(reads_assay),
        **({"reads_sources": reads_sources_fingerprint(server_dir)} if reads_assay is None and has_raw_reads(server_dir) else {}),
        "flank_policy": "clip_adjacent_n100_v1",
        "refill_parameters": {
            "preset": MINIMAP_PRESET,
            "keep_all_chains": True,
            "min_alignment": REFILL_MIN_ALIGNMENT,
            "min_identity": REFILL_MIN_IDENTITY,
            "admission": REFILL_ADMISSION,
            "reanchor": REANCHOR_POLICY,
            "ranking": REFILL_RANKING,
            "locality": "anchor_hull_and_insert_screen_v3",
            "max_fill_length": refill_max_length,
            "rounds": 2,
            "post_round1_filter_min_component_length": MIN_COMPONENT_LENGTH,
            "q0_filter_protection": "frozen_source_intersections_v1" if authorization.q0_intervals else "no_selection_proof",
            "post_round1_filter_connector_length": FILTER_CONNECTOR_LENGTH,
        },
        "isolated_micro_fragment_prune": {
            "policy": ISOLATED_MICRO_FRAGMENT_PRUNE_POLICY,
            "min_bp": MIN_ISOLATED_MICRO_FRAGMENT_BP,
            "connector_length": FILTER_CONNECTOR_LENGTH,
            "passes": ["pre_round2", "post_round2"],
            "protection": "projected_q0_intersections_v2",
        },
        "consumed_intervals_sha256": json_hash(consumed),
    }
    fingerprint = json_hash(fingerprint_payload)
    cached = checkpoint_result(server_dir, stage, fingerprint)
    if cached is not None:
        if authorization.assignment_policy:
            authorization.assignment_policy.verify_cached_evidence("step2")
        print(f"LGZ step2 cache hit: {fingerprint}")
        return cached, True
    invalidate_step12_from(server_dir, stage)
    artifact_relpath = "grt/evidence/step2"
    artifact_dir = workspace_join(server_dir, artifact_relpath)
    artifact_dir.parent.mkdir(parents=True, exist_ok=True)
    temporary = Path(tempfile.mkdtemp(prefix=".step2.", dir=artifact_dir.parent))
    q_output_temporary = workspace_join(server_dir, f"grt/q/.q2.fa.tmp.{os.getpid()}")
    try:
        donor_records = (LazyDonorRecords(sources, donor_members) if isinstance(sources, IndexedSourceCatalog) else
                         {r["fasta_record_name"]: sources[r["dataset_name"], r["contig_name"]] for r in donor_members})
        members_by_record = {row["fasta_record_name"]: row for row in donor_members}
        fragment_rows = [
            row
            for row in read_tsv(
                workspace_join(server_dir, "metadata/grt_donor_fragments.tsv"),
                DONOR_FRAGMENT_FIELDS,
            )
            if row["donor_set_id"] == donor_set["donor_set_id"]
        ]
        def overlap_support():
            return OverlapSupport(sources, ReferenceSupport(authorization.reference_placements,
                                  authority=authorization.fingerprint, fences=authorization.fences))

        def resolve_fences(chromosome, rows):
            clipped = fenced_edge_rows(rows, authorization.fences)
            if not clipped:
                return set()
            gaps = gap_objects(chromosome, "q1", input_records[chromosome])
            structural = build_structural_pool(gaps, rows, members_by_record, repair_mode,
                input_paths=input_paths, sources=sources, input_records=input_records,
                use_index=execution_profile == 'optimized', overlap_support=overlap_support(), assignment_policy=authorization.assignment_policy)
            reject_candidates_spanning_other_gaps(structural, gaps)
            annotate_candidate_fragments(structural, donor_members, fragment_rows)
            needed = fence_resolution_partitions(structural, clipped)
            return needed

        policy = authorization.assignment_policy
        if policy is not None and policy.locality_active:
            (temporary / LOCALITY_NAME).write_bytes(policy.locality().payload)
        donor_scope = build_donor_scope(policy, donor_members, chromosome_order, input_paths)
        if donor_scope is not None:
            atomic_write_json(temporary / "donor_pools.json", {**donor_scope.identity(), "pools": {
                chrom: sorted(pool) for chrom, pool in sorted(donor_scope.pools.items())}})
        alignments, mummer_identities, mummer_tasks = collect_mummer(
            server_dir,
            temporary,
            artifact_relpath,
            stage,
            q_input_sha256,
            chromosome_order,
            input_records,
            input_q_rows,
            donor_set,
            donor_members,
            tools,
            threads,
            loaded_target_records=donor_records, resolve_fences=resolve_fences if authorization.fences else None,
            resolution_context=fingerprint if authorization.fences else None,
            mummer_scope=mummer_scope,
            execution_profile=execution_profile,
            donor_scope=donor_scope,
            minimap_tool=minimap,
        )
        gaps = [gap for chromosome in chromosome_order for gap in gap_objects(chromosome, "q1", input_records[chromosome])]
        correction_candidates = build_structural_pool(gaps, alignments, members_by_record, repair_mode,
            use_index=execution_profile == 'optimized', input_paths=input_paths, sources=sources,
            input_records=input_records, overlap_support=overlap_support(), assignment_policy=authorization.assignment_policy)
        reject_candidates_spanning_other_gaps(correction_candidates, gaps)
        annotate_candidate_fragments(
            correction_candidates, donor_members, fragment_rows
        )
        ineligible = [row for row in correction_candidates if not row.get("eligible", True)]
        eligible = [row for row in correction_candidates if row.get("eligible", True)]
        for candidate in correction_candidates:
            candidate["interval_edit_kind"] = "remove"
        correction_candidates = [*arbitrate(
            eligible, consumed,
            source_guard=authorization.frame(input_paths, donor_set["donor_set_id"], "q1"),
        ), *ineligible]
        correction_usage = correction_usage_rows(run_id, donor_set["donor_set_id"], correction_candidates)
        correction_evidence: list[dict[str, object]] = []
        for candidate in correction_candidates:
            evidence_id = stable_id("ev-step2-correction", candidate["candidate_id"], 22)
            candidate["evidence_id"] = evidence_id
            candidate["evidence_ids"] = [evidence_id]
            identity, projection = mummer_evidence(mummer_identities[str(candidate["chr"])], candidate)
            screen_tool, screen_version, screen_preset, screen_params = mummer_screen_provenance(
                identity, projection, tools, minimap, threads
            )
            correction_evidence.append(evidence_row(
                    evidence_id=evidence_id,
                    stage="step2",
                    evidence_type="mummer_structural_correction",
                    status=str(candidate["outcome"]),
                    q_version="q1",
                    q_source_sha256=q_input_sha256,
                    query_relpath=identity["query_relpath"],
                    query_sha256=identity["query_sha256"],
                    donor_set_id=donor_set["donor_set_id"],
                    target_relpath=donor_set["fasta_relpath"],
                    target_sha256=donor_set["fasta_sha256"],
                    candidate=candidate,
                    tool=screen_tool,
                    tool_version=screen_version,
                    preset=screen_preset,
                    parameters={
                        **screen_params,
                        **fingerprint_payload["correction_parameters"], **projection,
                        "source_structural_support": candidate.get("source_structural_support"),
                        "source_overlap_support": candidate.get("source_overlap_support"),
                        "classification": {
                            "error_type": candidate.get("error_type", "unknown"),
                            "error_subtype": candidate.get("error_subtype", "unspecified"),
                            "features": candidate.get("error_features", []),
                            "confidence": candidate.get("confidence", "low"),
                            "confidence_score": candidate.get("confidence_score", 0.0),
                            "gap_in_error_region": bool(candidate.get("gap_in_error_region", False)),
                        },
                    },
                    raw_relpath=identity["coords_relpath"],
                    raw_sha256=identity["coords_sha256"],
                    coordinate_system="mummer_1_based_closed",
                ))
        accepted_correction_intervals = [
            {
                "candidate_id": row["candidate_id"],
                "source_dataset": row["source_dataset"],
                "source_contig": row["source_contig"],
                "source_start": row["source_start"],
                "source_end": row["source_end"],
                "stage": "step2",
            }
            for row in correction_candidates
            if row["outcome"] == "accepted" and row.get("source_consumable", True)
        ]
        corrected_paths, corrected_records, correction_prototypes, gap_origins = apply_corrections(
            chromosome_order,
            input_paths,
            input_records,
            gaps,
            correction_candidates,
            sources,
        )
        authorization.validate_paths(corrected_paths)
        write_fasta(
            temporary / "corrected.fa",
            [(chromosome, corrected_records[chromosome]) for chromosome in chromosome_order],
        )
        internal_q_rows = q_rows_for_paths("q1_corrected", chromosome_order, corrected_paths)
        # Write directly to the disk-backed, unpublished stage directory, never TMPDIR.
        rejection_table = RejectionTable(REJECTION_FIELDS, temporary / "refill_rejections.tsv", compact=True)
        chromosome_sha256_cache = {}
        raw_round1 = {}
        corrected_origins = frozenset(
            origin["object_id"] for origin in gap_origins.values()
            if origin.get("correction_candidate_id") and not origin.get("coalesced_object_ids")
        )
        reads_bundle = {
            "schema": READS_ASSAY_SCHEMA,
            "reads_present": bool(reads_assay and reads_assay.get("reads_present")),
            "flank_trims": dict(reads_assay.get("flank_trims", {})) if isinstance(reads_assay, dict) else {},
            "splice_support": dict(reads_assay.get("splice_support", {})) if isinstance(reads_assay, dict) else {},
            "reads_flank_trims": assay_trims(reads_assay),
        }
        assay_cache = {}
        highcopy = defaultdict(list) if getattr(authorization.assignment_policy, "locality_active", False) else None
        first_spool = RefillSpool(temporary, donor_members, fragment_rows)
        guard = authorization.frame(corrected_paths, donor_set["donor_set_id"], "q1_corrected")
        corrected_gaps, refill_candidates, refill_artifacts, _ = run_refill_alignment(
            server_dir,
            temporary,
            artifact_relpath,
            q_input_sha256,
            chromosome_order,
            corrected_records,
            internal_q_rows,
            donor_set,
            donor_members,
            minimap,
            threads,
            working_paths=corrected_paths, reads_assay=reads_assay,
            reads_bundle=reads_bundle, assay_cache=assay_cache,
            candidate_sink=first_spool, highcopy=highcopy, round_name="round1", assignment_policy=authorization.assignment_policy,
            resolve_origins=lambda rows: attach_gap_origins(rows, gap_origins), corrected_origins=corrected_origins,
            loaded_donor_records=donor_records,
            rejection_table=rejection_table,
            max_fill_length=refill_max_length,
            execution_profile=execution_profile,
            chromosome_sha256_cache=chromosome_sha256_cache, raw_round1=raw_round1,
        )
        annotate_gap_path_origins(corrected_paths, corrected_gaps)
        refill_candidates, refill_evidence = _compact_round(
            first_spool, corrected_gaps, guard, rejection_table, temporary, "round1", run_id,
            donor_records, refill_artifacts, fingerprint_payload["refill_parameters"], donor_set, minimap, q_input_sha256,
        )
        round1_paths, round1_records, refill_events, refill_usage, refill_attempts = apply_round(
            run_id,
            "step2",
            "q1",
            "q2",
            chromosome_order,
            corrected_paths,
            corrected_records,
            corrected_gaps,
            refill_candidates,
            assignments,
            q_input_sha256,
            sources,
            action="refill",
        )
        authorization.validate_paths(round1_paths)
        for row in refill_usage:
            row["donor_set_id"] = donor_set["donor_set_id"]
        refill_by_origin_round1 = finalize_refill_origins(
            refill_events, corrected_gaps
        )
        filter_paths_result, filter_records, filter_events = apply_filter(
            run_id,
            chromosome_order,
            round1_paths,
            round1_records,
            q_input_sha256,
            sources,
            stage="step2",
            q_input_version="q1",
            q_output_version="q2",
            protected_intervals=authorization.protected_query_intervals(round1_paths),
            protection_identity=authorization.fingerprint if authorization.q0_intervals else "",
        )
        authorization.validate_paths(filter_paths_result)
        mark_refills_removed_by_filter(
            refill_events,
            filter_events,
            refill_usage,
            refill_evidence,
        )
        (
            pre_round2_paths,
            pre_round2_records,
            pre_round2_prune_events,
        ) = prune_isolated_micro_fragments(
            run_id,
            chromosome_order,
            filter_paths_result,
            filter_records,
            q_input_sha256,
            sources,
            pass_name="pre_round2",
            protected_intervals=authorization.protected_query_intervals(filter_paths_result),
            stage="step2",
            q_input_version="q1",
            q_output_version="q2",
        )
        if pre_round2_prune_events:
            authorization.validate_paths(pre_round2_paths)
            pruned_pre_count = sum(
                len(event["edit"]["pruned_micro_fragments"])
                for event in pre_round2_prune_events
            )
            print(
                f"LGZ step2 micro-fragment prune pre_round2: pruned={pruned_pre_count}, "
                f"chromosomes={len(pre_round2_prune_events)}",
                flush=True,
            )

        filtered_q_rows = q_rows_for_paths(
            "q1_corrected_filtered", chromosome_order, pre_round2_paths
        )
        modified_between_rounds = (
            {str(event["chr"]) for event in refill_events if event["status"] == "accepted"}
            | {str(event["chr"]) for event in filter_events if event["status"] == "accepted"}
            | {str(event["chr"]) for event in pre_round2_prune_events}
        )
        for chromosome in chromosome_order:
            if chromosome in modified_between_rounds:
                continue
            old_seq = corrected_records[chromosome]
            new_seq = pre_round2_records[chromosome]
            old_key = (chromosome, id(old_seq), len(old_seq))
            if old_key in chromosome_sha256_cache and len(new_seq) == len(old_seq):
                chromosome_sha256_cache[(chromosome, id(new_seq), len(new_seq))] = (
                    chromosome_sha256_cache[old_key]
                )
        second_spool = RefillSpool(temporary, donor_members, fragment_rows)
        guard = authorization.frame(pre_round2_paths, donor_set["donor_set_id"], "q1_corrected_filtered")
        (
            round2_gaps,
            round2_candidates,
            round2_artifacts,
            _,
        ) = run_refill_alignment(
            server_dir,
            temporary,
            artifact_relpath,
            q_input_sha256,
            chromosome_order,
            pre_round2_records,
            filtered_q_rows,
            donor_set,
            donor_members,
            minimap,
            threads,
            unchanged_round=not modified_between_rounds,
            working_paths=pre_round2_paths, reads_assay=reads_assay,
            reads_bundle=reads_bundle, assay_cache=assay_cache,
            candidate_sink=second_spool, highcopy=highcopy, round_name="round2", assignment_policy=authorization.assignment_policy,
            resolve_origins=lambda rows: attach_gap_origins_from_paths(pre_round2_paths, rows, gaps),
            corrected_origins=corrected_origins,
            loaded_donor_records=donor_records,
            rejection_table=rejection_table,
            max_fill_length=refill_max_length,
            execution_profile=execution_profile,
            chromosome_sha256_cache=chromosome_sha256_cache, raw_round1=raw_round1,
        )
        round2_candidates, round2_evidence = _compact_round(
            second_spool, round2_gaps, guard, rejection_table, temporary, "round2", run_id,
            donor_records, round2_artifacts, fingerprint_payload["refill_parameters"], donor_set, minimap, q_input_sha256,
        )
        if reads_bundle["reads_flank_trims"] or reads_bundle["splice_support"]:
            (temporary / "reads_assay.json").write_text(
                canonical_json(reads_bundle) + "\n", encoding="utf-8", newline=""
            )
        (
            output_paths,
            output_records,
            round2_events,
            round2_usage,
            round2_attempts,
        ) = apply_round(
            run_id,
            "step2",
            "q1",
            "q2",
            chromosome_order,
            pre_round2_paths,
            pre_round2_records,
            round2_gaps,
            round2_candidates,
            assignments,
            q_input_sha256,
            sources,
            action="refill",
        )
        authorization.validate_paths(output_paths)
        for row in round2_usage:
            row["donor_set_id"] = donor_set["donor_set_id"]
        refill_by_origin_round2 = finalize_refill_origins(
            round2_events, round2_gaps
        )
        if any(event["status"] == "accepted" for event in round2_events):
            (
                output_paths,
                output_records,
                post_round2_prune_events,
            ) = prune_isolated_micro_fragments(
                run_id,
                chromosome_order,
                output_paths,
                output_records,
                q_input_sha256,
                sources,
                pass_name="post_round2",
                protected_intervals=authorization.protected_query_intervals(output_paths),
                stage="step2",
                q_input_version="q1",
                q_output_version="q2",
            )
        else:
            post_round2_prune_events = []
        if post_round2_prune_events:
            authorization.validate_paths(output_paths)
            mark_refills_removed_by_filter(
                round2_events,
                post_round2_prune_events,
                round2_usage,
                round2_evidence,
            )
            pruned_post_count = sum(
                len(event["edit"]["pruned_micro_fragments"])
                for event in post_round2_prune_events
            )
            print(
                f"LGZ step2 micro-fragment prune post_round2: pruned={pruned_post_count}, "
                f"chromosomes={len(post_round2_prune_events)}",
                flush=True,
            )
        late_events, late_evidence = [], []
        if authorization.assignment_policy:
            excluded = {str(c["object_id"]) for c in correction_candidates if c["outcome"] == "accepted"}
            for gs, cs in ((corrected_gaps, refill_candidates), (round2_gaps, round2_candidates)):
                accepted = {str(c["object_id"]) for c in cs if c["outcome"] == "accepted"}
                for g in gs:
                    if str(g["object_id"]) in accepted:
                        excluded.add(str(g["origin"]["object_id"]))
                        excluded.update(str(cid) for cid in g["origin"].get("coalesced_object_ids", []))
            for pe in (*pre_round2_prune_events, *post_round2_prune_events):
                for frag in pe["edit"]["pruned_micro_fragments"]:
                    excluded.update(str(cid) for cid in frag.get("merged_origin_object_ids", []))
            late_events, late_evidence = late_dovetails(
                server_dir,
                temporary,
                run_id,
                output_paths,
                input_paths,
                gaps,
                excluded,
                sources,
                minimap,
                authorization,
                threads=execution_threads(threads),
            )
            for chrom in {e["chr"] for e in late_events}:
                output_records[chrom] = path_sequence(output_paths[chrom], sources)
            authorization.validate_paths(output_paths)
        q_output_sha256 = write_fasta_and_sha256(
            q_output_temporary,
            [(chromosome, output_records[chromosome]) for chromosome in chromosome_order],
        )
        from .highcopy_fallback import collect_highcopy_fallbacks, SIDECAR
        atomic_write_json(temporary / SIDECAR, collect_highcopy_fallbacks(
            highcopy, output_paths, output_records, members_by_record, donor_records,
            authorization.assignment_policy, refill_max_length, q_output_sha256))
        refill_by_origin = dict(refill_by_origin_round1)
        for object_id, event in refill_by_origin_round2.items():
            if (
                event["status"] == "accepted"
                or object_id not in refill_by_origin
                or refill_by_origin[object_id]["status"] != "accepted"
            ):
                refill_by_origin[object_id] = event
        refill_object_by_corrected = {
            str(gap["object_id"]): str(gap["origin"]["object_id"])
            for gap in corrected_gaps
        }
        for attempt in refill_attempts:
            attempt["candidate_count"] = first_spool.counts[attempt["object_id"]]
            attempt["object_id"] = refill_object_by_corrected[str(attempt["object_id"])]
        round2_object_by_filtered = {
            str(gap["object_id"]): str(gap["origin"]["object_id"])
            for gap in round2_gaps
        }
        for attempt in round2_attempts:
            attempt["candidate_count"] = second_spool.counts[attempt["object_id"]]
            attempt["object_id"] = round2_object_by_filtered[str(attempt["object_id"])]
        correction_events, correction_attempts = build_correction_events(
            run_id,
            q_input_sha256,
            q_output_sha256,
            gaps,
            corrected_gaps,
            correction_candidates,
            correction_prototypes,
            refill_events,
            refill_by_origin,
            assignments,
        )
        superseded_ids = {
            event["event_id"] for event in correction_events if event["status"] == "superseded"
        }
        for row in correction_usage:
            if row["event_id"] in superseded_ids and row["status"] == "accepted":
                row["status"] = "superseded"
                row["reason"] = "correction_superseded_by_refill"
        superseded_evidence = {
            evidence_id
            for event in correction_events
            if event["status"] == "superseded"
            for evidence_id in event["evidence_ids"]
        }
        for row in correction_evidence:
            if row["evidence_id"] in superseded_evidence:
                row["status"] = "superseded"
        retained_events = reconcile_refill_rounds(
            chromosome_order, round1_paths, output_paths, q_output_sha256,
            refill_events, refill_usage, refill_evidence, round2_events, round2_usage,
            extra_following_events=[*pre_round2_prune_events, *post_round2_prune_events],
        )
        events = [
            *correction_events,
            *refill_events,
            *filter_events,
            *pre_round2_prune_events,
            *round2_events,
            *post_round2_prune_events,
            *retained_events,
        ]
        flatten_event_supersession(events)
        attempts = [
            *correction_attempts,
            *refill_attempts,
            *round2_attempts,
        ]
        usage_rows = [
            *correction_usage,
            *refill_usage,
            *round2_usage,
        ]
        evidence_rows = [
            *correction_evidence,
            *refill_evidence,
            *round2_evidence,
        ]
        finalize_step2_public_coordinates(
            events,
            input_records,
            output_records,
            q_input_sha256,
            q_output_sha256,
            output_paths,
        )
        replayed = replay_step2(
            input_records,
            correction_events,
            refill_events,
            sources,
            filter_events,
            round2_events,
            pre_round2_prune_events=pre_round2_prune_events,
            post_round2_prune_events=post_round2_prune_events,
        )
        suppressed = []
        for event, evidence in zip(late_events, late_evidence, strict=True):
            edit = event["edit"]
            chrom = event["chr"]
            before = replayed[chrom]
            a, b = edit["input_start"] - 1, edit["input_end"]
            removed = event["suppressed"]
            seq = sources[removed["dataset"], removed["contig"]][removed["start"] : removed["end"]]
            witness = json.loads((temporary / "dovetail" / event["object_id"] / "witness.json").read_bytes())
            if witness["right"]["orientation"] == "-":
                seq = reverse_complement(seq)
            if before[a:b] != "N" * 100 + seq:
                fail("late dovetail deletion does not replay on the post-refill sequence")
            replayed[chrom] = before[:a] + before[b:]
            event["q_before"]["sha256"] = q_input_sha256
            event["q_after"]["sha256"] = q_output_sha256
            evidence["q_source_sha256"] = q_input_sha256
            suppressed.append(
                dict(**removed, event_id=event["event_id"], witness_sha256=evidence["raw_artifact_sha256"])
            )
        if replayed != output_records:
            fail("Step2 accepted events do not deterministically reconstruct q2")
        if authorization.assignment_policy:
            atomic_write_json(temporary / "suppressed_overlap_intervals.json", suppressed)
        events.extend(late_events)
        evidence_rows.extend(late_evidence)
        if late_events:
            resolved = {e["object_id"]: e for e in late_events}
            for attempt in attempts:
                if attempt["object_id"] in resolved and attempt["status"] == "unresolved":
                    attempt.update(status='accepted',accepted_event_id=resolved[attempt['object_id']]['event_id'],reason='step2_guideless_dovetail_v1')
        q_rows = q_rows_for_paths("q2", chromosome_order, output_paths)
        classification_rows = [
            {
                "chr": row["chr"],
                "object_id": row["object_id"],
                "candidate_id": row["candidate_id"],
                "error_type": row.get("error_type", "unknown"),
                "error_subtype": row.get("error_subtype", "unspecified"),
                "error_features_json": canonical_json(row.get("error_features", [])),
                "confidence": row.get("confidence", "low"),
                "confidence_score": f"{float(row.get('confidence_score', 0.0)):.9f}",
                "gap_in_error_region": str(bool(row.get("gap_in_error_region", False))).lower(),
                "repair_mode": row.get("repair_mode", repair_mode),
                "repair_reason": row.get("repair_reason", ""),
                "outcome": row.get("outcome", "rejected"),
                "event_id": row.get("event_id", ""),
                "fragment_id": row.get("fragment_id", ""),
                "donor_reuse": str(bool(row.get("donor_reuse", False))).lower(),
                "donor_reuse_of": row.get("donor_reuse_of", ""),
            }
            for row in correction_candidates
        ]
        write_tsv(temporary / "correction_candidates.tsv", CANDIDATE_FIELDS, candidate_table_rows(correction_candidates))
        write_tsv(
            temporary / "classifications.tsv",
            CLASSIFICATION_FIELDS,
            classification_rows,
        )
        write_tsv(
            temporary / "refill_candidates.tsv",
            CANDIDATE_FIELDS,
            candidate_table_rows(chain(refill_candidates, round2_candidates)),
        )
        write_tsv(
            temporary / "refill_round1_candidates.tsv",
            CANDIDATE_FIELDS,
            candidate_table_rows(refill_candidates),
        )
        write_tsv(
            temporary / "refill_round2_candidates.tsv",
            CANDIDATE_FIELDS,
            candidate_table_rows(round2_candidates),
        )
        write_tsv(temporary / "q_segments.tsv", Q_SEGMENT_FIELDS, q_rows)
        if authorization.assignment_policy:
            from .donor_assignment_policy import audit_rows

            atomic_write_json(temporary/'assignment_decisions.json', audit_rows([*correction_candidates, *refill_candidates, *round2_candidates]))
        attach_authorizations(evidence_rows, [*correction_candidates, *refill_candidates, *round2_candidates])
        write_tsv(temporary / "evidence.tsv", EVIDENCE_FIELDS, evidence_rows)
        write_tsv(temporary / "usage.tsv", USAGE_FIELDS, usage_rows)
        write_tsv(temporary / "gap_attempts.tsv", ATTEMPT_FIELDS, attempts)
        write_jsonl(temporary / "events.jsonl", events)
        accepted_intervals = [
            *accepted_correction_intervals,
            *[
                {
                    "candidate_id": row["candidate_id"],
                    "source_dataset": row["source_dataset"],
                    "source_contig": row["source_contig"],
                    "source_start": row["source_start"],
                    "source_end": row["source_end"],
                    "stage": "step2",
                }
                for row in refill_candidates
                if row["outcome"] == "accepted"
            ],
            *[
                {
                    "candidate_id": row["candidate_id"],
                    "source_dataset": row["source_dataset"],
                    "source_contig": row["source_contig"],
                    "source_start": row["source_start"],
                    "source_end": row["source_end"],
                    "stage": "step2",
                }
                for row in round2_candidates
                if row["outcome"] == "accepted"
            ],
        ]
        result: dict[str, object] = {
            "workflow": WORKFLOW,
            "engine_version": ENGINE_VERSION,
            "engine_sha256": ENGINE_SHA256,
            "stage": stage,
            "input_fingerprint": fingerprint,
            "q_input_version": "q1",
            "q_input_sha256": q_input_sha256,
            "q_output_version": "q2",
            "q_output_sha256": q_output_sha256,
            "donor_set_id": donor_set["donor_set_id"],
            "target_sha256": donor_set["fasta_sha256"],
            "q_rows": q_rows,
            "evidence_rows": evidence_rows,
            "usage_rows": usage_rows,
            "events": events,
            "attempts": attempts,
            "classification_rows": classification_rows,
            "accepted_intervals": accepted_intervals,
        }
        if mummer_scope == "gap-screen":
            result["mummer_scope_receipts"] = [{k: t[k] for k in ("chr", *SCOPE_FIELDS, "cache_key")} for t in mummer_tasks]
        result["refill_storage"] = "indexed_alternatives_v1"
        write_result_manifest(temporary, result)
        commit_stage_directory(temporary, artifact_dir)
        os.replace(q_output_temporary, workspace_join(server_dir, "grt/q/q2.fa"))
        output_relpaths = [
            path.relative_to(server_dir).as_posix() for path in artifact_dir.rglob("*") if path.is_file()
        ] + ["grt/q/q2.fa"]
        write_checkpoint(
            server_dir,
            stage,
            fingerprint,
            fingerprint_payload,
            f"{artifact_relpath}/result.json",
            output_relpaths,
            precomputed_hashes={"grt/q/q2.fa": q_output_sha256},
        )
        print(
            f"LGZ step2 complete: gaps={len(gaps)}, corrections="
            f"{sum(row['outcome'] == 'accepted' for row in correction_candidates)}, "
            f"refills={sum(row['outcome'] == 'accepted' for row in [*refill_candidates, *round2_candidates])}"
        )
        return result, False
    except BaseException:
        q_output_temporary.unlink(missing_ok=True)
        if temporary.exists():
            failed_root = workspace_join(server_dir, "grt/failed")
            failed_root.mkdir(parents=True, exist_ok=True)
            failed_dir = failed_root / f"step2-{os.getpid()}"
            if failed_dir.exists():
                shutil.rmtree(failed_dir)
            os.replace(temporary, failed_dir)
        raise



def _contiguous_gap_span(
    rows: list[dict[str, object]],
    version: object,
    start: int,
    end: int,
    *,
    require_empty_evidence: bool,
) -> bool:
    """Return true iff `rows` contiguously cover `[start, end]` with gap segments."""
    if start > end:
        return False
    gap_rows = sorted(
        (
            (int(row["q_start"]), int(row["q_end"]))
            for row in rows
            if row.get("segment_kind") == "gap"
            and row.get("q_version") == version
            and int(row["q_start"]) >= start
            and int(row["q_end"]) <= end
            and (
                not require_empty_evidence
                or not json.loads(str(row["evidence_ids_json"]))
            )
        ),
        key=lambda pair: (pair[0], pair[1]),
    )
    if not gap_rows:
        return False
    cursor = start
    for row_start, row_end in gap_rows:
        if row_start != cursor or row_end < cursor:
            return False
        cursor = row_end + 1
    return cursor == end + 1


def step1_gap_survives_step2(
    event: dict[str, object],
    q1_rows: list[dict[str, object]],
    step2: dict[str, object],
) -> bool:
    """Return true only for a provenance-verified explicit gap retained in q2."""
    edit = event.get("edit")
    if not isinstance(edit, dict) or edit.get("replacement_kind") != "gap":
        return False
    chromosome = str(event["chr"])
    after = event["q_after"]
    after_start = int(after["start"])
    after_end = int(after["end"])
    if (
        after.get("version") != step2.get("q_input_version")
        or after.get("sha256") != step2.get("q_input_sha256")
    ):
        return False
    if not _contiguous_gap_span(
        q1_rows,
        after.get("version"),
        after_start,
        after_end,
        require_empty_evidence=True,
    ):
        return False

    q2_rows = [
        row for row in step2["q_rows"] if str(row["chr"]) == chromosome
    ]
    for candidate in step2["events"]:
        if (
            str(candidate["chr"]) != chromosome
            or candidate.get("q_after_projection") != "surviving_origin_gap"
        ):
            continue
        q_before = candidate.get("q_before")
        q_after = candidate.get("q_after")
        if not isinstance(q_before, dict) or not isinstance(q_after, dict):
            continue
        if (
            q_before.get("version") != step2.get("q_input_version")
            or q_before.get("sha256") != step2.get("q_input_sha256")
            or int(q_before["start"]) != after_start
            or int(q_before["end"]) != after_end
            or q_after.get("version") != step2.get("q_output_version")
            or q_after.get("sha256") != step2.get("q_output_sha256")
        ):
            continue
        if _contiguous_gap_span(
            q2_rows,
            q_after.get("version"),
            int(q_after["start"]),
            int(q_after["end"]),
            require_empty_evidence=False,
        ):
            return True
    return False



def retain_source_fragments(
    event: dict[str, object],
    q1_rows: list[dict[str, object]],
    step1: dict[str, object],
    step2: dict[str, object],
    *,
    preserve_input_locus: bool = False,
) -> bool:
    """Materialize proven surviving fragments without rewriting the original edit.

    A correction or refill may trim a Step1 patch or an earlier Step2 refill.
    Exact removed-source slices prove trims even in shifted query coordinates.
    Remaining evidence is
    not proof that the *whole* source interval survived. Keep the historical
    event for q0 -> q1 replay and give each retained q2 fragment its own exact
    path event/usage. These lineage events describe retained sequence, not new
    sequence edits, so deliberately have no ``edit`` payload.
    """
    source = event.get("source")
    if not isinstance(source, dict) or not event.get("final_path_segment_id"):
        return False

    def same_source(row: dict[str, object]) -> bool:
        return (
            row.get("segment_kind") == "source"
            and row.get("dataset_name") == source["dataset"]
            and row.get("contig_name") == source["contig"]
            and row.get("orientation") == source["orientation"]
            and row.get("source_card_key") == event["source_card_key"]
            and bool(set(json.loads(str(row["evidence_ids_json"])))
                     & set(event["evidence_ids"]))
        )

    retained = [
        row for row in step2["q_rows"]
        if row["chr"] == event["chr"] and same_source(row)
    ]
    if (
        len(retained) == 1
        and int(retained[0]["source_start"]) == int(source["start"])
        and int(retained[0]["source_end"]) == int(source["end"])
    ):
        return False
    originals = [
        row for row in q1_rows if same_source(row)
        and int(row["source_start"]) == int(source["start"])
        and int(row["source_end"]) == int(source["end"])
        and int(row["q_start"]) == int(event["q_after"]["start"])
        and int(row["q_end"]) == int(event["q_after"]["end"])
    ]
    if len(originals) != 1:
        if not retained:
            return False
        fail(f"partially retained source event lacks one exact input segment: {event['event_id']}")
    original = originals[0]
    if (
        event["q_after"].get("version") != step2.get("q_input_version")
        or event["q_after"].get("sha256") != step2.get("q_input_sha256")
    ):
        fail(f"partially retained source event has stale input identity: {event['event_id']}")
    original_evidence = set(json.loads(str(original["evidence_ids_json"])))
    intervals = []
    for row in retained:
        start, end = int(row["source_start"]), int(row["source_end"])
        if (
            not int(source["start"]) <= start <= end <= int(source["end"])
            or end - start != int(row["q_end"]) - int(row["q_start"])
            or not original_evidence.intersection(json.loads(str(row["evidence_ids_json"])))
        ):
            fail(f"invalid retained source projection for event: {event['event_id']}")
        offset = (start - int(source["start"]) if source["orientation"] == "+"
                  else int(source["end"]) - end)
        input_start = int(original["q_start"]) + offset
        intervals.append((input_start, input_start + end - start, row))
    intervals.sort(key=lambda item: item[0])
    missing = []
    cursor = int(original["q_start"])
    for start, end, _row in intervals:
        if start < cursor:
            fail(f"overlapping retained source fragments for event: {event['event_id']}")
        if cursor < start:
            missing.append((cursor, start - 1))
        cursor = end + 1
    if cursor <= int(original["q_end"]):
        missing.append((cursor, int(original["q_end"])))
    if not missing:
        fail(f"unexplained source segmentation for event: {event['event_id']}")

    # A shifted refill's public q_before identifies an origin gap, not its
    # entire trim. Accept either a verified q1 edit or exact source slices
    # captured from the real working path by apply_round, never a broad locus.
    step2_events = {str(item["event_id"]): item for item in step2["events"]}
    cuts = []
    for candidate in step2["events"]:
        edit = candidate.get("edit", {})
        replacement = candidate
        if candidate["status"] == "superseded":
            replacement = step2_events.get(str(candidate.get("superseded_by_event_id")), {})
        if (
            candidate["chr"] != event["chr"]
            or replacement.get("status") != "accepted"
            or replacement.get("chr") != event["chr"]
            or edit.get("operation") not in {"replace_interval", "retain_components"}
        ):
            continue
        if (
            edit.get("operation") == "replace_interval"
            and not preserve_input_locus
            and edit.get("input_coordinate_space") == "q1_1_based_closed"
            and candidate["q_before"].get("version") == step2["q_input_version"]
            and candidate["q_before"].get("sha256") == step2["q_input_sha256"]
            and int(edit["input_start"]) == int(candidate["q_before"]["start"])
            and int(edit["input_end"]) == int(candidate["q_before"]["end"])
        ):
            cuts.append((int(edit["input_start"]), int(edit["input_end"]), replacement["event_id"]))
        for removed in edit.get("replaced_source_segments", []):
            if (
                removed.get("segment_kind") != "source"
                or removed.get("dataset_name") != source["dataset"]
                or removed.get("contig_name") != source["contig"]
                or removed.get("orientation") != source["orientation"]
                or removed.get("source_card_key") != event["source_card_key"]
                or not original_evidence.intersection(removed.get("evidence_ids", []))
            ):
                continue
            start, end = int(removed["source_start"]), int(removed["source_end"])
            if not int(source["start"]) <= start <= end <= int(source["end"]):
                fail(f"removed source trace exceeds its original event: {event['event_id']}")
            if end - start + 1 != int(removed["length"]):
                fail(f"removed source trace has invalid length: {event['event_id']}")
            offset = (start - int(source["start"]) if source["orientation"] == "+"
                      else int(source["end"]) - end)
            input_start = int(original["q_start"]) + offset
            cuts.append((input_start, input_start + end - start, replacement["event_id"]))
    replacing_ids = set()
    for start, end in missing:
        cursor = start
        for cut_start, cut_end, replacing_id in sorted(cuts):
            if cut_end < cursor or cut_start > end:
                continue
            if cut_start > cursor:
                break
            cursor = max(cursor, cut_end + 1)
            replacing_ids.add(str(replacing_id))
            if cursor > end:
                break
        if cursor <= end:
            if not retained:
                return False
            fail(f"source fragment disappeared without a proven edit: {event['event_id']}")

    consumed = [row for row in step1["usage_rows"]
                if row["event_id"] == event["event_id"]
                and row["status"] in {"accepted", "consumed"}]
    if not retained:
        replacement_id = sorted(replacing_ids)[0]
        event["status"] = "superseded"
        event["reason"] = "fully_replaced_by_step2"
        event["final_path_segment_id"] = ""
        event["superseded_by_event_id"] = replacement_id
        step2_events[replacement_id].setdefault("superseded_event_ids", []).append(event["event_id"])
        for usage in consumed:
            usage.update(status="superseded", final_path_segment_id="", reason="fully_replaced_by_step2")
        for row in step1["evidence_rows"]:
            if row["evidence_id"] in original_evidence and row["status"] == "accepted":
                row["status"] = "superseded"
        return True
    children = []
    for start, end, row in intervals:
        identity = [event["event_id"], row["segment_id"], start, end]
        child_id = stable_id("event-retained", identity, 24)
        segment_id = stable_id("grt-segment", identity, 24)
        child = {
            "run_id": event["run_id"], "event_id": child_id, "stage": "step2",
            "chr": event["chr"], "object_id": event["object_id"],
            "action": "patch", "status": "accepted",
            "reason": "retained_source_fragment",
            "q_before": (dict(event["q_before"]) if preserve_input_locus else {
                "version": step2["q_input_version"], "start": start,
                "end": end, "sha256": step2["q_input_sha256"]}),
            "q_after": {"version": step2["q_output_version"],
                        "start": int(row["q_start"]), "end": int(row["q_end"]),
                        "sha256": step2["q_output_sha256"]},
            "source": {**source, "start": int(row["source_start"]),
                       "end": int(row["source_end"])},
            "source_card_key": event["source_card_key"],
            "final_path_segment_id": segment_id,
            "evidence_ids": sorted(original_evidence.intersection(
                json.loads(str(row["evidence_ids_json"])))),
            "usage_ids": [], "retained_from_event_id": event["event_id"],
            "retained_after_event_ids": sorted(replacing_ids),
        }
        for usage in consumed:
            if (usage["source_dataset"] != source["dataset"]
                or usage["source_contig"] != source["contig"]
                or int(usage["source_start"]) > int(row["source_start"])
                or int(usage["source_end"]) < int(row["source_end"])):
                continue
            usage_id = stable_id("usage-retained", [usage["usage_id"], child_id], 24)
            child["usage_ids"].append(usage_id)
            step2["usage_rows"].append({
                **usage, "usage_id": usage_id, "stage": "step2", "event_id": child_id,
                "source_start": int(row["source_start"]),
                "source_end": int(row["source_end"]),
                "final_path_segment_id": segment_id,
                "reason": "retained_source_fragment",
            })
        if consumed and not child["usage_ids"]:
            fail(f"retained source fragment lacks matching donor usage: {event['event_id']}")
        children.append(child)
    event["status"] = "superseded"
    event["reason"] = "partially_replaced_by_step2"
    event["final_path_segment_id"] = ""
    event["superseded_by_event_id"] = children[0]["event_id"]
    event["retained_event_ids"] = [child["event_id"] for child in children]
    children[0]["superseded_event_ids"] = [event["event_id"]]
    for usage in consumed:
        usage["status"] = "superseded"
        usage["final_path_segment_id"] = ""
        usage["reason"] = "partially_replaced_by_step2"
    step2["events"].extend(children)
    return True


def reconcile_refill_rounds(
    chromosome_order: list[str],
    round1_paths: dict[str, list[dict[str, object]]],
    output_paths: dict[str, list[dict[str, object]]],
    q_output_sha256: str,
    refill_events: list[dict[str, object]],
    refill_usage: list[dict[str, object]],
    refill_evidence: list[dict[str, object]],
    round2_events: list[dict[str, object]],
    round2_usage: list[dict[str, object]],
    *,
    extra_following_events: list[dict[str, object]] | None = None,
) -> list[dict[str, object]]:
    """Reconcile round1 donor sequence trimmed/replaced by round2 flank edits."""
    rows = q_rows_for_paths("q2", chromosome_order, round1_paths)
    final_rows = q_rows_for_paths("q2", chromosome_order, output_paths)
    prior = {"events": refill_events, "usage_rows": refill_usage,
             "evidence_rows": refill_evidence}
    initial_events = [*round2_events, *(extra_following_events or ())]
    following = {
        "events": list(initial_events), "usage_rows": round2_usage, "q_rows": final_rows,
        "q_input_version": "q2", "q_output_version": "q2",
        "q_output_sha256": q_output_sha256,
    }
    for event in refill_events:
        if event["status"] != "accepted" or not event.get("final_path_segment_id"):
            continue
        following["q_input_sha256"] = event["q_after"]["sha256"]
        retain_source_fragments(
            event, [row for row in rows if row["chr"] == event["chr"]], prior,
            following, preserve_input_locus=True,
        )
    return following["events"][len(initial_events):]


def reconcile_step1_events_with_step2(
    step1: dict[str, object],
    step2: dict[str, object],
) -> None:
    """Reconcile accepted Step1 path segments with the finalized q2 path."""
    surviving_evidence = {
        str(evidence_id)
        for row in step2["q_rows"]
        for evidence_id in json.loads(str(row["evidence_ids_json"]))
    }
    step2_events = {str(event["event_id"]): event for event in step2["events"]}

    def accepted_replacement(event: dict[str, object]) -> dict[str, object] | None:
        if event["status"] == "accepted":
            return event
        replacement_id = event.get("superseded_by_event_id")
        replacement = step2_events.get(str(replacement_id)) if replacement_id else None
        return replacement if replacement and replacement["status"] == "accepted" else None

    q1_rows_by_chr: dict[str, list[dict[str, object]]] = defaultdict(list)
    for row in step1["q_rows"]:
        q1_rows_by_chr[str(row["chr"])].append(row)
    superseded: dict[str, str] = {}
    superseded_path_evidence: set[str] = set()
    for event in step1["events"]:
        if event["status"] != "accepted" or event["action"] not in {
            "fill",
            "patch",
            "refill",
            "replace",
        }:
            continue
        chromosome = str(event["chr"])
        after_start = int(event["q_after"]["start"])
        after_end = int(event["q_after"]["end"])
        path_evidence = {
            str(evidence_id)
            for row in q1_rows_by_chr.get(chromosome, [])
            if intervals_overlap(
                after_start,
                after_end,
                int(row["q_start"]),
                int(row["q_end"]),
            )
            for evidence_id in json.loads(str(row["evidence_ids_json"]))
        }
        if retain_source_fragments(
            event, q1_rows_by_chr.get(chromosome, []), step1, step2
        ):
            continue
        if path_evidence & surviving_evidence:
            continue
        replacements = []
        for candidate in step2["events"]:
            if str(candidate["chr"]) != chromosome:
                continue
            replacement = accepted_replacement(candidate)
            if replacement is None:
                continue
            if candidate["action"] == "filter_component" or intervals_overlap(
                after_start,
                after_end,
                int(candidate["q_before"]["start"]),
                int(candidate["q_before"]["end"]),
            ):
                replacements.append((candidate, replacement))
        if not replacements:
            if step1_gap_survives_step2(
                event, q1_rows_by_chr.get(chromosome, []), step2
            ):
                continue
            fail(
                "accepted Step1 path segment disappeared in q2 without an "
                f"accepted structural replacement: {event['event_id']}"
            )
        candidate, replacement = sorted(
            replacements,
            key=lambda pair: (
                pair[0]["action"] == "filter_component",
                int(pair[0]["q_before"]["end"])
                - int(pair[0]["q_before"]["start"]),
                str(pair[0]["event_id"]),
            ),
        )[0]
        event["status"] = "superseded"
        event["reason"] = f"accepted_then_removed_by_step2:{candidate['event_id']}"
        event["superseded_by_event_id"] = replacement["event_id"]
        event["final_path_segment_id"] = ""
        replacement.setdefault("superseded_event_ids", []).append(event["event_id"])
        superseded[str(event["event_id"])] = str(replacement["event_id"])
        superseded_path_evidence.update(path_evidence)
    flatten_event_supersession([*step1["events"], *step2["events"]])
    if not superseded:
        return
    for row in step1["usage_rows"]:
        if row["event_id"] not in superseded:
            continue
        if row["status"] == "consumed":
            row["status"] = "superseded"
        row["final_path_segment_id"] = ""
        row["reason"] = "accepted_then_removed_by_step2"
    for row in step1["evidence_rows"]:
        if row["evidence_id"] in superseded_path_evidence and row["status"] == "accepted":
            row["status"] = "superseded"



def execute_step2(args: argparse.Namespace) -> dict[str, object]:
    context = execution_context(args, load_q0=False)
    server_dir = context["server_dir"]
    step1 = completed_stage_result(
        server_dir, "step1", consumed_outputs=("grt/q/q1.fa",),
        source_authorization=context["source_authorization"].fingerprint,
    )
    if (
        step1.get("engine_version") != ENGINE_VERSION
        or step1.get("engine_sha256") != ENGINE_SHA256
    ):
        fail("Step1 was produced by a different staged engine; rerun Step1 first")
    if (step1["q_input_sha256"] != context["q0_sha256"]
            or step1["donor_set_id"] != context["donor_set"]["donor_set_id"]
            or step1["target_sha256"] != context["donor_set"]["fasta_sha256"]):
        fail("Step1 does not belong to this frozen Q0/D0 generation")
    chromosome_order, q1_paths, q1_records = load_q_paths(
        server_dir, "q1", step1["q_rows"], context["sources"]
    )
    step2_consumed = [
        *context["initial_consumed"],
        *step1["accepted_intervals"],
    ]
    step2, _step2_cached = run_step2(
        server_dir,
        context["run_id"],
        chromosome_order,
        q1_paths,
        q1_records,
        step1["q_rows"],
        context["donor_set"],
        context["donor_members"],
        context["assignments"],
        context["sources"],
        context["recipe"]["primary_dataset"],
        step2_consumed,
        context["tools"],
        context["minimap"],
        args.threads,
        args.repair_mode,
        refill_max_length=args.refill_max_length,
        mummer_scope=args.step2_mummer_scope,
        execution_profile=getattr(args, "execution_profile", DEFAULT_EXECUTION_PROFILE),
        source_authorization=context["source_authorization"],
    )
    reconcile_step1_events_with_step2(step1, step2)
    publish_repair_metadata(
        server_dir, [step1, step2], context["tools"], context["minimap"]
    )
    donor_set = context["donor_set"]
    if step1["donor_set_id"] != donor_set["donor_set_id"] or step2["donor_set_id"] != donor_set["donor_set_id"]:
        fail("Step1/Step2 do not reference the frozen donor set prepared with q0")
    if step1["target_sha256"] != donor_set["fasta_sha256"] or step2["target_sha256"] != donor_set["fasta_sha256"]:
        fail("Step1/Step2 donor FASTA hash drifted from frozen D0")
    print(
        f"LGZ Step2 complete: run={context['run_id']}, donor_set={donor_set['donor_set_id']}, "
        f"q2_sha256={step2['q_output_sha256']}"
    )
    return step2


class RefillSpool:
    """Stage-local, disposable B-trees. Only one hit group and one head/gap live in RAM."""
    def __init__(self, directory, members, fragments):
        import sqlite3
        self.path = directory / '.refill.sqlite'
        self.db = sqlite3.connect(self.path)
        self.db.executescript('''
            PRAGMA temp_store=MEMORY;
            PRAGMA journal_mode=OFF;
            PRAGMA synchronous=OFF;
            CREATE TABLE hits(width,obj,side,data);
            CREATE INDEX hits_by_gap ON hits(width,obj,side);
            CREATE TABLE pairs(obj, cid, eligible, overlap, tier, distance, clipped, identity_score, span, mq, data);
            CREATE UNIQUE INDEX encounter ON pairs(obj,cid);
            CREATE INDEX ranked ON pairs(obj,eligible,overlap,tier,distance,clipped,identity_score,span,mq,cid);
            CREATE TABLE decisions(cid PRIMARY KEY,data);
        ''')
        self.members = {m['member_id']: m for m in members}
        self.fragments = defaultdict(list)
        for f in fragments:
            m = self.members[f['member_id']]
            a, b = member_source_interval(m, int(f['fragment_start']), int(f['fragment_end']))
            self.fragments[f['member_id']].append((a, b, f['fragment_id']))
        for rows in self.fragments.values():
            rows.sort()
        self.counts = defaultdict(int)
        self.ambiguous = set()
        self.same_axis_pending = []
        self.conditional_splices = []
        self.width = PATCH_FLANK

    def prepare(self, gaps, flush_only, name, policy, table):
        self.flush_only, self.name, self.policy, self.table = flush_only, name, policy, table
        self.locations = {g['object_id']: (g['chr'], g['start0']+1) for g in gaps}
        self.neighbors = {}
        for i, gap in enumerate(gaps):
            self.neighbors[gap['object_id']] = [gaps[j] for j in (i-1, i+1)
                                                if 0 <= j < len(gaps) and gaps[j]['chr'] == gap['chr']]

    def clear_hits(self):
        self.db.execute('DELETE FROM hits')

    def reset_pairs(self, objects):
        self.same_axis_pending = [r for r in self.same_axis_pending if r['object_id'] not in objects]
        for obj in objects:
            self.db.execute('DELETE FROM pairs WHERE obj=?', (obj,))
            self.counts[obj] = 0

    def eligible_objects(self):
        return {obj for obj, in self.db.execute('SELECT DISTINCT obj FROM pairs WHERE eligible=1')}

    def add_hit(self, row):
        self.db.execute('INSERT INTO hits VALUES(?,?,?,?)', (self.width, row['object_id'], row['side'], canonical_json(row)))

    def get(self, key, default):
        rows = self.db.execute('SELECT data FROM hits WHERE width=? AND obj=? AND side=? ORDER BY rowid',
                               (self.width, *key))
        return [json.loads(data) for data, in rows]

    def add(self, row, *, probe_only=False):
        from bisect import bisect_left
        _initialize_refill(row, self.name, self.flush_only)
        if self.policy:
            self.policy.annotate([row], 'addition', preliminary=True)
        obj = row['object_id']
        reject_candidates_spanning_other_gaps([row], self.neighbors[obj])
        rows = self.fragments[row['member_id']]
        i = bisect_left(rows, (row['source_start'] + 1,)) - 1
        if i >= 0 and rows[i][1] >= row['source_end']:
            row['fragment_id'] = rows[i][2]
        elif row['outcome'] == 'candidate':
            row.update(outcome='rejected', reason='donor_interval_not_within_fragment')
        if self.policy:
            self.policy.annotate([row], 'addition')
        if row.get('outcome') == 'rejected' and row.get('reason') == 'same_axis_overlap_without_proof':
            pending = self.conditional_splices if probe_only else self.same_axis_pending
            pending.append(dict(row))
        if probe_only:
            return  # Never enter arbitration or promotion without the verified trim.
        if not row.get('assignment_anchor_proof'):
            row.pop('anchor_lines', None)
        self.counts[obj] += 1
        self.db.execute('INSERT INTO pairs VALUES(?,?,?,?,?,?,?,?,?,?,?)',
                        (obj, row['candidate_id'], row['outcome'] == 'candidate', *refill_rank_key(row), canonical_json(row)))

    def promote(self, row):
        clean = dict(row)
        if not clean.get('assignment_anchor_proof'):
            clean.pop('anchor_lines', None)
        rank = refill_rank_key(clean)
        self.db.execute(
            '''UPDATE pairs SET eligible=?, overlap=?, tier=?, distance=?, clipped=?,
               identity_score=?, span=?, mq=?, data=? WHERE obj=? AND cid=?''',
            (clean['outcome'] == 'candidate', *rank, canonical_json(clean), clean['object_id'], clean['candidate_id']),
        )

    def _ranked(self, obj):
        for data, in self.db.execute('''SELECT data FROM pairs WHERE obj=? AND eligible=1
                ORDER BY overlap,tier,distance,clipped,identity_score,span,mq,cid''', (obj,)):
            yield json.loads(data)

    def _decide(self, row):
        self.db.execute('INSERT INTO decisions VALUES(?,?)', (row['candidate_id'], canonical_json(row)))

    def rows(self, obj):
        for data, in self.db.execute('''SELECT coalesce(d.data,p.data) FROM pairs p
                LEFT JOIN decisions d ON d.cid=p.cid WHERE p.obj=? ORDER BY p.cid''', (obj,)):
            row = json.loads(data)
            if row['outcome'] == 'candidate':
                row.update(outcome='rejected', reason=('refill_ambiguous_rival_locus' if obj in self.ambiguous
                                                       else 'lower_ranked_candidate_for_object'))
            yield row

    def arbitrate(self, guard, table):
        heads = []

        def advance(obj, queue):
            item = next(queue, None)
            if item:
                rank, rivals = item
                heappush(heads, ((bool(rank[0]), *rank[2:], *self.locations[obj]), obj, rivals, queue))

        with table.append_late() as emit:
            for data, in self.db.execute('SELECT data FROM pairs WHERE NOT eligible ORDER BY rowid'):
                row = json.loads(data)
                if row['reason'].startswith('target_interval_spans_other_gap:'):
                    emit(row)
            for obj in self.counts:
                advance(obj, groupby(self._ranked(obj), refill_rank_key))
            while heads:
                _, obj, rivals, queue = heappop(heads)
                legal, ambiguous = _select_refill(rivals, guard, self._decide)
                if ambiguous:
                    self.ambiguous.add(obj)
                    # Legacy late rejects followed score/candidate order, not PAF order.
                    for data, in self.db.execute('''SELECT p.data FROM pairs p
                            LEFT JOIN decisions d ON d.cid=p.cid WHERE p.obj=? AND p.eligible=1 AND d.cid IS NULL
                            ORDER BY overlap,tier,distance,clipped,identity_score,span,mq,p.cid''', (obj,)):
                        emit(dict(json.loads(data), reason='refill_ambiguous_rival_locus'))
                    continue
                if legal:
                    reason = guard.try_accept(legal)
                    if not reason:
                        legal.update(outcome='accepted', validation_passed=True,
                                     reason='accepted_by_global_interval_arbitration')
                    else:
                        legal.update(outcome='conflicted', reason=reason)
                    self._decide(legal)
                    if not reason:
                        continue
                advance(obj, queue)

    def close(self):
        self.db.close()
        self.path.unlink()


def _select_refill(rivals, guard, record_conflict=None):
    """Resolve equal scores on live edits. Each assembly supplies at most one vote per edit."""
    first = next(rivals)
    second = next(rivals, None)
    if second is None:
        return first, False
    policy = guard.authorization.assignment_policy
    votes = defaultdict(set)
    representatives = {}
    for row in chain((first, second), rivals):
        reason = probe_edit(guard, row)
        if reason:
            row.update(outcome='conflicted', reason=reason)
            if record_conflict:
                record_conflict(row)
            continue
        ds, name = row['source_dataset'], row['source_contig']
        start, end = row['source_start']-1, row['source_end']
        identity = ds, name, start, end, row['orientation']
        if row.get('guide_overlap'):
            identity = row['guide_overlap']['guide_sha256']
        elif policy and policy.locus and row.get('assignment_decision', {}).get('tier', 2) < 2:
            seq = policy.locus.sources[ds, name][start:end]
            identity = sha256_ascii(seq if row['orientation'] == '+' else reverse_complement(seq))
        edit = identity, row['trim_left'], row['trim_right']
        votes[edit].add(ds)
        representatives.setdefault(edit, row)
    best = max(map(len, votes.values()), default=0)
    winners = [representatives[key] for key, datasets in votes.items() if len(datasets) == best]
    if len(winners) == 1:
        return winners[0], False
    if (len(winners) > 1 and policy and policy.locus
            and all(row.get('assignment_decision', {}).get('tier', 2) < 2
                    and row.get('reference_distance', UNKNOWN_REF_DISTANCE) <= MAX_REF_CONSISTENCY_BP
                    for row in winners)):
        # All tied winners project cleanly to the same confirmed reference locus
        # (allelic diploid/polyploid copies); break deterministically rather than
        # leaving an unnecessary gap.
        chosen = min(winners, key=lambda r: (
            r['source_dataset'], r['source_contig'], r['source_start'],
            r['source_end'], r['orientation'], r.get('candidate_id', ''),
        ))
        return chosen, False
    return None, len(winners) > 1


def _refill_evidence(candidate, gap, artifacts, parameters, donor, minimap, q_sha):
    second = candidate['refill_round'] == 'round2'
    if candidate.get('flank_width'):
        chrom = candidate['chr']
        artifacts = {chrom: artifacts[chrom, candidate['flank_width']]}
    row, = stage_evidence_rows('step2', 'q1', q_sha, donor, minimap, artifacts, [candidate])
    eid = stable_id('ev-step2-refill-round2' if second else 'ev-step2-refill', candidate['candidate_id'], 22)
    candidate.update(evidence_id=eid, evidence_ids=[eid])
    artifact = artifacts[candidate['chr']]
    row.update(evidence_id=eid, evidence_type=('post_filter_gap_flank_refill' if second else 'corrected_gap_flank_refill'),
               target_start=gap['origin']['q1_start'], target_end=gap['origin']['q1_end'],
               parameters_json=canonical_json({
                   **{k: candidate[k] for k in ('flank_width', 'guide_overlap', 'trim_proof') if k in candidate},
                   **parameters, 'anchor_source_interval': candidate['anchor_source_interval'],
                   'overlap_bp': candidate.get('overlap_bp', 0), 'flush_required': candidate['flush_required'],
                   'paf_lines': [candidate['left_line'], candidate['right_line']],
                   'working_query_space': 'q1_after_correction_round1_filter' if second else 'q1_after_mummer_corrections',
                   'target_projection': 'origin_q1_gap', 'flank_projection_relpath': artifact['flank_projection_relpath'],
                   'flank_projection_sha256': artifact['flank_projection_sha256'],
               }))
    return row


def _compact_round(spool, gaps, guard, table, directory, name, run_id, donor_records, *context):
    from .stage_io import AlternativeWriter
    spool.arbitrate(guard, table)
    kept, evidence = [], []
    with AlternativeWriter(directory / 'refill' / name) as writer:
        for gap in sorted(gaps, key=lambda g: (g['chr'], g['start0'])):
            obj = gap['object_id']
            if not spool.counts[obj]:
                continue
            # Retain a representative conflict/rejection for unresolved event semantics.
            priority = {'accepted': 0, 'conflicted': 1, 'rejected': 2}
            representative = min(spool.rows(obj), key=lambda r: priority[r['outcome']])
            event_id = stable_id('event', [run_id, 'step2', obj], 24)
            writer.begin(obj, event_id, spool.counts[obj], representative['candidate_id'])
            for candidate in spool.rows(obj):
                row = _refill_evidence(candidate, gap, *context)
                if candidate['candidate_id'] == representative['candidate_id']:
                    if candidate['outcome'] == 'accepted':
                        if candidate.get('overlap_bp'):
                            target = candidate['input_start']-1, candidate['input_end']
                            arms = candidate['source_interval_authorization'].get('retained_context')
                            if arms != [list(pair) for pair in retained_context(target)]:
                                fail('refill winner lost its retained arms during arbitration')
                        materialize_fill(candidate, donor_records)
                    kept.append(candidate)
                    evidence.append(row)
                else:
                    attach_authorizations([row], [candidate])
                    writer.add(candidate, row)
            writer.end()
    spool.close()
    return kept, evidence


def expand_refill_audit(root, destination):
    """Export full legacy TSV/JSONL views to a NEW directory; never mutate a receipt.

    Public rows retain their original positions. A representative may sort anywhere
    within its gap; usage is grouped by event, not by evidence-table order.
    """
    from .flank_pairs import expand_rejections
    from .stage_io import RefillArchive, read_events
    stage = workspace_join(root, 'grt/evidence/step2')
    metadata = workspace_join(root, 'metadata')
    destination.mkdir(parents=True, exist_ok=False)
    checkpoint = json.loads(workspace_join(root, 'grt/checkpoints/step2.json').read_bytes())
    hashes = checkpoint['output_hashes']

    def check(path):
        logical = 'grt/evidence/step2/' + path.relative_to(stage).as_posix()
        if sha256_file(path) != hashes.get(logical, hashes.get(path.relative_to(root).as_posix())):
            raise ValueError('unsealed refill artifact: ' + logical)

    def binding(b):
        path = workspace_join(root, b['raw_relpath'])
        check(path)
        if sha256_file(path) != b['raw_sha256']:
            raise ValueError('raw flank PAF differs from rejection binding')

    compact = checkpoint.get('fingerprint_payload', {}).get('refill_storage')
    if compact and compact != 'indexed_alternatives_v1':
        raise ValueError('unknown refill storage schema')
    by_event, by_evidence, by_object = {}, {}, {}
    if compact:
        check(stage/'refill_rejections.tsv')
        for name in ('round1', 'round2'):
            directory = stage/'refill'/name
            for leaf in ('alternatives.json', 'alternatives.bin'):
                check(directory/leaf)
            archive = RefillArchive(directory)
            for obj, entry in archive.gaps.items():
                eid = stable_id('ev-step2-refill' if name == 'round1' else 'ev-step2-refill-round2', entry['public'], 22)
                by_event[entry['event_id']] = by_evidence[eid] = by_object[obj] = archive, obj
    with (destination/'refill_rejections.tsv').open('wb') as out:
        expand_rejections(stage/'refill_rejections.tsv', out, verify_binding=binding)

    def merged(key, public):
        if key is not None:
            archive, obj = key
            public_id = archive.gaps[obj]['public']
            for c, e, u in archive.read(obj):
                if public and c['candidate_id'] > public_id:
                    yield public
                    public = None
                yield c, e, u
        if public:
            yield public

    def candidates(path):
        for row in iter_tsv(path, CANDIDATE_FIELDS):
            for c, _, _ in merged(by_object.get(row['object_id']), (row, None, None)):
                yield c if c is row else next(candidate_table_rows([c]))

    for name in ('refill_candidates.tsv', 'refill_round1_candidates.tsv', 'refill_round2_candidates.tsv'):
        if (stage/name).is_file():
            if compact:
                check(stage/name)
            write_tsv(destination/name, CANDIDATE_FIELDS, candidates(stage/name))

    events = read_events(metadata/'grt_events.jsonl')
    filtered = {e['event_id'] for e in events if e.get('reason') == 'accepted_then_removed_by_step2_filter'}

    def registry():
        for row in iter_tsv(metadata/'grt_evidence_registry.tsv', EVIDENCE_FIELDS):
            key = by_evidence.get(row['evidence_id'])
            for _, e, _ in merged(key, (None, row, None)):
                if key and key[0].gaps[key[1]]['event_id'] in filtered:
                    e['status'] = 'superseded'
                yield e

    def usages():
        rows = iter_tsv(metadata/'grt_donor_usage.tsv', USAGE_FIELDS)
        for row in rows:
            key = by_event.get(row['event_id'])
            if not key:
                yield row
                continue
            second = next(rows)
            if second['event_id'] != row['event_id']:
                raise ValueError('incomplete representative donor usage')
            for _, _, pair in merged(key, (None, None, [row, second])):
                for u in pair:
                    if u['event_id'] in filtered:
                        u['reason'] = 'accepted_then_removed_by_step2_filter'
                    yield u

    def linked_events():
        for event in events:
            key = by_event.get(event['event_id'])
            if key:
                ids = set(event['evidence_ids'])
                links = []
                for _, e, pair in merged(key, (None, None, None)):
                    if e is None:
                        links.extend(event['usage_ids'])
                    else:
                        ids.add(e['evidence_id'])
                        links.extend(u['usage_id'] for u in pair)
                event.update(evidence_ids=sorted(ids), usage_ids=links)
            yield event

    write_tsv(destination/'grt_evidence_registry.tsv', EVIDENCE_FIELDS, registry())
    write_tsv(destination/'grt_donor_usage.tsv', USAGE_FIELDS, usages())
    write_jsonl(destination/'grt_events.jsonl', linked_events())
