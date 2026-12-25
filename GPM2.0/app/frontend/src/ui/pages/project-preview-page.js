import { previewLabels } from "../i18n/index.js";
import { markerFields, markerVisibilityAttrs, renderPreviewMarkerToggleButtons } from "./assembly/end-marker-projection.js";
import { projectPreviewSession, toggleProjectPreviewChromosome, setProjectPreviewExpandedAll } from "./project-preview-session.js";
import { cardHasGaps, filterPreviewCards, getPreviewFilterState, setPreviewFilterState } from "./project-overview-sections.js";
import {planPreviewSourceDelta,mergePreviewSourceDelta} from "./project-preview-source-delta.js";
import { projectPreviewDisplayCards, syncProjectPreviewCards, syncProjectPreviewSources } from "./project-preview-layout.js";
import { formatProjectPreviewBp as bpLabel } from "./project-preview-presentation.js";
import { syncPreviewExportActions } from "./project-preview-image-export.js";
import { resolveContigColorTokens } from "./assembly/contig-colors.js";
import { getDenovoColorMode } from "../../services/app-settings.js";
import { prefersReducedMotion } from "../shell/app-motion.js";
import { createProjectPreviewViewport } from "./project-preview-viewport.js";
import { previewSemanticSignature, previewMutationStamp } from "../../services/preview-content-events.js";
import { getProjectPreviewCache, putProjectPreviewCache } from "../../services/workflow-api.js";
import { PREVIEW_MODEL_VERSION, previewSession, rememberPreviewEntry, previewLocalSignatures,
  pathSignatures, previewOverrideSignature, previewStateIsApplicable, compactPreviewInputs, previewPaletteKey,
  previewPathParents, affectedPreviewChromosomes, persistentPreviewPayload, isPreviewSnapshot,
  markPreviewDom, restoreProjectPreviewDom } from "./project-preview-cache.js";
import { getMessages } from "../i18n/index.js";
import { getGrtProjectView, getProjectAssemblyViewState, getProjectOverviewSources, listChrViewCtgs,
  listPhasedChrTracks, listProjectChromosomes } from "../../services/workflow-api.js";
import { normalizeGrtProjectView } from "./assembly/grt-state.js";
import { canonicalizeFinalPathOverallLengths, normalizeFinalPathByChr,
  resolveFinalPathSegmentDisplayName } from "./assembly/final-path-state.js";
import { formatContigDisplayName } from "./assembly/contig-name.js";
import { buildProjectPreviewModel, previewProjectKey, requestPreviewChromosome } from "./project-preview-state.js";

const requests = new WeakMap();
const BOUND = Symbol("projectPreviewBound");
const previewCardAnimations = new WeakMap();

function cancelPreviewCardAnimation(details) {
  const prev = previewCardAnimations.get(details);
  if (!prev) return;
  previewCardAnimations.delete(details);
  try { prev.cancel?.(); } catch {}
}

function setPreviewCardExpandedVisual(card, expanded, { animate = false, onExpandBeforeMeasure = null, onAfterFinish = null } = {}) {
  const refWrap = card?.querySelector?.(".project-preview-reference-row");
  const details = card?.querySelector?.(".project-preview-details");
  const toggleBtn = card?.querySelector?.("[data-preview-toggle]");
  const chevron = card?.querySelector?.(".project-preview-chevron");
  const panels = [refWrap, details].filter(Boolean);
  for (const panel of panels) cancelPreviewCardAnimation(panel);
  const view = card?.ownerDocument?.defaultView || globalThis.window;
  const canAnimate = animate && panels.length > 0 && !prefersReducedMotion(view) && panels.every(panel => typeof panel.animate === "function");

  if (expanded) {
    card.dataset.previewExpanded = "true";
    toggleBtn?.setAttribute?.("aria-expanded", "true");
    if (chevron) chevron.textContent = "▾";
    for (const panel of panels) panel.hidden = false;
    onExpandBeforeMeasure?.();
    if (!canAnimate) {
      onAfterFinish?.();
      return;
    }
    const targets = panels.map(panel => ({ panel, height: Number(panel.scrollHeight || 0) })).filter(item => item.height > 0);
    if (!targets.length) {
      onAfterFinish?.();
      return;
    }
    let remaining = targets.length;
    const handleDone = (panel, anim, notify) => {
      if (previewCardAnimations.get(panel) === anim) previewCardAnimations.delete(panel);
      panel.style.overflow = "";
      if (notify && --remaining === 0) onAfterFinish?.();
    };
    for (const { panel, height } of targets) {
      panel.style.overflow = "hidden";
      let anim = null;
      try {
        anim = panel.animate(
          [
            { height: "0px", opacity: 0, transform: "translate3d(0, -4px, 0)" },
            { height: `${height}px`, opacity: 1, transform: "translate3d(0, 0, 0)" },
          ],
          { duration: 220, easing: "cubic-bezier(0.22, 1, 0.36, 1)", fill: "none" },
        );
      } catch {
        panel.style.overflow = "";
        if (--remaining === 0) onAfterFinish?.();
        continue;
      }
      previewCardAnimations.set(panel, anim);
      anim.addEventListener?.("finish", () => handleDone(panel, anim, true), { once: true });
      anim.addEventListener?.("cancel", () => handleDone(panel, anim, false), { once: true });
    }
    return;
  }

  const starts = canAnimate
    ? panels.map(panel => ({ panel, height: Number(panel.getBoundingClientRect?.().height || panel.scrollHeight || 0) })).filter(item => item.height > 0)
    : [];
  toggleBtn?.setAttribute?.("aria-expanded", "false");
  if (chevron) chevron.textContent = "▸";
  if (!canAnimate || !starts.length) {
    card.dataset.previewExpanded = "false";
    for (const panel of panels) panel.hidden = true;
    onAfterFinish?.();
    return;
  }
  let remaining = starts.length;
  const finishCollapse = (panel, anim, commit) => {
    if (previewCardAnimations.get(panel) === anim) previewCardAnimations.delete(panel);
    panel.style.overflow = "";
    if (!commit) return;
    panel.hidden = true;
    if (--remaining === 0) {
      for (const p of panels) p.hidden = true;
      card.dataset.previewExpanded = "false";
      onAfterFinish?.();
    }
  };
  for (const { panel, height } of starts) {
    panel.style.overflow = "hidden";
    let anim = null;
    try {
      anim = panel.animate(
        [
          { height: `${height}px`, opacity: 1, transform: "translate3d(0, 0, 0)" },
          { height: "0px", opacity: 0, transform: "translate3d(0, -4px, 0)" },
        ],
        { duration: 190, easing: "cubic-bezier(0.22, 1, 0.36, 1)", fill: "none" },
      );
    } catch {
      panel.style.overflow = "";
      panel.hidden = true;
      if (--remaining === 0) {
        card.dataset.previewExpanded = "false";
        onAfterFinish?.();
      }
      continue;
    }
    previewCardAnimations.set(panel, anim);
    anim.addEventListener?.("finish", () => finishCollapse(panel, anim, true), { once: true });
    anim.addEventListener?.("cancel", () => finishCollapse(panel, anim, false), { once: true });
  }
}
const nodeModels = new WeakMap();
function syncPreviewGeometry(host) {
  if (host[BOUND]?.viewport) host[BOUND].viewport.refresh();
  else syncProjectPreviewCards([...(host.querySelectorAll?.("[data-preview-chr]") || [])]
    .filter(node => node.dataset.previewMounted !== "false")
    .map(node => [node, nodeModels.get(node)]).filter(([, card]) => card));
}
const isPreviewRoute = state => ["importer", "projectExport", "projectPreview"].includes(state.activeRoute);
const html = value => String(value ?? "").replaceAll("&", "&amp;").replaceAll("<", "&lt;")
  .replaceAll(">", "&gt;").replaceAll('"', "&quot;");
