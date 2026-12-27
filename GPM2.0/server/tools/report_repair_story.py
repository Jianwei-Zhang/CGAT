"""Run-bound repair projections; never treat a donor interval itself as an alignment."""
import csv
import hashlib
import json
from math import isfinite

from lgz_core.stage_replay import Stage0Cuts
from lgz_core.structural_support import DOVETAIL
from lgz_core.common import stable_id
from lgz_core.stage_alignment import member_source_interval
from report_inventory import SHA, obj, physical
from report_q0_tracks import label, snapshot_tracks
from run_orchestration import file_signature, sha256_file
from workspace_layout import WorkspaceLayout


# Coordinates and lengths must survive the report's JSON/JavaScript round trip.
MAX_SAFE_BP = 2**53 - 1


def sealed_rows(layout, logical, seals):
    rel = layout.relative(logical)
    expected = seals.get(rel, seals.get(logical))
    path = physical(layout.root, rel)
    if not expected or not path.is_file():
        raise ValueError("missing repair evidence table")
    before = file_signature(path)
    if sha256_file(path) != expected:
        raise ValueError("repair evidence table is not sealed for this stage")
    with path.open(encoding="utf-8", newline="") as f:
        yield from csv.DictReader(f, delimiter="\t")
    if file_signature(path) != before or sha256_file(path) != expected:
        raise ValueError("repair evidence table changed")


def evidence_rows_by_id(layout, seals, result, stage):
    """Index unique stage evidence records from in-memory result or sealed evidence.tsv."""
    raw = result.get("evidence_rows")
    counts = result.get("report_array_counts") or {}
    rows = None
    if isinstance(raw, list) and len(raw) == counts.get("evidence_rows", len(raw)):
        rows = raw
    else:
        rows = sealed_rows(layout, f"grt/evidence/{stage}/evidence.tsv", seals)
    out = {}
    for r in rows:
        if not isinstance(r, dict):
            continue
        eid = r.get("evidence_id")
        if not eid:
            continue
        if eid in out:
            raise ValueError("duplicate stage evidence_id")
        out[eid] = r
    return out


def parse_mummer_alignment_row(r, member, *, side=None):
    """Validate one sealed MUMmer alignments.tsv row and map endpoints into original source coordinates."""
    if (
        member["fasta_record_name"] != r["ref_record"]
        or (member["dataset_name"], member["contig_name"]) != (r["source_dataset"], r["source_contig"])
        or member["orientation"] not in ("+", "-")
    ):
        raise ValueError("mismatched donor member alignment")
    qs, qe, ms, me = (int(r[k]) for k in ("query_start", "query_end", "ref_start", "ref_end"))
    mlen = int(member["source_end"]) - int(member["source_start"]) + 1
    if min(qs, qe, ms, me) < 1 or max(ms, me) > mlen:
        raise ValueError("invalid donor alignment")
    a, b = member_source_interval(member, min(ms, me), max(ms, me))
    forward = ((qs <= qe) == (ms <= me)) == (member["orientation"] == "+")
    q_lo, q_hi = min(qs, qe) - 1, max(qs, qe)
    anchor = {
        "q": [q_lo, q_hi],
        "source": [a - 1, b],
        "strand": "+" if forward else "-",
        "method": "mummer",
    }
    if side in ("L", "R", "single"):
        anchor["side"] = side
    ident = None
    raw_ident = r.get("identity")
    if raw_ident not in (None, ""):
        try:
            v = float(raw_ident)
            if isfinite(v) and 0.0 <= v <= 1.0:
                ident = v
                anchor["identity"] = v
        except (TypeError, ValueError):
            pass
    q_span = q_hi - q_lo
    r_span = max(ms, me) - min(ms, me) + 1
    aligned_len = q_span
    basis = "query_span"
    raw_line = r.get("raw_line")
    if isinstance(raw_line, str) and raw_line.strip():
        toks = [t for t in raw_line.split() if t != "|"]
        if len(toks) >= 9:
            try:
                rs_raw, re_raw, qs_raw, qe_raw = int(toks[0]), int(toks[1]), int(toks[2]), int(toks[3])
                len1, len2 = int(toks[4]), int(toks[5])
                pct = float(toks[6]) / 100.0
                if (
                    len1 == abs(re_raw - rs_raw) + 1 == r_span
                    and len2 == abs(qe_raw - qs_raw) + 1 == q_span
                    and isfinite(pct)
                    and 0.0 <= pct <= 1.0
                    and (ident is None or abs(pct - ident) <= 1e-3)
                ):
                    aligned_len = len2
                    basis = "mummer_len2"
            except (TypeError, ValueError):
                pass
    anchor["aligned_length"] = aligned_len
    anchor["aligned_length_basis"] = basis
    return anchor


