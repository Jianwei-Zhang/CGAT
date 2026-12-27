"""Read-only, offline Final Path story cards. Only consume the public report projection."""
from __future__ import annotations

if __package__:
    from .render_refinement_report import bi, disclosure, esc, fmt_bp, fmt_bp_short, fmt_int, table
else:
    from render_refinement_report import bi, disclosure, esc, fmt_bp, fmt_bp_short, fmt_int, table


def zoom_button(title_zh, title_en):
    return (
        f'<button type="button" class="chart-zoom-btn" data-chart-zoom="1" '
        f'data-zoom-title-zh="{esc(title_zh)}" data-zoom-title-en="{esc(title_en)}" '
        'title="放大查看 / Enlarge view" aria-label="放大查看 / Enlarge view">'
        '<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" '
        'stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
        '<polyline points="15 3 21 3 21 9"/><polyline points="9 21 3 21 3 15"/>'
        '<line x1="21" y1="3" x2="14" y2="10"/><line x1="3" y1="21" x2="10" y2="14"/></svg>'
        f'<span>{bi("放大", "Zoom")}</span></button>'
    )


def section(key, num, zh, en, body, *, sub_zh=None, sub_en=None, title_extra="", right=""):
    sub = f'<span class="story-sub">{bi(sub_zh, sub_en or sub_zh)}</span>' if sub_zh else ""
    extra = f'<div class="panel-head-right">{right}</div>' if right else ""
    return (
        f'<section class="panel path-story" id="{key}">'
        f'<div class="panel-head story-head">'
        f'<h2><small class="story-num">{esc(num)}</small><span>{bi(zh, en)}</span>{sub}{title_extra}</h2>'
        f'{extra}</div>{body}</section>'
    )


INPUT_STYLE = """<style>
.project-dataset-scroll{overflow-x:auto;border:1px solid var(--border-subtle);border-radius:var(--radius);background:var(--surface-panel)}
.project-dataset-table{width:100%;border-collapse:collapse;font-size:.875rem;text-align:left}
.project-dataset-table th,.project-dataset-table td{padding:11px 12px;border-top:0;border-bottom:1px solid var(--border-subtle);vertical-align:middle}
.project-dataset-table thead th{background:var(--surface-subtle);color:var(--text-secondary);font-size:.82rem;font-weight:600;white-space:nowrap;border-bottom:1px solid var(--border-subtle)}
.project-dataset-table tbody th[scope="row"]{background:transparent;color:var(--text-primary);font-weight:500;font-size:.875rem;white-space:normal}
.project-dataset-table tbody>tr:hover>td,.project-dataset-table tbody>tr:hover>th{background:var(--surface-subtle)}
.project-dataset-table tbody>tr:last-child>*{border-bottom:0}
.project-dataset-name{display:inline-flex;align-items:center;gap:.45rem;overflow-wrap:anywhere;font-weight:500;color:var(--text-primary)}
.project-dataset-table .numeric{white-space:nowrap;font-variant-numeric:tabular-nums}
.project-dataset-role{display:inline-block;padding:2px 9px;border:1px solid var(--border-default);border-radius:999px;background:var(--brand-soft);color:var(--brand);font-size:.79rem;font-weight:500;line-height:1.4;white-space:nowrap}
.project-dataset-role[data-dataset-role="reference"]{background:var(--ctg-ref-fill);border-color:var(--ctg-ref-stroke);color:var(--ctg-ref-text)}
.project-dataset-role[data-dataset-role="backbone"]{background:var(--brand-soft);border-color:var(--brand);color:var(--brand);font-weight:600}
.project-dataset-role[data-dataset-role="primary"]{background:var(--ctg-primary-fill);border-color:var(--ctg-primary-stroke);color:var(--ctg-primary-text)}
.project-dataset-role[data-dataset-role="support"]{background:var(--ctg-companion-fill);border-color:var(--ctg-companion-stroke);color:var(--ctg-companion-text)}
.input-aux-bar{display:flex;align-items:center;gap:.45rem .55rem;flex-wrap:wrap;margin-top:.65rem;font-size:.8rem;color:var(--text-secondary)}
.input-qc-tag{display:inline-flex;align-items:center;gap:.36rem;padding:3px 10px;border:1px solid var(--border-subtle);border-radius:999px;background:var(--surface-subtle);color:var(--text-secondary);font-family:var(--font-sans);font-size:var(--text-xs);font-weight:500;line-height:1.35;white-space:nowrap}
.input-qc-tag.is-mode{border-color:var(--brand);background:var(--brand-soft);color:var(--brand);font-weight:600}
.input-qc-tag.is-policy{border-color:var(--tone-info-line);background:var(--tone-info-bg);color:var(--tone-info-ink)}
.input-qc-tag.is-enabled{border-color:var(--tone-ok-line);background:var(--tone-ok-bg);color:var(--tone-ok-ink)}
button.input-qc-tag.is-clickable{cursor:pointer;transition:background .12s,border-color .12s,box-shadow .12s}
button.input-qc-tag.is-clickable:hover{border-color:var(--gen-closed);box-shadow:0 1px 3px rgba(15,23,42,.08);filter:brightness(.98)}
.input-qc-tag .qc-ico{display:inline-flex;align-items:center;opacity:.75}
.input-ann-note{font-size:.79rem;color:var(--text-secondary);line-height:1.5;max-width:44ch}
.input-ann-motif{display:inline-block;padding:1px 7px;border:1px solid var(--border-default);border-radius:4px;background:var(--surface-subtle);font:600 .8rem/1.35 var(--font-mono);color:var(--text-primary);letter-spacing:.03em}
.input-ann-src{display:inline-block;padding:1px 7px;border-radius:999px;border:1px solid var(--border-subtle);background:var(--surface-muted);color:var(--text-secondary);font-size:.74rem;font-weight:500;white-space:nowrap}
.input-ann-src.is-official{border-color:var(--tone-info-line);background:var(--tone-info-bg);color:var(--tone-info-ink)}
</style>"""

ASSIGN_STYLE = """<style>
.story-help-btn{display:inline-grid;place-items:center;width:20px;height:20px;padding:0;margin-left:.08rem;border-radius:50%;border:1px solid var(--border-default);background:var(--surface-subtle);color:var(--text-muted);font:700 11.5px/1 var(--font-mono);cursor:pointer;vertical-align:middle;transition:border-color .12s,background .12s,color .12s}
.story-help-btn:hover{border-color:var(--brand);background:var(--brand-soft);color:var(--brand)}
.assign-rule-grid{display:grid;grid-template-columns:minmax(280px,1.2fr) minmax(240px,1fr);gap:1rem;align-items:stretch;margin-top:.75rem}
.assign-rule-plot{display:flex;flex-direction:column;justify-content:center;padding:.85rem .95rem;border:1px solid var(--border-subtle);border-radius:var(--radius);background:var(--surface-subtle)}
.assign-help-svg{display:block;width:100%;height:auto}
.assign-rule-list{list-style:none;margin:0;padding:0;display:flex;flex-direction:column;justify-content:space-between;gap:.5rem;font-size:.82rem;line-height:1.45;color:var(--text-secondary)}
.assign-rule-list li{display:flex;flex-direction:column;gap:.12rem;padding:.5rem .7rem;border:1px solid var(--border-subtle);border-radius:var(--radius-sm);background:var(--surface-subtle)}
.assign-rule-list strong{color:var(--text-primary);font-size:.82rem;font-weight:600}
#multi-members-only{position:absolute;opacity:0;pointer-events:none}
.assign-filter-lbl{display:inline-flex;align-items:center;gap:.38rem;margin:0 0 .55rem;padding:.24rem .62rem;border:1px solid var(--border-default);border-radius:var(--radius-sm);background:var(--surface-subtle);color:var(--text-secondary);font-size:.8rem;font-weight:500;cursor:pointer;user-select:none}
.assign-filter-lbl::before{content:"";width:12px;height:12px;border:1.5px solid var(--border-strong);border-radius:3px;background:var(--surface-panel)}
#multi-members-only:checked+.assign-filter-lbl{border-color:var(--brand);background:var(--brand-soft);color:var(--brand);font-weight:600}
#multi-members-only:checked+.assign-filter-lbl::before{border-color:var(--brand);background:var(--brand);box-shadow:inset 0 0 0 2px var(--surface-panel)}
#multi-members-only:focus-visible+.assign-filter-lbl{outline:2px solid var(--focus-ring);outline-offset:2px}
#multi-members-only:checked~.chr-members .member:not(.multi),#multi-members-only:checked~.chr-members .member-source:not(.multi),#multi-members-only:checked~.chr-members .member-more,#multi-members-only:checked~.chr-members .assign-unassigned-row{display:none}
.chr-members{max-height:min(500px,60vh);overflow-y:auto;overscroll-behavior:contain}
.chr-members .assign-table thead th{position:sticky;top:0;z-index:3;background:var(--surface-subtle);box-shadow:0 1px 0 var(--border-subtle)}
.assign-table th,.assign-table td{padding:9px 12px}
.assign-chr-name{font:600 .85rem/1.3 var(--font-mono);color:var(--text-primary);white-space:nowrap}
.assign-count-cell{display:inline-flex;align-items:center;gap:.4rem;white-space:nowrap}
.assign-sources{display:flex;flex-direction:column;gap:.32rem}
.member-source{display:flex;align-items:center;gap:.38rem .55rem;flex-wrap:wrap;font-size:.82rem}
.member-ds{display:inline-flex;align-items:center;gap:.34rem;font-weight:600;color:var(--text-secondary);font-size:.8rem;white-space:nowrap}
.member-list{display:flex;flex-wrap:wrap;align-items:center;gap:.28rem .36rem;flex:1;min-width:0}
.chr-members .member{display:inline-flex;align-items:center;gap:.28rem;padding:2px 7px;border:1px solid var(--border-subtle);border-radius:4px;background:var(--surface-subtle);font:500 .79rem/1.3 var(--font-mono);color:var(--text-primary);cursor:default}
.chr-members .member:hover{border-color:var(--border-default);background:var(--surface-panel)}
.chr-members .member.multi{border-color:var(--tone-info-line);background:var(--tone-info-bg);color:var(--tone-info-ink)}
.chr-members .multi small{padding:.02rem .28rem;border-radius:2px;background:var(--surface-panel);color:var(--tone-info-ink);font:600 .7rem/1.2 sans-serif}
.chr-members .member.is-unassigned{border-style:dashed;color:var(--text-secondary);background:transparent}
details.member-more{display:inline-block}
details.member-more>summary{display:inline-flex;align-items:center;padding:2px 8px;border:1px dashed var(--border-default);border-radius:4px;background:var(--surface-panel);color:var(--accent);font-size:.77rem;font-weight:500;cursor:pointer;list-style:none}
details.member-more>summary::-webkit-details-marker{display:none}
details.member-more>summary:hover{border-color:var(--accent);background:var(--brand-soft)}
details.member-more[open]{display:block;flex-basis:100%;margin-top:.2rem}
details.member-more[open]>summary{margin-bottom:.3rem}
.member-more-list{display:flex;flex-wrap:wrap;gap:.28rem .36rem}
tr.assign-unassigned-row>th,tr.assign-unassigned-row>td{background:var(--surface-subtle);border-top:1px dashed var(--border-default)}
.assign-unassigned-badge{display:inline-block;padding:2px 8px;border:1px solid var(--border-default);border-radius:999px;background:var(--surface-panel);color:var(--text-muted);font-size:.78rem;font-weight:500;white-space:nowrap}
.assign-unassigned-note{font-size:.76rem;color:var(--text-muted);margin-left:.25rem}
@media (max-width:680px){.assign-rule-grid{grid-template-columns:1fr}}
</style>"""


def _fmt_catalog_length(value, missing):
    if value is None:
        return missing
    n = int(value)
    if abs(n) >= 1_000_000_000:
        disp = f"{n / 1_000_000_000:,.2f} Gb"
    elif abs(n) >= 1_000_000:
        disp = f"{n / 1_000_000:,.2f} Mb"
    elif abs(n) >= 1_000:
        disp = f"{n / 1_000:,.2f} kb"
    else:
        return esc(f"{n:,} bp")
    raw_bp = f"{n:,} bp"
    return f'<span title="{esc(raw_bp)}">{esc(disp)}</span>'


