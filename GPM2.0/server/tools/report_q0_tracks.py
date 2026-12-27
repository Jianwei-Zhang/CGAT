"""Local q0 geometry from the exact selection already verified at the reported stage.

All coordinates here are 0-based half-open. No alignment, filesystem discovery,
FASTA synthesis or re-use of coordinates from an unrelated stage is permitted.
"""
from __future__ import annotations

import contextlib
import json

from report_inventory import SHA, physical
from run_orchestration import file_signature, sha256_file
from runtime_verification import load_donor_freeze_seal, verify_sealed_file
from lgz_core.q0_publication import SELECTION, SELECTION_SCHEMA


def label(value):
    if not isinstance(value, str) or not 0 < len(value) <= 255 or any(c in value for c in "/\\\r\t\n\0"):
        raise ValueError("invalid path track label")
    return value


def interval(row):
    a, b = row["start"], row["end"]
    if type(a) is not int or type(b) is not int or not 0 <= a < b:
        raise ValueError("invalid path interval")
    return a, b


def references(stats):
    result = {}
    for row in stats.get("sequences", []):
        chrom = label(row["sequence"])
        length = row["length_bp"]
        if chrom in result or type(length) is not int or length < 0:
            raise ValueError("invalid reference length or duplicate name")
        gaps = row.get("gap_intervals", [] if row.get("gap_count") == 0 else None)
        if gaps is not None:
            end, total = -1, 0
            for a, b in gaps:
                if not (type(a) is int and type(b) is int and end < a and b - a >= 100 and b <= length):
                    raise ValueError("invalid reference gap positions")
                end, total = b, total + b - a
            if total != row["gap_bp"] or len(gaps) != row["gap_count"]:
                raise ValueError("reference gap inventory mismatch")
        result[chrom] = {"length_bp": length, "gaps": gaps}
    return result


GAP_KINDS = frozenset(('gap', 'input_assembly_gap', 'unspecified_gap', 'reference_gap', 'reference_unknown', 'unknown'))


def overlay_gaps(parts, gaps, *, final=False):
    """Overlay maximal FASTA runs once, retaining source coordinates on both flanks."""
    out = []; i = 0
    for part in parts:
        start, end = part['start'], part['end']
        pos = start
        while pos < end:
            inside = i < len(gaps) and gaps[i][0] <= pos < gaps[i][1]
            stop = min(end, gaps[i][1 if inside else 0]) if i < len(gaps) else end
            if stop <= pos:
                raise ValueError('gap inventory outside ordered path')
            if inside:
                if pos == gaps[i][0]:
                    kind = 'gap' if final else part['kind'] if part['kind'] in GAP_KINDS else 'input_assembly_gap'
                    gap = dict(start=pos, end=gaps[i][1], kind=kind)
                    if final:
                        gap.update(source=None, edit=part['edit'], gaps=part['gaps'])
                    out.append(gap)
                elif not final and part['kind'] == 'reference_unknown':
                    # A placeholder touching source Ns is one mixed-origin FASTA run.
                    out[-1]['kind'] = 'unspecified_gap'
                if stop == gaps[i][1]:
                    i += 1
            else:
                if part['kind'] in GAP_KINDS:
                    raise ValueError('path Gap disagrees with FASTA')
                piece = dict(part, start=pos, end=stop)
                if 'source_start' in part:
                    lo, hi = part['source_start'], part['source_end']
                    piece['source_start'],piece['source_end'] = ((lo+pos-start,lo+stop-start) if part['strand']=='+' else (hi-(stop-start),hi-(pos-start)))
                if final and part['source']:
                    src = part['source']; lo,hi = src['span']
                    piece['source'] = dict(src, span=([lo+pos-start,lo+stop-start] if src['strand']=='+' else [hi-(stop-start),hi-(pos-start)]))
                out.append(piece)
            pos = stop
    if i != len(gaps):
        raise ValueError('incomplete path for FASTA gap inventory')
    return out


def overlay_tracks(tracks, stats, *, final=False):
    for track in tracks or ():
        row = stats.get(track['chr'])
        if row and row['gaps'] is not None:
            if row['length_bp'] != track.get('length' if final else 'length_bp'):
                raise ValueError('gap inventory and path length differ')
            track['parts'] = overlay_gaps(track['parts'], row['gaps'], final=final)
    return tracks


