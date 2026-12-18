"""Single shared offline inspector. All biological labels are escaped text."""
from heapq import heappop, heappush

try:
    from render_refinement_report import bi, esc, fmt_bp_short
    from render_path_story import section, zoom_button
except ModuleNotFoundError:
    from .render_refinement_report import bi, esc, fmt_bp_short
    from .render_path_story import section, zoom_button


REASON_LABELS = {
    "accepted_by_global_interval_arbitration": ("通过全局区间仲裁并采纳", "Admitted after global interval arbitration"),
    "selected": ("通过侧翼校验并采纳", "Validated on flanks and admitted"),
    "supported": ("接缝支持度校验通过", "Junction support validation passed"),
    "q0_component_protected": ("包含受保护的 q0 初始片段，不予移除", "Protected q0 component retained"),
    "simple_gap": (
        "两侧锚点无可靠跨洞桥接支持，裁剪冲突/不可信末端并规范化为标准占位 Gap",
        "Flank anchors lack a verified bridge; unverified ends trimmed to a normalized placeholder gap",
    ),
    "complex_conflict": (
        "多源结构冲突区间，裁剪冲突边界并保留标准占位 Gap",
        "Complex multi-source conflict trimmed to a normalized placeholder gap",
    ),
    "direction_conflict": ("局部反向错配片段裁剪修正", "Inverted or misoriented local segment trimmed"),
    "reference_contig_conflict": ("跨 Contig 归属冲突边界裁剪修正", "Conflicting cross-contig boundary trimmed"),
    "reference_overlap": ("相邻组装片段末端同源重叠，切除重复冗余拷贝", "Homologous overlap between adjacent contigs deduplicated"),
    "reference_overlap_with_margin": (
        "参考投影检出同源重叠，按安全边距切除重复冗余段",
        "Reference-projected homologous overlap deduplicated with safety margin",
    ),
    "crossing_alignment_error_region": ("跨越比对异常区裁剪修正", "Alignment-error-spanning interval trimmed"),
    "unclassified_structural_error": ("局部结构异常边界修正", "Local structural boundary refined"),
    "query_overlap": ("组装片段重叠冗余去重", "Query overlap deduplicated"),
    "simple_translocation": ("局部移位片段边界裁剪", "Local translocation boundary trimmed"),
    "direct_source_overlap_keep_left_trim_right": (
        "两侧源片段末端精确重叠，保留左端拷贝并切除右端重复前缀",
        "Direct source overlap: left copy retained and right duplicate prefix trimmed",
    ),
    "reference_dominated_terminal_component": (
        "末端短冗余片段已被主干序列完整覆盖，予以移除",
        "Redundant terminal short component covered by backbone and removed",
    ),
    "near_complete_backbone_with_ambiguous_terminal_repeat": (
        "主干近完整覆盖，移除末端歧义重复短片段",
        "Near-complete backbone; ambiguous terminal repeat component removed",
    ),
    "accepted_by_structural_gap_order": ("按结构缺口顺序校验通过并采纳", "Validated and admitted in structural gap order"),
    "passed_pair_validation": ("双侧配对比对校验通过并采纳", "Paired flank validation passed and admitted"),
    "q0_supported_short_components_retained": ("短片段具备 q0 初始定位证据支持，予以保留", "Short components supported by q0 evidence and retained"),
    "no_component_lt_100000": ("无长度 < 100 kb 的孤立短片段", "No isolated short component < 100 kb"),
    "no_isolated_components": ("无孤立短片段需移除", "No isolated components to remove"),
    "filter_would_remove_entire_chromosome": ("若移除将清空整条染色体，保留原序列", "Filter withheld to avoid removing entire chromosome"),
    "correction_superseded_by_refill": (
        "先裁剪冲突边界保留临时占位 Gap，随后由下一步供体再填补闭合",
        "Conflicting boundary trimmed first, then closed by Step 2 donor refill",
    ),
    "accepted_then_removed_by_step2_filter": ("先完成局部修正，随后被孤立片段筛选合并移除", "Corrected locally, then removed by component filter"),
    "accepted_then_removed_by_step2": ("先完成局部修正，随后被下一步结构修正合并移除", "Corrected locally, then superseded and removed"),
    "fully_replaced_by_step2": ("已被后续结构修正步骤完整替换更新", "Superseded by subsequent structural step"),
    "partially_replaced_by_step2": ("部分区间已被后续结构修正步骤更新", "Partially updated by subsequent structural step"),
}

ACTION_LABELS = {
    "patch": ("供体修补", "Donor patch"),
    "refill": ("供体再填补", "Donor refill"),
    "replace": ("接缝修正", "Junction update"),
    "delete": ("冗余切除", "Redundant trim"),
    "correct_boundary": ("边界修正", "Boundary trim"),
    "filter_component": ("孤立片段筛选", "Component filter"),
    "fill": ("缺口填补", "Gap fill"),
}

ERROR_TYPE_LABELS = {
    "type1": ("Type 1 · 简单缺口边界冗余", "Type 1 · Simple gap boundary trim"),
    "type2": ("Type 2 · 局部方向冲突", "Type 2 · Local orientation conflict"),
    "type3": ("Type 3 · 跨片段归属冲突", "Type 3 · Cross-contig conflict"),
    "type4": ("Type 4 · 组装片段重叠冗余", "Type 4 · Contig overlap redundancy"),
    "type5": ("Type 5 · 参考投影同源重叠", "Type 5 · Reference-projected overlap"),
    "type6": ("Type 6 · 复杂多源结构冲突", "Type 6 · Complex structural conflict"),
}


def _human_reason(code):
    if not code:
        return bi("按阶段规则记录", "Recorded stage decision")
    if code in REASON_LABELS:
        return bi(*REASON_LABELS[code]) + f' <code class="muted">({esc(code)})</code>'
    if code.startswith("corrected_then_refilled_by:"):
        return (
            bi(
                "先裁剪冲突边界保留临时占位 Gap，随后由下一步供体再填补闭合",
                "Conflicting boundary trimmed first, then closed by Step 2 donor refill",
            )
            + ' <code class="muted">(corrected_then_refilled)</code>'
        )
    if code.startswith("accepted_then_removed_by_step2:"):
        return (
            bi("先完成局部修正，随后被下一步结构修正合并移除", "Corrected first, then superseded and removed")
            + ' <code class="muted">(superseded_by_step2)</code>'
        )
    if code.startswith("absorbed_by_structural_event:"):
        return (
            bi("已并入相邻结构修正事件一并处理", "Merged into adjacent structural repair event")
            + ' <code class="muted">(absorbed_by_structural_event)</code>'
        )
    if code.startswith("removed_") and code.endswith("_isolated_components_lt_100000"):
        mid = code[len("removed_") : -len("_isolated_components_lt_100000")]
        if mid.isdigit():
            return (
                bi(f"移除 {mid} 个长度 < 100 kb 的孤立短片段", f"Removed {mid} isolated short component(s) < 100 kb")
                + f' <code class="muted">({esc(code)})</code>'
            )
    return f'<code>{esc(code)}</code>'


def _human_action(code, detail=None):
    if isinstance(detail, dict) and detail.get("direct_overlap_bp"):
        return bi("重叠去重", "Overlap dedup")
    if code in ACTION_LABELS:
        return bi(*ACTION_LABELS[code])
    return esc(code)


def _human_error_type(code):
    if code in ERROR_TYPE_LABELS:
        return bi(*ERROR_TYPE_LABELS[code])
    return f'<code>{esc(code)}</code>'


def _story_tip(body_html: str) -> str:
    """Compact '?' hover/focus popover keeping secondary explanations & internal codes out of primary text."""
    if not body_html:
        return ""
    return (
        '<span class="story-tip" tabindex="0" role="button" aria-label="Details / 说明">'
        '?<span class="story-tip-pop">' + body_html + '</span></span>'
    )