const number = value => Number(value).toLocaleString("en-US");
const percent = value => Math.max(0, Math.min(100, value)).toFixed(5);

function partTitle(part, labels) {
  if (part.gap) return `${labels.gap}: ${number(part.length)} bp`;
  const source = part.source;
  if (source) {
    const displayName = formatContigDisplayName({
      datasetName: source.datasetName || labels.unknown,
      ctgName: source.contigName,
    });
    return `${displayName}: ${number(source.start)}–${number(source.end)} (${source.orient})`;
  }
  return resolveFinalPathSegmentDisplayName(part.segment);
}

function resolvePreviewTrackSlot(track, trackIndex = 0) {
  if (Number.isSafeInteger(track?.datasetSlot) && track.datasetSlot >= 0) {
    return track.datasetSlot;
  }
  return track?.role === "primary" ? 0 : Math.max(1, trackIndex);
}

function resolvePreviewPartSlot(part, tracks = []) {
  if (!part || part.gap || part.role === "ref") return null;
  if (Number.isSafeInteger(part.datasetSlot) && part.datasetSlot >= 0) {
    return part.datasetSlot;
  }
  const dsId = Number(part.datasetId || part.segment?.datasetId || 0);
  if (dsId > 0) {
    const matchedIndex = tracks.findIndex(track => Number(track?.datasetId || 0) === dsId);
    if (matchedIndex >= 0) return resolvePreviewTrackSlot(tracks[matchedIndex], matchedIndex);
  }
  const dsName = String(part.source?.datasetName || part.segment?.datasetName || "").trim().toLowerCase();
  if (dsName) {
    const matchedIndex = tracks.findIndex(track => String(track?.name || "").trim().toLowerCase() === dsName);
    if (matchedIndex >= 0) return resolvePreviewTrackSlot(tracks[matchedIndex], matchedIndex);
  }
  return part.role === "primary" ? 0 : 1;
}

function renderHighlight(patch, length, labels, tracks = []) {
  if (!(length > 0) || patch.end <= patch.start) return "";
  const tokens = resolveContigColorTokens({
    role: patch.part.role,
    datasetSlot: resolvePreviewPartSlot(patch.part, tracks),
  });
  return `<span class="project-preview-used" style="left:${percent(patch.start / length * 100)}%;width:${percent((patch.end - patch.start) / length * 100)}%;--source-color:${tokens.stroke}" data-app-tooltip="${html(`${labels.used}: ${partTitle(patch.part, labels)}`)}"></span>`;
}

function previewMarkTooltip(mark, context, labels) {
  const kindLabel = mark.kind === "tel"
    ? (labels?.telomereMark || "Tel")
    : (labels?.centromereMark || "Cen");
  const markLength = Math.max(0, Number(mark.end) - Number(mark.start));
  const lines = [kindLabel];
  if (context?.part) {
    const { part, pathName } = context;
    const axisName = pathName || "Final Path";
    const pathStart = Math.max(1, Number(part.start || 0) + Number(mark.start) + 1);
    const pathEnd = Math.max(pathStart, Number(part.start || 0) + Number(mark.end));
    const op = part.segment?.refinement?.operation;
    if (mark.kind === "tel" && (op === "prepend_tel" || op === "append_tel") && markLength <= 1) {
      lines.push(`${axisName}: ${number(pathStart)} bp`);
    } else {
      lines.push(`${axisName}: ${number(pathStart)}–${number(pathEnd)} (${number(markLength)} bp)`);
    }
    if (part.source?.contigName) {
      const sourceDisplayName = formatContigDisplayName({
        datasetName: part.source.datasetName,
        ctgName: part.source.contigName,
      });
      lines.push(`${labels?.source || "Source"}: ${sourceDisplayName}`);
    }
  } else if (context?.item) {
    const { item, track } = context;
    const ctgStart = item.reverse
      ? Math.max(1, Number(item.length || 0) - Number(mark.end) + 1)
      : Math.max(1, Number(mark.start) + 1);
    const ctgEnd = item.reverse
      ? Math.max(ctgStart, Number(item.length || 0) - Number(mark.start))
      : Math.max(ctgStart, Number(mark.end));
    const itemDisplayName = formatContigDisplayName({
      datasetName: item.datasetName || track?.name,
      ctgName: item.name,
    });
    lines.push(`${itemDisplayName}: ${number(ctgStart)}–${number(ctgEnd)} (${number(markLength)} bp)`);
  } else if (context?.reference) {
    const { reference, chrName, refLength } = context;
    const refStart = reference.reverse
      ? Math.max(1, Number(refLength || 0) - Number(mark.end) + 1)
      : Math.max(1, Number(mark.start) + 1);
    const refEnd = reference.reverse
      ? Math.max(refStart, Number(refLength || 0) - Number(mark.start))
      : Math.max(refStart, Number(mark.end));
    const refDisplayName = chrName ? `Ref (${chrName})` : "Ref";
    lines.push(`${refDisplayName}: ${number(refStart)}–${number(refEnd)} (${number(markLength)} bp)`);
  }
  return lines.filter(Boolean).join("\n");
}

function previewMarkHtml(marks, length, offset = 0, context = null, labels = null) {
  return (marks || []).map(mark => `<i data-preview-mark="${html(mark.kind)}" data-app-tooltip="${html(previewMarkTooltip(mark, context, labels))}" style="left:${percent((mark.start-offset)/length*100)}%;width:${percent((mark.end-mark.start)/length*100)}%"></i>`).join("");
}

function renderContig(item, track, trackIndex, domain, labels, tracks = []) {
  // Initial markup retains complete source bodies. Once measured, source
  // intervals follow the Final Path display through syncPreviewGeometry.
  const sourceStart = item.start;
  const sourceEnd = item.start + item.length;
  const visibleStart = domain ? Math.max(domain.start, sourceStart) : sourceStart;
  const visibleEnd = domain ? Math.min(domain.end, sourceEnd) : sourceEnd;
  if (visibleEnd <= visibleStart) return "";
  const clipped = domain ? visibleStart - item.start : 0;
  const visibleLength = visibleEnd - visibleStart;
  const start = domain ? (visibleStart - domain.start) / (domain.end - domain.start) * 100 : 0;
  const width = domain ? visibleLength / (domain.end - domain.start) * 100 : 100;
  const displayName = formatContigDisplayName({
    datasetName: item.datasetName || track?.name,
    ctgName: item.name,
  });
  const title = [displayName, `${labels.length}: ${number(item.length)} bp`,
    item.highlights.length ? `${labels.used}: ${item.highlights.map(patch => partTitle(patch.part, labels)).join("; ")}` : ""].filter(Boolean).join("\n");
  const tokens = resolveContigColorTokens({
    role: track.role,
    datasetSlot: resolvePreviewTrackSlot(track, trackIndex),
  });
  return `<span class="project-preview-contig${item.highlights.length ? " is-adopted" : " is-context"}" data-preview-source-length="${item.length}" style="left:${percent(start)}%;width:${percent(width)}%;top:2px;background:${tokens.fill};border-color:${tokens.stroke};--preview-source-stroke:${tokens.stroke};color:${tokens.text}" data-app-tooltip="${html(title)}">
    ${previewMarkHtml(item.marks, visibleLength, clipped, { item, track }, labels)}
    ${item.highlights.map(patch => renderHighlight({ ...patch, start: Math.max(0, patch.start - clipped), end: Math.min(visibleLength, patch.end - clipped) }, visibleLength, labels, tracks)).join("")}
    ${item.highlights.length ? `<span class="project-preview-contig-label" data-preview-source-fit-label="1">${html(displayName)}${(item.displayOrient || (item.reverse ? "-" : "+")) === "-" ? " (−)" : ""}</span>` : ""}
  </span>`;
}