def _ann_source_badge(source):
    key = str(source or "").strip().lower()
    if key == "official":
        return '<span class="input-ann-src is-official">' + bi("官方库", "Official") + '</span>'
    if key in ("user", "local"):
        return '<span class="input-ann-src">' + bi("用户库", "User library") + '</span>'
    if key:
        return f'<span class="input-ann-src">{esc(source)}</span>'
    return '<span class="muted">—</span>'


def _tel_modal_body(ann):
    items = ann.get("items") or []
    count = ann.get("row_count")
    lead = (
        '<div class="story-verdict" style="margin:0 0 .75rem">'
        + bi(
            "用于在序列末端双向扫描端粒串联重复基序（正链与反向互补链），识别染色体 5′ / 3′ 端粒信号。最小重复次数为 CGAT/GPM 检测阈值。",
            "Scans tandem telomere repeat motifs on both strands (forward and reverse complement) to identify 5′ / 3′ terminal telomere signals. Min repeats is a CGAT/GPM detection threshold.",
        )
        + '</div>'
    )
    if not items:
        cnt_note = (
            bi(f"本次运行配置了 {count:,} 条端粒规则；当前摘要未附带规则明细。", f"{count:,} telomere rule(s) configured; detailed rows were not stored in this summary.")
            if isinstance(count, int) and count > 0
            else bi("已启用端粒规则；当前摘要未附带规则明细。", "Telomere rules configured; detailed rows were not stored in this summary.")
        )
        return lead + f'<p class="muted">{cnt_note}</p>'
    rows_html = []
    for item in items:
        min_rep = item.get("min_repeat")
        rep_txt = f'≥ {min_rep:,}×' if isinstance(min_rep, int) else '—'
        rc_txt = bi("是", "Yes") if item.get("reverse_complement", True) else bi("否", "No")
        note = esc(item["note"]) if item.get("note") else '<span class="muted">—</span>'
        rows_html.append(
            f'<tr><th scope="row"><span class="project-dataset-name">{esc(item.get("id") or "—")}</span></th>'
            f'<td>{_ann_source_badge(item.get("source"))}</td>'
            f'<td><span class="input-ann-motif">{esc(item.get("motif") or "—")}</span></td>'
            f'<td class="numeric">{esc(rep_txt)}</td>'
            f'<td>{rc_txt}</td>'
            f'<td><div class="input-ann-note">{note}</div></td></tr>'
        )
    return (
        lead
        + '<div class="project-dataset-scroll"><table class="project-dataset-table">'
        '<thead><tr>'
        f'<th scope="col">{bi("规则 ID", "Rule ID")}</th>'
        f'<th scope="col">{bi("来源", "Source")}</th>'
        f'<th scope="col">{bi("重复基序", "Motif")}</th>'
        f'<th scope="col">{bi("最小重复", "Min repeats")}</th>'
        f'<th scope="col">{bi("反向互补", "Rev-comp")}</th>'
        f'<th scope="col">{bi("说明与文献出处", "Notes & reference")}</th>'
        '</tr></thead><tbody>' + "".join(rows_html) + '</tbody></table></div>'
    )


def _cen_modal_body(ann):
    items = ann.get("items") or []
    count = ann.get("row_count")
    lead = (
        '<div class="story-verdict" style="margin:0 0 .75rem">'
        + bi(
            "将参考着丝粒重复单体序列比对至染色体，用于标记候选着丝粒区域（仅作候选区域证据，不等同于功能着丝粒实验验证）。",
            "Aligns reference centromeric repeat monomers against chromosomes to mark candidate centromere regions (candidate-region evidence only).",
        )
        + '</div>'
    )
    if not items:
        cnt_note = (
            bi(f"本次运行配置了 {count:,} 条着丝粒参考；当前摘要未附带参考明细。", f"{count:,} centromere reference(s) configured; detailed rows were not stored in this summary.")
            if isinstance(count, int) and count > 0
            else bi("已启用着丝粒参考；当前摘要未附带参考明细。", "Centromere reference configured; detailed rows were not stored in this summary.")
        )
        return lead + f'<p class="muted">{cnt_note}</p>'
    rows_html = []
    for item in items:
        scope = bi("全染色体 (*)", "All (*)") if item.get("chr_name") in (None, "", "*") else f'<code>{esc(item["chr_name"])}</code>'
        mlen = f'{item["length_bp"]:,} bp' if isinstance(item.get("length_bp"), int) else '—'
        thr_bits = []
        if isinstance(item.get("min_len"), int):
            thr_bits.append(f'≥ {item["min_len"]:,} bp')
        if item.get("min_identity"):
            thr_bits.append(f'≥ {item["min_identity"]}%')
        thr_txt = esc(" · ".join(thr_bits)) if thr_bits else '<span class="muted">—</span>'
        note = esc(item["note"]) if item.get("note") else '<span class="muted">—</span>'
        rows_html.append(
            f'<tr><th scope="row"><span class="project-dataset-name">{esc(item.get("id") or "—")}</span></th>'
            f'<td>{_ann_source_badge(item.get("source"))}</td>'
            f'<td>{scope}</td>'
            f'<td class="numeric">{esc(mlen)}</td>'
            f'<td class="numeric">{thr_txt}</td>'
            f'<td><div class="input-ann-note">{note}</div></td></tr>'
        )
    return (
        lead
        + '<div class="project-dataset-scroll"><table class="project-dataset-table">'
        '<thead><tr>'
        f'<th scope="col">{bi("参考 ID", "Reference ID")}</th>'
        f'<th scope="col">{bi("来源", "Source")}</th>'
        f'<th scope="col">{bi("适用范围", "Scope")}</th>'
        f'<th scope="col">{bi("单体长度", "Monomer")}</th>'
        f'<th scope="col">{bi("检出阈值", "Thresholds")}</th>'
        f'<th scope="col">{bi("说明与文献出处", "Notes & reference")}</th>'
        '</tr></thead><tbody>' + "".join(rows_html) + '</tbody></table></div>'
    )


INTERNAL_BACKBONE_DATASETS = frozenset({"cgat_backbone", "__user_backbone__", "Initial_user_backbone"})


def _calc_nx_from_lengths(lengths, fraction):
    vals = sorted((int(v) for v in lengths if isinstance(v, (int, float)) and int(v) > 0), reverse=True)
    if not vals:
        return None
    threshold = sum(vals) * fraction
    acc = 0
    for val in vals:
        acc += val
        if acc >= threshold:
            return val
    return vals[-1]


def _stats_from_records(records):
    if not isinstance(records, list) or not records:
        return {}
    lengths = [
        int(r["length"] if "length" in r else r.get("length_bp"))
        for r in records
        if isinstance(r, dict) and isinstance(r.get("length", r.get("length_bp")), int) and int(r.get("length", r.get("length_bp"))) >= 0
    ]
    if not lengths:
        return {}
    return {
        "sequence_count": len(lengths),
        "length_bp": sum(lengths),
        "n50_bp": _calc_nx_from_lengths(lengths, 0.5),
        "n90_bp": _calc_nx_from_lengths(lengths, 0.9),
    }


def _merge_stat_dict(*dicts):
    out = {}
    for d in dicts:
        if not isinstance(d, dict):
            continue
        for k in ("sequence_count", "chromosome_count", "length_bp", "n50_bp", "n90_bp", "n_bp", "gap_bp", "gap_count", "short_n_bp"):
            val = d.get(k)
            if isinstance(val, int) and val >= 0:
                if k == "chromosome_count":
                    out["sequence_count"] = val
                else:
                    out[k] = val
    return out


def resolve_entry_overview(
    vm=None,
    *,
    inputs=None,
    lgz=None,
    backbone_entry=None,
    backbone_comparison=None,
    entry_overview=None,
):
    """Consume `entry_overview` when provided by backend and gracefully derive identical fields standalone."""
    vm_dict = vm if isinstance(vm, dict) else {}
    eo = entry_overview if isinstance(entry_overview, dict) else (
        vm_dict.get("entry_overview") if isinstance(vm_dict.get("entry_overview"), dict) else {}
    )
    be = backbone_entry if isinstance(backbone_entry, dict) else (
        vm_dict.get("backbone_entry") if isinstance(vm_dict.get("backbone_entry"), dict) else {}
    )
    bc = backbone_comparison if isinstance(backbone_comparison, dict) else (
        vm_dict.get("backbone_comparison") if isinstance(vm_dict.get("backbone_comparison"), dict) else {}
    )
    lgz_obj = lgz if isinstance(lgz, dict) else (
        vm_dict.get("lgz_summary") if isinstance(vm_dict.get("lgz_summary"), dict) else {}
    )
    inp = inputs if isinstance(inputs, dict) else (
        lgz_obj.get("inputs") if isinstance(lgz_obj.get("inputs"), dict) else {}
    )

    raw_mode = str(eo.get("entry_mode") or eo.get("mode_code") or be.get("entry_mode") or "").strip()
    raw_bb_mode = str(eo.get("backbone_mode") or be.get("backbone_mode") or "").strip()
    if raw_mode in ("B", "backbone_lgz"):
        entry_mode = "B"
    elif raw_mode in ("C", "backbone_direct"):
        entry_mode = "C"
    elif raw_mode in ("A", "reference_lgz", "de_novo"):
        entry_mode = "A"
    elif raw_bb_mode == "user_supplied":
        has_donors = bool(
            eo.get("donor_datasets")
            or be.get("donor_datasets")
            or eo.get("repair_execution") == "donor_lgz"
            or be.get("repair_execution") == "donor_lgz"
        )
        entry_mode = "B" if has_donors else "C"
    else:
        entry_mode = "A"

    is_user_backbone = entry_mode in ("B", "C")
    if not is_user_backbone:
        reference_mode = "reference"
    else:
        raw_ref_mode = str(eo.get("reference_mode") or be.get("reference_mode") or bc.get("reference_mode") or "").strip()
        reference_mode = "external" if raw_ref_mode == "external" else "self_backbone"

    working_axis = (eo.get("working_axis") if isinstance(eo.get("working_axis"), dict) else None) or (
        be.get("working_axis") if isinstance(be.get("working_axis"), dict) else {}
    )
    working_dataset = str(working_axis.get("dataset") or "cgat_backbone")
    internal_names = set(INTERNAL_BACKBONE_DATASETS) | {working_dataset}

    records = eo.get("records") if isinstance(eo.get("records"), list) else (
        be.get("records") if isinstance(be.get("records"), list) else []
    )
    target_order = list(
        eo.get("target_order")
        if isinstance(eo.get("target_order"), list) and eo.get("target_order")
        else (
            be.get("target_order")
            if isinstance(be.get("target_order"), list) and be.get("target_order")
            else [r["id"] for r in records if isinstance(r, dict) and r.get("id")]
        )
    )
    if is_user_backbone and not target_order:
        target_order = [
            c["chromosome"]
            for c in (lgz_obj.get("chromosomes") or [])
            if isinstance(c, dict) and c.get("chromosome")
        ] or [
            r["chr"]
            for r in (lgz_obj.get("q0_scene") or [])
            if isinstance(r, dict) and r.get("chr")
        ]

    eo_roles = eo.get("input_roles") if isinstance(eo.get("input_roles"), dict) else {}
    eo_bb = eo_roles.get("backbone") or eo_roles.get("user_backbone") or (
        eo.get("backbone") if isinstance(eo.get("backbone"), dict) else {}
    )
    if not isinstance(eo_bb, dict):
        eo_bb = {}
    ref_list = inp.get("reference") if isinstance(inp.get("reference"), list) else []
    ref0 = ref_list[0] if ref_list and isinstance(ref_list[0], dict) else {}
    asm_list = inp.get("assemblies") if isinstance(inp.get("assemblies"), list) else []
    internal_asm = next(
        (a for a in asm_list if isinstance(a, dict) and a.get("name") in internal_names),
        {},
    )
    bb_name = (
        eo_bb.get("name")
        or eo_bb.get("label")
        or working_axis.get("label")
        or be.get("label")
        or (ref0.get("name") if ref0.get("name") and ref0.get("name") not in ("__user_backbone__", "cgat_backbone") else None)
        or "Initial_user_backbone"
    )
    sv_q0 = (lgz_obj.get("sequence_versions") or {}).get("q0") or {}
    bb_stats = _merge_stat_dict(
        _stats_from_records(records),
        sv_q0 if is_user_backbone else {},
        internal_asm.get("stats"),
        ref0.get("stats"),
        eo_bb,
        eo_bb.get("stats"),
    )
    if is_user_backbone and target_order:
        bb_stats["sequence_count"] = len(target_order)

    explicit_donors = list(
        eo.get("donor_datasets")
        if isinstance(eo.get("donor_datasets"), list)
        else (be.get("donor_datasets") if isinstance(be.get("donor_datasets"), list) else [])
    )
    asm_by_name = {
        a["name"]: a
        for a in asm_list
        if isinstance(a, dict) and isinstance(a.get("name"), str) and a["name"]
    }
    donors = []
    if entry_mode == "B":
        eo_donors = eo_roles.get("donors") or eo_roles.get("donor_assemblies")
        seen_donors = set()
        if isinstance(eo_donors, list) and eo_donors:
            for item in eo_donors:
                if isinstance(item, str):
                    dname, ddict = item, {}
                elif isinstance(item, dict):
                    dname, ddict = item.get("name") or item.get("dataset") or "", item
                else:
                    continue
                if not dname or dname in internal_names or dname in seen_donors:
                    continue
                seen_donors.add(dname)
                donors.append({
                    "name": dname,
                    "stats": _merge_stat_dict((asm_by_name.get(dname) or {}).get("stats"), ddict, ddict.get("stats")),
                })
        for dname in explicit_donors:
            if not isinstance(dname, str) or not dname or dname in internal_names or dname in seen_donors:
                continue
            seen_donors.add(dname)
            donors.append({
                "name": dname,
                "stats": _merge_stat_dict((asm_by_name.get(dname) or {}).get("stats")),
            })
        for a in asm_list:
            if not isinstance(a, dict):
                continue
            dname = a.get("name")
            if not dname or dname in internal_names or dname in seen_donors:
                continue
            if str(a.get("role") or "") == "backbone":
                continue
            seen_donors.add(dname)
            donors.append({
                "name": dname,
                "stats": _merge_stat_dict(a.get("stats")),
            })

    be_cmp = be.get("comparison") if isinstance(be.get("comparison"), dict) else {}
    eo_cmp = eo.get("comparison") if isinstance(eo.get("comparison"), dict) else {}
    eo_ext = (
        eo_roles.get("external_comparison")
        or eo_roles.get("external_reference")
        or (eo.get("external_comparison") if isinstance(eo.get("external_comparison"), dict) else None)
    )
    if not isinstance(eo_ext, dict):
        eo_ext = {}

    external_comparison = None
    if is_user_backbone and reference_mode == "external":
        ext_name = (
            eo_ext.get("name")
            or eo_ext.get("label")
            or eo.get("comparison_label")
            or eo_cmp.get("label")
            or be_cmp.get("label")
            or "external"
        )
        ext_stats = _merge_stat_dict(
            _stats_from_records(bc.get("target_records") or []),
            eo_cmp.get("stats"),
            eo_ext,
            eo_ext.get("stats"),
        )
        external_comparison = {"name": ext_name, "label": ext_name, "stats": ext_stats}

    comparison_label = (
        external_comparison["label"]
        if external_comparison
        else (
            eo.get("comparison_label")
            or eo_cmp.get("label")
            or be_cmp.get("label")
            or ("Initial user backbone" if is_user_backbone else "")
        )
    )

    raw_gp = eo.get("gap_policy") if eo.get("gap_policy") is not None else be.get("gap_policy")
    min_gap_bp = 100
    if isinstance(raw_gp, dict):
        if isinstance(raw_gp.get("min_gap_bp"), int) and raw_gp["min_gap_bp"] > 0:
            min_gap_bp = raw_gp["min_gap_bp"]
        gp_code = str(raw_gp.get("id") or raw_gp.get("policy") or "user_backbone_structural_n100_v1")
    else:
        gp_code = str(raw_gp or ("user_backbone_structural_n100_v1" if is_user_backbone else ""))

    return {
        "entry_mode": entry_mode,
        "backbone_mode": "user_supplied" if is_user_backbone else "de_novo",
        "is_user_backbone": is_user_backbone,
        "reference_mode": reference_mode,
        "working_dataset": working_dataset,
        "internal_names": internal_names,
        "target_order": target_order,
        "records": records,
        "comparison_label": comparison_label,
        "gap_policy": {
            "code": gp_code,
            "min_gap_bp": min_gap_bp,
            "zh": f"缺口策略：≥{min_gap_bp} bp N 计结构缺口 · < {min_gap_bp} bp 短 N 保留原掩码",
            "en": f"Gap policy: ≥{min_gap_bp} bp structural N · < {min_gap_bp} bp short-N masks preserved",
        },
        "input_roles": {
            "backbone": {"name": bb_name, "stats": bb_stats},
            "donors": donors,
            "external_comparison": external_comparison,
        },
        "stages": eo.get("stages") or eo.get("pipeline_stages") or eo.get("topology") or [],
    }


