import { readFileSync } from "node:fs";
import { resolveAppTheme, resolveNativeWindowTheme, syncNativeWindowTheme, initializeAppTheme, applyAppTheme, resetAppLayoutPreferences, subscribeAppTheme, getDenovoColorMode, runThemeRadialTransition, THEME_RADIAL_TRANSITION_DURATION_MS, PROJECT_SIDEBAR_WIDTH_KEY, PROJECT_SIDEBAR_COLLAPSED_KEY, SUBVIEW_TOOLS_PREFS_KEY } from "../app-settings.js";
import test from "node:test";
import assert from "node:assert/strict";
import { normalizeAppSettings, setAppSettings, getAppSettings, DEFAULT_APP_SETTINGS, getGraphFontSize, estimateGraphTextWidth, APP_SETTINGS_KEY } from "../app-settings.js";

test("invalid or older stored settings migrate to readable defaults", () => {
  assert.equal(DEFAULT_APP_SETTINGS.historyCapacity, 0);
  assert.deepEqual(normalizeAppSettings(null), DEFAULT_APP_SETTINGS);
  assert.deepEqual(normalizeAppSettings({
    fontSize: 999,
    graphFontSize: -1,
    historyCapacity: -1,
    restoreLastWorkspace: "yes",
    defaultWorkspaceRoot: 42,
    importParallelism: "99",
    localViewDefaultMode: "modal",
    localViewDefaultPinned: 0,
    deleteHotkeyEnabled: "no",
    autoCheckUpdates: null,
  }), DEFAULT_APP_SETTINGS);
  assert.equal(normalizeAppSettings({fontSize:14}).historyCapacity, 0);
  assert.equal(normalizeAppSettings({historyCapacity:0}).historyCapacity, 0);
  assert.equal(normalizeAppSettings({historyCapacity:50}).historyCapacity, 50);
  assert.equal(normalizeAppSettings({historyCapacity:123}).historyCapacity, 123);
  assert.deepEqual(normalizeAppSettings({
    restoreLastWorkspace: false,
    defaultWorkspaceRoot: "  D:/Workspaces  ",
    importParallelism: 4,
    localViewDefaultMode: "floating",
    localViewDefaultPinned: false,
    deleteHotkeyEnabled: false,
    autoCheckUpdates: false,
  }), {
    ...DEFAULT_APP_SETTINGS,
    restoreLastWorkspace: false,
    defaultWorkspaceRoot: "D:/Workspaces",
    importParallelism: "4",
    localViewDefaultMode: "floating",
    localViewDefaultPinned: false,
    deleteHotkeyEnabled: false,
    autoCheckUpdates: false,
  });
});

test("resetAppLayoutPreferences clears remembered sidebar width, collapsed rail, and Local View tools rect", () => {
  const removed = [];
  resetAppLayoutPreferences({ removeItem(key) { removed.push(key); } });
  assert.deepEqual(removed, [PROJECT_SIDEBAR_WIDTH_KEY, PROJECT_SIDEBAR_COLLAPSED_KEY, SUBVIEW_TOOLS_PREFS_KEY]);
});

test("graph text follows interface unless explicitly sized, with CJK width accounted for", () => {
  try {
    setAppSettings({fontSize:14}, {persist:false});
    const baseline = estimateGraphTextWidth("contig_012345");
    assert.equal(getGraphFontSize(), 12);
    setAppSettings({fontSize:18}, {persist:false});
    assert.ok(estimateGraphTextWidth("contig_012345") > baseline);
    setAppSettings({fontSize:18,graphFontSize:10}, {persist:false});
    assert.equal(getGraphFontSize(), 10);
    assert.ok(estimateGraphTextWidth("染色体") > estimateGraphTextWidth("chr"));
  } finally { setAppSettings(DEFAULT_APP_SETTINGS, {persist:false}); }
});

test("persistence failure leaves previously applied settings intact", () => {
  const original = Object.getOwnPropertyDescriptor(globalThis, "localStorage");
  let saved;
  try {
    Object.defineProperty(globalThis,"localStorage",{configurable:true,value:{setItem:(key,value)=>{saved={key,value};}}});
    setAppSettings({fontSize:16,historyCapacity:0});
    assert.equal(saved.key, APP_SETTINGS_KEY);
    assert.equal(JSON.parse(saved.value).historyCapacity, 0);
    Object.defineProperty(globalThis,"localStorage",{configurable:true,value:{setItem:()=>{throw Error("quota");}}});
    assert.throws(()=>setAppSettings(DEFAULT_APP_SETTINGS), /quota/);
    assert.equal(getAppSettings().fontSize,16);
  } finally {
    if(original)Object.defineProperty(globalThis,"localStorage",original);else delete globalThis.localStorage;
    setAppSettings(DEFAULT_APP_SETTINGS,{persist:false});
  }
});


