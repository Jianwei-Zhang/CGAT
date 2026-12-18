import test from "node:test";
import assert from "node:assert/strict";
import { createStore } from "../../../../state/store.js";
import { bindSubviewWorkspace } from "../subview-workspace-runtime.js";
import { installSubviewWorkspace, startSubviewWindowDraft, changeSubviewWindow } from "../subview-workspace-state.js";
import { getAssemblyI18n } from "../i18n.js";

function fixture(overrides = {}) {
  const emitter = () => ({ events: new Map(), addEventListener(type, fn) { this.events.set(type, fn); },
    removeEventListener(type) { this.events.delete(type); } });
  const store = createStore({ activeRoute: "assembly", locale: "en", assembly: { selectedChrName: "Chr01",
    subview: { summary: { mode: "2-contig", top: { role: "primary", contigId: 1 }, bottom: { role: "primary", contigId: 2 } } } } });
  installSubviewWorkspace(store); const id = store.getState().assembly.subviewWorkspace.activeId;
  changeSubviewWindow(store, id, "open-floating");
  changeSubviewWindow(store, id, "position", { x: 100, y: 100, width: 700, height: 400 });
  const win = { ...emitter(), innerWidth: 1400, innerHeight: 900 };
  const doc = { ...emitter(), defaultView: win, createElement() { throw new Error("unexpected render"); } };
  const values = new Map(), classes = new Set(["is-floating"]);
  const node = { ...emitter(), ownerDocument: doc, dataset: { localViewWindow: id }, hidden: false,
    classList: { contains: key => classes.has(key), toggle(key, on) { on ? classes.add(key) : classes.delete(key); } },
    style: { setProperty: (key, value) => values.set(key, value), removeProperty: key => values.delete(key) },
    querySelector: () => null, setAttribute() {}, setPointerCapture() {}, releasePointerCapture() {},
    getBoundingClientRect: () => ({ left: 100, top: 100, width: 700, height: 400 }) };
  const section = { querySelector: () => null, querySelectorAll: selector => selector === "[data-local-view-window]" ? [node] : [], contains: () => true };
  const root = { ...emitter(), ownerDocument: doc, isConnected: true, matches: () => true,
    querySelector: selector => selector === "[data-subview-workspace]" ? section : null };
  let refreshes = 0;
  const runtime = bindSubviewWorkspace(root, store, { getLabels: state => getAssemblyI18n(state).subview,
    bindWindow() {}, syncTools() {}, render() { throw new Error("unexpected render"); }, refresh() { refreshes++; }, ...overrides });
  const target = edge => ({ closest(selector) {
    if (selector === "[data-local-view-window]") return node;
    if (selector === "[data-local-view-resize]" && edge) return { dataset: { localViewResize: edge } };
    return selector === "[data-local-view-drag]" ? {} : null;
  } });
  const event = (extra = {}) => ({ pointerId: 1, button: 0, clientX: 300, clientY: 200, preventDefault() {}, stopPropagation() {}, ...extra });
  const down = (edge = null) => root.events.get("pointerdown")(event({ target: target(edge) }));
  const move = () => doc.events.get("pointermove")(event({ clientX: 350, clientY: 225 }));
  return { store, id, node, section, root, doc, win, values, runtime, down, move, event, refreshes: () => refreshes,
    item: () => store.getState().assembly.subviewWorkspace.windows.find(item => item.id === id) };
}

test("Tools restoring focus to the previous docked window cannot steal a new blank view", async () => {
  const f = fixture({
    closeTools() { f.root.events.get("focusin")({ target: { closest: () => f.node } }); },
    render: () => "<section></section>",
  });
  try {
    f.doc.createElement = () => ({ content: { firstElementChild: { querySelectorAll: () => [] } } });
    f.section.replaceWith = () => {};
    changeSubviewWindow(f.store, f.id, "open-docked");
    const button = { dataset: { localViewAction: "new-blank" } };
    f.root.events.get("click")(f.event({ target: { closest: () => button } }));
    await Promise.resolve();
    const { windows, activeId } = f.store.getState().assembly.subviewWorkspace;
    assert.equal(activeId, windows[1].id);
    assert.deepEqual(windows.map(w => [w.floating, w.opened]), [[false, false], [false, true]]);
  } finally { f.runtime.destroy(); }
});

test("resize changes DOM geometry during preview and commits/refreshes its owner once", () => {
  const f = fixture(), before = f.store.getState().assembly.subview;
  f.down("se"); f.move();
  assert.equal(f.item().width, 700); assert.equal(f.values.get("--local-width"), "750px"); assert.equal(f.refreshes(), 0);
  f.doc.events.get("pointerup")(f.event());
  assert.equal(f.item().width, 750); assert.equal(f.item().height, 425); assert.equal(f.refreshes(), 1);
  assert.equal(f.store.getState().assembly.subview, before);
  f.runtime.destroy();
});

test("moving header whitespace commits position without graph rebuilding", () => {
  const f = fixture(); f.down(); f.move(); f.doc.events.get("pointerup")(f.event());
  assert.equal(f.item().x, 150); assert.equal(f.item().y, 125); assert.equal(f.item().width, 700);
  assert.equal(f.refreshes(), 0); f.runtime.destroy();
});

