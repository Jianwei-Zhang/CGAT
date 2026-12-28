"""Inline, read-only project-style preview. Coordinates always use the shared bp ruler."""
from collections import defaultdict
import heapq

try:
    from render_path_story import _q0_visual_offset, resolve_entry_overview, section, zoom_button
    from render_refinement_report import bi, esc, copy_btn, fmt_bp_short
    from report_gap_story import NAMES, tool_order
except ModuleNotFoundError:
    from .render_path_story import _q0_visual_offset, resolve_entry_overview, section, zoom_button
    from .render_refinement_report import bi, esc, copy_btn, fmt_bp_short
    from .report_gap_story import NAMES, tool_order


def _style(a, b, n):
    return f'left:{100*a/n:.9g}%;width:{100*(b-a)/n:.9g}%;'


def _part(a, b, n, css, title, *, attrs='', shade='', label=''):
    button = bool(attrs)
    tag = 'button' if button else 'span'
    attr = (' type="button" ' + attrs if button else '')
    lbl_cls = ' has-lbl' if label and not button else ''
    inner = f'<span aria-hidden="true" class="preview-part-txt">{esc(label)}</span>' if label and not button else ''
    return f'<{tag}{attr} class="preview-part {css}{lbl_cls}" title="{esc(title)}" aria-label="{esc(title)}" style="{_style(a, b, n)}{shade}">{inner}</{tag}>'


def _track(name_html, inner, *, raw_name=False):
    lbl = name_html if raw_name else esc(name_html)
    return f'<div class="preview-detail-row"><span class="preview-track-lbl">{lbl}</span><div class="preview-rail">{inner}</div></div>'


def _closed_count(v, tool_rec):
    if tool_rec and tool_rec.get('gap_decisions'):
        return sum(1 for dec in tool_rec['gap_decisions'].values() if dec.get('state') == 'closed')
    return v.get('edits') or 0


def _select_version(versions, tools, auto):
    if not auto or len(versions) <= 1:
        return versions[0]
    by_tool = {t['tool']: t for t in tools}
    return min(
        versions,
        key=lambda v: (-_closed_count(v, by_tool.get(v['tool'])), tool_order(v['tool'])),
    )


def _partial(part, suppressed):
    return bool(part['edit'] and part.get('gaps') and any(g in suppressed for g in part['gaps']))


def _inspector_attrs(gid, idx):
    ci, gi, ti = idx[gid]
    return f'data-story-open="auto-gap-inspector" data-gap-chr="{ci}" data-gap-index="{gi}" data-tool-index="{ti}"'