test("theme defaults to system and manual light/dark takes precedence over OS", () => {
  assert.equal(normalizeAppSettings({}).theme, "system");
  assert.equal(normalizeAppSettings({theme:"obsolete"}).theme, "system");
  for (const systemDark of [false, true]) {
    assert.equal(resolveAppTheme("system", systemDark), systemDark ? "dark" : "light");
    assert.equal(resolveAppTheme("dark", systemDark), "dark");
    assert.equal(resolveAppTheme("light", systemDark), "light");
  }
});

test("system theme changes live while manual selection stays fixed, and listener is disposable", () => {
  const root = {dataset:{}};
  const listeners = new Set();
  const media = {matches:true, addEventListener:(name, listener)=>listeners.add(listener),
    removeEventListener:(name, listener)=>listeners.delete(listener)};
  try {
    setAppSettings({theme:"system"}, {persist:false});
    const dispose = initializeAppTheme({root, matchMedia:()=>media});
    assert.equal(root.dataset.theme, "dark");
    media.matches = false;
    listeners.forEach(listener=>listener());
    assert.equal(root.dataset.theme, "light");
    setAppSettings({theme:"dark"}, {persist:false});
    listeners.forEach(listener=>listener());
    assert.equal(root.dataset.theme, "dark");
    setAppSettings({theme:"light"}, {persist:false});
    media.matches = true;
    listeners.forEach(listener=>listener());
    assert.equal(root.dataset.theme, "light");
    setAppSettings({theme:"system"}, {persist:false});
    assert.equal(applyAppTheme(root, true), "dark");
    dispose();
    assert.equal(listeners.size, 0);
  } finally { setAppSettings(DEFAULT_APP_SETTINGS,{persist:false}); }
});

test("native window frame theme follows explicit light/dark preference and clears to OS on system", () => {
  assert.equal(resolveNativeWindowTheme("light"), "light");
  assert.equal(resolveNativeWindowTheme("dark"), "dark");
  assert.equal(resolveNativeWindowTheme("system"), null);

  const originalWindow = globalThis.window;
  const calls = [];
  try {
    globalThis.window = {
      __TAURI__: {
        window: {
          getCurrentWindow: () => ({
            setTheme: (theme) => { calls.push(theme); return Promise.resolve(); },
          }),
        },
      },
    };
    syncNativeWindowTheme("light", { force: true });
    syncNativeWindowTheme("light");
    setAppSettings({ ...DEFAULT_APP_SETTINGS, theme: "dark" }, { persist: false });
    setAppSettings({ ...DEFAULT_APP_SETTINGS, theme: "system" }, { persist: false });
    assert.deepEqual(calls, ["light", "dark", null]);
  } finally {
    if (originalWindow === undefined) delete globalThis.window;
    else globalThis.window = originalWindow;
    setAppSettings(DEFAULT_APP_SETTINGS, { persist: false });
  }

  for (const file of ["default.json", "local-view.json"]) {
    const cap = JSON.parse(readFileSync(new URL(`../../../../src-tauri/capabilities/${file}`, import.meta.url), "utf8"));
    assert.ok(cap.permissions.includes("core:window:allow-set-theme"), `${file} should allow set-theme`);
  }
});

test("denovoColorMode defaults to role, persists cleanly, updates root dataset, and triggers forceNotify on change", () => {
  const originalDocument = globalThis.document;
  const originalStorage = Object.getOwnPropertyDescriptor(globalThis, "localStorage");
  const stored = new Map();
  const root = {
    dataset: {},
    style: { setProperty() {}, removeProperty() {} },
  };
  let notifications = 0;
  const unsubscribe = subscribeAppTheme(() => { notifications += 1; });
  try {
    globalThis.document = { documentElement: root };
    Object.defineProperty(globalThis, "localStorage", {
      configurable: true,
      value: {
        getItem: (key) => stored.get(key) ?? null,
        setItem: (key, value) => stored.set(key, value),
      },
    });
    assert.equal(DEFAULT_APP_SETTINGS.denovoColorMode, "role");
    assert.equal(normalizeAppSettings({ denovoColorMode: "bogus" }).denovoColorMode, "role");
    assert.equal(normalizeAppSettings({ denovoColorMode: "perDataset" }).denovoColorMode, "perDataset");

    setAppSettings(DEFAULT_APP_SETTINGS);
    const before = notifications;
    setAppSettings({ ...getAppSettings(), denovoColorMode: "perDataset" });
    assert.equal(getDenovoColorMode(), "perDataset");
    assert.equal(root.dataset.denovoColorMode, "perDataset");
    assert.equal(JSON.parse(stored.get(APP_SETTINGS_KEY)).denovoColorMode, "perDataset");
    assert.equal(notifications, before + 1, "changing denovoColorMode notifies theme subscribers to repaint views");

    setAppSettings(DEFAULT_APP_SETTINGS);
    assert.equal(getDenovoColorMode(), "role");
    assert.equal(root.dataset.denovoColorMode, "role");
    assert.equal(notifications, before + 2, "resetting to default notifies subscribers again");
  } finally {
    unsubscribe();
    if (originalStorage) Object.defineProperty(globalThis, "localStorage", originalStorage);
    else delete globalThis.localStorage;
    if (originalDocument === undefined) delete globalThis.document;
    else globalThis.document = originalDocument;
    setAppSettings(DEFAULT_APP_SETTINGS, { persist: false });
  }
});

