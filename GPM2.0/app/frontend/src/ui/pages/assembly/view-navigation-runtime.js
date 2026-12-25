import { createBandZoomPreview, syncBandCanvasViewport, WINDOWED_CANVAS_MIN_SCENE_WIDTH } from "./band-canvas-runtime.js";
import { fullRangeTextMatrix, IDENTITY_MATRIX, inverseMatrix, multiplyMatrix } from "./full-range-drag-geometry.js";
import { resolveMainAlignmentContextTarget } from "./main-alignment-anchors.js";
import { hideAppTooltips } from "../../app-tooltip-runtime.js";
import { bindDelegatedDelayedFloatingClose, cancelDelayedFloatingClose } from "../floating-menu-runtime.js";
import { resolveTrackPrefs } from "./track-prefs.js";
import { readTrackViewportMetrics } from "./track-viewport.js";
import {
  buildViewNavTicks,
  clampViewRange,
  estimateViewNavTextWidth,
  formatViewSpan,
  moveViewRange,
  parseViewSpan,
  readViewNavigationGeometry,
  resolveViewNavSpanPlacement,
  zoomViewRange,
} from "./view-navigation-state.js";
import { renderViewNavigation, localizeViewNavigation, viewNavText, isViewNavigationContextMenuTarget } from "./view-navigation-ui.js";
import { VIEW_CONTIG_TARGET, VIEW_CONTROL_TARGET } from "./view-interaction.js";
import { assemblyPageSession } from "./page-session.js";
import { updateSubviewCompositionViewport } from "./subview-history-state.js";

const BOUND = Symbol("assemblyViewNavigation");
const COMPACT_WINDOW_PX = 48;
const MIN_WINDOW_GRIP_PX = 24;
const viewKeyFor = (role) => role === "primary" ? "trackView" : "subviewTrackView";
const localViewOwner = node => {
  const owner = node?.closest?.("[data-local-view-window]");
  return owner?.dataset?.localViewWindow ? owner : null;
};
const navigationRoot = host => localViewOwner(host) || host?.closest?.("#route-host") || host;
const scrollSelector = (role) => `.assembly-track-scroll[data-track-role='${role}']`;

function readZoomCTM(node, invert = false) {
  try {
    const matrix = node?.getCTM?.();
    if (!matrix) return null;
    const { a, b, c, d, e, f } = matrix;
    const values = [a, b, c, d, e, f];
    if (!values.every(Number.isFinite)) return null;
    return invert ? inverseMatrix(values) : values;
  } catch {
    return null;
  }
}

function inlineBarWidth(svg, node) {
  if (!node.classList?.contains?.("track-ctg-label") || node.classList.contains("is-outside")) return 0;
  let group = node.closest?.(".track-ctg-group, .subview-track-ctg-group, [data-subview-rect-width]");
  // Pairwise Local labels are painted after the anchor lines, outside the bar groups.
  if (!group) {
    const slot = node.getAttribute("data-subview-label-slot");
    if (slot === "top" || slot === "bottom") group = svg.querySelector?.(`[data-subview-track-slot="${slot}"]`);
  }
  const bar = group?.querySelector?.("rect.track-ctg, rect.track-reference-member, rect.track-reference-bar");
  return Number(bar?.getAttribute?.("width") || 0);
}

// Read the unprojected SVG once per gesture. All subsequent label updates
// use these snapshots, including for rotated text and translated groups.
function captureZoomTexts(svg) {
  const labels = [], ticks = [];
  const svgInverse = readZoomCTM(svg, true);
  for (const node of svg.querySelectorAll?.("text") || []) {
    if (node.closest?.("defs, clipPath, mask")) continue;
    const { style } = node;
    const x = Number(node.getAttribute("x") || 0), y = Number(node.getAttribute("y") || 0);
    const matrix = svgInverse && readZoomCTM(node);
    const group = node.parentNode || node.parentElement || svg;
    const groupCTM = matrix && group !== svg && readZoomCTM(group);
    const parent = groupCTM ? multiplyMatrix(svgInverse, groupCTM) : IDENTITY_MATRIX;
    let original = null;
    if (matrix && (group === svg || groupCTM)) {
      try {
        original = multiplyMatrix(inverseMatrix(parent), multiplyMatrix(svgInverse, matrix));
      } catch { /* singular parent: use the x anchor */ }
    }
    const textWidth = typeof node.getComputedTextLength === "function" ? Number(node.getComputedTextLength() || 0) : 0;
    const textAnchor = node.getAttribute("text-anchor") || "start";
    const tick = node.classList?.contains?.("track-tick-label");
    (tick ? ticks : labels).push({
      style, transform: style.transform, transformOrigin: style.transformOrigin, visibility: style.visibility,
      x, y, parent, original, textWidth, barWidth: inlineBarWidth(svg, node), tick,
      leftOffset: textAnchor === "end" ? -textWidth : textAnchor === "middle" ? -textWidth / 2 : 0,
    });
  }
  return labels.concat(ticks.sort((a, b) => a.x - b.x));
}

function projectZoomTexts(texts, scale) {
  const inverse = 1 / scale;
  let lastRight = -Infinity;
  for (const { style, x, y, original, parent, barWidth, textWidth, tick, leftOffset, visibility } of texts) {
    style.transformOrigin = "0 0";
    style.transform = original
      ? `matrix(${fullRangeTextMatrix(original, parent, x, y, scale).join(",")})`
      : `matrix(${inverse},0,0,1,${x * (1 - inverse)},0)`;
    let hidden = false;
    if (scale < 1 && textWidth > 0) {
      if (tick) {
        const left = x * scale + leftOffset;
        hidden = left < lastRight + 8;
        if (!hidden) lastRight = left + textWidth;
      } else if (barWidth > 0) {
        hidden = barWidth * scale < textWidth + 6;
      }
    }
    style.visibility = hidden ? "hidden" : visibility;
  }
}

