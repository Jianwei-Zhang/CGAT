"""Telomere refinement batch report writer and main overview report entry card."""
from __future__ import annotations

from collections import OrderedDict
import csv
import json
from pathlib import Path
import re

from refinement_policy import DEFAULT_POLICY_ID, policy_order
from render_path_story import section, zoom_button
from render_refinement_report import bi, esc, fmt_bp_short, fmt_int, status_badge
from render_telomere_report import (
    _classify_end_bucket,
    _nat_sort_key,
    _safe_json_embed,
    page,
    render_telomere_comparison_report,
    render_tool_telomere_report,
    tool_display_name,
)
from run_orchestration import sha256_file
from telomere_admission import molecule_count
from telomere_native_reports import build_telomere_native_views, load_telomere_native_views
from workspace_migration import durable_json

FIELDS = (
    "batch parent_id parent_sha256 tool chrom side q3_status parent_present target "
    "native_status native_delta_bp accepted_delta_bp decision reason support_tier "
    "distinct_molecules before_rule_ids after_rule_ids final_present evidence_id"
).split()

TAG = "<!-- CGAT:TELOMERE_SECTION:"
START_TAG = "<!-- CGAT:TELOMERE_SECTION:START -->"
END_TAG = "<!-- CGAT:TELOMERE_SECTION:END -->"
BLOCK = re.compile(
    r"<!-- CGAT:TELOMERE_SECTION:START -->\n(?:(?!<!-- CGAT:TELOMERE_SECTION:).)*?<!-- CGAT:TELOMERE_SECTION:END -->\n?",
    re.DOTALL,
)

OVERVIEW_TELOMERE_STYLE = """<style>
.tel-ov-bar{display:flex;align-items:center;justify-content:space-between;gap:.55rem .85rem;flex-wrap:wrap;margin-bottom:.5rem}
.tel-ov-bar-left{display:flex;align-items:center;gap:.45rem;flex-wrap:wrap;min-width:0;font-size:var(--text-sm);color:var(--text-secondary)}
.tel-ov-bar-right{display:inline-flex;align-items:center;gap:.45rem;flex-wrap:wrap;margin-left:auto}
.tel-ov-tabs{display:inline-flex;align-items:center;gap:.35rem;flex-wrap:wrap}
.tel-ov-tabs[hidden],.tel-ov-matrix-lbl[hidden]{display:none}
.tel-ov-matrix-lbl{font-size:var(--text-sm);color:var(--text-muted)}
.tel-ov-tab{display:inline-flex;align-items:center;gap:.4rem;padding:4px 10px;border:1px solid var(--border-subtle);border-radius:999px;background:var(--surface-subtle);color:var(--text-secondary);font-family:var(--font-sans);font-size:var(--text-sm);font-weight:500;line-height:1.3;cursor:pointer;transition:border-color .12s,background .12s,color .12s,box-shadow .12s}
.tel-ov-tab:hover{border-color:var(--border-default);background:var(--surface-panel);color:var(--text-primary)}
.tel-ov-tab[aria-pressed="true"]{border-color:var(--brand);background:var(--surface-panel);color:var(--text-primary);font-weight:600;box-shadow:inset 0 0 0 1px var(--brand)}
.tel-ov-tab-cnt{padding:0 6px;border-radius:999px;background:var(--surface-muted);color:var(--text-muted);font-family:var(--font-mono);font-size:var(--text-xs);font-weight:600;line-height:1.45;font-variant-numeric:tabular-nums}
.tel-ov-tab-cnt.is-ok{background:var(--tone-ok-bg);color:var(--tone-ok-ink)}
.tel-ov-tab-cnt.is-err{background:var(--tone-warn-bg);color:var(--tone-warn-ink)}
.refine-ext-link{display:inline-flex;align-items:center;padding:3px 9px;border-radius:999px;border:1px solid var(--tone-ok-line);background:var(--tone-ok-bg);color:var(--tone-ok-ink);font-size:var(--text-xs);font-weight:600;text-decoration:none;white-space:nowrap}
.refine-ext-link:hover{filter:brightness(.97);text-decoration:none}
.refine-view-switch{display:inline-flex;padding:2px;border:1px solid var(--border-default);border-radius:var(--radius-sm);background:var(--surface-subtle);gap:2px}
.refine-view-switch button{padding:3px 10px;border:0;border-radius:4px;background:transparent;color:var(--text-secondary);font-family:var(--font-sans);font-size:var(--text-xs);font-weight:500;line-height:1.3;cursor:pointer;transition:background .12s,color .12s}
.refine-view-switch button[aria-pressed="true"]{background:var(--surface-panel);color:var(--text-primary);font-weight:600;box-shadow:0 1px 2px rgba(15,23,42,.08)}
.tel-ov-kpi-strip{display:flex;align-items:center;justify-content:space-between;gap:.45rem .85rem;flex-wrap:wrap;padding:.46rem .72rem;margin-bottom:.5rem;border:1px solid var(--border-subtle);border-radius:var(--radius-sm);background:var(--surface-subtle);font-size:.78rem;color:var(--text-secondary);font-variant-numeric:tabular-nums}
.tel-ov-kpi-strip[hidden]{display:none}
.tel-ov-kpi-items{display:inline-flex;align-items:center;gap:.35rem .85rem;flex-wrap:wrap}
.tel-ov-kpi-item{display:inline-flex;align-items:center;gap:.3rem;white-space:nowrap}
.tel-ov-kpi-item b{color:var(--text-primary);font-weight:650}
.tel-ov-kpi-item b.is-gain{color:var(--tone-ok-ink)}
.tel-ov-kpi-item code{font-size:.76rem}
.tel-ov-hint{font-size:.74rem;color:var(--text-muted)}
.tel-ov-legend{display:flex;align-items:center;justify-content:space-between;gap:.4rem .8rem;flex-wrap:wrap;margin:0 0 .5rem;font-size:.75rem;color:var(--text-muted)}
.tel-ov-legend-items{display:inline-flex;align-items:center;gap:.35rem .8rem;flex-wrap:wrap}
.tel-ov-legend-items [hidden]{display:none}
.tel-key-chr{display:inline-block;width:11px;height:8px;border-radius:2px;background:var(--ds-0);vertical-align:middle;margin-right:.28rem;flex-shrink:0}
.tel-ov-key{display:inline-block;width:9px;height:9px;border-radius:50%;vertical-align:middle;margin-right:.28rem;flex-shrink:0}
.tel-ov-key.st-admitted{background:var(--gen-closed)}
.tel-ov-key.st-retained{background:var(--tone-info-ink)}
.tel-ov-key.st-unresolved{background:var(--surface-panel);border:1.8px solid var(--gen-patch)}
.tel-ov-key.st-rejected{background:var(--gen-rejected)}
.tel-frame{position:relative;border:1px solid var(--border-subtle);border-radius:var(--radius);background:var(--surface-panel);overflow:hidden;padding-bottom:2.3rem}
.tel-frame[hidden],.tel-matrix-wrap[hidden]{display:none}
.tel-axis,.tel-row{display:grid;grid-template-columns:168px minmax(0,1fr);gap:.75rem;align-items:center}
.tel-axis{padding:.52rem .85rem .44rem;background:var(--surface-subtle);border-bottom:1px solid var(--border-subtle);color:var(--text-secondary);font-size:.78rem;font-weight:600}
.tel-axis .story-ruler{font-weight:500;color:var(--text-muted);font-size:.75rem;padding:0 14px}
.tel-row{border-bottom:1px solid var(--border-subtle);padding:.68rem .85rem;transition:background .12s}
.tel-row:last-child{border-bottom:0}
.tel-row:hover{background:var(--surface-subtle)}
.tel-chr-meta{min-width:0}
.tel-chr-head{display:flex;align-items:center;gap:.4rem;flex-wrap:wrap}
.tel-chr-meta b{font:600 .85rem/1.25 var(--font-mono);color:var(--text-primary);overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.tel-chr-pill{display:inline-flex;align-items:center;padding:1px 6px;border-radius:999px;font-size:.71rem;font-weight:500;font-variant-numeric:tabular-nums;border:1px solid var(--border-subtle);background:var(--surface-subtle);color:var(--text-muted);white-space:nowrap}
.tel-chr-pill.has-admitted{border-color:var(--tone-ok-line);background:var(--tone-ok-bg);color:var(--tone-ok-ink);font-weight:600}
.tel-chr-pill.is-both{border-color:var(--tone-info-line);background:var(--tone-info-bg);color:var(--tone-info-ink);font-weight:600}
.tel-chr-meta small{display:block;margin-top:.14rem;font-size:.75rem;color:var(--text-muted);font-variant-numeric:tabular-nums}
.tel-track-box{min-width:0;padding:.24rem 14px;background-image:linear-gradient(to right,var(--border-subtle) 1px,transparent 1px);background-size:25% 100%;background-origin:content-box;background-clip:content-box}
.tel-track{position:relative;height:14px;border-radius:2px;background:var(--ds-0);min-width:16px}
.tel-end-mark{position:absolute;top:50%;transform:translateY(-50%);width:13px;height:18px;padding:0;border-radius:3px;border:1.5px solid var(--surface-panel);cursor:pointer;display:inline-grid;place-items:center;font:700 9px/1 var(--font-mono);transition:transform .12s,filter .12s;z-index:3}
.tel-end-mark::after{content:"";position:absolute;left:50%;top:50%;transform:translate(-50%,-50%);width:28px;height:28px}
.tel-end-mark.is-left{left:-7px}
.tel-end-mark.is-right{right:-7px}
.tel-end-mark.st-fallback,.tel-end-mark.st-admitted{width:15px;height:20px;background:var(--gen-closed);color:#fff;box-shadow:0 0 0 1.5px var(--surface-panel),0 1px 3px rgba(15,23,42,.18);z-index:4}
.tel-end-mark.st-retained{background:var(--tone-info-ink);color:#fff;box-shadow:0 0 0 1.5px var(--surface-panel)}
.tel-end-mark.st-unresolved{background:var(--surface-panel);color:var(--tone-warn-ink);border:1.8px dashed var(--gen-patch);box-shadow:0 0 0 1px var(--surface-panel)}
.tel-end-mark.st-rejected{background:var(--tone-err-bg);color:var(--tone-err-ink);border:1.8px solid var(--gen-rejected);box-shadow:0 0 0 1px var(--surface-panel)}
.tel-end-mark:hover{transform:translateY(-50%) scale(1.18);filter:brightness(1.06);z-index:6}
.tel-end-mark:focus-visible{outline:2px solid var(--focus-ring);outline-offset:1px;z-index:6}
.tel-matrix-wrap{border:1px solid var(--border-subtle);border-radius:var(--radius);background:var(--surface-panel);overflow-x:auto}
.tel-matrix-table{width:100%;border-collapse:collapse;font-size:.83rem;text-align:left}
.tel-matrix-table th,.tel-matrix-table td{padding:7px 12px;border-bottom:1px solid var(--border-subtle);vertical-align:middle}
.tel-matrix-table thead th{background:var(--surface-subtle);color:var(--text-secondary);font-size:.78rem;font-weight:600;white-space:nowrap}
.tel-matrix-table th.is-tool,.tel-matrix-table td.is-tool{text-align:center}
.tel-th-cnt{display:inline-block;margin-left:.32rem;padding:0 5px;border-radius:999px;background:var(--surface-muted);color:var(--text-muted);font:600 .7rem/1.4 var(--font-mono);font-variant-numeric:tabular-nums}
.tel-th-cnt.is-ok{background:var(--tone-ok-bg);color:var(--tone-ok-ink)}
.tel-matrix-table tbody tr:hover{background:var(--surface-subtle)}
.tel-matrix-table tbody tr:last-child>*{border-bottom:0}
.tel-matrix-chr{font:600 .82rem/1.25 var(--font-mono);color:var(--text-primary);white-space:nowrap}
.tel-matrix-side{font:600 .76rem/1.2 var(--font-mono);color:var(--text-secondary);white-space:nowrap}
.tel-matrix-base{font-size:.76rem;color:var(--text-muted);white-space:nowrap}
.tel-ov-pill{display:inline-flex;align-items:center;gap:3px;padding:2px 8px;border-radius:999px;font:600 .7rem/1.35 var(--font-mono);text-decoration:none;border:1px solid var(--border-subtle);background:var(--surface-subtle);color:var(--text-secondary);font-variant-numeric:tabular-nums}
button.tel-ov-pill{cursor:pointer;transition:border-color .12s,transform .1s,filter .12s}
button.tel-ov-pill:hover{border-color:var(--brand);transform:translateY(-1px);filter:brightness(.97)}
button.tel-ov-pill:focus-visible{outline:2px solid var(--focus-ring);outline-offset:1px}
.tel-ov-pill.st-admitted{border-color:var(--tone-ok-line);background:var(--tone-ok-bg);color:var(--tone-ok-ink)}
.tel-ov-pill.st-retained{border-color:var(--tone-info-line);background:var(--tone-info-bg);color:var(--tone-info-ink)}
.tel-ov-pill.st-unresolved{border-color:var(--tone-warn-line);background:var(--tone-warn-bg);color:var(--tone-warn-ink)}
.tel-ov-pill.st-rejected{border-color:var(--tone-err-line);background:var(--tone-err-bg);color:var(--tone-err-ink)}
.story-zoom-stage .tel-frame{border:0;border-radius:0;padding-bottom:0;overflow:visible;min-width:100%;width:calc(100% * var(--chart-scale, 1))}
.story-zoom-stage .tel-axis,.story-zoom-stage .tel-row{grid-template-columns:196px minmax(0,1fr);gap:0;padding:0;align-items:stretch}
.story-zoom-stage .tel-axis{position:sticky;top:0;z-index:8;background:var(--surface-subtle)}
.story-zoom-stage .tel-axis>:first-child{position:sticky;left:0;z-index:9;background:var(--surface-subtle);padding:.55rem .7rem .45rem 1rem;border-right:1px solid var(--border-subtle);box-shadow:4px 0 8px -4px rgba(15,23,42,.12);display:flex;align-items:center}
.story-zoom-stage .tel-axis .story-ruler{margin:.55rem 1rem .45rem .8rem;min-width:0}
.story-zoom-stage .tel-chr-meta{position:sticky;left:0;z-index:5;background:var(--surface-panel);padding:.85rem .7rem .85rem 1rem;border-right:1px solid var(--border-subtle);box-shadow:4px 0 8px -4px rgba(15,23,42,.12);display:flex;flex-direction:column;justify-content:center}
.story-zoom-stage .tel-row:hover .tel-chr-meta{background:var(--surface-subtle)}
.story-zoom-stage .tel-track-box{margin:.85rem 1rem .85rem .8rem;z-index:1;display:flex;align-items:center}
.story-zoom-stage .tel-track{height:18px}
.story-zoom-stage .tel-end-mark{height:22px;width:15px}
.story-zoom-stage .tel-end-mark.st-admitted{height:24px;width:17px}
@media (max-width:760px){
  .tel-axis,.tel-row{grid-template-columns:108px minmax(0,1fr);gap:.45rem;padding-left:.65rem;padding-right:.65rem}
  .story-zoom-stage .tel-axis,.story-zoom-stage .tel-row{grid-template-columns:136px minmax(0,1fr);gap:0;padding:0}
}
.tel-info-sub{margin:0 0 .55rem;font-size:var(--text-sm);color:var(--text-secondary);font-variant-numeric:tabular-nums;display:flex;flex-wrap:wrap;align-items:center;gap:.35rem .75rem}
.tel-info-sub code{font-size:var(--text-xs)}
.tel-info-head{display:flex;align-items:center;justify-content:space-between;gap:.55rem;flex-wrap:wrap;padding-bottom:.65rem;margin-bottom:.65rem;border-bottom:1px solid var(--border-subtle)}
.tel-modal-tools{display:flex;align-items:center;gap:.45rem;flex-wrap:wrap}
.tel-modal-tools button,.tel-modal-tools>span{display:inline-flex;align-items:center;gap:.38rem;border:1px solid var(--border-default);border-radius:6px;background:var(--surface-panel);color:var(--text-secondary);padding:.36rem .72rem;font-family:var(--font-sans);font-size:var(--text-sm);font-weight:600;line-height:1.25}
.tel-modal-tools button{cursor:pointer;transition:border-color .12s,background .12s,color .12s}
.tel-modal-tools button:hover{border-color:var(--border-strong);background:var(--surface-subtle);color:var(--text-primary)}
.tel-modal-tools [aria-pressed=true]{border-color:var(--brand);background:var(--brand-soft);color:var(--brand);box-shadow:inset 0 0 0 1px var(--brand)}
.tel-modal-tools [aria-pressed=true].st-admitted{border-color:var(--gen-closed);background:var(--tone-ok-bg);color:var(--tone-ok-ink);box-shadow:inset 0 0 0 1px var(--gen-closed)}
.tel-degap-links{display:inline-flex;align-items:center;gap:.45rem;flex-wrap:wrap}
.tel-degap-links a{display:inline-flex;align-items:center;padding:.26rem .58rem;border-radius:var(--radius-sm);border:1px solid var(--tone-ok-line);background:var(--tone-ok-bg);color:var(--tone-ok-ink);font-size:.8rem;font-weight:600;text-decoration:none}
.tel-degap-links a:hover{filter:brightness(.97);text-decoration:none}
.tel-inspector-svg{display:block;width:100%;height:auto}
.tel-ov-qc-card{margin:.5rem 0;padding:.55rem .72rem;border:1px solid var(--border-subtle);border-radius:var(--radius-sm);background:var(--surface-subtle)}
.tel-ov-qc-head{display:flex;align-items:baseline;justify-content:space-between;gap:.4rem .75rem;flex-wrap:wrap;margin-bottom:.38rem;font-size:.77rem;color:var(--text-secondary)}
.tel-ov-qc-head strong{font-size:.79rem;color:var(--text-primary)}
.tel-ov-qc-chips{display:flex;flex-wrap:wrap;gap:.35rem .45rem;align-items:center}
.tel-ov-qc-chip{display:inline-flex;align-items:center;gap:.28rem;padding:.15rem .52rem;border-radius:999px;border:1px solid var(--border-default);background:var(--surface-panel);color:var(--text-secondary);font-size:.74rem;line-height:1.35;font-variant-numeric:tabular-nums}
.tel-ov-qc-chip.is-ok{border-color:var(--tone-ok-line);background:var(--tone-ok-bg);color:var(--tone-ok-ink);font-weight:600}
.tel-ov-qc-chip.is-info{border-color:var(--tone-info-line);background:var(--tone-info-bg);color:var(--tone-info-ink);font-weight:600}
.tel-ov-qc-chip.is-warn{border-color:var(--tone-warn-line);background:var(--tone-warn-bg);color:var(--tone-warn-ink);font-weight:600}
.tel-ov-qc-chip.is-err{border-color:var(--tone-err-line);background:var(--tone-err-bg);color:var(--tone-err-ink);font-weight:600}
.tel-ov-kv-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(205px,1fr));gap:.5rem .75rem;margin:.55rem 0;padding:.6rem .75rem;border:1px solid var(--border-subtle);border-radius:var(--radius-sm);background:var(--surface-subtle)}
.tel-ov-kv-item{display:flex;flex-direction:column;gap:.12rem;min-width:0}
.tel-ov-kv-item small{font-size:.73rem;color:var(--text-muted);font-weight:500}
.tel-ov-kv-item span{font-size:.81rem;color:var(--text-primary);font-weight:600;overflow-wrap:anywhere;font-variant-numeric:tabular-nums}
.tel-peer-list{display:inline-flex;flex-wrap:wrap;gap:.28rem .45rem;align-items:center}
.tel-peer-tag{display:inline-flex;align-items:center;gap:.28rem;padding:1px 6px;border-radius:999px;font-size:.73rem;font-weight:500;border:1px solid var(--border-subtle);background:var(--surface-panel);color:var(--text-secondary)}
.tel-peer-tag.is-admitted{border-color:var(--tone-ok-line);background:var(--tone-ok-bg);color:var(--tone-ok-ink);font-weight:600}
.tel-peer-tag.is-retained{border-color:var(--tone-info-line);background:var(--tone-info-bg);color:var(--tone-info-ink)}
.tel-peer-tag.is-rejected{border-color:var(--tone-err-line);background:var(--tone-err-bg);color:var(--tone-err-ink)}
.tel-ov-verdict-err{border-left-color:var(--gen-rejected);background:var(--tone-err-bg)}
.tel-ov-verdict-body{flex:1 1 300px;min-width:0;display:flex;flex-direction:column;gap:.2rem}
.tel-ov-verdict-main{font-size:.85rem;font-weight:600;color:var(--text-primary);line-height:1.45}
.tel-ov-verdict-sub{font-size:.77rem;color:var(--text-secondary);line-height:1.45}
</style>"""