def input_card(inputs, *, backbone_entry=None, entry_overview=None, backbone_comparison=None):
    missing = '<span class="muted">' + bi("未记录", "Not recorded") + '</span>'

    def measure_int(st, key):
        return esc(fmt_int(st[key])) if isinstance(st, dict) and st.get(key) is not None else missing

    eo = resolve_entry_overview(
        inputs=inputs,
        backbone_entry=backbone_entry,
        backbone_comparison=backbone_comparison,
        entry_overview=entry_overview,
    )
    rows = []
    mode_aux = []
    if eo["is_user_backbone"]:
        bb = eo["input_roles"]["backbone"]
        bb_st = bb["stats"]
        bb_name_html = (
            '<span class="project-dataset-name">'
            '<i class="swatch" style="width:8px;height:8px;background:var(--brand)"></i>'
            f'{esc(bb["name"])}</span>'
        )
        rows.append((
            "backbone",
            bi("自备骨架", "User Backbone"),
            bb_name_html,
            measure_int(bb_st, "sequence_count"),
            _fmt_catalog_length(bb_st.get("length_bp"), missing),
            _fmt_catalog_length(bb_st.get("n50_bp"), missing),
            _fmt_catalog_length(bb_st.get("n90_bp"), missing),
        ))
        for index, donor in enumerate(eo["input_roles"]["donors"]):
            dst = donor.get("stats") or {}
            name_html = (
                '<span class="project-dataset-name">'
                f'<i class="swatch" style="width:8px;height:8px;background:var(--ds-{index % 6})"></i>'
                f'{esc(donor["name"])}</span>'
            )
            rows.append((
                "support",
                bi("供体组装", "Donor Assembly"),
                name_html,
                measure_int(dst, "sequence_count"),
                _fmt_catalog_length(dst.get("length_bp"), missing),
                _fmt_catalog_length(dst.get("n50_bp"), missing),
                _fmt_catalog_length(dst.get("n90_bp"), missing),
            ))
        ext = eo["input_roles"]["external_comparison"]
        if ext is not None:
            est = ext.get("stats") or {}
            rows.append((
                "reference",
                bi("外部比较参考", "External Reference"),
                f'<span class="project-dataset-name">{esc(ext["name"])}</span>',
                measure_int(est, "sequence_count"),
                _fmt_catalog_length(est.get("length_bp"), missing),
                _fmt_catalog_length(est.get("n50_bp"), missing),
                _fmt_catalog_length(est.get("n90_bp"), missing),
            ))
        if eo["entry_mode"] == "B":
            mode_aux.append(
                '<span class="input-qc-tag is-mode" data-input-entry-mode="B">'
                + bi("Mode B · 自备骨架 + 供体 LGZ", "Mode B · User Backbone + Donor LGZ")
                + "</span>"
            )
        else:
            mode_aux.append(
                '<span class="input-qc-tag is-mode" data-input-entry-mode="C">'
                + bi("Mode C · 自备骨架直通精修（跳过 LGZ）", "Mode C · Direct Backbone Read Refinement (No LGZ)")
                + "</span>"
            )
            mode_aux.append(
                '<span class="input-qc-tag" data-input-donor-note="none">'
                + bi("无外部组装供体（Mode C 纯读长精修）", "No donor assemblies (Mode C read-only refinement)")
                + "</span>"
            )
        gp = eo["gap_policy"]
        mode_aux.append(
            f'<span class="input-qc-tag is-policy" data-gap-policy="{esc(gp["code"])}">'
            + bi(gp["zh"], gp["en"])
            + "</span>"
        )
    else:
        for ref in inputs["reference"]:
            st = ref["stats"]
            rows.append((
                'reference',
                bi("参考", "Reference"),
                f'<span class="project-dataset-name">{esc(ref["name"])}</span>',
                measure_int(st, "sequence_count"),
                _fmt_catalog_length(st.get("length_bp"), missing),
                _fmt_catalog_length(st.get("n50_bp"), missing),
                _fmt_catalog_length(st.get("n90_bp"), missing),
            ))
        for index, assembly in enumerate(inputs["assemblies"]):
            st = assembly["stats"]
            raw_role = str(assembly.get("role") or "assembly_candidate")
            if raw_role in ("support", "companion") or (raw_role == "assembly_candidate" and index > 0):
                role_attr, role_lbl = "support", bi("辅助组装", "Auxiliary")
            else:
                role_attr, role_lbl = "primary", bi("主组装", "Primary")
            name_html = (
                f'<span class="project-dataset-name">'
                f'<i class="swatch" style="width:8px;height:8px;background:var(--ds-{index % 6})"></i>'
                f'{esc(assembly["name"])}</span>'
            )
            rows.append((
                role_attr,
                role_lbl,
                name_html,
                measure_int(st, "sequence_count"),
                _fmt_catalog_length(st.get("length_bp"), missing),
                _fmt_catalog_length(st.get("n50_bp"), missing),
                _fmt_catalog_length(st.get("n90_bp"), missing),
            ))

    headers = [
        f'<th scope="col">{bi("数据类型", "Data type")}</th>',
        f'<th scope="col">{bi("名称", "Name")}</th>',
        f'<th scope="col">{bi("序列数", "Sequences")}</th>',
        f'<th scope="col">{bi("总长度", "Total length")}</th>',
        '<th scope="col">N50</th>',
        '<th scope="col">N90</th>',
    ]
    thead = "<thead><tr>" + "".join(headers) + "</tr></thead>"
    if rows:
        body_rows = [
            f'<tr><td><span class="project-dataset-role" data-dataset-role="{esc(role_attr)}">{role_lbl}</span></td>'
            f'<th scope="row">{name_html}</th>'
            f'<td class="numeric">{seq_n}</td>'
            f'<td class="numeric">{tot_len}</td>'
            f'<td class="numeric">{n50}</td>'
            f'<td class="numeric">{n90}</td></tr>'
            for role_attr, role_lbl, name_html, seq_n, tot_len, n50, n90 in rows
        ]
        tbody = "<tbody>" + "".join(body_rows) + "</tbody>"
    else:
        tbody = f'<tbody><tr><td colspan="6" class="muted">{missing}</td></tr></tbody>'
    grid = (
        '<div class="project-dataset-scroll" tabindex="0" role="region" aria-label="Datasets">'
        f'<table class="project-dataset-table">{thead}{tbody}</table></div>'
    )

    info_svg = (
        '<span class="qc-ico" aria-hidden="true">'
        '<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" '
        'stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="10"/>'
        '<path d="M12 16v-4"/><path d="M12 8h.01"/></svg></span>'
    )
    aux = [
        *mode_aux,
        *[
            f'<span class="input-qc-tag">{esc({"hifi": "HiFi", "ont": "ONT", "reads": "Reads"}[r["technology"]])}: <b class="num">{r["file_count"]}</b> '
            + bi("个文件", "files") + '</span>'
            for r in inputs.get("typed_reads", [])
        ],
    ]
    templates = []
    annotations = inputs.get("annotations") or {}
    for key, zh, en, builder in (
        ("telomere_rules", "端粒规则", "Telomere rules", _tel_modal_body),
        ("centromere_reference", "着丝粒参考", "Centromere reference", _cen_modal_body),
    ):
        ann = annotations.get(key) or {}
        if ann.get("configured") is True:
            tid = f"input-ann-{key}"
            rc = ann.get("row_count")
            cnt_zh = f" · {rc} 条" if isinstance(rc, int) and rc > 0 else " · 已配置"
            cnt_en = f" · {rc}" if isinstance(rc, int) and rc > 0 else " · configured"
            title_zh = f"{zh}（{rc} 条）" if isinstance(rc, int) and rc > 0 else zh
            title_en = f"{en} ({rc})" if isinstance(rc, int) and rc > 0 else en
            aux.append(
                f'<button type="button" class="input-qc-tag is-enabled is-clickable" data-story-open="{tid}">'
                f'{bi(zh + cnt_zh, en + cnt_en)}{info_svg}</button>'
            )
            templates.append(
                f'<template id="{tid}" data-title="{esc(title_zh)}" '
                f'data-title-zh="{esc(title_zh)}" data-title-en="{esc(title_en)}">'
                f'{builder(ann)}</template>'
            )
    aux_html = ('<div class="input-aux-bar">' + "".join(aux) + '</div>') if aux else ""
    count_right = bi(f"{len(rows)} 个数据集", f"{len(rows)} datasets") if rows else ""
    return section("inputs", "01", "输入数据", "Input Data", INPUT_STYLE + grid + aux_html + "".join(templates), right=count_right)


