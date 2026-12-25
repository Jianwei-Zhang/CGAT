import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";

import { renderAppShell } from "../app-shell.js";
import {
  WINDOW_DRAG_IGNORE_SELECTOR,
  WINDOW_RESIZE_DIRECTIONS,
  bindAppWindowChrome,
  getWindowChromeMode,
  isInteractiveWindowDragTarget,
  syncAppWindowChromeLocale,
} from "../app-window-chrome.js";
import {
  clearAssemblySessionCache,
  rememberAssemblyDom,
  restoreAssemblyDom,
} from "../assembly-session-cache.js";

function withWindowChrome(chrome, fn) {
  const prevWindow = globalThis.window;
  globalThis.window = chrome === undefined ? {} : { __GPM_WINDOW_CHROME__: chrome };
  try {
    return fn();
  } finally {
    if (prevWindow === undefined) delete globalThis.window;
    else globalThis.window = prevWindow;
  }
}

function createMockNode(attrs = {}) {
  const listeners = new Map();
  const attrMap = new Map(Object.entries(attrs));
  const dataset = {};
  for (const [key, value] of attrMap) {
    if (key.startsWith("data-")) {
      const camel = key.slice(5).replace(/-([a-z])/g, (_, ch) => ch.toUpperCase());
      dataset[camel] = String(value);
    }
  }
  return {
    innerHTML: "",
    dataset,
    attrs: attrMap,
    listeners,
    setAttribute(name, value) {
      const text = String(value);
      attrMap.set(name, text);
      if (name.startsWith("data-")) {
        const camel = name.slice(5).replace(/-([a-z])/g, (_, ch) => ch.toUpperCase());
        dataset[camel] = text;
      }
    },
    getAttribute(name) {
      return attrMap.get(name) ?? null;
    },
    addEventListener(type, listener) {
      if (!listeners.has(type)) listeners.set(type, new Set());
      listeners.get(type).add(listener);
    },
    removeEventListener(type, listener) {
      listeners.get(type)?.delete(listener);
    },
    emit(type, event = {}) {
      for (const listener of [...(listeners.get(type) || [])]) {
        listener(event);
      }
    },
  };
}

function flushMicrotasks() {
  return new Promise((resolve) => setTimeout(resolve, 0));
}

test("getWindowChromeMode normalizes custom, macos-overlay, and falls back to none", () => {
  assert.equal(getWindowChromeMode({ __GPM_WINDOW_CHROME__: { mode: "custom" } }), "custom");
  assert.equal(getWindowChromeMode({ __GPM_WINDOW_CHROME__: { mode: "macos-overlay" } }), "macos-overlay");
  assert.equal(getWindowChromeMode({ __GPM_WINDOW_CHROME__: { mode: "unknown" } }), "none");
  assert.equal(getWindowChromeMode({}), "none");
  assert.equal(getWindowChromeMode(null), "none");
});

test("none mode renders zero window controls, zero resize handles, and no chrome drag attributes", () => {
  const html = withWindowChrome(undefined, () => renderAppShell({ locale: "en" }));
  assert.doesNotMatch(html, /data-window-chrome-mode/);
  assert.doesNotMatch(html, /data-tauri-drag-region/);
  assert.doesNotMatch(html, /data-window-action=/);
  assert.doesNotMatch(html, /data-window-resize=/);
  assert.doesNotMatch(html, /app-window-controls/);

  const root = { querySelector: () => { throw new Error("should not query in none mode"); } };
  const dispose = bindAppWindowChrome(root, { getLocale: () => "en", win: {} });
  assert.equal(typeof dispose, "function");
  dispose();
});