def _parse_features_json(raw):
    if isinstance(raw, list):
        items = raw
    elif isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
            items = parsed if isinstance(parsed, list) else []
        except json.JSONDecodeError:
            items = []
    else:
        items = []
    out = []
    for item in items[:12]:
        txt = str(item or "").strip()
        if txt:
            out.append(label(txt))
    return out


def validate_anchor(r, q_size):
    """Validate and project a verified alignment anchor with optional typed quality metrics."""
    if not isinstance(r, dict):
        raise ValueError("invalid repair evidence anchor")
    qspan, sspan = r.get("q"), r.get("source")
    if (
        not isinstance(qspan, list)
        or not isinstance(sspan, list)
        or len(qspan) != 2
        or len(sspan) != 2
        or not all(type(i) is int for i in (*qspan, *sspan))
        or not (0 <= qspan[0] < qspan[1] <= q_size and 0 <= sspan[0] < sspan[1])
        or r.get("strand") not in ("+", "-")
    ):
        raise ValueError("invalid repair evidence span")
    out = {"q": [qspan[0], qspan[1]], "source": [sspan[0], sspan[1]], "strand": r["strand"]}
    if r.get("source_span_scope") == "whole_alignment":
        out["source_span_scope"] = "whole_alignment"
    if r.get("side") in ("L", "R", "single"):
        out["side"] = r["side"]
    if r.get("method") in ("mummer", "minimap2"):
        out["method"] = r["method"]
    ident = r.get("identity")
    if type(ident) in (int, float) and isfinite(ident) and 0.0 <= float(ident) <= 1.0:
        out["identity"] = float(ident)
    alen = r.get("aligned_length")
    if type(alen) is int and alen > 0:
        out["aligned_length"] = alen
        if r.get("aligned_length_basis") in ("mummer_len2", "query_span", "paf_block"):
            out["aligned_length_basis"] = r["aligned_length_basis"]
    mq = r.get("mapq")
    if type(mq) is int and 0 <= mq <= 255:
        out["mapq"] = mq
    return out


def validate_decision(raw):
    """Project bounded typed decision/competition metadata without passing raw dicts."""
    if not isinstance(raw, dict):
        return None
    out = {}
    for k in ("candidates_evaluated", "candidates_validated"):
        v = raw.get(k)
        if type(v) is int and v >= 0:
            out[k] = v
    if "candidates_evaluated" in out and "candidates_validated" in out:
        if out["candidates_validated"] > out["candidates_evaluated"]:
            out.pop("candidates_validated", None)
    for k in ("repair_reason", "confidence"):
        if raw.get(k):
            out[k] = label(raw[k])
    sc = raw.get("confidence_score")
    if type(sc) in (int, float) and isfinite(sc) and 0.0 <= float(sc) <= 1.0:
        out["confidence_score"] = round(float(sc), 4)
    feats = _parse_features_json(raw.get("error_features"))
    if feats:
        out["error_features"] = feats
    return out or None


