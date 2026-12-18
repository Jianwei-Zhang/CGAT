import test from "node:test";
import assert from "node:assert/strict";
import { createStore } from "../../../../state/store.js";
import { createNativeSubviewWindows } from "../subview-native-windows.js";
import { installSubviewWorkspace, openBlankSubviewWindow, changeSubviewWindow, startSubviewWindowDraft } from "../subview-workspace-state.js";
import { getAssemblyI18n } from "../i18n.js";
function fixture({ failOpen = false, floating = true } = {}) {
  const store = createStore({ activeRoute: "assembly", locale: "en", session: { projectId: 1, workspacePath: "fixture" }, assembly: {
    selectedChrName: "chr1", subview: { summary: { mode: "2-contig", top: { role: "primary", contigId: 1 }, bottom: { role: "primary", contigId: 2 } } },
  } });
  installSubviewWorkspace(store);
  if (floating) changeSubviewWindow(store, store.getState().assembly.subviewWorkspace.activeId, "open-floating");
  let serial = 0, destroyedListener;
  const urls = [], calls = [], main = { unminimize: async () => { calls.push("restore-main"); }, setFocus: async () => { calls.push("focus-main"); } };
  const win = { __GPM_NATIVE_LOCAL_VIEWS__: true, location: { href: "http://tauri.localhost/", origin: "http://tauri.localhost" },
    crypto: { randomUUID: () => `12345678-1234-1234-1234-${String(++serial).padStart(12, "0")}` },
    open(url) { if (failOpen) throw new Error("native creation failed"); urls.push(new URL(url)); },
    MutationObserver: class { observe() {} disconnect() {} },
    __TAURI__: { window: { getCurrentWindow: () => main }, event: { listen: async (_event, fn) => { destroyedListener = fn; return () => {}; } },
      webviewWindow: { WebviewWindow: { getByLabel: async () => null } } },
  };
  const doc = { defaultView: win, documentElement: { dataset: {}, style: { getPropertyValue: () => "" } } };
  const root = { ownerDocument: doc, isConnected: true };
  const manager = createNativeSubviewWindows(root, store, { getLabels: state => getAssemblyI18n(state).subview, disposeWindow() {}, render: () => "", bindWindow() {}, syncTools() {}, refresh() {} });
  return { store, win, root, manager, urls, calls, notifyDestroyed: payload => destroyedListener({ payload }), id: store.getState().assembly.subviewWorkspace.activeId };
}

test("native mode keeps a new Local View docked until the user explicitly floats it", () => {
  const f = fixture({ floating: false });
  try {
    assert.equal(f.urls.length, 0);
    assert.equal(f.store.getState().assembly.subviewWorkspace.windows[0].floating, false);
    f.manager.sync(); assert.equal(f.urls.length, 0);
    changeSubviewWindow(f.store, f.id, "open-floating");
    assert.equal(f.urls.length, 1);
    assert.equal(f.urls[0].searchParams.get("view"), f.id);
  } finally { f.manager.destroy(); }
});

test("native mode opens each task once and does not copy project state", () => {
  const f = fixture();
  try {
    assert.equal(f.urls.length, 1); assert.equal(f.urls[0].pathname, "/local-view.html");
    assert.equal(f.urls[0].searchParams.get("view"), f.id);
    assert.equal(f.urls[0].searchParams.get("pinned"), "1");
    assert.equal(f.store.getState().assembly.subviewNativeWindows, true);
    f.manager.sync(); assert.equal(f.urls.length, 1);
    const assembly = f.store.getState().assembly;
    f.store.setState({ assembly: { ...startSubviewWindowDraft(assembly), subview: assembly.subview } });
    assert.equal(f.urls.length, 1, "creating a docked task must not open a native popup");
    changeSubviewWindow(f.store, f.store.getState().assembly.subviewWorkspace.activeId, "open-floating");
    assert.equal(f.urls.length, 2);
  } finally { f.manager.destroy(); }
});

test("invalid token, closed task and changed generation cannot connect a late peer", async () => {
  const f = fixture();
  try {
    await assert.rejects(f.win.__gpmLocalViews.connect(f.id, "wrong", {}), /expired/);
    const token = f.urls[0].searchParams.get("token");
    changeSubviewWindow(f.store, f.id, "close");
    await assert.rejects(f.win.__gpmLocalViews.connect(f.id, token, {}), /expired/);
    assert.equal(f.store.getState().assembly.subviewWorkspace.windows.length, 0);
  } finally { f.manager.destroy(); }
});

