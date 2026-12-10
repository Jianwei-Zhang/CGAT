"""Original LGZ gap → per-publication evidence, not a merged best-tool path.

Only project interval pairs that have the same owner. Do not expose raw recipes,
read paths or candidate sequences, or treat a missing native report as no hit.
"""
from collections import defaultdict
import hashlib
import json
import math
import re

from report_inventory import SHA, file_href, physical
from report_q0_tracks import label
from run_orchestration import sha256_file


PRIORITY = ("degap", "lrgapcloser", "tgsgapcloser", "quartet")
NAMES = dict(zip(PRIORITY, ("DEGAP", "LR_Gapcloser", "TGS-GapCloser", "quarTeT")))


def tool_order(name):
    # A newly registered adapter follows the named priorities. It does not
    # require a separate set of outcome categories or a native-report link.
    return (PRIORITY.index(name) if name in PRIORITY else len(PRIORITY), name)


def checked_json(layout, folder, name, files):
    raw = physical(layout.root, f"{folder}/{name}").read_bytes()
    if hashlib.sha256(raw).hexdigest() != files.get(name):
        raise ValueError(f"committed {name} changed")
    return json.loads(raw)


def native_views(layout, folder, summary, files, ids):
    """Only DEGAP has a native visual; placeholders have no verified wrapper."""
    by_source, by_name, jobs, global_href = {}, {}, defaultdict(list), None
    if summary.get("tool") != "degap":
        return {}, None
    for view in (summary.get("native_visualization") or {}).get("views", []):
        wrapper, display = view.get("wrapper_path"), view.get("display_path")
        if not wrapper or not display or not re.fullmatch(r"native_visualization/view-[a-f0-9]{20}\.html", wrapper):
            continue
        name = view["name"]
        if display != "native_visualization/pages/" + label(name):
            continue
        if not all(f in files and file_href(layout.root, f"{folder}/{f}") and sha256_file(physical(layout.root, f"{folder}/{f}")) == files[f] for f in (wrapper, display)):
            continue
        href = file_href(layout.root, f"{folder}/{display}")
        by_name[name] = href
        for source in view.get("sources", []):
            if isinstance(source.get("source_path"), str):
                by_source[source["source_path"]] = href
        if name == "Global.report.html":
            global_href = href
    for job in summary.get("native_jobs", []):
        name = job.get("job_name")
        if not isinstance(name, str) or not re.fullmatch(r"[^/\\\x00-\x1f]{1,255}", name):
            continue
        href = by_source.get(job.get("visualization_html")) or by_name.get(name + ".html")
        if not href or href == global_href:
            continue
        for gid in job.get("original_gap_ids", []):
            if gid in ids and {"name": name, "href": href} not in jobs[gid]:
                jobs[gid].append({"name": name, "href": href})
    return dict(jobs), global_href


def span(value, *, empty=False):
    if not isinstance(value, (tuple, list)) or len(value) != 2:
        raise ValueError("missing refinement interval")
    a, b = value
    if type(a) is not int or type(b) is not int or a < 0 or b < a or (not empty and a == b):
        raise ValueError("invalid refinement interval")
    return [a, b]


def source(r):
    if r is None:
        return None
    a, b = span([r["start"]-1, r["end"]])  # native source coordinates are 1-based inclusive
    if r["orientation"] not in ("+", "-"):
        raise ValueError("invalid source orientation")
    return {"name": label(r["contig"]), "dataset": label(r["dataset"]), "strand": r["orientation"], "span": [a,b]}


