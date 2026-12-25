import { DRAG_START_PX, nextDragIntent } from "./drag-gesture-intent.js";
import { resolveSubviewContigDropTarget } from "./contig-drop-target.js";
import { createFinalPathDragCopy } from "./final-path-append-preview.js";
import { resolveAssemblyCtgContextTarget, resolveSubviewFragmentContextTarget,
  resolveSubviewTrackPairContextTarget } from "./context-menu.js";
import { buildSubviewFinalPathContext } from "./final-path-contig-context.js";

const BOUND = Symbol("finalPathAppendDrag");
const SOURCE = "[data-track-contig-id][data-track-role], [data-subview-track-pair-contig-id], [data-subview-fragment-key]";
const ownerOf = node => node?.closest?.("[data-local-view-window]") || null;

export function resolveFinalPathDragSource(target) {
  if (!target?.closest?.(SOURCE)) return null;
  const fragmentNode = target.closest("[data-subview-fragment-key]");
  if (fragmentNode) {
    const fragment = resolveSubviewFragmentContextTarget(target);
    return fragment ? buildSubviewFinalPathContext(fragment) : null;
  }
  const local = resolveSubviewTrackPairContextTarget(target);
  return local ? buildSubviewFinalPathContext(local) : resolveAssemblyCtgContextTarget(target);
}

function captureTableRowRects(surface) {
  if (typeof surface?.querySelectorAll !== "function") return null;
  const rows = Array.from(surface.querySelectorAll("[data-final-path-row-id]") || []);
  return rows.map((row) => {
    const rect = row?.getBoundingClientRect?.();
    const top = Number(rect?.top);
    const bottom = Number(rect?.bottom);
    const midY = Number.isFinite(top) && Number.isFinite(bottom)
      ? (top + bottom) / 2
      : Number.NaN;
    return { row, top, bottom, midY };
  });
}

function resolveGraphInsertPosition(surface, point) {
  if (!point || !Number.isFinite(point.x) || typeof surface?.querySelectorAll !== "function") {
    return null;
  }
  const segments = Array.from(
    surface.querySelectorAll("[data-final-path-segment-id][data-final-path-slot-left]") || [],
  );
  const svg = surface.querySelector?.("[data-final-path-graph-svg]") || surface.querySelector?.("svg") || null;
  const svgRect = svg?.getBoundingClientRect?.();
  const surfaceRect = surface.getBoundingClientRect?.();
  let pointerLocalX = Number.NaN;
  if (svg && svgRect && Number(svgRect.width) > 0 && Number.isFinite(Number(svgRect.left))) {
    const viewBoxWidth = Number(svg.viewBox?.baseVal?.width || svg.getAttribute?.("width") || svgRect.width);
    if (Number.isFinite(viewBoxWidth) && viewBoxWidth > 0) {
      pointerLocalX = (point.x - svgRect.left) * (viewBoxWidth / svgRect.width);
    }
  }
  if (!Number.isFinite(pointerLocalX) && surfaceRect && Number.isFinite(Number(surfaceRect.left))) {
    pointerLocalX = point.x - surfaceRect.left + Number(surface.scrollLeft || 0);
  }
  if (!Number.isFinite(pointerLocalX)) {
    return segments.length === 0 ? { insertIndex: 0, segmentCount: 0 } : null;
  }
  let insertIndex = segments.length;
  for (let i = 0; i < segments.length; i += 1) {
    const node = segments[i];
    const left = Number(node?.dataset?.finalPathSlotLeft);
    const right = Number(node?.dataset?.finalPathSlotRight);
    const rawMid = Number(node?.dataset?.finalPathSlotMid);
    const mid = Number.isFinite(rawMid) ? rawMid : (left + right) / 2;
    if (Number.isFinite(mid) && pointerLocalX < mid) {
      insertIndex = i;
      break;
    }
  }
  return { insertIndex, segmentCount: segments.length };
}