def project(construction, refs, sizes=None):
    if construction["schema"] != "lgz_q0_construction_v1":
        raise ValueError("unknown q0 construction")
    placements = {p["placement_id"]: p for p in construction["placements"]}
    if len(placements) != len(construction["placements"]):
        raise ValueError("duplicate q0 placement")
    by_chr = {r["chromosome"]: r["status"] for r in construction["chromosomes"]}
    if len(by_chr) != len(construction["chromosomes"]) or by_chr.keys() != construction["searches"].keys():
        raise ValueError("incomplete q0 chromosome inventory")
    result = []
    for chrom in dict.fromkeys([*refs, *by_chr]):
        label(chrom)
        ref = refs.get(chrom)
        status = by_chr.get(chrom)
        path = construction["searches"][chrom]["path"] if status else None
        if status not in (None, "partial_path", "not_constructed", "not_required_unplaced") or (status == "partial_path") != (path is not None):
            raise ValueError("inconsistent q0 path status")
        track = {"chr": chrom, "ref": ref, "status": status, "length_bp": None, "parts": [], "bands": []}
        result.append(track)
        if path is None:
            if sizes and chrom in sizes:
                raise ValueError("unexpected q0 FASTA record")
            continue
        slices, joins = path["slices"], path["joins"]
        if path["chromosome"] != chrom or not slices or len(joins) + 1 != len(slices):
            raise ValueError("invalid q0 slice order")
        cursor = 0
        for i, piece in enumerate(slices):
            p = placements[piece["placement_id"]]
            lo, hi = interval(piece["interval"])
            start, end = interval(p["interval"])
            strand = piece["orientation"]
            if (p["chromosome"] != chrom or p["source"] != piece["source"] or p["orientation"] != strand
                    or strand not in ("+", "-") or not start <= lo < hi <= end):
                raise ValueError("selected slice disagrees with q0 placement")
            dataset, name = (label(p["source"][k]) for k in ("dataset", "contig"))
            track["parts"].append({"start": cursor, "end": cursor + hi-lo, "kind": "source", "dataset": dataset,
                                   "name": name, "source_start": lo, "source_end": hi, "strand": strand})
            for anchor in p["reference_blocks"]:
                a, b = interval(anchor["source"])
                x, y = interval(anchor["reference"])
                if b-a != y-x or anchor["evidence_id"] not in construction["evidence"] or (ref and y > ref["length_bp"]):
                    raise ValueError("unbound or out-of-range q0 anchor")
                l, r = max(lo, a), min(hi, b)
                if l >= r or not ref:
                    continue
                # On the negative strand both mappings reverse. The assembled q0 slice is already oriented.
                q = cursor + (l-lo if strand == "+" else hi-r)
                v = x + (l-a if strand == "+" else b-r)
                track["bands"].append({"q": q, "ref": v, "bp": r-l, "via": label(p["localization_kind"])})
            cursor += hi-lo
            if i < len(joins):
                join = joins[i]
                n, kind = join["n_bp"], join["kind"]
                if (type(n) is not int or n < 0 or kind not in ("sequence_overlap", "input_assembly_gap", "reference_unknown")
                        or (n == 0) != (kind == "sequence_overlap") or join["left_id"] != piece["placement_id"]
                        or join["right_id"] != slices[i+1]["placement_id"]):
                    raise ValueError("invalid q0 join")
                if n:
                    track["parts"].append({"start": cursor, "end": cursor+n, "kind": kind})
                    cursor += n
        if sizes is not None and sizes.get(chrom) != cursor:
            raise ValueError("q0 plot differs from recorded FASTA length")
        track["length_bp"] = cursor
    return result


def _backbone_join_kind(kind):
    if kind == "unknown":
        return "reference_unknown"
    if kind in ("sequence_overlap", "input_assembly_gap", "reference_unknown"):
        return kind
    raise ValueError("invalid q0 join")


def _clip_paf_interval(qs, qe, ts, te, lo, hi, strand):
    l, r = max(lo, qs), min(hi, qe)
    if l >= r:
        return None
    if l == qs and r == qe:
        return l, r, ts, te
    span_q, span_r = qe - qs, te - ts
    if strand == "+":
        ref_start = ts + ((l - qs) * span_r) // span_q
        ref_end = ts + ((r - qs) * span_r) // span_q
    else:
        ref_start = ts + ((qe - r) * span_r) // span_q
        ref_end = ts + ((qe - l) * span_r) // span_q
    if ref_end <= ref_start:
        return None
    return l, r, ref_start, ref_end