DIALOG = """<dialog id="path-event-dialog" tabindex="-1" aria-labelledby="path-event-title"><header class="story-dlg-head"><div class="story-dlg-title-wrap"><b id="path-event-title"></b></div><button type="button" class="story-dlg-close" data-story-close aria-label="Close / 关闭">×</button></header><div class="story-dlg-body" data-story-content></div></dialog>
<style>
html:has(#path-event-dialog){scrollbar-gutter:stable}
html:has(#path-event-dialog[open]){overflow:hidden}
#path-event-dialog{padding:0;box-sizing:border-box;width:min(1040px,94vw);max-height:90vh;overflow:auto;color:var(--text-primary);background:var(--surface-panel);border:1px solid var(--border-default);border-radius:10px;box-shadow:0 20px 50px rgba(15,23,42,.24)}
#path-event-dialog.is-compact{width:min(620px,92vw)}
#path-event-dialog.is-wide{width:min(1480px,96vw);max-height:92vh}
#path-event-dialog:focus{outline:none}
#path-event-dialog::backdrop{background:rgba(15,23,42,.44);backdrop-filter:blur(1.5px)}
.story-dlg-head{position:sticky;top:0;z-index:5;display:flex;justify-content:space-between;align-items:center;gap:.75rem;padding:.72rem 1.05rem;background:var(--surface-panel);border-bottom:1px solid var(--border-subtle)}
.story-dlg-title-wrap{min-width:0;display:flex;align-items:baseline;gap:.55rem;flex-wrap:wrap}
#path-event-title{font-size:1.02rem;font-weight:700;letter-spacing:-.01em;line-height:1.35}
#path-event-title>span:not(.t-zh):not(.t-en){font-size:.85rem;font-weight:500;color:var(--text-muted)}
.story-dlg-close{flex-shrink:0;display:inline-grid;place-items:center;width:28px;height:28px;padding:0;border:1px solid var(--border-subtle);border-radius:var(--radius-sm);background:var(--surface-subtle);color:var(--text-secondary);font:600 18px/1 sans-serif;cursor:pointer;transition:background .12s,border-color .12s,color .12s}
.story-dlg-close:hover{background:var(--surface-hover);border-color:var(--border-default);color:var(--text-primary)}
.story-dlg-body{padding:.8rem 1.05rem 1rem;font-size:.85rem;line-height:1.5}
.story-plot-frame{margin:.45rem 0;padding:.58rem .75rem;border:1px solid var(--border-subtle);border-radius:var(--radius);background:var(--surface-subtle)}
.story-plot-key{display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:.35rem .85rem;margin-top:.38rem;padding-top:.35rem;border-top:1px solid var(--border-subtle);font-size:.74rem;color:var(--text-muted)}
.story-plot-key-items{display:inline-flex;flex-wrap:wrap;align-items:center;gap:.3rem .8rem}
.story-meta-strip{display:flex;flex-wrap:wrap;gap:.3rem .85rem;align-items:center;font-size:.81rem;color:var(--text-secondary);margin:.25rem 0}
.story-meta-strip code{font-size:.82em}
.story-verdict{margin:.45rem 0 0;padding:.42rem .68rem;border-left:3px solid var(--brand);border-radius:0 var(--radius-sm) var(--radius-sm) 0;background:var(--surface-subtle);color:var(--text-primary);font-size:.82rem;display:flex;align-items:center;gap:.45rem;flex-wrap:wrap}
.story-verdict.is-ok{border-left-color:var(--gen-closed);background:var(--tone-ok-bg)}
.story-verdict.is-warn{border-left-color:var(--gen-patch);background:var(--tone-warn-bg)}
.story-tip{position:relative;display:inline-flex;align-items:center;justify-content:center;width:16px;height:16px;border-radius:999px;border:1px solid var(--border-default);background:var(--surface-subtle);color:var(--text-muted);font:700 10px/1 var(--font-sans);cursor:help;vertical-align:middle;margin-left:.32rem;flex-shrink:0;user-select:none}
.story-tip:hover,.story-tip:focus-visible{border-color:var(--brand);color:var(--brand);background:var(--brand-soft);outline:none}
.story-tip-pop{display:none;position:absolute;left:50%;top:calc(100% + 6px);transform:translateX(-50%);z-index:40;width:max-content;max-width:min(340px,78vw);padding:.5rem .68rem;border-radius:var(--radius-sm);border:1px solid var(--border-default);background:var(--surface-panel);color:var(--text-primary);font-size:.75rem;font-weight:400;line-height:1.45;text-align:left;white-space:normal;box-shadow:0 8px 24px rgba(15,23,42,.16)}
.story-tip-pop code{font-size:.9em}
.story-tip:hover .story-tip-pop,.story-tip:focus-visible .story-tip-pop,.story-tip:focus-within .story-tip-pop{display:block}
.story-more{margin:.4rem 0 0;border:1px solid var(--border-subtle);border-radius:var(--radius-sm);background:var(--surface-subtle)}
.story-more>summary{list-style:none;cursor:pointer;display:flex;align-items:center;justify-content:flex-start;gap:.45rem;padding:.34rem .62rem;font-size:.76rem;font-weight:600;color:var(--text-secondary);user-select:none}
.story-more>summary::-webkit-details-marker{display:none}
.story-more>summary::before{content:"▸";display:inline-block;font-size:.75em;color:var(--text-muted);transition:transform .12s;flex-shrink:0}
.story-more[open]>summary::before{transform:rotate(90deg)}
.story-more>summary:hover{color:var(--text-primary)}
.story-more-sum{margin-left:auto;display:inline-flex;align-items:center;gap:.45rem;flex-wrap:wrap;font-weight:500;color:var(--text-muted);font-variant-numeric:tabular-nums}
.story-more-body{padding:.42rem .62rem .55rem;border-top:1px solid var(--border-subtle);background:var(--surface-panel);border-radius:0 0 var(--radius-sm) var(--radius-sm)}
.repair-kv-inline{display:flex;flex-wrap:wrap;align-items:center;gap:.28rem .9rem;margin:.38rem 0 0;padding:.38rem .65rem;border:1px solid var(--border-subtle);border-radius:var(--radius-sm);background:var(--surface-subtle);font-size:.79rem;color:var(--text-secondary);font-variant-numeric:tabular-nums}
.repair-kv-inline b{color:var(--text-primary);font-weight:600}
.repair-kv-inline code{font-size:.9em}
.repair-zoom{display:block;width:100%;height:auto}
.chart-zoom-btn{position:absolute;right:10px;bottom:8px;z-index:4;display:inline-flex;align-items:center;gap:.32rem;height:26px;padding:0 8px;border:1px solid var(--border-default);border-radius:var(--radius-sm);background:var(--surface-panel);color:var(--text-secondary);font-family:var(--font-sans);font-size:var(--text-xs);font-weight:500;line-height:1;cursor:pointer;box-shadow:0 1px 3px rgba(15,23,42,.07);transition:border-color .12s,background .12s,color .12s}
.chart-zoom-btn:hover{border-color:var(--brand);background:var(--brand-soft);color:var(--brand)}
.story-zoom-bar{display:flex;align-items:center;justify-content:space-between;gap:.75rem;flex-wrap:wrap;margin-bottom:.65rem}
.story-zoom-ctrl{display:inline-flex;align-items:center;gap:.3rem;font-size:.8rem}
.story-zoom-ctrl button{display:inline-grid;place-items:center;min-width:28px;height:28px;padding:0 .5rem;border:1px solid var(--border-default);border-radius:var(--radius-sm);background:var(--surface-subtle);color:var(--text-primary);font:600 .8rem/1 var(--font-mono);cursor:pointer;transition:border-color .12s,background .12s,color .12s}
.story-zoom-ctrl button:hover:not(:disabled){border-color:var(--brand);background:var(--brand-soft);color:var(--brand)}
.story-zoom-ctrl button:disabled{opacity:.42;cursor:not-allowed}
.story-zoom-pct{min-width:44px;text-align:center;font:600 .8rem/1 var(--font-mono);color:var(--text-secondary);font-variant-numeric:tabular-nums}
.story-zoom-stage{overflow:auto;max-height:72vh;border:1px solid var(--border-subtle);border-radius:var(--radius);background:var(--surface-panel)}
.story-zoom-stage.is-pannable{cursor:grab}
.story-zoom-stage.is-dragging{cursor:grabbing;user-select:none}
</style>
<script data-cgat-ui="1" data-path-story-ui="1">(()=>{
  const panel=document.getElementById('path-event-dialog');
  let prior=null, scroll=0;
  function openCustom(d){
    if(!d||!d.content)return;
    prior=d.trigger||null; scroll=window.scrollY;
    panel.classList.toggle('is-wide',!!d.wide);
    panel.classList.toggle('is-compact',!!d.compact);
    const titleEl=panel.querySelector('#path-event-title');
    if(d.titleZh&&d.titleEn){
      const z=document.createElement('span');z.className='t-zh';z.textContent=d.titleZh;
      const e=document.createElement('span');e.className='t-en';e.textContent=d.titleEn;
      titleEl.replaceChildren(z,e);
    }else{titleEl.textContent=d.title||'';}
    panel.querySelector('[data-story-content]').replaceChildren(d.content);
    if(!panel.open){panel.showModal();panel.focus({preventScroll:true});}
  }
  function openChartZoom(btn){
    const srcFrame=btn.closest('[data-zoom-frame="1"]');
    const scope=btn.closest('[data-version-panel]')||btn.closest('.panel.path-story');
    if(!srcFrame)return;
    const wrap=document.createElement('div');
    const bar=document.createElement('div');
    bar.className='story-zoom-bar';
    const srcLegend=scope&&scope.querySelector('.legend-row');
    if(srcLegend)bar.appendChild(srcLegend.cloneNode(true));
    const ctrl=document.createElement('div');
    ctrl.className='story-zoom-ctrl';
    const steps=[1,1.5,2,3,4];
    let idx=0;
    const outBtn=document.createElement('button');outBtn.type='button';outBtn.textContent='−';outBtn.title='Zoom out';
    const pctEl=document.createElement('span');pctEl.className='story-zoom-pct';pctEl.textContent='100%';
    const inBtn=document.createElement('button');inBtn.type='button';inBtn.textContent='+';inBtn.title='Zoom in';
    const rstBtn=document.createElement('button');rstBtn.type='button';
    const rz=document.createElement('span');rz.className='t-zh';rz.textContent='重置';
    const re=document.createElement('span');re.className='t-en';re.textContent='Reset';
    rstBtn.append(rz,re);
    ctrl.append(outBtn,pctEl,inBtn,rstBtn);
    bar.appendChild(ctrl);
    const stage=document.createElement('div');
    stage.className='story-zoom-stage';
    const clone=srcFrame.cloneNode(true);
    const cBtn=clone.querySelector('.chart-zoom-btn');
    if(cBtn)cBtn.remove();
    stage.appendChild(clone);
    function applyZoom(){
      const s=steps[idx];
      clone.style.setProperty('--chart-scale',String(s));
      pctEl.textContent=Math.round(s*100)+'%';
      outBtn.disabled=idx<=0;
      inBtn.disabled=idx>=steps.length-1;
      rstBtn.disabled=idx===0;
      stage.classList.toggle('is-pannable',s>1);
    }
    let drag=null;
    stage.addEventListener('mousedown',(e)=>{
      if(e.button!==0||steps[idx]<=1||e.target.closest('button,select,a'))return;
      if(!e.target.closest('.q0-rails,.repair-track-col,.tel-gutter,.preview-rail,.gap-track-box,.story-ruler'))return;
      drag={x:e.clientX,y:e.clientY,sl:stage.scrollLeft,st:stage.scrollTop};
      stage.classList.add('is-dragging');
    });
    stage.addEventListener('mousemove',(e)=>{
      if(!drag)return;
      stage.scrollLeft=drag.sl-(e.clientX-drag.x);
      stage.scrollTop=drag.st-(e.clientY-drag.y);
    });
    const endDrag=()=>{if(drag){drag=null;stage.classList.remove('is-dragging');}};
    stage.addEventListener('mouseup',endDrag);
    stage.addEventListener('mouseleave',endDrag);
    outBtn.addEventListener('click',()=>{if(idx>0){idx--;applyZoom();}});
    inBtn.addEventListener('click',()=>{if(idx<steps.length-1){idx++;applyZoom();}});
    rstBtn.addEventListener('click',()=>{idx=0;applyZoom();stage.scrollLeft=0;});
    applyZoom();
    wrap.append(bar,stage);
    openCustom({
      trigger:btn,wide:true,
      titleZh:btn.dataset.zoomTitleZh||'放大视图',
      titleEn:btn.dataset.zoomTitleEn||'Enlarged view',
      content:wrap
    });
  }
  function handleOpen(ev){
    const zbtn=ev.target.closest('[data-chart-zoom="1"]');
    if(zbtn){openChartZoom(zbtn);return;}
    const button=ev.target.closest('[data-story-open]');
    if(button){
      const t=document.getElementById(button.dataset.storyOpen);
      if(!t||t.tagName!=='TEMPLATE')return;
      prior=button; scroll=window.scrollY;
      panel.classList.toggle('is-wide',t.dataset.wide==='1');
      panel.classList.toggle('is-compact',t.dataset.compact==='1');
      const titleEl=panel.querySelector('#path-event-title');
      if(t.dataset.titleZh&&t.dataset.titleEn){
        const z=document.createElement('span');z.className='t-zh';z.textContent=t.dataset.titleZh;
        const e=document.createElement('span');e.className='t-en';e.textContent=t.dataset.titleEn;
        titleEl.replaceChildren(z,e);
      }else{titleEl.textContent=t.dataset.title||'';}
      panel.querySelector('[data-story-content]').replaceChildren(t.content.cloneNode(true));
      panel.dispatchEvent(new CustomEvent("cgat-story-open",{bubbles:true,detail:{button}}));
      if(!panel.open){panel.showModal();panel.focus({preventScroll:true});}
      return;
    }
    if(!panel.open)return;
    if(ev.target.closest('[data-story-close]'))panel.close();
    else if(ev.target===panel){const r=panel.getBoundingClientRect();
      if(ev.clientX<r.left||ev.clientX>r.right||ev.clientY<r.top||ev.clientY>r.bottom)panel.close();}
  }
  panel.addEventListener('cgat-open-custom',(ev)=>openCustom(ev.detail));
  document.addEventListener('click',handleOpen);
  document.addEventListener('cgat-locus-picker',handleOpen);
  panel.addEventListener('close',()=>{
    panel.classList.remove('is-wide','is-compact');
    panel.querySelector('[data-story-content]').replaceChildren();
    if(prior&&prior.isConnected)prior.focus({preventScroll:true});
    window.scrollTo({top:scroll,left:window.scrollX,behavior:"instant"}); prior=null;
  });
})();</script>"""

