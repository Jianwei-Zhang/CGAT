import { syncBandCanvasViewport } from "./band-canvas-runtime.js";
import {
  areViewportScrollStatesEqual,
  buildFinalPathTrackViewportKey,
  buildMainTrackViewportKey,
  buildSubviewTrackViewportKey,
  normalizeViewportScrollState,
  resolvePersistedViewportScrollLeft,
} from "./scroll-position-state.js";
import {
  readTrackViewportMetrics,
  resolveActiveTrackScrollElement,
  resolveScrollLeftForViewportAnchorBp,
  resolveTrackScrollLeftForViewboxShift,
  resolveViewportAnchorBp,
} from "./track-viewport.js";
import {
  buildSubviewCompositionHistoryKey,
  SUBVIEW_COMPOSITION_HISTORY_SCHEMA_VERSION,
  updateSubviewCompositionViewport,
} from "./subview-history-state.js";

const ASSEMBLY_TRACK_RESIZE_BOUND = Symbol("assemblyTrackResizeBound");

function normalizeTrackViewportRole(role) {
  const normalized = String(role || "").trim().toLowerCase();
  if (normalized === "subview") {
    return "subview";
  }
  if (normalized === "final-path" || normalized === "finalpath") {
    return "finalPath";
  }
  return "primary";
}

function normalizeViewportWidthValue(value) {
  const numeric = Math.round(Number(value || 0));
  return Number.isFinite(numeric) && numeric > 0 ? numeric : 0;
}

function normalizeTrackViewportWidths(widths) {
  if (typeof widths === "number") {
    const resolvedWidth = normalizeViewportWidthValue(widths);
    return {
      primary: resolvedWidth,
      subview: resolvedWidth,
      finalPath: resolvedWidth,
    };
  }
  return {
    primary: normalizeViewportWidthValue(widths?.primary),
    subview: normalizeViewportWidthValue(widths?.subview),
    finalPath: normalizeViewportWidthValue(widths?.finalPath ?? widths?.["final-path"]),
  };
}

export function resolveMeasuredTrackViewportWidths(nextWidths, currentWidths = {}) {
  const normalizedCurrent = normalizeTrackViewportWidths(currentWidths);
  const normalizedNext = normalizeTrackViewportWidths(nextWidths);
  return {
    primary: normalizedNext.primary || normalizedCurrent.primary || 1200,
    subview: normalizedNext.subview || normalizedCurrent.subview || normalizedCurrent.primary || 1200,
    finalPath: normalizedNext.finalPath || normalizedCurrent.finalPath || normalizedCurrent.primary || 1200,
  };
}

export function haveMeasuredTrackViewportWidthsChanged(currentWidths, nextWidths) {
  const normalizedCurrent = normalizeTrackViewportWidths(currentWidths);
  const normalizedNext = normalizeTrackViewportWidths(nextWidths);
  return ["primary", "subview", "finalPath"].some((role) => {
    const nextValue = normalizedNext[role];
    if (nextValue <= 0) {
      return false;
    }
    return Math.abs(nextValue - normalizedCurrent[role]) > 1;
  });
}

export function createTrackViewportResizeCoordinator({
  getViewportWidths,
  getViewportWidth,
  getMeasuredWidths,
  getMeasuredWidth,
  setMeasuredWidths,
  setMeasuredWidth,
  onViewportResize,
}) {
  return {
    onResize() {
      const currentWidths = normalizeTrackViewportWidths(
        getMeasuredWidths?.() ?? getMeasuredWidth?.(),
      );
      const nextWidths = resolveMeasuredTrackViewportWidths(
        getViewportWidths?.() ?? getViewportWidth?.(),
        currentWidths,
      );
      if (!haveMeasuredTrackViewportWidthsChanged(currentWidths, nextWidths)) {
        return false;
      }
      if (typeof setMeasuredWidths === "function") {
        setMeasuredWidths(nextWidths);
      } else if (typeof setMeasuredWidth === "function") {
        setMeasuredWidth(nextWidths.primary);
      }
      onViewportResize?.(typeof getViewportWidths === "function" ? nextWidths : nextWidths.primary);
      return true;
    },
  };
}

