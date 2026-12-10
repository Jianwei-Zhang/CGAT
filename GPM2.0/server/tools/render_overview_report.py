"""Offline report: source inputs and chromosome groups precede the assembly and delivery views."""
from __future__ import annotations

import json
import re

try:
    from render_final_story import final_card
    from render_gap_story import gap_card
    from render_overview_summary import entry_mode_badge_html, overview_summary_card, telomere_refinement_ran
    from render_terminal_story import terminal_card
    from render_repair_story import repair_card, DIALOG
    from render_path_story import (
        assignment_card,
        direct_backbone_baseline_card,
        input_card,
        q0_card,
        resolve_entry_overview,
        section,
        zoom_button,
    )
    from render_refinement_report import (
        bi,
        callout,
        esc,
        fmt_bp_short,
        workbench_page,
    )
    from report_gap_story import NAMES
except ModuleNotFoundError:
    from .render_final_story import final_card
    from .render_gap_story import gap_card
    from .render_overview_summary import entry_mode_badge_html, overview_summary_card, telomere_refinement_ran
    from .render_terminal_story import terminal_card
    from .render_repair_story import repair_card, DIALOG
    from .render_path_story import (
        assignment_card,
        direct_backbone_baseline_card,
        input_card,
        q0_card,
        resolve_entry_overview,
        section,
        zoom_button,
    )
    from .render_refinement_report import (
        bi,
        callout,
        esc,
        fmt_bp_short,
        workbench_page,
    )
    from .report_gap_story import NAMES


def _format_header_time(raw: str) -> str:
    if not raw:
        return ""
    text = raw.strip()
    m = re.match(r"^(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2})(?::\d{2}(?:\.\d+)?)?(Z|[+-]\d{2}:?\d{2})?$", text)
    if m:
        date_part, hm_part, tz_part = m.groups()
        if tz_part in ("Z", "+00:00", "-00:00", "+0000"):
            disp = f"{date_part} {hm_part} UTC"
        elif tz_part:
            disp = f"{date_part} {hm_part} {tz_part}"
        else:
            disp = f"{date_part} {hm_part}"
    else:
        disp = text
    return f'<time class="cgat-time" datetime="{esc(text)}" title="{esc(text)}">{esc(disp)}</time>'


def _run_notices(vm):
    meta = vm["meta"]
    lgz = vm["lgz_summary"]
    tools = vm["refinement_summary"]["tools"]
    unconst = lgz.get("q0", {}).get("not_constructed_chromosomes") or 0
    # Failure / interrupt / manual-only banner if applicable
    top_alert = ""
    if meta["mode"] == "manual_only":
        top_alert = callout(
            bi("尚无自动总报告，以下仅展示当前工作区的手动精修批次与产物。", "No automatic overview report yet; showing manual refinement batches only."),
            tone="info",
        )
    elif meta["mode"] == "lgz_failed" or meta["batch_status"] in ("failed", "interrupted", "invalidated"):
        reasons = lgz.get("failure_reasons") or [t["reason"] for t in tools if t.get("reason")]
        reason_line = "；".join(esc(r) for r in reasons[:3]) if reasons else bi("请在工作区查看 logs/run_all.log。", "See logs/run_all.log in the workspace.")
        stopped=[r.get('unit') or r.get('stage_id') or r.get('unit_id') for r in lgz.get('timing',{}).get('units',[]) if r.get('status') in ('failed','interrupted')]
        if any(stopped):reason_line+=' · '+', '.join(esc(x) for x in stopped if x)
        if lgz.get('href'):reason_line+=f' · <a href="{esc(lgz["href"])}">'+bi('过程诊断','Stage diagnostics')+'</a>'
        title = bi("本次运行未完成，未声明最终交付产物", "Run did not complete; no final delivery declared")
        if meta["batch_status"] == "invalidated":
            title = bi("当前精修批次已失效", "Current refinement batch is invalidated")
        top_alert = callout(reason_line, tone="err", title=title, title_raw=True)

    warn_unconst = (
        callout(
            bi(
                f"挂载骨架中有 {unconst:,} 条参考染色体未构建，以下仅展示已输出序列。",
                f"{unconst:,} reference chromosome(s) not constructed in the chromosome backbone.",
            ),
            tone="warn",
        )
        if unconst > 0
        else ""
    )

    return top_alert + warn_unconst