function renderReference(card, labels) {
  const { domain } = card;
  const reference = card.reference || { start: 0, reverse: false };
  const refStart = Math.max(domain.start, reference.start), refEnd = Math.min(domain.end, reference.start + card.refLength);
  const visibleLength = Math.max(1, refEnd - refStart);
  const visibleStartLocal = refStart - reference.start;
  const visibleEndLocal = refEnd - reference.start;
  const refPatches = card.refHighlights.map(patch => ({ ...patch,
    start: reference.reverse ? card.refLength - patch.end : patch.start,
    end: reference.reverse ? card.refLength - patch.start : patch.end }));
  const refMarksMarkup = refEnd > refStart && Array.isArray(reference.marks) && reference.marks.length
    ? reference.marks
      .filter(mark => mark.end > visibleStartLocal && mark.start < visibleEndLocal)
      .map(mark => {
        const clippedStart = Math.max(visibleStartLocal, mark.start);
        const clippedEnd = Math.min(visibleEndLocal, mark.end);
        return `<i data-preview-mark="${html(mark.kind)}" data-app-tooltip="${html(previewMarkTooltip(mark, { reference, chrName: card.chrName, refLength: card.refLength }, labels))}" style="left:${percent((clippedStart - visibleStartLocal) / visibleLength * 100)}%;width:${percent((clippedEnd - clippedStart) / visibleLength * 100)}%"></i>`;
      })
      .join("")
    : "";
  return card.hasReference ? `<div class="project-preview-row"><span class="project-preview-track-label">Ref</span>
    <span class="project-preview-plot" style="height:18px"><span class="project-preview-reference" style="left:${percent((refStart - domain.start) / (domain.end - domain.start) * 100)}%;width:${percent(Math.max(0, refEnd - refStart) / (domain.end - domain.start) * 100)}%" data-app-tooltip="${html(`${labels.referenceHint}: ${card.chrName}\n${labels.length}: ${number(card.refLength)} bp`)}">
      ${refMarksMarkup}
      ${refPatches.map(patch => {
        const start = Math.max(refStart, reference.start + patch.start);
        const end = Math.min(refEnd, reference.start + patch.end);
        const length = Math.max(1, refEnd - refStart);
        const patchTokens = resolveContigColorTokens({
          role: patch.part.role,
          datasetSlot: resolvePreviewPartSlot(patch.part, card.tracks),
        });
        return `<span class="project-preview-used" data-preview-reference-highlight-start="${patch.start}" data-preview-reference-highlight-end="${patch.end}" style="left:${percent((start - refStart) / length * 100)}%;width:${percent(Math.max(0, end - start) / length * 100)}%;--source-color:${patchTokens.stroke}" data-app-tooltip="${html(`${labels.used}: ${partTitle(patch.part, labels)}`)}"></span>`;
      }).join("")}
    </span></span></div>` : "";
}

