"""Opening overview card: single-rail q0->Final stage switcher (P1), 4 genome quality charts (P2), and runtime bar."""
from __future__ import annotations

from datetime import datetime
import json
import math

try:
    from render_final_story import _select_version
    from render_path_story import resolve_entry_overview, zoom_button
    from render_refinement_report import bi, esc, fmt_bp_short
    from report_gap_story import NAMES, tool_order
except ModuleNotFoundError:
    from .render_final_story import _select_version
    from .render_path_story import resolve_entry_overview, zoom_button
    from .render_refinement_report import bi, esc, fmt_bp_short
    from .report_gap_story import NAMES, tool_order

_SHORT_TOOL = {
    "degap": "DEGAP",
    "lrgapcloser": "LR",
    "tgsgapcloser": "TGS",
    "quartet": "quarTeT",
}

from report_q0_tracks import GAP_KINDS as _GAP_KINDS


def _sv_final(sv):
    return (sv or {}).get("q3") or (sv or {}).get("q4") or {}


def _calc_n50(lengths):
    vals = sorted((int(x) for x in lengths if x and x > 0), reverse=True)
    if not vals:
        return 0
    half = sum(vals) / 2.0
    acc = 0
    for v in vals:
        acc += v
        if acc >= half:
            return v
    return vals[-1]


def _contig_continuity(stage_rows):
    """Compute gap-split Contig N50 and contiguous block count from stage_rows."""
    if not stage_rows:
        return None
    blocks = []
    for r in stage_rows.values():
        segs = r.get("segs") or []
        if not segs:
            continue
        cur = 0
        for a, b, code in segs:
            if code == 9:
                if cur > 0:
                    blocks.append(cur)
                    cur = 0
            else:
                cur += max(0, int(b) - int(a))
        if cur > 0:
            blocks.append(cur)
    if not blocks:
        return None
    return _calc_n50(blocks), len(blocks)


def _fmt_compact_bp(bp):
    if bp is None:
        return "—"
    v = abs(int(bp))
    sign = "-" if bp < 0 else ""
    if v >= 1_000_000_000:
        return f"{sign}{v / 1_000_000_000:.2f}G"
    if v >= 1_000_000:
        return f"{sign}{v / 1_000_000:.1f}M"
    if v >= 1_000:
        return f"{sign}{v / 1_000:.0f}k" if v >= 100_000 else f"{sign}{v / 1_000:.1f}k"
    return f"{sign}{v}bp"