def _row(c, domain, ref, idx, colors, tool_label=None, suppressed_gids=None):
    title = c['chr']
    n = c['length']
    suppressed = suppressed_gids or set()
    upper = []
    # Group collinear adopted slices of the same source contig so split internal
    # gaps render on one source body instead of repeating duplicate rows.
    grouped = defaultdict(list)
    for p in c['parts']:
        a, b = p['start'], p['end']
        src = p['source']
        edit = p['edit']
        if _partial(p, suppressed):
            desc = f'{title} [{a:,}, {b:,}) · {b-a:,} bp · gap (unclosed)'
            upper.append(_part(a, b, domain, 'path-gap', desc))
            continue
        attr = ''
        desc = f'{title} [{a:,}, {b:,}) · {b-a:,} bp'
        k = p['kind']
        key = src['dataset'] if src else None
        if src:
            x, y = src['span']
            disp_key = (tool_label or key) if edit and key.startswith('cgat_refinement_') else key
            name = f'{disp_key} / {src["name"]} ({src["strand"]}) [{x:,}, {y:,})'
            desc += ' · ' + name
            if edit:
                desc += ' · ' + edit + ' · ' + ', '.join(p['gaps'])
        else:
            desc += ' · ' + k
        if edit and p['gaps'] and p['gaps'][0] in idx:
            attr = _inspector_attrs(p['gaps'][0], idx)
        color = 'var(--gen-unfilled)' if k == 'gap' else ('var(--gen-closed)' if edit else f'var(--ds-{colors[key]})')
        shade = '' if k == 'gap' else f'background:{color};'
        upper_lbl = src['name'] if src and k != 'gap' and not edit else ''
        upper.append(_part(a, b, domain, 'adopted refined' if edit and k != 'gap' else 'adopted' if k != 'gap' else 'path-gap', desc, attrs=attr, shade=shade, label=upper_lbl))
        if not src:
            continue
        full = src['length']
        offset = x if src['strand'] == '+' else (full - y if full else 0)
        start, end = (max(0, a - offset), min(domain, a - offset + full)) if full else (a, b)
        label_txt = src['name'] + (' →' if src['strand'] == '+' else ' ←')
        buckets = grouped[key, bool(edit)]
        if (buckets and buckets[-1]['ctg'] == (src['name'], src['strand'])
                and buckets[-1]['last_b'] <= a and not (edit and buckets[-1]['has_edit'])):
            g = buckets[-1]
            g['start'] = min(g['start'], start)
            g['end'] = max(g['end'], end)
            g['last_b'] = b
            g['slices'].append((a, b, desc, shade, attr))
        else:
            buckets.append({
                'ctg': (src['name'], src['strand']),
                'start': start,
                'end': end,
                'last_b': b,
                'full': full,
                'shade': shade,
                'label': label_txt,
                'has_edit': bool(edit),
                'slices': [(a, b, desc, shade, attr)],
            })

    rows = []
    if ref:
        rows.append(_track(
            'Ref',
            _part(0, ref['length_bp'], domain, 'ref-body', f'Ref · {title} · {ref["length_bp"]:,} bp')
            + ''.join(_part(a, b, domain, 'path-gap', f'Ref gap [{a:,}, {b:,})', shade='') for a, b in (ref.get('gaps') or [])),
        ))
    else:
        rows.append(_track('Ref', '<span class="muted">' + bi('未记录参考坐标', 'Reference coordinates unavailable') + '</span>'))

    for (dataset, is_patch), items in sorted(grouped.items()):
        lanes = []
        ends = []
        for item in sorted(items, key=lambda r: (r['start'], r['end'])):
            start, end = item['start'], item['end']
            if ends and ends[0][0] <= start:
                _, lane = heapq.heappop(ends)
            else:
                lane = len(lanes)
                lanes.append([])
            if item['full']:
                tip_body = f'{dataset} / {item["ctg"][0]} ({item["ctg"][1]}) · ctg {item["full"]:,} bp'
                lanes[lane].append(_part(start, end, domain, 'source-body', tip_body, shade=item['shade']))
            for a, b, desc, shade, attr in item['slices']:
                slice_lbl = '' if is_patch else item['label']
                lanes[lane].append(_part(a, b, domain, 'adopted refined' if is_patch else 'adopted', desc, attrs=attr, shade=shade, label=slice_lbl))
            heapq.heappush(ends, (end, lane))
        dot_col = 'var(--gen-closed)' if is_patch else f'var(--ds-{colors[dataset]})'
        disp_ds = (tool_label or dataset) if is_patch and dataset.startswith('cgat_refinement_') else dataset
        lbl_html = f'<i class="swatch" style="width:8px;height:8px;background:{dot_col};margin-right:.35rem"></i>{esc(("＋ " if is_patch else "") + disp_ds)}'
        for lane in lanes:
            rows.append(_track(lbl_html, ''.join(lane), raw_name=True))

    heading = f'<strong class="preview-chr-name">{esc(title)}</strong><small class="preview-chr-len">{esc(fmt_bp_short(n))}</small>'
    return (
        '<details class="final-preview-row">'
        f'<summary><span class="preview-heading">{heading}</span><span class="preview-rail">{"".join(upper)}</span></summary>'
        f'<div class="preview-expanded">{"".join(rows)}</div></details>'
    )


def _final_visual_offset(c, bands, domain):
    return _q0_visual_offset({'length_bp': c['length'], 'bands': bands}, domain)


def _visual_bands(bands, domain):
    """Group dense ribbons for SVG only. The view model retains every alignment."""
    limit = max(5000, int(domain * .0005))
    drift = max(20000, int(domain * .001))
    count = 0
    for b in bands:
        r, q = b['ref'], b['q']
        re, qe = r + b.get('ref_bp', b['bp']), q + b.get('q_bp', b['bp'])
        inv = bool(b.get('inverted'))
        if count:
            # Reference order is ascending; an inverted run advances toward lower q.
            dr, dq = r - r1, (q0 - qe if inv else q - q1)
            if (len(bands) > 250 and inv == reverse and max(dr, dq) <= limit
                    and abs(dr - dq) <= drift and re >= r1 and (q <= q0 if inv else qe >= q1)):
                r1, q0, q1 = re, min(q0, q), max(q1, qe)
                count += 1
                continue
            yield r0, r1, q0, q1, reverse, count
        r0, r1, q0, q1, reverse, count = r, re, q, qe, inv, 1
    if count:
        yield r0, r1, q0, q1, reverse, count


