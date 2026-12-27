"""Compact 07: unified refinement card — single-row tool tabs, 14px chromosome tracks, icon matrix, shared inspector."""
import json
from collections import defaultdict

try:
    from render_path_story import section, zoom_button
    from render_refinement_report import bi, esc, fmt_bp_short
    from report_gap_story import NAMES, tool_order
except ModuleNotFoundError:
    from .render_path_story import section, zoom_button
    from .render_refinement_report import bi, esc, fmt_bp_short
    from .report_gap_story import NAMES, tool_order


def gap_card(vm):
    ref = vm['refinement_summary']
    tools = sorted(ref['tools'], key=lambda r: tool_order(r['tool']))
    if not tools:
        return ''
    groups = defaultdict(list)
    lengths = {r['chromosome']: r['length_bp'] for r in vm['lgz_summary']['chromosomes']}
    lengths.update(ref.get('baseline_lengths', {}))
    for g in ref.get('original_loci', []):
        groups[g['chromosome']].append(g)
    lgz_sum = vm.get('lgz_summary') or {}
    ds_colors = {d['name']: i % 6 for i, d in enumerate((lgz_sum.get('inputs') or {}).get('assemblies') or []) if d.get('name')}
    q3_tracks = {t['chr']: t for t in (((lgz_sum.get('stage_paths') or {}).get('q3') or {}).get('tracks') or []) if t.get('chr')}
    ctg_pool = []
    ctg_idx = {}

    def _intern_ctg(ds, nm):
        if not ds and not nm:
            return -1
        lbl = f"{ds}/{nm}" if ds and nm else (nm or ds)
        col = ds_colors.get(ds, 0)
        key = (lbl, col)
        if key not in ctg_idx:
            ctg_idx[key] = len(ctg_pool)
            ctg_pool.append([lbl, col])
        return ctg_idx[key]

    def _gap_flanks(chrom_name, ga, gb):
        tr = q3_tracks.get(chrom_name)
        if not tr:
            return None
        li = ri = -1
        for p in tr.get('parts') or ():
            if p.get('kind') != 'source':
                continue
            if p['start'] < ga and p['end'] >= max(0, ga - 5000):
                li = _intern_ctg(p.get('dataset'), p.get('name'))
            if p['end'] > gb and p['start'] <= gb + 5000 and ri == -1:
                ri = _intern_ctg(p.get('dataset'), p.get('name'))
        return [li, ri] if (li != -1 or ri != -1) else None

    payload = {'tools': [[NAMES.get(t['tool'], t['tool']), t['status'], t.get('degap_global_href') if t['tool'] == 'degap' else None] for t in tools], 'chr': []}
    max_len = 1
    seen_states = set()
    has_gate_rejected = False
    for name, rows in groups.items():
        data = []
        for g in rows:
            gid = g['gap_id']
            attempts = []
            for t in tools:
                d = t.get('gap_decisions', {}).get(gid)
                if not t['publication_verified'] or not d:
                    attempts.append(['unknown'])
                    seen_states.add('unknown')
                    continue
                st_code = 'retained' if d['state'] == 'partial' else d['state']
                seen_states.add(st_code)
                if st_code == 'retained' and any(
                    isinstance(c, dict) and (c.get('reason') == 'suspect_tandem_repeat_collapse' or c.get('collapse'))
                    for c in (d.get('candidates') or ())
                ):
                    has_gate_rejected = True
                item = [st_code]
                degap_jobs = t.get('degap_jobs_by_gap', {}).get(gid, []) if t['tool'] == 'degap' else []
                if d.get('edits') or d.get('candidates') or d.get('incomplete') or degap_jobs:
                    item.extend([d['edits'], d['candidates'], d['incomplete'], d['residual_n_bp'], degap_jobs])
                attempts.append(item)
            flk = _gap_flanks(name, g['start'], g['end'])
            data.append([gid, g['start'], g['end'], attempts, flk] if flk else [gid, g['start'], g['end'], attempts])
        length = lengths.get(name)
        valid_len = length if type(length) is int and length >= max(g[2] for g in data) else None
        if valid_len:
            max_len = max(max_len, valid_len)
        payload['chr'].append([name, valid_len, data])
    if ctg_pool:
        payload['ctgs'] = ctg_pool
    total = ref['gap_matrix']['total_gap_count']
    # No HTML per gap/tool panel: very large denominators retain every locus.
    data = (json.dumps(payload, ensure_ascii=False, separators=(',', ':'))
            .replace('&', '\\u0026').replace('<', '\\u003c').replace('>', '\\u003e')
            .replace('\u2028', '\\u2028').replace('\u2029', '\\u2029'))
    note = (bi('本批未记录有效的原始 gap 分母。', 'No valid original gap denominator for this batch.') if total is None else
            bi(f'{total:,} 个原始 Gap · {len(tools)} 个工具', f'{total:,} original gaps · {len(tools)} tools'))
    if total and 'original_loci' not in ref:
        return section('auto-refinement', '07a', 'Gap 精修', 'Gap Refinement',
                       '<p class="muted">' + note + ' · ' + bi('旧报告只保存了预览，不绘制推测的位点。', 'Only a preview was recorded; a complete locus map is unavailable.') + '</p>',
                       sub_zh='q3 → Gap', sub_en='q3 → Gap')

    degap_href = next((t.get('degap_global_href') for t in tools if t['tool'] == 'degap' and t.get('degap_global_href')), None)
    degap_top_link = (
        f'<a class="refine-ext-link" href="{esc(degap_href)}" target="_blank" rel="noopener noreferrer">'
        + bi('DEGAP (GapFiller) 报告 ↗', 'DEGAP (GapFiller) report ↗') + '</a>'
    ) if degap_href else ''

    view_switch = (
        '<div class="refine-view-switch" role="group" aria-label="View mode">'
        '<button type="button" data-gap-view="track" aria-pressed="true">' + bi('分布图', 'Tracks') + '</button>'
        '<button type="button" data-gap-view="matrix" aria-pressed="false">' + bi('对比表', 'Matrix') + '</button>'
        '</div>'
    ) if payload['chr'] else ''

    top_bar = (
        '<div class="refine-bar">'
        '<div class="refine-bar-left">'
        '<div class="refine-tabs" data-gap-tool-tabs></div>'
        '<span class="refine-matrix-lbl" data-gap-matrix-lbl hidden>' + bi('跨工具逐位点对比（点击图标查看详情）', 'Cross-tool comparison (click any icon for details)') + '</span>'
        '</div>'
        '<div class="refine-bar-right">' + degap_top_link + view_switch + '</div>'
        '</div>'
    )

    legend_bits = [
        '<span class="legend-item" data-legend-track><i class="gap-key is-chr"></i>' + bi('LGZ 序列', 'LGZ track') + '</span>',
        '<span class="legend-item"><i class="gap-key is-closed"></i>' + bi('已闭合', 'Closed') + '</span>',
        '<span class="legend-item"><i class="gap-key is-retained"></i>' + bi('未闭合', 'Unclosed') + '</span>',
    ]
    if has_gate_rejected:
        legend_bits.append('<span class="legend-item"><i class="gap-key is-gate-rejected"></i>' + bi('门禁拦截·重复滑移', 'Gate rejected') + '</span>')
    if 'unknown' in seen_states:
        legend_bits.append('<span class="legend-item"><i class="gap-key is-unknown"></i>' + bi('未验证', 'Unverified') + '</span>')
    legend_row = (
        '<div class="refine-legend">'
        '<div class="legend-row" style="margin:0">' + ''.join(legend_bits) + '</div>'
        '<span class="refine-hint" data-legend-track>' + bi('点击位点查看比对证据', 'Click locus for evidence') + '</span>'
        '</div>'
    ) if payload['chr'] else ''

    ruler = (
        '<div class="gap-axis"><span>' + bi('染色体', 'Chromosome') + '</span><span class="story-ruler">'
        + ''.join(f'<span>{esc(fmt_bp_short(round(max_len * i / 4)))}</span>' for i in range(5))
        + '</span></div>'
    ) if payload['chr'] else ''
    zbtn = zoom_button('07a Gap 精修 · 放大视图', '07a Gap Refinement · Enlarged view') if payload['chr'] else ''
    track_view = (
        '<div class="gap-frame" data-zoom-frame="1" data-gap-panel="track">'
        + ruler + '<div data-gap-rows></div>' + zbtn + '</div>'
    )
    matrix_view = '<div class="gap-matrix-wrap" data-gap-panel="matrix" hidden></div>'

    body = (
        '<div id="auto-gap-story">'
        + top_bar + legend_row + track_view + matrix_view
        + '<noscript>' + bi('启用 JavaScript 以查看每个原始 gap。', 'Enable JavaScript to inspect individual gaps.') + '</noscript>'
        '</div>'
        '<template id="auto-gap-inspector" data-title="Gap"><div data-gap-inspector></div></template>'
        '<template id="gap-svg-seed"><svg></svg></template>'
        '<script type="application/json" id="auto-gap-data">' + data + '</script>'
        + STYLE + SCRIPT
    )
    return section('auto-refinement', '07a', 'Gap 精修', 'Gap Refinement', body, sub_zh='q3 → Gap', sub_en='q3 → Gap', right=note)


