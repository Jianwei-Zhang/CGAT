import { resolveCurrentFinalPathChrName } from "./final-path-state.js";
import { assemblyPageSession } from "./page-session.js";
import { getAssemblyI18n } from "./i18n.js";
import { createFinalPathDragCopy } from "./final-path-append-preview.js";

const FINAL_PATH_GRAPH_DRAG_BOUND = Symbol("finalPathGraphDragBound");
const GRAPH_DRAG_START_DISTANCE_PX = 4;
const GRAPH_DRAG_LIFT_VERTICAL_PX = 10;

function getDocumentObject() {
  return globalThis.document;
}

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

function normalizeSegmentIdList(values) {
  return Array.isArray(values)
    ? values.map((value) => normalizeSegmentId(value)).filter((value) => value)
    : [];
}

function normalizeSlotRects(slotRects) {
  const entries = Object.entries(slotRects && typeof slotRects === "object" ? slotRects : {});
  return Object.fromEntries(entries.map(([segmentId, rect]) => {
    const left = Number(rect?.left);
    const right = Number(rect?.right);
    const fallbackMid = left + ((right - left) / 2);
    const mid = Number.isFinite(Number(rect?.mid)) ? Number(rect.mid) : fallbackMid;
    return [normalizeSegmentId(segmentId), { left, right, mid }];
  }));
}

function getWindowObject() {
  return globalThis.window;
}

function assertFinalPathGraphDragDeps(deps) {
  if (typeof deps?.moveFinalPathRow !== "function" || typeof deps?.rerender !== "function") {
    throw new TypeError("Missing final-path graph drag runtime deps: moveFinalPathRow, rerender");
  }
}

function setFinalPathGraphPreviewState(nextState) {
  assemblyPageSession.finalPathGraphPreviewState = nextState && typeof nextState === "object"
    ? {
        selectedChrName: normalizeSegmentId(nextState.selectedChrName),
        previewSegmentOrder: normalizeSegmentIdList(nextState.previewSegmentOrder),
      }
    : null;
}

export function getFinalPathGraphPreviewState() {
  return assemblyPageSession.finalPathGraphPreviewState;
}

function clearFinalPathGraphPreviewState() {
  assemblyPageSession.finalPathGraphPreviewState = null;
}

function buildPointerLocalX(scrollWrapNode, clientX) {
  const wrapRect = scrollWrapNode?.getBoundingClientRect?.();
  return Number(clientX || 0) - Number(wrapRect?.left || 0) + Number(scrollWrapNode?.scrollLeft || 0);
}

function collectGraphLayoutContext(root) {
  const scrollWrapNode = root?.querySelector?.(".assembly-final-path-svg-wrap") || null;
  const segmentNodes = Array.from(
    root?.querySelectorAll?.("[data-final-path-segment-id][data-final-path-slot-left]") || [],
  );
  const segmentIds = [];
  const slotRects = {};
  const nodesById = new Map();
  segmentNodes.forEach((node) => {
    const segmentId = normalizeSegmentId(node?.dataset?.finalPathSegmentId);
    if (!segmentId) {
      return;
    }
    segmentIds.push(segmentId);
    nodesById.set(segmentId, node);
    slotRects[segmentId] = {
      left: Number(node?.dataset?.finalPathSlotLeft),
      right: Number(node?.dataset?.finalPathSlotRight),
      mid: Number(node?.dataset?.finalPathSlotMid),
    };
  });
  return {
    scrollWrapNode,
    segmentIds,
    slotRects: normalizeSlotRects(slotRects),
    nodesById,
  };
}

function resolveSegmentTargetChrName(segmentNode) {
  return normalizeSegmentId(
    segmentNode?.dataset?.finalPathTargetChrName
    || segmentNode?.closest?.("[data-final-path-target-chr-name]")?.dataset?.finalPathTargetChrName,
  );
}

function resolveCurrentGraphRoot(host, targetChrName, doc = null) {
  const liveHost = host?.isConnected !== false ? host : (doc?.querySelector?.(".final-path-card") || host);
  const normalizedTargetChrName = normalizeSegmentId(targetChrName);
  if (normalizedTargetChrName) {
    const allCard = Array.from(liveHost?.querySelectorAll?.("[data-final-path-all-card]") || [])
      .find((node) => normalizeSegmentId(node?.dataset?.finalPathAllCard) === normalizedTargetChrName);
    if (allCard) {
      return allCard;
    }
  }
  if (liveHost?.matches?.(".final-path-card")) {
    return liveHost;
  }
  return liveHost?.querySelector?.(".final-path-card") || liveHost;
}