def _ribbons(bands, domain, off):
    def pct(value):
        return f'{100 * value / domain:.9g}'

    for r, re, q, qe, inv, count in _visual_bands(bands, domain):
        left, right = (q, qe) if inv else (qe, q)
        points = f'{pct(r)},0 {pct(re)},0 {pct(left + off)},1 {pct(right + off)},1'
        css = ' class="is-inv"' if inv else ''
        title = f'Ref {r+1:,}–{re:,} → Final {q+1:,}–{qe:,}'
        if count > 1:
            title += f' · {count:,} blocks'
        yield f'<polygon{css} points="{points}"><title>{title}</title></polygon>'


def _synteny_row(c, domain, ref, idx, colors, suppressed, closed):
    chrom = c['chr']
    bands = (c.get('bands') or []) if ref else []
    off = _final_visual_offset(c, bands, domain)
    top = ''
    if ref:
        top = _part(0, ref['length_bp'], domain, 'ref', f'Ref · {chrom} · {ref["length_bp"]:,} bp')
        top += ''.join(_part(a, b, domain, 'ref-gap', f'Ref Gap · {a+1:,}–{b:,}') for a, b in ref.get('gaps') or ())
    parts = []
    gaps = 0
    edits = set()
    for p in c['parts']:
        a, b = p['start'], p['end']
        tip = f'Final · {chrom} · {a+1:,}–{b:,}'
        attrs = shade = ''
        if p['kind'] == 'gap' or _partial(p, suppressed):
            css = 'final-syn-gap'
            tip += ' · Gap'
            gaps += 1
        elif p['edit']:
            css = 'final-syn-patch'
            tip += ' · ' + p['edit']
            edits.add(p['edit'])
            gid = next((g for g in p['gaps'] if g in idx), None)
            if gid is not None:
                attrs = _inspector_attrs(gid, idx)
        else:
            src = p['source']
            css = 'final-syn-source'
            shade = f'background:var(--ds-{colors[src["dataset"]]});'
            tip += f' · {src["dataset"]} / {src["name"]} ({src["strand"]})'
        parts.append(_part(a + off, b + off, domain, css, tip, attrs=attrs, shade=shade))

    if gaps:
        pills = '<span class="final-syn-pill">' + bi(f'{gaps} Gap', f'{gaps} gap' + ('s' if gaps != 1 else '')) + '</span>'
    else:
        pills = '<span class="final-syn-pill is-clean">' + bi('无 Gap', '0 gaps') + '</span>'
    if closed is None:
        closed = len(edits)
    if closed:
        pills += '<span class="final-syn-pill is-clean">' + bi(f'+{closed} 闭合', f'+{closed} closed') + '</span>'
    lengths = f'Ref {fmt_bp_short(ref["length_bp"] if ref else None)} · Final {fmt_bp_short(c["length"])}'
    return (
        '<div class="final-syn-row"><div class="final-syn-meta">'
        f'<b>{esc(chrom)}</b>{pills}<small>{lengths}</small></div>'
        '<div class="final-syn-roles"><span>Ref</span><span>Final</span></div>'
        f'<div class="final-syn-rails"><div class="final-syn-rail">{top}</div>'
        '<svg class="final-syn-bands" viewBox="0 0 100 1" preserveAspectRatio="none">'
        + ''.join(_ribbons(bands, domain, off)) + '</svg>'
        + f'<div class="final-syn-rail">{"".join(parts)}</div></div></div>'
    )


def _synteny_view(num, tracks, refs, domain, colors, idx, suppressed, closed, dataset_keys, meta):
    legend = ['<span class="legend-item"><i class="swatch final-syn-ref"></i>Ref</span>', *dataset_keys]
    legend.append('<span class="legend-item"><i class="swatch final-syn-key"></i>' + bi('正向共线投影', 'Collinear projection') + '</span>')
    if any(b.get('inverted') for c in tracks if c['chr'] in refs for b in c.get('bands') or ()):
        legend.append('<span class="legend-item"><i class="swatch final-syn-key is-inv"></i>' + bi('反向倒位投影', 'Inverted projection') + '</span>')
    if any(p['edit'] and p['kind'] != 'gap' and not _partial(p, suppressed) for c in tracks for p in c['parts']):
        legend.append('<span class="legend-item"><i class="swatch final-syn-patch"></i>' + bi('精修补入', 'Refined patch') + '</span>')
    legend.append('<span class="legend-item"><i class="swatch final-syn-gap"></i>Gap</span>')
    ticks = ''.join(f'<span>{fmt_bp_short(round(domain * i / 4))}</span>' for i in range(5))
    rows = ''.join(_synteny_row(c, domain, refs.get(c['chr']), idx, colors, suppressed, closed.get(c['chr'])) for c in tracks)
    return (
        f'<div class="story-toolbar"><div class="final-meta">{meta}</div><div class="legend-row" style="margin:0">{"".join(legend)}</div></div>'
        '<div class="final-syn-frame" data-zoom-frame="1"><div class="final-syn-axis">'
        f'<span>{bi("染色体", "Chromosome")}</span><span>{bi("轨道", "Track")}</span><span class="story-ruler">{ticks}</span></div>'
        + rows + zoom_button(f'{num} 最终路径 · Ref 共线放大视图', f'{num} Final Path · Ref Synteny Enlarged') + '</div>'
    )