def guide_context(event, *, include_junction=False):
    keys = ("source_structural_support", "structural_support")
    if include_junction:
        keys += ("junction",)
    flags = set()
    for key in keys:
        support = event.get(key)
        if isinstance(support, dict) and type(support.get("self_context_only")) is bool:
            flags.add(support["self_context_only"])
    return {"guide_self_context_only": flags.pop()} if len(flags) == 1 else {}


def verified_geometry(witness, before):
    """Recheck optional snapshot fields on the public, half-open event axis."""
    gap = witness.get("target_gap")
    if not isinstance(gap, list) or len(gap) != 2 or any(type(x) is not int for x in gap):
        return {}
    start, end = gap
    if not 0 <= before[0] <= start < end <= before[1] <= MAX_SAFE_BP:
        return {}
    out = {"target_gap": [start, end]}
    left, right = witness.get("trim_left_bp"), witness.get("trim_right_bp")
    # A matching total alone would also admit swapped left/right trims.
    if (
        type(left) is int and type(right) is int
        and (left, right) == (start - before[0], before[1] - end)
    ):
        out.update(trim_left_bp=left, trim_right_bp=right)
    return out


def candidate_geometry(row, event, cuts=None):
    """Read only a bound winner's optional TSV coordinates, never a refill's."""
    def number(key):
        text = row.get(key)
        if isinstance(text, str) and len(text) <= 16 and text.isascii() and text.isdecimal():
            return int(text)
        return None

    q = event.get("q_before")
    if not isinstance(q, dict) or any(type(q.get(k)) is not int for k in ("start", "end")):
        return {}
    # Step 1 has already bound input_* through the cut map. Step 2 correction
    # rows, when they carry an edit span, must match the public Q1 interval.
    if cuts is None and ("input_start" in row or "input_end" in row):
        if (number("input_start"), number("input_end")) != (q["start"], q["end"]):
            return {}
    before = [q["start"] - 1, q["end"]]
    start, end = number("target_start"), number("target_end")
    if start is None or end is None or not 1 <= start <= end:
        return {}
    if cuts is not None and cuts.by_chr:
        # Working-axis trims cannot describe bases cut out of frozen Q0.
        start = cuts.frozen(event["chr"], start)
        end = cuts.frozen(event["chr"], end)
        left, right = start - 1 - before[0], before[1] - end
    else:
        left, right = number("trim_left"), number("trim_right")
    geometry = {"target_gap": [start - 1, end], "trim_left_bp": left, "trim_right_bp": right}
    return verified_geometry(geometry, before)


def step1_cut_map(layout, seals, fp):
    if fp.get("stage0_dovetail") != "before_mummer_v1":
        return Stage0Cuts([])
    # Result arrays may be clipped in a report snapshot; use the sealed complete ledger.
    logical = "grt/evidence/step1/events.jsonl"
    rel = layout.relative(logical)
    digest = hashlib.sha256()
    events = []
    with physical(layout.root, rel).open('rb') as stream:
        for line in stream:
            digest.update(line)
            if line.strip():
                event = json.loads(line)
                if event['reason'] == DOVETAIL and event['status'] in ('accepted', 'superseded'):
                    events.append(event)
    if digest.hexdigest() != seals.get(rel, seals.get(logical)):
        raise ValueError("unsealed Step1 cut ledger")
    return Stage0Cuts(events)


def project_anchor(cuts, chrom, anchor):
    pieces = cuts.frozen_pieces(chrom, *anchor['q'])
    if len(pieces) == 1:
        return [dict(anchor, q=pieces[0])]
    # show-coords has no edit transcript. Do not interpolate donor positions
    # through a possible indel: the source and identity describe the whole hit.
    return [dict(anchor, q=q, source_span_scope='whole_alignment', aligned_length=q[1]-q[0],
                 aligned_length_basis='query_span') for q in pieces]