OVERVIEW_TELOMERE_SCRIPT = r"""<script data-cgat-ui="1" data-tel-story-ui="1">(()=>{
const root=document.getElementById('auto-tel-story');
const dataEl=document.getElementById('auto-tel-data');
if(!root||!dataEl)return;
const payload=JSON.parse(dataEl.textContent);
const tools=payload.tools||[], chroms=payload.chroms||[], ends=payload.ends||{}, lengths=payload.lengths||{};
const maxLen=payload.max_len||Math.max(1,...chroms.map(c=>lengths[c]||0));
const tabsBox=root.querySelector('[data-tel-tool-tabs]');
const matrixLbl=root.querySelector('[data-tel-matrix-lbl]');
const kpiBox=root.querySelector('[data-tel-kpi-strip]');
const rowsBox=root.querySelector('[data-tel-rows]');
const trackPanel=root.querySelector('[data-tel-panel="track"]');
const matrixBox=root.querySelector('[data-tel-panel="matrix"]')||root.querySelector('[data-tel-matrix]');
const seed=document.getElementById('tel-ov-svg-seed');
const ns=seed&&seed.content&&seed.content.firstElementChild?seed.content.firstElementChild.namespaceURI:'';
const node=(tag,cls,txt)=>{const n=document.createElement(tag);if(cls)n.className=cls;if(txt!==undefined)n.textContent=txt;return n;};
const bi=(zh,en)=>{const s=node('span');s.append(node('span','t-zh',zh),node('span','t-en',en));return s;};
const svgEl=(tag,atts,txt)=>{const n=ns?document.createElementNS(ns,tag):document.createElement(tag);Object.entries(atts||{}).forEach(([k,v])=>n.setAttribute(k,String(v)));if(txt!==undefined)n.textContent=txt;return n;};
const isZh=()=>document.documentElement.dataset.lang!=='en';
const fmt=n=>Number(n).toLocaleString('en-US');
const fmtBpShort=n=>{if(typeof n!=='number'||n<=0)return '—';if(n>=1e6)return (n/1e6).toFixed(2)+' Mb';if(n>=1e3)return (n/1e3).toFixed(1)+' kb';return n+' bp';};
const fmtSigned=n=>(typeof n==='number'&&Number.isFinite(n))?(n>0?'+'+fmt(n)+' bp':fmt(n)+' bp'):'—';
const symMap={fallback:'+F',admitted:'+EXT',retained:'+',unresolved:'0',rejected:'!'};
const markChar={fallback:'F',admitted:'+',retained:'•',unresolved:'○',rejected:'!'};
const bucketMeta={
  fallback:['已接受端粒占位','Accepted fallback','is-ok'],
  admitted:['已采纳延伸','Admitted','is-ok'],
  retained:['保留原有端粒','Retained +','is-info'],
  unresolved:['未解决','Unresolved','is-warn'],
  rejected:['未通过准入','Rejected','is-err'],
};
const q3Map={
  already_present:['精修前已有端粒','Present Pre-Refine'],
  recovered:['LGZ Step 3 已补齐','Recovered in LGZ Step 3'],
  extended:['LGZ Step 3 已延伸','Extended in LGZ Step 3'],
  missing:['精修前缺失待补','Missing Pre-Refine'],
  unresolved:['精修前未解决','Unresolved Pre-Refine'],
  absent:['精修前未检出','Absent Pre-Refine'],
};
function parentLabel(rec){
  if(!rec)return ['—','—'];
  if(rec.target)return ['父本未检出 · 待修补','Absent in parent · Target'];
  if(rec.parent_present)return rec.q3_status==='recovered'?q3Map.recovered:q3Map.already_present;
  return q3Map.absent;
}
const tierMap={
  multi_molecule:['多分子独立佐证','Multi-molecule corroborated'],
  single_molecule_best:['单分子最优候选','Single-molecule best'],
};
const reasonMap={
  accepted:['双端锚点核验与独立分子佐证通过，已准入交付','Passed anchor certificate and molecule corroboration; admitted'],
  not_targeted:['父本该端已检出端粒信号，无需重新延伸','Terminal motif already present in parent; not targeted'],
  no_connections:['原生工具执行完成，但未找到满足阈值的端粒连接序列','Native tool ran cleanly; no qualifying telomeric linker found'],
  all_ends_already_positive:['输入组装全部染色体端均已呈端粒阳性，无需修补','All chromosome ends already motif-positive in input; skipped'],
  no_consensus_motif:['输入组装端粒投票未形成共识 Motif，跳过自动延伸','No consensus telomere motif voted from input; skipped'],
  unchanged:['候选与父本末端序列一致，无新增延伸','Candidate matches parent end; no net extension'],
  no_candidate:['该端未产出候选延伸序列','No candidate extension produced for this end'],
  insufficient_support:['候选延伸未达到最小独立分子佐证要求，按严格准入规则不予采纳','Candidate below minimum independent molecule corroboration; withheld'],
  insufficient_read_support:['候选比对未达到独立 read 佐证下界，未予采纳','Below minimum independent read corroboration; withheld'],
  anchor_mismatch:['候选序列未完整保留父本末端非重复侧翼锚点，拒绝采纳','Candidate altered parent subtelomeric anchor; rejected'],
  unanchored_low_mapq:['支持 read 比对质量过低（MAPQ < 20，落入多拷贝重复区），缺乏唯一染色体锚定，拒绝采纳','Supporting read has low mapping quality (MAPQ < 20, multi-mapped repeat); unanchored, rejected'],
  unanchored_proximal_clip:['支持 read 内侧存在大段软截断（> 5,000 bp），与父本非重复区不一致，拒绝采纳','Supporting read has large proximal soft-clip (> 5,000 bp), disagreeing with unique parent flank; rejected'],
  missing_after_motif:['延伸后末端未检出有效端粒重复信号，未予采纳','Extended sequence lacked qualifying terminal motif; withheld'],
  internal_n_introduced:['延伸引入了内部未知碱基 N，拒绝采纳','Extension introduced internal N bases; rejected'],
  failed:['工具在该批次执行失败','Tool execution failed in this batch'],
};
let activeTool=tools.length?tools[0].key:'';
let viewMode='track';
let matrixRendered=false;

function renderKpi(tkey){
  if(!kpiBox)return;
  const t=tools.find(x=>x.key===tkey)||tools[0];
  if(!t)return;
  kpiBox.replaceChildren();
  const items=node('div','tel-ov-kpi-items');
  const addItem=(zh,en,val,cls)=>{
    const sp=node('span','tel-ov-kpi-item');
    sp.append(bi(zh,en),document.createTextNode(' '));
    const b=node(cls==='code'?'code':'b',cls==='code'?'':cls,val);
    sp.append(b);items.append(sp);
  };
  if(t.fallback_count)addItem('已接受占位','Accepted fallbacks',fmt(t.fallback_count),'is-gain');
  addItem('新增采纳','Admitted',typeof t.new_positive==='number'?fmt(t.new_positive):'—','is-gain');
  const finTxt=typeof t.final_positive==='number'?`${fmt(t.final_positive)} / ${fmt(payload.total_ends||0)}`:'—';
  addItem('最终阳性','Final +',finTxt,'');
  const bpTxt=typeof t.accepted_bp==='number'?`+${fmt(t.accepted_bp)} bp`:'—';
  addItem('净延伸','Net',bpTxt,'is-gain');
  addItem('输入基线','Parent',payload.parent_id||'lgz','');
  if(payload.motif)addItem('Motif','Motif',payload.motif,'code');
  const hint=node('span','tel-ov-hint');
  hint.append(bi('点击染色体两端查看局部证据','Click chromosome ends for local evidence'));
  kpiBox.append(items,hint);
}

function renderTracks(tkey){
  if(!rowsBox)return;
  rowsBox.replaceChildren();
  chroms.forEach(chrName=>{
    const row=node('div','tel-row');
    const meta=node('div','tel-chr-meta'), head=node('div','tel-chr-head');
    const bName=node('b',null,chrName);bName.title=chrName;
    const recL=ends[`${chrName}.L`]&&ends[`${chrName}.L`].by_tool?ends[`${chrName}.L`].by_tool[tkey]:null;
    const recR=ends[`${chrName}.R`]&&ends[`${chrName}.R`].by_tool?ends[`${chrName}.R`].by_tool[tkey]:null;
    const recs=[recL,recR].filter(Boolean);
    const adm=recs.filter(r=>r.bucket==='admitted').length;
    const pos=recs.filter(r=>r.final_present===true||r.bucket==='admitted'||r.bucket==='retained').length;
    const netBp=recs.reduce((s,r)=>s+(typeof r.accepted_delta_bp==='number'&&r.accepted_delta_bp>0?r.accepted_delta_bp:0),0);
    const pillCls='tel-chr-pill'+(adm>0?' has-admitted':(pos===2?' is-both':''));
    const pillTxt=adm>0?`+${adm} · ${pos}/2`:`${pos}/2`;
    head.append(bName,node('span',pillCls,pillTxt));
    const len=lengths[chrName];
    const subParts=[fmtBpShort(len)];
    if(netBp>0)subParts.push(`+${fmt(netBp)} bp`);
    meta.append(head,node('small',null,subParts.join(' · ')));

    const box=node('div','tel-track-box');
    const rail=node('div','tel-track');
    rail.style.width=(typeof len==='number'&&len>0&&maxLen>0?Math.max(4,100*len/maxLen):100)+'%';
    [['L','is-left',recL],["R",'is-right',recR]].forEach(([sc,sideCls,rec])=>{
      if(!rec)return;
      const bkt=rec.bucket||'unresolved';
      const btn=node('button',`tel-end-mark ${sideCls} st-${bkt}`,markChar[bkt]||'0');
      btn.type='button';
      btn.dataset.storyOpen='auto-tel-inspector';
      btn.dataset.telChr=chrName;
      btn.dataset.telSide=sc;
      btn.dataset.telTool=tkey;
      const sideTag=sc==='L'?"5' (L)":"3' (R)";
      const dTxt=typeof rec.accepted_delta_bp==='number'&&rec.accepted_delta_bp>0?` (+${fmt(rec.accepted_delta_bp)} bp)`:'';
      const tip=`${chrName} ${sideTag} · ${rec.reason||bkt}${dTxt}`;
      btn.title=tip;btn.setAttribute('aria-label',tip);
      rail.append(btn);
    });
    box.append(rail);
    row.append(meta,box);
    rowsBox.append(row);
  });
}

function renderMatrix(){
  if(!matrixBox)return;
  matrixBox.replaceChildren();
  const table=node('table','tel-matrix-table');
  const thead=node('thead'), htr=node('tr');
  const thC=node('th');thC.append(bi('染色体','Chromosome'));
  const thS=node('th');thS.append(bi('末端','End'));
  const thB=node('th');thB.append(bi('精修前状态','Pre-Refinement Status'));
  htr.append(thC,thS,thB);
  tools.forEach(t=>{
    const th=node('th','is-tool');
    th.append(document.createTextNode(t.name));
    if(typeof t.new_positive==='number'){
      th.append(node('span','tel-th-cnt'+(t.new_positive>0?' is-ok':''),`+${t.new_positive}`));
    }
    htr.append(th);
  });
  thead.append(htr);
  const tbody=node('tbody');
  chroms.forEach(chrName=>{
    ['L','R'].forEach(sc=>{
      const key=`${chrName}.${sc}`, eObj=ends[key];
      if(!eObj)return;
      const tr=node('tr');
      tr.append(node('td','tel-matrix-chr',chrName));
      tr.append(node('td','tel-matrix-side',sc==='L'?"5' (L)":"3' (R)"));
      const firstRec=tools.map(t=>eObj.by_tool&&eObj.by_tool[t.key]).find(Boolean);
      const tdB=node('td','tel-matrix-base');tdB.append(bi(...parentLabel(firstRec)));
      tr.append(tdB);
      tools.forEach(t=>{
        const td=node('td','is-tool');
        const rec=eObj.by_tool?eObj.by_tool[t.key]:null;
        if(!rec){td.append(node('span','tel-ov-pill','—'));tr.append(td);return;}
        const bkt=rec.bucket||'unresolved';
        const dTxt=bkt==='admitted'&&typeof rec.accepted_delta_bp==='number'&&rec.accepted_delta_bp>0?` +${fmtBpShort(rec.accepted_delta_bp)}`:'';
        const btn=node('button','tel-ov-pill st-'+bkt,(symMap[bkt]||'0')+dTxt);
        btn.type='button';
        btn.dataset.storyOpen='auto-tel-inspector';
        btn.dataset.telChr=chrName;
        btn.dataset.telSide=sc;
        btn.dataset.telTool=t.key;
        const tip=`${chrName}.${sc} · ${t.name} · ${rec.reason||bkt}`;
        btn.title=tip;btn.setAttribute('aria-label',tip);
        td.append(btn);tr.append(td);
      });
      tbody.append(tr);
    });
  });
  table.append(thead,tbody);
  matrixBox.append(table);
  matrixRendered=true;
}

function selectOverviewTool(tkey){
  activeTool=tkey;
  if(tabsBox){
    tabsBox.querySelectorAll('[data-tel-tool-tab]').forEach(b=>{
      b.setAttribute('aria-pressed',String(b.dataset.telToolTab===tkey));
    });
  }
  renderKpi(tkey);
  renderTracks(tkey);
}

function setTelView(mode){
  viewMode=mode==='matrix'?'matrix':'track';
  const isM=viewMode==='matrix';
  root.querySelectorAll('[data-tel-view]').forEach(b=>b.setAttribute('aria-pressed',String(b.dataset.telView===viewMode)));
  if(tabsBox)tabsBox.hidden=isM;
  if(matrixLbl)matrixLbl.hidden=!isM;
  if(kpiBox)kpiBox.hidden=isM;
  if(trackPanel)trackPanel.hidden=isM;
  if(matrixBox)matrixBox.hidden=!isM;
  root.querySelectorAll('[data-tel-legend-track]').forEach(n=>n.hidden=isM);
  if(isM&&!matrixRendered)renderMatrix();
}

if(tabsBox){
  tabsBox.querySelectorAll('[data-tel-tool-tab]').forEach(b=>{
    b.addEventListener('click',()=>selectOverviewTool(b.dataset.telToolTab));
  });
}
root.querySelectorAll('[data-tel-view]').forEach(b=>{
  b.addEventListener('click',()=>setTelView(b.dataset.telView));
});

function buildTelSvg(endObj,rec,toolInfo){
  const zh=isZh();
  const isLeft=endObj.side==='L';
  const motif=rec.motif||payload.motif||'';
  const svg=svgEl('svg',{viewBox:'0 0 860 184',class:'tel-inspector-svg',role:'img','aria-label':'Input end → Native evidence → Delivered end / 输入基线端、工具原生证据与交付端'});
  const defs=svgEl('defs',{});
  const pTel=svgEl('pattern',{id:'cgat-tel-ov-repeat',width:'6',height:'6',patternUnits:'userSpaceOnUse',patternTransform:'rotate(45)'});
  pTel.append(svgEl('rect',{width:'6',height:'6',fill:'var(--gen-tel)',opacity:'.28'}));
  pTel.append(svgEl('line',{x1:'0',y1:'0',x2:'0',y2:'6',stroke:'var(--gen-tel)','stroke-width':'2.1'}));
  defs.append(pTel);
  const pWarn=svgEl('pattern',{id:'cgat-tel-ov-warn',width:'6',height:'6',patternUnits:'userSpaceOnUse',patternTransform:'rotate(45)'});
  pWarn.append(svgEl('rect',{width:'6',height:'6',fill:'var(--tone-warn-bg)'}));
  pWarn.append(svgEl('line',{x1:'0',y1:'0',x2:'0',y2:'6',stroke:'var(--gen-patch)','stroke-width':'1.8'}));
  defs.append(pWarn);
  svg.append(defs);

  // Track labels
  svg.append(svgEl('text',{x:10,y:40,'font-size':'11.5','font-weight':'600',fill:'var(--text-secondary)'},zh?'精修前基线端':'Pre-refine end'));
  svg.append(svgEl('text',{x:10,y:96,'font-size':'11.5','font-weight':'600',fill:'var(--text-secondary)'},toolInfo?toolInfo.name:(zh?'工具原生证据':'Native evidence')));
  svg.append(svgEl('text',{x:10,y:152,'font-size':'11.5','font-weight':'600',fill:'var(--text-primary)'},zh?'交付端':'Delivered end'));

  // Geometry: L (5' tip on left, extension grows left); R (3' tip on right, extension grows right)
  const plotL=142, plotR=836, extSlot=210, stubW=plotR-plotL-extSlot;
  const stubX=isLeft?(plotL+extSlot):plotL;
  const tipX=isLeft?stubX:(stubX+stubW);
  const innerX=isLeft?(stubX+stubW):stubX;
  const anchW=56;
  const anchX=isLeft?stubX:(stubX+stubW-anchW);

  // Coordinate header if recorded
  if(typeof endObj.window_start==='number'&&typeof endObj.window_end==='number'){
    const cTxt=`${fmt(endObj.window_start+1)}–${fmt(endObj.window_end)} bp (${isLeft?"5' L":"3' R"})`;
    svg.append(svgEl('text',{x:stubX+(isLeft?0:stubW),y:18,'text-anchor':isLeft?'start':'end','font-size':'10',fill:'var(--text-muted)'},cTxt));
  }else{
    svg.append(svgEl('text',{x:stubX+(isLeft?0:stubW),y:18,'text-anchor':isLeft?'start':'end','font-size':'10',fill:'var(--text-muted)'},isLeft?"5' Left end (L)":"3' Right end (R)"));
  }

  // Subtelomeric anchor band ONLY when per-hit alignment coordinates are actually recorded!
  // Otherwise render an honest structural schematic (never claim "certified anchor" from delta bp alone).
  const bkt=rec.bucket||'unresolved';
  const propBp=typeof rec.native_delta_bp==='number'?rec.native_delta_bp:0;
  const accBp=typeof rec.accepted_delta_bp==='number'?rec.accepted_delta_bp:0;
  const hasAnchorCoords=Boolean(rec.anchor_coords&&Array.isArray(rec.anchor_coords)&&rec.anchor_coords.length);
  if(hasAnchorCoords&&(propBp>0||accBp>0)){
    const band1=svgEl('polygon',{points:`${anchX},44 ${anchX+anchW},44 ${anchX+anchW},84 ${anchX},84`,fill:'var(--brand)',opacity:'.18',stroke:'var(--brand)','stroke-opacity':'.38','stroke-width':'.7'});
    band1.append(svgEl('title',{},zh?'记录的末端侧翼比对坐标区':'Recorded subtelomeric alignment anchor coordinates'));
    svg.append(band1);
    const band2=svgEl('polygon',{points:`${anchX},100 ${anchX+anchW},100 ${anchX+anchW},140 ${anchX},140`,fill:'var(--brand)',opacity:'.15',stroke:'var(--brand)','stroke-opacity':'.32','stroke-width':'.7'});
    band2.append(svgEl('title',{},zh?'核验锚点 → 交付端连续衔接':'Verified anchor → Delivered chromosome end'));
    svg.append(band2);
  }else if(propBp>0||accBp>0){
    svg.append(svgEl('line',{x1:tipX,y1:48,x2:tipX,y2:82,stroke:'var(--border-strong)','stroke-width':'1.2','stroke-dasharray':'3 3'}));
    svg.append(svgEl('line',{x1:tipX,y1:102,x2:tipX,y2:136,stroke:'var(--border-strong)','stroke-width':'1.2','stroke-dasharray':'3 3'}));
  }

  // Helper to draw chromosome stub
  function drawStub(y,opacity,tip){
    const r=svgEl('rect',{x:stubX,y,width:stubW,height:16,rx:3,fill:'var(--ds-0)',opacity});
    if(tip)r.append(svgEl('title',{},tip));
    svg.append(r);
    // Inner continuation break ticks
    const dx=isLeft?-6:6;
    svg.append(svgEl('line',{x1:innerX,y1:y-2,x2:innerX,y2:y+18,stroke:'var(--surface-panel)','stroke-width':'3'}));
    svg.append(svgEl('line',{x1:innerX+dx,y1:y+2,x2:innerX+dx,y2:y+14,stroke:'var(--text-muted)','stroke-width':'1.2','stroke-dasharray':'2 2'}));
  }

  // Track 1: Input baseline end (q3 / parent)
  drawStub(28,'.48',`${endObj.chrom}.${endObj.side} · ${zh?'输入基线端':'Input baseline end'} (Q3: ${rec.q3_status||'—'})`);
  const capW=42;
  const capX=isLeft?stubX:(stubX+stubW-capW);
  if(rec.parent_present){
    const cap=svgEl('rect',{x:capX,y:25,width:capW,height:22,rx:3,fill:'url(#cgat-tel-ov-repeat)',stroke:'var(--gen-tel)','stroke-width':'1.4'});
    cap.append(svgEl('title',{},`${zh?'父本已有端粒重复':'Parent telomere repeats present'} · rules: ${rec.before_rule_ids||'—'}`));
    svg.append(cap);
    svg.append(svgEl('text',{x:capX+capW/2,y:21,'text-anchor':'middle','font-size':'9.5','font-weight':'700',fill:'var(--tone-ok-ink)'},zh?'已有端粒 (+)':'Telomere (+)'));
  }else{
    const miss=svgEl('rect',{x:isLeft?(tipX-12):(tipX-6),y:26,width:18,height:20,rx:3,fill:'var(--tone-warn-bg)',stroke:'var(--gen-patch)','stroke-width':'1.2','stroke-dasharray':'3 2'});
    miss.append(svgEl('title',{},zh?'输入基线该端缺失端粒信号，列为待修补目标':'Telomere repeats absent in parent; targeted for extension'));
    svg.append(miss);
    svg.append(svgEl('text',{x:tipX+(isLeft?-16:16),y:21,'text-anchor':isLeft?'end':'start','font-size':'9.5','font-weight':'700',fill:'var(--tone-warn-ink)'},rec.target?(zh?'缺失待补 (−)':'Missing target (−)'):(zh?'无端粒 (−)':'Absent (−)')));
  }
  svg.append(svgEl('line',{x1:tipX,y1:23,x2:tipX,y2:49,stroke:rec.parent_present?'var(--gen-tel)':'var(--gen-patch)','stroke-width':'2.2'}));

  // Track 2: Native tool evidence
  const showBp=propBp!==0?propBp:accBp;
  if(showBp>0){
    drawStub(84,'.24',`${toolInfo?toolInfo.name:'Tool'} · ${hasAnchorCoords?(zh?'侧翼对齐锚定区':'Flank anchor region'):(zh?'结构示意（无逐条比对坐标）':'Structural schematic (no per-hit coords)')}`);
    if(hasAnchorCoords){
      svg.append(svgEl('rect',{x:anchX,y:84,width:anchW,height:16,rx:2,fill:'var(--brand)',opacity:'.55'}));
    }
    const extW=Math.max(48,Math.min(extSlot-18,Math.round(Math.log10(showBp+10)*44)));
    const ex=isLeft?(stubX-extW-2):(stubX+stubW+2);
    const admitted=bkt==='admitted';
    const fill=admitted?'var(--gen-closed)':'url(#cgat-tel-ov-warn)';
    const stroke=admitted?'var(--gen-tel)':(bkt==='rejected'?'var(--gen-rejected)':'var(--gen-patch)');
    const eRect=svgEl('rect',{x:ex,y:81,width:extW,height:22,rx:3.5,fill,stroke,'stroke-width':admitted?'1.5':'1.4','stroke-dasharray':admitted?'':'4 2'});
    const molTxt=rec.distinct_molecules!=null?`${rec.distinct_molecules} mol`:'';
    const tierTxt=rec.support_tier||'';
    eRect.append(svgEl('title',{},`${admitted?(zh?'通过准入延伸':'Admitted extension'):(zh?'未采纳原生候选':'Withheld native candidate')} · +${fmt(showBp)} bp${motif?' · '+motif:''}${molTxt?' · '+molTxt:''}${tierTxt?' · '+tierTxt:''}`));
    svg.append(eRect);
    if(admitted){
      // Telomere repeat hatch near outer tip of extension
      const hW=Math.min(extW-6,Math.max(18,Math.round(extW*0.42)));
      const hx=isLeft?(ex+2):(ex+extW-hW-2);
      svg.append(svgEl('rect',{x:hx,y:83,width:hW,height:18,rx:2,fill:'url(#cgat-tel-ov-repeat)',opacity:'.9'}));
    }
    svg.append(svgEl('text',{x:ex+extW/2,y:75,'text-anchor':'middle','font-size':'10','font-weight':'700',fill:admitted?'var(--tone-ok-ink)':(bkt==='rejected'?'var(--tone-err-ink)':'var(--tone-warn-ink)')},`+${fmt(showBp)} bp`+(admitted?'':(zh?' (未采纳)':' (withheld)'))));
    if(motif){
      svg.append(svgEl('text',{x:ex+extW/2,y:95.5,'text-anchor':'middle','font-size':'9','font-weight':'700',fill:admitted?'#fff':'var(--tone-warn-ink)'},motif));
    }
    // Molecule support pill on Track 2
    if(rec.distinct_molecules!=null||rec.support_tier){
      const pTxt=(rec.distinct_molecules!=null?`${fmt(rec.distinct_molecules)} ${zh?'独立分子':'mol'}`:'')+(rec.support_tier?((rec.distinct_molecules!=null?' · ':'')+rec.support_tier):'');
      const px=isLeft?(stubX+anchW+14):(stubX+12);
      const pw=Math.min(stubW-anchW-24,Math.max(115,pTxt.length*6.4+20));
      const pPill=svgEl('rect',{x:px,y:81,width:pw,height:22,rx:11,fill:admitted?'var(--tone-ok-bg)':'var(--surface-panel)',stroke:admitted?'var(--tone-ok-line)':'var(--border-default)'});
      pPill.append(svgEl('title',{},`${zh?'独立分子支持度':'Molecule corroboration'}: ${pTxt}`));
      svg.append(pPill);
      svg.append(svgEl('text',{x:px+pw/2,y:95,'text-anchor':'middle','font-size':'9.5','font-weight':'600',fill:admitted?'var(--tone-ok-ink)':'var(--text-secondary)'},pTxt));
    }
  }else if(showBp<0){
    drawStub(84,'.35',`${toolInfo?toolInfo.name:'Tool'} · ${fmtSigned(showBp)}`);
    svg.append(svgEl('rect',{x:isLeft?(stubX-120):(stubX+stubW+12),y:81,width:108,height:22,rx:11,fill:'var(--tone-warn-bg)',stroke:'var(--tone-warn-line)'}));
    svg.append(svgEl('text',{x:isLeft?(stubX-66):(stubX+stubW+66),y:95,'text-anchor':'middle','font-size':'9.8','font-weight':'600',fill:'var(--tone-warn-ink)'},fmtSigned(showBp)));
  }else{
    svg.append(svgEl('line',{x1:plotL,y1:92,x2:plotR,y2:92,stroke:'var(--border-default)','stroke-width':'1.6','stroke-dasharray':'4 4'}));
    const emptyTxt=bkt==='retained'?(zh?'父本原有端粒阳性 · 无需延伸':'Parent already telomere-positive · not targeted'):(zh?'未产出满足准入阈值的延伸候选':'No qualifying native extension candidate');
    const ew=360, ex=(plotL+plotR-ew)/2;
    svg.append(svgEl('rect',{x:ex,y:81,width:ew,height:22,rx:11,fill:'var(--surface-panel)',stroke:'var(--border-default)'}));
    svg.append(svgEl('text',{x:ex+ew/2,y:95.5,'text-anchor':'middle','font-size':'10','font-weight':'600',fill:'var(--text-muted)'},emptyTxt));
  }

  // Track 3: Delivered end
  drawStub(140,'.72',`${endObj.chrom}.${endObj.side} · ${zh?'最终交付端':'Delivered end'}`);
  if(accBp>0&&bkt==='admitted'){
    const extW=Math.max(48,Math.min(extSlot-18,Math.round(Math.log10(accBp+10)*44)));
    const ex=isLeft?(stubX-extW):(stubX+stubW);
    const dExt=svgEl('rect',{x:ex,y:137,width:extW,height:22,rx:3.5,fill:'var(--gen-closed)',stroke:'var(--gen-tel)','stroke-width':'1.4'});
    dExt.append(svgEl('title',{},`${zh?'已写入交付序列的新增延伸段':'Admitted extension written to delivered assembly'} · +${fmt(accBp)} bp · after rules: ${rec.after_rule_ids||'—'}`));
    svg.append(dExt);
    const hW=Math.min(extW-6,Math.max(18,Math.round(extW*0.42)));
    const hx=isLeft?(ex+2):(ex+extW-hW-2);
    svg.append(svgEl('rect',{x:hx,y:139,width:hW,height:18,rx:2,fill:'url(#cgat-tel-ov-repeat)',opacity:'.92'}));
    const newTip=isLeft?ex:(ex+extW);
    svg.append(svgEl('line',{x1:newTip,y1:132,x2:newTip,y2:163,stroke:'var(--gen-tel)','stroke-width':'2.4'}));
    svg.append(svgEl('text',{x:ex+extW/2,y:175,'text-anchor':'middle','font-size':'10','font-weight':'700',fill:'var(--tone-ok-ink)'},`+${fmt(accBp)} bp (${zh?'已采纳':'admitted'})`));
  }else if(rec.final_present){
    const cap=svgEl('rect',{x:capX,y:137,width:capW,height:22,rx:3,fill:'url(#cgat-tel-ov-repeat)',stroke:'var(--gen-tel)','stroke-width':'1.4'});
    cap.append(svgEl('title',{},`${zh?'最终保留原有端粒':'Retained original telomere'} · rules: ${rec.after_rule_ids||rec.before_rule_ids||'—'}`));
    svg.append(cap);
    svg.append(svgEl('line',{x1:tipX,y1:133,x2:tipX,y2:162,stroke:'var(--gen-tel)','stroke-width':'2.2'}));
    svg.append(svgEl('text',{x:capX+capW/2,y:175,'text-anchor':'middle','font-size':'9.8','font-weight':'600',fill:'var(--tone-info-ink)'},zh?'保留原有端粒 (+)':'Retained telomere (+)'));
  }else{
    svg.append(svgEl('line',{x1:tipX,y1:134,x2:tipX,y2:161,stroke:'var(--border-strong)','stroke-width':'2','stroke-dasharray':'3 2'}));
    svg.append(svgEl('text',{x:tipX+(isLeft?-8:8),y:175,'text-anchor':isLeft?'end':'start','font-size':'9.8','font-weight':'600',fill:'var(--text-muted)'},zh?'维持原末端（未检出端粒）':'Original end retained (no telomere)'));
  }
  return svg;
}

function telPlotLegend(bkt,hasExt,hasAnchorCoords){
  const bar=node('div','story-plot-key'),items=node('div','story-plot-key-items');
  const addK=(st,zh,en)=>{
    const sp=node('span','legend-item'),sw=node('i','swatch');
    sw.setAttribute('style',st);sp.append(sw,bi(zh,en));items.append(sp);
  };
  addK('background:var(--ds-0);opacity:.72','染色体末端片段','Chromosome end');
  addK('background:var(--gen-tel)','端粒重复序列','Telomere repeats');
  if(hasExt||bkt==='admitted')addK('background:var(--gen-closed)','已采纳延伸段','Admitted extension');
  if(bkt==='rejected'||bkt==='unresolved')addK('background:var(--tone-warn-bg);border:1px dashed var(--gen-patch)','未采纳/缺失端','Withheld / missing');
  const note=node('span');
  if(hasAnchorCoords){
    note.append(bi('三轨对照：基线端 → 工具提议 → 实际交付','3-track view: Baseline → Tool proposal → Delivered'));
  }else{
    note.append(bi('结构示意（无逐条比对坐标）：基线端 → 工具提议 → 实际交付','Structural schematic (per-hit coords unavailable): Baseline → Tool proposal → Delivered'));
  }
  bar.append(items,note);
  return bar;
}

function openTelInspector(panel,chrName,side,preferredTool){
  const key=`${chrName}.${side}`;
  const endObj=ends[key];
  const out=panel.querySelector('[data-tel-inspector]');
  if(!out||!endObj)return;
  out.replaceChildren();

  const toolEntries=tools.filter(t=>endObj.by_tool&&endObj.by_tool[t.key]);
  const admittedCnt=toolEntries.filter(t=>endObj.by_tool[t.key].bucket==='admitted').length;
  const sideZh=side==='L'?"5' (L)":"3' (R)";
  const sideEn=side==='L'?"5' (L)":"3' (R)";
  const titleEl=panel.querySelector('#path-event-title');
  if(titleEl){
    titleEl.replaceChildren(
      document.createTextNode(`${chrName} · ${isZh()?sideZh:sideEn}　`),
      bi(`${admittedCnt} / ${toolEntries.length} 个工具采纳延伸`,`${admittedCnt} / ${toolEntries.length} tools admitted`)
    );
  }

  const subLine=node('div','tel-info-sub');
  if(typeof endObj.window_start==='number'&&typeof endObj.window_end==='number'){
    const sW=node('span');
    sW.append(bi('末端检测区','Terminal window'),document.createTextNode(` ${fmt(endObj.window_start+1)}–${fmt(endObj.window_end)} bp`));
    subLine.append(sW);
  }
  const sP=node('span');sP.append(bi('输入基线','Parent'),document.createTextNode(` ${payload.parent_id||'lgz'}`));
  subLine.append(sP);
  if(payload.motif){const mWrap=node('span');mWrap.append(document.createTextNode('Motif '),node('code',null,payload.motif));subLine.append(mWrap);}
  subLine.append(node('code',null,key));

  const top=node('div','tel-info-head'),tabBar=node('div','tel-modal-tools'),links=node('div','tel-degap-links'),body=node('div');
  top.append(tabBar,links);
  out.append(subLine,top,body);

  function peerSummary(){
    const wrap=node('span','tel-peer-list');
    toolEntries.forEach(t=>{
      const r=endObj.by_tool[t.key], bkt=r.bucket||'unresolved', meta=bucketMeta[bkt]||bucketMeta.unresolved;
      const tag=node('span','tel-peer-tag is-'+bkt);
      const dot=node('i','tel-ov-key st-'+bkt);dot.setAttribute('aria-hidden','true');
      const dTxt=typeof r.accepted_delta_bp==='number'&&r.accepted_delta_bp>0?` +${fmt(r.accepted_delta_bp)} bp`:'';
      tag.append(dot,document.createTextNode(t.name+' '),bi(meta[0],meta[1]),document.createTextNode(dTxt));
      wrap.append(tag);
    });
    return wrap;
  }

  function addKv(grid,zh,en,val){
    const item=node('div','tel-ov-kv-item'),sm=node('small'),sp=node('span');
    sm.append(bi(zh,en));
    if(typeof val==='string')sp.textContent=val;else sp.append(val);
    item.append(sm,sp);grid.append(item);
  }

  const btns=[];
  function renderTool(tkey){
    btns.forEach(([k,b])=>b.setAttribute('aria-pressed',String(k===tkey)));
    const tInfo=toolEntries.find(t=>t.key===tkey)||toolEntries[0];
    const rec=endObj.by_tool[tInfo.key];
    links.replaceChildren();
    body.replaceChildren();

    // External exit link strictly ONLY for DEGAP (TelSeeker)
    if(tInfo.key==='degap'&&(rec.href||tInfo.global_href)){
      const a=node('a');
      a.href=rec.href||tInfo.global_href;
      a.target='_blank';a.rel='noopener noreferrer';
      a.append(bi('查看 DEGAP (TelSeeker) 完整报告 ↗','DEGAP (TelSeeker) full report ↗'));
      links.append(a);
    }

    const bkt=rec.bucket||'unresolved', meta=bucketMeta[bkt]||bucketMeta.unresolved;
    const hasAnchorCoords=Boolean(rec.anchor_coords&&Array.isArray(rec.anchor_coords)&&rec.anchor_coords.length);
    const nTxt=fmtSigned(rec.native_delta_bp), aTxt=fmtSigned(rec.accepted_delta_bp);
    const rCode=rec.reason||'';
    const rPair=reasonMap[rCode]||['按记录规则判定。','Evaluated under recorded admission rules.'];

    // Layer 1: Always-visible plain-language top verdict banner (native proposal vs admitted result; NO raw snake_case!)
    const vCls=bkt==='admitted'?' is-ok':(bkt==='rejected'?' is-warn tel-ov-verdict-err':(bkt==='unresolved'?' is-warn':''));
    const verdict=node('div','story-verdict'+vCls);
    const vBody=node('div','tel-ov-verdict-body');
    const vMain=node('div','tel-ov-verdict-main');
    const vSub=node('div','tel-ov-verdict-sub');
    const molNoteZh=rec.distinct_molecules!=null?`（${fmt(rec.distinct_molecules)} 个独立分子支持）`:'';
    const molNoteEn=rec.distinct_molecules!=null?` (${fmt(rec.distinct_molecules)} distinct molecules)`:'';
    if(bkt==='admitted'){
      vMain.append(bi(
        `${tInfo.name} 原生提议 ${nTxt}，已采纳 ${aTxt} 写入交付序列${molNoteZh}。`,
        `${tInfo.name} proposed ${nTxt} and ${aTxt} was admitted into the delivered end${molNoteEn}.`
      ));
    }else if(bkt==='fallback'){
      vMain.append(bi('精修未补齐该末端。05_final 采用已接受的端粒占位。',
                      'Refinement did not resolve this end. The 05_final FASTA uses the accepted terminal fallback.'));
    }else if(bkt==='retained'){
      vMain.append(bi(
        '精修前该端已检出达标端粒，未作为延伸目标，原样保留。',
        'A qualifying telomere was already present before refinement; not targeted and retained unchanged.'
      ));
    }else if(bkt==='rejected'){
      const propPartZh=(typeof rec.native_delta_bp==='number'&&rec.native_delta_bp!==0)?`原生提议 ${nTxt}，但未通过准入校验（实际采纳 ${aTxt}，原末端保留）。`:`候选未通过准入校验（实际采纳 ${aTxt}，原末端保留）。`;
      const propPartEn=(typeof rec.native_delta_bp==='number'&&rec.native_delta_bp!==0)?`proposed ${nTxt}, but failed admission checks (admitted ${aTxt}; original end retained).`:`candidate failed admission checks (admitted ${aTxt}; original end retained).`;
      vMain.append(bi(`${tInfo.name} ${propPartZh}`,`${tInfo.name} ${propPartEn}`));
    }else{
      const propPartZh=(typeof rec.native_delta_bp==='number'&&rec.native_delta_bp>0)?`原生提议 ${nTxt} 未采纳（实际采纳 ${aTxt}），原末端保留。`:'未产出可采纳的延伸候选，原末端保留。';
      const propPartEn=(typeof rec.native_delta_bp==='number'&&rec.native_delta_bp>0)?`proposed ${nTxt} was withheld (admitted ${aTxt}); original end retained.`:'no admissible extension candidate was produced; original end retained.';
      vMain.append(bi(`${tInfo.name} ${propPartZh}`,`${tInfo.name} ${propPartEn}`));
    }
    vSub.append(bi(rPair[0],rPair[1]));
    vBody.append(vMain,vSub);
    const pill=node('span','tel-ov-qc-chip '+meta[2]);
    pill.append(bi(meta[0],meta[1]));
    verdict.append(vBody,pill);
    body.append(verdict);

    // Layer 2: Primary 3-track schematic SVG
    const plotWrap=node('div','story-plot-frame');
    plotWrap.append(buildTelSvg(endObj,rec,tInfo),telPlotLegend(bkt,typeof rec.accepted_delta_bp==='number'&&rec.accepted_delta_bp>0,hasAnchorCoords));
    body.append(plotWrap);

    // Layer 3: Consolidated Technical Audit Drawer (QC chips + KV grid + raw rule codes, closed by default)
    const qc=node('div','tel-ov-qc-card'),qHead=node('div','tel-ov-qc-head'),qChips=node('div','tel-ov-qc-chips');
    qc.style.margin='0 0 .45rem';
    const qStrong=node('strong');qStrong.append(bi('准入质控过门摘要','Admission QC Gate Scorecard'));
    qHead.append(qStrong);
    if(rec.evidence_id)qHead.append(node('span',null,rec.evidence_id));
    qc.append(qHead);
    const addChip=(cls,zh,en)=>{const ch=node('span','tel-ov-qc-chip'+(cls?' '+cls:''));ch.append(bi(zh,en));qChips.append(ch);};
    addChip(meta[2],`判定：${meta[0]}`,`Decision: ${meta[1]}`);
    const parentPair=parentLabel(rec);
    const finZh=rec.final_present===true?'最终阳性 (+)':(rec.final_present===false?'最终阴性 (−)':'未知');
    const finEn=rec.final_present===true?'Final +':(rec.final_present===false?'Final −':'N/A');
    addChip(rec.final_present===true?'is-ok':'',`端粒状态：${parentPair[0]} → ${finZh}`,`State: ${parentPair[1]} → ${finEn}`);
    addChip((typeof rec.accepted_delta_bp==='number'&&rec.accepted_delta_bp>0)?'is-ok':'',`变化：原生 ${nTxt} → 采纳 ${aTxt}`,`Delta: Native ${nTxt} → Admitted ${aTxt}`);
    const tierPair=rec.support_tier&&tierMap[rec.support_tier]?tierMap[rec.support_tier]:null;
    if(rec.distinct_molecules!=null||rec.support_tier){
      const mZh=(rec.distinct_molecules!=null?`${fmt(rec.distinct_molecules)} 独立分子`:'')+(rec.support_tier?((rec.distinct_molecules!=null?' · ':'')+(tierPair?tierPair[0]:rec.support_tier)):'');
      const mEn=(rec.distinct_molecules!=null?`${fmt(rec.distinct_molecules)} distinct molecules`:'')+(rec.support_tier?((rec.distinct_molecules!=null?' · ':'')+(tierPair?tierPair[1]:rec.support_tier)):'');
      addChip(rec.support_tier==='multi_molecule'?'is-ok':'is-info',`分子支持：${mZh}`,`Support: ${mEn}`);
    }else{
      addChip('','分子支持：未记录','Support: —');
    }
    const ruleTxt=`${rec.before_rule_ids||'∅'} → ${rec.after_rule_ids||'∅'}`;
    addChip('',`检测规则：${ruleTxt}`,`Rules: ${ruleTxt}`);
    if(toolEntries.length>1){
      addChip(admittedCnt>0?'is-ok':'',`跨工具：${admittedCnt}/${toolEntries.length} 采纳`,`Cross-tool: ${admittedCnt}/${toolEntries.length} admitted`);
    }
    qc.append(qChips);

    const kv=node('div','tel-ov-kv-grid');
    kv.style.margin='0';
    const finMark=rec.final_present===true?'+':(rec.final_present===false?'−':'—');
    addKv(kv,'端粒状态 (精修前 → 精修后)','Telomere state (Pre-Refine → Final)',bi(`${parentPair[0]} → ${finMark}`,`${parentPair[1]} → ${finMark}`));
    addKv(kv,'Q3 历史状态','Historical Q3 status',rec.q3_status||'—');
    addKv(kv,'原生 / 采纳变化','Native / Admitted Δbp',`${nTxt}  /  ${aTxt}`);
    if(rec.distinct_molecules!=null||rec.support_tier){
      const supVal=rec.distinct_molecules!=null?`${fmt(rec.distinct_molecules)} (${rec.support_tier||'—'})`:(rec.support_tier||'—');
      addKv(kv,'分子支持 / 分级','Molecule support / Tier',supVal);
    }
    addKv(kv,'检测规则 (before → after)','Rule IDs (before → after)',ruleTxt);
    const codeSpan=node('span');
    codeSpan.append(document.createTextNode(`${rec.decision||'—'} · ${rec.native_status||'—'}`),rCode?document.createTextNode(` (${rCode})`):document.createTextNode(''));
    addKv(kv,'内部规则码','Rule codes',codeSpan);
    if(toolEntries.length>1)addKv(kv,'跨工具横向对比','Cross-tool status',peerSummary());

    const det=node('details','story-more'), sum=node('summary'), sumL=node('span'), sumR=node('span','story-more-sum'), sumBody=node('div','story-more-body');
    sumL.append(bi('技术审计：质控明细与规则码','Technical audit: QC details & rule codes'));
    const sumBits=[`Native ${nTxt}`,`Admitted ${aTxt}`];
    if(rec.distinct_molecules!=null)sumBits.push(`${fmt(rec.distinct_molecules)} mol`);
    sumR.textContent=sumBits.join(' · ');
    sum.append(sumL,sumR);
    sumBody.append(qc,kv);
    det.append(sum,sumBody);
    body.append(det);
  }

  toolEntries.forEach(t=>{
    const r=endObj.by_tool[t.key], bkt=r.bucket||'unresolved', meta=bucketMeta[bkt]||bucketMeta.unresolved;
    const btn=node(toolEntries.length===1?'span':'button','st-'+bkt);
    const dot=node('i','tel-ov-key st-'+bkt);dot.setAttribute('aria-hidden','true');
    btn.append(dot,document.createTextNode(t.name+' · '),bi(meta[0],meta[1]));
    if(toolEntries.length>1){btn.type='button';btn.addEventListener('click',()=>renderTool(t.key));}
    tabBar.append(btn);
    btns.push([t.key,btn]);
  });
  const initKey=toolEntries.some(t=>t.key===preferredTool)?preferredTool:(toolEntries[0]?toolEntries[0].key:'');
  if(initKey)renderTool(initKey);
}

document.addEventListener('cgat-story-open',ev=>{
  const b=ev.detail&&ev.detail.button;
  if(b&&b.dataset.storyOpen==='auto-tel-inspector'){
    openTelInspector(ev.target,b.dataset.telChr,b.dataset.telSide,b.dataset.telTool||activeTool);
  }
});
})();</script>"""


