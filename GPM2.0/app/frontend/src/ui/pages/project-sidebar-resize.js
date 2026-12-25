import { projectIcon } from "./project-icons.js";
import { prefersReducedMotion } from "../shell/app-motion.js";

// UI-only preference: never write layout changes to project data or rerender previews per move.
const STORAGE_KEY = "gpm.project-library-width";
export const SIDEBAR_COLLAPSED_KEY = "gpm.project-library-collapsed";
const bindings = new WeakMap();
const MIN_WIDTH = 220;
const MAX_WIDTH = 560;
const DETAIL_MIN_WIDTH = 400;
const FLYOUT_LEAVE_DELAY_MS = 180;
let persistedFlyoutOpen = false;

export function isProjectSidebarFlyoutOpen() {
  return persistedFlyoutOpen;
}

export function resetProjectSidebarFlyout() {
  persistedFlyoutOpen = false;
}

export function readProjectSidebarCollapsed(storage = globalThis.window?.localStorage) {
  try {
    return storage?.getItem?.(SIDEBAR_COLLAPSED_KEY) === "1";
  } catch {
    return false;
  }
}

export function writeProjectSidebarCollapsed(collapsed, storage = globalThis.window?.localStorage) {
  try {
    if (collapsed) storage?.setItem?.(SIDEBAR_COLLAPSED_KEY, "1");
    else storage?.removeItem?.(SIDEBAR_COLLAPSED_KEY);
  } catch {
    /* Optional preference. */
  }
}

export function projectSidebarBounds(containerWidth) {
  return { min: MIN_WIDTH, max: Math.max(MIN_WIDTH, Math.min(MAX_WIDTH, containerWidth - DETAIL_MIN_WIDTH)) };
}