@contextlib.contextmanager
def _paf_streams(layout, envelope, used_datasets, *, skip_missing=False):
    evidence = envelope["construction"]["evidence"]
    artifact_hashes = envelope.get("artifact_hashes")
    if artifact_hashes is None:
        artifact_hashes = {}
    if not isinstance(artifact_hashes, dict):
        raise ValueError("invalid q0 artifact hashes")

    paf_paths = {}
    paf_signatures = {}
    freeze_seal = load_donor_freeze_seal(layout.root, hasher=sha256_file)
    in_stamps = freeze_seal["input_stamps"] if freeze_seal is not None else {}
    for ds in sorted(used_datasets):
        entry = evidence.get(ds)
        rel = entry.get("artifact") if isinstance(entry, dict) else None
        paf = physical(layout.root, layout.relative(rel)) if rel else None
        if not paf or not paf.is_file():
            if skip_missing:
                continue
            yield None
            return
        before = file_signature(paf)
        expected_hash = artifact_hashes.get(rel)
        if expected_hash is not None:
            if not isinstance(expected_hash, str) or not SHA.fullmatch(expected_hash):
                raise ValueError("invalid q0 alignment hash")
            if not verify_sealed_file(
                paf,
                expected_hash,
                stamp=in_stamps.get(paf.resolve()),
                check_header=True,
                hasher=sha256_file,
            ):
                raise ValueError("q0 alignment artifact no longer belongs to this report")
        paf_paths[ds] = paf
        paf_signatures[ds] = before

    with contextlib.ExitStack() as stack:
        streams = {ds: stack.enter_context(paf.open("rb")) for ds, paf in paf_paths.items()}
        yield streams
    for ds, paf in paf_paths.items():
        if file_signature(paf) != paf_signatures[ds]:
            raise ValueError("q0 alignment artifact changed during report projection")


def _indexed_row(stream, entry, name):
    if not isinstance(entry, (list, tuple)) or len(entry) != 3 or not all(type(v) is int for v in entry):
        raise ValueError("invalid q0 backbone PAF index entry")
    rec_qs, rec_qe, offset = entry
    if offset < 0:
        raise ValueError("invalid q0 backbone PAF offset")
    stream.seek(offset)
    raw_line = stream.readline()
    fields = raw_line.split(None, 12)
    if len(fields) < 12:
        raise ValueError("truncated q0 backbone PAF row")
    q, ql_s, qs_s, qe_s, st_s, t, tl_s, ts_s, te_s, _, _, mq_s = (v.decode("utf-8") for v in fields[:12])
    ql, qs, qe, tl, ts, te, mq = int(ql_s), int(qs_s), int(qe_s), int(tl_s), int(ts_s), int(te_s), int(mq_s)
    if (q != name or st_s not in ("+", "-") or qs != rec_qs or qe != rec_qe
            or not (0 <= qs < qe <= ql) or not (0 <= ts < te <= tl)
            or not (10 <= mq < 255 or mq==255 and b"\tzw:Z:gpm_window_" in raw_line)):
        raise ValueError("q0 backbone PAF row disagrees with published selection")
    return qs, qe, st_s, t, tl, ts, te, mq, raw_line


BACKBONE_SCHEMAS = {"lgz_q0_dataset_backbone_v1", "lgz_q0_dataset_backbone_v2", "lgz_q0_dataset_backbone_v3"}