test("native creation failure preserves task content by returning it to the dock", () => {
  const f = fixture({ failOpen: true });
  try {
    const task = f.store.getState().assembly.subviewWorkspace.windows[0];
    assert.equal(task.floating, false); assert.equal(task.opened, true);
    assert.equal(task.snapshot.subview.summary.bottom.contigId, 2);
    assert.match(f.store.getState().assembly.subviewNativeError, /native creation failed/);
  } finally { f.manager.destroy(); }
});

test("docked activation targets main OS window and manager destruction prevents new popups", async () => {
  const f = fixture();
  changeSubviewWindow(f.store, f.id, "open-docked"); await f.manager.focus(f.id);
  assert.deepEqual(f.calls, ["restore-main", "focus-main"]);
  f.manager.destroy();
  changeSubviewWindow(f.store, f.id, "open-floating"); assert.equal(f.urls.length, 1);
  assert.equal(f.win.__gpmLocalViews, undefined);
});

test("browser fallback does not pretend in-page floats are native windows", () => {
  assert.equal(createNativeSubviewWindows({ ownerDocument: { defaultView: {} } }, {}, {}), null);
});


test("delayed native destroyed event cannot close a reopened task with the same stable ID", () => {
  const f = fixture();
  try {
    const token = f.urls[0].searchParams.get("token");
    changeSubviewWindow(f.store, f.id, "open-docked");
    changeSubviewWindow(f.store, f.id, "open-floating");
    const newToken = f.urls[1].searchParams.get("token");
    assert.notEqual(newToken, token);
    f.notifyDestroyed({ view: f.id, token });
    assert.equal(f.store.getState().assembly.subviewWorkspace.windows.length, 1);
    f.notifyDestroyed({ view: f.id, token: newToken });
    assert.equal(f.store.getState().assembly.subviewWorkspace.windows.length, 0);
  } finally { f.manager.destroy(); }
});


test("native drag coordinates resolve only a live owner document", async () => {
  const f = fixture();
  try {
    let point = { label: "main", x: 25, y: 80, pressed: true, escape: false };
    f.win.__TAURI__.core = { invoke: async name => { assert.equal(name, "probe_local_view_drag"); return point; } };
    assert.equal((await f.manager.dragPoint()).document, f.root.ownerDocument);
    point = { ...point, label: "local-view-expired--old-token" };
    assert.equal((await f.manager.dragPoint()).document, null);
    let resolve;
    f.win.__TAURI__.core.invoke = () => new Promise(done => { resolve = done; });
    const delayed = f.manager.dragPoint();
    f.store.setState({ assembly: { ...f.store.getState().assembly, selectedChrName: "chr2" } });
    resolve({ ...point, label: "main" });
    assert.equal(await delayed, null);
  } finally { f.manager.destroy(); }
});


test("reopening an unpinned native view preserves its native opening preference", () => {
  const f = fixture();
  try {
    changeSubviewWindow(f.store, f.id, "pin");
    changeSubviewWindow(f.store, f.id, "open-docked");
    changeSubviewWindow(f.store, f.id, "open-floating");
    assert.equal(f.urls.at(-1).searchParams.get("pinned"), "0");
    assert.equal(f.store.getState().assembly.subviewWorkspace.windows[0].pinned, false);
  } finally { f.manager.destroy(); }
});


test("a WebKit popup inheriting Main's identity is rejected before attaching native handlers", async () => {
  const f = fixture();
  let destroyed = 0;
  try {
    const token = f.urls[0].searchParams.get("token");
    const peer = { opener: f.win, location: f.win.location,
      __TAURI__: { window: { getCurrentWindow: () => ({ label: "main", destroy: () => destroyed++ }) } } };
    await assert.rejects(f.win.__gpmLocalViews.connect(f.id, token, peer), /identity mismatch/);
    f.win.__gpmLocalViews.fail(f.id, token, "Local View native window identity mismatch");
    await Promise.resolve();
    const task = f.store.getState().assembly.subviewWorkspace.windows[0];
    assert.equal(task.floating, false);
    assert.equal(task.snapshot.subview.summary.bottom.contigId, 2);
    assert.equal(destroyed, 0);
  } finally { f.manager.destroy(); }
});