def _mode_b_donor_mapping_card(assignment, eo, *, ref_tracks=None, assemblies=None, funnel=None):
    threshold = assignment.get("min_coverage_percent")
    cut = (
        bi("本次阈值未记录", "Run threshold not recorded")
        if threshold is None
        else bi(f"覆盖率阈值 ≥ {threshold:g}%", f"Coverage ≥ {threshold:g}%")
    )
    donors = eo["input_roles"]["donors"]
    internal = eo["internal_names"]
    lead = (
        '<div class="callout tone-info" style="margin:0 0 .75rem">'
        + bi(
            "固定自备骨架染色体坐标轴（不执行从头染色体聚类或重排），仅将显式提供的供体组装（--ds）序列按比对覆盖率映射至对应骨架染色体，作为后续 LGZ 局部与结构修补（Q0 → Q3）的候选供体池。",
            "Preserves the fixed user-supplied backbone chromosome axis (no de novo chromosome clustering or reordering) and maps explicit donor assembly (--ds) contigs onto target backbone chromosomes by alignment coverage as candidate donors for LGZ repair (Q0 → Q3).",
        )
        + "</div>"
    )
    groups = assignment.get("groups")
    if groups is None:
        donor_note = (
            bi(f"显式供体数据集：{len(donors)} 个", f"{len(donors)} explicit donor dataset(s)")
            if donors
            else cut
        )
        return section(
            "chr-groups",
            "02",
            "供体序列分组映射",
            "Donor Chromosome Mapping",
            ASSIGN_STYLE
            + lead
            + '<p class="muted">'
            + bi("未记录完整的供体分组成员明细表。", "Complete donor mapping membership table unavailable.")
            + "</p>",
            sub_zh="显式供体 → 固定骨架轴",
            sub_en="Explicit donors → Fixed backbone",
            right=donor_note,
        )

    donor_names = [d["name"] for d in donors]
    for a in assemblies or ():
        if isinstance(a, dict) and a.get("name") and a["name"] not in internal and a["name"] not in donor_names:
            donor_names.append(a["name"])
    for g in groups:
        for s in g.get("sources", ()):
            ds = s.get("dataset")
            if ds and ds not in internal and ds not in donor_names:
                donor_names.append(ds)
    ds_colors = {name: i % 6 for i, name in enumerate(donor_names)}

    ref_map = ref_tracks if isinstance(ref_tracks, dict) else {}
    rec_len_map = {
        r["id"]: int(r["length"])
        for r in (eo.get("records") or ())
        if isinstance(r, dict) and r.get("id") and isinstance(r.get("length"), int)
    }

    def _member_chip(ds, member):
        multi = bool(member.get("multi"))
        tip_parts = [f'{ds} / {member["name"]}']
        if isinstance(member.get("length_bp"), int):
            tip_parts.append(f'{fmt_bp_short(member["length_bp"])} ({member["length_bp"]:,} bp)')
        if member.get("orientation") in ("+", "-"):
            tip_parts.append(f'({member["orientation"]})')
        if isinstance(member.get("coverage_percent"), (int, float)):
            tip_parts.append(f'{member["coverage_percent"]:g}%')
        if multi:
            tip_parts.append("multi-group")
        tip = " · ".join(tip_parts)
        label = esc(member["name"])
        if multi:
            label += " <small>" + bi("多组", "multi-group") + "</small>"
        cls = "member multi" if multi else "member"
        return f'<span class="{cls}" title="{esc(tip)}">{label}</span>'

    group_by_chr = {g["chr"]: g for g in groups if isinstance(g, dict) and g.get("chr")}
    ordered_chrs = list(dict.fromkeys([*(eo.get("target_order") or []), *group_by_chr.keys()]))
    table_rows = []
    has_multi = False
    mapped_instances = 0
    unique_donor_ctgs = set()
    for cname in ordered_chrs:
        group = group_by_chr.get(cname) or {"chr": cname, "sources": []}
        donor_sources = [s for s in group.get("sources", ()) if s.get("dataset") not in internal]
        sources_html = []
        group_multi = 0
        donor_member_count = 0
        for source in donor_sources:
            ds = source["dataset"]
            m_list = source["members"]
            donor_member_count += len(m_list)
            mapped_instances += len(m_list)
            for m in m_list:
                if m.get("name"):
                    unique_donor_ctgs.add((ds, m["name"]))
            source_multi = any(m.get("multi") for m in m_list)
            group_multi += sum(1 for m in m_list if m.get("multi"))
            has_multi |= source_multi
            if len(m_list) > 8:
                multi_first = [m for m in m_list if m.get("multi")]
                non_multi = [m for m in m_list if not m.get("multi")]
                vis_budget = max(6, len(multi_first))
                visible = multi_first + non_multi[: max(0, vis_budget - len(multi_first))]
                hidden = non_multi[max(0, vis_budget - len(multi_first)) :]
            else:
                visible, hidden = m_list, []
            chips = "".join(_member_chip(ds, m) for m in visible)
            if hidden:
                more_lbl = bi(f"+ 其余 {len(hidden)} 条", f"+ {len(hidden)} more")
                chips += (
                    f'<details class="member-more"><summary>{more_lbl}</summary>'
                    f'<div class="member-more-list">' + "".join(_member_chip(ds, m) for m in hidden) + "</div></details>"
                )
            swatch = f'<i class="swatch" style="width:7px;height:7px;background:var(--ds-{ds_colors.get(ds, 0)})"></i>'
            src_cls = "member-source multi" if source_multi else "member-source"
            sources_html.append(
                f'<div class="{src_cls}">'
                f'<span class="member-ds">{swatch}{esc(ds)}</span>'
                f'<div class="member-list">{chips}</div></div>'
            )
        ref_info = ref_map.get(cname)
        chr_len_val = (
            ref_info.get("length_bp")
            if isinstance(ref_info, dict) and ref_info.get("length_bp") is not None
            else rec_len_map.get(cname)
        )
        chr_len = _fmt_catalog_length(chr_len_val, '<span class="muted">—</span>')
        multi_lbl = bi(f"多组 {group_multi}", f"{group_multi} multi") if group_multi else ""
        multi_tag = f'<span class="badge tone-info">{multi_lbl}</span>' if group_multi else ""
        members_cell = (
            f'<div class="assign-sources">{"".join(sources_html)}</div>'
            if sources_html
            else '<span class="muted">' + bi("无映射供体序列", "No mapped donor contigs") + "</span>"
        )
        table_rows.append(
            f'<tr><th scope="row"><span class="assign-chr-name">{esc(cname)}</span></th>'
            f'<td class="numeric">{chr_len}</td>'
            f'<td class="numeric"><span class="assign-count-cell">{donor_member_count:,}{multi_tag}</span></td>'
            f'<td>{members_cell}</td></tr>'
        )

    unassigned_obj = assignment.get("unassigned") if isinstance(assignment.get("unassigned"), dict) else None
    raw_un_items = [
        it for it in ((unassigned_obj or {}).get("items") or ())
        if isinstance(it, dict) and it.get("dataset") not in internal
    ]
    unassigned_count = (
        len(raw_un_items)
        if (unassigned_obj and isinstance(unassigned_obj.get("items"), list) and not unassigned_obj.get("truncated"))
        else (
            unassigned_obj.get("count")
            if unassigned_obj and isinstance(unassigned_obj.get("count"), int)
            else (funnel.get("unassigned_contigs") if isinstance(funnel, dict) and isinstance(funnel.get("unassigned_contigs"), int) else 0)
        )
    )
    if unassigned_count > 0:
        if raw_un_items:
            by_ds = {}
            for item in raw_un_items:
                by_ds.setdefault(item["dataset"], []).append(item)
            un_sources = []
            for ds, items in by_ds.items():
                swatch = f'<i class="swatch" style="width:7px;height:7px;background:var(--ds-{ds_colors.get(ds, 0)})"></i>'
                chips = []
                for it in items[:8]:
                    tip_bits = [f'{ds} / {it["name"]}']
                    if isinstance(it.get("length_bp"), int):
                        tip_bits.append(f'{fmt_bp_short(it["length_bp"])} ({it["length_bp"]:,} bp)')
                    tip_bits.append("below alignment/coverage threshold")
                    chips.append(f'<span class="member is-unassigned" title="{esc(" · ".join(tip_bits))}">{esc(it["name"])}</span>')
                if len(items) > 8:
                    extra_chips = "".join(f'<span class="member is-unassigned">{esc(it["name"])}</span>' for it in items[8:])
                    more_un_lbl = bi(f"+ 其余 {len(items) - 8} 条", f"+ {len(items) - 8} more")
                    chips.append(
                        f'<details class="member-more"><summary>{more_un_lbl}</summary>'
                        f'<div class="member-more-list">{extra_chips}</div></details>'
                    )
                below_lbl = bi("未达覆盖率阈值", "Below threshold")
                un_sources.append(
                    f'<div class="member-source"><span class="member-ds">{swatch}{esc(ds)}</span>'
                    f'<div class="member-list">{"".join(chips)}'
                    f'<span class="assign-unassigned-note">{below_lbl}</span></div></div>'
                )
            un_cell = f'<div class="assign-sources">{"".join(un_sources)}</div>'
        else:
            un_cell = '<span class="muted">' + bi("供体序列未通过比对过滤或覆盖率阈值", "Donor contigs did not pass alignment filter or coverage threshold") + "</span>"
        table_rows.append(
            '<tr class="assign-unassigned-row">'
            f'<th scope="row"><span class="assign-unassigned-badge">{bi("未分配供体", "Unassigned donors")}</span></th>'
            '<td class="numeric"><span class="muted">—</span></td>'
            f'<td class="numeric">{unassigned_count:,}</td>'
            f"<td>{un_cell}</td></tr>"
        )

    thead = (
        "<thead><tr>"
        f'<th scope="col">{bi("骨架染色体", "Backbone Chr")}</th>'
        f'<th scope="col">{bi("骨架长度", "Backbone length")}</th>'
        f'<th scope="col">{bi("供体成员数", "Donor contigs")}</th>'
        f'<th scope="col">{bi("映射供体序列（按数据集）", "Mapped donor contigs (by dataset)")}</th>'
        "</tr></thead>"
    )
    empty_row = f'<tr><td colspan="4" class="muted">{bi("无已记录的骨架染色体组", "No recorded backbone chromosome groups")}</td></tr>'
    table_html = (
        '<div class="project-dataset-scroll chr-members" tabindex="0" role="region" aria-label="Donor chromosome mapping">'
        f'<table class="project-dataset-table assign-table">{thead}<tbody>{"".join(table_rows) or empty_row}</tbody></table></div>'
    )
    toggle = (
        '<input id="multi-members-only" type="checkbox">'
        '<label class="assign-filter-lbl" for="multi-members-only">'
        + bi("只看跨组供体成员", "Only multi-group donor contigs")
        + "</label>"
    ) if has_multi else ""

    right_bits = [bi(f"{len(ordered_chrs)} 条骨架染色体", f"{len(ordered_chrs)} backbone chrs")]
    if donors:
        right_bits.append(bi(f"{len(donors)} 个供体集", f"{len(donors)} donor set(s)"))
    if unique_donor_ctgs:
        right_bits.append(bi(f"{len(unique_donor_ctgs):,} 条映射供体", f"{len(unique_donor_ctgs):,} mapped donors"))
    elif mapped_instances == 0:
        right_bits.append(bi("0 条映射供体", "0 mapped donors"))
    if unassigned_count > 0:
        right_bits.append(bi(f"{unassigned_count:,} 未分配", f"{unassigned_count:,} unassigned"))
    right_bits.append(cut)
    return section(
        "chr-groups",
        "02",
        "供体序列分组映射",
        "Donor Chromosome Mapping",
        ASSIGN_STYLE + lead + toggle + table_html,
        sub_zh="显式供体 → 固定骨架轴",
        sub_en="Explicit donors → Fixed backbone",
        right=" · ".join(right_bits),
    )


