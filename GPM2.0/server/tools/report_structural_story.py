"""Step 2: distinguish guiding alignments, admitted sequence and intermediate coordinates."""
import json
import re
from collections import defaultdict
from math import isfinite
from pathlib import PurePosixPath

from lgz_core.common import stable_id
from lgz_core.stage_alignment import member_source_interval
from report_inventory import obj, physical
from report_q0_tracks import label
from report_repair_story import (
    MAX_SAFE_BP,
    _parse_features_json,
    candidate_geometry,
    evidence_rows_by_id,
    guide_context,
    parse_mummer_alignment_row,
    repair_stage,
    sealed_rows,
    validate_decision,
    verified_geometry,
)
from run_orchestration import file_signature, sha256_file
from workspace_layout import WorkspaceLayout


def _bound(layout, rel, seals, expected):
    if not rel or not expected or expected not in (seals.get(rel), seals.get(layout.relative(rel))):
        raise ValueError("unbound structural artifact")
    path = physical(layout.root, layout.relative(rel))
    before = file_signature(path)
    if sha256_file(path) != expected:
        raise ValueError("changed structural artifact")
    return path, before


def _picks(layout, seals, result, events, evidence_by_id, members, base, number, out):
    plans = defaultdict(list)
    comp_eval = defaultdict(set)
    comp_val = defaultdict(set)
    seen_eids = set()
    dup_eids = set()
    expected_ev_type = "corrected_gap_flank_refill" if number == 1 else "post_filter_gap_flank_refill"
    prefix = "ev-step2-refill" if number == 1 else "ev-step2-refill-round2"

    for row in sealed_rows(layout, f"{base}/refill_round{number}_candidates.tsv", seals):
        if row.get("stage") and row["stage"] != "step2":
            continue
        scope_key = (row["chr"], row.get("object_id") or "")
        cid = row.get("candidate_id") or ""
        if cid:
            comp_eval[scope_key].add(cid)
            if row.get("validation_passed") == "true":
                comp_val[scope_key].add(cid)
        eid = row.get("event_id") or ""
        if eid not in events or row.get("outcome") != "accepted" or row.get("validation_passed") != "true":
            continue
        event = events[eid]
        if event.get("action") != "refill":
            continue
        if eid in out or eid in seen_eids:
            dup_eids.add(eid)
            continue
        src = event.get("source")
        member = members.get(row.get("member_id"))
        if not src or not member:
            continue
        ev_id = stable_id(prefix, cid, 22)
        event_eids = set(event.get("evidence_ids") or ())
        if ev_id not in event_eids:
            continue
        evidence = evidence_by_id.get(ev_id)
        if not evidence:
            continue
        if (
            evidence.get("coordinate_system") != "paf_0_based_half_open"
            or evidence.get("q_source_sha256") != result["q_input_sha256"]
            or (evidence.get("target_sha256") and evidence["target_sha256"] != result["target_sha256"])
            or (evidence.get("evidence_type") and evidence["evidence_type"] != expected_ev_type)
        ):
            continue
        working_obj = event.get("corrected_object_id") or event.get("object_id")
        if working_obj and row.get("object_id") and row["object_id"] != working_obj:
            continue
        edit = event.get("edit") if isinstance(event.get("edit"), dict) else {}
        try:
            ss, se = int(row["source_start"]), int(row["source_end"])
            ts, te = int(row["target_start"]), int(row["target_end"])
            in_s = int(row["input_start"]) if row.get("input_start") else None
            in_e = int(row["input_end"]) if row.get("input_end") else None
        except (KeyError, TypeError, ValueError):
            continue
        if edit.get("input_start") is not None and edit.get("input_end") is not None and in_s is not None and in_e is not None:
            if (in_s, in_e) != (int(edit["input_start"]), int(edit["input_end"])):
                continue
        if (
            row["chr"] != event["chr"]
            or (row["source_dataset"], row["source_contig"], ss, se, row["orientation"])
            != (src["dataset"], src["contig"], src["start"], src["end"], src["orientation"])
            or not row.get("left_line", "").isdigit()
            or not row.get("right_line", "").isdigit()
            or row["left_line"] == row["right_line"]
            or not (1 <= ts <= te)
        ):
            continue
        try:
            params = json.loads(evidence["parameters_json"])
        except (KeyError, TypeError, json.JSONDecodeError):
            continue
        raw = evidence.get("raw_artifact_relpath") or ""
        proj = params.get("flank_projection_relpath") or ""
        pdigest = params.get("flank_projection_sha256") or ""
        if (
            not all(str(p).startswith(f"{base}/refill/round{number}/") for p in (raw, proj))
            or PurePosixPath(raw).parent != PurePosixPath(proj).parent
        ):
            continue
        seen_eids.add(eid)
        plans[(raw, evidence.get("raw_artifact_sha256"), proj, pdigest, event["chr"])].append((row, member, event, evidence, scope_key))

    for (raw, digest, proj, pdigest, chrom), candidates in plans.items():
        candidates = [c for c in candidates if c[0]["event_id"] not in dup_eids]
        if not candidates:
            continue
        pp, signature = _bound(layout, proj, seals, pdigest)
        with pp.open(encoding="utf-8") as f:
            projection = json.load(f)
        if (
            file_signature(pp) != signature
            or projection.get("chr") != chrom
            or projection.get("schema_version") != "grt_refill_flank_projection_v1"
        ):
            continue
        target, signature = _bound(layout, raw, seals, digest)
        wanted = {int(row[k]) for row, _, _, _, _ in candidates for k in ("left_line", "right_line")}
        lines = {}
        with target.open(encoding="utf-8") as f:
            for i, line in enumerate(f, 1):
                if i in wanted:
                    lines[i] = line.rstrip("\n").split("\t")
        if file_signature(target) != signature:
            raise ValueError("refill PAF changed")
        for row, member, event, evidence, scope_key in candidates:
            if projection.get("query_sha256") and evidence.get("query_sha256"):
                if projection["query_sha256"] != evidence["query_sha256"]:
                    continue
            pair = []
            for key, side in (("left_line", "L"), ("right_line", "R")):
                fields = lines.get(int(row[key]), [])
                if (
                    len(fields) < 12
                    or fields[0] != "flank__{}__{}".format(row["object_id"], side)
                    or fields[5] != member["fasta_record_name"]
                ):
                    break
                window = projection["queries"].get(fields[0])
                if not isinstance(window, dict):
                    break
                start, end = int(window["q_start"]) - 1, int(window["q_end"])
                qlen, qa, qb, mlen, ma, mb, matches, block, mq = map(int, [fields[i] for i in (1, 2, 3, 6, 7, 8, 9, 10, 11)])
                if (
                    not 0 <= start < end <= projection["q_length"]
                    or end - start != qlen
                    or not 0 <= qa < qb <= qlen
                    or not 0 <= ma < mb <= mlen
                    or mlen != int(member["source_end"]) - int(member["source_start"]) + 1
                    or fields[4] not in ("+", "-")
                    or block <= 0
                    or not 0 <= matches <= block
                    or not 0 <= mq <= 255
                ):
                    break
                sa, sb = member_source_interval(member, ma + 1, mb)
                pair.append({
                    "q": [start + qa, start + qb],
                    "source": [sa - 1, sb],
                    "strand": "+" if member["orientation"] == fields[4] else "-",
                    "side": side,
                    "method": "minimap2",
                    "identity": matches / block,
                    "aligned_length": block,
                    "aligned_length_basis": "paf_block",
                    "mapq": mq,
                })
            if len(pair) == 2 and row["event_id"] not in out:
                edit = event.get("edit") if isinstance(event.get("edit"), dict) else {}
                entry = {
                    "round": number,
                    "before": [int(row["target_start"]) - 1, int(row["target_end"])],
                    "anchors": pair,
                    "decision": {
                        "candidates_evaluated": len(comp_eval.get(scope_key) or ()),
                        "candidates_validated": len(comp_val.get(scope_key) or ()),
                    },
                }
                if row.get("input_start", "").isdigit() and row.get("input_end", "").isdigit():
                    in_s, in_e = int(row["input_start"]), int(row["input_end"])
                    if 1 <= in_s <= in_e:
                        entry["edit_before"] = [in_s - 1, in_e]
                if edit.get("input_coordinate_space"):
                    entry["working_space"] = label(edit["input_coordinate_space"])
                if row.get("repair_reason"):
                    entry["decision"]["repair_reason"] = label(row["repair_reason"])
                out[row["event_id"]] = entry