def capture_step1_anchors(root, result):
    """Resolve selected donor-patch show-coords row numbers (backward-compatible donor-only map)."""
    edits = {r["event_id"]: r for r in result.get("events", []) if r.get("status") == "accepted" and r.get("source")}
    if not edits:
        return {}
    layout = WorkspaceLayout.detect(root)
    ck = obj(root, layout.relative("grt/checkpoints/step1.json"))
    fp = ck["fingerprint_payload"]
    if (
        ck.get("status") != "success"
        or ck.get("stage") != "step1"
        or ck["input_fingerprint"] != result["input_fingerprint"]
        or fp["q_source_sha256"] != result["q_input_sha256"]
        or fp["donor_target_sha256"] != result["target_sha256"]
    ):
        return {}
    seals = ck["output_hashes"]
    cuts = step1_cut_map(layout, seals, fp)
    picks = {}
    keys = set()
    for r in sealed_rows(layout, "grt/evidence/step1/candidates.tsv", seals):
        eid = r["event_id"]
        if eid not in edits or r.get("validation_passed") != "true" or r["outcome"] != "accepted":
            continue
        e = edits[eid]
        src = e["source"]
        if (
            e["chr"] != r["chr"]
            or (cuts.by_chr and tuple(cuts.frozen(r['chr'], int(r[k])) for k in ('input_start', 'input_end'))
                != (e['q_before']['start'], e['q_before']['end']))
            or r["source_dataset"] != src["dataset"]
            or r["source_contig"] != src["contig"]
            or r["orientation"] != src["orientation"]
            or int(r["source_start"]) != src["start"]
            or int(r["source_end"]) != src["end"]
            or not r["left_line"].isdigit()
            or not r["right_line"].isdigit()
        ):
            continue
        pair = [(r["chr"], r["member_id"], r[side]) for side in ("left_line", "right_line")]
        if eid in picks or pair[0] == pair[1]:
            raise ValueError("ambiguous accepted anchor pair")
        picks[eid] = pair
        keys.update(pair)
    if not picks:
        return {}
    donor_id = label(result["donor_set_id"])
    frozen = obj(root, layout.relative("metadata/grt_q0_freeze.json"))["artifacts"]
    if frozen.get(f"grt/donors/{donor_id}.fa") != result["target_sha256"]:
        return {}
    relevant = {k[1] for k in keys}
    members = {
        r["member_id"]: r
        for r in sealed_rows(layout, "metadata/grt_donor_members.tsv", frozen)
        if r["member_id"] in relevant and r["donor_set_id"] == donor_id
    }
    found = {}
    for r in sealed_rows(layout, "grt/evidence/step1/mummer/alignments.tsv", seals):
        key = (r["chr"], r["member_id"], r["line_number"])
        if key not in keys or key[1] not in members:
            continue
        if key in found:
            raise ValueError("ambiguous donor anchor")
        found[key] = parse_mummer_alignment_row(r, members[key[1]])
    return {
        eid: [
            piece for key in pair for piece in project_anchor(cuts, key[0],
                {k: found[key][k] for k in ("q", "source", "strand")})
        ]
        for eid, pair in picks.items()
        if all(k_i in found for k_i in pair)
    }