def assignment_card(assignment, *, ref_tracks=None, assemblies=None, funnel=None, backbone_entry=None, entry_overview=None):
    eo = resolve_entry_overview(
        inputs={"assemblies": assemblies or [], "reference": []},
        backbone_entry=backbone_entry,
        entry_overview=entry_overview,
    )
    if eo["entry_mode"] == "B":
        return _mode_b_donor_mapping_card(
            assignment,
            eo,
            ref_tracks=ref_tracks,
            assemblies=assemblies,
            funnel=funnel,
        )
    threshold = assignment.get("min_coverage_percent")
    cut = (bi("本次阈值未记录", "Run threshold not recorded") if threshold is None else
           bi(f"覆盖率阈值 ≥ {threshold:g}%", f"Coverage ≥ {threshold:g}%"))
    # A teaching schematic, not a measured alignment. No example bp or inferred run threshold.
    drawing = (
        '<svg class="assign-help-svg" viewBox="0 0 340 108" role="img" aria-label="Union coverage schematic / 并集覆盖示意">'
        '<text x="148" y="13" text-anchor="middle" font-size="10" font-weight="600" fill="var(--ds-1)">Union</text>'
        '<text x="249" y="13" text-anchor="middle" font-size="10" font-weight="600" fill="var(--ds-1)">Union</text>'
        '<path d="M90 22V17H206V22 M222 22V17H276V22" stroke="var(--ds-1)" stroke-width="1.5" fill="none"/>'
        '<text x="4" y="37" font-size="11.5" font-weight="600" fill="var(--text-primary)">contig</text>'
        '<rect x="58" y="27" width="272" height="12" rx="3" fill="var(--surface-panel)" stroke="var(--border-default)"/>'
        '<rect x="90" y="27" width="116" height="12" rx="2" fill="var(--ds-1)"/>'
        '<rect x="222" y="27" width="54" height="12" rx="2" fill="var(--ds-1)"/>'
        '<path d="M90 39L108 79H176L154 39Z M136 39L162 79H214L206 39Z M222 39L242 79H298L276 39Z" fill="var(--ds-1)" opacity=".24"/>'
        '<path d="M136 39L154 39L164 59L148 59Z" fill="var(--ds-1)" opacity=".22"/>'
        '<text x="4" y="90" font-size="11.5" font-weight="600" fill="var(--text-secondary)">ref_chr</text>'
        '<rect x="58" y="79" width="272" height="12" rx="3" fill="var(--ctg-ref-fill)" stroke="var(--ctg-ref-stroke)"/>'
        '<text x="194" y="104" text-anchor="middle" font-size="9.5" fill="var(--text-muted)">Σ Union / contig length</text>'
        '</svg>'
    )
    rule_btn = (
        '<button type="button" class="story-help-btn" data-story-open="assign-rule-modal" '
        'title="分配依据 / Assignment rule" aria-label="分配依据 / Assignment rule">?</button>'
    )
    rule_modal = (
        '<template id="assign-rule-modal" data-title="分配依据" data-title-zh="分配依据" data-title-en="Assignment Rule">'
        f'<div class="story-verdict" style="margin:0">{cut}</div>'
        '<div class="assign-rule-grid">'
        '<div class="assign-rule-plot">' + drawing + '</div>'
        '<ul class="assign-rule-list">'
        '<li><strong>' + bi("覆盖率", "Coverage") + '</strong><span>'
        + bi("合格比对区间并集长度 ÷ contig 总长（重叠只计一次）。", "Union of qualifying aligned spans ÷ contig length (overlaps counted once).")
        + '</span></li>'
        '<li><strong>' + bi("入组判定", "Grouping") + '</strong><span>'
        + bi("达到阈值即归入该染色体；可同时入多组（标为「多组」）。", "Assigned when meeting the threshold; may belong to multiple groups.")
        + '</span></li>'
        '<li><strong>' + bi("未分配", "Unassigned") + '</strong><span>'
        + bi("仅表示未达过滤或阈值，不等同于污染序列。", "Below alignment filter or threshold; does not imply contamination.")
        + '</span></li>'
        '</ul></div></template>'
    )
    groups = assignment.get("groups")
    if groups is None:
        return section("chr-groups", "02", "染色体分组", "Chromosome Grouping",
                       ASSIGN_STYLE + '<p class="muted">' + bi("未记录完整的分组成员表", "Complete membership table unavailable") + "</p>" + rule_modal,
                       title_extra=rule_btn, right=cut)

    ds_colors = {
        name: i % 6
        for i, name in enumerate(dict.fromkeys([
            *(a["name"] for a in (assemblies or []) if isinstance(a, dict) and a.get("name")),
            *(s["dataset"] for g in groups for s in g.get("sources", []) if s.get("dataset")),
        ]))
    }
    ref_map = ref_tracks if isinstance(ref_tracks, dict) else {}
    unassigned_obj = assignment.get("unassigned") if isinstance(assignment.get("unassigned"), dict) else None
    unassigned_count = (
        unassigned_obj.get("count")
        if unassigned_obj and isinstance(unassigned_obj.get("count"), int)
        else (funnel.get("unassigned_contigs") if isinstance(funnel, dict) and isinstance(funnel.get("unassigned_contigs"), int) else 0)
    )
    assigned_unique = funnel.get("assigned_unique_contigs") if isinstance(funnel, dict) and isinstance(funnel.get("assigned_unique_contigs"), int) else None

    def _member_chip(ds, member):
        multi = bool(member.get("multi"))
        tip_parts = [f'{ds} / {member["name"]}']
        if isinstance(member.get("length_bp"), int):
            tip_parts.append(f'{fmt_bp_short(member["length_bp"])} ({member["length_bp"]:,} bp)')
        if member.get("orientation") in ("+", "-"):
            tip_parts.append(f'({member["orientation"]})')
        if isinstance(member.get("coverage_percent"), (int, float)):
            tip_parts.append(f'{member["coverage_percent"]:g}%')
        if multi:
            tip_parts.append('multi-group')
        tip = " · ".join(tip_parts)
        label = esc(member["name"])
        if multi:
            label += " <small>" + bi("多组", "multi-group") + "</small>"
        cls = "member multi" if multi else "member"
        return f'<span class="{cls}" title="{esc(tip)}">{label}</span>'

    table_rows = []
    has_multi = False
    for group in groups:
        sources_html = []
        group_multi = 0
        for source in group["sources"]:
            ds = source["dataset"]
            m_list = source["members"]
            source_multi = any(m.get("multi") for m in m_list)
            group_multi += sum(1 for m in m_list if m.get("multi"))
            has_multi |= source_multi
            # Keep all multi-group members visible up front so CSS-only filtering works without opening foldouts.
            if len(m_list) > 8:
                multi_first = [m for m in m_list if m.get("multi")]
                non_multi = [m for m in m_list if not m.get("multi")]
                vis_budget = max(6, len(multi_first))
                visible = multi_first + non_multi[:max(0, vis_budget - len(multi_first))]
                hidden = non_multi[max(0, vis_budget - len(multi_first)):]
            else:
                visible, hidden = m_list, []
            chips = "".join(_member_chip(ds, m) for m in visible)
            if hidden:
                more_lbl = bi(f"+ 其余 {len(hidden)} 条", f"+ {len(hidden)} more")
                chips += (
                    f'<details class="member-more"><summary>{more_lbl}</summary>'
                    f'<div class="member-more-list">' + "".join(_member_chip(ds, m) for m in hidden) + '</div></details>'
                )
            swatch = f'<i class="swatch" style="width:7px;height:7px;background:var(--ds-{ds_colors.get(ds, 0)})"></i>'
            src_cls = "member-source multi" if source_multi else "member-source"
            sources_html.append(
                f'<div class="{src_cls}">'
                f'<span class="member-ds">{swatch}{esc(ds)}</span>'
                f'<div class="member-list">{chips}</div></div>'
            )
        ref_info = ref_map.get(group["chr"])
        ref_len = _fmt_catalog_length(ref_info.get("length_bp") if isinstance(ref_info, dict) else None, '<span class="muted">—</span>')
        count = group["member_count"]
        multi_lbl = bi(f"多组 {group_multi}", f"{group_multi} multi") if group_multi else ""
        multi_tag = f'<span class="badge tone-info">{multi_lbl}</span>' if group_multi else ""
        members_cell = f'<div class="assign-sources">{"".join(sources_html)}</div>' if sources_html else '<span class="muted">' + bi("无成员", "No members") + '</span>'
        table_rows.append(
            f'<tr><th scope="row"><span class="assign-chr-name">{esc(group["chr"])}</span></th>'
            f'<td class="numeric">{ref_len}</td>'
            f'<td class="numeric"><span class="assign-count-cell">{count:,}{multi_tag}</span></td>'
            f'<td>{members_cell}</td></tr>'
        )

    if unassigned_count > 0:
        un_items = (unassigned_obj or {}).get("items") or []
        if un_items:
            by_ds = {}
            for item in un_items:
                by_ds.setdefault(item["dataset"], []).append(item)
            un_sources = []
            for ds, items in by_ds.items():
                swatch = f'<i class="swatch" style="width:7px;height:7px;background:var(--ds-{ds_colors.get(ds, 0)})"></i>'
                chips = []
                for it in items[:8]:
                    tip_bits = [f'{ds} / {it["name"]}']
                    if isinstance(it.get("length_bp"), int):
                        tip_bits.append(f'{fmt_bp_short(it["length_bp"])} ({it["length_bp"]:,} bp)')
                    tip_bits.append("below alignment/coverage threshold")
                    tip_s = " · ".join(tip_bits)
                    chips.append(f'<span class="member is-unassigned" title="{esc(tip_s)}">{esc(it["name"])}</span>')
                if len(items) > 8:
                    extra_chips = "".join(
                        f'<span class="member is-unassigned">{esc(it["name"])}</span>' for it in items[8:]
                    )
                    more_un_lbl = bi(f"+ 其余 {len(items) - 8} 条", f"+ {len(items) - 8} more")
                    chips.append(
                        f'<details class="member-more"><summary>{more_un_lbl}</summary>'
                        f'<div class="member-more-list">{extra_chips}</div></details>'
                    )
                below_lbl = bi("未达覆盖率阈值", "Below threshold")
                un_sources.append(
                    f'<div class="member-source"><span class="member-ds">{swatch}{esc(ds)}</span>'
                    f'<div class="member-list">{"".join(chips)}'
                    f'<span class="assign-unassigned-note">{below_lbl}</span></div></div>'
                )
            un_cell = f'<div class="assign-sources">{"".join(un_sources)}</div>'
        else:
            un_cell = '<span class="muted">' + bi("未通过比对过滤或覆盖率阈值", "Did not pass alignment filter or coverage threshold") + '</span>'
        un_badge = bi("未分配", "Unassigned")
        table_rows.append(
            '<tr class="assign-unassigned-row">'
            f'<th scope="row"><span class="assign-unassigned-badge">{un_badge}</span></th>'
            '<td class="numeric"><span class="muted">—</span></td>'
            f'<td class="numeric">{unassigned_count:,}</td>'
            f'<td>{un_cell}</td></tr>'
        )

    thead = (
        '<thead><tr>'
        f'<th scope="col">{bi("参考染色体", "Reference Chr")}</th>'
        f'<th scope="col">{bi("参考长度", "Ref length")}</th>'
        f'<th scope="col">{bi("成员数", "Members")}</th>'
        f'<th scope="col">{bi("归属成员（按数据集）", "Assigned contigs (by dataset)")}</th>'
        '</tr></thead>'
    )
    empty_row = f'<tr><td colspan="4" class="muted">{bi("无已记录的染色体组", "No recorded chromosome groups")}</td></tr>'
    table_html = (
        '<div class="project-dataset-scroll chr-members" tabindex="0" role="region" aria-label="Chromosome groups">'
        f'<table class="project-dataset-table assign-table">{thead}<tbody>{"".join(table_rows) or empty_row}</tbody></table></div>'
    )

    # The checkbox filters names only: chromosome totals always describe the complete dataset.
    toggle = ('<input id="multi-members-only" type="checkbox">'
              '<label class="assign-filter-lbl" for="multi-members-only">'
              + bi("只看多组成员", "Only multi-group members") + "</label>") if has_multi else ""

    right_bits = [bi(f"{len(groups)} 组", f"{len(groups)} groups")]
    if assigned_unique is not None:
        right_bits.append(bi(f"{assigned_unique:,} 已分配", f"{assigned_unique:,} assigned"))
    if unassigned_count > 0:
        right_bits.append(bi(f"{unassigned_count:,} 未分配", f"{unassigned_count:,} unassigned"))
    right_bits.append(cut)
    return section("chr-groups", "02", "染色体分组", "Chromosome Grouping",
                   ASSIGN_STYLE + toggle + table_html + rule_modal,
                   title_extra=rule_btn, right=" · ".join(right_bits))