function resolveTableInsertPosition(surface, point, rowRectsSnapshot = null) {
  if (!point || !Number.isFinite(point.y) || typeof surface?.querySelectorAll !== "function") {
    return null;
  }
  const entries = Array.isArray(rowRectsSnapshot) ? rowRectsSnapshot : captureTableRowRects(surface);
  if (!entries) return null;
  if (!entries.length) {
    return { insertIndex: 0, segmentCount: 0 };
  }
  let insertIndex = entries.length;
  for (let i = 0; i < entries.length; i += 1) {
    const midY = entries[i]?.midY;
    if (Number.isFinite(midY) && point.y < midY) {
      insertIndex = i;
      break;
    }
  }
  return { insertIndex, segmentCount: entries.length };
}

export function resolveFinalPathDropTarget(target, point = null, options = {}) {
  const matched = target?.closest?.("[data-final-path-graph-viewport], [data-final-path-card-list], .final-path-card-table-body");
  if (!matched) return null;
  const surface = matched.matches?.(".final-path-card-table-body")
    ? (matched.querySelector?.("[data-final-path-card-list]") || matched)
    : matched;
  const card = surface?.closest?.(".final-path-card");
  const mode = String(card?.dataset?.finalPathViewMode || "").trim();
  if (!surface || !card || !["graph", "table"].includes(mode)) return null;
  const destination = surface.closest("[data-final-path-target-chr-name]");
  const targetChrName = String(destination?.dataset?.finalPathTargetChrName || "").trim();
  if (!targetChrName) return null;
  const position = mode === "table"
    ? resolveTableInsertPosition(surface, point, options.rowRectsSnapshot)
    : resolveGraphInsertPosition(surface, point);
  return {
    kind: "final",
    mode,
    surface,
    targetChrName,
    ...(position ? position : {}),
  };
}

function formatDropCaption(labels, target, isLocalSource) {
  if (!target) return labels.drag;
  if (target.kind === "local") {
    const laneLabel = labels[target.lane] || target.lane;
    const precise = Number.isFinite(Number(target.dropXbp));
    const template = isLocalSource
      ? (precise && labels.moveLaneAt) || labels.moveLane
      : (precise && labels.addLaneAt) || labels.addLane;
    return template?.replace("{lane}", laneLabel) || labels.drag;
  }
  const path = target.targetChrName;
  if (Number.isInteger(target.insertIndex) && Number.isInteger(target.segmentCount)) {
    const pos = String(target.insertIndex + 1);
    if (target.segmentCount === 0 && labels.dropFirst) {
      return labels.dropFirst.replace("{path}", path).replace("{pos}", pos);
    }
    if (target.insertIndex === 0 && labels.dropStart) {
      return labels.dropStart.replace("{path}", path).replace("{pos}", pos);
    }
    if (target.insertIndex >= target.segmentCount && labels.dropEndAt) {
      return labels.dropEndAt.replace("{path}", path).replace("{pos}", pos);
    }
    if (target.insertIndex > 0 && target.insertIndex < target.segmentCount && labels.dropAt) {
      return labels.dropAt.replace("{path}", path).replace("{pos}", pos);
    }
  }
  return labels.drop.replace("{path}", path);
}

function scopeOf(state) {
  return JSON.stringify([state.session?.workspacePath, state.session?.projectId,
    state.activeRoute, state.assembly?.activeTab, state.assembly?.selectedChrName, state.assembly?.supportDatasetId]);
}

