"""Single shared offline inspector. All biological labels are escaped text."""
from heapq import heappop, heappush
import re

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
        "两侧命中在原路径上隔开，规范化为标准占位缺口（未写入引导序列）",
        "Flank hits are separated on input path; normalized to a placeholder gap (no guide bases inserted)",
    ),
    "complex_conflict": (
        "两侧比对存在多项冲突，按规则重置并保留标准占位缺口",
        "Multiple alignment conflicts; interval reset to a normalized placeholder gap",
    ),
    "direction_conflict": ("两侧命中方向不一致（未据此翻转序列）", "Flank hits disagree in orientation (sequence not reversed)"),
    "reference_contig_conflict": ("两侧命中不同引导记录，无法据此确定单一接缝", "Flanks hit different guide records; junction not uniquely established"),
    "reference_overlap": ("引导轨检出重叠区间", "Homologous overlap detected on guide"),
    "reference_overlap_with_margin": (
        "两侧在引导序列上存在同源重叠，按右侧投影估算切点并留边裁剪",
        "Flanks overlap on guide; right cut projected with safety margin",
    ),
    "crossing_alignment_error_region": (
        "单条比对跨过原缺口中点，按命中范围重置并保留占位缺口",
        "Single alignment spans gap midpoint; hit span reset to a placeholder gap",
    ),
    "unclassified_structural_error": ("局部结构异常边界修正", "Local structural boundary refined"),
    "query_overlap": ("两条命中在原路径上重叠", "Hits overlap on the input path"),
    "simple_translocation": ("局部移位片段边界裁剪", "Local translocation boundary trimmed"),
    "direct_source_overlap_keep_left_trim_right": (
        "两侧源片段末端精确重叠，保留左端拷贝并切除右端重复前缀（无缝接合）",
        "Direct source overlap: left copy retained and duplicate right prefix removed (gapless join)",
    ),
    "reference_dominated_terminal_component": (
        "末端短片段投影落在邻近主干覆盖范围内，移除该端及相邻缺口",
        "Short terminal component falls within backbone reference span; end and adjacent gap removed",
    ),
    "near_complete_backbone_with_ambiguous_terminal_repeat": (
        "主干近完整覆盖，移除末端歧义重复短片段及相邻缺口",
        "Near-complete backbone; ambiguous terminal repeat component and adjacent gap removed",
    ),
    "accepted_by_structural_gap_order": ("按结构缺口顺序校验通过并采纳", "Validated and admitted in structural gap order"),
    "passed_pair_validation": ("双侧配对比对校验通过并采纳", "Paired flank validation passed and admitted"),
    "q0_supported_short_components_retained": ("短片段具备 q0 初始定位证据支持，予以保留", "Short components supported by q0 evidence and retained"),
    "no_component_lt_100000": ("无长度 < 100 kb 的孤立短片段", "No isolated short component < 100 kb"),
    "no_isolated_components": ("无孤立短片段需移除", "No isolated components to remove"),
    "filter_would_remove_entire_chromosome": ("若移除将清空整条染色体，保留原序列", "Filter withheld to avoid removing entire chromosome"),
    "correction_superseded_by_refill": (
        "先裁剪冲突边界保留临时占位缺口，随后由下一步供体再填补闭合",
        "Boundary trimmed to a temporary placeholder gap first, then closed by Step 2 donor refill",
    ),
    "accepted_then_removed_by_step2_filter": ("先完成局部修正，随后被孤立片段筛选移除", "Corrected locally, then removed by component filter"),
    "accepted_then_removed_by_step2": ("先完成局部修正，随后被后续结构修正步骤替代", "Corrected locally, then superseded by subsequent structural step"),
    "fully_replaced_by_step2": ("已被后续结构修正步骤完整替换更新", "Superseded by subsequent structural step"),
    "partially_replaced_by_step2": ("部分区间已被后续结构修正步骤更新", "Partially updated by subsequent structural step"),
}

ACTION_LABELS = {
    "patch": ("供体修补", "Donor patch"),
    "refill": ("供体回填", "Donor refill"),
    "replace": ("边界重置", "Boundary reset"),
    "delete": ("边界裁剪", "Boundary trim"),
    "correct_boundary": ("边界修正", "Boundary trim"),
    "filter_component": ("片段筛选", "Component filter"),
    "fill": ("缺口填补", "Gap fill"),
}

ERROR_TYPE_LABELS = {
    "type1": ("Type 1 · 单锚跨越 / 间隔规范", "Type 1 · Crossing / simple gap"),
    "type2": ("Type 2 · 两侧命中方向冲突", "Type 2 · Orientation conflict"),
    "type3": ("Type 3 · 两侧命中不同引导记录", "Type 3 · Different guide records"),
    "type4": ("Type 4 · 原路径查询区间重叠", "Type 4 · Query overlap"),
    "type5": ("Type 5 · 引导投影重叠分类", "Type 5 · Guide-projected overlap class"),
    "type6": ("Type 6 · 多项比对冲突", "Type 6 · Multiple alignment conflicts"),
}

_REF_OV_RE = re.compile(r"^ref_overlap_(\d+)$")
_Q_OV_RE = re.compile(r"^query_overlap_(\d+)$")


def _human_reason(code, *, include_code=True):
    if not code:
        return bi("按阶段规则记录", "Recorded stage decision")
    tail = f' <code class="muted">({esc(code)})</code>' if include_code else ""
    if code in REASON_LABELS:
        return bi(*REASON_LABELS[code]) + tail
    if code.startswith("corrected_then_refilled_by:"):
        return (
            bi(
                "先裁剪冲突边界保留临时占位缺口，随后由下一步供体再填补闭合",
                "Boundary trimmed first, then closed by Step 2 donor refill",
            )
            + (' <code class="muted">(corrected_then_refilled)</code>' if include_code else "")
        )
    if code.startswith("accepted_then_removed_by_step2:"):
        return (
            bi("先完成局部修正，随后被下一步结构修正合并移除", "Corrected first, then superseded and removed")
            + (' <code class="muted">(superseded_by_step2)</code>' if include_code else "")
        )
    if code.startswith("absorbed_by_structural_event:"):
        return (
            bi("已并入相邻结构修正事件一并处理", "Merged into adjacent structural repair event")
            + (' <code class="muted">(absorbed_by_structural_event)</code>' if include_code else "")
        )
    if code.startswith("removed_") and code.endswith("_isolated_components_lt_100000"):
        mid = code[len("removed_") : -len("_isolated_components_lt_100000")]
        if mid.isdigit():
            return (
                bi(f"移除 {mid} 个长度 < 100 kb 的孤立短片段", f"Removed {mid} isolated short component(s) < 100 kb")
                + tail
            )
    return f'<code>{esc(code)}</code>' if include_code else bi("按阶段规则记录", "Recorded stage decision")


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
    """Compact '?' hover/focus popover for optional technical definitions only (never primary causality)."""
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
.story-plot-frame{margin:.5rem 0;padding:.58rem .75rem;border:1px solid var(--border-subtle);border-radius:var(--radius);background:var(--surface-subtle)}
.story-plot-key{display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:.35rem .85rem;margin-top:.38rem;padding-top:.35rem;border-top:1px solid var(--border-subtle);font-size:.74rem;color:var(--text-muted)}
.story-plot-key-items{display:inline-flex;flex-wrap:wrap;align-items:center;gap:.3rem .8rem}
.story-meta-strip{display:flex;flex-wrap:wrap;gap:.3rem .85rem;align-items:center;font-size:.81rem;color:var(--text-secondary);margin:.25rem 0}
.story-meta-strip code{font-size:.82em}
.story-verdict{margin:0 0 .5rem;padding:.52rem .75rem;border-left:3.5px solid var(--brand);border-radius:0 var(--radius-sm) var(--radius-sm) 0;background:var(--surface-subtle);color:var(--text-primary);font-size:.83rem;display:flex;align-items:flex-start;justify-content:space-between;gap:.55rem .85rem;flex-wrap:wrap}
.story-verdict.is-ok{border-left-color:var(--gen-closed);background:var(--tone-ok-bg)}
.story-verdict.is-warn{border-left-color:var(--gen-patch);background:var(--tone-warn-bg)}
.story-verdict.is-remove{border-left-color:var(--accent);background:var(--tone-info-bg)}
.story-verdict.is-neutral{border-left-color:var(--border-strong);background:var(--surface-subtle)}
.story-tip{position:relative;display:inline-flex;align-items:center;justify-content:center;width:16px;height:16px;border-radius:999px;border:1px solid var(--border-default);background:var(--surface-subtle);color:var(--text-muted);font:700 10px/1 var(--font-sans);cursor:help;vertical-align:middle;margin-left:.32rem;flex-shrink:0;user-select:none}
.story-tip:hover,.story-tip:focus-visible{border-color:var(--brand);color:var(--brand);background:var(--brand-soft);outline:none}
.story-tip-pop{display:none;position:absolute;left:50%;top:calc(100% + 6px);transform:translateX(-50%);z-index:40;width:max-content;max-width:min(340px,78vw);padding:.5rem .68rem;border-radius:var(--radius-sm);border:1px solid var(--border-default);background:var(--surface-panel);color:var(--text-primary);font-size:.75rem;font-weight:400;line-height:1.45;text-align:left;white-space:normal;box-shadow:0 8px 24px rgba(15,23,42,.16)}
.story-tip-pop code{font-size:.9em}
.story-tip:hover .story-tip-pop,.story-tip:focus-visible .story-tip-pop,.story-tip:focus-within .story-tip-pop{display:block}
.story-more{margin:.48rem 0 0;border:1px solid var(--border-subtle);border-radius:var(--radius-sm);background:var(--surface-subtle)}
.story-more>summary{list-style:none;cursor:pointer;display:flex;align-items:center;justify-content:flex-start;gap:.45rem;padding:.38rem .66rem;font-size:.77rem;font-weight:600;color:var(--text-secondary);user-select:none}
.story-more>summary::-webkit-details-marker{display:none}
.story-more>summary::before{content:"▸";display:inline-block;font-size:.75em;color:var(--text-muted);transition:transform .12s;flex-shrink:0}
.story-more[open]>summary::before{transform:rotate(90deg)}
.story-more>summary:hover{color:var(--text-primary)}
.story-more-sum{margin-left:auto;display:inline-flex;align-items:center;gap:.45rem;flex-wrap:wrap;font-weight:500;color:var(--text-muted);font-variant-numeric:tabular-nums}
.story-more-body{padding:.52rem .68rem .62rem;border-top:1px solid var(--border-subtle);background:var(--surface-panel);border-radius:0 0 var(--radius-sm) var(--radius-sm)}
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
.repair-summary-body{flex:1 1 320px;min-width:0;display:flex;flex-direction:column;gap:.24rem}
.repair-summary-main{font-size:.86rem;font-weight:600;color:var(--text-primary);line-height:1.45}
.repair-summary-sub{font-size:.77rem;color:var(--text-secondary);line-height:1.45}
.repair-status-pill{flex-shrink:0;display:inline-flex;align-items:center;padding:.14rem .56rem;border-radius:999px;font-size:.73rem;font-weight:700;line-height:1.35;white-space:nowrap;border:1px solid var(--border-default);background:var(--surface-panel);color:var(--text-secondary)}
.repair-status-pill.is-ok{border-color:var(--tone-ok-line);background:var(--tone-ok-bg);color:var(--tone-ok-ink)}
.repair-status-pill.is-warn{border-color:var(--tone-warn-line);background:var(--tone-warn-bg);color:var(--tone-warn-ink)}
.repair-status-pill.is-remove{border-color:var(--tone-info-line);background:var(--tone-info-bg);color:var(--tone-info-ink)}
.repair-status-pill.is-neutral{border-color:var(--border-default);background:var(--surface-subtle);color:var(--text-secondary)}
.repair-facts-strip{display:flex;flex-wrap:wrap;align-items:center;gap:.28rem .85rem;margin:0 0 .5rem;padding:.38rem .68rem;border:1px solid var(--border-subtle);border-radius:var(--radius-sm);background:var(--surface-subtle);font-size:.78rem;color:var(--text-secondary);font-variant-numeric:tabular-nums}
.repair-fact{display:inline-flex;align-items:baseline;gap:.28rem;min-width:0;max-width:100%}
.repair-fact small{color:var(--text-muted);font-size:.73rem;font-weight:500;flex-shrink:0}
.repair-fact b{color:var(--text-primary);font-weight:600;overflow-wrap:anywhere}
.repair-fact code{font-size:.9em}
.repair-step-chain{display:flex;flex-wrap:wrap;align-items:center;gap:.32rem .45rem;margin:0 0 .5rem;padding:.34rem .62rem;border:1px solid var(--border-subtle);border-radius:var(--radius-sm);background:var(--surface-panel);font-size:.76rem;color:var(--text-secondary)}
.repair-step-pill{display:inline-flex;align-items:center;gap:.28rem;padding:.1rem .48rem;border-radius:999px;border:1px solid var(--border-default);background:var(--surface-subtle);color:var(--text-primary);font-weight:600}
.repair-step-pill.is-final{border-color:var(--tone-ok-line);background:var(--tone-ok-bg);color:var(--tone-ok-ink)}
.repair-step-arrow{color:var(--text-muted);font-weight:700}
.repair-zoom-div{display:flex;align-items:center;justify-content:space-between;gap:.5rem;flex-wrap:wrap;margin:.42rem 0 .28rem;padding-top:.38rem;border-top:1px dashed var(--border-default);font-size:.75rem;font-weight:600;color:var(--text-secondary)}
.repair-zoom-div small{font-weight:500;color:var(--text-muted)}
.repair-decision{padding:.62rem .78rem;margin:.5rem 0;border:1px solid var(--border-subtle);border-radius:var(--radius-sm);background:var(--surface-panel)}
.repair-decision-head{display:flex;align-items:baseline;justify-content:space-between;gap:.5rem;flex-wrap:wrap;margin-bottom:.38rem}
.repair-step-badge{display:inline-block;padding:.05rem .36rem;border-radius:3px;background:var(--brand-soft);color:var(--brand);font:600 .72rem/1.3 var(--font-mono);margin-right:.35rem}
.repair-filter-row{margin:.35rem 0;font-size:.8rem}
.repair-filter-row .repair-base{margin-top:.18rem;height:10px;background:var(--surface-muted)}
.repair-filter-row .repair-part{height:10px}
.repair-delta-pill{display:inline-flex;align-items:center;padding:1px 7px;border-radius:999px;font:600 .73rem/1.35 var(--font-mono);background:var(--tone-info-bg);color:var(--tone-info-ink);border:1px solid var(--tone-info-line)}
.repair-audit-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(220px,1fr));gap:.42rem .75rem;margin:0 0 .5rem;padding:.45rem .62rem;border:1px solid var(--border-subtle);border-radius:var(--radius-sm);background:var(--surface-subtle);font-size:.76rem;font-variant-numeric:tabular-nums}
.repair-audit-item{display:flex;flex-direction:column;gap:.08rem;min-width:0}
.repair-audit-item small{font-size:.71rem;color:var(--text-muted);font-weight:500}
.repair-audit-item span{color:var(--text-primary);font-weight:500;overflow-wrap:anywhere}
.repair-audit-item code{font-size:.88em}
.repair-ev-card{margin:.45rem 0;padding:.55rem .7rem;border:1px solid var(--border-subtle);border-radius:var(--radius-sm);background:var(--surface-subtle)}
.repair-ev-chips{display:flex;flex-wrap:wrap;gap:.35rem .5rem;align-items:center}
.repair-ev-chip{display:inline-flex;align-items:center;gap:.28rem;padding:.14rem .5rem;border-radius:999px;border:1px solid var(--border-default);background:var(--surface-panel);color:var(--text-secondary);font-size:.74rem;line-height:1.35;font-variant-numeric:tabular-nums}
.repair-ev-chip.is-ok{border-color:var(--tone-ok-line);background:var(--tone-ok-bg);color:var(--tone-ok-ink);font-weight:600}
.repair-ev-chip.is-warn{border-color:var(--tone-warn-line);background:var(--tone-warn-bg);color:var(--tone-warn-ink);font-weight:600}
.repair-ev-chip.is-info{border-color:var(--tone-info-line);background:var(--tone-info-bg);color:var(--tone-info-ink);font-weight:600}
.repair-ev-table-wrap{overflow-x:auto;margin-top:.45rem}
.repair-ev-table{width:100%;border-collapse:collapse;font-size:.75rem;font-variant-numeric:tabular-nums}
.repair-ev-table th,.repair-ev-table td{padding:.28rem .48rem;border-bottom:1px solid var(--border-subtle);text-align:left;white-space:nowrap}
.repair-ev-table th{color:var(--text-muted);font-weight:600;background:var(--surface-panel)}
.repair-ev-table tr:last-child td{border-bottom:0}
.repair-ev-table code{font-size:.75rem}
.repair-ev-note{margin:.42rem 0 0;font-size:.75rem;color:var(--text-muted);line-height:1.45}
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
    m_ref = _REF_OV_RE.match(feat)
    if m_ref:
        n = int(m_ref.group(1))
        return bi(f"引导轨重叠 {n:,} bp", f"Guide overlap {n:,} bp")
    m_q = _Q_OV_RE.match(feat)
    if m_q:
        n = int(m_q.group(1))
        return bi(f"原路径查询重叠 {n:,} bp", f"Query overlap {n:,} bp")
    mapping = {
        "small_gap": ("小型缺口", "Small gap"),
        "medium_gap": ("中型缺口", "Medium gap"),
        "large_gap": ("大型缺口", "Large gap"),
        "direction_conflict": ("方向冲突", "Orientation conflict"),
        "orientation_conflict": ("方向冲突", "Orientation conflict"),
        "crossing_alignment": ("单条跨越比对", "Single crossing alignment"),
    }
    if feat in mapping:
        return bi(*mapping[feat])
    return f"<code>{esc(feat)}</code>"


def _fmt_basis(basis):
    if basis == "mummer_len2":
        return bi("MUMmer 比对块", "MUMmer block")
    if basis == "paf_block":
        return bi("PAF 比对块", "PAF block")
    if basis == "query_span":
        return bi("Query 跨度", "Query span")
    return ""


def _anchor_tip(h, top_label, bottom_label):
    side_tag = {"L": "Left · ", "R": "Right · ", "single": "Crossing · "}.get(h.get("side"), "")
    qa_bp, qb_bp = h["q"]
    sa_bp, sb_bp = h["source"]
    q_label = f'{side_tag}{top_label} {qa_bp+1:,}–{qb_bp:,} ({qb_bp-qa_bp:,} bp)'
    donor_label = f'{bottom_label} {sa_bp+1:,}–{sb_bp:,} ({sb_bp-sa_bp:,} bp, {h["strand"]})'
    shared = h.get("source_span_scope") == "whole_alignment"
    parts = (
        [q_label, f"shared whole-hit span: {donor_label}; per-piece donor endpoints unknown"]
        if shared
        else [f"{q_label} ↔ {donor_label}"]
    )
    if "identity" in h:
        parts.append(("whole-hit id " if shared else "id ") + f'{h["identity"]:.2%}')
    if "aligned_length" in h:
        btxt = {"mummer_len2": "MUMmer block", "paf_block": "PAF block", "query_span": "q-span"}.get(h.get("aligned_length_basis"), "bp")
        parts.append(f'{h["aligned_length"]:,} bp ({btxt})')
    if "mapq" in h:
        parts.append("MAPQ 255 (N/A)" if h["mapq"] == 255 else f'MAPQ {h["mapq"]}')
    return " · ".join(parts)