def _q0_visual_offset(track, domain):
    """Compute a bp-weighted median shift so most Ref↔q0 ribbons drop nearly vertically."""
    qlen = track.get("length_bp")
    bands = track.get("bands") or []
    if not isinstance(qlen, int) or qlen <= 0 or not bands:
        return 0
    pairs = sorted((b["ref"] - b["q"], b["bp"]) for b in bands if b.get("bp", 0) > 0)
    if not pairs:
        return 0
    total = sum(w for _, w in pairs)
    acc = 0
    med = 0
    for diff, w in pairs:
        acc += w
        if acc * 2 >= total:
            med = diff
            break
    clamped = max(0, min(med, max(0, domain - qlen)))
    return 0 if clamped < domain * 0.001 else clamped


BACKBONE_BASELINE_STYLE = """<style>
.ub-kpi-strip{display:grid;grid-template-columns:repeat(auto-fit,minmax(160px,1fr));gap:.55rem .8rem;margin:0 0 .8rem}
.ub-kpi-item{padding:.52rem .72rem;border:1px solid var(--border-subtle);border-radius:var(--radius-sm);background:var(--surface-subtle);min-width:0}
.ub-kpi-item dt{font-size:.74rem;color:var(--text-muted);font-weight:500}
.ub-kpi-item dd{margin:.14rem 0 0;font-size:.88rem;font-weight:650;color:var(--text-primary);font-variant-numeric:tabular-nums;overflow-wrap:anywhere}
.ub-kpi-item dd.is-ok{color:var(--gen-closed)}
.ub-rail-cell{min-width:160px}
.ub-mini-rail{position:relative;display:block;height:12px;border-radius:2px;background:var(--surface-muted);overflow:hidden}
.ub-mini-body{position:absolute;top:0;left:0;height:100%;border-radius:2px;background:var(--brand);opacity:.86}
.ub-mini-gap{position:absolute;top:0;height:100%;min-width:3px;background:repeating-linear-gradient(135deg,var(--gen-gap) 0 1.5px,#fff 1.5px 3.5px);box-shadow:inset 0 0 0 .8px var(--gen-gap);z-index:2}
.ub-ord{font:600 .78rem/1.2 var(--font-mono);color:var(--text-muted);text-align:right;width:2.4rem}
</style>"""


def _render_user_backbone_baseline(lgz, eo, *, sec_id, num, zh, en, sub_zh, sub_en, lead_zh, lead_en):
    ref_map = lgz.get("reference_tracks") if isinstance(lgz.get("reference_tracks"), dict) else {}
    q0_scene = lgz.get("q0_scene") if isinstance(lgz.get("q0_scene"), list) else []
    q0_by_chr = {r["chr"]: r for r in q0_scene if isinstance(r, dict) and r.get("chr")}
    vt_q0 = (((lgz.get("version_tracks") or {}).get("q0") or {}).get("chromosomes")) or {}
    chrs_by_name = {
        c["chromosome"]: c
        for c in (lgz.get("chromosomes") or ())
        if isinstance(c, dict) and c.get("chromosome")
    }
    rec_by_id = {
        r["id"]: r
        for r in (eo.get("records") or ())
        if isinstance(r, dict) and r.get("id")
    }
    order = list(
        dict.fromkeys([
            *(eo.get("target_order") or []),
            *rec_by_id.keys(),
            *q0_by_chr.keys(),
            *chrs_by_name.keys(),
            *ref_map.keys(),
        ])
    )

    chr_rows = []
    for idx, cname in enumerate(order, 1):
        rec = rec_by_id.get(cname) or {}
        ref_r = ref_map.get(cname) if isinstance(ref_map.get(cname), dict) else {}
        q0_r = q0_by_chr.get(cname) or {}
        vt_r = vt_q0.get(cname) if isinstance(vt_q0.get(cname), dict) else {}
        fin_r = chrs_by_name.get(cname) or {}

        length_bp = next(
            (
                int(val)
                for val in (
                    rec.get("length"),
                    rec.get("length_bp"),
                    q0_r.get("length_bp"),
                    ref_r.get("length_bp"),
                    vt_r.get("length_bp"),
                    fin_r.get("length_bp"),
                )
                if isinstance(val, int) and val > 0
            ),
            None,
        )
        gap_spans = []
        if isinstance(ref_r.get("gaps"), list):
            gap_spans = [(int(a), int(b)) for a, b in ref_r["gaps"] if isinstance(a, int) and isinstance(b, int) and b > a]
        elif isinstance(q0_r.get("parts"), list):
            gap_spans = [
                (int(p["start"]), int(p["end"]))
                for p in q0_r["parts"]
                if isinstance(p, dict) and p.get("kind") != "source" and isinstance(p.get("start"), int) and isinstance(p.get("end"), int) and p["end"] > p["start"]
            ]
        elif isinstance(vt_r.get("segments"), list):
            gap_spans = [
                (int(s["start"]), int(s["end"]))
                for s in vt_r["segments"]
                if isinstance(s, dict) and s.get("kind") == "gap" and isinstance(s.get("start"), int) and isinstance(s.get("end"), int) and s["end"] > s["start"]
            ]
        elif eo["entry_mode"] == "C" and isinstance(fin_r.get("segments"), list):
            gap_spans = [
                (int(s["start"]), int(s["end"]))
                for s in fin_r["segments"]
                if isinstance(s, dict) and s.get("kind") == "gap" and isinstance(s.get("start"), int) and isinstance(s.get("end"), int) and s["end"] > s["start"]
            ]

        gap_count = len(gap_spans) if gap_spans else (
            rec.get("gap_count")
            if isinstance(rec.get("gap_count"), int)
            else (
                vt_r.get("gap_count")
                if isinstance(vt_r.get("gap_count"), int)
                else (
                    fin_r.get("remaining_gap_count")
                    if eo["entry_mode"] == "C" and isinstance(fin_r.get("remaining_gap_count"), int)
                    else (0 if isinstance(ref_r.get("gaps"), list) or q0_r or vt_r else None)
                )
            )
        )
        gap_bp = sum(b - a for a, b in gap_spans) if gap_spans else (
            rec.get("gap_bp") if isinstance(rec.get("gap_bp"), int) else (0 if gap_count == 0 else None)
        )
        short_n_bp = rec.get("short_n_bp") if isinstance(rec.get("short_n_bp"), int) else None
        chr_rows.append({
            "index": idx,
            "chr": cname,
            "length_bp": length_bp,
            "gap_count": gap_count,
            "gap_bp": gap_bp,
            "gap_spans": gap_spans,
            "short_n_bp": short_n_bp,
        })

    bb_st = eo["input_roles"]["backbone"]["stats"]
    sv = lgz.get("sequence_versions") or {}
    sv_base = sv.get("q0") or (sv.get("q3") if eo["entry_mode"] == "C" else {}) or {}
    total_bp = bb_st.get("length_bp") or sv_base.get("length_bp") or sum(r["length_bp"] or 0 for r in chr_rows)
    n50_bp = bb_st.get("n50_bp") or sv_base.get("n50_bp") or _calc_nx_from_lengths([r["length_bp"] for r in chr_rows if r["length_bp"]], 0.5)
    tot_gaps = (
        bb_st.get("gap_count")
        if isinstance(bb_st.get("gap_count"), int)
        else (
            sv_base.get("gap_count")
            if isinstance(sv_base.get("gap_count"), int)
            else (sum(r["gap_count"] for r in chr_rows if isinstance(r["gap_count"], int)) if any(isinstance(r["gap_count"], int) for r in chr_rows) else None)
        )
    )
    tot_gap_bp = (
        bb_st.get("gap_bp")
        if isinstance(bb_st.get("gap_bp"), int)
        else (
            sv_base.get("gap_bp")
            if isinstance(sv_base.get("gap_bp"), int)
            else (sum(r["gap_bp"] for r in chr_rows if isinstance(r["gap_bp"], int)) if any(isinstance(r["gap_bp"], int) for r in chr_rows) else None)
        )
    )
    tot_n_bp = bb_st.get("n_bp") if isinstance(bb_st.get("n_bp"), int) else sv_base.get("n_bp")
    tot_short_n_bp = (
        bb_st.get("short_n_bp")
        if isinstance(bb_st.get("short_n_bp"), int)
        else (
            max(0, int(tot_n_bp) - int(tot_gap_bp))
            if isinstance(tot_n_bp, int) and isinstance(tot_gap_bp, int)
            else (sum(r["short_n_bp"] for r in chr_rows if isinstance(r["short_n_bp"], int)) if any(isinstance(r["short_n_bp"], int) for r in chr_rows) else None)
        )
    )

    min_gap = eo["gap_policy"]["min_gap_bp"]
    kpis = [
        (bi("保留染色体顺序", "Preserved Chromosomes"), bi(f"{len(chr_rows)} 条（输入顺序固定）", f"{len(chr_rows)} (input order fixed)"), ""),
        (
            bi("基线总长 / N50", "Baseline Length / N50"),
            esc(fmt_bp_short(total_bp)) + (f" · N50 {esc(fmt_bp_short(n50_bp))}" if n50_bp else ""),
            "",
        ),
        (
            bi(f"结构缺口 (≥{min_gap} bp N)", f"Structural Gaps (≥{min_gap} bp N)"),
            (
                bi("0 个（无结构缺口）", "0 (gap-free)")
                if tot_gaps == 0
                else (
                    f"{tot_gaps:,}" + (f" ({esc(fmt_bp_short(tot_gap_bp))})" if isinstance(tot_gap_bp, int) and tot_gap_bp > 0 else "")
                    if isinstance(tot_gaps, int)
                    else bi("未记录", "Not recorded")
                )
            ),
            "is-ok" if tot_gaps == 0 else "",
        ),
        (
            bi(f"短 N 掩码 (< {min_gap} bp)", f"Short-N Masks (< {min_gap} bp)"),
            (
                bi(f"{tot_short_n_bp:,} bp 已原样保留", f"{tot_short_n_bp:,} bp preserved intact")
                if isinstance(tot_short_n_bp, int) and tot_short_n_bp > 0
                else (
                    bi("0 bp（无短 N 掩码）", "0 bp (none present)")
                    if tot_short_n_bp == 0
                    else bi("按策略原样保留", "Preserved by policy")
                )
            ),
            "",
        ),
    ]
    if eo["entry_mode"] == "B":
        donors = eo["input_roles"]["donors"]
        dfreeze = lgz.get("donor_freeze") or {}
        d_members = dfreeze.get("donor_members")
        donor_val = (
            bi(
                f"{len(donors)} 个供体集" + (f" · {d_members:,} 条合格供体" if isinstance(d_members, int) else ""),
                f"{len(donors)} donor set(s)" + (f" · {d_members:,} eligible contigs" if isinstance(d_members, int) else ""),
            )
            if donors
            else bi("未记录", "Not recorded")
        )
        kpis.append((bi("显式供体池 (--ds)", "Explicit Donor Pool (--ds)"), donor_val, ""))
    else:
        kpis.append((
            bi("LGZ 组装修补阶段", "LGZ Assembly Grafting"),
            bi("按 Mode C 跳过（无供体组装）", "Skipped in Mode C (no donors)"),
            "",
        ))

    kpi_html = (
        '<dl class="ub-kpi-strip">'
        + "".join(
            f'<div class="ub-kpi-item"><dt>{dt}</dt><dd class="{cls}">{dd}</dd></div>'
            for dt, dd, cls in kpis
        )
        + "</dl>"
    )

    domain = max([1, *(r["length_bp"] or 0 for r in chr_rows)])
    missing = '<span class="muted">' + bi("未记录", "Not recorded") + "</span>"
    trows = []
    for r in chr_rows:
        clen = r["length_bp"]
        len_cell = _fmt_catalog_length(clen, missing)
        gc = r["gap_count"]
        gbp = r["gap_bp"]
        if gc == 0:
            gap_cell = f'<span class="badge tone-ok">{bi("无 Gap", "0 gaps")}</span>'
        elif isinstance(gc, int):
            gbp_s = f" · {fmt_bp_short(gbp)}" if isinstance(gbp, int) and gbp > 0 else ""
            gap_cell = f'<span class="badge tone-neutral">{bi(f"{gc:,} Gap{gbp_s}", f"{gc:,} gap(s){gbp_s}")}</span>'
        else:
            gap_cell = missing

        if isinstance(r["short_n_bp"], int):
            sn_cell = esc(f'{r["short_n_bp"]:,} bp') if r["short_n_bp"] > 0 else '<span class="muted">0 bp</span>'
        elif tot_short_n_bp == 0:
            sn_cell = '<span class="muted">0 bp</span>'
        else:
            sn_cell = '<span class="muted">' + bi("保留原掩码", "Preserved") + "</span>"

        if isinstance(clen, int) and clen > 0:
            cname_s = r["chr"]
            w_pct = max(1.5, 100.0 * clen / domain)
            g_marks = "".join(
                f'<span class="ub-mini-gap" style="left:{100.0 * a / domain:.4f}%;width:{max(0.4, 100.0 * (b - a) / domain):.4f}%" '
                f'title="{esc(f"{cname_s} gap [{a:,}, {b:,}) · {b - a:,} bp")}"></span>'
                for a, b in r["gap_spans"]
            )
            rail_cell = (
                f'<span class="ub-mini-rail" title="{esc(f"{cname_s}: {clen:,} bp")}">'
                f'<span class="ub-mini-body" style="width:{w_pct:.4f}%"></span>{g_marks}</span>'
            )
        else:
            rail_cell = '<span class="muted">—</span>'

        trows.append(
            f'<tr><td class="ub-ord">{r["index"]}</td>'
            f'<th scope="row"><span class="assign-chr-name">{esc(r["chr"])}</span></th>'
            f'<td class="numeric">{len_cell}</td>'
            f'<td class="numeric">{gap_cell}</td>'
            f'<td class="numeric">{sn_cell}</td>'
            f'<td class="ub-rail-cell">{rail_cell}</td></tr>'
        )

    thead = (
        "<thead><tr>"
        '<th scope="col" class="ub-ord">#</th>'
        f'<th scope="col">{bi("骨架染色体", "Chromosome")}</th>'
        f'<th scope="col">{bi("长度", "Length")}</th>'
        f'<th scope="col">{bi(f"结构缺口 (≥{min_gap}N)", f"Structural gaps (≥{min_gap}N)")}</th>'
        f'<th scope="col">{bi(f"短 N 掩码 (<{min_gap}N)", f"Short-N masks (<{min_gap}N)")}</th>'
        f'<th scope="col">{bi("基线染色体轨道", "Baseline track")}</th>'
        "</tr></thead>"
    )
    empty_row = f'<tr><td colspan="6" class="muted">{bi("未记录自备骨架染色体列表", "No user backbone chromosome records")}</td></tr>'
    table_html = (
        '<div class="project-dataset-scroll chr-members" tabindex="0" role="region" aria-label="User backbone baseline chromosomes">'
        f'<table class="project-dataset-table assign-table">{thead}<tbody>{"".join(trows) or empty_row}</tbody></table></div>'
    )
    lead = f'<div class="callout tone-info" style="margin:0 0 .75rem">{bi(lead_zh, lead_en)}</div>'

    right_bits = [bi(f"{len(chr_rows)} 条染色体", f"{len(chr_rows)} chrs")]
    if total_bp:
        right_bits.append(esc(fmt_bp_short(total_bp)))
    if isinstance(tot_gaps, int):
        right_bits.append(bi(f"{tot_gaps:,} 结构缺口", f"{tot_gaps:,} structural gaps"))
    return section(
        sec_id,
        num,
        zh,
        en,
        ASSIGN_STYLE + BACKBONE_BASELINE_STYLE + lead + kpi_html + table_html,
        sub_zh=sub_zh,
        sub_en=sub_en,
        right=" · ".join(right_bits),
    )