STYLE = '''<style>
.refine-bar{display:flex;align-items:center;justify-content:space-between;gap:.55rem .85rem;flex-wrap:wrap;margin-bottom:.55rem}
.refine-bar-left{display:flex;align-items:center;gap:.45rem;flex-wrap:wrap;min-width:0}
.refine-bar-right{display:inline-flex;align-items:center;gap:.5rem;flex-wrap:wrap;margin-left:auto}
.refine-tabs{display:inline-flex;align-items:center;gap:.35rem;flex-wrap:wrap}
.refine-tabs[hidden],.refine-matrix-lbl[hidden]{display:none}
.refine-tab{display:inline-flex;align-items:center;gap:.4rem;padding:4px 10px;border:1px solid var(--border-subtle);border-radius:999px;background:var(--surface-subtle);color:var(--text-secondary);font-family:var(--font-sans);font-size:var(--text-sm);font-weight:500;line-height:1.3;cursor:pointer;transition:border-color .12s,background .12s,color .12s,box-shadow .12s}
.refine-tab:hover{border-color:var(--border-default);background:var(--surface-panel);color:var(--text-primary)}
.refine-tab[aria-pressed="true"]{border-color:var(--brand);background:var(--surface-panel);color:var(--text-primary);font-weight:600;box-shadow:inset 0 0 0 1px var(--brand)}
.refine-tab-cnt{padding:0 6px;border-radius:999px;background:var(--surface-muted);color:var(--text-muted);font-family:var(--font-mono);font-size:var(--text-xs);font-weight:600;line-height:1.45;font-variant-numeric:tabular-nums}
.refine-tab-cnt.is-ok{background:var(--tone-ok-bg);color:var(--tone-ok-ink)}
.refine-tab-cnt.is-err{background:var(--tone-warn-bg);color:var(--tone-warn-ink)}
.refine-matrix-lbl{font-size:var(--text-sm);color:var(--text-muted)}
.refine-ext-link{display:inline-flex;align-items:center;padding:3px 9px;border-radius:999px;border:1px solid var(--tone-ok-line);background:var(--tone-ok-bg);color:var(--tone-ok-ink);font-size:var(--text-xs);font-weight:600;text-decoration:none;white-space:nowrap}
.refine-ext-link:hover{filter:brightness(.97);text-decoration:none}
.refine-view-switch{display:inline-flex;padding:2px;border:1px solid var(--border-default);border-radius:var(--radius-sm);background:var(--surface-subtle);gap:2px}
.refine-view-switch button{padding:3px 10px;border:0;border-radius:4px;background:transparent;color:var(--text-secondary);font-family:var(--font-sans);font-size:var(--text-xs);font-weight:500;line-height:1.3;cursor:pointer;transition:background .12s,color .12s}
.refine-view-switch button[aria-pressed="true"]{background:var(--surface-panel);color:var(--text-primary);font-weight:600;box-shadow:0 1px 2px rgba(15,23,42,.08)}
.refine-legend{display:flex;align-items:center;justify-content:space-between;gap:.45rem .85rem;flex-wrap:wrap;margin:0 0 .5rem}
.refine-hint{font-size:.75rem;color:var(--text-muted)}
.gap-key{display:inline-block;width:11px;height:8px;border-radius:2px;vertical-align:middle;flex-shrink:0}
.gap-key.is-chr{background:var(--ds-0)}
.gap-key.is-closed{background:var(--gen-closed)}
.gap-key.is-retained{background:repeating-linear-gradient(135deg,var(--border-strong) 0 1.5px,var(--surface-panel) 1.5px 3.5px);box-shadow:inset 0 0 0 1px var(--border-strong)}
.gap-key.is-gate-rejected{background:repeating-linear-gradient(135deg,var(--gen-rejected) 0 1.8px,var(--tone-warn-bg) 1.8px 4px);box-shadow:inset 0 0 0 1px var(--gen-rejected)}
.gap-key.is-unknown{background:var(--surface-muted);box-shadow:inset 0 0 0 1px var(--border-strong)}
.gap-dot{display:inline-block;width:9px;height:9px;border-radius:50%;flex-shrink:0}
.gap-dot.is-closed{background:var(--gen-closed)}
.gap-dot.is-retained{background:var(--surface-panel);border:1.8px solid var(--border-strong)}
.gap-dot.is-unknown{width:8px;height:2.5px;border-radius:1px;background:var(--border-strong)}
.gap-frame{position:relative;border:1px solid var(--border-subtle);border-radius:var(--radius);background:var(--surface-panel);overflow:hidden;padding-bottom:2.3rem}
.gap-frame[hidden],.gap-matrix-wrap[hidden]{display:none}
.gap-axis,.gap-row{display:grid;grid-template-columns:168px minmax(0,1fr);gap:.75rem;align-items:center}
.gap-axis{padding:.52rem .85rem .44rem;background:var(--surface-subtle);border-bottom:1px solid var(--border-subtle);color:var(--text-secondary);font-size:.78rem;font-weight:600}
.gap-axis .story-ruler{font-weight:500;color:var(--text-muted);font-size:.75rem}
.gap-row{border-bottom:1px solid var(--border-subtle);padding:.68rem .85rem;transition:background .12s}
.gap-row:last-child{border-bottom:0}
.gap-row:hover{background:var(--surface-subtle)}
.gap-chr-meta{min-width:0}
.gap-chr-head{display:flex;align-items:center;gap:.4rem;flex-wrap:wrap}
.gap-chr-meta b{font:600 .85rem/1.25 var(--font-mono);color:var(--text-primary);overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.gap-chr-pill{display:inline-flex;align-items:center;padding:1px 6px;border-radius:999px;font-size:.71rem;font-weight:500;font-variant-numeric:tabular-nums;border:1px solid var(--border-subtle);background:var(--surface-subtle);color:var(--text-muted);white-space:nowrap}
.gap-chr-pill.has-closed{border-color:var(--tone-ok-line);background:var(--tone-ok-bg);color:var(--tone-ok-ink);font-weight:600}
.gap-chr-meta small{display:block;margin-top:.14rem;font-size:.75rem;color:var(--text-muted);font-variant-numeric:tabular-nums}
.gap-track-box{min-width:0;padding:.24rem 0;background-image:linear-gradient(to right,var(--border-subtle) 1px,transparent 1px);background-size:25% 100%}
.gap-track{position:relative;height:14px;border-radius:2px;background:var(--ds-0);min-width:8px}
.gap-mark{position:absolute;top:0;height:14px;padding:0;border:0;border-radius:2px;cursor:pointer;transition:transform .1s,filter .1s}
.gap-mark::after{content:"";position:absolute;left:50%;top:50%;transform:translate(-50%,-50%);width:max(100%,16px);height:26px}
.gap-mark.st-closed{min-width:7px;top:-2px;height:18px;border-radius:2.5px;background:var(--gen-closed);box-shadow:0 0 0 1.5px var(--surface-panel);z-index:3}
.gap-mark.st-retained{min-width:6px;background:repeating-linear-gradient(135deg,var(--border-strong) 0 1.5px,var(--surface-panel) 1.5px 3.5px);box-shadow:inset 0 0 0 1px var(--border-strong),0 0 0 1px var(--surface-panel);z-index:2}
.gap-mark.is-gate-rejected{min-width:8px;top:-1px;height:16px;background:repeating-linear-gradient(135deg,var(--gen-rejected) 0 1.8px,var(--tone-warn-bg) 1.8px 4px);box-shadow:inset 0 0 0 1.2px var(--gen-rejected),0 0 0 1.5px var(--surface-panel);z-index:3}
.gap-mark.st-unknown{min-width:6px;background:var(--surface-muted);box-shadow:inset 0 0 0 1px var(--border-strong);z-index:2}
.gap-mark:hover{transform:scaleY(1.16);filter:brightness(1.06);z-index:5}
.gap-mark:focus-visible{outline:2px solid var(--focus-ring);outline-offset:1px;z-index:5}
.gap-matrix-wrap{border:1px solid var(--border-subtle);border-radius:var(--radius);background:var(--surface-panel);overflow-x:auto}
.gap-matrix-table{width:100%;border-collapse:collapse;font-size:.83rem;text-align:left}
.gap-matrix-table th,.gap-matrix-table td{padding:7px 12px;border-bottom:1px solid var(--border-subtle);vertical-align:middle}
.gap-matrix-table thead th{background:var(--surface-subtle);color:var(--text-secondary);font-size:.78rem;font-weight:600;white-space:nowrap}
.gap-matrix-table th.is-tool,.gap-matrix-table td.is-tool{text-align:center}
.gap-th-cnt{display:inline-block;margin-left:.32rem;padding:0 5px;border-radius:999px;background:var(--surface-muted);color:var(--text-muted);font:600 .7rem/1.4 var(--font-mono);font-variant-numeric:tabular-nums}
.gap-th-cnt.is-ok{background:var(--tone-ok-bg);color:var(--tone-ok-ink)}
.gap-matrix-table tbody tr:hover{background:var(--surface-subtle)}
.gap-matrix-table tbody tr:last-child>*{border-bottom:0}
.gap-matrix-chr{font:600 .82rem/1.25 var(--font-mono);color:var(--text-primary);white-space:nowrap}
.gap-matrix-pos{font:500 .79rem/1.25 var(--font-mono);color:var(--text-secondary);white-space:nowrap;font-variant-numeric:tabular-nums}
.gap-matrix-len{font-size:.75rem;color:var(--text-muted);margin-left:.4rem;font-variant-numeric:tabular-nums}
.gap-ico-btn{display:inline-grid;place-items:center;width:26px;height:26px;padding:0;border:1px solid transparent;border-radius:50%;background:transparent;cursor:pointer;transition:background .12s,border-color .12s,transform .1s}
.gap-ico-btn:hover{transform:scale(1.1);background:var(--brand-soft);border-color:var(--brand)}
.gap-ico-btn.st-closed{color:var(--gen-closed)}
.gap-ico-btn.st-retained{color:var(--border-strong)}
.gap-ico-btn.is-gate-rejected{width:auto;height:auto;padding:2px 7px;border-radius:999px;display:inline-flex;align-items:center;gap:4px;border:1px solid var(--tone-err-line);background:var(--tone-err-bg);color:var(--tone-err-ink);font-size:.71rem;font-weight:600;line-height:1.3;white-space:nowrap}
.gap-ico-btn.is-gate-rejected:hover{transform:none;filter:brightness(.97);background:var(--tone-err-bg);border-color:var(--gen-rejected)}
.gap-ico-btn.st-unknown{color:var(--text-muted)}
.gap-matrix-more{display:flex;justify-content:center;padding:.55rem;border-top:1px solid var(--border-subtle);background:var(--surface-subtle)}
.gap-matrix-more button{padding:4px 12px;border:1px solid var(--border-default);border-radius:var(--radius-sm);background:var(--surface-panel);color:var(--accent);font-family:var(--font-sans);font-size:var(--text-sm);font-weight:500;line-height:1.3;cursor:pointer}
.gap-info-sub{margin:0 0 .55rem;font-size:var(--text-sm);color:var(--text-secondary);font-variant-numeric:tabular-nums;display:flex;flex-wrap:wrap;align-items:center;gap:.35rem .75rem}
.gap-info-sub code{font-size:var(--text-xs)}
.gap-info-head{display:flex;align-items:center;justify-content:space-between;gap:.55rem;flex-wrap:wrap;padding-bottom:.65rem;margin-bottom:.65rem;border-bottom:1px solid var(--border-subtle)}
.gap-tools{display:flex;align-items:center;gap:.45rem;flex-wrap:wrap}
.gap-tools button,.gap-tools>span{display:inline-flex;align-items:center;gap:.38rem;border:1px solid var(--border-default);border-radius:6px;background:var(--surface-panel);color:var(--text-secondary);padding:.36rem .72rem;font-family:var(--font-sans);font-size:var(--text-sm);font-weight:600;line-height:1.25}
.gap-tools button{cursor:pointer;transition:border-color .12s,background .12s,color .12s}
.gap-tools button:hover{border-color:var(--border-strong);background:var(--surface-subtle);color:var(--text-primary)}
.gap-tools [aria-pressed=true]{border-color:var(--brand);background:var(--brand-soft);color:var(--brand);box-shadow:inset 0 0 0 1px var(--brand)}
.gap-tools [aria-pressed=true].st-closed{border-color:var(--gen-closed);background:var(--tone-ok-bg);color:var(--tone-ok-ink);box-shadow:inset 0 0 0 1px var(--gen-closed)}
.gap-degap-links{display:inline-flex;align-items:center;gap:.45rem;flex-wrap:wrap}
.gap-degap-links a{display:inline-flex;align-items:center;padding:.26rem .58rem;border-radius:var(--radius-sm);border:1px solid var(--tone-ok-line);background:var(--tone-ok-bg);color:var(--tone-ok-ink);font-size:.8rem;font-weight:600;text-decoration:none}
.gap-degap-links a:hover{filter:brightness(.97);text-decoration:none}
.gap-inspector-svg{display:block;width:100%;height:auto}
.gap-evidence{margin:.45rem 0}
.gap-qc-card{margin:.5rem 0;padding:.55rem .72rem;border:1px solid var(--border-subtle);border-radius:var(--radius-sm);background:var(--surface-subtle)}
.gap-qc-head{display:flex;align-items:baseline;justify-content:space-between;gap:.4rem .75rem;flex-wrap:wrap;margin-bottom:.38rem;font-size:.77rem;color:var(--text-secondary)}
.gap-qc-head strong{font-size:.79rem;color:var(--text-primary)}
.gap-qc-chips{display:flex;flex-wrap:wrap;gap:.35rem .45rem;align-items:center}
.gap-qc-chip{display:inline-flex;align-items:center;gap:.28rem;padding:.15rem .52rem;border-radius:999px;border:1px solid var(--border-default);background:var(--surface-panel);color:var(--text-secondary);font-size:.74rem;line-height:1.35;font-variant-numeric:tabular-nums}
.gap-qc-chip.is-ok{border-color:var(--tone-ok-line);background:var(--tone-ok-bg);color:var(--tone-ok-ink);font-weight:600}
.gap-qc-chip.is-warn{border-color:var(--tone-warn-line);background:var(--tone-warn-bg);color:var(--tone-warn-ink);font-weight:600}
.gap-qc-chip.is-err{border-color:var(--tone-err-line);background:var(--tone-err-bg);color:var(--tone-err-ink);font-weight:600}
.gap-qc-chip.is-info{border-color:var(--tone-info-line);background:var(--tone-info-bg);color:var(--tone-info-ink);font-weight:600}
.gap-gate-box{margin:.55rem 0;padding:.65rem .8rem;border:1px solid var(--tone-warn-line);border-left:3px solid var(--gen-patch);border-radius:var(--radius-sm);background:var(--tone-warn-bg);color:var(--text-primary)}
.gap-gate-box.is-collapse{border-color:var(--tone-err-line);border-left-color:var(--gen-rejected);background:var(--surface-subtle)}
.gap-gate-head{display:flex;align-items:center;justify-content:space-between;gap:.4rem .65rem;flex-wrap:wrap;margin-bottom:.38rem}
.gap-gate-title{display:inline-flex;align-items:center;gap:.4rem;flex-wrap:wrap;font-size:.82rem;font-weight:700;color:var(--text-primary)}
.gap-gate-code{font:500 .73rem/1.3 var(--font-mono);color:var(--text-secondary);background:var(--surface-muted);padding:.08rem .38rem;border-radius:3px}
.gap-gate-desc{margin:0 0 .45rem;font-size:.8rem;line-height:1.5;color:var(--text-secondary)}
.gap-collapse-kpis{display:flex;flex-wrap:wrap;gap:.38rem .45rem;margin:.45rem 0}
.gap-collapse-kpi{display:inline-flex;flex-direction:column;gap:.06rem;padding:.26rem .56rem;border-radius:var(--radius-sm);border:1px solid var(--border-default);background:var(--surface-panel);min-width:86px}
.gap-collapse-kpi.is-alert{border-color:var(--tone-err-line);background:var(--tone-err-bg)}
.gap-collapse-kpi.is-warn{border-color:var(--tone-warn-line);background:var(--tone-warn-bg)}
.gap-collapse-kpi small{font-size:.69rem;color:var(--text-muted);line-height:1.2}
.gap-collapse-kpi b{font-size:.79rem;color:var(--text-primary);font-weight:700;font-variant-numeric:tabular-nums;line-height:1.3}
.gap-collapse-kpi.is-alert b{color:var(--tone-err-ink)}
.gap-collapse-kpi.is-warn b{color:var(--tone-warn-ink)}
.gap-collapse-triggers{margin:.45rem 0;padding-left:1.05rem;display:flex;flex-direction:column;gap:.28rem;font-size:.78rem;line-height:1.45;color:var(--text-secondary)}
.gap-collapse-triggers li{overflow-wrap:anywhere}
.gap-trigger-tag{display:inline-flex;align-items:center;padding:.05rem .42rem;margin-right:.38rem;border-radius:999px;border:1px solid var(--tone-err-line);background:var(--tone-err-bg);color:var(--tone-err-ink);font-size:.71rem;font-weight:600;vertical-align:baseline}
.gap-mt-wrap{margin:0 0 .55rem;padding:.45rem .55rem .35rem;border:1px solid var(--border-subtle);border-radius:var(--radius-sm);background:var(--surface-panel)}
.gap-mt-head{display:flex;align-items:center;justify-content:space-between;gap:.45rem;flex-wrap:wrap;margin:0 0 .3rem;font-size:.75rem;color:var(--text-secondary)}
.gap-mt-head strong{font-size:.78rem;color:var(--text-primary)}
.gap-mt-svg{display:block;width:100%;height:auto}
.gap-mt-row{cursor:pointer}
.gap-mt-row:hover .gap-mt-row-bg{fill:var(--surface-subtle)}
.gap-kv-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(205px,1fr));gap:.5rem .75rem;margin:.55rem 0;padding:.6rem .75rem;border:1px solid var(--border-subtle);border-radius:var(--radius-sm);background:var(--surface-subtle)}
.gap-kv-item{display:flex;flex-direction:column;gap:.12rem;min-width:0}
.gap-kv-item small{font-size:.73rem;color:var(--text-muted);font-weight:500}
.gap-kv-item span{font-size:.81rem;color:var(--text-primary);font-weight:600;overflow-wrap:anywhere;font-variant-numeric:tabular-nums}
.gap-peer-list{display:inline-flex;flex-wrap:wrap;gap:.28rem .5rem;align-items:center}
.gap-peer-tag{display:inline-flex;align-items:center;gap:.28rem;padding:1px 6px;border-radius:999px;font-size:.73rem;font-weight:500;border:1px solid var(--border-subtle);background:var(--surface-panel);color:var(--text-secondary)}
.gap-peer-tag.is-closed{border-color:var(--tone-ok-line);background:var(--tone-ok-bg);color:var(--tone-ok-ink);font-weight:600}
.gap-delta-pill{display:inline-flex;align-items:center;padding:1px 7px;border-radius:999px;font:600 .74rem/1.35 var(--font-mono);background:var(--tone-info-bg);color:var(--tone-info-ink);border:1px solid var(--tone-info-line)}
.story-zoom-stage .gap-frame{border:0;border-radius:0;padding-bottom:0;overflow:visible;min-width:100%;width:calc(100% * var(--chart-scale, 1))}
.story-zoom-stage .gap-axis,.story-zoom-stage .gap-row{grid-template-columns:196px minmax(0,1fr);gap:0;padding:0;align-items:stretch}
.story-zoom-stage .gap-axis{position:sticky;top:0;z-index:8;background:var(--surface-subtle)}
.story-zoom-stage .gap-axis>:first-child{position:sticky;left:0;z-index:9;background:var(--surface-subtle);padding:.55rem .7rem .45rem 1rem;border-right:1px solid var(--border-subtle);box-shadow:4px 0 8px -4px rgba(15,23,42,.12);display:flex;align-items:center}
.story-zoom-stage .gap-axis .story-ruler{margin:.55rem 1rem .45rem .8rem;min-width:0}
.story-zoom-stage .gap-chr-meta{position:sticky;left:0;z-index:5;background:var(--surface-panel);padding:.85rem .7rem .85rem 1rem;border-right:1px solid var(--border-subtle);box-shadow:4px 0 8px -4px rgba(15,23,42,.12);display:flex;flex-direction:column;justify-content:center}
.story-zoom-stage .gap-row:hover .gap-chr-meta{background:var(--surface-subtle)}
.story-zoom-stage .gap-track-box{margin:.85rem 1rem .85rem .8rem;z-index:1;display:flex;align-items:center}
.story-zoom-stage .gap-track{height:18px}
.story-zoom-stage .gap-mark{height:18px}
.story-zoom-stage .gap-mark.st-closed{height:22px;top:-2px;min-width:8px}
.story-zoom-stage .gap-mark.st-retained,.story-zoom-stage .gap-mark.st-unknown{min-width:7px}
.story-zoom-stage .gap-mark.is-gate-rejected{height:20px;top:-1px;min-width:9px}
@media (max-width:760px){
  .gap-axis,.gap-row{grid-template-columns:108px minmax(0,1fr);gap:.45rem;padding-left:.65rem;padding-right:.65rem}
  .story-zoom-stage .gap-axis,.story-zoom-stage .gap-row{grid-template-columns:136px minmax(0,1fr);gap:0;padding:0}
}
</style>'''