def _guide_display_strand(anchors, guide_geom=None):
    """Display a guide contig in reverse orientation when all anchors agree on '-', preventing artificial X-crossings."""
    if guide_geom and guide_geom.get("ori_conflict"):
        return "+"
    strands = {h.get("strand") for h in anchors if h.get("strand") in ("+", "-")}
    return "-" if strands == {"-"} else "+"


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


def _int_opt(d, *keys):
    if not isinstance(d, dict):
        return None
    for k in keys:
        v = d.get(k)
        if type(v) is int and v >= 0:
            return v
    return None


def _extract_trim_and_flanks(span, in_parts, detail=None, colors=None):
    """Derive flanking contigs, shared dataset, original gap span, and verified L/R trim decomposition."""
    a, b = span
    before_bp = max(0, b - a)
    detail = detail or {}
    colors = colors or {}
    in_parts = in_parts or ()

    comp_zh, comp_en = [], []
    gap_hits = []
    src_hits = []
    left_ds = left_name = right_ds = right_name = None

    for p in in_parts:
        ov0, ov1 = max(a, p["start"]), min(b, p["end"])
        if ov0 < ov1:
            nbp = ov1 - ov0
            if p.get("kind") == "source":
                pl = esc(_part_label(p))
                comp_zh.append(f"{pl} 裁剪 {nbp:,} bp")
                comp_en.append(f"{pl} trimmed {nbp:,} bp")
                src_hits.append((ov0, ov1, p))
            else:
                comp_zh.append(f"原 Gap {nbp:,} bp")
                comp_en.append(f"Original Gap {nbp:,} bp")
                gap_hits.append((ov0, ov1, p))
        if p.get("kind") == "source":
            if p["start"] < a and p["end"] >= max(0, a - 5000):
                left_ds = p.get("dataset") or ""
                left_name = p.get("name") or ""
            if p["end"] > b and p["start"] <= b + 5000 and not right_name:
                right_ds = p.get("dataset") or ""
                right_name = p.get("name") or ""

    if not left_name and isinstance(detail.get("left_source"), dict):
        s = detail["left_source"]
        left_ds = s.get("dataset") or ""
        left_name = s.get("name") or s.get("contig") or ""
    if not right_name and isinstance(detail.get("right_source"), dict):
        s = detail["right_source"]
        right_ds = s.get("dataset") or ""
        right_name = s.get("name") or s.get("contig") or ""
    if not left_name and not right_name and isinstance(detail.get("sides"), list) and len(detail["sides"]) == 2:
        left_name, right_name = detail["sides"][0] or "", detail["sides"][1] or ""

    left_full = f"{left_ds}/{left_name}" if (left_ds and left_name) else (left_name or left_ds or None)
    right_full = f"{right_ds}/{right_name}" if (right_ds and right_name) else (right_name or right_ds or None)
    shared_ds = left_ds if (left_ds and left_ds == right_ds) else None
    l_col = colors.get(left_ds, "var(--ds-0)") if left_ds else "var(--ds-0)"
    r_col = colors.get(right_ds, "var(--ds-3)") if right_ds else "var(--ds-3)"

    # Optional explicit backend fields first
    orig_gap_span = None
    orig_gap_bp = None
    tg = detail.get("target_gap")
    if isinstance(tg, (list, tuple)) and len(tg) == 2 and all(type(x) is int for x in tg):
        gs, ge = tg
        if a <= gs <= ge <= b and gs < ge:
            orig_gap_span = (gs, ge)
            orig_gap_bp = ge - gs

    lt = _int_opt(detail, "trim_left_bp", "left_trim")
    rt = _int_opt(detail, "trim_right_bp", "right_trim")
    trim_verified = False

    if orig_gap_span is not None:
        gs, ge = orig_gap_span
        if lt is None:
            lt = gs - a
        if rt is None:
            rt = b - ge
        if lt + orig_gap_bp + rt == before_bp:
            trim_verified = True
    elif lt is not None and rt is not None and lt + rt <= before_bp:
        rem = before_bp - lt - rt
        if rem > 0:
            orig_gap_span = (a + lt, b - rt)
            orig_gap_bp = rem
        else:
            orig_gap_bp = 0
        trim_verified = True

    # Fallback: exact unique decomposition from bound in_parts
    if not trim_verified and len(gap_hits) == 1:
        gs, ge, _ = gap_hits[0]
        cov_bp = (ge - gs) + sum(o1 - o0 for o0, o1, _ in src_hits)
        if cov_bp == before_bp:
            lt_parts = sum(max(0, min(o1, gs) - o0) for o0, o1, _ in src_hits)
            rt_parts = sum(max(0, o1 - max(o0, ge)) for o0, o1, _ in src_hits)
            if lt_parts + (ge - gs) + rt_parts == before_bp:
                orig_gap_span = (gs, ge)
                orig_gap_bp = ge - gs
                lt = lt_parts
                rt = rt_parts
                trim_verified = True

    return {
        "left_ds": left_ds or "",
        "left_name": left_name or "",
        "right_ds": right_ds or "",
        "right_name": right_name or "",
        "left_full": left_full,
        "right_full": right_full,
        "shared_ds": shared_ds,
        "l_col": l_col,
        "r_col": r_col,
        "orig_gap_span": orig_gap_span,
        "orig_gap_bp": orig_gap_bp,
        "trim_left_bp": lt if trim_verified else lt,
        "trim_right_bp": rt if trim_verified else rt,
        "trim_verified": trim_verified,
        "comp_zh": comp_zh,
        "comp_en": comp_en,
    }


def _guide_same_record_relation(guide, flanks, detail=None):
    """Only report same-record provenance when FULL (dataset, contig) keys match with non-empty datasets."""
    if not isinstance(guide, dict):
        return None
    g_ds = (guide.get("dataset") or "").strip()
    g_nm = (guide.get("name") or "").strip()
    if not g_nm:
        return None
    l_ds, l_nm = flanks["left_ds"], flanks["left_name"]
    r_ds, r_nm = flanks["right_ds"], flanks["right_name"]
    same_l = bool(g_ds and l_ds and (g_ds, g_nm) == (l_ds, l_nm))
    same_r = bool(g_ds and r_ds and (g_ds, g_nm) == (r_ds, r_nm))
    if same_l and same_r:
        return "both"
    if same_l:
        return "left"
    if same_r:
        return "right"
    if isinstance(detail, dict) and detail.get("guide_self_context_only") is True:
        return "self_only"
    # Name matches flank but dataset missing on either side -> do NOT claim same-record!
    if (g_nm == l_nm and (not g_ds or not l_ds)) or (g_nm == r_nm and (not g_ds or not r_ds)):
        return "unverified"
    return None


def _overlap_bp_from_evidence(guide_geom, decision=None, detail=None):
    if guide_geom and guide_geom.get("overlap"):
        return guide_geom["overlap_bp"]
    for src in (decision or {}, detail or {}):
        for f in src.get("error_features") or ():
            if isinstance(f, str):
                m = _REF_OV_RE.match(f)
                if m:
                    return int(m.group(1))
    return None


