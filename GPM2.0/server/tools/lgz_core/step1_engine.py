"""LGZ Step1 candidate generation, structural fallback and Q1 publication."""

from __future__ import annotations

try:
    from workspace_layout import workspace_join
except ModuleNotFoundError:
    from ..workspace_layout import workspace_join


try:
    from run_resources import execution_threads
except ModuleNotFoundError:  # Imported through server.tools.
    from ..run_resources import execution_threads

try:
    from project_minimap import mapping_flags
except ModuleNotFoundError:
    from ..project_minimap import mapping_flags

from .repair_common import *
from .splice import anchor_stats, conserved_ends
from .stage_alignment import MAX_REF_CONSISTENCY_BP, UNKNOWN_REF_DISTANCE, paired_cigar
from .source_store import IndexedSourceCatalog, LazyDonorRecords
from .source_intervals import SourceAuthorization, attach_authorizations
from .structural_support import OverlapSupport, ReferenceSupport, POLICY as SOURCE_SUPPORT_POLICY
from .donor_assignment_policy import LOCALITY_NAME
from .stage_io import (
    cached_or_sha256,
    copytree_hardlink,
    locality_identity,
    read_cache_output_hashes,
)
from .repair_mummer import (
    build_donor_scope, collect_mummer, mummer_evidence, mummer_screen_provenance,
    resolver_execution, lgz_mummer_parameters, step12_screen_aligner_fingerprint,
)
from .repair_runtime import (
    execution_context,
    publish_repair_metadata,
)
from .repair_structural import (
    stage0_dovetails, build_structural_pool, fenced_edge_rows, fence_resolution_partitions,
)


def _patch_slice(candidate, record, start, end):
    """Read only the requested half-open span on the oriented patch axis."""
    if candidate["patch_orientation"] == "+":
        offset = int(candidate["patch_start"]) - 1
        return record[offset + start:offset + end]
    stop = int(candidate["patch_end"])
    return reverse_complement(record[stop - end:stop - start])