BC_STYLE = """<style>
:root{--bc-plus:var(--brand);--bc-minus:var(--gen-gap)}
html[data-theme="dark"]{--bc-plus:#8cb4e6;--bc-minus:#f87171}
@media (prefers-color-scheme:dark){html:not([data-theme="light"]){--bc-plus:#8cb4e6;--bc-minus:#f87171}}
.bc-tabs{margin:0 0 .65rem}
.bc-tab-count{display:inline-flex;align-items:center;padding:0 .34rem;border-radius:999px;background:var(--surface-panel);border:1px solid var(--border-subtle);font:600 10.5px/1.35 var(--font-mono);color:var(--text-muted)}
.stage-tab.is-active .bc-tab-count{background:rgba(255,255,255,.18);border-color:rgba(255,255,255,.32);color:#fff}
.bc-frame{position:relative;border:1px solid var(--border-subtle);border-radius:var(--radius);background:var(--surface-panel);padding:.55rem .65rem 2.35rem;overflow:hidden}
.bc-svg{display:block;width:100%;height:auto}
.bc-hit.is-plus{stroke:var(--bc-plus,var(--brand))}
.bc-hit.is-minus{stroke:var(--bc-minus,var(--gen-gap))}
.bc-hit:hover{stroke-width:3.4;filter:brightness(1.08)}
.bc-leg-line{display:inline-block;width:13px;height:2.5px;border-radius:2px;vertical-align:middle}
.bc-leg-line.is-plus{background:var(--bc-plus,var(--brand))}
.bc-leg-line.is-minus{background:var(--bc-minus,var(--gen-gap))}
.bc-leg-grid{display:inline-block;width:12px;height:0;border-top:1.5px dashed var(--border-strong);vertical-align:middle}
.bc-ax-lbl{font:600 9.5px/1 var(--font-mono);fill:var(--text-secondary)}
.bc-ax-title{font:600 10.5px/1 var(--font-sans);fill:var(--text-muted)}
.bc-state-card{padding:.85rem 1rem;border:1px solid var(--border-subtle);border-left:3px solid var(--brand);border-radius:var(--radius-sm);background:var(--surface-subtle)}
.bc-state-card.is-empty{border-left-color:var(--border-strong)}
.bc-state-title{font-weight:650;font-size:.88rem;color:var(--text-primary);margin:0 0 .28rem}
.bc-state-desc{font-size:.82rem;color:var(--text-secondary);line-height:1.5;margin:0}
.bc-state-meta{margin:.45rem 0 0;font:500 .76rem/1.35 var(--font-mono);color:var(--text-muted)}
.story-zoom-stage .bc-frame{border:0;border-radius:0;padding:.75rem 1rem;overflow:visible;min-width:100%;width:calc(100% * var(--chart-scale, 1))}
</style>"""


def _bc_version_labels(vid: str, eo: dict) -> tuple[str, str]:
    key = str(vid or "").strip()
    low = key.lower()
    if low == "initial":
        return ("初始骨架", "Initial backbone")
    if low == "baseline":
        if eo["entry_mode"] == "C":
            return ("基线骨架（直通）", "Baseline (Direct)")
        return ("基线骨架 (LGZ)", "Baseline (LGZ)")
    if low in NAMES:
        t = NAMES[low]
        return (t, t)
    for tk, tv in NAMES.items():
        if tv.lower() == low:
            return (tv, tv)
    return (key, key)


def _bc_offsets(records):
    offsets = {}
    ordered = []
    total = 0
    for r in records or ():
        if not isinstance(r, dict) or not r.get("id"):
            continue
        length = max(0, int(r.get("length") or 0))
        rid = str(r["id"])
        offsets[rid] = total
        ordered.append((rid, total, length))
        total += length
    return offsets, ordered, max(1, total)


