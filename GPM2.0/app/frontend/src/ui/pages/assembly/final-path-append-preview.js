import { buildFinalPathAppendPreview } from "./final-path-runtime.js";
import {
  isFinalPathGapSegment,
  isFinalPathRefSegment,
  resolveFinalPathSegmentDisplayName,
  resolveFinalPathSegmentLengthBp,
} from "./final-path-state.js";

const SVG = "http://www.w3.org/2000/svg";
function stripIds(root) {
  root.removeAttribute?.("id");
  for (const node of root.querySelectorAll?.("[id]") || []) node.removeAttribute("id");
}

function escapeHtmlText(value) {
  return String(value ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;");
}

function resolvePreviewOrient(segment) {
  if (isFinalPathGapSegment(segment)) return "";
  const start = Number(segment?.start);
  const end = Number(segment?.end);
  if (!Number.isFinite(start) || !Number.isFinite(end) || start <= 0 || end <= 0) return "";
  return start > end ? "-" : "+";
}

function resolvePreviewVisibleName(segment) {
  const fullName = resolveFinalPathSegmentDisplayName(segment);
  if (isFinalPathGapSegment(segment) || isFinalPathRefSegment(segment)) {
    return fullName;
  }
  const atIndex = fullName.lastIndexOf("@");
  if (atIndex <= 0 || atIndex >= fullName.length - 1) return fullName;
  const suffix = fullName.slice(atIndex + 1);
  return !suffix || /\s/.test(suffix) ? fullName : fullName.slice(0, atIndex);
}

function resolvePreviewRoleClass(segment, state) {
  if (isFinalPathGapSegment(segment)) return " is-gap";
  if (isFinalPathRefSegment(segment)) return " is-ref";
  const primaryId = Number(state?.assembly?.primaryDatasetId || 0);
  const primaryCtgs = Array.isArray(state?.assembly?.chrCtgs) ? state.assembly.chrCtgs : [];
  const segCtgId = Number(segment?.assemblyCtgId || 0);
  if (segCtgId > 0 && primaryCtgs.some((ctg) => Number(ctg?.assemblyCtgId) === segCtgId)) {
    return "";
  }
  if (primaryId > 0 && Number(segment?.datasetId || 0) === primaryId) {
    return "";
  }
  const supportCtgs = [
    ...(Array.isArray(state?.assembly?.supportChrCtgs) ? state.assembly.supportChrCtgs : []),
    ...(Array.isArray(state?.assembly?.supportMirroredCtgs) ? state.assembly.supportMirroredCtgs : []),
  ];
  if (segCtgId > 0 && supportCtgs.some((ctg) => Number(ctg?.assemblyCtgId) === segCtgId)) {
    return " is-companion";
  }
  return "";
}

function computePreviewChrRange(entrySegments, targetIndex) {
  let cursor = 1;
  for (let i = 0; i < entrySegments.length; i += 1) {
    const len = Math.max(0, resolveFinalPathSegmentLengthBp(entrySegments[i]));
    const chrStart = len > 0 ? cursor : null;
    const chrEnd = len > 0 ? cursor + len - 1 : null;
    if (i === targetIndex) {
      return { chrStart, chrEnd };
    }
    if (len > 0) cursor = chrEnd + 1;
  }
  return { chrStart: null, chrEnd: null };
}

// Copy the actual visible source bar, cropping the SVG to the selected fragment.
// The original node is never detached, transformed or faded.
export function createFinalPathDragCopy(doc, target) {
  const fragment = target?.closest?.("[data-main-fragment-start], [data-subview-fragment-key]");
  const bar = target?.closest?.(
    "[data-track-contig-id][data-track-role], [data-subview-track-pair-contig-id], [data-final-path-segment-id][data-final-path-slot-left]",
  );
  if (!bar?.cloneNode || !doc?.createElementNS) return null;
  const barRectNode = !fragment
    ? bar.querySelector?.("rect.track-ctg, rect.final-path-gap-marker, rect") || null
    : null;
  const region = fragment || barRectNode || bar;
  if (!region?.getBBox) return null;
  let box;
  try { box = region.getBBox(); } catch { return null; }
  if (!(box.width > 0 && box.height > 0)) return null;
  const svg = doc.createElementNS(SVG, "svg");
  const copy = bar.cloneNode(true);
  stripIds(copy); copy.removeAttribute?.("transform");
  copy.classList?.remove?.("is-drag-delete-source");
  for (const outsideLabel of copy.querySelectorAll?.(".track-ctg-label.is-outside, .final-path-gap-label") || []) {
    outsideLabel.remove?.();
  }
  const sourceSvg = bar.closest?.("svg");
  const svgClasses = ["final-path-append-source-copy"];
  if (sourceSvg?.classList?.contains?.("assembly-final-path-svg")) {
    svgClasses.push("assembly-final-path-svg");
  } else if (sourceSvg?.classList?.contains?.("subview-track-svg")) {
    svgClasses.push("subview-track-svg");
  } else if (sourceSvg?.classList?.contains?.("assembly-track-svg")) {
    svgClasses.push("assembly-track-svg");
  }
  const clientRect = region.getBoundingClientRect?.();
  const rawWidth = clientRect && clientRect.width > 0 ? clientRect.width : box.width;
  const rawHeight = clientRect && clientRect.height > 0 ? clientRect.height : box.height;
  const width = Math.max(48, Math.min(280, Math.round(rawWidth)));
  const height = Math.max(14, Math.min(28, Math.round(rawHeight)));
  svg.setAttribute("class", svgClasses.join(" "));
  svg.setAttribute("viewBox", `${box.x} ${box.y} ${box.width} ${box.height}`);
  svg.setAttribute("width", String(width));
  svg.setAttribute("height", String(height));
  svg.setAttribute("preserveAspectRatio", "none");
  svg.setAttribute("aria-hidden", "true");
  svg.appendChild(copy);
  return svg;
}

export function createFinalPathTableDropPlaceholder(doc, state, context, target, labels = {}) {
  if (!doc?.createElement) return null;
  const candidate = buildFinalPathAppendPreview(state, context, {
    targetChrName: target.targetChrName,
    ...(Number.isInteger(target.insertIndex) ? { insertIndex: target.insertIndex } : {}),
  });
  if (!candidate || !candidate.nextSegments?.length) return null;
  const insertIndex = candidate.insertIndex;
  const firstSegment = candidate.nextSegments[0];
  const extraCount = candidate.nextSegments.length - 1;
  const visibleName = resolvePreviewVisibleName(firstSegment);
  const originId = String(firstSegment?.originId || "").trim();
  const overallLen = firstSegment?.overallLen != null ? String(firstSegment.overallLen) : "";
  const orient = resolvePreviewOrient(firstSegment);
  const start = firstSegment?.start != null ? String(firstSegment.start) : "";
  const end = firstSegment?.end != null ? String(firstSegment.end) : "";
  const { chrStart, chrEnd } = computePreviewChrRange(candidate.entry.segments, insertIndex);
  const roleClass = resolvePreviewRoleClass(firstSegment, state);
  const newBadgeText = String(labels?.newItemBadge || "New");
  const extraBadge = extraCount > 0
    ? `<span class="final-path-drop-placeholder-extra">+${extraCount}</span>`
    : "";

  const row = doc.createElement("div");
  row.className = `final-path-sort-row final-path-drop-placeholder-row${roleClass}`;
  row.setAttribute("data-final-path-drop-placeholder", "1");
  row.setAttribute("aria-hidden", "true");
  row.innerHTML = `
    <div class="final-path-row-index-cell">
      <span class="final-path-card-index is-drop-preview">+${insertIndex + 1}</span>
    </div>
    <div class="final-path-sort-card is-drop-preview">
      <div class="final-path-drop-insertion-beam" aria-hidden="true"></div>
      <div class="final-path-sort-card-grid">
        <div class="final-path-card-cell final-path-card-drag-cell">
          <span class="final-path-drop-plus-icon" aria-hidden="true">＋</span>
        </div>
        <div class="final-path-card-cell final-path-drop-name-cell">
          <span class="final-path-drop-name-text">${escapeHtmlText(visibleName)}</span>
          <span class="final-path-drop-new-badge">${escapeHtmlText(newBadgeText)}</span>
          ${extraBadge}
        </div>
        <div class="final-path-card-cell"><span class="final-path-drop-cell-value">${escapeHtmlText(originId)}</span></div>
        <div class="final-path-card-cell"><span class="final-path-drop-cell-value">${escapeHtmlText(overallLen)}</span></div>
        <div class="final-path-card-cell"><span class="final-path-drop-cell-value is-center">${escapeHtmlText(orient)}</span></div>
        <div class="final-path-card-cell"><span class="final-path-drop-cell-value">${escapeHtmlText(start)}</span></div>
        <div class="final-path-card-cell"><span class="final-path-drop-cell-value">${escapeHtmlText(end)}</span></div>
        <div class="final-path-card-cell"><span class="final-path-drop-cell-value">${escapeHtmlText(chrStart != null ? String(chrStart) : "")}</span></div>
        <div class="final-path-card-cell"><span class="final-path-drop-cell-value">${escapeHtmlText(chrEnd != null ? String(chrEnd) : "")}</span></div>
        <div class="final-path-card-cell final-path-card-delete-cell"></div>
      </div>
    </div>
  `;
  return row;
}

export function createFinalPathAppendPreview(doc, state, context, target, renderCard, labels = {}) {
  const isTable = target.mode === "table" || Boolean(target.surface?.matches?.("[data-final-path-card-list]"));
  if (isTable && typeof target.surface?.insertBefore === "function") {
    return createFinalPathTableDropPlaceholder(doc, state, context, target, labels);
  }
  const candidate = buildFinalPathAppendPreview(state, context, {
    targetChrName: target.targetChrName,
    ...(Number.isInteger(target.insertIndex) ? { insertIndex: target.insertIndex } : {}),
  });
  if (!candidate) return null;
  const projected = { ...state, assembly: { ...state.assembly,
    finalPathByChr: { ...state.assembly.finalPathByChr, [target.targetChrName]: candidate.entry } } };
  const template = doc.createElement("template");
  template.innerHTML = renderCard(projected);
  const card = [...template.content.querySelectorAll("[data-final-path-all-card]")]
    .find(node => node.dataset.finalPathAllCard === target.targetChrName)
    || template.content.querySelector(".final-path-card");
  const graph = target.surface.matches("[data-final-path-graph-viewport]");
  const preview = card?.querySelector(graph ? "[data-final-path-graph-viewport]" : "[data-final-path-card-list]");
  if (!preview) return null;
  const added = new Set(candidate.nextSegments.map(segment => segment.segmentId));
  for (const node of preview.querySelectorAll("[data-final-path-segment-id]")) {
    if (added.has(node.dataset.finalPathSegmentId)) node.classList.add("is-final-path-append-candidate");
  }
  stripIds(preview);
  const overlay = doc.createElement("div");
  overlay.className = `final-path-append-preview is-${graph ? "graph" : "table final-path-card-table-body"}`;
  overlay.setAttribute("aria-hidden", "true");
  overlay.setAttribute("data-final-path-preview-insert-index", String(candidate.insertIndex));
  overlay.appendChild(preview);
  preview.setAttribute("data-final-path-append-preview-scroll", "1");
  return overlay;
}
