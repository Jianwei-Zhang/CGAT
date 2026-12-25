import { getMessages } from "../i18n/index.js";

export const WINDOW_CHROME_MODES = Object.freeze(["custom", "macos-overlay"]);

export const WINDOW_RESIZE_DIRECTIONS = Object.freeze([
  { direction: "North", className: "is-north" },
  { direction: "South", className: "is-south" },
  { direction: "East", className: "is-east" },
  { direction: "West", className: "is-west" },
  { direction: "NorthWest", className: "is-north-west" },
  { direction: "NorthEast", className: "is-north-east" },
  { direction: "SouthWest", className: "is-south-west" },
  { direction: "SouthEast", className: "is-south-east" },
]);

export const WINDOW_DRAG_IGNORE_SELECTOR = [
  "button",
  "a",
  "input",
  "select",
  "textarea",
  "label",
  '[role="button"]',
  '[role="combobox"]',
  '[role="listbox"]',
  ".shell-select",
  ".assembly-navigation",
  ".route-nav",
  ".nav-session-controls",
].join(", ");

const WINDOW_CONTROL_ICONS = Object.freeze({
  minimize: '<line x1="1.5" y1="6" x2="10.5" y2="6"></line>',
  maximize: '<rect x="1.75" y="1.75" width="8.5" height="8.5" rx="0.9"></rect>',
  restore: '<path d="M3.75 3.75V2.25a.6.6 0 0 1 .6-.6h5.4a.6.6 0 0 1 .6.6v5.4a.6.6 0 0 1-.6.6h-1.5"></path><rect x="1.75" y="3.75" width="6.5" height="6.5" rx="0.8"></rect>',
  close: '<path d="M2.25 2.25l7.5 7.5M9.75 2.25l-7.5 7.5"></path>',
});