export function createAssemblyViewportController({
  session,
  getPersistDeps = () => ({}),
  getTimerApi = () => globalThis,
  getWindow = () => globalThis.window,
  persistProjectAssemblyViewStateFromStore,
  rerender,
  refreshViewportGeometry = rerender,
}) {
  const scrollBindings = new WeakMap();

  function bindCurrentViewportScroll(element, store, buildViewportKey, onScroll) {
    const viewportKey = buildViewportKey(store.getState());
    const workspacePath = store.getState().session?.workspacePath;
    const previous = scrollBindings.get(element);
    if (previous) element.removeEventListener?.("scroll", previous);
    const listener = () => {
      // Replacing a panel can queue a scroll-to-zero on its detached scroller.
      // Never let that obsolete event overwrite the newly restored viewport,
      // nor let an old binding write into another chromosome/project context.
      if (element.isConnected === false || scrollBindings.get(element) !== listener
        || buildViewportKey(store.getState()) !== viewportKey
        || store.getState().session?.workspacePath !== workspacePath) return;
      onScroll();
    };
    scrollBindings.set(element, listener);
    element.addEventListener("scroll", listener);
  }

  function getMeasuredTrackViewportPx(role = "primary") {
    const normalizedRole = normalizeTrackViewportRole(role);
    return session.measuredTrackViewportPxByRole[normalizedRole]
      || session.measuredTrackViewportPxByRole.primary
      || 1200;
  }

  function readAssemblyTrackViewportWidths(host) {
    const primaryScroll = host?.querySelector?.(".assembly-track-scroll[data-track-role='primary']") || null;
    const candidateSubviewScroll = host?.querySelector?.(".assembly-track-scroll.subview-track-scroll") || null;
    const localOwner = candidateSubviewScroll?.closest?.("[data-local-view-window]");
    const hostOwner = host?.closest?.("[data-local-view-window]");
    const subviewScroll = localOwner && localOwner !== hostOwner ? null : candidateSubviewScroll;
    const finalPathScroll = host?.matches?.("[data-final-path-graph-viewport], .assembly-final-path-svg-wrap") ? host :
      host?.querySelector?.("[data-final-path-graph-viewport]")
      || host?.querySelector?.(".assembly-final-path-svg-wrap")
      || null;
    return {
      primary: normalizeViewportWidthValue(primaryScroll?.clientWidth),
      subview: normalizeViewportWidthValue(subviewScroll?.clientWidth),
      finalPath: normalizeViewportWidthValue(finalPathScroll?.clientWidth),
    };
  }

  function updateMeasuredWidths(store, nextWidths, rebaseComposition = true) {
    const previous = resolveMeasuredTrackViewportWidths(session.measuredTrackViewportPxByRole);
    const next = resolveMeasuredTrackViewportWidths(nextWidths, previous);
    session.measuredTrackViewportPxByRole = next;
    const state = store.getState(), assembly = state.assembly;
    const viewport = assembly?.subviewCompositionViewport;
    const scale = Number(viewport?.bpPerPx);
    if (!rebaseComposition || assembly?.subview?.summary?.mode !== "composition" || !Number.isFinite(scale) || scale <= 0
      || Math.abs(next.subview - previous.subview) <= 1) return false;
    // A saved composition scale belongs to the previous measured width. Rebase
    // it before rendering so resize preserves the genomic interval, not pixels.
    store.setState({ ...state, assembly: updateSubviewCompositionViewport(assembly, {
      ...viewport, bpPerPx: scale * previous.subview / next.subview,
    }) });
    return true;
  }

  function disposeTrackViewportResize(host) {
    host = host?.closest?.("#route-host") || host;
    const binding = host?.[ASSEMBLY_TRACK_RESIZE_BOUND];
    if (!binding) return;
    getWindow()?.removeEventListener?.("resize", binding.onResize);
    delete host[ASSEMBLY_TRACK_RESIZE_BOUND];
  }

  function bindTrackViewportResize(host, store) {
    const routeHost = host?.closest?.("#route-host") || null;
    if (routeHost && routeHost !== host) {
      return;
    }
    const windowObject = getWindow();
    if (typeof windowObject?.addEventListener !== "function") {
      return;
    }
    if (host[ASSEMBLY_TRACK_RESIZE_BOUND]) {
      return;
    }
    const coordinator = createTrackViewportResizeCoordinator({
      getViewportWidths: () => readAssemblyTrackViewportWidths(host),
      getMeasuredWidths: () => session.measuredTrackViewportPxByRole,
      setMeasuredWidths: (nextWidths) => { updateMeasuredWidths(store, nextWidths); },
      onViewportResize: () => {
        refreshViewportGeometry(host, store);
      },
    });
    const onResize = () => {
      if (host.isConnected === false) return disposeTrackViewportResize(host);
      if (store.getState().activeRoute && store.getState().activeRoute !== "assembly") return;
      coordinator.onResize();
    };
    windowObject.addEventListener("resize", onResize);
    host[ASSEMBLY_TRACK_RESIZE_BOUND] = {
      coordinator,
      onResize,
    };
  }

  function setAssemblyViewportScrollState(store, fieldName, nextValue) {
    const state = store.getState();
    const normalizedNextValue = normalizeViewportScrollState(nextValue);
    if (areViewportScrollStatesEqual(state.assembly?.[fieldName], normalizedNextValue)) {
      return false;
    }
    store.setState({
      ...state,
      assembly: {
        ...state.assembly,
        [fieldName]: normalizedNextValue,
      },
    });
    return true;
  }

  function usesSubviewWorldViewport(assembly) {
    if (assembly?.subview?.summary?.mode === "composition") return true;
    // Undo may restore the original pair presentation while retaining the same
    // source-owned editing history. Its viewport must not become a new pair at 0.
    const key = assembly?.subview?.historyKey;
    return key === buildSubviewCompositionHistoryKey(assembly?.selectedChrName)
      && assembly?.subviewHistoryByKey?.[key]?.version === SUBVIEW_COMPOSITION_HISTORY_SCHEMA_VERSION;
  }

  function setSubviewCompositionViewportFromScroll(store, element, scrollLeft) {
    const state = store.getState();
    if (!usesSubviewWorldViewport(state.assembly)) return false;
    const savedViewport = state.assembly?.subviewCompositionViewport || {};
    const domainSpanBp = Number(element?.dataset?.subviewDomainSpanBp);
    const innerWidth = Number(element?.dataset?.subviewInnerWidth);
    const measuredBpPerPx = Number.isFinite(domainSpanBp) && domainSpanBp > 0
      && Number.isFinite(innerWidth) && innerWidth > 0
      ? domainSpanBp / innerWidth
      : null;
    const bpPerPx = state.assembly?.subviewTrackView?.fullRange === true
      || state.assembly?.subview?.summary?.mode !== "composition"
      ? measuredBpPerPx
      : Number(savedViewport.bpPerPx) > 0 ? Number(savedViewport.bpPerPx) : measuredBpPerPx;
    if (!Number.isFinite(bpPerPx) || bpPerPx <= 0) return false;
    const viewboxMinX = Number(element?.dataset?.subviewViewboxMinX || 0);
    const leftBp = Number(element?.dataset?.subviewWindowStartBp || 0)
      + (Math.max(0, Number(scrollLeft || 0))
      + (Number.isFinite(viewboxMinX) ? viewboxMinX : 0)) * bpPerPx;
    if (Math.abs(Number(savedViewport.leftBp || 0) - leftBp) < 0.5
      && Math.abs(Number(savedViewport.bpPerPx || 0) - bpPerPx) < 0.000001) return false;
    store.setState({
      ...state,
      assembly: updateSubviewCompositionViewport(state.assembly, {
        ...savedViewport,
        bpPerPx,
        leftBp,
      }),
    });
    return true;
  }

  function schedulePersistAssemblyScrollState(
    host,
    store,
    deps = getPersistDeps(),
    timerApi = getTimerApi(),
  ) {
    if (session.pendingAssemblyScrollStatePersistTimer !== null) {
      timerApi.clearTimeout(session.pendingAssemblyScrollStatePersistTimer);
    }
    session.pendingAssemblyScrollStatePersistTimer = timerApi.setTimeout(() => {
      session.pendingAssemblyScrollStatePersistTimer = null;
      void persistProjectAssemblyViewStateFromStore(host, store, deps);
    }, 120);
  }

  function applyTrackScrollLeft(trackScrollEls, scrollLeft, sourceElement = null) {
    trackScrollEls.forEach((element) => {
      if (element === sourceElement) {
        return;
      }
      element.scrollLeft = scrollLeft;
      syncBandCanvasViewport(element);
    });
  }

  function bindTrackScrollSync(host, store, deps = {}) {
    const schedulePersistScrollState =
      deps.schedulePersistAssemblyScrollState || schedulePersistAssemblyScrollState;
    const requestedScope = String(deps.scope || "all").trim().toLowerCase();
    const scope = ["main", "subview", "final-path"].includes(requestedScope)
      ? requestedScope
      : "all";
    const shouldBindMain = scope === "all" || scope === "main";
    const shouldBindSubview = scope === "all" || scope === "subview";
    const shouldBindFinalPath = scope === "all" || scope === "final-path";
    const hasTemporaryLoadingMarkup = Boolean(store.getState().assembly?.loading);
    const shouldClearMissing = scope === "all" && !hasTemporaryLoadingMarkup && deps.preserveMissing !== true;
    let viewportChanged = false;
    const nextMeasuredTrackViewportWidths = resolveMeasuredTrackViewportWidths(
      readAssemblyTrackViewportWidths(host),
      session.measuredTrackViewportPxByRole,
    );
    if (haveMeasuredTrackViewportWidthsChanged(
      session.measuredTrackViewportPxByRole,
      nextMeasuredTrackViewportWidths,
    )) {
      // First measurement/new context must restore the saved world viewport;
      // only a previously bound same-context interval can be rebased on resize.
      const sameContext = session.lastSubviewViewportKey === buildSubviewTrackViewportKey(store.getState());
      const compositionRebased = updateMeasuredWidths(store, nextMeasuredTrackViewportWidths, sameContext);
      viewportChanged = true;
      // These elements still contain the old scale. Let the caller rerender
      // before restoring/synchronizing their pixel scroll positions.
      if (compositionRebased) return true;
    }
    const trackScrollEls = Array.from(
      host?.querySelectorAll?.(".assembly-track-scroll[data-track-role]") || [],
    ).filter(element => {
      const owner = element.closest?.("[data-local-view-window]");
      return !owner || owner === host?.closest?.("[data-local-view-window]");
    });
    const subviewTrackScrollEls = trackScrollEls.filter(
      (element) => String(element.dataset.trackRole || "").trim() === "subview",
    );
    const syncedTrackScrollEls = trackScrollEls.filter(
      (element) => String(element.dataset.trackRole || "").trim() !== "subview",
    );

    if (shouldBindMain && !syncedTrackScrollEls.length && shouldClearMissing) {
      session.lastTrackViewportKey = "";
      session.lastTrackScrollLeft = 0;
      session.lastPrimaryTrackViewboxMinX = 0;
      if (setAssemblyViewportScrollState(store, "trackScrollState", {})) {
        schedulePersistScrollState(host, store);
      }
    } else if (shouldBindMain && syncedTrackScrollEls.length) {
      const primaryScroll = syncedTrackScrollEls.find(
        (element) => element.dataset.trackRole === "primary",
      );
      const currentPrimaryViewboxMinX = Number(primaryScroll?.dataset.trackViewboxMinX || 0);
      if (Number.isFinite(currentPrimaryViewboxMinX)) {
        session.lastTrackScrollLeft = resolveTrackScrollLeftForViewboxShift(
          session.lastTrackScrollLeft,
          session.lastPrimaryTrackViewboxMinX,
          currentPrimaryViewboxMinX,
          { preserveViewport: !session.trackContigDragActive },
        );
        session.lastPrimaryTrackViewboxMinX = currentPrimaryViewboxMinX;
      }
      if (session.pendingPrimaryViewportAnchorBp !== null) {
        const anchoredScrollLeft = resolveScrollLeftForViewportAnchorBp(
          session.pendingPrimaryViewportAnchorBp,
          readTrackViewportMetrics(primaryScroll, "primary"),
        );
        if (anchoredScrollLeft !== null) {
          session.lastTrackScrollLeft = anchoredScrollLeft;
        }
        session.pendingPrimaryViewportAnchorBp = null;
      }

      const state = store.getState();
      const nextViewportKey = buildMainTrackViewportKey(state);
      const shouldApplyPendingFocus = Boolean(session.pendingTrackAutoFocusMode);
      if (nextViewportKey !== session.lastTrackViewportKey || shouldApplyPendingFocus) {
        session.lastTrackViewportKey = nextViewportKey;
        const persistedScrollLeft = resolvePersistedViewportScrollLeft(
          state.assembly.trackScrollState,
          nextViewportKey,
        );
        if (shouldApplyPendingFocus) {
          const focusCenter = Number(primaryScroll?.dataset.focusCenter || 0);
          const focusStart = Number(primaryScroll?.dataset.focusStart || 0);
          const viewportWidth = primaryScroll?.clientWidth || 0;
          if (session.pendingTrackAutoFocusMode === "start") {
            session.lastTrackScrollLeft = Math.max(0, Math.round(focusStart));
          } else {
            session.lastTrackScrollLeft = Math.max(0, Math.round(focusCenter - viewportWidth / 2));
          }
        } else if (session.suppressNextTrackAutoFocus) {
          session.suppressNextTrackAutoFocus = false;
        } else if (persistedScrollLeft !== null) {
          session.lastTrackScrollLeft = persistedScrollLeft;
        } else {
          const focusCenter = Number(primaryScroll?.dataset.focusCenter || 0);
          const viewportWidth = primaryScroll?.clientWidth || 0;
          session.lastTrackScrollLeft = Math.max(0, Math.round(focusCenter - viewportWidth / 2));
        }
        session.pendingTrackAutoFocusMode = null;
      }
      if (state.assembly.trackView?.fullRange === true) session.lastTrackScrollLeft = 0;
      if (setAssemblyViewportScrollState(store, "trackScrollState", {
        viewportKey: session.lastTrackViewportKey,
        scrollLeft: session.lastTrackScrollLeft,
      })) {
        schedulePersistScrollState(host, store);
      }
      applyTrackScrollLeft(syncedTrackScrollEls, session.lastTrackScrollLeft);

      let syncing = false;
      syncedTrackScrollEls.forEach((element) => {
        bindCurrentViewportScroll(element, store, buildMainTrackViewportKey, () => {
          if (syncing) {
            return;
          }
          syncing = true;
          session.lastTrackScrollLeft = element.scrollLeft;
          applyTrackScrollLeft(syncedTrackScrollEls, session.lastTrackScrollLeft, element);
          if (setAssemblyViewportScrollState(store, "trackScrollState", {
            viewportKey: session.lastTrackViewportKey,
            scrollLeft: session.lastTrackScrollLeft,
          })) {
            schedulePersistScrollState(host, store);
          }
          syncing = false;
        });
      });
    }

    if (shouldBindSubview && !subviewTrackScrollEls.length && shouldClearMissing) {
      session.lastSubviewViewportKey = "";
      session.lastSubviewScrollLeft = 0;
      if (setAssemblyViewportScrollState(store, "subviewTrackScrollState", {})) {
        schedulePersistScrollState(host, store);
      }
    } else if (shouldBindSubview && subviewTrackScrollEls.length) {
      const state = store.getState();
      const primarySubviewScroll = subviewTrackScrollEls[0] || null;
      const nextSubviewViewportKey = buildSubviewTrackViewportKey(state);
      const isComposition = String(state.assembly?.subview?.summary?.mode || "").trim() === "composition";
      if (usesSubviewWorldViewport(state.assembly)) {
        // Source-owned history, including its legacy baseline, owns the world
        // viewport. Old pixel offsets and the pair anchor path cannot restore
        // a changed scale or a negative world center.
        session.lastSubviewViewportKey = nextSubviewViewportKey;
        const viewport = state.assembly?.subviewCompositionViewport || {};
        const measuredScale = Number(primarySubviewScroll?.dataset?.subviewDomainSpanBp)
          / Number(primarySubviewScroll?.dataset?.subviewInnerWidth);
        const bpPerPx = !isComposition && Number.isFinite(measuredScale) && measuredScale > 0
          ? measuredScale : Number(viewport.bpPerPx);
        const windowStartBp = Number(primarySubviewScroll?.dataset?.subviewWindowStartBp || 0);
        const viewboxMinX = Number(primarySubviewScroll?.dataset?.subviewViewboxMinX || 0);
        session.lastSubviewScrollLeft = Number.isFinite(bpPerPx) && bpPerPx > 0
          ? Math.max(0, (Number(viewport.leftBp || 0) - windowStartBp) / bpPerPx
            - (Number.isFinite(viewboxMinX) ? viewboxMinX : 0))
          : 0;
        session.pendingSubviewViewportAnchorBp = null;
      } else if (nextSubviewViewportKey !== session.lastSubviewViewportKey) {
        session.lastSubviewViewportKey = nextSubviewViewportKey;
        const persistedScrollLeft = resolvePersistedViewportScrollLeft(
          state.assembly.subviewTrackScrollState,
          nextSubviewViewportKey,
        );
        if (persistedScrollLeft !== null) {
          session.lastSubviewScrollLeft = persistedScrollLeft;
        } else {
          session.lastSubviewScrollLeft = 0;
        }
      }
      if (session.pendingSubviewViewportAnchorBp !== null) {
        const anchoredScrollLeft = resolveScrollLeftForViewportAnchorBp(
          session.pendingSubviewViewportAnchorBp,
          readTrackViewportMetrics(primarySubviewScroll, "subview"),
        );
        if (anchoredScrollLeft !== null) {
          session.lastSubviewScrollLeft = anchoredScrollLeft;
        }
        session.pendingSubviewViewportAnchorBp = null;
      }
      if (state.assembly.subviewTrackView?.fullRange === true) {
        session.lastSubviewScrollLeft = 0;
        setSubviewCompositionViewportFromScroll(store, primarySubviewScroll, 0);
      }
      if (setAssemblyViewportScrollState(store, "subviewTrackScrollState", {
        viewportKey: session.lastSubviewViewportKey,
        scrollLeft: session.lastSubviewScrollLeft,
      })) {
        schedulePersistScrollState(host, store);
      }
      applyTrackScrollLeft(subviewTrackScrollEls, session.lastSubviewScrollLeft);

      let subviewSyncing = false;
      subviewTrackScrollEls.forEach((element) => {
        // Restoration is quantized by the browser. Its queued scroll event
        // must not overwrite the precise world interval (and accumulate drift
        // on repeated resize); actual subsequent movement still owns scrolling.
        let observedScrollLeft = element.scrollLeft;
        bindCurrentViewportScroll(element, store, buildSubviewTrackViewportKey, () => {
          if (subviewSyncing || element.scrollLeft === observedScrollLeft) {
            return;
          }
          observedScrollLeft = element.scrollLeft;
          subviewSyncing = true;
          session.lastSubviewScrollLeft = element.scrollLeft;
          applyTrackScrollLeft(subviewTrackScrollEls, session.lastSubviewScrollLeft, element);
          setSubviewCompositionViewportFromScroll(store, element, session.lastSubviewScrollLeft);
          if (setAssemblyViewportScrollState(store, "subviewTrackScrollState", {
            viewportKey: session.lastSubviewViewportKey,
            scrollLeft: session.lastSubviewScrollLeft,
          })) {
            schedulePersistScrollState(host, store);
          }
          subviewSyncing = false;
        });
      });
    }

    if (shouldBindFinalPath) {
      const finalPathScrollEl = host?.matches?.("[data-final-path-graph-viewport], .assembly-final-path-svg-wrap") ? host :
        host?.querySelector?.("[data-final-path-graph-viewport]")
        || host?.querySelector?.(".assembly-final-path-svg-wrap")
        || null;
      if (finalPathScrollEl) {
        const state = store.getState();
        const nextFinalPathViewportKey = buildFinalPathTrackViewportKey(state);
        if (nextFinalPathViewportKey !== session.lastFinalPathViewportKey) {
          session.lastFinalPathViewportKey = nextFinalPathViewportKey;
          session.lastFinalPathScrollLeft = resolvePersistedViewportScrollLeft(
            state.assembly.finalPathTrackScrollState,
            nextFinalPathViewportKey,
          ) ?? 0;
        }
        if (setAssemblyViewportScrollState(store, "finalPathTrackScrollState", {
          viewportKey: session.lastFinalPathViewportKey,
          scrollLeft: session.lastFinalPathScrollLeft,
        })) {
          schedulePersistScrollState(host, store);
        }
        finalPathScrollEl.scrollLeft = session.lastFinalPathScrollLeft;
        let finalPathSyncing = false;
        if (typeof finalPathScrollEl.addEventListener === "function") {
          bindCurrentViewportScroll(finalPathScrollEl, store, buildFinalPathTrackViewportKey, () => {
            if (finalPathSyncing) {
              return;
            }
            finalPathSyncing = true;
            session.lastFinalPathScrollLeft = Number(finalPathScrollEl.scrollLeft || 0);
            if (setAssemblyViewportScrollState(store, "finalPathTrackScrollState", {
              viewportKey: session.lastFinalPathViewportKey,
              scrollLeft: session.lastFinalPathScrollLeft,
            })) {
              schedulePersistScrollState(host, store);
            }
            finalPathSyncing = false;
          });
        }
      }
    }
    return viewportChanged;
  }

  function rememberTrackViewportAnchor(host, viewKey = "trackView") {
    const isSubview = viewKey === "subviewTrackView";
    const trackRole = isSubview ? "subview" : "primary";
    const scrollEl = resolveActiveTrackScrollElement(host, trackRole, null);
    const metrics = readTrackViewportMetrics(scrollEl, trackRole);
    const centerBp = resolveViewportAnchorBp(scrollEl?.scrollLeft || 0, metrics);
    if (centerBp === null) {
      if (isSubview) {
        session.pendingSubviewViewportAnchorBp = null;
      } else {
        session.pendingPrimaryViewportAnchorBp = null;
      }
      return null;
    }
    if (isSubview) {
      session.pendingSubviewViewportAnchorBp = centerBp;
    } else {
      session.pendingPrimaryViewportAnchorBp = centerBp;
    }
    return centerBp;
  }

  return {
    bindTrackScrollSync,
    bindTrackViewportResize,
    disposeTrackViewportResize,
    getMeasuredTrackViewportPx,
    readAssemblyTrackViewportWidths,
    rememberTrackViewportAnchor,
  };
}