def project_backbone(layout, envelope, refs, sizes=None):
    construction = envelope["construction"]
    if construction["schema"] not in BACKBONE_SCHEMAS:
        raise ValueError("unknown q0 backbone construction")
    if construction.get("primary_fallback"):
        return None
    searches = construction.get("searches")
    evidence = construction.get("evidence")
    row_index = construction.get("reference_row_index")
    if not isinstance(searches, dict) or not isinstance(evidence, dict) or not isinstance(row_index, dict):
        return None
    trim_by_key = {
        (t["chromosome"], t["dataset"], t["contig"], t["strand"]): t
        for t in (construction.get("placement_trims") or ())
        if isinstance(t, dict)
    }
    used_datasets = {
        piece["source"]["dataset"]
        for search in searches.values()
        if isinstance(search, dict) and search.get("path")
        for piece in search["path"]["slices"]
    }
    excluded = set(construction.get("excluded_references") or ())
    result = []
    with _paf_streams(layout, envelope, used_datasets) as streams:
        if streams is None:
            return None
        for chrom in dict.fromkeys([*refs, *searches]):
            label(chrom)
            ref = refs.get(chrom)
            search = searches.get(chrom)
            path = search["path"] if isinstance(search, dict) else None
            if search is not None:
                status = "partial_path" if path is not None else "not_constructed"
            elif chrom in excluded:
                status = "not_required_unplaced"
            else:
                status = None
            track = {"chr": chrom, "ref": ref, "status": status, "length_bp": None, "parts": [], "bands": []}
            if isinstance(search, dict) and search.get("hybrid_span_replacement"):
                rep = search["hybrid_span_replacement"]
                track["replacement"] = {
                    "joins_removed": int(rep.get("joins_removed", 0)),
                    "seam_count": len(rep.get("seams") or ()),
                    "trimmed": any(k[0] == chrom for k in trim_by_key),
                }
            result.append(track)
            if path is None:
                if sizes and chrom in sizes:
                    raise ValueError("unexpected q0 FASTA record")
                continue
            slices, joins = path["slices"], path["joins"]
            if not slices or len(joins) + 1 != len(slices):
                raise ValueError("invalid q0 slice order")
            cursor = 0
            for i, piece in enumerate(slices):
                lo, hi = interval(piece["interval"])
                strand = piece["orientation"]
                if strand not in ("+", "-"):
                    raise ValueError("invalid q0 slice orientation")
                dataset, name = (label(piece["source"][k]) for k in ("dataset", "contig"))
                part_entry = {"start": cursor, "end": cursor + hi - lo, "kind": "source", "dataset": dataset,
                              "name": name, "source_start": lo, "source_end": hi, "strand": strand}
                trim_meta = trim_by_key.get((chrom, dataset, name, strand))
                if trim_meta is not None:
                    part_entry["trimmed"] = True
                    part_entry["trim_reason"] = trim_meta.get("reason")
                track["parts"].append(part_entry)
                ds_rows = row_index.get(dataset)
                rows = ds_rows.get(name) if isinstance(ds_rows, dict) else None
                sliced = isinstance(rows, dict)
                if sliced:
                    rows = [entry for arm in rows['arms'] if (arm['target'],arm['strand']) == (chrom,strand)
                            and arm['lo'] <= lo < hi <= arm['hi'] for entry in arm['rows']]
                if ref and rows:
                    stream = streams[dataset]
                    for entry in rows:
                        qs, qe, st_s, t, tl, ts, te, mq, raw_line = _indexed_row(stream, entry, name)
                        if t != chrom or st_s != strand or tl != ref["length_bp"]:
                            raise ValueError("q0 backbone PAF row disagrees with published selection")
                        if sliced and (qs < lo or qe > hi):
                            try:
                                from lgz_core.q0_breakpoints import clip_hit
                            except ModuleNotFoundError:
                                from .lgz_core.q0_breakpoints import clip_hit
                            cigar = next((v[5:] for v in raw_line.split() if v.startswith(b'cg:Z:')), None)
                            if cigar is None and construction["schema"] == "lgz_q0_dataset_backbone_v3":
                                continue
                            hit = clip_hit((qs,qe,strand,chrom,ts,te,mq,False),lo,hi,cigar)
                            if hit is None:
                                continue
                            qs,qe,_,_,ts,te,_,_ = hit
                        clipped = _clip_paf_interval(qs, qe, ts, te, lo, hi, strand)
                        if clipped is None:
                            continue
                        l, r, ref_start, ref_end = clipped
                        q_start = cursor + (l - lo if strand == "+" else hi - r)
                        q_bp = r - l
                        ref_bp = ref_end - ref_start
                        track["bands"].append({"q": q_start, "ref": ref_start, "bp": q_bp,
                                               "q_bp": q_bp, "ref_bp": ref_bp, "via": "reference"})
                cursor += hi - lo
                if i < len(joins):
                    join = joins[i]
                    n, kind = join["n_bp"], _backbone_join_kind(join["kind"])
                    if type(n) is not int or n < 0 or (n == 0) != (kind == "sequence_overlap"):
                        raise ValueError("invalid q0 join")
                    if n:
                        track["parts"].append({"start": cursor, "end": cursor + n, "kind": kind})
                        cursor += n
            track["bands"].sort(key=lambda b: (b["ref"], b["q"], b["ref_bp"], b["q_bp"]))
            if sizes is not None and sizes.get(chrom) != cursor:
                raise ValueError("q0 plot differs from recorded FASTA length")
            track["length_bp"] = cursor
    return result