def capture_step2_evidence(root, result):
    layout = WorkspaceLayout.detect(root)
    base = "grt/evidence/step2"
    ck = obj(root, layout.relative("grt/checkpoints/step2.json"))
    fp = ck["fingerprint_payload"]
    if (
        ck.get("stage") != "step2"
        or ck.get("status") != "success"
        or ck["input_fingerprint"] != result["input_fingerprint"]
        or fp["q_source_sha256"] != result["q_input_sha256"]
        or fp["donor_target_sha256"] != result["target_sha256"]
    ):
        return {}
    frozen = obj(root, layout.relative("metadata/grt_q0_freeze.json"))["artifacts"]
    donor = label(result["donor_set_id"])
    if frozen.get(f"grt/donors/{donor}.fa") != result["target_sha256"]:
        return {}
    members = {}
    dup_members = set()
    for m in sealed_rows(layout, "metadata/grt_donor_members.tsv", frozen):
        if m["donor_set_id"] != donor:
            continue
        mid = m["member_id"]
        if mid in members:
            dup_members.add(mid)
        else:
            members[mid] = m
    for mid in dup_members:
        members.pop(mid, None)

    events = {}
    for e in result.get("events", []):
        if e.get("status") not in ("accepted", "superseded"):
            continue
        eid = e["event_id"]
        if eid in events:
            raise ValueError("duplicate step2 event_id")
        events[eid] = e

    seals = ck["output_hashes"]
    evidence_by_id = evidence_rows_by_id(layout, seals, result, "step2")
    out = {}

    has_refill = any(e.get("action") == "refill" for e in events.values())
    if has_refill:
        for number in (1, 2):
            _picks(layout, seals, result, events, evidence_by_id, members, base, number, out)

    # Guide alignments illustrate boundary corrections; they are never rendered as the adopted donor.
    corr_eval = defaultdict(set)
    corr_val = defaultdict(set)
    corr_winners = {}
    dup_corr = set()
    wanted_keys = set()

    for r in sealed_rows(layout, base + "/correction_candidates.tsv", seals):
        if r.get("stage") and r["stage"] != "step2":
            continue
        scope_key = (r["chr"], r.get("object_id") or "")
        cid = r.get("candidate_id") or ""
        if cid:
            corr_eval[scope_key].add(cid)
            if r.get("validation_passed") == "true":
                corr_val[scope_key].add(cid)
        eid = r.get("event_id") or ""
        m = members.get(r.get("member_id"))
        if (
            eid not in events
            or eid in out
            or not m
            or r.get("outcome") != "accepted"
            or r.get("validation_passed") != "true"
            or events[eid].get("action") == "refill"
            or events[eid]["chr"] != r["chr"]
            or (events[eid].get("object_id") and r.get("object_id") and events[eid]["object_id"] != r["object_id"])
            or (r["source_dataset"], r["source_contig"]) != (m["dataset_name"], m["contig_name"])
        ):
            continue
        ev_ids = set(events[eid].get("evidence_ids") or ())
        if cid and ev_ids:
            expected_cid_ev = stable_id("ev-step2-correction", cid, 22)
            if expected_cid_ev not in ev_ids:
                continue
        ll, rl = (r.get("left_line") or "").strip(), (r.get("right_line") or "").strip()
        if ll.isdigit() and rl.isdigit() and ll != rl:
            spec = [("L", (r["chr"], r["member_id"], ll)), ("R", (r["chr"], r["member_id"], rl))]
        elif ll.isdigit() and not rl:
            spec = [("single", (r["chr"], r["member_id"], ll))]
        elif rl.isdigit() and not ll:
            spec = [("single", (r["chr"], r["member_id"], rl))]
        else:
            continue
        if eid in corr_winners:
            dup_corr.add(eid)
            continue
        corr_winners[eid] = (r, m, scope_key, spec)
        for _, k in spec:
            wanted_keys.add(k)

    for eid in dup_corr:
        corr_winners.pop(eid, None)

    if wanted_keys:
        found_rows = {}
        dup_keys = set()
        for r in sealed_rows(layout, base + "/mummer/alignments.tsv", seals):
            if r.get("stage") and r["stage"] != "step2":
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

        for eid, (row, m, scope_key, spec) in corr_winners.items():
            if eid in out or not all(k in found_rows for _, k in spec):
                continue
            try:
                anchors = [parse_mummer_alignment_row(found_rows[k], m, side=side) for side, k in spec]
            except (KeyError, TypeError, ValueError):
                continue
            decision = {
                "candidates_evaluated": len(corr_eval.get(scope_key) or ()),
                "candidates_validated": len(corr_val.get(scope_key) or ()),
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
            out[eid] = {
                "guide": {"dataset": label(m["dataset_name"]), "name": label(m["contig_name"])},
                "anchors": anchors,
                "decision": decision,
                **candidate_geometry(row, events[eid]),
            }
    return out


def _range(value):
    a, b = value
    if not (type(a) is int and type(b) is int and 1 <= a <= b):
        raise ValueError("invalid intermediate component interval")
    return [a - 1, b]


def _project_step2_anchor(a):
    if not isinstance(a, dict) or a.get("strand") not in ("+", "-"):
        raise ValueError("invalid anchor")
    q, src = a["q"], a["source"]
    out = {"q": _range([q[0] + 1, q[1]]), "source": _range([src[0] + 1, src[1]]), "strand": a["strand"]}
    if a.get("side") in ("L", "R", "single"):
        out["side"] = a["side"]
    if a.get("method") in ("mummer", "minimap2"):
        out["method"] = a["method"]
    ident = a.get("identity")
    if type(ident) in (int, float) and isfinite(ident) and 0.0 <= float(ident) <= 1.0:
        out["identity"] = float(ident)
    alen = a.get("aligned_length")
    if type(alen) is int and alen > 0:
        out["aligned_length"] = alen
        if a.get("aligned_length_basis") in ("mummer_len2", "query_span", "paf_block"):
            out["aligned_length_basis"] = a["aligned_length_basis"]
    mq = a.get("mapq")
    if type(mq) is int and 0 <= mq <= 255:
        out["mapq"] = mq
    return out


def _filter_detail(reason, edit):
    """Both filters retain components; neither operation nor status identifies the policy."""
    def positive_bp(value):
        return type(value) is int and 0 < value <= MAX_SAFE_BP

    policy = edit.get("policy")
    if policy not in (None, "", "isolated_micro_fragment_prune_v1"):
        return {}
    micro_bp = edit.get("min_isolated_micro_fragment_bp")
    short_bp = edit.get("min_component_length")
    micro = (
        policy == "isolated_micro_fragment_prune_v1"
        or reason == "pruned_isolated_micro_fragment"
        or positive_bp(micro_bp)
    )
    explicit_100k = reason == "no_component_lt_100000" or bool(
        re.fullmatch(r"removed_[1-9][0-9]*_isolated_components_lt_100000", reason))
    short = (
        explicit_100k or positive_bp(short_bp)
        or reason in ("filter_would_remove_entire_chromosome", "q0_supported_short_components_retained")
    )
    if micro == short:  # Unknown or contradictory evidence.
        return {}
    out = {"filter_policy": "micro_fragment" if micro else "short_component"}
    threshold = micro_bp if micro else short_bp
    if explicit_100k and "min_component_length" not in edit:
        threshold = 100000
    if positive_bp(threshold) and (not explicit_100k or threshold == 100000):
        out["filter_threshold_bp"] = threshold
    if micro and positive_bp(edit.get("connector_length")):
        out["filter_connector_bp"] = edit["connector_length"]
    return out


def _detail(e, witnesses):
    edit = e.get("edit") or {}
    junction = e.get("junction") or {}
    kind = edit.get("replacement_kind")
    info = {
        "action": label(e["action"]),
        "reason": label(e["reason"]),
        "before": [e["q_before"]["start"] - 1, e["q_before"]["end"]],
        "status": label(e.get("status") or "accepted"),
    }
    if edit.get("operation") == "retain_components":
        info.update(
            kind="filter",
            kept=[_range(r) for r in edit.get("kept_intervals", [])],
            removed=[_range(r) for r in edit.get("removed_intervals", [])],
            protected=[_range(r) for r in (edit.get("q0_protection") or {}).get("retained_components", [])],
            applied=e["status"] == "accepted",
            **_filter_detail(info["reason"], edit),
        )
    elif junction.get("direct_overlap_bp") and junction.get("support_sequence_inserted") is False:
        n = junction["direct_overlap_bp"]
        if type(n) is not int or n <= 0:
            raise ValueError("invalid direct overlap")
        info.update(kind="overlap", bp=n, sides=[label(junction[k]["contig"]) for k in ("left_source", "right_source")])
    elif kind == "none":
        info.update(kind="remove", side=junction.get("dominated_side") if junction.get("dominated_side") in ("left", "right") else None)
    elif kind == "gap":
        n = edit["replacement_length"]
        if type(n) is not int or n <= 0:
            raise ValueError("invalid connector")
        info.update(kind="gap", bp=n)
    elif kind == "source" and e.get("source"):
        src = e["source"]
        a, b = _range([src["start"], src["end"]])
        strand = src["orientation"]
        if strand not in ("+", "-"):
            raise ValueError("invalid donor strand")
        info.update(kind="refill", source={"dataset": label(src["dataset"]), "name": label(src["contig"]), "start": a, "end": b, "strand": strand})
    else:
        info.update(kind="other")
    w = witnesses.get(e["event_id"]) or {}
    info["anchors"] = []
    info.update(guide_context(e))
    cls = e.get("classification") if isinstance(e.get("classification"), dict) else {}
    if cls.get("error_type"):
        info["error_type"] = label(cls["error_type"])
    if cls.get("error_subtype"):
        info["error_subtype"] = label(cls["error_subtype"])
    if cls.get("confidence"):
        info["confidence"] = label(cls["confidence"])
    if isinstance(cls.get("confidence_score"), (int, float)) and isfinite(cls["confidence_score"]):
        info["confidence_score"] = round(float(cls["confidence_score"]), 3)
    feats = _parse_features_json(cls.get("features"))
    if feats:
        info["error_features"] = feats
    if e.get("repair_mode"):
        info["repair_mode"] = label(e["repair_mode"])
    if e.get("repair_reason"):
        info["repair_reason"] = label(e["repair_reason"])
    for side_key in ("left_trim", "right_trim"):
        if type(junction.get(side_key)) is int and junction[side_key] >= 0:
            info[side_key] = junction[side_key]
    if info["kind"] == "refill":
        for tk in ("trim_left", "trim_right"):
            if type(edit.get(tk)) is int and edit[tk] >= 0:
                info["left_trim" if tk == "trim_left" else "right_trim"] = edit[tk]
    for side_key in ("left_source", "right_source"):
        s = junction.get(side_key)
        if isinstance(s, dict) and s.get("contig"):
            info[side_key] = {
                "dataset": label(s["dataset"]) if s.get("dataset") else "",
                "name": label(s["contig"]),
                "strand": s["orientation"] if s.get("orientation") in ("+", "-") else "",
            }
    if w.get("round") in (1, 2) and info["kind"] == "refill":
        info["round"] = w["round"]
        info["local_before"] = _range([w["before"][0] + 1, w["before"][1]])
        if isinstance(w.get("edit_before"), list) and len(w["edit_before"]) == 2:
            info["edit_before"] = _range([w["edit_before"][0] + 1, w["edit_before"][1]])
        if w.get("working_space"):
            info["working_space"] = label(w["working_space"])
    elif w.get("guide") and info["kind"] != "refill":
        info["guide"] = {k: label(w["guide"][k]) for k in ("dataset", "name")}
        if info["kind"] != "filter":
            info.update(verified_geometry(w, info["before"]))
    decision = validate_decision(w.get("decision"))
    if decision:
        info["decision"] = decision
    for a in w.get("anchors", []):
        info["anchors"].append(_project_step2_anchor(a))
    return info


def structural_stage(facts):
    rows = repair_stage(facts, "step2", "q1", "q2")
    if rows is None:
        return None
    raw = facts["result"]["events"]
    index = {e["event_id"]: e for e in raw}
    witnesses = facts.get("step2_evidence", {})
    if len(raw) != len(index):
        raise ValueError("duplicate step2 event identity")
    parents = defaultdict(list)
    for e in raw:
        end = e.get("superseded_by_event_id")
        if e.get("status") == "superseded" and end in index and index[end]["chr"] == e["chr"]:
            parents[end].append(e["event_id"])
    for r in rows:
        r["inspections"] = []
        for e in r["events"]:
            source = index[e["id"]]
            seen = set()
            order = []

            def visit(key):
                if key in seen:
                    raise ValueError("cyclic superseded lineage")
                seen.add(key)
                for predecessor in parents[key]:
                    visit(predecessor)
                order.append(_detail(index[key], witnesses))

            visit(e["id"])
            e["history"] = order
            # Some boundary decisions carry a guide source. A guide is not adopted sequence.
            e["source"] = order[-1].get("source")
            e["anchors"] = order[-1].get("anchors") if order[-1]["kind"] == "refill" else []
            e["whole_chr"] = source.get("q_after_projection") == "whole_chromosome_filter" or order[-1]["kind"] == "filter"
        for e in raw:
            if e["chr"] == r["chr"] and e["status"] != "accepted" and e["action"] == "filter_component":
                d = _detail(e, {})
                if d.get("protected") or (d.get("removed") and e["status"] == "rejected"):
                    r["inspections"].append(d)
    return rows