def backbone_views(vm):
    eo = resolve_entry_overview(vm)
    if not eo["is_user_backbone"]:
        return ""
    data = vm.get("backbone_comparison")
    if not isinstance(data, dict) or not data.get("views"):
        return ""

    views = [v for v in data.get("views", []) if isinstance(v, dict)]
    if not views:
        return ""

    is_ext = eo["reference_mode"] == "external"
    target_zh = "外部比较参考" if is_ext else "初始骨架"
    target_en = "External Reference" if is_ext else "Initial Backbone"
    cmp_label = eo["comparison_label"] or ("external" if is_ext else "Initial user backbone")

    offsets_t, ordered_t, nt = _bc_offsets(data.get("target_records") or [])

    active_idx = 0
    for idx, v in enumerate(views):
        if v.get("status") == "measured" and v.get("blocks"):
            active_idx = idx

    tabs_html = []
    panels_html = []
    W, H = 760, 320
    pad_l, pad_r, pad_t, pad_b = 88, 22, 18, 48
    plot_w, plot_h = W - pad_l - pad_r, H - pad_t - pad_b
    plot_bottom = pad_t + plot_h

    for idx, v in enumerate(views):
        vid = str(v.get("version_id") or f"view_{idx}")
        v_zh, v_en = _bc_version_labels(vid, eo)
        status = str(v.get("status") or "")
        is_active = idx == active_idx
        blocks = v.get("blocks") if isinstance(v.get("blocks"), list) else []
        tot_blocks = int(v.get("total_blocks") or len(blocks))

        if status == "identity_by_construction":
            chip = '<span class="bc-tab-count">=</span>'
        elif status == "no_hits":
            chip = '<span class="bc-tab-count">0</span>'
        else:
            chip = f'<span class="bc-tab-count">{tot_blocks:,}</span>'

        tabs_html.append(
            f'<button type="button" class="stage-tab{" is-active" if is_active else ""}" '
            f'data-stage-btn="{idx}" data-stage-target="bc-view-{idx}" data-bc-version="{esc(vid)}">'
            f'{bi(v_zh, v_en)}{chip}</button>'
        )

        offsets_q, ordered_q, nq = _bc_offsets(v.get("query_records") or [])
        panel_cls = "bc-panel" + ("" if is_active else " is-hidden")

        if status == "identity_by_construction":
            inner = (
                '<div class="bc-state-card is-identity">'
                f'<p class="bc-state-title">{bi("按构建序列完全一致（非独立外部比对）", "Identical by construction (not an independent alignment)")}</p>'
                '<p class="bc-state-desc">'
                + bi(
                    "当前视图将初始自备骨架与自身坐标基准（self_backbone）直接对照：二者具有完全一致的染色体顺序、长度与 SHA-256 校验值，因此不绘制合成对角线。切换至基线或下游精修工具标签页，可查看缺口闭合与端粒延伸后相对于初始骨架的实测结构与长度变化。",
                    "This view compares the initial user-supplied backbone against its own coordinate axis (self_backbone): both share identical chromosome order, lengths, and SHA-256 digests, so no synthetic diagonal is drawn. Switch to baseline or downstream refined tool tabs to inspect measured structural and length shifts relative to the initial backbone.",
                )
                + "</p>"
                + f'<p class="bc-state-meta">{bi(f"{len(ordered_q)} 条染色体 · 总长 {nq:,} bp", f"{len(ordered_q)} chromosomes · {nq:,} bp")}</p>'
                "</div>"
            )
        elif status == "no_hits" or not blocks:
            inner = (
                '<div class="bc-state-card is-empty">'
                f'<p class="bc-state-title">{bi("实测比对无命中记录", "No measured alignment hits")}</p>'
                '<p class="bc-state-desc">'
                + bi(
                    "已完成序列比对，但当前评估版本与比较基准之间未产生符合过滤条件的共线性比对块。",
                    "Alignment completed with zero qualifying synteny blocks between this version and the comparison axis.",
                )
                + "</p>"
                + f'<p class="bc-state-meta">X: {esc(cmp_label)} ({nt:,} bp) · Y: {esc(v_en)} ({nq:,} bp)</p>'
                "</div>"
            )
        else:
            svg_parts = [
                f'<svg class="bc-svg" viewBox="0 0 {W} {H}" role="img" aria-label="{esc(f"{v_en} vs {target_en} synteny dotplot")}">',
                f'<rect x="{pad_l}" y="{pad_t}" width="{plot_w}" height="{plot_h}" fill="var(--surface-panel)" stroke="var(--border-default)"/>',
            ]
            # Vertical chromosome boundary gridlines + X tick labels
            max_grid_t = len(ordered_t) <= 80
            for tid, off, tlen in ordered_t:
                if off > 0 and max_grid_t:
                    gx = pad_l + plot_w * off / nt
                    svg_parts.append(
                        f'<line x1="{gx:.2f}" y1="{pad_t}" x2="{gx:.2f}" y2="{plot_bottom}" stroke="var(--border-subtle)" stroke-dasharray="3 3"/>'
                    )
                span_px = plot_w * tlen / nt
                if span_px >= 26.0:
                    cx = pad_l + plot_w * (off + tlen * 0.5) / nt
                    disp = tid if len(tid) <= 10 else tid[:9] + "…"
                    svg_parts.append(f'<line x1="{cx:.2f}" y1="{plot_bottom}" x2="{cx:.2f}" y2="{plot_bottom + 4}" stroke="var(--border-strong)"/>')
                    svg_parts.append(
                        f'<text x="{cx:.2f}" y="{plot_bottom + 15}" text-anchor="middle" class="bc-ax-lbl"><title>{esc(f"{tid} ({tlen:,} bp)")}</title>{esc(disp)}</text>'
                    )

            # Horizontal chromosome boundary gridlines + Y tick labels (0 at bottom, nq at top)
            max_grid_q = len(ordered_q) <= 80
            for qid, off, qlen in ordered_q:
                if off > 0 and max_grid_q:
                    gy = plot_bottom - plot_h * off / nq
                    svg_parts.append(
                        f'<line x1="{pad_l}" y1="{gy:.2f}" x2="{pad_l + plot_w}" y2="{gy:.2f}" stroke="var(--border-subtle)" stroke-dasharray="3 3"/>'
                    )
                span_py = plot_h * qlen / nq
                if span_py >= 13.0:
                    cy = plot_bottom - plot_h * (off + qlen * 0.5) / nq
                    disp = qid if len(qid) <= 11 else qid[:10] + "…"
                    svg_parts.append(f'<line x1="{pad_l - 4}" y1="{cy:.2f}" x2="{pad_l}" y2="{cy:.2f}" stroke="var(--border-strong)"/>')
                    svg_parts.append(
                        f'<text x="{pad_l - 7}" y="{cy + 3:.2f}" text-anchor="end" class="bc-ax-lbl"><title>{esc(f"{qid} ({qlen:,} bp)")}</title>{esc(disp)}</text>'
                    )

            # X and Y axis titles (strictly separated .t-zh / .t-en)
            cx_mid = pad_l + plot_w * 0.5
            cy_mid = pad_t + plot_h * 0.5
            x_zh = f"X：{target_zh} · {cmp_label}（{len(ordered_t)} 条 · {fmt_bp_short(nt)}）"
            x_en = f"X: {target_en} · {cmp_label} ({len(ordered_t)} seqs · {fmt_bp_short(nt)})"
            y_zh = f"Y：{v_zh}（{len(ordered_q)} 条 · {fmt_bp_short(nq)}）"
            y_en = f"Y: {v_en} ({len(ordered_q)} seqs · {fmt_bp_short(nq)})"
            svg_parts.append(f'<text x="{cx_mid:.1f}" y="{H - 8}" text-anchor="middle" class="bc-ax-title t-zh">{esc(x_zh)}</text>')
            svg_parts.append(f'<text x="{cx_mid:.1f}" y="{H - 8}" text-anchor="middle" class="bc-ax-title t-en">{esc(x_en)}</text>')
            svg_parts.append(f'<text x="14" y="{cy_mid:.1f}" text-anchor="middle" transform="rotate(-90 14 {cy_mid:.1f})" class="bc-ax-title t-zh">{esc(y_zh)}</text>')
            svg_parts.append(f'<text x="14" y="{cy_mid:.1f}" text-anchor="middle" transform="rotate(-90 14 {cy_mid:.1f})" class="bc-ax-title t-en">{esc(y_en)}</text>')

            plus_bins = 0
            minus_bins = 0
            plus_blocks = 0
            minus_blocks = 0
            aligned_bp_sum = 0
            strokes = []
            for block in blocks:
                r = block.get("representative")
                if not isinstance(r, dict):
                    continue
                t_off = offsets_t.get(r.get("target"), 0)
                q_off = offsets_q.get(r.get("query"), 0)
                x1 = pad_l + (t_off + int(r.get("target_start0") or 0)) * plot_w / nt
                x2 = pad_l + (t_off + int(r.get("target_end0") or 0)) * plot_w / nt
                y1 = plot_bottom - (q_off + int(r.get("start0") or 0)) * plot_h / nq
                y2 = plot_bottom - (q_off + int(r.get("end0") or 0)) * plot_h / nq
                strand = r.get("strand") or "+"
                cnt = int(block.get("count") or 1)
                abp = int(block.get("aligned_bp") or 0)
                aligned_bp_sum += abp
                if strand == "-":
                    y1, y2 = y2, y1
                    minus_bins += 1
                    minus_blocks += cnt
                    s_cls = "bc-hit is-minus"
                    s_col = "var(--gen-gap)"
                else:
                    plus_bins += 1
                    plus_blocks += cnt
                    s_cls = "bc-hit is-plus"
                    s_col = "var(--brand)"
                tip_bits = [
                    f"{r.get('query')} [{int(r.get('start0') or 0):,}, {int(r.get('end0') or 0):,}) → "
                    f"{r.get('target')} [{int(r.get('target_start0') or 0):,}, {int(r.get('target_end0') or 0):,}) ({strand})",
                    f"{cnt:,} block(s)",
                ]
                if abp > 0:
                    tip_bits.append(f"{abp:,} aligned bp")
                if r.get("mapq") is not None:
                    tip_bits.append(f"MAPQ {r['mapq']}")
                strokes.append(
                    f'<line class="{s_cls}" x1="{x1:.2f}" y1="{y1:.2f}" x2="{x2:.2f}" y2="{y2:.2f}" '
                    f'stroke="{s_col}" stroke-width="2.2" stroke-linecap="round">'
                    f'<title>{esc(" · ".join(tip_bits))}</title></line>'
                )
            svg_parts.extend(strokes)
            svg_parts.append("</svg>")

            meta_bits = [
                bi(
                    f"展示 {len(strokes):,} 组代表块 / 共 {tot_blocks:,} 条比对",
                    f"{len(strokes):,} representative bins / {tot_blocks:,} total blocks",
                )
            ]
            if aligned_bp_sum > 0:
                meta_bits.append(bi(f"累计比对 {fmt_bp_short(aligned_bp_sum)}", f"aligned {fmt_bp_short(aligned_bp_sum)}"))
            legend_html = (
                '<div class="legend-row" style="margin:0">'
                f'<span class="legend-item"><i class="bc-leg-line is-plus"></i>{bi(f"正向共线 (+) · {plus_blocks:,}", f"Collinear (+) · {plus_blocks:,}")}</span>'
                f'<span class="legend-item"><i class="bc-leg-line is-minus"></i>{bi(f"反向倒位 (-) · {minus_blocks:,}", f"Inverted (-) · {minus_blocks:,}")}</span>'
                f'<span class="legend-item"><i class="bc-leg-grid"></i>{bi("染色体边界", "Chr boundary")}</span>'
                "</div>"
            )
            toolbar = f'<div class="story-toolbar"><div>{" · ".join(meta_bits)}</div>{legend_html}</div>'
            zbtn = zoom_button(f"07 骨架共线性对照 · {v_zh}", f"07 Backbone Synteny · {v_en}")
            inner = toolbar + f'<div class="bc-frame" data-zoom-frame="1">{"".join(svg_parts)}{zbtn}</div>'

        panels_html.append(
            f'<div class="{panel_cls}" data-stage-panel="bc-view-{idx}" data-bc-status="{esc(status)}">{inner}</div>'
        )

    right_summary = (
        bi(f"外部参考：{cmp_label}", f"External ref: {cmp_label}")
        if is_ext
        else bi("自身骨架坐标基准", "Self-backbone coordinate axis")
    )
    sub_zh = "外部参考共线性" if is_ext else "自身骨架偏移对照"
    sub_en = "vs External Reference" if is_ext else "vs Initial Backbone"
    body_html = (
        BC_STYLE
        + '<div class="bc-evo-root" data-evo-root="1">'
        + f'<div class="stage-tabs bc-tabs" role="tablist" aria-label="Backbone comparison views">{"".join(tabs_html)}</div>'
        + "".join(panels_html)
        + "</div>"
    )
    return section(
        "backbone-comparison",
        "07",
        "骨架共线性对照",
        "Backbone Synteny Comparison",
        body_html,
        sub_zh=sub_zh,
        sub_en=sub_en,
        right=right_summary,
    )