def capture_step1_evidence(root, result):
    """Capture verified Step 1 donor-patch AND structural-guide witnesses with anchor metrics and competition counts."""
    accepted_events = [r for r in result.get("events", []) if r.get("status") == "accepted"]
    if not accepted_events:
        return {}
    layout = WorkspaceLayout.detect(root)
    ck = obj(root, layout.relative("grt/checkpoints/step1.json"))
    fp = ck["fingerprint_payload"]
    if (
        ck.get("status") != "success"
        or ck.get("stage") != "step1"
        or ck["input_fingerprint"] != result["input_fingerprint"]
        or fp["q_source_sha256"] != result["q_input_sha256"]
        or fp["donor_target_sha256"] != result["target_sha256"]
    ):
        return {}
    seals = ck["output_hashes"]
    cuts = step1_cut_map(layout, seals, fp)
    donor_id = label(result["donor_set_id"])
    frozen = obj(root, layout.relative("metadata/grt_q0_freeze.json"))["artifacts"]
    if frozen.get(f"grt/donors/{donor_id}.fa") != result["target_sha256"]:
        return {}

    patch_by_id = {}
    struct_by_id = {}
    struct_by_obj = {}
    ambiguous_struct_objs = set()
    for e in accepted_events:
        eid = e["event_id"]
        if eid in patch_by_id or eid in struct_by_id:
            raise ValueError("duplicate accepted step1 event_id")
        if e.get("source") and e.get("action") == "patch":
            patch_by_id[eid] = e
        elif not e.get("source") and e.get("action") in ("delete", "replace", "correct_boundary"):
            struct_by_id[eid] = e
            obj_key = (e["chr"], e.get("object_id") or "")
            if obj_key in struct_by_obj:
                ambiguous_struct_objs.add(obj_key)
            else:
                struct_by_obj[obj_key] = e

    ev_by_id = evidence_rows_by_id(layout, seals, result, "step1")

    # Single EOF-verified pass over step1/candidates.tsv for both winners and competition counts.
    comp_eval = {}
    comp_val = {}
    winners = {}
    bad_eids = set()
    wanted_keys = set()

    for r in sealed_rows(layout, "grt/evidence/step1/candidates.tsv", seals):
        if r.get("stage") and r["stage"] != "step1":
            continue
        phase = "patch" if r.get("action") == "patch" else "structural"
        scope_key = (r["chr"], r.get("object_id") or "", phase)
        cid = r.get("candidate_id") or ""
        if cid:
            comp_eval.setdefault(scope_key, set()).add(cid)
            if r.get("validation_passed") == "true":
                comp_val.setdefault(scope_key, set()).add(cid)

        if r.get("outcome") != "accepted" or r.get("validation_passed") != "true":
            continue

        row_eid = (r.get("event_id") or "").strip()
        if phase == "patch":
            if not row_eid or row_eid not in patch_by_id:
                continue
            e = patch_by_id[row_eid]
            src = e["source"]
            try:
                in_s, in_e = int(r["input_start"]), int(r["input_end"])
                ss, se = int(r["source_start"]), int(r["source_end"])
            except (KeyError, TypeError, ValueError):
                bad_eids.add(row_eid)
                continue
            if (
                e["chr"] != r["chr"]
                or (e.get("object_id") and r.get("object_id") and e["object_id"] != r["object_id"])
                or (cuts.frozen(r["chr"], in_s), cuts.frozen(r["chr"], in_e)) != (e["q_before"]["start"], e["q_before"]["end"])
                or (r["source_dataset"], r["source_contig"], ss, se, r["orientation"])
                != (src["dataset"], src["contig"], src["start"], src["end"], src["orientation"])
                or not r["left_line"].isdigit()
                or not r["right_line"].isdigit()
                or r["left_line"] == r["right_line"]
            ):
                bad_eids.add(row_eid)
                continue
            if row_eid in winners:
                bad_eids.add(row_eid)
                continue
            line_spec = [("L", (r["chr"], r["member_id"], r["left_line"])), ("R", (r["chr"], r["member_id"], r["right_line"]))]
            winners[row_eid] = ("donor", r, scope_key, line_spec)
            for _, k in line_spec:
                wanted_keys.add(k)
        else:
            e = None
            if row_eid:
                e = struct_by_id.get(row_eid)
                if e is None:
                    continue
            else:
                obj_key = (r["chr"], r.get("object_id") or "")
                if obj_key in ambiguous_struct_objs:
                    continue
                e = struct_by_obj.get(obj_key)
                if e is None:
                    continue
                run_id = e.get("run_id") or ""
                if not run_id or e["event_id"] != stable_id("event", [run_id, "step1", e["object_id"], "structural"], 24):
                    continue
                mummer_ev_id = stable_id("ev-step1-mummer", cid, 22)
                if mummer_ev_id not in set(e.get("evidence_ids") or ()):
                    continue
                ev_rec = ev_by_id.get(mummer_ev_id)
                if (
                    not ev_rec
                    or ev_rec.get("coordinate_system") != "mummer_1_based_closed"
                    or ev_rec.get("q_source_sha256") != result["q_input_sha256"]
                    or ev_rec.get("target_sha256") != result["target_sha256"]
                ):
                    continue
            eid = e["event_id"]
            try:
                in_s, in_e = int(r["input_start"]), int(r["input_end"])
            except (KeyError, TypeError, ValueError):
                bad_eids.add(eid)
                continue
            if (
                e["chr"] != r["chr"]
                or e.get("object_id") != r.get("object_id")
                or e.get("action") != r.get("action")
                or (cuts.frozen(r["chr"], in_s), cuts.frozen(r["chr"], in_e)) != (e["q_before"]["start"], e["q_before"]["end"])
            ):
                continue
            ll, rl = (r.get("left_line") or "").strip(), (r.get("right_line") or "").strip()
            if ll.isdigit() and rl.isdigit() and ll != rl:
                line_spec = [("L", (r["chr"], r["member_id"], ll)), ("R", (r["chr"], r["member_id"], rl))]
            elif ll.isdigit() and not rl and "crossing" in f"{r.get('reason', '')} {r.get('error_subtype', '')} {e.get('reason', '')}":
                line_spec = [("single", (r["chr"], r["member_id"], ll))]
            else:
                bad_eids.add(eid)
                continue
            if eid in winners:
                bad_eids.add(eid)
                continue
            winners[eid] = ("guide", r, scope_key, line_spec)
            for _, k in line_spec:
                wanted_keys.add(k)

    for eid in bad_eids:
        winners.pop(eid, None)
    if not winners:
        return {}

    relevant_members = {k[1] for _, _, _, spec in winners.values() for _, k in spec}
    members = {}
    dup_members = set()
    for m in sealed_rows(layout, "metadata/grt_donor_members.tsv", frozen):
        mid = m["member_id"]
        if mid in relevant_members and m["donor_set_id"] == donor_id:
            if mid in members:
                dup_members.add(mid)
            else:
                members[mid] = m
    for mid in dup_members:
        members.pop(mid, None)

    found_rows = {}
    dup_keys = set()
    for r in sealed_rows(layout, "grt/evidence/step1/mummer/alignments.tsv", seals):
        if r.get("stage") and r["stage"] != "step1":
            continue
        key = (r["chr"], r["member_id"], r["line_number"])
        if key not in wanted_keys or key[1] not in members:
            continue
        if key in found_rows:
            dup_keys.add(key)
        else:
            found_rows[key] = r
    for key in dup_keys:
        found_rows.pop(key, None)

    out = {}
    for eid, (role, row, scope_key, line_spec) in winners.items():
        if not all(k in found_rows and k[1] in members for _, k in line_spec):
            continue
        member = members[line_spec[0][1][1]]
        if (member["dataset_name"], member["contig_name"]) != (row["source_dataset"], row["source_contig"]):
            continue
        try:
            anchors = [piece for side, k in line_spec for piece in project_anchor(
                cuts, k[0], parse_mummer_alignment_row(found_rows[k], members[k[1]], side=side))]
        except (KeyError, TypeError, ValueError):
            continue
        decision = {
            "candidates_evaluated": len(comp_eval.get(scope_key) or ()),
            "candidates_validated": len(comp_val.get(scope_key) or ()),
        }
        if row.get("repair_reason"):
            decision["repair_reason"] = label(row["repair_reason"])
        if row.get("confidence"):
            decision["confidence"] = label(row["confidence"])
        if row.get("confidence_score") not in (None, ""):
            try:
                sc = float(row["confidence_score"])
                if isfinite(sc) and 0.0 <= sc <= 1.0:
                    decision["confidence_score"] = round(sc, 4)
            except (TypeError, ValueError):
                pass
        feats = _parse_features_json(row.get("error_features_json"))
        if feats:
            decision["error_features"] = feats
        if role == "guide":
            out[eid] = {
                "role": "guide",
                "guide": {"dataset": label(member["dataset_name"]), "name": label(member["contig_name"])},
                "anchors": anchors,
                "decision": decision,
            }
        else:
            out[eid] = {
                "role": "donor",
                "anchors": anchors,
                "decision": decision,
            }
        event = struct_by_id[eid] if role == "guide" else patch_by_id[eid]
        out[eid].update(candidate_geometry(row, event, cuts))
    return out