def strip_block(html: str) -> str:
    if TAG not in html:
        return html
    result, n = BLOCK.subn("", html)
    if n != 1 or TAG in result:
        raise ValueError("invalid telomere overview block")
    return result


def extract_batch(html: str) -> str | None:
    if TAG not in html:
        return None
    strip_block(html)
    m = BLOCK.search(html)
    if not m:
        return None
    b = re.search(r"04_telomere/([0-9a-f]{32})/", m.group(0))
    return b.group(1) if b else None


def _ordered_tel_tools(tools_map: dict) -> list[str]:
    pref = ("degap", "teloclip", "telocomp")
    return sorted(tools_map.keys(), key=lambda k: (pref.index(k) if k in pref else len(pref), str(k)))


def _extract_html_chr_lengths(html: str) -> dict[str, int]:
    """Best-effort fallback chromosome lengths from overview #ov-stage-data JSON."""
    m = re.search(r'<script[^>]*\bid="ov-stage-data"[^>]*>(.*?)</script>', html, re.S)
    if not m:
        return {}
    try:
        data = json.loads(m.group(1))
    except (ValueError, TypeError):
        return {}
    stages = data.get("stages") if isinstance(data, dict) else None
    if not isinstance(stages, dict):
        return {}
    out: dict[str, int] = {}
    for st in stages.values():
        rows = st.get("rows") if isinstance(st, dict) else None
        if not isinstance(rows, dict):
            continue
        for cname, rec in rows.items():
            bp = rec.get("bp") if isinstance(rec, dict) else None
            if isinstance(bp, int) and not isinstance(bp, bool) and bp > 0:
                out.setdefault(str(cname), bp)
    return out