function applyDragTransform(node, offsetPx) {
  if (!node?.setAttribute || !node?.removeAttribute) {
    return;
  }
  const normalizedOffset = Number(offsetPx || 0);
  if (!Number.isFinite(normalizedOffset) || Math.abs(normalizedOffset) < 0.01) {
    node.removeAttribute("transform");
    return;
  }
  node.setAttribute("transform", `translate(${normalizedOffset.toFixed(2)} 0)`);
}

function applyGraphDragPreviewMove({ previewSegmentIds, sourceSegmentId, dragLeft, dragRight, slotRects }) {
  const normalizedPreviewIds = normalizeSegmentIdList(previewSegmentIds);
  const normalizedSourceId = normalizeSegmentId(sourceSegmentId);
  const normalizedRects = normalizeSlotRects(slotRects);
  const sourceIndex = normalizedPreviewIds.indexOf(normalizedSourceId);
  if (sourceIndex < 0) {
    return { previewSegmentIds: normalizedPreviewIds, swapped: false, direction: "" };
  }
  const nextPreviewIds = [...normalizedPreviewIds];
  const leftNeighborId = nextPreviewIds[sourceIndex - 1] || "";
  const rightNeighborId = nextPreviewIds[sourceIndex + 1] || "";
  const draggedLeft = Number(dragLeft);
  const draggedRight = Number(dragRight);
  if (leftNeighborId && Number.isFinite(draggedLeft) && draggedLeft < Number(normalizedRects[leftNeighborId]?.mid)) {
    nextPreviewIds.splice(sourceIndex - 1, 2, normalizedSourceId, leftNeighborId);
    return {
      previewSegmentIds: nextPreviewIds,
      swapped: true,
      direction: "left",
    };
  }
  if (rightNeighborId && Number.isFinite(draggedRight) && draggedRight > Number(normalizedRects[rightNeighborId]?.mid)) {
    nextPreviewIds.splice(sourceIndex, 2, rightNeighborId, normalizedSourceId);
    return {
      previewSegmentIds: nextPreviewIds,
      swapped: true,
      direction: "right",
    };
  }
  return {
    previewSegmentIds: nextPreviewIds,
    swapped: false,
    direction: "",
  };
}

function resolveGraphDragCommitMove({ originalSegmentIds, previewSegmentIds, sourceSegmentId }) {
  const normalizedOriginalIds = normalizeSegmentIdList(originalSegmentIds);
  const normalizedPreviewIds = normalizeSegmentIdList(previewSegmentIds);
  const normalizedSourceId = normalizeSegmentId(sourceSegmentId);
  const originalIndex = normalizedOriginalIds.indexOf(normalizedSourceId);
  const finalIndex = normalizedPreviewIds.indexOf(normalizedSourceId);
  if (originalIndex < 0 || finalIndex < 0 || originalIndex === finalIndex) {
    return null;
  }
  if (finalIndex < originalIndex) {
    const targetSegmentId = normalizedPreviewIds[finalIndex + 1] || "";
    return targetSegmentId
      ? { sourceSegmentId: normalizedSourceId, targetSegmentId, placement: "before" }
      : null;
  }
  const targetSegmentId = normalizedPreviewIds[finalIndex - 1] || "";
  return targetSegmentId
    ? { sourceSegmentId: normalizedSourceId, targetSegmentId, placement: "after" }
    : null;
}

export function __testApplyGraphDragPreviewMove(args) {
  return applyGraphDragPreviewMove(args);
}

export function __testResolveGraphDragCommitMove(args) {
  return resolveGraphDragCommitMove(args);
}

export function __testGetFinalPathGraphPreviewState() {
  return assemblyPageSession.finalPathGraphPreviewState;
}