USER_BACKBONE_SELECTION_SCHEMA = "lgz_q0_user_backbone_v1"


def _selection(layout, expected, *, allow_user_backbone=False):
    file = physical(layout.root, layout.relative(SELECTION))
    if not file.is_file():
        return None
    if expected is not None and (not isinstance(expected, str) or not SHA.fullmatch(expected)):
        raise ValueError("invalid q0 selection hash")
    before = file_signature(file)
    if expected is not None and sha256_file(file) != expected:
        raise ValueError("q0 selection no longer belongs to this report")
    with file.open(encoding="utf-8") as stream:
        envelope = json.load(stream)
    if file_signature(file) != before or not isinstance(envelope, dict):
        raise ValueError("q0 selection changed or is unsupported")
    schema = envelope.get("schema")
    if allow_user_backbone and schema == USER_BACKBONE_SELECTION_SCHEMA:
        return None
    if schema != SELECTION_SCHEMA:
        raise ValueError("q0 selection changed or is unsupported")
    return envelope


def _final_paf_hits(stream, rows, name, chrom, ref_length, lo, hi, *, require_cigar=False):
    if isinstance(rows, dict):
        # Clip every indexed arm/trimmed placement strictly to its proved domain.
        windows = []
        seen = set()
        for arm in rows["arms"]:
            if arm["target"] != chrom or not (arm["lo"] < hi and lo < arm["hi"]):
                continue
            w_lo, w_hi = max(lo, arm["lo"]), min(hi, arm["hi"])
            for row in arm["rows"]:
                key = (tuple(row), w_lo, w_hi)
                if key not in seen:
                    seen.add(key)
                    windows.append((row, w_lo, w_hi))
    else:
        windows = [(row, lo, hi) for row in rows]
    for entry, w_lo, w_hi in windows:
        qs, qe, st, target, tl, ts, te, mq, raw = _indexed_row(stream, entry, name)
        if target != chrom or tl != ref_length or qs >= w_hi or qe <= w_lo:
            continue
        if qs < w_lo or qe > w_hi:
            cigar = next((v[5:] for v in raw.split() if v.startswith(b'cg:Z:')), None)
            if cigar is None and require_cigar:
                continue
            # Older PAFs lack cg; only those use proportional clipping. Never
            # replace an insertion-only slice or a malformed CIGAR with a guess.
            if cigar is not None:
                try:
                    from lgz_core.q0_breakpoints import clip_hit
                except ModuleNotFoundError:
                    from .lgz_core.q0_breakpoints import clip_hit
                hit = clip_hit((qs, qe, st, chrom, ts, te, mq, False), w_lo, w_hi, cigar)
                if hit is None:
                    continue
                qs, qe, _, _, ts, te, _, _ = hit
        clipped = _clip_paf_interval(qs, qe, ts, te, w_lo, w_hi, st)
        if clipped:
            yield st, clipped


def _final_placement_hits(placements, ref_length, lo, hi):
    for placement in placements:
        st = placement["orientation"]
        for block in placement["reference_blocks"]:
            qs, qe = interval(block["source"])
            ts, te = interval(block["reference"])
            if st not in ("+", "-") or qe - qs != te - ts or te > ref_length:
                raise ValueError("invalid q0 placement anchor")
            clipped = _clip_paf_interval(qs, qe, ts, te, lo, hi, st)
            if clipped:
                yield st, clipped