REPAIR_STYLE = """<style>
.repair-frame{position:relative;border:1px solid var(--border-subtle);border-radius:var(--radius);background:var(--surface-panel);overflow:hidden;padding-bottom:2.3rem}
.repair-axis,.repair-rows{display:grid;grid-template-columns:168px minmax(0,1fr);gap:.75rem;align-items:center}
.repair-axis{padding:.52rem .85rem .44rem;background:var(--surface-subtle);border-bottom:1px solid var(--border-subtle);color:var(--text-secondary);font-size:.78rem;font-weight:600}
.repair-axis .story-ruler{font-weight:500;color:var(--text-muted);font-size:.75rem}
.repair-rows{border-bottom:1px solid var(--border-subtle);padding:.68rem .85rem;transition:background .12s}
.repair-rows.has-events{align-items:start}
.repair-rows:last-of-type{border-bottom:0}
.repair-rows:hover{background:var(--surface-subtle)}
.repair-chr-col{min-width:0}
.repair-chr-head{display:flex;align-items:center;gap:.4rem;flex-wrap:wrap}
.repair-chr-head b{font:600 .85rem/1.25 var(--font-mono);color:var(--text-primary)}
.repair-state{display:inline-flex;align-items:center;padding:1px 7px;border-radius:999px;font-size:.71rem;font-weight:500;line-height:1.35;white-space:nowrap}
.repair-state.is-idle{color:var(--text-muted);background:var(--surface-subtle);border:1px solid var(--border-subtle)}
.repair-state.is-edited{color:var(--tone-warn-ink);background:var(--tone-warn-bg);border:1px solid var(--tone-warn-line);font-weight:600}
.repair-chr-len{display:block;margin-top:.16rem;font-size:.75rem;color:var(--text-muted);font-variant-numeric:tabular-nums}
.repair-track-col{min-width:0;padding:.14rem 0;background-image:linear-gradient(to right,var(--border-subtle) 1px,transparent 1px);background-size:25% 100%}
.repair-base{position:relative;height:14px;border-radius:2px}
.repair-part{position:absolute;top:0;height:14px;border-radius:2px}
.repair-part.is-ctg{min-width:6px;z-index:1;box-shadow:inset 0 0 0 .7px rgba(255,255,255,.5)}
.repair-part.is-gap{min-width:5px;z-index:2;background:repeating-linear-gradient(135deg,var(--border-strong) 0 1.5px,var(--surface-panel) 1.5px 3.5px)!important;box-shadow:inset 0 0 0 1px var(--border-strong)}
.repair-part.is-site{background:var(--gen-patch)!important;min-width:5px;z-index:3;border-radius:2px;box-shadow:inset 0 0 0 .8px rgba(255,255,255,.6)}
.repair-hits{position:relative;height:18px;margin-top:2px}
.repair-locus{position:absolute;top:0;transform:translateX(-50%);min-width:18px;height:18px;border:0;background:transparent;color:var(--gen-patch);padding:0;font-size:12px;line-height:18px;font-weight:700;cursor:pointer;z-index:3}
.repair-locus:hover{color:var(--brand);transform:translateX(-50%) scale(1.18)}
.repair-local{position:relative;margin-top:2px}
.repair-chip{position:absolute;display:inline-flex;align-items:center;gap:.38rem;max-width:32%;padding:.16rem .5rem;border:1px solid var(--border-default);border-radius:4px;background:var(--surface-panel);color:var(--text-primary);font:500 .76rem/1.25 var(--font-mono);white-space:nowrap;overflow:hidden;text-overflow:ellipsis;cursor:pointer;box-shadow:0 1px 2px rgba(15,23,42,.05);transition:border-color .12s,background .12s}
.repair-chip:hover{border-color:var(--brand);background:var(--brand-soft)}
.repair-chip-txt{overflow:hidden;text-overflow:ellipsis}
.repair-mini{display:inline-block;width:24px;height:5px;border-radius:2px;background:var(--surface-muted);border:1px solid var(--border-subtle);position:relative;flex-shrink:0;overflow:hidden}
.repair-mini i{position:absolute;top:0;bottom:0;min-width:2px;background:var(--ds-1)}
.repair-decision{padding:.65rem .8rem;margin:.5rem 0;border:1px solid var(--border-subtle);border-radius:var(--radius-sm);background:var(--surface-panel)}
.repair-decision-head{display:flex;align-items:baseline;justify-content:space-between;gap:.5rem;flex-wrap:wrap;margin-bottom:.35rem}
.repair-step-badge{display:inline-block;padding:.05rem .36rem;border-radius:3px;background:var(--brand-soft);color:var(--brand);font:600 .72rem/1.3 var(--font-mono);margin-right:.35rem}
.repair-junction-box{margin:.45rem 0;padding:.55rem .7rem;border:1px solid var(--border-subtle);border-radius:var(--radius-sm);background:var(--surface-subtle)}
.repair-filter-row{margin:.35rem 0;font-size:.8rem}
.repair-filter-row .repair-base{margin-top:.18rem;height:10px;background:var(--surface-muted)}
.repair-filter-row .repair-part{height:10px}
.repair-kv-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(210px,1fr));gap:.5rem .75rem;margin:.55rem 0;padding:.6rem .75rem;border:1px solid var(--border-subtle);border-radius:var(--radius-sm);background:var(--surface-subtle)}
.repair-kv-item{display:flex;flex-direction:column;gap:.1rem;min-width:0}
.repair-kv-item small{font-size:.73rem;color:var(--text-muted);font-weight:500}
.repair-kv-item span{font-size:.82rem;color:var(--text-primary);font-weight:600;overflow-wrap:anywhere;font-variant-numeric:tabular-nums}
.repair-delta-pill{display:inline-flex;align-items:center;padding:1px 7px;border-radius:999px;font:600 .74rem/1.35 var(--font-mono);background:var(--tone-info-bg);color:var(--tone-info-ink);border:1px solid var(--tone-info-line)}
.repair-subhead{display:flex;align-items:baseline;justify-content:space-between;gap:.5rem;margin:.7rem 0 .3rem;padding-bottom:.22rem;border-bottom:1px solid var(--border-subtle);font-size:.8rem;font-weight:700;color:var(--text-primary)}
.repair-subhead small{font-weight:500;font-size:.73rem;color:var(--text-muted)}
.repair-ev-card{margin:.5rem 0;padding:.58rem .72rem;border:1px solid var(--border-subtle);border-radius:var(--radius-sm);background:var(--surface-subtle)}
.repair-ev-chips{display:flex;flex-wrap:wrap;gap:.35rem .5rem;align-items:center}
.repair-ev-chip{display:inline-flex;align-items:center;gap:.28rem;padding:.14rem .5rem;border-radius:999px;border:1px solid var(--border-default);background:var(--surface-panel);color:var(--text-secondary);font-size:.75rem;line-height:1.35;font-variant-numeric:tabular-nums}
.repair-ev-chip.is-ok{border-color:var(--tone-ok-line);background:var(--tone-ok-bg);color:var(--tone-ok-ink);font-weight:600}
.repair-ev-chip.is-warn{border-color:var(--tone-warn-line);background:var(--tone-warn-bg);color:var(--tone-warn-ink);font-weight:600}
.repair-ev-chip.is-info{border-color:var(--tone-info-line);background:var(--tone-info-bg);color:var(--tone-info-ink);font-weight:600}
.repair-ev-table-wrap{overflow-x:auto;margin-top:.45rem}
.repair-ev-table{width:100%;border-collapse:collapse;font-size:.76rem;font-variant-numeric:tabular-nums}
.repair-ev-table th,.repair-ev-table td{padding:.28rem .48rem;border-bottom:1px solid var(--border-subtle);text-align:left;white-space:nowrap}
.repair-ev-table th{color:var(--text-muted);font-weight:600;background:var(--surface-panel)}
.repair-ev-table tr:last-child td{border-bottom:0}
.repair-ev-table code{font-size:.75rem}
.repair-ev-note{margin:.42rem 0 0;font-size:.76rem;color:var(--text-muted);line-height:1.45}
.repair-step-sup{display:inline-block;padding:.04rem .36rem;border-radius:3px;background:var(--surface-muted);color:var(--text-muted);border:1px solid var(--border-subtle);font-size:.71rem;font-weight:500;margin-left:.35rem}
.story-zoom-stage .repair-frame{border:0;border-radius:0;padding-bottom:0;overflow:visible;min-width:100%;width:calc(100% * var(--chart-scale, 1))}
.story-zoom-stage .repair-axis,.story-zoom-stage .repair-rows{grid-template-columns:196px minmax(0,1fr);gap:0;padding:0;align-items:stretch}
.story-zoom-stage .repair-axis{position:sticky;top:0;z-index:8;background:var(--surface-subtle)}
.story-zoom-stage .repair-axis>:first-child{position:sticky;left:0;z-index:9;background:var(--surface-subtle);padding:.55rem .7rem .45rem 1rem;border-right:1px solid var(--border-subtle);box-shadow:4px 0 8px -4px rgba(15,23,42,.12);display:flex;align-items:center}
.story-zoom-stage .repair-axis .story-ruler{margin:.55rem 1rem .45rem .8rem;min-width:0}
.story-zoom-stage .repair-chr-col{position:sticky;left:0;z-index:5;background:var(--surface-panel);padding:.85rem .7rem .85rem 1rem;border-right:1px solid var(--border-subtle);box-shadow:4px 0 8px -4px rgba(15,23,42,.12);display:flex;flex-direction:column;justify-content:center}
.story-zoom-stage .repair-rows:hover .repair-chr-col{background:var(--surface-subtle)}
.story-zoom-stage .repair-track-col{margin:.85rem 1rem .85rem .8rem;z-index:1;display:flex;flex-direction:column;justify-content:center}
.story-zoom-stage .repair-base,.story-zoom-stage .repair-part{height:18px}
.story-zoom-stage .repair-part.is-ctg{min-width:7px}
.story-zoom-stage .repair-part.is-gap,.story-zoom-stage .repair-part.is-site{min-width:6px}
@media (max-width:760px){
  .repair-axis,.repair-rows{grid-template-columns:108px minmax(0,1fr);gap:.45rem;padding-left:.65rem;padding-right:.65rem}
  .repair-chip{max-width:44%;font-size:.72rem}
  .story-zoom-stage .repair-axis,.story-zoom-stage .repair-rows{grid-template-columns:136px minmax(0,1fr);gap:0;padding:0}
}
</style>"""


def _coord(span):
    a, b = span
    return f"{a+1:,}–{b:,}" if a < b else f"{a:,} | {a+1:,}"


def _clip_anchor_source(h, vis_qa, vis_qb):
    if h.get("source_span_scope") == "whole_alignment":
        return tuple(h["source"])  # No donor breakpoint is recorded for a retained Q piece.
    qa, qb = h["q"]
    sa, sb = h["source"]
    qlen = max(1, qb - qa)
    slen = sb - sa
    f0 = (vis_qa - qa) / qlen
    f1 = (vis_qb - qa) / qlen
    if h["strand"] == "+":
        return round(sa + f0 * slen), round(sa + f1 * slen)
    return round(sb - f1 * slen), round(sb - f0 * slen)


def _analyze_guide_geometry(anchors):
    """Compute exact biological relationship between verified L and R anchors on full unclamped coordinates."""
    if len(anchors) != 2:
        return None
    by_side = {a.get("side"): a for a in anchors if a.get("side") in ("L", "R")}
    if len(by_side) != 2:
        return None
    la, ra = by_side["L"], by_side["R"]
    q_ov_lo, q_ov_hi = max(la["q"][0], ra["q"][0]), min(la["q"][1], ra["q"][1])
    q_overlap = (q_ov_lo, q_ov_hi) if q_ov_hi > q_ov_lo else None
    s_ov_lo, s_ov_hi = max(la["source"][0], ra["source"][0]), min(la["source"][1], ra["source"][1])
    overlap = (s_ov_lo, s_ov_hi) if s_ov_hi > s_ov_lo else None
    ori_conflict = la["strand"] != ra["strand"]
    guide_gap = None
    order_conflict = False
    if overlap is None and not ori_conflict:
        if la["strand"] == "+":
            if la["source"][1] <= ra["source"][0]:
                guide_gap = (la["source"][1], ra["source"][0])
            else:
                order_conflict = True
        else:
            if ra["source"][1] <= la["source"][0]:
                guide_gap = (ra["source"][1], la["source"][0])
            else:
                order_conflict = True
    return {
        "overlap": overlap,
        "overlap_bp": (overlap[1] - overlap[0]) if overlap else 0,
        "ori_conflict": ori_conflict,
        "strands": (la["strand"], ra["strand"]),
        "guide_gap": guide_gap,
        "gap_bp": (guide_gap[1] - guide_gap[0]) if guide_gap else 0,
        "order_conflict": order_conflict,
        "q_overlap": q_overlap,
        "q_overlap_bp": (q_overlap[1] - q_overlap[0]) if q_overlap else 0,
    }


def _human_feature(feat):
    if not isinstance(feat, str) or not feat:
        return ""
    if feat.startswith("ref_overlap_") and feat[len("ref_overlap_"):].isdigit():
        n = int(feat[len("ref_overlap_"):])
        return bi(f"参考投影重叠 {n:,} bp", f"Ref-projected overlap {n:,} bp")
    if feat.startswith("query_overlap_") and feat[len("query_overlap_"):].isdigit():
        n = int(feat[len("query_overlap_"):])
        return bi(f"查询区间重叠 {n:,} bp", f"Query overlap {n:,} bp")
    mapping = {
        "small_gap": ("小型缺口", "Small gap"),
        "medium_gap": ("中型缺口", "Medium gap"),
        "large_gap": ("大型缺口", "Large gap"),
        "direction_conflict": ("方向冲突", "Direction conflict"),
        "orientation_conflict": ("方向冲突", "Orientation conflict"),
        "crossing_alignment": ("单条跨越比对", "Single crossing alignment"),
    }
    if feat in mapping:
        return bi(*mapping[feat])
    return f"<code>{esc(feat)}</code>"


def _fmt_basis(basis):
    if basis == "mummer_len2":
        return bi("比对 LEN2", "MUMmer LEN2")
    if basis == "paf_block":
        return bi("PAF 比对块", "PAF block")
    if basis == "query_span":
        return bi("Query 跨度", "Query span")
    return ""


def _anchor_tip(h, top_label, bottom_label):
    side_tag = {"L": "L · ", "R": "R · ", "single": "Crossing · "}.get(h.get("side"), "")
    qa_bp, qb_bp = h["q"]
    sa_bp, sb_bp = h["source"]
    q_label = f'{side_tag}{top_label} {qa_bp+1:,}–{qb_bp:,} ({qb_bp-qa_bp:,} bp)'
    donor_label = f'{bottom_label} {sa_bp+1:,}–{sb_bp:,} ({sb_bp-sa_bp:,} bp, {h["strand"]})'
    shared = h.get("source_span_scope") == "whole_alignment"
    parts = ([q_label, f"shared whole-hit span: {donor_label}; per-piece donor endpoints unknown"]
             if shared else [f"{q_label} ↔ {donor_label}"])
    if "identity" in h:
        parts.append(("whole-hit id " if shared else "id ") + f'{h["identity"]:.2%}')
    if "aligned_length" in h:
        btxt = {"mummer_len2": "LEN2", "paf_block": "PAF block", "query_span": "q-span"}.get(h.get("aligned_length_basis"), "bp")
        parts.append(f'{h["aligned_length"]:,} bp ({btxt})')
    if "mapq" in h:
        parts.append("MAPQ 255 (N/A)" if h["mapq"] == 255 else f'MAPQ {h["mapq"]}')
    return " · ".join(parts)