def _validation_flank(length):
    flank = PATCH_FLANK if length <= 1_000_000 else min(length // 20, 200_000)
    flank = max(flank, 5_000)
    return length // 4 if length <= 2 * flank else flank


def _donor_cuts(candidate):
    la, ra = candidate["left_alignment"], candidate["right_alignment"]
    if candidate["patch_orientation"] == "+":
        start = int(candidate["patch_start"])
        return int(la["ref_max"]) - start + 1, int(ra["ref_min"]) - start
    end = int(candidate["patch_end"])
    return end - int(la["ref_min"]) + 1, end - int(ra["ref_max"])


def _impossible_insert(candidate, length, flank):
    # The two queries cannot consume more than their actual lengths. The
    # nominated donor cuts can further tighten, but never widen, that bound.
    latest_left, earliest_right = flank, length - flank
    if candidate.get("left_alignment") and candidate.get("right_alignment"):
        left, right = _donor_cuts(candidate)
        delta = PATCH_CUT_POLICY["max_anchor_displacement_bp"]
        latest_left = min(latest_left, left + delta)
        earliest_right = max(earliest_right, right - delta)
    return earliest_right - latest_left > REFILL_MAX_LENGTH


def build_validation_queries(
    candidates: list[dict[str, object]],
    donor_records: dict[str, str],
) -> tuple[list[tuple[str, str]], dict[str, tuple[dict[str, object], str]]]:
    records: list[tuple[str, str]] = []
    query_map: dict[str, tuple[dict[str, object], str]] = {}
    for candidate in candidates:
        if candidate["reason"]:
            continue
        length = int(candidate["patch_end"]) - int(candidate["patch_start"]) + 1
        flank_length = _validation_flank(length)
        if _impossible_insert(candidate, length, flank_length):
            candidate.update(outcome="rejected", reason="candidate_validation_invalid_insert_interval")
            continue
        if flank_length < PATCH_MIN_MATCH:
            candidate["outcome"] = "rejected"
            candidate["reason"] = "patch_too_short_for_validation"
            continue
        record = donor_records[str(candidate["ref_record"])]
        candidate["_patch_record"] = record
        candidate["validation_flank_length"] = flank_length
        for side, start in (("L", 0), ("R", length - flank_length)):
            flank = _patch_slice(candidate, record, start, start + flank_length)
            name = f"validate__{candidate['candidate_id']}__{side}"
            records.append((name, flank))
            query_map[name] = (candidate, side)
    return records, query_map


def parse_validation_paf(
    path: Path,
    query_map: dict[str, tuple[dict[str, object], str]],
    chromosome: str,
    chromosome_length: int,
) -> list[dict[str, object]]:
    rows: list[dict[str, object]] = []
    with path.open(encoding="utf-8") as handle:
        for line_number, raw in enumerate(handle, start=1):
            line = raw.rstrip("\n")
            if not line:
                continue
            fields = line.split("\t")
            if len(fields) < 12 or not any(value.startswith("cg:Z:") for value in fields[12:]):
                fail(f"invalid candidate-validation PAF at {path}:{line_number}")
            query, strand, target = fields[0], fields[4], fields[5]
            if query not in query_map or target != chromosome or strand not in {"+", "-"}:
                fail(f"candidate-validation PAF has unknown identity at {path}:{line_number}")
            try:
                qlen, qstart, qend = map(int, fields[1:4])
                tlen, tstart, tend = map(int, fields[6:9])
                matches, block_length, mapq = map(int, fields[9:12])
            except ValueError:
                fail(f"candidate-validation PAF has non-integer fields at {path}:{line_number}")
            if not (
                0 <= qstart < qend <= qlen
                and 0 <= tstart < tend <= tlen == chromosome_length
                and 0 <= matches <= block_length
                and block_length > 0
            ):
                fail(f"candidate-validation PAF has invalid coordinates at {path}:{line_number}")
            candidate, side = query_map[query]
            if qlen != candidate["validation_flank_length"]:
                fail(f"candidate-validation PAF query length mismatch at {path}:{line_number}")
            rows.append(
                {
                    "line_number": line_number,
                    "raw": line,
                    "query": query,
                    "candidate_id": candidate["candidate_id"],
                    "side": side,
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
            )
    return rows


def cached_validation_alignment(
    server_dir: Path,
    chromosome: str,
    q_source_sha256: str,
    q_sequence: str,
    query_records: list[tuple[str, str]],
    query_map: dict[str, tuple[dict[str, object], str]],
    donor_set: dict[str, str],
    minimap: dict[str, str],
    threads: int,
    *,
    donor_fragment_index_sha256: str | None = None,
) -> tuple[Path, bool, str]:
    execution = resolver_execution.get()
    args = (server_dir, chromosome, q_source_sha256, q_sequence, query_records, query_map, donor_set, minimap)
    if execution is not None:
        key = stable_id('resolver', [chromosome, q_source_sha256, list(query_map)])
        return execution.validation(len(q_sequence), sum(len(seq) for _, seq in query_records), key,
                                    _validation_alignment, (*args, 1, 1, execution, donor_fragment_index_sha256))
    return _validation_alignment(*args, threads, execution_threads(threads), None, donor_fragment_index_sha256)


def _validation_alignment(server_dir, chromosome, q_source_sha256, q_sequence, query_records,
                          query_map, donor_set, minimap, threads, native_threads, execution,
                          donor_fragment_index_sha256=None):
    query_payload = fasta_bytes(query_records)
    target_payload = fasta_bytes([(chromosome, q_sequence)])
    if donor_fragment_index_sha256 is None:
        donor_fragment_index_sha256 = sha256_file(
            workspace_join(server_dir, "metadata/grt_donor_fragments.tsv")
        )
    parameters = {
        "preset": MINIMAP_PRESET,
        "cigar": True,
        "round_bandwidth": 100,
        "secondary": 5,
        "threads": threads,
        "min_score": PATCH_MIN_SCORE,
        "min_match": PATCH_MIN_MATCH,
        "min_mapq": PATCH_MIN_MAPQ,
        "search_range": PATCH_SEARCH_RANGE,
    }
    fingerprint_payload = {
        "workflow": WORKFLOW,
        "engine_version": ENGINE_VERSION,
        "engine_sha256": ENGINE_SHA256,
        "stage": "step1_candidate_validation",
        "chr": chromosome,
        "q_source_sha256": q_source_sha256,
        "q_chromosome_sha256": sha256_bytes(q_sequence.encode("ascii")),
        "query_sha256": sha256_bytes(query_payload),
        "target_sha256": sha256_bytes(target_payload),
        "donor_set_id": donor_set["donor_set_id"],
        "donor_target_sha256": donor_set["fasta_sha256"],
        "donor_fragment_index_sha256": donor_fragment_index_sha256,
        "tool": command_identity(minimap),
        "parameters": parameters,
    }
    fingerprint = json_hash(fingerprint_payload)
    chromosome_key = stable_id("chr", chromosome, 16)
    cache_parent = workspace_join(server_dir, f"grt/cache/step12/step1/validation/{chromosome_key}")
    cache_dir = cache_parent / fingerprint
    checkpoint_path = cache_dir / "cache.json"
    output_names = ["queries.fa", "target.fa", "result.paf", "command.txt", "stdout.log", "stderr.log"]
    if checkpoint_path.is_file():
        try:
            from runtime_verification import verify_sealed_file
        except ModuleNotFoundError:
            from ..runtime_verification import verify_sealed_file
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
                parse_validation_paf(cache_dir / "result.paf", query_map, chromosome, len(q_sequence))
                return cache_dir, True, chromosome_key
        except (OSError, TypeError, ValueError, json.JSONDecodeError, SystemExit):
            pass
    cache_parent.mkdir(parents=True, exist_ok=True)
    temporary = Path(tempfile.mkdtemp(prefix=f".{fingerprint}.", dir=cache_parent))
    try:
        (temporary / "queries.fa").write_bytes(query_payload)
        (temporary / "target.fa").write_bytes(target_payload)
        paf_path = temporary / "result.paf"
        command = [
            minimap["resolved"],
            "-x",
            MINIMAP_PRESET,
            *mapping_flags(minimap),
            "-t",
            str(native_threads),
            "-c",
            "-r",
            "100",
            "-N",
            "5",
            "-o",
            str(paf_path),
            str(temporary / "target.fa"),
            str(temporary / "queries.fa"),
        ]
        peak = run_logged(
            command,
            temporary,
            temporary / "command.txt",
            temporary / "stdout.log",
            temporary / "stderr.log",
            **({"cancel_event": execution.cancel_event} if execution else {}),
        )
        if execution and execution.gate and peak:
            # The shared gate attributes the sample to the submitting resolver work class.
            execution.gate.observe(len(q_sequence), sum(len(seq) for _, seq in query_records), peak)
        if not paf_path.is_file():
            fail(f"minimap2 did not create candidate-validation PAF for {chromosome}")
        parse_validation_paf(paf_path, query_map, chromosome, len(q_sequence))
        known_input_hashes = {
            "queries.fa": fingerprint_payload["query_sha256"],
            "target.fa": fingerprint_payload["target_sha256"],
        }
        checkpoint = {
            "workflow": WORKFLOW,
            "engine_version": ENGINE_VERSION,
            "engine_sha256": ENGINE_SHA256,
            "stage": "step1_candidate_validation",
            "chr": chromosome,
            "status": "success",
            "input_fingerprint": fingerprint,
            "fingerprint_payload": fingerprint_payload,
            "output_hashes": {
                name: cached_or_sha256(temporary / name, known_input_hashes, name)
                for name in output_names
            },
        }
        (temporary / "cache.json").write_text(
            json.dumps(checkpoint, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
            newline="",
        )
        if cache_dir.exists():
            shutil.rmtree(cache_dir)
        os.replace(temporary, cache_dir)
        return cache_dir, False, chromosome_key
    except BaseException:
        if temporary.exists():
            failed_root = workspace_join(server_dir, "grt/failed")
            failed_root.mkdir(parents=True, exist_ok=True)
            failed_dir = failed_root / f"step1-validation-{chromosome_key}-{os.getpid()}"
            if failed_dir.exists():
                shutil.rmtree(failed_dir)
            os.replace(temporary, failed_dir)
        raise


def _validation_hits(rows, side, edge):
    """Report the furthest gate reached by any hit, independently per side."""
    eligible = []
    reached = 0
    for row in rows:
        span = int(row["qend"]) - int(row["qstart"])
        cut = int(row["tend" if side == "L" else "tstart"])
        if span < PATCH_MIN_MATCH:
            reached = max(reached, 1)
        elif float(row["identity"]) < PATCH_MIN_SCORE:
            reached = max(reached, 2)
        elif int(row["mapq"]) < PATCH_MIN_MAPQ:
            reached = max(reached, 3)
        elif abs(cut - edge) > PATCH_SEARCH_RANGE:
            reached = 4
        else:
            eligible.append(row)
    if not eligible:
        code = ("no_hit", "short", "low_identity", "low_mapq", "distance")[reached]
        return [], "missing_flank_" + code
    eligible.sort(key=lambda r: (-float(r["identity"]), int(r["qstart"]) - int(r["qend"]),
                                 -int(r["mapq"]), int(r["line_number"])))
    return eligible, ""


def _validate_pair(candidate, left, right, members_by_record, input_records):
    # Queries are already oriented into increasing Q, including reverse donors.
    if left["strand"] != "+" or right["strand"] != "+":
        return "candidate_validation_orientation_conflict", None
    left_cut, right_cut = int(left["tend"]), int(right["tstart"])
    s, e = int(candidate["target_start"]) - 1, int(candidate["target_end"])
    if left_cut > right_cut:
        return "candidate_validation_crossed_cut_points", None
    if left_cut > s:
        return "candidate_validation_left_cut_does_not_cover_gap", None
    if right_cut < e:
        return "candidate_validation_right_cut_does_not_cover_gap", None
    la, ra = candidate.get("left_alignment"), candidate.get("right_alignment")
    delta = PATCH_CUT_POLICY["max_anchor_displacement_bp"]
    if (not la or not ra or la["orientation"] != ra["orientation"]
            or la["orientation"] != candidate["patch_orientation"]):
        return "candidate_validation_cut_outside_nominated_anchor", None
    # A MUMmer nomination can extend into a broken tip. Only retreat toward
    # retained sequence, with the donor nomination and real seam still bound.
    shifts = int(la['query_max']) - left_cut, right_cut - (int(ra['query_min']) - 1)
    reanchored = max(map(abs, shifts)) > delta
    if reanchored and (max(s-left_cut, right_cut-e) > 5000 or any(
            abs(shift) > delta and not 0 < shift <= trim
            for shift, trim in zip(shifts, (s-left_cut, right_cut-e)))):
        return "candidate_validation_cut_outside_nominated_anchor", None
    if max(s - left_cut, right_cut - e) > PATCH_CUT_POLICY["max_trim_per_flank_bp"]:
        return "candidate_validation_excessive_flank_trim", None
    length = int(candidate["patch_end"]) - int(candidate["patch_start"]) + 1
    insert_start0 = int(left["qend"])
    insert_end0 = length - int(candidate["validation_flank_length"]) + int(right["qstart"])
    expected_left, expected_right = _donor_cuts(candidate)
    if max(abs(insert_start0 - expected_left), abs(insert_end0 - expected_right)) > delta:
        return "candidate_validation_donor_cut_outside_nominated_anchor", None
    if not 0 < insert_end0 - insert_start0 <= REFILL_MAX_LENGTH:
        return "candidate_validation_invalid_insert_interval", None
    if candidate["patch_orientation"] == "+":
        local_start = int(candidate["patch_start"]) + insert_start0
        local_end = int(candidate["patch_start"]) + insert_end0 - 1
    else:
        local_start = int(candidate["patch_end"]) - insert_end0 + 1
        local_end = int(candidate["patch_end"]) - insert_start0
    member = members_by_record[str(candidate["ref_record"])]
    source_start, source_end = member_source_interval(member, local_start, local_end)
    if "_patch_record" in candidate:
        fill_sequence = _patch_slice(candidate, candidate["_patch_record"], insert_start0, insert_end0)
    else:
        fill_sequence = candidate["patch_sequence"][insert_start0:insert_end0]
    if re.search(r"N{100,}", fill_sequence):
        return "validated_patch_crosses_unresolved_gap", None
    trim = max(s-left_cut, right_cut-e)
    if trim:
        record = (input_records or {}).get(candidate['chr'])
        # A truncated Python slice must never turn a displaced tip into an
        # empty witness, even for a single-base cut.
        if (record is None or left_cut < 0 or right_cut > len(record) or
                not conserved_ends(record[left_cut:s], record[e:right_cut], fill_sequence)):
            return 'candidate_validation_unverified_flank_loss', None
        flank = int(candidate['validation_flank_length'])
        for hit, start, at_end in ((left, 0, True), (right, length-flank, False)):
            try:
                h = paired_cigar(hit.get('raw', ''))
            except ValueError:
                return 'candidate_validation_unverified_flank_loss', None
            query = (_patch_slice(candidate, candidate['_patch_record'], start, start+flank)
                     if '_patch_record' in candidate else candidate['patch_sequence'][start:start+flank])
            if (h['strand'] != '+' or h['qn'] != flank or h['tn'] != len(record) or
                    (h['a'], h['b'], h['c'], h['d']) != tuple(hit[k] for k in ('qstart','qend','tstart','tend'))):
                return 'candidate_validation_invalid_anchor', None
            paired, m, clean = anchor_stats(h, query, record, at_end)
            minimum = (5000 if trim > 5000 else min(3000, max(1000, flank//2)) if trim > 500
                       else PATCH_MIN_MATCH)
            if reanchored and (paired < 3000 or h['mq'] < 30 or 100*m < 95*h['k']):
                return 'candidate_validation_weak_retained_anchor', None
            if (not clean or m != h['m'] or paired < minimum or
                    not (30 if trim > 5000 else 20) <= h['mq'] <= 254 or
                    100*m < (95 if trim > 500 else 70)*h['k']):
                return 'candidate_validation_weak_retained_anchor', None
    # Include both revalidated donor anchors in the relied-on hull. The
    # discovery MUMmer hit can end inside a 3 kb proof window.
    a, b = candidate.get('anchor_source_interval', (source_start, source_end))
    outer_left = insert_start0-int(left['qstart'])
    outer_right = int(right['qend'])-int(right['qstart'])
    if candidate.get('orientation') == '-':
        outer_left, outer_right = outer_right, outer_left
    return "", {
        "anchor_source_interval": (min(a,source_start-outer_left), max(b,source_end+outer_right)),
        "validated_context": (int(left["tstart"]) + 1, int(right["tend"])),
        "source_start": source_start,
        "source_end": source_end,
        "trim_left": int(candidate["target_start"]) - 1 - left_cut,
        "trim_right": right_cut - int(candidate["target_end"]),
        "input_start": left_cut + 1,
        "input_end": right_cut,
        "fill_length": len(fill_sequence),
        "fill_sequence": fill_sequence,
        "identity": (float(candidate["identity"]) + float(left["identity"]) + float(right["identity"])) / 3,
        "aligned_length": (int(candidate["aligned_length"]) + int(left["block_length"])
                           + int(right["block_length"])),
        "mapq": min(int(left["mapq"]), int(right["mapq"])),
        "anchor_lines": [left.get("raw"), right.get("raw")],
        "validation_left_line": left["line_number"],
        "validation_right_line": right["line_number"],
        "validation_passed": True,
        "outcome": "candidate",
        "reason": "",
    }


def _step1_ref_error(candidate, result, policy):
    """Distance from this candidate splice to the frozen reference axis (bp)."""
    if not policy or not policy.locus or not policy.paths:
        return None
    chrom = str(candidate["chr"])
    path = policy.paths.get(chrom)
    if chrom not in policy.axes or not path:
        return None
    from .stage_io import slice_path
    from .structural_support import project_edge

    total_len = sum(int(seg["length"]) for seg in path)

    def project(ds, contig, base, orientation, *, near=None):
        hits = policy.locus.alignments(ds, contig)
        hi_pts = {project_edge(h, base) for h in hits if h["ops"] and h["t"] == chrom
                  and h["strand"] == orientation and not h["secondary"] and not h["window"]
                  and 30 <= h["mq"] <= 254 and h["a"] <= base < h["b"]}
        if len(hi_pts) == 1:
            return next(iter(hi_pts))
        if hi_pts and near is not None:
            return min(hi_pts, key=lambda p: abs(p - near))
        lo_pts = {project_edge(h, base) for h in hits if h["ops"] and h["t"] == chrom
                  and h["strand"] == orientation and not h["secondary"] and not h["window"]
                  and 0 <= h["mq"] <= 254 and h["a"] <= base < h["b"]}
        if len(lo_pts) == 1:
            return next(iter(lo_pts))
        if lo_pts and near is not None:
            return min(lo_pts, key=lambda p: abs(p - near))
        return None

    cuts = (int(result["input_start"]) - 2, int(result["input_end"]))
    ds, contig = str(candidate["source_dataset"]), str(candidate["source_contig"])
    orient = str(candidate["orientation"])
    edges = (
        (int(result["source_start"]) - 2, int(result["source_end"]))
        if orient == "+"
        else (int(result["source_end"]), int(result["source_start"]) - 2)
    )
    expected_pts, distances = [], []
    for cut, edge in zip(cuts, edges):
        if cut < 0 or cut >= total_len:
            expected_pts.append(None)
            continue
        seg, = slice_path(path, cut, cut + 1)
        if seg["segment_kind"] != "source":
            expected_pts.append(None)
            continue
        exp = project(seg["dataset_name"], seg["contig_name"], int(seg["source_start"]) - 1, seg["orientation"])
        expected_pts.append(exp)
        if exp is not None and edge >= 0:
            act = project(ds, contig, edge, orient, near=exp)
            if act is not None:
                distances.append(abs(act - exp))
    span_err = None
    if expected_pts[0] is not None and expected_pts[1] is not None and expected_pts[1] >= expected_pts[0]:
        fill_len = int(result.get("fill_length", 0))
        span_err = abs(fill_len - (expected_pts[1] - expected_pts[0] - 1))
    if len(distances) == 2:
        return max(max(distances), span_err) if span_err is not None else max(distances)
    return span_err


def validate_step1_candidates(
    candidates: list[dict[str, object]],
    validation_rows: list[dict[str, object]],
    members_by_record: dict[str, dict[str, str]],
    rejections: list[dict[str, object]],
    *, input_records=None, assignment_policy=None,
) -> None:
    by_flank = defaultdict(list)
    for row in validation_rows:
        by_flank[row["candidate_id"], row["side"]].append(row)
    for candidate in candidates:
        if candidate["reason"]:
            continue
        cid = candidate["candidate_id"]
        ls, lcode = _validation_hits(by_flank[cid, "L"], "L", int(candidate["target_start"]) - 1)
        rs, rcode = _validation_hits(by_flank[cid, "R"], "R", int(candidate["target_end"]))
        reason = ""
        winner = rank = geometry = None
        ambiguous = False
        if lcode or rcode:
            reason = "candidate_validation_missing_flank"
            candidate["missing_flanks"] = {k: v for k, v in (("L", lcode), ("R", rcode)) if v}
        for left in ls:
            for right in rs:
                failure, result = _validate_pair(candidate, left, right, members_by_record, input_records)
                if failure:
                    reason = reason or failure
                    continue
                if (result['trim_left'] or result['trim_right']) and any(
                    other['block_length'] >= .85*hit['block_length'] and other['identity'] >= hit['identity']-.02
                    and (other['strand'], other['tstart']-other['qstart']) != ('+', hit['tstart']-hit['qstart'])
                    for hit, side in ((left, 'L'), (right, 'R')) for other in by_flank[cid, side]
                ):
                    reason = reason or 'candidate_validation_ambiguous_pair'
                    continue
                ref_err = _step1_ref_error(candidate, result, assignment_policy)
                ref_rank = ref_err if ref_err is not None else UNKNOWN_REF_DISTANCE
                # Use the same displacement preference as patch arbitration,
                # breaking competing cuts by reference consistency when available.
                score = (result["trim_left"] + result["trim_right"], ref_rank, -result["identity"],
                         -result["aligned_length"], -result["mapq"])
                cuts = tuple(result[k] for k in ("input_start", "input_end", "source_start", "source_end"))
                if rank is None or score < rank:
                    winner, rank, geometry, ambiguous = result, score, cuts, False
                elif score == rank and cuts != geometry:
                    # With reference confirmation at the same locus, keep the deterministic
                    # reference-consistent splice rather than abstaining on an allelic tie.
                    if ref_err is None or ref_err > MAX_REF_CONSISTENCY_BP:
                        ambiguous = True
        candidate.pop("_patch_record", None)
        if winner and not ambiguous:
            candidate.update(winner)
            continue
        if ambiguous:
            reason = "candidate_validation_ambiguous_pair"
        candidate.update(outcome="rejected", reason=reason)
        rejections.append(dict(stage="step1", chr=candidate["chr"], object_id=candidate["object_id"],
                               candidate_id=cid, left_line=ls[0]["line_number"] if ls else "",
                               right_line=rs[0]["line_number"] if rs else "", reason=reason))


def arbitrate_structural_candidates(
    candidates: list[dict[str, object]],
    gaps: list[dict[str, object]],
    *, source_guard=None,
) -> list[dict[str, object]]:
    """Choose deterministic fixer edits in chromosome/gap order.

    Keep complete coverage accounting for the original gap inventory. Ordinary
    guides may authorize only proven junctions, never a donated sequence.
    """
    by_object: dict[str, list[dict[str, object]]] = defaultdict(list)
    reject_unproven_structural_edits(candidates)
    for candidate in candidates:
        by_object[str(candidate["object_id"])].append(candidate)
    accepted_by_chr: dict[str, list[dict[str, object]]] = defaultdict(list)
    ordered_gaps = sorted(
        gaps,
        key=lambda row: (str(row["chr"]), int(row["start0"]), str(row["object_id"])),
    )
    gaps_by_chr: dict[str, list[dict[str, object]]] = defaultdict(list)
    for gap in ordered_gaps:
        gaps_by_chr[str(gap["chr"])].append(gap)
    for gap in ordered_gaps:
        chromosome = str(gap["chr"])
        object_id = str(gap["object_id"])
        gap_start = int(gap["start0"]) + 1
        gap_end = int(gap["end0"])
        covering = next(
            (
                row
                for row in accepted_by_chr[chromosome]
                if int(row["input_start"]) <= gap_start
                and int(row["input_end"]) >= gap_end
            ),
            None,
        )
        rows = by_object.get(object_id, [])
        if covering is not None:
            covered = covering.setdefault(
                "covered_object_ids", [str(covering["object_id"])]
            )
            if object_id not in covered:
                covered.append(object_id)
            for row in rows:
                if row.get("outcome") == "candidate":
                    row["outcome"] = "conflicted"
                    row["reason"] = (
                        "absorbed_by_structural_candidate:"
                        f"{covering['candidate_id']}"
                    )
            continue
        eligible = sorted(
            (row for row in rows if row.get("outcome") == "candidate"),
            key=lambda row: (
                row.get("assignment_decision", {}).get("tier", 0),
                -reference_overlap_score(row),
                -float(row["identity"]),
                -int(row["aligned_length"]),
                int(row["input_start"]),
                int(row["input_end"]),
                str(row["candidate_id"]),
            ),
        )
        # A structural edit can absorb whole GAPs in either direction, but
        # must never cut through another GAP and leave an unmappable N fragment.
        for row in eligible:
            partial = next((
                other for other in gaps_by_chr[chromosome]
                if intervals_overlap(
                    int(row["input_start"]), int(row["input_end"]),
                    int(other["start0"]) + 1, int(other["end0"]),
                ) and not (
                    int(row["input_start"]) <= int(other["start0"]) + 1
                    and int(row["input_end"]) >= int(other["end0"])
                )
            ), None)
            if partial is not None:
                row["outcome"] = "rejected"
                row["reason"] = f"structural_edit_partially_overlaps_gap:{partial['object_id']}"
        eligible = [row for row in eligible if row.get("outcome") == "candidate"]
        selected = None
        for row in eligible:
            if any(
                intervals_overlap(
                    int(row["input_start"]), int(row["input_end"]), int(o["input_start"]), int(o["input_end"])
                )
                for o in accepted_by_chr[chromosome]
            ):
                continue
            if source_guard is not None:
                row["interval_edit_kind"] = "remove"
                rejection = source_guard.try_accept(row)
                if rejection:
                    row.update(outcome="rejected", reason=rejection)
                    continue
            selected=row;break
        for row in eligible:
            if row.get("outcome") != "candidate": continue
            if row is selected:
                row["outcome"] = "accepted"
                row["reason"] = "accepted_by_structural_gap_order"
                row["source_consumable"] = False
                # Register ALL covered origins now, including earlier GAPs
                # whose own candidates were absent/rejected. Keep the selected
                # object's identity first, even when it is not the leftmost GAP.
                row["covered_object_ids"] = [object_id, *[
                    str(other["object_id"])
                    for other in gaps_by_chr[chromosome]
                    if str(other["object_id"]) != object_id
                    and int(row["input_start"]) <= int(other["start0"]) + 1
                    and int(row["input_end"]) >= int(other["end0"])
                ]]
                accepted_by_chr[chromosome].append(row)
            else:
                row["outcome"] = "conflicted" if selected is None else "rejected"
                row["reason"] = (
                    "target_interval_overlaps_prior_structural_edit"
                    if selected is None
                    else "lower_ranked_structural_candidate_for_object"
                )
    return sorted(
        candidates,
        key=lambda row: (
            str(row["chr"]),
            int(row["target_start"]),
            str(row["candidate_id"]),
        ),
    )



def _screen_pair(gap, ref_record, member, record_length, left, right, *, expanded):
    base = {
        "stage": "step1",
        "chr": gap["chr"],
        "object_id": gap["object_id"],
        "left_line": left["line_number"],
        "right_line": right["line_number"],
    }
    reason = ""
    if left["orientation"] != right["orientation"]:
        reason = "mummer_anchor_orientation_conflict"
    elif int(right["query_min"]) - int(left["query_max"]) > PATCH_MAX_ANCHOR_DISTANCE:
        reason = "mummer_anchor_distance_gt_1000000"
    orientation = str(left["orientation"])
    if orientation == "+":
        donor_left = int(left["ref_max"])
        donor_right = int(right["ref_min"])
    else:
        donor_left = int(right["ref_max"])
        donor_right = int(left["ref_min"])
    if not reason and donor_left >= donor_right:
        reason = "mummer_anchor_order_or_overlap_invalid"
    if expanded and reason:
        # Preserve the top two rejection ledger, but do not materialize an
        # expanded Cartesian product of orientation/order failures.
        return None
    patch_start = max(1, donor_left - PATCH_FLANK + 1)
    patch_end = min(record_length, donor_right + PATCH_FLANK - 1)
    if patch_start >= patch_end:
        if not reason:
            reason = "empty_patch_interval"
        # Rejected pairs remain in the evidence registry. Give
        # them the increasing donor-local span covered by both
        # raw anchors instead of serializing the non-executable
        # reversed patch interval into the public contract.
        patch_start = min(int(left["ref_min"]), int(right["ref_min"]))
        patch_end = max(int(left["ref_max"]), int(right["ref_max"]))
    source_start, source_end = member_source_interval(member, patch_start, patch_end)
    payload = {
        "stage": "step1",
        "object_id": gap["object_id"],
        "member_id": member["member_id"],
        "patch_start": patch_start,
        "patch_end": patch_end,
        "orientation": orientation,
        "left_line": left["line_number"],
        "right_line": right["line_number"],
    }
    candidate_id = stable_id("step1-candidate", payload, 24)
    candidate = {
        "candidate_id": candidate_id,
        **base,
        "action": "patch",
        "member_id": member["member_id"],
        "ref_record": ref_record,
        "source_dataset": member["dataset_name"],
        "source_contig": member["contig_name"],
        "source_start": source_start,
        "source_end": source_end,
        "orientation": orientation,
        "target_start": int(gap["start0"]) + 1,
        "target_end": int(gap["end0"]),
        "input_start": int(gap["start0"]) + 1,
        "input_end": int(gap["end0"]),
        "trim_left": 0,
        "trim_right": 0,
        "fill_length": patch_end - patch_start + 1,
        "identity": (float(left["identity"]) + float(right["identity"])) / 2,
        "aligned_length": int(left["query_aligned"]) + int(right["query_aligned"]),
        "mapq": 0,
        "patch_start": patch_start,
        "patch_end": patch_end,
        "patch_orientation": orientation,
        "direct_patch_anchor_pair": True,
        "anchor_source_interval": member_source_interval(member,
            min(int(left['ref_min']),int(right['ref_min'])),
            max(int(left['ref_max']),int(right['ref_max']))),
        "left_alignment": left,
        "right_alignment": right,
        "validation_passed": False,
        "outcome": "rejected" if reason else "candidate",
        "reason": reason,
        "event_id": "",
        "final_path_segment_id": "",
    }
    length = patch_end - patch_start + 1
    flank = _validation_flank(length)
    if not reason and _impossible_insert(candidate, length, flank):
        reason = "candidate_validation_invalid_insert_interval"
        candidate.update(outcome="rejected", reason=reason)
    if expanded and (reason or flank < PATCH_MIN_MATCH):
        return None
    return candidate


def _local_screen(gap, ref_record, member, record_length, left_rows, right_rows):
    """Expand the nearest two only if that square has no legal nomination."""
    previous, limit = 0, 2
    while True:
        found = False
        for li, left in enumerate(left_rows[:limit]):
            # Each shell visits each new pair exactly once.
            for right in right_rows[previous if li < previous else 0:limit]:
                candidate = _screen_pair(gap, ref_record, member, record_length, left, right,
                                         expanded=previous > 0)
                if candidate is None:
                    continue
                yield candidate
                if not candidate["reason"] and _validation_flank(candidate["fill_length"]) >= PATCH_MIN_MATCH:
                    found = True
        if found or limit >= max(len(left_rows), len(right_rows)):
            return
        previous, limit = limit, 2 * limit


def build_step1_candidates(
    gaps: list[dict[str, object]],
    alignments: list[dict[str, object]],
    members_by_record: dict[str, dict[str, str]],
    donor_records: dict[str, str],
    *, use_index: bool = False,
) -> tuple[list[dict[str, object]], list[dict[str, object]]]:
    grouped: dict[tuple[str, str], list[dict[str, object]]] = defaultdict(list)
    for alignment in alignments:
        grouped[(str(alignment["chr"]), str(alignment["ref_record"]))].append(alignment)
    grouped_by_chr = defaultdict(list)
    for (chrom, record), rows in sorted(grouped.items()):
        grouped_by_chr[chrom].append((record, Step1MemberIndex(rows)))
    candidates: list[dict[str, object]] = []
    rejections: list[dict[str, object]] = []
    # A legal cut can be at most one trim plus one displacement from its
    # nominated gap edge. Both execution profiles use the same local index.
    reach = PATCH_CUT_POLICY["max_trim_per_flank_bp"] + PATCH_CUT_POLICY["max_anchor_displacement_bp"]
    for gap in gaps:
        chromosome = str(gap["chr"])
        start, end = int(gap["start0"]), int(gap["end0"])
        for ref_record, index in grouped_by_chr[chromosome]:
            left_rows, right_rows = index.gap_anchors(
                start, end, reach, PATCH_CUT_POLICY["max_anchor_displacement_bp"])
            if not left_rows or not right_rows:
                continue
            for candidate in _local_screen(gap, ref_record, members_by_record[ref_record],
                                           len(donor_records[ref_record]), left_rows, right_rows):
                candidates.append(candidate)
                if candidate["reason"]:
                    rejections.append({key: candidate[key] for key in REJECTION_FIELDS})
    return candidates, rejections



def step1_strategy(gap_count: int, patch_candidate_count: int, accepted_patch_count: int) -> str:
    """Return the LGZ controller branch for one chromosome."""
    if gap_count == 0:
        return "no_gaps"
    if patch_candidate_count == 0:
        return "no_patch_fixer"
    if accepted_patch_count < gap_count:
        return "full_fixer_reuse_patches"
    return "partial_success_no_fixer"



def step1_strategy_applied(strategy: str, *, patches=0, fixes=0) -> str:
    """Map the controller branch to the contract's execution vocabulary."""
    if patches:
        return "fixer_and_reused_patches" if fixes else "patcher_result"
    if strategy in {"no_gaps", "partial_success_no_fixer"}:
        return "patcher_result"
    return "fixer_only"


def step1_strategies(chromosomes, gaps, patches, structural):
    """v2: retain reserved patches, distinguish actual mixed execution from attempts."""
    result = []
    for chrom in chromosomes:
        n = sum(g["chr"] == chrom for g in gaps)
        proposed = [r for r in patches if r["chr"] == chrom]
        fallback = [r for r in structural if r["chr"] == chrom]
        accepted = sum(r["outcome"] == "accepted" for r in proposed)
        fixed = sum(r["outcome"] == "accepted" for r in fallback)
        validated = sum(bool(r.get("validation_passed")) for r in proposed)
        if not accepted <= validated <= len(proposed) or accepted + fixed > n:
            fail(f"inconsistent Step1 arbitration counts: {chrom}")
        strategy = step1_strategy(n, len(proposed), accepted)
        applied = step1_strategy_applied(strategy, patches=accepted, fixes=fixed)
        if 0 < accepted < n:
            reason = STEP1_CONTROLLER + (":mixed" if fixed else ":no_safe_residual_edit")
        elif not n:
            reason = "chromosome_has_no_gap_objects"
        elif accepted:
            reason = "at_least_one_validated_patch_accepted"
        else:
            reason = "patchrepair_structural_fixer_accepted" if fixed else "no_safe_structural_fixer_edit"
        result.append(dict(chr=chrom, strategy=strategy, strategy_applied=applied, gap_count=n,
                           patch_candidate_count=len(proposed), validated_patch_count=validated,
                           accepted_patch_count=accepted, fallback_candidate_count=len(fallback),
                           accepted_fallback_count=fixed, reason=reason))
    return result


def verify_step1_publication(gaps, frozen_records, events, attempts, sources, output_records, frozen_paths, output_paths):
    from .contract.validator import check_step1_lineage
    expected = sorted(g["object_id"] for g in gaps)
    if any(sorted(r["object_id"] for r in rows) != expected for rows in (events, attempts)):
        fail("Step1 must account for each original gap exactly once")
    by_chrom = defaultdict(list)
    for event in events:
        by_chrom[event["chr"]].append(event)
    for chrom, sequence in frozen_records.items():
        replayed = replay_round_records({chrom: sequence}, by_chrom[chrom], sources)
        if replayed[chrom] != output_records[chrom]:
            fail(f'Step1 edits do not replay from frozen Q0 on {chrom}')
        edits = [e for e in by_chrom[chrom] if e.get("edit") and e["status"] in ("accepted", "superseded")]
        check_step1_lineage(chrom, frozen_paths[chrom], output_paths[chrom], edits)


def run_step1(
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
    consumed: list[dict[str, object]],
    tools: dict[str, dict[str, str]],
    minimap: dict[str, str],
    threads: int,
    repair_mode: str = DEFAULT_REPAIR_MODE,
    mummer_scope: str = DEFAULT_STEP1_MUMMER_SCOPE,
    execution_profile: str = DEFAULT_EXECUTION_PROFILE,
    source_authorization=None,
    frozen_q0_digest=None,
) -> tuple[dict[str, object], bool]:
    stage = "step1"
    authorization = source_authorization or SourceAuthorization.load(server_dir, sources, stage="step1")
    if authorization.assignment_policy:
        authorization.assignment_policy.paths = input_paths
        authorization.assignment_policy.locality_threads = execution_threads(threads)
    authorization.validate_paths(input_paths)
    if repair_mode not in REPAIR_MODES:
        fail(f"unsupported Step1 repair mode: {repair_mode}")
    if mummer_scope not in MUMMER_SCOPES:
        fail(f"unsupported Step1 MUMmer scope: {mummer_scope}")
    q_input_sha256 = frozen_q0_digest or sha256_file(workspace_join(server_dir, "grt/q/q0.fa"))
    if execution_profile not in EXECUTION_PROFILES:
        fail(f"unsupported execution profile: {execution_profile}")
    precedence = stage0_mode() if authorization.assignment_policy else None
    donor_fragment_index_sha256 = sha256_file(
        workspace_join(server_dir, "metadata/grt_donor_fragments.tsv")
    )
    fingerprint_payload = {
        "workflow": WORKFLOW,
        "engine_version": ENGINE_VERSION,
        "engine_sha256": ENGINE_SHA256,
        "stage": stage,
        "source_authorization": authorization.fingerprint,
        "applied_candidate_backlink_version": STEP1_BACKLINK_VERSION,
        **({"dovetail_competition": DOVETAIL_COMPETITION} if precedence == STAGE0_BEFORE_MUMMER else {}),
        **({"stage0_dovetail": precedence, "assignment_policy": authorization.assignment_policy.binding, "assignment_proof_inputs": authorization.assignment_policy.input_identity} if authorization.assignment_policy else {}),
        **({"reference_locality": locality} if (locality := locality_identity(authorization.assignment_policy)) else {}),
        "q_version": "q0",
        "q_source_sha256": q_input_sha256,
        "q_segments_sha256": json_hash(input_q_rows),
        "donor_set_id": donor_set["donor_set_id"],
        "donor_target_sha256": donor_set["fasta_sha256"],
        "donor_fragment_index_sha256": donor_fragment_index_sha256,
        "tools": {name: command_identity(value) for name, value in {**tools, "minimap2": minimap}.items()},
        "mummer_parameters": lgz_mummer_parameters(threads),
        "mummer_scope": mummer_scope,
        "window_policy": WINDOW_POLICY if mummer_scope == "gap-screen" else None,
        **step12_screen_aligner_fingerprint(mummer_scope, donor_members, minimap),
        "execution_profile": execution_profile,
        "execution_helper_sha256": EXECUTION_HELPER_SHA256 if execution_profile == "optimized" else None,
        "validation_parameters": {
            "preset": MINIMAP_PRESET,
            "flank": PATCH_FLANK,
            "min_score": PATCH_MIN_SCORE,
            "min_match": PATCH_MIN_MATCH,
            "min_mapq": PATCH_MIN_MAPQ,
            "search_range": PATCH_SEARCH_RANGE,
            "cut_policy": PATCH_CUT_POLICY,
        },
        "fallback_parameters": {
            "repair_mode": repair_mode,
            "source_structural_support": SOURCE_SUPPORT_POLICY,
            "controller": STEP1_CONTROLLER,
            "composer": "single_working_axis_v1",
            "strategies": [
                "no_patch_fixer",
                "full_fixer_reuse_patches",
                "partial_success_no_fixer",
            ],
        },
        "consumed_intervals_sha256": json_hash(consumed),
    }
    fingerprint = json_hash(fingerprint_payload)
    cached = checkpoint_result(server_dir, stage, fingerprint)
    if cached is not None:
        if authorization.assignment_policy:
            authorization.assignment_policy.verify_cached_evidence("step1")
        print(f"LGZ step1 cache hit: {fingerprint}")
        return cached, True
    invalidate_step12_from(server_dir, stage)
    artifact_relpath = "grt/evidence/step1"
    artifact_dir = workspace_join(server_dir, artifact_relpath)
    artifact_dir.parent.mkdir(parents=True, exist_ok=True)
    temporary = Path(tempfile.mkdtemp(prefix=".step1.", dir=artifact_dir.parent))
    q_output_temporary = workspace_join(server_dir, f"grt/q/.q1.fa.tmp.{os.getpid()}")
    try:
        # Published D0 members are whole, forward source records. Reuse their
        # original strings; the entry context already bound the D0 FASTA and registry.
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

        if authorization.assignment_policy:
            (temporary / "assignment_snapshot.json").write_bytes(authorization.assignment_policy.payload)
            authorization.load_suppression([])  # start from pristine Q0 even if the caller reused its context
            if authorization.assignment_policy.locality_active:
                (temporary / LOCALITY_NAME).write_bytes(authorization.assignment_policy.locality().payload)

        frozen_records, frozen_paths = input_records, input_paths
        original_gaps = [g for chrom in chromosome_order for g in gap_objects(chrom, "q0", input_records[chrom])]
        early_events, early_evidence = [], []
        if precedence == STAGE0_BEFORE_MUMMER:
            input_paths, early_events, early_evidence = stage0_dovetails(
                server_dir, temporary, run_id, input_paths, original_gaps, sources, minimap, authorization,
                threads=execution_threads(threads),
            )
        if authorization.assignment_policy:
            authorization.assignment_policy.paths = input_paths
        working_axis = "after_stage0_dovetail" if early_events else "q0"
        cuts = Stage0Cuts(early_events)
        if early_events:
            input_records = dict(input_records)
            for chrom in cuts.by_chr:
                input_records[chrom] = path_sequence(input_paths[chrom], sources)
            input_q_rows = ([r for r in input_q_rows if r["chr"] not in cuts.by_chr]
                            + q_rows_for_paths("q0", list(cuts.by_chr), input_paths))
        gaps = list(cuts.residual(original_gaps, {e["object_id"] for e in early_events}))
        remaining = defaultdict(list)
        for gap in gaps:
            remaining[gap['chr']].append(gap)

        def resolve_fences(chromosome, rows):
            clipped = fenced_edge_rows(rows, authorization.fences)
            if not clipped:
                return set()
            gaps = remaining[chromosome]
            structural = build_structural_pool(gaps, rows, members_by_record, repair_mode,
                input_paths=input_paths, sources=sources, input_records=input_records,
                use_index=execution_profile == 'optimized', overlap_support=overlap_support(), assignment_policy=authorization.assignment_policy)
            annotate_candidate_fragments(structural, donor_members, fragment_rows)
            cuts.protect_seams(structural)
            needed = fence_resolution_partitions(structural, clipped)
            # Use validated addition coordinates, not the untrimmed extraction interval.
            patches, rejected = build_step1_candidates(gaps, rows, members_by_record, donor_records,
                                                       use_index=execution_profile == 'optimized')
            if authorization.assignment_policy:
                authorization.assignment_policy.annotate(patches, 'addition', preliminary=True)
            if any(c['outcome'] == 'candidate' and (c['left_line'] in clipped or c['right_line'] in clipped)
                   for c in patches):
                queries, mapping = build_validation_queries(patches, donor_records)
                paf = []
                if queries:
                    cached, _, _ = cached_validation_alignment(
                        server_dir, chromosome, q_input_sha256,
                        input_records[chromosome], queries, mapping, donor_set, minimap, threads,
                        donor_fragment_index_sha256=donor_fragment_index_sha256,
                    )
                    paf = parse_validation_paf(cached/'result.paf', mapping, chromosome, len(input_records[chromosome]))
                validate_step1_candidates(
                    patches, paf, members_by_record, rejected,
                    input_records=input_records, assignment_policy=authorization.assignment_policy,
                )
                reject_candidates_spanning_other_gaps(patches, gaps, rejected)
                annotate_candidate_fragments(patches, donor_members, fragment_rows)
                cuts.protect_seams(patches)
                fence_resolution_partitions(patches, clipped, needed)
            return needed

        donor_scope = build_donor_scope(authorization.assignment_policy, donor_members, chromosome_order, input_paths)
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
            remaining_gaps=remaining if early_events else None,
            q0_cuts={c: [[a, b] for a, b, _ in intervals] for c, intervals in cuts.by_chr.items()},
            mummer_scope=mummer_scope,
            execution_profile=execution_profile,
            donor_scope=donor_scope,
            minimap_tool=minimap,
        )
        candidates, rejections = build_step1_candidates(gaps, alignments, members_by_record, donor_records,
                                                        use_index=execution_profile == "optimized")
        if authorization.assignment_policy:
            authorization.assignment_policy.annotate(candidates, 'addition', preliminary=True)
        validation_identities: dict[str, dict[str, str]] = {}
        validation_rows: list[dict[str, object]] = []
        for chromosome in chromosome_order:
            chromosome_candidates = [row for row in candidates if row["chr"] == chromosome]
            query_records, query_map = build_validation_queries(chromosome_candidates, donor_records)
            if not query_records:
                # No mapper input, so no target FASTA, PAF, or alignment cache entry.
                skipped = temporary / "validation" / "by_chr" / stable_id("chr", chromosome, 16)
                skipped.mkdir(parents=True, exist_ok=True)
                (skipped / "command.txt").write_text("skipped: no eligible patch flanks\n", encoding="utf-8")
                print(f"LGZ step1 validation {chromosome}: skipped (no eligible patch flanks)")
                continue
            cache_dir, cache_hit, chromosome_key = cached_validation_alignment(
                server_dir,
                chromosome,
                q_input_sha256,
                input_records[chromosome],
                query_records,
                query_map,
                donor_set,
                minimap,
                threads,
                donor_fragment_index_sha256=donor_fragment_index_sha256,
            )
            print(f"LGZ step1 validation {chromosome}: {'cache hit' if cache_hit else 'computed'}")
            destination = temporary / "validation" / "by_chr" / chromosome_key
            destination.parent.mkdir(parents=True, exist_ok=True)
            copytree_hardlink(cache_dir, destination)
            cache_hashes = read_cache_output_hashes(cache_dir)
            validation_rows.extend(
                parse_validation_paf(
                    destination / "result.paf",
                    query_map,
                    chromosome,
                    len(input_records[chromosome]),
                )
            )
            validation_identities[chromosome] = {
                "query_relpath": f"{artifact_relpath}/validation/by_chr/{chromosome_key}/queries.fa",
                "query_sha256": cached_or_sha256(destination / "queries.fa", cache_hashes, "queries.fa"),
                "target_relpath": f"{artifact_relpath}/validation/by_chr/{chromosome_key}/target.fa",
                "target_sha256": cached_or_sha256(destination / "target.fa", cache_hashes, "target.fa"),
                "raw_relpath": f"{artifact_relpath}/validation/by_chr/{chromosome_key}/result.paf",
                "raw_sha256": cached_or_sha256(destination / "result.paf", cache_hashes, "result.paf"),
            }
        validate_step1_candidates(
            candidates, validation_rows, members_by_record, rejections,
            input_records=input_records, assignment_policy=authorization.assignment_policy,
        )
        cuts.protect_seams(candidates)
        reject_candidates_spanning_other_gaps(candidates, gaps, rejections)
        annotate_candidate_fragments(candidates, donor_members, fragment_rows)
        if authorization.assignment_policy:
            authorization.assignment_policy.annotate(candidates, "addition")
        # One global reservation frame survives both priority phases. Losing
        # patches cannot re-enter competition when a removal releases DNA.
        frame = authorization.frame(input_paths, donor_set["donor_set_id"], working_axis)
        patch_candidates = arbitrate(candidates, consumed, source_guard=frame)
        frozen = [row for row in patch_candidates if row["outcome"] == "accepted"]
        reserved = {row["object_id"] for row in frozen}
        fallback_gaps = [g for g in gaps if g["object_id"] not in reserved]
        fallback_candidates = build_step1_structural_fallback_candidates(
            fallback_gaps, alignments, members_by_record, repair_mode, cuts=cuts,
            use_index=execution_profile == "optimized", input_paths=input_paths, sources=sources,
            input_records=input_records, overlap_support=overlap_support(),
            assignment_policy=authorization.assignment_policy, source_guard=frame,
            inventory=gaps, frozen_patches=frozen, donor_members=donor_members, fragment_rows=fragment_rows,
        ) if fallback_gaps else []
        candidates = [*patch_candidates, *fallback_candidates]
        strategy_rows = step1_strategies(chromosome_order, gaps, patch_candidates, fallback_candidates)
        evidence_rows: list[dict[str, object]] = []
        for candidate in candidates:
            mummer_evidence_id = stable_id("ev-step1-mummer", candidate["candidate_id"], 22)
            validation_evidence_id = stable_id("ev-step1-validation", candidate["candidate_id"], 22)
            has_validation = bool(candidate.get("fallback") or candidate.get("validation_flank_length"))
            candidate["evidence_ids"] = [mummer_evidence_id, validation_evidence_id] if has_validation else [mummer_evidence_id]
            candidate["evidence_id"] = candidate["evidence_ids"][-1]
            mummer_identity, projection = mummer_evidence(mummer_identities[str(candidate["chr"])], candidate)
            screen_tool, screen_version, screen_preset, screen_params = mummer_screen_provenance(
                mummer_identity, projection, tools, minimap, threads
            )
            evidence_rows.append(
                evidence_row(
                    evidence_id=mummer_evidence_id,
                    stage="step1",
                    evidence_type="mummer_gap_anchor_pair",
                    status=str(candidate["outcome"]),
                    q_version="q0",
                    q_source_sha256=q_input_sha256,
                    query_relpath=mummer_identity["query_relpath"],
                    query_sha256=mummer_identity["query_sha256"],
                    donor_set_id=donor_set["donor_set_id"],
                    target_relpath=donor_set["fasta_relpath"],
                    target_sha256=donor_set["fasta_sha256"],
                    candidate=candidate,
                    tool=screen_tool,
                    tool_version=screen_version,
                    preset=screen_preset,
                    parameters={**screen_params, **projection},
                    raw_relpath=mummer_identity["coords_relpath"],
                    raw_sha256=mummer_identity["coords_sha256"],
                    coordinate_system="mummer_1_based_closed",
                )
            )
            if candidate.get("fallback"):
                evidence_rows.append(
                    evidence_row(
                        evidence_id=validation_evidence_id,
                        stage="step1",
                        evidence_type=(
                            "patchrepair_structural_fixer"
                            if candidate.get("structural_fallback")
                            else "correctrefill_fallback"
                        ),
                        status=str(candidate["outcome"]),
                        q_version="q0",
                        q_source_sha256=q_input_sha256,
                        query_relpath=mummer_identity["query_relpath"],
                        query_sha256=mummer_identity["query_sha256"],
                        donor_set_id=donor_set["donor_set_id"],
                        target_relpath=donor_set["fasta_relpath"],
                        target_sha256=donor_set["fasta_sha256"],
                        candidate=candidate,
                        tool="grt_step2_structural_adapter",
                        tool_version=str(ENGINE_VERSION),
                        preset=(
                            "grt-type1-type6-structural-fixer"
                            if candidate.get("structural_fallback")
                            else "grt-type1-type6-source-retry"
                        ),
                        parameters={
                            "repair_mode": repair_mode,
                            **projection,
                            "fallback_strategy": candidate.get("fallback_strategy", ""),
                            "parent_candidate_id": candidate.get("fallback_parent_candidate_id", ""),
                            "source_structural_support": candidate.get("source_structural_support"),
                            "source_overlap_support": candidate.get("source_overlap_support"),
                        },
                        raw_relpath=mummer_identity["coords_relpath"],
                        raw_sha256=mummer_identity["coords_sha256"],
                        coordinate_system="mummer_1_based_closed",
                    )
                )
            elif has_validation:
                validation_identity = validation_identities[str(candidate["chr"])]
                evidence_rows.append(
                    evidence_row(
                        evidence_id=validation_evidence_id,
                        stage="candidate_validation",
                        evidence_type="patch_flank_revalidation",
                        status=str(candidate["outcome"]),
                        q_version="q0",
                        q_source_sha256=q_input_sha256,
                        query_relpath=validation_identity["query_relpath"],
                        query_sha256=validation_identity["query_sha256"],
                        donor_set_id="",
                        target_relpath=validation_identity["target_relpath"],
                        target_sha256=validation_identity["target_sha256"],
                        candidate=candidate,
                        tool="minimap2",
                        tool_version=minimap["version"],
                        preset=MINIMAP_PRESET,
                        parameters={**fingerprint_payload["validation_parameters"],
                                    **({"missing_flanks": candidate["missing_flanks"]}
                                       if "missing_flanks" in candidate else {})},
                        raw_relpath=validation_identity["raw_relpath"],
                        raw_sha256=validation_identity["raw_sha256"],
                        coordinate_system="paf_0_based_half_open",
                    )
                )
        plan = Step1StructuralPlan(fallback_candidates)
        output_paths, output_records, patch_events, usage_rows, patch_attempts = apply_round(
            run_id, stage, "q0", "q1", chromosome_order, input_paths, input_records,
            gaps, patch_candidates, assignments, q_input_sha256, sources, action="patch", structural_plan=plan,
        )
        authorization.validate_paths(output_paths)
        q_output_sha256 = write_fasta_and_sha256(
            q_output_temporary,
            [
                (chromosome, output_records[chromosome])
                for chromosome in chromosome_order
            ],
        )
        for event in patch_events:
            event["q_after"]["sha256"] = q_output_sha256
        structural_events, structural_attempts = build_step1_structural_events(
            run_id,
            q_input_sha256,
            q_output_sha256,
            fallback_gaps,
            fallback_candidates,
            plan.prototypes,
            plan.origins,
        )
        events = [*patch_events, *structural_events]
        attempts = [*patch_attempts, *structural_attempts]
        counts = defaultdict(int)
        for row in candidates:
            counts[row["object_id"]] += 1
        for attempt in attempts:
            attempt["candidate_count"] = counts[attempt["object_id"]]
        if early_events:
            # All other edits were decided on the private path. Publish Q0 positions
            # (and keep the raw working-axis evidence reproducible from the cuts).
            cuts.project_step1(events, evidence_rows)
            events = [*early_events, *events]
            for e, r in zip(early_events, early_evidence, strict=True):
                r['q_source_sha256'] = e['q_before']['sha256'] = q_input_sha256
                seam = boundary_after_edits(e, events)
                e['q_after'].update(start=seam, end=seam, sha256=q_output_sha256)
                attempts.append(dict(attempt_id=stable_id('attempt', [run_id, stage, e['object_id']], 22),
                                     chr=e['chr'], object_id=e['object_id'], stage=stage, status='accepted',
                                     reason=e['reason'], candidate_count=1, accepted_event_id=e['event_id']))
            evidence_rows.extend(early_evidence)
        verify_step1_publication(original_gaps, frozen_records, events, attempts, sources, output_records,
                                 frozen_paths, output_paths)
        strategies = {r["chr"]: r["strategy"] for r in strategy_rows}
        for event in events:
            event["strategy"] = strategies[event["chr"]]
        for row in usage_rows:
            row["donor_set_id"] = donor_set["donor_set_id"]
        q_rows = q_rows_for_paths("q1", chromosome_order, output_paths)
        if any(event["q_after"]["sha256"] != q_output_sha256 for event in events):
            fail("internal step1 q output hash disagreement")
        fields = CANDIDATE_FIELDS
        public_rows = candidate_table_rows(candidates)
        if early_events:
            # The existing columns remain on the working axis (raw replay). The
            # additional columns expose the public Q0 endpoints without ambiguity.
            coords = ('input_start', 'input_end', 'target_start', 'target_end')
            fields = [*fields, *('q0_' + k for k in coords)]
            public_rows = (dict(r, **{'q0_' + k: cuts.frozen(r['chr'], int(r[k])) for k in coords})
                           for r in public_rows)
        write_tsv(temporary / "candidates.tsv", fields, public_rows)
        write_tsv(temporary / "rejections.tsv", REJECTION_FIELDS, rejections)
        write_tsv(temporary / "q_segments.tsv", Q_SEGMENT_FIELDS, q_rows)
        if authorization.assignment_policy:
            from .donor_assignment_policy import audit_rows

            atomic_write_json(temporary/'assignment_decisions.json', audit_rows(candidates))
        attach_authorizations(evidence_rows, candidates)
        write_tsv(temporary / "evidence.tsv", EVIDENCE_FIELDS, evidence_rows)
        write_tsv(temporary / "usage.tsv", USAGE_FIELDS, usage_rows)
        write_tsv(temporary / "gap_attempts.tsv", ATTEMPT_FIELDS, attempts)
        write_tsv(temporary / "strategy.tsv", STRATEGY_FIELDS, strategy_rows)
        write_jsonl(temporary / "events.jsonl", events)
        accepted_intervals = [
            {
                "candidate_id": row["candidate_id"],
                "source_dataset": row["source_dataset"],
                "source_contig": row["source_contig"],
                "source_start": row["source_start"],
                "source_end": row["source_end"],
                "stage": stage,
            }
            for row in candidates
            if row["outcome"] == "accepted" and row.get("source_consumable", True)
        ]
        result: dict[str, object] = {
            "workflow": WORKFLOW,
            "engine_version": ENGINE_VERSION,
            "engine_sha256": ENGINE_SHA256,
            "stage": stage,
            "input_fingerprint": fingerprint,
            "decision_policy": SOURCE_SUPPORT_POLICY["decision_policy"],
            "patch_cut_policy": PATCH_CUT_POLICY,
            "q_input_version": "q0",
            "q_input_sha256": q_input_sha256,
            "q_output_version": "q1",
            "q_output_sha256": q_output_sha256,
            "donor_set_id": donor_set["donor_set_id"],
            "target_sha256": donor_set["fasta_sha256"],
            "q_rows": q_rows,
            "evidence_rows": evidence_rows,
            "usage_rows": usage_rows,
            "events": events,
            "attempts": attempts,
            "strategies": strategy_rows,
            "fallback_candidate_count": len(fallback_candidates),
            "accepted_intervals": accepted_intervals,
        }
        if mummer_scope == "gap-screen":
            result["mummer_scope_receipts"] = [
                {field: task[field] for field in ("chr", *SCOPE_FIELDS, "cache_key")}
                for task in mummer_tasks
            ]
        (temporary / "result.json").write_text(
            json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
            newline="",
        )
        commit_stage_directory(temporary, artifact_dir)
        os.replace(q_output_temporary, workspace_join(server_dir, "grt/q/q1.fa"))
        output_relpaths = [
            path.relative_to(server_dir).as_posix() for path in artifact_dir.rglob("*") if path.is_file()
        ] + ["grt/q/q1.fa"]
        write_checkpoint(
            server_dir,
            stage,
            fingerprint,
            fingerprint_payload,
            f"{artifact_relpath}/result.json",
            output_relpaths,
            precomputed_hashes={"grt/q/q1.fa": q_output_sha256},
        )
        print(
            f"LGZ step1 complete: gaps={len(gaps)}, candidates={len(candidates)}, "
            f"accepted={sum(row['outcome'] == 'accepted' for row in candidates)}, "
            f"donor_additions={len(accepted_intervals)}"
        )
        return result, False
    except BaseException:
        q_output_temporary.unlink(missing_ok=True)
        if temporary.exists():
            failed_root = workspace_join(server_dir, "grt/failed")
            failed_root.mkdir(parents=True, exist_ok=True)
            failed_dir = failed_root / f"step1-{os.getpid()}"
            if failed_dir.exists():
                shutil.rmtree(failed_dir)
            os.replace(temporary, failed_dir)
        raise



def build_step1_fallback_candidates(
    gaps: list[dict[str, object]],
    alignments: list[dict[str, object]],
    members_by_record: dict[str, dict[str, str]],
    sources: dict[tuple[str, str], str],
    repair_mode: str = DEFAULT_REPAIR_MODE,
) -> list[dict[str, object]]:
    """Legacy entry point: a structural guide never supplies patch sequence."""
    if repair_mode not in REPAIR_MODES:
        fail(f"unsupported Step1 repair mode: {repair_mode}")
    return []


def build_step1_structural_fallback_candidates(
    gaps: list[dict[str, object]],
    alignments: list[dict[str, object]],
    members_by_record: dict[str, dict[str, str]],
    repair_mode: str = DEFAULT_REPAIR_MODE,
    *, cuts=None, use_index: bool = False, input_paths=None, sources=None, input_records=None, overlap_support=None, assignment_policy=None, source_guard=None,
    inventory=None, frozen_patches=(), donor_members=None, fragment_rows=None,
) -> list[dict[str, object]]:
    """Build the upstream PatchRepair fixer branch without inserting D0 bases."""
    candidates = build_structural_pool(gaps, alignments, members_by_record, repair_mode, use_index=use_index,
        input_paths=input_paths, sources=sources, input_records=input_records, overlap_support=overlap_support, assignment_policy=assignment_policy)
    for candidate in candidates:
        candidate.update(
            {
                "stage": "step1",
                "structural_fallback": True,
                "interval_edit_kind": "remove",
                "fallback": True,
                "fallback_parent_candidate_id": candidate["candidate_id"],
                "fallback_strategy": "patchrepair_structural_fixer",
                "source_consumable": False,
                "event_id": "",
                "final_path_segment_id": "",
            }
        )
    if cuts:
        cuts.protect_seams(candidates)
    if donor_members is not None:
        annotate_candidate_fragments(candidates, donor_members, fragment_rows)
    protect_patch_reservations(candidates, frozen_patches)
    return arbitrate_structural_candidates(candidates, inventory if inventory is not None else gaps,
                                           source_guard=source_guard)


def protect_patch_reservations(candidates, patches):
    for row in candidates:
        if row["outcome"] != "candidate":
            continue
        for patch in patches:
            if row["chr"] != patch["chr"]:
                continue
            a, b = row["input_start"], row["input_end"]
            p, q = patch["input_start"], patch["input_end"]
            # Protect the validated PAF flanks as well as the cuts. Conversely
            # a patch must not replace the retained copy or proof flanks.
            lo, hi = patch.get("validated_context", (p, q))
            flank = SOURCE_SUPPORT_POLICY["flank_bp"]
            if (intervals_overlap(a, b, min(p, lo), max(q, hi)) or
                    intervals_overlap(a - row.get("direct_overlap_bp", 0) - flank, b + flank, p, q)):
                row.update(outcome="rejected", eligible=False, reason="structural_edit_conflicts_with_frozen_patch")
                break



def build_step1_structural_events(
    run_id: str,
    q0_sha256: str,
    q1_sha256: str,
    gaps: list[dict[str, object]],
    candidates: list[dict[str, object]],
    prototypes: list[dict[str, object]],
    gap_origins: dict[tuple[str, int, int], dict[str, object]],
) -> tuple[list[dict[str, object]], list[dict[str, object]]]:
    """Serialize structural fixer edits and coalesced gap origins for Step1."""
    candidates_by_object: dict[str, list[dict[str, object]]] = defaultdict(list)
    accepted_by_object: dict[str, dict[str, object]] = {}
    for candidate in candidates:
        candidates_by_object[str(candidate["object_id"])].append(candidate)
        if candidate.get("outcome") == "accepted":
            for object_id in candidate.get(
                "covered_object_ids", [str(candidate["object_id"])]
            ):
                if str(object_id) in accepted_by_object:
                    fail(f"multiple accepted structural candidates claim gap: {object_id}")
                accepted_by_object[str(object_id)] = candidate
    prototype_by_candidate = {
        str(row["candidate"]["candidate_id"]): row for row in prototypes
    }
    output_interval_by_object: dict[str, tuple[int, int]] = {}
    for (_chromosome, start0, end0), origin in gap_origins.items():
        for object_id in [
            str(origin["object_id"]),
            *[str(value) for value in origin.get("coalesced_object_ids", [])],
        ]:
            if object_id in output_interval_by_object:
                fail(f"ambiguous structural gap output origin: {object_id}")
            output_interval_by_object[object_id] = (start0 + 1, end0)
    events: list[dict[str, object]] = []
    attempts: list[dict[str, object]] = []
    primary_events: dict[str, dict[str, object]] = {}
    for gap in gaps:
        object_id = str(gap["object_id"])
        accepted = accepted_by_object.get(object_id)
        related = candidates_by_object.get(object_id, [])
        event_id = stable_id(
            "event", [run_id, "step1", object_id, "structural"], 24
        )
        prototype = None
        gapless_junction = False
        if accepted is not None:
            candidate_id = str(accepted["candidate_id"])
            prototype = prototype_by_candidate.get(candidate_id)
            if prototype is None:
                fail(f"Step1 structural event is missing its edit prototype: {candidate_id}")
            gapless_junction = accepted.get("junction_policy") in {
                PRIMARY_OVERLAP_POLICY, DOMINATED_COMPONENT_POLICY,
            }
        if gapless_junction:
            # A deleted gap has no output gap origin. Its event (including any
            # absorbed objects) points at the retained junction, not a fake N.
            q_after_start = int(prototype["intermediate_start"])
            q_after_end = int(prototype["intermediate_end"])
            if (
                int(prototype["replacement_length"]) != 0
                or q_after_start != q_after_end
                or q_after_start < 1
            ):
                fail(f"Step1 gapless edit has an invalid junction prototype: {candidate_id}")
        else:
            interval = output_interval_by_object.get(object_id)
            if interval is None:
                fail(f"Step1 structural event is missing its output gap interval: {object_id}")
            q_after_start, q_after_end = interval
        if accepted is None:
            conflict = any(row.get("outcome") == "conflicted" for row in related)
            status = "conflicted" if conflict else "unresolved"
            reason = (
                "all_structural_candidates_conflicted"
                if conflict
                else "structural_candidates_rejected"
                if related
                else "no_structural_error_detected"
            )
            event = {
                "run_id": run_id,
                "event_id": event_id,
                "stage": "step1",
                "chr": gap["chr"],
                "object_id": object_id,
                "action": "correct_boundary",
                "status": status,
                "reason": reason,
                "q_before": {
                    "version": "q0",
                    "start": int(gap["start0"]) + 1,
                    "end": int(gap["end0"]),
                    "sha256": q0_sha256,
                },
                "q_after": {
                    "version": "q1",
                    "start": q_after_start,
                    "end": q_after_end,
                    "sha256": q1_sha256,
                },
                "source": None,
                "evidence_ids": sorted(
                    {
                        str(evidence_id)
                        for row in related
                        for evidence_id in row.get("evidence_ids", [])
                    }
                ),
                "usage_ids": [],
                "source_card_key": "",
                "final_path_segment_id": "",
            }
        elif str(accepted["object_id"]) != object_id:
            primary_event_id = stable_id(
                "event",
                [run_id, "step1", str(accepted["object_id"]), "structural"],
                24,
            )
            event = {
                "run_id": run_id,
                "event_id": event_id,
                "stage": "step1",
                "chr": gap["chr"],
                "object_id": object_id,
                "action": "correct_boundary",
                "status": "superseded",
                "reason": f"absorbed_by_structural_event:{primary_event_id}",
                "q_before": {
                    "version": "q0",
                    "start": int(gap["start0"]) + 1,
                    "end": int(gap["end0"]),
                    "sha256": q0_sha256,
                },
                "q_after": {
                    "version": "q1",
                    "start": q_after_start,
                    "end": q_after_end,
                    "sha256": q1_sha256,
                },
                "source": None,
                "evidence_ids": list(accepted.get("evidence_ids", [])),
                "usage_ids": [],
                "source_card_key": "",
                "final_path_segment_id": "",
                "superseded_by_event_id": primary_event_id,
            }
        else:
            event = {
                "run_id": run_id,
                "event_id": event_id,
                "stage": "step1",
                "chr": gap["chr"],
                "object_id": object_id,
                "action": accepted["action"],
                "status": "accepted",
                "reason": accepted["classification_reason"],
                "q_before": {
                    "version": "q0",
                    "start": int(accepted["input_start"]),
                    "end": int(accepted["input_end"]),
                    "sha256": q0_sha256,
                },
                "q_after": {
                    "version": "q1",
                    "start": q_after_start,
                    "end": q_after_end,
                    "sha256": q1_sha256,
                },
                "source": None,
                "evidence_ids": list(accepted.get("evidence_ids", [])),
                "usage_ids": [],
                "source_card_key": "",
                "final_path_segment_id": "",
                "edit": {
                    "operation": "replace_interval",
                    "replacement_kind": "none" if gapless_junction else "gap",
                    "input_coordinate_space": "q0_1_based_closed",
                    "input_start": int(accepted["input_start"]),
                    "input_end": int(accepted["input_end"]),
                    "intermediate_output_start": prototype["intermediate_start"],
                    "intermediate_output_end": prototype["intermediate_end"],
                    "replacement_length": int(prototype["replacement_length"]),
                    "replacement_sequence_sha256": sha256_bytes(
                        ("N" * int(prototype["replacement_length"])).encode("ascii")
                    ),
                },
            }
            if accepted.get("junction_policy") == PRIMARY_OVERLAP_POLICY:
                event["junction"] = {
                    "policy": PRIMARY_OVERLAP_POLICY,
                    "left_trim": int(accepted["trim_left"]),
                    "right_trim": int(accepted["trim_right"]),
                    "direct_overlap_bp": int(accepted["direct_overlap_bp"]),
                    "left_source": {
                        "dataset": accepted["primary_left_dataset"],
                        "contig": accepted["primary_left_contig"],
                        "orientation": accepted["primary_left_orientation"],
                    },
                    "right_source": {
                        "dataset": accepted["primary_right_dataset"],
                        "contig": accepted["primary_right_contig"],
                        "orientation": accepted["primary_right_orientation"],
                    },
                    "support_sequence_inserted": False,
                }
            elif accepted.get("junction_policy") == DOMINATED_COMPONENT_POLICY:
                event["junction"] = {
                    "policy": DOMINATED_COMPONENT_POLICY,
                    "dominated_side": accepted["dominated_side"],
                    "support_sequence_inserted": False,
                }
            accepted["event_id"] = event_id
            primary_events[object_id] = event
        classification = accepted or (related[0] if related else None)
        if classification is not None:
            event["classification"] = {
                "error_type": classification.get("error_type", "unknown"),
                "error_subtype": classification.get(
                    "error_subtype", "unspecified"
                ),
                "features": classification.get("error_features", []),
                "confidence": classification.get("confidence", "low"),
                "confidence_score": classification.get("confidence_score", 0.0),
                "gap_in_error_region": bool(
                    classification.get("gap_in_error_region", False)
                ),
            }
            event["repair_mode"] = classification.get(
                "repair_mode", DEFAULT_REPAIR_MODE
            )
            event["repair_reason"] = classification.get("repair_reason", "")
        events.append(event)
        attempts.append(
            {
                "attempt_id": stable_id(
                    "attempt", [run_id, "step1", object_id, "structural"], 22
                ),
                "chr": gap["chr"],
                "object_id": object_id,
                "stage": "step1",
                "status": event["status"],
                "reason": event["reason"],
                "candidate_count": len(related),
                "accepted_event_id": (
                    event_id
                    if event["status"] in {"accepted", "superseded"}
                    else ""
                ),
            }
        )
    for event in events:
        replacement_id = event.get("superseded_by_event_id")
        if replacement_id:
            replacement = next(
                row for row in events if row["event_id"] == replacement_id
            )
            replacement.setdefault("superseded_event_ids", []).append(
                event["event_id"]
            )
    return events, attempts



def execute_step1(args: argparse.Namespace) -> dict[str, object]:
    context = execution_context(args)
    step1, _step1_cached = run_step1(
        context["server_dir"],
        context["run_id"],
        context["chromosome_order"],
        context["q0_paths"],
        context["q0_records"],
        context["q0_rows"],
        context["donor_set"],
        context["donor_members"],
        context["assignments"],
        context["sources"],
        context["initial_consumed"],
        context["tools"],
        context["minimap"],
        args.threads,
        args.repair_mode,
        getattr(args, "step1_mummer_scope", DEFAULT_STEP1_MUMMER_SCOPE),
        getattr(args, "execution_profile", DEFAULT_EXECUTION_PROFILE),
        source_authorization=context["source_authorization"],
        frozen_q0_digest=context["q0_sha256"],
    )
    publish_repair_metadata(
        context["server_dir"], [step1], context["tools"], context["minimap"]
    )
    donor_set = context["donor_set"]
    if step1["donor_set_id"] != donor_set["donor_set_id"]:
        fail("Step1 does not reference the frozen donor set prepared with q0")
    if step1["target_sha256"] != donor_set["fasta_sha256"]:
        fail("Step1 donor FASTA hash drifted from frozen D0")
    print(
        f"LGZ Step1 complete: run={context['run_id']}, "
        f"donor_set={donor_set['donor_set_id']}, "
        f"q1_sha256={step1['q_output_sha256']}"
    )
    return step1