SCRIPT = r'''<script data-cgat-ui="1" data-gap-story-ui="1">(()=>{
const card=document.getElementById('auto-gap-story'), info=card?JSON.parse(document.getElementById('auto-gap-data').textContent):{tools:[],chr:[]};
const tools=info.tools, chr=info.chr, tabsBox=card?.querySelector('[data-gap-tool-tabs]'), matrixLbl=card?.querySelector('[data-gap-matrix-lbl]'), rows=card?.querySelector('[data-gap-rows]'), matrixBox=card?.querySelector('[data-gap-panel="matrix"]'), trackBox=card?.querySelector('[data-gap-panel="track"]');
const node=(tag,cls,text)=>{const n=document.createElement(tag);if(cls)n.className=cls;if(text!==undefined)n.textContent=text;return n};
function bi(zh,en){const n=node('span');n.append(node('span','t-zh',zh),node('span','t-en',en));return n}
const fmt=n=>Number(n).toLocaleString('en-US');
const fmtShort=n=>{const v=Number(n);if(v>=1e6)return (v/1e6).toFixed(2)+' Mb';if(v>=1e3)return (v/1e3).toFixed(1)+' kb';return fmt(v)+' bp'};
const pos=s=>`${fmt(s[0]+1)}–${fmt(s[1])}`;
const states={closed:['●','已闭合','Closed'],retained:['○','未闭合','Unclosed'],unknown:['—','未验证','Unverified']};
const normState=c=>c==='partial'?'retained':c;
const reasons={suspect_tandem_repeat_collapse:['门禁判定为未证实的串联重复/卫星滑移坍塌（假阳性风险），保留原缺口。','Admission gate flagged an unverified tandem/satellite repeat slippage collapse (false-positive risk); original gap retained.'],repeat_slippage_unresolved_length:['重复区插入长度未定，保留原缺口', 'Repeat insertion length unresolved; original gap retained'],island_not_proven_trim_residual:['未证实为修剪残段', 'Clipped source remnant not established'],island_no_independent_consensus:['独立分子共识不足', 'Insufficient independent consensus'],island_locus_not_unique:['缺少全基因组唯一定位证据', 'Genome-wide unique placement not established'],missing_native_candidate:['原生结果缺少候选序列。','Native result lacked the candidate sequence.'],candidate_outside_native_attempt_or_missing:['该位点超出工具尝试范围或未产出候选序列。','Locus outside native attempt or no candidate emitted.'],conflicting_native_proposals:['同一位点存在多条冲突原生提案，未采纳。','Multiple conflicting native proposals overlapped this locus.'],flank_replacement_exceeds_policy_limit:['接缝侧翼替换长度超出安全上限，未采纳。','Junction flank replacement exceeded safety limit.'],incomplete_gap_kept_original:['候选仍含未闭合的残余 N 碱基，保留原 Gap。','Candidate still contained unresolved N bases; original gap retained.'],candidate_shorter_than_anchors:['候选短于侧翼锚点。','Candidate was shorter than a required flank anchor.'],native_anchors_do_not_reconstruct_baseline:['候选侧翼与原路径不一致。','The native flanks did not reproduce the baseline.'],native_junction_exterior_does_not_reconstruct_baseline:['接缝外围未与原路径吻合。','The junction exteriors did not match the baseline.'],native_integration_slice_disagrees_with_full_candidate:['取用片段与完整候选不一致。','The integration slice differed from the full candidate.'],unproven_native_overlap:['未能验证末端重叠。','The proposed overlap could not be verified.'],overlap_crosses_another_gap:['重叠区跨越了另一个 gap。','The overlap crossed another gap.'],candidate_has_no_filled_bases:['候选没有非 N 的填补碱基。','Candidate supplied no non-N bases.'],candidate_does_not_change_baseline:['候选与原路径相同。','Candidate did not change the baseline.'],native_anchor_absent:['候选中找不到对应的侧翼锚点。','The required flank anchor was absent.'],native_anchor_not_unique:['候选中的侧翼锚点不唯一。','The flank anchor was not unique in the candidate.'],gap_and_flank_cannot_be_separated:['无法将 gap 修改与已知侧翼可靠分开。','The gap edit could not be separated reliably from the known flank.'],native_change_not_bound_to_an_original_gap:['修改无法归属到原始 gap。','The change could not be bound to an original gap.'],projected_gap_unchanged:['候选投影到 gap 后没有改动。','The candidate projection did not change the gap.'],unanchored_partial_closure:['候选未同时锚定左右两翼（单侧局部填补或无桥接拼接），未采用。','Candidate was not anchored to both flanks (one-sided partial fill or unbridged join) and was not admitted.']};
const methodLabels={short_island_bridge:['共识序列替换已核实的短残段', 'Consensus replaced a verified short remnant'],exact_anchors_gap_repair:['双侧精确侧翼锚点核验闭合','Verified exact dual-flank anchor bridge'],exact_anchors_joint_repair:['跨相邻缺口双侧精确锚点联合闭合','Verified joint multi-gap exact-anchor bridge'],exact_anchors_gap_deletion:['双侧精确锚点紧邻接合（移除占位 N）','Exact flank abutment (placeholder Ns removed)'],exact_anchors_overlap_closure:['双侧锚点同源重叠去重无缝闭合','Homologous flank overlap deduplicated (gapless)'],sealed_family_overlap:['多源同源重叠封存核验闭合','Verified multi-source homologous overlap closure'],sealed_family_junction:['多源接缝局部重塑封存核验闭合','Verified sealed junction-repaired closure'],validated_native_trace:['原生序列回溯与双侧锚点一致性核验闭合','Validated native sequence trace & dual-flank verification'],composed_native_trace_insertions:['复合原生轨迹插入核验闭合','Verified composed native trace insertion']};
const methodShort={short_island_bridge:['短岛桥接','Short-island bridge'],exact_anchors_gap_repair:['双侧精确锚点','Exact dual anchors'],exact_anchors_joint_repair:['多缺口精确锚点','Joint exact anchors'],exact_anchors_gap_deletion:['紧邻接合','Exact abutment'],exact_anchors_overlap_closure:['重叠闭合','Overlap closure'],sealed_family_overlap:['多源重叠封存','Sealed overlap'],sealed_family_junction:['多源接缝封存','Sealed junction'],validated_native_trace:['原生轨迹核验','Native trace'],composed_native_trace_insertions:['复合原生轨迹','Composed trace']};
const reasonShort={suspect_tandem_repeat_collapse:['重复滑移/假阳性拦截','Repeat-collapse rejected'],repeat_slippage_unresolved_length:['重复滑移长度未定','Repeat slippage'],island_not_proven_trim_residual:['短残段未证实','Unproven remnant'],island_no_independent_consensus:['独立共识不足','Low consensus'],island_locus_not_unique:['定位非唯一','Non-unique locus'],incomplete_gap_kept_original:['仍含残余 N','Residual N'],unanchored_partial_closure:['单侧未锚定','Unanchored partial'],flank_replacement_exceeds_policy_limit:['侧翼替换超限','Flank limit exceeded'],native_anchors_do_not_reconstruct_baseline:['侧翼锚点失配','Anchor mismatch'],native_junction_exterior_does_not_reconstruct_baseline:['接缝外围失配','Exterior mismatch'],native_integration_slice_disagrees_with_full_candidate:['切片不一致','Slice mismatch'],unproven_native_overlap:['重叠未证实','Unproven overlap'],overlap_crosses_another_gap:['重叠跨另一缺口','Crosses gap'],conflicting_native_proposals:['多提案冲突','Conflicting proposals'],native_anchor_absent:['缺少侧翼锚点','Anchor absent'],native_anchor_not_unique:['侧翼锚点不唯一','Non-unique anchor'],gap_and_flank_cannot_be_separated:['缺口与侧翼不可分','Unseparable flank'],candidate_shorter_than_anchors:['候选短于锚点','Shorter than anchors'],candidate_has_no_filled_bases:['无有效填补碱基','No non-N fill'],candidate_does_not_change_baseline:['未改动基线','Unchanged'],projected_gap_unchanged:['投影无改动','Unchanged'],missing_native_candidate:['缺少原生候选','Missing candidate'],candidate_outside_native_attempt_or_missing:['超出尝试范围','Outside attempt'],native_change_not_bound_to_an_original_gap:['未绑定原缺口','Unbound change']};
const collapseTriggers={intrinsic_str_or_low_complexity:['低复杂度 / STR 重复','Low-complexity / STR repeat'],intrinsic_tandem_periodicity:['内部串联周期重复','Intrinsic tandem periodicity'],shared_motif_tandem_flank_slippage:['侧翼共享重复基序滑移','Shared-motif flank slippage'],macro_satellite_tandem_slippage:['宏卫星周期滑移坍塌','Macro-satellite tandem slippage']};
const fmtPct=v=>(typeof v==='number'&&Number.isFinite(v))?(v*100).toFixed(1)+'%':null;
let colSvgSeq=0;
function svgBiText(atts,zh,en){
  const t=svgEl('text',atts);
  t.append(svgEl('tspan',{class:'t-zh'},zh),svgEl('tspan',{class:'t-en'},en));
  return t;
}
function collapseEff(col){
  const fillLen=typeof col.fill_length_bp==='number'?col.fill_length_bp:null;
  const trigs=Array.isArray(col.triggers)?col.triggers:[];
  const isMacro=typeof col.macro_period==='number'&&col.macro_period>0&&(!trigs.length||trigs.includes('macro_satellite_tandem_slippage'));
  const period=isMacro?col.macro_period:(typeof col.dominant_period==='number'&&col.dominant_period>0?col.dominant_period:null);
  const copies=(isMacro&&typeof col.macro_copies==='number'&&col.macro_copies>0)?col.macro_copies:((fillLen&&period)?+(fillLen/period).toFixed(1):null);
  const ident=(isMacro&&typeof col.macro_match_fraction==='number'&&col.macro_match_fraction>0)?col.macro_match_fraction:(typeof col.period_identity==='number'?col.period_identity:null);
  return {fillLen,isMacro,period,copies,ident};
}
function collapseCand(att){
  const cands=att&&att[2]||[];
  return cands.find(c=>c&&(c.collapse||c.reason==='suspect_tandem_repeat_collapse'))||null;
}
function periodCopyPill(col){
  if(!col)return '';
  const {fillLen,period,copies}=collapseEff(col);
  const cFmt=copies!=null?(Math.abs(copies-Math.round(copies))<0.05?String(Math.round(copies)):copies.toFixed(1)):null;
  if(period&&cFmt)return `${fmt(period)} bp ×${cFmt}`;
  if(period)return `${fmt(period)} bp`;
  if(fillLen!=null)return `${fmt(fillLen)} bp`;
  return '';
}
function flankSummaryText(col){
  const lf=col.left_flank, rf=col.right_flank;
  const side=(f,lbl)=>{
    if(!f)return [lbl+' 未记录',lbl+' N/A'];
    const s15=fmtPct(f.shared_15mer_fraction), s5=fmtPct(f.shared_5mer_fraction);
    const frac=s15||s5;
    if(f.shares_motif)return [lbl+' 共享重复'+(frac?' ('+frac+')':''),lbl+' shared'+(frac?' ('+frac+')':'')];
    if(f.repetitive)return [lbl+' 重复侧翼'+(frac?' ('+frac+')':''),lbl+' repetitive'+(frac?' ('+frac+')':'')];
    return [lbl+' 正常',lbl+' unique'];
  };
  if(!lf&&!rf){
    const f15=(typeof col.flank_shared_15mer_fraction==='number'&&col.flank_shared_15mer_fraction>0)?fmtPct(col.flank_shared_15mer_fraction):null;
    if(f15)return [`侧翼共享 15-mer ${f15}`,`Flank shared 15-mer ${f15}`];
    if(typeof col.shared_motif_flanks==='number')return [`${col.shared_motif_flanks}/2 侧翼共享基序`,`${col.shared_motif_flanks}/2 flanks share motif`];
    return null;
  }
  const l=side(lf,'L'), r=side(rf,'R');
  return [l[0]+' · '+r[0], l[1]+' · '+r[1]];
}
function triggerExplain(code,col){
  const {period,copies,ident}=collapseEff(col);
  const pTxt=period?`${fmt(period)} bp`:'';
  const cTxt=copies!=null?`~${copies.toFixed(1)}`:'';
  const iTxt=fmtPct(ident)||'';
  const f15=(typeof col.flank_shared_15mer_fraction==='number'&&col.flank_shared_15mer_fraction>0)?fmtPct(col.flank_shared_15mer_fraction):null;
  if(code==='macro_satellite_tandem_slippage'){
    const detZh=[cTxt?cTxt+' 拷贝':'',iTxt?'自相似 '+iTxt:''].filter(Boolean).join('，');
    const detEn=[cTxt?cTxt+' copies':'',iTxt?iTxt+' self-identity':''].filter(Boolean).join(', ');
    return [
      `检测到${pTxt?' '+pTxt+' ':''}宏卫星周期重复${detZh?'（'+detZh+'）':''}，且与邻近侧翼共享高比例重复 15-mer${f15?'（'+f15+'）':''}，缺少独立多分子认证，存在拷贝数滑移假阳性风险。`,
      `Detected${pTxt?' '+pTxt:''} macro-satellite tandem periodicity${detEn?' ('+detEn+')':''} sharing high repeat 15-mer overlap${f15?' ('+f15+')':''} with adjacent flank(s) without independent multi-molecule certification; high copy-number slippage false-positive risk.`
    ];
  }
  if(code==='intrinsic_tandem_periodicity'){
    const dp=col.dominant_period?`${fmt(col.dominant_period)} bp`:pTxt;
    const pi=fmtPct(col.period_identity)||iTxt;
    return [
      `填补序列呈${dp?' '+dp+' ':''}内部串联周期重复${pi?'（周期自相似 '+pi+'）':''}，缺少独立跨越分子认证，易发生串联拷贝数坍塌或扩增滑移。`,
      `Fill sequence exhibits strong${dp?' '+dp:''} internal tandem periodicity${pi?' ('+pi+' period self-identity)':''} without independent spanning-molecule proof; prone to copy-number collapse or expansion slippage.`
    ];
  }
  if(code==='intrinsic_str_or_low_complexity'){
    const bitsZh=[], bitsEn=[];
    if(fmtPct(col.repetitive_window_fraction)){bitsZh.push('重复窗口 '+fmtPct(col.repetitive_window_fraction));bitsEn.push(fmtPct(col.repetitive_window_fraction)+' repetitive windows');}
    if(fmtPct(col.top10_5mer_fraction)){bitsZh.push('Top-10 5-mer '+fmtPct(col.top10_5mer_fraction));bitsEn.push('top-10 5-mer '+fmtPct(col.top10_5mer_fraction));}
    if(fmtPct(col.base_homogeneity)){bitsZh.push('碱基均质度 '+fmtPct(col.base_homogeneity));bitsEn.push('base homogeneity '+fmtPct(col.base_homogeneity));}
    return [
      `填补序列主要由均聚物、短串联重复 (STR) 或极低复杂度 k-mer 构成${bitsZh.length?'（'+bitsZh.join('，')+'）':''}，缺少唯一序列锚定。`,
      `Fill sequence is dominated by homopolymers, short tandem repeats (STR), or low-complexity k-mers${bitsEn.length?' ('+bitsEn.join(', ')+')':''} without unique sequence anchors.`
    ];
  }
  if(code==='shared_motif_tandem_flank_slippage'){
    const fs=flankSummaryText(col);
    return [
      `填补序列与邻近侧翼共享串联重复基序${fs?'（'+fs[0]+'）':''}，且缺少独立多分子跨越认证，存在侧翼滑移错接假阳性风险。`,
      `Fill sequence shares tandem repeat motifs with adjacent flank(s)${fs?' ('+fs[1]+')':''} without independent multi-molecule span proof; high flank-slippage false-positive risk.`
    ];
  }
  return [`触发门禁拦截规则：${code}`,`Gate interception rule triggered: ${code}`];
}
function gateBreakdownCard(c){
  const col=c&&c.collapse&&typeof c.collapse==='object'?c.collapse:null;
  const isCollapse=Boolean(col||(c&&c.reason==='suspect_tandem_repeat_collapse'));
  const box=node('div','gap-gate-box'+(isCollapse?' is-collapse':''));
  const head=node('div','gap-gate-head'), title=node('div','gap-gate-title');
  title.append(bi('门禁拦截说明','Why CGAT Gate Rejected'));
  const rCode=c&&c.reason?c.reason:null;
  if(rCode&&reasonShort[rCode]){
    const chip=node('span','gap-qc-chip '+(isCollapse?'is-err':'is-warn'));
    chip.append(bi(reasonShort[rCode][0],reasonShort[rCode][1]));
    title.append(chip);
  }
  head.append(title);
  if(rCode)head.append(node('code','gap-gate-code',rCode));
  box.append(head);

  const desc=node('p','gap-gate-desc');
  if(rCode&&reasons[rCode])desc.append(bi(reasons[rCode][0],reasons[rCode][1]));
  else if(rCode)desc.append(bi(`门禁拒绝原因代码：${rCode}。保留原缺口。`,`Admission gate rejected candidate (${rCode}); original gap retained.`));
  else desc.append(bi('候选未通过 CGAT 准入核验，已拦截并保留原缺口。','Candidate failed CGAT admission checks and was intercepted; original gap retained.'));
  box.append(desc);

  if(col){
    const {fillLen,isMacro,period,copies,ident}=collapseEff(col);
    const kpis=node('div','gap-collapse-kpis');
    const addKpi=(zh,en,valZh,valEn,tone='')=>{
      const k=node('div','gap-collapse-kpi'+(tone?' '+tone:''));
      const sm=node('small'), bEl=node('b');
      sm.append(bi(zh,en));
      if(valEn!==undefined)bEl.append(bi(valZh,valEn));
      else bEl.textContent=valZh;
      k.append(sm,bEl);kpis.append(k);
    };
    if(fillLen!=null)addKpi('候选填补长度','Candidate fill',`${fmt(fillLen)} bp`);
    if(period!=null){
      if(isMacro)addKpi('宏卫星重复周期','Macro repeat period',`${fmt(period)} bp (宏卫星)`,`${fmt(period)} bp (macro)`,'is-alert');
      else addKpi('主导重复周期','Dominant period',`${fmt(period)} bp`,undefined,'is-alert');
    }
    if(copies!=null)addKpi('估算串联拷贝','Est. copies',`~${copies.toFixed(1)}×`,undefined,'is-alert');
    const idPct=fmtPct(ident);
    if(idPct)addKpi('周期自相似率','Period self-identity',idPct,undefined,'is-alert');
    const u15=fmtPct(col.distinct_15mer_ratio);
    if(u15)addKpi('15-mer 唯一度','15-mer uniqueness',u15,undefined,(col.distinct_15mer_ratio<=0.35?'is-warn':''));
    const rw=fmtPct(col.repetitive_window_fraction);
    if(rw)addKpi('重复窗口占比','Repetitive windows',rw,undefined,(col.repetitive_window_fraction>=0.5?'is-warn':''));
    const fs=flankSummaryText(col);
    if(fs){
      const hasShared=Boolean((col.left_flank&&col.left_flank.shares_motif)||(col.right_flank&&col.right_flank.shares_motif)||(col.shared_motif_flanks>0)||(typeof col.flank_shared_15mer_fraction==='number'&&col.flank_shared_15mer_fraction>=0.25));
      addKpi('侧翼重复共享','Flank repeat sharing',fs[0],fs[1],hasShared?'is-warn':'');
    }
    if(kpis.childElementCount)box.append(kpis);

    if(Array.isArray(col.triggers)&&col.triggers.length){
      const ul=node('ul','gap-collapse-triggers');
      col.triggers.forEach(code=>{
        const li=node('li');
        const tag=node('span','gap-trigger-tag');
        if(collapseTriggers[code])tag.append(bi(collapseTriggers[code][0],collapseTriggers[code][1]));
        else tag.textContent=code;
        const [eZh,eEn]=triggerExplain(code,col);
        li.append(tag,bi(eZh,eEn));
        ul.append(li);
      });
      box.append(ul);
    }
  }
  return box;
}
const rank={closed:0,retained:1,unknown:2};
function attrs(n,ci,gi,ti){n.dataset.storyOpen='auto-gap-inspector';n.dataset.gapChr=ci;n.dataset.gapIndex=gi;if(ti!==undefined&&ti!==null)n.dataset.toolIndex=ti}
const maxLength=chr.reduce((m,r)=>Math.max(m,r[1]||0),1);
const totalLoci=chr.reduce((s,r)=>s+r[2].length,0);
const ns=document.getElementById('gap-svg-seed').content.firstElementChild.namespaceURI;
function svgEl(type,atts,txt){const n=document.createElementNS(ns,type);Object.entries(atts).forEach(([k,v])=>n.setAttribute(k,v));if(txt!==undefined)n.textContent=txt;return n}
let activeTool=0, matrixShown=80, matrixBuilt=false;

function toolCounts(ti){
  let closed=0, unknown=0;
  chr.forEach(([, , gaps])=>gaps.forEach(g=>{const c=normState(g[3][ti][0]);if(c==='closed')closed++;else if(c==='unknown')unknown++;}));
  return {closed, unknown};
}

function renderToolTabs(){
  if(!tabsBox||!tools.length)return;
  tabsBox.replaceChildren();
  tools.forEach(([tname,tst],ti)=>{
    const {closed, unknown}=toolCounts(ti);
    const btn=node('button','refine-tab');btn.type='button';btn.setAttribute('aria-pressed',String(ti===activeTool));
    btn.append(node('span',null,tname));
    const cnt=node('span','refine-tab-cnt');
    if(totalLoci>0&&unknown===totalLoci){
      cnt.classList.add('is-err');
      cnt.append(tst==='failed'?bi('失败','Failed'):bi('未验证','N/A'));
    }else{
      if(closed>0)cnt.classList.add('is-ok');
      cnt.textContent=`${closed}/${totalLoci}`;
    }
    btn.append(cnt);
    btn.addEventListener('click',()=>{activeTool=ti;renderToolTabs();draw();});
    tabsBox.append(btn);
  });
}

function draw(){
  if(!rows)return;
  const tid=activeTool;
  rows.replaceChildren();
  chr.forEach(([name,len,gaps],ci)=>{
    const row=node('div','gap-row'), meta=node('div','gap-chr-meta'), head=node('div','gap-chr-head');
    const closed=gaps.filter(g=>normState(g[3][tid][0])==='closed').length;
    const allUnk=gaps.every(g=>normState(g[3][tid][0])==='unknown');
    head.append(node('b',null,name));
    const pill=node('span','gap-chr-pill'+(closed?' has-closed':''));
    pill.append(allUnk?bi('未验证','Unverified'):bi(`${closed}/${gaps.length} 闭合`,`${closed}/${gaps.length}`));
    head.append(pill);
    meta.append(head);
    const sub=node('small');
    sub.append(len?document.createTextNode(fmtShort(len)+' · '):bi('长度未记录 · ','No length · '),bi(`${gaps.length} Gap`,`${gaps.length} gap`+(gaps.length===1?'':'s')));
    meta.append(sub);
    row.append(meta);
    const box=node('div','gap-track-box'), rail=node('div',len?'gap-track':null);
    if(len){
      rail.style.width=(100*len/maxLength)+'%';
      gaps.forEach(([id,a,b,attempts],gi)=>{
        const code=normState(attempts[tid][0]), state=states[code], bp=b-a;
        const colC=code==='retained'?collapseCand(attempts[tid]):null;
        const pc=colC&&colC.collapse?periodCopyPill(colC.collapse):'';
        const title=colC
          ?`${name} · #${gi+1} · ${pos([a,b])} (${fmt(bp)} bp) · ${pc?pc+' · ':''}门禁拦截·重复滑移 / Gate rejected`
          :`${name} · #${gi+1} · ${pos([a,b])} (${fmt(bp)} bp) · ${state[1]} / ${state[2]}`;
        const btn=node('button','gap-mark st-'+code+(colC?' is-gate-rejected':''));btn.type='button';
        attrs(btn,ci,gi,tid);btn.title=title;btn.setAttribute('aria-label',title);
        btn.style.left=(100*a/len)+'%';
        btn.style.width=(100*bp/len)+'%';
        rail.append(btn);
      });
    }else{
      rail.append(bi('未记录 LGZ 长度','LGZ length unavailable'));
    }
    box.append(rail);
    row.append(box);rows.append(row);
  });
}

function statusIcon(code){
  const svg=svgEl('svg',{width:'18',height:'18',viewBox:'0 0 20 20',fill:'none','aria-hidden':'true'});
  if(code==='closed'){
    svg.append(svgEl('circle',{cx:'10',cy:'10',r:'8.5',fill:'currentColor'}));
    svg.append(svgEl('path',{d:'M6.2 10.2L8.8 12.8L14 7.4',stroke:'#fff','stroke-width':'2.1','stroke-linecap':'round','stroke-linejoin':'round'}));
  }else if(code==='gate_rejected'){
    svg.append(svgEl('circle',{cx:'10',cy:'10',r:'7.2',stroke:'currentColor','stroke-width':'1.8'}));
    svg.append(svgEl('line',{x1:'5.2',y1:'14.8',x2:'14.8',y2:'5.2',stroke:'currentColor','stroke-width':'1.8','stroke-linecap':'round'}));
  }else if(code==='retained'){
    svg.append(svgEl('circle',{cx:'10',cy:'10',r:'7.2',stroke:'currentColor','stroke-width':'1.7'}));
  }else{
    svg.append(svgEl('line',{x1:'6',y1:'10',x2:'14',y2:'10',stroke:'currentColor','stroke-width':'2','stroke-linecap':'round'}));
  }
  return svg;
}

function drawMatrix(){
  if(!matrixBox)return;
  matrixBox.replaceChildren();
  const flat=[];
  chr.forEach(([name, , gaps],ci)=>gaps.forEach((g,gi)=>flat.push([name,ci,gi,g])));
  const tbl=node('table','gap-matrix-table'), thead=node('thead'), hr=node('tr');
  const h1=node('th');h1.scope='col';h1.append(bi('染色体','Chr'));
  const h2=node('th');h2.scope='col';h2.append(bi('位置与长度','Position & length'));
  hr.append(h1,h2);
  tools.forEach(([tname],ti)=>{
    const {closed, unknown}=toolCounts(ti);
    const th=node('th','is-tool');th.scope='col';
    th.append(document.createTextNode(tname));
    if(totalLoci>0&&unknown<totalLoci){
      const c=node('span','gap-th-cnt'+(closed?' is-ok':''),`${closed}/${totalLoci}`);
      th.append(c);
    }
    hr.append(th);
  });
  thead.append(hr);tbl.append(thead);
  const tbody=node('tbody');
  flat.slice(0,matrixShown).forEach(([name,ci,gi,[id,a,b,attempts]])=>{
    const tr=node('tr');
    const c1=node('td','gap-matrix-chr',`${name} #${gi+1}`);c1.title=id;
    const c2=node('td');
    c2.append(node('span','gap-matrix-pos',pos([a,b])),node('span','gap-matrix-len',fmtShort(b-a)));
    tr.append(c1,c2);
    attempts.forEach((att,ti)=>{
      const td=node('td','is-tool'), code=normState(att[0]), st=states[code];
      const colC=code==='retained'?collapseCand(att):null;
      const pc=colC&&colC.collapse?periodCopyPill(colC.collapse):'';
      const btn=node('button','gap-ico-btn st-'+code+(colC?' is-gate-rejected':''));btn.type='button';
      const tip=colC
        ?`${name} #${gi+1} · ${tools[ti][0]} · ${pc?pc+' · ':''}门禁拦截·重复滑移 / Gate rejected`
        :`${name} #${gi+1} · ${tools[ti][0]} · ${st[1]} / ${st[2]}`;
      btn.title=tip;btn.setAttribute('aria-label',tip);
      attrs(btn,ci,gi,ti);
      if(colC){
        btn.append(statusIcon('gate_rejected'),pc?node('span',null,pc):bi('门禁拦截','Gate rejected'));
      }else{
        btn.append(statusIcon(code));
      }
      td.append(btn);tr.append(td);
    });
    tbody.append(tr);
  });
  tbl.append(tbody);matrixBox.append(tbl);
  if(flat.length>matrixShown){
    const foot=node('div','gap-matrix-more'), more=node('button');more.type='button';
    more.append(bi(`显示全部 ${flat.length} 个位点（当前 ${matrixShown}）`,`Show all ${flat.length} loci (${matrixShown} shown)`));
    more.addEventListener('click',()=>{matrixShown=flat.length;drawMatrix();});
    foot.append(more);matrixBox.append(foot);
  }
  matrixBuilt=true;
}

if(card){
  renderToolTabs();
  draw();
  card.querySelectorAll('[data-gap-view]').forEach(btn=>{
    btn.addEventListener('click',()=>{
      const mode=btn.dataset.gapView, isTrack=mode==='track';
      card.querySelectorAll('[data-gap-view]').forEach(b=>b.setAttribute('aria-pressed',String(b===btn)));
      if(tabsBox)tabsBox.hidden=!isTrack;
      if(matrixLbl)matrixLbl.hidden=isTrack;
      card.querySelectorAll('[data-legend-track]').forEach(el=>el.hidden=!isTrack);
      if(trackBox)trackBox.hidden=!isTrack;
      if(matrixBox){matrixBox.hidden=isTrack;if(!isTrack&&!matrixBuilt)drawMatrix();}
    });
  });
}

const scaleRange=(a,b,x0,x1)=>v=>x0+(x1-x0)*(Math.max(a,Math.min(b,v))-a)/Math.max(1,b-a);
const scale=(a,b)=>scaleRange(a,b,112,834);
function addRepeatPatterns(defs,uid){
  const gapP=svgEl('pattern',{id:`cgat-gap-h-${uid}`,width:'6',height:'6',patternUnits:'userSpaceOnUse',patternTransform:'rotate(45)'});
  gapP.append(svgEl('line',{x1:'0',y1:'0',x2:'0',y2:'6',stroke:'var(--border-strong)','stroke-width':'2'}));
  const repP=svgEl('pattern',{id:`cgat-rep-h-${uid}`,width:'7',height:'7',patternUnits:'userSpaceOnUse',patternTransform:'rotate(45)'});
  repP.append(svgEl('rect',{x:'0',y:'0',width:'7',height:'7',fill:'var(--tone-warn-bg)'}));
  repP.append(svgEl('line',{x1:'0',y1:'0',x2:'0',y2:'7',stroke:'var(--gen-rejected)','stroke-width':'2.2',opacity:'.72'}));
  const flkP=svgEl('pattern',{id:`cgat-flk-h-${uid}`,width:'6',height:'6',patternUnits:'userSpaceOnUse',patternTransform:'rotate(-45)'});
  flkP.append(svgEl('line',{x1:'0',y1:'0',x2:'0',y2:'6',stroke:'var(--gen-patch)','stroke-width':'1.8',opacity:'.62'}));
  defs.append(gapP,repP,flkP);
  return {gap:`url(#cgat-gap-h-${uid})`,repeat:`url(#cgat-rep-h-${uid})`,flank:`url(#cgat-flk-h-${uid})`};
}
function flankAccent(svg,x0,x1,y,h,patUrl,tip){
  const w=x1-x0;
  if(w<3)return;
  const r=svgEl('rect',{x:x0.toFixed(1),y,width:w.toFixed(1),height:h,rx:2,fill:patUrl,stroke:'var(--gen-patch)','stroke-width':'1','stroke-opacity':'.78'});
  if(tip)r.append(svgEl('title',{},tip));
  svg.append(r);
}
function shape(svg,span,ax,y,color,h=12,tip=''){
  const a=ax(span[0]),b=ax(span[1]);
  const el=a===b?svgEl('path',{d:`M${a} ${y-5}v${h+10}`,stroke:color,'stroke-width':2.4}):svgEl('rect',{x:Math.min(a,b),y,width:Math.max(2.5,Math.abs(b-a)),height:h,rx:2.5,fill:color});
  if(tip)el.append(svgEl('title',{},tip));
  svg.append(el);
}
function shortLbl(s,max=24){return !s?'':(s.length<=max?s:'…'+s.slice(-(max-1)));}
function seamMark(svg,x,y,h,color,tip){
  const g=svgEl('g',{});
  g.append(svgEl('path',{d:`M${x} ${y-5}v${h+10}`,stroke:color,'stroke-width':2.4}));
  const cy=y+h/2;
  g.append(svgEl('polygon',{points:`${x},${cy-4.5} ${x+4.5},${cy} ${x},${cy+4.5} ${x-4.5},${cy}`,fill:color,stroke:'var(--surface-panel)','stroke-width':'1'}));
  if(tip)g.append(svgEl('title',{},tip));
  svg.append(g);
}
function graph(win,gap,edit,cand,state,topLbl,midLbl,botLbl,flanks=null,inc=false,resN=null){
  const zh=document.documentElement.dataset.lang!=='en';
  const uid='g'+(++colSvgSeq);
  const svg=svgEl('svg',{viewBox:'0 0 860 182',class:'gap-inspector-svg',role:'img','aria-label':'Input → candidate → output / 原路径、候选与交付'});
  const defs=svgEl('defs',{});
  const pats=addRepeatPatterns(defs,uid);
  svg.append(defs);
  const ax=scale(...win), green='var(--gen-closed)';
  const lCol=flanks&&flanks.lCol!=null?`var(--ds-${flanks.lCol})`:'var(--ds-0)';
  const rCol=flanks&&flanks.rCol!=null?`var(--ds-${flanks.rCol})`:'var(--ds-3)';
  const col=cand&&cand.collapse&&typeof cand.collapse==='object'?cand.collapse:null;
  const isCollapseCand=Boolean(col||(cand&&cand.reason==='suspect_tandem_repeat_collapse'));
  const lShare=Boolean(col&&col.left_flank&&(col.left_flank.shares_motif||col.left_flank.repetitive));
  const rShare=Boolean(col&&col.right_flank&&(col.right_flank.shares_motif||col.right_flank.repetitive));
  const lFrac=col&&col.left_flank?(fmtPct(col.left_flank.shared_15mer_fraction)||fmtPct(col.left_flank.shared_5mer_fraction)):null;
  const rFrac=col&&col.right_flank?(fmtPct(col.right_flank.shared_15mer_fraction)||fmtPct(col.right_flank.shared_5mer_fraction)):null;

  svg.append(svgEl('text',{x:10,y:38,'font-size':'11.5','font-weight':'600',fill:'var(--text-secondary)'},topLbl));
  svg.append(svgEl('text',{x:10,y:92,'font-size':'11.5','font-weight':'600',fill:'var(--text-secondary)'},midLbl));
  svg.append(svgEl('text',{x:10,y:146,'font-size':'11.5','font-weight':'600',fill:'var(--text-primary)'},botLbl));
  svg.append(svgEl('text',{x:112,y:16,'font-size':'10',fill:'var(--text-muted)'},fmt(win[0]+1)));
  svg.append(svgEl('text',{x:834,y:16,'text-anchor':'end','font-size':'10',fill:'var(--text-muted)'},fmt(win[1])));

  // Track 1: LGZ original flanking contigs + original gap (+ repeat-motif accent on shared flanks)
  const gx0=ax(gap[0]),gx1=ax(gap[1]),gw=Math.max(6,gx1-gx0);
  if(win[0]<gap[0]){
    shape(svg,[win[0],gap[0]],ax,26,lCol,13,`${flanks?.lName||topLbl} · ${pos([win[0],gap[0]])}`);
    if(lShare){
      const lw=Math.min(gx0-112,Math.max(28,(gx0-112)*0.36));
      flankAccent(svg,gx0-lw,gx0,26,13,pats.flank,`Left flank shares repeat motif${lFrac?' ('+lFrac+')':''}`);
    }
  }
  if(gap[1]<win[1]){
    shape(svg,[gap[1],win[1]],ax,26,rCol,13,`${flanks?.rName||topLbl} · ${pos([gap[1],win[1]])}`);
    if(rShare){
      const rw=Math.min(834-gx1,Math.max(28,(834-gx1)*0.36));
      flankAccent(svg,gx1,gx1+rw,26,13,pats.flank,`Right flank shares repeat motif${rFrac?' ('+rFrac+')':''}`);
    }
  }
  if(flanks?.lName&&gx0-112>90)svg.append(svgEl('text',{x:(112+gx0)/2,y:21,'text-anchor':'middle','font-size':'9.5',fill:'var(--text-secondary)'},shortLbl(flanks.lName)));
  if(flanks?.rName&&834-gx1>90)svg.append(svgEl('text',{x:(gx1+834)/2,y:21,'text-anchor':'middle','font-size':'9.5',fill:'var(--text-secondary)'},shortLbl(flanks.rName)));
  const gRect=svgEl('rect',{x:gx0,y:25,width:gw,height:15,rx:2,fill:pats.gap,stroke:'var(--border-strong)'});
  gRect.append(svgEl('title',{},`Gap · ${pos(gap)} · ${fmt(gap[1]-gap[0])} N`));
  svg.append(gRect);
  svg.append(svgEl('text',{x:Math.min(796,Math.max(150,(gx0+gx1)/2)),y:16,'text-anchor':'middle','font-size':'10','font-weight':'700',fill:'var(--tone-warn-ink)'},`${fmt(gap[1]-gap[0])} N`));

  const gateShort=r=>{if(!r)return '';const s=reasonShort[r];return s?(zh?s[0]:s[1]):r;};
  const gateFull=r=>{if(!r)return '';const f=reasons[r];return f?(zh?f[0]:f[1]):r;};

  if(cand&&isCollapseCand){
    shape(svg,[win[0],win[1]],ax,81,'var(--surface-muted)',10);
    const rawA=cand.before?ax(cand.before[0]):gx0, rawB=cand.before?ax(cand.before[1]):gx1;
    const midX=(rawA+rawB)/2, rw=Math.max(60,rawB-rawA);
    const rx=Math.max(116,Math.min(830-rw,midX-rw/2));
    if(lShare&&rx>116){
      const lw=Math.min(rx-112,Math.max(28,(rx-112)*0.36));
      flankAccent(svg,rx-lw,rx,81,10,pats.flank,`Left flank shares repeat motif${lFrac?' ('+lFrac+')':''}`);
    }
    if(rShare&&rx+rw<830){
      const aw=Math.min(834-(rx+rw),Math.max(28,(834-(rx+rw))*0.36));
      flankAccent(svg,rx+rw,rx+rw+aw,81,10,pats.flank,`Right flank shares repeat motif${rFrac?' ('+rFrac+')':''}`);
    }
    const cRect=svgEl('rect',{x:rx.toFixed(1),y:77,width:rw.toFixed(1),height:18,rx:3,fill:pats.repeat,stroke:'var(--gen-rejected)','stroke-width':'1.5','stroke-dasharray':'4 2'});
    const pc=periodCopyPill(col), rFull=gateFull(cand.reason);
    cRect.append(svgEl('title',{},`Gate-rejected tandem repeat candidate${pc?' · '+pc:''}${rFull?' · '+rFull:''}`));
    svg.append(cRect);
    // Pill row directly above Track 2 (concise period/copy pill + gate-intercept badge)
    const badgeW=152, pcW=pc?Math.max(76,pc.length*6.8+18):0, gapP=pc?6:0, totW=pcW+gapP+badgeW;
    const startX=Math.max(114,Math.min(834-totW,(rx+rw/2)-totW/2));
    if(pc){
      svg.append(svgEl('rect',{x:startX.toFixed(1),y:54,width:pcW.toFixed(1),height:18,rx:9,fill:'var(--tone-warn-bg)',stroke:'var(--tone-warn-line)','stroke-width':'1'}));
      svg.append(svgEl('text',{x:(startX+pcW/2).toFixed(1),y:66.3,'text-anchor':'middle','font-size':'9.5','font-weight':'700',fill:'var(--tone-warn-ink)'},pc));
    }
    const bx=startX+pcW+gapP;
    svg.append(svgEl('rect',{x:bx.toFixed(1),y:54,width:badgeW,height:18,rx:9,fill:'var(--tone-err-bg)',stroke:'var(--tone-err-line)','stroke-width':'1'}));
    svg.append(svgBiText({x:(bx+badgeW/2).toFixed(1),y:66.3,'text-anchor':'middle','font-size':'9.5','font-weight':'700',fill:'var(--tone-err-ink)'},'⊘ 门禁拦截·重复滑移','⊘ Gate rejected'));
  }else if(cand&&cand.before){
    shape(svg,[win[0],win[1]],ax,81,'var(--surface-muted)',10);
    const ca=ax(cand.before[0]),cb=ax(cand.before[1]),cw=Math.max(8,cb-ca);
    const cRect=svgEl('rect',{x:ca,y:79,width:cw,height:14,rx:2.5,fill:'var(--tone-warn-bg)',stroke:'var(--gen-patch)','stroke-width':'1.4','stroke-dasharray':'3 2'});
    const rFull=gateFull(cand.reason);
    cRect.append(svgEl('title',{},`Withheld candidate · ${pos(cand.before)} (${fmt(cand.before[1]-cand.before[0])} bp)${rFull?' · '+rFull:''}`));
    svg.append(cRect);
    const rTag=gateShort(cand.reason);
    const gateLbl=(zh?'✗ 未采纳':'✗ Withheld')+(rTag?' · '+rTag:'');
    svg.append(svgEl('text',{x:Math.min(770,Math.max(175,(ca+cb)/2)),y:72,'text-anchor':'middle','font-size':'9.8','font-weight':'700',fill:'var(--tone-warn-ink)'},gateLbl));
  }else if(cand&&!cand.before){
    svg.append(svgEl('line',{x1:112,y1:86,x2:834,y2:86,stroke:'var(--tone-warn-line)','stroke-width':'1.6','stroke-dasharray':'4 3'}));
    const rTag=gateShort(cand.reason), rFull=gateFull(cand.reason);
    const gateLbl=(zh?'✗ 候选未通过准入':'✗ Candidate failed gate')+(rTag?' · '+rTag:'');
    const pill=svgEl('rect',{x:288,y:75,width:370,height:22,rx:11,fill:'var(--tone-warn-bg)',stroke:'var(--tone-warn-line)'});
    if(rFull)pill.append(svgEl('title',{},rFull));
    svg.append(pill);
    svg.append(svgEl('text',{x:473,y:89.5,'text-anchor':'middle','font-size':'10','font-weight':'600',fill:'var(--tone-warn-ink)'},gateLbl));
  }
  if(edit){
    const [a,b]=edit.before,[u,v]=edit.after;
    if(a<gap[0])shape(svg,[a,gap[0]],ax,25,'var(--gen-patch)',15,`Trimmed left flank · ${pos([a,gap[0]])} (${fmt(gap[0]-a)} bp)`);
    if(b>gap[1])shape(svg,[gap[1],b],ax,25,'var(--gen-patch)',15,`Trimmed right flank · ${pos([gap[1],b])} (${fmt(b-gap[1])} bp)`);
    const left=Math.max(0,u-(a-win[0])),right=v+(win[1]-b),out=scale(left,right);
    svg.append(svgEl('text',{x:112,y:170,'font-size':'10',fill:'var(--text-muted)'},fmt(left+1)));
    svg.append(svgEl('text',{x:834,y:170,'text-anchor':'end','font-size':'10',fill:'var(--text-muted)'},fmt(right)));
    if(left<u)shape(svg,[left,u],out,135,lCol,13,`${flanks?.lName||botLbl} · ${pos([left,u])}`);
    if(v<right)shape(svg,[v,right],out,135,rCol,13,`${flanks?.rName||botLbl} · ${pos([v,right])}`);
    const ux=out(u),vx=out(v);
    if(v>u){
      shape(svg,[u,v],out,133,green,17,`${botLbl} · ${pos([u,v])} (${fmt(v-u)} bp)`);
      if(vx-ux>56)svg.append(svgEl('text',{x:(ux+vx)/2,y:145,'text-anchor':'middle','font-size':'10','font-weight':'700',fill:'#fff'},`${fmt(v-u)} bp`));
      else svg.append(svgEl('text',{x:Math.min(790,Math.max(156,(ux+vx)/2)),y:170,'text-anchor':'middle','font-size':'10','font-weight':'700',fill:'var(--tone-ok-ink)'},`${fmt(v-u)} bp`));
    }else{
      seamMark(svg,ux,133,17,green,`0 bp seamless closure · ${botLbl} at ${fmt(u)} | ${fmt(u+1)} (direct overlap/abutment)`);
      svg.append(svgEl('text',{x:Math.min(780,Math.max(170,ux)),y:170,'text-anchor':'middle','font-size':'10','font-weight':'700',fill:'var(--tone-ok-ink)'},zh?'0 bp (无缝接合)':'0 bp (seamless)'));
    }
    const pairs=edit.anchors||[];
    if(edit.native){
      const spans=[edit.native,...pairs.map(p=>p[1])];
      const rawLo=Math.min(...spans.map(s=>s[0])),rawHi=Math.max(...spans.map(s=>s[1]));
      const nPad=Math.max(250,Math.round((rawHi-rawLo)*0.1));
      const lo=Math.max(0,rawLo-nPad),hi=rawHi+nPad,na=scale(lo,hi);
      if(lo<hi)shape(svg,[lo,hi],na,81,'var(--border-default)',11);
      svg.append(svgEl('text',{x:112,y:106,'font-size':'9.5',fill:'var(--text-muted)'},fmt(rawLo+1)));
      svg.append(svgEl('text',{x:834,y:106,'text-anchor':'end','font-size':'9.5',fill:'var(--text-muted)'},fmt(rawHi)));
      pairs.forEach(([p,q])=>{
        const isLeftA=p[1]<=a||p[1]<=gap[0];
        const sideTag=isLeftA?'L':'R';
        const pLen=p[1]-p[0];
        const poly=svgEl('polygon',{points:`${ax(p[0])},39 ${ax(p[1])},39 ${na(q[1])},81 ${na(q[0])},81`,fill:'var(--brand)',opacity:'.22',stroke:'var(--brand)','stroke-opacity':'.45','stroke-width':'.75'});
        poly.append(svgEl('title',{},`${sideTag} flank anchor · LGZ ${pos(p)} (${fmt(pLen)} bp) ↔ Native ${pos(q)}`));
        svg.append(poly);
        shape(svg,p,ax,26,'var(--brand)',13,`${sideTag} LGZ anchor · ${pos(p)} (${fmt(pLen)} bp)`);
        shape(svg,q,na,81,'var(--brand)',11,`${sideTag} Native anchor · ${pos(q)} (${fmt(q[1]-q[0])} bp)`);
        // Connect Track 2 (Native anchor) → Track 3 (Delivered untouched flank)
        let dp0=null,dp1=null,nq0=null,nq1=null;
        if(p[0]<a){
          const clipHi=Math.min(a,p[1]);
          if(clipHi>p[0]){dp0=u-(a-p[0]);dp1=u-(a-clipHi);nq0=q[0];nq1=q[0]+(clipHi-p[0]);}
        }else if(p[1]>b){
          const clipLo=Math.max(b,p[0]);
          if(p[1]>clipLo){dp0=v+(clipLo-b);dp1=v+(p[1]-b);nq0=q[0]+(clipLo-p[0]);nq1=q[1];}
        }
        if(dp0!==null&&dp1>dp0&&nq1>nq0){
          const dPoly=svgEl('polygon',{points:`${na(nq0)},92 ${na(nq1)},92 ${out(dp1)},135 ${out(dp0)},135`,fill:'var(--brand)',opacity:'.16',stroke:'var(--brand)','stroke-opacity':'.35','stroke-width':'.7'});
          dPoly.append(svgEl('title',{},`${sideTag} anchor → Delivered · Native ${pos([nq0,nq1])} ↔ Out ${pos([dp0,dp1])} (${fmt(dp1-dp0)} bp)`));
          svg.append(dPoly);
          shape(svg,[dp0,dp1],out,135,'var(--brand)',13,`${sideTag} Delivered anchor · ${pos([dp0,dp1])} (${fmt(dp1-dp0)} bp)`);
        }
      });
      const nx0=na(edit.native[0]),nx1=na(edit.native[1]);
      if(edit.native[1]>edit.native[0]){
        const admPath=svgEl('path',{d:`M${nx0} 94H${Math.max(nx0+2,nx1)}L${Math.max(ux+2,vx)} 133H${ux}Z`,fill:green,opacity:'.16'});
        svg.append(admPath);
        shape(svg,edit.native,na,79,green,15,`Native bridge · ${pos(edit.native)} (${fmt(edit.native[1]-edit.native[0])} bp)`);
        if(nx1-nx0>54)svg.append(svgEl('text',{x:(nx0+nx1)/2,y:90,'text-anchor':'middle','font-size':'10','font-weight':'700',fill:'#fff'},`${fmt(edit.native[1]-edit.native[0])} bp`));
      }else{
        svg.append(svgEl('line',{x1:nx0,y1:94,x2:ux,y2:133,stroke:green,'stroke-width':'1.6','stroke-dasharray':'3 2',opacity:'.7'}));
        seamMark(svg,nx0,79,15,green,`0 bp native seamless join at ${fmt(edit.native[0])}`);
        svg.append(svgEl('text',{x:Math.min(780,Math.max(170,nx0)),y:72,'text-anchor':'middle','font-size':'9.5','font-weight':'700',fill:'var(--tone-ok-ink)'},zh?'0 bp (无缝接合)':'0 bp (seamless)'));
      }
    }else if(v>u){
      const cLen=v-u,cPad=Math.max(1,Math.ceil(Math.max(cLen,gap[1]-gap[0])/3)),ca=scale(-cPad,cLen+cPad);
      const cx0=ca(0),cx1=ca(cLen);
      svg.append(svgEl('path',{d:`M${cx0} 94H${cx1}L${Math.max(ux+2,vx)} 133H${ux}Z`,fill:green,opacity:'.16'}));
      shape(svg,[0,cLen],ca,79,green,15,`Patch · ${fmt(cLen)} bp`);
      if(cx1-cx0>54)svg.append(svgEl('text',{x:(cx0+cx1)/2,y:90,'text-anchor':'middle','font-size':'10','font-weight':'700',fill:'#fff'},`${fmt(cLen)} bp`));
    }else{
      const sx=ax(a);
      svg.append(svgEl('line',{x1:sx,y1:94,x2:ux,y2:133,stroke:green,'stroke-width':'1.6','stroke-dasharray':'3 2',opacity:'.7'}));
      seamMark(svg,sx,79,15,green,'Direct 0 bp seamless join');
      svg.append(svgEl('text',{x:Math.min(780,Math.max(170,sx)),y:72,'text-anchor':'middle','font-size':'9.5','font-weight':'700',fill:'var(--tone-ok-ink)'},zh?'0 bp (无缝接合)':'0 bp (seamless)'));
    }
  }else if(state==='retained'){
    if(!cand){
      svg.append(svgEl('line',{x1:112,y1:86,x2:834,y2:86,stroke:'var(--border-default)','stroke-width':'1.8','stroke-dasharray':'4 4'}));
      const lblTxt=inc?(zh?`部分填补未闭合（${resN!=null?'残余 '+fmt(resN)+' bp N':'未采纳'}）`:`Incomplete candidate (${resN!=null?fmt(resN)+' bp N left':'withheld'})`):(zh?'未产生通过核验的跨洞桥接候选':'No verified bridging candidate');
      svg.append(svgEl('rect',{x:308,y:75,width:330,height:22,rx:11,fill:'var(--surface-panel)',stroke:'var(--border-default)'}));
      svg.append(svgEl('text',{x:473,y:89.5,'text-anchor':'middle','font-size':'10','font-weight':'600',fill:'var(--text-muted)'},lblTxt));
    }
    svg.append(svgEl('text',{x:112,y:170,'font-size':'10',fill:'var(--text-muted)'},fmt(win[0]+1)));
    svg.append(svgEl('text',{x:834,y:170,'text-anchor':'end','font-size':'10',fill:'var(--text-muted)'},fmt(win[1])));
    if(win[0]<gap[0]){
      shape(svg,[win[0],gap[0]],ax,135,lCol,13);
      if(lShare){const lw=Math.min(gx0-112,Math.max(28,(gx0-112)*0.36));flankAccent(svg,gx0-lw,gx0,135,13,pats.flank);}
    }
    if(gap[1]<win[1]){
      shape(svg,[gap[1],win[1]],ax,135,rCol,13);
      if(rShare){const rw=Math.min(834-gx1,Math.max(28,(834-gx1)*0.36));flankAccent(svg,gx1,gx1+rw,135,13,pats.flank);}
    }
    svg.append(svgEl('rect',{x:gx0,y:134,width:gw,height:15,rx:2,fill:pats.gap,stroke:'var(--border-strong)'}));
    svg.append(svgEl('text',{x:Math.min(796,Math.max(150,(gx0+gx1)/2)),y:170,'text-anchor':'middle','font-size':'10','font-weight':'600',fill:'var(--text-muted)'},`${fmt(gap[1]-gap[0])} N (retained)`));
  }
  return svg;
}

function multiToolTrackSvg(win,gap,activeIdx,flanks,order,attempts,toolsList,onSelectTool){
  const uid='mt'+(++colSvgSeq);
  const rowH=34, baseY=32, firstToolY=64, h=firstToolY+order.length*rowH+8;
  const svg=svgEl('svg',{viewBox:`0 0 860 ${h}`,class:'gap-mt-svg',role:'img','aria-label':'Multi-tool Refine Gap comparison tracks / 多工具精修对比轨道'});
  const defs=svgEl('defs',{});
  const pats=addRepeatPatterns(defs,uid);
  svg.append(defs);

  const tx0=116, tx1=596, ax=scaleRange(win[0],win[1],tx0,tx1);
  const lCol=flanks&&flanks.lCol!=null?`var(--ds-${flanks.lCol})`:'var(--ds-0)';
  const rCol=flanks&&flanks.rCol!=null?`var(--ds-${flanks.rCol})`:'var(--ds-3)';
  const gx0=ax(gap[0]), gx1=ax(gap[1]), gw=Math.max(6,gx1-gx0);

  // Coordinate ruler
  svg.append(svgEl('text',{x:tx0,y:14,'font-size':'9.5',fill:'var(--text-muted)'},fmt(win[0]+1)));
  svg.append(svgEl('text',{x:tx1,y:14,'text-anchor':'end','font-size':'9.5',fill:'var(--text-muted)'},fmt(win[1])));
  svg.append(svgEl('text',{x:Math.min(tx1-28,Math.max(tx0+28,(gx0+gx1)/2)),y:14,'text-anchor':'middle','font-size':'9.5','font-weight':'700',fill:'var(--tone-warn-ink)'},`${fmt(gap[1]-gap[0])} N`));

  // Detect whether any collapse-rejected tool reports shared repeat motif on left/right flanks
  let anyLShare=false, anyRShare=false;
  order.forEach(ti=>{
    const cc=collapseCand(attempts[ti]);
    const c=cc&&cc.collapse;
    if(c&&c.left_flank&&(c.left_flank.shares_motif||c.left_flank.repetitive))anyLShare=true;
    if(c&&c.right_flank&&(c.right_flank.shares_motif||c.right_flank.repetitive))anyRShare=true;
  });

  // Row 0: LGZ Baseline
  svg.append(svgBiText({x:10,y:baseY+11,'font-size':'10.5','font-weight':'700',fill:'var(--text-secondary)'},'LGZ 原路径','LGZ baseline'));
  if(win[0]<gap[0]){
    shape(svg,[win[0],gap[0]],ax,baseY,lCol,12,`${flanks?.lName||'LGZ left flank'} · ${pos([win[0],gap[0]])}`);
    if(anyLShare){const lw=Math.min(gx0-tx0,Math.max(24,(gx0-tx0)*0.34));flankAccent(svg,gx0-lw,gx0,baseY,12,pats.flank,'Left flank shares repeat motif');}
  }
  if(gap[1]<win[1]){
    shape(svg,[gap[1],win[1]],ax,baseY,rCol,12,`${flanks?.rName||'LGZ right flank'} · ${pos([gap[1],win[1]])}`);
    if(anyRShare){const rw=Math.min(tx1-gx1,Math.max(24,(tx1-gx1)*0.34));flankAccent(svg,gx1,gx1+rw,baseY,12,pats.flank,'Right flank shares repeat motif');}
  }
  svg.append(svgEl('rect',{x:gx0,y:baseY-1,width:gw,height:14,rx:2,fill:pats.gap,stroke:'var(--border-strong)'}));
  svg.append(svgBiText({x:608,y:baseY+10,'font-size':'9.5',fill:'var(--text-muted)'},`原缺口 ${fmt(gap[1]-gap[0])} bp`,`Gap ${fmt(gap[1]-gap[0])} bp`));
  svg.append(svgEl('line',{x1:8,y1:baseY+21,x2:852,y2:baseY+21,stroke:'var(--border-subtle)','stroke-width':'1'}));

  // Rows 1..N: Each tool track
  order.forEach((ti,idx)=>{
    const y=firstToolY+idx*rowH;
    const att=attempts[ti], code=normState(att[0]), edits=code==='closed'?(att[1]||[]):[], cands=att[2]||[];
    const colC=code==='retained'?collapseCand(att):null;
    const col=colC&&colC.collapse?colC.collapse:null;
    const isSel=ti===activeIdx;

    const g=svgEl('g',{class:'gap-mt-row','data-mt-tool':String(ti)});
    g.addEventListener('click',()=>onSelectTool(ti));
    g.append(svgEl('rect',{x:4,y:y-7,width:852,height:rowH-4,rx:4,class:'gap-mt-row-bg',fill:isSel?'var(--brand-soft)':'transparent',stroke:isSel?'var(--brand)':'none','stroke-opacity':'.35','stroke-width':'1'}));
    g.append(svgEl('text',{x:10,y:y+11,'font-size':'10.5','font-weight':isSel?'700':'500',fill:isSel?'var(--brand)':'var(--text-primary)'},toolsList[ti][0]));

    if(code==='closed'){
      const e=edits[0]||null;
      const eSpan=e&&e.before?e.before:gap;
      if(win[0]<eSpan[0])shape(g,[win[0],eSpan[0]],ax,y+1,lCol,11);
      if(eSpan[1]<win[1])shape(g,[eSpan[1],win[1]],ax,y+1,rCol,11);
      const ex0=ax(eSpan[0]), ex1=ax(eSpan[1]), insBp=e&&e.after?(e.after[1]-e.after[0]):null;
      if(insBp===0){
        seamMark(g,ex0,y,13,'var(--gen-closed)','0 bp seamless closure');
      }else{
        g.append(svgEl('rect',{x:ex0,y:y-1,width:Math.max(10,ex1-ex0),height:15,rx:2.5,fill:'var(--gen-closed)'}));
      }
      g.append(svgEl('rect',{x:608,y:y-3,width:144,height:19,rx:9.5,fill:'var(--tone-ok-bg)',stroke:'var(--tone-ok-line)'}));
      const lblZh=insBp===0?'✓ 已闭合 · 0 bp 无缝':(insBp!=null?`✓ 已闭合 · ${fmt(insBp)} bp`:'✓ 已闭合');
      const lblEn=insBp===0?'✓ Closed · 0 bp seamless':(insBp!=null?`✓ Closed · ${fmt(insBp)} bp`:'✓ Closed');
      g.append(svgBiText({x:680,y:y+9.5,'text-anchor':'middle','font-size':'9.2','font-weight':'700',fill:'var(--tone-ok-ink)'},lblZh,lblEn));
    }else if(colC){
      const lS=Boolean(col&&col.left_flank&&(col.left_flank.shares_motif||col.left_flank.repetitive));
      const rS=Boolean(col&&col.right_flank&&(col.right_flank.shares_motif||col.right_flank.repetitive));
      const rawA=colC.before?ax(colC.before[0]):gx0, rawB=colC.before?ax(colC.before[1]):gx1;
      const midX=(rawA+rawB)/2, rw=Math.max(52,rawB-rawA);
      const rx=Math.max(tx0+2,Math.min(tx1-rw-2,midX-rw/2));
      if(rx>tx0){
        g.append(svgEl('rect',{x:tx0,y:y+1,width:rx-tx0,height:11,rx:2,fill:lCol,opacity:'.85'}));
        if(lS){const lw=Math.min(rx-tx0,Math.max(24,(rx-tx0)*0.36));flankAccent(g,rx-lw,rx,y+1,11,pats.flank,'Left flank shares repeat motif');}
      }
      if(rx+rw<tx1){
        g.append(svgEl('rect',{x:rx+rw,y:y+1,width:tx1-(rx+rw),height:11,rx:2,fill:rCol,opacity:'.85'}));
        if(rS){const aw=Math.min(tx1-(rx+rw),Math.max(24,(tx1-(rx+rw))*0.36));flankAccent(g,rx+rw,rx+rw+aw,y+1,11,pats.flank,'Right flank shares repeat motif');}
      }
      const blk=svgEl('rect',{x:rx.toFixed(1),y:y-1,width:rw.toFixed(1),height:15,rx:2.5,fill:pats.repeat,stroke:'var(--gen-rejected)','stroke-width':'1.4','stroke-dasharray':'3.5 2'});
      const pc=periodCopyPill(col);
      blk.append(svgEl('title',{},`${toolsList[ti][0]} · ${pc?pc+' · ':''}门禁拦截·重复滑移 / Gate rejected`));
      g.append(blk);

      // Right column: concise period/copy pill + gate-intercept badge
      let bx=608;
      if(pc){
        const pcW=Math.min(104,Math.max(66,pc.length*6.3+14));
        g.append(svgEl('rect',{x:bx,y:y-3,width:pcW,height:19,rx:9.5,fill:'var(--tone-warn-bg)',stroke:'var(--tone-warn-line)'}));
        g.append(svgEl('text',{x:(bx+pcW/2).toFixed(1),y:y+9.5,'text-anchor':'middle','font-size':'9.2','font-weight':'700',fill:'var(--tone-warn-ink)'},pc));
        bx+=pcW+5;
      }
      const remW=Math.max(118,850-bx);
      g.append(svgEl('rect',{x:bx,y:y-3,width:remW,height:19,rx:9.5,fill:'var(--tone-err-bg)',stroke:'var(--tone-err-line)'}));
      g.append(svgBiText({x:(bx+remW/2).toFixed(1),y:y+9.5,'text-anchor':'middle','font-size':'9.2','font-weight':'700',fill:'var(--tone-err-ink)'},'门禁拦截·重复滑移','Gate rejected'));
    }else if(code==='retained'&&cands.length){
      const c0=cands[0];
      if(win[0]<gap[0])shape(g,[win[0],gap[0]],ax,y+1,lCol,11);
      if(gap[1]<win[1])shape(g,[gap[1],win[1]],ax,y+1,rCol,11);
      const ca=c0.before?ax(c0.before[0]):gx0, cb=c0.before?ax(c0.before[1]):gx1;
      g.append(svgEl('rect',{x:ca,y:y-1,width:Math.max(12,cb-ca),height:15,rx:2.5,fill:'var(--tone-warn-bg)',stroke:'var(--gen-patch)','stroke-width':'1.2','stroke-dasharray':'3 2'}));
      const rs=c0.reason&&reasonShort[c0.reason]?reasonShort[c0.reason]:['未采纳','Withheld'];
      g.append(svgEl('rect',{x:608,y:y-3,width:166,height:19,rx:9.5,fill:'var(--tone-warn-bg)',stroke:'var(--tone-warn-line)'}));
      g.append(svgBiText({x:691,y:y+9.5,'text-anchor':'middle','font-size':'9.2','font-weight':'600',fill:'var(--tone-warn-ink)'},`✗ ${rs[0]}`,`✗ ${rs[1]}`));
    }else if(code==='retained'){
      if(win[0]<gap[0])shape(g,[win[0],gap[0]],ax,y+1,lCol,11);
      if(gap[1]<win[1])shape(g,[gap[1],win[1]],ax,y+1,rCol,11);
      g.append(svgEl('rect',{x:gx0,y:y,width:gw,height:13,rx:2,fill:pats.gap,stroke:'var(--border-strong)'}));
      g.append(svgBiText({x:608,y:y+10,'font-size':'9.5',fill:'var(--text-muted)'},'○ 未闭合','○ Unclosed'));
    }else{
      g.append(svgEl('line',{x1:tx0,y1:y+6.5,x2:tx1,y2:y+6.5,stroke:'var(--border-default)','stroke-width':'1.5','stroke-dasharray':'4 4'}));
      g.append(svgBiText({x:608,y:y+10,'font-size':'9.5',fill:'var(--text-muted)'},'— 未验证','— Unverified'));
    }
    svg.append(g);
  });
  return svg;
}

function plotLegend(hasEdit,hasAnchors,hasTrim,hasCand,hasCollapse=false){
  const bar=node('div','story-plot-key'),items=node('div','story-plot-key-items');
  const addKey=(swatchStyle,cls,zh,en)=>{
    const sp=node('span','legend-item'),sw=node('i','swatch'+(cls?' '+cls:''));
    if(swatchStyle)sw.setAttribute('style',swatchStyle);
    sp.append(sw,bi(zh,en));items.append(sp);
  };
  addKey('background:var(--ds-0)','', '保留组装片段','Retained contigs');
  addKey('','is-orig-gap','原 Gap (N)','Original Gap (N)');
  if(hasAnchors)addKey('background:var(--brand);opacity:.8','','双侧核验锚点','Verified flank anchors');
  if(hasTrim)addKey('background:var(--gen-patch)','','侧翼裁剪/重叠去重','Trimmed/deduped flank');
  if(hasEdit)addKey('background:var(--gen-closed)','','采纳补洞/接合','Admitted closure');
  if(hasCollapse)addKey('background:repeating-linear-gradient(135deg,var(--gen-rejected) 0 2px,var(--tone-warn-bg) 2px 4.5px);border:1px dashed var(--gen-rejected)','','重复滑移拦截候选','Gate-rejected repeat');
  else if(hasCand)addKey('background:var(--tone-warn-bg);border:1px dashed var(--gen-patch)','','未采纳候选区间','Withheld candidate');
  const note=node('span');
  note.append(bi('三轨对照：上轨 LGZ 原路径 · 中轨工具候选 · 下轨核验后交付序列','3-track view: LGZ baseline → tool proposal → verified delivery'));
  bar.append(items,note);
  return bar;
}

function inspector(panel,ci,gi,initial,ctx=info){
  const tools=ctx.tools,manual=ctx.manual,ctgs=ctx.ctgs||[];
  const [name,length,gaps]=ctx.chr[ci], [gid,a,b,attempts,flkIdx]=gaps[gi];
  const flanks=flkIdx?{
    lName:flkIdx[0]>=0&&ctgs[flkIdx[0]]?ctgs[flkIdx[0]][0]:null,
    lCol:flkIdx[0]>=0&&ctgs[flkIdx[0]]?ctgs[flkIdx[0]][1]:0,
    rName:flkIdx[1]>=0&&ctgs[flkIdx[1]]?ctgs[flkIdx[1]][0]:null,
    rCol:flkIdx[1]>=0&&ctgs[flkIdx[1]]?ctgs[flkIdx[1]][1]:3,
  }:null;
  const out=panel.querySelector('[data-gap-inspector]');
  out.replaceChildren();
  const order=tools.map((_,i)=>i).sort((i,j)=>rank[normState(attempts[i][0])]-rank[normState(attempts[j][0])]||i-j);
  const verified=attempts.filter(v=>['closed','retained'].includes(normState(v[0]))).length;
  const closed=attempts.filter(v=>normState(v[0])==='closed').length;
  const titleHead=manual?(name+' · '+gid):(name+' · Gap #'+(gi+1));
  panel.querySelector('#path-event-title').replaceChildren(
    document.createTextNode(titleHead+'　'),
    verified?bi(`${closed} / ${verified} 个工具闭合`,`${closed} / ${verified} tools closed`):bi('无已验证结果','No verified delivery')
  );
  const extent=[a,b];
  for(const item of attempts){
    for(const e of item[1]||[]){extent.push(...e.before);for(const [p] of e.anchors)extent.push(...p)}
    for(const c of item[2]||[])if(c.before)extent.push(...c.before)
  }
  const lo=Math.min(...extent),hi=Math.max(...extent),pad=Math.max(2000,Math.ceil((hi-lo)*0.45));
  const window=[Math.max(0,lo-pad),length?Math.min(length,hi+pad):hi+pad];
  const subLine=node('div','gap-info-sub');
  const sA=node('span');sA.append(manual?bi('导出时 Gap','Exported gap'):bi('原 Gap 位置','Original gap'),document.createTextNode(` ${pos([a,b])} (${fmt(b-a)} bp)`));
  subLine.append(sA);
  if(!manual){const idCode=node('code',null,gid);subLine.append(idCode);}
  const top=node('div','gap-info-head'),tabs=node('div','gap-tools'),links=node('div','gap-degap-links'),body=node('div');
  top.append(tabs,links);out.append(subLine,top,body);
  const isZh=()=>document.documentElement.dataset.lang!=='en';
  const buttons=[];

  function addKv(grid,zh,en,valNodeOrStr){
    const item=node('div','gap-kv-item'),sm=node('small'),sp=node('span');
    sm.append(bi(zh,en));
    if(typeof valNodeOrStr==='string')sp.textContent=valNodeOrStr;
    else sp.append(valNodeOrStr);
    item.append(sm,sp);grid.append(item);
  }

  function peerSummaryNode(){
    const wrap=node('span','gap-peer-list');
    tools.forEach(([tname],ti)=>{
      const c=normState(attempts[ti][0]),st=states[c];
      const tag=node('span','gap-peer-tag'+(c==='closed'?' is-closed':''));
      const dot=node('i','gap-dot is-'+c);dot.setAttribute('aria-hidden','true');
      tag.append(dot,document.createTextNode(tname+' '),bi(st[1],st[2]));
      wrap.append(tag);
    });
    return wrap;
  }

  function select(i){
    buttons.forEach(([j,btn])=>btn.setAttribute('aria-pressed',String(j===i)));
    const [rawS,rawEdits=[],cands=[],inc,n,jobs=[]]=attempts[i];
    const s=normState(rawS), edits=s==='closed'?rawEdits:[];
    links.replaceChildren();body.replaceChildren();
    if(tools[i][0]==='DEGAP'){
      const targets=jobs.filter(j=>j.href);
      if(!targets.length&&tools[i][2])targets.push({href:tools[i][2],global:true});
      for(const j of targets){
        const link=node('a');link.href=j.href;link.target='_blank';link.rel='noopener noreferrer';
        const t=targets.length>1?' · '+j.name:'';
        link.append(j.global?bi('DEGAP (GapFiller) 总览 ↗','DEGAP (GapFiller) overview ↗'):bi('查看 DEGAP (GapFiller) 过程'+t+' ↗','DEGAP (GapFiller) process'+t+' ↗'));
        links.append(link);
      }
    }
    if(manual){
      const r=manual.attempts[i],p=r.patch,w=manual.selected,admitted=w===r.tool;
      const delivered=manual.after?{before:[a,b],after:manual.after,anchors:[]}:null;
      const msg=node('div','story-verdict'+(admitted?' is-ok':''));
      if(admitted)msg.append(p.length?bi('完整闭合，已写入本批 FASTA。','Complete closure, included in this batch FASTA.'):bi('直接接合，无补入片段。','Direct join; no sequence was inserted.'));
      else if(p)msg.append(bi('此工具也闭合了 gap，但本批未选择这个结果。','This tool also closed the gap, but its result was not selected.'));
      else if(r.message)msg.append(bi(...r.message));
      else msg.append(bi('没有可核对的闭合候选。','No verifiable closed candidate recorded.'),document.createTextNode(' · '+r.status));
      body.append(msg);
      const plotWrap=node('div','story-plot-frame');
      const drawing=graph(window,[a,b],delivered,null,delivered?'closed':'retained',isZh()?'导出时':'Exported',tools[i][0],isZh()?'本批结果':'Batch FASTA',flanks);
      if(p){const pd=Math.max(1,Math.ceil(Math.max(p.length,b-a)/3));shape(drawing,[0,p.length],scale(-pd,p.length+pd),79,admitted?'var(--gen-closed)':'var(--text-muted)',14,`Candidate · ${fmt(p.length)} bp`)}
      plotWrap.append(drawing,plotLegend(Boolean(delivered),false,false,false));body.append(plotWrap);
      const strip=node('div','story-meta-strip');
      const s1=node('span');s1.append(bi('上轨：导出时','Top: exported'),document.createTextNode(' '+pos([a,b])));strip.append(s1);
      if(p){const s2=node('span');s2.append(bi('中轨：闭合候选','Middle: closed candidate'),document.createTextNode(` · ${fmt(p.length)} bp · ${p.sha256.slice(0,12)}`));strip.append(s2)}
      const s3=node('span');s3.append(w?bi('下轨：本批采用','Bottom: admitted'):bi('下轨：保持原样','Bottom: retained'));
      if(w)s3.append(document.createTextNode(' '+manual.winnerName+' '+pos(manual.after)));strip.append(s3);body.append(strip);
      return;
    }
    if(!manual&&tools.length>1){
      const mtWrap=node('div','gap-mt-wrap'), mtHead=node('div','gap-mt-head'), mtTitle=node('strong');
      mtTitle.append(bi('多工具统一轨道对照','Unified Multi-Tool Track Comparison'));
      const mtHint=node('span');mtHint.append(bi('点击任意轨道查看该工具详情','Click any track to inspect tool details'));
      mtHead.append(mtTitle,mtHint);
      mtWrap.append(mtHead,multiToolTrackSvg(window,[a,b],i,flanks,order,attempts,tools,select));
      body.append(mtWrap);
    }
    if(s==='unknown'){
      const box=node('div','story-verdict is-warn');
      const why={failed:['工具执行失败。','Tool failed in this batch.'],pending:['工具尚未执行。','Tool has not run.'],staged:['结果已暂存，尚未发布。','Result staged, not published.'],invalidated:['发布已失效。','Publication invalidated.'],publication_unverified:['无法核对交付回执。','Publication receipt unverified.']}[tools[i][1]];
      if(why)box.append(bi(...why),document.createTextNode(' '));
      box.append(bi('无本批已验证交付结果，不计入未闭合。','No verified delivery for this tool; not counted as unclosed.'));
      body.append(box);
      const kv=node('div','gap-kv-grid');
      if(flanks&&(flanks.lName||flanks.rName))addKv(kv,'两侧邻接组装片段','Flanking LGZ contigs',`${flanks.lName||'—'}  ↔  ${flanks.rName||'—'}`);
      if(tools.length>1)addKv(kv,'跨工具横向对比','Cross-tool status',peerSummaryNode());
      if(kv.childElementCount)body.append(kv);
      return;
    }
    const dsName=d=>d.startsWith('cgat_refinement_')?tools[i][0]:d;
    function qcScorecard(e,c){
      const card=node('div','gap-qc-card'),head=node('div','gap-qc-head'),chips=node('div','gap-qc-chips');
      const strong=node('strong');strong.append(bi('准入质控过门摘要','Admission QC Gate Scorecard'));
      head.append(strong);
      if(e&&e.id){const idSp=node('span');idSp.append(document.createTextNode(e.id));head.append(idSp);}
      card.append(head);
      const addChip=(cls,zh,en)=>{const ch=node('span','gap-qc-chip'+(cls?' '+cls:''));ch.append(bi(zh,en));chips.append(ch);};
      // 1. Outcome
      if(s==='closed')addChip('is-ok','已闭合 ✓','Closed ✓');
      else if(inc||cands.length)addChip('is-warn','未采纳 ✗','Withheld ✗');
      else addChip('','未闭合','Retained');
      // 2. Method
      const mKey=(e&&e.method)||(c&&c.method)||null;
      if(mKey&&methodShort[mKey])addChip('is-info',methodShort[mKey][0],methodShort[mKey][1]);
      else if(mKey)addChip('is-info',mKey,mKey);
      // 3. Left / Right Anchors
      if(e){
        let lAnch=e.left_anchor_bp||0, rAnch=e.right_anchor_bp||0;
        if((!lAnch||!rAnch)&&e.anchors&&e.anchors.length){
          e.anchors.forEach(([p])=>{
            const al=p[1]-p[0];
            if(al<=0)return;
            if(p[1]<=e.before[0]||p[1]<=a)lAnch=Math.max(lAnch,al);
            else if(p[0]>=e.before[1]||p[0]>=b)rAnch=Math.max(rAnch,al);
          });
        }
        if(lAnch>0&&rAnch>0)addChip('is-info',`锚点 L ${fmt(lAnch)} bp · R ${fmt(rAnch)} bp`,`Anchors L ${fmt(lAnch)} bp · R ${fmt(rAnch)} bp`);
        else if(lAnch>0)addChip('is-info',`左锚点 L ${fmt(lAnch)} bp`,`Left anchor L ${fmt(lAnch)} bp`);
        else if(rAnch>0)addChip('is-info',`右锚点 R ${fmt(rAnch)} bp`,`Right anchor R ${fmt(rAnch)} bp`);
        // 4. Flank trim / overlap
        const lTrim=e.left_trim_bp!=null?e.left_trim_bp:Math.max(0,a-e.before[0]);
        const rTrim=e.right_trim_bp!=null?e.right_trim_bp:Math.max(0,e.before[1]-b);
        const ovTrim=e.overlap_trim_bp||0;
        if(ovTrim>0)addChip('is-info',`重叠去重 -${fmt(ovTrim)} bp`,`Overlap trim -${fmt(ovTrim)} bp`);
        else if(lTrim>0||rTrim>0)addChip('is-warn',`侧翼修剪 L -${fmt(lTrim)} / R -${fmt(rTrim)} bp`,`Flank trim L -${fmt(lTrim)} / R -${fmt(rTrim)} bp`);
        // 5. Residual N (only flag when non-zero; closed implies 0 N)
        const rN=e.residual_n_bp!=null?e.residual_n_bp:0;
        if(rN>0)addChip('is-warn',`残余 N ${fmt(rN)} bp ✗`,`Residual N ${fmt(rN)} bp ✗`);
        // 6. Net Δbp
        const befBp=e.before[1]-e.before[0], insBp=e.after[1]-e.after[0], dBp=insBp-befBp;
        if(insBp===0)addChip('is-ok',`0 bp 无缝接合 (Δ ${fmt(dBp)} bp)`,`0 bp seamless (Δ ${fmt(dBp)} bp)`);
        else addChip('is-info',`净变化 ${(dBp>=0?'+':'')+fmt(dBp)} bp`,`Net ${(dBp>=0?'+':'')+fmt(dBp)} bp`);
        // Optional recorded QC metrics
        if(typeof e.identity==='number')addChip('',`一致率 ${(e.identity*100).toFixed(2)}%`,`Identity ${(e.identity*100).toFixed(2)}%`);
        if(typeof e.support==='number')addChip('is-info',`支持度 ${fmt(e.support)}${e.confidence_tier?' · '+e.confidence_tier:''}`,`Support ${fmt(e.support)}${e.confidence_tier?' · '+e.confidence_tier:''}`);
        if(typeof e.candidate_count==='number'&&e.candidate_count>1)addChip('',`候选 ${fmt(e.candidate_count)} 条`,`${fmt(e.candidate_count)} candidates`);
      }else{
        const candN=(c&&c.residual_n_bp!=null)?c.residual_n_bp:n;
        if(candN!=null&&candN>0)addChip('is-err',`残余 N ${fmt(candN)} bp ✗`,`Residual N ${fmt(candN)} bp ✗`);
        if(c&&c.reason&&reasonShort[c.reason])addChip(c.reason==='suspect_tandem_repeat_collapse'?'is-err':'is-warn',`阻断：${reasonShort[c.reason][0]}`,`Gate: ${reasonShort[c.reason][1]}`);
        else if(c&&c.reason)addChip('is-warn',`阻断：${c.reason}`,`Gate: ${c.reason}`);
        if(c&&typeof c.identity==='number')addChip('',`一致率 ${(c.identity*100).toFixed(2)}%`,`Identity ${(c.identity*100).toFixed(2)}%`);
        if(c&&typeof c.support==='number')addChip('',`支持度 ${fmt(c.support)}`,`Support ${fmt(c.support)}`);
        if(cands.length>1)addChip('',`未采纳 ${fmt(cands.length)} 条`,`${fmt(cands.length)} withheld`);
      }
      card.append(chips);
      return card;
    }
    function add(e,c){
      const group=node('div','gap-evidence'),plotWrap=node('div','story-plot-frame');
      const hasAnch=Boolean(e&&e.anchors&&e.anchors.length);
      const hasTrim=Boolean(e&&(e.before[0]<a||e.before[1]>b));
      const hasCol=Boolean(c&&(c.collapse||c.reason==='suspect_tandem_repeat_collapse'));
      plotWrap.append(
        graph(window,[a,b],e,c,s,isZh()?'LGZ 原路径':'LGZ path',tools[i][0],isZh()?'交付结果':'Delivered',flanks,inc,n),
        plotLegend(Boolean(e),hasAnch,hasTrim,Boolean(c),hasCol)
      );
      group.append(plotWrap,qcScorecard(e,c));
      if(!e&&c)group.append(gateBreakdownCard(c));

      const kv=node('div','gap-kv-grid');
      if(flanks&&(flanks.lName||flanks.rName))addKv(kv,'两侧邻接组装片段','Flanking LGZ contigs',`${flanks.lName||'—'}  ↔  ${flanks.rName||'—'}`);
      if(tools.length>1)addKv(kv,'跨工具横向结果','Cross-tool status',peerSummaryNode());

      if(e){
        const befBp=e.before[1]-e.before[0], insBp=e.after[1]-e.after[0], deltaBp=insBp-befBp;
        const deltaTxt=`${fmt(befBp)} bp → ${fmt(insBp)} bp (Δ ${(deltaBp>=0?'+':'')+fmt(deltaBp)} bp)`;
        addKv(kv,'区间与净长度变化','Span & net change',deltaTxt);
        const coordNode=node('span');
        coordNode.textContent=`LGZ ${pos(e.before)} → Out ${pos(e.after)}`;
        addKv(kv,'替换前后坐标','Baseline → Output coords',coordNode);

        const srcNode=node('span');
        if(!insBp){
          srcNode.append(bi('侧翼直接重叠/紧邻接合（无新增碱基）','Direct flank overlap/abutment (0 inserted bp)'));
        }else if(e.source&&!e.source.dataset.startsWith('cgat_refinement_')){
          srcNode.textContent=`${dsName(e.source.dataset)} / ${e.source.name} (${e.source.strand}) · ${pos(e.source.span)}`;
        }else{
          srcNode.append(bi(`${tools[i][0]} Reads 桥接/原生共识序列 (${fmt(insBp)} bp)`,`${tools[i][0]} reads bridge / native consensus (${fmt(insBp)} bp)`));
        }
        addKv(kv,'补洞序列来源','Closure sequence source',srcNode);

        const proofNode=node('span');
        const mInfo=e.method&&methodLabels[e.method]?bi(...methodLabels[e.method]):bi('双侧边界精确还原核验通过','Dual-flank reconstruction verified');
        proofNode.append(mInfo);
        if(e.anchors&&e.anchors.length===2){
          const lBp=e.anchors[0][0][1]-e.anchors[0][0][0], rBp=e.anchors[1][0][1]-e.anchors[1][0][0];
          proofNode.append(document.createTextNode(` (L ${fmt(lBp)} bp · R ${fmt(rBp)} bp)`));
        }
        if(e.gap_ids&&e.gap_ids.length>1){
          proofNode.append(document.createTextNode(` · ${e.gap_ids.length} gaps`));
        }
        addKv(kv,'准入核验依据','Admission verification',proofNode);
        const rN=e.residual_n_bp!=null?e.residual_n_bp:0;
        addKv(kv,'残余 N 检查','Residual N check',rN===0?bi('残余 N 0 bp ✓','Residual N 0 bp ✓'):bi(`残余 N ${fmt(rN)} bp ✗`,`Residual N ${fmt(rN)} bp ✗`));
      }else{
        const gapBp=b-a;
        const retNode=node('span');
        retNode.append(bi(`${fmt(gapBp)} bp N → ${fmt(gapBp)} bp N（保留原 Gap）`,`${fmt(gapBp)} bp N → ${fmt(gapBp)} bp N (retained)`));
        addKv(kv,'区间长度变化','Span change',retNode);
        if(c){
          const cNode=node('span');
          if(c.before)cNode.textContent=`${pos(c.before)} (${fmt(c.before[1]-c.before[0])} bp)`;
          else cNode.append(bi('未记录候选区间坐标','No candidate coordinates recorded'));
          addKv(kv,'未采纳候选区间','Withheld candidate span',cNode);
          if(c.reason&&reasons[c.reason]){
            const rNode=node('span');rNode.append(bi(...reasons[c.reason]));
            addKv(kv,'未采纳原因','Rejection reason',rNode);
          }else if(c.reason){
            addKv(kv,'未采纳原因','Rejection reason',c.reason);
          }
        }else if(inc&&n!=null){
          addKv(kv,'候选残余缺口','Residual N in candidate',`${fmt(n)} bp N`);
        }
      }
      // Fold secondary multi-column coordinate/verification grid into collapsible drawer
      if(kv.childElementCount){
        const det=node('details','story-more'), sum=node('summary'), sumL=node('span'), sumBody=node('div','story-more-body');
        sumL.append(bi('坐标与核验明细','Coordinates & verification details'));
        sum.append(sumL);
        sumBody.append(kv);
        det.append(sum,sumBody);
        group.append(det);
      }
      body.append(group);
    }
    const makeTip=(zhT,enT)=>{
      const t=node('span','story-tip');t.tabIndex=0;t.setAttribute('role','button');t.setAttribute('aria-label','Details');
      t.append(document.createTextNode('?'));
      const pop=node('span','story-tip-pop');pop.append(bi(zhT,enT));t.append(pop);return t;
    };
    const msg=node('div','story-verdict'+(s==='closed'?' is-ok':(cands.length||inc?' is-warn':'')));
    if(inc){
      if(n!=null){
        msg.append(bi(`候选残余 ${fmt(n)} bp N（未采纳，原 Gap 整段保留）。`,`Candidate still has ${fmt(n)} bp N (withheld; original gap retained).`));
      }else{
        msg.append(bi('候选未完整闭合（未采纳，原 Gap 整段保留）。','Incomplete closure candidate (withheld; original gap retained).'));
      }
      msg.append(makeTip('准入规则：候选残余 N 属于未采纳提案中的未知碱基，并非交付序列残余；交付结果完整保留原 Gap。','Admission rule: candidate residual N is in the withheld proposal, not in the delivered sequence; the original gap is kept intact.'));
    }else if(s==='closed'){
      if(edits.length){
        msg.append(bi('已完整闭合（双侧锚点核验通过且无残余 N），已写入交付结果。','Closed via verified flank anchors with zero residual Ns; admitted into delivery.'),
          makeTip('说明：核验确认侧翼锚定与无残余 N，不单独等同于内部逐碱基零误差证明。','Note: verification checks flank anchoring and zero residual Ns; it does not independently prove base-level perfection.'));
      }else{
        msg.append(bi('已闭合（旧快照无逐笔坐标）。','Closed (legacy snapshot without per-edit coords).'));
      }
    }else if(cands.length){
      const firstWhy=cands.find(c=>c.reason&&reasons[c.reason]);
      const isCollapse=cands.some(c=>c.reason==='suspect_tandem_repeat_collapse'||c.collapse);
      if(isCollapse){
        msg.append(bi('拦截：疑似串联重复滑移坍塌，未采纳候选，原 Gap 整段保留。','Blocked: suspect tandem repeat collapse; candidate withheld and original gap retained.'),
          makeTip('说明：缺乏唯一锚定或跨接支持时拦截，以防串联重复假阳性坍塌。','Note: blocked when unique anchoring or spanning support is absent to prevent tandem-repeat false-positive collapses.'));
      }else if(firstWhy){
        msg.append(bi('未采纳，原 Gap 整段保留：','Withheld; original gap retained: '),bi(...reasons[firstWhy.reason]));
      }else{
        msg.append(bi('未通过侧翼/接缝校验，未采纳候选，原 Gap 整段保留。','Failed flank/junction checks; candidate withheld and original gap retained.'));
      }
    }else{
      msg.append(bi('未检出可靠跨洞序列，原 Gap 整段保留。','No verified bridging sequence; original gap retained.'));
    }
    body.append(msg);
    if(edits.length)edits.forEach(e=>add(e,null));else if(cands.length)cands.forEach(c=>add(null,c));else add(null,null);
  }

  for(const i of order){
    const code=normState(attempts[i][0]),st=states[code],btn=node(order.length===1?'span':'button','st-'+code);
    const dot=node('i','gap-dot is-'+code);dot.setAttribute('aria-hidden','true');
    btn.append(dot,document.createTextNode(tools[i][0]+' · '),bi(st[1],st[2]));
    if(manual&&manual.attempts[i].tool===manual.selected){btn.append(bi(' · 本批采用',' · Selected'))}
    if(order.length>1){btn.type='button';btn.addEventListener('click',()=>select(i))}
    tabs.append(btn);buttons.push([i,btn]);
  }
  select(order.includes(initial)?initial:order[0]);
}

document.addEventListener('cgat-story-open',ev=>{
  const b=ev.detail.button;
  if(b.dataset.manualGap){const data=document.getElementById(b.dataset.manualGap);if(data)inspector(ev.target,0,0,null,JSON.parse(data.textContent));return}
  if(b.dataset.storyOpen==='auto-gap-inspector')inspector(ev.target,+b.dataset.gapChr,+b.dataset.gapIndex,b.hasAttribute('data-tool-index')?+b.dataset.toolIndex:null);
});
})();</script>'''