def _build_verdict_and_facts(
    *,
    kind_hint,
    action,
    reason,
    before_span,
    after_bp,
    source=None,
    guide=None,
    anchors=(),
    guide_geom=None,
    decision=None,
    detail=None,
    flanks=None,
    round_num=None,
    working_before=None,
    working_gap=None,
    status="accepted",
):
    """Build Layer 1 plain-language bilingual verdict banner + compact key facts strip."""
    decision = decision or {}
    detail = detail or {}
    flanks = flanks or _extract_trim_and_flanks(before_span, (), detail)
    a, b = before_span
    before_bp = max(0, b - a)
    delta_bp = after_bp - before_bp
    et = detail.get("error_type") or ""
    es = detail.get("error_subtype") or ""
    direct_ov = detail.get("direct_overlap_bp") or (detail.get("bp") if kind_hint == "overlap" else None)
    is_dom = (
        reason in ("reference_dominated_terminal_component", "near_complete_backbone_with_ambiguous_terminal_repeat")
        or detail.get("dominated_side") in ("left", "right")
        or (kind_hint == "remove" and detail.get("side") in ("left", "right"))
    )
    is_crossing = (
        es == "crossing_alignment"
        or reason == "crossing_alignment_error_region"
        or (len(anchors) == 1 and anchors[0].get("side") == "single")
    )
    is_type5 = (
        not direct_ov
        and not source
        and (
            et == "type5"
            or reason == "reference_overlap_with_margin"
            or bool(guide_geom and guide_geom.get("overlap"))
        )
    )
    same_rel = _guide_same_record_relation(guide, flanks, detail) if guide else None
    same_zh, same_en = "", ""
    if same_rel == "left":
        same_zh, same_en = "引导与左侧为同一来源记录。", "Guide is the same source record as the left flank."
    elif same_rel == "right":
        same_zh, same_en = "引导与右侧为同一来源记录。", "Guide is the same source record as the right flank."
    elif same_rel == "both":
        same_zh, same_en = "引导与两侧为同一来源记录。", "Guide is the same source record as both flanks."
    elif same_rel == "self_only":
        same_zh, same_en = "引导与原路径局部来源上下文一致。", "Guide shares local source context with the input path."
    elif same_rel == "unverified":
        same_zh, same_en = "引导与侧翼同名但缺少数据集字段，来源关系未核实。", "Guide shares contig name with a flank, but dataset is absent so record identity is unverified."

    lt = flanks["trim_left_bp"] if flanks["trim_verified"] else None
    rt = flanks["trim_right_bp"] if flanks["trim_verified"] else None
    orig_gap_bp = flanks["orig_gap_bp"] if flanks["trim_verified"] else None

    status_zh, status_en, tone = "仍有缺口", "Gap remains", "is-warn"
    main_zh = main_en = sub_zh = sub_en = ""

    if kind_hint == "filter":
        applied = bool(detail.get("applied"))
        removed = detail.get("removed") or []
        protected = detail.get("protected") or []
        policy = detail.get("filter_policy")
        thr = _int_opt(detail, "filter_threshold_bp")
        conn = _int_opt(detail, "filter_connector_bp")
        if not policy:
            if "micro" in reason or "between_gap" in reason or (applied and removed and all((ab[1] - ab[0]) < 1000 for ab in removed) and not protected and "100000" not in reason):
                policy = "micro_fragment"
            else:
                policy = "short_component"
        if thr is None:
            thr = 1000 if policy == "micro_fragment" else 100000
        if not applied:
            if reason == "filter_would_remove_entire_chromosome":
                status_zh, status_en, tone = "未采纳", "Withheld", "is-warn"
                main_zh = "移除将清空整条染色体，因此未实施筛选，原样保留序列。"
                main_en = "Removal would empty the chromosome, so filtering was withheld and the sequence was retained."
            elif protected or reason in ("q0_component_protected", "q0_supported_short_components_retained"):
                status_zh, status_en, tone = "原样保留", "Retained", "is-neutral"
                main_zh = "短片段包含原路径（q0）支持保护区段，予以保留。"
                main_en = "The short component is supported by the original q0 path and was retained."
            else:
                status_zh, status_en, tone = "原样保留", "Retained", "is-neutral"
                main_zh = "本步未移除任何片段，原样保留当前序列。"
                main_en = "No component was removed; the sequence was retained unchanged."
            if removed:
                sub_zh = f"拟移除区段共 {len(removed)} 个（未实施，不计入净长度减少）。"
                sub_en = f"{len(removed)} candidate interval(s) were withheld (not removed; zero net length reduction)."
        elif policy == "micro_fragment":
            status_zh, status_en, tone = "已移除片段", "Removed", "is-remove"
            g_bp = conn if conn else 100
            main_zh = f"两个缺口之间有 {len(removed)} 个未受保护的短微片段（<{fmt_bp_short(thr)}）；本步已移除并将相邻缺口合并为 {g_bp:,} bp N。"
            main_en = f"{len(removed)} unprotected micro-segment(s) (<{fmt_bp_short(thr)}) lay between gaps; removed and adjacent gaps merged into {g_bp:,} bp N."
        else:
            status_zh, status_en, tone = "已移除片段", "Removed", "is-remove"
            main_zh = f"{len(removed)} 个短片段低于 {fmt_bp_short(thr)} 且不在原路径保护范围，本步已移除。"
            main_en = f"This step removed {len(removed)} unprotected component(s) shorter than {fmt_bp_short(thr)}."
            if protected:
                sub_zh = f"另有 {len(protected)} 个片段受 q0 初始路径保护而保留。"
                sub_en = f"{len(protected)} additional component(s) were retained under q0 path protection."
    elif source:
        status_zh, status_en, tone = "已写入供体", "Donor inserted", "is-ok"
        s_bp = max(0, source["end"] - source["start"])
        s_lbl = f'{source["dataset"]}/{source["name"]}' if source.get("dataset") else source["name"]
        if kind_hint == "refill":
            w_edit_bp = (working_before[1] - working_before[0]) if working_before else before_bp
            if anchors:
                if round_num:
                    main_zh = f"修正后仍有缺口。第 {round_num} 轮用两侧比对定位，回填 {s_bp:,} bp 供体序列（{s_lbl}）。"
                    main_en = f"A gap remained after correction. Flank alignments guided a {s_bp:,} bp donor refill in round {round_num} ({s_lbl})."
                else:
                    main_zh = f"修正后仍有缺口。用两侧比对定位，回填 {s_bp:,} bp 供体序列（{s_lbl}）。"
                    main_en = f"A gap remained after correction. Flank alignments guided a {s_bp:,} bp donor refill ({s_lbl})."
            else:
                r_zh = f"第 {round_num} 轮" if round_num else "本步"
                r_en = f"Round {round_num} " if round_num else ""
                main_zh = f"修正后仍有缺口。{r_zh}回填 {s_bp:,} bp 供体序列（{s_lbl}）；当前快照未保存逐条比对坐标。"
                main_en = f"A gap remained after correction. {r_en}Inserted a {s_bp:,} bp donor refill ({s_lbl}); per-hit alignments are unavailable."
            sub_zh = f"工作区替换 {w_edit_bp:,} bp → {s_bp:,} bp（Δ {s_bp - w_edit_bp:+,} bp · 中间序列坐标）。"
            sub_en = f"Working-axis replacement {w_edit_bp:,} bp → {s_bp:,} bp (Δ {s_bp - w_edit_bp:+,} bp · intermediate coordinates)."
            if working_gap and working_before and working_gap != working_before:
                sub_zh += f" 原工作缺口 {working_gap[1]-working_gap[0]:,} bp。"
                sub_en += f" Working gap {working_gap[1]-working_gap[0]:,} bp."
        else:
            if anchors:
                main_zh = f"缺口两侧都能定位到同一供体；本步写入其 {s_bp:,} bp 片段（{s_lbl}）。"
                main_en = f"Both flanks map to one donor; this step inserted a {s_bp:,} bp donor segment ({s_lbl})."
            else:
                main_zh = f"本步写入 {s_bp:,} bp 供体片段（{s_lbl}）；当前快照未保存逐条比对坐标。"
                main_en = f"Inserted a {s_bp:,} bp donor segment ({s_lbl}); per-hit alignments are unavailable."
            if before_bp != s_bp:
                sub_zh = f"原路径 {before_bp:,} bp 区间替换为 {s_bp:,} bp 供体序列（净变化 Δ {s_bp - before_bp:+,} bp）。"
                sub_en = f"Replaced {before_bp:,} bp on input path with {s_bp:,} bp donor sequence (net Δ {s_bp - before_bp:+,} bp)."
            if any(h.get("source_span_scope") == "whole_alignment" for h in anchors):
                w_zh = "拆分锚点共享整条比对跨度，未推断单片段供体断点。"
                w_en = "Split anchors share the whole-hit span; per-piece donor breakpoints are unknown."
                sub_zh = f"{sub_zh} {w_zh}".strip()
                sub_en = f"{sub_en} {w_en}".strip()
    elif direct_ov or reason == "direct_source_overlap_keep_left_trim_right":
        status_zh, status_en, tone = "无缝接合", "Gapless join", "is-ok"
        if direct_ov:
            main_zh = f"两侧源片段末端精确重叠 {direct_ov:,} bp；保留左侧，去掉原缺口和右侧重复前缀，无缝接合（不插入序列）。"
            main_en = f"The source ends match exactly over {direct_ov:,} bp. The left copy was kept; the gap and duplicate right prefix were removed with no bases inserted."
        else:
            main_zh = "两侧源片段末端精确重叠；保留左侧，去掉原缺口和右侧重复前缀，无缝接合（不插入序列）。"
            main_en = "The source ends match exactly. The left copy was kept; the gap and duplicate right prefix were removed with no bases inserted."
        if guide:
            sub_zh = f"引导序列（{guide['dataset']}/{guide['name']}）仅用于辅助定位，未写入引导碱基。{same_zh}".strip()
            sub_en = f"Guide ({guide['dataset']}/{guide['name']}) supported localization only; no guide bases were inserted. {same_en}".strip()
    elif is_dom:
        status_zh, status_en, tone = "已移除片段", "Removed", "is-remove"
        side = detail.get("dominated_side") or detail.get("side")
        side_zh = {"left": "左", "right": "右"}.get(side, "末")
        side_en = {"left": "left ", "right": "right "}.get(side, "")
        main_zh = f"{side_zh}端短片段另有其他命中，且其参考投影落在邻近主干覆盖范围内（含容差）；移除该端及相邻缺口，未新增序列。"
        main_en = f"The short {side_en}end also maps elsewhere and falls within the backbone's reference span (allowing for tolerance); the end and adjacent gap were removed."
        if guide:
            sub_zh = f"引导仅用于定位参考覆盖范围，未写入序列。{same_zh}".strip()
            sub_en = f"Guide locates reference coverage only; no guide bases inserted. {same_en}".strip()
    elif is_type5:
        ov_bp = _overlap_bp_from_evidence(guide_geom, decision, detail)
        status_zh, status_en, tone = ("仍有缺口", "Gap remains", "is-warn") if after_bp > 0 else ("已移除片段", "Removed", "is-remove")
        ov_zh = f"左右两段在引导序列上重叠 {ov_bp:,} bp；" if ov_bp else "左右两段在引导序列上存在同源重叠；"
        ov_en = f"The two flanks overlap by {ov_bp:,} bp on the guide; " if ov_bp else "The two flanks overlap on the guide; "
        gap_tail_zh = f"，仍留 {after_bp:,} bp N。" if after_bp > 0 else "。"
        gap_tail_en = f", leaving {after_bp:,} bp N." if after_bp > 0 else "."
        if lt is not None and rt is not None:
            if lt == 0 and rt > 0:
                main_zh = f"{ov_zh}按右侧投影估算切点并留边，裁去右侧 {rt:,} bp{gap_tail_zh}"
                main_en = f"{ov_en}the projected cut plus a margin trimmed {rt:,} bp from the right{gap_tail_en}"
            elif lt > 0 and rt > 0:
                main_zh = f"{ov_zh}本步裁去左侧 {lt:,} bp、右侧 {rt:,} bp{gap_tail_zh}"
                main_en = f"{ov_en}this step trimmed {lt:,} bp on the left and {rt:,} bp on the right{gap_tail_en}"
            elif lt > 0 and rt == 0:
                main_zh = f"{ov_zh}本步裁去左侧 {lt:,} bp{gap_tail_zh}"
                main_en = f"{ov_en}this step trimmed {lt:,} bp from the left{gap_tail_en}"
            else:
                main_zh = f"{ov_zh}原区间 {before_bp:,} bp 重置为 {after_bp:,} bp N。"
                main_en = f"{ov_en}the {before_bp:,} bp input span was reset to {after_bp:,} bp N."
        else:
            net_trim = max(0, before_bp - after_bp)
            main_zh = f"{ov_zh}按右侧投影估算切点并留边，将原 {before_bp:,} bp 区间裁去净 {net_trim:,} bp{gap_tail_zh}"
            main_en = f"{ov_en}the projected cut plus a margin trimmed a net {net_trim:,} bp from the {before_bp:,} bp input span{gap_tail_en}"
        sub_zh = f"前数为引导轨重叠，后数为原路径裁剪量（非两段原序列精确无缝去重）；引导仅用于定位，未写入序列。{same_zh}".strip()
        sub_en = f"Overlap is on the guide while trim is on the input path (not an exact gapless source deduplication); guide locates cuts only and is not inserted. {same_en}".strip()
    elif is_crossing:
        status_zh, status_en, tone = ("仍有缺口", "Gap remains", "is-warn") if after_bp > 0 else ("已移除片段", "Removed", "is-remove")
        g_tag_zh = f"（{guide['name']}）" if guide and guide.get("name") else ""
        g_tag_en = f" ({guide['name']})" if guide and guide.get("name") else ""
        if lt is not None and rt is not None and (lt > 0 or rt > 0):
            gap_mid_zh = f" + 原 {orig_gap_bp:,} N" if orig_gap_bp else ""
            gap_mid_en = f" + {orig_gap_bp:,} N gap" if orig_gap_bp else ""
            main_zh = (
                f"本步未直接填补该缺口，而是做接缝清理：引导序列{g_tag_zh}一条比对连续跨过原缺口中点，"
                f"规则将整段跨越区（左 {lt:,} bp{gap_mid_zh} + 右 {rt:,} bp）裁齐回退为 {after_bp:,} bp N，留待后续步骤再闭合。"
            )
            main_en = (
                f"No donor was inserted in this step (junction cleanup): one guide alignment{g_tag_en} spans the gap midpoint, "
                f"so the rule trimmed the spanned interval (L {lt:,} bp{gap_mid_en} + R {rt:,} bp) back to {after_bp:,} bp N for later closing."
            )
        else:
            main_zh = (
                f"本步未直接填补该缺口，而是做接缝清理：引导序列{g_tag_zh}一条比对连续跨过原缺口中点，"
                f"规则将原 {before_bp:,} bp 跨越区裁齐回退为 {after_bp:,} bp N（净减少 {max(0, before_bp - after_bp):,} bp），留待后续步骤再闭合。"
            )
            main_en = (
                f"No donor was inserted in this step (junction cleanup): one guide alignment{g_tag_en} spans the gap midpoint, "
                f"so the rule reset the {before_bp:,} bp span to {after_bp:,} bp N (net -{max(0, before_bp - after_bp):,} bp) for later closing."
            )
        ident = next((h["identity"] for h in anchors if "identity" in h), None)
        if ident is not None:
            sub_zh = f"引导序列仅用于定位切点（未写入）；{ident:.2%} 为整条比对相似率，仅反映规则触发条件，不能据此认定被裁碱基全部有误。{same_zh}".strip()
            sub_en = f"Guide locates cuts only (not inserted); {ident:.2%} is the whole-hit identity and does not prove that every trimmed base was wrong. {same_en}".strip()
        else:
            sub_zh = f"引导序列仅用于定位切点（未写入）；按命中范围回退裁齐不能据此认定被裁碱基全部有误。{same_zh}".strip()
            sub_en = f"Guide locates cuts only (not inserted); resetting the hit span does not prove that every trimmed base was wrong. {same_en}".strip()
    elif et == "type2" or reason == "direction_conflict":
        if status == "rejected":
            status_zh, status_en, tone = "未采纳", "Withheld", "is-neutral"
            main_zh = "两侧命中方向不一致，未按这对命中修改；没有据此翻转序列。"
            main_en = "The flank hits disagree in orientation. This pair was not used to edit or reverse the sequence."
        else:
            status_zh, status_en, tone = ("仍有缺口", "Gap remains", "is-warn") if after_bp > 0 else ("已移除片段", "Removed", "is-remove")
            main_zh = f"记录为两侧命中方向冲突；本步实际将原 {before_bp:,} bp 区间重置为 {after_bp:,} bp N（未翻转序列，未写入引导）。"
            main_en = f"Recorded conflict: flank hits disagree in orientation; recorded edit reset {before_bp:,} bp to {after_bp:,} bp N (sequence not reversed; no guide bases inserted)."
        if same_zh:
            sub_zh, sub_en = same_zh, same_en
    elif et == "type3" or reason == "reference_contig_conflict":
        if status == "rejected":
            status_zh, status_en, tone = "未采纳", "Withheld", "is-neutral"
            main_zh = "两侧命中不同引导记录，不能据此确定同一条接缝。"
            main_en = "The flanks hit different guide records; they do not establish a single junction."
        else:
            status_zh, status_en, tone = ("仍有缺口", "Gap remains", "is-warn") if after_bp > 0 else ("已移除片段", "Removed", "is-remove")
            main_zh = f"记录为两侧命中不同引导记录；本步实际将原 {before_bp:,} bp 区间重置为 {after_bp:,} bp N（未写入引导）。"
            main_en = f"Recorded conflict: flanks hit different guide records; recorded edit reset {before_bp:,} bp to {after_bp:,} bp N (no guide bases inserted)."
    elif et == "type4" or reason == "query_overlap":
        status_zh, status_en, tone = ("仍有缺口", "Gap remains", "is-warn") if after_bp > 0 else ("已移除片段", "Removed", "is-remove")
        main_zh = f"两条命中在原路径上重叠，不能由此认定原序列有两份；本步实际将原 {before_bp:,} bp 区间重置为 {after_bp:,} bp N（未写入引导）。"
        main_en = f"The hits overlap on the input path (this alone does not establish a duplication); recorded edit reset {before_bp:,} bp to {after_bp:,} bp N (no guide bases inserted)."
    elif et == "type6" or reason == "complex_conflict":
        status_zh, status_en, tone = ("仍有缺口", "Gap remains", "is-warn") if after_bp > 0 else ("已移除片段", "Removed", "is-remove")
        main_zh = f"两侧比对存在多项冲突，无法仅凭这对命中确定接缝；本步实际将原 {before_bp:,} bp 区间重置为 {after_bp:,} bp N（未写入引导）。"
        main_en = f"Multiple alignment conflicts leave the junction uncertain; recorded edit reset {before_bp:,} bp to {after_bp:,} bp N (no guide bases inserted)."
    elif reason == "simple_gap" or es == "simple_gap" or et == "type1":
        status_zh, status_en, tone = ("仍有缺口", "Gap remains", "is-warn") if after_bp > 0 else ("已移除片段", "Removed", "is-remove")
        has_flank_trim = (
            (lt is not None and rt is not None and (lt + rt) > 0)
            or (orig_gap_bp is not None and before_bp > orig_gap_bp)
            or (lt is None and before_bp > after_bp)
        )
        if has_flank_trim:
            main_zh = f"两侧命中在原路径上隔开；程序将锚点间区段连同原缺口规范为 {after_bp:,} bp N（未写入引导序列）。"
            main_en = f"The flank hits are separated on the input path; the intervening region and gap were normalized to {after_bp:,} bp N with no guide bases inserted."
        elif before_bp == after_bp:
            main_zh = f"两侧命中在原路径上隔开；仅规范缺口长度，仍为 {after_bp:,} bp N（未写入引导序列）。"
            main_en = f"The flank hits are separated on the input path; only the gap length was normalized, remaining {after_bp:,} bp N with no guide bases inserted."
        else:
            main_zh = f"两侧命中在原路径上隔开；仅规范缺口长度为 {after_bp:,} bp N（未写入引导序列）。"
            main_en = f"The flank hits are separated on the input path; only the gap length was normalized to {after_bp:,} bp N with no guide bases inserted."
        if guide:
            sub_zh = f"引导序列仅用于定位，未写入结果。{same_zh}".strip()
            sub_en = f"Guide locates flanks only; no guide bases inserted. {same_en}".strip()
    elif after_bp == 0 or kind_hint == "remove":
        status_zh, status_en, tone = "已移除片段", "Removed", "is-remove"
        main_zh = f"本步移除原路径 {before_bp:,} bp 区间并接合两侧保留片段，未插入供体序列。"
        main_en = f"This step removed a {before_bp:,} bp span and joined the retained flanks without inserting donor sequence."
        if guide:
            sub_zh = f"引导仅用于定位切点，未写入序列。{same_zh}".strip()
            sub_en = f"Guide locates cuts only; no guide bases inserted. {same_en}".strip()
    elif after_bp > 0 or kind_hint == "gap":
        status_zh, status_en, tone = "仍有缺口", "Gap remains", "is-warn"
        main_zh = f"本步将原路径 {before_bp:,} bp 区间修正并保留 {after_bp:,} bp N 占位缺口（未写入引导序列）。"
        main_en = f"This step revised a {before_bp:,} bp span and retained a {after_bp:,} bp N placeholder gap (no guide bases inserted)."
        if guide:
            sub_zh = f"引导序列仅用于定位切点，未写入结果。{same_zh}".strip()
            sub_en = f"Guide locates cuts only; no guide bases inserted. {same_en}".strip()
    else:
        status_zh, status_en, tone = "原样保留", "Retained", "is-neutral"
        main_zh = "本步按阶段规则记录。"
        main_en = "Recorded according to stage rules."

    # Compact 1-line Key Facts Strip (at most 4 clean items; never empty rows)
    facts = []
    if kind_hint != "filter":
        if flanks["shared_ds"]:
            facts.append((bi("数据集", "Dataset"), f'<b>{esc(flanks["shared_ds"])}</b>'))
            if flanks["left_name"] or flanks["right_name"]:
                facts.append((
                    bi("侧翼片段", "Flanks"),
                    f'<b>{esc(flanks["left_name"] or "—")} ↔ {esc(flanks["right_name"] or "—")}</b>',
                ))
        elif flanks["left_full"] or flanks["right_full"]:
            facts.append((
                bi("侧翼片段", "Flanks"),
                f'<b>{esc(flanks["left_full"] or "—")} ↔ {esc(flanks["right_full"] or "—")}</b>',
            ))
        if flanks["trim_verified"] and orig_gap_bp is not None and not source:
            parts_zh, parts_en = [], []
            if lt:
                parts_zh.append(f"左 {lt:,}")
                parts_en.append(f"L {lt:,}")
            if orig_gap_bp:
                parts_zh.append(f"原 Gap {orig_gap_bp:,}")
                parts_en.append(f"Gap {orig_gap_bp:,}")
            if rt:
                parts_zh.append(f"右 {rt:,}")
                parts_en.append(f"R {rt:,}")
            if parts_zh:
                facts.append((
                    bi("原区间分解", "Breakdown"),
                    f'<b><span class="t-zh">{" / ".join(parts_zh)} bp</span><span class="t-en">{" / ".join(parts_en)} bp</span></b>',
                ))
        if source:
            s_bp = max(0, source["end"] - source["start"])
            facts.append((
                bi("写入供体", "Donor slice"),
                f'<b>{esc(source["name"])} ({esc(source["strand"])}) · {s_bp:,} bp</b>',
            ))
        elif guide:
            g_lbl = guide["name"] if (flanks["shared_ds"] and guide.get("dataset") == flanks["shared_ds"]) else f'{guide["dataset"]}/{guide["name"]}'
            facts.append((bi("引导记录", "Guide"), f'<b>{esc(g_lbl)}</b>'))
        if delta_bp != 0:
            facts.append((bi("净变化", "Net Δ"), f'<span class="repair-delta-pill">Δ {delta_bp:+,} bp</span>'))
        elif after_bp == 0 and direct_ov:
            facts.append((bi("精确重叠", "Exact overlap"), f'<b>{direct_ov:,} bp</b>'))

    sub_html = f'<div class="repair-summary-sub">{bi(sub_zh, sub_en)}</div>' if (sub_zh or sub_en) else ""
    banner = (
        f'<div class="story-verdict repair-summary {tone}">'
        f'<div class="repair-summary-body">'
        f'<div class="repair-summary-main">{bi(main_zh, main_en)}</div>'
        f'{sub_html}'
        f'</div>'
        f'<span class="repair-status-pill {tone}">{bi(status_zh, status_en)}</span>'
        f'</div>'
    )
    facts_html = (
        '<div class="repair-facts-strip">'
        + "".join(f'<span class="repair-fact"><small>{k}</small>{v}</span>' for k, v in facts[:4])
        + '</div>'
        if facts
        else ""
    )
    return {
        "banner": banner,
        "facts": facts_html,
        "status_zh": status_zh,
        "status_en": status_en,
        "tone": tone,
        "same_rel": same_rel,
    }