def _normalize_story_numbering(cards_html: str) -> str:
    """Normalize `<small class="story-num">` sequentially (01, 02, ...) across `.path-story` cards in Mode B/C."""
    marker = '<section class="panel path-story" id="'
    if marker not in cards_html:
        return cards_html
    parts = cards_html.split(marker)
    head = parts[0]
    rebuilt = []
    id_to_num = {}
    seq = 0
    for chunk in parts[1:]:
        sec_id = chunk.split('"', 1)[0]
        if '<small class="story-num">' in chunk:
            seq += 1
            num_str = f"{seq:02d}"
            id_to_num[sec_id] = num_str
            chunk = re.sub(
                r'<small class="story-num">[^<]+</small>',
                f'<small class="story-num">{num_str}</small>',
                chunk,
                count=1,
            )
            chunk = re.sub(r'(data-zoom-title-zh=")\d{2}\s+', rf"\g<1>{num_str} ", chunk)
            chunk = re.sub(r'(data-zoom-title-en=")\d{2}\s+', rf"\g<1>{num_str} ", chunk)
        rebuilt.append((sec_id, chunk))

    if id_to_num:
        for idx, (sec_id, chunk) in enumerate(rebuilt):
            if sec_id != "assembly-overview":
                continue

            def _patch_payload(m):
                try:
                    payload = json.loads(m.group(2))
                except ValueError:
                    return m.group(0)
                for st in (payload.get("stages") or {}).values():
                    href = str(st.get("href") or "")
                    if href.startswith("#") and href[1:] in id_to_num:
                        n = id_to_num[href[1:]]
                        if isinstance(st.get("jump_zh"), str):
                            st["jump_zh"] = re.sub(r"^\d{2}\s+", f"{n} ", st["jump_zh"])
                        if isinstance(st.get("jump_en"), str):
                            st["jump_en"] = re.sub(r"^\d{2}\s+", f"{n} ", st["jump_en"])
                raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/")
                return m.group(1) + raw + m.group(3)

            chunk = re.sub(
                r'(<script type="application/json" id="ov-stage-data">)(.*?)(</script>)',
                _patch_payload,
                chunk,
                count=1,
                flags=re.S,
            )
            m_href = re.search(r'<a class="ov-jump" data-ov-jump href="#([^"]+)">', chunk)
            if m_href and m_href.group(1) in id_to_num:
                n = id_to_num[m_href.group(1)]
                chunk = re.sub(
                    r'(<span data-ov-jump-lbl><span class="t-zh">)\d{2}\s+',
                    rf"\g<1>{n} ",
                    chunk,
                    count=1,
                )
                chunk = re.sub(
                    r'(<span data-ov-jump-lbl>.*?<span class="t-en">)\d{2}\s+',
                    rf"\g<1>{n} ",
                    chunk,
                    count=1,
                )
            rebuilt[idx] = (sec_id, chunk)

    return head + "".join(marker + chunk for _, chunk in rebuilt)