def degap_geometry(proof, before, output_bp):
    """The admission writer verified the paired exteriors, not a full PAF.

    Coordinates on the *full native candidate* differ from the materialized patch
    and, for a family junction, also from the standalone integration FASTA.
    Never attribute a parent's two anchors to an independently split child.
    """
    method=proof.get('method')
    classic=('exact_anchors_gap_repair','exact_anchors_joint_repair','exact_anchors_gap_deletion','exact_anchors_overlap_closure')
    if method not in (*classic,'sealed_family_overlap','sealed_family_junction','short_island_bridge') or not SHA.fullmatch(proof.get('candidate_sha256') or ''):
        return None, []
    if proof.get('parent_native_edit_id'):
        original=source(proof.get('native_source'))
        return (original['span'] if original else None), []
    coords=proof['native_coordinates'];g0,g1=span([coords['gap_start']-1,coords['gap_end']]);L,R=coords['left_flank_len'],coords['right_flank_len']
    a,b=proof['anchors']['left_bp'],proof['anchors']['right_bp']
    if not all(type(k) is int and k>0 for k in (L,R,a,b)) or g0<L or g1-g0!=coords['gap_len']:
        raise ValueError('invalid recorded DEGAP exterior')
    if method in classic:
        trim=before[1]-g1;bridge=output_bp-trim
        if (before[0]!=g0 or a!=L or b!=R or trim<0 or trim and output_bp or
                (trim>0)!=(method=='exact_anchors_overlap_closure') or L+R+bridge<max(L,R)):
            raise ValueError('inconsistent DEGAP overlap or bridge')
        right_at=L+bridge
        pairs=[[[g0-L,g0],[0,L]],[[g1,g1+R],[right_at,right_at+R]]]
    else:
        if not (g0-L==before[0]-a and before[1]+b==g1+R):raise ValueError('inconsistent family exterior')
        right_at=a+output_bp
        pairs=[[[before[0]-a,before[0]],[0,a]],[[before[1],before[1]+b],[right_at,right_at+b]]]
    return [a,a+output_bp], pairs


def project_edit(e, known):
    # Old summaries can enumerate edits but omit the underlying geometry.
    if not all(k in e for k in ("chromosome", "start", "end", "output_start", "output_end", "replacement")):
        return None
    ids = e["gap_ids"]
    before = span([e["start"], e["end"]]); after = span([e["output_start"], e["output_end"]], empty=True)
    if not ids or any(g not in known or known[g]["chromosome"] != e["chromosome"] or
                      not (before[0] < known[g]["end"] and known[g]["start"] < before[1]) for g in ids):
        raise ValueError("refinement edit not at named original gaps")
    src = source(e["replacement"]); length = after[1]-after[0]
    if (src["span"][1]-src["span"][0] if src else 0) != length:
        raise ValueError("replacement/output length mismatch")
    evidence = e.get("evidence") or {}; anchors = []
    # The flank anchors and native_interval must refer to the same native sequence.
    native = evidence.get("native_interval")
    native = span(native, empty=True) if native is not None else None
    for f in evidence.get("flank_decisions", []):
        anchor = f.get("anchor")
        if anchor and native is not None and evidence.get("method") == "validated_native_trace":
            a,b = span(anchor["baseline_interval"]),span(anchor["native_interval"])
            if a[1]-a[0] != b[1]-b[0]: raise ValueError("invalid flank anchor")
            anchors.append([a,b])
    # Native trace pieces of kind baseline were sequence-verified by the adapter.
    # Use only the adjacent part of the retained piece, not an inferred alignment.
    original = evidence.get("original_native_window")
    trace = evidence.get("native_trace") or {}
    if evidence.get("method") == "validated_native_trace" and native is not None and original is not None:
        x, y = span(original[:2], empty=True); u, v = span(original[2:], empty=True)
        for side in ("left_anchor", "right_anchor"):
            row = trace.get(side)
            if not row or row.get("kind") != "baseline": continue
            start, length = row.get("start"), row.get("length")
            if type(start) is not int or type(length) is not int or start < 0 or length <= 0: continue
            width = min(200, length)
            if side == "left_anchor" and start+length == x and u >= width:
                pair = [[x-width, x], [u-width, u]]
            elif side == "right_anchor" and start == y:
                pair = [[y, y+width], [v, v+width]]
            else: continue
            if pair not in anchors: anchors.append(pair)
    if e.get('tool')=='degap' and native is None:
        native,anchors=degap_geometry(evidence,before,length)
    out = dict(id=label(e["edit_id"]), gap_ids=list(ids), before=before, after=after, source=src,
               native=native, anchors=anchors)
    if isinstance(evidence.get("method"), str) and evidence["method"]:
        out["method"] = label(evidence["method"])
    # Additive recorded QC/evidence metadata (never fabricated; backward compatible)
    g_lo = min(known[g]["start"] for g in ids)
    g_hi = max(known[g]["end"] for g in ids)
    l_anch = r_anch = 0
    for pair in anchors:
        p = pair[0]
        alen = p[1] - p[0]
        if alen <= 0:
            continue
        if p[1] <= before[0] or p[1] <= g_lo:
            l_anch = max(l_anch, alen)
        elif p[0] >= before[1] or p[0] >= g_hi:
            r_anch = max(r_anch, alen)
    if l_anch > 0:
        out["left_anchor_bp"] = l_anch
    if r_anch > 0:
        out["right_anchor_bp"] = r_anch
    l_trim = max(0, g_lo - before[0])
    r_trim = max(0, before[1] - g_hi)
    if l_trim > 0:
        out["left_trim_bp"] = l_trim
    if r_trim > 0:
        out["right_trim_bp"] = r_trim
    junc = evidence.get("junction") if isinstance(evidence.get("junction"), dict) else None
    if junc and type(junc.get("overlap_trim")) is int and junc["overlap_trim"] > 0:
        out["overlap_trim_bp"] = junc["overlap_trim"]
    elif evidence.get("exact_duplicate_overlap") is True and r_trim > 0:
        out["overlap_trim_bp"] = r_trim
    res_n = evidence.get("residual_n_bp")
    if type(res_n) is int and res_n >= 0:
        out["residual_n_bp"] = res_n
    ident = evidence.get("identity")
    if isinstance(ident, (int, float)) and not isinstance(ident, bool):
        out["identity"] = round(float(ident), 6)
    bridge = evidence.get("bridge") if isinstance(evidence.get("bridge"), dict) else None
    assess = bridge.get("assessment") if bridge and isinstance(bridge.get("assessment"), dict) else None
    sup = evidence.get("support")
    if not (type(sup) is int and sup >= 0):
        sup = assess.get("winner_votes") if assess else None
    if type(sup) is int and sup >= 0:
        out["support"] = sup
    ctier = evidence.get("confidence_tier") or (bridge.get("confidence_tier") if bridge else None)
    if isinstance(ctier, str) and ctier:
        out["confidence_tier"] = label(ctier)
    ccnt = evidence.get("candidate_count")
    if type(ccnt) is int and ccnt >= 0:
        out["candidate_count"] = ccnt
    return out