export function bindFinalPathGraphDrag(host, store, deps = {}) {
  assertFinalPathGraphDragDeps(deps);
  if (typeof host?.addEventListener !== "function") {
    return;
  }
  if (host?.[FINAL_PATH_GRAPH_DRAG_BOUND]) {
    return;
  }
  host.addEventListener("pointerdown", (event) => {
    if (event.button !== 0 || event.ctrlKey || event.metaKey) {
      return;
    }
    const state = store.getState();
    if (state?.assembly?.activeTab !== "assembly" || String(state?.assembly?.finalPathViewMode || "").trim() !== "graph") {
      return;
    }
    const segmentNode = event.target?.closest?.("[data-final-path-segment-id][data-final-path-slot-left]") || null;
    const sourceSegmentId = normalizeSegmentId(segmentNode?.dataset?.finalPathSegmentId);
    if (!segmentNode || !sourceSegmentId) {
      return;
    }
    const targetChrName = resolveSegmentTargetChrName(segmentNode);
    const doc = segmentNode.ownerDocument || getDocumentObject();
    const resolveDragGraphRoot = () => resolveCurrentGraphRoot(host, targetChrName, doc);
    const cardNode = segmentNode.closest?.(".final-path-card")
      || (host?.matches?.(".final-path-card") ? host : host?.querySelector?.(".final-path-card"))
      || null;
    const resolveLiveCardNode = () => {
      if (host?.matches?.(".final-path-card") && host?.isConnected !== false) {
        return host;
      }
      if (cardNode && cardNode.isConnected !== false) {
        return cardNode;
      }
      return doc?.querySelector?.(".final-path-card") || host?.querySelector?.(".final-path-card") || cardNode;
    };
    const initialLayout = collectGraphLayoutContext(resolveDragGraphRoot());
    const sourceRect = initialLayout.slotRects[sourceSegmentId];
    if (!initialLayout.scrollWrapNode || !sourceRect) {
      return;
    }
    event.preventDefault();
    const windowObject = getWindowObject();
    const startClientX = Number(event.clientX || 0);
    const startClientY = Number(event.clientY || 0);
    const pointerOffsetWithinSegment = buildPointerLocalX(initialLayout.scrollWrapNode, startClientX) - sourceRect.left;
    const segmentLabel = resolveGraphSegmentDisplayLabel(segmentNode, sourceSegmentId);
    const canDragOutDelete = typeof deps.removeFinalPathRow === "function";
    let dragging = false;
    let liftedOut = false;
    let outsideCard = false;
    let floatingGhost = null;
    let previewSegmentIds = [...initialLayout.segmentIds];

    const clearOutsideDeleteVisuals = () => {
      resolveLiveCardNode()?.classList?.remove("is-drag-delete-outside");
      cardNode?.classList?.remove("is-drag-delete-outside");
      floatingGhost?.classList?.remove("is-drag-delete");
      const latestLayout = collectGraphLayoutContext(resolveDragGraphRoot());
      latestLayout.nodesById.get(sourceSegmentId)?.classList?.remove("is-drag-delete-source");
    };

    const removeFloatingVisuals = () => {
      clearOutsideDeleteVisuals();
      floatingGhost?.remove?.();
      floatingGhost = null;
    };

    const detachListeners = () => {
      windowObject?.removeEventListener?.("pointermove", onPointerMove, true);
      windowObject?.removeEventListener?.("pointerup", onPointerUp, true);
      windowObject?.removeEventListener?.("pointercancel", onCancel, true);
      windowObject?.removeEventListener?.("keydown", onKeyDown, true);
    };

    const cleanup = () => {
      removeFloatingVisuals();
      clearFinalPathGraphPreviewState();
      deps.rerender(host, store);
    };

    const onCancel = () => {
      detachListeners();
      if (!dragging) {
        removeFloatingVisuals();
        return;
      }
      dragging = false;
      liftedOut = false;
      outsideCard = false;
      cleanup();
    };

    const onKeyDown = (keyEvent) => {
      if (keyEvent?.key === "Escape") {
        keyEvent.preventDefault?.();
        keyEvent.stopImmediatePropagation?.();
        onCancel();
      }
    };

    const onPointerMove = (moveEvent) => {
      const moveClientX = Number(moveEvent.clientX || 0);
      const moveClientY = Number(moveEvent.clientY || 0);
      const deltaX = moveClientX - startClientX;
      const deltaY = moveClientY - startClientY;
      if (!dragging && Math.hypot(deltaX, deltaY) < GRAPH_DRAG_START_DISTANCE_PX) {
        return;
      }
      dragging = true;
      const liveCardNode = resolveLiveCardNode();
      const nextOutside = canDragOutDelete
        && isPointerOutsideFinalPathCard(liveCardNode?.getBoundingClientRect?.(), moveClientX, moveClientY);
      const nextLifted = nextOutside || (canDragOutDelete && Math.abs(deltaY) >= GRAPH_DRAG_LIFT_VERTICAL_PX);
      if (nextLifted) {
        if (!liftedOut) {
          liftedOut = true;
          if (previewSegmentIds.join("\u0000") !== initialLayout.segmentIds.join("\u0000")) {
            previewSegmentIds = [...initialLayout.segmentIds];
            clearFinalPathGraphPreviewState();
            deps.rerender(host, store);
          }
          const latestLayout = collectGraphLayoutContext(resolveDragGraphRoot());
          const latestNode = latestLayout.nodesById.get(sourceSegmentId);
          applyDragTransform(latestNode, 0);
          floatingGhost = createGraphFloatingBarGhost(doc, latestNode || segmentNode, segmentLabel, {
            clientX: startClientX,
            clientY: startClientY,
          });
          if (floatingGhost) {
            doc?.body?.appendChild?.(floatingGhost);
          }
        }
        outsideCard = nextOutside;
        const latestLayout = collectGraphLayoutContext(resolveDragGraphRoot());
        const latestNode = latestLayout.nodesById.get(sourceSegmentId);
        applyDragTransform(latestNode, 0);
        if (outsideCard) {
          const hintText = getAssemblyI18n(store.getState())?.finalPathDrag?.dragOutRemove
            || "Release to remove from Final Path";
          floatingGhost?.setAttribute?.("aria-label", hintText);
          floatingGhost?.classList?.add("is-drag-delete");
          latestNode?.classList?.add("is-drag-delete-source");
          liveCardNode?.classList?.add("is-drag-delete-outside");
        } else {
          clearOutsideDeleteVisuals();
          floatingGhost?.setAttribute?.("aria-label", segmentLabel);
        }
        positionGraphFloatingBarGhost(floatingGhost, windowObject, moveClientX, moveClientY);
        return;
      }
      if (liftedOut) {
        liftedOut = false;
        outsideCard = false;
        removeFloatingVisuals();
      }
      const currentLayout = collectGraphLayoutContext(resolveDragGraphRoot());
      const currentSourceRect = currentLayout.slotRects[sourceSegmentId];
      if (!currentLayout.scrollWrapNode || !currentSourceRect) {
        return;
      }
      const pointerLocalX = buildPointerLocalX(currentLayout.scrollWrapNode, moveClientX);
      const dragLeft = pointerLocalX - pointerOffsetWithinSegment;
      const dragRight = dragLeft + (currentSourceRect.right - currentSourceRect.left);
      const swapResult = applyGraphDragPreviewMove({
        previewSegmentIds,
        sourceSegmentId,
        dragLeft,
        dragRight,
        slotRects: currentLayout.slotRects,
      });
      if (swapResult.swapped) {
        previewSegmentIds = [...swapResult.previewSegmentIds];
        setFinalPathGraphPreviewState({
          selectedChrName: targetChrName || resolveCurrentFinalPathChrName(state?.assembly),
          previewSegmentOrder: previewSegmentIds,
        });
        deps.rerender(host, store);
      }
      const latestLayout = collectGraphLayoutContext(resolveDragGraphRoot());
      const latestSourceRect = latestLayout.slotRects[sourceSegmentId];
      const latestNode = latestLayout.nodesById.get(sourceSegmentId);
      if (!latestSourceRect || !latestNode) {
        return;
      }
      applyDragTransform(latestNode, dragLeft - latestSourceRect.left);
    };

    const onPointerUp = async () => {
      detachListeners();
      // A click has no preview to clean up. Rebuilding here erased selection,
      // focus and hover state even though no drag had actually started.
      if (!dragging) return;
      try {
        if (outsideCard && canDragOutDelete) {
          removeFloatingVisuals();
          clearFinalPathGraphPreviewState();
          await deps.removeFinalPathRow(host, store, {
            segmentId: sourceSegmentId,
            ...(targetChrName ? { targetChrName } : {}),
          });
          return;
        }
        const payload = resolveGraphDragCommitMove({
          originalSegmentIds: initialLayout.segmentIds,
          previewSegmentIds,
          sourceSegmentId,
        });
        if (payload) {
          setFinalPathGraphPreviewState({
            selectedChrName: targetChrName || resolveCurrentFinalPathChrName(state?.assembly),
            previewSegmentOrder: previewSegmentIds,
          });
          await deps.moveFinalPathRow(host, store, {
            ...payload,
            ...(targetChrName ? { targetChrName } : {}),
          });
        }
      } finally {
        cleanup();
      }
    };

    windowObject?.addEventListener?.("pointermove", onPointerMove, true);
    windowObject?.addEventListener?.("pointerup", onPointerUp, true);
    windowObject?.addEventListener?.("pointercancel", onCancel, true);
    windowObject?.addEventListener?.("keydown", onKeyDown, true);
  });
  host[FINAL_PATH_GRAPH_DRAG_BOUND] = true;
}
