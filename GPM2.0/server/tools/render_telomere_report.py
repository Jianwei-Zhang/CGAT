"""Offline, escaped CGAT workbench reports for 04_telomere and DEGAP (TelSeeker).

Independent motif-positive ends or linker extensions are per-end evidence; never
turn them into automatic whole-chromosome gap-free T2T claims.
"""
from __future__ import annotations

from collections import OrderedDict
import json
import re
from typing import Any

try:
    from render_refinement_report import (
        badge_bi,
        bi,
        callout,
        esc,
        fmt_int,
        status_badge,
        workbench_page,
    )
except ModuleNotFoundError:
    from .render_refinement_report import (
        badge_bi,
        bi,
        callout,
        esc,
        fmt_int,
        status_badge,
        workbench_page,
    )

TOOL_NAMES: dict[str, str] = {
    "degap": "DEGAP (TelSeeker)",
    "teloclip": "Teloclip",
    "telocomp": "TeloComp",
}

CGAT_BRAND_SVG = (
    '<span class="cgat-brand-icon" aria-hidden="true">'
    '<svg width="22" height="22" viewBox="0 0 8 8" fill="none">'
    '<path fill="var(--logo-navy)" d="M4 0 5 1 4 2 3 1Z"/>'
    '<path fill="var(--logo-red)" d="M0 2h2l1 1 1-1 1 1 1-1h2L5 5 4 4 3 5Z"/>'
    '<path fill="var(--logo-navy)" d="M3 5 4 6 3 7 2 6Z"/>'
    '<path fill="var(--logo-navy)" d="M5 5 6 6 5 7 4 6Z"/>'
    '<path fill="var(--logo-navy)" d="M3 7 4 8H2Z"/>'
    '<path fill="var(--logo-navy)" d="M5 7 6 8H4Z"/>'
    "</svg></span>"
)

REASON_EXPLANATIONS: dict[str, tuple[str, str]] = {
    "accepted": ("双端锚点核验与独立分子佐证通过，已准入交付", "Passed anchor certificate and molecule corroboration; admitted"),
    "not_targeted": ("父本该端已检出端粒信号，无需重新延伸", "Terminal motif already present in parent; not targeted"),
    "no_connections": ("原生工具执行完成，但未找到满足阈值的端粒连接序列", "Native tool ran cleanly; no qualifying telomeric linker found"),
    "all_ends_already_positive": ("输入组装全部染色体端均已呈端粒阳性，无需修补", "All chromosome ends already motif-positive in input; skipped"),
    "no_consensus_motif": ("输入组装端粒投票未形成共识 Motif，跳过自动延伸", "No consensus telomere motif voted from input; skipped"),
    "unchanged": ("候选与父本末端序列一致，无新增延伸", "Candidate matches parent end; no net extension"),
    "no_candidate": ("该端未产出候选延伸序列", "No candidate extension produced for this end"),
    "insufficient_support": ("候选延伸未达到最小独立分子佐证要求，按严格准入规则不予采纳", "Candidate below minimum independent molecule corroboration; withheld"),
    "insufficient_read_support": ("候选比对未达到独立 read 佐证下界，未予采纳", "Below minimum independent read corroboration; withheld"),
    "anchor_mismatch": ("候选序列未完整保留父本末端非重复侧翼锚点，拒绝采纳", "Candidate altered parent subtelomeric anchor; rejected"),
    "missing_after_motif": ("延伸后末端未检出有效端粒重复信号，未予采纳", "Extended sequence lacked qualifying terminal motif; withheld"),
    "internal_n_introduced": ("延伸引入了内部未知碱基 N，拒绝采纳", "Extension introduced internal N bases; rejected"),
    "failed": ("工具在该批次执行失败", "Tool execution failed in this batch"),
}

Q3_STATUS_LABELS: dict[str, tuple[str, str]] = {
    "already_present": ("精修前已有端粒", "Present Pre-Refine"),
    "recovered": ("LGZ Step 3 已补齐", "Recovered in LGZ Step 3"),
    "extended": ("LGZ Step 3 已延伸", "Extended in LGZ Step 3"),
    "missing": ("精修前缺失待补", "Missing Pre-Refine"),
    "unresolved": ("精修前未解决", "Unresolved Pre-Refine"),
    "absent": ("精修前未检出", "Absent Pre-Refine"),
}

SUPPORT_TIER_LABELS: dict[str, tuple[str, str]] = {
    "multi_molecule": ("多分子独立佐证", "Multi-molecule corroborated"),
    "single_molecule_best": ("单分子最优候选", "Single-molecule best"),
}

REJECTED_DECISIONS = {
    "rejected",
    "insufficient_support",
    "insufficient_read_support",
    "anchor_mismatch",
    "missing_after_motif",
    "internal_n_introduced",
}


def tool_display_name(tool: str) -> str:
    key = str(tool or "").strip().lower()
    return TOOL_NAMES.get(key, str(tool or "Unknown"))