def _evidence_scorecard(anchors, *, decision=None, detail=None, is_guide=False, guide_geom=None, top_label="q0", bottom_label="Donor"):
    """Compact keyboard-readable evidence table & decision scorecard explaining why the edit was admitted."""
    decision = decision or {}
    detail = detail or {}
    chips = []
    if is_guide and guide_geom:
        if guide_geom["overlap"]:
            ov_lo, ov_hi = guide_geom["overlap"]
            chips.append(
                f'<span class="repair-ev-chip is-warn">'
                + bi(f"引导轨同源重叠 {guide_geom['overlap_bp']:,} bp", f"Guide homologous overlap {guide_geom['overlap_bp']:,} bp")
                + f' (<code>{ov_lo+1:,}–{ov_hi:,}</code>)</span>'
            )
        elif guide_geom["guide_gap"] is not None:
            gbp = guide_geom["gap_bp"]
            chips.append(
                f'<span class="repair-ev-chip is-info">'
                + (bi(f"引导间隔 {gbp:,} bp", f"Guide span {gbp:,} bp") if gbp > 0 else bi("引导锚点首尾相邻 (0 bp)", "Guide anchors adjacent (0 bp)"))
                + '</span>'
            )
        if guide_geom["ori_conflict"]:
            s_l, s_r = guide_geom["strands"]
            chips.append(
                f'<span class="repair-ev-chip is-warn">'
                + bi(f"方向冲突（L {s_l} / R {s_r}）", f"Orientation conflict (L {s_l} / R {s_r})")
                + '</span>'
            )
        elif guide_geom["order_conflict"]:
            chips.append(
                '<span class="repair-ev-chip is-warn">'
                + bi("引导坐标顺序冲突", "Guide coordinate order conflict")
                + '</span>'
            )
        if guide_geom["q_overlap"]:
            chips.append(
                f'<span class="repair-ev-chip is-warn">'
                + bi(f"查询轨重叠 {guide_geom['q_overlap_bp']:,} bp", f"Query overlap {guide_geom['q_overlap_bp']:,} bp")
                + '</span>'
            )
    if "candidates_evaluated" in decision and decision["candidates_evaluated"] > 0:
        ev_n = decision["candidates_evaluated"]
        val_n = decision.get("candidates_validated")
        if val_n is not None:
            comp_txt = bi(f"候选竞争：1 采纳 / {ev_n:,} 条记录候选 · {val_n:,} 通过校验", f"Candidates: 1 selected / {ev_n:,} recorded · {val_n:,} validated")
        else:
            comp_txt = bi(f"候选竞争：1 采纳 / {ev_n:,} 条记录候选", f"Candidates: 1 selected / {ev_n:,} recorded")
        chips.append(f'<span class="repair-ev-chip is-ok">{comp_txt}</span>')
    et = detail.get("error_type")
    es = detail.get("error_subtype")
    if et:
        sub_txt = f' · <code>{esc(es)}</code>' if es else ""
        chips.append(f'<span class="repair-ev-chip">{_human_error_type(et)}{sub_txt}</span>')
    conf = decision.get("confidence") or detail.get("confidence")
    score = decision.get("confidence_score") if decision.get("confidence_score") is not None else detail.get("confidence_score")
    if conf or score is not None:
        parts = []
        if conf:
            parts.append(esc(conf))
        if score is not None:
            parts.append(f"{float(score):.3f}")
        chips.append(
            f'<span class="repair-ev-chip">'
            + bi("分类评分：", "Classifier score: ")
            + f'<b>{" · ".join(parts)}</b></span>'
        )
    feats = decision.get("error_features") or detail.get("error_features") or []
    for f in feats[:4]:
        hf = _human_feature(f)
        if hf:
            chips.append(f'<span class="repair-ev-chip">{hf}</span>')
    rr = decision.get("repair_reason") or detail.get("repair_reason")
    if rr:
        chips.append(f'<span class="repair-ev-chip">{bi("修复策略：", "Policy: ")}<code>{esc(rr)}</code></span>')

    table_html = ""
    if anchors:
        has_mapq = any("mapq" in a for a in anchors)
        has_ident = any("identity" in a for a in anchors)
        has_alen = any("aligned_length" in a for a in anchors)
        head_cells = [
            bi("锚点", "Anchor"),
            f'{esc(top_label)} {bi("坐标", "span")}',
            f'{esc(bottom_label)} {bi("坐标", "span")}',
            bi("方向", "Strand"),
        ]
        if has_ident:
            head_cells.append(bi("一致率", "Identity"))
        if has_alen:
            head_cells.append(bi("比对长度", "Aligned bp"))
        if has_mapq:
            head_cells.append("MAPQ")
        rows_tr = []
        for idx, a in enumerate(anchors, 1):
            side = a.get("side")
            if side == "L":
                role_lbl = bi("左侧翼 (L)", "Left flank (L)")
            elif side == "R":
                role_lbl = bi("右侧翼 (R)", "Right flank (R)")
            elif side == "single":
                role_lbl = bi("跨越命中", "Crossing hit")
            else:
                role_lbl = bi(f"锚点 #{idx}", f"Anchor #{idx}")
            qspan = a["q"]
            sspan = a["source"]
            cells = [
                f"<b>{role_lbl}</b>",
                f'<code>{_coord(qspan)}</code> ({qspan[1]-qspan[0]:,} bp)',
                f'<code>{_coord(sspan)}</code> ({sspan[1]-sspan[0]:,} bp)',
                f'<code>{esc(a["strand"])}</code>',
            ]
            if a.get("source_span_scope") == "whole_alignment":
                cells[2] += " · " + bi("共享的完整比对区间", "shared whole-hit span")
            if has_ident:
                cells.append(f'<b>{a["identity"]:.2%}</b>' if "identity" in a else "—")
            if has_alen:
                if "aligned_length" in a:
                    bnote = _fmt_basis(a.get("aligned_length_basis"))
                    cells.append(f'{a["aligned_length"]:,} bp' + (f' <small class="muted">({bnote})</small>' if bnote else ""))
                else:
                    cells.append("—")
            if has_mapq:
                if "mapq" not in a:
                    cells.append("—")
                elif a["mapq"] == 255:
                    cells.append(bi("255 (不可用)", "255 (N/A)"))
                else:
                    cells.append(f'<b>{a["mapq"]}</b>')
            rows_tr.append("<tr>" + "".join(f"<td>{c}</td>" for c in cells) + "</tr>")
        table_html = (
            '<div class="repair-ev-table-wrap"><table class="repair-ev-table"><thead><tr>'
            + "".join(f"<th>{h}</th>" for h in head_cells)
            + "</tr></thead><tbody>"
            + "".join(rows_tr)
            + "</tbody></table></div>"
        )

    if not chips and not table_html:
        return ""
    note_html = ""
    if is_guide:
        note_html = '<p class="repair-ev-note">' + bi("说明：引导比对仅用于定位边界切点与冲突判定，不向结果序列写入引导碱基。", "Note: Guide alignment supports boundary & conflict decisions only; no guide bases are inserted.") + "</p>"
    chips_html = f'<div class="repair-ev-chips">{"".join(chips)}</div>' if chips else ""
    # Build concise 1-line summary for collapsed drawer
    sum_bits = []
    if anchors:
        idents = [a["identity"] for a in anchors if "identity" in a]
        if idents:
            lo_id, hi_id = min(idents), max(idents)
            id_txt = f"{lo_id:.2%}" if abs(hi_id - lo_id) < 1e-4 else f"{lo_id:.2%}–{hi_id:.2%}"
            sum_bits.append(bi(f"{len(anchors)} 锚点 · {id_txt}", f"{len(anchors)} anchors · {id_txt}"))
        else:
            sum_bits.append(bi(f"{len(anchors)} 锚点", f"{len(anchors)} anchors"))
    if "candidates_evaluated" in decision and decision["candidates_evaluated"] > 0:
        ev_n = decision["candidates_evaluated"]
        sum_bits.append(bi(f"1/{ev_n:,} 候选", f"1/{ev_n:,} cand."))
    sum_tail = f'<span class="story-more-sum">{" · ".join(sum_bits)}</span>' if sum_bits else ""
    sum_lbl = bi("比对与判定明细", "Alignment & QC details") if anchors else bi("判定明细", "Decision details")
    return (
        '<details class="story-more repair-ev-details">'
        f'<summary><span>{sum_lbl}</span>{sum_tail}</summary>'
        f'<div class="story-more-body"><div class="repair-ev-card" style="margin:0;padding:0;border:0;background:transparent">{chips_html}{table_html}{note_html}</div></div>'
        '</details>'
    )


def _guide_display_strand(anchors, guide_geom=None):
    """Display a guide contig in reverse orientation when all anchors agree on '-', preventing artificial X-crossings."""
    if guide_geom and guide_geom.get("ori_conflict"):
        return "+"
    strands = {h.get("strand") for h in anchors if h.get("strand") in ("+", "-")}
    return "-" if strands == {"-"} else "+"