def final_card(vm):
    if vm['meta']['mode'] in ('manual_only', 'lgz_failed'):
        return ''
    tools = sorted(vm['refinement_summary']['tools'], key=lambda r: tool_order(r['tool']))
    auto = bool(tools)
    versions = vm.get('final_versions')
    num = '08' if auto else '07'
    refs = vm['lgz_summary'].get('reference_tracks', {})
    ids = defaultdict(list)
    for g in vm['refinement_summary'].get('original_loci', []):
        ids[g['chromosome']].append(g['gap_id'])
    index = {gid: (ci, gi) for ci, gids in enumerate(ids.values()) for gi, gid in enumerate(gids)}
    eo = resolve_entry_overview(vm)
    if versions is None:
        return section('final-path', num, '最终路径', 'Final Path',
                       '<p class="muted">' + bi('此旧报告未记录可核对的交付路径。', 'No verified delivery path was recorded in this report model.') + '</p>')
    if not versions:
        empty_msg = (
            bi('本批没有已验证的自动精修交付。', 'No verified refined version was published in this batch.')
            if auto
            else (
                bi('本批未记录可核对的初始骨架交付。', 'No verified input backbone delivery recorded for this run.')
                if eo['entry_mode'] == 'C'
                else bi('本批未记录可核对的 LGZ 成品。', 'No verified LGZ delivery recorded for this run.')
            )
        )
        return section('final-path', num, '最终路径', 'Final Path', '<p class="muted">' + empty_msg + '</p>')

    v = _select_version(versions, tools, auto)
    tool = v['tool']
    is_refined_tool = auto and tool != 'lgz'
    tool_disp = 'LGZ' if tool == 'lgz' else NAMES.get(tool, tool)
    v_tracks = v['tracks'] or []
    domain = max([1, *[r['length_bp'] for r in refs.values()], *[c['length'] for c in v_tracks]])
    colors = {k: i % 6 for i, k in enumerate(dict.fromkeys([r['name'] for r in vm['lgz_summary']['inputs']['assemblies']] + [p['source']['dataset'] for c in v_tracks for p in c['parts'] if p['source'] and not p['edit']]))}

    dataset_keys = [
        f'<span class="legend-item"><i class="swatch" style="background:var(--ds-{c})"></i>'
        + (bi('自备骨架', 'User Backbone') if eo['is_user_backbone'] and ds in eo['internal_names'] else esc(ds))
        + '</span>'
        for ds, c in colors.items()
    ]
    legend_bits = list(dataset_keys)
    if is_refined_tool:
        legend_bits.append('<span class="legend-item"><i class="swatch" style="background:var(--gen-closed)"></i>' + bi('精修补入', 'Refined patch') + '</span>')
    legend_bits.append('<span class="legend-item"><i class="swatch is-orig-gap"></i>Gap</span>')

    ruler = (
        '<div class="final-axis"><span>' + bi('染色体', 'Chromosome') + '</span><span class="story-ruler">'
        + ''.join(f'<span>{esc(fmt_bp_short(round(domain * i / 4)))}</span>' for i in range(5))
        + '</span></div>'
    )

    tool_idx = next((j for j, t in enumerate(tools) if t['tool'] == tool), None) if is_refined_tool else None
    idx = {k: (*pair, tool_idx) for k, pair in index.items()} if tool_idx is not None else {}
    tool_rec = next((t for t in tools if t['tool'] == tool), None) if is_refined_tool else None
    suppressed_gids = {
        gid for gid, dec in ((tool_rec or {}).get('gap_decisions') or {}).items()
        if dec.get('state') == 'partial'
    }
    closed_count = _closed_count(v, tool_rec) if is_refined_tool else (0 if auto else None)

    path_tip = (
        f'FASTA · Server path: {v["fasta"]}'
        if v['absolute'] else
        f'FASTA · Workspace-relative path: {v["fasta"]}'
    )
    path_tag = 'FASTA' if v['absolute'] else bi('相对路径', 'Rel. FASTA')
    head_path = (
        f'<div class="final-head-fasta" title="{esc(path_tip)}">'
        f'<span class="final-head-lbl">{path_tag}</span>'
        f'<code class="final-head-code">{esc(v["fasta"])}</code>'
        + copy_btn(v['fasta'], zh='复制', en='Copy')
        + '</div>'
    )

    unchanged = (
        '<p class="muted" style="margin:0 0 .5rem">'
        + (
            bi('本版本未新增闭合编辑，沿用初始骨架序列。', 'No new edits were admitted; the input backbone sequence was retained.')
            if eo['entry_mode'] == 'C'
            else bi('本版本未新增闭合编辑，沿用 LGZ 序列。', 'No new edits were admitted; the LGZ sequence was retained.')
        )
        + '</p>'
        if auto and closed_count == 0 and not v.get('fallback_edits') else ''
    )

    chr_count = len(v_tracks)
    tot_bp = sum(c['length'] for c in v_tracks)
    tot_gaps = sum(
        1 for c in v_tracks for p in c['parts']
        if p['kind'] == 'gap' or _partial(p, suppressed_gids)
    )
    meta_bits = []
    if chr_count:
        meta_bits.append(bi(f'{chr_count} 条染色体', f'{chr_count} chrs'))
        meta_bits.append(bi(f'总长 {fmt_bp_short(tot_bp)}', f'total {fmt_bp_short(tot_bp)}'))
        if auto and closed_count:
            meta_bits.append(f'<span class="final-closed-stat">{bi(f"精修闭合 {closed_count}", f"{closed_count} closed")}</span>')
        meta_bits.append(bi(f'剩余 {tot_gaps} Gap', f'{tot_gaps} gaps') if auto else bi(f'{tot_gaps} Gap', f'{tot_gaps} gaps'))
    if v.get('fallback_edits'):
        ng = sum('start0' in e for e in v['fallback_edits'])
        nt = len(v['fallback_edits']) - ng
        meta_bits.append(bi(f'已接受占位：补洞 {ng}，端粒 {nt}', f'Accepted fallbacks: {ng} gap, {nt} terminal'))
    chr_lbl = ' · '.join(meta_bits)
    toolbar = (
        '<div class="story-toolbar">'
        f'<div class="final-meta">{chr_lbl}</div>'
        f'<div class="legend-row" style="margin:0">{"".join(legend_bits)}</div></div>'
    )

    if v['tracks']:
        zbtn = zoom_button(f"{num} 最终路径 · 放大视图", f"{num} Final Path · Enlarged view")
        tracks = (
            '<div class="final-frame" data-zoom-frame="1">' + ruler
            + '<div class="final-preview-list">' + ''.join(_row(c, domain, refs.get(c['chr']), idx, colors, tool_disp, suppressed_gids) for c in v_tracks) + '</div>'
            + zbtn + '</div>'
        )
    else:
        tracks = '<p class="muted">' + bi('已验证 FASTA，未取得可核对的完整片段坐标，不绘制推测路径。', 'FASTA verified; a complete segment track is unavailable in this record.') + '</p>'
    if v.get('geometry_note') == 'source_extents_unverified':
        tracks = '<p class="muted">' + bi('来源 ctg 总长未通过核对，只绘制已采用的区间。', 'Source contig lengths were not verified; only adopted intervals are drawn.') + '</p>' + tracks

    if eo['entry_mode'] == 'C':
        sub_zh = f"初始骨架 + {tool_disp}" if is_refined_tool else "初始骨架直通基线"
        sub_en = f"Input Backbone + {tool_disp}" if is_refined_tool else "Input Backbone Baseline"
    elif eo['entry_mode'] == 'B':
        sub_zh = f"自备骨架 Q0 → LGZ + {tool_disp}" if is_refined_tool else "自备骨架 Q0 → LGZ 精修基线"
        sub_en = f"User Backbone Q0 → LGZ + {tool_disp}" if is_refined_tool else "User Backbone Q0 → LGZ Baseline"
    else:
        sub_zh = f"LGZ + {tool_disp}" if is_refined_tool else ("LGZ 基线（0 Gap）" if auto else "LGZ 自动构建")
        sub_en = f"LGZ + {tool_disp}" if is_refined_tool else ("LGZ baseline (0 gaps)" if auto else "LGZ-only")
    views = toolbar + tracks
    if not eo['is_user_backbone'] and any(c.get('bands') and refs.get(c['chr']) for c in v_tracks):
        decisions = (tool_rec or {}).get('gap_decisions') or {}
        closed = {chrom: sum(decisions.get(g, {}).get('state') == 'closed' for g in gids)
                  for chrom, gids in ids.items()} if decisions else {}
        synteny = _synteny_view(num, v_tracks, refs, domain, colors, idx, suppressed_gids, closed,
                                dataset_keys, chr_lbl)
        views = (
            SYNTENY_STYLE + '<div data-evo-root="1"><div class="stage-tabs">'
            '<button type="button" class="stage-tab is-active" data-stage-btn="0" data-stage-target="final-synteny">'
            + bi('Ref 共线视图', 'Ref Synteny') + '</button>'
            '<button type="button" class="stage-tab" data-stage-btn="1" data-stage-target="final-tracks">'
            + bi('来源轨道详情', 'Source Tracks') + '</button></div>'
            f'<div class="final-view-panel" data-stage-panel="final-synteny" data-version-panel="final-synteny">{synteny}</div>'
            f'<div class="final-view-panel is-hidden" data-stage-panel="final-tracks" data-version-panel="final-tracks">{views}</div></div>'
        )
    body = STYLE + '<div class="final-version">' + unchanged + views + '</div>' + SCRIPT
    return section('final-path', num, '最终路径', 'Final Path', body,
                   sub_zh=sub_zh, sub_en=sub_en, right=head_path)