export function bindProjectSidebarResize(host) {
  bindings.get(host)?.();
  const browser = host.querySelector(".project-browser");
  const handle = host.querySelector(".project-sidebar-splitter");
  if (!browser || !handle) return;
  const view = browser.ownerDocument?.defaultView || globalThis.window;
  let preferred = null;
  let collapsed = false;
  try {
    const saved = Number(view.localStorage.getItem(STORAGE_KEY));
    if (Number.isFinite(saved) && saved >= MIN_WIDTH && saved <= MAX_WIDTH) preferred = saved;
    collapsed = view.localStorage.getItem(SIDEBAR_COLLAPSED_KEY) === "1";
  } catch { /* Storage can be unavailable; resizing still works for this binding. */ }
  let width = 280;
  let drag = null;
  let flyoutOpen = collapsed && persistedFlyoutOpen;
  let flyoutLeaveTimer = null;
  let sidebarAnimFrame = null;
  let observer;
  let disposed = false;
  let containerWidth = browser.getBoundingClientRect().width;
  const doc = browser.ownerDocument || globalThis.document;
  const switcherBtn = browser.querySelector?.("[data-project-sidebar-switcher]");
  const flyoutPanel = browser.querySelector?.(".project-library-panel");
  const recents = browser.querySelector?.(".project-recents");
  const listeners = [];
  const bounds = () => projectSidebarBounds(browser.getBoundingClientRect().width);
  const defaultWidth = () => Number.parseFloat(view.getComputedStyle(browser).getPropertyValue("--project-sidebar-default")) || 280;
  const apply = requested => {
    const { min, max } = bounds();
    width = Math.round(Math.max(min, Math.min(max, requested)));
    browser.style.setProperty("--project-sidebar-width", `${width}px`);
    handle.setAttribute("aria-valuemin", String(min));
    handle.setAttribute("aria-valuemax", String(max));
    handle.setAttribute("aria-valuenow", String(width));
  };
  const cancelSidebarAnim = () => {
    if (sidebarAnimFrame !== null) {
      view?.cancelAnimationFrame?.(sidebarAnimFrame);
      sidebarAnimFrame = null;
    }
    if (browser?.style) browser.style.gridTemplateColumns = "";
    if (recents?.style) recents.style.overflow = "";
  };
  const animateSidebarWidth = (fromWidth, toWidth, nextCollapsed) => {
    cancelSidebarAnim();
    if (
      disposed
      || prefersReducedMotion(view)
      || typeof view?.requestAnimationFrame !== "function"
      || !browser?.style
      || !Number.isFinite(fromWidth)
      || !Number.isFinite(toWidth)
      || Math.abs(toWidth - fromWidth) < 2
    ) {
      return;
    }
    const duration = 220;
    const now = () => (typeof view?.performance?.now === "function" ? view.performance.now() : Date.now());
    const startTime = now();
    if (recents?.style) recents.style.overflow = "hidden";
    const templateFor = px => (nextCollapsed ? `${px.toFixed(1)}px minmax(0, 1fr)` : `${px.toFixed(1)}px 0 minmax(0, 1fr)`);
    browser.style.gridTemplateColumns = templateFor(fromWidth);
    if (!nextCollapsed && typeof flyoutPanel?.animate === "function") {
      try {
        flyoutPanel.animate(
          [
            { opacity: 0, transform: "translate3d(-8px, 0, 0)" },
            { opacity: 1, transform: "translate3d(0, 0, 0)" },
          ],
          { duration: 200, easing: "cubic-bezier(0.22, 1, 0.36, 1)", fill: "none" },
        );
      } catch {}
    } else if (nextCollapsed && typeof switcherBtn?.animate === "function") {
      try {
        switcherBtn.animate(
          [{ opacity: 0 }, { opacity: 1 }],
          { duration: 180, easing: "cubic-bezier(0.22, 1, 0.36, 1)", fill: "none" },
        );
      } catch {}
    }
    const step = () => {
      if (disposed || drag || browser.isConnected === false) {
        cancelSidebarAnim();
        return;
      }
      const progress = Math.min(1, Math.max(0, (now() - startTime) / duration));
      const eased = 1 - ((1 - progress) ** 3);
      const current = fromWidth + ((toWidth - fromWidth) * eased);
      browser.style.gridTemplateColumns = templateFor(current);
      if (progress < 1) {
        sidebarAnimFrame = view.requestAnimationFrame(step);
      } else {
        cancelSidebarAnim();
      }
    };
    sidebarAnimFrame = view.requestAnimationFrame(step);
  };
  const cancelFlyoutLeave = () => {
    if (flyoutLeaveTimer !== null) {
      clearTimeout(flyoutLeaveTimer);
      flyoutLeaveTimer = null;
    }
  };
  const hasBlockingOverlay = () => Boolean(
    doc?.querySelector?.("[data-library-menu], [data-workspace-history-context-menu], .modal-overlay, dialog[open]"),
  );
  const positionFlyout = () => {
    if (!flyoutPanel?.style || !flyoutOpen || !collapsed) return;
    const rect = recents?.getBoundingClientRect?.() || browser.getBoundingClientRect?.();
    if (!rect || !Number.isFinite(rect.right)) return;
    const left = Math.max(8, Math.round(rect.right) + 6);
    const top = Math.max(8, Math.round(rect.top) + 8);
    const viewportHeight = Number(view?.innerHeight) || 720;
    const maxHeight = Math.max(240, viewportHeight - top - 16);
    flyoutPanel.style.left = `${left}px`;
    flyoutPanel.style.top = `${top}px`;
    flyoutPanel.style.maxHeight = `${maxHeight}px`;
  };
  const setFlyoutOpen = (next, { focusReturn = false, focusInput = true } = {}) => {
    cancelFlyoutLeave();
    const target = Boolean(next) && collapsed;
    persistedFlyoutOpen = target;
    if (flyoutOpen === target) {
      if (target) {
        browser.classList.add("is-sidebar-flyout-open");
        switcherBtn?.setAttribute?.("aria-expanded", "true");
        positionFlyout();
      }
      return;
    }
    flyoutOpen = target;
    if (flyoutOpen) browser.classList.add("is-sidebar-flyout-open");
    else browser.classList.remove("is-sidebar-flyout-open");
    switcherBtn?.setAttribute?.("aria-expanded", String(flyoutOpen));
    if (flyoutOpen) {
      positionFlyout();
      if (!prefersReducedMotion(view) && typeof flyoutPanel?.animate === "function") {
        try {
          flyoutPanel.animate(
            [
              { opacity: 0, transform: "translate3d(-6px, 0, 0)" },
              { opacity: 1, transform: "translate3d(0, 0, 0)" },
            ],
            { duration: 160, easing: "cubic-bezier(0.22, 1, 0.36, 1)", fill: "none" },
          );
        } catch {}
      }
      if (focusInput) {
        const focusTarget = flyoutPanel?.querySelector?.(".library-search-input, [data-recent-path]");
        focusTarget?.focus?.({ preventScroll: true });
      }
    } else if (flyoutPanel?.style) {
      flyoutPanel.style.left = "";
      flyoutPanel.style.top = "";
      flyoutPanel.style.maxHeight = "";
      if (focusReturn) switcherBtn?.focus?.({ preventScroll: true });
    }
  };
  const scheduleFlyoutLeave = () => {
    cancelFlyoutLeave();
    if (!flyoutOpen || !collapsed) return;
    flyoutLeaveTimer = setTimeout(() => {
      flyoutLeaveTimer = null;
      if (disposed || !flyoutOpen || !collapsed || hasBlockingOverlay()) return;
      setFlyoutOpen(false);
    }, FLYOUT_LEAVE_DELAY_MS);
  };
  const syncCollapsed = () => {
    if (collapsed) browser.classList.add("is-sidebar-collapsed");
    else browser.classList.remove("is-sidebar-collapsed");
    if (!collapsed) setFlyoutOpen(false);
    else if (flyoutOpen) setFlyoutOpen(true, { focusInput: false });
    const toggleBtn = browser.querySelector?.("[data-project-sidebar-toggle]");
    if (toggleBtn) {
      const label = collapsed ? (toggleBtn.dataset?.expandLabel || "") : (toggleBtn.dataset?.collapseLabel || "");
      toggleBtn.setAttribute("aria-expanded", String(!collapsed));
      if (label) {
        toggleBtn.setAttribute("aria-label", label);
        toggleBtn.setAttribute("data-app-tooltip", label);
      }
      toggleBtn.innerHTML = projectIcon(collapsed ? "sidebarExpand" : "sidebarCollapse");
    }
    for (const selector of ["#project-import-button", "#project-open-button"]) {
      const btn = browser.querySelector?.(selector);
      if (!btn) continue;
      if (collapsed) {
        const label = btn.getAttribute?.("aria-label") || "";
        if (label) btn.setAttribute("data-app-tooltip", label);
      } else {
        btn.removeAttribute?.("data-app-tooltip");
      }
    }
  };
  const setCollapsed = next => {
    const nextCollapsed = Boolean(next);
    const measuredFrom = Number(recents?.getBoundingClientRect?.().width || 0);
    const fromWidth = measuredFrom > 0 ? measuredFrom : (collapsed ? 48 : width);
    collapsed = nextCollapsed;
    cancelSidebarAnim();
    finish();
    if (!collapsed) setFlyoutOpen(false);
    writeProjectSidebarCollapsed(collapsed, view?.localStorage);
    syncCollapsed();
    if (!collapsed) apply(preferred ?? defaultWidth());
    const toWidth = collapsed ? 48 : width;
    animateSidebarWidth(fromWidth, toWidth, collapsed);
  };
  const save = () => {
    preferred = width;
    try { view.localStorage.setItem(STORAGE_KEY, String(width)); } catch { /* Optional preference. */ }
  };
  const finish = (commit = false) => {
    if (!drag) return;
    const { pointerId, startWidth } = drag;
    drag = null;
    browser.classList.remove("is-sidebar-resizing");
    if (commit) save();
    else apply(startWidth);
    if (handle.hasPointerCapture(pointerId)) handle.releasePointerCapture(pointerId);
  };
  const on = (type, listener) => {
    handle.addEventListener(type, listener);
    listeners.push(() => handle.removeEventListener(type, listener));
  };
  const onNode = (node, type, listener, options) => {
    if (!node?.addEventListener) return;
    node.addEventListener(type, listener, options);
    listeners.push(() => node.removeEventListener(type, listener, options));
  };
  onNode(browser.querySelector?.("[data-project-sidebar-toggle]"), "click", () => {
    setCollapsed(!collapsed);
  });
  onNode(switcherBtn, "click", () => {
    if (collapsed) setFlyoutOpen(!flyoutOpen);
  });
  onNode(switcherBtn, "pointerenter", cancelFlyoutLeave);
  onNode(switcherBtn, "pointerleave", event => {
    if (!flyoutOpen || !collapsed) return;
    const next = event?.relatedTarget;
    if (next && flyoutPanel?.contains?.(next)) return;
    scheduleFlyoutLeave();
  });
  onNode(flyoutPanel, "pointerenter", cancelFlyoutLeave);
  onNode(flyoutPanel, "pointerleave", event => {
    if (!flyoutOpen || !collapsed) return;
    const next = event?.relatedTarget;
    if (next && switcherBtn?.contains?.(next)) return;
    scheduleFlyoutLeave();
  });
  onNode(doc, "pointerdown", event => {
    if (!flyoutOpen || !collapsed) return;
    const target = event.target;
    if (flyoutPanel?.contains?.(target) || switcherBtn?.contains?.(target)) return;
    if (target?.closest?.("[data-library-menu], [data-workspace-history-context-menu], .modal-overlay, dialog")) return;
    setFlyoutOpen(false);
  }, true);
  onNode(doc, "keydown", event => {
    if (!flyoutOpen || !collapsed || event.key !== "Escape") return;
    if (hasBlockingOverlay()) return;
    event.preventDefault();
    setFlyoutOpen(false, { focusReturn: true });
  });
  onNode(view, "resize", () => {
    if (flyoutOpen && collapsed) positionFlyout();
  });
  on("pointerdown", event => {
    if (collapsed || event.button !== 0 || event.isPrimary === false || drag) return;
    cancelSidebarAnim();
    event.preventDefault();
    handle.focus({ preventScroll: true });
    handle.setPointerCapture(event.pointerId);
    drag = { pointerId: event.pointerId, startX: event.clientX, startWidth: width };
    browser.classList.add("is-sidebar-resizing");
  });
  on("pointermove", event => {
    if (drag?.pointerId !== event.pointerId) return;
    apply(drag.startWidth + event.clientX - drag.startX);
  });
  on("pointerup", event => {
    if (drag?.pointerId !== event.pointerId) return;
    apply(drag.startWidth + event.clientX - drag.startX);
    finish(true);
  });
  on("pointercancel", event => { if (drag?.pointerId === event.pointerId) finish(); });
  on("lostpointercapture", event => { if (drag?.pointerId === event.pointerId) finish(); });
  on("keydown", event => {
    if (event.key === "Escape" && drag) { event.preventDefault(); finish(); return; }
    if (collapsed || drag || !["ArrowLeft", "ArrowRight", "Home", "End"].includes(event.key)) return;
    event.preventDefault();
    const { min, max } = bounds();
    const step = event.shiftKey ? 40 : 10;
    apply(event.key === "Home" ? min : event.key === "End" ? max : width + (event.key === "ArrowLeft" ? -step : step));
    save();
  });
  on("dblclick", () => {
    if (collapsed) return;
    finish();
    preferred = null;
    try { view.localStorage.removeItem(STORAGE_KEY); } catch { /* Optional preference. */ }
    apply(defaultWidth());
  });
  const dispose = () => {
    if (disposed) return;
    disposed = true;
    cancelSidebarAnim();
    cancelFlyoutLeave();
    finish();
    observer?.disconnect();
    listeners.splice(0).forEach(remove => remove());
    bindings.delete(host);
  };
  syncCollapsed();
  apply(preferred ?? defaultWidth());
  if (view.ResizeObserver) {
    observer = new view.ResizeObserver(() => {
      // Route replacement removes the observed grid and delivers a final zero-size observation.
      if (!browser.isConnected) { dispose(); return; }
      const nextWidth = browser.getBoundingClientRect().width;
      if (nextWidth === containerWidth) return;
      containerWidth = nextWidth;
      finish();
      if (!collapsed) apply(preferred ?? defaultWidth());
    });
    observer.observe(browser);
  }
  bindings.set(host, dispose);
  return dispose;
}