def direct_backbone_baseline_card(lgz, *, backbone_entry=None, entry_overview=None):
    eo = resolve_entry_overview(lgz=lgz, backbone_entry=backbone_entry, entry_overview=entry_overview)
    return _render_user_backbone_baseline(
        lgz,
        eo,
        sec_id="backbone-baseline",
        num="02",
        zh="自备骨架直通基线",
        en="Direct Backbone Baseline",
        sub_zh="跳过 LGZ · 直通读长精修",
        sub_en="LGZ bypassed · Direct read refinement",
        lead_zh=(
            "Mode C 按输入顺序完整保留用户提供的染色体骨架作为精修基线，跳过从头染色体分组、多源草图 Q0 合成与 LGZ Steps 1–3 供体组装修补；"
            "连续 ≥100 bp N 作为待精修结构缺口，小于 100 bp 的短 N 掩码原样保留，直接使用长读长（HiFi / ONT）在骨架染色体上执行缺口闭合与端粒延伸精修。"
        ),
        lead_en=(
            "Mode C preserves user-supplied chromosomes in exact input order as the refinement baseline, bypassing de novo chromosome grouping, "
            "multi-source Q0 synthesis, and LGZ Steps 1–3 donor assembly grafting; runs ≥100 bp N are tracked as structural gaps while < 100 bp short-N masks "
            "remain intact, proceeding directly to read-level (HiFi / ONT) gap closure and telomere refinement."
        ),
    )