SYNTENY_STYLE = '''<style>
.final-syn-frame{position:relative;border:1px solid var(--border-subtle);border-radius:var(--radius);background:var(--surface-panel);overflow:hidden;padding-bottom:2.3rem}
.final-syn-axis,.final-syn-row{display:grid;grid-template-columns:190px 38px minmax(0,1fr);align-items:center;gap:.65rem;padding:.68rem .85rem;border-bottom:1px solid var(--border-subtle)}
.final-syn-axis{padding-block:.5rem;background:var(--surface-subtle);color:var(--text-secondary);font-size:.76rem;font-weight:600}
.final-syn-row:hover{background:var(--surface-subtle)}
.final-syn-meta{display:flex;align-items:center;flex-wrap:wrap;gap:.25rem .4rem;font-size:.85rem;overflow-wrap:anywhere;font-variant-numeric:tabular-nums}
.final-syn-meta small{flex-basis:100%;color:var(--text-muted);font-size:.72rem}
.final-syn-pill{padding:.12rem .38rem;border-radius:1rem;font-size:.7rem;line-height:1.3;font-weight:600;color:var(--gen-gap);background:var(--surface-subtle);border:1px solid var(--border-subtle)}
.final-syn-pill.is-clean{color:var(--tone-ok-ink);background:var(--tone-ok-bg);border-color:var(--tone-ok-line)}
.final-syn-roles{display:flex;flex-direction:column;justify-content:space-between;height:56px;text-align:right;color:var(--text-muted);font:600 .7rem/14px var(--font-mono)}
.final-syn-rails{overflow:hidden;background-image:linear-gradient(to right,var(--border-subtle) 1px,transparent 1px);background-size:25% 100%}
.final-syn-rail{position:relative;height:14px}
.final-syn-rails .final-syn-rail .preview-part{height:100%;top:0;min-width:1px}
.final-syn-rail .ref,.final-syn-ref{background:var(--ctg-ref-fill);box-shadow:inset 0 0 0 1px var(--ctg-ref-stroke)}
.final-syn-rails .final-syn-rail .ref-gap{min-width:4px;background:repeating-linear-gradient(135deg,var(--border-strong) 0 1.5px,var(--surface-panel) 1.5px 3.5px)}
.final-syn-source{box-shadow:inset 0 0 0 .6px var(--surface-panel)}
.final-syn-patch{background:var(--gen-closed)}
.final-syn-gap{background:repeating-linear-gradient(135deg,var(--gen-gap) 0 1.5px,var(--gen-unfilled) 1.5px 4px);box-shadow:inset 0 0 0 1px var(--gen-gap)}
.final-syn-rails .final-syn-rail :is(.final-syn-gap,.final-syn-patch){min-width:5px;z-index:2}
.final-syn-rail button:is(:hover,:focus-visible){filter:brightness(1.15);outline:2px solid var(--brand);outline-offset:-2px;z-index:3}
.final-syn-bands{display:block;width:100%;height:28px;fill:var(--brand);fill-opacity:.22}
.final-syn-bands .is-inv{fill:var(--gen-gap);fill-opacity:.58}
.final-syn-bands polygon:hover{fill-opacity:.84}
.final-syn-key{background:var(--brand);opacity:.55;transform:skewX(-18deg)}
.final-syn-key.is-inv{background:var(--gen-gap);opacity:1;transform:skewX(18deg)}
.story-zoom-stage .final-syn-frame{border:0;border-radius:0;overflow:visible;padding-bottom:0;width:calc(100% * var(--chart-scale, 1))}
.story-zoom-stage .final-syn-axis{position:sticky;top:0;z-index:6}
.story-zoom-stage .final-syn-meta,.story-zoom-stage .final-syn-axis>:first-child{position:sticky;left:0;z-index:5;background:var(--surface-panel);padding:.4rem}
@media(max-width:760px){.final-syn-axis,.final-syn-row{grid-template-columns:108px 34px minmax(0,1fr);gap:.4rem;padding-inline:.55rem}}
</style>'''