def project_final_bands(layout, tracks, refs, *, q0_selection_sha=None):
    """Project indexed input evidence onto adopted slices, not refinement patches."""
    if not tracks or not refs:
        return tracks
    envelope = _selection(layout, q0_selection_sha, allow_user_backbone=True)
    if envelope is None:
        return tracks
    construction = envelope.get("construction")
    if not isinstance(construction, dict):
        return tracks
    schema = construction.get("schema")
    if schema == "lgz_q0_construction_v1":
        placements = {}
        for p in construction["placements"]:
            key = (p["chromosome"], p["source"]["dataset"], p["source"]["contig"])
            placements.setdefault(key, []).append(p)
        files = contextlib.nullcontext()
    elif schema in BACKBONE_SCHEMAS:
        evidence = construction.get("evidence")
        index = construction.get("reference_row_index")
        if construction.get("primary_fallback") or not isinstance(evidence, dict) or not isinstance(index, dict):
            return tracks
        datasets = {p["source"]["dataset"] for c in tracks for p in c["parts"]
                    if p.get("source") and not p.get("edit")}
        files = _paf_streams(layout, envelope, datasets.intersection(evidence, index), skip_missing=True)
    else:
        return tracks

    with files as streams:
        for c in tracks:
            chrom = c["chr"]
            ref = refs.get(chrom)
            c["bands"] = []
            if not ref:
                continue
            unique = set()
            for part in c["parts"]:
                src = part.get("source")
                if not src or part.get("edit"):
                    continue
                ds, name, strand = src["dataset"], src["name"], src["strand"]
                lo, hi = src["span"]
                if streams is None:
                    matches = placements.get((chrom, ds, name), ())
                    hits = _final_placement_hits(matches, ref["length_bp"], lo, hi)
                else:
                    if ds not in streams or not isinstance(index[ds], dict):
                        continue
                    rows = index[ds].get(name) or ()
                    hits = _final_paf_hits(
                        streams[ds],
                        rows,
                        name,
                        chrom,
                        ref["length_bp"],
                        lo,
                        hi,
                        require_cigar=(schema == "lgz_q0_dataset_backbone_v3" and isinstance(rows, dict)),
                    )
                for st, (left, right, start, end) in hits:
                    q = part["start"] + (left - lo if strand == "+" else hi - right)
                    unique.add((start, q, end - start, right - left, st != strand))
            for start, q, ref_bp, q_bp, inverted in sorted(unique):
                band = dict(q=q, ref=start, bp=q_bp, q_bp=q_bp, ref_bp=ref_bp, via="reference")
                if inverted:
                    band["inverted"] = True
                c["bands"].append(band)
    return tracks


def bound_tracks(layout, q0, refs, q0_stats):
    expected = q0.get("source_sha256")
    if not expected or q0.get("source") != SELECTION:
        return None
    if not SHA.fullmatch(expected) or (q0_stats.get("sha256") and q0["q0_sha256"] != q0_stats["sha256"]):
        raise ValueError("q0 evidence identity mismatch")
    envelope = _selection(layout, expected)
    if envelope is None:
        return None
    sizes = ({r["sequence"]: r["length_bp"] for r in q0_stats["sequences"]} if "sequences" in q0_stats else None)
    if envelope["construction"]["schema"] in BACKBONE_SCHEMAS:
        tracks = project_backbone(layout, envelope, refs, sizes)
    else:
        tracks = project(envelope["construction"], refs, sizes)
    return overlay_tracks(tracks, references(q0_stats))


def snapshot_tracks(table, refs, q0_stats, version="q0"):
    """Older run-scoped snapshots can prove sequence layout without proving ref alignments."""
    if (not isinstance(table, dict) or not table.get("available") or table.get("preview_only")
            or not isinstance(table.get("rows"), list) or table.get("row_count", len(table["rows"])) != len(table["rows"])
            or not q0_stats.get("sequences")):
        return None
    sizes = {label(r["sequence"]): r["length_bp"] for r in q0_stats["sequences"]}
    parts = {}
    for row in table["rows"]:
        if row.get("q_version") != version:
            continue
        name, a, b = label(row["chr"]), int(row["q_start"])-1, int(row["q_end"])
        if not 0 <= a < b <= sizes[name]:
            raise ValueError("snapshot segment outside q0")
        seg = {"start": a, "end": b}
        if row["segment_kind"] == "gap":
            seg.update(kind="unspecified_gap")
        elif row["segment_kind"] in ("source", "telomere", "patch"):
            lo, hi = int(row["source_start"])-1, int(row["source_end"])
            if row["orientation"] not in ("+", "-") or lo < 0 or hi-lo != b-a:
                raise ValueError("unusable source interval in q0 snapshot")
            seg.update(kind="source", dataset=label(row["dataset_name"]), name=label(row["contig_name"]),
                       source_start=lo, source_end=hi, strand=row["orientation"])
        else:
            return None
        parts.setdefault(name, []).append(seg)
    if parts.keys() != sizes.keys():
        return None
    tracks = []
    for name in dict.fromkeys([*refs, *sizes]):
        ordered = sorted(parts.get(name, []), key=lambda p: p["start"])
        cursor = 0
        for seg in ordered:
            if seg["start"] != cursor:
                return None
            cursor = seg["end"]
        if cursor != sizes.get(name, 0):
            return None
        tracks.append({"chr": name, "length_bp": sizes.get(name), "ref": refs.get(name), "parts": ordered,
                       "bands": [], "status": "layout_only" if ordered else None})
    return overlay_tracks(tracks, references(q0_stats))