def _extract_step_detail(e):
    edit = e.get("edit") if isinstance(e.get("edit"), dict) else {}
    junc = e.get("junction") if isinstance(e.get("junction"), dict) else {}
    cls = e.get("classification") if isinstance(e.get("classification"), dict) else {}
    out = {}
    if edit.get("replacement_kind") in ("none", "gap", "source"):
        out["replacement_kind"] = edit["replacement_kind"]
    if type(edit.get("replacement_length")) is int and edit["replacement_length"] >= 0:
        out["replacement_length"] = edit["replacement_length"]
    if type(junc.get("direct_overlap_bp")) is int and junc["direct_overlap_bp"] > 0:
        out["direct_overlap_bp"] = junc["direct_overlap_bp"]
    for side_key in ("left_trim", "right_trim"):
        if type(junc.get(side_key)) is int and junc[side_key] >= 0:
            out[side_key] = junc[side_key]
    if junc.get("dominated_side") in ("left", "right"):
        out["dominated_side"] = junc["dominated_side"]
    for side_key in ("left_source", "right_source"):
        s = junc.get(side_key)
        if isinstance(s, dict) and s.get("contig"):
            out[side_key] = {
                "dataset": label(s["dataset"]) if s.get("dataset") else "",
                "name": label(s["contig"]),
                "strand": s["orientation"] if s.get("orientation") in ("+", "-") else "",
            }
    if cls.get("error_type"):
        out["error_type"] = label(cls["error_type"])
    if cls.get("error_subtype"):
        out["error_subtype"] = label(cls["error_subtype"])
    if cls.get("confidence"):
        out["confidence"] = label(cls["confidence"])
    if isinstance(cls.get("confidence_score"), (int, float)) and isfinite(cls["confidence_score"]):
        out["confidence_score"] = round(float(cls["confidence_score"]), 3)
    feats = _parse_features_json(cls.get("features"))
    if feats:
        out["error_features"] = feats
    if e.get("repair_mode"):
        out["repair_mode"] = label(e["repair_mode"])
    if e.get("repair_reason"):
        out["repair_reason"] = label(e["repair_reason"])
    return out or None