def _zoom(e, *, top_label="q0", bottom_label="Donor", is_guide=False):
    donor = e["source"]
    a, b = e["before"]
    anchors = e["anchors"]
    guide_geom = _analyze_guide_geometry(anchors) if is_guide else None
    # Separate, explicitly labelled local coordinate axes. Never extrapolate across the gap.
    raw_qmin = min([a] + [h["q"][0] for h in anchors])
    raw_qmax = max([b] + [h["q"][1] for h in anchors])
    if raw_qmin == raw_qmax:
        raw_qmin = max(0, a - 50)
        raw_qmax = b + 50
    target_bp = max(2000, b - a)
    max_flank_view = max(40000, min(240000, target_bp * 3))
    clamped_q = (raw_qmax - raw_qmin) > max(90000, target_bp * 8)
    if clamped_q:
        qmin = max(raw_qmin, a - max_flank_view)
        qmax = min(raw_qmax, b + max_flank_view)
    else:
        qmin, qmax = raw_qmin, raw_qmax
    q_span = max(1, qmax - qmin)
    pad_l, plot_w = 114, 820

    dmin = dmax = d_span = 0
    use_shared = False
    vis_anchors = []
    for h in anchors:
        vqa, vqb = max(qmin, h["q"][0]), min(qmax, h["q"][1])
        if vqa < vqb:
            vsa, vsb = _clip_anchor_source(h, vqa, vqb) if clamped_q else tuple(h["source"])
            vis_anchors.append((h, vqa, vqb, min(vsa, vsb), max(vsa, vsb)))

    if donor:
        if is_guide and clamped_q and vis_anchors:
            dmin = min(vsa for _, _, _, vsa, _ in vis_anchors)
            dmax = max(vsb for _, _, _, _, vsb in vis_anchors)
        elif clamped_q and vis_anchors:
            d_target_bp = max(2000, donor["end"] - donor["start"])
            d_flank_max = max(40000, min(240000, d_target_bp * 3))
            raw_dmin = min([donor["start"]] + [vsa for _, _, _, vsa, _ in vis_anchors])
            raw_dmax = max([donor["end"]] + [vsb for _, _, _, _, vsb in vis_anchors])
            dmin = max(raw_dmin, donor["start"] - d_flank_max)
            dmax = min(raw_dmax, donor["end"] + d_flank_max)
        else:
            dmin = min([donor["start"]] + [h["source"][0] for h in anchors])
            dmax = max([donor["end"]] + [h["source"][1] for h in anchors])
        if dmin == dmax:
            dmin = max(0, dmin - 50)
            dmax = dmax + 50
        d_span = max(1, dmax - dmin)
        use_shared = max(q_span, d_span) / min(q_span, d_span) <= 6.0

    if use_shared:
        shared = max(q_span, d_span)
        px_per_bp = plot_w / shared
        qw = q_span * px_per_bp
        dw = d_span * px_per_bp
        q_x0 = pad_l + (plot_w - qw) / 2
        if vis_anchors:
            top_mid_bp = (min(vqa for _, vqa, _, _, _ in vis_anchors) + max(vqb for _, _, vqb, _, _ in vis_anchors)) / 2
            top_mid_x = q_x0 + (top_mid_bp - qmin) * px_per_bp
            d_x0 = max(pad_l, min(pad_l + plot_w - dw, top_mid_x - dw / 2))
        else:
            d_x0 = pad_l + (plot_w - dw) / 2
    else:
        q_x0, qw = pad_l, plot_w
        d_x0, dw = pad_l, plot_w

    def qx(x):
        return q_x0 + (max(qmin, min(qmax, x)) - qmin) * qw / q_span

    h_svg = 168 if donor else 82
    svg = [
        f'<svg class="repair-zoom" viewBox="0 0 960 {h_svg}" role="img" aria-label="Local repair evidence / 局部修补证据">'
        '<defs><pattern id="cgat-ov-hatch" width="6" height="6" patternUnits="userSpaceOnUse" patternTransform="rotate(45)">'
        '<rect width="6" height="6" fill="var(--tone-warn-bg)"/><line x1="0" y1="0" x2="0" y2="6" stroke="var(--gen-patch)" stroke-width="2.2"/></pattern></defs>'
    ]
    t_lbl = top_label if len(top_label) <= 13 else top_label[:12] + "…"
    svg.append(f'<text x="10" y="39" font-size="12" font-weight="600" fill="var(--text-primary)"><title>{esc(top_label)}</title>{esc(t_lbl)}</text>')
    q_left_lbl = f"← {qmin+1:,} (full {raw_qmin+1:,})" if qmin > raw_qmin else f"{qmin+1:,}"
    q_right_lbl = f"{qmax:,} (full {raw_qmax:,}) →" if qmax < raw_qmax else f"{qmax:,}"
    svg.append(f'<text x="{q_x0:.1f}" y="18" font-size="10.5" fill="var(--text-muted)">{esc(q_left_lbl)}</text>')
    svg.append(f'<text x="{q_x0 + qw:.1f}" y="18" text-anchor="end" font-size="10.5" fill="var(--text-muted)">{esc(q_right_lbl)}</text>')

    def _anchor_fill(h):
        if is_guide:
            if guide_geom and guide_geom["ori_conflict"] and h["strand"] == "-":
                return "var(--gen-patch)"
            if h.get("side") == "L":
                return "var(--brand)"
            if h.get("side") == "R":
                return "var(--ds-2)"
            return "var(--border-strong)"
        return "var(--ds-1)"

    if donor:
        display_strand = _guide_display_strand(anchors, guide_geom) if is_guide else donor["strand"]
        rev = display_strand == "-"

        def dx(x):
            xc = max(dmin, min(dmax, x))
            return d_x0 + (dmax - xc if rev else xc - dmin) * dw / d_span

        for h, vqa, vqb, vsa, vsb in vis_anchors:
            if h.get("source_span_scope") == "whole_alignment":
                continue  # Keep both axis marks, but never invent a per-piece ribbon.
            x, y = (vsa, vsb) if h["strand"] == "+" else (vsb, vsa)
            rib_fill = _anchor_fill(h)
            rib_tip = _anchor_tip(h, top_label, bottom_label)
            dash_attr = ' stroke="var(--gen-patch)" stroke-dasharray="4 2" stroke-width="1"' if (is_guide and guide_geom and guide_geom["ori_conflict"] and h["strand"] == "-") else ""
            svg.append(
                f'<polygon points="{qx(vqa):.4f},40 {qx(vqb):.4f},40 '
                f'{dx(y):.4f},108 {dx(x):.4f},108" fill="{rib_fill}" opacity=".28"{dash_attr}>'
                f'<title>{esc(rib_tip)}</title></polygon>'
            )
        vis_d_start, vis_d_end = max(dmin, donor["start"]), min(dmax, donor["end"])
        start, end = sorted((dx(vis_d_start), dx(vis_d_end)))
        b_lbl = bottom_label if len(bottom_label) <= 13 else bottom_label[:12] + "…"
        svg.append(f'<text x="10" y="118" font-size="12" font-weight="600" fill="var(--text-secondary)"><title>{esc(bottom_label)}</title>{esc(b_lbl)}</text>')
        l_coord = f"{dmax:,} (rev)" if rev else f"{dmin+1:,}"
        r_coord = f"{dmin+1:,}" if rev else f"{dmax:,}"
        if dw >= 145:
            svg.append(f'<text x="{d_x0:.1f}" y="140" font-size="10.5" fill="var(--text-muted)">{esc(l_coord)}</text>')
            svg.append(f'<text x="{d_x0 + dw:.1f}" y="140" text-anchor="end" font-size="10.5" fill="var(--text-muted)">{esc(r_coord)}</text>')
        else:
            svg.append(f'<text x="{max(pad_l, d_x0 - 6):.1f}" y="140" text-anchor="end" font-size="10.5" fill="var(--text-muted)">{esc(l_coord)}</text>')
            svg.append(f'<text x="{min(pad_l + plot_w, d_x0 + dw + 6):.1f}" y="140" text-anchor="start" font-size="10.5" fill="var(--text-muted)">{esc(r_coord)}</text>')
        svg.append(f'<rect x="{d_x0:.4f}" y="108" width="{max(4.0, dw):.4f}" height="12" rx="3" fill="var(--border-default)"/>')
        drawn_shared = set()
        for h, _, _, vsa, vsb in vis_anchors:
            shared = h.get("source_span_scope") == "whole_alignment"
            if shared:
                span = (vsa, vsb, h["strand"], h.get("side"))
                if span in drawn_shared or vsa >= dmax or vsb <= dmin:
                    continue
                drawn_shared.add(span)
            da, db = sorted((dx(vsa), dx(vsb)))
            afill = _anchor_fill(h) if is_guide else "var(--brand)"
            atip = (f"{bottom_label} {_coord(h['source'])} · shared whole-hit span" if shared
                    else _anchor_tip(h, top_label, bottom_label))
            svg.append(f'<rect x="{da:.4f}" y="108" width="{max(2.0, db-da):.4f}" height="12" rx="2" fill="{afill}" opacity=".72"><title>{esc(atip)}</title></rect>')
        slice_bp = vis_d_end - vis_d_start if is_guide and clamped_q else (donor["end"] - donor["start"])
        slice_tip = f'{bottom_label} {donor["start"]+1:,}–{donor["end"]:,} ({donor["end"]-donor["start"]:,} bp, {donor["strand"]})'
        if is_guide:
            if guide_geom is None:
                svg.append(f'<rect x="{start:.4f}" y="106" width="{max(3.0, end-start):.4f}" height="16" rx="3" fill="var(--tone-info-line)" stroke="var(--accent)" stroke-dasharray="3 2" opacity=".45"><title>{esc(slice_tip)}</title></rect>')
            elif guide_geom["overlap"]:
                ov_lo, ov_hi = guide_geom["overlap"]
                ov_bp = guide_geom["overlap_bp"]
                v0, v1 = max(dmin, ov_lo), min(dmax, ov_hi)
                if v0 < v1:
                    ox0, ox1 = sorted((dx(v0), dx(v1)))
                    ov_tip = f'Homologous overlap on {bottom_label}: {ov_lo+1:,}–{ov_hi:,} ({ov_bp:,} bp)'
                    svg.append(
                        f'<rect x="{ox0:.4f}" y="104" width="{max(3.0, ox1-ox0):.4f}" height="20" rx="2.5" '
                        f'fill="url(#cgat-ov-hatch)" stroke="var(--gen-patch)" stroke-width="1.6"><title>{esc(ov_tip)}</title></rect>'
                    )
                    omid = min(pad_l + plot_w - 72, max(pad_l + 72, (ox0 + ox1) / 2))
                    cont = " …" if (v0 > ov_lo or v1 < ov_hi) else ""
                    svg.append(f'<text x="{omid:.1f}" y="159" text-anchor="middle" font-size="10.5" font-weight="700" fill="var(--tone-warn-ink)">Overlap {ov_bp:,} bp{cont}</text>')
                else:
                    svg.append(f'<text x="{d_x0 + dw/2:.1f}" y="159" text-anchor="middle" font-size="10.5" font-weight="600" fill="var(--tone-warn-ink)">Overlap {ov_bp:,} bp (outside window)</text>')
            elif guide_geom["guide_gap"] is not None:
                g_lo, g_hi = guide_geom["guide_gap"]
                g_bp = guide_geom["gap_bp"]
                v0, v1 = max(dmin, g_lo), min(dmax, g_hi)
                if g_bp > 0 and v0 < v1:
                    gx0, gx1 = sorted((dx(v0), dx(v1)))
                    gtip = f'Guide span between L & R anchors: {g_lo+1:,}–{g_hi:,} ({g_bp:,} bp)'
                    svg.append(f'<line x1="{gx0:.4f}" y1="114" x2="{gx1:.4f}" y2="114" stroke="var(--accent)" stroke-width="2" stroke-dasharray="4 2"><title>{esc(gtip)}</title></line>')
                    svg.append(f'<line x1="{gx0:.4f}" y1="106" x2="{gx0:.4f}" y2="122" stroke="var(--accent)" stroke-width="1.4"/>')
                    svg.append(f'<line x1="{gx1:.4f}" y1="106" x2="{gx1:.4f}" y2="122" stroke="var(--accent)" stroke-width="1.4"/>')
                    gmid = min(pad_l + plot_w - 72, max(pad_l + 72, (gx0 + gx1) / 2))
                    svg.append(f'<text x="{gmid:.1f}" y="159" text-anchor="middle" font-size="10.5" font-weight="600" fill="var(--accent)">Guide span {g_bp:,} bp</text>')
                elif g_bp == 0:
                    gx = dx(g_lo)
                    svg.append(f'<line x1="{gx:.4f}" y1="105" x2="{gx:.4f}" y2="123" stroke="var(--gen-closed)" stroke-width="1.8"/>')
                    svg.append(f'<text x="{min(pad_l + plot_w - 64, max(pad_l + 64, gx)):.1f}" y="159" text-anchor="middle" font-size="10" font-weight="600" fill="var(--tone-ok-ink)">Adjacent (0 bp)</text>')
            if guide_geom and guide_geom["ori_conflict"] and not guide_geom["overlap"]:
                s_l, s_r = guide_geom["strands"]
                svg.append(f'<text x="{d_x0 + dw/2:.1f}" y="159" text-anchor="middle" font-size="10.5" font-weight="700" fill="var(--tone-warn-ink)">Orientation conflict (L {esc(s_l)} / R {esc(s_r)})</text>')
        else:
            svg.append(f'<rect x="{start:.4f}" y="106" width="{max(3.5, end-start):.4f}" height="16" rx="3" fill="var(--ds-1)"><title>{esc(slice_tip)}</title></rect>')
            svg.append(f'<line x1="{start:.4f}" y1="102" x2="{start:.4f}" y2="125" stroke="var(--ds-1)" stroke-width="1.4"/>')
            svg.append(f'<line x1="{end:.4f}" y1="102" x2="{end:.4f}" y2="125" stroke="var(--ds-1)" stroke-width="1.4"/>')
            if slice_bp > 0:
                dmid = (start + end) / 2
                svg.append(f'<text x="{min(pad_l + plot_w - 42, max(pad_l + 42, dmid)):.1f}" y="159" text-anchor="middle" font-size="10.5" font-weight="600" fill="var(--ds-1)">{slice_bp:,} bp</text>')

    lo, hi = qx(a), qx(b)
    # State only the changed interval, not that every base here is N: a repair may trim flanks.
    svg.append(f'<rect x="{q_x0:.4f}" y="28" width="{max(4.0, qw):.4f}" height="12" rx="3" fill="var(--border-strong)" opacity=".65"/>')
    for h, vqa, vqb, _, _ in vis_anchors:
        qa, qb = qx(vqa), qx(vqb)
        afill = _anchor_fill(h) if is_guide else "var(--brand)"
        atip = _anchor_tip(h, top_label, bottom_label)
        svg.append(f'<rect x="{min(qa, qb):.4f}" y="28" width="{max(2.0, abs(qb-qa)):.4f}" height="12" rx="2" fill="{afill}" opacity=".82"><title>{esc(atip)}</title></rect>')
        if h.get("side") in ("L", "R") and abs(qb - qa) >= 24:
            svg.append(f'<text x="{(qa+qb)/2:.1f}" y="37.5" text-anchor="middle" font-size="9" font-weight="700" fill="#fff">{esc(h["side"])}</text>')
    if guide_geom and guide_geom["q_overlap"]:
        qo0, qo1 = max(qmin, guide_geom["q_overlap"][0]), min(qmax, guide_geom["q_overlap"][1])
        if qo0 < qo1:
            qx0_ov, qx1_ov = sorted((qx(qo0), qx(qo1)))
            svg.append(f'<rect x="{qx0_ov:.4f}" y="26" width="{max(2.0, qx1_ov-qx0_ov):.4f}" height="16" rx="2" fill="none" stroke="var(--tone-warn-ink)" stroke-width="1.5" stroke-dasharray="3 2"><title>Query overlap {guide_geom["q_overlap_bp"]:,} bp</title></rect>')
    rtip = f'{top_label} {a+1:,}–{b:,} ({b-a:,} bp)'
    svg.append(f'<rect x="{lo:.4f}" y="26" width="{max(3.5, hi-lo):.4f}" height="16" rx="3" fill="var(--gen-patch)"><title>{esc(rtip)}</title></rect>')
    mid = (lo + hi) / 2
    if b > a:
        svg.append(f'<text x="{min(pad_l + plot_w - 40, max(pad_l + 40, mid)):.1f}" y="18" text-anchor="middle" font-size="10.5" font-weight="600" fill="var(--tone-warn-ink)">{b-a:,} bp</text>')
    svg.append("</svg>")
    key_items = []
    if any(h.get("source_span_scope") == "whole_alignment" for h in anchors):
        key_items.append('<span>' + bi("拆分的锚点共享完整比对区间；各片段的供体端点未知。",
                                       "Split anchors share the whole-hit span; per-piece donor endpoints are unknown.") + '</span>')
    if anchors:
        if is_guide and guide_geom:
            key_items.append('<span class="legend-item"><i class="swatch" style="background:var(--brand);opacity:.82"></i>' + bi("左侧翼锚点 (L)", "Left anchor (L)") + '</span>')
            key_items.append('<span class="legend-item"><i class="swatch" style="background:var(--ds-2);opacity:.82"></i>' + bi("右侧翼锚点 (R)", "Right anchor (R)") + '</span>')
        else:
            key_items.append('<span class="legend-item"><i class="swatch" style="background:var(--brand);opacity:.78"></i>' + bi("侧翼锚点", "Flank anchors") + '</span>')
    key_items.append('<span class="legend-item"><i class="swatch" style="background:var(--gen-patch)"></i>' + bi("原替换区间", "Replaced interval") + '</span>')
    if donor:
        if is_guide:
            if guide_geom and guide_geom["overlap"]:
                key_items.append('<span class="legend-item"><i class="swatch" style="background:var(--tone-warn-bg);border:1.5px solid var(--gen-patch)"></i>' + bi("引导轨同源重叠", "Guide overlap") + '</span>')
            elif guide_geom and guide_geom["guide_gap"] is not None:
                key_items.append('<span class="legend-item"><i class="swatch" style="background:var(--tone-info-line);border:1px dashed var(--accent)"></i>' + bi("引导间隔", "Guide span") + '</span>')
            else:
                key_items.append('<span class="legend-item"><i class="swatch" style="background:var(--tone-info-line);border:1px dashed var(--accent)"></i>' + bi("引导参照区间", "Guide span") + '</span>')
        else:
            key_items.append('<span class="legend-item"><i class="swatch" style="background:var(--ds-1)"></i>' + bi("采纳供体片段", "Admitted donor slice") + '</span>')
    scale_note = ""
    if donor:
        if clamped_q:
            scale_note = '<span>' + bi(f"局部聚焦 ±{fmt_bp_short(max_flank_view)} 接缝窗口（完整锚点跨度见悬停提示）", f"Focused ±{fmt_bp_short(max_flank_view)} local window (hover for full anchor span)") + '</span>'
        else:
            scale_note = (
                '<span>' + (bi("上下轨道等比例尺（按记录的侧翼窗口范围绘制）", "Shared bp scale (recorded flank window)")
                            if use_shared else bi("上下轨道独立比例尺（跨度差异 > 6×）", "Independent scales (span ratio > 6×)")) + '</span>'
            )
    key_bar = f'<div class="story-plot-key"><div class="story-plot-key-items">{"".join(key_items)}</div>{scale_note}</div>'
    return f'<div class="story-plot-frame">{"".join(svg)}{key_bar}</div>'


def _donor_bridge_schematic(before_span, src, *, top_label="q1*", left_ctg=None, right_ctg=None, left_color="var(--ds-0)", right_color="var(--ds-3)"):
    """Clean flank-to-donor bridge schematic when a donor slice is admitted without inline PAF flank coordinates."""
    a, b = before_span
    before_bp = max(0, b - a)
    slice_bp = max(0, src["end"] - src["start"])
    delta_bp = slice_bp - before_bp
    donor_lbl = f'{src["dataset"]}/{src["name"]} ({src["strand"]})'
    short_donor = src["name"] if len(src["name"]) <= 13 else src["name"][:12] + "…"
    l_txt = (left_ctg if len(left_ctg) <= 24 else "…" + left_ctg[-23:]) if left_ctg else "Left flank"
    r_txt = (right_ctg if len(right_ctg) <= 24 else "…" + right_ctg[-23:]) if right_ctg else "Right flank"
    svg = [
        '<svg class="repair-zoom" viewBox="0 0 960 162" role="img" aria-label="Admitted donor bridge / 采纳供体桥接示意">',
        f'<text x="10" y="38" font-size="12" font-weight="600" fill="var(--text-primary)">{esc(top_label)}</text>',
        f'<rect x="114" y="26" width="296" height="14" rx="3" fill="{left_color}" opacity=".82"><title>{esc(left_ctg or "Left retained flank")}</title></rect>',
        f'<text x="262" y="19" text-anchor="middle" font-size="10" fill="var(--text-secondary)">{esc(l_txt)}</text>',
        f'<rect x="414" y="24" width="220" height="18" rx="3" fill="var(--gen-patch)"><title>{esc(top_label)} {_coord([a, b])} ({before_bp:,} bp)</title></rect>',
        f'<text x="524" y="18" text-anchor="middle" font-size="10.5" font-weight="700" fill="var(--tone-warn-ink)">{_coord([a, b])} ({before_bp:,} bp)</text>',
        f'<rect x="638" y="26" width="296" height="14" rx="3" fill="{right_color}" opacity=".82"><title>{esc(right_ctg or "Right retained flank")}</title></rect>',
        f'<text x="786" y="19" text-anchor="middle" font-size="10" fill="var(--text-secondary)">{esc(r_txt)}</text>',
        '<path d="M414 42H634L744 104H304Z" fill="var(--ds-1)" opacity=".16" stroke="var(--ds-1)" stroke-dasharray="3 2" stroke-opacity=".4"/>',
        f'<text x="524" y="78" text-anchor="middle" font-size="10.5" font-weight="600" fill="var(--text-secondary)">{before_bp:,} bp → {slice_bp:,} bp (Δ {delta_bp:+,} bp)</text>',
        f'<text x="10" y="116" font-size="12" font-weight="600" fill="var(--text-secondary)"><title>{esc(donor_lbl)}</title>{esc(short_donor)}</text>',
        '<rect x="304" y="104" width="440" height="16" rx="3" fill="var(--ds-1)"/>',
        f'<text x="304" y="138" font-size="10.5" fill="var(--text-muted)">{src["start"]+1:,}</text>',
        f'<text x="524" y="148" text-anchor="middle" font-size="10.5" font-weight="700" fill="var(--ds-1)">{esc(donor_lbl)} · {slice_bp:,} bp</text>',
        f'<text x="744" y="138" text-anchor="end" font-size="10.5" fill="var(--text-muted)">{src["end"]:,}</text>',
        '</svg>',
    ]
    key_items = [
        '<span class="legend-item"><i class="swatch" style="background:var(--ds-0)"></i>' + bi("两侧保留片段", "Retained flanking contigs") + '</span>',
        '<span class="legend-item"><i class="swatch" style="background:var(--gen-patch)"></i>' + bi("原替换区间", "Replaced interval") + '</span>',
        '<span class="legend-item"><i class="swatch" style="background:var(--ds-1)"></i>' + bi("采纳供体切取区间", "Admitted donor slice") + '</span>',
    ]
    note = '<span>' + bi("结构桥接示意（当前快照未附带逐行侧翼 PAF 锚点）", "Bridge schematic (per-line PAF flank anchors not bundled)") + '</span>'
    return f'<div class="story-plot-frame">{"".join(svg)}<div class="story-plot-key"><div class="story-plot-key-items">{"".join(key_items)}</div>{note}</div></div>'