// One controller per route host: partial main/local replacement must not add gesture owners.
export function bindAssemblyViewNavigation(host, store, deps = {}) {
  const root = navigationRoot(host);
  const document = root?.ownerDocument;
  if (!document?.createElement || !root?.querySelectorAll || !root?.addEventListener) return;
  const window = document.defaultView || globalThis.window;
  if (!root[BOUND]) root[BOUND] = createController(root, store, window);
  const controller = root[BOUND];
  controller.deps = deps;
  controller.mount();
}

export function syncExistingAssemblyViewNavigation(host) {
  navigationRoot(host)?.[BOUND]?.mount();
}

export function unbindAssemblyViewNavigation(host) {
  const root = navigationRoot(host);
  root?.[BOUND]?.dispose();
  if (root) delete root[BOUND];
}

function createController(root, store, window) {
  const tickCloseTimer = Symbol("tickCloseTimer");
  const controller = { deps: {}, roles: {}, gesture: null, frame: null, pending: null, persistTimers: new Map(), suppressClickUntil: 0, applyingRange: false };
  const listeners = [], scrollListeners = new Map(), resizeObservers = new Map();
  const escapeTickHtml = (value) => String(value ?? "").replaceAll("&", "&amp;").replaceAll("<", "&lt;").replaceAll(">", "&gt;");
  const renderAxisTicks = (ticksEl, domain, axisWidth) => {
    if (!ticksEl) return;
    if (!domain || !(axisWidth > 0)) {
      if (ticksEl.dataset?.tickSignature) {
        ticksEl.innerHTML = "";
        ticksEl.dataset.tickSignature = "";
      }
      return;
    }
    const signature = `${Math.round(domain.start)}:${Math.round(domain.end)}:${Math.round(axisWidth)}`;
    if (ticksEl.dataset?.tickSignature === signature) return;
    const ticks = buildViewNavTicks(domain, axisWidth);
    ticksEl.innerHTML = ticks.map((tick) => {
      const pct = tick.pct.toFixed(4);
      const labelMarkup = tick.showLabel
        ? `<span class="view-nav-tick-label is-${tick.anchor}">${escapeTickHtml(tick.label)}</span>`
        : "";
      return `<span class="view-nav-tick is-${tick.anchor}" style="left:${pct}%">${labelMarkup}</span>`;
    }).join("");
    if (ticksEl.dataset) ticksEl.dataset.tickSignature = signature;
  };
  const listen = (target, type, callback, options) => {
    target?.addEventListener(type, callback, options);
    listeners.push(() => target?.removeEventListener(type, callback, options));
  };
  const gestureObserver = window?.MutationObserver ? new window.MutationObserver(() => {
    const gesture = controller.gesture;
    if (gesture && (!root.isConnected || !gesture.scroll?.isConnected || gesture.scroll !== scrollFor(gesture.role))) endGesture(true);
  }) : null;
  const requestFrame = (fn) => window?.requestAnimationFrame?.(fn) ?? setTimeout(fn, 16);
  const cancelFrame = (id) => { if (window?.cancelAnimationFrame) window.cancelAnimationFrame(id); else clearTimeout(id); };
  const locale = () => store.getState()?.locale || store.getState()?.assembly?.locale || "zh";
  const owns = node => localViewOwner(node) === localViewOwner(root);
  const scrollFor = (role) => {
    const scroll = root.querySelector(scrollSelector(role));
    return owns(scroll) ? scroll : null;
  };
  const geometryFor = (role) => {
    const scroll = scrollFor(role);
    return readViewNavigationGeometry(scroll, readTrackViewportMetrics(scroll, role));
  };
  const roleOf = (node) => owns(node) ? node?.closest?.("[data-view-navigation]")?.dataset?.viewNavigation
    || node?.closest?.(".assembly-track-scroll[data-track-role]")?.dataset?.trackRole : null;
  const contextKey = (role) => {
    const state = store.getState(), a = state.assembly || {};
    return `${state.session?.projectId || ""}:${a.selectedChrName || ""}:${role === "primary" ? `${a.supportDatasetId || ""}:${a.primaryTrackDatasetId || a.trackView?.primaryTrackDatasetId || ""}` : JSON.stringify(a.subview?.summary || {})}`;
  };
  function persist(role, viewKey = viewKeyFor(role)) {
    clearTimeout(controller.persistTimers.get(viewKey));
    const key = contextKey(role);
    controller.persistTimers.set(viewKey, setTimeout(() => {
      controller.persistTimers.delete(viewKey);
      if (!root.isConnected || key !== contextKey(role) || !scrollFor(role)) return;
      if (viewKey === "trackView") void controller.deps.persistMainTrackViewState?.(root, store);
      else if (role === "subview" && store.getState().assembly?.subview?.summary?.mode === "composition") {
        void controller.deps.persistProjectAssemblyViewStateFromStore?.(root, store);
      }
    }, 160));
  }

  function sync(role) {
    const current = controller.roles[role], scroll = scrollFor(role);
    if (!current?.bar?.isConnected || !scroll) return;
    const bar = current.bar, geometry = geometryFor(role);
    scroll.classList.toggle("is-view-panning", controller.gesture?.role === role && controller.gesture?.kind === "pan");
    const selection = bar.querySelector("[data-view-nav-window]");
    const spanDisplay = bar.querySelector("[data-view-nav-span]");
    const ticksEl = bar.querySelector("[data-view-nav-ticks]");
    if (!geometry) {
      renderAxisTicks(ticksEl, null, 0);
      spanDisplay.textContent = "—";
      spanDisplay.setAttribute("data-app-tooltip", "—");
      spanDisplay.setAttribute("data-view-nav-span-placement", "inside");
      spanDisplay.style.left = "50%";
      spanDisplay.style.right = "";
      bar.querySelector("[data-view-nav-grip]").hidden = true;
      bar.querySelectorAll("button,input,select").forEach((node) => { node.disabled = true; });
      selection.setAttribute("aria-disabled", "true");
      selection.setAttribute("tabindex", "-1");
      return;
    }
    const { domain } = geometry;
    const range = preview?.scroll === scroll ? controller.pending.range : geometry.range;
    bar.querySelectorAll("button,input,select").forEach((node) => { node.disabled = false; });
    selection.setAttribute("aria-disabled", "false");
    selection.setAttribute("tabindex", "0");
    const domainSpan = domain.end - domain.start;
    selection.style.left = `${100 * (range.start - domain.start) / domainSpan}%`;
    selection.style.width = `${100 * range.span / domainSpan}%`;
    // Preserve the true selected width; enlarge only the transparent pan target.
    const axis = bar.querySelector("[data-view-nav-axis]");
    const axisWidth = Math.max(0, Number(axis?.clientWidth) || 0);
    renderAxisTicks(ticksEl, domain, axisWidth);
    const windowLeft = axisWidth * (range.start - domain.start) / domainSpan;
    const windowWidth = axisWidth * range.span / domainSpan;
    const compact = windowWidth < COMPACT_WINDOW_PX;
    selection.setAttribute("data-view-nav-compact", String(compact));
    const grip = bar.querySelector("[data-view-nav-grip]");
    const gripWidth = Math.min(axisWidth, Math.max(MIN_WINDOW_GRIP_PX, windowWidth));
    const center = axisWidth * (range.start + range.span / 2 - domain.start) / domainSpan;
    grip.hidden = !compact;
    grip.style.width = `${gripWidth}px`;
    grip.style.left = `${Math.max(0, Math.min(axisWidth - gripWidth, center - gripWidth / 2))}px`;
    selection.setAttribute("aria-valuemin", String(Math.round(domain.start)));
    selection.setAttribute("aria-valuemax", String(Math.round(domain.end - range.span)));
    selection.setAttribute("aria-valuenow", String(Math.round(range.start)));
    selection.setAttribute("aria-valuetext", `${Math.round(range.start).toLocaleString("en-US")}–${Math.round(range.start + range.span).toLocaleString("en-US")} bp`);
    const epsilon = Math.max(0.01, geometry.bpPerPx / 2);
    bar.querySelector("[data-view-nav-action='left']").disabled = range.start <= domain.start + epsilon;
    bar.querySelector("[data-view-nav-action='right']").disabled = range.start + range.span >= domain.end - epsilon;
    const formatted = formatViewSpan(range.span);
    const spanText = `${formatted.value} ${formatted.unit}`;
    spanDisplay.textContent = spanText;
    spanDisplay.setAttribute("data-app-tooltip", `${Math.round(range.span).toLocaleString("en-US")} bp`);
    const measuredLabelWidth = Math.max(Number(spanDisplay.scrollWidth) || 0, Number(spanDisplay.offsetWidth) || 0);
    const labelWidthPx = measuredLabelWidth > 0 ? measuredLabelWidth : estimateViewNavTextWidth(spanText, 6.8) + 8;
    const labelLayout = resolveViewNavSpanPlacement({
      axisWidth,
      windowLeftPx: windowLeft,
      windowWidthPx: windowWidth,
      labelWidthPx,
      compact,
    });
    spanDisplay.setAttribute("data-view-nav-span-placement", labelLayout.placement);
    if (labelLayout.leftPx !== null) {
      spanDisplay.style.left = `${labelLayout.leftPx.toFixed(1)}px`;
      spanDisplay.style.right = "";
    } else if (labelLayout.rightPx !== null) {
      spanDisplay.style.left = "";
      spanDisplay.style.right = `${labelLayout.rightPx.toFixed(1)}px`;
    } else {
      spanDisplay.style.left = "50%";
      spanDisplay.style.right = "";
    }
    const t = viewNavText(locale());
    bar.setAttribute("data-app-tooltip", `${t.group}: ${Math.round(range.start).toLocaleString("en-US")}–${Math.round(range.start + range.span).toLocaleString("en-US")} bp`);
  }
  function applyRange(role, requested, options = {}) {
    const geometry = geometryFor(role), scroll = scrollFor(role);
    if (!geometry || !scroll) return;
    const range = clampViewRange(requested, geometry.domain);
    if (!range) return;
    const fullRange = options.fullRange === true
      || range.span >= geometry.domain.end - geometry.domain.start - geometry.bpPerPx / 2;
    const active = root.ownerDocument.activeElement;
    let focusSelector = null;
    if (active?.closest?.("[data-view-navigation]")?.dataset?.viewNavigation === role) {
      if (active.dataset?.viewNavAction) focusSelector = `[data-view-nav-action='${active.dataset.viewNavAction}']`;
      else if (active.dataset?.viewNavEdge) focusSelector = `[data-view-nav-edge='${active.dataset.viewNavEdge}']`;
      else if (active.hasAttribute?.("data-view-nav-window")) focusSelector = "[data-view-nav-window]";
    }
    const state = store.getState(), viewKey = viewKeyFor(role), a = state.assembly;
    let next = { ...a, [viewKey]: resolveTrackPrefs({ ...a[viewKey], visibleSpanBp: Math.max(1, Math.round(range.span)), allowSubViewportScale: true, fullRange }) };
    if (role === "subview" && a.subview?.summary?.mode === "composition") {
      next = updateSubviewCompositionViewport(next, {
        ...a.subviewCompositionViewport, bpPerPx: range.span / scroll.clientWidth, leftBp: range.start,
      });
    }
    controller.deps.markNextTrackAutoFocusSuppressed?.();
    const anchorKey = role === "primary" ? "pendingPrimaryViewportAnchorBp" : "pendingSubviewViewportAnchorBp";
    assemblyPageSession[anchorKey] = range.start + range.span / 2;
    store.setState({ ...state, assembly: next });
    const rerender = role === "primary" ? controller.deps.rerenderAssemblyMainTab : controller.deps.rerenderSubviewPanel;
    controller.applyingRange = true;
    try {
      rerender?.(root, store, { layoutOnly: true });
    } finally { controller.applyingRange = false; }
    if (controller.gesture?.role === role) controller.gesture.scroll = scrollFor(role);
    const settlePass = Number(options.settlePass || 0);
    if (!fullRange && settlePass < 2 && (options.pinStart || options.pinEnd)) {
      const afterGeometry = geometryFor(role);
      if (afterGeometry) {
        const eps = Math.max(0.5, afterGeometry.bpPerPx / 2);
        const targetStart = options.pinStart ? afterGeometry.domain.start : range.start;
        const targetEnd = options.pinEnd ? afterGeometry.domain.end : (range.start + range.span);
        const startMoved = options.pinStart && Math.abs(afterGeometry.domain.start - geometry.domain.start) > eps;
        const endMoved = options.pinEnd && Math.abs(afterGeometry.domain.end - geometry.domain.end) > eps;
        if ((startMoved || endMoved) && targetEnd > targetStart) {
          applyRange(role, { start: targetStart, span: targetEnd - targetStart }, {
            ...options,
            settlePass: settlePass + 1,
          });
          return;
        }
      }
    }
    // Explicit range positioning also covers scoped refreshes that don't restore an anchor.
    const currentScroll = scrollFor(role), metrics = readTrackViewportMetrics(currentScroll, role);
    if (metrics && currentScroll) {
      const px = (range.start - metrics.windowStartBp) * metrics.innerWidth / metrics.domainSpanBp - metrics.viewboxMinX;
      currentScroll.scrollLeft = fullRange ? 0 : Math.max(0, px);
      syncBandCanvasViewport(currentScroll);
    }
    sync(role);
    if (focusSelector) {
      const bar = controller.roles[role]?.bar;
      const selection = bar?.querySelector("[data-view-nav-window]");
      let target = focusSelector.startsWith("[data-view-nav-edge")
        && selection?.getAttribute?.("data-view-nav-compact") === "true"
        ? selection : bar?.querySelector(focusSelector);
      if (target?.disabled) target = selection;
      target?.focus?.({ preventScroll: true });
    }
    if (!controller.gesture) persist(role);
  }
  // A dense layout commit includes projection, DOM replacement, binding and
  // rasterization. During a continuous gesture project the original layers
  // together, never accumulating transforms or writing transient store state.
  let preview = null, idleCommit = null;
  function clearPending() {
    clearTimeout(idleCommit);
    if (controller.frame !== null) cancelFrame(controller.frame);
    controller.frame = null;
    controller.pending = null;
    if (preview) {
      for (const { style, transform, transformOrigin } of preview.layers) {
        style.transform = transform;
        style.transformOrigin = transformOrigin;
      }
      for (const texts of preview.textGroups) {
        for (const { style, transform, transformOrigin, visibility } of texts) {
          style.transform = transform;
          style.transformOrigin = transformOrigin;
          style.visibility = visibility;
        }
      }
      preview.bands?.restore();
      delete preview.scroll.dataset.zoomPreview;
      preview = null;
    }
  }
  function flushPending() {
    const pending = controller.pending;
    clearPending();
    if (pending && root.isConnected && pending.key === contextKey(pending.role)
      && pending.scroll === scrollFor(pending.role)) {
      applyRange(pending.role, pending.range, pending.options);
    }
  }
  function previewEnabled(role, scroll) {
    return role === "primary" ? scroll?.dataset.mainBandRendering === "dense"
      : role === "subview" && (scroll?.dataset.subviewBandRendering === "dense"
        || scroll?.scrollWidth > WINDOWED_CANVAS_MIN_SCENE_WIDTH);
  }
  function previewRange() {
    controller.frame = null;
    const pending = controller.pending;
    if (!pending) return;
    const { role, scroll, key, range } = pending;
    if (!root.isConnected || key !== contextKey(role) || scroll !== scrollFor(role)) return clearPending();
    if (!previewEnabled(role, scroll)) return flushPending();
    if (!preview) {
      const geometry = geometryFor(role);
      const layers = [...scroll.querySelectorAll("[data-track-band-canvas-layer], svg.assembly-track-svg")]
        .map(({ style }) => ({ style, transform: style.transform, transformOrigin: style.transformOrigin }));
      if (!geometry || !layers.length) return flushPending();
      hideAppTooltips(root);
      // Reveal sticky-hidden SVG labels before measuring their glyphs.
      scroll.dataset.zoomPreview = "1";
      const textGroups = [...scroll.querySelectorAll("svg.assembly-track-svg")].map(captureZoomTexts);
      preview = { scroll, geometry, layers, textGroups, bands: createBandZoomPreview(scroll) };
    }
    const { geometry, layers } = preview;
    const scale = geometry.range.span / range.span;
    const shift = scroll.scrollLeft * (1 - scale) + (geometry.range.start - range.start) * scale / geometry.bpPerPx;
    preview.bands?.update(scale, shift);
    for (const texts of preview.textGroups) projectZoomTexts(texts, scale);
    for (const { style } of layers) {
      style.transformOrigin = "0 0";
      style.transform = `translate3d(${shift}px,0,0) scaleX(${scale})`;
    }
    sync(role);
  }
  function queueRange(role, range, options = {}) {
    if (controller.pending && controller.pending.role !== role) flushPending();
    const scroll = scrollFor(role);
    const key = contextKey(role);
    if (controller.pending && (controller.pending.scroll !== scroll || controller.pending.key !== key)) clearPending();
    controller.pending = { role, range, options, scroll, key };
    if (controller.frame === null) controller.frame = requestFrame(previewRange);
    if (!controller.gesture && previewEnabled(role, scroll)) {
      clearTimeout(idleCommit);
      idleCommit = setTimeout(flushPending, 90);
    }
  }
  function closeTickOptions(control) {
    cancelDelayedFloatingClose(root, tickCloseTimer);
    const menu = control?.querySelector?.("[data-view-tick-options]");
    if (!menu) return;
    menu.hidden = true;
    const input = control.querySelector("[data-view-tick-interval]");
    input.setAttribute("aria-expanded", "false"); input.removeAttribute("aria-activedescendant");
    control.querySelector("[data-view-tick-toggle]").setAttribute("aria-expanded", "false");
  }
  function tickOptions(control) { return [...(control.querySelectorAll?.("[data-view-tick-option]") || [])]; }
  function selectTickOption(control, index) {
    const options = tickOptions(control);
    options.forEach((option, position) => option.setAttribute("aria-selected", String(position === index)));
    if (options[index]) control.querySelector("[data-view-tick-interval]").setAttribute("aria-activedescendant", options[index].id);
  }
  function openTickOptions(control) {
    cancelDelayedFloatingClose(root, tickCloseTimer);
    for (const other of root.querySelectorAll("[data-view-tick-control]")) if (other !== control) closeTickOptions(other);
    const menu = control.querySelector("[data-view-tick-options]");
    if (!menu) return;
    menu.hidden = false;
    const input = control.querySelector("[data-view-tick-interval]");
    input.setAttribute("aria-expanded", "true");
    control.querySelector("[data-view-tick-toggle]").setAttribute("aria-expanded", "true");
    input.focus({ preventScroll: true });
    const index = tickOptions(control).findIndex(option => option.dataset.viewTickOption.toLowerCase() === input.value.trim().toLowerCase());
    selectTickOption(control, Math.max(0, index));
  }
  function changeTicks(control) {
    const input = control.querySelector("[data-view-tick-interval]");
    const value = String(input?.value || "").trim();
    const mode = value.toLowerCase() === "auto" ? "auto" : "manual";
    const viewKey = control.dataset.viewTickControl, state = store.getState();
    if (!["trackView", "subviewTrackView", "finalPathTrackView"].includes(viewKey)) return;
    const current = resolveTrackPrefs(state.assembly?.[viewKey]);
    const parsed = mode === "manual" ? parseViewSpan(value, "kb") : current.tickIntervalBp;
    if (parsed === null) {
      input?.setCustomValidity(viewNavText(locale()).tickInvalid); input?.reportValidity(); return;
    }
    input?.setCustomValidity("");
    closeTickOptions(control);
    controller.deps.rememberTrackViewportAnchor?.(root, viewKey);
    controller.deps.markNextTrackAutoFocusSuppressed?.();
    store.setState({ ...state, assembly: { ...state.assembly, [viewKey]: resolveTrackPrefs({ ...current, tickMode: mode, tickIntervalBp: parsed }) } });
    const rerender = viewKey === "trackView" ? controller.deps.rerenderAssemblyMainTab
      : viewKey === "subviewTrackView" ? controller.deps.rerenderSubviewPanel : controller.deps.rerenderFinalPathCard;
    controller.applyingRange = true;
    try { rerender?.(root, store); } finally { controller.applyingRange = false; }
    const next = root.querySelector(`[data-view-tick-control='${viewKey}']`);
    next?.querySelector("[data-view-tick-interval]")?.focus?.({ preventScroll: true });
    if (viewKey !== "finalPathTrackView") persist(viewKey === "trackView" ? "primary" : "subview");
  }
  function endGesture(cancelled = false) {
    const gesture = controller.gesture;
    if (!gesture) return;
    controller.gesture = null;
    delete root.dataset.viewNavigationGesture;
    gestureObserver?.disconnect();
    window?.removeEventListener("blur", onBlur);
    if (cancelled) clearPending();
    else flushPending();
    window?.removeEventListener("pointermove", onPointerMove, true);
    window?.removeEventListener("pointerup", onPointerUp, true);
    window?.removeEventListener("pointercancel", onPointerCancel, true);
    try { root.releasePointerCapture?.(gesture.pointerId); } catch { /* removed capture */ }
    if (gesture.moved) controller.suppressClickUntil = Date.now() + 350;
    sync(gesture.role); persist(gesture.role);
  }
  function onPointerMove(event) {
    const gesture = controller.gesture;
    if (!gesture || event.pointerId !== gesture.pointerId) return;
    if (!root.isConnected || !gesture.scroll?.isConnected || gesture.scroll !== scrollFor(gesture.role)) { endGesture(true); return; }
    const dx = event.clientX - gesture.clientX;
    if (Math.abs(dx) >= 3 || (gesture.anchor && Math.abs((event.clientY || 0) - gesture.clientY) >= 3)) gesture.moved = true;
    if (!gesture.moved) return;
    event.preventDefault();
    if (gesture.kind === "pan") {
      const scroll = scrollFor(gesture.role);
      if (scroll) scroll.scrollLeft = gesture.scrollLeft - dx;
      sync(gesture.role);
      return;
    }
    if (gesture.kind === "window") {
      const scroll = scrollFor(gesture.role);
      const metrics = readTrackViewportMetrics(scroll, gesture.role);
      if (scroll && metrics) {
        const startDomainSpan = gesture.domain.end - gesture.domain.start;
        const delta = dx / gesture.axisWidth * startDomainSpan;
        const next = moveViewRange(gesture.range, gesture.domain, delta);
        if (next) {
          const px = (next.start - metrics.windowStartBp) * metrics.innerWidth / metrics.domainSpanBp - metrics.viewboxMinX;
          const maxScroll = Math.max(0, (Number(scroll.scrollWidth) || metrics.innerWidth) - metrics.viewportWidth);
          scroll.scrollLeft = Math.max(0, Math.min(maxScroll, px));
        }
      }
      sync(gesture.role);
      return;
    }
    const liveGeometry = geometryFor(gesture.role);
    const liveDomain = liveGeometry?.domain || gesture.domain;
    const liveSpan = liveDomain.end - liveDomain.start;
    const startDomainSpan = gesture.domain.end - gesture.domain.start;
    const anchorEps = Math.max(0.5, (gesture.bpPerPx || 1) / 2);
    let next;
    let rangeOptions = {};
    if (gesture.kind === "left") {
      const rightAnchored = gesture.range.start + gesture.range.span >= gesture.domain.end - anchorEps;
      const end = rightAnchored ? liveDomain.end : Math.min(liveDomain.end, gesture.range.start + gesture.range.span);
      const minimum = clampViewRange({ start: liveDomain.start, span: 1 }, liveDomain).span;
      const startFrac = (gesture.range.start - gesture.domain.start) / startDomainSpan;
      const targetFrac = startFrac + dx / gesture.axisWidth;
      const pinStart = targetFrac <= 1e-4;
      const targetStart = pinStart
        ? liveDomain.start
        : liveDomain.start + Math.max(0, Math.min(1, targetFrac)) * liveSpan;
      const start = Math.max(liveDomain.start, Math.min(end - minimum, targetStart));
      next = { start, span: end - start };
      rangeOptions = { pinStart, pinEnd: rightAnchored, fullRange: pinStart && rightAnchored };
    } else {
      const leftAnchored = gesture.range.start <= gesture.domain.start + anchorEps;
      const start = leftAnchored ? liveDomain.start : Math.max(liveDomain.start, gesture.range.start);
      const minimum = clampViewRange({ start, span: 1 }, liveDomain).span;
      const endFrac = (gesture.range.start + gesture.range.span - gesture.domain.start) / startDomainSpan;
      const targetFrac = endFrac + dx / gesture.axisWidth;
      const pinEnd = targetFrac >= 1 - 1e-4;
      const targetEnd = pinEnd
        ? liveDomain.end
        : liveDomain.start + Math.max(0, Math.min(1, targetFrac)) * liveSpan;
      const end = Math.max(start + minimum, Math.min(liveDomain.end, targetEnd));
      next = { start, span: end - start };
      rangeOptions = { pinStart: leftAnchored, pinEnd, fullRange: leftAnchored && pinEnd };
    }
    queueRange(gesture.role, next, rangeOptions);
  }
  function onPointerUp(event) {
    const gesture = controller.gesture;
    if (!gesture || event.pointerId !== gesture.pointerId) return;
    // Route capture retargets the click. Only an unmoved edge tap toggles;
    // a pan starting on that same band must never edit anchor state.
    const tap = gesture.anchor?.edge && !gesture.moved && gesture.scroll === scrollFor(gesture.role)
      && Math.abs(event.clientX - gesture.clientX) < 3 && Math.abs((event.clientY || 0) - gesture.clientY) < 3;
    endGesture();
    if (tap && gesture.role === "subview") void controller.deps.toggleSubviewAnchorEdge?.(root, store, gesture.anchor);
    else if (tap) void controller.deps.toggleMainAlignmentAnchor?.(root, store, gesture.anchor);
  }
  function onPointerCancel(event) { if (event.pointerId === controller.gesture?.pointerId) endGesture(true); }
  // Capture the cancellable DOM menu event on custom navigation surfaces,
  // including an otherwise unhandled axis/background in macOS WebView.
  listen(root, "contextmenu", (event) => {
    if (isViewNavigationContextMenuTarget(event.target)) event.preventDefault();
  }, true);

  listen(root, "pointerdown", (event) => {
    // Keep focus and drafts on the combobox until a choice is explicitly committed.
    if (event.button === 0 && event.target?.closest?.("[data-view-tick-toggle],[data-view-tick-option]")) { event.preventDefault(); return; }
    if (event.defaultPrevented || event.button !== 0 || controller.gesture || event.target?.closest?.("input,select,textarea,[contenteditable='true']")) return;
    const role = roleOf(event.target);
    if (!["primary", "subview"].includes(role)) return;
    const edge = event.target.closest("[data-view-nav-edge]");
    const selection = event.target.closest("[data-view-nav-window]") || event.target.closest("[data-view-nav-grip]");
    const plot = event.target.closest(scrollSelector(role));
    // Ctrl/Command + blank drag belongs to box selection. Contigs keep their
    // horizontal move/cross-view transfer, and embedded controls stay native.
    if (plot && (event.ctrlKey || event.metaKey || event.altKey
      || event.target.closest(VIEW_CONTIG_TARGET) || event.target.closest(VIEW_CONTROL_TARGET))) return;
    const kind = edge?.dataset.viewNavEdge || (selection ? "window" : plot ? "pan" : null);
    if (!kind) return;
    flushPending();
    const geometry = geometryFor(role), scroll = scrollFor(role);
    if (!geometry || !scroll) return;
    event.preventDefault(); event.stopPropagation();
    let anchor = null;
    if (kind === "pan" && plot === scroll) {
      if (role === "primary") anchor = resolveMainAlignmentContextTarget(event.target);
      else {
        const node = event.target.closest('[data-subview-anchor-kind="evidence"][data-subview-anchor-hit-key]');
        if (node) anchor = { hitKey: node.getAttribute("data-subview-anchor-hit-key"), edge: node.getAttribute("data-subview-anchor-edge") };
      }
    }
    controller.gesture = { role, kind, scroll, anchor, clientY: event.clientY || 0, pointerId: event.pointerId, clientX: event.clientX,
      scrollLeft: scroll.scrollLeft, ...geometry, axisWidth: Math.max(1, controller.roles[role].bar.querySelector("[data-view-nav-axis]").clientWidth), moved: false };
    // Capture stays on the stable route host, so its cursor must own the gesture too.
    root.dataset.viewNavigationGesture = kind;
    try { root.setPointerCapture?.(event.pointerId); } catch { /* synthetic/unsupported pointer */ }
    gestureObserver?.observe(root.ownerDocument, { childList: true, subtree: true });
    window?.addEventListener("blur", onBlur);
    window?.addEventListener("pointermove", onPointerMove, true);
    window?.addEventListener("pointerup", onPointerUp, true);
    window?.addEventListener("pointercancel", onPointerCancel, true);
    sync(role);
  }, true);
  listen(root, "lostpointercapture", (event) => {
    if (event.pointerId === controller.gesture?.pointerId) endGesture(true);
  });
  listen(root, "wheel", (event) => {
    // Ordinary wheel input belongs to page scrolling, even over a plot or ruler.
    if (!event.ctrlKey) return;
    if (event.target?.closest?.("input,select,textarea,button,summary,[contenteditable='true']")) return;
    const axis = event.target?.closest?.("[data-view-nav-axis]");
    const plot = event.target?.closest?.(".assembly-track-scroll[data-track-role]");
    const role = roleOf(event.target), geometry = geometryFor(role);
    if ((!axis && !plot) || !["primary", "subview"].includes(role) || !geometry || controller.gesture) return;
    if (!Number.isFinite(event.deltaY) || !event.deltaY || Math.abs(event.deltaX || 0) > Math.abs(event.deltaY)) return;
    event.preventDefault(); event.stopPropagation();
    const range = controller.pending?.role === role && controller.pending.key === contextKey(role) ? controller.pending.range : geometry.range;
    const rect = plot?.getBoundingClientRect();
    const fraction = rect ? Math.max(0, Math.min(1, (event.clientX - rect.left) / geometry.domain.viewportWidth)) : 0.5;
    const delta = event.deltaY * (event.deltaMode === 1 ? 16 : event.deltaMode === 2 ? geometry.domain.viewportWidth : 1);
    queueRange(role, zoomViewRange(range, geometry.domain, Math.exp(Math.max(-240, Math.min(240, delta)) / 400), fraction));
  }, { capture: true, passive: false });
  listen(root, "click", (event) => {
    const tickControl = event.target?.closest?.("[data-view-tick-control]");
    for (const control of root.querySelectorAll("[data-view-tick-control]")) if (control !== tickControl) closeTickOptions(control);
    if (tickControl && event.target.closest("[data-view-tick-toggle]")) {
      const menu = tickControl.querySelector("[data-view-tick-options]");
      if (menu.hidden) openTickOptions(tickControl); else closeTickOptions(tickControl);
      return;
    }
    const option = event.target?.closest?.("[data-view-tick-option]");
    if (tickControl && option) {
      tickControl.querySelector("[data-view-tick-interval]").value = option.dataset.viewTickOption;
      changeTicks(tickControl); return;
    }
    if (Date.now() < controller.suppressClickUntil && event.target?.closest?.(".assembly-track-scroll[data-track-role]")) {
      event.preventDefault(); event.stopImmediatePropagation(); return;
    }
    const button = event.target?.closest?.("[data-view-nav-action]");
    if (!button || button.disabled) return;
    const role = roleOf(button), current = controller.roles[role], action = button.dataset.viewNavAction;
    if (!current) return;
    flushPending();
    const geometry = geometryFor(role); if (!geometry) return;
    const { range, domain } = geometry;
    if (action === "left" || action === "right") applyRange(role, moveViewRange(range, domain, (action === "left" ? -1 : 1) * range.span / 2));
    if (action === "fit") {
      applyRange(role, { start: domain.start, span: domain.end - domain.start });
    }
  }, true);
  listen(root, "change", (event) => {
    // Replacing a focused input can synchronously emit blur/change in Chromium.
    if (controller.applyingRange || event.target?.isConnected === false) return;
    const control = event.target?.closest?.("[data-view-tick-control]");
    if (control) changeTicks(control);
  });
  const unbindTickAutoClose = bindDelegatedDelayedFloatingClose(root, {
    rootSelector: "[data-view-tick-control]", timerKey: tickCloseTimer, close: closeTickOptions,
  });
  listen(root, "focusout", (event) => {
    const control = event.target?.closest?.("[data-view-tick-control]");
    if (control && !control.contains?.(event.relatedTarget)) closeTickOptions(control);
  });
  listen(root, "keydown", (event) => {
    const control = event.target?.closest?.("[data-view-tick-control]");
    if (control && ["ArrowDown", "ArrowUp"].includes(event.key)) {
      event.preventDefault();
      const menu = control.querySelector("[data-view-tick-options]");
      if (menu?.hidden) openTickOptions(control);
      else {
        const options = tickOptions(control), index = options.findIndex(option => option.getAttribute("aria-selected") === "true");
        selectTickOption(control, Math.max(0, Math.min(options.length - 1, index + (event.key === "ArrowDown" ? 1 : -1))));
      }
      return;
    }
    if (control && event.key === "Enter") {
      event.preventDefault();
      const menu = control.querySelector("[data-view-tick-options]");
      if (menu && !menu.hidden) {
        const option = tickOptions(control).find(option => option.getAttribute("aria-selected") === "true");
        if (option) control.querySelector("[data-view-tick-interval]").value = option.dataset.viewTickOption;
      }
      changeTicks(control); return;
    }
    if (control && event.key === "Tab") closeTickOptions(control);
    if (control && event.key === "Escape") {
      event.preventDefault();
      const prefs = resolveTrackPrefs(store.getState().assembly?.[control.dataset.viewTickControl]);
      const input = control.querySelector("[data-view-tick-interval]");
      input.value = prefs.tickMode === "auto" ? "Auto" : String(prefs.tickIntervalBp / 1000);
      input.setCustomValidity(""); closeTickOptions(control);
      return;
    }
    const bar = event.target?.closest?.("[data-view-navigation]"); if (!bar) return;
    const edge = event.target.closest?.("[data-view-nav-edge]");
    if (!edge && !event.target.hasAttribute("data-view-nav-window")) return;
    flushPending();
    const role = bar.dataset.viewNavigation, geometry = geometryFor(role); if (!geometry) return;
    if (["ArrowLeft", "ArrowRight"].includes(event.key)) {
      event.preventDefault();
      const direction = event.key === "ArrowLeft" ? -1 : 1;
      if (!edge) applyRange(role, moveViewRange(geometry.range, geometry.domain, direction * geometry.range.span / 2));
      else {
        const { range, domain } = geometry, end = range.start + range.span;
        const minimum = clampViewRange({ start: range.start, span: 1 }, domain).span;
        const delta = direction * range.span / 10;
        const start = edge.dataset.viewNavEdge === "left" ? Math.max(domain.start, Math.min(end - minimum, range.start + delta)) : range.start;
        const right = edge.dataset.viewNavEdge === "right" ? Math.max(start + minimum, Math.min(domain.end, end + delta)) : end;
        applyRange(role, { start, span: right - start });
      }
    }
  });
  function onBlur() { endGesture(true); }
  controller.dispose = () => {
    unbindTickAutoClose?.();
    for (const control of root.querySelectorAll("[data-view-tick-control]")) closeTickOptions(control);
    endGesture(true);
    clearPending();
    for (const timer of controller.persistTimers.values()) clearTimeout(timer);
    controller.persistTimers.clear();
    for (const remove of listeners) remove();
    for (const [scroll, listener] of scrollListeners) scroll.removeEventListener("scroll", listener);
    scrollListeners.clear();
    for (const observer of resizeObservers.values()) observer.disconnect();
    resizeObservers.clear(); controller.roles = {};
  };
  controller.mount = () => {
    const pending = controller.pending;
    if (pending && (pending.scroll !== scrollFor(pending.role) || pending.key !== contextKey(pending.role))) clearPending();
    for (const control of root.querySelectorAll("[data-view-tick-control]")) closeTickOptions(control);
    for (const role of ["primary", "subview"]) {
      const scroll = scrollFor(role), layout = scroll?.closest(".assembly-track-layout");
      if (!scroll || !layout?.parentNode) {
        if (controller.gesture?.role === role) endGesture(true);
        delete controller.roles[role];
        continue;
      }
      const key = contextKey(role), previous = controller.roles[role];
      if (controller.gesture?.role === role && (previous?.key !== key || (!controller.applyingRange && controller.gesture.scroll !== scroll))) endGesture(true);
      const current = previous?.key === key ? previous : { key };
      const localeKey = locale();
      // Share a card with the graphic, but never put navigation in its horizontal scroller.
      let card = layout.parentNode;
      if (card.dataset?.viewNavigationCard !== role) {
        // Scroll sync has already restored this viewport. Moving the live
        // layout into its card clears descendant offsets in Chromium/WebView2;
        // restore them before the queued scroll event can persist a false zero.
        const scrollLeft = scroll.scrollLeft, scrollTop = scroll.scrollTop;
        card = root.ownerDocument.createElement("div");
        card.className = "assembly-view-card";
        card.dataset.viewNavigationCard = role;
        const existingBar = layout.previousElementSibling;
        layout.parentNode.insertBefore(card, layout);
        if (existingBar?.dataset?.viewNavigation === role) card.appendChild(existingBar);
        card.appendChild(layout);
        scroll.scrollLeft = scrollLeft;
        scroll.scrollTop = scrollTop;
      }
      let bar = layout.previousElementSibling;
      if (bar?.dataset?.viewNavigation === role && bar.dataset.navLocale !== localeKey) {
        localizeViewNavigation(bar, localeKey);
        bar.dataset.navLocale = localeKey;
      }
      if (bar?.dataset?.viewNavigation !== role) {
        const wrapper = root.ownerDocument.createElement("div"); wrapper.innerHTML = renderViewNavigation(role, localeKey);
        bar = wrapper.firstElementChild; bar.dataset.navLocale = localeKey;
        layout.parentNode.insertBefore(bar, layout);
      }
      current.bar = bar; controller.roles[role] = current;
      scroll.setAttribute("aria-description", viewNavText(localeKey).interaction);
      // On wide rows align the overview with the actual plot gutter, including font changes.
      // Narrow rows prioritize a usable axis with Full range attached on its right.
      if (typeof bar.getBoundingClientRect === "function") {
        const rangeControls = bar.querySelector(".view-nav-range");
        const axis = bar.querySelector("[data-view-nav-axis]");
        const previousInset = Number.parseFloat(rangeControls.style.paddingLeft) || 0;
        const inset = bar.clientWidth >= 700
          ? Math.max(0, previousInset + scroll.getBoundingClientRect().left - axis.getBoundingClientRect().left) : 0;
        rangeControls.style.paddingLeft = `${Math.round(inset)}px`;
      }
      if (!scrollListeners.has(scroll)) {
        const listener = () => sync(role);
        scroll.addEventListener("scroll", listener, { passive: true }); scrollListeners.set(scroll, listener);
      }
      const axisEl = bar.querySelector("[data-view-nav-axis]");
      if (axisEl && window?.ResizeObserver && !resizeObservers.has(axisEl)) {
        const observer = new window.ResizeObserver(() => sync(role));
        observer.observe(axisEl);
        resizeObservers.set(axisEl, observer);
      }
      // Keep the fitted range in view preferences for subsequent gestures and
      // persistence; content bounds are re-derived by the renderer every time.
      const state = store.getState(), viewKey = viewKeyFor(role), prefs = state.assembly?.[viewKey];
      const geometry = geometryFor(role);
      if (geometry) {
        const fullRange = prefs?.fullRange === true
          || geometry.range.span >= geometry.domain.end - geometry.domain.start - geometry.bpPerPx / 2;
        const span = Math.max(1, Math.round(geometry.domain.end - geometry.domain.start));
        if (fullRange && (prefs?.fullRange !== true || prefs.visibleSpanBp !== span)) {
          store.setState({ ...state, assembly: { ...state.assembly,
            [viewKey]: resolveTrackPrefs({ ...prefs, fullRange: true, allowSubViewportScale: true, visibleSpanBp: span }),
          } });
          persist(role);
        }
      }
      sync(role);
    }
    for (const [scroll, listener] of scrollListeners) {
      if (!root.contains(scroll)) { scroll.removeEventListener("scroll", listener); scrollListeners.delete(scroll); }
    }
    for (const [axisEl, observer] of resizeObservers) {
      if (!root.contains(axisEl)) { observer.disconnect(); resizeObservers.delete(axisEl); }
    }
  };
  return controller;
}