def stage_sizes(stats):
    return {label(r["sequence"]): r["length_bp"] for r in stats["sequences"] if type(r.get("length_bp")) is int and r["length_bp"] > 0}


def output_layout(facts, version):
    src = facts.get("result", {})
    stats = facts.get("sequence_versions", {}).get(version) or {}
    sha = stats.get("sha256")
    if not sha or not SHA.fullmatch(sha) or (version, sha) != (src.get("q_output_version"), src.get("q_output_sha256")):
        return None
    table = facts.get("tables", {}).get("q_segments", {})
    rows = facts.get("layout_rows", src.get("q_rows"))
    if isinstance(rows, list):
        count = src.get("report_array_counts", {}).get("q_rows", len(rows))
        table = {"available": True, "row_count": count, "rows": rows}
    tracks = snapshot_tracks(table, {}, stats, version=version)
    return {"sha256": sha, "tracks": tracks} if tracks is not None else None


def event_span(part, version, digest, size):
    if not isinstance(part, dict) or part.get("version") != version or part.get("sha256") != digest:
        raise ValueError("event coordinate space differs from stage")
    a, b = part["start"], part["end"]
    if type(a) is not int or type(b) is not int or not 0 <= a - 1 <= b <= size:
        raise ValueError("event outside stage chromosome")
    return [a - 1, b]