function escapeAttr(value) {
  return String(value ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;");
}

function resolveLocale(getLocale) {
  const locale = typeof getLocale === "function" ? getLocale() : getLocale;
  return locale === "en" ? "en" : "zh";
}

function getTauriCurrentWindow(win = globalThis.window) {
  try {
    return win?.__TAURI__?.window?.getCurrentWindow?.() || null;
  } catch {
    return null;
  }
}

function invokeWindowMethod(nativeWindow, method, ...args) {
  if (typeof nativeWindow?.[method] !== "function") return Promise.resolve(undefined);
  try {
    return Promise.resolve(nativeWindow[method](...args)).catch(() => undefined);
  } catch {
    return Promise.resolve(undefined);
  }
}

function setDataAttr(node, attrName, datasetKey, value) {
  if (!node) return;
  const text = String(value);
  node.setAttribute?.(attrName, text);
  if (node.dataset && node.dataset[datasetKey] !== text) {
    node.dataset[datasetKey] = text;
  }
}

export function getWindowChromeMode(win = globalThis.window) {
  const mode = win?.__GPM_WINDOW_CHROME__?.mode;
  return WINDOW_CHROME_MODES.includes(mode) ? mode : "none";
}

export function isInteractiveWindowDragTarget(target) {
  const element = target?.nodeType === 3 ? target.parentElement : target;
  if (!element) return false;
  if (typeof element.closest === "function") {
    return Boolean(element.closest(WINDOW_DRAG_IGNORE_SELECTOR));
  }
  if (typeof element.matches === "function") {
    return Boolean(element.matches(WINDOW_DRAG_IGNORE_SELECTOR));
  }
  return false;
}

export function windowControlIcon(kind) {
  const body = WINDOW_CONTROL_ICONS[kind] || WINDOW_CONTROL_ICONS.maximize;
  return `<svg class="app-window-control-icon" data-window-control-icon="${escapeAttr(kind)}" xmlns="http://www.w3.org/2000/svg" width="12" height="12" viewBox="0 0 12 12" fill="none" stroke="currentColor" stroke-width="1.2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true" focusable="false">${body}</svg>`;
}

export function renderWindowChromeControls(labels, mode = getWindowChromeMode()) {
  if (mode !== "custom") return "";
  const groupLabel = escapeAttr(labels.windowControls);
  const minimizeLabel = escapeAttr(labels.windowMinimize);
  const maximizeLabel = escapeAttr(labels.windowMaximize);
  const closeLabel = escapeAttr(labels.windowClose);
  return `
    <span class="app-window-controls-divider" aria-hidden="true"></span>
    <div class="app-window-controls" data-window-chrome-controls role="group" aria-label="${groupLabel}">
      <button type="button" class="app-window-control" data-window-action="minimize" data-app-tooltip="${minimizeLabel}" aria-label="${minimizeLabel}">${windowControlIcon("minimize")}</button>
      <button type="button" class="app-window-control" data-window-action="toggle-maximize" data-window-maximized="false" data-app-tooltip="${maximizeLabel}" aria-label="${maximizeLabel}">${windowControlIcon("maximize")}</button>
      <button type="button" class="app-window-control is-close" data-window-action="close" data-app-tooltip="${closeLabel}" aria-label="${closeLabel}">${windowControlIcon("close")}</button>
    </div>
  `;
}

export function renderWindowResizeHandles(mode = getWindowChromeMode()) {
  if (mode !== "custom") return "";
  const handles = WINDOW_RESIZE_DIRECTIONS.map(
    ({ direction, className }) =>
      `<div class="app-window-resize-handle ${className}" data-window-resize="${direction}"></div>`,
  ).join("");
  return `<div class="app-window-resize-handles" data-window-resize-handles aria-hidden="true">${handles}</div>`;
}

const chromeBindings = new WeakMap();

export function syncAppWindowChromeLocale(root, { getLocale } = {}) {
  chromeBindings.get(root)?.syncLabels?.(getLocale);
}

export function bindAppWindowChrome(root, { getLocale, win = globalThis.window } = {}) {
  chromeBindings.get(root)?.dispose?.();
  if (!root) return () => {};
  const mode = getWindowChromeMode(win);
  if (mode === "none") return () => {};

  const shell = root.querySelector?.(".desktop-shell") || null;
  const nav = root.querySelector?.(".app-nav") || null;
  const minButton = root.querySelector?.('[data-window-action="minimize"]') || null;
  const maxButton = root.querySelector?.('[data-window-action="toggle-maximize"]') || null;
  const closeButton = root.querySelector?.('[data-window-action="close"]') || null;
  const controlsGroup = root.querySelector?.("[data-window-chrome-controls]") || null;
  const nativeWindow = getTauriCurrentWindow(win);

  const cleanups = [];
  let disposed = false;
  let maximized = false;
  let unlistenResized = null;

  const on = (node, type, listener) => {
    if (!node?.addEventListener) return;
    node.addEventListener(type, listener);
    cleanups.push(() => node.removeEventListener?.(type, listener));
  };

  const syncLabels = (localeGetter = getLocale) => {
    const labels = getMessages(resolveLocale(localeGetter), "shell");
    if (controlsGroup) {
      controlsGroup.setAttribute?.("aria-label", labels.windowControls);
    }
    if (minButton) {
      minButton.setAttribute?.("aria-label", labels.windowMinimize);
      minButton.setAttribute?.("data-app-tooltip", labels.windowMinimize);
    }
    if (maxButton) {
      const label = maximized ? labels.windowRestore : labels.windowMaximize;
      maxButton.setAttribute?.("aria-label", label);
      maxButton.setAttribute?.("data-app-tooltip", label);
      setDataAttr(maxButton, "data-window-maximized", "windowMaximized", maximized);
      maxButton.innerHTML = windowControlIcon(maximized ? "restore" : "maximize");
    }
    if (closeButton) {
      closeButton.setAttribute?.("aria-label", labels.windowClose);
      closeButton.setAttribute?.("data-app-tooltip", labels.windowClose);
    }
  };

  const applyMaximizedState = (nextMaximized) => {
    maximized = Boolean(nextMaximized);
    if (shell) {
      setDataAttr(shell, "data-window-maximized", "windowMaximized", maximized);
    }
    syncLabels(getLocale);
  };

  const syncMaximized = () => invokeWindowMethod(nativeWindow, "isMaximized").then((value) => {
    if (!disposed && typeof value === "boolean") {
      applyMaximizedState(value);
    }
  });

  if (nav) {
    on(nav, "pointerdown", (event) => {
      if (event.button !== undefined && event.button !== 0) return;
      if (event.isPrimary === false) return;
      if (Number(event.detail) >= 2) return;
      if (isInteractiveWindowDragTarget(event.target)) return;
      void invokeWindowMethod(nativeWindow, "startDragging");
    });
    on(nav, "mousedown", (event) => {
      if (!nativeWindow) return;
      if (event.button !== undefined && event.button !== 0) return;
      if (isInteractiveWindowDragTarget(event.target)) return;
      // Avoid Tauri's window-level data-tauri-drag-region mousedown handler
      // double-invoking startDragging or toggleMaximize alongside our handlers.
      event.stopPropagation?.();
    });
    on(nav, "dblclick", (event) => {
      if (event.button !== undefined && event.button !== 0) return;
      if (isInteractiveWindowDragTarget(event.target)) return;
      void invokeWindowMethod(nativeWindow, "toggleMaximize").then(() => {
        if (!disposed) void syncMaximized();
      });
    });
  }

  if (mode === "custom") {
    on(minButton, "click", () => {
      void invokeWindowMethod(nativeWindow, "minimize");
    });
    on(maxButton, "click", () => {
      void invokeWindowMethod(nativeWindow, "toggleMaximize").then(() => {
        if (!disposed) void syncMaximized();
      });
    });
    on(closeButton, "click", () => {
      void invokeWindowMethod(nativeWindow, "close");
    });

    for (const handle of root.querySelectorAll?.("[data-window-resize]") || []) {
      const direction = handle.dataset?.windowResize || handle.getAttribute?.("data-window-resize");
      if (!direction) continue;
      on(handle, "pointerdown", (event) => {
        if (event.button !== undefined && event.button !== 0) return;
        if (event.isPrimary === false) return;
        event.preventDefault?.();
        void invokeWindowMethod(nativeWindow, "startResizeDragging", direction);
      });
    }

    if (typeof nativeWindow?.onResized === "function") {
      try {
        const maybeUnlisten = nativeWindow.onResized(() => {
          if (!disposed) void syncMaximized();
        });
        if (typeof maybeUnlisten === "function") {
          unlistenResized = maybeUnlisten;
        } else if (typeof maybeUnlisten?.then === "function") {
          void maybeUnlisten.then((fn) => {
            if (typeof fn !== "function") return;
            if (disposed) {
              try { fn(); } catch {}
            } else {
              unlistenResized = fn;
            }
          }).catch(() => {});
        }
      } catch {
        // ignore resize listener registration failure
      }
    }

    applyMaximizedState(false);
    void syncMaximized();
  }

  const dispose = () => {
    if (disposed) return;
    disposed = true;
    cleanups.splice(0).forEach((cleanup) => {
      try { cleanup(); } catch {}
    });
    if (typeof unlistenResized === "function") {
      try { unlistenResized(); } catch {}
      unlistenResized = null;
    }
    chromeBindings.delete(root);
  };

  chromeBindings.set(root, { dispose, syncLabels });
  return dispose;
}