export function bindFinalPathAppendDrag(host, store, deps) {
  const root = ownerOf(host) || host?.closest?.("#route-host") || host;
  const doc = root?.ownerDocument;
  if (!root?.addEventListener || !doc?.elementFromPoint) return null;
  if (root[BOUND]) { root[BOUND].deps = deps; return root[BOUND]; }
  const win = doc.defaultView;
  let gesture = null, frame = null, suppressClickUntil = 0, probeTimer = null;
  const runtime = { deps, cancel, destroy };
  root[BOUND] = runtime;

  function isCurrent() {
    if (!gesture || root.isConnected === false || root.hidden || gesture.source.isConnected === false
      || store.isLocalViewAlive?.() === false) return false;
    const state = store.getState();
    return scopeOf(state) === gesture.scope && !state.assembly?.loading && !state.assembly?.mainViewHistory?.inFlight
      && !state.assembly?.sourceEditingReloadRequired
      && state.assembly?.chrCtgs === gesture.main && state.assembly?.supportChrCtgs === gesture.support
      && state.assembly?.refTrackMembers === gesture.reference
      && state.assembly?.subviewWorkspace?.generation === gesture.generation
      && (!store.localViewRootStore || state.assembly?.subview?.summary === gesture.summary);
  }
  function clearTablePlaceholder() {
    if (!gesture) return;
    if (gesture.hiddenEmptyRow) {
      gesture.hiddenEmptyRow.classList?.remove("is-hidden-for-drop");
      gesture.hiddenEmptyRow = null;
    }
    if (gesture.tablePlaceholder) {
      gesture.tablePlaceholder.remove?.();
      gesture.tablePlaceholder = null;
    }
  }
  function clearTarget() {
    gesture?.target?.surface?.classList.remove("is-final-path-append-target");
    gesture?.target?.surface?.classList.remove("is-final-path-table-drop-active");
    clearTablePlaceholder();
    gesture?.preview?.remove?.();
    if (gesture) {
      gesture.target = null;
      gesture.preview = null;
      gesture.laneCursor = null;
      gesture.tableRowSnapshot = null;
      gesture.tableSnapshotSurface = null;
    }
  }
  function mountTablePlaceholder(surface, placeholder, insertIndex) {
    clearTablePlaceholder();
    if (!surface || !placeholder || typeof surface.insertBefore !== "function") {
      return false;
    }
    const realRows = Array.from(surface.querySelectorAll?.("[data-final-path-row-id]") || []);
    if (!realRows.length) {
      const emptyRow = surface.querySelector?.("[data-final-path-empty-row]") || null;
      if (emptyRow) {
        emptyRow.classList?.add("is-hidden-for-drop");
        gesture.hiddenEmptyRow = emptyRow;
      }
      surface.appendChild?.(placeholder);
    } else if (Number.isInteger(insertIndex) && insertIndex >= 0 && insertIndex < realRows.length) {
      surface.insertBefore(placeholder, realRows[insertIndex]);
    } else {
      surface.appendChild?.(placeholder);
    }
    gesture.tablePlaceholder = placeholder;
    return true;
  }
  function isOwnOverlayNode(node) {
    if (!node || !gesture) return false;
    return Boolean(
      (gesture.ghost && (node === gesture.ghost || gesture.ghost.contains?.(node)))
      || (gesture.preview && (node === gesture.preview || gesture.preview.contains?.(node))),
    );
  }
  function hitNodeAt(point) {
    const targetDoc = point?.document;
    if (!targetDoc?.elementFromPoint) return null;
    const node = targetDoc.elementFromPoint(point.x, point.y);
    if (!isOwnOverlayNode(node)) return node;
    if (typeof targetDoc.elementsFromPoint === "function") {
      const stack = targetDoc.elementsFromPoint(point.x, point.y) || [];
      return stack.find((el) => !isOwnOverlayNode(el)) || null;
    }
    return null;
  }
  function targetAt(point) {
    const node = hitNodeAt(point);
    const snapshot = gesture?.tableRowSnapshot;
    const rawFinal = resolveFinalPathDropTarget(node, point);
    if (rawFinal) {
      if (rawFinal.mode === "table") {
        if (gesture?.tableSnapshotSurface === rawFinal.surface && Array.isArray(snapshot)) {
          return resolveFinalPathDropTarget(node, point, { rowRectsSnapshot: snapshot });
        }
        return rawFinal;
      }
      return rawFinal;
    }
    if (!runtime.deps.dropLocal) return null;
    const local = resolveSubviewContigDropTarget(node, point.y, point.x);
    if (!local) return null;
    // Local-to-local copies are not implicit: this gesture only moves within
    // its source task, while Main may add to any visible task.
    if (gesture.owner && (local.id !== gesture.owner.dataset.localViewWindow
      || local.lane === gesture.localContext?.slot)) return null;
    return local;
  }
  function syncGraphPreviewScroll(overlay, targetSurface) {
    const scroll = overlay?.querySelector?.("[data-final-path-append-preview-scroll]");
    if (!scroll) return;
    const baseScrollLeft = Number(targetSurface?.scrollLeft || 0);
    if (Number.isFinite(baseScrollLeft) && baseScrollLeft >= 0) {
      scroll.scrollLeft = baseScrollLeft;
    }
    const candidateNode = scroll.querySelector?.(".is-final-path-append-candidate");
    const slotLeft = Number(candidateNode?.dataset?.finalPathSlotLeft);
    const slotRight = Number(candidateNode?.dataset?.finalPathSlotRight);
    const clientWidth = Number(scroll.clientWidth || 0);
    if (Number.isFinite(slotLeft) && Number.isFinite(slotRight) && clientWidth > 0) {
      if (slotRight > scroll.scrollLeft + clientWidth - 12) {
        scroll.scrollLeft = Math.max(0, slotRight - clientWidth + 24);
      } else if (slotLeft < scroll.scrollLeft + 12) {
        scroll.scrollLeft = Math.max(0, slotLeft - 24);
      }
    } else if (gesture.previewNeedsScroll) {
      scroll.scrollLeft = Math.max(0, scroll.scrollWidth - scroll.clientWidth);
      scroll.scrollTop = Math.max(0, scroll.scrollHeight - scroll.clientHeight);
    }
  }
  function position(point = gesture?.point) {
    if (!gesture?.ghost) return;
    gesture.point = point;
    const target = targetAt(point);
    const targetDoc = point?.document;
    if (!targetDoc) { clearTarget(); gesture.ghost.style.display = "none"; return; }
    const peer = targetDoc.defaultView;
    const ghost = gesture.ghost;
    if (ghost.ownerDocument !== targetDoc) targetDoc.body.appendChild(ghost);
    ghost.style.display = "";
    if (gesture.barOnly && gesture.dragMetrics) {
      const { grabOffsetX, grabOffsetY } = gesture.dragMetrics;
      ghost.style.left = `${Math.round(point.x - grabOffsetX)}px`;
      ghost.style.top = `${Math.round(point.y - grabOffsetY)}px`;
    } else {
      const ghostWidth = Number(ghost.offsetWidth || 0);
      const ghostHeight = Number(ghost.offsetHeight || 0);
      ghost.style.left = `${Math.max(0, Math.min(point.x + 16, peer.innerWidth - ghostWidth - 8))}px`;
      ghost.style.top = `${Math.max(0, Math.min(point.y + 16, peer.innerHeight - ghostHeight - 8))}px`;
    }

    const surfaceChanged = target?.surface !== gesture.target?.surface;
    const laneChanged = target?.lane !== gesture.target?.lane;
    const insertIndexChanged = target?.kind === "final" && target?.insertIndex !== gesture.target?.insertIndex;

    if (surfaceChanged || laneChanged || insertIndexChanged) {
      const preservedSnapshot = !surfaceChanged && target?.mode === "table" ? gesture.tableRowSnapshot : null;
      const preservedSnapshotSurface = !surfaceChanged && target?.mode === "table" ? gesture.tableSnapshotSurface : null;
      clearTarget();
      if (preservedSnapshot && preservedSnapshotSurface) {
        gesture.tableRowSnapshot = preservedSnapshot;
        gesture.tableSnapshotSurface = preservedSnapshotSurface;
      } else if (target?.kind === "final" && target?.mode === "table") {
        gesture.tableRowSnapshot = captureTableRowRects(target.surface);
        gesture.tableSnapshotSurface = target.surface;
      }
      gesture.target = target;
      const labels = runtime.deps.labels(store.getState());
      if (target?.kind === "final" && runtime.deps.preview) {
        const previewNode = runtime.deps.preview(targetDoc, store.getState(), gesture.context, target, labels);
        if (previewNode) {
          if (previewNode.getAttribute?.("data-final-path-drop-placeholder") === "1") {
            if (!mountTablePlaceholder(target.surface, previewNode, target.insertIndex)) {
              targetDoc.body.appendChild(previewNode);
              gesture.preview = previewNode;
            }
          } else {
            gesture.preview = previewNode;
            targetDoc.body.appendChild(gesture.preview);
            gesture.previewNeedsScroll = true;
          }
        } else {
          gesture.target = null;
        }
      } else if (target?.kind === "local") {
        gesture.preview = targetDoc.createElement("div");
        gesture.preview.className = "contig-drop-lane-preview";
        const cursor = targetDoc.createElement("div");
        cursor.className = "contig-drop-lane-cursor";
        gesture.preview.appendChild?.(cursor);
        gesture.laneCursor = cursor;
        targetDoc.body.appendChild(gesture.preview);
      }
    }
    // Geometry may move during autoscroll even though the destination is unchanged.
    if (gesture.target && target) gesture.target = target;
    if (gesture.target?.kind === "final" && gesture.target?.mode === "table" && gesture.tablePlaceholder) {
      gesture.target.surface.classList.add("is-final-path-table-drop-active");
    } else {
      gesture.target?.surface.classList.add("is-final-path-append-target");
    }
    if (gesture.preview) {
      const rect = target?.kind === "local" ? target.rect : gesture.target.surface.getBoundingClientRect();
      Object.assign(gesture.preview.style, { left: `${rect.left}px`, top: `${rect.top}px`,
        width: `${rect.width}px`, height: `${rect.height ?? Math.max(1, rect.bottom - rect.top)}px` });
      if (target?.kind === "local" && gesture.laneCursor?.style) {
        if (Number.isFinite(Number(target.indicatorClientX))) {
          const offsetLeft = Math.max(2, Math.min(Math.max(2, rect.width - 2), target.indicatorClientX - rect.left));
          gesture.laneCursor.style.display = "";
          gesture.laneCursor.style.left = `${Math.round(offsetLeft)}px`;
        } else {
          gesture.laneCursor.style.display = "none";
        }
      } else if (gesture.previewNeedsScroll) {
        syncGraphPreviewScroll(gesture.preview, gesture.target.surface);
        gesture.previewNeedsScroll = false;
      }
    }
    ghost.classList.toggle("is-valid", Boolean(gesture.target));
    const labels = runtime.deps.labels(store.getState());
    const captionText = formatDropCaption(labels, gesture.target, Boolean(gesture.owner));
    ghost.setAttribute("aria-label", captionText);
    if (!gesture.barOnly) {
      ghost.textContent = captionText;
    }
  }
  function scrollFrame() {
    frame = null;
    if (gesture?.intent !== "lifted") return;
    if (!isCurrent()) { cancel(); return; }
    const point = gesture.point;
    const targetDoc = point?.document;
    const scroller = targetDoc && (
      gesture.target?.surface?.closest?.(".main-stage")
      || targetDoc.querySelector?.(".main-stage")
      || gesture.target?.surface?.closest?.(".stage-panel")
      || targetDoc.scrollingElement
    );
    const rect = scroller === targetDoc?.scrollingElement
      ? { top: 0, bottom: targetDoc?.defaultView?.innerHeight } : scroller?.getBoundingClientRect();
    if (rect && scroller) {
      const delta = point.y > rect.bottom - 48 ? 16 : point.y < rect.top + 48 ? -16 : 0;
      if (delta) {
        const prevScrollTop = Number(scroller.scrollTop || 0);
        scroller.scrollTop = prevScrollTop + delta;
        if (Number(scroller.scrollTop || 0) !== prevScrollTop) {
          if (gesture.tableSnapshotSurface) {
            clearTablePlaceholder();
            gesture.tableRowSnapshot = captureTableRowRects(gesture.tableSnapshotSurface);
            if (gesture.target?.mode === "table") {
              gesture.target = { ...gesture.target, insertIndex: null };
            }
          }
          position();
        }
      }
    }
    frame = win.requestAnimationFrame(scrollFrame);
  }
  function startTransfer() {
    runtime.deps.cancelHorizontal?.(root);
    const ghost = doc.createElement("div");
    ghost.className = "final-path-append-ghost"; ghost.setAttribute("role", "status");
    const copy = createFinalPathDragCopy(doc, gesture.originalTarget, {
      clientX: gesture.startX,
      clientY: gesture.startY,
    });
    if (copy) {
      ghost.classList.add("is-bar-only");
      ghost.appendChild(copy);
      gesture.barOnly = true;
      gesture.dragMetrics = copy.__dragMetrics || null;
    }
    doc.body.appendChild(ghost); gesture.ghost = ghost;
    frame = win.requestAnimationFrame(scrollFrame);
    if (runtime.deps.dragPoint) void pollDesktop(gesture);
  }
  async function pollDesktop(active) {
    try {
      const point = await runtime.deps.dragPoint();
      if (gesture !== active || active.finishing) return;
      if (!isCurrent() || point?.escape) { cancel(); return; }
      position(point);
      if (point?.pressed === false) { await finish(point); return; }
      probeTimer = win.setTimeout(() => { void pollDesktop(active); }, 32);
    } catch (error) {
      if (gesture !== active) return;
      cancel(); runtime.deps.onError?.(root, store, error);
    }
  }
  function onDown(event) {
    if (event.defaultPrevented || event.button !== 0 || event.ctrlKey || event.metaKey || event.altKey || gesture
      || ownerOf(event.target) !== ownerOf(root)) return;
    const context = resolveFinalPathDragSource(event.target);
    if (!context) return;
    const state = store.getState();
    if (state.assembly?.loading || state.assembly?.mainViewHistory?.inFlight || state.assembly?.sourceEditingReloadRequired) return;
    gesture = { context, intent: "pending", scope: scopeOf(state), source: event.target.closest(SOURCE), originalTarget: event.target,
      owner: ownerOf(event.target), localContext: resolveSubviewFragmentContextTarget(event.target)
        || resolveSubviewTrackPairContextTarget(event.target), pointerId: event.pointerId,
      startX: event.clientX, startY: event.clientY, x: event.clientX, y: event.clientY,
      point: { document: doc, x: event.clientX, y: event.clientY },
      generation: state.assembly?.subviewWorkspace?.generation,
      main: state.assembly.chrCtgs, support: state.assembly.supportChrCtgs,
      reference: state.assembly.refTrackMembers, summary: state.assembly.subview?.summary };
    // Observe until vertical/cross-view intent is established; horizontal
    // position previews and click selection remain available without a mode switch.
    root.dataset.viewContigGesture = "pending";
    try { root.setPointerCapture?.(event.pointerId); } catch { /* synthetic pointer */ }
    win.addEventListener("pointermove", onMove, true);
    win.addEventListener("pointerup", onUp, true);
    win.addEventListener("pointercancel", cancel, true);
    win.addEventListener("keydown", onKey, true);
    win.addEventListener("blur", cancel);
  }
  function onMove(event) {
    if (!gesture || gesture.finishing || event.pointerId !== gesture.pointerId) return;
    if (!isCurrent()) { cancel(); return; }
    gesture.x = event.clientX; gesture.y = event.clientY;
    const dx = gesture.x - gesture.startX, dy = gesture.y - gesture.startY;
    if (Math.hypot(dx, dy) >= DRAG_START_PX && root.dataset.viewContigGesture !== "drag") {
      root.dataset.viewContigGesture = "drag";
      // Ref bands do not enter the positional controller (which prevents the
      // native selection default). Clear any residual range only for a real
      // drag, never for a click, modified selection, or ordinary text copying.
      const selection = doc.getSelection?.();
      if (selection && !selection.isCollapsed) selection.removeAllRanges();
    }
    const outside = gesture.x < 0 || gesture.y < 0 || gesture.x >= win.innerWidth || gesture.y >= win.innerHeight;
    const previous = gesture.intent;
    gesture.intent = nextDragIntent(previous, {
      dx, dy, outside,
      hasDropDestination: previous !== "lifted" && Boolean(targetAt({ document: doc, x: gesture.x, y: gesture.y })),
    });
    if (gesture.intent !== "lifted") return;
    event.preventDefault(); event.stopImmediatePropagation();
    if (previous !== "lifted") startTransfer();
    // Native polling uses physical desktop hit testing. Never overwrite it with
    // client coordinates from a captured pointer outside its source window.
    if (!runtime.deps.dragPoint) position({ document: doc, x: gesture.x, y: gesture.y });
  }
  async function finish(point) {
    const active = gesture;
    if (!active || active.finishing) return;
    active.finishing = true;
    if (isCurrent() && active.intent === "lifted") position(point);
    const valid = isCurrent(), { target, context, localContext, intent } = active;
    cancel();
    if (!valid || intent !== "lifted" || !target) return;
    try {
      if (target.kind === "local") await runtime.deps.dropLocal(root, store, {
        target, context, localContext, sourceWindowId: active.owner?.dataset.localViewWindow || null,
        workspaceGeneration: active.generation,
      });
      else {
        const appendOptions = { targetChrName: target.targetChrName };
        if (Number.isInteger(target.insertIndex) && target.insertIndex >= 0) {
          appendOptions.insertIndex = target.insertIndex;
        }
        await runtime.deps.append(root, store, context, appendOptions);
      }
    } catch (error) { runtime.deps.onError?.(root, store, error); }
  }
  function onUp(event) {
    if (!gesture || gesture.finishing || event.pointerId !== gesture.pointerId) return;
    if (gesture.intent !== "lifted") { cancel(); return; }
    event.preventDefault(); event.stopImmediatePropagation();
    const active = gesture;
    if (runtime.deps.dragPoint) {
      // A final, fresh native hit test is required; a stale hover is not a drop.
      active.finishing = true;
      void runtime.deps.dragPoint().then(point => {
        if (gesture !== active) return;
        active.finishing = false;
        if (point?.escape) cancel(); else void finish(point);
      }, error => { if (gesture === active) { cancel(); runtime.deps.onError?.(root, store, error); } });
    } else void finish({ document: doc, x: event.clientX, y: event.clientY });
  }
  function onLostPointerCapture(event) {
    if (!gesture || event.pointerId !== gesture.pointerId || gesture.finishing) return;
    if (gesture.intent !== "lifted") runtime.deps.cancelHorizontal?.(root);
    cancel();
  }
  function onKey(event) {
    if (!gesture || event.key !== "Escape") return;
    event.preventDefault(); event.stopImmediatePropagation();
    if (gesture.intent !== "lifted") runtime.deps.cancelHorizontal?.(root);
    cancel();
  }
  function onNativeSelection(event) {
    // Do not prevent pointerdown: the horizontal editor still needs to observe
    // it. Cancel only native text selection/HTML dragging during this gesture.
    if (gesture) event.preventDefault();
  }
  function onClick(event) {
    if (Date.now() >= suppressClickUntil) return;
    event.preventDefault(); event.stopImmediatePropagation();
  }
  function cancel() {
    if (!gesture) return;
    clearTarget();
    if (gesture.intent === "lifted") suppressClickUntil = Date.now() + 300;
    gesture.ghost?.remove();
    const pointerId = gesture.pointerId;
    gesture = null;
    delete root.dataset.viewContigGesture;
    try { root.releasePointerCapture?.(pointerId); } catch { /* already released */ }
    if (frame !== null) win.cancelAnimationFrame(frame);
    if (probeTimer !== null) win.clearTimeout(probeTimer);
    frame = probeTimer = null;
    win.removeEventListener("pointermove", onMove, true);
    win.removeEventListener("pointerup", onUp, true);
    win.removeEventListener("pointercancel", cancel, true);
    win.removeEventListener("keydown", onKey, true);
    win.removeEventListener("blur", cancel);
  }
  function destroy() {
    cancel(); root.removeEventListener("selectstart", onNativeSelection, true); root.removeEventListener("dragstart", onNativeSelection, true);
    root.removeEventListener("lostpointercapture", onLostPointerCapture); root.removeEventListener("pointerdown", onDown, true); root.removeEventListener("click", onClick, true);
    delete root[BOUND];
  }
  root.addEventListener("selectstart", onNativeSelection, true);
  root.addEventListener("dragstart", onNativeSelection, true);
  root.addEventListener("lostpointercapture", onLostPointerCapture);
  root.addEventListener("pointerdown", onDown, true);
  root.addEventListener("click", onClick, true);
  return runtime;
}