def _safe_json_embed(payload: Any) -> str:
    return (
        json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        .replace("&", "\\u0026")
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


def _classify_end_bucket(row: dict) -> str:
    decision = str(row.get("decision") or "").strip().lower()
    reason = str(row.get("reason") or "").strip().lower()
    if decision == "accepted":
        return "admitted"
    if decision in REJECTED_DECISIONS or reason in REJECTED_DECISIONS or "reject" in decision or "mismatch" in reason:
        return "rejected"
    if bool(row.get("target")):
        return "unresolved"
    if bool(row.get("parent_present")) or bool(row.get("final_present")):
        return "retained"
    return "unresolved"


def _fmt_signed_bp(val: Any) -> str:
    if isinstance(val, int) and not isinstance(val, bool):
        return f"+{val:,} bp" if val > 0 else f"{val:,} bp"
    return "—"


def _nat_sort_key(chrom: str) -> tuple:
    parts = re.split(r"(\d+)", str(chrom or ""))
    return tuple((0, int(p)) if p.isdigit() else (1, p) for p in parts)


TELOMERE_REPORT_STYLE = """<style>
.tel-nav-row{display:flex;align-items:center;justify-content:space-between;gap:.5rem .85rem;flex-wrap:wrap}
.tel-nav-left,.tel-nav-right{display:flex;align-items:center;gap:.4rem;flex-wrap:wrap}
.tel-nav-pill{display:inline-flex;align-items:center;gap:.3rem;padding:3px 10px;border-radius:999px;border:1px solid var(--border-default);background:var(--surface-panel);color:var(--text-secondary);font-size:var(--text-xs);font-weight:500;text-decoration:none;white-space:nowrap}
.tel-nav-pill:hover{background:var(--surface-subtle);color:var(--text-primary);border-color:var(--border-strong);text-decoration:none}
.tel-nav-pill.is-active{border-color:var(--brand);background:var(--brand-soft);color:var(--brand);font-weight:600}
.tel-ext-btn{display:inline-flex;align-items:center;gap:.3rem;padding:4px 11px;border-radius:999px;border:1px solid var(--tone-ok-line);background:var(--tone-ok-bg);color:var(--tone-ok-ink);font-size:var(--text-xs);font-weight:600;text-decoration:none;white-space:nowrap}
.tel-ext-btn:hover{filter:brightness(.97);text-decoration:none}
.tel-kpi-grid{display:grid;grid-template-columns:repeat(6,minmax(0,1fr));gap:.65rem;margin:.7rem 0}
.tel-kpi-card{background:var(--surface-subtle);border:1px solid var(--border-subtle);border-radius:var(--radius-sm);padding:.65rem .8rem;min-width:0}
.tel-kpi-lbl{font-size:.74rem;font-weight:500;color:var(--text-muted);margin-bottom:.2rem}
.tel-kpi-val{font-size:1.18rem;font-weight:650;color:var(--text-primary);font-variant-numeric:tabular-nums;line-height:1.25}
.tel-kpi-val.is-ok{color:var(--tone-ok-ink)}
.tel-kpi-val.is-accent{color:var(--brand)}
.tel-kpi-val.is-warn{color:var(--tone-warn-ink)}
.tel-kpi-sub{margin-top:.2rem;font-size:.74rem;color:var(--text-muted);font-variant-numeric:tabular-nums;overflow-wrap:anywhere}
.tel-meta-bar{display:flex;flex-wrap:wrap;gap:.45rem 1.2rem;align-items:center;padding:.55rem .8rem;border:1px solid var(--border-subtle);border-radius:var(--radius-sm);background:var(--surface-subtle);font-size:.81rem;color:var(--text-secondary);margin-bottom:.65rem}
.tel-meta-bar b{color:var(--text-primary);font-weight:600}
.tel-tracks-grid{display:grid;gap:.45rem;margin:.55rem 0 .85rem}
.tel-track-row{display:grid;grid-template-columns:minmax(88px,140px) minmax(135px,215px) minmax(56px,1fr) minmax(135px,215px);align-items:center;gap:.65rem;padding:.45rem .7rem;border:1px solid var(--border-subtle);border-radius:var(--radius-sm);background:var(--surface-subtle)}
.tel-track-chr{font:600 .84rem/1.25 var(--font-mono);color:var(--text-primary);overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.tel-track-backbone{position:relative;height:10px;border-radius:999px;background:var(--ds-0);opacity:.82}
.tel-end-btn{display:inline-flex;align-items:center;justify-content:space-between;gap:.4rem;width:100%;padding:4px 9px;border-radius:4px;border:1px solid var(--border-default);background:var(--surface-panel);color:var(--text-primary);font:500 .78rem/1.3 var(--font-sans);cursor:pointer;text-align:left;transition:border-color .12s,background .12s}
.tel-end-btn:hover{border-color:var(--brand);background:var(--surface-hover)}
.tel-end-btn.st-admitted{border-color:var(--tone-ok-line);background:var(--tone-ok-bg);color:var(--tone-ok-ink)}
.tel-end-btn.st-retained{border-color:var(--border-subtle);background:var(--surface-panel)}
.tel-end-btn.st-unresolved{border-color:var(--tone-warn-line);background:var(--tone-warn-bg);color:var(--tone-warn-ink)}
.tel-end-btn.st-rejected{border-color:var(--tone-err-line);background:var(--tone-err-bg);color:var(--tone-err-ink)}
.tel-end-left{display:inline-flex;align-items:center;gap:.38rem;min-width:0}
.tel-dot{display:inline-block;width:9px;height:9px;border-radius:50%;flex-shrink:0}
.tel-dot.st-admitted{background:var(--gen-closed)}
.tel-dot.st-retained{background:var(--ds-1)}
.tel-dot.st-unresolved{background:var(--gen-patch)}
.tel-dot.st-rejected{background:var(--gen-rejected)}
.tel-side-code{font:700 .72rem/1 var(--font-mono);opacity:.82}
.tel-end-delta{font:600 .73rem/1 var(--font-mono);white-space:nowrap}
.tel-toolbar{display:flex;align-items:center;justify-content:space-between;gap:.55rem .85rem;flex-wrap:wrap;margin:.6rem 0}
.tel-filter-group{display:inline-flex;flex-wrap:wrap;gap:2px;padding:2px;border:1px solid var(--border-subtle);border-radius:6px;background:var(--surface-muted)}
.tel-filter-btn{border:0;background:transparent;color:var(--text-secondary);padding:4px 10px;border-radius:4px;font:500 var(--text-xs)/1.3 var(--font-sans);cursor:pointer}
.tel-filter-btn.is-active{background:var(--surface-panel);color:var(--brand);font-weight:650;box-shadow:0 1px 2px rgba(15,23,42,.08)}
.tel-search{height:30px;min-width:210px;padding:0 10px;border:1px solid var(--border-default);border-radius:var(--radius-sm);background:var(--surface-panel);color:var(--text-primary);font:inherit;font-size:var(--text-sm)}
.tel-table-wrap{border:1px solid var(--border-subtle);border-radius:var(--radius);overflow-x:auto;background:var(--surface-panel)}
.tel-table{width:100%;border-collapse:collapse;font-size:.82rem;text-align:left}
.story-tip{position:relative;display:inline-flex;align-items:center;justify-content:center;width:16px;height:16px;border-radius:999px;border:1px solid var(--border-default);background:var(--surface-subtle);color:var(--text-muted);font:700 10px/1 var(--font-sans);cursor:help;vertical-align:middle;margin-left:.32rem;flex-shrink:0;user-select:none}
.story-tip:hover,.story-tip:focus-visible{border-color:var(--brand);color:var(--brand);background:var(--brand-soft);outline:none}
.story-tip-pop{display:none;position:absolute;left:50%;top:calc(100% + 6px);transform:translateX(-50%);z-index:40;width:max-content;max-width:min(340px,78vw);padding:.5rem .68rem;border-radius:var(--radius-sm);border:1px solid var(--border-default);background:var(--surface-panel);color:var(--text-primary);font-size:.75rem;font-weight:400;line-height:1.45;text-align:left;white-space:normal;box-shadow:0 8px 24px rgba(15,23,42,.16)}
.story-tip:hover .story-tip-pop,.story-tip:focus-visible .story-tip-pop,.story-tip:focus-within .story-tip-pop{display:block}
.story-more{margin:.45rem 0 0;border:1px solid var(--border-subtle);border-radius:var(--radius-sm);background:var(--surface-subtle)}
.story-more>summary{list-style:none;cursor:pointer;display:flex;align-items:center;justify-content:space-between;gap:.5rem;padding:.34rem .62rem;font-size:.76rem;font-weight:600;color:var(--text-secondary);user-select:none}
.story-more>summary::-webkit-details-marker{display:none}
.story-more>summary::before{content:"▸";display:inline-block;margin-right:.35rem;font-size:.75em;color:var(--text-muted);transition:transform .12s}
.story-more[open]>summary::before{transform:rotate(90deg)}
.story-more-body{padding:.45rem .62rem .55rem;border-top:1px solid var(--border-subtle);background:var(--surface-panel);border-radius:0 0 var(--radius-sm) var(--radius-sm)}
.tel-sum-strip{display:flex;flex-wrap:wrap;align-items:center;gap:.35rem .85rem;margin:.45rem 0 0;padding:.45rem .68rem;border:1px solid var(--border-subtle);border-radius:var(--radius-sm);background:var(--surface-subtle);font-size:.81rem;color:var(--text-secondary)}
.tel-sum-strip b{color:var(--text-primary);font-weight:600}
.tel-table th,.tel-table td{padding:7px 10px;border-bottom:1px solid var(--border-subtle);vertical-align:middle}
.tel-table thead th{background:var(--surface-subtle);color:var(--text-secondary);font-size:.76rem;font-weight:600;white-space:nowrap}
.tel-table tbody tr{cursor:pointer;transition:background .1s}
.tel-table tbody tr:hover{background:var(--surface-subtle)}
.tel-table tbody tr.is-hidden{display:none}
.tel-table tbody tr:last-child>*{border-bottom:0}
.tel-tool-cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(240px,1fr));gap:.75rem;margin:.65rem 0}
.tel-tool-card{border:1px solid var(--border-subtle);border-radius:var(--radius);background:var(--surface-subtle);padding:.8rem .95rem;display:flex;flex-direction:column;gap:.45rem}
.tel-tool-card.is-primary{border-color:var(--tone-ok-line);background:var(--surface-panel)}
.tel-tool-head{display:flex;align-items:center;justify-content:space-between;gap:.5rem;flex-wrap:wrap}
.tel-tool-title{font-weight:650;font-size:.92rem;color:var(--text-primary)}
.tel-tool-metrics{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:.4rem;padding-top:.35rem;border-top:1px solid var(--border-subtle)}
.tel-tool-m small{display:block;font-size:.71rem;color:var(--text-muted)}
.tel-tool-m b{font-size:.92rem;font-variant-numeric:tabular-nums;color:var(--text-primary)}
dialog.tel-dialog{width:min(880px,calc(100vw - 24px));max-height:calc(100vh - 32px);padding:0;border:1px solid var(--border-default);border-radius:var(--radius);background:var(--surface-panel);color:var(--text-primary);box-shadow:0 20px 48px rgba(15,23,42,.24)}
dialog.tel-dialog::backdrop{background:rgba(15,23,42,.45);backdrop-filter:blur(2px)}
.tel-dlg-head{display:flex;align-items:center;justify-content:space-between;gap:.75rem;padding:.75rem 1rem;border-bottom:1px solid var(--border-subtle);background:var(--surface-subtle)}
.tel-dlg-head h3{margin:0;font-size:.98rem;font-weight:650;display:flex;align-items:center;gap:.5rem;flex-wrap:wrap}
.tel-dlg-close{border:1px solid var(--border-default);background:var(--surface-panel);color:var(--text-secondary);border-radius:4px;padding:3px 10px;font:500 var(--text-xs)/1.3 var(--font-sans);cursor:pointer}
.tel-dlg-body{padding:.9rem 1rem 1.05rem;overflow-y:auto;max-height:calc(100vh - 96px)}
.tel-svg-box{border:1px solid var(--border-subtle);border-radius:var(--radius-sm);background:var(--surface-subtle);padding:.55rem .7rem;margin-bottom:.75rem}
.tel-svg-box svg{display:block;width:100%;height:auto}
.tel-kv-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(195px,1fr));gap:.5rem .75rem;padding:.65rem .8rem;border:1px solid var(--border-subtle);border-radius:var(--radius-sm);background:var(--surface-subtle)}
.tel-kv-cell{display:flex;flex-direction:column;gap:.12rem;min-width:0}
.tel-kv-cell small{font-size:.73rem;color:var(--text-muted);font-weight:500}
.tel-kv-cell span{font-size:.82rem;color:var(--text-primary);font-weight:600;overflow-wrap:anywhere;font-variant-numeric:tabular-nums}
.tel-verdict{margin-top:.7rem;padding:.6rem .8rem;border-radius:var(--radius-sm);border:1px solid var(--border-subtle);background:var(--surface-subtle);font-size:.82rem;color:var(--text-secondary)}
.tel-verdict.is-ok{border-color:var(--tone-ok-line);background:var(--tone-ok-bg);color:var(--tone-ok-ink)}
.tel-verdict.is-warn{border-color:var(--tone-warn-line);background:var(--tone-warn-bg);color:var(--tone-warn-ink)}
.tel-verdict.is-err{border-color:var(--tone-err-line);background:var(--tone-err-bg);color:var(--tone-err-ink)}
@media (max-width:1080px){.tel-kpi-grid{grid-template-columns:repeat(3,minmax(0,1fr))}}
@media (max-width:760px){
  .tel-kpi-grid{grid-template-columns:repeat(2,minmax(0,1fr))}
  .tel-track-row{grid-template-columns:minmax(0,1fr);gap:.4rem}
  .tel-track-backbone{display:none}
}
</style>"""

TELOMERE_INSPECTOR_JS = r"""<script data-cgat-ui="1">
(()=>{
  const dataEl=document.getElementById('tel-report-data');
  if(!dataEl)return;
  const payload=JSON.parse(dataEl.textContent);
  const ends=payload.ends||{};
  const isZh=()=>document.documentElement.dataset.lang==='zh';
  const fmt=n=>(typeof n==='number'&&Number.isFinite(n))?n.toLocaleString():'—';
  const fmtSigned=n=>(typeof n==='number'&&Number.isFinite(n))?(n>0?'+'+n.toLocaleString()+' bp':n.toLocaleString()+' bp'):'—';

  // Filter & search
  const root=document.querySelector('[data-tel-filter-root]');
  if(root){
    let st='all',q='';
    const countNode=root.querySelector('[data-tel-count]');
    const apply=()=>{
      let shown=0,total=0;
      root.querySelectorAll('tbody tr[data-end-key]').forEach(tr=>{
        total++;
        const okSt=(st==='all')||(tr.dataset.bucket===st);
        const okQ=!q||(tr.textContent||'').toLowerCase().includes(q);
        const vis=okSt&&okQ;
        tr.classList.toggle('is-hidden',!vis);
        if(vis)shown++;
      });
      if(countNode)countNode.textContent=shown+' / '+total;
    };
    root.querySelectorAll('[data-tel-filter]').forEach(btn=>{
      btn.addEventListener('click',()=>{
        st=btn.dataset.telFilter||'all';
        root.querySelectorAll('[data-tel-filter]').forEach(b=>b.classList.toggle('is-active',b===btn));
        apply();
      });
    });
    const inp=root.querySelector('[data-tel-search]');
    if(inp){
      inp.addEventListener('input',()=>{
        q=(inp.value||'').trim().toLowerCase();
        apply();
      });
    }
    apply();
  }

  const dlg=document.getElementById('tel-inspector-dialog');
  const dlgClose=document.getElementById('tel-dlg-close');
  if(dlg&&dlgClose){
    dlgClose.addEventListener('click',()=>dlg.close());
    dlg.addEventListener('click',ev=>{if(ev.target===dlg)dlg.close();});
  }

  const svgSeed=document.getElementById('tel-svg-seed');
  const SVG_NS=svgSeed&&svgSeed.content&&svgSeed.content.firstChild?svgSeed.content.firstChild.namespaceURI:'';
  function svgEl(tag,attrs){
    const el=SVG_NS?document.createElementNS(SVG_NS,tag):document.createElement(tag);
    for(const [k,v] of Object.entries(attrs||{}))el.setAttribute(k,String(v));
    return el;
  }

  function buildTerminalSvg(rec){
    const svg=svgEl('svg',{viewBox:'0 0 680 132',role:'img','aria-label':'Terminal window schematic'});
    const isLeft=rec.side==='L';
    const winStart=typeof rec.window_start==='number'?rec.window_start:0;
    const winEnd=typeof rec.window_end==='number'&&rec.window_end>winStart?rec.window_end:(winStart+2000);
    const winSpan=Math.max(1,winEnd-winStart);
    const x0=130,w=410,extMax=110;
    const zh=isZh();

    // Rail labels
    const t1=svgEl('text',{x:12,y:40,fill:'var(--text-secondary)','font-size':'11.5','font-weight':'600'});
    t1.textContent=zh?'父本末端 (2 kb)':'Parent window (2 kb)';
    svg.appendChild(t1);
    const t2=svgEl('text',{x:12,y:92,fill:'var(--text-secondary)','font-size':'11.5','font-weight':'600'});
    t2.textContent=rec.tool_label||(zh?'精修结果':'Tool output');
    svg.appendChild(t2);

    // Parent window bar
    const pX=isLeft?(x0+extMax):x0;
    svg.appendChild(svgEl('rect',{x:pX,y:28,width:w,height:16,rx:3,fill:'var(--ds-0)',opacity:'0.28'}));
    const intervals=Array.isArray(rec.signal_intervals)?rec.signal_intervals:[];
    intervals.forEach(iv=>{
      if(Array.isArray(iv)&&iv.length>=2){
        const a=Math.max(0,Math.min(winSpan,iv[0]-winStart));
        const b=Math.max(a,Math.min(winSpan,iv[1]-winStart));
        const ix=pX+(w*a/winSpan);
        const iw=Math.max(4,w*(b-a)/winSpan);
        svg.appendChild(svgEl('rect',{x:ix.toFixed(1),y:27,width:iw.toFixed(1),height:18,rx:2,fill:'var(--gen-tel)'}));
      }
    });
    if(!intervals.length&&rec.parent_present){
      const tx=isLeft?pX:(pX+w-36);
      svg.appendChild(svgEl('rect',{x:tx,y:27,width:36,height:18,rx:2,fill:'var(--gen-tel)'}));
    }
    const cLbl=svgEl('text',{x:pX,y:21,fill:'var(--text-muted)','font-size':'10'});
    cLbl.textContent=`${fmt(winStart)} .. ${fmt(winEnd)} bp (${isLeft?"5' L":"3' R"})`;
    svg.appendChild(cLbl);

    // Output bar + extension segment
    svg.appendChild(svgEl('rect',{x:pX,y:80,width:w,height:16,rx:3,fill:'var(--ds-0)',opacity:'0.45'}));
    if(rec.final_present&&!rec.accepted_delta_bp){
      const tx=isLeft?pX:(pX+w-36);
      svg.appendChild(svgEl('rect',{x:tx,y:79,width:36,height:18,rx:2,fill:'var(--gen-tel)'}));
    }
    const propBp=typeof rec.native_delta_bp==='number'?rec.native_delta_bp:0;
    const accBp=typeof rec.accepted_delta_bp==='number'?rec.accepted_delta_bp:0;
    const showBp=accBp>0?accBp:propBp;
    if(showBp>0){
      const extW=Math.max(18,Math.min(extMax-8,Math.round(Math.log10(showBp+10)*24)));
      const ex=isLeft?(pX-extW-2):(pX+w+2);
      const col=accBp>0?'var(--gen-closed)':'var(--gen-patch)';
      svg.appendChild(svgEl('rect',{x:ex,y:78,width:extW,height:20,rx:3,fill:col}));
      const eTxt=svgEl('text',{x:ex+extW/2,y:72,'text-anchor':'middle',fill:col,'font-size':'10.5','font-weight':'700'});
      eTxt.textContent=`+${fmt(showBp)} bp`;
      svg.appendChild(eTxt);
    }else if(rec.target){
      const tx=isLeft?(pX-46):(pX+w+8);
      const mTxt=svgEl('text',{x:tx,y:92,fill:'var(--tone-warn-ink)','font-size':'10.5','font-weight':'600'});
      mTxt.textContent=zh?'0 bp':'0 bp';
      svg.appendChild(mTxt);
    }

    // Legend row
    const leg=svgEl('text',{x:pX,y:118,fill:'var(--text-muted)','font-size':'10'});
    leg.textContent=zh?'绿色：检出端粒重复信号 / 准入延伸 · 蓝色：染色体末端窗口 · 琥珀色：未采纳原生候选':'Green: telomere motif signal / admitted extension · Blue: chromosome window · Amber: withheld candidate';
    svg.appendChild(leg);
    return svg;
  }

  function addKv(grid,zhLbl,enLbl,valText){
    const cell=document.createElement('div');cell.className='tel-kv-cell';
    const sm=document.createElement('small');sm.textContent=isZh()?zhLbl:enLbl;
    const sp=document.createElement('span');sp.textContent=valText;
    cell.append(sm,sp);grid.appendChild(cell);
  }

  function openEndModal(endKey,preferredTool){
    const item=ends[endKey];
    if(!item||!dlg||typeof dlg.showModal!=='function')return;
    const titleEl=document.getElementById('tel-dlg-title');
    const bodyEl=document.getElementById('tel-dlg-body');
    const actionsEl=document.getElementById('tel-dlg-actions');
    if(!titleEl||!bodyEl||!actionsEl)return;

    const zh=isZh();
    const sideText=item.side==='L'?(zh?"5' 左端 (L)":"5' Left (L)"):(zh?"3' 右端 (R)":"3' Right (R)");
    titleEl.textContent=`${item.chrom} · ${sideText}`;
    bodyEl.replaceChildren();
    actionsEl.replaceChildren();

    const records=Array.isArray(item.tools)?item.tools:[item];
    let activeIdx=0;
    if(preferredTool){
      const found=records.findIndex(r=>r.tool===preferredTool);
      if(found>=0)activeIdx=found;
    }

    const tabBar=document.createElement('div');
    tabBar.style.cssText='display:flex;gap:6px;flex-wrap:wrap;margin-bottom:10px';
    const detailPane=document.createElement('div');

    function renderRecord(idx){
      const rec=records[idx];
      detailPane.replaceChildren();
      actionsEl.replaceChildren();
      if(rec.native_end_href||rec.native_global_href){
        const a=document.createElement('a');
        a.className='tel-ext-btn';
        a.href=rec.native_end_href||rec.native_global_href;
        a.target='_blank';a.rel='noopener noreferrer';
        a.textContent=zh?'查看 DEGAP (TelSeeker) 原生延伸过程 ↗':'DEGAP (TelSeeker) native process ↗';
        actionsEl.appendChild(a);
      }
      if(rec.tool_report_href){
        const a2=document.createElement('a');
        a2.className='tel-nav-pill';
        a2.href=rec.tool_report_href;
        a2.textContent=zh?`${rec.tool_label} 报告 ↗`:`${rec.tool_label} report ↗`;
        actionsEl.appendChild(a2);
      }

      const svgBox=document.createElement('div');svgBox.className='tel-svg-box';
      svgBox.appendChild(buildTerminalSvg(rec));
      detailPane.appendChild(svgBox);

      const sumStrip=document.createElement('div');sumStrip.className='tel-sum-strip';
      const stTxt=rec.bucket==='admitted'?(zh?'已采纳延伸':'Admitted'):(rec.bucket==='retained'?(zh?'原有端粒保留':'Existing retained'):(rec.bucket==='rejected'?(zh?'质控拦截':'Rejected'):(zh?'未延伸':'Unresolved')));
      const s1=document.createElement('span');s1.innerHTML=`<b>${stTxt}</b> · ${fmtSigned(rec.accepted_delta_bp)}`;
      const s2=document.createElement('span');s2.textContent=`${zh?'基序':'Motif'}: ${rec.before_rule_ids||'∅'} → ${rec.after_rule_ids||'∅'}`;
      sumStrip.append(s1,s2);
      if(rec.distinct_molecules!=null){const s3=document.createElement('span');s3.textContent=`${zh?'支持分子':'Molecules'}: ${rec.distinct_molecules}`;sumStrip.append(s3);}
      const tip=document.createElement('span');tip.className='story-tip';tip.tabIndex=0;tip.setAttribute('role','button');tip.textContent='?';
      const pop=document.createElement('span');pop.className='story-tip-pop';pop.textContent=(zh?rec.reason_zh:rec.reason_en)+(rec.reason?` (${rec.reason})`:'');
      tip.appendChild(pop);sumStrip.appendChild(tip);
      detailPane.appendChild(sumStrip);

      const det=document.createElement('details');det.className='story-more';
      const sm=document.createElement('summary');sm.textContent=zh?'质控与规则明细':'QC & rule details';
      const bd=document.createElement('div');bd.className='story-more-body';
      const kv=document.createElement('div');kv.className='tel-kv-grid';
      addKv(kv,'精修前状态','Pre-Refinement Status',`${zh?rec.q3_zh:rec.q3_en} (${rec.q3_status||'—'})`);
      addKv(kv,'父本端粒存在 / 待补目标','Parent motif / Target',`${rec.parent_present?(zh?'父本阳性':'Parent +'):(zh?'父本缺失':'Parent −')} · ${rec.target?(zh?'待修补目标':'Target end'):(zh?'非目标端':'Non-target')}`);
      addKv(kv,'规则匹配','Matched rules',`${rec.before_rule_ids||'∅'} → ${rec.after_rule_ids||'∅'}`);
      addKv(kv,'原生 / 准入延伸','Native / Admitted Δ bp',`${fmtSigned(rec.native_delta_bp)}  /  ${fmtSigned(rec.accepted_delta_bp)}`);
      addKv(kv,'准入结论','Admission decision',`${rec.decision||'—'} (final: ${rec.final_present===true?'+':(rec.final_present===false?'−':'—')})`);
      addKv(kv,'佐证分级','Support tier',rec.tier_zh?(zh?`${rec.tier_zh} (${rec.support_tier})`:`${rec.tier_en} (${rec.support_tier})`):(rec.support_tier||'—'));
      addKv(kv,'支持分子数','Corroborating molecules',rec.distinct_molecules!=null?String(rec.distinct_molecules):'—');
      addKv(kv,'原因代码','Reason code',rec.reason||'—');
      bd.appendChild(kv);det.append(sm,bd);
      detailPane.appendChild(det);
    }

    if(records.length>1){
      records.forEach((r,i)=>{
        const b=document.createElement('button');
        b.type='button';
        b.className='tel-nav-pill'+(i===activeIdx?' is-active':'');
        b.textContent=`${r.tool_label} · ${fmtSigned(r.accepted_delta_bp)}`;
        b.addEventListener('click',()=>{
          activeIdx=i;
          [...tabBar.children].forEach((c,ci)=>c.classList.toggle('is-active',ci===i));
          renderRecord(i);
        });
        tabBar.appendChild(b);
      });
      bodyEl.appendChild(tabBar);
    }
    bodyEl.appendChild(detailPane);
    renderRecord(activeIdx);
    dlg.showModal();
  }

  document.addEventListener('click',ev=>{
    const trigger=ev.target.closest('[data-open-end]');
    if(trigger){
      if(ev.target.closest('a'))return;
      openEndModal(trigger.dataset.openEnd,trigger.dataset.openTool||'');
    }
  });
})();
</script>"""


def _serialize_end_record(
    row: dict,
    before_entry: dict | None,
    *,
    native_view: dict | None = None,
    tool_report_href: str | None = None,
) -> dict:
    tool = str(row.get("tool") or "")
    t_label = tool_display_name(tool)
    end_key = f"{row.get('chrom')}.{row.get('side')}"
    q3_code = str(row.get("q3_status") or "")
    q3_zh, q3_en = Q3_STATUS_LABELS.get(q3_code, (q3_code or "未记录", q3_code or "Not recorded"))
    reason_code = str(row.get("reason") or "")
    r_zh, r_en = REASON_EXPLANATIONS.get(
        reason_code,
        (f"记录状态：{reason_code or '—'}", f"Recorded status: {reason_code or '—'}"),
    )
    tier_code = row.get("support_tier")
    tier_zh, tier_en = SUPPORT_TIER_LABELS.get(str(tier_code or ""), ("", ""))
    b_info = before_entry or {}
    nv = native_view or {}
    end_hrefs = nv.get("end_hrefs") or {}
    return {
        "end_key": end_key,
        "tool": tool,
        "tool_label": t_label,
        "chrom": row.get("chrom"),
        "side": row.get("side"),
        "bucket": _classify_end_bucket(row),
        "q3_status": q3_code,
        "q3_zh": q3_zh,
        "q3_en": q3_en,
        "parent_present": bool(row.get("parent_present")),
        "target": bool(row.get("target")),
        "native_status": row.get("native_status"),
        "native_delta_bp": row.get("native_delta_bp"),
        "accepted_delta_bp": row.get("accepted_delta_bp"),
        "decision": row.get("decision"),
        "reason": reason_code,
        "reason_zh": r_zh,
        "reason_en": r_en,
        "support_tier": tier_code,
        "tier_zh": tier_zh,
        "tier_en": tier_en,
        "distinct_molecules": row.get("distinct_molecules"),
        "before_rule_ids": row.get("before_rule_ids") or "",
        "after_rule_ids": row.get("after_rule_ids") or "",
        "final_present": row.get("final_present"),
        "window_start": b_info.get("window_start"),
        "window_end": b_info.get("window_end"),
        "signal_intervals": b_info.get("report_signal_intervals") or [],
        "native_end_href": end_hrefs.get(end_key),
        "native_global_href": nv.get("global_href") if tool == "degap" else None,
        "tool_report_href": tool_report_href,
    }


def _parent_meta_bar_html(parent: dict, motif_votes: dict | None) -> str:
    pid = str(parent.get("parent_id") or "—")
    psha = str(parent.get("assembly_sha256") or "—")
    psha_short = psha[:12] + "…" if len(psha) > 16 else psha
    pmetrics = parent.get("parent_metrics") or {}
    cand_txt = (
        " · ".join(
            f"{tool_display_name(t)} (closed={v.get('closed', 0)}, accepted={v.get('accepted_edits', 0)})"
            for t, v in pmetrics.items()
            if isinstance(v, dict)
        )
        or "—"
    )
    votes_txt = (
        ", ".join(f"{esc(m)}: {fmt_int(c)}" for m, c in (motif_votes or {}).items())
        if motif_votes
        else "—"
    )
    return (
        '<div class="tel-meta-bar">'
        f'<span>{bi("输入父本组装：", "Parent assembly: ")}<b>{esc(pid)}</b> <code title="{esc(psha)}">{esc(psha_short)}</code></span>'
        f'<span>{bi("候选缺口精修父本：", "Considered gap parents: ")}<span>{esc(cand_txt)}</span></span>'
        f'<span>{bi("端粒共识 Motif 投票：", "Telomere motif votes: ")}<code>{votes_txt}</code></span>'
        "</div>"
    )


def _bucket_badge(bucket: str, decision: Any) -> str:
    if bucket == "admitted":
        return badge_bi("已采纳延伸", "Admitted", "ok")
    if bucket == "retained":
        return badge_bi("原有阳性保留", "Retained +", "info")
    if bucket == "rejected":
        return badge_bi("未通过准入", "Rejected", "err")
    return badge_bi(f"未解决 ({decision or '—'})", f"Unresolved ({decision or '—'})", "warn")


def _inspector_dialog_html() -> str:
    return (
        '<template id="tel-svg-seed"><svg></svg></template>'
        '<dialog id="tel-inspector-dialog" class="tel-dialog">'
        '<div class="tel-dlg-head">'
        '<h3 id="tel-dlg-title">Chromosome End</h3>'
        '<div style="display:flex;align-items:center;gap:.45rem;flex-wrap:wrap">'
        '<div id="tel-dlg-actions" style="display:inline-flex;gap:.4rem;flex-wrap:wrap"></div>'
        '<button type="button" id="tel-dlg-close" class="tel-dlg-close">'
        + bi("关闭", "Close")
        + "</button></div></div>"
        '<div id="tel-dlg-body" class="tel-dlg-body"></div>'
        "</dialog>"
    )


def render_tool_telomere_report(
    tool: str,
    parent: dict,
    census: dict | None,
    tool_record: dict | None,
    rows: list[dict],
    *,
    batch: str = "",
    sibling_tools: tuple[str, ...] | list[str] = (),
    native_view: dict | None = None,
    include_overview_link: bool = True,
) -> str:
    """Render formal CGAT workbench report for a single telomere tool (e.g. DEGAP (TelSeeker))."""
    tool_key = str(tool or "").strip().lower()
    disp = tool_display_name(tool_key)
    if tool_key == "degap":
        title_zh = "DEGAP (TelSeeker) 报告"
        title_en = "DEGAP (TelSeeker) Report"
        role_zh, role_en = "端粒精修专项", "Telomere Refinement"
    else:
        title_zh = f"{disp} 端粒评估报告"
        title_en = f"{disp} Telomere Report"
        role_zh, role_en = "单工具端粒评估", "Single-Tool Evaluation"

    census_data = census or {}
    before_map = census_data.get("before") or {}
    motif_votes = census_data.get("counts") or {}
    rec = tool_record or {}
    t_status = str(rec.get("status") or (rows[0].get("native_status") if rows else "published"))

    # Navigation bar
    nav_left = []
    if include_overview_link:
        nav_left.append(
            '<a class="tel-nav-pill" href="../../../report.html#telomere-refinement">'
            + bi("← 返回主报告", "← Main report")
            + "</a>"
        )
    nav_left.append(
        '<a class="tel-nav-pill" href="../report.html">'
        + bi("← 端粒跨工具对比", "← Telomere comparison")
        + "</a>"
    )
    for sib in sibling_tools:
        s_key = str(sib).strip().lower()
        s_cls = "tel-nav-pill is-active" if s_key == tool_key else "tel-nav-pill"
        s_href = "report.html" if s_key == tool_key else f"../{esc(s_key)}/report.html"
        nav_left.append(f'<a class="{s_cls}" href="{s_href}">{esc(tool_display_name(s_key))}</a>')

    nav_right = []
    nv = native_view or {}
    if nv.get("global_href"):
        nav_right.append(
            f'<a class="tel-ext-btn" href="{esc(nv["global_href"])}" target="_blank" rel="noopener noreferrer">'
            + bi("查看 DEGAP (TelSeeker) 原生延伸过程 ↗", "DEGAP (TelSeeker) native process ↗")
            + "</a>"
        )
    nav_html = (
        '<div class="tel-nav-row">'
        f'<div class="tel-nav-left">{"".join(nav_left)}</div>'
        f'<div class="tel-nav-right">{"".join(nav_right)}</div>'
        "</div>"
    )

    # KPI statistics
    total_ends = len(rows)
    target_ends = sum(1 for r in rows if r.get("target"))
    native_ext_ends = sum(
        1 for r in rows if isinstance(r.get("native_delta_bp"), int) and r["native_delta_bp"] > 0
    )
    admitted_ends = sum(1 for r in rows if r.get("decision") == "accepted")
    admitted_bp = sum(
        r["accepted_delta_bp"]
        for r in rows
        if isinstance(r.get("accepted_delta_bp"), int) and r["accepted_delta_bp"] > 0
    )
    native_bp = sum(
        r["native_delta_bp"]
        for r in rows
        if isinstance(r.get("native_delta_bp"), int) and r["native_delta_bp"] > 0
    )
    before_pos = sum(1 for r in rows if r.get("parent_present"))
    final_pos_known = [r for r in rows if isinstance(r.get("final_present"), bool)]
    final_pos = (
        sum(1 for r in final_pos_known if r.get("final_present"))
        if final_pos_known
        else (before_pos + admitted_ends)
    )
    chrom_order = sorted({str(r.get("chrom") or "") for r in rows if r.get("chrom")}, key=_nat_sort_key)

    kpi_html = (
        '<div class="tel-kpi-grid">'
        f'<div class="tel-kpi-card"><div class="tel-kpi-lbl">{bi("总染色体端数 (2N)", "Total Ends (2N)")}</div>'
        f'<div class="tel-kpi-val">{fmt_int(total_ends)}</div>'
        f'<div class="tel-kpi-sub">{bi(f"{len(chrom_order)} 条染色体双端", f"{len(chrom_order)} chromosomes (L/R)")}</div></div>'
        f'<div class="tel-kpi-card"><div class="tel-kpi-lbl">{bi("待修补目标端数", "Target Ends to Extend")}</div>'
        f'<div class="tel-kpi-val is-accent">{fmt_int(target_ends)}</div>'
        f'<div class="tel-kpi-sub">{bi(f"父本原有阳性 {before_pos} 端", f"{before_pos} already positive in parent")}</div></div>'
        f'<div class="tel-kpi-card"><div class="tel-kpi-lbl">{bi(f"{disp} 原生延伸端数", "Native Extended Ends")}</div>'
        f'<div class="tel-kpi-val">{fmt_int(native_ext_ends)}</div>'
        f'<div class="tel-kpi-sub">{bi(f"原生候选 +{native_bp:,} bp", f"Native +{native_bp:,} bp")}</div></div>'
        f'<div class="tel-kpi-card"><div class="tel-kpi-lbl">{bi("CGAT 准入采纳端数", "CGAT Admitted Ends")}</div>'
        f'<div class="tel-kpi-val is-ok">{fmt_int(admitted_ends)}</div>'
        f'<div class="tel-kpi-sub">{bi("通过侧翼锚点与分子佐证", "Certified anchor & corroboration")}</div></div>'
        f'<div class="tel-kpi-card"><div class="tel-kpi-lbl">{bi("采纳净延伸总长", "Admitted Net Growth")}</div>'
        f'<div class="tel-kpi-val is-ok">+{admitted_bp:,} bp</div>'
        f'<div class="tel-kpi-sub">{bi(f"批次状态：{t_status}", f"Status: {t_status}")}</div></div>'
        f'<div class="tel-kpi-card"><div class="tel-kpi-lbl">{bi("最终端粒阳性端数", "Final Motif-Positive Ends")}</div>'
        f'<div class="tel-kpi-val is-ok">{final_pos} / {total_ends}</div>'
        f'<div class="tel-kpi-sub">{bi(f"输入 {before_pos} → 输出 {final_pos}", f"Input {before_pos} → Output {final_pos}")}</div></div>'
        "</div>"
    )

    # Dual-end tracks & serialized modal records
    by_chr: OrderedDict[str, dict[str, dict]] = OrderedDict((c, {}) for c in chrom_order)
    modal_ends: dict[str, dict] = {}
    bucket_counts = {"admitted": 0, "retained": 0, "unresolved": 0, "rejected": 0}
    table_rows_html = []

    sorted_rows = sorted(rows, key=lambda r: (_nat_sort_key(r.get("chrom", "")), 0 if r.get("side") == "L" else 1))
    for r in sorted_rows:
        end_key = f"{r.get('chrom')}.{r.get('side')}"
        serialized = _serialize_end_record(r, before_map.get(end_key), native_view=nv)
        modal_ends[end_key] = serialized
        bkt = serialized["bucket"]
        bucket_counts[bkt] = bucket_counts.get(bkt, 0) + 1
        by_chr.setdefault(str(r.get("chrom") or ""), {})[str(r.get("side") or "L")] = serialized

        side_lbl = "5' L" if r.get("side") == "L" else "3' R"
        q3_zh, q3_en = serialized["q3_zh"], serialized["q3_en"]
        r_zh, r_en = serialized["reason_zh"], serialized["reason_en"]
        rules_txt = f"{serialized['before_rule_ids'] or '∅'} → {serialized['after_rule_ids'] or '∅'}"
        tier_txt = (
            f"{serialized['support_tier']} ({serialized['distinct_molecules']} mol)"
            if serialized.get("support_tier") and serialized.get("distinct_molecules") is not None
            else (str(serialized["support_tier"]) if serialized.get("support_tier") else "—")
        )
        nv_cell = ""
        if serialized.get("native_end_href"):
            nv_cell = (
                f' <a class="tel-nav-pill" href="{esc(serialized["native_end_href"])}" '
                f'target="_blank" rel="noopener noreferrer">{bi("原生过程 ↗", "Native ↗")}</a>'
            )

        table_rows_html.append(
            f'<tr id="end-{esc(end_key)}" data-end-key="{esc(end_key)}" data-bucket="{esc(bkt)}" '
            f'data-open-end="{esc(end_key)}" data-open-tool="{esc(tool_key)}">'
            f'<td class="mono"><b>{esc(r.get("chrom"))}</b></td>'
            f'<td class="mono">{esc(side_lbl)}</td>'
            f'<td>{bi(q3_zh, q3_en)}</td>'
            f'<td>{_bucket_badge(bkt, r.get("decision"))}</td>'
            f'<td class="mono">{esc(_fmt_signed_bp(r.get("native_delta_bp")))}</td>'
            f'<td class="mono"><b>{esc(_fmt_signed_bp(r.get("accepted_delta_bp")))}</b></td>'
            f'<td class="mono">{esc(rules_txt)}</td>'
            f'<td>{esc(tier_txt)}</td>'
            f'<td>{bi(r_zh, r_en)}{nv_cell}</td>'
            "</tr>"
        )

    track_rows_html = []
    for chr_name, sides in by_chr.items():
        cells = []
        for side_code, side_tag in (("L", "5' L"), ("R", "3' R")):
            info = sides.get(side_code)
            if not info:
                cells.append(f'<span class="tel-end-btn"><span class="tel-side-code">{side_tag}</span><span>—</span></span>')
                continue
            bkt = info["bucket"]
            short_zh = {"admitted": "已延伸", "retained": "原有+", "unresolved": "待解决", "rejected": "已拒绝"}[bkt]
            short_en = {"admitted": "Admitted", "retained": "Retained+", "unresolved": "Unresolved", "rejected": "Rejected"}[bkt]
            delta_span = (
                f'<span class="tel-end-delta">+{info["accepted_delta_bp"]:,} bp</span>'
                if isinstance(info.get("accepted_delta_bp"), int) and info["accepted_delta_bp"] > 0
                else ""
            )
            cells.append(
                f'<button type="button" class="tel-end-btn st-{esc(bkt)}" data-open-end="{esc(info["end_key"])}" '
                f'data-open-tool="{esc(tool_key)}" title="{esc(info["end_key"])}">'
                f'<span class="tel-end-left"><i class="tel-dot st-{esc(bkt)}"></i>'
                f'<span class="tel-side-code">{side_tag}</span>{bi(short_zh, short_en)}</span>'
                f"{delta_span}</button>"
            )
        track_rows_html.append(
            f'<div class="tel-track-row">'
            f'<div class="tel-track-chr" title="{esc(chr_name)}">{esc(chr_name)}</div>'
            f"{cells[0]}"
            '<div class="tel-track-backbone" aria-hidden="true"></div>'
            f"{cells[1]}"
            "</div>"
        )

    rigor_note = callout(
        bi(
            "科学严谨性说明：端粒 Motif 信号检出或末端连接延伸均属于单末端独立证据，仅针对 2 kb 末端窗口及认证侧翼锚点核验，不自动等同于整条染色体无缺口 T2T 完整声明。",
            "Scientific rigor: Terminal motif detection or linker extension is independent per-end evidence verified within the 2 kb terminal window and certified subtelomeric anchor; it does not automatically declare a gap-free T2T chromosome.",
        ),
        tone="info",
    )

    body = (
        TELOMERE_REPORT_STYLE
        + '<section class="panel" id="tel-summary">'
        + '<div class="section-head"><div><h2>'
        + bi(f"01 · {title_zh}概览", f"01 · {title_en} Summary")
        + "</h2></div>"
        + status_badge(t_status)
        + "</div>"
        + _parent_meta_bar_html(parent, motif_votes)
        + rigor_note
        + kpi_html
        + "</section>"
        + '<section class="panel" id="tel-panorama" data-tel-filter-root="1">'
        + '<div class="section-head"><div><h2>'
        + bi("02 · 染色体双端（5' L / 3' R）状态轨道与逐端审计明细", "02 · Chromosome Dual-End (5' L / 3' R) Tracks & Per-End Audit")
        + '</h2></div><span class="muted">'
        + bi("点击任意染色体端或表格行查看局部结构示意与准入证据", "Click any end pill or row to inspect terminal schematic & evidence")
        + "</span></div>"
        + '<div class="tel-tracks-grid">'
        + ("".join(track_rows_html) or f'<p class="muted">{bi("暂无染色体端记录。", "No chromosome-end rows recorded.")}</p>')
        + "</div>"
        + '<div class="tel-toolbar">'
        + '<div class="tel-filter-group" role="group" aria-label="Filter chromosome ends">'
        + f'<button type="button" class="tel-filter-btn is-active" data-tel-filter="all">{bi("全部", "All")} ({total_ends})</button>'
        + f'<button type="button" class="tel-filter-btn" data-tel-filter="admitted">{bi("已采纳延伸", "Admitted")} ({bucket_counts["admitted"]})</button>'
        + f'<button type="button" class="tel-filter-btn" data-tel-filter="retained">{bi("原有保留", "Retained")} ({bucket_counts["retained"]})</button>'
        + f'<button type="button" class="tel-filter-btn" data-tel-filter="unresolved">{bi("未解决", "Unresolved")} ({bucket_counts["unresolved"]})</button>'
        + f'<button type="button" class="tel-filter-btn" data-tel-filter="rejected">{bi("已拒绝", "Rejected")} ({bucket_counts["rejected"]})</button>'
        + "</div>"
        + '<div style="display:inline-flex;align-items:center;gap:.55rem">'
        + '<span class="muted mono" data-tel-count></span>'
        + '<input type="search" class="tel-search" data-tel-search="1" placeholder="Search chromosome / reason..." aria-label="Search chromosome ends">'
        + "</div></div>"
        + '<div class="tel-table-wrap"><table class="tel-table"><thead><tr>'
        + f'<th>{bi("染色体", "Chr")}</th>'
        + f'<th>{bi("端点", "End")}</th>'
        + f'<th>{bi("精修前状态", "Pre-Refinement Status")}</th>'
        + f'<th>{bi("CGAT 准入结果", "Decision")}</th>'
        + f'<th>{bi("原生 Δ bp", "Native Δ bp")}</th>'
        + f'<th>{bi("采纳 Δ bp", "Admitted Δ bp")}</th>'
        + f'<th>{bi("规则 (前 → 后)", "Rules (Before → After)")}</th>'
        + f'<th>{bi("佐证分级 / 分子数", "Support Tier / Molecules")}</th>'
        + f'<th>{bi("原因说明", "Reason")}</th>'
        + "</tr></thead><tbody>"
        + "".join(table_rows_html)
        + "</tbody></table></div>"
        + "</section>"
        + _inspector_dialog_html()
        + '<script id="tel-report-data" type="application/json">'
        + _safe_json_embed({"batch": batch, "tool": tool_key, "ends": modal_ends})
        + "</script>"
        + TELOMERE_INSPECTOR_JS
    )

    return workbench_page(
        title_zh,
        title_en,
        body,
        brand_html=CGAT_BRAND_SVG,
        brand_sep=False,
        role_zh=role_zh,
        role_en=role_en,
        nav_html=nav_html,
        page_title_plain=f"{title_zh} / {title_en}",
    )


def render_telomere_comparison_report(
    comparison: dict,
    *,
    native_views_by_tool: dict[str, dict] | None = None,
    include_overview_link: bool = True,
) -> str:
    """Render formal CGAT cross-tool telomere refinement comparison report (04_telomere/<batch>/report.html)."""
    parent = comparison.get("parent") or {}
    census = comparison.get("census") or {}
    before_map = census.get("before") or {}
    motif_votes = comparison.get("motif_votes") or census.get("counts") or {}
    tools_map: dict[str, dict] = comparison.get("tools") or {}
    rows: list[dict] = comparison.get("ends") or []
    default_by_end: dict[str, str | None] = comparison.get("server_default_by_end") or {}
    policy_id = str(comparison.get("policy_id") or "default")
    batch = str(comparison.get("batch") or "")
    nv_by_tool = native_views_by_tool or {}

    tool_keys = list(tools_map.keys()) or sorted({str(r.get("tool") or "") for r in rows if r.get("tool")})
    nav_left = []
    if include_overview_link:
        nav_left.append(
            '<a class="tel-nav-pill" href="../../report.html#telomere-refinement">'
            + bi("← 返回主报告 · 端粒精修", "← Main report · Telomere")
            + "</a>"
        )
    for tk in tool_keys:
        if tk != "degap":
            nav_left.append(
                f'<a class="tel-nav-pill" href="{esc(tk)}/report.html">{esc(tool_display_name(tk))} ↗</a>'
            )
    nav_right = []
    if "degap" in tool_keys:
        nav_right.append(
            '<a class="tel-ext-btn" href="degap/report.html">'
            + bi("DEGAP (TelSeeker) 报告 ↗", "DEGAP (TelSeeker) report ↗")
            + "</a>"
        )
    nav_html = (
        '<div class="tel-nav-row">'
        f'<div class="tel-nav-left">{"".join(nav_left)}</div>'
        f'<div class="tel-nav-right">{"".join(nav_right)}</div>'
        "</div>"
    )

    total_ends_per_tool = len(before_map) or (len(rows) // max(1, len(tool_keys)))
    tool_cards = []
    for tk in tool_keys:
        t_rec = tools_map.get(tk) or {}
        t_disp = tool_display_name(tk)
        t_status = str(t_rec.get("status") or "published")
        new_pos = t_rec.get("new_positive")
        fin_pos = t_rec.get("final_positive")
        acc_bp = t_rec.get("accepted_bp")
        primary_cls = " is-primary" if tk == "degap" else ""
        fin_str = f"{fin_pos} / {total_ends_per_tool}" if isinstance(fin_pos, int) else "—"
        bp_str = f"+{acc_bp:,} bp" if isinstance(acc_bp, int) else "—"
        tool_cards.append(
            f'<div class="tel-tool-card{primary_cls}">'
            f'<div class="tel-tool-head"><span class="tel-tool-title">{esc(t_disp)}</span>{status_badge(t_status)}</div>'
            '<div class="tel-tool-metrics">'
            f'<div class="tel-tool-m"><small>{bi("准入新增端数", "Admitted Ends")}</small><b>{fmt_int(new_pos)}</b></div>'
            f'<div class="tel-tool-m"><small>{bi("最终阳性端数", "Final Positive")}</small><b>{esc(fin_str)}</b></div>'
            f'<div class="tel-tool-m"><small>{bi("采纳净延伸", "Admitted +bp")}</small><b>{esc(bp_str)}</b></div>'
            "</div>"
            f'<div><a class="tel-nav-pill" href="{esc(tk)}/report.html">'
            + bi(f"进入 {t_disp} 报告 ↗", f"Open {t_disp} report ↗")
            + "</a></div></div>"
        )

    # Group rows by end_key across tools
    by_end: OrderedDict[str, list[dict]] = OrderedDict()
    chrom_set = set()
    for r in rows:
        ek = f"{r.get('chrom')}.{r.get('side')}"
        if r.get("chrom"):
            chrom_set.add(str(r.get("chrom")))
        by_end.setdefault(ek, []).append(r)

    ordered_end_keys = sorted(
        by_end.keys(),
        key=lambda k: (_nat_sort_key(k.rsplit(".", 1)[0]), 0 if k.endswith(".L") else 1),
    )

    modal_ends: dict[str, dict] = {}
    matrix_rows_html = []
    bucket_counts = {"admitted": 0, "retained": 0, "unresolved": 0, "rejected": 0}

    for ek in ordered_end_keys:
        end_list = by_end[ek]
        first = end_list[0]
        chr_name = str(first.get("chrom") or "")
        side_code = str(first.get("side") or "L")
        side_lbl = "5' L" if side_code == "L" else "3' R"
        serialized_tools = []
        row_by_tool = {}
        for r in end_list:
            tk = str(r.get("tool") or "")
            nv_raw = nv_by_tool.get(tk) or {}
            # Rebase native links relative to 04_telomere/<batch>/report.html
            rebased_nv = {
                "global_href": f"{tk}/{nv_raw['global_href']}" if nv_raw.get("global_href") else None,
                "end_hrefs": {k: f"{tk}/{v}" for k, v in (nv_raw.get("end_hrefs") or {}).items()},
            }
            s_rec = _serialize_end_record(
                r,
                before_map.get(ek),
                native_view=rebased_nv,
                tool_report_href=f"{tk}/report.html#end-{ek}",
            )
            serialized_tools.append(s_rec)
            row_by_tool[tk] = s_rec

        # Aggregate end bucket (best across tools)
        buckets = [s["bucket"] for s in serialized_tools]
        agg_bucket = (
            "admitted"
            if "admitted" in buckets
            else "retained"
            if "retained" in buckets
            else "rejected"
            if "rejected" in buckets
            else "unresolved"
        )
        bucket_counts[agg_bucket] = bucket_counts.get(agg_bucket, 0) + 1
        modal_ends[ek] = {"chrom": chr_name, "side": side_code, "tools": serialized_tools}

        q3_zh, q3_en = serialized_tools[0]["q3_zh"], serialized_tools[0]["q3_en"]
        tool_tds = []
        for tk in tool_keys:
            sr = row_by_tool.get(tk)
            if not sr:
                tool_tds.append("<td>—</td>")
                continue
            b_html = _bucket_badge(sr["bucket"], sr["decision"])
            d_txt = (
                f' <span class="mono">+{sr["accepted_delta_bp"]:,} bp</span>'
                if isinstance(sr.get("accepted_delta_bp"), int) and sr["accepted_delta_bp"] > 0
                else ""
            )
            tool_tds.append(
                f'<td data-open-end="{esc(ek)}" data-open-tool="{esc(tk)}">{b_html}{d_txt}</td>'
            )

        winner = default_by_end.get(ek)
        winner_html = (
            f'<b>{esc(tool_display_name(winner))}</b>'
            if winner
            else ('<span class="muted">' + bi("保持父本", "Parent retained") + "</span>")
        )
        matrix_rows_html.append(
            f'<tr data-end-key="{esc(ek)}" data-bucket="{esc(agg_bucket)}" data-open-end="{esc(ek)}">'
            f'<td class="mono"><b>{esc(chr_name)}</b></td>'
            f'<td class="mono">{esc(side_lbl)}</td>'
            f'<td>{bi(q3_zh, q3_en)}</td>'
            + "".join(tool_tds)
            + f"<td>{winner_html}</td>"
            "</tr>"
        )

    policy_note = callout(
        bi(
            f"策略优先级（{policy_id}）：按 DEGAP (TelSeeker) → Teloclip → TeloComp 顺序为每个待修补端点独立遴选通过侧翼锚点证书与独立分子佐证的延伸；各端点证据相互独立，不代表整条染色体无缺口 T2T。",
            f"Policy priority ({policy_id}): Selects certified extensions per target end in DEGAP (TelSeeker) → Teloclip → TeloComp order; independent motif-positive ends are not an automatic claim of complete T2T chromosomes.",
        ),
        tone="info",
    )

    total_ends = len(ordered_end_keys)
    target_denom = comparison.get("denominator", 0)
    tool_ths = "".join(f"<th>{esc(tool_display_name(tk))}</th>" for tk in tool_keys)

    body = (
        TELOMERE_REPORT_STYLE
        + '<section class="panel" id="tel-cmp-summary">'
        + '<div class="section-head"><div><h2>'
        + bi("01 · 端粒精修跨工具对比概览", "01 · Cross-Tool Telomere Refinement Summary")
        + "</h2></div>"
        + f'<span class="muted">{bi(f"待修补目标端：{target_denom} / {total_ends}", f"Target ends: {target_denom} / {total_ends}")}</span>'
        + "</div>"
        + _parent_meta_bar_html(parent, motif_votes)
        + policy_note
        + '<div class="tel-tool-cards">'
        + "".join(tool_cards)
        + "</div></section>"
        + '<section class="panel" id="tel-cmp-matrix" data-tel-filter-root="1">'
        + '<div class="section-head"><div><h2>'
        + bi("02 · 染色体双端（5' L / 3' R）横向对比矩阵", "02 · Per-End Cross-Tool Comparison Matrix")
        + '</h2></div><span class="muted">'
        + bi("点击任意单元格对比各工具局部末端示意与准入证据", "Click any row or cell to compare per-tool terminal evidence")
        + "</span></div>"
        + '<div class="tel-toolbar">'
        + '<div class="tel-filter-group" role="group" aria-label="Filter comparison matrix">'
        + f'<button type="button" class="tel-filter-btn is-active" data-tel-filter="all">{bi("全部", "All")} ({total_ends})</button>'
        + f'<button type="button" class="tel-filter-btn" data-tel-filter="admitted">{bi("已采纳延伸", "Admitted")} ({bucket_counts["admitted"]})</button>'
        + f'<button type="button" class="tel-filter-btn" data-tel-filter="retained">{bi("原有保留", "Retained")} ({bucket_counts["retained"]})</button>'
        + f'<button type="button" class="tel-filter-btn" data-tel-filter="unresolved">{bi("未解决", "Unresolved")} ({bucket_counts["unresolved"]})</button>'
        + f'<button type="button" class="tel-filter-btn" data-tel-filter="rejected">{bi("已拒绝", "Rejected")} ({bucket_counts["rejected"]})</button>'
        + "</div>"
        + '<div style="display:inline-flex;align-items:center;gap:.55rem">'
        + '<span class="muted mono" data-tel-count></span>'
        + '<input type="search" class="tel-search" data-tel-search="1" placeholder="Search chromosome / status..." aria-label="Search comparison matrix">'
        + "</div></div>"
        + '<div class="tel-table-wrap"><table class="tel-table"><thead><tr>'
        + f'<th>{bi("染色体", "Chr")}</th>'
        + f'<th>{bi("端点", "End")}</th>'
        + f'<th>{bi("精修前状态", "Pre-Refinement Status")}</th>'
        + tool_ths
        + f'<th>{bi("默认推荐采纳", "Server Default")}</th>'
        + "</tr></thead><tbody>"
        + "".join(matrix_rows_html)
        + "</tbody></table></div></section>"
        + _inspector_dialog_html()
        + '<script id="tel-report-data" type="application/json">'
        + _safe_json_embed({"batch": batch, "tool": "comparison", "ends": modal_ends})
        + "</script>"
        + TELOMERE_INSPECTOR_JS
    )

    return workbench_page(
        "端粒精修对比报告",
        "Telomere Refinement Comparison",
        body,
        brand_html=CGAT_BRAND_SVG,
        brand_sep=False,
        role_zh="跨工具端粒对比",
        role_en="Cross-Tool Comparison",
        nav_html=nav_html,
        page_title_plain="端粒精修对比报告 / Telomere Refinement Comparison",
    )


def render_zero_gap_degap_report(
    job_data: dict,
    *,
    workspace_name: str = "",
    include_overview_link: bool = True,
) -> str:
    """Render formal CGAT DEGAP (GapFiller) report when input baseline already has 0 internal gaps."""
    nav_html = ""
    if include_overview_link:
        nav_html = (
            '<div class="tel-nav-row"><div class="tel-nav-left">'
            '<a class="tel-nav-pill" href="../../report.html#auto-refinement">'
            + bi("← 返回主报告 · 07a Gap 精修", "← Main report · 07a Gap Refinement")
            + "</a></div></div>"
        )
    status = str(job_data.get("status") or "no_remaining_gaps")
    body = (
        TELOMERE_REPORT_STYLE
        + '<section class="panel">'
        + '<div class="section-head"><div><h2>'
        + bi("DEGAP (GapFiller) 缺口精修核验摘要", "DEGAP (GapFiller) Gap-Refinement Verification")
        + "</h2></div>"
        + badge_bi("零剩余缺口（无需补洞）", "0 Remaining Gaps", "ok")
        + "</div>"
        + callout(
            bi(
                "上游 LGZ 整合结果内部连续未知碱基缺口（≥100 N）数量已为 0，DEGAP (GapFiller) 已核验零缺口基线并保持原序列不变，无需启动原生补洞任务。",
                "Upstream LGZ integrated assembly already has 0 internal gaps (≥100 N); DEGAP (GapFiller) verified the zero-gap baseline and preserved the input assembly without native gap-filling tasks.",
            ),
            tone="ok",
        )
        + '<div class="tel-kpi-grid" style="grid-template-columns:repeat(3,minmax(0,1fr))">'
        + f'<div class="tel-kpi-card"><div class="tel-kpi-lbl">{bi("原始待补 Gap 数", "Original Remaining Gaps")}</div><div class="tel-kpi-val is-ok">0</div><div class="tel-kpi-sub">{bi("LGZ 整合基线已闭合全部内部缺口", "All internal gaps closed in LGZ baseline")}</div></div>'
        + f'<div class="tel-kpi-card"><div class="tel-kpi-lbl">{bi("原生补洞执行状态", "Native Execution")}</div><div class="tel-kpi-val">{esc(status)}</div><div class="tel-kpi-sub">{bi("按零缺口短路策略跳过冗余计算", "Skipped redundant native run")}</div></div>'
        + f'<div class="tel-kpi-card"><div class="tel-kpi-lbl">{bi("序列变更", "Sequence Edits")}</div><div class="tel-kpi-val">0 bp</div><div class="tel-kpi-sub">{bi("100% 保持上游已验证序列", "100% upstream assembly retained")}</div></div>'
        + "</div></section>"
    )
    scope_suffix = f"：{workspace_name}" if workspace_name else ""
    scope_suffix_en = f": {workspace_name}" if workspace_name else ""
    return workbench_page(
        f"DEGAP (GapFiller) 报告{scope_suffix}",
        f"DEGAP (GapFiller) Report{scope_suffix_en}",
        body,
        brand_html=CGAT_BRAND_SVG,
        brand_sep=False,
        role_zh="自动缺口精修",
        role_en="Auto Gap Refinement",
        nav_html=nav_html,
        page_title_plain="DEGAP (GapFiller) 报告 / DEGAP (GapFiller) Report",
    )


def page(parent: dict, rows: list[dict], title: str, links: tuple | list = ()) -> str:
    """Backward-compatible wrapper returning a CSP-safe CGAT workbench page."""
    raw_key = str(title or "").strip().lower()
    if raw_key in TOOL_NAMES and not links:
        return render_tool_telomere_report(
            raw_key,
            parent,
            {"before": {}, "counts": {}},
            {"status": rows[0].get("native_status") if rows else "published"},
            rows,
            include_overview_link=False,
        )
    headings = (
        "tool",
        "chrom",
        "side",
        "native_delta_bp",
        "accepted_delta_bp",
        "decision",
        "reason",
        "support_tier",
    )
    metrics = "; ".join(
        f"{esc(t)}: closed={esc(v.get('closed'))}, accepted={esc(v.get('accepted_edits'))}"
        for t, v in (parent.get("parent_metrics") or {}).items()
        if isinstance(v, dict)
    )
    nav_html = " ".join(
        f'<a class="tel-nav-pill" href="{esc(href)}">{esc(tool_display_name(lbl))}</a>'
        for href, lbl in links
    )
    header_cells = "".join(f"<th>{esc(k)}</th>" for k in headings)
    body_rows = "".join(
        "<tr>"
        + "".join(
            f"<td>{esc(tool_display_name(r.get(k)) if k == 'tool' else (r.get(k) if r.get(k) is not None else '—'))}</td>"
            for k in headings
        )
        + "</tr>"
        for r in rows
    )
    body = (
        TELOMERE_REPORT_STYLE
        + '<section class="panel">'
        + f"<p>Parent / 输入: <code>{esc(parent.get('parent_id'))}</code> · <code>{esc(parent.get('assembly_sha256'))}</code></p>"
        + f"<p>Considered gap parents / 候选输入: {metrics or '—'}</p>"
        + callout(
            bi(
                "独立判定，不代表染色体完整。",
                "Independent motif-positive ends; not proof of complete chromosomes.",
            ),
            tone="info",
        )
        + f'<div class="tel-table-wrap"><table class="tel-table"><thead><tr>{header_cells}</tr></thead><tbody>{body_rows}</tbody></table></div>'
        + "</section>"
    )
    return workbench_page(
        str(title),
        str(title),
        body,
        brand_html=CGAT_BRAND_SVG,
        brand_sep=False,
        nav_html=f'<div class="tel-nav-row"><div class="tel-nav-left">{nav_html}</div></div>' if nav_html else "",
        page_title_plain=str(title),
    )