def repair_stage(facts, stage="step1", prior="q0", after="q1"):
    src = facts.get("result", {})
    versions = facts.get("sequence_versions", {})
    if src.get("stage") != stage or (src.get("q_input_version"), src.get("q_output_version")) != (prior, after):
        return None
    pre, post = versions[prior], versions[after]
    h0, h1 = src["q_input_sha256"], src["q_output_sha256"]
    if not SHA.fullmatch(h0) or not SHA.fullmatch(h1) or (h0, h1) != (pre.get("sha256"), post.get("sha256")):
        return None
    lengths, outputs = stage_sizes(pre), stage_sizes(post)
    events = src["events"]
    if lengths.keys() != outputs.keys() or len(events) != src.get("report_array_counts", {}).get("events", len(events)):
        return None
    records = {c: {"chr": c, "length_bp": n, "output_bp": outputs[c], "input_sha256": h0, "events": []} for c, n in lengths.items()}
    step1_ev_map = (facts.get("step1_evidence") or {}) if stage == "step1" else {}
    step1_anc_map = (facts.get("step1_anchors") or {}) if stage == "step1" else {}
    by_id = set()
    for e in events:
        if e.get("status") != "accepted":
            continue
        chrom = e["chr"]
        eid = label(e["event_id"])
        if eid in by_id or e["stage"] != stage:
            raise ValueError("duplicate or foreign repair event")
        by_id.add(eid)
        q = event_span(e["q_before"], prior, h0, lengths[chrom])
        out = event_span(e["q_after"], after, h1, outputs[chrom])
        source = e.get("source")
        donor = None
        if source:
            a, b = source["start"], source["end"]
            if type(a) is not int or type(b) is not int or not 1 <= a <= b or source["orientation"] not in ("+", "-"):
                raise ValueError("invalid accepted donor")
            donor = {"dataset": label(source["dataset"]), "name": label(source["contig"]), "start": a - 1, "end": b, "strand": source["orientation"]}
        anchors = []
        guide = None
        decision = None
        geometry = {}
        witness = step1_ev_map.get(eid) if isinstance(step1_ev_map, dict) else None
        if isinstance(witness, dict):
            w_role = witness.get("role")
            if w_role == "donor" and donor is not None:
                raw_anchors = witness.get("anchors") or []
                anchors = [validate_anchor(r, lengths[chrom]) for r in raw_anchors]
                decision = validate_decision(witness.get("decision"))
                geometry = verified_geometry(witness, q)
            elif w_role == "guide" and donor is None and isinstance(witness.get("guide"), dict):
                g = witness["guide"]
                if g.get("dataset") and g.get("name"):
                    guide = {"dataset": label(g["dataset"]), "name": label(g["name"])}
                    anchors = [validate_anchor(r, lengths[chrom]) for r in (witness.get("anchors") or [])]
                    decision = validate_decision(witness.get("decision"))
                    geometry = verified_geometry(witness, q)
        if not anchors:
            for r in step1_anc_map.get(eid, []):
                if not donor:
                    raise ValueError("invalid repair evidence span")
                anchors.append(validate_anchor(r, lengths[chrom]))
        action, reason = label(e["action"]), label(e["reason"])
        detail = _extract_step_detail(e) or {}
        if stage == "step1":
            detail.update(guide_context(e, include_junction=True))
            detail.update(geometry)
        ev_item = {"id": eid, "before": q, "after": out, "action": action, "reason": reason, "source": donor, "anchors": anchors}
        if guide:
            ev_item["guide"] = guide
        if decision:
            ev_item["decision"] = decision
        if detail:
            ev_item["detail"] = detail
        records[chrom]["events"].append(ev_item)
    for row in records.values():
        if not row["events"] and row["length_bp"] != row["output_bp"]:
            raise ValueError("changed sequence length without repair events")
    return list(records.values())