def _render_overview_card(
    batch: str,
    comparison: dict | None = None,
    extra_lengths: dict[str, int] | None = None,
) -> str:
    comp = comparison if isinstance(comparison, dict) else None
    tools_map: dict = (comp.get("tools") or {}) if comp else {}
    tool_keys = _ordered_tel_tools(tools_map) if tools_map else []
    has_degap = ("degap" in tool_keys) if comp is not None else True

    degap_ext_btn = (
        f'<a class="refine-ext-link" href="04_telomere/{esc(batch)}/degap/report.html" '
        'target="_blank" rel="noopener noreferrer">'
        + bi("DEGAP (TelSeeker) 报告 ↗", "DEGAP (TelSeeker) report ↗")
        + "</a>"
    ) if has_degap else ""

    if comp is None:
        left_note = bi(
            "已完成 LGZ 后端粒精修评估，点击右侧入口查看 DEGAP (TelSeeker) 完整报告。",
            "Post-LGZ telomere refinement completed; open the DEGAP (TelSeeker) full report.",
        )
        body = (
            OVERVIEW_TELOMERE_STYLE
            + f'<div id="auto-tel-story" data-tel-batch-path="04_telomere/{esc(batch)}/">'
            + '<div class="tel-ov-bar">'
            + f'<div class="tel-ov-bar-left">{left_note}</div>'
            + f'<div class="tel-ov-bar-right">{degap_ext_btn}</div>'
            + "</div></div>"
        )
        return section(
            "telomere-refinement",
            "07b",
            "端粒精修",
            "Telomere Refinement",
            body,
            sub_zh="精修前基线 → 端粒精修",
            sub_en="Pre-Refine Baseline → Telomere Refine",
        )

    census = comp.get("census") or {}
    before_map = census.get("before") or {}
    rows = comp.get("ends") or []
    # The native comparison and admission evidence stay strict. Only the
    # delivery overlay counts resolved tips in the final-positive denominator.
    fallback_ends = {
        tk: {e["chr"] + (".L" if e["terminal"] == "5prime" else ".R")
             for e in rec.get("public_fallbacks", []) if "terminal" in e}
        for tk, rec in tools_map.items()
    }
    tools_map = {tk: dict(rec) for tk, rec in tools_map.items()}
    for tk, ends in fallback_ends.items():
        if ends:
            tools_map[tk]["fallback_count"] = len(ends)
            tools_map[tk]["final_positive"] = len(ends | {
                r["chrom"] + "." + r["side"] for r in rows if r["tool"] == tk and r["final_present"]})
    total_ends = len(before_map) or (len(rows) // max(1, len(tool_keys)))
    target_cnt = comp.get("denominator") if isinstance(comp.get("denominator"), int) else len(census.get("targets") or [])
    parent_id = str((comp.get("parent") or {}).get("parent_id") or "lgz")
    motif_votes = comp.get("motif_votes") or census.get("counts") or {}
    top_motif = next(iter(motif_votes.keys()), None)

    right_note = bi(
        f"{target_cnt} 个待修补端 / 共 {total_ends} 端 · {len(tool_keys)} 个工具",
        f"{target_cnt} target end(s) / {total_ends} total · {len(tool_keys)} tool(s)",
    )

    primary_tool = "degap" if has_degap else (tool_keys[0] if tool_keys else "")

    # Single-row tool switcher tabs (NO external links on tool tabs!)
    tab_buttons = []
    tools_payload = []
    for tk in tool_keys:
        tr = tools_map.get(tk) or {}
        t_disp = tool_display_name(tk)
        t_st = str(tr.get("status") or "published")
        new_p = tr.get("new_positive") if isinstance(tr.get("new_positive"), int) else None
        fin_p = tr.get("final_positive") if isinstance(tr.get("final_positive"), int) else None
        acc_bp = tr.get("accepted_bp") if isinstance(tr.get("accepted_bp"), int) else None
        if t_st == "failed":
            cnt_cls = " is-err"
            cnt_inner = bi("失败", "Failed")
        else:
            cnt_cls = " is-ok" if (new_p is not None and new_p > 0) else ""
            if new_p is not None and fin_p is not None:
                cnt_inner = esc(f"+{new_p} · {fin_p}/{total_ends}")
            elif new_p is not None:
                cnt_inner = esc(f"+{new_p}")
            else:
                cnt_inner = esc("—")
        pressed = "true" if tk == primary_tool else "false"
        tab_buttons.append(
            f'<button type="button" class="tel-ov-tab" data-tel-tool-tab="{esc(tk)}" aria-pressed="{pressed}">'
            f'<span>{esc(t_disp)}</span><span class="tel-ov-tab-cnt{cnt_cls}">{cnt_inner}</span></button>'
        )
        tools_payload.append({
            "key": tk,
            "name": t_disp,
            "status": t_st,
            "new_positive": new_p,
            "fallback_count": tr.get("fallback_count", 0),
            "final_positive": fin_p,
            "accepted_bp": acc_bp,
            "global_href": f"04_telomere/{batch}/degap/report.html" if tk == "degap" else None,
        })

    # Initial KPI strip for primary tool (updated dynamically on tool tab click)
    p_rec = tools_map.get(primary_tool) or {}
    p_new = p_rec.get("new_positive") if isinstance(p_rec.get("new_positive"), int) else None
    p_fin = p_rec.get("final_positive") if isinstance(p_rec.get("final_positive"), int) else None
    p_bp = p_rec.get("accepted_bp") if isinstance(p_rec.get("accepted_bp"), int) else None
    kpi_items = [
        f'<span class="tel-ov-kpi-item">{bi("新增采纳", "Admitted")} <b class="is-gain">{fmt_int(p_new)}</b></span>',
        f'<span class="tel-ov-kpi-item">{bi("最终阳性", "Final +")} <b>{esc(f"{p_fin} / {total_ends}" if p_fin is not None else "—")}</b></span>',
        f'<span class="tel-ov-kpi-item">{bi("净延伸", "Net")} <b class="is-gain">{esc(f"+{p_bp:,} bp" if p_bp is not None else "—")}</b></span>',
        f'<span class="tel-ov-kpi-item">{bi("输入基线", "Parent")} <b>{esc(parent_id)}</b></span>',
    ]
    if p_rec.get("fallback_count"):
        kpi_items.append(f'<span class="tel-ov-kpi-item">{bi("已接受占位", "Accepted fallbacks")} <b>{p_rec["fallback_count"]}</b></span>')
    if top_motif:
        kpi_items.append(f'<span class="tel-ov-kpi-item">Motif <code>{esc(top_motif)}</code></span>')
    kpi_strip = (
        '<div class="tel-ov-kpi-strip" data-tel-kpi-strip>'
        f'<div class="tel-ov-kpi-items">{"".join(kpi_items)}</div>'
        f'<span class="tel-ov-hint">{bi("点击任意染色体端查看局部证据", "Click any end for local evidence")}</span>'
        "</div>"
    )

    # Index all ends across all tools for embedded modal JSON & initial matrix
    chrom_set = {str(r.get("chrom") or "") for r in rows if r.get("chrom")}
    for k in before_map:
        if "." in k:
            chrom_set.add(k.rsplit(".", 1)[0])
    chrom_list = sorted(chrom_set, key=_nat_sort_key)

    ends_payload: OrderedDict[str, dict] = OrderedDict()
    for r in sorted(rows, key=lambda x: (_nat_sort_key(x.get("chrom", "")), 0 if x.get("side") == "L" else 1)):
        chrom = str(r.get("chrom") or "")
        side = str(r.get("side") or "L")
        tkey = str(r.get("tool") or "")
        if not chrom or not tkey:
            continue
        ekey = f"{chrom}.{side}"
        b_info = before_map.get(ekey) or {}
        if ekey not in ends_payload:
            ends_payload[ekey] = {
                "chrom": chrom,
                "side": side,
                "window_start": b_info.get("window_start"),
                "window_end": b_info.get("window_end"),
                "signal_intervals": b_info.get("report_signal_intervals") or [],
                "by_tool": {},
            }
        fallback = ekey in fallback_ends.get(tkey, ())
        ends_payload[ekey]["by_tool"][tkey] = {
            "bucket": "fallback" if fallback else _classify_end_bucket(r),
            "q3_status": r.get("q3_status"),
            "parent_present": bool(r.get("parent_present")),
            "target": bool(r.get("target")),
            "native_status": r.get("native_status"),
            "native_delta_bp": r.get("native_delta_bp"),
            "accepted_delta_bp": r.get("accepted_delta_bp"),
            "decision": r.get("decision"),
            "reason": r.get("reason"),
            "support_tier": r.get("support_tier"),
            "distinct_molecules": r.get("distinct_molecules"),
            "before_rule_ids": r.get("before_rule_ids") or "",
            "after_rule_ids": r.get("after_rule_ids") or "",
            "final_present": fallback or r.get("final_present"),
            "evidence_id": r.get("evidence_id"),
            "motif": top_motif,
            "href": f"04_telomere/{batch}/degap/report.html#end-{ekey}" if tkey == "degap" else None,
        }

    # Derive per-chromosome lengths from R-end window_end (exact chromosome length in census),
    # with optional fallback from overview HTML #ov-stage-data.
    chrom_lengths: dict[str, int] = {}
    fallback_lens = extra_lengths or {}
    for chr_name in chrom_list:
        b_r = before_map.get(f"{chr_name}.R") or {}
        b_l = before_map.get(f"{chr_name}.L") or {}
        cand = b_r.get("window_end")
        if not (isinstance(cand, int) and not isinstance(cand, bool) and cand > 0):
            cand = fallback_lens.get(chr_name)
        if not (isinstance(cand, int) and not isinstance(cand, bool) and cand > 0):
            cand = b_l.get("window_end")
        if isinstance(cand, int) and not isinstance(cand, bool) and cand > 0:
            chrom_lengths[chr_name] = cand
    max_len = max(chrom_lengths.values(), default=0)

    # Initial interactive 14px chromosome track rows (aligned with 04/05/06/07a; in-page <button>, NO external <a>!)
    mark_char = {"fallback": "F", "admitted": "+", "retained": "•", "unresolved": "○", "rejected": "!"}
    track_rows = []
    for chr_name in chrom_list:
        rec_l = (ends_payload.get(f"{chr_name}.L") or {}).get("by_tool", {}).get(primary_tool)
        rec_r = (ends_payload.get(f"{chr_name}.R") or {}).get("by_tool", {}).get(primary_tool)
        recs = [r for r in (rec_l, rec_r) if r]
        adm_n = sum(1 for r in recs if r["bucket"] == "admitted")
        pos_n = sum(1 for r in recs if r.get("final_present") is True or r["bucket"] in ("admitted", "retained"))
        net_bp = sum(r["accepted_delta_bp"] for r in recs if isinstance(r.get("accepted_delta_bp"), int) and r["accepted_delta_bp"] > 0)
        pill_cls = "tel-chr-pill has-admitted" if adm_n > 0 else ("tel-chr-pill is-both" if pos_n == 2 else "tel-chr-pill")
        pill_txt = f"+{adm_n} · {pos_n}/2" if adm_n > 0 else f"{pos_n}/2"
        clen = chrom_lengths.get(chr_name)
        sub_parts = [fmt_bp_short(clen) if clen else "—"]
        if net_bp > 0:
            sub_parts.append(f"+{net_bp:,} bp")
        width_pct = max(4.0, 100.0 * clen / max_len) if (clen and max_len > 0) else 100.0

        end_marks = []
        for sc, side_cls, rec in (("L", "is-left", rec_l), ("R", "is-right", rec_r)):
            if not rec:
                continue
            bkt = rec["bucket"]
            side_tag = "5' (L)" if sc == "L" else "3' (R)"
            d_bp = rec.get("accepted_delta_bp")
            d_txt = f" (+{d_bp:,} bp)" if isinstance(d_bp, int) and d_bp > 0 else ""
            tip = f'{chr_name} {side_tag} · {rec.get("reason") or bkt}{d_txt}'
            end_marks.append(
                f'<button type="button" class="tel-end-mark {side_cls} st-{esc(bkt)}" '
                f'data-story-open="auto-tel-inspector" data-tel-chr="{esc(chr_name)}" '
                f'data-tel-side="{sc}" data-tel-tool="{esc(primary_tool)}" '
                f'title="{esc(tip)}" aria-label="{esc(tip)}">{mark_char.get(bkt, "0")}</button>'
            )
        track_rows.append(
            '<div class="tel-row">'
            f'<div class="tel-chr-meta"><div class="tel-chr-head"><b title="{esc(chr_name)}">{esc(chr_name)}</b>'
            f'<span class="{pill_cls}">{esc(pill_txt)}</span></div>'
            f'<small>{esc(" · ".join(sub_parts))}</small></div>'
            f'<div class="tel-track-box"><div class="tel-track" style="width:{width_pct:.2f}%">{"".join(end_marks)}</div></div>'
            "</div>"
        )

    view_switch = (
        '<div class="refine-view-switch" role="group" aria-label="View mode">'
        '<button type="button" data-tel-view="track" aria-pressed="true">' + bi("分布图", "Tracks") + "</button>"
        '<button type="button" data-tel-view="matrix" aria-pressed="false">' + bi("对比表", "Matrix") + "</button>"
        "</div>"
    ) if track_rows else ""

    fallback_key = ('<span>F ' + bi('已接受端粒占位', 'Accepted fallback') + '</span>') if any(fallback_ends.values()) else ''
    legend_html = (
        '<div class="tel-ov-legend"><div class="tel-ov-legend-items">'
        f'<span data-tel-legend-track><i class="tel-key-chr"></i>{bi("LGZ 序列", "LGZ track")}</span>'
        f'<span><i class="tel-ov-key st-admitted"></i>+EXT {bi("已采纳延伸", "Admitted")}</span>'
        f'{fallback_key}<span><i class="tel-ov-key st-retained"></i>+ {bi("保留原有端粒", "Retained +")}</span>'
        f'<span><i class="tel-ov-key st-unresolved"></i>0 {bi("未解决", "Unresolved")}</span>'
        f'<span><i class="tel-ov-key st-rejected"></i>! {bi("未通过准入", "Rejected")}</span>'
        "</div></div>"
    ) if track_rows else ""

    ruler_ticks = (
        "".join(f"<span>{esc(fmt_bp_short(round(max_len * i / 4)))}</span>" for i in range(5))
        if max_len > 0
        else "<span>5′ (L)</span><span></span><span></span><span></span><span>3′ (R)</span>"
    )
    axis_html = (
        '<div class="tel-axis"><span>' + bi("染色体", "Chromosome") + '</span>'
        f'<span class="story-ruler">{ruler_ticks}</span></div>'
    ) if track_rows else ""
    zbtn = zoom_button("07b 端粒精修 · 放大视图", "07b Telomere Refinement · Enlarged view") if track_rows else ""
    track_panel_html = (
        '<div class="tel-frame" data-zoom-frame="1" data-tel-panel="track">'
        f'{axis_html}<div data-tel-rows>{"".join(track_rows)}</div>{zbtn}</div>'
    ) if track_rows else ""
    matrix_panel_html = '<div class="tel-matrix-wrap" data-tel-panel="matrix" data-tel-matrix hidden></div>' if track_rows else ""

    modal_payload = {
        "batch": batch,
        "parent_id": parent_id,
        "motif": top_motif,
        "total_ends": total_ends,
        "target_count": target_cnt,
        "max_len": max_len,
        "lengths": chrom_lengths,
        "tools": tools_payload,
        "chroms": chrom_list,
        "ends": ends_payload,
    }
    data_json = _safe_json_embed(modal_payload)

    body = (
        OVERVIEW_TELOMERE_STYLE
        + f'<div id="auto-tel-story" data-tel-batch-path="04_telomere/{esc(batch)}/">'
        + '<div class="tel-ov-bar">'
        + '<div class="tel-ov-bar-left">'
        + f'<div class="tel-ov-tabs" data-tel-tool-tabs>{"".join(tab_buttons)}</div>'
        + '<span class="tel-ov-matrix-lbl" data-tel-matrix-lbl hidden>'
        + bi("跨工具逐末端对比（点击状态胶囊查看证据）", "Cross-tool end comparison (click any badge for evidence)")
        + "</span>"
        + "</div>"
        + f'<div class="tel-ov-bar-right">{degap_ext_btn}{view_switch}</div>'
        + "</div>"
        + kpi_strip
        + legend_html
        + track_panel_html
        + matrix_panel_html
        + "</div>"
        + '<template id="auto-tel-inspector" data-title="Telomere"><div data-tel-inspector></div></template>'
        + '<template id="tel-ov-svg-seed"><svg></svg></template>'
        + f'<script type="application/json" id="auto-tel-data">{data_json}</script>'
        + OVERVIEW_TELOMERE_SCRIPT
    )
    return section(
        "telomere-refinement",
        "07b",
        "端粒精修",
        "Telomere Refinement",
        body,
        sub_zh="精修前基线 → 端粒精修",
        sub_en="Pre-Refine Baseline → Telomere Refine",
        right=right_note,
    )


def overlay(html: str, batch: str, comparison: dict | None = None) -> str:
    from refine_report import SECTION_START

    html = strip_block(html)
    if not re.fullmatch("[0-9a-f]{32}", batch):
        raise ValueError("invalid batch")
    m_final = re.search(r'<section\b[^>]*\bid="final-path"[^>]*>', html)
    if m_final:
        at = m_final.start()
    elif SECTION_START in html:
        at = html.find(SECTION_START)
    else:
        at = html.rfind("</main>")
    if at < 0:
        raise ValueError("missing overview main")
    card = _render_overview_card(batch, comparison, extra_lengths=_extract_html_chr_lengths(html))
    if TAG in card:
        raise ValueError("nested telomere marker forbidden")
    return f"{html[:at]}{START_TAG}\n{card}\n{END_TAG}\n{html[at:]}"


def table(path: Path, rows: list[dict]) -> None:
    with path.open("x", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, FIELDS, delimiter="\t", lineterminator="\n")
        w.writeheader()
        w.writerows(rows)


def end_rows(batch, parent, tool, census, status, ends):
    rows = []
    for k, b in census["before"].items():
        c, s = k.rsplit(".", 1)
        r = ends.get(k, {})
        a = r.get("after", {})
        support = r.get("evidence", [])
        rows.append(
            dict(
                batch=batch,
                parent_id=parent["parent_id"],
                parent_sha256=parent["assembly_sha256"],
                tool=tool,
                chrom=c,
                side=s,
                q3_status=census["q3_status"][k],
                parent_present=b["present"],
                target=k in census["targets"],
                native_status=status,
                native_delta_bp=r.get("native_delta_bp"),
                accepted_delta_bp=r.get("accepted_delta_bp"),
                decision=r.get("decision", status),
                reason=r.get("reason", status),
                support_tier=r.get("support_tier"),
                distinct_molecules=molecule_count(support) if support else None,
                before_rule_ids=",".join(b["matched_rule_ids"]),
                after_rule_ids=",".join(a.get("matched_rule_ids", [])),
                final_present=a.get("present"),
                evidence_id=k if r else None,
            )
        )
    return rows


def write(
    directory: Path,
    batch: str,
    parent: dict,
    census: dict,
    tools: dict,
    rows: list[dict],
    *,
    native_dirs: dict[str, Path] | None = None,
    private_paths: list[str] | tuple[str, ...] = (),
    include_overview_link: bool = True,
) -> dict:
    directory.mkdir()
    positives: dict[str, list[str]] = {}
    sibling_tools = list(tools.keys())
    native_views_by_tool: dict[str, dict] = {}

    for tool, record in tools.items():
        subset = [r for r in rows if r["tool"] == tool]
        measured = record["status"] == "published"
        target = directory / tool
        target.mkdir()
        for r in subset:
            if r["decision"] == "accepted":
                positives.setdefault(r["chrom"] + "." + r["side"], []).append(tool)
        record.update(
            new_positive=sum(r["decision"] == "accepted" for r in subset) if measured else None,
            final_positive=sum(bool(r["final_present"]) for r in subset) if measured else None,
            accepted_bp=sum(r["accepted_delta_bp"] or 0 for r in subset) if measured else None,
        )
        nv_info = {"status": "not_generated", "global_href": None, "end_hrefs": {}, "files": {}}
        if tool == "degap" and native_dirs and native_dirs.get("degap"):
            nv_info = build_telomere_native_views(native_dirs["degap"], target, private_paths)
        native_views_by_tool[tool] = nv_info
        (target / "report.html").write_text(
            render_tool_telomere_report(
                tool,
                parent,
                census,
                record,
                subset,
                batch=batch,
                sibling_tools=sibling_tools,
                native_view=nv_info,
                include_overview_link=include_overview_link,
            ),
            encoding="utf-8",
        )

    tel_order = policy_order("tel", DEFAULT_POLICY_ID)
    default_by_end = {
        end_key: next((t for t in tel_order if t in winners), None)
        for end_key, winners in positives.items()
    }
    comparison_payload = dict(
        schema="cgat.telomere-comparison",
        schema_version=1,
        policy_id=DEFAULT_POLICY_ID,
        batch=batch,
        parent=parent,
        census=census,
        denominator=len(census["targets"]),
        motif_votes=census["counts"],
        attempted=0 if census["skip"] else len(census["targets"]),
        tools=tools,
        accepted_by_end=positives,
        server_default_by_end=default_by_end,
        ends=rows,
    )
    durable_json(directory / "comparison.json", comparison_payload)
    table(directory / "telomere_comparison.tsv", rows)
    (directory / "report.html").write_text(
        render_telomere_comparison_report(
            comparison_payload,
            native_views_by_tool=native_views_by_tool,
            include_overview_link=include_overview_link,
        ),
        encoding="utf-8",
    )
    durable_json(
        directory / "manifest.json",
        {
            f.relative_to(directory).as_posix(): sha256_file(f)
            for f in sorted(directory.rglob("*"))
            if f.is_file() and f.relative_to(directory).as_posix() != "manifest.json"
        },
    )
    return comparison_payload


def re_render_batch(
    directory: Path,
    *,
    include_overview_link: bool = True,
) -> dict:
    """Re-render comparison and per-tool HTML reports from existing comparison.json (+ native_visualization if present)."""
    comp_file = Path(directory) / "comparison.json"
    comparison = json.loads(comp_file.read_text(encoding="utf-8"))
    batch = str(comparison.get("batch") or Path(directory).name)
    parent = comparison.get("parent") or {}
    census = comparison.get("census") or {}
    tools = comparison.get("tools") or {}
    rows = comparison.get("ends") or []
    sibling_tools = list(tools.keys())
    native_views_by_tool: dict[str, dict] = {}

    for tool, record in tools.items():
        target = Path(directory) / tool
        target.mkdir(parents=True, exist_ok=True)
        subset = [r for r in rows if r.get("tool") == tool]
        nv_info = load_telomere_native_views(target) if tool == "degap" else {"status": "not_generated", "global_href": None, "end_hrefs": {}, "files": {}}
        native_views_by_tool[tool] = nv_info
        (target / "report.html").write_text(
            render_tool_telomere_report(
                tool,
                parent,
                census,
                record,
                subset,
                batch=batch,
                sibling_tools=sibling_tools,
                native_view=nv_info,
                include_overview_link=include_overview_link,
            ),
            encoding="utf-8",
        )

    (Path(directory) / "report.html").write_text(
        render_telomere_comparison_report(
            comparison,
            native_views_by_tool=native_views_by_tool,
            include_overview_link=include_overview_link,
        ),
        encoding="utf-8",
    )
    durable_json(
        Path(directory) / "manifest.json",
        {
            f.relative_to(directory).as_posix(): sha256_file(f)
            for f in sorted(Path(directory).rglob("*"))
            if f.is_file() and f.relative_to(directory).as_posix() != "manifest.json"
        },
    )
    return comparison