def _part_label(p):
    ds, nm = p.get("dataset"), p.get("name")
    if ds and nm:
        return f"{ds}/{nm}"
    return nm or ds or p.get("kind") or "segment"


def _effective_after_bp(e):
    detail = e.get("detail") or {}
    if detail.get("replacement_kind") == "none" or detail.get("replacement_length") == 0:
        return 0
    oa, ob = e["after"]
    return max(0, ob - oa)


def _local_transition_view(e, *, prior, after, in_len, out_len, in_parts, out_parts, colors):
    """Render dual-track Before -> After local context & structured breakdown when no donor slice is inserted."""
    a, b = e["before"]
    oa, ob = e["after"]
    detail = e.get("detail") or {}
    before_bp = max(0, b - a)
    after_bp = _effective_after_bp(e)
    delta_bp = after_bp - before_bp

    flank_pad = max(8000, min(40000, max(before_bp, after_bp, 2500) * 2))
    w0, w1 = max(0, a - flank_pad), min(max(b, in_len or b), b + flank_pad)
    ow0, ow1 = max(0, oa - flank_pad), min(max(ob, out_len or ob), ob + flank_pad)
    w_span = max(1, w1 - w0)
    ow_span = max(1, ow1 - ow0)
    shared_span = max(w_span, ow_span)
    pad_l, plot_w = 114, 820

    def map_x(val, start0, span):
        w = plot_w * (span / shared_span)
        x0 = pad_l + (plot_w - w) / 2
        return x0 + (val - start0) * w / max(1, span)

    tw = plot_w * (w_span / shared_span)
    tx0 = pad_l + (plot_w - tw) / 2
    bw = plot_w * (ow_span / shared_span)
    bx0 = pad_l + (plot_w - bw) / 2

    svg = [
        '<svg class="repair-zoom" viewBox="0 0 960 176" role="img" aria-label="Before and after local repair context / 修补前后局部序列对照">'
        '<defs><pattern id="cgat-gap-hatch" width="6" height="6" patternUnits="userSpaceOnUse" patternTransform="rotate(45)">'
        '<line x1="0" y1="0" x2="0" y2="6" stroke="var(--border-strong)" stroke-width="2"/></pattern></defs>'
    ]
    # Top track (prior)
    svg.append(f'<text x="10" y="42" font-size="12" font-weight="600" fill="var(--text-primary)">{esc(prior)}</text>')
    svg.append(f'<text x="{tx0:.1f}" y="20" font-size="10.5" fill="var(--text-muted)">{w0+1:,}</text>')
    svg.append(f'<text x="{tx0 + tw:.1f}" y="20" text-anchor="end" font-size="10.5" fill="var(--text-muted)">{w1:,}</text>')
    svg.append(f'<rect x="{tx0:.2f}" y="30" width="{max(4.0, tw):.2f}" height="14" rx="3" fill="var(--surface-muted)" stroke="var(--border-default)"/>')
    for p in in_parts:
        ps, pe = max(w0, p["start"]), min(w1, p["end"])
        if ps >= pe:
            continue
        px0, px1 = map_x(ps, w0, w_span), map_x(pe, w0, w_span)
        is_src = p.get("kind") == "source"
        fill = colors.get(p.get("dataset"), "var(--ds-0)") if is_src else "url(#cgat-gap-hatch)"
        plbl = _part_label(p)
        ptip = f'{prior} · {plbl} · {p["start"]+1:,}–{p["end"]:,} ({p["end"]-p["start"]:,} bp)'
        svg.append(f'<rect x="{px0:.2f}" y="30" width="{max(2.0, px1-px0):.2f}" height="14" rx="2" fill="{fill}" opacity=".82"><title>{esc(ptip)}</title></rect>')
        if is_src and (px1 - px0) >= 95 and (pe <= a + 50 or ps >= b - 50):
            short = plbl if len(plbl) <= 18 else "…" + plbl[-17:]
            svg.append(f'<text x="{(px0+px1)/2:.1f}" y="56" text-anchor="middle" font-size="9.5" fill="var(--text-secondary)">{esc(short)}</text>')

    ta0, ta1 = map_x(a, w0, w_span), map_x(b, w0, w_span)
    ba0, ba1 = map_x(oa, ow0, ow_span), map_x(ob, ow0, ow_span)

    # Transition connector from prior[a..b] to after[oa..ob] (use <path>, keeping <polygon> exclusively for verified PAF anchors)
    svg.append(
        f'<path d="M{ta0:.2f} 46H{max(ta0+2.0, ta1):.2f}L{max(ba0+2.0, ba1):.2f} 116H{ba0:.2f}Z" '
        f'fill="var(--gen-patch)" opacity=".18"/>'
    )
    svg.append(f'<rect x="{ta0:.2f}" y="28" width="{max(3.5, ta1-ta0):.2f}" height="18" rx="3" fill="var(--gen-patch)"><title>{esc(prior)} {_coord([a, b])} ({before_bp:,} bp)</title></rect>')
    tmid = min(pad_l + plot_w - 56, max(pad_l + 56, (ta0 + ta1) / 2))
    svg.append(f'<text x="{tmid:.1f}" y="20" text-anchor="middle" font-size="10.5" font-weight="700" fill="var(--tone-warn-ink)">{before_bp:,} bp</text>')

    mid_x = min(pad_l + plot_w - 90, max(pad_l + 90, ((ta0 + ta1) / 2 + (ba0 + ba1) / 2) / 2))
    trans_txt = f"{before_bp:,} bp → {after_bp:,} bp ({delta_bp:+,} bp)" if after_bp > 0 else f"{before_bp:,} bp → 0 bp ({delta_bp:+,} bp)"
    svg.append(f'<text x="{mid_x:.1f}" y="86" text-anchor="middle" font-size="10.5" font-weight="600" fill="var(--text-secondary)">{esc(trans_txt)}</text>')

    # Bottom track (after)
    svg.append(f'<text x="10" y="128" font-size="12" font-weight="600" fill="var(--text-primary)">{esc(after)}</text>')
    svg.append(f'<text x="{bx0:.1f}" y="156" font-size="10.5" fill="var(--text-muted)">{ow0+1:,}</text>')
    svg.append(f'<text x="{bx0 + bw:.1f}" y="156" text-anchor="end" font-size="10.5" fill="var(--text-muted)">{ow1:,}</text>')
    svg.append(f'<rect x="{bx0:.2f}" y="116" width="{max(4.0, bw):.2f}" height="14" rx="3" fill="var(--surface-muted)" stroke="var(--border-default)"/>')
    for p in out_parts:
        ps, pe = max(ow0, p["start"]), min(ow1, p["end"])
        if ps >= pe:
            continue
        px0, px1 = map_x(ps, ow0, ow_span), map_x(pe, ow0, ow_span)
        is_src = p.get("kind") == "source"
        fill = colors.get(p.get("dataset"), "var(--ds-0)") if is_src else "url(#cgat-gap-hatch)"
        plbl = _part_label(p)
        ptip = f'{after} · {plbl} · {p["start"]+1:,}–{p["end"]:,} ({p["end"]-p["start"]:,} bp)'
        svg.append(f'<rect x="{px0:.2f}" y="116" width="{max(2.0, px1-px0):.2f}" height="14" rx="2" fill="{fill}" opacity=".88"><title>{esc(ptip)}</title></rect>')
    if after_bp > 0:
        svg.append(f'<rect x="{ba0:.2f}" y="114" width="{max(4.0, ba1-ba0):.2f}" height="18" rx="3" fill="var(--tone-warn-bg)" stroke="var(--gen-patch)" stroke-width="1.4"><title>{esc(after)} {_coord([oa, ob])} ({after_bp:,} bp)</title></rect>')
        bmid = min(pad_l + plot_w - 48, max(pad_l + 48, (ba0 + ba1) / 2))
        svg.append(f'<text x="{bmid:.1f}" y="156" text-anchor="middle" font-size="10.5" font-weight="700" fill="var(--tone-warn-ink)">{after_bp:,} bp N</text>')
    else:
        svg.append(f'<line x1="{ba0:.2f}" y1="111" x2="{ba0:.2f}" y2="135" stroke="var(--gen-closed)" stroke-width="2.4"/>')
        bmid = min(pad_l + plot_w - 56, max(pad_l + 56, ba0))
        svg.append(f'<text x="{bmid:.1f}" y="156" text-anchor="middle" font-size="10.5" font-weight="700" fill="var(--tone-ok-ink)">0 bp (seamless)</text>')
    svg.append("</svg>")

    key_items = [
        '<span class="legend-item"><i class="swatch" style="background:var(--ds-0)"></i>' + bi("保留组装片段", "Retained source contig") + '</span>',
        '<span class="legend-item"><i class="swatch" style="background:var(--gen-patch)"></i>' + bi("原裁剪/替换区间", "Trimmed / replaced span") + '</span>',
        (
            '<span class="legend-item"><i class="swatch is-orig-gap"></i>' + bi("规范化占位 Gap (N)", "Normalized placeholder Gap (N)") + '</span>'
            if after_bp > 0
            else '<span class="legend-item"><i class="swatch" style="background:var(--gen-closed)"></i>' + bi("重叠去重无缝接合", "Gapless deduplicated join") + '</span>'
        ),
    ]
    scale_note = '<span>' + bi(f"局部窗口 ±{fmt_bp_short(flank_pad)} 同比例尺对照", f"Local ±{fmt_bp_short(flank_pad)} shared-scale context") + '</span>'
    plot_html = f'<div class="story-plot-frame">{"".join(svg)}<div class="story-plot-key"><div class="story-plot-key-items">{"".join(key_items)}</div>{scale_note}</div></div>'

    # Compute exact composition inside [a, b] and immediate flanking contigs from in_parts / detail
    comp_zh, comp_en = [], []
    for p in in_parts:
        ov0, ov1 = max(a, p["start"]), min(b, p["end"])
        if ov0 < ov1:
            nbp = ov1 - ov0
            if p.get("kind") == "source":
                pl = esc(_part_label(p))
                comp_zh.append(f"{pl} 裁剪 {nbp:,} bp")
                comp_en.append(f"{pl} trimmed {nbp:,} bp")
            else:
                comp_zh.append(f"原 Gap {nbp:,} bp")
                comp_en.append(f"Original Gap {nbp:,} bp")

    left_ctg = right_ctg = None
    for p in in_parts:
        if p.get("kind") == "source":
            if p["start"] < a and p["end"] >= max(0, a - 5000):
                left_ctg = _part_label(p)
            if p["end"] > b and p["start"] <= b + 5000 and right_ctg is None:
                right_ctg = _part_label(p)
    if not left_ctg and detail.get("left_source"):
        s = detail["left_source"]
        left_ctg = f'{s["dataset"]}/{s["name"]}' if s.get("dataset") else s["name"]
    if not right_ctg and detail.get("right_source"):
        s = detail["right_source"]
        right_ctg = f'{s["dataset"]}/{s["name"]}' if s.get("dataset") else s["name"]

    kvs = [
        (bi("处理动作", "Action"), _human_action(e["action"], detail)),
        (
            bi("区间长度变化", "Span change"),
            f'{before_bp:,} bp → {after_bp:,} bp ({delta_bp:+,} bp)',
        ),
    ]
    if left_ctg or right_ctg:
        kvs.append((
            bi("两侧邻接来源", "Flanking contigs"),
            esc(f'{left_ctg or "—"}  ↔  {right_ctg or "—"}'),
        ))
    if comp_zh:
        kvs.append((
            bi("原区间构成", "Input span breakdown"),
            f'<span class="t-zh">{" + ".join(comp_zh)}</span><span class="t-en">{" + ".join(comp_en)}</span>',
        ))
    if detail.get("direct_overlap_bp"):
        kvs.append((bi("直接同源重叠", "Direct overlap"), f'{detail["direct_overlap_bp"]:,} bp'))
    elif detail.get("left_trim") is not None or detail.get("right_trim") is not None:
        lt = detail.get("left_trim", 0)
        rt = detail.get("right_trim", 0)
        if lt or rt:
            kvs.append((
                bi("边界裁剪量", "Boundary trims"),
                bi(f"左端 {lt:,} bp · 右端 {rt:,} bp", f"Left {lt:,} bp · Right {rt:,} bp"),
            ))
    if detail.get("error_type"):
        kvs.append((bi("结构分类", "Classification"), _human_error_type(detail["error_type"])))

    kv_html = '<div class="repair-kv-grid">' + "".join(
        f'<div class="repair-kv-item"><small>{k}</small><span>{v}</span></div>' for k, v in kvs
    ) + '</div>'
    return plot_html + kv_html