def _evidence_scorecard(
    anchors,
    *,
    decision=None,
    detail=None,
    is_guide=False,
    guide_geom=None,
    top_label="q0",
    bottom_label="Donor",
    audit_meta=None,
):
    """Layer 3 collapsed Technical Audit Drawer: coordinates, provenance, deduplicated pills, anchor table & rule codes."""
    decision = decision or {}
    detail = detail or {}
    audit_meta = audit_meta or {}
    chips = []
    has_guide_ov = bool(is_guide and guide_geom and guide_geom.get("overlap"))
    has_q_ov = bool(is_guide and guide_geom and guide_geom.get("q_overlap"))
    has_ori = bool(is_guide and guide_geom and guide_geom.get("ori_conflict"))
    has_single_cross = len(anchors) == 1 and anchors[0].get("side") == "single"

    if is_guide and guide_geom:
        if guide_geom["overlap"]:
            ov_lo, ov_hi = guide_geom["overlap"]
            chips.append(
                '<span class="repair-ev-chip is-warn">'
                + bi(f"引导轨同源重叠 {guide_geom['overlap_bp']:,} bp", f"Guide homologous overlap {guide_geom['overlap_bp']:,} bp")
                + f' (<code>{ov_lo+1:,}–{ov_hi:,}</code>)</span>'
            )
        elif guide_geom["guide_gap"] is not None:
            gbp = guide_geom["gap_bp"]
            chips.append(
                '<span class="repair-ev-chip is-info">'
                + (bi(f"引导间隔 {gbp:,} bp", f"Guide span {gbp:,} bp") if gbp > 0 else bi("引导锚点首尾相邻 (0 bp)", "Guide anchors adjacent (0 bp)"))
                + '</span>'
            )
        if guide_geom["ori_conflict"]:
            s_l, s_r = guide_geom["strands"]
            chips.append(
                '<span class="repair-ev-chip is-warn">'
                + bi(f"方向冲突（左 {s_l} / 右 {s_r}）", f"Orientation conflict (L {s_l} / R {s_r})")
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
                '<span class="repair-ev-chip is-warn">'
                + bi(f"原路径查询重叠 {guide_geom['q_overlap_bp']:,} bp", f"Query overlap {guide_geom['q_overlap_bp']:,} bp")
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
            '<span class="repair-ev-chip">'
            + bi("分类分值：", "Rule score: ")
            + f'<b>{" · ".join(parts)}</b></span>'
        )
    # Deduplicate error_features against geometry chips already emitted!
    feats = decision.get("error_features") or detail.get("error_features") or []
    seen_feats = set()
    for f in feats[:6]:
        if not isinstance(f, str) or not f or f in seen_feats:
            continue
        if has_guide_ov and _REF_OV_RE.match(f):
            continue
        if has_q_ov and _Q_OV_RE.match(f):
            continue
        if has_ori and f in ("direction_conflict", "orientation_conflict"):
            continue
        if has_single_cross and f == "crossing_alignment":
            continue
        seen_feats.add(f)
        hf = _human_feature(f)
        if hf:
            chips.append(f'<span class="repair-ev-chip">{hf}</span>')

    # Structured coordinates & rule-code block inside audit drawer
    audit_items = []
    if audit_meta.get("before_coord"):
        after_c = audit_meta.get("after_coord")
        c_val = f'<code>{esc(audit_meta["prior"])} {esc(audit_meta["before_coord"])}</code> ({audit_meta["before_bp"]:,} bp)'
        if after_c is not None:
            c_val += f' → <code>{esc(audit_meta["after"])} {esc(after_c)}</code> ({audit_meta["after_bp"]:,} bp)'
        audit_items.append((bi("阶段坐标 (1-based)", "Stage coordinates (1-based)"), c_val))
    if audit_meta.get("working_coord"):
        audit_items.append((bi("中间工作轴坐标", "Working-axis coordinates"), f'<code>{esc(audit_meta["working_coord"])}</code>'))
    if audit_meta.get("evidence_full"):
        ev_role_lbl = bi("引导完整记录（仅定位）", "Guide record (locate only)") if is_guide else bi("供体完整记录（已写入）", "Donor record (inserted)")
        audit_items.append((ev_role_lbl, f'<code>{esc(audit_meta["evidence_full"])}</code>'))
    if audit_meta.get("comp_zh"):
        audit_items.append((
            bi("原区间组成", "Input interval breakdown"),
            f'<span class="t-zh">{" + ".join(audit_meta["comp_zh"])}</span><span class="t-en">{" + ".join(audit_meta["comp_en"])}</span>',
        ))
    rule_bits = []
    if audit_meta.get("action"):
        rule_bits.append(f'action=<code>{esc(audit_meta["action"])}</code>')
    if audit_meta.get("reason"):
        rule_bits.append(f'reason=<code>{esc(audit_meta["reason"])}</code>')
    rr = decision.get("repair_reason") or detail.get("repair_reason")
    if rr:
        rule_bits.append(f'repair_reason=<code>{esc(rr)}</code>')
    if detail.get("repair_mode"):
        rule_bits.append(f'mode=<code>{esc(detail["repair_mode"])}</code>')
    if rule_bits:
        audit_items.append((bi("内部规则码", "Rule code"), " · ".join(rule_bits)))

    audit_grid = (
        '<div class="repair-audit-grid">'
        + "".join(f'<div class="repair-audit-item"><small>{k}</small><span>{v}</span></div>' for k, v in audit_items)
        + '</div>'
        if audit_items
        else ""
    )

    table_html = ""
    if anchors:
        has_mapq = any("mapq" in a for a in anchors)
        has_ident = any("identity" in a for a in anchors)
        has_alen = any("aligned_length" in a for a in anchors)
        head_cells = [
            bi("锚点角色", "Anchor role"),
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
                role_lbl = bi("左侧锚点", "Left anchor")
            elif side == "R":
                role_lbl = bi("右侧锚点", "Right anchor")
            elif side == "single":
                role_lbl = bi("跨缺口命中", "Crossing hit")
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

    if not audit_grid and not chips and not table_html:
        return ""
    note_html = ""
    if is_guide:
        note_html = '<p class="repair-ev-note">' + bi(
            "说明：引导比对仅用于定位边界切点与冲突判定，不向结果序列写入引导碱基。",
            "Note: Guide alignment supports boundary & conflict decisions only; no guide bases are inserted.",
        ) + "</p>"
    chips_html = f'<div class="repair-ev-chips">{"".join(chips)}</div>' if chips else ""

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
    sum_lbl = bi("技术审计：坐标、比对与规则明细", "Technical audit: coordinates, alignments & rules")
    return (
        '<details class="story-more repair-ev-details">'
        f'<summary><span>{sum_lbl}</span>{sum_tail}</summary>'
        f'<div class="story-more-body">{audit_grid}<div class="repair-ev-card" style="margin:0;padding:0;border:0;background:transparent">{chips_html}{table_html}{note_html}</div></div>'
        '</details>'
    )


def _anchor_fill_for(h, *, is_guide=False, guide_geom=None):
    if is_guide:
        if guide_geom and guide_geom["ori_conflict"] and h["strand"] == "-":
            return "var(--gen-patch)"
        if h.get("side") == "L":
            return "var(--brand)"
        if h.get("side") == "R":
            return "var(--ds-2)"
        return "var(--accent)"
    return "var(--ds-1)"


def _draw_non_occluding_edit_bracket(svg, lo, hi, y_bar, h_bar, *, top_label_txt=None, pad_l=114, plot_w=820, tip=""):
    """Mark the trimmed/replaced interval with a non-occluding orange outline + top bracket (NEVER covers Gap/anchors!)."""
    bw = max(3.5, hi - lo)
    svg.append(
        f'<rect x="{lo:.4f}" y="{y_bar-2}" width="{bw:.4f}" height="{h_bar+4}" rx="3" '
        f'fill="var(--gen-patch)" fill-opacity=".13" stroke="var(--gen-patch)" stroke-width="1.8">'
        f'<title>{esc(tip)}</title></rect>'
    )
    if top_label_txt:
        mid = min(pad_l + plot_w - 78, max(pad_l + 78, (lo + hi) / 2))
        svg.append(
            f'<text x="{mid:.1f}" y="{y_bar-8}" text-anchor="middle" font-size="10" font-weight="700" '
            f'fill="var(--tone-warn-ink)">{esc(top_label_txt)}</text>'
        )


def _trim_bracket_label(before_bp, flanks):
    if flanks and flanks["trim_verified"] and flanks["orig_gap_bp"] is not None:
        lt = flanks["trim_left_bp"] or 0
        rt = flanks["trim_right_bp"] or 0
        gbp = flanks["orig_gap_bp"]
        bits = []
        if lt > 0:
            bits.append(f"裁 {lt:,}")
        if gbp > 0:
            bits.append(f"原 {gbp:,} N")
        if rt > 0:
            bits.append(f"裁 {rt:,}")
        if bits:
            return " | ".join(bits)
    return f"{before_bp:,} bp"


def _zoom(e, *, top_label="q0", bottom_label="Donor", is_guide=False):
    """Standalone 2-track evidence SVG (preserved for direct callers & unit tests; non-occluding + dual sub-row overlap)."""
    donor = e["source"]
    a, b = e["before"]
    anchors = e["anchors"]
    guide_geom = _analyze_guide_geometry(anchors) if is_guide else None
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
    pad_l, plot_w = 122, 812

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

    dual_sub = bool(donor and is_guide and guide_geom and guide_geom["overlap"])
    h_svg = (196 if dual_sub else 172) if donor else 82
    svg = [
        f'<svg class="repair-zoom" viewBox="0 0 960 {h_svg}" role="img" aria-label="Local repair evidence / 局部修补证据">'
        '<defs>'
        '<pattern id="cgat-ov-hatch" width="6" height="6" patternUnits="userSpaceOnUse" patternTransform="rotate(45)">'
        '<rect width="6" height="6" fill="var(--tone-warn-bg)"/><line x1="0" y1="0" x2="0" y2="6" stroke="var(--gen-patch)" stroke-width="2.2"/></pattern>'
        '</defs>'
    ]
    t_lbl = top_label if len(top_label) <= 14 else top_label[:13] + "…"
    svg.append(f'<text x="10" y="42" font-size="12" font-weight="600" fill="var(--text-primary)"><title>{esc(top_label)}</title>{esc(t_lbl)}</text>')
    q_left_lbl = f"← {qmin+1:,} (full {raw_qmin+1:,})" if qmin > raw_qmin else f"{qmin+1:,}"
    q_right_lbl = f"{qmax:,} (full {raw_qmax:,}) →" if qmax < raw_qmax else f"{qmax:,}"
    svg.append(f'<text x="{q_x0:.1f}" y="16" font-size="10" fill="var(--text-muted)">{esc(q_left_lbl)}</text>')
    svg.append(f'<text x="{q_x0 + qw:.1f}" y="16" text-anchor="end" font-size="10" fill="var(--text-muted)">{esc(q_right_lbl)}</text>')

    if donor:
        display_strand = _guide_display_strand(anchors, guide_geom) if is_guide else donor["strand"]
        rev = display_strand == "-"

        def dx(x):
            xc = max(dmin, min(dmax, x))
            return d_x0 + (dmax - xc if rev else xc - dmin) * dw / d_span

        b_lbl = bottom_label if len(bottom_label) <= 14 else bottom_label[:13] + "…"
        role_sub = "引导·仅定位" if is_guide else "供体·写入"
        role_col = "var(--accent)" if is_guide else "var(--tone-ok-ink)"

        if dual_sub:
            y_l, y_r = 104, 128
            for h, vqa, vqb, vsa, vsb in vis_anchors:
                if h.get("source_span_scope") == "whole_alignment":
                    continue
                x, y = (vsa, vsb) if h["strand"] == "+" else (vsb, vsa)
                yt = y_l if h.get("side") == "L" else y_r
                rib_fill = _anchor_fill_for(h, is_guide=is_guide, guide_geom=guide_geom)
                svg.append(
                    f'<polygon points="{qx(vqa):.4f},44 {qx(vqb):.4f},44 '
                    f'{dx(y):.4f},{yt} {dx(x):.4f},{yt}" fill="{rib_fill}" opacity=".20">'
                    f'<title>{esc(_anchor_tip(h, top_label, bottom_label))}</title></polygon>'
                )
            svg.append(f'<text x="10" y="114" font-size="11.5" font-weight="600" fill="var(--text-secondary)"><title>{esc(bottom_label)}</title>{esc(b_lbl)}</text>')
            svg.append(f'<text x="10" y="128" font-size="9.2" font-weight="600" fill="{role_col}">{role_sub}</text>')
            # Track 2 dual sub-rows on shared guide axis
            svg.append(f'<rect x="{d_x0:.4f}" y="{y_l}" width="{max(4.0, dw):.4f}" height="12" rx="2.5" fill="var(--surface-panel)" stroke="var(--accent)" stroke-dasharray="3 2" stroke-opacity=".55"/>')
            svg.append(f'<rect x="{d_x0:.4f}" y="{y_r}" width="{max(4.0, dw):.4f}" height="12" rx="2.5" fill="var(--surface-panel)" stroke="var(--accent)" stroke-dasharray="3 2" stroke-opacity=".55"/>')
            svg.append(f'<text x="{d_x0-4:.1f}" y="{y_l+9.5}" text-anchor="end" font-size="8.8" fill="var(--brand)">左侧投影</text>')
            svg.append(f'<text x="{d_x0-4:.1f}" y="{y_r+9.5}" text-anchor="end" font-size="8.8" fill="var(--ds-2)">右侧投影</text>')
            for h, _, _, vsa, vsb in vis_anchors:
                da, db = sorted((dx(vsa), dx(vsb)))
                yt = y_l if h.get("side") == "L" else y_r
                afill = _anchor_fill_for(h, is_guide=True, guide_geom=guide_geom)
                svg.append(f'<rect x="{da:.4f}" y="{yt}" width="{max(2.0, db-da):.4f}" height="12" rx="2" fill="{afill}" opacity=".78"><title>{esc(_anchor_tip(h, top_label, bottom_label))}</title></rect>')
            ov_lo, ov_hi = guide_geom["overlap"]
            ov_bp = guide_geom["overlap_bp"]
            v0, v1 = max(dmin, ov_lo), min(dmax, ov_hi)
            if v0 < v1:
                ox0, ox1 = sorted((dx(v0), dx(v1)))
                ov_tip = f'Homologous overlap on {bottom_label}: {ov_lo+1:,}–{ov_hi:,} ({ov_bp:,} bp)'
                svg.append(
                    f'<rect x="{ox0:.4f}" y="{y_l-2}" width="{max(3.0, ox1-ox0):.4f}" height="{(y_r+12)-(y_l-2)+2}" rx="2.5" '
                    f'fill="url(#cgat-ov-hatch)" fill-opacity=".68" stroke="var(--gen-patch)" stroke-width="1.5" stroke-dasharray="3 2">'
                    f'<title>{esc(ov_tip)}</title></rect>'
                )
                omid = min(pad_l + plot_w - 86, max(pad_l + 86, (ox0 + ox1) / 2))
                svg.append(f'<text x="{omid:.1f}" y="182" text-anchor="middle" font-size="10.5" font-weight="700" fill="var(--tone-warn-ink)">同源重叠 / Overlap {ov_bp:,} bp</text>')
            l_coord = f"{dmax:,} (rev)" if rev else f"{dmin+1:,}"
            r_coord = f"{dmin+1:,}" if rev else f"{dmax:,}"
            svg.append(f'<text x="{d_x0:.1f}" y="158" font-size="10" fill="var(--text-muted)">{esc(l_coord)}</text>')
            svg.append(f'<text x="{d_x0 + dw:.1f}" y="158" text-anchor="end" font-size="10" fill="var(--text-muted)">{esc(r_coord)}</text>')
        else:
            for h, vqa, vqb, vsa, vsb in vis_anchors:
                if h.get("source_span_scope") == "whole_alignment":
                    continue
                x, y = (vsa, vsb) if h["strand"] == "+" else (vsb, vsa)
                rib_fill = _anchor_fill_for(h, is_guide=is_guide, guide_geom=guide_geom)
                dash_attr = ' stroke="var(--gen-patch)" stroke-dasharray="4 2" stroke-width="1"' if (is_guide and guide_geom and guide_geom["ori_conflict"] and h["strand"] == "-") else ""
                svg.append(
                    f'<polygon points="{qx(vqa):.4f},44 {qx(vqb):.4f},44 '
                    f'{dx(y):.4f},110 {dx(x):.4f},110" fill="{rib_fill}" opacity=".25"{dash_attr}>'
                    f'<title>{esc(_anchor_tip(h, top_label, bottom_label))}</title></polygon>'
                )
            vis_d_start, vis_d_end = max(dmin, donor["start"]), min(dmax, donor["end"])
            start, end = sorted((dx(vis_d_start), dx(vis_d_end)))
            svg.append(f'<text x="10" y="114" font-size="11.5" font-weight="600" fill="var(--text-secondary)"><title>{esc(bottom_label)}</title>{esc(b_lbl)}</text>')
            svg.append(f'<text x="10" y="128" font-size="9.2" font-weight="600" fill="{role_col}">{role_sub}</text>')
            l_coord = f"{dmax:,} (rev)" if rev else f"{dmin+1:,}"
            r_coord = f"{dmin+1:,}" if rev else f"{dmax:,}"
            if dw >= 145:
                svg.append(f'<text x="{d_x0:.1f}" y="142" font-size="10" fill="var(--text-muted)">{esc(l_coord)}</text>')
                svg.append(f'<text x="{d_x0 + dw:.1f}" y="142" text-anchor="end" font-size="10" fill="var(--text-muted)">{esc(r_coord)}</text>')
            else:
                svg.append(f'<text x="{max(pad_l, d_x0 - 6):.1f}" y="142" text-anchor="end" font-size="10" fill="var(--text-muted)">{esc(l_coord)}</text>')
                svg.append(f'<text x="{min(pad_l + plot_w, d_x0 + dw + 6):.1f}" y="142" text-anchor="start" font-size="10" fill="var(--text-muted)">{esc(r_coord)}</text>')
            if is_guide:
                svg.append(f'<rect x="{d_x0:.4f}" y="110" width="{max(4.0, dw):.4f}" height="12" rx="3" fill="var(--surface-panel)" stroke="var(--accent)" stroke-dasharray="4 2"/>')
            else:
                svg.append(f'<rect x="{d_x0:.4f}" y="110" width="{max(4.0, dw):.4f}" height="12" rx="3" fill="var(--border-default)"/>')
            drawn_shared = set()
            for h, _, _, vsa, vsb in vis_anchors:
                shared = h.get("source_span_scope") == "whole_alignment"
                if shared:
                    span_k = (vsa, vsb, h["strand"], h.get("side"))
                    if span_k in drawn_shared or vsa >= dmax or vsb <= dmin:
                        continue
                    drawn_shared.add(span_k)
                da, db = sorted((dx(vsa), dx(vsb)))
                afill = _anchor_fill_for(h, is_guide=is_guide, guide_geom=guide_geom) if is_guide else "var(--brand)"
                atip = (f"{bottom_label} {_coord(h['source'])} · shared whole-hit span" if shared else _anchor_tip(h, top_label, bottom_label))
                svg.append(f'<rect x="{da:.4f}" y="110" width="{max(2.0, db-da):.4f}" height="12" rx="2" fill="{afill}" opacity=".76"><title>{esc(atip)}</title></rect>')
            slice_bp = vis_d_end - vis_d_start if is_guide and clamped_q else (donor["end"] - donor["start"])
            slice_tip = f'{bottom_label} {donor["start"]+1:,}–{donor["end"]:,} ({donor["end"]-donor["start"]:,} bp, {donor["strand"]})'
            if is_guide:
                if guide_geom is None:
                    svg.append(f'<rect x="{start:.4f}" y="108" width="{max(3.0, end-start):.4f}" height="16" rx="3" fill="var(--tone-info-bg)" stroke="var(--accent)" stroke-dasharray="3 2" opacity=".65"><title>{esc(slice_tip)}</title></rect>')
                elif guide_geom["guide_gap"] is not None:
                    g_lo, g_hi = guide_geom["guide_gap"]
                    g_bp = guide_geom["gap_bp"]
                    v0, v1 = max(dmin, g_lo), min(dmax, g_hi)
                    if g_bp > 0 and v0 < v1:
                        gx0, gx1 = sorted((dx(v0), dx(v1)))
                        gtip = f'Guide span between L & R anchors: {g_lo+1:,}–{g_hi:,} ({g_bp:,} bp)'
                        svg.append(f'<line x1="{gx0:.4f}" y1="116" x2="{gx1:.4f}" y2="116" stroke="var(--accent)" stroke-width="2" stroke-dasharray="4 2"><title>{esc(gtip)}</title></line>')
                        gmid = min(pad_l + plot_w - 72, max(pad_l + 72, (gx0 + gx1) / 2))
                        svg.append(f'<text x="{gmid:.1f}" y="162" text-anchor="middle" font-size="10.5" font-weight="600" fill="var(--accent)">Guide span {g_bp:,} bp</text>')
                    elif g_bp == 0:
                        gx = dx(g_lo)
                        svg.append(f'<line x1="{gx:.4f}" y1="107" x2="{gx:.4f}" y2="125" stroke="var(--gen-closed)" stroke-width="1.8"/>')
                        svg.append(f'<text x="{min(pad_l + plot_w - 64, max(pad_l + 64, gx)):.1f}" y="162" text-anchor="middle" font-size="10" font-weight="600" fill="var(--tone-ok-ink)">Adjacent (0 bp)</text>')
                if guide_geom and guide_geom["ori_conflict"] and not guide_geom["overlap"]:
                    s_l, s_r = guide_geom["strands"]
                    svg.append(f'<text x="{d_x0 + dw/2:.1f}" y="162" text-anchor="middle" font-size="10.5" font-weight="700" fill="var(--tone-warn-ink)">Orientation conflict (L {esc(s_l)} / R {esc(s_r)})</text>')
            else:
                svg.append(f'<rect x="{start:.4f}" y="108" width="{max(3.5, end-start):.4f}" height="16" rx="3" fill="var(--ds-1)"><title>{esc(slice_tip)}</title></rect>')
                if slice_bp > 0:
                    dmid = (start + end) / 2
                    svg.append(f'<text x="{min(pad_l + plot_w - 42, max(pad_l + 42, dmid)):.1f}" y="162" text-anchor="middle" font-size="10.5" font-weight="600" fill="var(--ds-1)">{slice_bp:,} bp</text>')

    lo, hi = qx(a), qx(b)
    svg.append(f'<rect x="{q_x0:.4f}" y="30" width="{max(4.0, qw):.4f}" height="14" rx="3" fill="var(--border-strong)" opacity=".55"/>')
    for h, vqa, vqb, _, _ in vis_anchors:
        qa, qb = qx(vqa), qx(vqb)
        afill = _anchor_fill_for(h, is_guide=is_guide, guide_geom=guide_geom) if is_guide else "var(--brand)"
        svg.append(f'<rect x="{min(qa, qb):.4f}" y="30" width="{max(2.0, abs(qb-qa)):.4f}" height="14" rx="2" fill="{afill}" opacity=".82"><title>{esc(_anchor_tip(h, top_label, bottom_label))}</title></rect>')
        if abs(qb - qa) >= 44 and h.get("side") in ("L", "R", "single"):
            slbl = {"L": "左侧", "R": "右侧", "single": "跨缺口命中"}[h["side"]]
            svg.append(f'<text x="{(qa+qb)/2:.1f}" y="40.5" text-anchor="middle" font-size="9" font-weight="700" fill="#fff">{slbl}</text>')
    # Non-occluding outline + bracket so anchors and gaps remain visible!
    _draw_non_occluding_edit_bracket(
        svg, lo, hi, 30, 14,
        top_label_txt=f"{b-a:,} bp" if b > a else None,
        pad_l=pad_l, plot_w=plot_w,
        tip=f'{top_label} {a+1:,}–{b:,} ({b-a:,} bp)',
    )
    svg.append("</svg>")
    key_items = []
    if anchors:
        if is_guide and guide_geom:
            key_items.append('<span class="legend-item"><i class="swatch" style="background:var(--brand);opacity:.82"></i>' + bi("左侧投影", "Left projection") + '</span>')
            key_items.append('<span class="legend-item"><i class="swatch" style="background:var(--ds-2);opacity:.82"></i>' + bi("右侧投影", "Right projection") + '</span>')
        else:
            key_items.append('<span class="legend-item"><i class="swatch" style="background:var(--brand);opacity:.82"></i>' + bi("核验锚点", "Verified anchors") + '</span>')
    key_items.append('<span class="legend-item"><i class="swatch" style="background:transparent;border:1.8px solid var(--gen-patch)"></i>' + bi("原裁剪/替换范围", "Trimmed / replaced span") + '</span>')
    if donor:
        if is_guide:
            key_items.append('<span class="legend-item"><i class="swatch" style="background:var(--tone-info-bg);border:1.4px dashed var(--accent)"></i>' + bi("引导（仅定位，不写入）", "Guide (locate only)") + '</span>')
        else:
            key_items.append('<span class="legend-item"><i class="swatch" style="background:var(--ds-1)"></i>' + bi("供体（写入结果）", "Donor (inserted)") + '</span>')
    scale_note = ""
    if donor:
        if clamped_q:
            scale_note = '<span>' + bi(f"局部聚焦 ±{fmt_bp_short(max_flank_view)} 接缝窗口", f"Focused ±{fmt_bp_short(max_flank_view)} local window") + '</span>'
        else:
            scale_note = '<span>' + (bi("上下轨道等比例尺", "Shared bp scale") if use_shared else bi("上下轨道独立比例尺", "Independent scales")) + '</span>'
    return f'<div class="story-plot-frame">{"".join(svg)}<div class="story-plot-key"><div class="story-plot-key-items">{"".join(key_items)}</div>{scale_note}</div></div>'


def _draw_result_track(svg, *, y_res, r_x0, rw, after_label, after_span, after_bp, before_bp, out_w0, out_w1, out_parts, colors, flanks, evidence_role, source, is_direct_overlap, pad_l, plot_w):
    """Draw Track 3 (Result q1/q2) at real proportion centered on the junction; <3px N rendered as crisp pin + badge."""
    oa, ob = after_span
    out_span = max(1, out_w1 - out_w0)
    delta_bp = after_bp - before_bp

    def rx(x):
        return r_x0 + (max(out_w0, min(out_w1, x)) - out_w0) * rw / out_span

    svg.append(f'<text x="10" y="{y_res+11}" font-size="11.5" font-weight="700" fill="var(--text-primary)">{esc(after_label)}</text>')
    svg.append(f'<text x="10" y="{y_res+23}" font-size="9" fill="var(--text-muted)">结果 / Result</text>')
    svg.append(f'<rect x="{r_x0:.2f}" y="{y_res}" width="{max(4.0, rw):.2f}" height="14" rx="3" fill="var(--surface-muted)" stroke="var(--border-default)"/>')

    if out_parts:
        for p in out_parts:
            ps, pe = max(out_w0, p["start"]), min(out_w1, p["end"])
            if ps >= pe:
                continue
            px0, px1 = rx(ps), rx(pe)
            is_src = p.get("kind") == "source"
            fill = colors.get(p.get("dataset"), "var(--ds-0)") if is_src else "url(#cgat-gap-hatch)"
            ptip = f'{after_label} · {_part_label(p)} · {p["start"]+1:,}–{p["end"]:,} ({p["end"]-p["start"]:,} bp)'
            svg.append(f'<rect x="{px0:.2f}" y="{y_res}" width="{max(1.5, px1-px0):.2f}" height="14" rx="2" fill="{fill}" opacity=".86"><title>{esc(ptip)}</title></rect>')
    else:
        # Clean synthetic flanking bars when out_parts snapshot is absent
        ba0, ba1 = rx(oa), rx(oa + after_bp)
        if ba0 > r_x0 + 1:
            svg.append(f'<rect x="{r_x0:.2f}" y="{y_res}" width="{ba0 - r_x0:.2f}" height="14" rx="2" fill="{flanks["l_col"]}" opacity=".78"/>')
        if r_x0 + rw > ba1 + 1:
            svg.append(f'<rect x="{ba1:.2f}" y="{y_res}" width="{(r_x0 + rw) - ba1:.2f}" height="14" rx="2" fill="{flanks["r_col"]}" opacity=".78"/>')

    ba0, ba1 = rx(oa), rx(oa + after_bp)
    bmid = min(pad_l + plot_w - 78, max(pad_l + 78, (ba0 + ba1) / 2))
    if evidence_role == "donor" and source:
        s_bp = max(0, source["end"] - source["start"])
        bw = max(4.0, ba1 - ba0)
        svg.append(
            f'<rect x="{ba0:.2f}" y="{y_res-2}" width="{bw:.2f}" height="18" rx="3" '
            f'fill="var(--gen-closed)" stroke="var(--ds-1)" stroke-width="1.2">'
            f'<title>{esc(after_label)} {_coord(after_span)} · Donor inserted {s_bp:,} bp</title></rect>'
        )
        svg.append(f'<text x="{bmid:.1f}" y="{y_res+31}" text-anchor="middle" font-size="10.2" font-weight="700" fill="var(--tone-ok-ink)">+{s_bp:,} bp 供体写入</text>')
    elif after_bp > 0:
        nw = ba1 - ba0
        if nw < 3.0:
            # Crisp pin/marker + outside badge — NEVER stretch a fake wide box for tiny 100 N!
            cx = (ba0 + ba1) / 2
            svg.append(f'<line x1="{cx:.2f}" y1="{y_res-5}" x2="{cx:.2f}" y2="{y_res+19}" stroke="var(--gen-patch)" stroke-width="2.4"><title>{esc(after_label)} {_coord(after_span)} ({after_bp:,} bp N)</title></line>')
            svg.append(f'<circle cx="{cx:.2f}" cy="{y_res-5}" r="3" fill="var(--gen-patch)"/>')
        else:
            svg.append(
                f'<rect x="{ba0:.2f}" y="{y_res-1}" width="{nw:.2f}" height="16" rx="2.5" '
                f'fill="url(#cgat-gap-hatch)" stroke="var(--gen-patch)" stroke-width="1.5">'
                f'<title>{esc(after_label)} {_coord(after_span)} ({after_bp:,} bp N)</title></rect>'
            )
        delta_sfx = f" · 净变化 Δ {delta_bp:+,} bp" if delta_bp != 0 else ""
        svg.append(f'<text x="{bmid:.1f}" y="{y_res+31}" text-anchor="middle" font-size="10.2" font-weight="700" fill="var(--tone-warn-ink)">{after_bp:,} bp N{delta_sfx}</text>')
    elif is_direct_overlap:
        svg.append(f'<line x1="{ba0:.2f}" y1="{y_res-5}" x2="{ba0:.2f}" y2="{y_res+19}" stroke="var(--gen-closed)" stroke-width="2.6"><title>{esc(after_label)} 0 bp seamless join</title></line>')
        svg.append(f'<circle cx="{ba0:.2f}" cy="{y_res-5}" r="3" fill="var(--gen-closed)"/>')
        svg.append(f'<text x="{bmid:.1f}" y="{y_res+31}" text-anchor="middle" font-size="10.2" font-weight="700" fill="var(--tone-ok-ink)">0 bp 无缝接合 / 0 bp (seamless)</text>')
    else:
        svg.append(f'<line x1="{ba0:.2f}" y1="{y_res-4}" x2="{ba0:.2f}" y2="{y_res+18}" stroke="var(--accent)" stroke-width="2.2"><title>{esc(after_label)} 0 bp join (Δ {delta_bp:+,} bp)</title></line>')
        svg.append(f'<text x="{bmid:.1f}" y="{y_res+31}" text-anchor="middle" font-size="10.2" font-weight="700" fill="var(--tone-info-ink)">已移除 · Δ {delta_bp:+,} bp</text>')

    if rw >= 115:
        svg.append(f'<text x="{r_x0:.1f}" y="{y_res-7}" font-size="9.5" fill="var(--text-muted)">{out_w0+1:,}</text>')
        svg.append(f'<text x="{r_x0 + rw:.1f}" y="{y_res-7}" text-anchor="end" font-size="9.5" fill="var(--text-muted)">{out_w1:,}</text>')
    else:
        svg.append(f'<text x="{max(pad_l, r_x0 - 6):.1f}" y="{y_res-7}" text-anchor="end" font-size="9.5" fill="var(--text-muted)">{out_w0+1:,}</text>')
        svg.append(f'<text x="{min(pad_l + plot_w, r_x0 + rw + 6):.1f}" y="{y_res-7}" text-anchor="start" font-size="9.5" fill="var(--text-muted)">{out_w1:,}</text>')
    # Label retained flanking contigs on Track 3 when wide enough (so user immediately sees which contigs stayed!)
    if out_parts:
        for p in out_parts:
            if p.get("kind") != "source":
                continue
            ps, pe = max(out_w0, p["start"]), min(out_w1, p["end"])
            if ps >= pe:
                continue
            px0, px1 = rx(ps), rx(pe)
            if (px1 - px0) >= 88 and (pe <= oa + 100 or ps >= oa + after_bp - 100):
                plbl = p.get("name") if flanks["shared_ds"] else _part_label(p)
                if len(plbl) > 20:
                    plbl = plbl[:19] + "…"
                svg.append(f'<text x="{(px0+px1)/2:.1f}" y="{y_res+10.5}" text-anchor="middle" font-size="8.6" font-weight="600" fill="#fff">{esc(plbl)}</text>')
    return ba0, ba1


def _unified_repair_svg(
    *,
    before_span,
    after_span,
    after_bp,
    prior_label,
    after_label,
    in_len,
    out_len,
    in_parts,
    out_parts,
    colors,
    anchors,
    evidence_role,
    source=None,
    guide=None,
    guide_geom=None,
    flanks=None,
    is_direct_overlap=False,
    same_rel=None,
    show_result_track=True,
):
    """
    Layer 2 Primary Evidence SVG ("原路径 — 证据 — 本步结果").
    - Option A (default when edit_fraction >= 1/6 or no anchors): Unified 3-track SVG.
    - Option B (automatic when anchors exist and edit_fraction < 1/6): Full Evidence Overview (Track 1 + Track 2)
      seamlessly stacked with a compact Local Before → After Strip inside the SAME .story-plot-frame.
    """
    a, b = before_span
    oa, ob = after_span
    before_bp = max(0, b - a)
    flanks = flanks or _extract_trim_and_flanks(before_span, in_parts, None, colors)
    colors = colors or {}
    in_parts = in_parts or ()
    out_parts = out_parts or ()
    is_guide = evidence_role == "guide"
    is_donor = evidence_role == "donor"
    pad_l, plot_w = 156, 778

    # Anchorless donor -> clean 3-track schematic (no fabricated <polygon> ribbons!)
    if is_donor and source and not anchors:
        s_bp = max(0, source["end"] - source["start"])
        delta_bp = s_bp - before_bp
        donor_lbl = f'{source["dataset"]}/{source["name"]} ({source["strand"]})' if source.get("dataset") else f'{source["name"]} ({source["strand"]})'
        l_lbl = flanks["left_name"] if flanks["shared_ds"] else (flanks["left_full"] or "Left flank")
        r_lbl = flanks["right_name"] if flanks["shared_ds"] else (flanks["right_full"] or "Right flank")
        svg = [
            '<svg class="repair-zoom" viewBox="0 0 960 226" role="img" aria-label="Donor schematic / 供体写入结构示意">'
            '<defs><pattern id="cgat-gap-hatch" width="6" height="6" patternUnits="userSpaceOnUse" patternTransform="rotate(45)">'
            '<line x1="0" y1="0" x2="0" y2="6" stroke="var(--border-strong)" stroke-width="2"/></pattern></defs>',
            f'<text x="10" y="42" font-size="11.5" font-weight="700" fill="var(--text-primary)">{esc(prior_label)}</text>',
            f'<rect x="126" y="30" width="290" height="14" rx="3" fill="{flanks["l_col"]}" opacity=".84"><title>{esc(flanks["left_full"] or "Left flank")}</title></rect>',
            f'<text x="271" y="22" text-anchor="middle" font-size="9.8" fill="var(--text-secondary)">{esc(l_lbl)}</text>',
            f'<rect x="420" y="30" width="220" height="14" rx="2.5" fill="url(#cgat-gap-hatch)" stroke="var(--border-strong)"/>',
            f'<rect x="420" y="28" width="220" height="18" rx="3" fill="var(--gen-patch)" fill-opacity=".14" stroke="var(--gen-patch)" stroke-width="1.8"><title>{esc(prior_label)} {_coord(before_span)} ({before_bp:,} bp)</title></rect>',
            f'<text x="530" y="21" text-anchor="middle" font-size="10.2" font-weight="700" fill="var(--tone-warn-ink)">{_coord(before_span)} ({before_bp:,} bp)</text>',
            f'<rect x="644" y="30" width="290" height="14" rx="3" fill="{flanks["r_col"]}" opacity=".84"><title>{esc(flanks["right_full"] or "Right flank")}</title></rect>',
            f'<text x="789" y="22" text-anchor="middle" font-size="9.8" fill="var(--text-secondary)">{esc(r_lbl)}</text>',
            # Track 2: Admitted Donor slice (schematic)
            '<path d="M420 48H640L720 106H340Z" fill="var(--ds-1)" opacity=".14" stroke="var(--ds-1)" stroke-dasharray="3 2" stroke-opacity=".4"/>',
            f'<text x="10" y="114" font-size="11.5" font-weight="700" fill="var(--tone-ok-ink)"><title>{esc(donor_lbl)}</title>{esc(source["name"][:14] + ("…" if len(source["name"]) > 14 else ""))}</text>',
            '<text x="10" y="128" font-size="9.2" font-weight="600" fill="var(--tone-ok-ink)">供体·写入</text>',
            f'<rect x="340" y="106" width="380" height="16" rx="3" fill="var(--gen-closed)" stroke="var(--ds-1)" stroke-width="1.2"><title>{esc(donor_lbl)} {_coord([source["start"], source["end"]])} ({s_bp:,} bp)</title></rect>',
            f'<text x="530" y="138" text-anchor="middle" font-size="10.2" font-weight="700" fill="var(--tone-ok-ink)">{esc(donor_lbl)} · {s_bp:,} bp</text>',
            # Flow into Track 3 (Result)
            '<path d="M340 124H720L675 174H385Z" fill="var(--gen-closed)" opacity=".16"/>',
            f'<text x="10" y="186" font-size="11.5" font-weight="700" fill="var(--text-primary)">{esc(after_label)}</text>',
            f'<rect x="126" y="174" width="259" height="14" rx="2.5" fill="{flanks["l_col"]}" opacity=".84"/>',
            f'<rect x="385" y="172" width="290" height="18" rx="3" fill="var(--gen-closed)"/>',
            f'<rect x="675" y="174" width="259" height="14" rx="2.5" fill="{flanks["r_col"]}" opacity=".84"/>',
            f'<text x="530" y="208" text-anchor="middle" font-size="10.2" font-weight="700" fill="var(--tone-ok-ink)">{before_bp:,} bp → {s_bp:,} bp (Δ {delta_bp:+,} bp)</text>',
            '</svg>',
        ]
        key_items = [
            '<span class="legend-item"><i class="swatch" style="background:var(--ds-0)"></i>' + bi("两侧保留片段", "Retained flanks") + '</span>',
            '<span class="legend-item"><i class="swatch" style="background:transparent;border:1.8px solid var(--gen-patch)"></i>' + bi("原替换区间", "Replaced span") + '</span>',
            '<span class="legend-item"><i class="swatch" style="background:var(--gen-closed)"></i>' + bi("供体（写入结果）", "Donor (inserted)") + '</span>',
        ]
        note = '<span>' + bi("结构示意（快照未附逐条比对）", "Schematic (per-hit anchors unavailable)") + '</span>'
        return f'<div class="story-plot-frame">{"".join(svg)}<div class="story-plot-key"><div class="story-plot-key-items">{"".join(key_items)}</div>{note}</div></div>'

    # No evidence track at all (no anchors and no donor) -> clean 2-track Local Before -> After SVG
    if not anchors:
        flank_pad = max(8000, min(40000, max(before_bp, after_bp, 2500) * 2))
        w0 = max(0, a - flank_pad)
        w1 = min(max(b, in_len or b), b + flank_pad)
        ow0 = max(0, oa - flank_pad)
        ow1 = min(max(oa + after_bp, out_len or (oa + after_bp)), oa + after_bp + flank_pad)
        w_span, ow_span = max(1, w1 - w0), max(1, ow1 - ow0)
        shared_span = max(w_span, ow_span)
        tw = plot_w * (w_span / shared_span)
        tx0 = pad_l + (plot_w - tw) / 2
        bw_r = plot_w * (ow_span / shared_span)
        bx0 = pad_l + (plot_w - bw_r) / 2

        def mx(val, s0, sp, x0, w):
            return x0 + (max(s0, min(s0 + sp, val)) - s0) * w / max(1, sp)

        svg = [
            '<svg class="repair-zoom" viewBox="0 0 960 176" role="img" aria-label="Before and after local repair context / 修补前后局部序列对照">'
            '<defs><pattern id="cgat-gap-hatch" width="6" height="6" patternUnits="userSpaceOnUse" patternTransform="rotate(45)">'
            '<line x1="0" y1="0" x2="0" y2="6" stroke="var(--border-strong)" stroke-width="2"/></pattern></defs>',
            f'<text x="10" y="42" font-size="11.5" font-weight="700" fill="var(--text-primary)">{esc(prior_label)}</text>',
            f'<text x="{tx0:.1f}" y="18" font-size="10" fill="var(--text-muted)">{w0+1:,}</text>',
            f'<text x="{tx0 + tw:.1f}" y="18" text-anchor="end" font-size="10" fill="var(--text-muted)">{w1:,}</text>',
            f'<rect x="{tx0:.2f}" y="30" width="{max(4.0, tw):.2f}" height="14" rx="3" fill="var(--surface-muted)" stroke="var(--border-default)"/>',
        ]
        for p in in_parts:
            ps, pe = max(w0, p["start"]), min(w1, p["end"])
            if ps >= pe:
                continue
            px0, px1 = mx(ps, w0, w_span, tx0, tw), mx(pe, w0, w_span, tx0, tw)
            is_src = p.get("kind") == "source"
            fill = colors.get(p.get("dataset"), "var(--ds-0)") if is_src else "url(#cgat-gap-hatch)"
            ptip = f'{prior_label} · {_part_label(p)} · {p["start"]+1:,}–{p["end"]:,} ({p["end"]-p["start"]:,} bp)'
            svg.append(f'<rect x="{px0:.2f}" y="30" width="{max(2.0, px1-px0):.2f}" height="14" rx="2" fill="{fill}" opacity=".84"><title>{esc(ptip)}</title></rect>')
            if is_src and (px1 - px0) >= 85 and (pe <= a + 50 or ps >= b - 50):
                plbl = p.get("name") if flanks["shared_ds"] else _part_label(p)
                svg.append(f'<text x="{(px0+px1)/2:.1f}" y="57" text-anchor="middle" font-size="9.5" fill="var(--text-secondary)">{esc(plbl)}</text>')
        ta0, ta1 = mx(a, w0, w_span, tx0, tw), mx(b, w0, w_span, tx0, tw)
        ba0, ba1 = mx(oa, ow0, ow_span, bx0, bw_r), mx(oa + after_bp, ow0, ow_span, bx0, bw_r)
        svg.append(f'<path d="M{ta0:.2f} 46H{max(ta0+2.0, ta1):.2f}L{max(ba0+2.0, ba1):.2f} 118H{ba0:.2f}Z" fill="var(--gen-patch)" opacity=".14"/>')
        _draw_non_occluding_edit_bracket(
            svg, ta0, ta1, 30, 14,
            top_label_txt=_trim_bracket_label(before_bp, flanks),
            pad_l=pad_l, plot_w=plot_w,
            tip=f'{prior_label} {_coord(before_span)} ({before_bp:,} bp)',
        )
        _draw_result_track(
            svg, y_res=118, r_x0=bx0, rw=bw_r, after_label=after_label,
            after_span=after_span, after_bp=after_bp, before_bp=before_bp,
            out_w0=ow0, out_w1=ow1, out_parts=out_parts, colors=colors,
            flanks=flanks, evidence_role="none", source=None,
            is_direct_overlap=is_direct_overlap, pad_l=pad_l, plot_w=plot_w,
        )
        svg.append("</svg>")
        key_items = [
            '<span class="legend-item"><i class="swatch" style="background:var(--ds-0)"></i>' + bi("保留组装片段", "Retained contigs") + '</span>',
            '<span class="legend-item"><i class="swatch is-orig-gap"></i>' + bi("原缺口 / 占位 N", "Gap (N)") + '</span>',
            '<span class="legend-item"><i class="swatch" style="background:transparent;border:1.8px solid var(--gen-patch)"></i>' + bi("裁剪/替换范围", "Trimmed / replaced span") + '</span>',
        ]
        note = '<span>' + bi(f"局部窗口 ±{fmt_bp_short(flank_pad)} 同比例尺对照", f"Local ±{fmt_bp_short(flank_pad)} shared-scale context") + '</span>'
        return f'<div class="story-plot-frame">{"".join(svg)}<div class="story-plot-key"><div class="story-plot-key-items">{"".join(key_items)}</div>{note}</div></div>'

    # --- Has verified anchors (Guide OR Donor) ---
    raw_qmin = min([a] + [h["q"][0] for h in anchors])
    raw_qmax = max([b] + [h["q"][1] for h in anchors])
    if raw_qmin == raw_qmax:
        raw_qmin, raw_qmax = max(0, a - 50), b + 50
    # Always guarantee visible retained flanking sequence on BOTH sides of [a, b]
    # so Track 1 (q0) and Track 3 (q1) never collapse to a floating pin in empty space!
    min_side_pad = max(3000, min(35000, int(max(before_bp, 2000) * 0.45)))
    if (a - raw_qmin) < min_side_pad:
        raw_qmin = max(0, a - min_side_pad)
    if (raw_qmax - b) < min_side_pad:
        cap_end = in_len if (in_len and in_len >= b) else (b + min_side_pad)
        raw_qmax = min(cap_end, b + min_side_pad)
    full_q_span = max(1, raw_qmax - raw_qmin)
    edit_fraction = before_bp / full_q_span
    use_option_b = bool(show_result_track and edit_fraction < (1.0 / 6.0))

    # Clamp megabase-scale anchors for readability when needed
    target_bp = max(2000, before_bp)
    max_flank_view = max(40000, min(240000, target_bp * 3))
    clamped_q = full_q_span > max(90000, target_bp * 8)
    if clamped_q:
        qmin = max(raw_qmin, a - max_flank_view)
        qmax = min(raw_qmax, b + max_flank_view)
    else:
        qmin, qmax = raw_qmin, raw_qmax
    q_span = max(1, qmax - qmin)

    vis_anchors = []
    for h in anchors:
        vqa, vqb = max(qmin, h["q"][0]), min(qmax, h["q"][1])
        if vqa < vqb:
            vsa, vsb = _clip_anchor_source(h, vqa, vqb) if clamped_q else tuple(h["source"])
            vis_anchors.append((h, vqa, vqb, min(vsa, vsb), max(vsa, vsb)))

    ev_spans = [h["source"] for h in anchors]
    if is_donor and source:
        ev_start, ev_end = source["start"], source["end"]
        ev_strand = source["strand"]
        ev_name = source["name"]
        ev_full_lbl = f'{source["dataset"]}/{source["name"]}' if source.get("dataset") else source["name"]
    else:
        ev_start = min(s[0] for s in ev_spans)
        ev_end = max(s[1] for s in ev_spans)
        ev_strand = _guide_display_strand(anchors, guide_geom)
        ev_name = guide["name"] if guide else "Guide"
        ev_full_lbl = f'{guide["dataset"]}/{guide["name"]}' if (guide and guide.get("dataset")) else ev_name

    if is_guide and clamped_q and vis_anchors:
        dmin = min(vsa for _, _, _, vsa, _ in vis_anchors)
        dmax = max(vsb for _, _, _, _, vsb in vis_anchors)
    elif is_donor and clamped_q and vis_anchors:
        d_target_bp = max(2000, ev_end - ev_start)
        d_flank_max = max(40000, min(240000, d_target_bp * 3))
        raw_dmin = min([ev_start] + [vsa for _, _, _, vsa, _ in vis_anchors])
        raw_dmax = max([ev_end] + [vsb for _, _, _, _, vsb in vis_anchors])
        dmin = max(raw_dmin, ev_start - d_flank_max)
        dmax = min(raw_dmax, ev_end + d_flank_max)
    else:
        dmin = min([ev_start] + [s[0] for s in ev_spans])
        dmax = max([ev_end] + [s[1] for s in ev_spans])
    if dmin == dmax:
        dmin, dmax = max(0, dmin - 50), dmax + 50
    d_span = max(1, dmax - dmin)
    use_shared = max(q_span, d_span) / min(q_span, d_span) <= 6.0

    if use_shared:
        shared_bp = max(q_span, d_span)
        px_per_bp = plot_w / shared_bp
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
        px_per_bp = qw / q_span

    def qx(x):
        return q_x0 + (max(qmin, min(qmax, x)) - qmin) * qw / q_span

    rev = ev_strand == "-"

    def dx(x):
        xc = max(dmin, min(dmax, x))
        return d_x0 + (dmax - xc if rev else xc - dmin) * dw / d_span

    dual_sub = bool(is_guide and guide_geom and guide_geom.get("overlap"))
    include_t3_in_main = bool(show_result_track and not use_option_b)
    y_t1 = 44
    y_t2_top = 122
    y_t2_bot = 144 if dual_sub else 122
    y_t3 = (224 if dual_sub else 204) if include_t3_in_main else 0
    svg_h = (y_t3 + 46) if include_t3_in_main else (202 if dual_sub else 180)

    svg = [
        f'<svg class="repair-zoom" viewBox="0 0 960 {svg_h}" role="img" aria-label="Unified repair evidence / 原路径—证据—本步结果">'
        '<defs>'
        '<pattern id="cgat-gap-hatch" width="6" height="6" patternUnits="userSpaceOnUse" patternTransform="rotate(45)">'
        '<line x1="0" y1="0" x2="0" y2="6" stroke="var(--border-strong)" stroke-width="2"/></pattern>'
        '<pattern id="cgat-ov-hatch" width="6" height="6" patternUnits="userSpaceOnUse" patternTransform="rotate(45)">'
        '<rect width="6" height="6" fill="var(--tone-warn-bg)"/><line x1="0" y1="0" x2="0" y2="6" stroke="var(--gen-patch)" stroke-width="2.2"/></pattern>'
        '</defs>'
    ]

    # --- Track 1: Original q0 / q1 ---
    svg.append(f'<text x="10" y="{y_t1+11}" font-size="11.5" font-weight="700" fill="var(--text-primary)">{esc(prior_label)}</text>')
    svg.append(f'<text x="10" y="{y_t1+23}" font-size="9" fill="var(--text-muted)">原路径 / Input</text>')
    q_left_lbl = f"← {qmin+1:,} (full {raw_qmin+1:,})" if qmin > raw_qmin else f"{qmin+1:,}"
    q_right_lbl = f"{qmax:,} (full {raw_qmax:,}) →" if qmax < raw_qmax else f"{qmax:,}"
    svg.append(f'<text x="{q_x0:.1f}" y="16" font-size="9.8" fill="var(--text-muted)">{esc(q_left_lbl)}</text>')
    svg.append(f'<text x="{q_x0 + qw:.1f}" y="16" text-anchor="end" font-size="9.8" fill="var(--text-muted)">{esc(q_right_lbl)}</text>')

    # Verified anchor ribbons Track 1 <-> Track 2 (NEVER from Guide into Track 3!)
    for h, vqa, vqb, vsa, vsb in vis_anchors:
        if h.get("source_span_scope") == "whole_alignment":
            continue
        x, y = (vsa, vsb) if h["strand"] == "+" else (vsb, vsa)
        yt2 = (y_t2_top if h.get("side") == "L" else y_t2_bot) if dual_sub else y_t2_top
        rib_fill = _anchor_fill_for(h, is_guide=is_guide, guide_geom=guide_geom)
        dash_attr = ' stroke="var(--gen-patch)" stroke-dasharray="4 2" stroke-width="1"' if (is_guide and guide_geom and guide_geom["ori_conflict"] and h["strand"] == "-") else ""
        svg.append(
            f'<polygon points="{qx(vqa):.4f},{y_t1+14} {qx(vqb):.4f},{y_t1+14} '
            f'{dx(y):.4f},{yt2} {dx(x):.4f},{yt2}" fill="{rib_fill}" opacity=".21"{dash_attr}>'
            f'<title>{esc(_anchor_tip(h, prior_label, ev_name))}</title></polygon>'
        )

    # Track 1 base + source parts (gaps drawn AFTER anchors so crossing anchor never occludes original Gap!)
    svg.append(f'<rect x="{q_x0:.4f}" y="{y_t1}" width="{max(4.0, qw):.4f}" height="14" rx="3" fill="var(--surface-muted)" stroke="var(--border-default)"/>')
    t1_gaps = []
    if in_parts:
        for p in in_parts:
            ps, pe = max(qmin, p["start"]), min(qmax, p["end"])
            if ps >= pe:
                continue
            px0, px1 = qx(ps), qx(pe)
            is_src = p.get("kind") == "source"
            fill = colors.get(p.get("dataset"), "var(--ds-0)") if is_src else "url(#cgat-gap-hatch)"
            ptip = f'{prior_label} · {_part_label(p)} · {p["start"]+1:,}–{p["end"]:,} ({p["end"]-p["start"]:,} bp)'
            if is_src:
                svg.append(f'<rect x="{px0:.2f}" y="{y_t1}" width="{max(1.5, px1-px0):.2f}" height="14" rx="2" fill="{fill}" opacity=".84"><title>{esc(ptip)}</title></rect>')
                # Label the retained portion outside [a, b] so user clearly sees which contigs stay!
                ret_l0, ret_l1 = ps, min(pe, a)
                ret_r0, ret_r1 = max(ps, b), pe
                plbl = p.get("name") if flanks["shared_ds"] else _part_label(p)
                if len(plbl) > 20:
                    plbl = plbl[:19] + "…"
                if ret_l1 > ret_l0 and (qx(ret_l1) - qx(ret_l0)) >= 76:
                    svg.append(f'<text x="{(qx(ret_l0)+qx(ret_l1))/2:.1f}" y="{y_t1+25}" text-anchor="middle" font-size="9.2" font-weight="600" fill="var(--text-secondary)">{esc(plbl)}</text>')
                if ret_r1 > ret_r0 and (qx(ret_r1) - qx(ret_r0)) >= 76:
                    svg.append(f'<text x="{(qx(ret_r0)+qx(ret_r1))/2:.1f}" y="{y_t1+25}" text-anchor="middle" font-size="9.2" font-weight="600" fill="var(--text-secondary)">{esc(plbl)}</text>')
            else:
                t1_gaps.append((px0, px1, ptip, p["end"] - p["start"]))
    else:
        # Clean synthetic retained flanking bars when in_parts snapshot is absent
        if a > qmin:
            svg.append(f'<rect x="{qx(qmin):.2f}" y="{y_t1}" width="{max(1.5, qx(a)-qx(qmin)):.2f}" height="14" rx="2" fill="{flanks["l_col"]}" opacity=".82"/>')
        if qmax > b:
            svg.append(f'<rect x="{qx(b):.2f}" y="{y_t1}" width="{max(1.5, qx(qmax)-qx(b)):.2f}" height="14" rx="2" fill="{flanks["r_col"]}" opacity=".82"/>')
        if flanks["orig_gap_span"]:
            gs, ge = flanks["orig_gap_span"]
            t1_gaps.append((qx(gs), qx(ge), f'Original Gap {ge-gs:,} bp', ge - gs))

    # Track 1 anchor bars (drawn BEFORE original gaps & non-occluding edit outline)
    for h, vqa, vqb, _, _ in vis_anchors:
        qa, qb = qx(vqa), qx(vqb)
        afill = _anchor_fill_for(h, is_guide=is_guide, guide_geom=guide_geom) if is_guide else "var(--brand)"
        svg.append(f'<rect x="{min(qa, qb):.4f}" y="{y_t1+2}" width="{max(2.0, abs(qb-qa)):.4f}" height="10" rx="2" fill="{afill}" opacity=".82"><title>{esc(_anchor_tip(h, prior_label, ev_name))}</title></rect>')
        if abs(qb - qa) >= 48 and h.get("side") in ("L", "R", "single"):
            slbl = {"L": "左侧", "R": "右侧", "single": "跨缺口命中"}[h["side"]]
            svg.append(f'<text x="{(qa+qb)/2:.1f}" y="{y_t1+10}" text-anchor="middle" font-size="8.6" font-weight="700" fill="#fff">{slbl}</text>')

    # Original Gap markers drawn cleanly ON TOP of anchor bars so original Gap is ALWAYS 100% visible!
    for gx0, gx1, gtip, gbp in t1_gaps:
        gw = gx1 - gx0
        if gw < 3.0:
            gx = (gx0 + gx1) / 2
            svg.append(f'<line x1="{gx:.2f}" y1="{y_t1-3}" x2="{gx:.2f}" y2="{y_t1+17}" stroke="var(--surface-panel)" stroke-width="4.2"/>')
            svg.append(f'<line x1="{gx:.2f}" y1="{y_t1-3}" x2="{gx:.2f}" y2="{y_t1+17}" stroke="var(--text-primary)" stroke-width="2" stroke-dasharray="3 1.5"><title>{esc(gtip)}</title></line>')
        else:
            svg.append(f'<rect x="{gx0:.2f}" y="{y_t1}" width="{gw:.2f}" height="14" rx="1.5" fill="var(--surface-panel)"/>')
            svg.append(f'<rect x="{gx0:.2f}" y="{y_t1}" width="{gw:.2f}" height="14" rx="1.5" fill="url(#cgat-gap-hatch)" stroke="var(--border-strong)"><title>{esc(gtip)}</title></rect>')

    # Non-occluding orange outline + bracket on [a, b]
    lo, hi = qx(a), qx(b)
    _draw_non_occluding_edit_bracket(
        svg, lo, hi, y_t1, 14,
        top_label_txt=_trim_bracket_label(before_bp, flanks),
        pad_l=pad_l, plot_w=plot_w,
        tip=f'{prior_label} {_coord(before_span)} ({before_bp:,} bp)',
    )

    # --- Track 2: Evidence (Guide OR Donor) ---
    b_lbl = ev_name if len(ev_name) <= 13 else ev_name[:12] + "…"
    role_zh = "引导·仅定位" if is_guide else "供体·写入"
    role_col = "var(--accent)" if is_guide else "var(--tone-ok-ink)"
    svg.append(f'<text x="8" y="{y_t2_top+10}" font-size="10.5" font-weight="700" fill="var(--text-secondary)"><title>{esc(ev_full_lbl)}</title>{esc(b_lbl)}</text>')
    svg.append(f'<text x="8" y="{y_t2_top+23}" font-size="8.8" font-weight="600" fill="{role_col}">{role_zh}</text>')

    l_coord = f"{dmax:,} (rev)" if rev else f"{dmin+1:,}"
    r_coord = f"{dmin+1:,}" if rev else f"{dmax:,}"

    if dual_sub:
        # Type 5: Two sub-rows sharing the SAME guide coordinate axis (NO purple fold-back!)
        svg.append(f'<rect x="{d_x0:.4f}" y="{y_t2_top}" width="{max(4.0, dw):.4f}" height="12" rx="2.5" fill="var(--surface-panel)" stroke="var(--accent)" stroke-dasharray="3 2" stroke-opacity=".55"/>')
        svg.append(f'<rect x="{d_x0:.4f}" y="{y_t2_bot}" width="{max(4.0, dw):.4f}" height="12" rx="2.5" fill="var(--surface-panel)" stroke="var(--accent)" stroke-dasharray="3 2" stroke-opacity=".55"/>')
        svg.append(f'<text x="{d_x0-5:.1f}" y="{y_t2_top+9.5}" text-anchor="end" font-size="8.8" font-weight="600" fill="var(--brand)">左侧投影</text>')
        svg.append(f'<text x="{d_x0-5:.1f}" y="{y_t2_bot+9.5}" text-anchor="end" font-size="8.8" font-weight="600" fill="var(--ds-2)">右侧投影</text>')
        for h, _, _, vsa, vsb in vis_anchors:
            da, db = sorted((dx(vsa), dx(vsb)))
            yt = y_t2_top if h.get("side") == "L" else y_t2_bot
            afill = _anchor_fill_for(h, is_guide=True, guide_geom=guide_geom)
            svg.append(f'<rect x="{da:.4f}" y="{yt}" width="{max(2.0, db-da):.4f}" height="12" rx="2" fill="{afill}" opacity=".82"><title>{esc(_anchor_tip(h, prior_label, ev_name))}</title></rect>')
        ov_lo, ov_hi = guide_geom["overlap"]
        ov_bp = guide_geom["overlap_bp"]
        v0, v1 = max(dmin, ov_lo), min(dmax, ov_hi)
        if v0 < v1:
            ox0, ox1 = sorted((dx(v0), dx(v1)))
            ov_tip = f'Homologous overlap on {ev_name}: {ov_lo+1:,}–{ov_hi:,} ({ov_bp:,} bp)'
            svg.append(
                f'<rect x="{ox0:.4f}" y="{y_t2_top-2}" width="{max(3.0, ox1-ox0):.4f}" height="{(y_t2_bot+12)-(y_t2_top-2)+2}" rx="2.5" '
                f'fill="url(#cgat-ov-hatch)" fill-opacity=".68" stroke="var(--gen-patch)" stroke-width="1.5" stroke-dasharray="3 2">'
                f'<title>{esc(ov_tip)}</title></rect>'
            )
            # Subtle dashed indicator from overlap boundary toward projected cut on Track 1
            svg.append(f'<line x1="{ox1:.2f}" y1="{y_t2_top-2}" x2="{hi:.2f}" y2="{y_t1+16}" stroke="var(--gen-patch)" stroke-width="1.1" stroke-dasharray="3 3" opacity=".65"/>')
            omid = min(pad_l + plot_w - 92, max(pad_l + 92, (ox0 + ox1) / 2))
            svg.append(f'<text x="{omid:.1f}" y="{y_t2_bot+36}" text-anchor="middle" font-size="10.2" font-weight="700" fill="var(--tone-warn-ink)">同源重叠 {ov_bp:,} bp (Overlap {ov_bp:,} bp)</text>')
        else:
            svg.append(f'<text x="{d_x0 + dw/2:.1f}" y="{y_t2_bot+36}" text-anchor="middle" font-size="10" font-weight="600" fill="var(--tone-warn-ink)">同源重叠 {ov_bp:,} bp (视窗外)</text>')
        svg.append(f'<text x="{d_x0:.1f}" y="{y_t2_bot+24}" font-size="9.5" fill="var(--text-muted)">{esc(l_coord)}</text>')
        svg.append(f'<text x="{d_x0 + dw:.1f}" y="{y_t2_bot+24}" text-anchor="end" font-size="9.5" fill="var(--text-muted)">{esc(r_coord)}</text>')
    else:
        if is_guide:
            svg.append(f'<rect x="{d_x0:.4f}" y="{y_t2_top}" width="{max(4.0, dw):.4f}" height="14" rx="3" fill="var(--surface-panel)" stroke="var(--accent)" stroke-dasharray="4 2"/>')
        else:
            svg.append(f'<rect x="{d_x0:.4f}" y="{y_t2_top}" width="{max(4.0, dw):.4f}" height="14" rx="3" fill="var(--border-default)"/>')
        drawn_shared = set()
        for h, _, _, vsa, vsb in vis_anchors:
            shared = h.get("source_span_scope") == "whole_alignment"
            if shared:
                span_k = (vsa, vsb, h["strand"], h.get("side"))
                if span_k in drawn_shared or vsa >= dmax or vsb <= dmin:
                    continue
                drawn_shared.add(span_k)
            da, db = sorted((dx(vsa), dx(vsb)))
            afill = _anchor_fill_for(h, is_guide=is_guide, guide_geom=guide_geom) if is_guide else "var(--brand)"
            atip = (f"{ev_name} {_coord(h['source'])} · shared whole-hit span" if shared else _anchor_tip(h, prior_label, ev_name))
            svg.append(f'<rect x="{da:.4f}" y="{y_t2_top+1}" width="{max(2.0, db-da):.4f}" height="12" rx="2" fill="{afill}" opacity=".78"><title>{esc(atip)}</title></rect>')
        vis_d_start, vis_d_end = max(dmin, ev_start), min(dmax, ev_end)
        ds_x0, ds_x1 = sorted((dx(vis_d_start), dx(vis_d_end)))
        if is_guide:
            if len(anchors) == 1 and anchors[0].get("side") == "single":
                h0 = anchors[0]
                s_span_bp = h0["source"][1] - h0["source"][0]
                id_s = f' · {h0["identity"]:.2%}' if "identity" in h0 else ""
                same_s = " · 同来源记录" if same_rel in ("left", "right", "both") else ""
                mid_g = min(pad_l + plot_w - 130, max(pad_l + 130, (ds_x0 + ds_x1) / 2))
                svg.append(
                    f'<text x="{mid_g:.1f}" y="{y_t2_top+42}" text-anchor="middle" font-size="10" font-weight="600" fill="var(--accent)">'
                    f'{s_span_bp:,} bp ({esc(h0["strand"])}){id_s} · 仅定位，未写入{same_s}</text>'
                )
            elif guide_geom and guide_geom.get("guide_gap") is not None:
                g_lo, g_hi = guide_geom["guide_gap"]
                g_bp = guide_geom["gap_bp"]
                v0, v1 = max(dmin, g_lo), min(dmax, g_hi)
                if g_bp > 0 and v0 < v1:
                    gx0, gx1 = sorted((dx(v0), dx(v1)))
                    svg.append(f'<line x1="{gx0:.4f}" y1="{y_t2_top+7}" x2="{gx1:.4f}" y2="{y_t2_top+7}" stroke="var(--accent)" stroke-width="2" stroke-dasharray="4 2"/>')
                    gmid = min(pad_l + plot_w - 78, max(pad_l + 78, (gx0 + gx1) / 2))
                    svg.append(f'<text x="{gmid:.1f}" y="{y_t2_top+42}" text-anchor="middle" font-size="10" font-weight="600" fill="var(--accent)">Guide span {g_bp:,} bp</text>')
                elif g_bp == 0:
                    gx = dx(g_lo)
                    svg.append(f'<line x1="{gx:.4f}" y1="{y_t2_top-1}" x2="{gx:.4f}" y2="{y_t2_top+15}" stroke="var(--gen-closed)" stroke-width="1.8"/>')
                    svg.append(f'<text x="{min(pad_l + plot_w - 64, max(pad_l + 64, gx)):.1f}" y="{y_t2_top+42}" text-anchor="middle" font-size="10" font-weight="600" fill="var(--tone-ok-ink)">Adjacent (0 bp)</text>')
            elif guide_geom and guide_geom.get("ori_conflict"):
                s_l, s_r = guide_geom["strands"]
                svg.append(f'<text x="{d_x0 + dw/2:.1f}" y="{y_t2_top+42}" text-anchor="middle" font-size="10" font-weight="700" fill="var(--tone-warn-ink)">方向冲突 (L {esc(s_l)} / R {esc(s_r)})</text>')
        else:
            s_bp = max(0, ev_end - ev_start)
            svg.append(f'<rect x="{ds_x0:.4f}" y="{y_t2_top-1}" width="{max(3.5, ds_x1-ds_x0):.4f}" height="16" rx="3" fill="var(--gen-closed)" stroke="var(--ds-1)" stroke-width="1.2"><title>{esc(ev_full_lbl)} {_coord([ev_start, ev_end])} ({s_bp:,} bp)</title></rect>')
            dmid = min(pad_l + plot_w - 60, max(pad_l + 60, (ds_x0 + ds_x1) / 2))
            if not include_t3_in_main:
                svg.append(f'<text x="{dmid:.1f}" y="{y_t2_top+42}" text-anchor="middle" font-size="10.2" font-weight="700" fill="var(--tone-ok-ink)">{s_bp:,} bp 供体片段</text>')

        if dw >= 145:
            svg.append(f'<text x="{d_x0:.1f}" y="{y_t2_top+28}" font-size="9.5" fill="var(--text-muted)">{esc(l_coord)}</text>')
            svg.append(f'<text x="{d_x0 + dw:.1f}" y="{y_t2_top+28}" text-anchor="end" font-size="9.5" fill="var(--text-muted)">{esc(r_coord)}</text>')
        else:
            svg.append(f'<text x="{max(pad_l, d_x0 - 6):.1f}" y="{y_t2_top+28}" text-anchor="end" font-size="9.5" fill="var(--text-muted)">{esc(l_coord)}</text>')
            svg.append(f'<text x="{min(pad_l + plot_w, d_x0 + dw + 6):.1f}" y="{y_t2_top+28}" text-anchor="start" font-size="9.5" fill="var(--text-muted)">{esc(r_coord)}</text>')

    # --- Track 3 (Option A unified): Result q1/q2 at real proportion centered on junction ---
    if include_t3_in_main:
        left_flank_bp = max(0, a - qmin)
        right_flank_bp = max(0, qmax - b)
        out_w0 = max(0, oa - left_flank_bp)
        out_w1 = oa + after_bp + right_flank_bp
        if out_len:
            out_w1 = min(max(oa + after_bp, out_len), out_w1)
        out_span = max(1, out_w1 - out_w0)
        rw = min(plot_w, out_span * px_per_bp)
        # Center result around Track 1's junction midpoint
        j_mid_x = (lo + hi) / 2
        res_j_frac = (oa + after_bp / 2 - out_w0) / out_span
        r_x0 = max(pad_l, min(pad_l + plot_w - rw, j_mid_x - res_j_frac * rw))
        ba0, ba1 = _draw_result_track(
            svg, y_res=y_t3, r_x0=r_x0, rw=rw, after_label=after_label,
            after_span=after_span, after_bp=after_bp, before_bp=before_bp,
            out_w0=out_w0, out_w1=out_w1, out_parts=out_parts, colors=colors,
            flanks=flanks, evidence_role=evidence_role, source=source,
            is_direct_overlap=is_direct_overlap, pad_l=pad_l, plot_w=plot_w,
        )
        # ONLY for admitted Donor: subtle green insertion flow from Track 2 donor slice -> Track 3 result!
        if is_donor and source:
            vis_d_start, vis_d_end = max(dmin, ev_start), min(dmax, ev_end)
            ds_x0, ds_x1 = sorted((dx(vis_d_start), dx(vis_d_end)))
            svg.append(
                f'<path d="M{ds_x0:.2f} {y_t2_top+15}H{max(ds_x0+2.0, ds_x1):.2f}L{max(ba0+2.0, ba1):.2f} {y_t3-2}H{ba0:.2f}Z" '
                f'fill="var(--gen-closed)" opacity=".18"/>'
            )

    svg.append("</svg>")

    # --- Option B Automatic Scale Fallback: Compact Local Before -> After Strip inside SAME frame ---
    option_b_html = ""
    if use_option_b:
        flank_pad = max(8000, min(40000, max(before_bp, after_bp, 2500) * 2))
        lw0 = max(0, a - flank_pad)
        lw1 = min(max(b, in_len or b), b + flank_pad)
        low0 = max(0, oa - flank_pad)
        low1 = min(max(oa + after_bp, out_len or (oa + after_bp)), oa + after_bp + flank_pad)
        lw_span, low_span = max(1, lw1 - lw0), max(1, low1 - low0)
        sh_sp = max(lw_span, low_span)
        ltw = plot_w * (lw_span / sh_sp)
        ltx0 = pad_l + (plot_w - ltw) / 2
        lbw = plot_w * (low_span / sh_sp)
        lbx0 = pad_l + (plot_w - lbw) / 2

        def lmx(val, s0, sp, x0, w):
            return x0 + (max(s0, min(s0 + sp, val)) - s0) * w / max(1, sp)

        lsvg = [
            '<svg class="repair-zoom" viewBox="0 0 960 156" role="img" aria-label="Local zoom before and after / 局部放大对照">'
            '<defs><pattern id="cgat-gap-hatch-z" width="6" height="6" patternUnits="userSpaceOnUse" patternTransform="rotate(45)">'
            '<line x1="0" y1="0" x2="0" y2="6" stroke="var(--border-strong)" stroke-width="2"/></pattern></defs>',
            f'<text x="10" y="40" font-size="11" font-weight="700" fill="var(--text-primary)">{esc(prior_label)}</text>',
            f'<text x="{ltx0:.1f}" y="17" font-size="9.5" fill="var(--text-muted)">{lw0+1:,}</text>',
            f'<text x="{ltx0 + ltw:.1f}" y="17" text-anchor="end" font-size="9.5" fill="var(--text-muted)">{lw1:,}</text>',
            f'<rect x="{ltx0:.2f}" y="28" width="{max(4.0, ltw):.2f}" height="14" rx="3" fill="var(--surface-muted)" stroke="var(--border-default)"/>',
        ]
        if in_parts:
            for p in in_parts:
                ps, pe = max(lw0, p["start"]), min(lw1, p["end"])
                if ps >= pe:
                    continue
                px0, px1 = lmx(ps, lw0, lw_span, ltx0, ltw), lmx(pe, lw0, lw_span, ltx0, ltw)
                fill = colors.get(p.get("dataset"), "var(--ds-0)") if p.get("kind") == "source" else "url(#cgat-gap-hatch-z)"
                lsvg.append(f'<rect x="{px0:.2f}" y="28" width="{max(1.5, px1-px0):.2f}" height="14" rx="2" fill="{fill}" opacity=".82"/>')
        else:
            lta0, lta1 = lmx(a, lw0, lw_span, ltx0, ltw), lmx(b, lw0, lw_span, ltx0, ltw)
            if lta0 > ltx0 + 1:
                lsvg.append(f'<rect x="{ltx0:.2f}" y="28" width="{lta0-ltx0:.2f}" height="14" rx="2" fill="{flanks["l_col"]}" opacity=".75"/>')
            if ltx0 + ltw > lta1 + 1:
                lsvg.append(f'<rect x="{lta1:.2f}" y="28" width="{(ltx0+ltw)-lta1:.2f}" height="14" rx="2" fill="{flanks["r_col"]}" opacity=".75"/>')
        lta0, lta1 = lmx(a, lw0, lw_span, ltx0, ltw), lmx(b, lw0, lw_span, ltx0, ltw)
        lba0, lba1 = lmx(oa, low0, low_span, lbx0, lbw), lmx(oa + after_bp, low0, low_span, lbx0, lbw)
        lsvg.append(f'<path d="M{lta0:.2f} 44H{max(lta0+2.0, lta1):.2f}L{max(lba0+2.0, lba1):.2f} 102H{lba0:.2f}Z" fill="var(--gen-patch)" opacity=".14"/>')
        _draw_non_occluding_edit_bracket(
            lsvg, lta0, lta1, 28, 14,
            top_label_txt=_trim_bracket_label(before_bp, flanks),
            pad_l=pad_l, plot_w=plot_w,
            tip=f'{prior_label} {_coord(before_span)} ({before_bp:,} bp)',
        )
        _draw_result_track(
            lsvg, y_res=102, r_x0=lbx0, rw=lbw, after_label=after_label,
            after_span=after_span, after_bp=after_bp, before_bp=before_bp,
            out_w0=low0, out_w1=low1, out_parts=out_parts, colors=colors,
            flanks=flanks, evidence_role=evidence_role, source=source,
            is_direct_overlap=is_direct_overlap, pad_l=pad_l, plot_w=plot_w,
        )
        lsvg.append("</svg>")
        option_b_html = (
            '<div class="repair-zoom-div">'
            f'<span>{bi("局部放大对照（独立比例尺）", "Local zoom (independent scale)")}</span>'
            f'<small>{bi(f"窗口 ±{fmt_bp_short(flank_pad)} · 编辑区占比 {edit_fraction:.1%}", f"Window ±{fmt_bp_short(flank_pad)} · edit share {edit_fraction:.1%}")}</small>'
            '</div>'
            + "".join(lsvg)
        )

    # Single shared legend bar
    key_items = []
    if is_guide and guide_geom:
        key_items.append('<span class="legend-item"><i class="swatch" style="background:var(--brand);opacity:.85"></i>' + bi("左侧投影", "Left projection") + '</span>')
        key_items.append('<span class="legend-item"><i class="swatch" style="background:var(--ds-2);opacity:.85"></i>' + bi("右侧投影", "Right projection") + '</span>')
    else:
        key_items.append('<span class="legend-item"><i class="swatch" style="background:var(--brand);opacity:.85"></i>' + bi("核验锚点", "Verified anchors") + '</span>')
    key_items.append('<span class="legend-item"><i class="swatch" style="background:transparent;border:1.8px solid var(--gen-patch)"></i>' + bi("裁剪/替换范围", "Trimmed / replaced span") + '</span>')
    if is_guide:
        key_items.append('<span class="legend-item"><i class="swatch" style="background:var(--tone-info-bg);border:1.4px dashed var(--accent)"></i>' + bi("引导（仅定位，不写入）", "Guide (locate only)") + '</span>')
        if dual_sub:
            key_items.append('<span class="legend-item"><i class="swatch" style="background:var(--tone-warn-bg);border:1.4px dashed var(--gen-patch)"></i>' + bi("引导同源重叠", "Guide overlap") + '</span>')
    elif is_donor:
        key_items.append('<span class="legend-item"><i class="swatch" style="background:var(--gen-closed)"></i>' + bi("供体（写入结果）", "Donor (inserted)") + '</span>')
    if after_bp > 0 and not is_donor:
        key_items.append('<span class="legend-item"><i class="swatch is-orig-gap"></i>' + bi("占位 Gap (N)", "Placeholder Gap (N)") + '</span>')
    elif is_direct_overlap:
        key_items.append('<span class="legend-item"><i class="swatch" style="background:var(--gen-closed)"></i>' + bi("0 bp 无缝接合", "0 bp seamless join") + '</span>')

    if use_option_b:
        scale_note = '<span>' + bi("上：完整证据全景 · 下：局部放大对照（独立比例尺）", "Top: full evidence overview · Bottom: local zoom (independent scale)") + '</span>'
    elif clamped_q:
        scale_note = '<span>' + bi(f"三轨统一视图 · 聚焦 ±{fmt_bp_short(max_flank_view)}", f"Unified 3-track view · ±{fmt_bp_short(max_flank_view)} window") + '</span>'
    else:
        scale_note = '<span>' + (
            bi("三轨统一视图（等比例尺）", "Unified 3-track view (shared scale)")
            if use_shared
            else bi("三轨视图（证据轨独立比例尺）", "3-track view (independent evidence scale)")
        ) + '</span>'
    if rev:
        scale_note += ' · <span>' + bi("引导轨反向展示 (rev)", "Guide reversed for display (rev)") + '</span>'

    return (
        '<div class="story-plot-frame">'
        + "".join(svg)
        + option_b_html
        + f'<div class="story-plot-key"><div class="story-plot-key-items">{"".join(key_items)}</div><span>{scale_note}</span></div>'
        + '</div>'
    )


def _render_filter_composition(d):
    ranges = (
        [(ab, bi("保留", "Kept"), "--ds-1") for ab in d.get("kept", ())]
        + [(ab, bi("移除", "Removed") if d.get("applied") else bi("未采用移除", "Removal withheld"), "--gen-patch") for ab in d.get("removed", ())]
        + [(ab, bi("受保护", "Protected"), "--ds-2") for ab in d.get("protected", ())]
    )
    if not ranges:
        return ""
    scale = max((ab[1] for ab, _, _ in ranges), default=1)
    rows_html = "".join(
        f'<div class="repair-filter-row"><span><b>{text}</b> · <code>{_coord(ab)}</code> ({ab[1]-ab[0]:,} bp)</span>'
        f'<div class="repair-base"><span class="repair-part" style="left:{100*ab[0]/scale:.6g}%;width:{max(0.6, 100*(ab[1]-ab[0])/scale):.6g}%;background:var({color})"></span></div></div>'
        for ab, text, color in ranges
    )
    return f'<div class="story-plot-frame">{rows_html}</div>'


def _step_chain_label(d, idx):
    kind = d.get("kind")
    if kind == "refill":
        rn = d.get("round")
        return bi(f"步骤 {idx}：第 {rn} 轮供体回填" if rn else f"步骤 {idx}：供体回填", f"Step {idx}: Round {rn} donor refill" if rn else f"Step {idx}: Donor refill")
    if kind == "gap":
        return bi(f"步骤 {idx}：边界裁剪留 {d.get('bp', 0):,} N", f"Step {idx}: Trim to {d.get('bp', 0):,} N")
    if kind == "overlap":
        return bi(f"步骤 {idx}：重叠去重 ({d.get('bp', 0):,} bp)", f"Step {idx}: Direct overlap ({d.get('bp', 0):,} bp)")
    if kind == "remove":
        return bi(f"步骤 {idx}：移除冗余片段", f"Step {idx}: Remove redundant span")
    if kind == "filter":
        return bi(f"步骤 {idx}：片段筛选", f"Step {idx}: Component filter")
    return bi(f"步骤 {idx}：结构修正", f"Step {idx}: Structural step")


def structural_detail(
    d,
    step_idx=None,
    total_steps=1,
    *,
    in_parts=(),
    out_parts=(),
    in_len=0,
    out_len=0,
    after_span=None,
    colors=None,
    show_junction_box=True,
    flanks_shown_above=False,
    standalone=True,
):
    """Render one Step 2 structural history step (or filter inspection) with the unified 3-layer modal grammar."""
    kind = d["kind"]
    a0, b0 = d.get("before", [0, 0])
    before_bp = max(0, b0 - a0)
    anchors = d.get("anchors") or []
    guide = d.get("guide")
    source = d.get("source") if kind == "refill" else None
    guide_geom = _analyze_guide_geometry(anchors) if (guide and anchors) else None
    flanks = _extract_trim_and_flanks([a0, b0], in_parts, d, colors)

    if kind == "refill" and source:
        local_gap = d.get("local_before") or [a0, b0]
        local_edit = d.get("edit_before") or local_gap
        slice_bp = max(0, source["end"] - source["start"])
        step_after_bp = slice_bp
        eff_before = local_edit
        eff_after = after_span if (after_span is not None and total_steps == 1) else [local_edit[0], local_edit[0] + slice_bp]
        prior_lbl, after_lbl = "q1*", "q2"
        ev_role = "donor"
        plot_flanks = {
            **flanks,
            "orig_gap_span": list(local_gap),
            "orig_gap_bp": max(0, local_gap[1] - local_gap[0]),
            "trim_left_bp": max(0, local_gap[0] - local_edit[0]),
            "trim_right_bp": max(0, local_edit[1] - local_gap[1]),
            "trim_verified": (local_edit[0] <= local_gap[0] <= local_gap[1] <= local_edit[1]),
        }
    elif kind == "gap":
        step_after_bp = d.get("bp", 0)
        eff_before = [a0, b0]
        eff_after = after_span if (after_span is not None and total_steps == 1) else [a0, a0 + step_after_bp]
        prior_lbl = "q1"
        after_lbl = "q2" if (total_steps == 1 or step_idx == total_steps) else "q1*"
        ev_role = "guide" if (guide and anchors) else "none"
        plot_flanks = flanks
    elif kind == "overlap":
        step_after_bp = 0
        eff_before = [a0, b0]
        eff_after = after_span if (after_span is not None and total_steps == 1) else [a0, a0]
        prior_lbl = "q1"
        after_lbl = "q2" if (total_steps == 1 or step_idx == total_steps) else "q1*"
        ev_role = "guide" if (guide and anchors) else "none"
        plot_flanks = flanks
    elif kind == "remove":
        step_after_bp = 0
        eff_before = [a0, b0]
        eff_after = after_span if (after_span is not None and total_steps == 1) else [a0, a0]
        prior_lbl = "q1"
        after_lbl = "q2" if (total_steps == 1 or step_idx == total_steps) else "q1*"
        ev_role = "guide" if (guide and anchors) else "none"
        plot_flanks = flanks
    else:
        step_after_bp = 0
        eff_before = [a0, b0]
        eff_after = after_span or [a0, a0]
        prior_lbl, after_lbl = "q1", "q2"
        ev_role = "none"
        plot_flanks = flanks

    verdict = _build_verdict_and_facts(
        kind_hint=kind,
        action=d.get("action", ""),
        reason=d.get("reason", ""),
        before_span=[a0, b0],
        after_bp=step_after_bp,
        source=source,
        guide=guide,
        anchors=anchors,
        guide_geom=guide_geom,
        decision=d.get("decision"),
        detail=d,
        flanks=flanks,
        round_num=d.get("round"),
        working_before=d.get("edit_before") or d.get("local_before"),
        working_gap=d.get("local_before"),
        status=d.get("status", "accepted"),
    )

    body_parts = []
    if standalone:
        body_parts.append(verdict["banner"])
        if verdict["facts"] and not flanks_shown_above:
            body_parts.append(verdict["facts"])

    # Layer 2: Plot
    if kind == "filter":
        body_parts.append(_render_filter_composition(d))
    elif kind in ("refill", "gap", "overlap", "remove") and (show_junction_box or anchors or source):
        body_parts.append(
            _unified_repair_svg(
                before_span=eff_before,
                after_span=eff_after,
                after_bp=step_after_bp,
                prior_label=prior_lbl,
                after_label=after_lbl,
                in_len=in_len,
                out_len=out_len,
                in_parts=in_parts if prior_lbl == "q1" else (),
                out_parts=out_parts if (after_lbl == "q2" and (kind != "refill" or total_steps == 1)) else (),
                colors=colors,
                anchors=anchors,
                evidence_role=ev_role,
                source=source,
                guide=guide,
                guide_geom=guide_geom,
                flanks=plot_flanks,
                is_direct_overlap=(kind == "overlap"),
                same_rel=verdict["same_rel"],
                show_result_track=(total_steps == 1 or step_idx == total_steps or kind == "refill"),
            )
        )
    elif kind not in ("filter", "refill", "gap", "overlap", "remove"):
        body_parts.append(f'<p class="muted">{bi("记录事件：", "Recorded event: ")}<code>{esc(d.get("action", ""))}</code></p>')

    # Layer 3: Technical Audit Drawer (closed by default)
    ev_full = None
    if source:
        ev_full = f'{source["dataset"]} / {source["name"]} ({source["strand"]}) · {_coord([source["start"], source["end"]])} ({source["end"]-source["start"]:,} bp)'
    elif guide:
        g_strand = _guide_display_strand(anchors, guide_geom) if anchors else ""
        ev_full = f'{guide["dataset"]} / {guide["name"]}' + (f' ({g_strand})' if g_strand else "")
    working_c = None
    if kind == "refill":
        lg = d.get("local_before")
        le = d.get("edit_before") or lg
        if le:
            working_c = f"q1* {_coord(le)} ({le[1]-le[0]:,} bp)"
            if lg and lg != le:
                working_c += f" · Gap {_coord(lg)} ({lg[1]-lg[0]:,} bp)"
    audit_meta = {
        "prior": prior_lbl,
        "after": after_lbl,
        "before_coord": _coord([a0, b0]) if kind != "filter" else None,
        "before_bp": before_bp,
        "after_coord": _coord(eff_after) if kind != "filter" else None,
        "after_bp": step_after_bp,
        "working_coord": working_c,
        "evidence_full": ev_full,
        "comp_zh": flanks["comp_zh"],
        "comp_en": flanks["comp_en"],
        "action": d.get("action"),
        "reason": d.get("reason"),
    }
    bottom_lbl = source["name"] if source else (guide["name"] if guide else "Evidence")
    ev_card = _evidence_scorecard(
        anchors,
        decision=d.get("decision"),
        detail=d,
        is_guide=(ev_role == "guide"),
        guide_geom=guide_geom,
        top_label=prior_lbl,
        bottom_label=bottom_lbl,
        audit_meta=audit_meta,
    )
    if ev_card:
        body_parts.append(ev_card)

    if step_idx and total_steps > 1:
        step_tag = f'<span class="repair-step-badge">{step_idx}/{total_steps}</span>'
        step_title = _step_chain_label(d, step_idx)
        head_right = ""
        if source:
            head_right = f'{bi("供体：", "Donor: ")}<b>{esc(source["dataset"])}/{esc(source["name"])} ({esc(source["strand"])})</b>'
        elif guide:
            g_strand = _guide_display_strand(anchors, guide_geom) if anchors else "+"
            head_right = f'{bi("引导：", "Guide: ")}<b>{esc(guide["dataset"])}/{esc(guide["name"])} ({esc(g_strand)})</b>'
        r_html = f'<small class="muted">{head_right}</small>' if head_right else ""
        return (
            '<div class="repair-decision">'
            f'<div class="repair-decision-head"><strong>{step_tag}{step_title}</strong>{r_html}</div>'
            + "".join(body_parts)
            + '</div>'
        )
    return "".join(body_parts)


def _render_step1_modal(e, *, prior, after, in_len, out_len, in_parts, out_parts, colors):
    """Render a complete 3-layer modal for one Step 1 (04 Local Repair) event."""
    src = e.get("source")
    guide = e.get("guide")
    anchors = e.get("anchors") or []
    detail = e.get("detail") or {}
    decision = e.get("decision") or {}
    before_span = e["before"]
    after_span = e["after"]
    before_bp = max(0, before_span[1] - before_span[0])
    after_bp = _effective_after_bp(e)
    is_direct_ov = bool(detail.get("direct_overlap_bp") or e.get("reason") == "direct_source_overlap_keep_left_trim_right")
    ev_role = "donor" if src else ("guide" if (guide and anchors) else "none")
    guide_geom = _analyze_guide_geometry(anchors) if ev_role == "guide" else None
    flanks = _extract_trim_and_flanks(before_span, in_parts, detail, colors)

    verdict = _build_verdict_and_facts(
        kind_hint="patch" if src else ("overlap" if is_direct_ov else ("gap" if after_bp > 0 else "remove")),
        action=e.get("action", ""),
        reason=e.get("reason", ""),
        before_span=before_span,
        after_bp=after_bp,
        source=src,
        guide=guide,
        anchors=anchors,
        guide_geom=guide_geom,
        decision=decision,
        detail=detail,
        flanks=flanks,
        status="accepted",
    )

    plot_html = _unified_repair_svg(
        before_span=before_span,
        after_span=after_span,
        after_bp=after_bp,
        prior_label=prior,
        after_label=after,
        in_len=in_len,
        out_len=out_len,
        in_parts=in_parts,
        out_parts=out_parts,
        colors=colors,
        anchors=anchors,
        evidence_role=ev_role,
        source=src,
        guide=guide,
        guide_geom=guide_geom,
        flanks=flanks,
        is_direct_overlap=is_direct_ov,
        same_rel=verdict["same_rel"],
        show_result_track=True,
    )

    ev_full = None
    if src:
        ev_full = f'{src["dataset"]} / {src["name"]} ({src["strand"]}) · {_coord([src["start"], src["end"]])} ({src["end"]-src["start"]:,} bp)'
    elif guide:
        g_strand = _guide_display_strand(anchors, guide_geom) if anchors else ""
        ev_full = f'{guide["dataset"]} / {guide["name"]}' + (f' ({g_strand})' if g_strand else "")

    audit_meta = {
        "prior": prior,
        "after": after,
        "before_coord": _coord(before_span),
        "before_bp": before_bp,
        "after_coord": _coord(after_span),
        "after_bp": after_bp,
        "evidence_full": ev_full,
        "comp_zh": flanks["comp_zh"],
        "comp_en": flanks["comp_en"],
        "action": e.get("action"),
        "reason": e.get("reason"),
    }
    bottom_lbl = src["name"] if src else (guide["name"] if guide else "Evidence")
    audit_html = _evidence_scorecard(
        anchors,
        decision=decision,
        detail=detail,
        is_guide=(ev_role == "guide"),
        guide_geom=guide_geom,
        top_label=prior,
        bottom_label=bottom_lbl,
        audit_meta=audit_meta,
    )
    return verdict["banner"] + verdict["facts"] + plot_html + audit_html, verdict["status_zh"], verdict["status_en"]


def _render_step2_modal(e, *, prior, after, in_len, out_len, in_parts, out_parts, colors):
    """Render a complete 3-layer modal for one Step 2 (05 Structural Repair) event (single-step OR multi-step history)."""
    hist = e.get("history") or []
    if len(hist) == 1:
        d0 = hist[0]
        body = structural_detail(
            d0,
            1,
            1,
            in_parts=in_parts,
            out_parts=out_parts,
            in_len=in_len,
            out_len=out_len,
            after_span=e.get("after"),
            colors=colors,
            show_junction_box=True,
            standalone=True,
        )
        # Extract concise status for title
        v0 = _build_verdict_and_facts(
            kind_hint=d0["kind"],
            action=d0.get("action", ""),
            reason=d0.get("reason", ""),
            before_span=d0.get("before", e["before"]),
            after_bp=_effective_after_bp(e) if d0["kind"] != "refill" else max(0, (d0.get("source") or {}).get("end", 0) - (d0.get("source") or {}).get("start", 0)),
            source=d0.get("source") if d0["kind"] == "refill" else None,
            guide=d0.get("guide"),
            anchors=d0.get("anchors") or (),
            detail=d0,
            status=d0.get("status", "accepted"),
        )
        return body, v0["status_zh"], v0["status_en"]

    # Multi-step history (e.g., Step 1 boundary trim superseded by Step 2 donor refill):
    # Top banner summarizes FINAL outcome first, followed by concise step chain and per-step cards on exact axes.
    final_d = hist[-1]
    final_src = final_d.get("source") if final_d.get("kind") == "refill" else None
    final_after_bp = (
        max(0, final_src["end"] - final_src["start"])
        if final_src
        else _effective_after_bp(e)
    )
    flanks_top = _extract_trim_and_flanks(e["before"], in_parts, final_d, colors)
    top_v = _build_verdict_and_facts(
        kind_hint=final_d["kind"],
        action=final_d.get("action", ""),
        reason=final_d.get("reason", ""),
        before_span=e["before"],
        after_bp=final_after_bp,
        source=final_src,
        guide=final_d.get("guide"),
        anchors=final_d.get("anchors") or (),
        guide_geom=_analyze_guide_geometry(final_d.get("anchors") or ()) if (final_d.get("guide") and final_d.get("anchors")) else None,
        decision=final_d.get("decision"),
        detail=final_d,
        flanks=flanks_top,
        round_num=final_d.get("round"),
        working_before=final_d.get("edit_before") or final_d.get("local_before"),
        working_gap=final_d.get("local_before"),
        status=final_d.get("status", "accepted"),
    )
    chain_pills = []
    for idx, d in enumerate(hist, 1):
        if idx > 1:
            chain_pills.append('<span class="repair-step-arrow">→</span>')
        cls = "repair-step-pill is-final" if idx == len(hist) else "repair-step-pill"
        chain_pills.append(f'<span class="{cls}">{_step_chain_label(d, idx)}</span>')
    chain_html = (
        '<div class="repair-step-chain">'
        f'<span>{bi("执行链：", "Step chain:")}</span>'
        + "".join(chain_pills)
        + '</div>'
    )
    step_cards = [
        structural_detail(
            d,
            idx,
            len(hist),
            in_parts=in_parts if idx == 1 else (),
            out_parts=out_parts if idx == len(hist) else (),
            in_len=in_len,
            out_len=out_len,
            after_span=e.get("after") if idx == len(hist) else None,
            colors=colors,
            show_junction_box=True,
            flanks_shown_above=True,
            standalone=(idx < len(hist)),
        )
        for idx, d in enumerate(hist, 1)
    ]
    return top_v["banner"] + top_v["facts"] + chain_html + "".join(step_cards), top_v["status_zh"], top_v["status_en"]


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
            chip_title = esc(f"{chrom} · {prior} {span}")
            if not e.get("whole_chr"):
                rail.append(f'<span class="repair-part is-site" style="left:{100*a/domain:.8g}%;width:{100*max(1, b-a)/domain:.8g}%"></span>')
                hits.append(f'<button type="button" class="repair-locus" style="left:{pos:.8g}%" data-story-open="{target}" title="{chip_title}" aria-label="{chip_title}">◆</button>')
            src = e["source"]
            ev_detail = e.get("detail")
            badge_html = f'{esc(src["dataset"])}/{esc(src["name"])} ({esc(src["strand"])})' if src else _human_action(e["action"], ev_detail)
            badge_plain = f"{src['dataset']} / {src['name']} ({src['strand']})" if src else ACTION_LABELS.get(e["action"], (e["action"], e["action"]))[0]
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
                f'style="left:{left:.8g}%;top:{lane*1.95}rem" title="{chip_title} · {esc(badge_plain)}">'
                f'{mini}<span class="repair-chip-txt">{badge_html}</span></button>'
            )
            if not structural:
                modal_html, st_zh, st_en = _render_step1_modal(
                    e,
                    prior=prior,
                    after=after,
                    in_len=length,
                    out_len=out_len,
                    in_parts=in_parts,
                    out_parts=out_parts,
                    colors=colors,
                )
            else:
                modal_html, st_zh, st_en = _render_step2_modal(
                    e,
                    prior=prior,
                    after=after,
                    in_len=length,
                    out_len=out_len,
                    in_parts=in_parts,
                    out_parts=out_parts,
                    colors=colors,
                )
            title_zh = esc(f"{chrom} · {zh} {prior} → {after} · {st_zh}")
            title_en = esc(f"{chrom} · {en} {prior} → {after} · {st_en}")
            templates.append(
                f'<template id="{target}" data-title="{title_en}" data-title-zh="{title_zh}" data-title-en="{title_en}">{modal_html}</template>'
            )
        for d in r.get("inspections", []):
            target = f"step2-inspect-{len(templates)}"
            text = bi("查看筛选依据", "Filter decision")
            local.append(f'<button type="button" class="repair-chip" data-story-open="{target}" style="left:0;top:{nlanes*1.95}rem"><span class="repair-chip-txt">{text}</span></button>')
            nlanes += 1
            f_zh = esc(f"{chrom} · 片段筛选")
            f_en = esc(f"{chrom} · Component Filter")
            templates.append(
                f'<template id="{target}" data-title="{f_en}" data-title-zh="{f_zh}" data-title-en="{f_en}">{structural_detail(d)}</template>'
            )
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