def baseline_lengths(final):
    """Recover full chromosome lengths from a committed, contiguous coordinate lift.

    Useful when an old LGZ report is absent. A gap's last endpoint is *not* the
    chromosome length and the published refined length is not the LGZ length.
    """
    out={}
    for chrom in final.get('chromosomes',[]):
        lifts=chrom.get('coordinate_lift');x=y=0
        if not lifts: continue
        for row in lifts:
            a,b=span([row['baseline_start'],row['baseline_end']]);u,v=span([row['output_start'],row['output_end']],empty=True)
            if (a,u)!=(x,y) or row['kind'] not in ('retained','replacement') or row['kind']=='retained' and b-a!=v-u:
                raise ValueError('discontinuous published coordinate lift')
            x,y=b,v
        if y!=chrom['length']:raise ValueError('coordinate lift does not cover complete output')
        out[label(chrom['chr'])]=x
    return out


def gap_evidence(rows, tool, prov, final):
    known = {r["gap_id"]: r for r in rows}
    def identity(r): return r["gap_id"], r["chromosome"], r["start"], r["end"]
    if any(sorted(map(identity, rows)) != sorted(map(identity, items)) for items in (prov["gap_outcomes"], final["original_gaps"])):
        raise ValueError("tool publication differs from frozen gap denominator")
    if prov.get("baseline") != final.get("baseline") or final.get("tool", tool) != tool:
        raise ValueError("inconsistent tool baseline")
    edits = {e["edit_id"]:e for e in final["edits"]}; rejected = defaultdict(list)
    for r in [*prov.get("rejected_candidates", []), *prov.get("execution", {}).get("withheld_candidates", []),
              *prov.get("execution", {}).get("diagnostic_bridges", [])]:
        for gid in r.get("gap_ids", []):
            if gid in known: rejected[gid].append(r)
    out = {}
    for g in prov["gap_outcomes"]:
        gid = g["gap_id"]; state = g["status"]
        if state != known[gid]["tools"][tool]: raise ValueError("comparison/publication outcome mismatch")
        if state not in ("closed", "partial", "unfilled", "rejected"): raise ValueError("unknown tool outcome")
        admitted = []
        for eid in g["edit_ids"]:
            e = edits[eid]
            if gid not in e["gap_ids"]: raise ValueError("edit belongs to a different gap")
            projected = project_edit(e, known)
            if projected: admitted.append(projected)
        if admitted and state in ("unfilled", "rejected"): raise ValueError("retained gap has admitted edit")
        candidates = []
        for r in rejected[gid]:
            proposals = r.get("edits") or [r]
            for proposal in proposals:
                before = proposal.get("baseline_interval")
                cm_raw = proposal.get("collapse_metrics") if isinstance(proposal.get("collapse_metrics"), dict) else (
                    r.get("collapse_metrics") if isinstance(r.get("collapse_metrics"), dict) else None
                )
                reason_vals = (
                    r.get("island_reason"),
                    r.get("detail"),
                    r.get("reason"),
                    proposal.get("reason") if isinstance(proposal, dict) else None,
                    cm_raw.get("reason") if cm_raw else None,
                )
                cand = dict(before=span(before, empty=True) if before is not None else None,
                            source=source(proposal.get("replacement")),
                            reason=next((v for v in reason_vals if v in REASONS), None),
                            gap_ids=[k for k in r.get("gap_ids", []) if k in known])
                c_res = proposal.get("residual_n_bp")
                if not (type(c_res) is int and c_res >= 0):
                    c_res = r.get("candidate_residual_n_bp")
                if type(c_res) is int and c_res >= 0:
                    cand["residual_n_bp"] = c_res
                c_method = proposal.get("method") or r.get("method")
                if isinstance(c_method, str) and c_method:
                    cand["method"] = label(c_method)
                c_ident = proposal.get("identity") if proposal.get("identity") is not None else r.get("identity")
                if isinstance(c_ident, (int, float)) and not isinstance(c_ident, bool):
                    cand["identity"] = round(float(c_ident), 6)
                c_sup = proposal.get("support") if proposal.get("support") is not None else r.get("support")
                if type(c_sup) is int and c_sup >= 0:
                    cand["support"] = c_sup
                collapse_summary = compact_collapse_metrics(cm_raw)
                if collapse_summary:
                    cand["collapse"] = collapse_summary
                candidates.append(cand)
        residual = g.get("candidate_residual_n_bp")
        if residual is not None and (type(residual) is not int or residual < 0): raise ValueError("invalid residual N count")
        entry = dict(state="retained" if state in ("unfilled", "rejected") else state,
                     edits=admitted, candidates=candidates, residual_n_bp=residual,
                     incomplete=g.get("reason") == "incomplete_gap_kept_original")
        if type(g.get("candidate_count")) is int and g["candidate_count"] >= 0:
            entry["candidate_count"] = g["candidate_count"]
        out[gid] = entry
    return out