test("custom mode renders localized window controls and all 8 perimeter resize handles", () => {
  for (const [locale, expected] of [
    ["zh", { min: "最小化", max: "最大化", close: "关闭窗口", group: "窗口控制" }],
    ["en", { min: "Minimize", max: "Maximize", close: "Close", group: "Window Controls" }],
  ]) {
    const html = withWindowChrome({ mode: "custom", title: "Genome Puzzle Master (2.0.28)" }, () => renderAppShell({ locale }));
    assert.match(html, /<div class="desktop-shell" data-window-chrome-mode="custom" data-window-maximized="false">/);
    assert.match(html, /<nav class="panel app-nav" data-window-chrome-mode="custom" data-tauri-drag-region>/);
    assert.match(html, /<span class="app-brand" data-tauri-drag-region><svg class="app-brand-logo" viewBox="176 152 708 708" width="28" height="28"/);
    assert.doesNotMatch(html, /logo-background/);
    assert.match(html, new RegExp(`data-window-chrome-controls[^>]*aria-label="${expected.group}"`));
    assert.match(html, new RegExp(`data-window-action="minimize"[^>]*aria-label="${expected.min}"`));
    assert.match(html, new RegExp(`data-window-action="toggle-maximize"[^>]*aria-label="${expected.max}"`));
    assert.match(html, new RegExp(`class="app-window-control is-close" data-window-action="close"[^>]*aria-label="${expected.close}"`));
    for (const { direction } of WINDOW_RESIZE_DIRECTIONS) {
      assert.match(html, new RegExp(`data-window-resize="${direction}"`), `missing resize handle ${direction}`);
    }
    assert.equal((html.match(/data-window-resize="/g) || []).length, 8);
  }
});

test("macos-overlay mode sets chrome attributes and drag region without Windows buttons or resize handles", () => {
  const html = withWindowChrome({ mode: "macos-overlay", title: "Genome Puzzle Master (2.0.28)" }, () => renderAppShell({ locale: "en" }));
  assert.match(html, /<div class="desktop-shell" data-window-chrome-mode="macos-overlay">/);
  assert.match(html, /<nav class="panel app-nav" data-window-chrome-mode="macos-overlay" data-tauri-drag-region>/);
  assert.doesNotMatch(html, /data-window-action=/);
  assert.doesNotMatch(html, /data-window-resize=/);
  assert.doesNotMatch(html, /app-window-controls/);
});

test("custom mode binds Tauri actions, resize handles, drag exclusions, maximized icon sync, and cleanup", async () => {
  const shell = createMockNode({ "data-window-chrome-mode": "custom", "data-window-maximized": "false" });
  const nav = createMockNode({ "data-window-chrome-mode": "custom" });
  const controlsGroup = createMockNode();
  const minBtn = createMockNode({ "data-window-action": "minimize" });
  const maxBtn = createMockNode({ "data-window-action": "toggle-maximize" });
  const closeBtn = createMockNode({ "data-window-action": "close" });
  const resizeHandles = WINDOW_RESIZE_DIRECTIONS.map(({ direction }) =>
    createMockNode({ "data-window-resize": direction }),
  );
  const root = {
    querySelector(selector) {
      if (selector === ".desktop-shell") return shell;
      if (selector === ".app-nav") return nav;
      if (selector === "[data-window-chrome-controls]") return controlsGroup;
      if (selector === '[data-window-action="minimize"]') return minBtn;
      if (selector === '[data-window-action="toggle-maximize"]') return maxBtn;
      if (selector === '[data-window-action="close"]') return closeBtn;
      return null;
    },
    querySelectorAll(selector) {
      if (selector === "[data-window-resize]") return resizeHandles;
      return [];
    },
  };

  const calls = [];
  let maximized = false;
  let resizeCallback = null;
  let unlistened = 0;
  const nativeWindow = {
    startDragging: () => { calls.push(["startDragging"]); return Promise.resolve(); },
    minimize: () => { calls.push(["minimize"]); return Promise.resolve(); },
    toggleMaximize: () => {
      calls.push(["toggleMaximize"]);
      maximized = !maximized;
      return Promise.resolve();
    },
    isMaximized: () => Promise.resolve(maximized),
    close: () => { calls.push(["close"]); return Promise.resolve(); },
    startResizeDragging: (direction) => { calls.push(["startResizeDragging", direction]); return Promise.resolve(); },
    onResized: (callback) => {
      resizeCallback = callback;
      return Promise.resolve(() => { unlistened += 1; });
    },
  };
  const win = {
    __GPM_WINDOW_CHROME__: { mode: "custom", title: "Genome Puzzle Master (2.0.28)" },
    __TAURI__: { window: { getCurrentWindow: () => nativeWindow } },
  };

  let locale = "en";
  const dispose = bindAppWindowChrome(root, { getLocale: () => locale, win });
  await flushMicrotasks();

  // Initial unmaximized state
  assert.equal(shell.dataset.windowMaximized, "false");
  assert.equal(maxBtn.getAttribute("aria-label"), "Maximize");
  assert.match(maxBtn.innerHTML, /data-window-control-icon="maximize"/);

  // Window control button actions
  minBtn.emit("click");
  closeBtn.emit("click");
  maxBtn.emit("click");
  await flushMicrotasks();
  assert.deepEqual(calls.slice(0, 3), [["minimize"], ["close"], ["toggleMaximize"]]);
  assert.equal(shell.dataset.windowMaximized, "true");
  assert.equal(maxBtn.dataset.windowMaximized, "true");
  assert.equal(maxBtn.getAttribute("aria-label"), "Restore");
  assert.equal(maxBtn.getAttribute("data-app-tooltip"), "Restore");
  assert.match(maxBtn.innerHTML, /data-window-control-icon="restore"/);

  // Locale change preserves live maximized state while translating labels
  locale = "zh";
  syncAppWindowChromeLocale(root, { getLocale: () => locale });
  assert.equal(minBtn.getAttribute("aria-label"), "最小化");
  assert.equal(maxBtn.getAttribute("aria-label"), "还原窗口");
  assert.equal(closeBtn.getAttribute("aria-label"), "关闭窗口");
  assert.match(maxBtn.innerHTML, /data-window-control-icon="restore"/);

  // External OS resize restores unmaximized state via onResized
  maximized = false;
  resizeCallback();
  await flushMicrotasks();
  assert.equal(shell.dataset.windowMaximized, "false");
  assert.equal(maxBtn.getAttribute("aria-label"), "最大化");
  assert.match(maxBtn.innerHTML, /data-window-control-icon="maximize"/);

  // Empty .app-nav space drags on pointerdown, stops mousedown propagation, and toggles maximize on dblclick
  const emptyTarget = { closest: () => null };
  let stopped = 0;
  nav.emit("pointerdown", { button: 0, detail: 1, target: emptyTarget });
  nav.emit("mousedown", { button: 0, target: emptyTarget, stopPropagation() { stopped += 1; } });
  nav.emit("pointerdown", { button: 0, detail: 2, target: emptyTarget }); // detail >= 2 must not trigger drag
  nav.emit("dblclick", { button: 0, target: emptyTarget });
  await flushMicrotasks();
  assert.equal(stopped, 1);
  assert.equal(calls.filter(([name]) => name === "startDragging").length, 1);
  assert.equal(calls.filter(([name]) => name === "toggleMaximize").length, 2);
  assert.equal(shell.dataset.windowMaximized, "true");

  // Interactive children inside .app-nav never trigger window drag or dblclick toggleMaximize
  const interactiveTarget = {
    closest(selector) {
      assert.equal(selector, WINDOW_DRAG_IGNORE_SELECTOR);
      return {};
    },
  };
  assert.equal(isInteractiveWindowDragTarget(interactiveTarget), true);
  assert.equal(isInteractiveWindowDragTarget({ nodeType: 3, parentElement: interactiveTarget }), true);
  assert.equal(isInteractiveWindowDragTarget(emptyTarget), false);
  const callsBeforeInteractive = calls.length;
  nav.emit("pointerdown", { button: 0, detail: 1, target: interactiveTarget });
  nav.emit("mousedown", { button: 0, target: interactiveTarget, stopPropagation() { stopped += 1; } });
  nav.emit("dblclick", { button: 0, target: interactiveTarget });
  await flushMicrotasks();
  assert.equal(calls.length, callsBeforeInteractive);
  assert.equal(stopped, 1);

  // All 8 perimeter resize handles invoke startResizeDragging with exact direction
  for (const handle of resizeHandles) {
    let prevented = 0;
    handle.emit("pointerdown", { button: 0, preventDefault() { prevented += 1; } });
    assert.equal(prevented, 1);
  }
  const resizeCalls = calls.filter(([name]) => name === "startResizeDragging").map(([, dir]) => dir);
  assert.deepEqual(resizeCalls, WINDOW_RESIZE_DIRECTIONS.map((item) => item.direction));

  // Right-click does not trigger resize or drag
  const beforeRightClick = calls.length;
  resizeHandles[0].emit("pointerdown", { button: 2 });
  nav.emit("pointerdown", { button: 2, target: emptyTarget });
  assert.equal(calls.length, beforeRightClick);

  // Dispose removes listeners and calls onResized unlisten
  dispose();
  assert.equal(unlistened, 1);
  assert.equal(nav.listeners.get("pointerdown")?.size ?? 0, 0);
  assert.equal(minBtn.listeners.get("click")?.size ?? 0, 0);
});

test("macos-overlay binds drag and dblclick on .app-nav without requiring custom window buttons", async () => {
  const nav = createMockNode({ "data-window-chrome-mode": "macos-overlay" });
  const root = {
    querySelector: (selector) => (selector === ".app-nav" ? nav : null),
    querySelectorAll: () => [],
  };
  const calls = [];
  const win = {
    __GPM_WINDOW_CHROME__: { mode: "macos-overlay" },
    __TAURI__: {
      window: {
        getCurrentWindow: () => ({
          startDragging: () => { calls.push("startDragging"); return Promise.resolve(); },
          toggleMaximize: () => { calls.push("toggleMaximize"); return Promise.resolve(); },
        }),
      },
    },
  };

  const dispose = bindAppWindowChrome(root, { getLocale: () => "en", win });
  const emptyTarget = { closest: () => null };
  nav.emit("pointerdown", { button: 0, detail: 1, target: emptyTarget });
  nav.emit("dblclick", { button: 0, target: emptyTarget });
  await flushMicrotasks();
  assert.deepEqual(calls, ["startDragging", "toggleMaximize"]);
  dispose();
});

test("internal scroll container, custom scrollbars, and frameless chrome CSS contracts hold", () => {
  const baseCss = readFileSync(new URL("../../../styles/base.css", import.meta.url), "utf8");
  const layoutCss = readFileSync(new URL("../../../styles/layout.css", import.meta.url), "utf8");
  const importerCss = readFileSync(new URL("../../../styles/importer.css", import.meta.url), "utf8");
  const projectExportCss = readFileSync(new URL("../../../styles/project-export.css", import.meta.url), "utf8");
  const themeCss = readFileSync(new URL("../../../styles/theme.css", import.meta.url), "utf8");
  const shellCss = readFileSync(new URL("../../../styles/shell.css", import.meta.url), "utf8");

  assert.match(baseCss, /html,\s*body\s*\{[^}]*height:\s*100%;[^}]*overflow:\s*hidden;/);
  assert.match(layoutCss, /\.desktop-shell\s*\{[^}]*height:\s*100dvh;[^}]*overflow:\s*hidden;/);
  assert.match(
    layoutCss,
    /\.desktop-shell\[data-window-chrome-mode="custom"\]\s*\{[^}]*border:\s*1px solid var\(--border-subtle/,
  );
  assert.match(
    layoutCss,
    /\.desktop-shell\[data-window-chrome-mode="custom"\]\[data-window-maximized="true"\]\s*\{[^}]*border-width:\s*0;/,
  );
  assert.match(
    layoutCss,
    /\.main-stage\s*\{[^}]*display:\s*flex;[^}]*flex-direction:\s*column;[^}]*min-height:\s*0;[^}]*overflow-y:\s*auto;[^}]*overflow-x:\s*hidden;[^}]*scrollbar-gutter:\s*stable;/,
  );
  assert.match(layoutCss, /\.stage-panel\s*\{[^}]*flex:\s*1 0 auto;/);
  assert.match(
    layoutCss,
    /\.desktop-shell\[data-window-chrome-mode="custom"\] > \.main-stage,\s*\.desktop-shell\[data-window-chrome-mode="macos-overlay"\] > \.main-stage\s*\{[^}]*padding:\s*0;/,
  );
  assert.match(
    layoutCss,
    /\.desktop-shell\[data-window-chrome-mode="custom"\] > \.main-stage > \.stage-panel,\s*\.desktop-shell\[data-window-chrome-mode="macos-overlay"\] > \.main-stage > \.stage-panel\s*\{[^}]*border:\s*0;[^}]*box-shadow:\s*none;/,
  );
  assert.match(importerCss, /\.project-browser\s*\{[^}]*flex:\s*1 0 auto;/);
  assert.doesNotMatch(projectExportCss, /:root:has\(\.project-integrated-overview\)\s*\{[^}]*scrollbar-gutter:/);
  assert.match(themeCss, /\.main-stage,\s*\.settings-content\s*\{[^}]*scrollbar-width:\s*thin;[^}]*scrollbar-color:/);
  assert.match(themeCss, /\.main-stage::-webkit-scrollbar,\s*\.settings-content::-webkit-scrollbar\s*\{/);
  assert.match(themeCss, /\.main-stage::-webkit-scrollbar-thumb,\s*\.settings-content::-webkit-scrollbar-thumb\s*\{/);
  assert.match(baseCss, /--app-logo-primary:\s*#003366;/);
  assert.match(themeCss, /--app-logo-primary:\s*#7eb6f2;/);
  assert.match(shellCss, /\.app-brand-logo\s*\{[^}]*width:\s*28px;[^}]*height:\s*28px;/);
  assert.match(shellCss, /\.app-nav\[data-window-chrome-mode="macos-overlay"\]\s*\{[^}]*padding-left:\s*78px;/);
  assert.match(shellCss, /\.app-window-control\.is-close:hover:not\(:disabled\)\s*\{[^}]*background:\s*#e81123;[^}]*color:\s*#ffffff;/);
  assert.match(
    shellCss,
    /\.desktop-shell\[data-window-maximized="true"\] \.app-window-resize-handles,\s*\.desktop-shell\[data-window-maximized="true"\] \.app-window-resize-handle\s*\{[^}]*display:\s*none;/,
  );
});

test("assembly session DOM cache captures and restores .main-stage scroll position", () => {
  clearAssemblySessionCache();
  const state = {
    locale: "zh",
    session: { workspacePath: "D:/ws", projectId: 11, projectName: "demo" },
    assembly: {
      loading: false,
      selectedChrName: "Chr01",
      chrCtgs: [{ assemblyCtgId: 1 }],
    },
  };
  const plot = { scrollLeft: 140, scrollTop: 12 };
  const mainStage = { scrollLeft: 0, scrollTop: 480 };
  const page = { scrollLeft: 0, scrollTop: 0 };
  const node = { id: "assembly-root" };
  const host = {
    childNodes: [node],
    dataset: {},
    ownerDocument: { scrollingElement: page },
    closest: (selector) => (selector === ".main-stage" ? mainStage : null),
    querySelectorAll: () => [plot],
    replaceChildren(...nextNodes) {
      this.childNodes = nextNodes;
    },
  };

  assert.equal(rememberAssemblyDom(host, state), true);
  host.replaceChildren({ id: "home-page" });
  plot.scrollLeft = 0;
  plot.scrollTop = 0;
  mainStage.scrollTop = 0;

  assert.equal(restoreAssemblyDom(host, state), true);
  assert.equal(plot.scrollLeft, 140);
  assert.equal(plot.scrollTop, 12);
  assert.equal(mainStage.scrollTop, 480);
  clearAssemblySessionCache();
});