def _fmt_dur(seconds):
    s = max(0.0, float(seconds or 0.0))
    if s >= 3600:
        h = int(s // 3600)
        m = int(round((s - h * 3600) / 60.0))
        if m == 60:
            h += 1
            m = 0
        return f"{h}h {m}m" if m else f"{h}h"
    if s >= 60:
        m = s / 60.0
        return f"{m:.0f}m" if m >= 100 else f"{m:.1f}m"
    return f"{s:.0f}s" if s >= 10 else f"{s:.1f}s"


def _suppressed_partials(tool_rec):
    if not tool_rec:
        return set()
    return {
        gid for gid, dec in (tool_rec.get("gap_decisions") or {}).items()
        if dec.get("state") == "partial"
    }


def _final_track_stats(v, tool_rec):
    """Return verified Final Path track metrics, merging legacy adjacent partial+gap spans."""
    tracks = (v or {}).get("tracks") or []
    suppressed = _suppressed_partials(tool_rec)
    total_gaps = 0
    total_gap_bp = 0
    total_bp = 0
    gap_free = 0
    lens = []
    source_bp = {}
    patch_bp = 0
    per_chr = {}
    for c in tracks:
        cname = c.get("chr")
        clen = int(c.get("length") or 0)
        lens.append(clen)
        total_bp += clen
        cgaps = 0
        prev_gap = False
        for p in c.get("parts") or []:
            a, b = int(p.get("start") or 0), int(p.get("end") or 0)
            span = max(0, b - a)
            edit = p.get("edit")
            is_partial = bool(edit and p.get("gaps") and any(g in suppressed for g in p["gaps"]))
            if p.get("kind") == "gap" or is_partial:
                if not prev_gap:
                    cgaps += 1
                prev_gap = True
                total_gap_bp += span
            elif edit:
                prev_gap = False
                patch_bp += span
            else:
                prev_gap = False
                src = p.get("source") or {}
                ds = src.get("dataset") or "assembly"
                source_bp[ds] = source_bp.get(ds, 0) + span
        total_gaps += cgaps
        if cgaps == 0:
            gap_free += 1
        if cname:
            per_chr[cname] = {"len": clen, "gaps": cgaps}
    return {
        "gaps": total_gaps,
        "gap_bp": total_gap_bp,
        "total_bp": total_bp,
        "n50_bp": _calc_n50(lens),
        "gap_free_chrs": gap_free,
        "chr_count": len(tracks),
        "source_bp": source_bp,
        "patch_bp": patch_bp,
        "per_chr": per_chr,
    }


_TEL_EXTENDED_STATES = ("extended", "accepted", "added", "recovered")
_TEL_PRESENT_STATES = ("already_present",) + _TEL_EXTENDED_STATES


def _summarize_tel_per_chr(per_chr, chr_order):
    if not per_chr:
        return {"available": False, "present": 0, "extended": 0, "missing": 0, "total": 0, "both": 0, "chr_total": 0, "per_chr": {}}
    names = [c for c in chr_order if c in per_chr] or list(per_chr.keys())
    present = extended = missing = both = 0
    for cname in names:
        s5, s3 = per_chr.get(cname, (None, None))
        ok = 0
        for st in (s5, s3):
            if st == "already_present":
                present += 1
                ok += 1
            elif st in _TEL_EXTENDED_STATES:
                extended += 1
                ok += 1
            else:
                missing += 1
        if ok == 2:
            both += 1
    total = present + extended + missing
    return {
        "available": total > 0,
        "present": present,
        "extended": extended,
        "missing": missing,
        "total": total,
        "both": both,
        "chr_total": len(names),
        "per_chr": per_chr,
    }


def _telomere_summary(lgz, chr_order):
    tscene = lgz.get("terminal_scene")
    chrs = lgz.get("chromosomes") or []
    per_chr = {}
    if isinstance(tscene, list) and tscene:
        for row in tscene:
            cname = row.get("chr")
            ends = row.get("ends") or {}
            s5 = (ends.get("5prime") or {}).get("state")
            s3 = (ends.get("3prime") or {}).get("state")
            if cname:
                per_chr[cname] = (s5, s3)
    elif chrs:
        for row in chrs:
            cname = row.get("chromosome")
            tels = row.get("telomeres") or {}
            if cname and tels:
                per_chr[cname] = (tels.get("5prime"), tels.get("3prime"))
    return _summarize_tel_per_chr(per_chr, chr_order)


def _centromere_map(lgz):
    out = {}
    for row in lgz.get("chromosomes") or []:
        cname = row.get("chromosome")
        marks = row.get("centromere_markers") or []
        if cname and marks:
            out[cname] = [
                (int(m.get("q4_start") or 0), int(m.get("q4_end") or 0))
                for m in marks
                if isinstance(m, dict) and (m.get("q4_end") or 0) > (m.get("q4_start") or 0)
            ]
    return out


def entry_mode_badge_html(eo):
    mode = eo["entry_mode"]
    if mode == "B":
        lbl = bi("Mode B · 自备骨架 + 供体 LGZ 修补", "Mode B · User Backbone + Donor LGZ")
        cls = "ov-mode-pill is-mode-b"
    elif mode == "C":
        lbl = bi("Mode C · 自备骨架直通读长精修", "Mode C · Direct Backbone Refinement (No LGZ)")
        cls = "ov-mode-pill is-mode-c"
    else:
        lbl = bi("Mode A · 参考引导多源构建", "Mode A · Reference-Guided De Novo")
        cls = "ov-mode-pill is-mode-a"
    return f'<span class="{cls}" data-entry-mode="{esc(mode)}">{lbl}</span>'


_TEL_ORDER = ("degap", "teloclip", "telocomp")
_TEL_DISPLAY = {
    "degap": "DEGAP",
    "teloclip": "Teloclip",
    "telocomp": "TeloComp",
}


def _telomere_refinement_info(vm, tel_info, chr_order):
    """Extract post-LGZ / post-gap telomere refinement execution status and results from vm."""
    tel_summary = vm.get("telomere_summary")
    if not isinstance(tel_summary, dict):
        alt = vm.get("telomere")
        tel_summary = alt if isinstance(alt, dict) else None
    tel_batch = vm.get("telomere_batch")

    if tel_summary is None:
        if tel_batch:
            base_per_chr = dict((tel_info or {}).get("per_chr") or {})
            return {
                "ran": True,
                "skipped": False,
                "winning_tool": None,
                "winning_tool_name": None,
                "new_positive": 0,
                "before_per_chr": base_per_chr,
                "per_chr": dict(base_per_chr),
                "has_batch": True,
            }
        return {
            "ran": False,
            "skipped": False,
            "winning_tool": None,
            "winning_tool_name": None,
            "new_positive": 0,
            "before_per_chr": {},
            "per_chr": {},
            "has_batch": False,
        }

    census = tel_summary.get("census") if isinstance(tel_summary.get("census"), dict) else {}
    skip_reason = census.get("skip")
    tools_map = tel_summary.get("tools") if isinstance(tel_summary.get("tools"), dict) else {}
    skip_statuses = {"skipped", "not_requested", "all_ends_already_positive", "no_consensus_motif"}
    top_status = str(tel_summary.get("status") or "").strip().lower()
    top_skipped = bool(top_status) and (top_status in skip_statuses or top_status.startswith("skipped"))
    tool_statuses = [
        str((rec or {}).get("status") or "").strip().lower()
        for rec in tools_map.values()
        if isinstance(rec, dict)
    ]
    all_skipped = bool(tool_statuses) and all(
        (st in skip_statuses or st.startswith("skipped"))
        for st in tool_statuses
    )
    if skip_reason or top_skipped or all_skipped:
        return {
            "ran": False,
            "skipped": True,
            "winning_tool": None,
            "winning_tool_name": None,
            "new_positive": 0,
            "before_per_chr": {},
            "per_chr": {},
            "has_batch": bool(tel_batch),
        }

    ends_rows = tel_summary.get("ends") if isinstance(tel_summary.get("ends"), list) else []
    ran = bool(tools_map or ends_rows or tel_batch)
    if not ran:
        return {
            "ran": False,
            "skipped": False,
            "winning_tool": None,
            "winning_tool_name": None,
            "new_positive": 0,
            "before_per_chr": {},
            "per_chr": {},
            "has_batch": False,
        }

    def _t_rank(tk):
        k = str(tk or "").lower()
        return _TEL_ORDER.index(k) if k in _TEL_ORDER else len(_TEL_ORDER)

    server_default = tel_summary.get("server_default_by_end") if isinstance(tel_summary.get("server_default_by_end"), dict) else {}
    accepted_by_end = tel_summary.get("accepted_by_end") if isinstance(tel_summary.get("accepted_by_end"), dict) else {}

    winning_tool = None
    new_positive = 0
    if server_default:
        counts_by_tool = {}
        for _, tk in server_default.items():
            if tk:
                k = str(tk).lower()
                counts_by_tool[k] = counts_by_tool.get(k, 0) + 1
        if counts_by_tool:
            new_positive = sum(counts_by_tool.values())
            winning_tool = min(counts_by_tool.keys(), key=lambda k: (-counts_by_tool[k], _t_rank(k), k))
    if new_positive == 0 and tools_map:
        scored = []
        for tk, rec in tools_map.items():
            if not isinstance(rec, dict):
                continue
            st = str(rec.get("status") or "").lower()
            if st in ("failed", "interrupted", "invalidated"):
                continue
            np_val = rec.get("new_positive")
            if isinstance(np_val, int) and np_val > 0:
                scored.append((np_val, str(tk).lower()))
        if scored:
            scored.sort(key=lambda r: (-r[0], _t_rank(r[1]), r[1]))
            new_positive, winning_tool = scored[0]
    if new_positive == 0 and accepted_by_end:
        counts_by_tool = {}
        for _, tlist in accepted_by_end.items():
            if isinstance(tlist, list) and tlist:
                best = min((str(x).lower() for x in tlist if x), key=lambda k: (_t_rank(k), k), default=None)
                if best:
                    counts_by_tool[best] = counts_by_tool.get(best, 0) + 1
        if counts_by_tool:
            new_positive = sum(counts_by_tool.values())
            winning_tool = min(counts_by_tool.keys(), key=lambda k: (-counts_by_tool[k], _t_rank(k), k))
    if new_positive == 0 and ends_rows:
        acc_by_tool = {}
        for r in ends_rows:
            if isinstance(r, dict) and r.get("decision") == "accepted" and r.get("chrom") and r.get("side"):
                k = str(r.get("tool") or "").lower()
                acc_by_tool.setdefault(k, set()).add(f"{r['chrom']}.{r['side']}")
        if acc_by_tool:
            winning_tool = min(acc_by_tool.keys(), key=lambda k: (-len(acc_by_tool[k]), _t_rank(k), k))
            new_positive = len(acc_by_tool[winning_tool])

    # Build pre-telomere-refinement baseline map (LGZ Step 3 merged with census["before"])
    before_per_chr = {c: list(pair) for c, pair in ((tel_info or {}).get("per_chr") or {}).items()}
    before_map = census.get("before") if isinstance(census.get("before"), dict) else {}
    for ek, b_rec in before_map.items():
        if "." not in ek or not isinstance(b_rec, dict):
            continue
        cname, side = ek.rsplit(".", 1)
        pair = before_per_chr.setdefault(cname, [None, None])
        idx = 0 if side == "L" else (1 if side == "R" else None)
        if idx is None:
            continue
        cur = pair[idx]
        if cur is None:
            pair[idx] = "already_present" if b_rec.get("present") else "missing"
        elif b_rec.get("present") and cur not in _TEL_PRESENT_STATES:
            pair[idx] = "already_present"
    for r in ends_rows:
        if not isinstance(r, dict) or not r.get("chrom") or not r.get("side"):
            continue
        cname, side = r["chrom"], r["side"]
        pair = before_per_chr.setdefault(cname, [None, None])
        idx = 0 if side == "L" else (1 if side == "R" else None)
        if idx is not None and pair[idx] is None and r.get("parent_present") is not None:
            pair[idx] = "already_present" if r.get("parent_present") else "missing"

    extended_ends = set()
    for ek, tk in server_default.items():
        if tk:
            extended_ends.add(ek)
    if not extended_ends and accepted_by_end:
        for ek, tlist in accepted_by_end.items():
            if tlist:
                extended_ends.add(ek)
    if not extended_ends and ends_rows:
        for r in ends_rows:
            if isinstance(r, dict) and r.get("decision") == "accepted" and r.get("chrom") and r.get("side"):
                if not winning_tool or str(r.get("tool") or "").lower() == winning_tool:
                    extended_ends.add(f"{r['chrom']}.{r['side']}")
    for record in tools_map.values():
        for edit in record.get("public_fallbacks", []):
            if "terminal" in edit:
                extended_ends.add(edit["chr"] + (".L" if edit["terminal"] == "5prime" else ".R"))
    for ek in extended_ends:
        if "." not in ek:
            continue
        cname, side = ek.rsplit(".", 1)
        bpair = before_per_chr.setdefault(cname, [None, None])
        idx = 0 if side == "L" else (1 if side == "R" else None)
        if idx is not None and bpair[idx] is None:
            bpair[idx] = "missing"

    per_chr = {c: list(pair) for c, pair in before_per_chr.items()}
    for ek in extended_ends:
        if "." not in ek:
            continue
        cname, side = ek.rsplit(".", 1)
        pair = per_chr.setdefault(cname, [None, None])
        idx = 0 if side == "L" else (1 if side == "R" else None)
        if idx is not None:
            pair[idx] = "extended"

    return {
        "ran": True,
        "skipped": False,
        "winning_tool": winning_tool,
        "winning_tool_name": _TEL_DISPLAY.get(winning_tool, winning_tool) if winning_tool else None,
        "new_positive": new_positive,
        "before_per_chr": {c: (p[0], p[1]) for c, p in before_per_chr.items()},
        "per_chr": {c: (p[0], p[1]) for c, p in per_chr.items()},
        "has_batch": bool(tel_batch),
    }


def telomere_refinement_ran(vm):
    """Return True iff post-LGZ / post-gap telomere refinement actually ran (not skipped)."""
    return bool(_telomere_refinement_info(vm or {}, None, []).get("ran"))


def _entry_topology_banner(vm, eo, auto, tel_ref=None):
    mode = eo["entry_mode"]
    pills = [entry_mode_badge_html(eo)]
    if eo["is_user_backbone"]:
        rmode = eo["reference_mode"]
        if rmode == "external":
            clbl = eo["comparison_label"] or "external"
            pills.append(
                f'<span class="ov-cmp-pill is-external" data-comparison-mode="external">'
                + bi(f"外部参考对照：{clbl}", f"External comparison: {clbl}")
                + "</span>"
            )
        else:
            pills.append(
                '<span class="ov-cmp-pill is-self" data-comparison-mode="self_backbone">'
                + bi("自身骨架坐标对照（非外部独立验证）", "Self-backbone coordinate comparison")
                + "</span>"
            )

    tel_ran = bool((tel_ref or {}).get("ran")) if tel_ref is not None else bool(vm.get("telomere_batch"))
    has_tel_sec = bool((tel_ref or {}).get("has_batch")) if tel_ref is not None else bool(vm.get("telomere_batch"))

    def _node(scls, zh, en, href=None):
        inner = bi(zh, en)
        if href:
            return f'<a class="ov-topo-node {scls}" href="{esc(href)}">{inner}</a>'
        return f'<span class="ov-topo-node {scls}">{inner}</span>'

    def _lgz_group(skipped=False):
        if skipped:
            return f'<span class="ov-topo-node is-skip" data-topo-group="lgz-skipped">{bi("LGZ 整合 (按 Mode C 跳过)", "LGZ Integration (skipped in Mode C)")}</span>'
        sub_defs = (
            ("#first-repair", "Step 1 局部补洞", "Step 1 Local Gap Filling"),
            ("#structural-repair", "Step 2 结构修补", "Step 2 Structural Repair"),
            ("#terminal-process", "Step 3 端粒补齐", "Step 3 Telomere Recovery"),
        )
        subs_html = []
        for s_idx, (shref, szh, sen) in enumerate(sub_defs):
            if s_idx > 0:
                subs_html.append('<span class="ov-topo-sub-arr" aria-hidden="true">→</span>')
            subs_html.append(f'<a class="ov-topo-sub" href="{shref}">{bi(szh, sen)}</a>')
        return (
            '<div class="ov-topo-group is-done" data-topo-group="lgz">'
            f'<span class="ov-topo-group-head">{bi("LGZ 整合", "LGZ Integration")}</span>'
            f'<span class="ov-topo-subs">{"".join(subs_html)}</span>'
            "</div>"
        )

    flow_items = [_node("is-done", "输入", "Input", "#inputs")]
    if mode == "C":
        flow_items.append(_node("is-done", "自备骨架", "User Backbone", "#backbone-baseline"))
        flow_items.append(_lgz_group(skipped=True))
    elif mode == "B":
        flow_items.append(_node("is-done", "自备骨架", "User Backbone", "#alignment-q0"))
        flow_items.append(_lgz_group(skipped=False))
    else:
        flow_items.append(_node("is-done", "挂载骨架", "Backbone", "#alignment-q0"))
        flow_items.append(_lgz_group(skipped=False))

    if auto:
        flow_items.append(_node("is-done", "补洞精修", "Gap Refine", "#auto-refinement"))
    if tel_ran:
        flow_items.append(
            _node(
                "is-done",
                "端粒精修",
                "Telomere Refine",
                "#telomere-refinement" if has_tel_sec else "#final-path",
            )
        )
    flow_items.append(_node("is-final", "最终路径", "Final Path", "#final-path"))

    topo_nodes = []
    for idx, item_html in enumerate(flow_items):
        if idx > 0:
            topo_nodes.append('<span class="ov-topo-arr" aria-hidden="true">→</span>')
        topo_nodes.append(item_html)

    return (
        f'<div class="ov-topo-banner" data-overview-topology="{esc(mode)}">'
        f'<div class="ov-topo-pills">{"".join(pills)}</div>'
        f'<nav class="ov-topo-strip" aria-label="Pipeline topology">{"".join(topo_nodes)}</nav>'
        "</div>"
    )


def _build_stage_tracks(vm, chr_order, colors, winning_v, winning_tool_rec, tel_info, auto, eo=None, tel_ref=None):
    lgz = vm["lgz_summary"]
    sv = lgz.get("sequence_versions") or {}
    vt = lgz.get("version_tracks") or {}
    sp = lgz.get("stage_paths") or {}
    q0_scene = lgz.get("q0_scene") if isinstance(lgz.get("q0_scene"), list) else []
    q0_map = {r.get("chr"): r for r in q0_scene if isinstance(r, dict) and r.get("chr")}
    chr_map = {r.get("chromosome"): r for r in (lgz.get("chromosomes") or []) if isinstance(r, dict) and r.get("chromosome")}
    suppressed = _suppressed_partials(winning_tool_rec)
    final_map = {c["chr"]: c for c in ((winning_v or {}).get("tracks") or [])}

    def _from_vt(stage_key):
        block = vt.get(stage_key) if isinstance(vt, dict) else None
        cmap = (block or {}).get("chromosomes") if isinstance(block, dict) else None
        if not cmap:
            return None
        rows = {}
        for cname in chr_order:
            c = cmap.get(cname)
            if not c:
                continue
            segs = []
            gaps = 0
            for s in c.get("segments") or []:
                a, b = int(s.get("start") or 0), int(s.get("end") or 0)
                if b <= a:
                    continue
                k = s.get("kind") or ""
                if k in _GAP_KINDS:
                    code = 9
                    gaps += 1
                elif s.get("patch"):
                    code = 8
                else:
                    code = colors.get(s.get("source"), 0)
                segs.append([a, b, code])
            rows[cname] = {
                "len": int(c.get("length_bp") or 0),
                "gaps": int(c.get("gap_count") if c.get("gap_count") is not None else gaps),
                "segs": segs,
            }
        return rows if rows else None

    def _from_stage_paths(stage_key):
        block = sp.get(stage_key) if isinstance(sp, dict) else None
        tracks = (block or {}).get("tracks") if isinstance(block, dict) else None
        if not tracks:
            return None
        tmap = {t.get("chr"): t for t in tracks if isinstance(t, dict) and t.get("chr")}
        rows = {}
        for cname in chr_order:
            c = tmap.get(cname)
            if not c:
                continue
            segs = []
            gaps = 0
            for p in c.get("parts") or []:
                a, b = int(p.get("start") or 0), int(p.get("end") or 0)
                if b <= a:
                    continue
                k = p.get("kind") or ""
                if k in _GAP_KINDS:
                    code = 9
                    gaps += 1
                elif k in ("patch", "refined", "repair"):
                    code = 8
                else:
                    code = colors.get(p.get("dataset"), 0)
                segs.append([a, b, code])
            rows[cname] = {"len": int(c.get("length_bp") or 0), "gaps": gaps, "segs": segs}
        return rows if rows else None

    def _from_q0_scene():
        if not q0_map:
            return None
        rows = {}
        for cname in chr_order:
            c = q0_map.get(cname)
            if not c:
                continue
            segs = []
            gaps = 0
            for s in c.get("parts") or c.get("q0_segments") or c.get("segments") or []:
                a = int(s.get("start") if s.get("start") is not None else (s.get("q0_start") or 0))
                b = int(s.get("end") if s.get("end") is not None else (s.get("q0_end") or 0))
                if b <= a:
                    continue
                k = s.get("kind") or ""
                if k in _GAP_KINDS:
                    code = 9
                    gaps += 1
                else:
                    code = colors.get(s.get("dataset") or s.get("source"), 0)
                segs.append([a, b, code])
            rows[cname] = {"len": int(c.get("q0_length_bp") or c.get("length_bp") or 0), "gaps": gaps, "segs": segs}
        return rows if rows else None

    def _from_chromosomes():
        if not chr_map:
            return None
        rows = {}
        for cname in chr_order:
            c = chr_map.get(cname)
            if not c:
                continue
            segs = []
            gaps = 0
            for s in c.get("segments") or []:
                a, b = int(s.get("start") or 0), int(s.get("end") or 0)
                if b <= a:
                    continue
                k = s.get("kind") or ""
                if k in _GAP_KINDS:
                    code = 9
                    gaps += 1
                elif s.get("patch"):
                    code = 8
                else:
                    code = colors.get(s.get("source"), 0)
                segs.append([a, b, code])
            rows[cname] = {
                "len": int(c.get("length_bp") or 0),
                "gaps": int(c.get("remaining_gap_count") if c.get("remaining_gap_count") is not None else gaps),
                "segs": segs,
            }
        return rows if rows else None

    def _from_final():
        if not final_map:
            return None
        rows = {}
        for cname in chr_order:
            c = final_map.get(cname)
            if not c:
                continue
            segs = []
            gaps = 0
            for p in c.get("parts") or []:
                a, b = int(p.get("start") or 0), int(p.get("end") or 0)
                if b <= a:
                    continue
                edit = p.get("edit")
                is_partial = bool(edit and p.get("gaps") and any(g in suppressed for g in p["gaps"]))
                if p.get("kind") == "gap" or is_partial:
                    if segs and segs[-1][2] == 9 and segs[-1][1] == a:
                        segs[-1][1] = b
                        continue
                    code = 9
                    gaps += 1
                elif edit:
                    code = 8
                else:
                    src = p.get("source") or {}
                    code = colors.get(src.get("dataset"), 0)
                segs.append([a, b, code])
            rows[cname] = {"len": int(c.get("length") or 0), "gaps": gaps, "segs": segs}
        return rows if rows else None

    q0_rows = _from_q0_scene() or _from_vt("q0")
    q1_rows = _from_stage_paths("q1") or _from_vt("q1")
    q2_rows = _from_stage_paths("q2") or _from_vt("q2")
    q3_rows = _from_stage_paths("q3") or _from_vt("q3") or _from_vt("q4") or _from_chromosomes()
    final_rows = _from_final()
    if not auto and final_rows and (not q3_rows or winning_v.get("fallback_edits")):
        q3_rows = final_rows

    def _delta_pill(cur_g, prev_g):
        if cur_g is None:
            return ("—", "—")
        if prev_g is None:
            return (f"{cur_g} Gap", f"{cur_g} gaps")
        diff = cur_g - prev_g
        if diff < 0:
            return (f"{diff} Gap · 剩 {cur_g}", f"{diff} · {cur_g} left")
        if diff == 0:
            return (f"未变 · {cur_g} Gap", f"same · {cur_g}")
        return (f"+{diff} Gap · 剩 {cur_g}", f"+{diff} · {cur_g} left")

    q0_g = (sv.get("q0") or {}).get("gap_count")
    q1_g = (sv.get("q1") or {}).get("gap_count")
    q2_g = (sv.get("q2") or {}).get("gap_count")
    q3_g = _sv_final(sv).get("gap_count")
    if q0_g is None and q0_rows:
        q0_g = sum(int(r.get("gaps") or 0) for r in q0_rows.values())
    if q3_rows and (q3_g is None or (not auto and (winning_v or {}).get("fallback_edits"))):
        q3_g = sum(int(r.get("gaps") or 0) for r in q3_rows.values())

    tel_ran = bool((tel_ref or {}).get("ran"))
    has_gap_refine = bool(auto)
    has_any_refine = has_gap_refine or tel_ran

    q0_sub_zh, q0_sub_en = _delta_pill(q0_g, None)

    # Cumulative Backbone -> LGZ Steps 1-3 summary subtitle & tooltip
    lgz_gap_zh, lgz_gap_en = _delta_pill(q3_g, q0_g)
    if tel_info["available"] and tel_info["extended"] > 0:
        ext_t = tel_info["extended"]
        if q3_g is not None:
            q3_sub_zh = f"{lgz_gap_zh} · +{ext_t} 端粒"
            q3_sub_en = f"{lgz_gap_en} · +{ext_t} tel"
        else:
            ok_t = tel_info["present"] + ext_t
            q3_sub_zh = f"+{ext_t} 端粒 · {ok_t}/{tel_info['total']}"
            q3_sub_en = f"+{ext_t} tel · {ok_t}/{tel_info['total']}"
    elif q3_g is not None:
        q3_sub_zh, q3_sub_en = lgz_gap_zh, lgz_gap_en
    elif tel_info["available"]:
        ok_t = tel_info["present"] + tel_info["extended"]
        q3_sub_zh = f"{ok_t}/{tel_info['total']} 端粒"
        q3_sub_en = f"{ok_t}/{tel_info['total']} tel"
    else:
        q3_sub_zh, q3_sub_en = ("—", "—")

    step_chain_bits = []
    for lbl_s, g_s in (("Backbone", q0_g), ("Step 1", q1_g), ("Step 2", q2_g), ("Step 3", q3_g)):
        if g_s is not None:
            step_chain_bits.append(f"{lbl_s}: {g_s}")
    lgz_tip_zh = (
        f"LGZ Steps 1–3 整合（{' → '.join(step_chain_bits)} Gap）"
        if step_chain_bits
        else "LGZ Steps 1–3 整合（局部补洞 → 结构修补 → 端粒补齐）"
    )
    lgz_tip_en = (
        f"LGZ Steps 1–3 Integration ({' → '.join(step_chain_bits)} gaps)"
        if step_chain_bits
        else "LGZ Steps 1–3 Integration (Local Gap Filling → Structural Repair → Telomere Recovery)"
    )

    mode = (eo or {}).get("entry_mode") or "A"
    base_rows = q0_rows or q3_rows
    base_g = q0_g if q0_g is not None else q3_g

    if mode == "C":
        base_sub_zh, base_sub_en = _delta_pill(base_g, None)
        if not has_any_refine and tel_info["available"]:
            ok_t = tel_info["present"] + tel_info["extended"]
            tot_t = tel_info["total"]
            base_sub_zh = f"{ok_t}/{tot_t} 端粒"
            base_sub_en = f"{ok_t}/{tot_t} tel"
        stages = [
            {
                "key": "q0",
                "tag": "Backbone",
                "tag_zh": "自备骨架",
                "tag_en": "Backbone",
                "zh": "自备骨架输入" if has_any_refine else "自备骨架输入（最终）",
                "en": "User Backbone Input" if has_any_refine else "User Backbone Input (Final)",
                "sub_zh": base_sub_zh,
                "sub_en": base_sub_en,
                "tip_zh": "自备骨架输入（Mode C 直通基线）",
                "tip_en": "User Backbone Input (Mode C Direct Baseline)",
                "href": "#backbone-baseline" if has_any_refine else "#final-path",
                "jump_zh": "02 自备骨架直通基线" if has_any_refine else "03 最终路径",
                "jump_en": "02 Direct Backbone Baseline" if has_any_refine else "03 Final Path",
                "show_tel": not has_any_refine,
                "is_final": not has_any_refine,
                "rows": base_rows,
            }
        ]
    elif mode == "B":
        is_lgz_final = not has_any_refine
        stages = [
            {
                "key": "q0",
                "tag": "Backbone",
                "tag_zh": "自备骨架",
                "tag_en": "Backbone",
                "zh": "自备骨架",
                "en": "User Backbone",
                "sub_zh": q0_sub_zh,
                "sub_en": q0_sub_en,
                "tip_zh": "自备骨架基线",
                "tip_en": "User Backbone Baseline",
                "href": "#alignment-q0",
                "jump_zh": "03 自备骨架基线",
                "jump_en": "03 User Backbone Baseline",
                "show_tel": False,
                "is_final": False,
                "rows": q0_rows,
            },
            {
                "key": "q3",
                "tag": "LGZ",
                "tag_zh": "LGZ 整合",
                "tag_en": "LGZ",
                "zh": "LGZ 整合（最终）" if is_lgz_final else "LGZ 整合",
                "en": "LGZ Integration (Final)" if is_lgz_final else "LGZ Integration",
                "sub_zh": q3_sub_zh,
                "sub_en": q3_sub_en,
                "tip_zh": lgz_tip_zh,
                "tip_en": lgz_tip_en,
                "href": "#final-path" if is_lgz_final else "#terminal-process",
                "jump_zh": "08 最终路径" if is_lgz_final else "06 LGZ Step 3 · 端粒补齐",
                "jump_en": "08 Final Path" if is_lgz_final else "06 LGZ Step 3 · Telomere Recovery",
                "show_tel": True,
                "is_final": is_lgz_final,
                "rows": q3_rows,
            },
        ]
    else:
        is_lgz_final = not has_any_refine
        stages = [
            {
                "key": "q0",
                "tag": "Backbone",
                "tag_zh": "挂载骨架",
                "tag_en": "Backbone",
                "zh": "染色体挂载骨架",
                "en": "Chromosome Backbone",
                "sub_zh": q0_sub_zh,
                "sub_en": q0_sub_en,
                "tip_zh": "染色体挂载骨架（多源初始组装）",
                "tip_en": "Chromosome Backbone (initial multi-source mounting)",
                "href": "#alignment-q0",
                "jump_zh": "03 染色体挂载骨架",
                "jump_en": "03 Chromosome Backbone",
                "show_tel": False,
                "is_final": False,
                "rows": q0_rows,
            },
            {
                "key": "q3",
                "tag": "LGZ",
                "tag_zh": "LGZ 整合",
                "tag_en": "LGZ",
                "zh": "LGZ 整合（最终）" if is_lgz_final else "LGZ 整合",
                "en": "LGZ Integration (Final)" if is_lgz_final else "LGZ Integration",
                "sub_zh": q3_sub_zh,
                "sub_en": q3_sub_en,
                "tip_zh": lgz_tip_zh,
                "tip_en": lgz_tip_en,
                "href": "#final-path" if is_lgz_final else "#terminal-process",
                "jump_zh": "07 最终路径" if is_lgz_final else "06 LGZ Step 3 · 端粒补齐",
                "jump_en": "07 Final Path" if is_lgz_final else "06 LGZ Step 3 · Telomere Recovery",
                "show_tel": True,
                "is_final": is_lgz_final,
                "rows": q3_rows,
            },
        ]

    prev_g_ref = base_g if mode == "C" else q3_g
    gap_after_refine = prev_g_ref
    gap_rows = final_rows or q3_rows or base_rows

    if has_gap_refine:
        is_gap_final = not tel_ran
        fstats = _final_track_stats(winning_v, winning_tool_rec) if (winning_v and winning_v.get("tracks")) else None
        fg = fstats["gaps"] if fstats is not None else prev_g_ref
        gap_after_refine = fg
        win_tool = winning_v.get("tool") if isinstance(winning_v, dict) else None
        closed_n = 0
        if win_tool and win_tool != "lgz":
            decs = (winning_tool_rec or {}).get("gap_decisions") or {}
            cnts = (winning_tool_rec or {}).get("counts") or {}
            if decs:
                closed_n = sum(1 for d in decs.values() if d.get("state") == "closed")
            elif cnts:
                closed_n = int(cnts.get("closed") or 0)
            else:
                closed_n = int((winning_v or {}).get("edits") or 0)
            if prev_g_ref is not None and fg is not None and fg < prev_g_ref:
                closed_n = max(closed_n, prev_g_ref - fg)

        if win_tool and win_tool != "lgz" and closed_n > 0:
            tname = NAMES.get(win_tool, win_tool)
            g_zh = f"补洞精修 · {tname}"
            g_en = f"Gap Refine · {tname}"
            if prev_g_ref is not None and fg is not None:
                diff = fg - prev_g_ref
                if diff < 0:
                    fsub_zh = f"{diff} Gap · 剩 {fg}"
                    fsub_en = f"{diff} · {fg} left"
                else:
                    fsub_zh = f"闭合 {closed_n} · 剩 {fg} Gap"
                    fsub_en = f"{closed_n} closed · {fg} left"
            else:
                fsub_zh = f"闭合 {closed_n} Gap"
                fsub_en = f"{closed_n} closed"
        else:
            g_zh = "补洞精修（最终）" if is_gap_final else "补洞精修"
            g_en = "Gap Refine (Final)" if is_gap_final else "Gap Refine"
            if mode == "C":
                fsub_zh = "已执行 · 维持骨架基线"
                fsub_en = "Executed · backbone retained"
            else:
                fsub_zh = "已执行 · 维持 LGZ 基线"
                fsub_en = "Executed · LGZ retained"

        if is_gap_final:
            gap_href = "#final-path"
            gap_jump_zh = "08 最终路径"
            gap_jump_en = "08 Final Path"
        else:
            gap_href = "#auto-refinement"
            gap_jump_zh = "07a 补洞精修" if mode == "A" else "07 补洞精修"
            gap_jump_en = "07a Gap Refinement" if mode == "A" else "07 Gap Refinement"

        stages.append({
            "key": "final" if is_gap_final else "gap_refine",
            "tag": "Gap Refine",
            "tag_zh": "补洞精修",
            "tag_en": "Gap Refine",
            "zh": g_zh,
            "en": g_en,
            "sub_zh": fsub_zh,
            "sub_en": fsub_en,
            "tip_zh": g_zh + ("（最终）" if is_gap_final and "最终" not in g_zh else ""),
            "tip_en": g_en + (" (Final)" if is_gap_final and "(Final)" not in g_en else ""),
            "href": gap_href,
            "jump_zh": gap_jump_zh,
            "jump_en": gap_jump_en,
            "show_tel": True,
            "is_final": is_gap_final,
            "rows": gap_rows,
        })

    if tel_ran:
        tel_new = int((tel_ref or {}).get("new_positive") or 0)
        tel_tname = (tel_ref or {}).get("winning_tool_name")
        if tel_new > 0 and tel_tname:
            t_zh = f"端粒精修 · {tel_tname}"
            t_en = f"Telomere Refine · {tel_tname}"
            tel_word = "telomere" if tel_new == 1 else "telomeres"
            if gap_after_refine is not None:
                gap_word = "gap" if gap_after_refine == 1 else "gaps"
                tsub_zh = f"+{tel_new} 端粒 · 剩 {gap_after_refine} Gap"
                tsub_en = f"+{tel_new} {tel_word} · {gap_after_refine} {gap_word} left"
            else:
                tsub_zh = f"+{tel_new} 端粒"
                tsub_en = f"+{tel_new} {tel_word}"
        elif tel_new > 0:
            t_zh = "端粒精修（最终）"
            t_en = "Telomere Refine (Final)"
            tel_word = "telomere" if tel_new == 1 else "telomeres"
            if gap_after_refine is not None:
                gap_word = "gap" if gap_after_refine == 1 else "gaps"
                tsub_zh = f"+{tel_new} 端粒 · 剩 {gap_after_refine} Gap"
                tsub_en = f"+{tel_new} {tel_word} · {gap_after_refine} {gap_word} left"
            else:
                tsub_zh = f"+{tel_new} 端粒"
                tsub_en = f"+{tel_new} {tel_word}"
        else:
            t_zh = "端粒精修（最终）"
            t_en = "Telomere Refine (Final)"
            tsub_zh = "已执行 · 维持基线"
            tsub_en = "Executed · baseline retained"

        has_tel_sec = bool((tel_ref or {}).get("has_batch"))
        stages.append({
            "key": "final",
            "tag": "Tel Refine",
            "tag_zh": "端粒精修",
            "tag_en": "Tel Refine",
            "zh": t_zh,
            "en": t_en,
            "sub_zh": tsub_zh,
            "sub_en": tsub_en,
            "tip_zh": t_zh + ("（最终）" if "最终" not in t_zh else ""),
            "tip_en": t_en + (" (Final)" if "(Final)" not in t_en else ""),
            "href": "#telomere-refinement" if has_tel_sec else "#final-path",
            "jump_zh": "07b 端粒精修" if has_tel_sec else "08 最终路径",
            "jump_en": "07b Telomere Refinement" if has_tel_sec else "08 Final Path",
            "show_tel": True,
            "is_final": True,
            "rows": gap_rows,
            "tel_per_chr": (tel_ref or {}).get("per_chr") or tel_info["per_chr"],
        })

    default_key = stages[-1]["key"]
    for st in reversed(stages):
        if st["rows"]:
            default_key = st["key"]
            break
    return stages, default_key


def _render_rail_html(segs, domain, tel_pair=None, show_tel=False, cen_marks=None):
    parts = []
    for a, b, code in segs:
        left = 100.0 * a / domain
        width = 100.0 * (b - a) / domain
        if code == 9:
            parts.append(f'<span class="ov-seg is-gap" style="left:{left:.6g}%;width:{width:.6g}%"></span>')
        elif code == 8:
            parts.append(f'<span class="ov-seg is-patch" style="left:{left:.6g}%;width:{width:.6g}%"></span>')
        else:
            parts.append(f'<span class="ov-seg is-src" style="left:{left:.6g}%;width:{width:.6g}%;background:var(--ds-{code})"></span>')
    if show_tel and cen_marks:
        for a, b in cen_marks:
            left = 100.0 * a / domain
            width = max(0.35, 100.0 * (b - a) / domain)
            parts.append(f'<span class="ov-cen" style="left:{left:.6g}%;width:{width:.6g}%" title="Candidate centromere"></span>')
    if show_tel and tel_pair:
        s5, s3 = tel_pair
        end_pct = 100.0 * (segs[-1][1] if segs else 0) / domain
        for side, st, pos in (("5′", s5, 0.0), ("3′", s3, end_pct)):
            ok = st in _TEL_PRESENT_STATES
            cls = "ov-tel is-ext" if st in _TEL_EXTENDED_STATES else ("ov-tel is-ok" if ok else "ov-tel is-miss")
            tip = f"{side} telomere: {st or 'missing'}"
            parts.append(f'<span class="{cls}" style="left:{pos:.6g}%" title="{esc(tip)}"></span>')
    return "".join(parts)


def _svg_gap_combo(vm, sv, versions, tools, winning_v, fstats, auto, eo=None):
    """Chart 1: Combined Gap count trajectory (line + tool branches) & Gap total bp (background bars)."""
    W, H = 460, 176

    mode = (eo or {}).get("entry_mode") or "A"
    base_stages = []
    if mode == "C":
        rec = sv.get("q0") or _sv_final(sv) or {}
        g = rec.get("gap_count")
        gbp = rec.get("gap_bp") if rec.get("gap_bp") is not None else rec.get("n_bp")
        if g is not None:
            base_stages.append(("自备骨架", "Backbone", int(g), int(gbp or 0)))
    else:
        bb_zh = "挂载骨架" if mode == "A" else "自备骨架"
        for k, l_zh, l_en in (("q0", bb_zh, "Backbone"), ("q3", "LGZ 整合", "LGZ")):
            rec = _sv_final(sv) if k == "q3" else (sv.get(k) or {})
            g = rec.get("gap_count")
            gbp = rec.get("gap_bp") if rec.get("gap_bp") is not None else rec.get("n_bp")
            if g is not None:
                base_stages.append((l_zh, l_en, int(g), int(gbp or 0)))

    if not auto and (winning_v or {}).get("fallback_edits") and fstats and base_stages:
        base_stages[-1] = ("LGZ 成品", "LGZ final", fstats["gaps"], fstats["gap_bp"])
    original_loci = (vm.get("refinement_summary") or {}).get("original_loci") or []
    loci_total = len(original_loci)
    if not base_stages:
        lgz_chrs = (vm.get("lgz_summary") or {}).get("chromosomes") or []
        if lgz_chrs and all(isinstance(c, dict) and isinstance(c.get("remaining_gap_count"), int) for c in lgz_chrs):
            chr_g = sum(c["remaining_gap_count"] for c in lgz_chrs)
            chr_gbp = sum(
                max(0, int(s.get("end") or 0) - int(s.get("start") or 0))
                for c in lgz_chrs
                for s in c.get("segments") or []
                if isinstance(s, dict) and s.get("kind") in _GAP_KINDS
            )
            lbl_zh, lbl_en = ("自备骨架", "Backbone") if mode == "C" else ("LGZ 整合", "LGZ")
            base_stages.append((lbl_zh, lbl_en, int(chr_g), int(chr_gbp)))
        elif loci_total > 0:
            loci_bp = sum(
                max(0, int(g.get("end") or 0) - int(g.get("start") or 0))
                for g in original_loci
                if isinstance(g, dict)
            )
            lbl_zh, lbl_en = ("自备骨架", "Backbone") if mode == "C" else ("LGZ 整合", "LGZ")
            base_stages.append((lbl_zh, lbl_en, int(loci_total), int(loci_bp)))

    by_tool = {t["tool"]: t for t in tools}
    base_end_g = base_stages[-1][2] if base_stages else None
    tool_branches = []
    if auto and (versions or tools):
        win_tool = winning_v["tool"] if winning_v else None
        non_lgz_versions = [v for v in (versions or []) if v.get("tool") != "lgz"]
        iter_items = (
            non_lgz_versions
            if non_lgz_versions
            else [{"tool": t["tool"], "tracks": None, "edits": None} for t in tools if t.get("tool") != "lgz"]
        )
        for v in iter_items:
            t = v["tool"]
            trec = by_tool.get(t)
            st = _final_track_stats(v, trec) if v.get("tracks") else None
            decs = (trec or {}).get("gap_decisions") or {}
            cnts = (trec or {}).get("counts") or {}
            if decs:
                closed = sum(1 for d in decs.values() if d.get("state") == "closed")
                denom = loci_total or len(decs)
            elif cnts:
                closed = int(cnts.get("closed") or 0)
                denom = loci_total or sum(int(cnts.get(x) or 0) for x in ("closed", "partial", "rejected", "unfilled"))
            else:
                closed = int(v.get("edits") or 0)
                denom = loci_total
            if st is not None:
                gaps_val = st["gaps"]
                gap_bp_val = st["gap_bp"]
            elif base_end_g is not None:
                gaps_val = max(0, base_end_g - closed)
                gap_bp_val = 0
            elif cnts:
                gaps_val = sum(int(cnts.get(x) or 0) for x in ("partial", "rejected", "unfilled"))
                gap_bp_val = 0
            else:
                continue
            tool_branches.append({
                "tool": t,
                "name": _SHORT_TOOL.get(t, NAMES.get(t, t)),
                "full_name": NAMES.get(t, t),
                "gaps": gaps_val,
                "gap_bp": gap_bp_val,
                "closed": closed,
                "denom": denom,
                "winner": t == win_tool,
                "order": tool_order(t),
            })
        tool_branches.sort(key=lambda r: (0 if r["winner"] else 1, r["gaps"], r["order"]))

    pad_l, pad_r, pad_t, pad_b = 34, 118 if tool_branches else 34, 24, 26
    plot_w = W - pad_l - pad_r
    plot_h = H - pad_t - pad_b

    if not base_stages and not tool_branches:
        return '<p class="muted" style="margin:.5rem 0">' + bi("暂无阶段 Gap 数据。", "No stage gap data.") + "</p>", ""

    all_cnt = [g for _, _, g, _ in base_stages] + [b["gaps"] for b in tool_branches]
    max_cnt = max(all_cnt) if all_cnt else 1
    if max_cnt <= 0:
        max_cnt = 4
    step = max(1, int(math.ceil(max_cnt / 4.0)))
    if step > 2 and step % 2 == 1 and max_cnt > 10:
        step += 1
    y_top = step * 4

    bar_bps = [bp for _, _, _, bp in base_stages]
    if tool_branches:
        bar_bps.append(tool_branches[0]["gap_bp"])
    max_bp = max([1, *bar_bps])

    cols = len(base_stages) + (1 if tool_branches else 0)
    xs = [pad_l + (plot_w * i / max(1, cols - 1)) for i in range(cols)]
    base_y = pad_t + plot_h

    def y_cnt(val):
        return pad_t + plot_h * (1.0 - max(0, val) / max(1, y_top))

    svg = [f'<svg class="ov-svg" viewBox="0 0 {W} {H}" role="img" aria-label="Gap trajectory">']
    # Micro legend top-left
    svg.append(
        f'<g transform="translate({pad_l},11)">'
        '<rect x="0" y="-6.5" width="7" height="7" rx="1.5" fill="var(--surface-muted)" stroke="var(--border-default)"/>'
        '<text x="10" y="0" class="ov-leg-txt t-zh">Gap 长度</text><text x="10" y="0" class="ov-leg-txt t-en">Gap bp</text>'
        '<line x1="60" y1="-3" x2="72" y2="-3" stroke="var(--brand)" stroke-width="2"/>'
        '<circle cx="66" cy="-3" r="2.2" fill="var(--brand)"/>'
        '<text x="76" y="0" class="ov-leg-txt t-zh">剩余 Gap 数</text><text x="76" y="0" class="ov-leg-txt t-en">Gap count</text>'
        "</g>"
    )

    # Horizontal gridlines & left Y ticks (Gap count)
    for i in range(5):
        val = step * i
        y = y_cnt(val)
        dash = "" if i == 0 else ' stroke-dasharray="2.5 3"'
        svg.append(f'<line x1="{pad_l}" y1="{y:.1f}" x2="{W - pad_r + 4}" y2="{y:.1f}" stroke="var(--border-subtle)"{dash}/>')
        svg.append(f'<text x="{pad_l - 7}" y="{y + 3:.1f}" text-anchor="end" class="ov-ax-txt">{val}</text>')

    # Background bars: Gap total bp per stage
    bw = min(26.0, (plot_w / max(1, cols)) * 0.42)
    for i, bp in enumerate(bar_bps):
        if bp <= 0:
            continue
        bh = max(3.0, (plot_h * 0.72) * (bp / max_bp))
        y = base_y - bh
        is_win_bar = bool(tool_branches and i == len(bar_bps) - 1)
        fill = "var(--tone-ok-bg)" if is_win_bar else "var(--surface-muted)"
        stroke = "var(--tone-ok-line)" if is_win_bar else "var(--border-subtle)"
        svg.append(f'<rect x="{xs[i] - bw / 2:.1f}" y="{y:.1f}" width="{bw:.1f}" height="{bh:.1f}" rx="2" fill="{fill}" stroke="{stroke}"><title>Gap length: {bp:,} bp</title></rect>')
        # Label Gap bp subtly inside bar bottom for clean reading without clashing with line above
        if bh >= 14:
            svg.append(f'<text x="{xs[i]:.1f}" y="{base_y - 4:.1f}" text-anchor="middle" class="ov-bar-bp">{esc(_fmt_compact_bp(bp))}</text>')

    # Foreground LGZ polyline (Backbone -> LGZ)
    if base_stages:
        poly_coords = [(xs[i], y_cnt(g)) for i, (_, _, g, _) in enumerate(base_stages)]
        pts_str = " ".join(f"{x:.1f},{y:.1f}" for x, y in poly_coords)
        svg.append(f'<polyline points="{pts_str}" fill="none" stroke="var(--brand)" stroke-width="2" stroke-linejoin="round" stroke-linecap="round"/>')

    # Multi-tool branches from LGZ/Backbone to Gap Refine
    if tool_branches and base_stages:
        x0, y0 = xs[len(base_stages) - 1], y_cnt(base_stages[-1][2])
        x1 = xs[-1]
        for b in reversed(tool_branches):
            y1 = y_cnt(b["gaps"])
            if b["winner"]:
                svg.append(f'<line x1="{x0:.1f}" y1="{y0:.1f}" x2="{x1:.1f}" y2="{y1:.1f}" stroke="var(--gen-closed)" stroke-width="2.2" stroke-linecap="round"/>')
            else:
                svg.append(f'<line x1="{x0:.1f}" y1="{y0:.1f}" x2="{x1:.1f}" y2="{y1:.1f}" stroke="var(--border-strong)" stroke-width="1.2" stroke-dasharray="3.5 3" stroke-linecap="round"/>')

        placed = sorted(
            [{"b": b, "y": y_cnt(b["gaps"]), "ly": y_cnt(b["gaps"])} for b in tool_branches],
            key=lambda r: (r["y"], 0 if r["b"]["winner"] else 1),
        )
        min_dy = 13.5
        for i in range(1, len(placed)):
            if placed[i]["ly"] - placed[i - 1]["ly"] < min_dy:
                placed[i]["ly"] = placed[i - 1]["ly"] + min_dy
        max_ly = base_y + 2
        if placed and placed[-1]["ly"] > max_ly:
            shift = placed[-1]["ly"] - max_ly
            for p in placed:
                p["ly"] -= shift
        for i in range(len(placed) - 2, -1, -1):
            if placed[i + 1]["ly"] - placed[i]["ly"] < min_dy:
                placed[i]["ly"] = placed[i + 1]["ly"] - min_dy

        for p in placed:
            b = p["b"]
            y1, ly = p["y"], p["ly"]
            if abs(ly - y1) > 2.5:
                svg.append(f'<line x1="{x1 + 4:.1f}" y1="{y1:.1f}" x2="{x1 + 9:.1f}" y2="{ly:.1f}" stroke="var(--border-default)" stroke-width=".9"/>')
            cl_str = f" ({b['closed']}/{b['denom']})" if b["denom"] else ""
            if b["winner"]:
                svg.append(f'<circle cx="{x1:.1f}" cy="{y1:.1f}" r="3.8" fill="var(--gen-closed)" stroke="var(--surface-panel)" stroke-width="1.4"><title>{esc(b["full_name"])}: {b["gaps"]} gaps, closed {b["closed"]}/{b["denom"]}</title></circle>')
                svg.append(f'<text x="{x1 + 10:.1f}" y="{ly + 3:.1f}" class="ov-lbl-win">★ {esc(b["name"])} {b["gaps"]}{esc(cl_str)}</text>')
            else:
                svg.append(f'<circle cx="{x1:.1f}" cy="{y1:.1f}" r="2.7" fill="var(--surface-panel)" stroke="var(--border-strong)" stroke-width="1.4"><title>{esc(b["full_name"])}: {b["gaps"]} gaps, closed {b["closed"]}/{b["denom"]}</title></circle>')
                svg.append(f'<text x="{x1 + 10:.1f}" y="{ly + 3:.1f}" class="ov-lbl-sub">{esc(b["name"])} {b["gaps"]}{esc(cl_str)}</text>')

    for i, (l_zh, l_en, g, _) in enumerate(base_stages):
        x, y = xs[i], y_cnt(g)
        svg.append(f'<circle cx="{x:.1f}" cy="{y:.1f}" r="3.2" fill="var(--brand)" stroke="var(--surface-panel)" stroke-width="1.4"><title>{esc(l_en)}: {g} gaps</title></circle>')
        svg.append(f'<text x="{x:.1f}" y="{y - 7:.1f}" text-anchor="middle" class="ov-val-txt">{g}</text>')
        svg.append(f'<text x="{x:.1f}" y="{H - 8}" text-anchor="middle" class="ov-ax-lbl t-zh">{esc(l_zh)}</text>')
        svg.append(f'<text x="{x:.1f}" y="{H - 8}" text-anchor="middle" class="ov-ax-lbl t-en">{esc(l_en)}</text>')

    if tool_branches:
        svg.append(f'<text x="{xs[-1]:.1f}" y="{H - 8}" text-anchor="middle" class="ov-ax-lbl is-win t-zh">补洞精修</text>')
        svg.append(f'<text x="{xs[-1]:.1f}" y="{H - 8}" text-anchor="middle" class="ov-ax-lbl is-win t-en">Gap Refine</text>')

    svg.append("</svg>")

    meta_bits = []
    if base_stages:
        s_g = base_stages[0][2]
        e_g = tool_branches[0]["gaps"] if tool_branches else base_stages[-1][2]
        meta_bits.append(f"{s_g} → {e_g}")
    if len(bar_bps) >= 2 and bar_bps[0] > 0:
        d_bp = bar_bps[-1] - bar_bps[0]
        pct = round(100 * d_bp / bar_bps[0])
        if d_bp < 0:
            meta_bits.append(f"N {pct}%")
    meta = f'<span class="ov-chart-meta is-ok">{esc(" · ".join(meta_bits))}</span>' if meta_bits else ""
    return "".join(svg), meta


def _svg_contig_continuity(stages, sv, fstats, auto, eo=None, tel_ref=None):
    """Chart 2: Gap-split Contig N50 leap & block count reduction across stages (with Scaffold N50 reference line)."""
    W, H = 460, 176
    pad_l, pad_r, pad_t, pad_b = 44, 18, 24, 34
    plot_w = W - pad_l - pad_r
    plot_h = H - pad_t - pad_b
    base_y = pad_t + plot_h

    items = []
    use_contig = True
    for st in stages:
        res = _contig_continuity(st["rows"])
        if res is not None:
            cn50, ccnt = res
            items.append((st.get("tag_zh") or st["tag"], st.get("tag_en") or st["tag"], cn50, ccnt, st["is_final"]))

    if not items:
        use_contig = False
        mode = (eo or {}).get("entry_mode") or "A"
        tel_ran = bool((tel_ref or {}).get("ran"))
        if mode == "C":
            v = (sv.get("q0") or _sv_final(sv)).get("n50_bp")
            if v:
                items.append(("自备骨架", "Backbone", int(v), None, not (auto or tel_ran)))
        else:
            bb_zh = "挂载骨架" if mode == "A" else "自备骨架"
            for k, l_zh, l_en in (("q0", bb_zh, "Backbone"), ("q3", "LGZ 整合", "LGZ")):
                v = (_sv_final(sv) if k == "q3" else (sv.get(k) or {})).get("n50_bp")
                if v:
                    items.append((l_zh, l_en, int(v), None, k == "q3" and not (auto or tel_ran)))
        fin_n50 = (fstats or {}).get("n50_bp") or _sv_final(sv).get("n50_bp") or (sv.get("q0") or {}).get("n50_bp")
        if auto and fin_n50:
            items.append(("补洞精修", "Gap Refine", int(fin_n50), None, not tel_ran))
        if tel_ran and fin_n50:
            items.append(("端粒精修", "Tel Refine", int(fin_n50), None, True))

    if not items:
        return '<p class="muted" style="margin:.5rem 0">' + bi("暂无连续性统计数据。", "No continuity data.") + "</p>", ""

    scaf_n50 = (fstats or {}).get("n50_bp") or _sv_final(sv).get("n50_bp") or (sv.get("q0") or {}).get("n50_bp") or 0
    max_v = max([1, *(x[2] for x in items), scaf_n50 if use_contig else 0])
    y_top = max_v * 1.15

    def y_pos(val):
        return pad_t + plot_h * (1.0 - max(0, val) / max(1, y_top))

    svg = [f'<svg class="ov-svg" viewBox="0 0 {W} {H}" role="img" aria-label="Contig continuity">']
    # Y-axis gridlines (0, 50%, 100% of max_v)
    for frac in (0.0, 0.5, 1.0):
        v = max_v * frac
        y = y_pos(v)
        dash = "" if frac == 0 else ' stroke-dasharray="2.5 3"'
        svg.append(f'<line x1="{pad_l}" y1="{y:.1f}" x2="{W - pad_r}" y2="{y:.1f}" stroke="var(--border-subtle)"{dash}/>')
        svg.append(f'<text x="{pad_l - 6}" y="{y + 3:.1f}" text-anchor="end" class="ov-ax-txt">{esc("0" if frac == 0 else _fmt_compact_bp(round(v)))}</text>')

    # Scaffold N50 dashed reference line when showing Contig N50
    if use_contig and scaf_n50 > 0:
        sy = y_pos(scaf_n50)
        svg.append(f'<line x1="{pad_l}" y1="{sy:.1f}" x2="{W - pad_r}" y2="{sy:.1f}" stroke="var(--border-strong)" stroke-width="1" stroke-dasharray="4 3"/>')
        svg.append(f'<text x="{W - pad_r}" y="{sy - 4:.1f}" text-anchor="end" class="ov-ax-txt">Scaffold N50 {esc(_fmt_compact_bp(scaf_n50))}</text>')

    n = len(items)
    slot = plot_w / max(1, n)
    bw = min(34.0, slot * 0.48)
    for i, (l_zh, l_en, val, cnt, is_fin) in enumerate(items):
        cx = pad_l + slot * (i + 0.5)
        y = y_pos(val)
        bh = max(3.0, base_y - y)
        col = "var(--gen-closed)" if is_fin else "var(--brand)"
        op = ".92" if is_fin else ".8"
        tip = f"{l_en}: {'Contig' if use_contig else 'Scaffold'} N50 {val:,} bp" + (f" ({cnt} blocks)" if cnt else "")
        svg.append(f'<rect x="{cx - bw / 2:.1f}" y="{y:.1f}" width="{bw:.1f}" height="{bh:.1f}" rx="2.5" fill="{col}" opacity="{op}"><title>{esc(tip)}</title></rect>')
        svg.append(f'<text x="{cx:.1f}" y="{y - 5:.1f}" text-anchor="middle" class="ov-val-txt">{esc(_fmt_compact_bp(val))}</text>')
        lcls = "ov-ax-lbl is-win" if is_fin else "ov-ax-lbl"
        svg.append(f'<text x="{cx:.1f}" y="{base_y + 13:.1f}" text-anchor="middle" class="{lcls} t-zh">{esc(l_zh)}</text>')
        svg.append(f'<text x="{cx:.1f}" y="{base_y + 13:.1f}" text-anchor="middle" class="{lcls} t-en">{esc(l_en)}</text>')
        if cnt is not None:
            svg.append(f'<text x="{cx:.1f}" y="{base_y + 25:.1f}" text-anchor="middle" class="ov-ax-txt t-zh">{cnt}段</text>')
            svg.append(f'<text x="{cx:.1f}" y="{base_y + 25:.1f}" text-anchor="middle" class="ov-ax-txt t-en">{cnt} ctgs</text>')

    svg.append("</svg>")

    meta = ""
    if use_contig and len(items) >= 2 and items[0][2] > 0:
        v0, v1 = items[0][2], items[-1][2]
        pct = round(100 * (v1 - v0) / v0)
        if pct > 0:
            meta = f'<span class="ov-chart-meta is-ok">Contig N50 {_fmt_compact_bp(v0)} → {_fmt_compact_bp(v1)} (+{pct}%)</span>'
        else:
            meta = f'<span class="ov-chart-meta">Contig N50 {_fmt_compact_bp(v1)}</span>'
    elif scaf_n50:
        n90 = _sv_final(sv).get("n90_bp")
        txt = f"N50 {_fmt_compact_bp(scaf_n50)}" + (f" · N90 {_fmt_compact_bp(n90)}" if n90 else "")
        meta = f'<span class="ov-chart-meta">{esc(txt)}</span>'
    return "".join(svg), meta


def _donut_svg(cx, cy, r, sw, slices, center_big, center_sub):
    circ = 2.0 * math.pi * r
    total = sum(max(0.0, float(v)) for v, _ in slices)
    out = [f'<g><circle cx="{cx}" cy="{cy}" r="{r}" fill="none" stroke="var(--surface-muted)" stroke-width="{sw}"/>']
    if total > 0:
        offset = 0.0
        for val, col in slices:
            frac = max(0.0, float(val)) / total
            if frac <= 0:
                continue
            dash = frac * circ
            out.append(
                f'<circle cx="{cx}" cy="{cy}" r="{r}" fill="none" stroke="{col}" stroke-width="{sw}" '
                f'stroke-dasharray="{dash:.2f} {circ:.2f}" stroke-dashoffset="{-offset:.2f}" '
                f'transform="rotate(-90 {cx} {cy})"/>'
            )
            offset += dash
    out.append(f'<text x="{cx}" y="{cy + 1}" text-anchor="middle" class="ov-donut-big">{esc(center_big)}</text>')
    if center_sub:
        out.append(f'<text x="{cx}" y="{cy + 13}" text-anchor="middle" class="ov-donut-sub">{esc(center_sub)}</text>')
    out.append("</g>")
    return "".join(out)


def _svg_donuts(sv, fstats, tel_info, lgz, colors, auto, eo=None, chr_order=None):
    """Chart 3: Refined 3-donut structural completeness trio + T2T/Ref coverage/Anchoring/N% header meta."""
    W, H = 460, 172
    r, sw, cy = 34, 8.5, 58
    cxs = (78, 230, 382)
    mode = (eo or {}).get("entry_mode") or "A"

    q0_g = (sv.get("q0") or {}).get("gap_count")
    q3_g = _sv_final(sv).get("gap_count")
    fin_g = fstats["gaps"] if fstats else q3_g
    if q0_g is None:
        q0_g = q3_g if q3_g is not None else (fin_g or 0)
    if q3_g is None:
        q3_g = q0_g
    if fin_g is None:
        fin_g = q3_g
    lgz_closed = 0 if mode == "C" else max(0, q0_g - q3_g)
    ref_closed = max(0, (q0_g if mode == "C" else q3_g) - fin_g) if auto else 0
    rem_g = max(0, fin_g)
    tot_closed = lgz_closed + ref_closed
    if q0_g > 0:
        pct = round(100 * tot_closed / q0_g)
        d1 = _donut_svg(cxs[0], cy, r, sw, [(lgz_closed, "var(--brand)"), (ref_closed, "var(--gen-closed)"), (rem_g, "var(--surface-muted)")], f"{pct}%", f"{tot_closed}/{q0_g}")
        if mode == "C":
            cap1_zh = f"直通精修闭合 {ref_closed}" if auto else "初始骨架基线"
            cap1_en = f"Direct refined {ref_closed}" if auto else "Input Backbone"
        else:
            cap1_zh = f"LGZ {lgz_closed} · 精修 {ref_closed}" if auto else f"LGZ 闭合 {lgz_closed}"
            cap1_en = f"LGZ {lgz_closed} · Ref {ref_closed}" if auto else f"LGZ {lgz_closed} closed"
    else:
        d1 = _donut_svg(cxs[0], cy, r, sw, [(1, "var(--gen-closed)")], "100%", "0 Gap")
        cap1_zh, cap1_en = "无初始 Gap", "No initial gaps"

    if tel_info["available"]:
        ok_t = tel_info["present"] + tel_info["extended"]
        tot_t = tel_info["total"]
        pct_t = round(100 * ok_t / max(1, tot_t))
        d2 = _donut_svg(cxs[1], cy, r, sw, [(tel_info["present"], "var(--brand)"), (tel_info["extended"], "var(--gen-closed)"), (tel_info["missing"], "var(--surface-muted)")], f"{ok_t}/{tot_t}", f"{pct_t}%")
        both, chrt = tel_info["both"], tel_info["chr_total"]
        if tel_info["extended"] > 0:
            cap2_zh = f"补齐 +{tel_info['extended']} · 双端 {both}/{chrt}"
            cap2_en = f"+{tel_info['extended']} ext · {both}/{chrt} both"
        else:
            cap2_zh = f"双端完整 {both}/{chrt}"
            cap2_en = f"Both ends {both}/{chrt}"
    else:
        d2 = _donut_svg(cxs[1], cy, r, sw, [], "—", "N/A")
        cap2_zh, cap2_en = "未扫描", "Not scanned"

    assemblies = (lgz.get("inputs") or {}).get("assemblies") or []
    src_bp = (fstats or {}).get("source_bp") or {}
    if len(assemblies) >= 2 and src_bp:
        slices = [(bp, f"var(--ds-{colors.get(ds, 0)})") for ds, bp in sorted(src_bp.items(), key=lambda kv: -kv[1])]
        if (fstats or {}).get("patch_bp"):
            slices.append((fstats["patch_bp"], "var(--gen-closed)"))
        if (fstats or {}).get("gap_bp"):
            slices.append((fstats["gap_bp"], "var(--surface-muted)"))
        tot_bp = (fstats or {}).get("total_bp") or sum(src_bp.values())
        d3 = _donut_svg(cxs[2], cy, r, sw, slices, _fmt_compact_bp(tot_bp), f"{len(src_bp)} src")
        t3_zh, t3_en = "序列来源", "Sources"
        _, top_bp = max(src_bp.items(), key=lambda kv: kv[1])
        top_pct = round(100 * top_bp / max(1, tot_bp))
        cap3_zh, cap3_en = f"主来源 {top_pct}%", f"Top {top_pct}%"
    else:
        gf = (fstats or {}).get("gap_free_chrs")
        cn = (fstats or {}).get("chr_count")
        if gf is None:
            chrs = lgz.get("chromosomes") or []
            cn = len(chrs)
            gf = sum(1 for c in chrs if (c.get("remaining_gap_count") or 0) == 0)
        pct_gf = round(100 * gf / max(1, cn)) if cn else 0
        d3 = _donut_svg(cxs[2], cy, r, sw, [(gf, "var(--gen-closed)"), (max(0, (cn or 0) - gf), "var(--surface-muted)")], f"{gf}/{cn or 0}", f"{pct_gf}%")
        t3_zh, t3_en = "无 Gap 染色体", "Gap-free"
        cen_n = (lgz.get("outcome") or {}).get("centromere_chromosome_count")
        if cen_n:
            cap3_zh, cap3_en = f"着丝粒 {cen_n}/{cn or 0}", f"Cen {cen_n}/{cn or 0}"
        else:
            tot_bp = (fstats or {}).get("total_bp") or _sv_final(sv).get("length_bp") or 0
            cap3_zh, cap3_en = fmt_bp_short(tot_bp), fmt_bp_short(tot_bp)

    titles = [
        (cxs[0], "Gap 闭合", "Gap Closure", cap1_zh, cap1_en),
        (cxs[1], "端粒覆盖", "Telomeres", cap2_zh, cap2_en),
        (cxs[2], t3_zh, t3_en, cap3_zh, cap3_en),
    ]
    svg = [f'<svg class="ov-svg" viewBox="0 0 {W} {H}" role="img" aria-label="Completeness gauges">', d1, d2, d3]
    for cx, zh, en, czh, cen in titles:
        svg.append(f'<text x="{cx}" y="114" text-anchor="middle" class="ov-donut-title t-zh">{esc(zh)}</text>')
        svg.append(f'<text x="{cx}" y="114" text-anchor="middle" class="ov-donut-title t-en">{esc(en)}</text>')
        svg.append(f'<text x="{cx}" y="129" text-anchor="middle" class="ov-donut-cap t-zh">{esc(czh)}</text>')
        svg.append(f'<text x="{cx}" y="129" text-anchor="middle" class="ov-donut-cap t-en">{esc(cen)}</text>')
    leg1_zh = "骨架 / 原有" if mode == "C" else "LGZ / 原有"
    leg1_en = "Input / Orig" if mode == "C" else "LGZ / Orig"
    svg.append(
        '<g transform="translate(110,154)">'
        '<rect x="0" y="-6.5" width="7" height="7" rx="1.5" fill="var(--brand)"/>'
        f'<text x="11" y="0" class="ov-leg-txt t-zh">{esc(leg1_zh)}</text><text x="11" y="0" class="ov-leg-txt t-en">{esc(leg1_en)}</text>'
        '<rect x="88" y="-6.5" width="7" height="7" rx="1.5" fill="var(--gen-closed)"/>'
        '<text x="99" y="0" class="ov-leg-txt t-zh">精修 / 达标</text><text x="99" y="0" class="ov-leg-txt t-en">Refined / OK</text>'
        '<rect x="180" y="-6.5" width="7" height="7" rx="1.5" fill="var(--surface-muted)" stroke="var(--border-default)"/>'
        '<text x="191" y="0" class="ov-leg-txt t-zh">剩余 / 缺失</text><text x="191" y="0" class="ov-leg-txt t-en">Remaining</text>'
        "</g>"
    )
    svg.append("</svg>")

    # Header right meta: T2T / Avg vs Ref coverage (absorbed from retired Chart 4) + Anchoring rate & N%
    meta_bits = []
    refs = lgz.get("reference_tracks") or {}
    chrs_map = {c.get("chromosome"): c for c in (lgz.get("chromosomes") or []) if isinstance(c, dict)}
    fper = (fstats or {}).get("per_chr") or {}
    cnames = list(chr_order or []) or list(fper.keys()) or list(chrs_map.keys())
    cov_items = []
    for cname in cnames:
        if cname in fper:
            clen, cgaps = fper[cname]["len"], fper[cname]["gaps"]
        elif cname in chrs_map:
            clen = int(chrs_map[cname].get("length_bp") or 0)
            cgaps = int(chrs_map[cname].get("remaining_gap_count") or 0)
        else:
            continue
        rlen = int((refs.get(cname) or {}).get("length_bp") or 0)
        ratio = (100.0 * clen / rlen) if rlen > 0 else None
        tpair = tel_info["per_chr"].get(cname) if tel_info["available"] else None
        ok5 = bool(tpair and tpair[0] in _TEL_PRESENT_STATES)
        ok3 = bool(tpair and tpair[1] in _TEL_PRESENT_STATES)
        is_t2t = (cgaps == 0) and (not tel_info["available"] or (ok5 and ok3))
        cov_items.append((ratio, is_t2t))
    if cov_items:
        t2t_n = sum(1 for _, ok in cov_items if ok)
        if tel_info["available"]:
            meta_bits.append(f"T2T {t2t_n}/{len(cov_items)}")
        else:
            meta_bits.append(bi(f"无Gap {t2t_n}/{len(cov_items)}", f"Gap-free {t2t_n}/{len(cov_items)}"))
        ratios = [r for r, _ in cov_items if r is not None]
        if ratios:
            avg_cov = sum(ratios) / len(ratios)
            meta_bits.append(bi(f"均覆盖 {avg_cov:.1f}%", f"Avg {avg_cov:.1f}%"))

    sel_bp = (lgz.get("q0") or {}).get("selected_source_bp")
    in_bp = sum(int((a.get("stats") or {}).get("length_bp") or 0) for a in assemblies)
    if sel_bp and in_bp > 0:
        anc = min(100.0, 100.0 * sel_bp / in_bp)
        meta_bits.append(bi(f"锚定 {anc:.1f}%", f"Anchored {anc:.1f}%"))
    tot_fin_bp = (fstats or {}).get("total_bp") or _sv_final(sv).get("length_bp") or 0
    fin_nbp = (fstats or {}).get("gap_bp") if fstats is not None else _sv_final(sv).get("n_bp")
    if tot_fin_bp > 0 and fin_nbp is not None:
        npct = 100.0 * fin_nbp / tot_fin_bp
        meta_bits.append(f"N {npct:.2f}%")
    meta = f'<span class="ov-chart-meta">{" · ".join(meta_bits)}</span>' if meta_bits else ""
    return "".join(svg), meta


def _fmt_mem(mb):
    if mb is None:
        return "—"
    v = max(0.0, float(mb))
    if v >= 1024.0:
        return f"{v / 1024.0:.2f} GB"
    return f"{v:.0f} MB" if v >= 10 else f"{v:.1f} MB"


def _parse_iso_ts(raw):
    if not raw or not isinstance(raw, str):
        return None
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00")).timestamp()
    except (ValueError, TypeError):
        return None


def _runtime_modal_html(units, buckets, total_sec, wall_span, max_rss):
    """Build detailed SVG charts (unit durations, Gantt timeline / peak memory) + table for modal."""
    stage_meta = {k: (zh, en, col) for k, zh, en, col in buckets}

    # Summary strip
    n_comp = sum(1 for u in units if u.get("execution") == "computed")
    n_cache = sum(1 for u in units if u.get("execution") == "cache_reused")
    strip_bits = [
        f'<span>{bi("累计单元耗时", "Total unit time")} <b>{esc(_fmt_dur(total_sec))}</b></span>',
    ]
    if wall_span is not None and wall_span > 0:
        strip_bits.append(f'<span>{bi("实际耗时", "Wall span")} <b>{esc(_fmt_dur(wall_span))}</b></span>')
    strip_bits.append(f'<span>{bi(f"单元 {len(units)}（计算 {n_comp} · 复用 {n_cache}）", f"{len(units)} units ({n_comp} computed · {n_cache} cached)")}</span>')
    if max_rss is not None:
        strip_bits.append(f'<span>{bi("峰值内存", "Peak RSS")} <b class="is-ok">{esc(_fmt_mem(max_rss))}</b></span>')
    else:
        strip_bits.append(f'<span class="muted">{bi("内存：未采集（新运行自动记录）", "Memory: not recorded (captured on new runs)")}</span>')
    summary_strip = f'<div class="story-meta-strip ov-rt-strip">{"".join(strip_bits)}</div>'

    # Chart A: Horizontal Unit Duration Breakdown (show non-zero units; cap at 16 by grouping smallest tail)
    nz = [u for u in units if float(u.get("elapsed_seconds") or 0.0) > 0]
    chart_rows = []
    if len(nz) <= 16:
        chart_rows = [(u["unit"], u.get("stage") or "", float(u["elapsed_seconds"]), u.get("execution") == "cache_reused") for u in nz]
    else:
        top = sorted(nz, key=lambda u: float(u["elapsed_seconds"]), reverse=True)[:15]
        top_ids = {u["unit"] for u in top}
        for u in nz:
            if u["unit"] in top_ids:
                chart_rows.append((u["unit"], u.get("stage") or "", float(u["elapsed_seconds"]), u.get("execution") == "cache_reused"))
        rest = sum(float(u["elapsed_seconds"]) for u in nz if u["unit"] not in top_ids)
        if rest > 0:
            chart_rows.append((f"+{len(nz) - len(top_ids)} others", "", rest, False))

    W = 460
    max_s = max([0.1, *(r[2] for r in chart_rows)])
    rh_a = 20
    H_a = max(144, 16 + len(chart_rows) * rh_a + 10)
    bx_a, bw_a = 128, 224
    svg_a = [f'<svg class="ov-svg" viewBox="0 0 {W} {H_a}" role="img" aria-label="Unit duration breakdown">']
    for i, (uname, st, sec, is_cached) in enumerate(chart_rows):
        y = 12 + i * rh_a
        col = stage_meta.get(st, ("", "", "var(--brand)"))[2]
        fw = max(3.0, bw_a * sec / max_s)
        pct = 100.0 * sec / max(0.001, total_sec)
        disp = uname if len(uname) <= 19 else uname[:18] + "…"
        svg_a.append(f'<text x="{bx_a - 8}" y="{y + 10}" text-anchor="end" class="ov-bar-lbl"><title>{esc(uname)}</title>{esc(disp)}</text>')
        svg_a.append(f'<rect x="{bx_a}" y="{y + 1.5}" width="{bw_a}" height="10" rx="2" fill="var(--surface-muted)"/>')
        op = ".48" if is_cached else ".92"
        svg_a.append(f'<rect x="{bx_a}" y="{y + 1.5}" width="{fw:.1f}" height="10" rx="2" fill="{col}" opacity="{op}"><title>{esc(uname)}: {_fmt_dur(sec)} ({sec:.1f}s, {pct:.1f}%)</title></rect>')
        svg_a.append(f'<text x="{bx_a + bw_a + 8}" y="{y + 10}" class="ov-bar-val">{esc(_fmt_dur(sec))} · {pct:.1f}%</text>')
    svg_a.append("</svg>")
    card_a = f'<article class="ov-chart-card"><div class="ov-chart-head"><h4>{bi("任务耗时分布", "Unit Durations")}</h4><span class="ov-chart-meta">{bi("浅色 = 缓存复用", "Faded = cached")}</span></div>{"".join(svg_a)}</article>'

    # Chart B1: Peak Memory Chart (when peak_rss_mb is recorded)
    mem_units = [u for u in units if u.get("peak_rss_mb") is not None and float(u["peak_rss_mb"]) > 0]
    card_mem = ""
    if mem_units:
        mem_shown = mem_units[:12] if len(mem_units) <= 12 else sorted(mem_units, key=lambda u: float(u["peak_rss_mb"]), reverse=True)[:12]
        max_m = max(1.0, max(float(u["peak_rss_mb"]) for u in mem_shown))
        rh_m = 20
        H_m = max(144, 16 + len(mem_shown) * rh_m + 10)
        bx_m, bw_m = 128, 240
        svg_m = [f'<svg class="ov-svg" viewBox="0 0 {W} {H_m}" role="img" aria-label="Peak memory breakdown">']
        for i, u in enumerate(mem_shown):
            y = 12 + i * rh_m
            mb = float(u["peak_rss_mb"])
            col = stage_meta.get(u.get("stage") or "", ("", "", "var(--brand)"))[2]
            fw = max(3.0, bw_m * mb / max_m)
            disp = u["unit"] if len(u["unit"]) <= 19 else u["unit"][:18] + "…"
            svg_m.append(f'<text x="{bx_m - 8}" y="{y + 10}" text-anchor="end" class="ov-bar-lbl"><title>{esc(u["unit"])}</title>{esc(disp)}</text>')
            svg_m.append(f'<rect x="{bx_m}" y="{y + 1.5}" width="{bw_m}" height="10" rx="2" fill="var(--surface-muted)"/>')
            svg_m.append(f'<rect x="{bx_m}" y="{y + 1.5}" width="{fw:.1f}" height="10" rx="2" fill="{col}" opacity=".88"><title>{esc(u["unit"])}: {_fmt_mem(mb)}</title></rect>')
            svg_m.append(f'<text x="{bx_m + bw_m + 8}" y="{y + 10}" class="ov-bar-val">{esc(_fmt_mem(mb))}</text>')
        svg_m.append("</svg>")
        card_mem = f'<article class="ov-chart-card"><div class="ov-chart-head"><h4>{bi("峰值内存分布 (RSS)", "Peak Memory (RSS)")}</h4><span class="ov-chart-meta is-ok">{esc(_fmt_mem(max_rss))}</span></div>{"".join(svg_m)}</article>'

    # Chart B2: Wall-clock Gantt Timeline (when timestamps are available)
    gantt_items = []
    for u in units:
        t0 = _parse_iso_ts(u.get("started_at"))
        t1 = _parse_iso_ts(u.get("ended_at"))
        sec = float(u.get("elapsed_seconds") or 0.0)
        if t1 is not None and t0 is None and sec > 0:
            t0 = t1 - sec
        if t0 is not None and t1 is not None and t1 >= t0 and (t1 - t0 > 0 or sec > 0):
            gantt_items.append((u["unit"], u.get("stage") or "", t0, max(t1, t0 + sec), u.get("elapsed_seconds"), u.get("execution") == "cache_reused"))
    card_gantt = ""
    if gantt_items:
        t_min = min(x[2] for x in gantt_items)
        t_max = max(x[3] for x in gantt_items)
        span = max(1.0, t_max - t_min)
        g_shown = gantt_items
        if len(g_shown) > 24:
            # Collapse repetitive multi-chromosome / multi-assembly prefix batches
            # so late stages (LGZ, refinement, delivery) are never truncated off the right side.
            grouped = []
            buckets_g = {}
            for item in g_shown:
                uname, st, t0, t1, sec, is_cached = item
                pfx = uname.split(":", 1)[0] if ":" in uname else None
                if pfx in ("ref", "q0_chr", "chr"):
                    slot = buckets_g.get((pfx, st))
                    if slot is None:
                        slot = [f"{pfx}:*", st, t0, t1, float(sec or 0.0), is_cached, 1]
                        buckets_g[(pfx, st)] = slot
                        grouped.append(slot)
                    else:
                        slot[2] = min(slot[2], t0)
                        slot[3] = max(slot[3], t1)
                        slot[4] += float(sec or 0.0)
                        slot[5] = slot[5] and is_cached
                        slot[6] += 1
                else:
                    grouped.append([uname, st, t0, t1, sec, is_cached, 1])
            g_shown = [
                (f"{r[0]} ({r[6]})" if r[6] > 1 else r[0], r[1], r[2], r[3], r[4], r[5])
                for r in grouped
            ]
            if len(g_shown) > 26:
                g_shown = g_shown[:20] + g_shown[-6:]
        rh_g = 18
        H_g = max(144, 18 + len(g_shown) * rh_g + 22)
        bx_g, bw_g = 128, 312
        svg_g = [f'<svg class="ov-svg" viewBox="0 0 {W} {H_g}" role="img" aria-label="Execution timeline">']
        for frac in (0.0, 0.25, 0.5, 0.75, 1.0):
            gx = bx_g + bw_g * frac
            svg_g.append(f'<line x1="{gx:.1f}" y1="10" x2="{gx:.1f}" y2="{H_g - 20}" stroke="var(--border-subtle)" stroke-dasharray="{"" if frac in (0.0, 1.0) else "2.5 3"}"/>')
            svg_g.append(f'<text x="{gx:.1f}" y="{H_g - 7}" text-anchor="{"start" if frac == 0 else ("end" if frac == 1 else "middle")}" class="ov-ax-txt">{esc("0" if frac == 0 else _fmt_dur(span * frac))}</text>')
        for i, (uname, st, t0, t1, sec, is_cached) in enumerate(g_shown):
            y = 14 + i * rh_g
            col = stage_meta.get(st, ("", "", "var(--brand)"))[2]
            rx = bx_g + bw_g * ((t0 - t_min) / span)
            rw = max(3.5, bw_g * ((t1 - t0) / span))
            disp = uname if len(uname) <= 19 else uname[:18] + "…"
            svg_g.append(f'<text x="{bx_g - 8}" y="{y + 9}" text-anchor="end" class="ov-bar-lbl"><title>{esc(uname)}</title>{esc(disp)}</text>')
            svg_g.append(f'<rect x="{rx:.1f}" y="{y + 1.5}" width="{rw:.1f}" height="9" rx="2" fill="{col}" opacity="{".48" if is_cached else ".92"}"><title>{esc(uname)}: {_fmt_dur(sec) if sec is not None else "—"} (offset +{_fmt_dur(t0 - t_min)})</title></rect>')
        svg_g.append("</svg>")
        card_gantt = f'<article class="ov-chart-card"><div class="ov-chart-head"><h4>{bi("执行时间轴 (甘特图)", "Execution Timeline")}</h4><span class="ov-chart-meta">{esc(_fmt_dur(span))}</span></div>{"".join(svg_g)}</article>'

    # Arrange charts neatly (2-col grid; if 3 charts, Gantt spans full width cleanly)
    charts_html = ""
    if card_mem and card_gantt:
        charts_html = f'<div class="ov-charts-grid">{card_a}{card_mem}</div><div style="margin-top:.75rem">{card_gantt}</div>'
    elif card_mem:
        charts_html = f'<div class="ov-charts-grid">{card_a}{card_mem}</div>'
    elif card_gantt:
        charts_html = f'<div class="ov-charts-grid">{card_a}{card_gantt}</div>'
    else:
        charts_html = card_a

    # Detail table
    exec_labels = {
        "computed": bi("实际计算", "Computed"),
        "cache_reused": bi("缓存复用", "Cached"),
        "frozen_original_lgz": bi("复用原 LGZ", "Frozen LGZ"),
        "failed": bi("失败", "Failed"),
    }
    trows = []
    for u in units:
        sec = u.get("elapsed_seconds")
        sec_f = float(sec) if sec is not None else 0.0
        pct = f"{100.0 * sec_f / total_sec:.1f}%" if (sec is not None and total_sec > 0) else "—"
        st = u.get("stage") or ""
        st_lbl = bi(stage_meta[st][0], stage_meta[st][1]) if st in stage_meta else esc(st or "—")
        ex_lbl = exec_labels.get(u.get("execution") or "", esc(u.get("execution") or "—"))
        rss = _fmt_mem(u.get("peak_rss_mb"))
        st_txt = u.get("status") or "—"
        st_cls = "tone-ok" if st_txt == "success" else ("tone-err" if st_txt in ("failed", "interrupted") else "tone-neutral")
        trows.append(
            f'<tr><th scope="row"><code>{esc(u["unit"])}</code></th>'
            f'<td>{st_lbl}</td><td>{ex_lbl}</td>'
            f'<td class="numeric">{esc(_fmt_dur(sec_f)) if sec is not None else "—"}</td>'
            f'<td class="numeric">{esc(pct)}</td>'
            f'<td class="numeric">{esc(rss)}</td>'
            f'<td><span class="badge {st_cls}">{esc(st_txt)}</span>{(" · " + esc(u.get("reason") or "")) if u.get("execution") == "not_run" else ""}</td></tr>'
        )
    table_html = (
        '<div class="project-dataset-scroll" style="margin-top:.85rem">'
        '<table class="project-dataset-table ov-rt-table">'
        '<thead><tr>'
        f'<th scope="col">{bi("执行单元", "Unit")}</th>'
        f'<th scope="col">{bi("阶段", "Stage")}</th>'
        f'<th scope="col">{bi("方式", "Mode")}</th>'
        f'<th scope="col">{bi("耗时", "Duration")}</th>'
        f'<th scope="col">{bi("占比", "Share")}</th>'
        f'<th scope="col">{bi("峰值内存", "Peak RSS")}</th>'
        f'<th scope="col">{bi("状态", "Status")}</th>'
        f'</tr></thead><tbody>{"".join(trows)}</tbody></table></div>'
    )

    return (
        '<template id="ov-runtime-modal" data-title-zh="运行耗时与资源详情" data-title-en="Runtime & Resource Details">'
        + summary_strip + charts_html + table_html
        + "</template>"
    )


def _expand_refinement_units(vm, raw_units):
    """Expand the coarse `refinement` unit into per-tool auto-refinement rows and include manual tool timings."""
    auto_tools = (vm.get("refinement_summary") or {}).get("tools") or []
    auto_rows = []
    for t in auto_tools:
        tm = t.get("timing")
        if not isinstance(tm, dict):
            continue
        sec = tm.get("elapsed_seconds")
        if sec is None:
            sec = tm.get("native_seconds")
        if sec is None and tm.get("peak_rss_mb") is None:
            continue
        tname = NAMES.get(t["tool"], t["tool"])
        reused = bool(t.get("native_reused") or t.get("result_reused"))
        st_raw = t.get("status") or "published"
        st_norm = "success" if st_raw == "published" else ("failed" if st_raw in ("failed", "invalidated") else st_raw)
        auto_rows.append({
            "unit": f"refine:{tname}",
            "stage": "refinement",
            "status": st_norm,
            "execution": "cache_reused" if reused else "computed",
            "elapsed_seconds": float(sec) if sec is not None else None,
            "peak_rss_mb": tm.get("peak_rss_mb"),
            "started_at": tm.get("started_at"),
            "ended_at": tm.get("ended_at"),
            "_order": (tm.get("started_at") or "9999", tool_order(t["tool"])),
        })
    auto_rows.sort(key=lambda r: r["_order"])
    for r in auto_rows:
        r.pop("_order", None)

    expanded = []
    inserted_auto = False
    for u in raw_units:
        if u.get("unit") == "refinement" and auto_rows:
            inserted_auto = True
            # Keep the measured parent total until every tool has a duration.
            # Missing tool time is not zero or inferred publication overhead.
            if any(row["elapsed_seconds"] is None for row in auto_rows):
                expanded.append(u)
                continue
            expanded.extend(auto_rows)
            parent_sec = float(u.get("elapsed_seconds") or 0.0)
            tools_sum = sum(float(r.get("elapsed_seconds") or 0.0) for r in auto_rows)
            overhead = parent_sec - tools_sum
            if overhead > 10.0:
                last_end = max((r["ended_at"] for r in auto_rows if r.get("ended_at")), default=None)
                expanded.append({
                    "unit": "refine:publish",
                    "stage": "refinement",
                    "status": u.get("status") or "success",
                    "execution": u.get("execution") or "computed",
                    "elapsed_seconds": round(overhead, 3),
                    "peak_rss_mb": None,
                    "started_at": last_end,
                    "ended_at": u.get("ended_at"),
                })
        else:
            expanded.append(u)
    if auto_rows and not inserted_auto:
        expanded.extend(auto_rows)

    # Append manual refinement per-tool timings (if recorded on any manual batch)
    manual_batches = (vm.get("manual_summary") or {}).get("batches") or []
    manual_agg = {}
    for b in manual_batches:
        tt = b.get("tool_timing")
        if not isinstance(tt, dict):
            continue
        for tkey, rec in tt.items():
            if not isinstance(rec, dict):
                continue
            sec = rec.get("elapsed_seconds")
            rss = rec.get("peak_rss_mb")
            if sec is None and rss is None:
                continue
            slot = manual_agg.setdefault(tkey, {
                "elapsed_seconds": 0.0, "peak_rss_mb": None,
                "started_at": None, "ended_at": None,
            })
            if sec is None:
                slot["elapsed_seconds"] = None
            elif slot["elapsed_seconds"] is not None:
                slot["elapsed_seconds"] = round(slot["elapsed_seconds"] + float(sec), 3)
            if rss is not None and float(rss) > 0:
                slot["peak_rss_mb"] = max(slot["peak_rss_mb"] or 0.0, float(rss))
            st, en = rec.get("started_at"), rec.get("ended_at")
            if st and (slot["started_at"] is None or st < slot["started_at"]):
                slot["started_at"] = st
            if en and (slot["ended_at"] is None or en > slot["ended_at"]):
                slot["ended_at"] = en
    for tkey in sorted(manual_agg, key=lambda k: (tool_order(k), k)):
        rec = manual_agg[tkey]
        tname = NAMES.get(tkey, tkey)
        expanded.append({
            "unit": f"manual:{tname}",
            "stage": "manual",
            "status": "success",
            "execution": "computed",
            "elapsed_seconds": rec["elapsed_seconds"],
            "peak_rss_mb": rec["peak_rss_mb"],
            "started_at": rec["started_at"],
            "ended_at": rec["ended_at"],
        })
    return expanded


def _safe_json_for_script(obj) -> str:
    return (
        json.dumps(obj, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
        .replace("&", "\\u0026")
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


_RP_MAX_SAFE_INT = 9007199254740991
_RP_BUDGET_BYTES = 115_000
_GIB = 1073741824.0
_MIB = 1048576.0

_RP_KNOWN_FLAGS = {
    "drop": ("采样丢包", "Samples dropped", "tone-warn"),
    "scope_partial": ("采集范围部分覆盖", "Partial scope", "tone-warn"),
    "clock_gap": ("时钟间隙", "Clock gap", "tone-warn"),
    "counter_reset": ("计数器重置", "Counter reset", "tone-warn"),
    "observer_in_scope": ("含观测器开销", "Observer in scope", "tone-info"),
    "storage_timeout": ("存储扫描超时", "Storage timeout", "tone-warn"),
    "storage_stale": ("存储扫描过期", "Storage stale", "tone-warn"),
    "missing_boundary": ("阶段边界缺失", "Missing boundary", "tone-warn"),
    "retry": ("含失败重试", "Includes retries", "tone-info"),
    "cache_unknown": ("缓存状态未知", "Cache state unknown", "tone-neutral"),
    "in_run_shared": ("运行内共享缓存", "In-run shared cache", "tone-info"),
    "quota_mismatch": ("多调用配额不同", "Mixed quotas", "tone-warn"),
    "pre_delivery": ("交付前快照", "Pre-delivery snapshot", "tone-info"),
    "budget_limited": ("摘要模式（体积裁剪）", "Summary-only (budget limited)", "tone-warn"),
}

_RP_CUTOFF_LABELS = {
    "pre_delivery": ("交付前快照", "Pre-delivery", "tone-info"),
    "final": ("最终完整快照", "Final", "tone-ok"),
    "interrupted": ("中断截断", "Interrupted", "tone-warn"),
}

_RP_RUN_CLASS_LABELS = {
    "cold_verified": ("已验证冷启动", "Cold (verified)"),
    "fresh_unverified": ("新运行（未验证冷启动）", "Fresh (unverified)"),
    "resume": ("断点续跑", "Resumed"),
    "fork": ("分支派生", "Forked"),
    "mixed": ("混合调用", "Mixed"),
    "unknown": ("未知", "Unknown"),
}

_RP_CACHE_SCOPE_LABELS = {
    "none_verified": ("无缓存复用（已验证）", "None (verified)"),
    "in_run_shared": ("运行内共享", "In-run shared"),
    "prior_reuse": ("复用历史产物", "Prior reuse"),
    "mixed": ("混合", "Mixed"),
    "unknown": ("未知", "Unknown"),
}

_RP_QUOTA_SOURCE_LABELS = {
    "explicit": ("显式指定", "Explicit"),
    "allocation": ("调度分配", "Allocation"),
    "cgroup": ("cgroup 限制", "Cgroup"),
    "combined": ("综合取小", "Combined"),
    "unknown": ("未知", "Unknown"),
}

_RP_RSS_METER_LABELS = {
    "proc_cgroup_members": ("proc (cgroup 成员)", "proc (cgroup members)"),
    "proc_descendants": ("proc (进程树后代)", "proc (descendants)"),
    "unavailable": ("不可用", "Unavailable"),
}

_RP_CPU_METER_LABELS = {
    "cgroup2_usage": ("cgroup v2 cpu.stat", "cgroup v2 cpu.stat"),
    "cpuacct_usage": ("cgroup v1 cpuacct", "cgroup v1 cpuacct"),
    "proc_waited_estimate": ("proc 估算", "proc estimate"),
    "wait_endpoint": ("wait4 端点", "wait4 endpoint"),
    "unavailable": ("不可用", "Unavailable"),
}

_RP_STORAGE_BASIS_LABELS = {
    "allocated": ("已分配块 (st_blocks)", "Allocated (st_blocks)"),
    "logical": ("逻辑大小 (st_size)", "Logical (st_size)"),
    "unavailable": ("不可用", "Unavailable"),
}

_RP_ENTRY_LABELS = {
    "full": ("完整流程", "Full pipeline"),
    "prepared_plan": ("已准备计划执行", "Prepared-plan execution"),
    "gap_standalone": ("独立补洞", "Standalone gap"),
    "tel_standalone": ("独立端粒", "Standalone telomere"),
}

_RP_GROUPS = (
    ("prepare", "准备", "Prepare", "var(--ds-5)"),
    ("alignment", "比对", "Alignment", "var(--ds-0)"),
    ("q0", "挂载骨架", "Backbone", "var(--ds-2)"),
    ("lgz", "LGZ", "LGZ", "var(--ds-1)"),
    ("gap", "补洞", "Gap", "var(--gen-closed)"),
    ("tel", "端粒", "Telomere", "var(--ds-3)"),
    ("delivery", "交付", "Delivery", "var(--border-strong)"),
    ("parallel", "并行重叠", "Parallel", "var(--ds-4)"),
    ("other", "其他", "Other", "var(--text-muted)"),
)
_RP_GROUP_META = {k: (zh, en, col) for k, zh, en, col in _RP_GROUPS}

_RP_FILTER_PILLS = (
    ("all", "全部", "All"),
    ("prepare", "准备", "Prepare"),
    ("alignment", "比对", "Alignment"),
    ("q0", "挂载骨架", "Backbone"),
    ("lgz", "LGZ", "LGZ"),
    ("gap", "补洞", "Gap"),
    ("tel", "端粒", "Telomere"),
    ("delivery", "交付", "Delivery"),
    ("other", "其他", "Other"),
)

_RP_TOOL_ROWS = (
    ("lgz", "LGZ 流程", "LGZ workflow"),
    ("gap.degap", "DEGAP", "DEGAP"),
    ("gap.quartet", "QuarTeT", "QuarTeT"),
    ("gap.tgsgapcloser", "TGS-GapCloser", "TGS-GapCloser"),
    ("gap.lrgapcloser", "LR_GapCloser", "LR_GapCloser"),
    ("tel.telseeker", "TelSeeker", "TelSeeker"),
    ("tel.teloclip", "Teloclip", "Teloclip"),
    ("tel.telocomp", "TeloComp", "TeloComp"),
)

_RP_STATUS_LABELS = {
    "success": ("完成", "Success", "tone-ok"),
    "failed": ("失败", "Failed", "tone-err"),
    "interrupted": ("中断", "Interrupted", "tone-warn"),
    "skipped": ("跳过", "Skipped", "tone-neutral"),
    "not_requested": ("未请求", "Not requested", "tone-neutral"),
    "unknown": ("未知", "Unknown", "tone-neutral"),
}

_RP_EXEC_LABELS = {
    "computed": ("实际计算", "Computed"),
    "cache_reused": ("缓存复用", "Cache reused"),
    "mixed": ("混合", "Mixed"),
    "not_run": ("未运行", "Not run"),
    "unknown": ("未知", "Unknown"),
}

_RP_PRODUCT_LABELS = {
    "current": ("当前产物", "Current"),
    "superseded": ("已被替换", "Superseded"),
    "none": ("—", "—"),
}

_RP_QUALITY_LABELS = {
    "measured": ("实测", "Measured", "tone-ok"),
    "estimated": ("估算", "Estimated", "tone-info"),
    "partial": ("部分", "Partial", "tone-warn"),
    "unavailable": ("未采集", "Unavailable", "tone-neutral"),
}


def _rp_num(v):
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    f = float(v)
    return f if math.isfinite(f) else None


def _rp_nonneg(v):
    f = _rp_num(v)
    return f if (f is not None and f >= 0.0) else None


def _rp_int_nonneg(v):
    if isinstance(v, bool):
        return None
    if isinstance(v, int):
        return v if 0 <= v <= _RP_MAX_SAFE_INT else None
    if isinstance(v, float) and math.isfinite(v) and v >= 0.0 and v.is_integer():
        iv = int(v)
        return iv if iv <= _RP_MAX_SAFE_INT else None
    return None


def _rp_str(v):
    return v if isinstance(v, str) else None


def _rp_known_flags(raw):
    if not isinstance(raw, list):
        return []
    out = []
    seen = set()
    for code in raw:
        if isinstance(code, str) and code in _RP_KNOWN_FLAGS and code not in seen:
            seen.add(code)
            out.append(code)
    return out


def _rp_f(val: float) -> str:
    s = f"{val:.1f}"
    return s[:-2] if s.endswith(".0") else s


def _rp_i(val: float) -> str:
    return str(int(round(val)))


def _rp_dedup_pts(pts):
    """Collapse consecutive duplicate and collinear integer SVG points to keep paths lean."""
    out = []
    for x, y in pts:
        ix, iy = int(round(x)), int(round(y))
        if out and out[-1][0] == ix and out[-1][1] == iy:
            continue
        if len(out) >= 2:
            x0, y0 = out[-2]
            x1, y1 = out[-1]
            if (x1 - x0) * (iy - y1) == (y1 - y0) * (ix - x1) and (x1 - x0) * (ix - x1) >= 0 and (y1 - y0) * (iy - y1) >= 0:
                out[-1] = (ix, iy)
                continue
        out.append((ix, iy))
    return out


def _rp_path_d(ipts):
    if not ipts:
        return ""
    parts = [f"M{ipts[0][0]},{ipts[0][1]}"]
    px, py = ipts[0]
    for x, y in ipts[1:]:
        dx, dy = x - px, y - py
        if dy == 0:
            parts.append(f"h{dx}")
        elif dx == 0:
            parts.append(f"v{dy}")
        elif dy < 0:
            parts.append(f"l{dx}{dy}")
        else:
            parts.append(f"l{dx},{dy}")
        px, py = x, y
    return "".join(parts)


def _rp_compact_row(r):
    def _c(v, nd):
        if v is None:
            return None
        if v == 0:
            return 0
        if nd == 1:
            return int(round(v)) if v >= 1000 else round(v, 1)
        return round(v, 1) if v >= 10 else round(v, 2)

    t_s = r[1] / 1000.0
    t_val = int(t_s) if t_s.is_integer() else round(t_s, 3)
    out = [
        r[0],
        t_val,
        _c(r[2], 1),
        _c(r[3], 2),
        r[4],
        r[5],
        _c(r[6], 1),
        _c(r[7], 1),
    ]
    if all(v is None for v in out[2:]):
        return [r[0], t_val]
    while len(out) > 2 and out[-1] is None:
        out.pop()
    return out


def _rp_nice_max(val: float) -> float:
    if val <= 0.0:
        return 1.0
    mag = 10.0 ** math.floor(math.log10(val))
    norm = val / mag
    for step in (1.0, 1.2, 1.5, 2.0, 2.5, 3.0, 4.0, 5.0, 6.0, 8.0, 10.0):
        if step >= norm - 1e-9:
            return step * mag
    return 10.0 * mag


def _rp_fmt_dur(sec):
    v = _rp_nonneg(sec)
    if v is None:
        return None
    if v == 0.0:
        return "0s"
    if v >= 3600.0:
        h = int(v // 3600)
        m = int(round((v - h * 3600) / 60.0))
        if m == 60:
            h += 1
            m = 0
        return f"{h}h {m}m" if m else f"{h}h"
    if v >= 60.0:
        m = v / 60.0
        return f"{m:.0f}m" if m >= 100 else f"{m:.1f}m"
    return f"{v:.0f}s" if v >= 10 else f"{v:.1f}s"


def _rp_fmt_cpuh(sec):
    v = _rp_nonneg(sec)
    if v is None:
        return None
    if v == 0.0:
        return "0 CPU-h"
    h = v / 3600.0
    if h >= 100.0:
        return f"{h:.0f} CPU-h"
    if h >= 10.0:
        return f"{h:.1f} CPU-h"
    if h >= 0.1:
        return f"{h:.2f} CPU-h"
    return f"{h:.3f} CPU-h"


def _rp_fmt_hours_short(sec):
    v = _rp_nonneg(sec)
    if v is None:
        return None
    if v == 0.0:
        return "0h"
    h = v / 3600.0
    if h >= 100.0:
        return f"{h:.0f}h"
    if h >= 10.0:
        return f"{h:.1f}h"
    if h >= 0.01:
        return f"{h:.2f}h"
    return f"{h:.3f}h"


def _rp_fmt_gib(byte_val):
    v = _rp_nonneg(byte_val)
    if v is None:
        return None
    if v == 0.0:
        return "0 GiB"
    gib = v / _GIB
    if gib >= 100.0:
        return f"{gib:.1f} GiB"
    if gib >= 0.01:
        return f"{gib:.2f} GiB"
    mib = v / _MIB
    if mib >= 1.0:
        return f"{mib:.1f} MiB"
    return f"{mib:.2f} MiB"


def _rp_fmt_gib_num(gib_val):
    v = _rp_nonneg(gib_val)
    if v is None:
        return None
    if v == 0.0:
        return "0 GiB"
    if v >= 100.0:
        return f"{v:.1f} GiB"
    if v >= 10.0:
        return f"{v:.1f} GiB"
    return f"{v:.2f} GiB"


def _rp_fmt_cores(val):
    v = _rp_nonneg(val)
    if v is None:
        return None
    if v == 0.0:
        return "0"
    if v >= 10.0:
        return f"{v:.1f}"
    return f"{v:.2f}"


def _rp_fmt_pct(val):
    v = _rp_nonneg(val)
    if v is None:
        return None
    if v == 0.0:
        return "0%"
    return f"{v:.1f}%"


def _rp_bi(zh: str, en: str) -> str:
    return esc(en) if zh == en else bi(zh, en)


def _rp_not_recorded():
    return f'<span class="ov-rt-na">{bi("未记录", "Not recorded")}</span>'


def _rp_enum_bi(mapping, key, default_zh="未知", default_en="Unknown"):
    if isinstance(key, str) and key in mapping:
        info = mapping[key]
        return _rp_bi(info[0], info[1])
    if key is None or key == "":
        return _rp_not_recorded()
    return _rp_bi(default_zh, default_en)


def _is_valid_resource_profile_v1(rp) -> bool:
    if not isinstance(rp, dict):
        return False
    ver = rp.get("version")
    if isinstance(ver, bool) or ver != 1:
        return False
    if not isinstance(rp.get("environment"), dict) or not isinstance(rp.get("summary"), dict):
        return False
    cutoff = rp.get("cutoff")
    if cutoff is not None and not isinstance(cutoff, str):
        return False
    for list_key in ("segments", "bands", "tool_comparison", "flags"):
        val = rp.get(list_key)
        if val is not None and not isinstance(val, list):
            return False
    for dict_key in ("series", "unit_metrics"):
        val = rp.get(dict_key)
        if val is not None and not isinstance(val, dict):
            return False
    series = rp.get("series")
    if isinstance(series, dict):
        cols = series.get("columns")
        rows = series.get("rows")
        if cols is not None and not isinstance(cols, list):
            return False
        if rows is not None and not isinstance(rows, list):
            return False
    invs = rp["environment"].get("invocations")
    if invs is not None and not isinstance(invs, list):
        return False
    return True


def _rp_attempt_ordinal(attempt_id):
    if isinstance(attempt_id, str) and attempt_id.startswith("a") and attempt_id[1:].isdigit():
        return (0, int(attempt_id[1:]), attempt_id)
    return (1, 0, str(attempt_id or ""))


def _rp_collect_unit_rows(rp):
    um = rp.get("unit_metrics")
    if not isinstance(um, dict):
        return []
    rows = []
    for unit_id, attempts in um.items():
        if not isinstance(unit_id, str) or not isinstance(attempts, list):
            continue
        for rec in attempts:
            if not isinstance(rec, dict):
                continue
            seg = _rp_int_nonneg(rec.get("segment"))
            start_s = _rp_nonneg(rec.get("start_s"))
            end_s = _rp_nonneg(rec.get("end_s"))
            grp = _rp_str(rec.get("group")) or "other"
            if grp not in _RP_GROUP_META:
                grp = "other"
            rows.append({
                "unit_id": unit_id,
                "attempt_id": _rp_str(rec.get("attempt_id")) or "",
                "inv_id": _rp_str(rec.get("inv_id")) or "",
                "segment": seg,
                "group": grp,
                "status": _rp_str(rec.get("status")) or "unknown",
                "execution": _rp_str(rec.get("execution")) or "unknown",
                "product": _rp_str(rec.get("product")) or "none",
                "start_s": start_s,
                "end_s": end_s,
                "wall_s": _rp_nonneg(rec.get("wall_s")),
                "cpu_s": _rp_nonneg(rec.get("cpu_s")),
                "avg_cores": _rp_nonneg(rec.get("avg_cores")),
                "peak_cores": _rp_nonneg(rec.get("peak_cores")),
                "tree_peak_bytes": _rp_int_nonneg(rec.get("tree_peak_bytes")),
                "single_max_rss_bytes": _rp_int_nonneg(rec.get("single_max_rss_bytes")),
                "storage_peak_bytes": _rp_int_nonneg(rec.get("storage_peak_bytes")),
                "scratch_peak_bytes": _rp_int_nonneg(rec.get("scratch_peak_bytes")),
                "delivery_bytes": _rp_int_nonneg(rec.get("delivery_bytes")),
                "rss_meter": _rp_str(rec.get("rss_meter")) or "",
                "cpu_meter": _rp_str(rec.get("cpu_meter")) or "",
                "quality": _rp_str(rec.get("quality")) or "unavailable",
                "flags": _rp_known_flags(rec.get("flags")),
            })
    rows.sort(key=lambda r: (
        (0, r["segment"]) if r["segment"] is not None else (1, 0),
        (0, r["start_s"]) if r["start_s"] is not None else (1, 0.0),
        _rp_attempt_ordinal(r["attempt_id"]),
        r["unit_id"],
    ))
    return rows


def _rp_parse_series(rp):
    series = rp.get("series") if isinstance(rp.get("series"), dict) else {}
    cols = series.get("columns") if isinstance(series.get("columns"), list) else [
        "segment", "t_ms", "tree_mib", "cores", "threads", "procs", "workspace_mib", "scratch_mib"
    ]
    raw_rows = series.get("rows") if isinstance(series.get("rows"), list) else []
    cidx = {name: i for i, name in enumerate(cols) if isinstance(name, str)}

    def _get(row, name):
        i = cidx.get(name)
        if i is None or i >= len(row):
            return None
        return row[i]

    parsed = []
    for row in raw_rows:
        if not isinstance(row, (list, tuple)):
            continue
        seg = _rp_int_nonneg(_get(row, "segment"))
        t_ms = _rp_nonneg(_get(row, "t_ms"))
        if seg is None or t_ms is None:
            continue
        tree_mib = _rp_nonneg(_get(row, "tree_mib"))
        cores = _rp_nonneg(_get(row, "cores"))
        threads = _rp_int_nonneg(_get(row, "threads"))
        procs = _rp_int_nonneg(_get(row, "procs"))
        ws_mib = _rp_nonneg(_get(row, "workspace_mib"))
        sc_mib = _rp_nonneg(_get(row, "scratch_mib"))
        parsed.append([
            seg,
            int(round(t_ms)),
            round(tree_mib, 3) if tree_mib is not None else None,
            round(cores, 3) if cores is not None else None,
            threads,
            procs,
            round(ws_mib, 3) if ws_mib is not None else None,
            round(sc_mib, 3) if sc_mib is not None else None,
        ])
    return parsed


def _rp_svg_timeline(rp, parsed_rows, force_budget_limited=False):
    """Zone 2: Synchronized 3-track telemetry timeline SVG (viewBox 0 0 960 356)."""
    flags = set(_rp_known_flags(rp.get("flags")))
    if force_budget_limited:
        flags.add("budget_limited")
    segs = [s for s in (rp.get("segments") or []) if isinstance(s, dict)]
    bands = [b for b in (rp.get("bands") or []) if isinstance(b, dict)]
    env = rp.get("environment") or {}
    summary = rp.get("summary") or {}

    non_sep = [r for r in parsed_rows if any(v is not None for v in r[2:])]
    if "budget_limited" in flags or not non_sep:
        if "budget_limited" in flags:
            title = bi("摘要模式（受嵌入体积预算限制）", "Summary-only mode (size-budget limited)")
            desc = bi(
                f"当前运行包含大量采样或尝试记录（{len(segs)} 个分段，{len(bands)} 个阶段区间），为确保离线 HTML 体积可控已省略时间序列点，精确极值与阶段指标保留于上方 KPI 与下方明细表。",
                f"This run exceeds the inline HTML size budget ({len(segs)} segment(s), {len(bands)} stage band(s)); time-series points are omitted while exact extrema and stage summaries remain in the KPIs and table below.",
            )
        else:
            title = bi("暂无时间序列采样点", "No time-series samples recorded")
            desc = bi(
                "本次运行未包含可绘制的周期采样序列（例如仅采集了边界汇总或采样器不可用），已展示可用的配额、汇总 KPI 与阶段明细。",
                "No periodic telemetry samples were recorded for this profile (e.g., summary-only or meter unavailable). Known quota, KPIs, and stage details are shown above and below.",
            )
        fallback_html = (
            '<div class="ov-rt-empty-timeline" data-rt-empty-timeline="1">'
            f'<p class="ov-rt-empty-title">{title}</p>'
            f'<p class="ov-rt-empty-desc">{desc}</p>'
            "</div>"
        )
        return fallback_html, [0.0, 1.0, 1.0, 1.0, 1.0, 1.0], []

    W, H = 960, 356
    PL, PR = 78.0, 22.0
    PW = W - PL - PR  # 860.0
    MEM_T, MEM_B = 34.0, 108.0
    CPU_T, CPU_B = 139.0, 213.0
    DSK_T, DSK_B = 244.0, 318.0
    TH = 74.0

    # Time domain across segments, bands, and series points
    t_vals = [r[1] / 1000.0 for r in parsed_rows]
    for s in segs:
        for k in ("start_s", "end_s"):
            v = _rp_nonneg(s.get(k))
            if v is not None:
                t_vals.append(v)
    for b in bands:
        for k in ("start_s", "end_s"):
            v = _rp_nonneg(b.get(k))
            if v is not None:
                t_vals.append(v)
    t_min = min(t_vals) if t_vals else 0.0
    t_max = max(t_vals) if t_vals else 1.0
    if t_max <= t_min:
        t_max = t_min + 1.0
    t_span = t_max - t_min

    def tx(t_s):
        return PL + PW * max(0.0, min(1.0, (t_s - t_min) / t_span))

    # Y scales: Memory (GiB), CPU (cores), Threads (count), Storage (GiB)
    mem_lim = _rp_nonneg(env.get("memory_limit_gib"))
    mem_obs = [r[2] / 1024.0 for r in non_sep if r[2] is not None]
    sum_mem_gib = (_rp_nonneg(summary.get("tree_peak_bytes")) or 0.0) / _GIB
    max_mem_raw = max([0.0, *mem_obs, sum_mem_gib, mem_lim or 0.0])
    y_max_mem = _rp_nice_max(max_mem_raw * 1.12 if max_mem_raw > 0 else 1.0)

    req_thr = _rp_nonneg(env.get("requested_threads"))
    eff_cpu = _rp_nonneg(env.get("effective_cpu_limit"))
    cpu_obs = [r[3] for r in non_sep if r[3] is not None]
    sum_peak_cores = _rp_nonneg(summary.get("peak_cores")) or 0.0
    max_cpu_raw = max([0.0, *cpu_obs, sum_peak_cores, req_thr or 0.0, eff_cpu or 0.0])
    y_max_cpu = _rp_nice_max(max_cpu_raw * 1.12 if max_cpu_raw > 0 else 1.0)

    thr_obs = [r[4] for r in non_sep if r[4] is not None]
    max_thr_raw = max([0, *thr_obs])
    y_max_thr = _rp_nice_max(max_thr_raw * 1.12 if max_thr_raw > 0 else 1.0)

    dsk_obs = [(r[6] + r[7]) / 1024.0 for r in non_sep if r[6] is not None and r[7] is not None]
    sum_dsk_gib = (_rp_nonneg(summary.get("storage_peak_bytes")) or 0.0) / _GIB
    max_dsk_raw = max([0.0, *dsk_obs, sum_dsk_gib])
    y_max_dsk = _rp_nice_max(max_dsk_raw * 1.12 if max_dsk_raw > 0 else 1.0)

    def y_mem(gib):
        return MEM_B - TH * max(0.0, min(1.0, gib / y_max_mem))

    def y_cpu(c):
        return CPU_B - TH * max(0.0, min(1.0, c / y_max_cpu))

    def y_thr(n):
        return CPU_B - TH * max(0.0, min(1.0, n / y_max_thr))

    def y_dsk(gib):
        return DSK_B - TH * max(0.0, min(1.0, gib / y_max_dsk))

    is_concat = any((s.get("axis") == "active_concatenated") for s in segs)

    svg = [
        f'<svg class="ov-svg ov-rt-timeline-svg" data-rt-svg="1" viewBox="0 0 {W} {H}" '
        'role="img" tabindex="0" aria-label="Synchronized 3-track resource telemetry timeline">',
        "<defs>"
        '<pattern id="ov-rt-hatch-par" width="6" height="6" patternUnits="userSpaceOnUse" patternTransform="rotate(45)">'
        '<line x1="0" y1="0" x2="0" y2="6" stroke="var(--ds-4)" stroke-width="1.5" stroke-opacity=".35"/></pattern>'
        "</defs>",
    ]

    # Stage background bands behind all 3 tracks (1 rect per band + 2 gutter masks)
    present_groups = []
    band_rects = []
    for b in bands:
        bs = _rp_nonneg(b.get("start_s"))
        be = _rp_nonneg(b.get("end_s"))
        if bs is None or be is None or be <= bs:
            continue
        grp = _rp_str(b.get("group")) or "other"
        if grp not in _RP_GROUP_META:
            grp = "other"
        if grp not in present_groups:
            present_groups.append(grp)
        col = _RP_GROUP_META[grp][2]
        bx0, bx1 = tx(bs), tx(be)
        bw = max(1.0, bx1 - bx0)
        band_rects.append(f'<rect x="{_rp_i(bx0)}" y="34" width="{_rp_i(bw)}" height="284" fill="{col}"/>')
        if grp == "parallel":
            band_rects.append(f'<rect x="{_rp_i(bx0)}" y="34" width="{_rp_i(bw)}" height="284" fill="url(#ov-rt-hatch-par)" fill-opacity="1"/>')
    if band_rects:
        svg.append(f'<g fill-opacity=".09">{"".join(band_rects)}</g>')

    # Inter-segment gap visual markers (when multiple segments have non-contiguous bounds)
    if len(segs) >= 2:
        sorted_segs = sorted(
            [s for s in segs if _rp_nonneg(s.get("start_s")) is not None and _rp_nonneg(s.get("end_s")) is not None],
            key=lambda s: float(s["start_s"]),
        )
        for i in range(len(sorted_segs) - 1):
            g0 = float(sorted_segs[i]["end_s"])
            g1 = float(sorted_segs[i + 1]["start_s"])
            if g1 > g0 + 1e-6:
                gx0, gx1 = tx(g0), tx(g1)
                svg.append(f'<rect x="{_rp_i(gx0)}" y="34" width="{_rp_i(max(2.0, gx1 - gx0))}" height="284" fill="var(--surface-subtle)" fill-opacity=".8"/>')

    # Clean gutter masks between the 3 tracks + track borders
    svg.append('<rect x="77" y="108.5" width="862" height="30" fill="var(--surface-panel)"/>')
    svg.append('<rect x="77" y="213.5" width="862" height="30" fill="var(--surface-panel)"/>')
    for t_top, zh_lbl, en_lbl, unit_lbl in (
        (MEM_T, "进程树 RSS", "Tree RSS", "GiB"),
        (CPU_T, "等效核心", "Eff. Cores", "cores"),
        (DSK_T, "观测存储", "Storage", "GiB"),
    ):
        svg.append(f'<rect x="78" y="{int(t_top)}" width="860" height="74" fill="none" stroke="var(--border-subtle)" stroke-width=".8"/>')
        svg.append(f'<text x="78" y="{int(t_top - 6)}" class="ov-rt-track-title t-zh">{esc(zh_lbl)} ({esc(unit_lbl)})</text>')
        svg.append(f'<text x="78" y="{int(t_top - 6)}" class="ov-rt-track-title t-en">{esc(en_lbl)} ({esc(unit_lbl)})</text>')

    # Horizontal gridlines & left Y ticks for all 3 tracks
    for t_top, t_bot, ymax, fmt_fn in (
        (MEM_T, MEM_B, y_max_mem, lambda v: f"{v:.0f}" if v >= 10 else f"{v:.1f}"),
        (CPU_T, CPU_B, y_max_cpu, lambda v: f"{v:.0f}" if v >= 10 else f"{v:.1f}"),
        (DSK_T, DSK_B, y_max_dsk, lambda v: f"{v:.0f}" if v >= 10 else f"{v:.1f}"),
    ):
        for frac in (0.0, 0.5, 1.0):
            val = ymax * frac
            yy = t_bot - TH * frac
            if frac > 0:
                svg.append(f'<line class="rt-grid" x1="78" y1="{_rp_i(yy)}" x2="938" y2="{_rp_i(yy)}"/>')
            lbl = "0" if frac == 0 else fmt_fn(val)
            svg.append(f'<text x="72" y="{_rp_i(yy + 3)}" text-anchor="end" class="ov-ax-txt">{esc(lbl)}</text>')

    # Helper to split continuous runs per track (never across segment changes or all-null separator rows)
    def _split_scalar_runs(col_idx, scale_div=1.0):
        runs = []
        cur = []
        prev_seg = None
        for r in parsed_rows:
            is_sep = all(v is None for v in r[2:])
            seg = r[0]
            val = r[col_idx]
            if is_sep or (prev_seg is not None and seg != prev_seg):
                if cur:
                    runs.append(cur)
                    cur = []
            prev_seg = seg
            if is_sep:
                continue
            if val is None:
                if cur:
                    runs.append(cur)
                    cur = []
                continue
            cur.append((r[1] / 1000.0, float(val) / scale_div))
        if cur:
            runs.append(cur)
        return runs

    # Track 1: Memory (Tree RSS line + JS-hydrated area, quota dashed line, earliest peak callout)
    mem_runs = _split_scalar_runs(2, 1024.0)
    for run in mem_runs:
        if len(run) == 1:
            px, py = tx(run[0][0]), y_mem(run[0][1])
            svg.append(f'<circle cx="{_rp_i(px)}" cy="{_rp_i(py)}" r="2.6" fill="var(--ds-0)"/>')
        else:
            ipts = _rp_dedup_pts([(tx(t), y_mem(v)) for t, v in run])
            if len(ipts) == 1:
                svg.append(f'<circle cx="{ipts[0][0]}" cy="{ipts[0][1]}" r="2.6" fill="var(--ds-0)"/>')
            else:
                line_d = _rp_path_d(ipts)
                svg.append(f'<path class="ov-rt-area is-mem" data-rt-area="1" data-base="{int(MEM_B)}" data-x0="{ipts[0][0]}"/>')
                svg.append(f'<path class="ov-rt-line is-mem" data-rt-line="1" d="{line_d}"/>')

    if mem_lim is not None and mem_lim > 0:
        qy = y_mem(mem_lim)
        svg.append(
            f'<line x1="{_rp_i(PL)}" y1="{_rp_f(qy)}" x2="{_rp_i(PL + PW)}" y2="{_rp_f(qy)}" '
            'stroke="var(--accent)" stroke-width="1.15" stroke-dasharray="5 3" data-rt-mem-quota="1"/>'
        )
        svg.append(
            f'<text x="{_rp_i(PL + PW - 4)}" y="{_rp_f(max(MEM_T + 10, qy - 3))}" text-anchor="end" class="ov-rt-quota-lbl">'
            f'Quota {esc(_rp_fmt_gib_num(mem_lim))}</text>'
        )

    # Earliest memory peak callout
    if mem_obs:
        best_t, best_gib = None, -1.0
        for r in non_sep:
            if r[2] is not None:
                g = r[2] / 1024.0
                if g > best_gib:
                    best_gib = g
                    best_t = r[1] / 1000.0
        if best_t is not None and best_gib >= 0.0:
            px, py = tx(best_t), y_mem(best_gib)
            anchor = "end" if px > PL + PW * 0.78 else "start"
            lx = px - 6 if anchor == "end" else px + 6
            ly = max(MEM_T + 10, py - 4)
            svg.append(f'<circle cx="{_rp_f(px)}" cy="{_rp_f(py)}" r="3.2" fill="var(--ds-0)" stroke="var(--surface-panel)" stroke-width="1.3"/>')
            svg.append(
                f'<text x="{_rp_f(lx)}" y="{_rp_f(ly)}" text-anchor="{anchor}" class="ov-rt-peak-lbl">'
                f'Peak {esc(_rp_fmt_gib_num(best_gib))}</text>'
            )

    # Track 2: CPU effective cores + requested/effective quota + toggleable live OS threads
    cpu_runs = _split_scalar_runs(3, 1.0)
    for run in cpu_runs:
        if len(run) == 1:
            px, py = tx(run[0][0]), y_cpu(run[0][1])
            svg.append(f'<circle cx="{_rp_i(px)}" cy="{_rp_i(py)}" r="2.6" fill="var(--ds-1)"/>')
        else:
            ipts = _rp_dedup_pts([(tx(t), y_cpu(v)) for t, v in run])
            if len(ipts) == 1:
                svg.append(f'<circle cx="{ipts[0][0]}" cy="{ipts[0][1]}" r="2.6" fill="var(--ds-1)"/>')
            else:
                line_d = _rp_path_d(ipts)
                svg.append(f'<path class="ov-rt-area is-cpu" data-rt-area="1" data-base="{int(CPU_B)}" data-x0="{ipts[0][0]}"/>')
                svg.append(f'<path class="ov-rt-line is-cpu" data-rt-line="1" d="{line_d}"/>')

    if req_thr is not None and req_thr > 0:
        qy = y_cpu(req_thr)
        svg.append(
            f'<line x1="{_rp_i(PL)}" y1="{_rp_f(qy)}" x2="{_rp_i(PL + PW)}" y2="{_rp_f(qy)}" '
            'stroke="var(--accent)" stroke-width="1.15" stroke-dasharray="2 3" data-rt-cpu-quota="1"/>'
        )
        req_lbl = f"Req {int(req_thr) if req_thr.is_integer() else req_thr:.4g}C"
        svg.append(
            f'<text x="{_rp_i(PL + PW - 4)}" y="{_rp_f(max(CPU_T + 10, qy - 3))}" text-anchor="end" class="ov-rt-quota-lbl">{esc(req_lbl)}</text>'
        )
    if eff_cpu is not None and eff_cpu > 0 and (req_thr is None or abs(eff_cpu - req_thr) > 1e-6):
        ey = y_cpu(eff_cpu)
        svg.append(
            f'<line x1="{_rp_i(PL)}" y1="{_rp_f(ey)}" x2="{_rp_i(PL + PW)}" y2="{_rp_f(ey)}" '
            'stroke="var(--ds-3)" stroke-width="1" stroke-dasharray="5 2 1.5 2"/>'
        )
        eff_lbl = f"Eff ≤ {_rp_fmt_cores(eff_cpu)}C"
        svg.append(
            f'<text x="{_rp_i(PL + 6)}" y="{_rp_f(max(CPU_T + 10, ey - 3))}" text-anchor="start" class="ov-rt-quota-lbl">{esc(eff_lbl)}</text>'
        )

    # Toggleable Live OS Threads secondary count axis overlay (hidden by default; hydrated from embedded JSON when toggled)
    thr_runs = _split_scalar_runs(4, 1.0)
    has_threads = bool(thr_runs)
    if has_threads:
        svg.append('<g class="ov-rt-threads-layer" data-rt-threads-layer="1">')
        if len(parsed_rows) <= 120:
            for run in thr_runs:
                if len(run) == 1:
                    svg.append(f'<circle cx="{_rp_i(tx(run[0][0]))}" cy="{_rp_i(y_thr(run[0][1]))}" r="2" fill="var(--ds-4)"/>')
                else:
                    ipts = _rp_dedup_pts([(tx(t), y_thr(v)) for t, v in run])
                    if len(ipts) == 1:
                        svg.append(f'<circle cx="{ipts[0][0]}" cy="{ipts[0][1]}" r="2" fill="var(--ds-4)"/>')
                    else:
                        svg.append(f'<path class="ov-rt-thr-line" d="{_rp_path_d(ipts)}"/>')
        else:
            svg.append('<path class="ov-rt-thr-line" data-rt-thr-path="1"/>')
        svg.append(f'<text x="934" y="149" text-anchor="end" class="ov-rt-thr-ax">{int(round(y_max_thr))} thr</text>')
        svg.append('<text x="934" y="210" text-anchor="end" class="ov-rt-thr-ax">0 thr</text>')
        svg.append("</g>")

    # Track 3: Storage stacked step areas (paired complete scans ONLY; workspace then scratch; NO quota line)
    dsk_runs = []
    cur_dsk = []
    prev_seg = None
    for r in parsed_rows:
        is_sep = all(v is None for v in r[2:])
        seg = r[0]
        ws, sc = r[6], r[7]
        if is_sep or (prev_seg is not None and seg != prev_seg):
            if cur_dsk:
                dsk_runs.append(cur_dsk)
                cur_dsk = []
        prev_seg = seg
        if is_sep:
            continue
        if ws is not None and sc is not None:
            cur_dsk.append((r[1] / 1000.0, ws / 1024.0, sc / 1024.0))
        elif (ws is None) != (sc is None):
            # Incomplete/partial scan breaks continuous storage run
            if cur_dsk:
                dsk_runs.append(cur_dsk)
                cur_dsk = []
    if cur_dsk:
        dsk_runs.append(cur_dsk)

    for run in dsk_runs:
        if len(run) == 1:
            t0, ws0, sc0 = run[0]
            px = tx(t0)
            y_ws = y_dsk(ws0)
            y_tot = y_dsk(ws0 + sc0)
            svg.append(f'<circle cx="{_rp_f(px)}" cy="{_rp_f(y_ws)}" r="2.6" fill="var(--ds-2)"/>')
            if sc0 > 0:
                svg.append(f'<circle cx="{_rp_f(px)}" cy="{_rp_f(y_tot)}" r="2.6" fill="var(--ds-3)"/>')
        else:
            # Step-after workspace polygon (bottom = DSK_B, top = y_ws)
            ws_top = []
            tot_top = []
            for idx, (t, ws, sc) in enumerate(run):
                x = tx(t)
                yw = y_dsk(ws)
                yt = y_dsk(ws + sc)
                if idx > 0:
                    ws_top.append((x, ws_top[-1][1]))
                    tot_top.append((x, tot_top[-1][1]))
                ws_top.append((x, yw))
                tot_top.append((x, yt))
            ws_pts = _rp_dedup_pts(ws_top)
            tot_pts = _rp_dedup_pts(tot_top)
            ws_line = _rp_path_d(ws_pts)
            tot_line = _rp_path_d(tot_pts)
            rev_ws = list(reversed(ws_pts))
            sc_tail = _rp_path_d(rev_ws)[1:]  # skip leading M -> prepend L
            sc_area = f"{tot_line}L{sc_tail}Z"
            svg.append(f'<path class="ov-rt-area is-ws" data-rt-area="1" data-base="{int(DSK_B)}" data-x0="{ws_pts[0][0]}"/>')
            svg.append(f'<path class="ov-rt-line is-ws" data-rt-line="1" d="{ws_line}"/>')
            svg.append(f'<path class="ov-rt-area is-sc" d="{sc_area}"/>')
            svg.append(f'<path class="ov-rt-line is-sc" d="{tot_line}"/>')
            # Sparse scan markers
            step_m = max(1, len(run) // 24)
            for idx in range(0, len(run), step_m):
                t, ws, sc = run[idx]
                svg.append(f'<circle class="rt-dm" cx="{_rp_i(tx(t))}" cy="{_rp_i(y_dsk(ws + sc))}" r="2"/>')

    # Shared X-axis at y=330
    svg.append(f'<line x1="{_rp_f(PL)}" y1="330" x2="{_rp_f(PL + PW)}" y2="330" stroke="var(--border-default)" stroke-width=".9"/>')
    for i in range(6):
        frac = i / 5.0
        gx = PL + PW * frac
        tv = t_min + t_span * frac
        anchor = "start" if i == 0 else ("end" if i == 5 else "middle")
        svg.append(f'<line x1="{_rp_f(gx)}" y1="326" x2="{_rp_f(gx)}" y2="331" stroke="var(--border-default)" stroke-width=".9"/>')
        lbl = "0s" if tv <= 0.0 else (_rp_fmt_dur(tv) or "0s")
        svg.append(f'<text x="{_rp_f(gx)}" y="341" text-anchor="{anchor}" class="ov-ax-txt">{esc(lbl)}</text>')

    ax_zh = "活跃运行时间（已省略调用间隔）" if is_concat else "经过时间"
    ax_en = "Active time (inter-job gaps omitted)" if is_concat else "Elapsed time"
    svg.append(f'<text x="{_rp_f(PL + PW / 2)}" y="353" text-anchor="middle" class="ov-leg-txt t-zh">{esc(ax_zh)}</text>')
    svg.append(f'<text x="{_rp_f(PL + PW / 2)}" y="353" text-anchor="middle" class="ov-leg-txt t-en">{esc(ax_en)}</text>')

    # Pre-rendered interactive crosshair elements (mutated by JS without createElementNS)
    svg.append(
        '<g class="ov-rt-xhair-g">'
        f'<line class="ov-rt-xhair" data-rt-xhair-line="1" x1="{_rp_f(PL)}" y1="{_rp_f(MEM_T)}" x2="{_rp_f(PL)}" y2="{_rp_f(DSK_B)}" visibility="hidden"/>'
        '<circle class="ov-rt-xpt is-mem" data-rt-xpt="mem" cx="78" cy="108" r="3.4" visibility="hidden"/>'
        '<circle class="ov-rt-xpt is-cpu" data-rt-xpt="cpu" cx="78" cy="213" r="3.4" visibility="hidden"/>'
        '<circle class="ov-rt-xpt is-thr" data-rt-xpt="thr" cx="78" cy="213" r="2.6" visibility="hidden"/>'
        '<circle class="ov-rt-xpt is-dsk" data-rt-xpt="dsk" cx="78" cy="318" r="3.4" visibility="hidden"/>'
        f'<rect class="ov-rt-hit" data-rt-hit="1" x="{_rp_f(PL)}" y="{_rp_f(MEM_T)}" width="{_rp_f(PW)}" height="{_rp_f(DSK_B - MEM_T)}" fill="transparent"/>'
        "</g>"
    )
    svg.append("</svg>")

    # Compact stage group legend + series key + controls
    leg_bits = []
    for grp in present_groups:
        zh, en, col = _RP_GROUP_META[grp]
        sw_cls = "ov-rt-swatch is-hatch" if grp == "parallel" else "ov-rt-swatch"
        leg_bits.append(f'<span class="ov-rt-leg-item"><i class="{sw_cls}" style="background:{col}"></i>{bi(zh, en)}</span>')
    leg_bits.append(f'<span class="ov-rt-leg-item"><i class="ov-rt-swatch is-solid" style="background:var(--ds-2)"></i>{bi("工作区", "Workspace")}</span>')
    leg_bits.append(f'<span class="ov-rt-leg-item"><i class="ov-rt-swatch is-solid" style="background:var(--ds-3)"></i>{bi("临时目录", "Scratch")}</span>')

    thr_btn = ""
    if has_threads:
        thr_btn = (
            '<button type="button" class="ov-rt-toggle-btn" data-rt-toggle-threads="1" aria-pressed="false">'
            + bi("叠加活跃 OS 线程数", "Overlay live OS threads")
            + "</button>"
        )

    readout_hint = bi(
        "悬停或使用 ←/→ 键查看各时刻采样值（不跨间隔吸附）",
        "Hover or use ←/→ keys to inspect observations (no snapping across gaps)",
    )
    html_block = (
        '<div class="ov-rt-tl-bar">'
        f'<div class="ov-rt-leg">{"".join(leg_bits)}</div>'
        f'<div class="ov-rt-tl-ctrls">{thr_btn}</div>'
        "</div>"
        f'<div class="ov-rt-readout" data-rt-readout="1" aria-live="polite">{readout_hint}</div>'
        f'<div class="ov-rt-plot-wrap"><div class="ov-rt-plot-inner">{"".join(svg)}</div></div>'
    )
    geom = [round(t_min, 3), round(t_max, 3), round(y_max_mem, 4), round(y_max_cpu, 4), round(y_max_thr, 2), round(y_max_dsk, 4)]
    return html_block, geom, parsed_rows


def _rp_tool_reason(tid, rec, unit_rows):
    """Derive concise bilingual reason when a tool comparison metric is absent."""
    matching = [u for u in unit_rows if u["unit_id"] == tid]
    if tid == "lgz":
        matching = [u for u in unit_rows if u["group"] in ("alignment", "q0", "lgz")]
    if matching:
        statuses = {u["status"] for u in matching}
        execs = {u["execution"] for u in matching}
        if statuses == {"not_requested"}:
            return ("未请求", "not requested")
        if statuses == {"skipped"} or execs == {"not_run"}:
            return ("已跳过", "skipped")
        if execs == {"cache_reused"}:
            return ("缓存复用", "cached")
        if "failed" in statuses and "success" not in statuses:
            return ("失败", "failed")
    if isinstance(rec, dict):
        q = rec.get("quality")
        if q == "unavailable":
            return ("未采集", "unavailable")
    return ("未运行/未记录", "not recorded")


def _rp_svg_tool_comparisons(rp, unit_rows):
    """Zone 3: Dual side-by-side tool comparison SVGs (viewBox 0 0 464 276 each)."""
    raw_tc = rp.get("tool_comparison") if isinstance(rp.get("tool_comparison"), list) else []
    tc_map = {}
    for row in raw_tc:
        if isinstance(row, dict) and isinstance(row.get("id"), str):
            tc_map[row["id"]] = row

    rows = []
    for tid, zh, en in _RP_TOOL_ROWS:
        rec = tc_map.get(tid) or {}
        wall_s = _rp_nonneg(rec.get("wall_s"))
        cpu_s = _rp_nonneg(rec.get("cpu_s"))
        rss_b = _rp_nonneg(rec.get("tree_peak_bytes"))
        dsk_b = _rp_nonneg(rec.get("storage_peak_bytes"))
        r_zh, r_en = _rp_tool_reason(tid, rec, unit_rows)
        rows.append({
            "id": tid, "zh": zh, "en": en,
            "wall_h": wall_s / 3600.0 if wall_s is not None else None,
            "cpu_h": cpu_s / 3600.0 if cpu_s is not None else None,
            "wall_s": wall_s, "cpu_s": cpu_s,
            "rss_gib": rss_b / _GIB if rss_b is not None else None,
            "dsk_gib": dsk_b / _GIB if dsk_b is not None else None,
            "rss_b": rss_b, "dsk_b": dsk_b,
            "reason_zh": r_zh, "reason_en": r_en,
        })

    W, H = 464, 276
    LX, PX, PW = 100.0, 106.0, 266.0
    ROW_Y0, ROW_H = 30.0, 27.0
    AX_Y = 250.0

    def _build_panel(panel_id, aria_lbl, k1, k2, cls1, cls2, col1, col2, pat_id, leg1_zh, leg1_en, leg2_zh, leg2_en, unit_sfx, fmt_v):
        vals = [r[k] for r in rows for k in (k1, k2) if r[k] is not None]
        vmax = _rp_nice_max(max(vals) * 1.12 if vals and max(vals) > 0 else 1.0)
        svg = [
            f'<svg class="ov-svg ov-rt-cmp-svg" viewBox="0 0 {W} {H}" role="img" aria-label="{esc(aria_lbl)}">',
            "<defs>"
            f'<pattern id="{pat_id}" width="5" height="5" patternUnits="userSpaceOnUse" patternTransform="rotate(45)">'
            f'<rect width="5" height="5" fill="{col2}" fill-opacity=".28"/>'
            f'<line x1="0" y1="0" x2="0" y2="5" stroke="{col2}" stroke-width="2.2"/></pattern>'
            "</defs>",
            f'<g transform="translate({int(PX)},14)">'
            f'<rect x="0" y="-6.5" width="9" height="7" rx="1.5" class="{cls1}"/>'
            f'<text x="13" y="0" class="ov-leg-txt t-zh">{esc(leg1_zh)}</text>'
            f'<text x="13" y="0" class="ov-leg-txt t-en">{esc(leg1_en)}</text>'
            f'<rect x="112" y="-6.5" width="9" height="7" rx="1.5" class="{cls2}"/>'
            f'<text x="125" y="0" class="ov-leg-txt t-zh">{esc(leg2_zh)}</text>'
            f'<text x="125" y="0" class="ov-leg-txt t-en">{esc(leg2_en)}</text>'
            "</g>",
        ]
        for i in range(5):
            frac = i / 4.0
            gx = PX + PW * frac
            val = vmax * frac
            lcls = 'rt-ax' if i == 0 else 'rt-grid'
            svg.append(f'<line class="{lcls}" x1="{_rp_i(gx)}" y1="26" x2="{_rp_i(gx)}" y2="250"/>')
            tlbl = "0" if i == 0 else (f"{val:.0f}{unit_sfx}" if val >= 10 else f"{val:.1f}{unit_sfx}")
            svg.append(f'<text x="{_rp_i(gx)}" y="264" text-anchor="{"start" if i == 0 else ("end" if i == 4 else "middle")}" class="ov-ax-txt">{esc(tlbl)}</text>')

        lbl_els = []
        row_els = []
        for idx, r in enumerate(rows):
            y = int(ROW_Y0 + idx * ROW_H)
            if r["zh"] != r["en"]:
                lbl_els.append(f'<text x="100" y="{y + 14}" class="t-zh">{esc(r["zh"])}</text><text x="100" y="{y + 14}" class="t-en">{esc(r["en"])}</text>')
            else:
                lbl_els.append(f'<text x="100" y="{y + 14}">{esc(r["en"])}</text>')

            v1, v2 = r[k1], r[k2]
            if v1 is None and v2 is None:
                row_els.append(f'<text x="110" y="{y + 14}" class="ov-rt-cmp-miss t-zh">— ({esc(r["reason_zh"])})</text><text x="110" y="{y + 14}" class="ov-rt-cmp-miss t-en">— ({esc(r["reason_en"])})</text>')
                continue

            s1 = fmt_v(v1) if v1 is not None else "—"
            s2 = fmt_v(v2) if v2 is not None else "—"
            b1 = f'<rect x="106" y="{y + 3}" width="{2 if v1 == 0.0 else max(3, int(round(PW * min(1.0, v1 / vmax))))}" height="8" class="{cls1}"/>' if v1 is not None else ""
            b2 = f'<rect x="106" y="{y + 12}" width="{2 if v2 == 0.0 else max(3, int(round(PW * min(1.0, v2 / vmax))))}" height="8" class="{cls2}"/>' if v2 is not None else ""
            row_els.append(f'<g><title>{esc(r["en"])}: {esc(s1)} / {esc(s2)}</title>{b1}{b2}<text x="378" y="{y + 14}">{esc(s1)} / {esc(s2)}</text></g>')
        svg.append(f'<g class="rt-cl">{"".join(lbl_els)}</g><g class="ov-bar-val">{"".join(row_els)}</g>')

        svg.append("</svg>")
        return "".join(svg)

    def _fmt_h(v):
        if v == 0.0:
            return "0h"
        return f"{v:.1f}h" if v >= 10 else (f"{v:.2f}h" if v >= 0.01 else f"{v:.3f}h")

    def _fmt_g(v):
        if v == 0.0:
            return "0G"
        return f"{v:.1f}G" if v >= 10 else f"{v:.2f}G"

    svg_time = _build_panel(
        "time", "Tool wall and CPU time comparison",
        "wall_h", "cpu_h", "rt-c1", "rt-c2", "var(--ds-0)", "var(--ds-1)", "ov-rt-pat-cpu",
        "实际耗时 (h)", "Wall (h)", "CPU 时间 (h)", "CPU (h)", "h", _fmt_h,
    )
    svg_res = _build_panel(
        "res", "Tool peak RSS and observed storage comparison",
        "rss_gib", "dsk_gib", "rt-r1", "rt-r2", "var(--ds-2)", "var(--ds-3)", "ov-rt-pat-dsk",
        "树 RSS 峰值 (GiB)", "Peak RSS (GiB)", "观测存储峰值 (GiB)", "Peak disk (GiB)", "G", _fmt_g,
    )
    footnote = (
        '<p class="ov-rt-cmp-note">'
        + bi(
            "注：存储峰值为各阶段运行期间观测到的绝对占用（含既有工作区），并非该工具的增量磁盘需求。",
            "Note: Peak storage is the absolute observed workspace + scratch footprint while running (includes preexisting workspace), not incremental disk demand.",
        )
        + "</p>"
    )
    return (
        '<div class="ov-rt-cmp-grid">'
        f'<article class="ov-chart-card"><div class="ov-chart-head"><h4>{bi("实际耗时与 CPU 时间", "Wall and CPU time")}</h4>'
        f'<span class="ov-chart-meta">{bi("小时 (h)", "Hours (h)")}</span></div>{svg_time}</article>'
        f'<article class="ov-chart-card"><div class="ov-chart-head"><h4>{bi("内存与存储峰值", "Peak RSS and storage")}</h4>'
        f'<span class="ov-chart-meta">GiB</span></div>{svg_res}{footnote}</article>'
        "</div>"
    )


def _rp_legacy_manual_section(vm):
    """Render separately-labeled legacy manual history when present."""
    manual_batches = (vm.get("manual_summary") or {}).get("batches") or []
    agg = {}
    for b in manual_batches:
        tt = b.get("tool_timing") if isinstance(b, dict) else None
        if not isinstance(tt, dict):
            continue
        for tkey, rec in tt.items():
            if not isinstance(rec, dict):
                continue
            sec = rec.get("elapsed_seconds")
            rss = rec.get("peak_rss_mb")
            if sec is None and rss is None:
                continue
            slot = agg.setdefault(tkey, {"elapsed_seconds": 0.0, "peak_rss_mb": None})
            if sec is None:
                slot["elapsed_seconds"] = None
            elif slot["elapsed_seconds"] is not None:
                slot["elapsed_seconds"] = round(slot["elapsed_seconds"] + float(sec), 3)
            if rss is not None and float(rss) > 0:
                slot["peak_rss_mb"] = max(slot["peak_rss_mb"] or 0.0, float(rss))
    if not agg:
        return ""
    rows = []
    for tkey in sorted(agg, key=lambda k: (tool_order(k), k)):
        rec = agg[tkey]
        tname = NAMES.get(tkey, tkey)
        dur = _rp_fmt_dur(rec["elapsed_seconds"]) if rec["elapsed_seconds"] is not None else "—"
        rss = _fmt_mem(rec["peak_rss_mb"])
        rows.append(
            f'<tr><th scope="row"><code>manual:{esc(tname)}</code></th>'
            f'<td class="numeric">{esc(dur)}</td><td class="numeric">{esc(rss)}</td></tr>'
        )
    return (
        '<details class="ov-rt-manual-hist">'
        f'<summary>{bi("历史手动精修记录（不计入自动性能对比与 CSV）", "Legacy manual refinement history (excluded from automated comparisons & CSV)")} ({len(rows)})</summary>'
        '<div class="ov-rt-table-scroll"><table class="project-dataset-table ov-rt-table">'
        f'<thead><tr><th scope="col">{bi("手动工具", "Manual tool")}</th>'
        f'<th scope="col">{bi("累计耗时", "Elapsed")}</th>'
        f'<th scope="col">{bi("单进程峰值 RSS", "Single-proc peak RSS")}</th></tr></thead>'
        f'<tbody>{"".join(rows)}</tbody></table></div></details>'
    )


_RP_FINE_UNITS = (
    ("prepare", "准备", "Prepare", "prepare"),
    ("alignment", "比对", "Alignment", "alignment"),
    ("q0", "挂载骨架", "Backbone", "q0"),
    ("step1", "LGZ Step 1", "LGZ Step 1", "lgz"),
    ("step2", "LGZ Step 2", "LGZ Step 2", "lgz"),
    ("step3", "LGZ Step 3", "LGZ Step 3", "lgz"),
    ("lgz_finalize", "LGZ 归档", "LGZ Finalize", "lgz"),
    ("gap.degap", "补洞·DEGAP", "Gap·DEGAP", "gap"),
    ("gap.quartet", "补洞·QuarTeT", "Gap·QuarTeT", "gap"),
    ("gap.tgsgapcloser", "补洞·TGS", "Gap·TGS", "gap"),
    ("gap.lrgapcloser", "补洞·LR", "Gap·LR", "gap"),
    ("tel.telseeker", "端粒·DEGAP", "Tel·DEGAP", "tel"),
    ("tel.teloclip", "端粒·Teloclip", "Tel·Teloclip", "tel"),
    ("tel.telocomp", "端粒·TeloComp", "Tel·TeloComp", "tel"),
    ("delivery", "打包交付", "Delivery", "delivery"),
)
_RP_COARSE_ORDER = ("prepare", "alignment", "q0", "lgz", "gap", "tel", "delivery")


def _rp_union_span(intervals):
    if not intervals:
        return 0.0
    total = 0.0
    stop = None
    for a, b in sorted(intervals):
        if b <= a:
            continue
        start = a if stop is None else max(a, stop)
        if b > start:
            total += b - start
            stop = b
    return total


def _rp_stage_resource_buckets(rp, unit_rows, parsed_rows, *, fine=False):
    """Aggregate per-stage (coarse) or per-unit/tool (fine) Mem / Disk / Peak+Avg Cores / Peak Threads."""
    summary = rp.get("summary") or {}
    stage_share = summary.get("stage_share_s") if isinstance(summary.get("stage_share_s"), dict) else {}
    bands = [b for b in (rp.get("bands") or []) if isinstance(b, dict)]

    # Pre-index non-separator series rows by segment for fast band hydration (essential for parallel stages)
    non_sep = [r for r in parsed_rows if any(v is not None for v in r[2:])]
    by_seg = {}
    for r in non_sep:
        by_seg.setdefault(r[0], []).append(r)

    if fine:
        spec = [(uid, zh, en, grp) for uid, zh, en, grp in _RP_FINE_UNITS]
    else:
        spec = [(g, _RP_GROUP_META[g][0], _RP_GROUP_META[g][1], g) for g in _RP_COARSE_ORDER]

    buckets = []
    for key, zh, en, grp in spec:
        col = _RP_GROUP_META.get(grp, ("", "", "var(--text-muted)"))[2]
        matched_u = [
            u for u in unit_rows
            if (u["unit_id"] == key if fine else u["group"] == key)
            and u["status"] != "not_requested"
        ]
        matched_b = [
            b for b in bands
            if (
                (b.get("unit_id") == key or (key in ("alignment", "q0") and b.get("group") == key))
                if fine
                else b.get("group") == key
            )
            and _rp_nonneg(b.get("start_s")) is not None
            and _rp_nonneg(b.get("end_s")) is not None
            and float(b["end_s"]) > float(b["start_s"])
        ]

        # Wall time
        wall_s = None
        if not fine:
            sv = _rp_nonneg(stage_share.get(key))
            if sv is not None and sv > 0.0:
                wall_s = sv
        if wall_s is None and matched_u:
            spans = [
                (u["start_s"], u["end_s"])
                for u in matched_u
                if u["start_s"] is not None and u["end_s"] is not None and u["end_s"] > u["start_s"]
            ]
            if spans:
                wall_s = _rp_union_span(spans)
            else:
                ws_vals = [u["wall_s"] for u in matched_u if u["wall_s"] is not None]
                if ws_vals:
                    wall_s = sum(ws_vals)
        if wall_s is None and matched_b:
            wall_s = sum(float(b["end_s"]) - float(b["start_s"]) for b in matched_b)

        # Aggregate from unit_metrics
        mem_gib = None
        stor_gib = None
        peak_cores = None
        cpu_sum = 0.0
        has_cpu = False
        avg_cores_vals = []
        for u in matched_u:
            mb = u["tree_peak_bytes"] if u["tree_peak_bytes"] is not None else u["single_max_rss_bytes"]
            if mb is not None:
                mg = mb / _GIB
                mem_gib = mg if mem_gib is None else max(mem_gib, mg)
            if u["storage_peak_bytes"] is not None:
                sg = u["storage_peak_bytes"] / _GIB
                stor_gib = sg if stor_gib is None else max(stor_gib, sg)
            if u["peak_cores"] is not None:
                peak_cores = u["peak_cores"] if peak_cores is None else max(peak_cores, u["peak_cores"])
            if u["cpu_s"] is not None:
                cpu_sum += u["cpu_s"]
                has_cpu = True
            if u["avg_cores"] is not None:
                avg_cores_vals.append(u["avg_cores"])

        # Augment from time-series rows overlapping matching bands (captures parallel stages & OS threads)
        peak_threads = None
        band_core_vals = []
        for b in matched_b:
            seg = _rp_int_nonneg(b.get("segment"))
            b0_ms = float(b["start_s"]) * 1000.0
            b1_ms = float(b["end_s"]) * 1000.0
            for r in by_seg.get(seg, ()):
                if r[1] < b0_ms or r[1] > b1_ms:
                    continue
                if r[2] is not None:
                    mg = r[2] / 1024.0
                    mem_gib = mg if mem_gib is None else max(mem_gib, mg)
                if r[3] is not None:
                    peak_cores = r[3] if peak_cores is None else max(peak_cores, r[3])
                    band_core_vals.append(r[3])
                if r[4] is not None:
                    peak_threads = r[4] if peak_threads is None else max(peak_threads, r[4])
                if r[6] is not None and r[7] is not None:
                    sg = (r[6] + r[7]) / 1024.0
                    stor_gib = sg if stor_gib is None else max(stor_gib, sg)

        avg_cores = None
        band_avg = (sum(band_core_vals) / len(band_core_vals)) if band_core_vals else None
        if has_cpu and wall_s and wall_s > 0.0:
            unit_avg = cpu_sum / wall_s
            # For multi-attempt parallel stages, per-attempt cpu_s only captures exclusive slices;
            # prefer the full-band observed mean when higher so parallel avg_cores is not understated.
            avg_cores = max(unit_avg, band_avg) if (len(matched_u) > 1 and band_avg is not None) else unit_avg
        elif band_avg is not None:
            avg_cores = band_avg
        elif avg_cores_vals:
            avg_cores = max(avg_cores_vals)
        if peak_cores is None and avg_cores is not None:
            peak_cores = avg_cores

        active = (
            (wall_s is not None and wall_s > 0.0)
            or any(v is not None for v in (mem_gib, stor_gib, peak_cores))
            or any(u["execution"] not in ("not_run",) and u["status"] != "skipped" for u in matched_u)
        )
        if not active:
            continue
        buckets.append({
            "key": key,
            "zh": zh,
            "en": en,
            "grp": grp,
            "col": col,
            "wall_s": wall_s,
            "mem_gib": mem_gib,
            "stor_gib": stor_gib,
            "peak_cores": peak_cores,
            "avg_cores": avg_cores,
            "peak_threads": peak_threads,
        })
    return buckets


def _rp_svg_stage_profile(buckets, env):
    """Render compact shared-Y-axis horizontal 3-column resource profile for Card #4 (Y=stages, X=Mem|Disk|Peak Cores)."""
    if not buckets:
        return ""

    mem_vals = [b["mem_gib"] for b in buckets if b["mem_gib"] is not None]
    dsk_vals = [b["stor_gib"] for b in buckets if b["stor_gib"] is not None]
    cpu_vals = [b["peak_cores"] for b in buckets if b["peak_cores"] is not None]
    max_mem = max(mem_vals) if mem_vals and max(mem_vals) > 0 else 1.0
    max_dsk = max(dsk_vals) if dsk_vals and max(dsk_vals) > 0 else 1.0
    max_cpu = max(cpu_vals) if cpu_vals and max(cpu_vals) > 0 else (_rp_nonneg(env.get("requested_threads")) or 1.0)

    def _fg(v):
        if v is None:
            return "—"
        if v == 0.0:
            return "0G"
        return f"{v:.0f}G" if v >= 100 else (f"{v:.1f}G" if v >= 10 else f"{v:.2f}G")

    def _fc(v):
        if v is None:
            return "—"
        if v == 0.0:
            return "0C"
        return f"{v:.0f}C" if v >= 100 else f"{v:.1f}C"

    W, row_h, top_y = 464, 19, 20
    H = top_y + len(buckets) * row_h + 4
    cols = (
        (112, 70, "内存(G)", "Mem(G)"),
        (230, 70, "存储(G)", "Disk(G)"),
        (348, 70, "峰值核数", "Peak C"),
    )
    svg = [
        f'<svg class="ov-svg ov-rt-stage-svg" data-rt-stage-chart="coarse" viewBox="0 0 {W} {H}" role="img" aria-label="Stage resource usage">'
        '<text x="12" y="13" class="hd t-zh">阶段</text><text x="12" y="13" class="hd t-en">Stage</text>'
    ]
    bh = H - top_y - 2
    for cx, cw, hzh, hen in cols:
        svg.append(
            f'<text x="{cx}" y="13" class="hd t-zh">{hzh}</text>'
            f'<text x="{cx}" y="13" class="hd t-en">{hen}</text>'
            f'<rect x="{cx}" y="{top_y}" width="{cw}" height="{bh}" class="bg"/>'
        )
    for i, b in enumerate(buckets):
        gy = top_y + i * row_h + 5
        dur_s = _rp_fmt_dur(b["wall_s"]) if b["wall_s"] is not None else "—"
        lbl_svg = (
            f'<text x="12" y="8" class="l t-zh">{esc(b["zh"])}</text>'
            f'<text x="12" y="8" class="l t-en">{esc(b["en"])}</text>'
            if b["zh"] != b["en"]
            else f'<text x="12" y="8" class="l">{esc(b["en"])}</text>'
        )
        m_bar = ""
        if b["mem_gib"] is not None:
            bw = 2 if b["mem_gib"] == 0 else max(3, int(round(70 * min(1.0, b["mem_gib"] / max_mem))))
            m_bar = f'<rect x="112" width="{bw}" height="9" class="m"/>'
        d_bar = ""
        if b["stor_gib"] is not None:
            bw = 2 if b["stor_gib"] == 0 else max(3, int(round(70 * min(1.0, b["stor_gib"] / max_dsk))))
            d_bar = f'<rect x="230" width="{bw}" height="9" class="d"/>'
        c_bar = ""
        if b["peak_cores"] is not None:
            bw = 2 if b["peak_cores"] == 0 else max(3, int(round(70 * min(1.0, b["peak_cores"] / max_cpu))))
            c_bar = f'<rect x="348" width="{bw}" height="9" class="c"/>'
        if b["avg_cores"] is not None and b["avg_cores"] > 0:
            aw = max(2, int(round(70 * min(1.0, b["avg_cores"] / max_cpu))))
            c_bar += f'<rect x="348" width="{aw}" height="9" class="a"/>'
        svg.append(
            f'<g transform="translate(0,{gy})">'
            f'<circle cx="6" cy="4" r="3" class="rt-g-{b["grp"]}"/>'
            f'{lbl_svg}<text x="106" y="8" text-anchor="end" class="dr">{esc(dur_s)}</text>'
            f'{m_bar}<text x="186" y="8">{esc(_fg(b["mem_gib"]))}</text>'
            f'{d_bar}<text x="304" y="8">{esc(_fg(b["stor_gib"]))}</text>'
            f'{c_bar}<text x="422" y="8">{esc(_fc(b["peak_cores"]))}</text></g>'
        )
    svg.append("</svg>")
    return "".join(svg)


def _rp_compact_fine_buckets(buckets):
    def _r(v, nd=2):
        if v is None:
            return None
        if v == 0:
            return 0
        val = round(v, nd)
        return int(val) if isinstance(val, float) and val.is_integer() else val

    out = []
    for b in buckets:
        row = [
            b["key"],
            _r(b["wall_s"], 1),
            _r(b["mem_gib"], 2),
            _r(b["stor_gib"], 2),
            _r(b["peak_cores"], 2),
            _r(b["avg_cores"], 2),
            b["peak_threads"],
        ]
        while len(row) > 2 and row[-1] is None:
            row.pop()
        out.append(row)
    return out


def _resource_profile_runtime_html(vm, rp):
    """Render upgraded Layer C collapsed runtime entry bar + 4-zone interactive modal template."""
    env = rp.get("environment") or {}
    summary = rp.get("summary") or {}
    cutoff = _rp_str(rp.get("cutoff")) or "pre_delivery"
    flags = _rp_known_flags(rp.get("flags"))
    invs = [i for i in (env.get("invocations") or []) if isinstance(i, dict)]
    unit_rows = _rp_collect_unit_rows(rp)
    parsed_rows = _rp_parse_series(rp)

    # Summary values
    wall_s = _rp_nonneg(summary.get("wall_s"))
    elapsed_span_s = _rp_nonneg(summary.get("elapsed_span_s"))
    cpu_s = _rp_nonneg(summary.get("cpu_s"))
    avg_cores = _rp_nonneg(summary.get("avg_cores"))
    peak_cores = _rp_nonneg(summary.get("peak_cores"))
    cpu_util_pct = _rp_nonneg(summary.get("cpu_util_pct"))
    tree_peak_b = _rp_int_nonneg(summary.get("tree_peak_bytes"))
    tree_peak_pct = _rp_nonneg(summary.get("tree_peak_pct"))
    single_max_b = _rp_int_nonneg(summary.get("single_max_rss_bytes"))
    stor_peak_b = _rp_int_nonneg(summary.get("storage_peak_bytes"))
    scratch_peak_b = _rp_int_nonneg(summary.get("scratch_peak_bytes"))
    deliv_full_b = _rp_int_nonneg(summary.get("delivery_full_bytes"))
    deliv_light_b = _rp_int_nonneg(summary.get("delivery_light_bytes"))
    deliv_tot_b = _rp_int_nonneg(summary.get("delivery_bytes"))
    stage_share = summary.get("stage_share_s") if isinstance(summary.get("stage_share_s"), dict) else {}
    exp_u = _rp_int_nonneg(summary.get("expected_units"))
    exe_u = _rp_int_nonneg(summary.get("executed_units"))
    meas_u = _rp_int_nonneg(summary.get("measured_units"))
    rss_cov_s = _rp_nonneg(summary.get("rss_covered_s"))
    cpu_cov_s = _rp_nonneg(summary.get("cpu_covered_s"))
    disk_scans = _rp_int_nonneg(summary.get("disk_scans"))

    # Stage share segments (mutually exclusive active wall)
    share_items = []
    share_tot = 0.0
    for grp_key, zh, en, col in _RP_GROUPS:
        sv = _rp_nonneg(stage_share.get(grp_key))
        if sv is not None and sv > 0.0:
            share_items.append((grp_key, zh, en, col, sv))
            share_tot += sv

    bar_segs = []
    for grp_key, zh, en, col, sv in share_items:
        pct = 100.0 * sv / max(1e-9, share_tot)
        dur = _rp_fmt_dur(sv) or "0s"
        tip = f"{zh} / {en}: {dur} ({pct:.1f}%)"
        bar_segs.append(f'<span class="ov-rt-seg rt-g-{grp_key}" style="width:{max(1.2, pct):.1f}%" title="{esc(tip)}"></span>')

    # 4th Overview Card Body (2x2 mini KPI grid + stacked stage bar + concise legend + quota/cache footer)
    wall_txt = _rp_fmt_dur(wall_s)
    cpu_txt = _rp_fmt_cpuh(cpu_s)
    avg_c_txt = _rp_fmt_cores(avg_cores)
    rss_txt = _rp_fmt_gib(tree_peak_b)
    single_txt = _rp_fmt_gib(single_max_b)
    stor_txt = _rp_fmt_gib(stor_peak_b)

    if rss_txt is not None:
        rss_tile_lbl = bi("峰值树内存", "Peak RSS")
        rss_tile_val = esc(rss_txt)
        rss_tile_cls = " is-ok"
    elif single_txt is not None:
        rss_tile_lbl = bi("单进程峰值", "Single-proc RSS")
        rss_tile_val = esc(single_txt)
        rss_tile_cls = ""
    else:
        rss_tile_lbl = bi("峰值树内存", "Peak RSS")
        rss_tile_val = "—"
        rss_tile_cls = ""

    cpu_tile_parts = []
    if cpu_txt is not None:
        cpu_tile_parts.append(cpu_txt)
    if avg_c_txt is not None:
        cpu_tile_parts.append(f"{avg_c_txt}C")
    cpu_tile_val = esc(" · ".join(cpu_tile_parts)) if cpu_tile_parts else "—"

    mini_grid = (
        '<span class="ov-rt-mini-grid">'
        f'<span class="ov-rt-mini-tile"><small>{bi("实际耗时", "Wall")}</small><b>{esc(wall_txt) if wall_txt is not None else "—"}</b></span>'
        f'<span class="ov-rt-mini-tile"><small>{rss_tile_lbl}</small><b class="{rss_tile_cls.strip()}">{rss_tile_val}</b></span>'
        f'<span class="ov-rt-mini-tile"><small>{bi("核时 / 有效核", "CPU-h / Cores")}</small><b>{cpu_tile_val}</b></span>'
        f'<span class="ov-rt-mini-tile"><small>{bi("峰值存储", "Peak Storage")}</small><b>{esc(stor_txt) if stor_txt is not None else "—"}</b></span>'
        "</span>"
    )

    # Coarse stage resource chart directly inside the 4th Overview card (Y=stages, X=Mem | Disk | Peak Cores)
    coarse_buckets = _rp_stage_resource_buckets(rp, unit_rows, parsed_rows, fine=False)
    fine_buckets = _rp_stage_resource_buckets(rp, unit_rows, parsed_rows, fine=True)
    coarse_svg = _rp_svg_stage_profile(coarse_buckets, env)
    fine_compact = _rp_compact_fine_buckets(fine_buckets)

    stage_block = ""
    if coarse_svg:
        stage_block = f'<span class="ov-rt-card-stage">{coarse_svg}</span>'
    elif bar_segs:
        top_card_stages = sorted(share_items, key=lambda x: -x[4])[:4]
        card_leg_bits = [
            f'<span class="ov-rt-item"><i class="rt-d rt-g-{grp_key}"></i>{_rp_bi(zh, en)} <b>{esc(_rp_fmt_dur(sv) or "0s")}</b></span>'
            for grp_key, zh, en, _, sv in top_card_stages
        ]
        stage_block = (
            '<span class="ov-rt-card-stage">'
            f'<span class="ov-rt-track" aria-hidden="true">{"".join(bar_segs)}</span>'
            f'<span class="ov-rt-card-leg">{"".join(card_leg_bits)}</span>'
            "</span>"
        )

    foot_bits = []
    if cutoff in ("pre_delivery", "interrupted"):
        ci = _RP_CUTOFF_LABELS.get(cutoff)
        if ci:
            foot_bits.append(bi(ci[0], ci[1]))
    rc_f = _rp_str(env.get("run_class"))
    if rc_f in ("resume", "fork", "mixed"):
        foot_bits.append(bi(_RP_RUN_CLASS_LABELS[rc_f][0], _RP_RUN_CLASS_LABELS[rc_f][1]))
    cs_f = _rp_str(env.get("cache_scope"))
    if cs_f in ("prior_reuse", "mixed"):
        foot_bits.append(bi(_RP_CACHE_SCOPE_LABELS[cs_f][0], _RP_CACHE_SCOPE_LABELS[cs_f][1]))
    foot_html = f'<span class="ov-rt-card-foot">{" · ".join(foot_bits)}</span>' if foot_bits else ""

    bar_html = (
        '<button type="button" class="ov-runtime-bar ov-rt-card-btn is-profile-v1" data-story-open="ov-runtime-modal" '
        'title="点击查看分阶段资源剖面、时间轴曲线与明细 / Click for per-stage profile, timeline &amp; details">'
        + mini_grid
        + stage_block
        + foot_html
        + "</button>"
    )

    # Zone 1A: Sleek 1-line Environment Strip + Collapsible Audit Metadata
    cut_info = _RP_CUTOFF_LABELS.get(cutoff, (cutoff, cutoff, "tone-neutral"))
    rc = _rp_str(env.get("run_class"))
    cs = _rp_str(env.get("cache_scope"))

    # Top strip shows ONLY high-signal status/alert badges (never spams routine telemetry labels).
    top_badges = []
    if cutoff != "final":
        top_badges.append(f'<span class="badge {cut_info[2]}">{bi(cut_info[0], cut_info[1])}</span>')
    if rc in ("resume", "fork", "mixed"):
        top_badges.append(f'<span class="badge tone-neutral">{bi(_RP_RUN_CLASS_LABELS[rc][0], _RP_RUN_CLASS_LABELS[rc][1])}</span>')
    _ALERT_FLAGS = {"budget_limited", "quota_mismatch", "drop", "clock_gap", "counter_reset"}
    audit_flag_badges = []
    for fcode in flags:
        if fcode == "pre_delivery" and cutoff == "pre_delivery":
            continue
        if fcode == "cache_unknown" and cs == "unknown":
            continue
        fzh, fen, ftone = _RP_KNOWN_FLAGS[fcode]
        b_html = f'<span class="badge {ftone}" data-rt-flag="{esc(fcode)}">{bi(fzh, fen)}</span>'
        if fcode in _ALERT_FLAGS:
            top_badges.append(b_html)
        else:
            audit_flag_badges.append(b_html)

    req_t = _rp_int_nonneg(env.get("requested_threads"))
    eff_c = _rp_nonneg(env.get("effective_cpu_limit"))
    mem_l = _rp_nonneg(env.get("memory_limit_gib"))
    decl_m = _rp_int_nonneg(env.get("declared_memory_bytes"))
    enf_m = _rp_int_nonneg(env.get("enforced_memory_bytes"))
    qsrc = _rp_str(env.get("quota_source"))
    arch = _rp_str(env.get("architecture"))
    plat = _rp_str(env.get("platform"))
    multi_inv = len(invs) >= 2
    has_hetero_cpu = multi_inv and req_t is None and any(_rp_int_nonneg(i.get("requested_threads")) is not None for i in invs)
    has_hetero_mem = multi_inv and mem_l is None and any(_rp_nonneg(i.get("memory_limit_gib")) is not None for i in invs)

    if req_t is not None or eff_c is not None:
        cpu_grant_parts = []
        if req_t is not None:
            cpu_grant_parts.append(bi(f"请求 {req_t} 核", f"{req_t} req cores"))
        if eff_c is not None:
            cpu_grant_parts.append(bi(f"有效上限 {_rp_fmt_cores(eff_c)} 核", f"eff ceiling {_rp_fmt_cores(eff_c)}"))
        cpu_grant_val = " × ".join(cpu_grant_parts)
    elif has_hetero_cpu:
        cpu_grant_val = bi("多次调用配额不同（见下方展开）", "Varies by invocation (see below)")
    else:
        cpu_grant_val = _rp_not_recorded()

    if mem_l is not None:
        mem_cap_val = f"<b>{esc(_rp_fmt_gib_num(mem_l))}</b>"
        if qsrc in _RP_QUOTA_SOURCE_LABELS:
            mem_cap_val += f' <span class="ov-rt-sub">({bi(_RP_QUOTA_SOURCE_LABELS[qsrc][0], _RP_QUOTA_SOURCE_LABELS[qsrc][1])})</span>'
        if decl_m is not None and enf_m is not None and decl_m != enf_m:
            mem_cap_val += f' <span class="ov-rt-sub">[{bi("声明", "decl")} {esc(_rp_fmt_gib(decl_m))} / {bi("强限", "enf")} {esc(_rp_fmt_gib(enf_m))}]</span>'
    elif has_hetero_mem:
        mem_cap_val = bi("多次调用上限不同（见下方展开）", "Varies by invocation (see below)")
    else:
        mem_cap_val = _rp_not_recorded()

    plat_parts = [p for p in (arch, plat) if p]
    plat_val = esc(" · ".join(plat_parts)) if plat_parts else _rp_not_recorded()

    # Concise 1-line env strip items
    env_items = []
    if req_t is not None:
        c_str = bi(f"{req_t} 核", f"{req_t} cores")
        if eff_c is not None and abs(eff_c - req_t) > 1e-6:
            c_str += f' <span class="ov-rt-sub">(≤{_rp_fmt_cores(eff_c)}C)</span>'
        env_items.append(f'<span class="ov-rt-env-item"><b>{c_str}</b></span>')
    elif eff_c is not None:
        env_items.append(f'<span class="ov-rt-env-item"><b>≤{_rp_fmt_cores(eff_c)}C</b></span>')
    elif has_hetero_cpu:
        env_items.append(f'<span class="ov-rt-env-item">{bi("多调用配额不同", "Varies by invocation")}</span>')

    if mem_l is not None:
        env_items.append(f'<span class="ov-rt-env-item"><b>{esc(_rp_fmt_gib_num(mem_l))}</b></span>')
    elif has_hetero_mem and not has_hetero_cpu:
        env_items.append(f'<span class="ov-rt-env-item">{bi("内存上限随调用变化", "Varies by invocation")}</span>')

    if plat_parts:
        env_items.append(f'<span class="ov-rt-env-item">{esc(" · ".join(plat_parts))}</span>')

    meters_val = (
        f'RSS: {_rp_enum_bi(_RP_RSS_METER_LABELS, env.get("rss_meter"))} · '
        f'CPU: {_rp_enum_bi(_RP_CPU_METER_LABELS, env.get("cpu_meter"))} · '
        f'{bi("存储", "Disk")}: {_rp_enum_bi(_RP_STORAGE_BASIS_LABELS, env.get("storage_basis"))}'
    )

    def _cnt_str(v):
        return str(v) if v is not None else "—"

    n_skip = sum(1 for u in unit_rows if u["status"] in ("skipped", "not_requested") or u["execution"] == "not_run")
    n_cached = sum(1 for u in unit_rows if u["execution"] == "cache_reused")
    n_fail = sum(1 for u in unit_rows if u["status"] in ("failed", "interrupted"))
    cov_parts = [f"<b>{_cnt_str(meas_u)} / {_cnt_str(exe_u)} / {_cnt_str(exp_u)}</b> <span class=\"ov-rt-sub\">({bi('已测/已执行/已请求', 'meas/exec/req')})</span>"]
    if n_skip:
        cov_parts.append(bi(f"跳过 {n_skip}", f"{n_skip} skipped"))
    if n_cached:
        cov_parts.append(bi(f"复用 {n_cached}", f"{n_cached} cached"))
    if n_fail:
        cov_parts.append(bi(f"失败 {n_fail}", f"{n_fail} failed"))
    if disk_scans is not None:
        cov_parts.append(bi(f"磁盘扫描 {disk_scans} 次", f"{disk_scans} disk scans"))
    if rss_txt is not None and single_txt is not None:
        cov_parts.append(f'{bi("单进程 wait4", "wait4 max")} {esc(single_txt)}')
    if rss_cov_s is not None and wall_s is not None and wall_s > 0 and rss_cov_s + 1.0 < wall_s:
        cov_parts.append(f'RSS {bi("覆盖", "obs")} {esc(_rp_fmt_dur(rss_cov_s))}')
    if cpu_cov_s is not None and wall_s is not None and wall_s > 0 and cpu_cov_s + 1.0 < wall_s:
        cov_parts.append(f'CPU {bi("覆盖", "obs")} {esc(_rp_fmt_dur(cpu_cov_s))}')

    run_scope_bits = [f'<span class="badge {cut_info[2]}">{bi(cut_info[0], cut_info[1])}</span>']
    if rc in _RP_RUN_CLASS_LABELS:
        run_scope_bits.append(bi(_RP_RUN_CLASS_LABELS[rc][0], _RP_RUN_CLASS_LABELS[rc][1]))
    if cs in _RP_CACHE_SCOPE_LABELS:
        run_scope_bits.append(f'{bi("缓存", "Cache")}: {bi(_RP_CACHE_SCOPE_LABELS[cs][0], _RP_CACHE_SCOPE_LABELS[cs][1])}')

    inv_disclosure = ""
    if len(invs) >= 2 or "quota_mismatch" in flags:
        irows = []
        for inv in invs:
            iid = _rp_str(inv.get("id")) or "—"
            ientry = _rp_enum_bi(_RP_ENTRY_LABELS, inv.get("entry"))
            irt = _rp_int_nonneg(inv.get("requested_threads"))
            iec = _rp_nonneg(inv.get("effective_cpu_limit"))
            iml = _rp_nonneg(inv.get("memory_limit_gib"))
            iqs = _rp_str(inv.get("quota_source"))
            cpu_cell = f"{irt}C" if irt is not None else "—"
            if iec is not None:
                cpu_cell += f" (≤{_rp_fmt_cores(iec)})"
            mem_cell = _rp_fmt_gib_num(iml) if iml is not None else "—"
            if iqs in _RP_QUOTA_SOURCE_LABELS and iml is not None:
                mem_cell += f" ({_RP_QUOTA_SOURCE_LABELS[iqs][1]})"
            irows.append(
                f'<tr><th scope="row"><code>{esc(iid)}</code></th>'
                f'<td>{ientry}</td>'
                f'<td class="numeric">{esc(cpu_cell)}</td>'
                f'<td class="numeric">{esc(mem_cell)}</td>'
                f'<td>{_rp_enum_bi(_RP_CPU_METER_LABELS, inv.get("cpu_meter"))}</td>'
                f'<td>{_rp_enum_bi(_RP_RSS_METER_LABELS, inv.get("rss_meter"))}</td>'
                f'<td>{_rp_enum_bi(_RP_RUN_CLASS_LABELS, inv.get("run_class"))}</td></tr>'
            )
        if irows:
            inv_disclosure = (
                '<details class="ov-rt-inv-details">'
                f'<summary>{bi(f"各调用配额与计量明细（{len(irows)} 次调用）", f"Per-invocation grants & meters ({len(irows)} invocations)")}</summary>'
                '<div class="ov-rt-table-scroll"><table class="project-dataset-table ov-rt-table">'
                f'<thead><tr><th scope="col">{bi("调用", "Inv")}</th>'
                f'<th scope="col">{bi("入口", "Entry")}</th>'
                f'<th scope="col">{bi("CPU 配额", "CPU grant")}</th>'
                f'<th scope="col">{bi("内存上限", "Mem cap")}</th>'
                f'<th scope="col">{bi("CPU 计量", "CPU meter")}</th>'
                f'<th scope="col">{bi("RSS 计量", "RSS meter")}</th>'
                f'<th scope="col">{bi("运行类型", "Run class")}</th></tr></thead>'
                f'<tbody>{"".join(irows)}</tbody></table></div></details>'
            )

    audit_notes_row = (
        f'<div><dt>{bi("遥测备注", "Telemetry notes")}</dt><dd class="ov-rt-badges">{"".join(audit_flag_badges)}</dd></div>'
        if audit_flag_badges
        else ""
    )
    audit_hint = (
        f' <span class="ov-rt-sub">({len(audit_flag_badges)} {bi("项备注", "notes")})</span>'
        if audit_flag_badges
        else ""
    )
    audit_details_html = (
        '<details class="ov-rt-audit-details">'
        f'<summary>{bi("采样口径与运行信息", "Measurement & run metadata")}{audit_hint}</summary>'
        '<dl class="ov-rt-meta-grid">'
        f'<div><dt>{bi("CPU 配额", "CPU grant")}</dt><dd>{cpu_grant_val}</dd></div>'
        f'<div><dt>{bi("内存上限", "Memory cap")}</dt><dd>{mem_cap_val}</dd></div>'
        f'<div><dt>{bi("运行与缓存口径", "Run & cache scope")}</dt><dd>{" · ".join(run_scope_bits)}</dd></div>'
        f'<div><dt>{bi("计量方式", "Meters & basis")}</dt><dd>{meters_val}</dd></div>'
        f'<div><dt>{bi("采样覆盖与扫描", "Coverage & scans")}</dt><dd>{" · ".join(cov_parts)}</dd></div>'
        f'{audit_notes_row}'
        "</dl>"
        f"{inv_disclosure}"
        "</details>"
    )

    badges_wrap = f'<div class="ov-rt-badges">{"".join(top_badges)}</div>' if top_badges else ""
    banner_html = (
        '<section class="ov-rt-envbar" aria-label="Environment and measurement scope">'
        '<div class="ov-rt-env-row">'
        f'<div class="ov-rt-env-items">{(" · ").join(env_items) if env_items else plat_val}</div>'
        f'{badges_wrap}'
        "</div>"
        f"{audit_details_html}"
        "</section>"
    )

    # Zone 1B: Crisp 1x4 KPI Grid (zero duplication with stage profile)
    # 1) Wall time (+ CPU-hours & elapsed span if different)
    k1_val = esc(wall_txt) if wall_txt is not None else _rp_not_recorded()
    k1_subs = []
    if cpu_txt is not None:
        k1_subs.append(f'{bi("累计", "Total")}: <b>{esc(cpu_txt)}</b>')
    else:
        k1_subs.append(f'CPU: {_rp_not_recorded()}')
    if elapsed_span_s is not None and (wall_s is None or abs(elapsed_span_s - wall_s) >= 1.0):
        k1_subs.append(f'{bi("总跨度", "Span")}: <b>{esc(_rp_fmt_dur(elapsed_span_s))}</b>')

    # 2) Peak concurrent tree RSS (+% quota; show wait4 max prominently ONLY when tree RSS is unavailable)
    k2_val = esc(rss_txt) if rss_txt is not None else _rp_not_recorded()
    k2_subs = []
    if tree_peak_pct is not None:
        k2_subs.append(f'{bi("占配额", "of quota")}: <b>{esc(_rp_fmt_pct(tree_peak_pct))}</b>')
    if rss_txt is None and single_txt is not None:
        k2_subs.append(f'{bi("单进程 wait4 峰值", "Single-proc wait4 max")}: <b>{esc(single_txt)}</b>')

    # 3) Effective cores (avg, peak, % requested)
    avg_c_txt = _rp_fmt_cores(avg_cores)
    peak_c_txt = _rp_fmt_cores(peak_cores)
    k3_val = (f'{esc(avg_c_txt)} <small>{bi("均核", "avg")}</small>') if avg_c_txt is not None else _rp_not_recorded()
    k3_subs = []
    k3_bits = []
    if peak_c_txt is not None:
        k3_bits.append(f'{bi("峰值", "Peak")} <b>{esc(peak_c_txt)}C</b>')
    if cpu_util_pct is not None:
        k3_bits.append(f'{bi("利用率", "util")} <b>{esc(_rp_fmt_pct(cpu_util_pct))}</b>')
    if k3_bits:
        k3_subs.append(" · ".join(k3_bits))

    # 4) Observed peak storage (+ non-zero scratch, final full/light delivery or pre-delivery note)
    k4_val = esc(stor_txt) if stor_txt is not None else _rp_not_recorded()
    k4_subs = []
    if deliv_full_b is not None or deliv_light_b is not None or deliv_tot_b is not None:
        d_parts = []
        if deliv_full_b is not None:
            d_parts.append(f'{bi("完整包", "Full")} <b>{esc(_rp_fmt_gib(deliv_full_b))}</b>')
        if deliv_light_b is not None:
            d_parts.append(f'{bi("轻量", "Light")} <b>{esc(_rp_fmt_gib(deliv_light_b))}</b>')
        if not d_parts and deliv_tot_b is not None:
            d_parts.append(f'{bi("交付包", "Delivery")} <b>{esc(_rp_fmt_gib(deliv_tot_b))}</b>')
        k4_subs.append(" · ".join(d_parts))
    elif cutoff == "pre_delivery":
        k4_subs.append(bi("交付前快照（无最终包大小）", "Pre-delivery snapshot"))
    if scratch_peak_b is not None and scratch_peak_b > 0:
        k4_subs.append(f'{bi("临时峰值", "Scratch")}: <b>{esc(_rp_fmt_gib(scratch_peak_b))}</b>')

    def _kpi_card(title_zh, title_en, val_html, subs):
        sub_html = "".join(f'<div class="ov-rt-kpi-sub">{s}</div>' for s in subs)
        return (
            '<article class="ov-rt-kpi">'
            f'<div class="ov-rt-kpi-lbl">{_rp_bi(title_zh, title_en)}</div>'
            f'<div class="ov-rt-kpi-val">{val_html}</div>'
            f'{sub_html}'
            "</article>"
        )

    kpi_grid_html = (
        '<div class="ov-rt-kpi-grid">'
        + _kpi_card("实际运行时间", "Wall time", k1_val, k1_subs)
        + _kpi_card("并发进程树 RSS 峰值", "Peak concurrent tree RSS", k2_val, k2_subs)
        + _kpi_card("等效核心", "Effective cores", k3_val, k3_subs)
        + _kpi_card("观测存储峰值", "Observed peak storage", k4_val, k4_subs)
        + "</div>"
    )

    # Zone 3: Dual side-by-side tool comparison SVGs (collapsed by default)
    cmp_html = _rp_svg_tool_comparisons(rp, unit_rows)

    # Zone 4: Filterable Stage & Tool Detail Table + Pure-Client CSV Export (collapsed by default)
    pills_html = "".join(
        f'<button type="button" class="ov-rt-pill" data-rt-filter="{key}" aria-pressed="{"true" if key == "all" else "false"}">{bi(zh, en)}</button>'
        for key, zh, en in _RP_FILTER_PILLS
    )
    csv_disabled = ("budget_limited" in flags and not unit_rows)
    csv_btn = (
        '<button type="button" class="ov-rt-csv-btn" data-rt-csv="1"'
        + (' disabled title="Summary-only mode: attempt rows not embedded / 摘要模式未嵌入明细行"' if csv_disabled else "")
        + f'>{bi("导出 CSV", "Export CSV")}</button>'
    )

    show_att_sub = multi_inv or any(u["attempt_id"] not in ("", "a1") for u in unit_rows)
    trows = []
    for u in unit_rows:
        g_zh, g_en, g_col = _RP_GROUP_META.get(u["group"], ("其他", "Other", "var(--text-muted)"))
        st_zh, st_en, st_cls = _RP_STATUS_LABELS.get(u["status"], (u["status"], u["status"], "tone-neutral"))
        ex_zh, ex_en = _RP_EXEC_LABELS.get(u["execution"], (u["execution"], u["execution"]))
        pr_zh, pr_en = _RP_PRODUCT_LABELS.get(u["product"], (u["product"], u["product"]))
        q_zh, q_en, q_cls = _RP_QUALITY_LABELS.get(u["quality"], (u["quality"], u["quality"], "tone-neutral"))

        w_txt = _rp_fmt_dur(u["wall_s"])
        c_txt = _rp_fmt_hours_short(u["cpu_s"])
        ac_txt = _rp_fmt_cores(u["avg_cores"])
        pc_txt = _rp_fmt_cores(u["peak_cores"])
        cores_cell = f"{ac_txt if ac_txt is not None else '—'} / {pc_txt if pc_txt is not None else '—'}"
        trss_txt = _rp_fmt_gib(u["tree_peak_bytes"])
        srss_txt = _rp_fmt_gib(u["single_max_rss_bytes"])
        if trss_txt is not None:
            mem_cell = esc(trss_txt)
        elif srss_txt is not None:
            mem_cell = f'{esc(srss_txt)} <small>wait4</small>'
        else:
            mem_cell = "—"
        dsk_txt = _rp_fmt_gib(u["storage_peak_bytes"])
        scr_b = u["scratch_peak_bytes"]
        if dsk_txt is not None and scr_b is not None and scr_b > 0:
            dsk_cell = f'{esc(dsk_txt)} <small>+{esc(_rp_fmt_gib(scr_b))}</small>'
        else:
            dsk_cell = esc(dsk_txt) if dsk_txt is not None else "—"

        # Keep status cell ultra-clean: calm text for normal computed success; badges only for non-default states/alerts.
        st_bits = []
        if u["status"] == "success":
            st_bits.append(f'<span class="ov-rt-st-ok">{_rp_bi(st_zh, st_en)}</span>')
        else:
            st_bits.append(f'<span class="badge {st_cls}">{_rp_bi(st_zh, st_en)}</span>')
        if u["execution"] not in ("computed", "unknown"):
            st_bits.append(f'<small>{_rp_bi(ex_zh, ex_en)}</small>')
        if u["product"] == "superseded":
            st_bits.append(f'<small>{_rp_bi(pr_zh, pr_en)}</small>')
        if u["quality"] not in ("measured", "unavailable"):
            st_bits.append(f'<span class="badge {q_cls}">{_rp_bi(q_zh, q_en)}</span>')
        for fc in u["flags"]:
            if fc in _ALERT_FLAGS or fc == "retry":
                st_bits.append(f'<span class="badge {_RP_KNOWN_FLAGS[fc][2]}">{bi(_RP_KNOWN_FLAGS[fc][0], _RP_KNOWN_FLAGS[fc][1])}</span>')

        att_meta = " · ".join(x for x in (u["attempt_id"], u["inv_id"]) if x) if show_att_sub else ""
        att_sub = f'<div>{esc(att_meta)}</div>' if att_meta else ""

        trows.append(
            f'<tr data-rt-group="{esc(u["group"])}">'
            f'<th scope="row"><code>{esc(u["unit_id"])}</code>{att_sub}</th>'
            f'<td><i class="rt-d rt-g-{esc(u["group"])}"></i>{_rp_bi(g_zh, g_en)}</td>'
            f'<td>{" ".join(st_bits)}</td>'
            f'<td>{esc(w_txt) if w_txt is not None else "—"}</td>'
            f'<td>{esc(c_txt) if c_txt is not None else "—"}</td>'
            f'<td>{esc(cores_cell)}</td>'
            f'<td>{mem_cell}</td>'
            f'<td>{dsk_cell}</td>'
            "</tr>"
        )

    if trows:
        tbody_html = "".join(trows)
    else:
        tbody_html = f'<tr><td colspan="8" class="muted">{bi("暂无阶段明细记录。", "No stage unit records available.")}</td></tr>'

    table_zone_html = (
        '<section class="ov-rt-section is-fold">'
        '<details class="ov-rt-fold" data-rt-fold="units">'
        '<summary class="ov-rt-fold-sum">'
        f'<span class="ov-rt-fold-title">{bi("原始单元执行明细", "Unit Execution Details")} '
        f'<span class="ov-rt-count" data-rt-count="1">({len(unit_rows)})</span></span>'
        f'<span class="ov-rt-fold-meta">{bi("按阶段筛选 · 导出完整 CSV", "Filter by stage · Export full CSV")}</span>'
        "</summary>"
        '<div class="ov-rt-fold-body">'
        f'<div class="ov-rt-tbl-bar"><div class="ov-rt-filters" role="group" aria-label="Stage group filter">{pills_html}</div>{csv_btn}</div>'
        '<div class="ov-rt-table-scroll">'
        '<table class="project-dataset-table ov-rt-table ov-rt-table-v1">'
        "<thead><tr>"
        f'<th scope="col">{bi("单元", "Unit")}</th>'
        f'<th scope="col">{bi("阶段", "Stage")}</th>'
        f'<th scope="col">{bi("状态", "Status")}</th>'
        f'<th scope="col">{bi("耗时", "Wall")}</th>'
        f'<th scope="col">{bi("CPU", "CPU-h")}</th>'
        f'<th scope="col">{bi("均/峰核", "Avg/Peak C")}</th>'
        f'<th scope="col">{bi("峰值内存", "Peak RSS")}</th>'
        f'<th scope="col">{bi("存储峰值", "Peak Disk")}</th>'
        f'</tr></thead><tbody>{tbody_html}</tbody></table></div>'
        + _rp_legacy_manual_section(vm)
        + "</div></details></section>"
    )

    # Compact public JSON embedded once for crosshair + CSV export
    inv_compact = {}
    for inv in invs:
        iid = _rp_str(inv.get("id"))
        if iid:
            inv_compact[iid] = [
                _rp_str(inv.get("started_utc")),
                _rp_int_nonneg(inv.get("requested_threads")),
                _rp_nonneg(inv.get("memory_limit_gib")),
                _rp_str(inv.get("storage_basis")),
            ]

    segs_compact = [
        [
            _rp_int_nonneg(s.get("id")) if _rp_int_nonneg(s.get("id")) is not None else idx,
            _rp_str(s.get("inv_id")) or "",
            _rp_nonneg(s.get("start_s")),
            _rp_nonneg(s.get("end_s")),
            _rp_str(s.get("axis")) or "elapsed",
            _rp_str(s.get("quality")) or "unavailable",
        ]
        for idx, s in enumerate(rp.get("segments") or [])
        if isinstance(s, dict)
    ]
    bands_compact = [
        [
            _rp_int_nonneg(b.get("segment")) or 0,
            _rp_nonneg(b.get("start_s")),
            _rp_nonneg(b.get("end_s")),
            _rp_str(b.get("group")) or "other",
            _rp_str(b.get("unit_id")),
        ]
        for b in (rp.get("bands") or [])
        if isinstance(b, dict)
    ]
    env_cm = _rp_str(env.get("cpu_meter")) or ""
    env_rm = _rp_str(env.get("rss_meter")) or ""
    def _rn(v):
        return int(v) if isinstance(v, float) and v.is_integer() else v

    units_compact = [
        [
            u["inv_id"],
            u["attempt_id"],
            u["unit_id"],
            u["group"],
            u["status"],
            u["execution"],
            u["product"],
            _rn(u["start_s"]),
            _rn(u["end_s"]),
            _rn(u["wall_s"]),
            _rn(u["cpu_s"]),
            _rn(u["avg_cores"]),
            _rn(u["peak_cores"]),
            u["tree_peak_bytes"],
            u["single_max_rss_bytes"],
            u["storage_peak_bytes"],
            u["scratch_peak_bytes"],
            u["delivery_bytes"],
            None if (env_cm and u["cpu_meter"] == env_cm) else u["cpu_meter"],
            None if (env_rm and u["rss_meter"] == env_rm) else u["rss_meter"],
            u["quality"],
            "|".join(u["flags"]),
        ]
        for u in unit_rows
    ]

    def _assemble_modal(force_budget_limited=False):
        tl_html, geom, rows_out = _rp_svg_timeline(rp, parsed_rows, force_budget_limited=force_budget_limited)
        payload = {
            "v": 1,
            "env": {
                "rt": _rp_int_nonneg(env.get("requested_threads")),
                "ml": _rp_nonneg(env.get("memory_limit_gib")),
                "sb": _rp_str(env.get("storage_basis")),
                "cm": env_cm,
                "rm": env_rm,
            },
            "invs": inv_compact,
            "segs": segs_compact,
            "bands": bands_compact,
            "geom": geom,
            "rows": [_rp_compact_row(r) for r in rows_out],
            "units": units_compact,
            "sf": fine_compact,
        }
        json_str = _safe_json_for_script(payload)
        stage_prof_section = (
            '<section class="ov-rt-section" data-rt-stage-profile="1">'
            '<div class="ov-rt-sec-head">'
            f'<h4>{bi("分阶段资源剖面", "Per-Stage Resource Profile")}</h4>'
            f'<span class="ov-rt-sub">{bi("纵轴：细分阶段/工具 · 横轴：内存 / 存储 / 峰·均核数 (线程)", "Y: Stage/Tool · X: Mem / Disk / Peak·Avg Cores (Thr)")}</span>'
            "</div>"
            '<div data-rt-stage-fine="1"></div>'
            "</section>"
        ) if fine_compact else ""
        tl_section = (
            '<section class="ov-rt-section">'
            '<div class="ov-rt-sec-head">'
            f'<h4>{bi("同步三轨资源时间轴", "Synchronized 3-Track Resource Timeline")}</h4>'
            "</div>"
            f"{tl_html}"
            "</section>"
        )
        cmp_section = (
            '<section class="ov-rt-section is-fold">'
            '<details class="ov-rt-fold" data-rt-fold="tools">'
            '<summary class="ov-rt-fold-sum">'
            f'<span class="ov-rt-fold-title">{bi("工具专项对比", "Tool Comparison")}</span>'
            f'<span class="ov-rt-fold-meta">{bi("含 CPU 核时与跳过状态", "Includes CPU-h & skip reasons")}</span>'
            "</summary>"
            f'<div class="ov-rt-fold-body">{cmp_html}</div>'
            "</details></section>"
        )
        return (
            '<template id="ov-runtime-modal" data-title-zh="运行耗时与资源详情" data-title-en="Runtime &amp; Resource Details">'
            '<div class="ov-rt-profile" data-rt-profile="1">'
            + banner_html
            + kpi_grid_html
            + stage_prof_section
            + tl_section
            + cmp_section
            + table_zone_html
            + f'<script type="application/json" data-rt-json="1">{json_str}</script>'
            + "</div></template>"
        )

    modal_html = _assemble_modal(force_budget_limited=False)
    if len((bar_html + modal_html).encode("utf-8")) > _RP_BUDGET_BYTES and parsed_rows:
        modal_html = _assemble_modal(force_budget_limited=True)
    return bar_html + modal_html


def _runtime_bar_html(vm):
    """Compact 1-row clickable runtime bar + modal template with per-tool auto/manual breakdown."""
    lgz = vm.get("lgz_summary") or {}
    timing = lgz.get("timing") or {}
    rp = timing.get("resource_profile")
    if _is_valid_resource_profile_v1(rp):
        return _resource_profile_runtime_html(vm, rp)
    raw_units = timing.get("units") or []
    units = _expand_refinement_units(vm, raw_units)
    if not units:
        return ""
    buckets = [
        ("alignment", "比对分组", "Align", "var(--ds-0)"),
        ("q0", "挂载骨架", "Backbone", "var(--ds-5)"),
        ("lgz", "LGZ 修补", "LGZ", "var(--ds-1)"),
        ("refinement", "自动精修", "Refine", "var(--gen-closed)"),
        ("delivery", "打包交付", "Package", "var(--border-strong)"),
        ("manual", "手动精修", "Manual", "var(--ds-2)"),
    ]
    sums = {k: 0.0 for k, _, _, _ in buckets}
    reused = {k: True for k, _, _, _ in buckets}
    seen = {k: False for k, _, _, _ in buckets}
    rss_vals = []
    starts, ends = [], []
    for u in units:
        st = u.get("stage") or ""
        sec = float(u.get("elapsed_seconds") or 0.0)
        if st in sums:
            sums[st] += max(0.0, sec)
            seen[st] = True
            if u.get("execution") != "cache_reused":
                reused[st] = False
        if u.get("peak_rss_mb") is not None:
            try:
                rv = float(u["peak_rss_mb"])
                if rv > 0:
                    rss_vals.append(rv)
            except (ValueError, TypeError):
                pass
        t0 = _parse_iso_ts(u.get("started_at"))
        t1 = _parse_iso_ts(u.get("ended_at"))
        if t0 is not None:
            starts.append(t0)
        if t1 is not None:
            ends.append(t1)
    total = sum(sums.values())
    if total <= 0 and not any(u.get("execution") == "not_run" for u in units):
        return ""

    max_rss = max(rss_vals) if rss_vals else timing.get("peak_rss_mb")
    wall_span = (max(ends) - min(starts)) if (starts and ends and max(ends) >= min(starts)) else None

    segs = []
    legs = []
    for key, zh, en, col in buckets:
        sec = sums[key]
        if sec <= 0:
            continue
        pct = 100.0 * sec / total
        dur = _fmt_dur(sec)
        tag = " (cached)" if (seen[key] and reused[key]) else ""
        tip = f"{zh} / {en}: {dur} ({sec:.1f}s, {pct:.1f}%){tag}"
        segs.append(f'<span class="ov-rt-seg" style="width:{max(1.2, pct):.3f}%;background:{col}" title="{esc(tip)}"></span>')
        legs.append(f'<span class="ov-rt-item"><i class="ov-rt-dot" style="background:{col}"></i>{bi(zh, en)} <b>{esc(dur)}</b></span>')

    modal = _runtime_modal_html(units, buckets, total, wall_span, max_rss)
    skipped = [u for u in units if u.get("execution") == "not_run"]
    role_html = ""
    if skipped:
        cfg = vm.get("backbone_entry", {})
        role = bi("初始骨架", "Input backbone") + " · " + (bi("外部比较参考", "External comparison reference") if cfg.get("reference_mode") == "external" else bi("自身骨架坐标", "Initial backbone comparison"))
        role += " · " + bi("未运行", "Not run") + f": {len(skipped)}"
        role_html = f'<span class="ov-rt-card-foot">{role}</span>'

    n_comp = sum(1 for u in units if u.get("execution") == "computed")
    n_cache = sum(1 for u in units if u.get("execution") == "cache_reused")
    time_lbl = bi("实际耗时 / 累计", "Wall / Total") if (wall_span is not None and wall_span > 0) else bi("累计耗时", "Runtime")
    time_val = f"{_fmt_dur(wall_span)} / {_fmt_dur(total)}" if (wall_span is not None and wall_span > 0 and abs(wall_span - total) >= 1.0) else _fmt_dur(total)
    units_val = bi(f"{len(units)}（算 {n_comp} · 复 {n_cache}）", f"{len(units)} ({n_comp} run · {n_cache} cache)")
    mem_val = esc(_fmt_mem(max_rss)) if max_rss else bi("未采集", "N/A")
    mem_cls = "is-ok" if max_rss else ""

    mini_legacy = (
        '<span class="ov-rt-mini-grid is-legacy">'
        f'<span class="ov-rt-mini-tile"><small>{time_lbl}</small><b>{esc(time_val)}</b></span>'
        f'<span class="ov-rt-mini-tile"><small>{bi("执行单元", "Units")}</small><b>{units_val}</b></span>'
        f'<span class="ov-rt-mini-tile"><small>{bi("峰值内存", "Peak RSS")}</small><b class="{mem_cls}">{mem_val}</b></span>'
        "</span>"
    )
    # Legacy coarse stage chart (Y=stage, X=Duration | Peak RSS) so legacy cards also fill cleanly
    leg_rows = []
    for k, zh, en, col in buckets:
        if not seen[k]:
            continue
        st_rss = [float(u["peak_rss_mb"]) for u in units if (u.get("stage") or "") == k and u.get("peak_rss_mb") is not None and float(u["peak_rss_mb"]) > 0]
        leg_rows.append((zh, en, col, sums[k], max(st_rss) / 1024.0 if st_rss else None))
    leg_svg = ""
    if leg_rows:
        m_dur = max((r[3] for r in leg_rows), default=1.0) or 1.0
        m_mem = max((r[4] for r in leg_rows if r[4] is not None), default=1.0) or 1.0
        H_l = 20 + len(leg_rows) * 19 + 4
        ls = [f'<svg class="ov-svg ov-rt-stage-svg" data-rt-stage-chart="legacy" viewBox="0 0 464 {H_l}" role="img" aria-label="Stage runtime and peak memory">']
        ls.append('<text x="12" y="13" class="rt-sm-hd t-zh">阶段区段</text><text x="12" y="13" class="rt-sm-hd t-en">Stage</text>')
        ls.append('<text x="112" y="13" class="rt-sm-hd t-zh">阶段耗时</text><text x="112" y="13" class="rt-sm-hd t-en">Duration</text>')
        ls.append('<text x="292" y="13" class="rt-sm-hd t-zh">峰值内存 (GB)</text><text x="292" y="13" class="rt-sm-hd t-en">Peak RSS (GB)</text>')
        for idx_l, (zh, en, col, d_s, m_g) in enumerate(leg_rows):
            yy = 20 + idx_l * 19
            by = yy + 5
            ty = by + 8
            dw = max(3, int(round(122 * min(1.0, d_s / m_dur)))) if d_s > 0 else 2
            ls.append(f'<g><circle cx="6" cy="{by + 4}" r="3" fill="{col}"/>')
            ls.append(f'<text x="12" y="{ty}" class="rt-sm-lbl t-zh">{esc(zh)}</text><text x="12" y="{ty}" class="rt-sm-lbl t-en">{esc(en)}</text>')
            ls.append(f'<rect x="112" y="{by}" width="122" height="9" rx="2" class="rt-sm-bg"/><rect x="112" y="{by}" width="{dw}" height="9" rx="2" fill="{col}" opacity=".85"/>')
            ls.append(f'<text x="238" y="{ty}" class="rt-sm-val">{esc(_fmt_dur(d_s))}</text>')
            ls.append(f'<rect x="292" y="{by}" width="118" height="9" rx="2" class="rt-sm-bg"/>')
            if m_g is not None:
                mw = max(3, int(round(118 * min(1.0, m_g / m_mem))))
                ls.append(f'<rect x="292" y="{by}" width="{mw}" height="9" rx="2" class="rt-sm-m"/>')
                m_lbl = f"{m_g:.1f}G" if m_g >= 10 else f"{m_g:.2f}G"
            else:
                m_lbl = "—"
            ls.append(f'<text x="414" y="{ty}" class="rt-sm-val">{esc(m_lbl)}</text></g>')
        ls.append("</svg>")
        leg_svg = "".join(ls)

    stage_block = ""
    if leg_svg:
        stage_block = f'<span class="ov-rt-card-stage">{leg_svg}</span>'
    elif segs:
        stage_block = (
            '<span class="ov-rt-card-stage">'
            f'<span class="ov-rt-track" aria-hidden="true">{"".join(segs)}</span>'
            f'<span class="ov-rt-card-leg">{"".join(legs[:4])}</span>'
            "</span>"
        )
    return (
        '<button type="button" class="ov-runtime-bar ov-rt-card-btn is-legacy" data-story-open="ov-runtime-modal" '
        'title="点击查看各任务与工具耗时、时间轴及内存详情 / Click for per-unit &amp; per-tool runtime details">'
        + mini_legacy
        + stage_block
        + role_html
        + "</button>"
        + modal
    )


def _runtime_card_html(vm):
    """Render 4th overview card (Runtime & Resources) in v1, legacy, or symmetric empty mode."""
    lgz = vm.get("lgz_summary") or {}
    timing = lgz.get("timing") or {}
    rp = timing.get("resource_profile")
    rt_body = _runtime_bar_html(vm)
    head_bits = []
    if _is_valid_resource_profile_v1(rp):
        env = rp.get("environment") or {}
        cutoff = _rp_str(rp.get("cutoff")) or "pre_delivery"
        cut_info = _RP_CUTOFF_LABELS.get(cutoff)
        req_t = _rp_int_nonneg(env.get("requested_threads"))
        mem_l = _rp_nonneg(env.get("memory_limit_gib"))
        if req_t is not None and mem_l is not None:
            head_bits.append(f'<span class="ov-chart-meta">{req_t}C · {esc(_rp_fmt_gib_num(mem_l))}</span>')
        elif cut_info:
            head_bits.append(f'<span class="ov-chart-meta">{bi(cut_info[0], cut_info[1])}</span>')
        head_bits.append(
            '<button type="button" class="ov-rt-head-cue" data-story-open="ov-runtime-modal">'
            + bi("详情 & 曲线 ↗", "Details & Curves ↗")
            + "</button>"
        )
    elif rt_body:
        head_bits.append(
            '<button type="button" class="ov-rt-head-cue" data-story-open="ov-runtime-modal">'
            + bi("详情 & 曲线 ↗", "Details & Curves ↗")
            + "</button>"
        )
    else:
        rt_body = (
            '<div class="ov-rt-card-empty">'
            f'<p class="ov-rt-empty-msg">{bi("暂无运行耗时与资源记录", "No runtime or resource telemetry recorded")}</p>'
            "</div>"
        )
    head_right = f'<span class="ov-rt-head-right">{"".join(head_bits)}</span>' if head_bits else ""
    return (
        '<article class="ov-chart-card ov-rt-card">'
        f'<div class="ov-chart-head"><h4>{bi("运行耗时与资源", "Runtime & Resources")}</h4>{head_right}</div>'
        f"{rt_body}"
        "</article>"
    )


def overview_summary_card(vm):
    """Render the opening Overview card (P1 single-rail switcher + P2 4 quality charts + runtime bar)."""
    mode = vm["meta"].get("mode")
    if mode in ("manual_only", "lgz_failed"):
        return ""
    lgz = vm.get("lgz_summary") or {}
    sv = lgz.get("sequence_versions") or {}
    chrs = lgz.get("chromosomes") or []
    versions = vm.get("final_versions") or []
    if not sv and not chrs and not versions:
        return ""

    tools = sorted((vm.get("refinement_summary") or {}).get("tools") or [], key=lambda r: tool_order(r["tool"]))
    auto = bool(tools)
    winning_v = _select_version(versions, tools, auto) if versions else None
    winning_tool_rec = (
        next((t for t in tools if winning_v and t["tool"] == winning_v["tool"]), None)
        if auto and winning_v else None
    )
    fstats = _final_track_stats(winning_v, winning_tool_rec) if (winning_v and winning_v.get("tracks")) else None

    excluded_chrs = {
        r["chr"]
        for r in (lgz.get("q0_scene") or [])
        if isinstance(r, dict) and r.get("chr") and r.get("status") == "not_required_unplaced"
    }
    chr_order = []
    if winning_v and winning_v.get("tracks"):
        chr_order = [c["chr"] for c in winning_v["tracks"]]
    elif chrs:
        chr_order = [c["chromosome"] for c in chrs if c.get("chromosome") not in excluded_chrs]
    elif isinstance(lgz.get("q0_scene"), list):
        chr_order = [
            r["chr"]
            for r in lgz["q0_scene"]
            if isinstance(r, dict) and r.get("chr") and r.get("status") != "not_required_unplaced"
        ]

    ds_names = [r["name"] for r in ((lgz.get("inputs") or {}).get("assemblies") or [])]
    if winning_v and winning_v.get("tracks"):
        for c in winning_v["tracks"]:
            for p in c.get("parts") or []:
                if p.get("source") and not p.get("edit"):
                    ds_names.append(p["source"]["dataset"])
    colors = {k: i % 6 for i, k in enumerate(dict.fromkeys(ds_names))}

    eo = resolve_entry_overview(vm)
    tel_info = _telomere_summary(lgz, chr_order)
    tel_ref = _telomere_refinement_info(vm, tel_info, chr_order)
    for edit in (winning_v or {}).get("fallback_edits", []):
        if "terminal" in edit:
            pair = list(tel_info["per_chr"].get(edit["chr"], (None, None)))
            pair[int(edit["terminal"] == "3prime")] = "extended"
            tel_info["per_chr"][edit["chr"]] = tuple(pair)
    if (winning_v or {}).get("fallback_edits"):
        tel_info = _summarize_tel_per_chr(tel_info["per_chr"], chr_order)
        if not auto and fstats:
            sv = {**sv, "q3": {**_sv_final(sv), "gap_count": fstats["gaps"], "gap_bp": fstats["gap_bp"]}}
    cen_map = _centromere_map(lgz)
    stages, default_key = _build_stage_tracks(
        vm, chr_order, colors, winning_v, winning_tool_rec, tel_info, auto, eo, tel_ref=tel_ref
    )

    domain = max(
        [1]
        + [int(r.get("length_bp") or 0) for k, r in (lgz.get("reference_tracks") or {}).items() if k not in excluded_chrs]
        + [int(row["len"]) for st in stages if st["rows"] for row in st["rows"].values()]
    )

    chr_n = len(chr_order) or _sv_final(sv).get("sequence_count") or 0
    tot_bp = (fstats or {}).get("total_bp") or _sv_final(sv).get("length_bp") or 0
    head_bits = []
    if chr_n:
        head_bits.append(bi(f"{chr_n} 条染色体", f"{chr_n} chrs"))
        head_bits.append(esc(fmt_bp_short(tot_bp)))
    tel_ran = bool(tel_ref.get("ran"))
    gap_label_h = (
        NAMES.get(winning_v["tool"], winning_v["tool"])
        if (auto and winning_v and winning_v.get("tool") and winning_v["tool"] != "lgz")
        else None
    )
    tel_label_h = tel_ref.get("winning_tool_name") if tel_ran else None
    if eo["entry_mode"] == "C":
        if auto and tel_ran:
            head_bits.append(bi("自备骨架 + 补洞/端粒精修", "User Backbone + Gap/Tel Refine"))
        elif auto:
            g_zh = gap_label_h or "补洞精修"
            g_en = gap_label_h or "Gap Refine"
            head_bits.append(bi(f"自备骨架 + {g_zh}", f"User Backbone + {g_en}"))
        elif tel_ran:
            t_zh = tel_label_h or "端粒精修"
            t_en = tel_label_h or "Telomere Refine"
            head_bits.append(bi(f"自备骨架 + {t_zh}", f"User Backbone + {t_en}"))
        else:
            head_bits.append(bi("自备骨架（跳过 LGZ）", "User Backbone (No LGZ)"))
    elif eo["entry_mode"] == "B":
        if auto and tel_ran:
            head_bits.append(bi("自备骨架 → LGZ 整合 + 补洞/端粒精修", "User Backbone → LGZ Integration + Gap/Tel Refine"))
        elif auto:
            g_zh = gap_label_h or "补洞精修"
            g_en = gap_label_h or "Gap Refine"
            head_bits.append(bi(f"自备骨架 → LGZ 整合 + {g_zh}", f"User Backbone → LGZ Integration + {g_en}"))
        elif tel_ran:
            t_zh = tel_label_h or "端粒精修"
            t_en = tel_label_h or "Telomere Refine"
            head_bits.append(bi(f"自备骨架 → LGZ 整合 + {t_zh}", f"User Backbone → LGZ Integration + {t_en}"))
        else:
            head_bits.append(bi("自备骨架 → LGZ 整合", "User Backbone → LGZ Integration"))
    elif auto and tel_ran:
        head_bits.append(bi("LGZ 整合 + 补洞/端粒精修", "LGZ + Gap/Tel Refine"))
    elif auto:
        if gap_label_h:
            head_bits.append(esc("LGZ + " + gap_label_h))
        else:
            head_bits.append(bi("LGZ 整合 + 补洞精修", "LGZ + Gap Refine"))
    elif tel_ran:
        if tel_label_h:
            head_bits.append(esc("LGZ + " + tel_label_h))
        else:
            head_bits.append(bi("LGZ 整合 + 端粒精修", "LGZ + Telomere Refine"))
    else:
        head_bits.append("LGZ-only")
    head_right = f'<span class="ov-head-meta">{" · ".join(head_bits)}</span>'
    topo_banner = _entry_topology_banner(vm, eo, auto, tel_ref=tel_ref)

    # P1: Stepper with animated flow connectors + single-rail stage view (zoomable & expandable)
    active_idx = next((idx for idx, st in enumerate(stages) if st["key"] == default_key), len(stages) - 1)
    active_is_final = bool(stages[active_idx]["is_final"]) if stages else False
    step_btns = []
    for i, st in enumerate(stages):
        active = i == active_idx
        done = i < active_idx
        has_rows = bool(st["rows"])
        cls = (
            "ov-step"
            + (" is-active" if active else "")
            + (" is-done" if done else "")
            + (" is-final" if st["is_final"] else "")
        )
        tip_zh = st.get("tip_zh") or st["zh"]
        tip_en = st.get("tip_en") or st["en"]
        tip_attr = f' title="{esc(tip_zh if tip_zh == tip_en else f"{tip_zh} / {tip_en}")}"'
        step_badge = bi("最终", "Final") if st["is_final"] else esc(str(i + 1))
        step_btns.append(
            f'<button type="button" class="{cls}" '
            f'data-ov-stage="{esc(st["key"])}" data-ov-idx="{i}" aria-pressed="{"true" if active else "false"}"'
            f'{tip_attr}{"" if has_rows else " disabled"}>'
            f'<span class="ov-step-top"><span class="ov-step-tag">{step_badge}</span>'
            f'<span class="ov-step-name">{bi(st["zh"], st["en"])}</span></span>'
            f'<span class="ov-step-sub">{bi(st["sub_zh"], st["sub_en"])}</span>'
            f"</button>"
        )
        if i + 1 < len(stages):
            passed = i < active_idx
            c_cls = "ov-step-conn" + (" is-passed" if passed else "") + (" is-final-flow" if (passed and active_is_final) else "")
            step_btns.append(
                f'<span class="{c_cls}" data-ov-conn="{i}" aria-hidden="true">'
                '<svg viewBox="0 0 28 14" width="28" height="14" fill="none">'
                '<line x1="1" y1="7" x2="21" y2="7" class="ov-conn-base"/>'
                '<line x1="1" y1="7" x2="21" y2="7" class="ov-conn-flow"/>'
                '<polyline points="17.5,3.2 22.5,7 17.5,10.8" class="ov-conn-head"/>'
                "</svg></span>"
            )

    active_stage = next((s for s in stages if s["key"] == default_key), stages[-1])
    jump_html = (
        f'<a class="ov-jump" data-ov-jump href="{esc(active_stage["href"])}">'
        f'{bi("查看", "Jump to")} <span data-ov-jump-lbl>{bi(active_stage["jump_zh"], active_stage["jump_en"])}</span> ↓</a>'
    )

    legend_bits = [
        f'<span class="legend-item"><i class="swatch" style="background:var(--ds-{c})"></i>'
        + (bi("初始骨架", "Input Backbone") if eo["is_user_backbone"] and ds in eo["internal_names"] else esc(ds))
        + "</span>"
        for ds, c in colors.items()
    ]
    legend_bits.append('<span class="legend-item"><i class="swatch" style="background:var(--gen-closed)"></i>' + bi("修补 / 闭合", "Repaired") + "</span>")
    legend_bits.append('<span class="legend-item"><i class="swatch is-orig-gap"></i>Gap</span>')
    tel_available_any = bool(tel_info["available"] or (tel_ran and tel_ref.get("per_chr")))
    if tel_available_any:
        legend_bits.append('<span class="legend-item"><i class="ov-tel-swatch"></i>' + bi("端粒", "Tel") + "</span>")

    ruler = (
        '<div class="ov-axis"><span>' + bi("染色体", "Chromosome") + '</span><span class="story-ruler">'
        + "".join(f"<span>{esc(fmt_bp_short(round(domain * i / 4)))}</span>" for i in range(5))
        + "</span></div>"
    )

    refs_map = lgz.get("reference_tracks") or {}
    ref_lens = {
        cname: int((refs_map.get(cname) or {}).get("length_bp") or 0)
        for cname in chr_order
        if int((refs_map.get(cname) or {}).get("length_bp") or 0) > 0
    }

    def _chr_row_html(cname):
        r = (active_stage["rows"] or {}).get(cname) if active_stage["rows"] else None
        clen = r["len"] if r else 0
        cgaps = r["gaps"] if r else 0
        segs = r["segs"] if r else []
        active_tel_map = active_stage.get("tel_per_chr") or tel_info["per_chr"]
        rail = _render_rail_html(
            segs, domain,
            tel_pair=active_tel_map.get(cname),
            show_tel=active_stage["show_tel"],
            cen_marks=cen_map.get(cname),
        )
        gcls = "ov-chr-gap is-zero" if cgaps == 0 else "ov-chr-gap"
        rlen = ref_lens.get(cname, 0)
        cov_html = ""
        if rlen > 0:
            cov_pct = 100.0 * clen / rlen
            cov_cls = "ov-chr-cov is-low" if cov_pct < 70.0 else "ov-chr-cov"
            cov_tip = f"Assembly / Ref: {clen:,} / {rlen:,} bp ({cov_pct:.1f}%)"
            cov_html = f'<small class="{cov_cls}" data-ov-cov title="{esc(cov_tip)}">{cov_pct:.1f}%</small>'
        return (
            f'<details class="ov-chr-row" data-ov-chr="{esc(cname)}">'
            f'<summary>'
            f'<span class="ov-chr-meta">'
            f'<strong class="ov-chr-name" title="{esc(cname)}">{esc(cname)}</strong>'
            f'<span class="ov-chr-stats">'
            f'<small class="ov-chr-len" data-ov-len>{esc(fmt_bp_short(clen))}</small>'
            f"{cov_html}"
            f'<small class="{gcls}" data-ov-gap>{cgaps}G</small>'
            f"</span></span>"
            f'<span class="ov-rail" data-ov-rail>{rail}</span>'
            f"</summary>"
            f'<div class="ov-chr-detail" data-ov-detail></div>'
            f"</details>"
        )

    if active_stage["rows"] and chr_order:
        visible_chrs = chr_order[:10]
        extra_chrs = chr_order[10:]
        rows_html = "".join(_chr_row_html(c) for c in visible_chrs)
        if extra_chrs:
            rows_html += (
                f'<details class="ov-more-chrs"><summary>{bi(f"展开其余 {len(extra_chrs)} 条染色体", f"Show {len(extra_chrs)} more chromosomes")}</summary>'
                + "".join(_chr_row_html(c) for c in extra_chrs)
                + "</details>"
            )
        zbtn = zoom_button("总览 · 阶段演化放大视图", "Overview · Stage Evolution Zoom")
        p1_tracks = f'<div class="ov-track-frame" data-zoom-frame="1">{ruler}<div class="ov-track-list" aria-label="Chromosome coverage">{rows_html}</div>{zbtn}</div>'
    else:
        p1_tracks = '<p class="muted" style="margin:.4rem 0">' + bi("当前摘要未附带分阶段片段坐标。", "Per-stage segment coordinates were not recorded.") + "</p>"

    def _encode_tel_map(tmap):
        return {
            cname: [
                2 if s5 in _TEL_EXTENDED_STATES else (1 if s5 == "already_present" else 0),
                2 if s3 in _TEL_EXTENDED_STATES else (1 if s3 == "already_present" else 0),
            ]
            for cname, (s5, s3) in (tmap or {}).items()
        }

    final_tel_map = (tel_ref.get("per_chr") if tel_ran and tel_ref.get("per_chr") else tel_info["per_chr"]) if tel_available_any else {}
    pre_tel_map = (tel_ref.get("before_per_chr") if tel_ran and tel_ref.get("before_per_chr") else tel_info["per_chr"]) if tel_available_any else {}
    pre_tel_encoded = _encode_tel_map(pre_tel_map) if pre_tel_map else {}

    stage_payload = {
        "domain": domain,
        "active": default_key,
        "order": [st["key"] for st in stages if st["rows"]],
        "ref": ref_lens,
        "stages": {
            st["key"]: {
                "tag": st["tag"],
                "tag_zh": st.get("tag_zh") or st["tag"],
                "tag_en": st.get("tag_en") or st["tag"],
                "zh": st["zh"],
                "en": st["en"],
                "href": st["href"],
                "jump_zh": st["jump_zh"],
                "jump_en": st["jump_en"],
                "show_tel": st["show_tel"],
                "is_final": st["is_final"],
                **(
                    {"tel": _encode_tel_map(st["tel_per_chr"])}
                    if st.get("tel_per_chr")
                    else ({"tel": pre_tel_encoded} if (tel_ran and st["show_tel"] and pre_tel_encoded) else {})
                ),
                "rows": {
                    cname: {"l": fmt_bp_short(r["len"]), "bp": int(r["len"]), "g": r["gaps"], "s": r["segs"]}
                    for cname, r in (st["rows"] or {}).items()
                },
            }
            for st in stages if st["rows"]
        },
        "tel": _encode_tel_map(final_tel_map),
        "cen": {cname: [[a, b] for a, b in marks] for cname, marks in cen_map.items()},
    }
    payload_json = json.dumps(stage_payload, ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/")

    # P2: 2x2 Key Metrics grid (Gap Count & Length, Contig Continuity, Structural Completeness, Runtime & Resources)
    c1_svg, c1_meta = _svg_gap_combo(vm, sv, versions, tools, winning_v, fstats, auto, eo)
    c2_svg, c2_meta = _svg_contig_continuity(stages, sv, fstats, auto, eo, tel_ref=tel_ref)
    final_tel_info = (
        _summarize_tel_per_chr(tel_ref.get("per_chr"), chr_order)
        if (tel_ran and tel_ref.get("per_chr"))
        else tel_info
    )
    c3_svg, c3_meta = _svg_donuts(sv, fstats, final_tel_info, lgz, colors, auto, eo, chr_order=chr_order)
    rt_card = _runtime_card_html(vm)

    p2_html = (
        '<div class="ov-subblock">'
        f'<div class="ov-sub-head"><h3>{bi("关键指标", "Key Metrics")}</h3></div>'
        '<div class="ov-charts-grid">'
        f'<article class="ov-chart-card"><div class="ov-chart-head"><h4>{bi("Gap 数量与长度", "Gap Count & Length")}</h4>{c1_meta}</div>{c1_svg}</article>'
        f'<article class="ov-chart-card"><div class="ov-chart-head"><h4>{bi("连续性跃升", "Contig Continuity")}</h4>{c2_meta}</div>{c2_svg}</article>'
        f'<article class="ov-chart-card"><div class="ov-chart-head"><h4>{bi("结构完整度", "Structural Completeness")}</h4>{c3_meta}</div>{c3_svg}</article>'
        f"{rt_card}"
        "</div>"
        "</div>"
    )

    p1_sub_note = (
        f' <span class="story-sub">{bi("自备骨架 → LGZ 整合", "User Backbone → LGZ Integration")}</span>'
        if eo["entry_mode"] == "B"
        else (
            f' <span class="story-sub">{bi("自备骨架 → 直通精修", "User Backbone → Direct Refinement")}</span>'
            if eo["entry_mode"] == "C"
            else ""
        )
    )

    return (
        STYLE
        + '<section class="panel path-story" id="assembly-overview">'
        '<div class="panel-head story-head">'
        f'<h2><span>{bi("总览", "Overview")}</span></h2>'
        f'<div class="panel-head-right">{head_right}</div>'
        "</div>"
        + topo_banner
        + '<div class="ov-subblock">'
        '<div class="ov-sub-head">'
        f'<h3>{bi("阶段演化", "Stage Evolution")}{p1_sub_note}</h3>'
        f'<div class="ov-p1-bar"><div class="legend-row" style="margin:0">{"".join(legend_bits)}</div><span class="ov-bar-sep" aria-hidden="true"></span>{jump_html}</div>'
        "</div>"
        f'<div class="ov-stepper" role="group" aria-label="Pipeline stages">{"".join(step_btns)}</div>'
        f"{p1_tracks}"
        "</div>"
        f"{p2_html}"
        f'<script type="application/json" id="ov-stage-data">{payload_json}</script>'
        + SCRIPT
        + "</section>"
    )


STYLE = """<style>
.ov-head-meta{font-size:var(--text-sm);font-weight:500;color:var(--text-muted);font-variant-numeric:tabular-nums}
.ov-mode-pill,.ov-cmp-pill{display:inline-flex;align-items:center;gap:.32rem;padding:2px 9px;border-radius:999px;font-size:var(--text-xs);font-weight:600;line-height:1.4;white-space:nowrap;border:1px solid var(--border-default)}
.ov-mode-pill.is-mode-a{background:var(--surface-subtle);border-color:var(--border-default);color:var(--text-secondary)}
.ov-mode-pill.is-mode-b{background:var(--brand-soft);border-color:var(--brand);color:var(--brand)}
.ov-mode-pill.is-mode-c{background:var(--tone-ok-bg);border-color:var(--tone-ok-line);color:var(--tone-ok-ink)}
.ov-cmp-pill.is-external{background:var(--tone-info-bg);border-color:var(--tone-info-line);color:var(--tone-info-ink)}
.ov-cmp-pill.is-self{background:var(--surface-muted);border-color:var(--border-default);color:var(--text-secondary);font-weight:500}
.ov-topo-banner{display:flex;align-items:center;justify-content:space-between;gap:.55rem .9rem;flex-wrap:wrap;margin:0 0 .85rem;padding:.55rem .78rem;border:1px solid var(--border-subtle);border-radius:var(--radius);background:var(--surface-subtle)}
.ov-topo-pills{display:inline-flex;align-items:center;gap:.4rem;flex-wrap:wrap}
.ov-topo-strip{display:inline-flex;align-items:center;gap:.32rem .4rem;flex-wrap:wrap;font-size:var(--text-xs)}
.ov-topo-node{display:inline-flex;align-items:center;padding:2.5px 8px;border-radius:5px;border:1px solid var(--border-subtle);background:var(--surface-panel);color:var(--text-primary);font-weight:500;white-space:nowrap;text-decoration:none;transition:border-color .14s ease,background .14s ease,color .14s ease}
.ov-topo-node.is-done{border-color:var(--tone-ok-line);background:var(--tone-ok-bg);color:var(--tone-ok-ink)}
.ov-topo-node.is-final{border-color:var(--gen-closed);background:var(--tone-ok-bg);color:var(--tone-ok-ink);font-weight:650}
.ov-topo-node.is-skip{border-style:dashed;border-color:var(--border-default);background:transparent;color:var(--text-muted)}
.ov-topo-node.is-opt{border-color:var(--border-subtle);background:var(--surface-panel);color:var(--text-muted)}
a.ov-topo-node:hover{border-color:var(--brand);background:var(--brand-soft);color:var(--brand);text-decoration:none}
a.ov-topo-node.is-final:hover{border-color:var(--gen-closed);background:var(--gen-closed);color:#fff;text-decoration:none}
.ov-topo-group{display:inline-flex;align-items:center;gap:.36rem;flex-wrap:wrap;padding:2.5px 6px;border-radius:6px;border:1px solid var(--tone-ok-line);background:var(--tone-ok-bg)}
.ov-topo-group-head{font-weight:650;font-size:var(--text-xs);color:var(--tone-ok-ink);padding:0 3px;white-space:nowrap}
.ov-topo-subs{display:inline-flex;align-items:center;gap:.2rem;flex-wrap:wrap}
.ov-topo-sub{display:inline-flex;align-items:center;padding:1.5px 6px;border-radius:4px;border:1px solid var(--border-subtle);background:var(--surface-panel);color:var(--text-secondary);font-size:11px;font-weight:500;white-space:nowrap;text-decoration:none;transition:border-color .14s ease,background .14s ease,color .14s ease}
a.ov-topo-sub:hover{border-color:var(--brand);background:var(--brand-soft);color:var(--brand);text-decoration:none}
.ov-topo-sub-arr{color:var(--border-strong);font-family:var(--font-mono);font-size:10px;user-select:none}
.ov-topo-arr{color:var(--border-strong);font-family:var(--font-mono);font-size:11px;user-select:none}
.ov-subblock+.ov-subblock{margin-top:1.05rem;padding-top:.95rem;border-top:1px solid var(--border-subtle)}
.ov-sub-head{display:flex;align-items:center;justify-content:space-between;gap:.5rem 1rem;flex-wrap:wrap;margin:0 0 .55rem}
.ov-sub-head h3{margin:0;font-size:var(--text-sub);font-weight:600;color:var(--text-primary)}
.ov-p1-bar{display:inline-flex;align-items:center;gap:.65rem;flex-wrap:wrap}
.ov-bar-sep{display:inline-block;width:1px;height:12px;background:var(--border-default)}
.ov-jump{font-size:var(--text-sm);font-weight:500;color:var(--accent);white-space:nowrap}
.ov-jump:hover{text-decoration:underline}
.ov-stepper{display:flex;align-items:center;gap:0;padding:.45rem .5rem;margin:0 0 .65rem;border:1px solid var(--border-subtle);border-radius:var(--radius);background:var(--surface-subtle)}
.ov-step{position:relative;flex:1 1 0;min-width:0;display:flex;flex-direction:column;gap:.16rem;padding:.44rem .62rem;border:1px solid var(--border-subtle);border-radius:7px;background:var(--surface-panel);color:var(--text-secondary);font-family:var(--font-sans);text-align:left;cursor:pointer;transition:background .15s ease,border-color .15s ease,box-shadow .15s ease,color .15s ease}
.ov-step:hover:not(:disabled):not(.is-active){border-color:var(--border-default);background:var(--surface-hover);color:var(--text-primary)}
.ov-step.is-done{border-color:var(--border-subtle);background:var(--surface-panel)}
.ov-step.is-active{border-color:var(--brand);background:var(--brand-soft);color:var(--brand);box-shadow:0 2px 6px -1px rgba(29,53,87,.12)}
.ov-step.is-active.is-final{border-color:var(--gen-closed);background:var(--tone-ok-bg);color:var(--tone-ok-ink);box-shadow:0 2px 6px -1px rgba(43,122,87,.14)}
.ov-step:disabled{opacity:.55;cursor:default}
.ov-step-top{display:flex;align-items:center;gap:.36rem;min-width:0}
.ov-step-tag{display:inline-flex;align-items:center;padding:.04rem .36rem;border-radius:4px;background:var(--surface-muted);font-family:var(--font-mono);font-size:var(--text-xs);font-weight:650;line-height:1.25;color:var(--text-secondary);flex-shrink:0;transition:background .15s ease,color .15s ease}
.ov-step.is-done .ov-step-tag{background:var(--brand-soft);color:var(--brand)}
.ov-step.is-active .ov-step-tag{background:var(--brand);color:#fff}
.ov-step.is-active.is-final .ov-step-tag{background:var(--gen-closed);color:#fff}
.ov-step-name{font-size:var(--text-sm);font-weight:600;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.ov-step.is-active .ov-step-name{font-weight:700;color:var(--brand)}
.ov-step.is-active.is-final .ov-step-name{color:var(--tone-ok-ink)}
.ov-step-sub{font-size:var(--text-xs);color:var(--text-muted);font-variant-numeric:tabular-nums;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.ov-step.is-active .ov-step-sub{color:var(--text-secondary);font-weight:500}
.ov-step-conn{flex:0 0 auto;display:inline-flex;align-items:center;justify-content:center;width:28px;color:var(--border-strong);user-select:none}
.ov-step-conn svg{display:block;overflow:visible}
.ov-conn-base{stroke:var(--border-default);stroke-width:1.4;stroke-linecap:round;opacity:.55}
.ov-conn-flow{stroke:var(--border-strong);stroke-width:1.6;stroke-linecap:round;stroke-dasharray:4 5;opacity:.55;animation:ov-flow 1.35s linear infinite}
.ov-conn-head{stroke:var(--border-strong);stroke-width:1.5;stroke-linecap:round;stroke-linejoin:round;opacity:.7;transition:stroke .16s ease,opacity .16s ease}
.ov-step-conn.is-passed .ov-conn-base{stroke:var(--brand);opacity:.22}
.ov-step-conn.is-passed .ov-conn-flow{stroke:var(--brand);stroke-width:1.8;opacity:.92;animation-duration:.9s}
.ov-step-conn.is-passed .ov-conn-head{stroke:var(--brand);opacity:1}
.ov-step-conn.is-passed.is-final-flow .ov-conn-base{stroke:var(--gen-closed)}
.ov-step-conn.is-passed.is-final-flow .ov-conn-flow,.ov-step-conn.is-passed.is-final-flow .ov-conn-head{stroke:var(--gen-closed)}
@keyframes ov-flow{from{stroke-dashoffset:18}to{stroke-dashoffset:0}}
@media (prefers-reduced-motion:reduce){.ov-conn-flow{animation:none}}
.ov-tel-swatch{display:inline-block;width:7px;height:7px;border-radius:50%;background:var(--brand);border:1.5px solid var(--surface-panel);box-shadow:0 0 0 1px var(--brand)}
.ov-track-frame{position:relative;border:1px solid var(--border-subtle);border-radius:var(--radius);background:var(--surface-panel);overflow:hidden;padding-bottom:2.3rem}
.ov-axis,.ov-chr-row>summary,.ov-stage-row{display:grid;grid-template-columns:206px minmax(0,1fr);align-items:center;gap:.75rem}
.ov-axis{padding:.42rem .85rem .36rem;background:var(--surface-subtle);border-bottom:1px solid var(--border-subtle);color:var(--text-secondary);font-size:var(--text-xs);font-weight:600}
.ov-axis .story-ruler{font-weight:500;color:var(--text-muted);font-size:var(--text-xs)}
.ov-chr-row{border-bottom:1px solid var(--border-subtle)}
.ov-chr-row:last-child{border-bottom:0}
.ov-chr-row>summary{cursor:pointer;list-style:none;padding:.34rem .85rem;min-height:2.05rem;transition:background .1s}
.ov-chr-row>summary::-webkit-details-marker{display:none}
.ov-chr-row>summary:hover,.ov-chr-row[open]>summary{background:var(--surface-subtle)}
.ov-chr-meta{display:flex;align-items:baseline;justify-content:space-between;gap:.32rem;min-width:0}
.ov-chr-name{display:inline-flex;align-items:center;gap:.32rem;font-family:var(--font-mono);font-size:var(--text-sm);font-weight:600;line-height:1.25;color:var(--text-primary);overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.ov-chr-name::before{content:'▸';font-size:10px;color:var(--text-muted);flex-shrink:0}
.ov-chr-row[open]>summary .ov-chr-name::before{content:'▾'}
.ov-chr-stats{display:inline-flex;align-items:baseline;gap:.28rem;flex-shrink:0;font-variant-numeric:tabular-nums}
.ov-chr-len{font-size:var(--text-xs);color:var(--text-muted)}
.ov-chr-cov{font-family:var(--font-mono);font-size:10.5px;font-weight:500;line-height:1.2;padding:.02rem .24rem;border-radius:3px;background:var(--surface-subtle);border:1px solid var(--border-subtle);color:var(--text-secondary)}
.ov-chr-cov.is-low{background:var(--tone-warn-bg);border-color:var(--tone-warn-line);color:var(--tone-warn-ink)}
.ov-chr-gap{font-family:var(--font-mono);font-size:var(--text-xs);font-weight:600;line-height:1.2;padding:.02rem .28rem;border-radius:3px;background:var(--surface-muted);color:var(--text-secondary)}
.ov-chr-gap.is-zero{background:var(--tone-ok-bg);color:var(--tone-ok-ink)}
.ov-chr-detail{padding:.38rem .85rem .5rem;border-top:1px dashed var(--border-subtle);background:var(--surface-subtle)}
.ov-chr-summary{display:flex;flex-wrap:wrap;align-items:center;gap:.32rem .75rem;margin:0 0 .35rem;padding-left:.85rem;font-size:var(--text-xs);color:var(--text-secondary);font-variant-numeric:tabular-nums}
.ov-chr-summary b{color:var(--text-primary);font-weight:600}
.ov-chr-summary .is-ok{color:var(--gen-closed);font-weight:600}
.ov-stage-row{min-height:1.48rem;padding:.08rem 0;border-radius:3px}
.ov-stage-row.is-current{background:var(--brand-soft)}
.ov-stage-row.is-current.is-final{background:var(--tone-ok-bg)}
.ov-stage-lbl{display:flex;align-items:center;justify-content:space-between;gap:.32rem;padding-left:.85rem;padding-right:.15rem;min-width:0;font-size:var(--text-xs);color:var(--text-secondary)}
.ov-stage-lbl-l{display:inline-flex;align-items:center;gap:.3rem;min-width:0;overflow:hidden}
.ov-stage-lbl-tag{display:inline-flex;align-items:center;padding:.02rem .26rem;border-radius:3px;background:var(--surface-panel);border:1px solid var(--border-subtle);font-family:var(--font-mono);font-size:10px;font-weight:650;line-height:1.25;color:var(--text-secondary);flex-shrink:0}
.ov-stage-row.is-current .ov-stage-lbl-tag{background:var(--brand);border-color:var(--brand);color:#fff}
.ov-stage-row.is-current.is-final .ov-stage-lbl-tag{background:var(--gen-closed);border-color:var(--gen-closed);color:#fff}
.ov-stage-lbl-name{white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.ov-rail{position:relative;display:block;height:18px;min-width:0;background-image:linear-gradient(to right,var(--border-subtle) 1px,transparent 1px);background-size:25% 100%}
.ov-seg{position:absolute;top:3px;height:12px;border-radius:2px}
.ov-seg.is-src{min-width:4px;box-shadow:inset 0 0 0 .6px rgba(255,255,255,.35)}
.ov-seg.is-patch{min-width:5px;background:var(--gen-closed);box-shadow:inset 0 0 0 .8px rgba(255,255,255,.5),0 0 0 .7px var(--gen-closed);z-index:3}
.ov-seg.is-gap{min-width:5px;background:repeating-linear-gradient(135deg,var(--border-strong) 0 1.5px,var(--surface-panel) 1.5px 3.5px);box-shadow:inset 0 0 0 1px var(--border-strong);z-index:2}
.ov-cen{position:absolute;bottom:0;height:2.5px;border-radius:1px;background:var(--gen-cen);opacity:.72;z-index:4}
.ov-tel{position:absolute;top:50%;width:7px;height:7px;border-radius:50%;transform:translate(-50%,-50%);z-index:5}
.ov-tel.is-ok{background:var(--brand);border:1.5px solid var(--surface-panel)}
.ov-tel.is-ext{background:var(--gen-closed);border:1.5px solid var(--surface-panel)}
.ov-tel.is-miss{background:var(--surface-panel);border:1.5px solid var(--border-strong)}
.ov-more-chrs>summary{padding:.42rem .85rem;font-size:var(--text-sm);font-weight:500;color:var(--accent);background:var(--surface-subtle);cursor:pointer;border-top:1px dashed var(--border-subtle);list-style:none}
.ov-more-chrs>summary::-webkit-details-marker{display:none}
.ov-more-chrs>summary:hover{background:var(--surface-hover)}
.story-zoom-stage .ov-track-frame{border:0;border-radius:0;padding-bottom:0;overflow:visible;min-width:100%;width:calc(100% * var(--chart-scale, 1))}
.story-zoom-stage .ov-axis,.story-zoom-stage .ov-chr-row>summary,.story-zoom-stage .ov-stage-row{grid-template-columns:196px minmax(0,1fr);gap:0;padding:0;align-items:stretch}
.story-zoom-stage .ov-axis{position:sticky;top:0;z-index:8;background:var(--surface-subtle)}
.story-zoom-stage .ov-axis>:first-child{position:sticky;left:0;z-index:9;background:var(--surface-subtle);padding:.52rem .7rem .42rem 1rem;border-right:1px solid var(--border-subtle);box-shadow:4px 0 8px -4px rgba(15,23,42,.12);display:flex;align-items:center}
.story-zoom-stage .ov-axis .story-ruler{margin:.52rem 1rem .42rem .8rem;min-width:0}
.story-zoom-stage .ov-chr-meta{position:sticky;left:0;z-index:5;background:var(--surface-panel);padding:.55rem .7rem .55rem 1rem;border-right:1px solid var(--border-subtle);box-shadow:4px 0 8px -4px rgba(15,23,42,.12);align-items:center}
.story-zoom-stage .ov-chr-row>summary:hover .ov-chr-meta,.story-zoom-stage .ov-chr-row[open]>summary .ov-chr-meta{background:var(--surface-subtle)}
.story-zoom-stage .ov-chr-detail{padding:0}
.story-zoom-stage .ov-chr-summary{position:sticky;left:0;width:fit-content;max-width:100%;margin:0;padding:.38rem 1rem .32rem 1.4rem;background:var(--surface-subtle)}
.story-zoom-stage .ov-stage-lbl{position:sticky;left:0;z-index:5;background:var(--surface-subtle);padding:.26rem .7rem .26rem 1.4rem;border-right:1px solid var(--border-subtle);box-shadow:4px 0 8px -4px rgba(15,23,42,.12)}
.story-zoom-stage .ov-stage-row.is-current .ov-stage-lbl{background:var(--brand-soft)}
.story-zoom-stage .ov-stage-row.is-current.is-final .ov-stage-lbl{background:var(--tone-ok-bg)}
.story-zoom-stage .ov-rail{margin:.42rem 1rem .42rem .8rem;height:22px;z-index:1}
.story-zoom-stage .ov-chr-detail .ov-rail{margin:.2rem 1rem .2rem .8rem}
.story-zoom-stage .ov-seg{top:3px;height:16px}
.story-zoom-stage .ov-seg.is-src,.story-zoom-stage .ov-seg.is-gap,.story-zoom-stage .ov-seg.is-patch{min-width:6px}
.ov-charts-grid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:.8rem}
.ov-chart-card{display:flex;flex-direction:column;border:1px solid var(--border-subtle);border-radius:var(--radius);background:var(--surface-subtle);padding:.68rem .85rem .58rem;min-width:0}
.ov-chart-head{display:flex;align-items:baseline;justify-content:space-between;gap:.35rem .5rem;flex-wrap:wrap;margin:0 0 .32rem}
.ov-chart-head h4{margin:0;font-size:var(--text-sub);font-weight:600;color:var(--text-primary)}
.ov-chart-meta{font-family:var(--font-mono);font-size:var(--text-xs);font-weight:500;line-height:1.25;color:var(--text-muted);font-variant-numeric:tabular-nums}
.ov-chart-meta.is-ok{color:var(--gen-closed);font-weight:600}
.ov-svg{display:block;width:100%;height:auto;flex:1 1 auto;background:var(--surface-panel);border:1px solid var(--border-subtle);border-radius:var(--radius-sm);padding:.18rem}
.ov-ax-txt{font-family:var(--font-mono);font-size:var(--svg-micro);font-weight:500;fill:var(--text-muted)}
.ov-ax-lbl{font-family:var(--font-mono);font-size:var(--svg-label);font-weight:600;fill:var(--text-secondary)}
.ov-ax-lbl.is-win{fill:var(--gen-closed)}
.ov-val-txt{font-family:var(--font-mono);font-size:var(--svg-label);font-weight:600;fill:var(--text-primary)}
.ov-bar-bp{font-family:var(--font-mono);font-size:var(--svg-micro);font-weight:500;fill:var(--text-muted)}
.ov-lbl-win{font-family:var(--font-mono);font-size:var(--svg-label);font-weight:650;fill:var(--gen-closed)}
.ov-lbl-sub{font-family:var(--font-mono);font-size:var(--svg-micro);font-weight:500;fill:var(--text-muted)}
.ov-donut-big{font-family:var(--font-mono);font-size:var(--svg-kpi);font-weight:700;fill:var(--text-primary)}
.ov-donut-sub{font-family:var(--font-mono);font-size:var(--svg-micro);font-weight:500;fill:var(--text-muted)}
.ov-donut-title{font-family:var(--font-sans);font-size:var(--svg-label);font-weight:600;fill:var(--text-primary)}
.ov-donut-cap{font-family:var(--font-sans);font-size:var(--svg-micro);font-weight:500;fill:var(--text-muted)}
.ov-leg-txt{font-family:var(--font-sans);font-size:var(--svg-micro);font-weight:500;fill:var(--text-secondary)}
.ov-bar-lbl{font-family:var(--font-mono);font-size:var(--svg-label);font-weight:600;fill:var(--text-secondary)}
.ov-bar-lbl.is-win{fill:var(--gen-closed)}
.ov-bar-val{font-family:var(--font-mono);font-size:var(--svg-micro);font-weight:600;fill:var(--text-secondary)}
.ov-bar-val.is-win{fill:var(--gen-closed)}
.ov-runtime-bar{width:100%;display:flex;align-items:center;gap:.55rem .85rem;flex-wrap:wrap;margin-top:.75rem;padding:.48rem .78rem;border:1px solid var(--border-subtle);border-radius:var(--radius);background:var(--surface-subtle);font-family:var(--font-sans);font-size:var(--text-xs);color:var(--text-secondary);font-variant-numeric:tabular-nums;text-align:left;cursor:pointer;transition:border-color .12s,background .12s,box-shadow .12s}
.ov-runtime-bar:hover{border-color:var(--brand);background:var(--surface-panel);box-shadow:0 1px 3px rgba(15,23,42,.06)}
.ov-rt-head-right{display:inline-flex;align-items:center;gap:.45rem;flex-wrap:wrap}
.ov-rt-head-cue{border:0;background:transparent;padding:0;font-family:var(--font-sans);font-size:var(--text-xs);font-weight:600;color:var(--accent);cursor:pointer;white-space:nowrap}
.ov-rt-head-cue:hover{text-decoration:underline}
.ov-rt-head-cue:focus-visible,.ov-rt-card-btn:focus-visible{outline:2px solid var(--focus-ring);outline-offset:2px}
.ov-rt-card-btn{margin-top:0;flex:1 1 auto;min-height:166px;display:flex;flex-direction:column;align-items:stretch;justify-content:space-between;gap:8px;padding:10px 12px;border:1px solid var(--border-subtle);border-radius:var(--radius-sm);background:var(--surface-panel)}
.ov-rt-card-btn:hover{border-color:var(--accent);background:var(--surface-panel);box-shadow:0 2px 6px rgba(15,23,42,.07)}
.ov-rt-mini-grid{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:5px 6px;width:100%}
.ov-rt-mini-grid.is-legacy{grid-template-columns:repeat(3,minmax(0,1fr))}
.ov-rt-mini-tile{display:flex;flex-direction:column;gap:1px;padding:4px 7px;border:1px solid var(--border-subtle);border-radius:var(--radius-sm);background:var(--surface-subtle);min-width:0}
.ov-rt-mini-tile small{font-size:10px;color:var(--text-muted);line-height:1.2;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.ov-rt-mini-tile b{font-family:var(--font-mono);font-size:12px;font-weight:700;color:var(--ink,var(--text-primary));line-height:1.25;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.ov-rt-mini-tile b.is-ok{color:var(--gen-closed)}
.ov-rt-card-stage{display:flex;flex-direction:column;gap:4px;width:100%;flex:1 1 auto;justify-content:center}
.ov-rt-stage-svg{width:100%;height:auto;display:block}
.ov-rt-stage-svg text{font-family:var(--font-mono);font-size:8.5px;font-weight:600;fill:var(--text-secondary)}
.ov-rt-stage-svg.is-fine text{font-size:10px}
.ov-rt-stage-svg .hd{font-family:var(--font-sans);font-size:9px;font-weight:650;fill:var(--text-muted)}
.ov-rt-stage-svg.is-fine .hd{font-size:10.5px}
.ov-rt-stage-svg .l{font-family:var(--font-sans);font-size:9.5px;font-weight:600;fill:var(--ink,var(--text-primary))}
.ov-rt-stage-svg.is-fine .l{font-size:11px}
.ov-rt-stage-svg .dr{font-family:var(--font-mono);font-size:8.5px;font-weight:500;fill:var(--text-muted)}
.ov-rt-stage-svg.is-fine .dr{font-size:10px}
.ov-rt-stage-svg .v{font-family:var(--font-mono);font-size:8.5px;font-weight:600;fill:var(--text-secondary)}
.ov-rt-stage-svg.is-fine .v{font-size:10px}
.ov-rt-stage-svg .bg{fill:var(--surface-muted);opacity:.42}
.ov-rt-stage-svg .m{fill:var(--ds-0);opacity:.88}
.ov-rt-stage-svg .d{fill:var(--ds-3);opacity:.85}
.ov-rt-stage-svg .c{fill:var(--ds-1);opacity:.38}
.ov-rt-stage-svg .a{fill:var(--ds-1);opacity:.95}
.ov-rt-stage-svg circle.rt-g-prepare{fill:var(--ds-5)}
.ov-rt-stage-svg circle.rt-g-alignment{fill:var(--ds-0)}
.ov-rt-stage-svg circle.rt-g-q0{fill:var(--ds-2)}
.ov-rt-stage-svg circle.rt-g-lgz{fill:var(--ds-1)}
.ov-rt-stage-svg circle.rt-g-gap{fill:var(--gen-closed)}
.ov-rt-stage-svg circle.rt-g-tel{fill:var(--ds-3)}
.ov-rt-stage-svg circle.rt-g-delivery{fill:var(--border-strong)}
.ov-rt-stage-svg circle.rt-g-parallel{fill:var(--ds-4)}
.ov-rt-stage-svg circle.rt-g-other{fill:var(--text-muted)}
.ov-rt-stage-svg .rt-sm-hd{font-family:var(--font-sans);font-size:9px;font-weight:650;fill:var(--text-muted)}
.ov-rt-stage-svg .rt-sm-lbl{font-family:var(--font-sans);font-size:9.5px;font-weight:600;fill:var(--ink,var(--text-primary))}
.ov-rt-stage-svg .rt-sm-val{font-family:var(--font-mono);font-size:8.5px;font-weight:600;fill:var(--text-secondary)}
.ov-rt-stage-svg .rt-sm-bg{fill:var(--surface-muted);opacity:.75}
.ov-rt-stage-svg .rt-sm-m{fill:var(--ds-0);opacity:.88}
.ov-rt-card-btn .ov-rt-track{flex:none;width:100%;min-width:0;height:8px}
.ov-rt-card-leg{display:flex;align-items:center;gap:4px 10px;flex-wrap:wrap;font-size:10.5px;color:var(--text-secondary)}
.ov-rt-card-foot{font-family:var(--font-mono);font-size:10.5px;color:var(--text-muted);border-top:1px dashed var(--border-subtle);padding-top:5px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.ov-rt-card-empty{flex:1 1 auto;min-height:166px;display:flex;align-items:center;justify-content:center;padding:16px;border:1px dashed var(--border-subtle);border-radius:var(--radius-sm);background:var(--surface-panel);text-align:center}
.ov-rt-empty-msg{margin:0;font-size:var(--text-xs);color:var(--text-muted)}
.ov-rt-head{white-space:nowrap;color:var(--text-muted)}
.ov-rt-head b{color:var(--text-primary);font-family:var(--font-mono);font-weight:600}
.ov-rt-mem{white-space:nowrap;color:var(--text-muted)}
.ov-rt-mem b{color:var(--gen-closed);font-family:var(--font-mono);font-weight:600}
.ov-rt-track{flex:1 1 150px;min-width:110px;display:flex;height:7px;border-radius:999px;overflow:hidden;background:var(--surface-muted);gap:1px}
.ov-rt-seg{display:block;height:100%}
.ov-rt-legend{display:inline-flex;align-items:center;gap:.35rem .65rem;flex-wrap:wrap}
.ov-rt-item{display:inline-flex;align-items:center;gap:.26rem;white-space:nowrap}
.ov-rt-item b{font-family:var(--font-mono);font-weight:600;color:var(--text-primary)}
.ov-rt-dot{display:inline-block;width:7px;height:7px;border-radius:2px;flex-shrink:0}
.ov-rt-more{margin-left:auto;color:var(--accent);font-weight:600;white-space:nowrap}
.ov-rt-strip{margin:0 0 .75rem;padding:.45rem .65rem;border:1px solid var(--border-subtle);border-radius:var(--radius-sm);background:var(--surface-subtle)}
.ov-rt-strip b.is-ok{color:var(--gen-closed)}
.ov-rt-table th,.ov-rt-table td{padding:7px 10px;font-size:var(--text-sm)}
.ov-rt-table thead th{font-size:var(--text-xs)}
.ov-rt-table-v1 td:nth-child(n+4):nth-child(-n+8){text-align:right;font-family:var(--font-mono);white-space:nowrap}
.ov-rt-st-ok{color:var(--text-secondary);font-size:var(--text-xs);font-weight:500}
.ov-rt-chip{white-space:nowrap;color:var(--text-muted)}
.ov-rt-chip b{color:var(--ink,var(--text-primary));font-family:var(--font-mono);font-weight:600}
#path-event-dialog:has(.ov-rt-profile),#path-event-dialog.is-rt-profile{width:min(1120px,calc(100vw - 2rem));max-height:min(90dvh,960px)}
#path-event-dialog[open]:has(.ov-rt-profile),#path-event-dialog[open].is-rt-profile{display:flex;flex-direction:column;overflow:hidden}
#path-event-dialog:has(.ov-rt-profile) .story-dlg-head,#path-event-dialog.is-rt-profile .story-dlg-head{flex:0 0 auto;position:sticky;top:0;z-index:8;padding:14px 22px}
#path-event-dialog:has(.ov-rt-profile) .story-dlg-body,#path-event-dialog.is-rt-profile .story-dlg-body{flex:1 1 auto;overflow-y:auto;padding:16px 22px 22px}
.ov-rt-profile{display:flex;flex-direction:column;gap:12px;color:var(--ink,var(--text-primary));font-variant-numeric:tabular-nums}
.ov-rt-envbar{padding:9px 14px;border:1px solid var(--border-subtle);border-radius:var(--radius);background:var(--surface-subtle);display:flex;flex-direction:column;gap:6px}
.ov-rt-env-row{display:flex;align-items:center;justify-content:space-between;gap:8px 14px;flex-wrap:wrap}
.ov-rt-env-items{display:inline-flex;align-items:center;gap:6px;flex-wrap:wrap;font-size:var(--text-sm);color:var(--text-secondary)}
.ov-rt-env-item b{color:var(--ink,var(--text-primary));font-family:var(--font-mono);font-weight:650}
.ov-rt-audit-details{border-top:1px dashed var(--border-subtle);padding-top:6px}
.ov-rt-audit-details>summary{cursor:pointer;list-style:none;display:inline-flex;align-items:center;gap:5px;font-size:var(--text-xs);font-weight:600;color:var(--text-muted);user-select:none}
.ov-rt-audit-details>summary::-webkit-details-marker{display:none}
.ov-rt-audit-details>summary::before{content:"▸";display:inline-block;transition:transform .14s}
.ov-rt-audit-details[open]>summary::before{transform:rotate(90deg)}
.ov-rt-audit-details>summary:hover{color:var(--ink,var(--text-primary))}
.ov-rt-audit-details>.ov-rt-meta-grid{margin-top:8px}
.ov-rt-sec-head h4{margin:0;font-size:var(--text-sub);font-weight:650;color:var(--ink,var(--text-primary))}
.ov-rt-badges{display:inline-flex;align-items:center;gap:5px;flex-wrap:wrap}
.ov-rt-meta-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(220px,1fr));gap:8px 14px;margin:0}
.ov-rt-meta-grid>div{border-left:2px solid var(--border-subtle);padding-left:9px;min-width:0}
.ov-rt-meta-grid dt{font-size:var(--text-xs);color:var(--text-muted);margin:0 0 2px}
.ov-rt-meta-grid dd{margin:0;font-size:var(--text-xs);color:var(--ink,var(--text-primary));font-weight:500;overflow-wrap:anywhere;line-height:1.45}
.ov-rt-inv-details{margin-top:8px;padding-top:8px;border-top:1px dashed var(--border-subtle)}
.ov-rt-inv-details>summary,.ov-rt-manual-hist>summary{cursor:pointer;font-size:var(--text-xs);font-weight:600;color:var(--accent)}
.ov-rt-manual-hist{margin-top:10px;padding-top:8px;border-top:1px dashed var(--border-subtle)}
.ov-rt-kpi-grid{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:10px}
.ov-rt-kpi{display:flex;flex-direction:column;gap:4px;padding:11px 13px;border:1px solid var(--border-subtle);border-radius:var(--radius);background:var(--surface-panel);min-width:0}
.ov-rt-kpi-lbl{font-size:var(--text-xs);font-weight:600;color:var(--text-muted)}
.ov-rt-kpi-val{font-family:var(--font-mono);font-size:18px;font-weight:700;line-height:1.2;color:var(--ink,var(--text-primary))}
.ov-rt-kpi-val small{font-family:var(--font-sans);font-size:var(--text-xs);font-weight:500;color:var(--text-muted)}
.ov-rt-kpi-sub{font-size:var(--text-xs);color:var(--text-secondary);line-height:1.35;display:flex;flex-wrap:wrap;align-items:center;gap:3px 6px}
.ov-rt-kpi-sub b{color:var(--ink,var(--text-primary));font-family:var(--font-mono);font-weight:600}
.ov-rt-section.is-fold{padding:0;background:var(--surface-panel)}
.ov-rt-fold-sum{cursor:pointer;list-style:none;display:flex;align-items:center;justify-content:space-between;gap:8px 12px;flex-wrap:wrap;padding:10px 14px;user-select:none}
.ov-rt-fold-sum::-webkit-details-marker{display:none}
.ov-rt-fold-title{display:inline-flex;align-items:center;gap:6px;font-size:var(--text-sub);font-weight:650;color:var(--ink,var(--text-primary))}
.ov-rt-fold-title::before{content:"▸";font-size:11px;color:var(--text-muted);transition:transform .14s}
.ov-rt-fold[open] .ov-rt-fold-title::before{transform:rotate(90deg);color:var(--accent)}
.ov-rt-fold-meta{font-size:var(--text-xs);color:var(--text-muted)}
.ov-rt-fold-sum:hover{background:var(--surface-subtle);border-radius:var(--radius)}
.ov-rt-fold-body{padding:4px 14px 14px;display:flex;flex-direction:column;gap:8px;border-top:1px solid var(--border-subtle)}
.ov-rt-tbl-bar{display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap;padding-top:6px}
.ov-rt-stage-svg .alt{fill:var(--surface-panel);opacity:.55}
.ov-rt-stage-svg .sc{font-family:var(--font-mono);font-size:8.5px;font-weight:500;fill:var(--text-muted)}
.ov-rt-na{color:var(--text-muted);font-family:var(--font-sans);font-size:var(--text-xs);font-weight:500}
.ov-rt-sub{color:var(--text-muted);font-size:var(--text-xs);font-weight:400}
.ov-rt-section{display:flex;flex-direction:column;gap:8px;padding:12px 14px;border:1px solid var(--border-subtle);border-radius:var(--radius);background:var(--surface-subtle);min-width:0}
.ov-rt-sec-head{display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap}
.ov-rt-count{font-family:var(--font-mono);font-size:var(--text-xs);font-weight:500;color:var(--text-muted)}
.ov-rt-tl-bar{display:flex;align-items:center;justify-content:space-between;gap:6px 10px;flex-wrap:wrap}
.ov-rt-leg{display:inline-flex;align-items:center;gap:6px 10px;flex-wrap:wrap;font-size:var(--text-xs);color:var(--text-secondary)}
.ov-rt-leg-item{display:inline-flex;align-items:center;gap:4px;white-space:nowrap}
.ov-rt-swatch{display:inline-block;width:9px;height:9px;border-radius:2px;opacity:.55}
.ov-rt-swatch.is-solid{opacity:.9}
.ov-rt-swatch.is-hatch{opacity:.85;background-image:repeating-linear-gradient(45deg,transparent 0 2px,var(--surface-panel) 2px 4px)}
.ov-rt-toggle-btn,.ov-rt-csv-btn,.ov-rt-pill{display:inline-flex;align-items:center;gap:4px;padding:3px 9px;border:1px solid var(--border-default);border-radius:var(--radius-sm);background:var(--surface-panel);color:var(--text-secondary);font-family:var(--font-sans);font-size:var(--text-xs);font-weight:500;cursor:pointer;transition:border-color .12s,background .12s,color .12s}
.ov-rt-toggle-btn:hover,.ov-rt-csv-btn:hover:not(:disabled),.ov-rt-pill:hover{border-color:var(--accent);color:var(--ink,var(--text-primary))}
.ov-rt-toggle-btn[aria-pressed="true"],.ov-rt-pill[aria-pressed="true"]{border-color:var(--accent);background:var(--accent);color:#fff;font-weight:600}
.ov-rt-toggle-btn:focus-visible,.ov-rt-csv-btn:focus-visible,.ov-rt-pill:focus-visible,.ov-rt-timeline-svg:focus-visible{outline:2px solid var(--focus-ring);outline-offset:2px}
.ov-rt-csv-btn:disabled{opacity:.48;cursor:not-allowed}
.ov-rt-readout{padding:6px 10px;border:1px solid var(--border-subtle);border-radius:var(--radius-sm);background:var(--surface-panel);font-family:var(--font-mono);font-size:var(--text-xs);color:var(--text-secondary);min-height:28px;display:flex;align-items:center;flex-wrap:wrap;gap:4px 10px}
.ov-rt-readout b{color:var(--ink,var(--text-primary));font-weight:600}
.ov-rt-plot-wrap{overflow-x:auto;-webkit-overflow-scrolling:touch;border-radius:var(--radius-sm)}
.ov-rt-plot-inner{min-width:600px}
.ov-rt-timeline-svg{cursor:crosshair;touch-action:pan-y}
.ov-rt-threads-layer{display:none}
.ov-rt-timeline-svg.show-threads .ov-rt-threads-layer{display:inline}
.ov-rt-track-title{font-family:var(--font-sans);font-size:9.5px;font-weight:650;fill:var(--text-secondary)}
.ov-rt-quota-lbl{font-family:var(--font-mono);font-size:8.5px;font-weight:600;fill:var(--accent)}
.ov-rt-peak-lbl{font-family:var(--font-mono);font-size:8.5px;font-weight:650;fill:var(--ds-0)}
.ov-rt-thr-ax{font-family:var(--font-mono);font-size:8px;font-weight:500;fill:var(--ds-4)}
.ov-rt-xhair{stroke:var(--ink,var(--text-primary));stroke-width:1;stroke-dasharray:3 2;pointer-events:none}
.ov-rt-xpt{stroke:var(--surface-panel);stroke-width:1.4;pointer-events:none}
.ov-rt-xpt.is-mem{fill:var(--ds-0)}
.ov-rt-xpt.is-cpu{fill:var(--ds-1)}
.ov-rt-xpt.is-thr{fill:var(--ds-4)}
.ov-rt-xpt.is-dsk{fill:var(--ds-3)}
.ov-rt-line{fill:none;stroke-width:1.7;stroke-linejoin:round}
.ov-rt-line.is-mem{stroke:var(--ds-0)}
.ov-rt-line.is-cpu{stroke:var(--ds-1)}
.ov-rt-line.is-ws{stroke:var(--ds-2);stroke-width:1.3}
.ov-rt-line.is-sc{stroke:var(--ds-3);stroke-width:1.4}
.ov-rt-thr-line{fill:none;stroke:var(--ds-4);stroke-width:1.2;stroke-dasharray:3 2.5}
.ov-rt-area{stroke:none;fill-opacity:.16}
.ov-rt-area.is-mem{fill:var(--ds-0)}
.ov-rt-area.is-cpu{fill:var(--ds-1)}
.ov-rt-area.is-ws{fill:var(--ds-2);fill-opacity:.24}
.ov-rt-area.is-sc{fill:var(--ds-3);fill-opacity:.28}
.rt-ax{stroke:var(--border-subtle);stroke-width:.8}
.rt-grid{stroke:var(--border-subtle);stroke-dasharray:2.5 3;stroke-width:.7}
.rt-cl{text-anchor:end;font-family:var(--font-mono);font-size:var(--svg-label);font-weight:600;fill:var(--text-secondary)}
.rt-dm{fill:var(--ds-3);stroke:var(--surface-panel);stroke-width:.8}
.rt-d{display:inline-block;width:7px;height:7px;border-radius:2px;margin-right:4px;vertical-align:middle}
.ov-rt-table-v1 td:nth-child(2){white-space:nowrap}
.ov-rt-table-v1 small,.ov-rt-table-v1 th>div{color:var(--text-muted);font-size:var(--text-xs);font-weight:400}
.rt-c1{fill:var(--ds-0)}.rt-c2{fill:url(#ov-rt-pat-cpu);stroke:var(--ds-1);stroke-width:.75}
.rt-r1{fill:var(--ds-2)}.rt-r2{fill:url(#ov-rt-pat-dsk);stroke:var(--ds-3);stroke-width:.75}
.rt-g-prepare{background:var(--ds-5)}.rt-g-alignment{background:var(--ds-0)}.rt-g-q0{background:var(--ds-2)}.rt-g-lgz{background:var(--ds-1)}.rt-g-gap{background:var(--gen-closed)}.rt-g-tel{background:var(--ds-3)}.rt-g-delivery{background:var(--border-strong)}.rt-g-parallel{background:var(--ds-4)}.rt-g-other{background:var(--text-muted)}
.ov-rt-empty-timeline{padding:14px 16px;border:1px dashed var(--border-default);border-radius:var(--radius-sm);background:var(--surface-panel)}
.ov-rt-empty-title{margin:0 0 4px;font-size:var(--text-sm);font-weight:650;color:var(--ink,var(--text-primary))}
.ov-rt-empty-desc{margin:0;font-size:var(--text-xs);color:var(--text-secondary);line-height:1.5}
.ov-rt-cmp-grid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:10px}
.ov-rt-cmp-miss{font-family:var(--font-sans);font-size:8.5px;fill:var(--text-muted)}
.ov-rt-cmp-note{margin:6px 0 0;font-size:var(--text-xs);color:var(--text-muted);line-height:1.45}
.ov-rt-filters{display:flex;align-items:center;gap:5px;flex-wrap:wrap}
.ov-rt-table-scroll{overflow-x:auto;max-height:360px;border:1px solid var(--border-subtle);border-radius:var(--radius-sm);background:var(--surface-panel)}
.ov-rt-grp-tag{display:inline-flex;align-items:center;gap:4px;white-space:nowrap}
@media (prefers-reduced-motion:reduce){
  .ov-rt-toggle-btn,.ov-rt-csv-btn,.ov-rt-pill,.ov-runtime-bar{transition:none}
}
@media (max-width:860px){
  .ov-charts-grid,.ov-rt-cmp-grid{grid-template-columns:1fr}
  .ov-stepper{flex-wrap:wrap;gap:.35rem}
  .ov-step{flex:1 1 118px}
  .ov-step-conn{display:none}
}
@media (max-width:850px){
  .ov-rt-kpi-grid{grid-template-columns:repeat(2,minmax(0,1fr))}
}
@media (max-width:760px){
  .ov-axis,.ov-chr-row>summary,.ov-stage-row{grid-template-columns:144px minmax(0,1fr);gap:.45rem;padding-left:.65rem;padding-right:.65rem}
  .ov-chr-detail{padding:.32rem .65rem .42rem}
  .ov-chr-summary,.ov-stage-lbl{padding-left:.35rem}
  .ov-chr-name{font-size:var(--text-xs)}
  .ov-bar-sep{display:none}
  .story-zoom-stage .ov-axis,.story-zoom-stage .ov-chr-row>summary,.story-zoom-stage .ov-stage-row{grid-template-columns:160px minmax(0,1fr);gap:0;padding:0}
}
@media (max-width:640px){
  .ov-rt-hide-sm{display:none}
}
@media (max-width:520px){
  .ov-rt-kpi-grid{grid-template-columns:1fr}
}
</style>"""

SCRIPT = r"""<script data-cgat-ui="1">(()=>{
const card=document.getElementById('assembly-overview'),raw=document.getElementById('ov-stage-data');
if(card&&raw){
let data;try{data=JSON.parse(raw.textContent||'{}');}catch(_){data=null;}
if(data){
const btns=Array.from(card.querySelectorAll('[data-ov-stage]'));
const conns=Array.from(card.querySelectorAll('[data-ov-conn]'));
const jump=card.querySelector('[data-ov-jump]'),jumpLbl=card.querySelector('[data-ov-jump-lbl]');
const domain=Math.max(1,Number(data.domain)||1);
let activeKey=data.active||'';
function mk(cls,left,width,bg,title){
  const el=document.createElement('span');
  el.className=cls;
  el.style.left=left.toFixed(4)+'%';
  if(width!=null)el.style.width=width.toFixed(4)+'%';
  if(bg)el.style.background=bg;
  if(title)el.title=title;
  return el;
}
function biEl(zh,en){
  const f=document.createDocumentFragment();
  const s1=document.createElement('span');s1.className='t-zh';s1.textContent=zh;
  const s2=document.createElement('span');s2.className='t-en';s2.textContent=en;
  f.append(s1,s2);return f;
}
function fillRail(rail,cname,info,showTel,stageTel){
  const frag=document.createDocumentFragment();
  const segs=(info&&info.s)||[];
  for(const seg of segs){
    const a=seg[0],b=seg[1],c=seg[2],l=100*a/domain,w=100*(b-a)/domain;
    if(c===9)frag.appendChild(mk('ov-seg is-gap',l,w));
    else if(c===8)frag.appendChild(mk('ov-seg is-patch',l,w));
    else frag.appendChild(mk('ov-seg is-src',l,w,'var(--ds-'+c+')'));
  }
  if(showTel){
    const cens=(data.cen||{})[cname]||[];
    for(const m of cens){frag.appendChild(mk('ov-cen',100*m[0]/domain,Math.max(0.35,100*(m[1]-m[0])/domain),null,'Candidate centromere'));}
    const tp=(stageTel&&stageTel[cname])||(data.tel||{})[cname];
    if(tp){
      const endPct=segs.length?100*segs[segs.length-1][1]/domain:0;
      const defs=[['5′',tp[0],0],['3′',tp[1],endPct]];
      for(const d of defs){
        const cls=d[1]===2?'ov-tel is-ext':(d[1]===1?'ov-tel is-ok':'ov-tel is-miss');
        frag.appendChild(mk(cls,d[2],null,null,d[0]+' telomere'));
      }
    }
  }
  rail.replaceChildren(frag);
}
function renderDetail(detailsEl){
  const box=detailsEl.querySelector('[data-ov-detail]');
  if(!box)return;
  const cname=detailsEl.dataset.ovChr,order=data.order||[],stages=data.stages||{};
  const frag=document.createDocumentFragment();
  const firstSt=order.length?stages[order[0]]:null,lastSt=order.length?stages[order[order.length-1]]:null;
  const firstInfo=firstSt&&firstSt.rows?firstSt.rows[cname]:null;
  const lastInfo=lastSt&&lastSt.rows?lastSt.rows[cname]:null;
  const sum=document.createElement('div');sum.className='ov-chr-summary';
  if(lastInfo){
    const sLen=document.createElement('span');sLen.append(biEl('终长 ','Length '));
    const bLen=document.createElement('b');bLen.textContent=lastInfo.l;sLen.append(bLen);sum.append(sLen);
  }
  if(firstInfo&&lastInfo){
    const g0=firstInfo.g,gf=lastInfo.g,diff=gf-g0;
    const sGap=document.createElement('span');sGap.textContent='Gap ';
    const bGap=document.createElement('b');
    bGap.textContent=g0===gf?String(gf):(g0+' → '+gf+(diff<0?' ('+diff+')':''));
    if(diff<0||gf===0)bGap.className='is-ok';
    sGap.append(bGap);sum.append(sGap);
  }
  const tp=(data.tel||{})[cname];
  if(tp){
    const sTel=document.createElement('span');sTel.append(biEl('端粒 ','Tel '));
    const fmtEnd=(code,side)=>side+(code===2?' +✓':(code===1?' ✓':' ○'));
    const bTel=document.createElement('b');bTel.textContent=fmtEnd(tp[0],'5′')+' / '+fmtEnd(tp[1],'3′');
    if(tp[0]>0&&tp[1]>0)bTel.className='is-ok';
    sTel.append(bTel);sum.append(sTel);
  }
  const cens=(data.cen||{})[cname];
  if(cens&&cens.length){
    const sCen=document.createElement('span');sCen.append(biEl('着丝粒候选 '+cens.length+' 处','Centromere '+cens.length));sum.append(sCen);
  }
  frag.append(sum);
  for(const k of order){
    const st=stages[k],info=st&&st.rows?st.rows[cname]:null;
    if(!info)continue;
    const row=document.createElement('div');
    row.className='ov-stage-row'+(k===activeKey?' is-current':'')+(st.is_final?' is-final':'');
    row.dataset.ovStageRow=k;
    const lbl=document.createElement('div');lbl.className='ov-stage-lbl';
    const left=document.createElement('span');left.className='ov-stage-lbl-l';
    const tag=document.createElement('span');tag.className='ov-stage-lbl-tag';
    if(st.tag_zh||st.tag_en){tag.append(biEl(st.tag_zh||st.tag||k,st.tag_en||st.tag||k));}else{tag.textContent=st.tag||k;}
    const nm=document.createElement('span');nm.className='ov-stage-lbl-name';nm.append(biEl(st.zh||k,st.en||k));
    left.append(tag,nm);
    const gap=document.createElement('small');gap.className='ov-chr-gap'+(info.g===0?' is-zero':'');gap.textContent=String(info.g)+'G';
    lbl.append(left,gap);
    const rail=document.createElement('div');rail.className='ov-rail';
    fillRail(rail,cname,info,!!st.show_tel,st.tel||null);
    row.append(lbl,rail);
    frag.append(row);
  }
  box.replaceChildren(frag);
  detailsEl.dataset.ovRendered='1';
}
function applyStage(key){
  const st=(data.stages||{})[key];
  if(!st)return;
  activeKey=key;
  let activeIdx=-1;
  for(const b of btns){
    const idx=Number(b.dataset.ovIdx);
    if(b.dataset.ovStage===key)activeIdx=idx;
  }
  const isFinalFlow=!!st.is_final;
  for(const b of btns){
    const idx=Number(b.dataset.ovIdx);
    const on=idx===activeIdx;
    b.classList.toggle('is-active',on);
    b.classList.toggle('is-done',activeIdx>=0&&idx<activeIdx);
    b.setAttribute('aria-pressed',on?'true':'false');
  }
  for(const c of conns){
    const idx=Number(c.dataset.ovConn);
    const passed=activeIdx>=0&&idx<activeIdx;
    c.classList.toggle('is-passed',passed);
    c.classList.toggle('is-final-flow',passed&&isFinalFlow);
  }
  if(jump&&st.href)jump.setAttribute('href',st.href);
  if(jumpLbl){
    const zh=jumpLbl.querySelector('.t-zh'),en=jumpLbl.querySelector('.t-en');
    if(zh)zh.textContent=st.jump_zh||'';
    if(en)en.textContent=st.jump_en||'';
  }
  for(const row of card.querySelectorAll('[data-ov-chr]')){
    const cname=row.dataset.ovChr,info=(st.rows||{})[cname];
    if(!info)continue;
    const lenEl=row.querySelector('[data-ov-len]'),covEl=row.querySelector('[data-ov-cov]'),gapEl=row.querySelector('[data-ov-gap]'),rail=row.querySelector('[data-ov-rail]');
    if(lenEl)lenEl.textContent=info.l||'';
    const rlen=(data.ref||{})[cname]||0;
    if(covEl&&rlen>0&&Number.isFinite(info.bp)){
      const pct=100*info.bp/rlen;
      covEl.textContent=pct.toFixed(1)+'%';
      covEl.classList.toggle('is-low',pct<70);
      covEl.title='Assembly / Ref: '+info.bp.toLocaleString('en-US')+' / '+rlen.toLocaleString('en-US')+' bp ('+pct.toFixed(1)+'%)';
    }
    if(gapEl){gapEl.textContent=String(info.g)+'G';gapEl.classList.toggle('is-zero',info.g===0);}
    if(rail)fillRail(rail,cname,info,!!st.show_tel,st.tel||null);
    for(const sr of row.querySelectorAll('[data-ov-stage-row]')){
      sr.classList.toggle('is-current',sr.dataset.ovStageRow===key);
    }
  }
}
for(const b of btns){b.addEventListener('click',()=>applyStage(b.dataset.ovStage));}
document.addEventListener('toggle',e=>{
  const d=e.target;
  if(d&&d.matches&&d.matches('details.ov-chr-row[data-ov-chr]')&&d.open&&!d.dataset.ovRendered)renderDetail(d);
},true);
}
}
})();(()=>{
const CSV_HDR=['profile_version','invocation_id','attempt_id','unit_id','stage_group','status','execution','product','start_s','end_s','wall_s','cpu_s','avg_effective_cores','peak_effective_cores','peak_tree_rss_bytes','single_process_max_rss_bytes','peak_storage_bytes','peak_scratch_bytes','delivery_bytes','requested_threads','memory_limit_gib','cpu_meter','rss_meter','storage_basis','quality','flags'];
const GRP_LBL={prepare:['准备','Prepare'],alignment:['比对','Alignment'],q0:['挂载骨架','Backbone'],lgz:['LGZ','LGZ'],gap:['补洞','Gap'],tel:['端粒','Telomere'],delivery:['交付','Delivery'],parallel:['并行重叠','Parallel'],other:['其他','Other']};
function mkBi(zh,en){
  const f=document.createDocumentFragment();
  const s1=document.createElement('span');s1.className='t-zh';s1.textContent=zh;
  const s2=document.createElement('span');s2.className='t-en';s2.textContent=en;
  f.append(s1,s2);return f;
}
function fmtDur(s){
  if(s===null||s===undefined||!Number.isFinite(s)||s<0)return '—';
  if(s===0)return '0s';
  if(s>=3600){let h=Math.floor(s/3600),m=Math.round((s-h*3600)/60);if(m===60){h++;m=0;}return m?h+'h '+m+'m':h+'h';}
  if(s>=60){const m=s/60;return m>=100?m.toFixed(0)+'m':m.toFixed(1)+'m';}
  return s>=10?s.toFixed(0)+'s':s.toFixed(1)+'s';
}
function fmtMemMiB(m){
  if(m===null||m===undefined||!Number.isFinite(m)||m<0)return '—';
  if(m===0)return '0 GiB';
  const g=m/1024;
  if(g>=100)return g.toFixed(1)+' GiB';
  if(g>=0.01)return g.toFixed(2)+' GiB';
  return m>=1?m.toFixed(1)+' MiB':m.toFixed(2)+' MiB';
}
function fmtCores(c){
  if(c===null||c===undefined||!Number.isFinite(c)||c<0)return '—';
  if(c===0)return '0';
  return c>=10?c.toFixed(1):c.toFixed(2);
}
function csvNum(v){
  return(typeof v==='number'&&Number.isFinite(v))?String(v):'';
}
function csvText(v){
  if(v===null||v===undefined)return '';
  let s=String(v);
  if(/^[ \f\v\u00a0\n]*[=+\-@\t\r]/.test(s))s="'"+s;
  if(/[",\r\n]/.test(s))s='"'+s.replace(/"/g,'""')+'"';
  return s;
}
function matchFilter(grp,flt){
  return flt==='all'||grp===flt||(flt==='other'&&grp==='parallel');
}
function buildCsv(payload,flt){
  const env=payload.env||{},invs=payload.invs||{},units=payload.units||[];
  const lines=[CSV_HDR.join(',')];
  for(const u of units){
    if(!matchFilter(u[3],flt))continue;
    const inv=invs[u[0]]||null;
    const rt=(inv&&inv[1]!==null&&inv[1]!==undefined)?inv[1]:env.rt;
    const ml=(inv&&inv[2]!==null&&inv[2]!==undefined)?inv[2]:env.ml;
    const sb=(inv&&inv[3])?inv[3]:env.sb;
    const row=[
      csvNum(payload.v||1),csvText(u[0]),csvText(u[1]),csvText(u[2]),csvText(u[3]),
      csvText(u[4]),csvText(u[5]),csvText(u[6]),
      csvNum(u[7]),csvNum(u[8]),csvNum(u[9]),csvNum(u[10]),
      csvNum(u[11]),csvNum(u[12]),csvNum(u[13]),csvNum(u[14]),
      csvNum(u[15]),csvNum(u[16]),csvNum(u[17]),
      csvNum(rt),csvNum(ml),
      csvText(u[18]!==null&&u[18]!==undefined?u[18]:env.cm),
      csvText(u[19]!==null&&u[19]!==undefined?u[19]:env.rm),
      csvText(sb),csvText(u[20]),csvText(u[21])
    ];
    lines.push(row.join(','));
  }
  return lines.join('\r\n')+'\r\n';
}
function initProfile(root){
  if(!root||root.dataset.rtBound==='1')return;
  root.dataset.rtBound='1';
  const rawEl=root.querySelector('script[data-rt-json="1"]');
  let payload=null;
  if(rawEl){try{payload=JSON.parse(rawEl.textContent||'{}');}catch(_){payload=null;}}
  if(!payload)return;

  let activeFilter='all';
  const filterWrap=root.querySelector('.ov-rt-filters');
  const countEl=root.querySelector('[data-rt-count="1"]');
  const tableRows=Array.from(root.querySelectorAll('tbody tr[data-rt-group]'));
  for(const area of root.querySelectorAll('[data-rt-area="1"]')){
    const line=area.nextElementSibling;
    const ld=line&&line.getAttribute?line.getAttribute('d'):'';
    if(ld&&area.dataset.base&&area.dataset.x0)area.setAttribute('d',ld+'V'+area.dataset.base+'H'+area.dataset.x0+'Z');
  }
  const fineHost=root.querySelector('[data-rt-stage-fine="1"]');
  if(fineHost&&Array.isArray(payload.sf)&&payload.sf.length){
    const sf=payload.sf;
    const fineMeta={prepare:['准备','Prepare','prepare'],alignment:['比对','Alignment','alignment'],q0:['挂载骨架','Backbone','q0'],step1:['LGZ Step 1','LGZ Step 1','lgz'],step2:['LGZ Step 2','LGZ Step 2','lgz'],step3:['LGZ Step 3','LGZ Step 3','lgz'],lgz_finalize:['LGZ 归档','LGZ Finalize','lgz'],'gap.degap':['补洞·DEGAP','Gap·DEGAP','gap'],'gap.quartet':['补洞·QuarTeT','Gap·QuarTeT','gap'],'gap.tgsgapcloser':['补洞·TGS','Gap·TGS','gap'],'gap.lrgapcloser':['补洞·LR','Gap·LR','gap'],'tel.telseeker':['端粒·DEGAP','Tel·DEGAP','tel'],'tel.teloclip':['端粒·Teloclip','Tel·Teloclip','tel'],'tel.telocomp':['端粒·TeloComp','Tel·TeloComp','tel'],delivery:['打包交付','Delivery','delivery']};
    const grpCol={prepare:'var(--ds-5)',alignment:'var(--ds-0)',q0:'var(--ds-2)',lgz:'var(--ds-1)',gap:'var(--gen-closed)',tel:'var(--ds-3)',delivery:'var(--border-strong)',parallel:'var(--ds-4)',other:'var(--text-muted)'};
    const esc=s=>String(s==null?'':s).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/"/g,'&quot;');
    const fg=v=>v==null?'—':(v===0?'0G':(v>=100?v.toFixed(0)+'G':(v>=10?v.toFixed(1)+'G':v.toFixed(2)+'G')));
    const fc=v=>v==null?'—':(v===0?'0C':(v>=100?v.toFixed(0)+'C':v.toFixed(1)+'C'));
    const fd=s=>{if(s==null)return'—';if(s>=3600){const h=Math.floor(s/3600),m=Math.round((s%3600)/60);return m?h+'h '+m+'m':h+'h';}if(s>=60){const m=s/60;return(m>=100?m.toFixed(0):m.toFixed(1))+'m';}return(s>=10?s.toFixed(0):s.toFixed(1))+'s';};
    const mMem=Math.max(1e-6,...sf.map(r=>r[2]||0));
    const mDsk=Math.max(1e-6,...sf.map(r=>r[3]||0));
    const mCpu=Math.max(1e-6,(payload.env&&payload.env.rt)||0,...sf.map(r=>r[4]||0));
    const rowH=26,topY=28,W=960,H=topY+sf.length*rowH+6,bh=H-topY-4;
    const cols=[[188,160,354,'峰值内存 (GiB)','Peak Mem (GiB)',fg(mMem)],[428,160,594,'峰值存储 (GiB)','Peak Disk (GiB)',fg(mDsk)],[668,140,814,'峰/均核数 (线程)','Peak/Avg Cores (Thr)',fc(mCpu)]];
    let out='<svg class="ov-svg ov-rt-stage-svg is-fine" data-rt-stage-chart="fine" viewBox="0 0 '+W+' '+H+'" role="img" aria-label="Fine-grained per-stage resource profile">';
    out+='<text x="16" y="19" class="hd t-zh">细分阶段 / 工具</text><text x="16" y="19" class="hd t-en">Stage / Tool</text>';
    for(let i=1;i<sf.length;i+=2)out+='<rect x="2" y="'+(topY+i*rowH)+'" width="'+(W-4)+'" height="'+rowH+'" rx="3" class="alt"/>';
    for(const [cx,cw,,hz,he,mx] of cols){
      out+='<text x="'+cx+'" y="19" class="hd t-zh">'+hz+'</text><text x="'+cx+'" y="19" class="hd t-en">'+he+'</text>';
      out+='<text x="'+(cx+cw)+'" y="19" text-anchor="end" class="sc">'+esc(mx)+'</text>';
      out+='<rect x="'+cx+'" y="'+topY+'" width="'+cw+'" height="'+bh+'" rx="2" class="bg"/>';
      out+='<line class="rt-grid" x1="'+(cx+Math.round(cw/2))+'" y1="'+topY+'" x2="'+(cx+Math.round(cw/2))+'" y2="'+(topY+bh)+'"/>';
      out+='<line class="rt-grid" x1="'+(cx+cw)+'" y1="'+topY+'" x2="'+(cx+cw)+'" y2="'+(topY+bh)+'"/>';
    }
    sf.forEach((r,i)=>{
      const key=r[0],ws=r[1]??null,mg=r[2]??null,dg=r[3]??null,pc=r[4]??null,ac=r[5]??null,pt=r[6]??null;
      const meta=fineMeta[key]||[key,key,'other'];
      const [zh,en,grp]=meta;
      const ry=topY+i*rowH,by=ry+7,ty=by+10,col=grpCol[grp]||'var(--text-muted)',dur=fd(ws);
      let cLbl=fc(pc);
      const sub=[];
      if(ac!=null)sub.push(fc(ac));
      if(pt!=null)sub.push(pt+'T');
      if(pc!=null&&sub.length)cLbl+=' ('+sub.join('·')+')';
      const tip=esc(zh+' / '+en+' ('+dur+') · Mem '+fg(mg)+' · Disk '+fg(dg)+' · Cores '+cLbl);
      out+='<g><title>'+tip+'</title><circle cx="9" cy="'+(by+5)+'" r="3.2" fill="'+col+'"/>';
      out+=zh!==en?'<text x="16" y="'+ty+'" class="l t-zh">'+esc(zh)+'</text><text x="16" y="'+ty+'" class="l t-en">'+esc(en)+'</text>':'<text x="16" y="'+ty+'" class="l">'+esc(en)+'</text>';
      out+='<text x="180" y="'+ty+'" text-anchor="end" class="dr">'+esc(dur)+'</text>';
      if(mg!=null){const w=mg===0?2:Math.max(3,Math.round(160*Math.min(1,mg/mMem)));out+='<rect x="188" y="'+by+'" width="'+w+'" height="11" rx="2" class="m"/>';}
      out+='<text x="354" y="'+ty+'" class="v">'+esc(fg(mg))+'</text>';
      if(dg!=null){const w=dg===0?2:Math.max(3,Math.round(160*Math.min(1,dg/mDsk)));out+='<rect x="428" y="'+by+'" width="'+w+'" height="11" rx="2" class="d"/>';}
      out+='<text x="594" y="'+ty+'" class="v">'+esc(fg(dg))+'</text>';
      if(pc!=null){const w=pc===0?2:Math.max(3,Math.round(140*Math.min(1,pc/mCpu)));out+='<rect x="668" y="'+by+'" width="'+w+'" height="11" rx="2" class="c"/>';}
      if(ac!=null&&ac>0){const w=Math.max(2,Math.round(140*Math.min(1,ac/mCpu)));out+='<rect x="668" y="'+by+'" width="'+w+'" height="11" rx="2" class="a"/>';}
      out+='<text x="814" y="'+ty+'" class="v">'+esc(cLbl)+'</text></g>';
    });
    out+='</svg>';
    fineHost.innerHTML=out;
  }
  if(filterWrap){
    filterWrap.addEventListener('click',ev=>{
      const btn=ev.target&&ev.target.closest?ev.target.closest('[data-rt-filter]'):null;
      if(!btn)return;
      activeFilter=btn.dataset.rtFilter||'all';
      for(const b of filterWrap.querySelectorAll('[data-rt-filter]')){
        b.setAttribute('aria-pressed',b===btn?'true':'false');
      }
      let shown=0;
      for(const tr of tableRows){
        const ok=matchFilter(tr.dataset.rtGroup||'other',activeFilter);
        tr.hidden=!ok;
        if(ok)shown++;
      }
      if(countEl)countEl.textContent=activeFilter==='all'?'('+tableRows.length+')':'('+shown+'/'+tableRows.length+')';
    });
  }

  const csvBtn=root.querySelector('[data-rt-csv="1"]');
  if(csvBtn){
    const canBlob=typeof Blob==='function'&&typeof URL!=='undefined'&&typeof URL.createObjectURL==='function';
    if(!canBlob&&!csvBtn.disabled){
      csvBtn.disabled=true;
      csvBtn.title='CSV download unsupported in this environment / 当前环境不支持本地 CSV 导出';
    }
    csvBtn.addEventListener('click',()=>{
      if(csvBtn.disabled||!canBlob)return;
      const csv=buildCsv(payload,activeFilter);
      const blob=new Blob(['\ufeff'+csv],{type:'text/csv;charset=utf-8'});
      const url=URL.createObjectURL(blob);
      const a=document.createElement('a');
      a.href=url;a.download='cgat-runtime-resources.csv';
      a.click();
      setTimeout(()=>{try{if(typeof URL.revokeObjectURL==='function')URL.revokeObjectURL(url);}catch(_){}},0);
    });
  }

  const svg=root.querySelector('[data-rt-svg="1"]');
  const readout=root.querySelector('[data-rt-readout="1"]');
  const thrBtn=root.querySelector('[data-rt-toggle-threads="1"]');
  if(!svg||!readout)return;

  const geom=payload.geom||[0,1,1,1,1,1];
  const tMin=geom[0],tMax=Math.max(tMin+1e-6,geom[1]),tSpan=tMax-tMin;
  const yMaxMem=Math.max(1e-6,geom[2]),yMaxCpu=Math.max(1e-6,geom[3]),yMaxThr=Math.max(1e-6,geom[4]),yMaxDsk=Math.max(1e-6,geom[5]);
  const segMap=new Map();
  for(const s of (payload.segs||[]))segMap.set(s[0],s);

  const runs=[],validPts=[];
  let curRun=null,prevSeg=null,lastDisk=null;
  for(const r of (payload.rows||[])){
    const seg=r[0],t_s=r[1];
    const v2=r.length>2?r[2]:null,v3=r.length>3?r[3]:null,v4=r.length>4?r[4]:null,v5=r.length>5?r[5]:null,v6=r.length>6?r[6]:null,v7=r.length>7?r[7]:null;
    const isSep=v2===null&&v3===null&&v4===null&&v5===null&&v6===null&&v7===null;
    if(isSep||(prevSeg!==null&&seg!==prevSeg)){
      if(curRun&&curRun.pts.length)runs.push(curRun);
      curRun=null;lastDisk=null;
    }
    prevSeg=seg;
    if(isSep)continue;
    let dWs=null,dSc=null,dAge=null;
    if(v6!==null&&v7!==null){
      lastDisk={t_s,ws:v6,sc:v7};
      dWs=v6;dSc=v7;dAge=0;
    }else if((v6===null)!==(v7===null)){
      lastDisk=null;
    }else if(lastDisk!==null){
      dWs=lastDisk.ws;dSc=lastDisk.sc;dAge=Math.max(0,t_s-lastDisk.t_s);
    }
    const segInfo=segMap.get(seg)||null;
    const pt={
      idx:validPts.length,seg,t_s,tree:v2,cores:v3,thr:v4,procs:v5,
      dWs,dSc,dAge,segInfo
    };
    validPts.push(pt);
    if(!curRun)curRun={seg,start_s:t_s,end_s:t_s,pts:[]};
    curRun.end_s=t_s;
    curRun.pts.push(pt);
  }
  if(curRun&&curRun.pts.length)runs.push(curRun);

  const xLine=svg.querySelector('[data-rt-xhair-line="1"]');
  const ptMem=svg.querySelector('[data-rt-xpt="mem"]');
  const ptCpu=svg.querySelector('[data-rt-xpt="cpu"]');
  const ptThr=svg.querySelector('[data-rt-xpt="thr"]');
  const ptDsk=svg.querySelector('[data-rt-xpt="dsk"]');
  const hit=svg.querySelector('[data-rt-hit="1"]')||svg;
  let activeIdx=-1;

  function clamp01(v){return Math.max(0,Math.min(1,v));}
  function findBand(seg,t_s){
    for(const b of (payload.bands||[])){
      if(b[0]===seg&&b[1]!==null&&b[2]!==null&&t_s>=b[1]-1e-6&&t_s<=b[2]+1e-6)return b;
    }
    return null;
  }
  function hideCrosshair(msgZh,msgEn){
    if(xLine)xLine.setAttribute('visibility','hidden');
    for(const p of [ptMem,ptCpu,ptThr,ptDsk]){if(p)p.setAttribute('visibility','hidden');}
    if(msgZh&&msgEn){
      const f=document.createDocumentFragment();
      f.append(mkBi(msgZh,msgEn));
      readout.replaceChildren(f);
    }
  }
  function showPoint(pt){
    if(!pt){hideCrosshair();return;}
    activeIdx=pt.idx;
    const x=78+860*clamp01((pt.t_s-tMin)/tSpan);
    if(xLine){
      xLine.setAttribute('x1',x.toFixed(1));xLine.setAttribute('x2',x.toFixed(1));
      xLine.setAttribute('visibility','visible');
    }
    if(ptMem){
      if(pt.tree!==null){
        const ym=108-74*clamp01((pt.tree/1024)/yMaxMem);
        ptMem.setAttribute('cx',x.toFixed(1));ptMem.setAttribute('cy',ym.toFixed(1));
        ptMem.setAttribute('visibility','visible');
      }else ptMem.setAttribute('visibility','hidden');
    }
    if(ptCpu){
      if(pt.cores!==null){
        const yc=213-74*clamp01(pt.cores/yMaxCpu);
        ptCpu.setAttribute('cx',x.toFixed(1));ptCpu.setAttribute('cy',yc.toFixed(1));
        ptCpu.setAttribute('visibility','visible');
      }else ptCpu.setAttribute('visibility','hidden');
    }
    if(ptThr){
      const showT=svg.classList.contains('show-threads')&&pt.thr!==null;
      if(showT){
        const yt=213-74*clamp01(pt.thr/yMaxThr);
        ptThr.setAttribute('cx',x.toFixed(1));ptThr.setAttribute('cy',yt.toFixed(1));
        ptThr.setAttribute('visibility','visible');
      }else ptThr.setAttribute('visibility','hidden');
    }
    if(ptDsk){
      if(pt.dWs!==null&&pt.dSc!==null){
        const yd=318-74*clamp01(((pt.dWs+pt.dSc)/1024)/yMaxDsk);
        ptDsk.setAttribute('cx',x.toFixed(1));ptDsk.setAttribute('cy',yd.toFixed(1));
        ptDsk.setAttribute('visibility','visible');
      }else ptDsk.setAttribute('visibility','hidden');
    }
    const frag=document.createDocumentFragment();
    const band=findBand(pt.seg,pt.t_s);
    const gl=band?(GRP_LBL[band[3]]||[band[3],band[3]]):['—','—'];
    const addSpan=(zh,en,val)=>{
      const sp=document.createElement('span');
      sp.append(mkBi(zh+' ',en+' '));
      const b=document.createElement('b');b.textContent=val;sp.append(b);
      frag.append(sp);
    };
    const stSp=document.createElement('span');
    stSp.append(mkBi('阶段 ','Stage '));
    const stB=document.createElement('b');
    stB.append(mkBi(gl[0]+(band&&band[4]?' ('+band[4]+')':''),gl[1]+(band&&band[4]?' ('+band[4]+')':'')));
    stSp.append(stB);frag.append(stSp);
    let tLbl=fmtDur(pt.t_s);
    if(pt.segInfo&&pt.segInfo[4]==='active_concatenated'){
      tLbl+=' (active)';
    }else if(pt.segInfo&&pt.segInfo[1]&&payload.invs&&payload.invs[pt.segInfo[1]]){
      const baseUtc=payload.invs[pt.segInfo[1]][0];
      const baseMs=baseUtc?Date.parse(baseUtc):NaN;
      if(Number.isFinite(baseMs)){
        const segOff=Number.isFinite(pt.segInfo[2])?pt.segInfo[2]:0;
        const dt=new Date(baseMs+Math.round((pt.t_s-segOff)*1000));
        if(Number.isFinite(dt.getTime()))tLbl+=' · '+dt.toISOString().slice(11,19)+'Z';
      }
    }
    addSpan('时刻','t',tLbl);
    addSpan('树 RSS','Tree RSS',fmtMemMiB(pt.tree));
    addSpan('等效核','Cores',fmtCores(pt.cores));
    const tpStr=(pt.thr!==null?String(pt.thr):'—')+' / '+(pt.procs!==null?String(pt.procs):'—');
    addSpan('线程/进程','Thr/Proc',tpStr);
    if(pt.dWs!==null&&pt.dSc!==null){
      const dStr=fmtMemMiB(pt.dWs)+' + '+fmtMemMiB(pt.dSc)+' ('+(pt.dAge===0?'0s':('+'+fmtDur(pt.dAge)))+(pt.segInfo&&pt.segInfo[5]?', '+pt.segInfo[5]:'')+')';
      addSpan('存储(工作区+临时)','Disk(ws+scr)',dStr);
    }else{
      addSpan('存储','Disk','—');
    }
    const note=document.createElement('span');note.className='ov-rt-sub';
    note.append(mkBi('（保留观测点）','(retained sample)'));
    frag.append(note);
    readout.replaceChildren(frag);
  }
  function findNearestInSegment(t_s){
    const segs=payload.segs||[];
    let segMatch=null;
    if(segs.length){
      for(const s of segs){
        if(s[2]!==null&&s[3]!==null&&t_s>=s[2]-tSpan*0.005&&t_s<=s[3]+tSpan*0.005){segMatch=s[0];break;}
      }
      if(segMatch===null)return null;
    }
    let bestRun=null;
    for(const run of runs){
      if(segMatch!==null&&run.seg!==segMatch)continue;
      const eps=run.pts.length===1?tSpan*0.012:tSpan*0.004;
      if(t_s>=run.start_s-eps&&t_s<=run.end_s+eps){bestRun=run;break;}
    }
    if(!bestRun)return null;
    const pts=bestRun.pts;
    let lo=0,hi=pts.length-1;
    while(lo<hi){
      const mid=(lo+hi)>>1;
      if(pts[mid].t_s<t_s)lo=mid+1;else hi=mid;
    }
    if(lo>0&&Math.abs(pts[lo-1].t_s-t_s)<=Math.abs(pts[lo].t_s-t_s))return pts[lo-1];
    return pts[lo];
  }
  function clientToSvgX(clientX,clientY){
    if(typeof svg.getScreenCTM==='function'&&typeof svg.createSVGPoint==='function'){
      const ctm=svg.getScreenCTM();
      if(ctm&&typeof ctm.inverse==='function'){
        const pt=svg.createSVGPoint();
        pt.x=clientX;pt.y=clientY;
        const loc=pt.matrixTransform(ctm.inverse());
        if(loc&&Number.isFinite(loc.x))return loc.x;
      }
    }
    if(typeof svg.getBoundingClientRect==='function'){
      const r=svg.getBoundingClientRect();
      if(r&&r.width>0)return((clientX-r.left)/r.width)*960;
    }
    return null;
  }
  function handlePointer(clientX,clientY){
    const sx=clientToSvgX(clientX,clientY);
    if(sx===null||sx<78||sx>938)return;
    const t_s=tMin+((sx-78)/860)*tSpan;
    const pt=findNearestInSegment(t_s);
    if(!pt){
      hideCrosshair('间隔区间（无连续采样，不跨间隔吸附）','Gap interval (no continuous sample; not snapping across gap)');
      return;
    }
    showPoint(pt);
  }
  if(thrBtn){
    const thrPath=svg.querySelector('[data-rt-thr-path="1"]');
    let thrBuilt=false;
    thrBtn.addEventListener('click',()=>{
      const on=!svg.classList.contains('show-threads');
      if(on&&thrPath&&!thrBuilt){
        thrBuilt=true;
        const segsD=[];
        for(const run of runs){
          let cmd='M',sub='';
          for(const pt of run.pts){
            if(pt.thr===null){cmd='M';continue;}
            const tx=Math.round(78+860*clamp01((pt.t_s-tMin)/tSpan));
            const ty=Math.round(213-74*clamp01(pt.thr/yMaxThr));
            sub+=cmd+tx+','+ty;cmd='L';
          }
          if(sub)segsD.push(sub);
        }
        thrPath.setAttribute('d',segsD.join(''));
      }
      svg.classList.toggle('show-threads',on);
      thrBtn.setAttribute('aria-pressed',on?'true':'false');
      if(activeIdx>=0&&validPts[activeIdx])showPoint(validPts[activeIdx]);
    });
  }
  hit.addEventListener('pointermove',ev=>handlePointer(ev.clientX,ev.clientY));
  hit.addEventListener('pointerdown',ev=>handlePointer(ev.clientX,ev.clientY));
  hit.addEventListener('touchmove',ev=>{if(ev.touches&&ev.touches[0])handlePointer(ev.touches[0].clientX,ev.touches[0].clientY);},{passive:true});
  svg.addEventListener('pointerleave',()=>{if(document.activeElement!==svg)hideCrosshair();});
  svg.addEventListener('keydown',ev=>{
    if(!validPts.length)return;
    if(ev.key==='ArrowRight'){ev.preventDefault();showPoint(validPts[activeIdx<0?0:Math.min(validPts.length-1,activeIdx+1)]);}
    else if(ev.key==='ArrowLeft'){ev.preventDefault();showPoint(validPts[activeIdx<0?validPts.length-1:Math.max(0,activeIdx-1)]);}
    else if(ev.key==='Home'){ev.preventDefault();showPoint(validPts[0]);}
    else if(ev.key==='End'){ev.preventDefault();showPoint(validPts[validPts.length-1]);}
  });
}
function syncDialog(){
  const dlg=document.getElementById('path-event-dialog');
  const prof=dlg?dlg.querySelector('.ov-rt-profile'):document.querySelector('.ov-rt-profile');
  if(dlg)dlg.classList.toggle('is-rt-profile',!!(dlg.querySelector('.ov-rt-profile')));
  if(prof)initProfile(prof);
}
document.addEventListener('cgat-story-open',syncDialog);
const dlg=document.getElementById('path-event-dialog');
if(dlg){
  dlg.addEventListener('close',()=>dlg.classList.remove('is-rt-profile'));
  const body=dlg.querySelector('[data-story-content]');
  if(body&&typeof MutationObserver!=='undefined'){
    new MutationObserver(syncDialog).observe(body,{childList:true});
  }
}
syncDialog();
})();</script>"""
