import { DRAG_START_PX, nextDragIntent } from "./drag-gesture-intent.js";
import { graphOffsetsByChr, graphOffsetScope } from "./final-path-graph-offsets.js";
import { resolveCurrentFinalPathChrName } from "./final-path-state.js";
import { assemblyPageSession } from "./page-session.js";
import { getAssemblyI18n } from "./i18n.js";
import { createFinalPathDragCopy } from "./final-path-append-preview.js";

const FINAL_PATH_GRAPH_DRAG_BOUND = Symbol("finalPathGraphDragBound");
const SEGMENT = "[data-final-path-segment-id][data-final-path-slot-left]";

export function isPointerOutsideFinalPathCard(rect, clientX, clientY) {
  if (
    !rect
    || !Number.isFinite(Number(rect.left))
    || !Number.isFinite(Number(rect.right))
    || !Number.isFinite(Number(rect.top))
    || !Number.isFinite(Number(rect.bottom))
    || !(Number(rect.right) > Number(rect.left))
    || !(Number(rect.bottom) > Number(rect.top))
  ) {
    return false;
  }
  const x = Number(clientX);
  const y = Number(clientY);
  if (!Number.isFinite(x) || !Number.isFinite(y)) {
    return false;
  }
  return x < Number(rect.left) || x > Number(rect.right) || y < Number(rect.top) || y > Number(rect.bottom);
}

function createGraphFloatingBarGhost(doc, segmentNode, segmentLabel, grabPoint = {}) {
  if (typeof doc?.createElement !== "function") {
    return null;
  }
  const ghost = doc.createElement("div");
  ghost.className = "final-path-append-ghost is-bar-only";
  ghost.setAttribute?.("role", "status");
  ghost.setAttribute?.("data-final-path-graph-drag-ghost", "1");
  const copy = createFinalPathDragCopy(doc, segmentNode, grabPoint);
  if (copy) {
    ghost.appendChild?.(copy);
    ghost.__dragMetrics = copy.__dragMetrics || null;
  } else {
    ghost.classList?.add?.("is-bar-fallback");
    ghost.textContent = segmentLabel || "";
  }
  const deleteDot = doc.createElement("span");
  deleteDot.className = "final-path-floating-delete-dot";
  deleteDot.setAttribute?.("aria-hidden", "true");
  deleteDot.textContent = "×";
  ghost.appendChild?.(deleteDot);
  if (ghost.style) {
    ghost.style.position = "fixed";
    ghost.style.pointerEvents = "none";
    ghost.style.zIndex = "10000";
  }
  return ghost;
}

function positionGraphFloatingBarGhost(ghost, win, clientX, clientY) {
  if (!ghost?.style) {
    return;
  }
  const metrics = ghost.__dragMetrics;
  if (metrics && Number.isFinite(metrics.grabOffsetX) && Number.isFinite(metrics.grabOffsetY)) {
    ghost.style.left = `${Math.round(Number(clientX || 0) - metrics.grabOffsetX)}px`;
    ghost.style.top = `${Math.round(Number(clientY || 0) - metrics.grabOffsetY)}px`;
    return;
  }
  const width = Number(ghost.offsetWidth || 120);
  const height = Number(ghost.offsetHeight || 20);
  const maxLeft = Math.max(8, Number(win?.innerWidth || 1280) - width - 8);
  const maxTop = Math.max(8, Number(win?.innerHeight || 800) - height - 8);
  const left = Math.max(8, Math.min(Number(clientX || 0) + 10, maxLeft));
  const top = Math.max(8, Math.min(Number(clientY || 0) - Math.round(height / 2), maxTop));
  ghost.style.left = `${Math.round(left)}px`;
  ghost.style.top = `${Math.round(top)}px`;
}

function resolveGraphSegmentDisplayLabel(segmentNode, fallbackId) {
  const textLabel = String(segmentNode?.querySelector?.("text")?.textContent || "").trim();
  if (textLabel) {
    return textLabel;
  }
  if (String(segmentNode?.dataset?.finalPathSegmentType || "").trim() === "gap") {
    return "GAP";
  }
  const aria = String(segmentNode?.getAttribute?.("aria-label") || "").trim();
  if (aria) {
    return aria.split("|")[0].trim();
  }
  return fallbackId;
}

function normalizeSegmentId(value) {
  return String(value || "").trim();
}

export function getFinalPathGraphPreviewState() {
  return assemblyPageSession.finalPathGraphPreviewState;
}

function segmentChrName(node, state) {
  return normalizeSegmentId(node.dataset.finalPathTargetChrName
    || node.closest?.("[data-final-path-target-chr-name]")?.dataset?.finalPathTargetChrName)
    || resolveCurrentFinalPathChrName(state.assembly);
}