STYLE = '''<style>
#final-path .panel-head{align-items:center;flex-wrap:nowrap;gap:.65rem 1rem}
#final-path .panel-head h2{flex-shrink:0}
#final-path .panel-head-right{flex:1 1 auto;min-width:0;justify-content:flex-end}
.final-head-fasta{display:inline-flex;align-items:center;gap:.38rem;min-width:0;max-width:100%;padding:.16rem .22rem .16rem .5rem;border:1px solid var(--border-subtle);border-radius:var(--radius-sm);background:var(--surface-subtle)}
.final-head-lbl{font:600 .72rem/1 var(--font-mono);letter-spacing:.02em;color:var(--text-muted);white-space:nowrap;flex-shrink:0}
.final-head-code{min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;padding:.12rem .34rem;background:var(--surface-panel);border:1px solid var(--border-subtle);border-radius:3px;font-size:.76rem;color:var(--text-primary)}
.final-head-fasta .copy-btn{padding:.18rem .52rem;border-color:var(--tone-ok-line);background:var(--tone-ok-bg);color:var(--tone-ok-ink);font-weight:600;font-size:.74rem;flex-shrink:0}
.final-head-fasta .copy-btn:hover{filter:brightness(.97)}
.final-meta{display:inline-flex;align-items:baseline;gap:.35rem;flex-wrap:wrap;font-size:.82rem;color:var(--text-secondary);font-variant-numeric:tabular-nums}
.final-closed-stat{color:var(--gen-closed);font-weight:600}
.final-frame{position:relative;border:1px solid var(--border-subtle);border-radius:var(--radius);background:var(--surface-panel);overflow:hidden;padding-bottom:2.3rem}
.final-frame.is-no-zoom{padding-bottom:0}
.final-axis,.final-preview-row>summary,.preview-detail-row{display:grid;grid-template-columns:168px minmax(0,1fr);align-items:center;gap:.75rem}
.final-axis{padding:.52rem .85rem .44rem;background:var(--surface-subtle);border-bottom:1px solid var(--border-subtle);color:var(--text-secondary);font-size:.78rem;font-weight:600}
.final-axis .story-ruler{font-weight:500;color:var(--text-muted);font-size:.75rem}
.final-preview-list{border-bottom:0}
.final-preview-row{border-bottom:1px solid var(--border-subtle)}
.final-preview-row:last-child{border-bottom:0}
.final-preview-row>summary{cursor:pointer;list-style:none;padding:.44rem .85rem;min-height:2.2rem;transition:background .12s}
.final-preview-row>summary::-webkit-details-marker{display:none}
.final-preview-row>summary:hover,.final-preview-row[open]>summary{background:var(--surface-subtle)}
.preview-heading{display:flex;align-items:baseline;justify-content:space-between;gap:.35rem;min-width:0;white-space:nowrap;overflow:hidden}
.preview-chr-name{display:inline-flex;align-items:center;gap:.36rem;font:600 .85rem/1.25 var(--font-mono);color:var(--text-primary);overflow:hidden;text-overflow:ellipsis}
.preview-chr-name::before{content:'▸';font-size:10px;color:var(--text-muted);flex-shrink:0}
.final-preview-row[open]>summary .preview-chr-name::before{content:'▾'}
.preview-chr-len{color:var(--text-muted);font-size:.75rem;font-variant-numeric:tabular-nums;flex-shrink:0}
.preview-rail{position:relative;display:block;height:22px;min-width:0;background-image:linear-gradient(to right,var(--border-subtle) 1px,transparent 1px);background-size:25% 100%}
.preview-part{position:absolute;display:block;top:3px;height:16px;border:0;padding:0;border-radius:2px}
.preview-part.has-lbl{container-type:inline-size}
.preview-part-txt{display:none;position:absolute;inset:0;padding:0 5px;font:500 10.5px/16px var(--font-mono);color:rgba(255,255,255,.94);text-shadow:0 1px 1px rgba(15,23,42,.24);white-space:nowrap;overflow:hidden;text-overflow:clip;text-align:left;pointer-events:none}
@container (min-width:52px){.preview-part-txt{display:block}}
.preview-part.adopted{min-width:6px;z-index:1;box-shadow:inset 0 0 0 .8px rgba(255,255,255,.42)}
.preview-part.ref-body{background:var(--ctg-ref-fill);box-shadow:inset 0 0 0 1px var(--ctg-ref-stroke);height:12px;top:5px;opacity:1}
.preview-part.source-body{opacity:.2;height:16px;top:3px;box-shadow:inset 0 0 0 1px rgba(15,23,42,.18)}
.preview-part.path-gap{min-width:5px;background:repeating-linear-gradient(135deg,var(--border-strong) 0 1.5px,var(--surface-panel) 1.5px 3.5px);box-shadow:inset 0 0 0 1px var(--border-strong);z-index:2}
.preview-part:is(button){cursor:pointer}
.preview-part.refined{min-width:6px;height:16px;top:3px;box-shadow:inset 0 0 0 1px rgba(255,255,255,.55),0 0 0 1px var(--gen-closed);z-index:3}
.preview-part.refined:hover{filter:brightness(1.06)}
.preview-part[data-story-open]::after{content:"";position:absolute;left:50%;top:50%;transform:translate(-50%,-50%);width:max(100%,14px);height:max(100%,18px)}
.preview-expanded{padding:.4rem .85rem .55rem;border-top:1px dashed var(--border-subtle);background:var(--surface-subtle)}
.preview-detail-row{font-size:.78rem;color:var(--text-secondary);min-height:1.65rem}
.preview-track-lbl{display:inline-flex;align-items:center;padding-left:.85rem;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.story-zoom-stage .final-frame{border:0;border-radius:0;padding-bottom:0;overflow:visible;min-width:100%;width:calc(100% * var(--chart-scale, 1))}
.story-zoom-stage .final-axis,.story-zoom-stage .final-preview-row>summary,.story-zoom-stage .preview-detail-row{grid-template-columns:196px minmax(0,1fr);gap:0;padding:0;align-items:stretch}
.story-zoom-stage .final-axis{position:sticky;top:0;z-index:8;background:var(--surface-subtle)}
.story-zoom-stage .final-axis>:first-child{position:sticky;left:0;z-index:9;background:var(--surface-subtle);padding:.55rem .7rem .45rem 1rem;border-right:1px solid var(--border-subtle);box-shadow:4px 0 8px -4px rgba(15,23,42,.12);display:flex;align-items:center}
.story-zoom-stage .final-axis .story-ruler{margin:.55rem 1rem .45rem .8rem;min-width:0}
.story-zoom-stage .preview-heading{position:sticky;left:0;z-index:5;background:var(--surface-panel);padding:.62rem .7rem .62rem 1rem;border-right:1px solid var(--border-subtle);box-shadow:4px 0 8px -4px rgba(15,23,42,.12);align-items:center}
.story-zoom-stage .final-preview-row>summary:hover .preview-heading,.story-zoom-stage .final-preview-row[open]>summary .preview-heading{background:var(--surface-subtle)}
.story-zoom-stage .preview-expanded{padding:0}
.story-zoom-stage .preview-track-lbl{position:sticky;left:0;z-index:5;background:var(--surface-subtle);padding:.35rem .7rem .35rem 1.4rem;border-right:1px solid var(--border-subtle);box-shadow:4px 0 8px -4px rgba(15,23,42,.12)}
.story-zoom-stage .preview-rail{margin:.5rem 1rem .5rem .8rem;height:24px;z-index:1}
.story-zoom-stage .preview-expanded .preview-rail{margin:.25rem 1rem .25rem .8rem}
.story-zoom-stage .preview-part{top:3px;height:18px}
.story-zoom-stage .preview-part-txt{font-size:11px;line-height:18px}
.story-zoom-stage .preview-part.adopted{min-width:7px}
.story-zoom-stage .preview-part.path-gap{min-width:6px}
.story-zoom-stage .preview-part.ref-body{height:14px;top:5px}
.story-zoom-stage .preview-part.refined{height:18px;top:3px;min-width:7px}
@media (max-width:760px){
  #final-path .panel-head{flex-wrap:wrap}
  #final-path .panel-head-right{justify-content:flex-start;flex-basis:100%}
  .final-axis,.final-preview-row>summary,.preview-detail-row{grid-template-columns:108px minmax(0,1fr);gap:.45rem;padding-left:.65rem;padding-right:.65rem}
  .preview-expanded{padding:.35rem .65rem .45rem}
  .preview-chr-name{font-size:.79rem}
  .preview-chr-len{font-size:.71rem}
  .preview-track-lbl{padding-left:.4rem}
  .story-zoom-stage .final-axis,.story-zoom-stage .final-preview-row>summary,.story-zoom-stage .preview-detail-row{grid-template-columns:136px minmax(0,1fr);gap:0;padding:0}
}
</style>'''
SCRIPT = '''<script data-cgat-ui="1">(()=>{const card=document.getElementById('final-path');if(card)card.addEventListener('click',e=>{if(e.target.closest('summary [data-story-open]'))e.preventDefault()})})();</script>'''