def _sanitize_trigger(value):
    if not isinstance(value, str):
        return None
    cleaned = re.sub(r"[\x00-\x1f\x7f]+", " ", value).strip()
    cleaned = re.sub(r"\s+", " ", cleaned)
    return cleaned[:80] if cleaned else None


def _finite_float(value, digits=4, *, lo=None, hi=None):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    num = float(value)
    if not math.isfinite(num):
        return None
    if lo is not None and num < lo:
        return None
    if hi is not None and num > hi:
        return None
    return round(num, digits)


def _int_val(value, *, allow_zero=False, hi=None):
    if type(value) is not int:
        return None
    if value < 0 or (not allow_zero and value == 0):
        return None
    if hi is not None and value > hi:
        return None
    return value


def _first_present(getter, values):
    for raw in values:
        val = getter(raw)
        if val is not None:
            return val
    return None


def _pos_float(value, digits=4, *, hi=None):
    val = _finite_float(value, digits, lo=0.0, hi=hi)
    return val if (val is not None and val > 0) else None


def compact_collapse_metrics(cm):
    """Extract a bounded, JSON-safe summary from collapse_metrics (STR + macro-satellite)."""
    if not isinstance(cm, dict):
        return None
    if cm.get("reject") is False or cm.get("bypass"):
        return None
    fill = cm.get("fill") if isinstance(cm.get("fill"), dict) else {}
    macro = cm.get("macro") if isinstance(cm.get("macro"), dict) else {}
    out = {}

    fill_len = _first_present(
        lambda v: _int_val(v, allow_zero=True),
        (cm.get("fill_length_bp"), fill.get("length")),
    )
    if fill_len is not None:
        out["fill_length_bp"] = fill_len

    raw_triggers = cm.get("triggers")
    trigs = []
    if isinstance(raw_triggers, (list, tuple)):
        seen = set()
        for item in raw_triggers:
            t = _sanitize_trigger(item)
            if t and t not in seen:
                seen.add(t)
                trigs.append(t)
                if len(trigs) >= 16:
                    break
        if trigs:
            out["triggers"] = trigs

    dom_p = _first_present(_int_val, (fill.get("dominant_period"), cm.get("dominant_period")))
    if dom_p is not None:
        out["dominant_period"] = dom_p

    p_id = _first_present(
        lambda v: _finite_float(v, 4, lo=0.0, hi=1.0),
        (fill.get("median_period_identity"), fill.get("period_identity"), cm.get("period_identity")),
    )
    if p_id is not None:
        out["period_identity"] = p_id

    for key in ("distinct_15mer_ratio", "repetitive_window_fraction", "base_homogeneity", "top10_5mer_fraction"):
        val = _first_present(
            lambda v: _finite_float(v, 4, lo=0.0, hi=1.0),
            (fill.get(key), cm.get(key)),
        )
        if val is not None:
            out[key] = val

    # Optional macro-satellite fields (active only when macro_period > 0 and macro trigger active or absent)
    macro_p = _first_present(
        _int_val,
        (cm.get("macro_period"), macro.get("macro_period"), macro.get("period"), fill.get("macro_period")),
    )
    is_macro = bool(macro_p is not None and (not trigs or "macro_satellite_tandem_slippage" in trigs))
    if is_macro:
        out["macro_period"] = macro_p
        macro_copies = _first_present(
            lambda v: _pos_float(v, 2),
            (cm.get("macro_copies"), macro.get("macro_copies"), macro.get("copies"), fill.get("macro_copies")),
        )
        if macro_copies is not None:
            out["macro_copies"] = macro_copies

        macro_match = _first_present(
            lambda v: _pos_float(v, 4, hi=1.0),
            (
                cm.get("macro_match_fraction"),
                cm.get("macro_identity"),
                macro.get("macro_match_fraction"),
                macro.get("macro_identity"),
                macro.get("match_fraction"),
                macro.get("identity"),
                fill.get("macro_match_fraction"),
                fill.get("macro_identity"),
            ),
        )
        if macro_match is not None:
            out["macro_match_fraction"] = macro_match

    flank_15 = _first_present(
        lambda v: _pos_float(v, 4, hi=1.0),
        (
            cm.get("flank_shared_15mer_fraction"),
            macro.get("flank_shared_15mer_fraction"),
            fill.get("flank_shared_15mer_fraction"),
        ),
    )

    flank_15_vals = []
    for side in ("left_flank", "right_flank"):
        f = cm.get(side)
        if not isinstance(f, dict):
            continue
        f_out = {}
        for bkey in ("repetitive", "shares_motif"):
            if isinstance(f.get(bkey), bool):
                f_out[bkey] = f[bkey]
        fp = _int_val(f.get("dominant_period"))
        if fp is not None:
            f_out["dominant_period"] = fp
        s5 = _finite_float(f.get("shared_5mer_fraction"), 4, lo=0.0, hi=1.0)
        if s5 is not None:
            f_out["shared_5mer_fraction"] = s5
        s15 = _finite_float(f.get("shared_15mer_fraction"), 4, lo=0.0, hi=1.0)
        if s15 is not None:
            f_out["shared_15mer_fraction"] = s15
            if s15 > 0:
                flank_15_vals.append(s15)
        if f_out:
            out[side] = f_out

    if flank_15 is None and flank_15_vals:
        flank_15 = max(flank_15_vals)
    if flank_15 is not None and flank_15 > 0:
        out["flank_shared_15mer_fraction"] = flank_15

    for fkey in ("repetitive_flanks", "shared_motif_flanks"):
        fv = _int_val(cm.get(fkey), allow_zero=True, hi=2)
        if fv is not None:
            out[fkey] = fv

    return out or None


REASONS = {"suspect_tandem_repeat_collapse", "repeat_slippage_unresolved_length", "island_not_proven_trim_residual", "island_no_independent_consensus", "island_locus_not_unique",
           "incomplete_gap_kept_original", "unanchored_partial_closure", "native_change_not_bound_to_an_original_gap", "projected_gap_unchanged",
           "native_anchor_absent", "native_anchor_not_unique", "gap_and_flank_cannot_be_separated",
           "missing_native_candidate", "candidate_shorter_than_anchors", "native_anchors_do_not_reconstruct_baseline",
           "native_junction_exterior_does_not_reconstruct_baseline", "native_integration_slice_disagrees_with_full_candidate",
           "unproven_native_overlap", "overlap_crosses_another_gap", "candidate_has_no_filled_bases", "candidate_does_not_change_baseline",
           "conflicting_native_proposals", "candidate_outside_native_attempt_or_missing", "flank_replacement_exceeds_policy_limit"}