// Both polygon points and dense M/L/L/L/Z subpaths list the two fixed Ref
// vertices first. Cache the original coordinates, never accumulate rounding.
function ribbonMover(text, separator) {
  const [top0, top1, bottom0, bottom1] = text.split(separator);
  const [left, y0] = bottom0.split(",");
  const [right, y1] = bottom1.split(",");
  const prefix = `${top0}${separator}${top1}${separator}`;
  const x0 = Number(left), x1 = Number(right);
  return dx => `${prefix}${(x0 + dx).toFixed(2)},${y0}${separator}${(x1 + dx).toFixed(2)},${y1}`;
}

function collectRibbonUpdates(svg, segment) {
  const updates = [];
  for (const node of svg?.querySelectorAll?.("[data-fp-ref-segment-id]") || []) {
    if (node.dataset.fpRefSegmentId !== segment.dataset.finalPathSegmentId) continue;
    const points = node.getAttribute("points");
    const move = ribbonMover(points, " ");
    updates.push(dx => node.setAttribute("points", dx ? move(dx) : points));
  }
  for (const node of svg?.querySelectorAll?.("[data-fp-ref-segment-indices]") || []) {
    const indices = node.dataset.fpRefSegmentIndices.split(" ");
    const index = segment.dataset.finalPathSegmentIndex;
    if (!indices.includes(index)) continue;
    const original = node.getAttribute("d");
    const parts = original.split(" ");
    const moves = [];
    indices.forEach((id, i) => {
      if (id === index) moves.push({ i, move: ribbonMover(parts[i], "L") });
    });
    updates.push(dx => {
      if (dx) for (const { i, move } of moves) parts[i] = move(dx);
      node.setAttribute("d", dx ? parts.join(" ") : original);
    });
  }
  return updates;
}

function createPositionPreview(segment) {
  const svg = segment.ownerSVGElement;
  const width = Number(svg?.getAttribute("width"));
  const height = Number(svg?.getAttribute("height"));
  const bounds = segment.getBBox?.();
  const right = Math.max(Number(segment.dataset.finalPathSlotRight), bounds ? bounds.x + bounds.width : 0);
  const updates = collectRibbonUpdates(svg, segment);
  let lastDx = 0, currentWidth = width;
  return dx => {
    if (dx === lastDx) return;
    lastDx = dx;
    // The bar, text and Tel/Cen marks share this group. Do not replace any
    // DOM nodes mid-gesture (selection, tooltip and pointer owners survive).
    if (dx) segment.setAttribute("transform", `translate(${dx} 0)`);
    else segment.removeAttribute("transform");
    for (const update of updates) update(dx);
    if (width > 0 && height > 0) {
      const nextWidth = dx ? Math.max(width, Math.ceil(right + dx)) : width;
      if (currentWidth === nextWidth) return;
      currentWidth = nextWidth;
      svg.setAttribute("width", String(nextWidth));
      svg.setAttribute("viewBox", `0 0 ${nextWidth} ${height}`);
    }
  };
}