def q0_card(lgz, *, backbone_entry=None, entry_overview=None):
    eo = resolve_entry_overview(lgz=lgz, backbone_entry=backbone_entry, entry_overview=entry_overview)
    if eo["entry_mode"] == "B":
        return _render_user_backbone_baseline(
            lgz,
            eo,
            sec_id="alignment-q0",
            num="03",
            zh="自备骨架基线 (Q0)",
            en="User Backbone Baseline (Q0)",
            sub_zh="固定轴 Q0",
            sub_en="Fixed axis Q0",
            lead_zh=(
                "Mode B 直接冻结自备骨架染色体序列与排列顺序作为 Q0 基线（跳过从头多源 Q0 路径合成），"
                "保留 < 100 bp 短 N 掩码并将连续 ≥100 bp N 标记为初始结构缺口，随后利用显式供体组装池（--ds）执行 LGZ Steps 1–3 局部修补、结构修复与端粒处理（Q0 → Q3）。"
            ),
            lead_en=(
                "Mode B freezes the user-supplied chromosomes and order verbatim as the Q0 baseline (skipping de novo multi-source Q0 synthesis), "
                "preserves < 100 bp short-N masks while marking ≥100 bp N runs as initial structural gaps, and feeds the explicit --ds donor pool into LGZ Steps 1–3 repair (Q0 → Q3)."
            ),
        )
    tracks = lgz.get("q0_scene")
    if not tracks:
        return section("alignment-q0", "03", "初始路径", "Initial Path",
                       '<p class="muted">' + bi(
                           "没有可核对的完整 q0 路径与定位证据，不绘制推测比对。",
                           "No verified complete q0 selection is available; alignments have not been inferred.",
                       ) + "</p>", sub_zh="q0", sub_en="q0")
    domain = max([1] + [max(t["length_bp"] or 0, (t["ref"] or {}).get("length_bp", 0)) for t in tracks])
    sources = [d["name"] for d in lgz["inputs"]["assemblies"]]
    sources.extend(sorted({p["dataset"] for t in tracks for p in t["parts"] if p["kind"] == "source"} - set(sources)))
    colors = {ds: f"var(--ds-{i % 6})" for i, ds in enumerate(sources)}

    def pct(pos):
        return format(100 * pos / domain, ".10g")

    def mark(a, b, kind, tip, color=None, shift=0):
        style = f"left:{pct(a + shift)}%;width:{pct(b-a)}%" + (f";background:{color}" if color else "")
        return f'<span class="q0-mark {kind}" style="{style}" data-start="{a}" data-end="{b}" title="{esc(tip)}"></span>'

    style = """<style>
.q0-frame{position:relative;border:1px solid var(--border-subtle);border-radius:var(--radius);background:var(--surface-panel);overflow:hidden;padding-bottom:2.3rem}
.q0-axis,.q0-row{display:grid;grid-template-columns:168px 34px minmax(0,1fr);gap:.6rem;align-items:center}
.q0-axis{padding:.52rem .85rem .44rem;background:var(--surface-subtle);border-bottom:1px solid var(--border-subtle);color:var(--text-secondary);font-size:.78rem;font-weight:600}
.q0-axis .story-ruler{font-weight:500;color:var(--text-muted);font-size:.75rem}
.q0-row{padding:.68rem .85rem;border-bottom:1px solid var(--border-subtle);transition:background .12s}
.q0-row:last-of-type{border-bottom:0}
.q0-row:hover{background:var(--surface-subtle)}
.q0-row.is-excluded{background:var(--surface-subtle);opacity:.82}
.q0-chr-meta{min-width:0}
.q0-chr-head{display:flex;align-items:center;gap:.4rem;flex-wrap:wrap}
.q0-chr-meta b{font:600 .85rem/1.25 var(--font-mono);color:var(--text-primary);overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.q0-gap-pill{display:inline-flex;align-items:center;padding:1px 6px;border-radius:999px;font-size:.71rem;font-weight:500;font-variant-numeric:tabular-nums;border:1px solid var(--border-subtle);background:var(--surface-subtle);color:var(--text-muted);white-space:nowrap}
.q0-gap-pill.is-clean{border-color:var(--tone-ok-line);background:var(--tone-ok-bg);color:var(--tone-ok-ink)}
.q0-gap-pill.is-excluded{border-style:dashed;border-color:var(--border-default);background:var(--surface-panel);color:var(--text-secondary)}
.q0-chr-meta small{display:block;margin-top:.16rem;font-size:.75rem;color:var(--text-muted);font-variant-numeric:tabular-nums;line-height:1.35}
.q0-chr-meta small.q0-warn{color:var(--tone-warn-ink);font-weight:500}
.q0-chr-meta small.q0-excluded{color:var(--text-secondary);font-weight:500}
.q0-role-col{display:flex;flex-direction:column;justify-content:space-between;height:56px;font:600 .7rem/1.1 var(--font-mono);color:var(--text-muted);text-align:right;user-select:none}
.q0-rails{position:relative;overflow:hidden;padding:1px 0;background-image:linear-gradient(to right,var(--border-subtle) 1px,transparent 1px);background-size:25% 100%}
.q0-rail{position:relative;height:14px;border-radius:2px}
.q0-rail-excluded{display:flex;align-items:center;height:14px;padding:0 7px;border:1px dashed var(--border-default);border-radius:2px;background:var(--surface-panel);color:var(--text-muted);font-size:.71rem;line-height:1;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.q0-mark{position:absolute;display:block;height:100%;border-radius:2px}
.q0-mark:hover{filter:brightness(1.08);z-index:4}
.q0-mark.ctg{min-width:6px;z-index:1;box-shadow:inset 0 0 0 .7px rgba(255,255,255,.5)}
.q0-mark.ref,.q0-key.is-ref{background:var(--ctg-ref-fill);box-shadow:inset 0 0 0 1px var(--ctg-ref-stroke)}
.q0-mark.input-gap,.q0-mark.ref-gap,.q0-key.input-gap{min-width:5px;z-index:2;background:repeating-linear-gradient(135deg,var(--border-strong) 0 1.5px,var(--surface-panel) 1.5px 3.5px);box-shadow:inset 0 0 0 1px var(--border-strong)}
.q0-mark.unknown-gap,.q0-key.unknown-gap{min-width:5px;z-index:2;background:var(--gen-gap);box-shadow:inset 0 0 0 1px rgba(255,255,255,.55)}
.q0-mark.unspecified-gap{min-width:5px;z-index:2;background:var(--gen-unfilled);box-shadow:inset 0 0 0 1px var(--border-strong)}
.q0-bands{width:100%;height:28px;display:block;color:var(--brand);fill:currentColor;fill-opacity:.18}
.q0-bands polygon{transition:fill-opacity .12s}
.q0-bands polygon:hover{fill-opacity:.52}
.q0-key{display:inline-block;width:11px;height:8px;border-radius:2px;vertical-align:middle;flex-shrink:0}
.q0-key.is-band{background:var(--brand);opacity:.28;transform:skewX(-18deg)}
.story-zoom-stage .q0-frame{border:0;border-radius:0;padding-bottom:0;overflow:visible;min-width:100%;width:calc(100% * var(--chart-scale, 1))}
.story-zoom-stage .q0-axis,.story-zoom-stage .q0-row{grid-template-columns:196px 46px minmax(0,1fr);gap:0;padding:0;align-items:stretch}
.story-zoom-stage .q0-axis{position:sticky;top:0;z-index:8;background:var(--surface-subtle)}
.story-zoom-stage .q0-axis>:nth-child(1){position:sticky;left:0;z-index:9;background:var(--surface-subtle);padding:.55rem .6rem .45rem 1rem;display:flex;align-items:center;box-shadow:1px 0 0 var(--surface-subtle)}
.story-zoom-stage .q0-axis>:nth-child(2){position:sticky;left:196px;z-index:9;background:var(--surface-subtle);padding:.55rem .65rem .45rem .25rem;border-right:1px solid var(--border-subtle);box-shadow:4px 0 8px -4px rgba(15,23,42,.12);display:flex;align-items:center;justify-content:flex-end}
.story-zoom-stage .q0-axis .story-ruler{margin:.55rem 1rem .45rem .75rem;min-width:0}
.story-zoom-stage .q0-chr-meta{position:sticky;left:0;z-index:5;background:var(--surface-panel);padding:.9rem .6rem .9rem 1rem;display:flex;flex-direction:column;justify-content:center;box-shadow:1px 0 0 var(--surface-panel)}
.story-zoom-stage .q0-role-col{position:sticky;left:196px;z-index:5;height:auto;background:var(--surface-panel);padding:.95rem .65rem .95rem .25rem;font-size:.75rem;border-right:1px solid var(--border-subtle);box-shadow:4px 0 8px -4px rgba(15,23,42,.12)}
.story-zoom-stage .q0-row:hover .q0-chr-meta,.story-zoom-stage .q0-row.is-excluded .q0-chr-meta{background:var(--surface-subtle);box-shadow:1px 0 0 var(--surface-subtle)}
.story-zoom-stage .q0-row:hover .q0-role-col,.story-zoom-stage .q0-row.is-excluded .q0-role-col{background:var(--surface-subtle)}
.story-zoom-stage .q0-chr-meta b{font-size:.9rem}
.story-zoom-stage .q0-rails{margin:.9rem 1rem .9rem .75rem;z-index:1}
.story-zoom-stage .q0-rail,.story-zoom-stage .q0-rail-excluded{height:18px}
.story-zoom-stage .q0-rail-excluded{font-size:.75rem}
.story-zoom-stage .q0-bands{height:46px}
.story-zoom-stage .q0-mark.ctg{min-width:7px}
.story-zoom-stage .q0-mark.input-gap,.story-zoom-stage .q0-mark.ref-gap,.story-zoom-stage .q0-mark.unknown-gap,.story-zoom-stage .q0-mark.unspecified-gap{min-width:6px}
@media (max-width:760px){
  .q0-axis,.q0-row{grid-template-columns:104px 26px minmax(0,1fr);gap:.4rem;padding-left:.65rem;padding-right:.65rem}
  .q0-chr-meta b{font-size:.8rem}
  .story-zoom-stage .q0-axis,.story-zoom-stage .q0-row{grid-template-columns:132px 34px minmax(0,1fr);gap:0;padding:0}
  .story-zoom-stage .q0-axis>:nth-child(2),.story-zoom-stage .q0-role-col{left:132px}
}
</style>"""

    has_unknown_gap = any(p["kind"] == "reference_unknown" for t in tracks for p in t["parts"])
    legend = [
        '<span class="legend-item"><i class="q0-key is-ref"></i>Ref</span>',
        *[f'<span class="legend-item"><i class="q0-key" style="background:{color}"></i>{esc(ds)}</span>' for ds, color in colors.items()],
        '<span class="legend-item"><i class="q0-key is-band"></i>' + bi("证据投影带", "Projected anchor") + "</span>",
        '<span class="legend-item"><i class="q0-key input-gap"></i>' + bi("原有 Gap", "Original gap") + "</span>",
    ]
    if has_unknown_gap:
        legend.append('<span class="legend-item"><i class="q0-key unknown-gap"></i>' + bi("新增占位 N", "New placeholder Ns") + "</span>")
    gap_kind_tip = {
        "input_assembly_gap": "原有 Gap / Original gap",
        "reference_unknown": "新增占位 N / Placeholder Ns",
        "unspecified_gap": "未分类 Gap / Gap",
    }
    rows_html = []
    total_q0_bp = 0
    total_gaps = 0
    constructed = 0
    excluded_count = 0
    for track in tracks:
        name, ref = track["chr"], track["ref"]
        is_excluded = track.get("status") == "not_required_unplaced"
        if is_excluded:
            excluded_count += 1
        q_offset = _q0_visual_offset(track, domain)
        ref_marks = ""
        if ref:
            ref_marks = mark(0, ref["length_bp"], "ref", f"Ref · {name} · {ref['length_bp']:,} bp")
            for a, b in ref["gaps"] or []:
                ref_marks += mark(a, b, "ref-gap", f"Ref Gap · {a+1:,}–{b:,} · {b-a:,} N")
        bands = []
        for band in track["bands"]:
            v, q, n = band["ref"], band["q"], band["bp"]
            ref_n = band.get("ref_bp", n)
            q_n = band.get("q_bp", n)
            points = f"{pct(v)},0 {pct(v+ref_n)},0 {pct(q+q_n+q_offset)},1 {pct(q+q_offset)},1"
            bands.append(f'<polygon points="{points}"><title>Ref {v+1:,}–{v+ref_n:,} → q0 {q+1:,}–{q+q_n:,} · {esc(band["via"])}</title></polygon>')
        parts = []
        chr_gaps = 0
        for seg in track["parts"]:
            a, b, kind = seg["start"], seg["end"], seg["kind"]
            if kind == "source":
                trim_tag = " · trimmed" if seg.get("trimmed") else ""
                tip = f"{seg['dataset']} / {seg['name']}:{seg['source_start']+1:,}–{seg['source_end']:,} ({seg['strand']}){trim_tag} · q0 {a+1:,}–{b:,}"
                parts.append(mark(a, b, "ctg", tip, colors[seg["dataset"]], shift=q_offset))
            else:
                chr_gaps += 1
                cls_name = {"input_assembly_gap": "input-gap", "reference_unknown": "unknown-gap", "unspecified_gap": "unspecified-gap"}[kind]
                parts.append(mark(a, b, cls_name, f"{gap_kind_tip[kind]} · q0 {a+1:,}–{b:,} · {b-a:,} N", shift=q_offset))
        if isinstance(track.get("length_bp"), int) and not is_excluded:
            total_q0_bp += track["length_bp"]
            constructed += 1
            total_gaps += chr_gaps
        notes = []
        if is_excluded:
            note_html = f'<small class="q0-excluded">{bi("按策略排除，不计入 Q0 统计", "Excluded by policy; omitted from Q0 stats")}</small>'
            gap_pill = f'<span class="q0-gap-pill is-excluded">{bi("未定位参考 · 不参与构建", "Unplaced ref · Excluded")}</span>'
        else:
            if track["status"] == "not_constructed":
                notes.append(bi("q0 未构建", "q0 not constructed"))
            elif track["status"] == "layout_only":
                notes.append(bi("仅有路径；未记录对应比对", "Path only; no recorded alignment"))
            elif track["length_bp"] is None:
                notes.append(bi("q0 未记录", "q0 not recorded"))
            if ref is None:
                notes.append(bi("参考长度未记录", "Reference length not recorded"))
            elif ref["gaps"] is None:
                notes.append(bi("参考 Gap 位置未记录", "Reference gap positions not recorded"))
            if track.get("replacement"):
                rep = track["replacement"]
                notes.append(
                    bi(
                        f"混合替换：-{rep.get('joins_removed', 0)} 断点，{rep.get('seam_count', 0)} 接缝",
                        f"hybrid replacement: -{rep.get('joins_removed', 0)} join(s), {rep.get('seam_count', 0)} seam(s)",
                    )
                )
            note_html = f'<small class="q0-warn">{" · ".join(notes)}</small>' if notes else ""
            gap_pill = ""
            if isinstance(track.get("length_bp"), int):
                if chr_gaps == 0:
                    gap_pill = f'<span class="q0-gap-pill is-clean">{bi("无 Gap", "0 gaps")}</span>'
                else:
                    gap_pill = f'<span class="q0-gap-pill">{bi(f"{chr_gaps} Gap", f"{chr_gaps} gap" + ("s" if chr_gaps != 1 else ""))}</span>'
        ref_len_txt = fmt_bp_short(ref["length_bp"] if ref else None)
        q0_len_txt = fmt_bp_short(track["length_bp"])
        meta_line = (
            f'<small>Ref {esc(ref_len_txt)} · {bi("不参与 q0", "excluded from q0")}</small>'
            if is_excluded
            else f'<small>Ref {esc(ref_len_txt)} · q0 {esc(q0_len_txt)}</small>'
        )
        title = (
            f'<div class="q0-chr-meta">'
            f'<div class="q0-chr-head"><b>{esc(name)}</b>{gap_pill}</div>'
            f'{meta_line}'
            f'{note_html}</div>'
        )
        roles = '<div class="q0-role-col" aria-hidden="true"><span>Ref</span><span>q0</span></div>'
        q0_rail_html = (
            f'<div class="q0-rail-excluded">{bi("未定位 scaffold，按策略排除（非构建失败）", "Unplaced scaffold excluded by policy (not a failure)")}</div>'
            if is_excluded
            else '<div class="q0-rail">' + "".join(parts) + "</div>"
        )
        row_cls = "q0-row is-excluded" if is_excluded else "q0-row"
        rows_html.append(
            f'<div class="{row_cls}">{title}{roles}<div class="q0-rails"><div class="q0-rail">{ref_marks}</div>'
            '<svg class="q0-bands" viewBox="0 0 100 1" preserveAspectRatio="none" aria-hidden="true">' + "".join(bands) + "</svg>"
            + q0_rail_html + "</div></div>"
        )

    axis_html = (
        '<div class="q0-axis">'
        f'<span>{bi("染色体", "Chromosome")}</span>'
        f'<span class="muted" style="text-align:right;font-weight:500">{bi("轨道", "Track")}</span>'
        '<span class="story-ruler">'
        + "".join(f"<span>{esc(fmt_bp_short(round(domain * i / 4)))}</span>" for i in range(5))
        + "</span></div>"
    )
    zbtn = zoom_button("03 初始路径 · 放大视图", "03 Initial Path · Enlarged view")
    frame_html = f'<div class="q0-frame" data-zoom-frame="1">{axis_html}{"".join(rows_html)}{zbtn}</div>'
    body_html = (
        style
        + '<div class="story-toolbar"><div class="legend-row" style="margin:0">' + "".join(legend) + "</div></div>"
        + frame_html
    )
    primary_count = len(tracks) - excluded_count
    right_bits = [bi(f"{primary_count} 条染色体", f"{primary_count} chrs")]
    if constructed:
        right_bits.append(bi(f"q0 总长 {fmt_bp_short(total_q0_bp)}", f"q0 {fmt_bp_short(total_q0_bp)}"))
        right_bits.append(bi(f"{total_gaps} Gap", f"{total_gaps} gaps"))
    if excluded_count:
        right_bits.append(bi(f"另 {excluded_count} 条未定位参考未计入", f"{excluded_count} unplaced ref(s) excluded"))
    return section("alignment-q0", "03", "初始路径", "Initial Path", body_html,
                   sub_zh="q0", sub_en="q0", right=" · ".join(right_bits))