def _extract_flanks_and_comp(span, in_parts, detail=None, colors=None):
    a, b = span
    detail = detail or {}
    colors = colors or {}
    comp_zh, comp_en = [], []
    left_ctg = right_ctg = None
    left_ds = right_ds = None
    for p in in_parts or ():
        ov0, ov1 = max(a, p["start"]), min(b, p["end"])
        if ov0 < ov1:
            nbp = ov1 - ov0
            if p.get("kind") == "source":
                pl = esc(_part_label(p))
                comp_zh.append(f"{pl} 裁剪 {nbp:,} bp")
                comp_en.append(f"{pl} trimmed {nbp:,} bp")
            else:
                comp_zh.append(f"原 Gap {nbp:,} bp")
                comp_en.append(f"Original Gap {nbp:,} bp")
        if p.get("kind") == "source":
            if p["start"] < a and p["end"] >= max(0, a - 5000):
                left_ctg = _part_label(p)
                left_ds = p.get("dataset")
            if p["end"] > b and p["start"] <= b + 5000 and right_ctg is None:
                right_ctg = _part_label(p)
                right_ds = p.get("dataset")
    if not left_ctg and detail.get("left_source"):
        s = detail["left_source"]
        left_ctg = f'{s["dataset"]}/{s["name"]}' if s.get("dataset") else s["name"]
        left_ds = s.get("dataset")
    if not right_ctg and detail.get("right_source"):
        s = detail["right_source"]
        right_ctg = f'{s["dataset"]}/{s["name"]}' if s.get("dataset") else s["name"]
        right_ds = s.get("dataset")
    l_col = colors.get(left_ds, "var(--ds-0)") if left_ds else "var(--ds-0)"
    r_col = colors.get(right_ds, "var(--ds-3)") if right_ds else "var(--ds-3)"
    return left_ctg, right_ctg, l_col, r_col, comp_zh, comp_en


def structural_detail(d, step_idx=None, total_steps=1, *, in_parts=(), colors=None, show_junction_box=True, flanks_shown_above=False):
    kind = d["kind"]
    step_tag = f'<span class="repair-step-badge">{step_idx}/{total_steps}</span>' if step_idx and total_steps > 1 else ""
    reason_html = _human_reason(d["reason"])
    a0, b0 = d.get("before", [0, 0])
    before_bp = max(0, b0 - a0)
    left_ctg, right_ctg, l_col, r_col, comp_zh, comp_en = _extract_flanks_and_comp([a0, b0], in_parts, d, colors)

    tip_parts = []
    if d.get("reason"):
        tip_parts.append(reason_html)
    if d.get("error_type"):
        tip_parts.append(bi("分类：", "Type: ") + _human_error_type(d["error_type"]))
    if comp_zh:
        tip_parts.append(bi("原区间：", "Input: ") + f'<span class="t-zh">{" + ".join(comp_zh)}</span><span class="t-en">{" + ".join(comp_en)}</span>')
    if d.get("left_trim") or d.get("right_trim"):
        lt, rt = d.get("left_trim", 0), d.get("right_trim", 0)
        tip_parts.append(bi(f"裁剪：左 {lt:,} bp / 右 {rt:,} bp", f"Trim: L {lt:,} bp / R {rt:,} bp"))

    head_right = ""

    def _build_inline_kv(after_bp_val):
        bits = [f'<span>{bi("区间：", "Span: ")}<b>{before_bp:,} → {after_bp_val:,} bp</b> (Δ {after_bp_val - before_bp:+,} bp)</span>']
        if (left_ctg or right_ctg) and not flanks_shown_above:
            bits.append(f'<span>{bi("侧翼：", "Flanks: ")}<b>{esc(left_ctg or "—")} ↔ {esc(right_ctg or "—")}</b></span>')
        if d.get("error_type"):
            bits.append(f'<span>{_human_error_type(d["error_type"])}</span>')
        return '<div class="repair-kv-inline">' + "".join(bits) + '</div>'

    if kind == "refill":
        src = d["source"]
        local_gap = d.get("local_before") or d["before"]
        local_edit = d.get("edit_before") or local_gap
        gap_bp = max(0, local_gap[1] - local_gap[0])
        replaced_bp = max(0, local_edit[1] - local_edit[0])
        title = bi("供体片段回填", "Donor slice refill")
        if d.get("round"):
            tip_parts.insert(0, bi(f"第 {d['round']} 轮 · 中间序列坐标", f"Round {d['round']} · intermediate coordinates"))
        slice_bp = src["end"] - src["start"]
        head_right = f'<b>{esc(src["dataset"])} / {esc(src["name"])} ({esc(src["strand"])})</b> · <code>{_coord([src["start"], src["end"]])}</code> ({slice_bp:,} bp)'
        if d["anchors"]:
            msg = _zoom({"source": src, "before": local_edit, "anchors": d["anchors"]}, top_label="q1*", bottom_label=src["name"])
        else:
            msg = _donor_bridge_schematic(
                local_edit, src, top_label="q1*", left_ctg=left_ctg, right_ctg=right_ctg, left_color=l_col, right_color=r_col
            )
        refill_bits = [
            f'<span>{bi("工作区间替换：", "Replaced: ")}<b>{replaced_bp:,} bp → {slice_bp:,} bp</b> (Δ {slice_bp - replaced_bp:+,} bp)'
            + (f' · <small class="muted">Gap {gap_bp:,} bp</small>' if local_edit != local_gap else "")
            + '</span>',
        ]
        if (left_ctg or right_ctg) and not flanks_shown_above:
            refill_bits.append(f'<span>{bi("侧翼：", "Flanks: ")}<b>{esc(left_ctg or "—")}  ↔  {esc(right_ctg or "—")}</b></span>')
        msg += '<div class="repair-kv-inline">' + "".join(refill_bits) + '</div>'
        ev_card = _evidence_scorecard(
            d["anchors"],
            decision=d.get("decision"),
            detail=d,
            is_guide=False,
            top_label="q1*",
            bottom_label=src["name"],
        )
        if ev_card:
            msg += ev_card
    elif kind == "filter":
        title = bi("筛选孤立片段", "Filter isolated components")
        # The filter ran on the corrected/refilled intermediate. Do not map these intervals onto q1 by offset.
        ranges = (
            [(ab, bi("保留", "Kept"), "--ds-1") for ab in d["kept"]]
            + [(ab, bi("移除", "Removed") if d["applied"] else bi("未采用移除", "Removal withheld"), "--gen-patch") for ab in d["removed"]]
            + [(ab, bi("受保护", "Protected"), "--ds-2") for ab in d["protected"]]
        )
        scale = max((ab[1] for ab, _, _ in ranges), default=1)
        rows_html = "".join(
            f'<div class="repair-filter-row"><span><b>{text}</b> · <code>{_coord(ab)}</code> ({ab[1]-ab[0]:,} bp)</span>'
            f'<div class="repair-base"><span class="repair-part" style="left:{100*ab[0]/scale:.6g}%;width:{max(0.6, 100*(ab[1]-ab[0])/scale):.6g}%;background:var({color})"></span></div></div>'
            for ab, text, color in ranges
        )
        msg = rows_html
    elif kind == "overlap":
        title = bi("侧翼重叠去重（无 Gap）", "Direct overlap join (gapless)")
        n = d["bp"]
        a_side, b_side = map(esc, d["sides"])
        head_right = bi(f"精确重叠 {n:,} bp", f"Exact overlap {n:,} bp")
        tip_parts.append(bi("定向来源片段首尾精确重叠，移除重复前缀，未插入引导序列。", "Oriented source ends overlap exactly; one copy retained, no guide bases inserted."))
        if show_junction_box and not (d.get("guide") and d["anchors"]):
            msg = (
                '<div class="repair-junction-box">'
                '<svg class="repair-zoom" viewBox="0 0 800 84" role="img" aria-label="Direct overlap deduplication / 重叠去重接合">'
                '<text x="8" y="27" font-size="11" font-weight="600" fill="var(--text-secondary)">q1</text>'
                f'<rect x="88" y="17" width="300" height="10" rx="2" fill="{l_col}"/>'
                f'<text x="210" y="13" text-anchor="middle" font-size="9.5" fill="var(--text-secondary)">{a_side}</text>'
                '<rect x="338" y="16" width="50" height="12" rx="1" fill="var(--ds-1)"/>'
                '<rect x="412" y="16" width="50" height="12" rx="1" fill="var(--ds-1)"/>'
                f'<rect x="412" y="17" width="300" height="10" rx="2" fill="{r_col}" opacity=".85"/>'
                f'<text x="585" y="13" text-anchor="middle" font-size="9.5" fill="var(--text-secondary)">{b_side}</text>'
                '<path d="M363 32V40H437V32" stroke="var(--text-muted)" fill="none"/>'
                '<text x="8" y="66" font-size="11" font-weight="600" fill="var(--text-primary)">q2</text>'
                f'<rect x="88" y="56" width="300" height="10" rx="2" fill="{l_col}"/>'
                f'<rect x="388" y="56" width="250" height="10" rx="2" fill="{r_col}"/>'
                '</svg></div>'
                + _build_inline_kv(0)
            )
        else:
            msg = ""
    elif kind == "gap":
        title = bi("边界裁剪（保留占位 Gap）", "Flank trim (placeholder gap)")
        head_right = f'{before_bp:,} bp → {d["bp"]:,} N'
        tip_parts.append(bi("引导比对仅定位裁剪切点，不向 q2 写入引导序列；保留占位 N 供后续步骤回填。", "Guide alignment locates trim points only; no guide bases inserted, placeholder N retained."))
        if show_junction_box and not (d.get("guide") and d["anchors"]):
            l_short = esc((left_ctg if len(left_ctg) <= 24 else "…" + left_ctg[-23:]) if left_ctg else "Left contig")
            r_short = esc((right_ctg if len(right_ctg) <= 24 else "…" + right_ctg[-23:]) if right_ctg else "Right contig")
            msg = (
                '<div class="repair-junction-box">'
                '<svg class="repair-zoom" viewBox="0 0 800 58" role="img" aria-label="Placeholder gap retained / 保留占位 Gap">'
                '<text x="8" y="38" font-size="11" font-weight="600" fill="var(--text-primary)">q1*</text>'
                f'<text x="220" y="16" text-anchor="middle" font-size="9.5" fill="var(--text-secondary)">{l_short}</text>'
                f'<rect x="88" y="24" width="265" height="12" rx="2" fill="{l_col}"/>'
                '<rect x="353" y="23" width="94" height="14" rx="2" fill="var(--tone-warn-bg)" stroke="var(--gen-patch)"/>'
                f'<text x="400" y="34" text-anchor="middle" font-size="10.5" font-weight="700" fill="var(--tone-warn-ink)">{d["bp"]:,} N</text>'
                f'<text x="580" y="16" text-anchor="middle" font-size="9.5" fill="var(--text-secondary)">{r_short}</text>'
                f'<rect x="447" y="24" width="265" height="12" rx="2" fill="{r_col}"/>'
                '</svg></div>'
                + _build_inline_kv(d["bp"])
            )
        else:
            msg = ""
    elif kind == "remove":
        title = bi("移除冗余片段", "Remove redundant span")
        tip_parts.append(bi("原区间被相邻可靠片段覆盖而移除，未新增供体序列。", "Redundant span covered by flanking contigs; removed without donor insertion."))
        msg = _build_inline_kv(0) if show_junction_box else ""
    else:
        title = bi("结构修正", "Recorded correction")
        msg = f'<p><code>{esc(d["action"])}</code></p>'

    if d.get("guide") and d["anchors"]:
        g = d["guide"]
        spans = [a["source"] for a in d["anchors"]]
        lo = min(ab[0] for ab in spans)
        hi = max(ab[1] for ab in spans)
        guide_geom = _analyze_guide_geometry(d["anchors"])
        g_strand = _guide_display_strand(d["anchors"], guide_geom)
        guide_lbl = f'{bi("引导：", "Guide: ")}<b>{esc(g["dataset"])} / {esc(g["name"])} ({esc(g_strand)})</b>'
        head_right = f'{guide_lbl} · {head_right}' if head_right else guide_lbl
        msg += _zoom({"before": d["before"], "anchors": d["anchors"], "source": {"start": lo, "end": hi, "strand": g_strand}},
                     top_label="q1", bottom_label=g["name"], is_guide=True)
        msg += _evidence_scorecard(
            d["anchors"],
            decision=d.get("decision"),
            detail=d,
            is_guide=True,
            guide_geom=guide_geom,
            top_label="q1",
            bottom_label=g["name"],
        )
    elif kind not in ("refill", "filter"):
        ev_card = _evidence_scorecard([], decision=d.get("decision"), detail=d, is_guide=False)
        if ev_card:
            msg += ev_card
    tip_html = _story_tip("<br>".join(tip_parts))
    right_html = f'<small class="muted">{head_right}</small>' if head_right else ""
    return (
        f'<div class="repair-decision">'
        f'<div class="repair-decision-head"><strong>{step_tag}{title}{tip_html}</strong>{right_html}</div>'
        f'{msg}</div>'
    )