async function connectPeer(f) {
  changeSubviewWindow(f.store, f.id, "native-geometry", { nativeBounds: { x: 40, y: 40, width: 600, height: 300 } });
  const calls = [], callbacks = {};
  const token = f.urls[0].searchParams.get("token");
  const handle = { label: `local-view-${f.id}--${token}`, isMinimized: async () => false,
    isFocused: async () => true, outerPosition: async () => ({ x: 40, y: 40 }), innerSize: async () => ({ width: 600, height: 300 }) };
  for (const name of ["hide", "unminimize", "show", "setFocus", "destroy", "setTitle", "setPosition", "setSize"])
    handle[name] = async () => { calls.push(name); };
  for (const name of ["onCloseRequested", "onFocusChanged", "onResized"])
    handle[name] = async callback => { callbacks[name] = callback; return () => {}; };
  const node = { querySelector: () => null, setAttribute() {} };
  const host = { querySelector: () => node, addEventListener() {}, removeEventListener() {} };
  const doc = { querySelector: () => host, documentElement: { dataset: {}, style: { setProperty() {} } } };
  const peer = { opener: f.win, location: f.win.location, document: doc, addEventListener() {}, removeEventListener() {}, setTimeout, clearTimeout,
    __TAURI__: { window: { getCurrentWindow: () => handle }, dpi: { PhysicalPosition: class {}, PhysicalSize: class {} } } };
  doc.defaultView = peer; node.ownerDocument = doc;
  await f.win.__gpmLocalViews.connect(f.id, token, peer);
  return { handle, calls, callbacks };
}
const settle = () => new Promise(resolve => setImmediate(resolve));

test("connected native popup hides into its task and one activation restores it without recreating content", async () => {
  const f = fixture();
  try {
    const peer = await connectPeer(f); peer.calls.length = 0;
    changeSubviewWindow(f.store, f.id, "minimize"); await settle();
    assert.deepEqual(peer.calls, ["hide"]);
    assert.equal(f.store.getState().assembly.subviewWorkspace.windows[0].minimized, true);
    await f.manager.focus(f.id);
    assert.deepEqual(peer.calls, ["hide", "unminimize", "show", "setFocus"]);
    assert.equal(f.urls.length, 1);
    assert.equal(f.store.getState().assembly.subviewWorkspace.windows[0].minimized, false);
    assert.equal(f.store.getState().assembly.subviewWorkspace.windows[0].snapshot.subview.summary.bottom.contigId, 2);
  } finally { f.manager.destroy(); }
});

test("a task minimized while bootstrapping is never shown before its restore action", async () => {
  const f = fixture();
  try {
    changeSubviewWindow(f.store, f.id, "minimize");
    const peer = await connectPeer(f);
    assert.ok(peer.calls.includes("hide"));
    assert.ok(!peer.calls.includes("show")); assert.ok(!peer.calls.includes("setFocus"));
    await f.manager.focus(f.id); assert.equal(peer.calls.at(-1), "setFocus");
  } finally { f.manager.destroy(); }
});

test("late native focus notifications cannot reactivate a hidden task", async () => {
  const f = fixture();
  try {
    const peer = await connectPeer(f);
    let resolve;
    peer.handle.isFocused = () => new Promise(done => { resolve = done; });
    peer.callbacks.onFocusChanged({ payload: true });
    changeSubviewWindow(f.store, f.id, "minimize"); resolve(true); await settle();
    peer.callbacks.onFocusChanged({ payload: true }); await settle();
    assert.equal(f.store.getState().assembly.subviewWorkspace.windows[0].minimized, true);
    assert.equal(peer.calls.at(-1), "hide");
  } finally { f.manager.destroy(); }
});

test("blank view stays docked until explicitly floated", () => {
  const f = fixture({ floating: false });
  try {
    const id = openBlankSubviewWindow(f.store);
    f.manager.sync();
    assert.equal(f.urls.length, 0);
    const [previous, blank] = f.store.getState().assembly.subviewWorkspace.windows;
    assert.equal(previous.opened, false);
    assert.equal(blank.id, id);
    assert.equal(blank.floating, false);
    assert.equal(blank.opened, true);
    changeSubviewWindow(f.store, id, "open-floating");
    assert.equal(f.urls.length, 1);
    assert.equal(f.urls[0].searchParams.get("view"), id);
  } finally { f.manager.destroy(); }
});