def render_overview(vm):
    meta = vm["meta"]
    ws_name = meta.get("workspace_name") or "CGAT Workspace"
    gen_at = meta.get("generated_at") or ""

    eo = resolve_entry_overview(vm)
    hdr_badge = ""
    if meta['mode']=='manual_only':
        body=_run_notices(vm)
    else:
        hdr_badge = entry_mode_badge_html(eo) if eo["is_user_backbone"] else ""
        lgz = vm["lgz_summary"]
        if eo["entry_mode"] == "C":
            cards = (
                overview_summary_card(vm)
                + input_card(
                    lgz["inputs"],
                    backbone_entry=vm.get("backbone_entry"),
                    entry_overview=vm.get("entry_overview"),
                    backbone_comparison=vm.get("backbone_comparison"),
                )
                + direct_backbone_baseline_card(
                    lgz,
                    backbone_entry=vm.get("backbone_entry"),
                    entry_overview=vm.get("entry_overview"),
                )
                + backbone_views(vm)
                + gap_card(vm)
                + final_card(vm)
            )
            body = _run_notices(vm) + _normalize_story_numbering(cards) + DIALOG
        elif eo["entry_mode"] == "B":
            cards = (
                overview_summary_card(vm)
                + input_card(
                    lgz["inputs"],
                    backbone_entry=vm.get("backbone_entry"),
                    entry_overview=vm.get("entry_overview"),
                    backbone_comparison=vm.get("backbone_comparison"),
                )
                + assignment_card(
                    lgz.get("assignment", {}),
                    ref_tracks=lgz.get("reference_tracks"),
                    assemblies=lgz.get("inputs", {}).get("assemblies"),
                    funnel=lgz.get("funnel"),
                    backbone_entry=vm.get("backbone_entry"),
                    entry_overview=vm.get("entry_overview"),
                )
                + q0_card(
                    lgz,
                    backbone_entry=vm.get("backbone_entry"),
                    entry_overview=vm.get("entry_overview"),
                )
                + repair_card(lgz)
                + repair_card(lgz, structural=True)
                + terminal_card(lgz)
                + backbone_views(vm)
                + gap_card(vm)
                + final_card(vm)
            )
            body = _run_notices(vm) + _normalize_story_numbering(cards) + DIALOG
        else:
            body = (
                _run_notices(vm)
                + overview_summary_card(vm)
                + backbone_views(vm)
                + input_card(lgz["inputs"])
                + assignment_card(
                    lgz.get("assignment", {}),
                    ref_tracks=lgz.get("reference_tracks"),
                    assemblies=lgz.get("inputs", {}).get("assemblies"),
                    funnel=lgz.get("funnel"),
                )
                + q0_card(lgz)
                + repair_card(lgz)
                + repair_card(lgz, structural=True)
                + terminal_card(lgz)
                + gap_card(vm)
                + final_card(vm)
                + DIALOG
            )

    brand_icon = (
        '<span class="cgat-brand-icon" aria-hidden="true">'
        '<svg width="22" height="22" viewBox="0 0 8 8" fill="none">'
        '<path fill="var(--logo-navy)" d="M4 0 5 1 4 2 3 1Z"/>'
        '<path fill="var(--logo-red)" d="M0 2h2l1 1 1-1 1 1 1-1h2L5 5 4 4 3 5Z"/>'
        '<path fill="var(--logo-navy)" d="M3 5 4 6 3 7 2 6Z"/>'
        '<path fill="var(--logo-navy)" d="M5 5 6 6 5 7 4 6Z"/>'
        '<path fill="var(--logo-navy)" d="M3 7 4 8H2Z"/>'
        '<path fill="var(--logo-navy)" d="M5 7 6 8H4Z"/>'
        '</svg></span>'
    )
    has_refinement = bool(
        (vm.get("refinement_summary") or {}).get("tools")
        or telomere_refinement_ran(vm)
        or (vm.get("manual_summary") or {}).get("batches")
    )
    if has_refinement:
        title_prefix_zh = "CGAT 自动化基因组组装与精修报告："
        title_prefix_en = "CGAT Automated Genome Assembly & Refinement Report: "
    else:
        title_prefix_zh = "CGAT 自动化基因组组装报告："
        title_prefix_en = "CGAT Automated Genome Assembly Report: "
    title_zh = f"{title_prefix_zh}{ws_name}"
    title_en = f"{title_prefix_en}{ws_name}"
    title_html = (
        '<span class="cgat-heading-prefix">'
        f'<span class="t-zh">{esc(title_prefix_zh)}</span>'
        f'<span class="t-en">{esc(title_prefix_en)}</span>'
        '</span>'
        f'<span class="cgat-heading-project" title="{esc(ws_name)}">{esc(ws_name)}</span>'
    )
    html = workbench_page(
        title_zh,
        title_en,
        body,
        title_html=title_html,
        brand_html=brand_icon,
        brand_sep=False,
        header_time_html=_format_header_time(gen_at),
        header_time_raw=True,
        badge_html_str=hdr_badge,
        sidebar_items=None,
        page_title_plain=title_zh,
    )
    batches=vm['manual_summary']['batches']
    if batches:
        from refine_report import _with_manual_section
        from render_manual_story import manual_card
        html=_with_manual_section(html,manual_card(batches,html))
    if vm.get('telomere_batch'):
        from telomere_report import overlay
        html = overlay(html, vm['telomere_batch'], vm.get('telomere_summary'))
    return html