def repair_card(lgz, structural=False):
    key, num, prior, after = (("structural-repair", "05", "q1", "q2") if structural else ("first-repair", "04", "q0", "q1"))
    zh, en = (("结构修复", "Structural Repair") if structural else ("局部修补", "Local Repair"))
    rows = lgz.get("step2_scene" if structural else "step1_scene")
    if rows is None:
        return section(key, num, zh, en,
                       '<p class="muted">' + bi(f"未记录可核对的 {prior} → {after} 事件。", f"No verifiable {prior} → {after} event record.") + "</p>",
                       sub_zh=f"{prior} → {after}", sub_en=f"{prior} → {after}")
    path = lgz.get("stage_paths", {}).get("q1", {}) if structural else {"tracks": lgz.get("q0_scene"), "sha256": lgz.get("q0_scene_sha256")}
    out_path = lgz.get("stage_paths", {}).get(after, {}) or {}
    domain = max([1] + [r["length_bp"] for r in rows])
    base = {t["chr"]: t for t in (path.get("tracks") or [])}
    out_base = {t["chr"]: t for t in (out_path.get("tracks") or [])}
    colors = {d["name"]: f"var(--ds-{i%6})" for i, d in enumerate(lgz["inputs"]["assemblies"])}

    total_events = sum(len(r["events"]) for r in rows)
    edited_chrs = sum(1 for r in rows if r["events"])
    right_summary = (
        bi(f"{edited_chrs} 条 chr · 共 {total_events} 处改动", f"{edited_chrs} chr · {total_events} edits")
        if total_events else bi("全部染色体未改动", "All chromosomes unchanged")
    )

    legend = [f'<span class="legend-item"><i class="swatch" style="background:{c}"></i>{esc(ds)}</span>' for ds, c in colors.items()]
    legend.append('<span class="legend-item"><i class="swatch is-orig-gap"></i>Gap</span>')
    if total_events:
        legend.append('<span class="legend-item"><b style="color:var(--gen-patch)">◆</b> ' + bi("点击查看局部证据", "Click locus for local evidence") + '</span>')

    body = [
        REPAIR_STYLE,
        '<div class="story-toolbar"><div class="legend-row" style="margin:0">' + "".join(legend) + '</div></div>',
        '<div class="repair-frame" data-zoom-frame="1">',
        f'<div class="repair-axis"><span>{bi("染色体", "Chromosome")}</span><span class="story-ruler">'
        + "".join(f"<span>{esc(fmt_bp_short(round(domain * i / 4)))}</span>" for i in range(5)) + "</span></div>",
    ]
    templates = []
    for r in rows:
        chrom = r["chr"]
        events = r["events"]
        n = len(events)
        length = r["length_bp"]
        out_len = r.get("output_bp", length)
        if n:
            verb = bi(f"{n} 处修正", f"{n} edits") if structural else bi(f"{n} 处修补", f"{n} repairs")
            state_badge = f'<span class="repair-state is-edited">{verb}</span>'
        else:
            state_badge = f'<span class="repair-state is-idle">{bi("未改动", "Unchanged")}</span>'
        len_note = (
            f"{fmt_bp_short(length)} → {fmt_bp_short(out_len)}"
            if out_len is not None and out_len != length else fmt_bp_short(length)
        )
        rail = [f'<span class="repair-part" style="left:0;width:{100*length/domain:.8g}%;background:var(--border-strong)"></span>']
        t = base.get(chrom)
        in_parts = t["parts"] if (t and t["length_bp"] == length and path.get("sha256") == r["input_sha256"]) else []
        ot = out_base.get(chrom)
        out_parts = ot["parts"] if (ot and ot["length_bp"] == out_len) else []
        if in_parts:
            for p in in_parts:
                is_src = p["kind"] == "source"
                color = colors.get(p.get("dataset"), "var(--ds-0)") if is_src else "var(--gen-unfilled)"
                cls = "repair-part is-ctg" if is_src else "repair-part is-gap"
                rail.append(
                    f'<span class="{cls}" title="{esc(p.get("name", p["kind"]))}" '
                    f'style="left:{100*p["start"]/domain:.8g}%;width:{100*(p["end"]-p["start"])/domain:.8g}%;background:{color}"></span>'
                )
        hits = []
        local = []
        lanes = []
        nlanes = 0
        for e in sorted(events, key=lambda e: e["before"]):
            target = f"{'step2' if structural else 'step1'}-inspect-{len(templates)}"
            a, b = e["before"]
            pos = 50 * (a + b) / domain
            span = _coord(e["before"])
            title = esc(f"{chrom} · {prior} {span}")
            if not e.get("whole_chr"):
                rail.append(f'<span class="repair-part is-site" style="left:{100*a/domain:.8g}%;width:{100*max(1, b-a)/domain:.8g}%"></span>')
                hits.append(f'<button type="button" class="repair-locus" style="left:{pos:.8g}%" data-story-open="{target}" title="{title}" aria-label="{title}">◆</button>')
            src = e["source"]
            ev_detail = e.get("detail")
            badge_html = f'{esc(src["dataset"])}/{esc(src["name"])} ({esc(src["strand"])})' if src else _human_action(e["action"], ev_detail)
            badge_plain = f"{src['dataset']} / {src['name']} ({src['strand']})" if src else ACTION_LABELS.get(e["action"], (e["action"], e["action"]))[0]
            # Keep the marker at its real coordinate. Compact chip width avoids exaggerated vertical stacking.
            chip_w = 28.0 if src else 14.5
            max_left = 100.0 - chip_w
            left = max(0, min(max_left, pos - chip_w * 0.35))
            lane = heappop(lanes)[1] if lanes and lanes[0][0] <= left else nlanes
            nlanes = max(nlanes, lane + 1)
            heappush(lanes, (left + chip_w, lane))
            mini = ""
            if src:
                low = min([src["start"]] + [h["source"][0] for h in e["anchors"]])
                high = max([src["end"]] + [h["source"][1] for h in e["anchors"]])
                width = max(1, high - low)
                offset = (src["start"] - low) if src["strand"] == "+" else (high - src["end"])
                mini = (f'<span class="repair-mini" aria-hidden="true"><i style="left:{100*offset/width:.8g}%;'
                        f'width:{max(8.0, 100*(src["end"]-src["start"])/width):.8g}%"></i></span>')
            local.append(
                f'<button type="button" class="repair-chip" data-story-open="{target}" '
                f'style="left:{left:.8g}%;top:{lane*1.95}rem" title="{title} · {esc(badge_plain)}">'
                f'{mini}<span class="repair-chip-txt">{badge_html}</span></button>'
            )
            if not structural:
                before_bp = e["before"][1] - e["before"][0]
                after_bp = _effective_after_bp(e)
                delta_bp = after_bp - before_bp
                delta_badge = f'<span class="repair-delta-pill">Δ {delta_bp:+,} bp</span>' if delta_bp != 0 else ""
                reason_tip = (
                    _story_tip(_human_reason(e["reason"]))
                    if e.get("reason") and not (not src and e.get("guide") and e["anchors"])
                    else ""
                )
                msg = [
                    '<div class="story-meta-strip">'
                    f'<span><b>{esc(prior)}</b> <code>{span}</code> ({before_bp:,} bp)</span>'
                    f'<span>→</span>'
                    f'<span><b>{esc(after)}</b> <code>{_coord(e["after"])}</code> ({after_bp:,} bp)</span>'
                    f'{delta_badge}{reason_tip}'
                    '</div>',
                ]
                if src:
                    msg.append(
                        f'<div class="repair-subhead"><span>{bi("为什么采纳 · 供体比对证据", "Why accepted · Donor alignment evidence")}</span>'
                        f'<small>{esc(badge_plain)}</small></div>'
                    )
                    if e["anchors"]:
                        msg.append(_zoom(e, top_label=prior, bottom_label=src["name"]))
                    else:
                        l_ctg, r_ctg, l_col, r_col, _, _ = _extract_flanks_and_comp(e["before"], in_parts, ev_detail, colors)
                        msg.append(
                            _donor_bridge_schematic(
                                e["before"], src, top_label=prior, left_ctg=l_ctg, right_ctg=r_ctg, left_color=l_col, right_color=r_col
                            )
                        )
                    msg.append(
                        '<div class="story-meta-strip">'
                        f'<span>{bi("采用供体：", "Admitted donor: ")}<b>{esc(badge_plain)}</b></span>'
                        f'<span>{bi("切取区间：", "Slice: ")}<code>{_coord([src["start"], src["end"]])}</code> ({src["end"]-src["start"]:,} bp)</span>'
                        '</div>'
                    )
                    ev_card = _evidence_scorecard(
                        e["anchors"],
                        decision=e.get("decision"),
                        detail=ev_detail,
                        is_guide=False,
                        top_label=prior,
                        bottom_label=src["name"],
                    )
                    if ev_card:
                        msg.append(ev_card)
                    if len(e["anchors"]) != 2:
                        msg.append('<div class="story-meta-strip"><span>' + bi("已记录供体区间", "Donor slice recorded") + _story_tip(_human_reason(e["reason"])) + '</span></div>')
                else:
                    msg.append(
                        _local_transition_view(
                            e,
                            prior=prior,
                            after=after,
                            in_len=length,
                            out_len=out_len,
                            in_parts=in_parts,
                            out_parts=out_parts,
                            colors=colors,
                        )
                    )
                    g = e.get("guide")
                    if g and e["anchors"]:
                        spans = [a["source"] for a in e["anchors"]]
                        g_lo = min(ab[0] for ab in spans)
                        g_hi = max(ab[1] for ab in spans)
                        guide_geom = _analyze_guide_geometry(e["anchors"])
                        g_strand = _guide_display_strand(e["anchors"], guide_geom)
                        msg.append(
                            f'<div class="repair-subhead"><span>{bi("引导比对", "Guide alignment")}{_story_tip(_human_reason(e["reason"]))}</span>'
                            f'<small>{bi("引导：", "Guide: ")}{esc(g["dataset"])} / {esc(g["name"])} ({esc(g_strand)})</small></div>'
                        )
                        msg.append(
                            _zoom(
                                {"before": e["before"], "anchors": e["anchors"], "source": {"start": g_lo, "end": g_hi, "strand": g_strand}},
                                top_label=prior,
                                bottom_label=g["name"],
                                is_guide=True,
                            )
                        )
                        msg.append(
                            _evidence_scorecard(
                                e["anchors"],
                                decision=e.get("decision"),
                                detail=ev_detail,
                                is_guide=True,
                                guide_geom=guide_geom,
                                top_label=prior,
                                bottom_label=g["name"],
                            )
                        )
                    else:
                        ev_card = _evidence_scorecard([], decision=e.get("decision"), detail=ev_detail, is_guide=False)
                        if ev_card:
                            msg.append(ev_card)
            else:
                before_bp = e["before"][1] - e["before"][0]
                after_bp = _effective_after_bp(e)
                delta_bp = after_bp - before_bp
                delta_badge = f'<span class="repair-delta-pill">Δ {delta_bp:+,} bp</span>' if delta_bp != 0 else ""
                fl_l, fl_r, _, _, _, _ = _extract_flanks_and_comp(e["before"], in_parts, ev_detail, colors)
                flank_chip = (
                    f'<span>{bi("侧翼：", "Flanks: ")}<code>{esc(fl_l or "—")}  ↔  {esc(fl_r or "—")}</code></span>'
                    if (fl_l or fl_r) else ""
                )
                msg = [
                    '<div class="story-meta-strip">'
                    f'<span><b>{esc(prior)}</b> <code>{span}</code> ({before_bp:,} bp)</span>'
                    f'<span>→</span>'
                    f'<span><b>{esc(after)}</b> <code>{_coord(e["after"])}</code> ({after_bp:,} bp)</span>'
                    f'{delta_badge}{flank_chip}'
                    '</div>'
                ]
                hist = e["history"]
                has_local_view = (
                    not e.get("whole_chr")
                    and len(hist) == 1
                    and hist[0]["kind"] in ("gap", "overlap", "remove")
                    and bool(in_parts or out_parts)
                )
                if has_local_view:
                    e_with_detail = {**e, "detail": {**(ev_detail or {}), **hist[0]}}
                    msg.append(
                        _local_transition_view(
                            e_with_detail,
                            prior=prior,
                            after=after,
                            in_len=length,
                            out_len=out_len,
                            in_parts=in_parts,
                            out_parts=out_parts,
                            colors=colors,
                        )
                    )
                msg.extend(
                    structural_detail(
                        d,
                        idx,
                        len(hist),
                        in_parts=in_parts,
                        colors=colors,
                        show_junction_box=not has_local_view,
                        flanks_shown_above=bool(fl_l or fl_r),
                    )
                    for idx, d in enumerate(hist, 1)
                )
            templates.append(f'<template id="{target}" data-title="{title}">{"".join(msg)}</template>')
        for d in r.get("inspections", []):
            target = f"step2-inspect-{len(templates)}"
            text = bi("查看筛选依据", "Filter decision")
            local.append(f'<button type="button" class="repair-chip" data-story-open="{target}" style="left:0;top:{nlanes*1.95}rem"><span class="repair-chip-txt">{text}</span></button>')
            nlanes += 1
            templates.append(f'<template id="{target}" data-title="{esc(chrom)} · Filter">{structural_detail(d)}</template>')
        row_cls = "repair-rows has-events" if local else "repair-rows"
        body.append(
            f'<div class="{row_cls}">'
            f'<div class="repair-chr-col"><div class="repair-chr-head"><b>{esc(chrom)}</b>{state_badge}</div>'
            f'<small class="repair-chr-len">{esc(len_note)}</small></div>'
            f'<div class="repair-track-col"><div class="repair-base" title="{prior} {length:,} bp">{"".join(rail)}</div>'
            + (f'<div class="repair-hits">{"".join(hits)}</div><div class="repair-local" style="height:{nlanes*1.95:.3g}rem">{"".join(local)}</div>' if local else "")
            + "</div></div>"
        )
    body.append(zoom_button(f"{num} {zh} · 放大视图", f"{num} {en} · Enlarged view") + "</div>")
    return section(key, num, zh, en, "".join(body + templates),
                   sub_zh=f"{prior} → {after}", sub_en=f"{prior} → {after}",
                   right=right_summary)