export function bindFinalPathGraphDrag(host, store, deps = {}) {
  if (!host?.addEventListener || host[FINAL_PATH_GRAPH_DRAG_BOUND]) return;
  host[FINAL_PATH_GRAPH_DRAG_BOUND] = true;
  host.addEventListener("dblclick", event => {
    if (event.defaultPrevented || event.button !== 0 || event.ctrlKey || event.metaKey) return;
    const segment = event.target?.closest?.(SEGMENT);
    if (!segment) return;
    const state = store.getState();
    const offsets = graphOffsetsByChr(state);
    const chr = segmentChrName(segment, state);
    const byId = offsets.get(chr);
    if (!byId?.delete(segment.dataset.finalPathSegmentId)) return;
    if (!byId.size) offsets.delete(chr);
    event.preventDefault();
    deps.rerender(host, store);
  });
  host.addEventListener("pointerdown", event => {
    if (event.defaultPrevented || event.button !== 0 || event.ctrlKey || event.metaKey || event.isPrimary === false) return;
    const state = store.getState();
    const isGraph = current => current.assembly?.activeTab === "assembly" && !current.assembly.loading
      && current.assembly.finalPathViewMode === "graph";
    if (!isGraph(state)) return;
    const segment = event.target?.closest?.(SEGMENT);
    const segmentId = normalizeSegmentId(segment?.dataset?.finalPathSegmentId);
    if (!segmentId) return;
    const chr = segmentChrName(segment, state);
    const scope = graphOffsetScope(state);
    const doc = segment.ownerDocument || globalThis.document;
    const win = doc?.defaultView || globalThis.window;
    const card = segment.closest?.(".final-path-card") || host.querySelector?.(".final-path-card");
    const wrap = segment.closest?.(".assembly-final-path-svg-wrap") || host.querySelector?.(".assembly-final-path-svg-wrap");
    const left = Number(segment.dataset.finalPathSlotLeft);
    const baseLeft = Number(segment.dataset.finalPathBaseLeft ?? left);
    if (!wrap || !Number.isFinite(left) || !Number.isFinite(baseLeft)) return;
    event.preventDefault();
    // The preview mutates only SVG paths. Pause picking against the committed
    // scene until cancellation restores them or rerender installs a new scene.
    segment.ownerSVGElement?.setAttribute?.("data-fp-segment-drag", "1");
    const startX = event.clientX, startY = event.clientY;
    const scrollLeft = Number(wrap.scrollLeft || 0);
    const label = resolveGraphSegmentDisplayLabel(segment, segmentId);
    const canDelete = typeof deps.removeFinalPathRow === "function";
    let intent = "pending", ghost = null, preview = null, outside = false, shift = 0;
    const gesture = { cancel, scope, paths: state.assembly.finalPathByChr };
    const current = () => {
      const live = store.getState();
      return segment.isConnected !== false && isGraph(live) && graphOffsetScope(live) === scope
        && gesture.paths === live.assembly.finalPathByChr;
    };
    const owns = e => e?.pointerId === undefined || e.pointerId === event.pointerId;
    const isOutside = e => canDelete && isPointerOutsideFinalPathCard(card?.getBoundingClientRect?.(), e.clientX, e.clientY);

    function clearGhost() {
      card?.classList?.remove("is-drag-delete-outside");
      segment.classList?.remove("is-drag-delete-source");
      ghost?.remove?.();
      ghost = null;
    }
    function lift(e) {
      if (shift) preview(0);
      shift = 0;
      if (!ghost) {
        ghost = createGraphFloatingBarGhost(doc, segment, label, { clientX: startX, clientY: startY });
        if (ghost) doc?.body?.appendChild?.(ghost);
      }
      const hint = outside ? getAssemblyI18n(store.getState())?.finalPathDrag?.dragOutRemove
        || "Release to remove from Final Path" : label;
      ghost?.setAttribute?.("aria-label", hint);
      const action = outside ? "add" : "remove";
      ghost?.classList?.[action]("is-drag-delete");
      segment.classList?.[action]("is-drag-delete-source");
      card?.classList?.[action]("is-drag-delete-outside");
      positionGraphFloatingBarGhost(ghost, win, e.clientX, e.clientY);
    }
    function move(e) {
      if (!owns(e)) return;
      if (!current()) return cancel();
      const dx = e.clientX - startX, dy = e.clientY - startY;
      outside = isOutside(e);
      const previous = intent;
      intent = nextDragIntent(intent, { dx, dy, outside, allowReentry: true });
      if (previous === "lifted" && intent !== "lifted") return cancel();
      if (intent === "lifted") {
        assemblyPageSession.finalPathGraphPreviewState = gesture;
        lift(e);
        return;
      }
      if (intent === "pending" && !preview && (Math.abs(dx) < DRAG_START_PX || Math.abs(dx) <= Math.abs(dy))) return;
      assemblyPageSession.finalPathGraphPreviewState = gesture;
      preview ??= createPositionPreview(segment);
      shift = Math.max(-left, dx + Number(wrap.scrollLeft || 0) - scrollLeft);
      preview(shift);
    }
    function detach() {
      segment.ownerSVGElement?.removeAttribute?.("data-fp-segment-drag");
      win?.removeEventListener?.("pointermove", move, true);
      win?.removeEventListener?.("pointerup", up, true);
      win?.removeEventListener?.("pointercancel", cancel, true);
      win?.removeEventListener?.("keydown", key, true);
      win?.removeEventListener?.("blur", cancel);
      if (getFinalPathGraphPreviewState() === gesture) assemblyPageSession.finalPathGraphPreviewState = null;
      if (ghost || intent === "lifted") clearGhost();
    }
    function cancel(e) {
      if (!owns(e)) return;
      detach();
      preview?.(0);
    }
    function key(e) {
      if (e.key !== "Escape") return;
      e.preventDefault?.();
      e.stopImmediatePropagation?.();
      cancel();
    }
    async function up(e) {
      if (!owns(e)) return;
      if (!current()) return cancel();
      detach();
      if (intent === "lifted") {
        const releasedOutside = Number.isFinite(e?.clientX) && Number.isFinite(e?.clientY) ? isOutside(e) : outside;
        if (releasedOutside) {
          await deps.removeFinalPathRow(host, store, { segmentId, targetChrName: chr });
        }
        return;
      }
      if (!shift) return;
      const offsets = graphOffsetsByChr(store.getState());
      const byId = offsets.get(chr) || new Map();
      const offset = left + shift - baseLeft;
      if (Math.abs(offset) < 0.005) byId.delete(segmentId);
      else byId.set(segmentId, offset);
      if (byId.size) offsets.set(chr, byId);
      else offsets.delete(chr);
      deps.rerender(host, store);
    }
    win?.addEventListener?.("pointermove", move, true);
    win?.addEventListener?.("pointerup", up, true);
    win?.addEventListener?.("pointercancel", cancel, true);
    win?.addEventListener?.("keydown", key, true);
    win?.addEventListener?.("blur", cancel);
  });
}