test("theme switching runs a center-out circular View Transition and respects prefers-reduced-motion", async () => {
  const originalDocument = globalThis.document;
  const originalWindow = globalThis.window;
  const originalMatchMedia = globalThis.matchMedia;
  const animations = [];
  let finishTransition;
  let startCalls = 0;
  const root = {
    dataset: {},
    style: { setProperty() {}, removeProperty() {} },
    animate(keyframes, options) {
      animations.push({ keyframes, options });
      return {};
    },
  };
  const doc = {
    documentElement: root,
    startViewTransition(callback) {
      startCalls += 1;
      callback();
      return {
        ready: Promise.resolve(),
        finished: new Promise((resolve) => { finishTransition = resolve; }),
        skipTransition() {},
      };
    },
  };
  try {
    globalThis.document = doc;
    globalThis.window = { innerWidth: 1200, innerHeight: 800 };
    globalThis.matchMedia = () => ({ matches: false });

    // Initialize in light theme (no animation on initial sync), then switch to dark.
    setAppSettings({ ...DEFAULT_APP_SETTINGS, theme: "light" }, { persist: false, animateTheme: false });
    startCalls = 0;
    animations.length = 0;

    setAppSettings({ ...getAppSettings(), theme: "dark" }, { persist: false });
    assert.equal(startCalls, 1, "switching light -> dark invokes View Transition");
    assert.equal(root.dataset.theme, "dark");
    assert.equal(root.dataset.themeTransition, "radial");

    await Promise.resolve();
    await Promise.resolve();
    assert.equal(animations.length, 1);
    const radius = Math.hypot(600, 400);
    assert.deepEqual(animations[0].keyframes.clipPath, [
      "circle(0px at 600px 400px)",
      `circle(${radius}px at 600px 400px)`,
    ]);
    assert.equal(animations[0].options.pseudoElement, "::view-transition-new(root)");
    assert.equal(animations[0].options.duration, THEME_RADIAL_TRANSITION_DURATION_MS);

    finishTransition();
    await Promise.resolve();
    await Promise.resolve();
    assert.equal(root.dataset.themeTransition, undefined, "radial transition marker clears on finish");

    // Non-theme preference changes must not trigger the radial theme reveal.
    setAppSettings({ ...getAppSettings(), fontSize: 16 }, { persist: false });
    assert.equal(startCalls, 1);

    // prefers-reduced-motion: reduce bypasses animation and applies synchronously.
    let applied = 0;
    const ran = runThemeRadialTransition(() => { applied += 1; }, {
      doc,
      win: { innerWidth: 1200, innerHeight: 800 },
      matchMedia: (query) => ({ matches: query.includes("prefers-reduced-motion") }),
    });
    assert.equal(ran, false);
    assert.equal(applied, 1);
    assert.equal(startCalls, 1);

    const themeCss = readFileSync(new URL("../../styles/theme.css", import.meta.url), "utf8");
    assert.match(themeCss, /:root\[data-theme-transition="radial"\]::view-transition-new\(root\)/);
  } finally {
    if (originalDocument === undefined) delete globalThis.document;
    else globalThis.document = originalDocument;
    if (originalWindow === undefined) delete globalThis.window;
    else globalThis.window = originalWindow;
    if (originalMatchMedia === undefined) delete globalThis.matchMedia;
    else globalThis.matchMedia = originalMatchMedia;
    setAppSettings(DEFAULT_APP_SETTINGS, { persist: false, animateTheme: false });
  }
});

test("animations default on and disabling animations suppresses radial theme reveal and marks root data-animations=off", () => {
  const root = { dataset: {} };
  try {
    assert.equal(DEFAULT_APP_SETTINGS.animations, true);
    assert.equal(normalizeAppSettings({ animations: "no" }).animations, true);
    assert.equal(normalizeAppSettings({ animations: false }).animations, false);

    setAppSettings({ ...DEFAULT_APP_SETTINGS, animations: false }, { persist: false, animateTheme: false });
    applyAppTheme(root, false);
    assert.equal(root.dataset.animations, "off");

    let startCalls = 0;
    let applied = 0;
    const ran = runThemeRadialTransition(() => { applied += 1; }, {
      doc: {
        documentElement: { dataset: {}, animate() {} },
        startViewTransition(cb) { startCalls += 1; cb(); return { ready: Promise.resolve(), finished: Promise.resolve() }; },
      },
      win: { innerWidth: 1200, innerHeight: 800 },
      matchMedia: () => ({ matches: false }),
    });
    assert.equal(ran, false);
    assert.equal(applied, 1);
    assert.equal(startCalls, 0);

    setAppSettings({ ...DEFAULT_APP_SETTINGS, animations: true }, { persist: false, animateTheme: false });
    applyAppTheme(root, false);
    assert.equal(root.dataset.animations, "on");
  } finally {
    setAppSettings(DEFAULT_APP_SETTINGS, { persist: false, animateTheme: false });
  }
});