export function renderProjectPreviewCard(card, labels, details = true, expanded = true) {
  const { domain } = card;
  const ref = renderReference(card, labels);
  const rows = card.tracks.map((track, trackIndex) => {
    const trackTokens = resolveContigColorTokens({
      role: track.role,
      datasetSlot: resolvePreviewTrackSlot(track, trackIndex),
    });
    return `<div class="project-preview-row"><span class="project-preview-track-label" data-app-tooltip="${html(track.name || labels.unknown)}" data-app-tooltip-overflow><span class="project-preview-dataset-dot" style="background:${trackTokens.stroke}"></span>${html(track.name || labels.unknown)}</span>
    <div class="project-preview-source-plots">
      ${track.positioned.length ? `<span class="project-preview-plot" style="height:20px">${details ? track.positioned.map(item => renderContig(item, track, trackIndex, domain, labels, card.tracks)).join("") : ""}</span>` : ""}
      ${!track.positioned.length ? `<span class="project-preview-empty-track">—</span>` : ""}

    </div></div>`;
  }).join("");
  const paths = card.paths.map(path => path.parts.length ? `<div class="project-preview-path" data-preview-path="${html(path.name)}">
    <div class="project-preview-row"><span class="project-preview-track-label project-preview-final-label" data-app-tooltip="${html(path.name)}" data-app-tooltip-overflow="small">Final Path${path.name !== card.chrName ? `<small>${html(path.name)}</small>` : ""}</span>
      <span class="project-preview-plot project-preview-final-plot" data-final-path-strip="1" data-final-path-name="${html(path.name)}" data-final-path-domain="${domain.end - domain.start}"${path.name !== card.chrName ? ` data-app-tooltip="${html(path.name)}"` : ""} data-preview-linear="1" data-preview-domain-start="${domain.start}" style="height:20px">${(details ? path.parts : []).map(part => {
        const partTokens = part.gap ? null : resolveContigColorTokens({
          role: part.role,
          datasetSlot: resolvePreviewPartSlot(part, card.tracks),
        });
        return `<span class="project-preview-final-part${part.gap ? " is-gap" : ""}" data-final-path-segment="1" data-final-path-kind="${part.gap ? "gap" : "ctg"}" data-final-path-length="${part.length}" style="left:${percent((part.start - (expanded ? domain.start : 0)) / (domain.end - domain.start) * 100)}%;width:${percent(part.length / (domain.end - domain.start) * 100)}%;background:${part.gap ? "var(--gap-marker-fill, #ffffff)" : partTokens.fill};border-color:${part.gap ? "var(--border-strong)" : partTokens.stroke};color:${part.gap ? "var(--gap-marker-text, #1b1b1b)" : partTokens.text}" data-app-tooltip="${html(`${partTitle(part, labels)}\n${labels.length}: ${number(part.length)} bp`)}">${previewMarkHtml(part.marks, part.length, 0, { part, pathName: path.name }, labels)}<span data-final-path-fit-label>${html(part.gap ? "" : resolveFinalPathSegmentDisplayName(part.segment))}${!part.gap && (part.source?.orient === "-" || part.segment.orient === "-") ? " (−)" : ""}</span></span>`;
      }).join("")}</span>
    </div></div>` : `<div class="project-preview-row"><span class="project-preview-track-label project-preview-final-label">Final Path${path.name !== card.chrName ? `<small>${html(path.name)}</small>` : ""}</span><span class="project-preview-empty-track">${html(labels.noPath)}</span></div>`).join("");
  const pathSummary = card.paths.filter(path => path.parts.length).map(path => bpLabel(path.length)).join(" / ");
  const summary = [card.hasReference ? `Ref ${bpLabel(card.refLength)}` : "", pathSummary ? `Final Path ${pathSummary}` : ""].filter(Boolean).join(" · ");
  return `<article class="project-preview-card" data-preview-chr="${html(card.chrName)}" data-preview-mounted="${details}" data-preview-expanded="${expanded}" data-preview-path-count="${Math.max(1, card.paths.length)}" style="--preview-path-count:${Math.max(1, card.paths.length)}" aria-label="${html(card.chrName)}">
    <div class="project-preview-card-heading"><button type="button" class="project-preview-card-header" data-preview-toggle aria-expanded="${expanded}" aria-controls="preview-details-${encodeURIComponent(card.chrName)}" aria-label="${html(card.chrName)}"><span class="project-preview-chevron" aria-hidden="true">${expanded ? "▾" : "▸"}</span><span class="project-preview-chr-name" data-app-tooltip="${html(card.chrName)}" data-app-tooltip-overflow>${html(card.chrName)}</span><span class="project-preview-card-summary">${html(summary)}</span></button><button type="button" class="project-preview-open" data-preview-open aria-label="${html(`${card.chrName} · ${labels.open}`)}">${html(labels.open)} →</button></div>
    ${ref ? `<div class="project-preview-reference-row" ${expanded ? "" : "hidden"}>${ref}</div>` : ""}
    <div class="project-preview-paths">${paths || `<div class="project-preview-row"><span class="project-preview-track-label project-preview-final-label">Final Path</span><span class="project-preview-empty-track">${html(labels.noPath)}</span></div>`}</div>
    <div class="project-preview-details" id="preview-details-${encodeURIComponent(card.chrName)}" ${expanded ? "" : "hidden"}>
      ${rows}
      ${card.unresolvedCount ? `<span class="project-preview-warning">${html(labels.unresolved)} (${card.unresolvedCount})</span>` : ""}
    </div>
  </article>`;
}

function mountCardDetails(node, card, labels) {
  const wrapper = node.ownerDocument.createElement("div");
  wrapper.innerHTML = renderProjectPreviewCard(card, labels);
  const selector = ".project-preview-source-plots .project-preview-plot, .project-preview-final-plot";
  const rendered = [...wrapper.querySelectorAll(selector)];
  [...node.querySelectorAll(selector)].forEach((plot, index) => {
    const range = node.ownerDocument.createRange();
    range.selectNodeContents(rendered[index]);
    plot.replaceChildren(range.extractContents());
  });
  node.dataset.previewMounted = "true";
}

function unmountCardDetails(node) {
  for (const plot of node.querySelectorAll(".project-preview-source-plots .project-preview-plot, .project-preview-final-plot")) {
    plot.replaceChildren();
  }
  node.dataset.previewMounted = "false";
}

export function renderProjectPreviewCount(state) {
  const preview = state.projectPreview;
  return previewStateIsApplicable(state) && !preview.loading && !preview.error && Array.isArray(preview.cards)
    ? `<span class="project-section-count"><span aria-hidden="true">·</span>${html(preview.cards.length.toLocaleString(state.locale === "en" ? "en-US" : "zh-CN"))}</span>` : "";
}
function syncProjectPreviewCount(host, state) {
  const target = (host?.closest?.("[data-overview-project]") || host)?.querySelector?.("[data-preview-count]");
  if (target) target.innerHTML = renderProjectPreviewCount(state);
}

const PREVIEW_SEARCH_MIN_CARDS = 6;

export function renderProjectPreviewControls(state) {
  const key = previewProjectKey(state);
  const preview = state.projectPreview?.key === key ? state.projectPreview : null;
  if (!key || !preview || !previewStateIsApplicable(state) || preview.loading || preview.error || !Array.isArray(preview.cards) || !preview.cards.length) {
    return "";
  }
  const labels = previewLabels(state);
  const filter = getPreviewFilterState(key);
  const gapCardCount = preview.cards.filter(cardHasGaps).length;
  const visibleCards = filterPreviewCards(preview.cards, filter);
  const expanded = projectPreviewSession(key).expanded;
  const allVisibleExpanded = visibleCards.length > 0 && visibleCards.every(card => expanded.has(card.chrName));
  const showSearch = preview.cards.length >= PREVIEW_SEARCH_MIN_CARDS || Boolean(filter.query);
  const showGapsToggle = gapCardCount > 0 || filter.gapsOnly;
  const showToggleAll = preview.cards.length >= 2;
  const markerLabels = getMessages(state, "assembly").trackControls;
  const markers = `<span class="end-marker-controls" role="group" aria-label="${html(markerLabels.markerDisplay)}">${renderPreviewMarkerToggleButtons(projectPreviewSession(key), markerLabels, html)}</span>`;
  return `${markers}${showSearch ? `<input type="search" class="project-preview-filter-input" data-preview-filter-input value="${html(filter.query)}" placeholder="${html(labels.filterPlaceholder)}" aria-label="${html(labels.filterPlaceholder)}" autocomplete="off" spellcheck="false" />` : ""}${showGapsToggle ? `<button type="button" class="button ghost project-preview-control-btn${filter.gapsOnly ? " is-active" : ""}" data-preview-filter-gaps aria-pressed="${Boolean(filter.gapsOnly)}">${html(labels.gapsOnly)} (${gapCardCount})</button>` : ""}${showToggleAll ? `<button type="button" class="button ghost project-preview-control-btn" data-preview-toggle-all data-preview-all-expanded="${allVisibleExpanded}"${visibleCards.length ? "" : " disabled"}>${html(allVisibleExpanded ? labels.collapseAll : labels.expandAll)}</button>` : ""}`;
}

export function syncProjectPreviewControls(host, state) {
  const root = host?.closest?.("[data-overview-project]") || host;
  const target = root?.querySelector?.("[data-preview-controls]");
  if (!target) return;
  const active = host?.ownerDocument?.activeElement;
  const inputFocused = active && target.contains?.(active) && active.matches?.("[data-preview-filter-input]");
  if (inputFocused) {
    const key = previewProjectKey(state);
    const preview = state.projectPreview?.key === key ? state.projectPreview : null;
    const cards = Array.isArray(preview?.cards) ? preview.cards : [];
    const labels = previewLabels(state);
    const filter = getPreviewFilterState(key);
    const visibleCards = filterPreviewCards(cards, filter);
    const expanded = projectPreviewSession(key).expanded;
    const allVisibleExpanded = visibleCards.length > 0 && visibleCards.every(card => expanded.has(card.chrName));
    const gapsBtn = target.querySelector?.("[data-preview-filter-gaps]");
    if (gapsBtn) {
      gapsBtn.classList?.toggle("is-active", Boolean(filter.gapsOnly));
      gapsBtn.setAttribute?.("aria-pressed", String(Boolean(filter.gapsOnly)));
    }
    const toggleBtn = target.querySelector?.("[data-preview-toggle-all]");
    if (toggleBtn) {
      toggleBtn.dataset.previewAllExpanded = String(allVisibleExpanded);
      toggleBtn.disabled = !visibleCards.length;
      toggleBtn.textContent = allVisibleExpanded ? labels.collapseAll : labels.expandAll;
    }
    return;
  }
  target.innerHTML = renderProjectPreviewControls(state);
}

export function renderProjectPreviewPage(state, options = {}) {
  const heading = options.embedded ? "h3" : "h2";
  const labels = previewLabels(state), key = previewProjectKey(state);
  const preview = state.projectPreview?.key === key ? state.projectPreview : {};
  const displayCards = preview.cards?.length ? projectPreviewDisplayCards(preview.cards) : [];
  const filter = options.embedded ? getPreviewFilterState(key) : { query: "", gapsOnly: false };
  const visibleCards = displayCards.length ? filterPreviewCards(displayCards, filter) : [];
  const content = !key ? `<p class="muted">${html(labels.noProject)}</p>`
    : preview.error ? `<p class="error-text" role="alert">${html(preview.error)}</p><button type="button" class="button" data-preview-refresh>${html(labels.retry)}</button>`
    : !preview.loaded || (preview.localSignature !== undefined && !previewStateIsApplicable(state)) ? `<p class="muted" role="status">${html(labels.loading)}</p>`
    : displayCards.length ? (visibleCards.length
      ? `<div class="project-preview-cards">${visibleCards.map(card => renderProjectPreviewCard(card, labels, false, projectPreviewSession(key).expanded.has(card.chrName))).join("")}</div>`
      : `<div class="project-preview-cards project-preview-filter-empty"><p class="muted">${html(labels.noMatches)}</p><button type="button" class="button ghost project-preview-control-btn" data-preview-filter-clear>${html(labels.clearFilter)}</button></div>`)
    : `<p class="muted">${html(labels.empty)}</p>`;
  const count = preview.loaded && !preview.error && previewStateIsApplicable(state) && preview.cards?.length
    ? `<span class="project-section-count"><span aria-hidden="true">·</span>${html(preview.cards.length.toLocaleString(state.locale === "en" ? "en-US" : "zh-CN"))}</span>` : "";
  const embeddedHeading = `<header class="project-section-divider"><h3 id="overview-preview-title">${html(labels.sectionTitle)}</h3>${count}</header>`;
  return `<section class="project-preview-page" data-preview-project="${html(key)}" ${markerVisibilityAttrs(projectPreviewSession(key))} data-preview-locale="${html(state.locale)}" data-preview-color-mode="${html(getDenovoColorMode())}" aria-busy="${Boolean(preview.loading)}"${options.embedded ? ' aria-labelledby="overview-preview-title"' : ""}>${options.hideHeading ? "" : options.embedded ? embeddedHeading : `<header class="project-preview-heading"><${heading}>${html(labels.title)}</${heading}><span class="project-preview-subtitle" data-app-tooltip="${html(labels.subtitle)}">${html(labels.subtitle)}</span>
    <details class="project-preview-legend"><summary aria-label="${html(labels.legend)}" data-app-tooltip="${html(labels.legend)}">i</summary><div class="project-preview-hint">${html(labels.hint)}</div></details></header>`}
    <p class="error-text" data-preview-export-error role="alert" hidden></p>${content}</section>`;
}

function updatePreviewDom(host, state, store) {
  const focused = host.ownerDocument?.activeElement;
  const preview = state.projectPreview, page = host.querySelector?.(".project-preview-page");
  const container = page?.querySelector?.(".project-preview-cards");
  const embedded = host.hasAttribute?.("data-overview-preview") === true;
  const displayCards = preview?.loaded && preview.cards?.length ? projectPreviewDisplayCards(preview.cards) : [];
  const visibleCards = embedded ? filterPreviewCards(displayCards, getPreviewFilterState(preview?.key)) : displayCards;
  if (container && !container.classList?.contains("project-preview-filter-empty") && preview?.loaded && visibleCards.length && page.dataset.previewProject === preview.key
    && page.dataset.previewLocale === state.locale && page.dataset.previewColorMode === getDenovoColorMode() && !preview.error && previewStateIsApplicable(state)) {
    const existing = new Map([...container.querySelectorAll("[data-preview-chr]")].map(node => [node.dataset.previewChr, node]));
    const nodes = visibleCards.map(card => {
      let node = existing.get(card.chrName);
      if (nodeModels.get(node) !== card) {
        const wrapper = host.ownerDocument.createElement("div");
        wrapper.innerHTML = renderProjectPreviewCard(card, previewLabels(state), false, projectPreviewSession(preview.key).expanded.has(card.chrName));
        const replacement = wrapper.firstElementChild;
        const header = node?.querySelector?.(".project-preview-card-heading");
        if (header) {
          // Keep the focused button and article when this chromosome's model
          // changes. Only its non-interactive body/summary need replacement.
          const nextHeader = replacement.querySelector(".project-preview-card-heading");
          const toggle = header.querySelector("[data-preview-toggle]");
          const nextToggle = nextHeader.querySelector("[data-preview-toggle]");
          toggle.innerHTML = nextToggle.innerHTML;
          toggle.setAttribute("aria-expanded", nextToggle.getAttribute("aria-expanded"));
          node.dataset.previewExpanded = replacement.dataset.previewExpanded;
          node.dataset.previewPathCount = replacement.dataset.previewPathCount;
          node.style.setProperty("--preview-path-count", replacement.dataset.previewPathCount);
          for (const child of [...node.children]) if (child !== header) child.remove();
          for (const child of [...replacement.children]) if (child !== nextHeader) node.appendChild(child);
          node.dataset.previewMounted = "false";
        } else node = replacement;
        nodeModels.set(node, card);
      }
      return node;
    });
    const wanted = new Set(nodes);
    for (const node of [...container.children]) if (!wanted.has(node)) node.remove();
    nodes.forEach((node, index) => {
      const current = container.children[index];
      if (current !== node) container.insertBefore(node, current || null);
    });
  } else {
    host.innerHTML = renderProjectPreviewPage(state, { embedded, hideHeading: embedded });
    for (const node of host.querySelectorAll?.("[data-preview-chr]") || []) {
      const card = visibleCards.find(card => card.chrName === node.dataset.previewChr);
      if (card) nodeModels.set(node, card);
    }
  }
  if (focused && host.contains?.(focused) && host.ownerDocument.activeElement !== focused) {
    focused.focus?.({ preventScroll: true });
  }
  const currentPage = host.querySelector?.(".project-preview-page");
  if (currentPage?.dataset) Object.assign(currentPage.dataset, { showTelomeres: String(projectPreviewSession(preview?.key).showTelomeres), showCentromeres: String(projectPreviewSession(preview?.key).showCentromeres) });
  currentPage?.setAttribute?.("aria-busy", String(Boolean(preview?.loading)));
  const refresh = host.querySelector?.("[data-preview-refresh]");
  if (refresh) refresh.disabled = Boolean(preview?.loading);
  if (store) syncPreviewExportActions(host, store);
  syncProjectPreviewCount(host, state);
  syncProjectPreviewControls(host, state);
  syncPreviewGeometry(host);
  markPreviewDom(host, state);
  restoreProjectPreviewScroll(host);
}

export function applyProjectPreviewFilter(host, store, patch) {
  const state = store.getState();
  const key = previewProjectKey(state);
  if (!key) return;
  setPreviewFilterState(key, patch);
  if (host) updatePreviewDom(host, store.getState(), store);
}

export function togglePreviewMarkers(host, state, button) {
  const field = button?.dataset.previewMarkerToggle;
  if (!Object.values(markerFields).includes(field)) return;
  const session = projectPreviewSession(previewProjectKey(state));
  session[field] = !session[field];
  button.setAttribute("aria-pressed", String(session[field]));
  button.classList?.toggle("is-active", session[field]);
  const page = host?.querySelector?.(".project-preview-page");
  if (page) page.dataset[field] = String(session[field]);
}

export function toggleAllProjectPreviewChromosomes(host, store) {
  const state = store.getState();
  const key = previewProjectKey(state);
  const preview = state.projectPreview?.key === key ? state.projectPreview : null;
  if (!key || !preview?.loaded || !Array.isArray(preview.cards) || !preview.cards.length) return;
  const visible = filterPreviewCards(preview.cards, getPreviewFilterState(key));
  if (!visible.length) return;
  const session = projectPreviewSession(key);
  const expand = !visible.every(card => session.expanded.has(card.chrName));
  setProjectPreviewExpandedAll(key, visible.map(card => card.chrName), expand);
  if (host) {
    const view = host.ownerDocument?.defaultView || globalThis.window;
    const viewportHeight = Number(view?.innerHeight || 0);
    let animatedCount = 0;
    for (const card of host.querySelectorAll?.("[data-preview-chr]") || []) {
      const isExpanded = session.expanded.has(card.dataset.previewChr);
      const wasExpanded = card.dataset.previewExpanded === "true";
      const rect = card.getBoundingClientRect?.();
      const inView = viewportHeight > 0 && rect && rect.bottom >= 0 && rect.top <= viewportHeight;
      const shouldAnimate = wasExpanded !== isExpanded && inView && animatedCount < 12;
      if (shouldAnimate) animatedCount += 1;
      setPreviewCardExpandedVisual(card, isExpanded, {
        animate: shouldAnimate,
        onExpandBeforeMeasure: () => {
          const model = nodeModels.get(card);
          if (model && card.dataset.previewMounted !== "true" && typeof card.ownerDocument?.createElement === "function") {
            mountCardDetails(card, model, previewLabels(state));
          }
          if (model) syncProjectPreviewSources(card, model);
        },
        onAfterFinish: shouldAnimate && !isExpanded ? () => {
          const model = nodeModels.get(card);
          if (model) syncProjectPreviewSources(card, model);
          host[BOUND]?.viewport?.refresh?.();
          markPreviewDom(host, state);
        } : null,
      });
    }
    syncProjectPreviewControls(host, state);
    host[BOUND]?.viewport?.refresh?.();
    markPreviewDom(host, state);
  }
}

function buildCards(inputs, paths, previous, affected, build) {
  const selected = affected ? inputs.chromosomes.filter(chr => affected.has(chr.chrName)) : inputs.chromosomes;
  const replacements = new Map(build({ ...inputs, chromosomes: selected, finalPathByChr: paths }).map(card => [card.chrName, card]));
  const old = new Map((previous || []).map(card => [card.chrName, card]));
  return inputs.chromosomes.slice().sort((a, b) => Number(a.chrOrder || 0) - Number(b.chrOrder || 0)
    || a.chrName.localeCompare(b.chrName, undefined, { numeric: true }))
    .map(chr => replacements.get(chr.chrName) || old.get(chr.chrName)).filter(Boolean);
}

async function readPreviewSources(state, args, metadata, deps, deltaBase = null) {
  let scope=null;
  try { scope=deltaBase && planPreviewSourceDelta(deltaBase.inputs,deltaBase.payload,metadata.dirtyChrNames); }
  catch { /* Unknown old input shape: keep the original full-source path. */ }
  const list=deps.listChrViewCtgs || listChrViewCtgs;
  const readCtgs=async()=>{
    const full=()=>list({...args,chrName:null,previewOnly:true});
    if(!scope)return full();
    try {
      const result=await list({...args,chrName:null,previewOnly:true,previewScope:scope});
      if(!result?.delta && Array.isArray(result?.items))return result; // Older native/DevBridge readers return the full list.
      const items=mergePreviewSourceDelta(deltaBase.inputs.ctgs,result,scope);
      if(items)return {items};
    }catch { /* Optional delta unsupported/failed: retry the authoritative full reader. */ }
    return full();
  };
  const [chromosomes, ctgResult, view, rawGrt] = await Promise.all([
    (deps.listProjectChromosomes || listProjectChromosomes)(args),
    readCtgs(),
    (deps.getProjectAssemblyViewState || getProjectAssemblyViewState)(args),
    (deps.getGrtProjectView || getGrtProjectView)(args),
  ]);
  let chromosomeItems = Array.isArray(chromosomes.items) ? chromosomes.items : [];
  const hasRefMarksOnList = chromosomeItems.some(chr => Array.isArray(chr?.refPreviewMarks));
  if (Number(chromosomes.referenceGenomeId) > 0 && chromosomeItems.length > 0 && !hasRefMarksOnList) {
    let overviewChromosomes = null;
    const projectExport = state?.projectExport;
    const exportMatchesProject = projectExport?.loaded
      && Number(projectExport.projectId) === Number(args.projectId)
      && String(projectExport.workspacePath || "").trim() === String(args.workspaceRoot || "").trim()
      && (!projectExport.mutationStamp || projectExport.mutationStamp === previewMutationStamp(args))
      && Array.isArray(projectExport.chromosomes) && projectExport.chromosomes.length > 0;
    if (exportMatchesProject) {
      overviewChromosomes = projectExport.chromosomes;
    } else if (typeof deps.getProjectOverviewSources === "function" || !deps.listProjectChromosomes) {
      try {
        const overviewSources = await (deps.getProjectOverviewSources || getProjectOverviewSources)(args);
        if (Array.isArray(overviewSources?.chromosomes)) {
          overviewChromosomes = overviewSources.chromosomes;
        }
      } catch {
        // Older backends or optional overview read failures must never break preview.
      }
    }
    if (overviewChromosomes) {
      const refMarksByChr = new Map(
        overviewChromosomes
          .filter(chr => chr && typeof chr.chrName === "string" && Array.isArray(chr.refPreviewMarks) && chr.refPreviewMarks.length > 0)
          .map(chr => [chr.chrName, chr.refPreviewMarks]),
      );
      if (refMarksByChr.size > 0) {
        chromosomeItems = chromosomeItems.map(chr => (
          refMarksByChr.has(chr?.chrName)
            ? { ...chr, refPreviewMarks: refMarksByChr.get(chr.chrName) }
            : chr
        ));
      }
    }
  }
  const project = metadata?.sourceMetadata?.project
    || state.initializer?.existingProjects?.find(item => Number(item.projectId) === Number(args.projectId)) || {};
  const phasedChrTracksByChr = {};
  if (project.phasedAssemblyEnabled) {
    const pending = chromosomeItems.slice();
    // Bounded concurrency rather than a serial roundtrip for every chromosome.
    await Promise.all(Array.from({ length: Math.min(3, pending.length) }, async () => {
      while (pending.length) {
        const chr = pending.shift();
        const result = await (deps.listPhasedChrTracks || listPhasedChrTracks)({ ...args, parentChrName: chr.chrName });
        phasedChrTracksByChr[chr.chrName] = (result.tracks || []).map(track => ({ label: track.label, haplotypeKey: track.haplotypeKey }));
      }
    }));
  }
  const grt = normalizeGrtProjectView(rawGrt);
  const baseline = grt.baselineFinalPathByChr;
  const savedPaths = canonicalizeFinalPathOverallLengths({ ...baseline, ...normalizeFinalPathByChr(view?.finalPathByChr) }, baseline);
  return compactPreviewInputs({ chromosomes: chromosomeItems, referenceGenomeId: chromosomes.referenceGenomeId,
    ctgs: ctgResult.items || [], datasets: metadata?.sourceMetadata?.datasets || state.initializer?.datasets || [],
    project, phasedChrTracksByChr, baseline, savedPaths, backbone: grt.backbone ? { entry: {backbone_mode: grt.backbone.entry.backbone_mode, entry_mode: grt.backbone.entry.entry_mode, reference_mode: grt.backbone.entry.reference_mode, target_order: grt.backbone.entry.target_order}, fasta_available: grt.backbone.fasta_available } : null });
}

export function loadProjectPreviewData(host, store, deps = {}, options = {}) {
  const initial = store.getState(), key = previewProjectKey(initial);
  if (!key) return Promise.resolve(false);
  const session = previewSession(store);
  const pending = session.pending.get(key);
  if (!options.force && pending?.host === host && pending.mutationStamp === previewMutationStamp({
    workspaceRoot: initial.session.workspacePath, projectId: initial.session.projectId,
  }) && pending.localSignature === previewSemanticSignature(previewLocalSignatures(initial))) return pending.promise;
  const token = {}; requests.set(store, token);
  const isCurrent = () => requests.get(store) === token && previewProjectKey(store.getState()) === key
    && (options.background || (isPreviewRoute(store.getState()) && host?.isConnected !== false && host?.[BOUND]?.active !== false))
    && (options.shouldContinue?.() ?? true);
  const args = { workspaceRoot: initial.session.workspacePath, projectId: initial.session.projectId };
  const getCache = deps.getProjectPreviewCache || getProjectPreviewCache;
  const putCache = deps.putProjectPreviewCache || putProjectPreviewCache;
  const build = deps.buildProjectPreviewModel || buildProjectPreviewModel;
  const readMetadata = async entry => {
    try {
      const metadata = await getCache({ ...args, modelVersion: PREVIEW_MODEL_VERSION,
        expectedIdentity: entry?.identity || null, sinceRevision: entry?.revision ?? null });
      return metadata?.trackingVersion >= 3 ? metadata : { available: false };
    }
    catch { return { available: false }; }
  };
  const apply = entry => {
    if (!isCurrent()) return false;
    rememberPreviewEntry(store, key, entry);
    store.setState({ projectPreview: { key, loading: false, loaded: true, error: "",
      modelVersion: PREVIEW_MODEL_VERSION, identity: entry.identity, revision: entry.revision,
      backbone: entry.payload.backbone, chromosomes: entry.payload.chromosomes, cards: entry.cards,
      savedPathSignatures: entry.payload.savedPathSignatures,
      localSignature: entry.localSignature, mutationStamp: entry.mutationStamp, cacheSource: entry.cacheSource } });
    // No paint/await between restoring the old foundation and replacing the
    // changed cards; unaffected node identities (and keyboard focus) survive.
    if (!isCurrent()) return false;
    if (host) {
      restoreProjectPreviewDom(host, store.getState(), { allowModelMismatch: true });
      updatePreviewDom(host, store.getState(), store);
    }
    return true;
  };
  const run = async () => {
    try {
      for (let attempt = 0; attempt < 3; attempt++) {
        const cached = session.entries.get(key);
        const previous = cached?.payload?.modelVersion === PREVIEW_MODEL_VERSION ? cached : null;
        const stamp = previewMutationStamp(args);
        const metadata = await readMetadata(previous);
        if (!isCurrent()) return false;
        if (stamp !== previewMutationStamp(args)) continue;
        const sameIdentity = metadata.available && previous?.identity === metadata.identity;
        const sameRevision = sameIdentity && metadata.memoryValid && previous.revision === metadata.revision;
        const local = previewLocalSignatures(store.getState());
        const localSignature = previewOverrideSignature(local, previous?.payload?.savedPathSignatures || metadata.snapshot?.savedPathSignatures);
        if (!options.force && sameRevision && previous.localSignature === localSignature) {
          return apply({ ...previous, mutationStamp: stamp, cacheSource: "memory" });
        }
        const supplied = isPreviewSnapshot(metadata.snapshot) ? metadata.snapshot : null;
        let payload = sameRevision ? previous.payload : supplied;
        let savedCards = sameRevision ? previous.savedCards : supplied?.cards;
        if (!sameRevision && sameIdentity && metadata.valid && supplied) {
          const oldCompact = new Map(previous.payload.cards.map(card => [card.chrName, card]));
          const oldModels = new Map(previous.savedCards.map(card => [card.chrName, card]));
          savedCards = supplied.cards.map(card => previewSemanticSignature(oldCompact.get(card.chrName)) === previewSemanticSignature(card)
            ? oldModels.get(card.chrName) || card : card);
        }
        let inputs = sameRevision ? previous.inputs : null;
        const savedIsCurrent = !options.force && (sameRevision || (metadata.valid && supplied));
        const overlayNames = payload ? Object.keys(local).filter(name => local[name] !== payload.savedPathSignatures[name]) : [];
        if (savedIsCurrent && !overlayNames.length) {
          return apply({ identity: metadata.identity, revision: metadata.revision, payload, savedCards,
            inputs, sourceMetadata: metadata.sourceMetadata || previous?.sourceMetadata,
            cards: savedCards, localSignature: previewOverrideSignature(local, payload.savedPathSignatures), mutationStamp: stamp,
            incrementalSafe: sameRevision ? previous.incrementalSafe : true, cacheSource: sameRevision ? "memory" : "project" });
        }
        let stored = sameRevision ? previous.incrementalSafe : Boolean(savedIsCurrent);
        if (!savedIsCurrent || !inputs) {
          const visible = store.getState().projectPreview;
          store.setState({ projectPreview: { ...(visible?.key === key ? visible : { loaded: false }), key, loading: true, error: "" } });
          const refresh = host?.querySelector?.("[data-preview-refresh]");
          if (refresh) refresh.disabled = true;
          syncPreviewExportActions(host, store);
          host?.querySelector?.(".project-preview-page")?.setAttribute?.("aria-busy", "true");
          inputs = await readPreviewSources(store.getState(), args,
            { ...metadata, sourceMetadata: metadata.sourceMetadata || (sameRevision ? previous?.sourceMetadata : null) }, deps,
            !options.force && sameIdentity && previous?.incrementalSafe ? previous : null);
          if (!isCurrent()) return false;
          const after = metadata.available ? await readMetadata({ identity: metadata.identity, revision: metadata.revision }) : null;
          if (!isCurrent()) return false;
          if (stamp !== previewMutationStamp(args) || (after?.available
            && (!after.memoryValid || after.identity !== metadata.identity || after.revision !== metadata.revision))) continue;
          // An unavailable validity check does not authorize publishing a cache.
          const publishable = metadata.available && after?.available;
          const palette = previewPaletteKey(inputs, inputs.savedPaths);
          const baseCards = sameIdentity && previous ? previous.savedCards : supplied?.cards;
          let affected = !options.force && baseCards && (previous?.incrementalSafe || !previous)
            ? affectedPreviewChromosomes(metadata.dirtyChrNames, baseCards, payload?.pathParents) : null;
          if (!payload || palette !== payload.paletteKey) affected = null;
          if (savedIsCurrent && previewSemanticSignature(pathSignatures(inputs.savedPaths)) === previewSemanticSignature(payload.savedPathSignatures)) {
            // Sources were fetched solely to overlay a session-only edit.
            savedCards = savedCards || payload.cards;
          } else {
            savedCards = buildCards(inputs, inputs.savedPaths, baseCards, affected, build);
          }
          const retained = Object.fromEntries((payload?.dependencies || []).filter(dependency =>
            baseCards?.find(card => card.chrName === dependency.chrName) === savedCards.find(card => card.chrName === dependency.chrName))
            .map(dependency => [dependency.chrName, dependency.ctgIds]));
          payload = persistentPreviewPayload(inputs, inputs.savedPaths, savedCards, retained);
          stored = false;
          if (publishable) {
            try {
              const result = await putCache({ ...args, modelVersion: PREVIEW_MODEL_VERSION,
                expectedIdentity: metadata.identity, expectedRevision: metadata.revision, payload });
              if (result?.superseded) continue;
              stored = Boolean(result?.stored);
            } catch { /* Derived-cache write failure must not hide a valid fresh view. */ }
          }
          if (!isCurrent()) return false;
          if (stamp !== previewMutationStamp(args)) continue;
        }
        const latestLocal = previewLocalSignatures(store.getState());
        const overlay = Object.keys(latestLocal).filter(name => latestLocal[name] !== payload.savedPathSignatures[name]);
        let cards = savedCards;
        if (overlay.length) {
          const paths = canonicalizeFinalPathOverallLengths({ ...inputs.savedPaths,
            ...normalizeFinalPathByChr(store.getState().assembly?.finalPathByChr) }, inputs.baseline);
          const affected = previewPaletteKey(inputs, paths) === payload.paletteKey
            ? affectedPreviewChromosomes(overlay, savedCards, previewPathParents(inputs)) : null;
          cards = buildCards(inputs, paths, savedCards, affected, build);
        }
        return apply({ identity: metadata.available ? metadata.identity : null,
          revision: metadata.available ? metadata.revision : null, payload, savedCards, inputs, cards,
          sourceMetadata: metadata.sourceMetadata || (sameRevision ? previous?.sourceMetadata : null),
          localSignature: previewOverrideSignature(latestLocal, payload.savedPathSignatures), mutationStamp: stamp,
          // Unsaved adopted sources may add dependencies not present on disk.
          incrementalSafe: stored && !overlay.length, cacheSource: "rebuilt" });
      }
      throw new Error(initial.locale === "en" ? "Project content changed during Preview loading; retry." : "项目内容在预览加载期间发生变化，请重试。");
    } catch (error) {
      if (!isCurrent()) return false;
      store.setState({ projectPreview: { key, loading: false, loaded: false, error: String(error?.message || error) } });
      if (host) updatePreviewDom(host, store.getState(), store);
      return false;
    }
  };
  const promise = run().finally(() => { if (session.pending.get(key)?.promise === promise) session.pending.delete(key); });
  session.pending.set(key, { promise, host, mutationStamp: previewMutationStamp(args),
    localSignature: previewSemanticSignature(previewLocalSignatures(initial)) });
  return promise;
}

export function restoreProjectPreviewScroll(host) {
  const binding = host[BOUND], owner = binding?.scrollOwner;
  if (!owner || binding.scrollRestored || binding.store.getState().projectExport?.loading
    || (binding.deps.isScrollReady && !binding.deps.isScrollReady()) || !host.querySelector?.(".project-preview-cards")) return;
  const session = projectPreviewSession(binding.key);
  owner.scrollTop = session.scrollTop; owner.scrollLeft = session.scrollLeft;
  binding.scrollRestored = true;
}

export function bindProjectPreviewPage(host, store, deps = {}) {
  const binding = host[BOUND] || {};
  if (binding.store && binding.store !== store) { binding.unsubscribe?.(); binding.unsubscribe = null; }
  if (binding.active === false) {
    binding.viewport?.start();
  }
  binding.deps = binding.store === store ? { ...binding.deps, ...deps } : deps;
  binding.store = store; binding.active = true;
  binding.key = previewProjectKey(store.getState());
  if (!binding.scrollOwner) {
    let owner = host.parentElement;
    const doc = host.ownerDocument, win = doc?.defaultView;
    while (owner && !/(auto|scroll)/.test(win?.getComputedStyle?.(owner)?.overflowY || "")) owner = owner.parentElement;
    // Project currently scrolls at the document level; also support an
    // embedded/nested scrolling panel without assuming its CSS selector.
    const scrollTarget = !owner || owner === doc?.scrollingElement || owner === doc?.documentElement ? doc : owner;
    owner ||= doc?.scrollingElement || doc?.documentElement;
    if (owner) {
      binding.scrollOwner = owner;
      binding.scrollTarget = scrollTarget;
      binding.onScroll = () => {
        if (!binding.active || !binding.scrollRestored) return;
        const session = projectPreviewSession(binding.key);
        session.scrollTop = owner.scrollTop; session.scrollLeft = owner.scrollLeft;
      };
      scrollTarget.addEventListener("scroll", binding.onScroll, { passive: true });
    }
  }
  if (!host[BOUND]) {
    host.addEventListener("click", event => {
      if (!binding.active || !isPreviewRoute(binding.store.getState())) return;
      const card = event.target?.closest?.("[data-preview-chr]");
      if (card && host.contains(card)) {
        const key = previewProjectKey(binding.store.getState());
        if (event.target.closest?.("[data-preview-open]") ||
          (card.dataset.previewExpanded === "true" && (
            event.target.closest?.(".project-preview-paths, .project-preview-details")
            || event.target.closest?.(".project-preview-reference-row")
          ))) {
          const pathName = event.target.closest?.("[data-final-path-name]")?.dataset.finalPathName
            || event.target.closest?.("[data-preview-path]")?.dataset.previewPath;
          const path = nodeModels.get(card)?.paths.find(path => path.name === pathName);
          requestPreviewChromosome(binding.store, card.dataset.previewChr, path);
        } else if (event.target.closest?.("[data-preview-toggle], .project-preview-paths")) {
          const expanded = toggleProjectPreviewChromosome(key, card.dataset.previewChr);
          setPreviewCardExpandedVisual(card, expanded, {
            animate: true,
            onExpandBeforeMeasure: () => {
              const model = nodeModels.get(card);
              if (model && card.dataset.previewMounted !== "true" && typeof card.ownerDocument?.createElement === "function") {
                mountCardDetails(card, model, previewLabels(binding.store.getState()));
              }
              if (model) syncProjectPreviewSources(card, model);
            },
            onAfterFinish: () => {
              const model = nodeModels.get(card);
              if (model) syncProjectPreviewSources(card, model);
              binding.viewport?.refresh();
            },
          });
          syncProjectPreviewControls(host, binding.store.getState());
        }
        return;
      }
      const clearFilter = event.target?.closest?.("[data-preview-filter-clear]");
      if (clearFilter && host.contains(clearFilter)) {
        applyProjectPreviewFilter(host, binding.store, { query: "", gapsOnly: false });
        return;
      }
      const refresh = event.target?.closest?.("[data-preview-refresh]");
      if (refresh && host.contains(refresh)) void loadProjectPreviewData(host, binding.store, binding.deps, { force: true });
    });
    binding.viewport = createProjectPreviewViewport(host, {
      active: () => {
        const state = binding.store.getState();
        return binding.active && host.isConnected !== false && isPreviewRoute(state) && previewStateIsApplicable(state)
          && host.querySelector?.(".project-preview-page")?.dataset.previewProject === previewProjectKey(state);
      },
      mount: node => {
        const card = nodeModels.get(node);
        if (card) mountCardDetails(node, card, previewLabels(binding.store.getState()));
      },
      unmount: unmountCardDetails,
      geometry: nodes => syncProjectPreviewCards(nodes.map(node => [node, nodeModels.get(node)]).filter(([, card]) => card)),
    });
    binding.viewport.start();
    host[BOUND] = binding;
  }
  if (!binding.unsubscribe && store.subscribe) binding.unsubscribe = store.subscribe(() => {
    if (!binding.active || host.isConnected === false || !isPreviewRoute(binding.store.getState())) return;
    const state = binding.store.getState();
    syncPreviewExportActions(host, binding.store);
    syncProjectPreviewCount(host, binding.store.getState());
    syncProjectPreviewControls(host, binding.store.getState());
    if (state.projectPreview?.loaded && !state.projectPreview.loading && !previewStateIsApplicable(state)) {
      void loadProjectPreviewData(host, binding.store, binding.deps);
    }
  });
  if (previewStateIsApplicable(store.getState())) {
    for (const node of host.querySelectorAll?.("[data-preview-chr]") || []) {
      const card = projectPreviewDisplayCards(store.getState().projectPreview.cards).find(card => card.chrName === node.dataset.previewChr);
      if (card && !nodeModels.has(node)) nodeModels.set(node, card);
    }
    markPreviewDom(host, store.getState());
    syncPreviewGeometry(host);
    restoreProjectPreviewScroll(host);
  }
  syncPreviewExportActions(host, store);
  syncProjectPreviewCount(host, store.getState());
  syncProjectPreviewControls(host, store.getState());
  void loadProjectPreviewData(host, store, binding.deps);
}

export function unbindProjectPreviewPage(host) {
  const binding = host?.[BOUND];
  if (!binding) return;
  binding.onScroll?.();
  binding.scrollTarget?.removeEventListener?.("scroll", binding.onScroll);
  binding.scrollOwner = null; binding.scrollTarget = null; binding.scrollRestored = false;
  binding.active = false;
  binding.unsubscribe?.(); binding.unsubscribe = null;
  binding.viewport?.stop();
  for (const node of host.querySelectorAll?.('[data-preview-mounted="true"]') || []) unmountCardDetails(node);
}