for (const cancel of ["pointercancel", "Escape", "blur", "lostpointercapture"]) test(`resize ${cancel} restores the original geometry`, () => {
  const f = fixture(); f.down("se"); f.move();
  if (cancel === "Escape") f.doc.events.get("keydown")(f.event({ key: "Escape" }));
  else if (cancel === "blur") f.win.events.get("blur")({});
  else if (cancel === "lostpointercapture") f.root.events.get(cancel)(f.event());
  else f.doc.events.get(cancel)(f.event());
  assert.equal(f.item().width, 700); assert.equal(f.values.get("--local-width"), "700px");
  assert.equal(f.refreshes(), 0); f.runtime.destroy();
});

test("closing an owner while resizing discards the preview instead of reviving it", () => {
  const f = fixture(); f.down("se"); f.move(); changeSubviewWindow(f.store, f.id, "close");
  f.doc.events.get("pointerup")(f.event());
  assert.equal(f.store.getState().assembly.subviewWorkspace.windows.length, 0);
  assert.equal(f.refreshes(), 0); f.runtime.destroy();
});

test("destroy detaches gesture listeners and suppresses already queued shared-data rendering", async () => {
  const f = fixture();
  for (let i = 0; i < 2; i++) f.store.setState({ assembly: { ...f.store.getState().assembly, chrCtgs: [] } });
  f.down("se"); f.move(); f.runtime.destroy(); await Promise.resolve();
  assert.equal(f.item().width, 700);
  assert.equal(f.doc.events.size, 0); assert.equal(f.win.events.size, 0); assert.equal(f.root.events.size, 0);
});


test("restoring a resized window into a smaller viewport clamps geometry and refreshes its own graph", () => {
  const f = fixture(); changeSubviewWindow(f.store, f.id, "minimize");
  f.win.innerWidth = 600; f.win.innerHeight = 350;
  const button = { dataset: { localViewId: f.id, localViewAction: "activate" } };
  f.root.events.get("click")(f.event({ target: { closest: () => button } }));
  assert.equal(f.item().minimized, false); assert.equal(f.item().width, 600); assert.equal(f.item().height, 350);
  assert.equal(f.item().x, 0); assert.equal(f.item().y, 0); assert.equal(f.refreshes(), 1);
  f.runtime.destroy();
});


for (const finish of ["commit", "Escape", "click"]) test(`task pointer reorder ${finish} keeps native file-drop support and click behavior`, () => {
  const f = fixture();
  f.store.setState({ assembly: { ...startSubviewWindowDraft(f.store.getState().assembly),
    subview: { summary: { mode: "2-contig", top: { role: "primary", contigId: 3 }, bottom: { role: "primary", contigId: 4 } } } } });
  const second = f.store.getState().assembly.subviewWorkspace.activeId;
  let rewrites = 0, captures = 0;
  const bar = { scrollLeft: 0, getBoundingClientRect: () => ({ left: 0, right: 400 }), set outerHTML(_html) { rewrites++; } };
  f.section.querySelector = selector => selector === ".subview-taskbar" ? bar : null;
  const target = { dataset: { subviewTask: second }, classList: { add() {}, remove() {} }, closest: () => target };
  const task = { dataset: { subviewTask: f.id } };
  const button = { dataset: { localViewId: f.id, localViewAction: "activate" }, setPointerCapture() { captures++; }, releasePointerCapture() { captures--; },
    closest: selector => selector === "[data-subview-task]" ? task : selector === "[data-local-view-action=activate]" ? button : null };
  f.doc.elementFromPoint = () => target;
  f.root.events.get("pointerdown")(f.event({ target: button, clientX: 40, clientY: 10 }));
  if (finish !== "click") f.doc.events.get("pointermove")(f.event({ clientX: 180, clientY: 10 }));
  const before = rewrites;
  if (finish === "Escape") f.doc.events.get("keydown")(f.event({ key: "Escape" }));
  else f.doc.events.get("pointerup")(f.event({ clientX: 180, clientY: 10 }));
  assert.equal(captures, 0);
  assert.deepEqual(f.store.getState().assembly.subviewWorkspace.windows.map(item => item.id), finish === "commit" ? [second, f.id] : [f.id, second]);
  if (finish === "click") assert.equal(rewrites, before, "do not replace a clicked button before its click event");
  f.runtime.destroy();
});


test("route restoration refreshes only stale local DOM and leaves unchanged windows untouched", () => {
  const f = fixture();
  f.runtime.resume(); assert.equal(f.refreshes(), 0);
  f.store.setState({ activeRoute: "importer" });
  const a = f.store.getState().assembly;
  f.store.setState({ assembly: { ...a, subview: { ...a.subview, pairwiseEvidence: { status: "loaded", hits: [] } } } });
  f.runtime.resume(); assert.equal(f.refreshes(), 0);
  f.store.setState({ activeRoute: "assembly" });
  f.runtime.resume(); assert.equal(f.refreshes(), 1);
  f.runtime.markRendered(f.id); f.runtime.resume(); assert.equal(f.refreshes(), 1);
  f.runtime.destroy();
});
