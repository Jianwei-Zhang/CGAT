import test from "node:test";
import assert from "node:assert/strict";

import { bindFinalPathGraphDrag, getFinalPathGraphPreviewState } from "../final-path-graph-drag-runtime.js";
import { graphOffsetsByChr } from "../final-path-graph-offsets.js";
import { resetAssemblyPageSession } from "../page-session.js";
import { renderAssemblyFinalPathCard } from "../render-final-path.js";
import { getAssemblyI18n } from "../i18n.js";

function createWindowStub() {
  const listeners = new Map();
  return {
    listeners,
    addEventListener(type, handler) {
      listeners.set(type, handler);
    },
    removeEventListener(type, handler) {
      if (listeners.get(type) === handler) {
        listeners.delete(type);
      }
    },
  };
}

function createSegmentNode(segmentId, width) {
  const node = {
    dataset: {
      finalPathSegmentId: segmentId,
      finalPathSegmentType: segmentId.includes("gap") ? "gap" : "ctg",
      finalPathSlotLeft: "0",
      finalPathSlotRight: "0",
      finalPathSlotMid: "0",
    },
    width,
    attributes: new Map(),
    setAttribute(name, value) {
      this.attributes.set(name, String(value));
    },
    removeAttribute(name) {
      this.attributes.delete(name);
    },
    getAttribute(name) {
      return this.attributes.get(name) || null;
    },
    closest(selector) {
      if (selector === "[data-final-path-segment-id][data-final-path-slot-left]") {
        return this;
      }
      return null;
    },
  };
  return node;
}

function assignSlots(nodesById, orderedIds) {
  let cursor = 0;
  orderedIds.forEach((segmentId) => {
    const node = nodesById.get(segmentId);
    const left = cursor;
    const right = left + node.width;
    const mid = left + ((right - left) / 2);
    node.dataset.finalPathSlotLeft = String(left);
    node.dataset.finalPathSlotRight = String(right);
    node.dataset.finalPathSlotMid = String(mid);
    cursor = right + 10;
  });
}

function fixture(t, { dense = false, phased = false } = {}) {
  resetAssemblyPageSession();
  t.after(() => resetAssemblyPageSession());
  const win = createWindowStub(), events = new Map();
  const wrap = { scrollLeft: 0 };
  const nodes = new Map([["seg-1", createSegmentNode("seg-1", 100)], ["seg-2", createSegmentNode("seg-2", 100)]]);
  assignSlots(nodes, [...nodes.keys()]);
  const node = nodes.get("seg-1");
  node.ownerDocument = { defaultView: win };
  node.dataset.finalPathSegmentIndex = "0";
  if (phased) node.dataset.finalPathTargetChrName = "Chr01B";
  const ribbon = createSegmentNode("ribbon"), other = createSegmentNode("other");
  ribbon.dataset.fpRefSegmentId = "seg-1";
  other.dataset.fpRefSegmentId = "seg-2";
  ribbon.setAttribute("points", "30,60 90,60 75,132 15,132");
  other.setAttribute("points", "45,60 65,60 130,132 150,132");
  ribbon.dataset.fpRefSegmentIndices = "0 1 0";
  ribbon.setAttribute("d", "M30,60L90,60L75,132L15,132Z M45,60L65,60L130,132L150,132Z M5,60L10,60L2,132L7,132Z");
  const svg = createSegmentNode("svg");
  svg.setAttribute("width", 210);
  svg.setAttribute("height", 216);
  svg.setAttribute("viewBox", "0 0 210 216");
  svg.querySelectorAll = selector => {
    if (dense) return selector === "[data-fp-ref-segment-indices]" ? [ribbon] : [];
    return selector === "[data-fp-ref-segment-id]" ? [ribbon, other] : [];
  };
  node.ownerSVGElement = svg;
  const entry = chrName => ({ chrName, mode: "segments", segments: [...nodes.keys()].map((segmentId, i) => ({
    segmentId, type: "ctg", assemblyCtgId: i + 1, ctgName: `ptg${i}`, overallLen: 1000, start: 1, end: 1000,
  })) });
  const state = { locale: "en", session: { workspacePath: "/ws", projectId: 1 },
    assembly: { activeTab: "assembly", finalPathViewMode: "graph", selectedChrName: "Chr01",
      isChrPhased: phased, phasedChrTracks: ["A", "B"].map(haplotypeKey => ({ haplotypeKey, label: `Chr01${haplotypeKey}` })),
      finalPathByChr: { Chr01: entry("Chr01"), Chr01A: entry("Chr01A"), Chr01B: entry("Chr01B") } } };
  const render = () => renderAssemblyFinalPathCard(state, { escapeAttr: String, escapeHtml: String, getAssemblyI18n,
    getCurrentProject: () => null, getDatasetNameById: () => "", getMeasuredTrackViewportPx: () => 200 });
  const renders = [];
  const host = { addEventListener: (name, fn) => events.set(name, fn),
    querySelector: selector => selector === ".assembly-final-path-svg-wrap" ? wrap : null };
  bindFinalPathGraphDrag(host, { getState: () => state }, {
    moveFinalPathRow: () => assert.fail("graph cannot reorder"),
    removeFinalPathRow: () => assert.fail("horizontal positioning cannot delete"),
    rerender: () => renders.push(render()),
  });
  const down = (patch = {}) => events.get("pointerdown")({ button: 0, target: node, pointerId: 1,
    clientX: 20, clientY: 60, preventDefault() {}, ...patch });
  const move = (dx, dy, pointerId = 1) => win.listeners.get("pointermove")({ clientX: 20 + dx, clientY: 60 + dy, pointerId });
  const up = () => win.listeners.get("pointerup")({ pointerId: 1 });
  return { win, events, node, wrap, svg, ribbon, other, state, renders, render, down, move, up };
}

test("live horizontal graph offsets move the entire group and only its ribbon bottoms; release renders once without editing", async t => {
  const f = fixture(t);
  const before = structuredClone(f.state);
  f.down();
  f.move(100, 0, 2);
  assert.equal(f.node.getAttribute("transform"), null);
  f.move(15, 3);
  f.move(22, -25);
  f.wrap.scrollLeft = 10;
  f.move(160, 25);
  assert.equal(f.node.getAttribute("transform"), "translate(170 0)");
  assert.equal(f.ribbon.getAttribute("points"), "30,60 90,60 245.00,132 185.00,132");
  assert.equal(f.other.getAttribute("points"), "45,60 65,60 130,132 150,132");
  assert.equal(f.svg.getAttribute("width"), "270");
  assert.equal(f.svg.getAttribute("viewBox"), "0 0 270 216");
  assert.ok(getFinalPathGraphPreviewState());
  assert.equal(f.renders.length, 0);
  await f.up();
  assert.equal(f.renders.length, 1);
  assert.match(f.renders[0], /data-final-path-segment-id="seg-1"[^>]*data-final-path-slot-left="170.00"/);
  assert.match(f.render(), /data-final-path-segment-id="seg-2"[^>]*data-final-path-slot-left="100.00"/);
  assert.deepEqual(f.state, before);
  assert.equal(getFinalPathGraphPreviewState(), null);
  assert.equal(f.win.listeners.size, 0);
  f.events.get("dblclick")({ target: f.node, button: 0, preventDefault() {} });
  assert.match(f.renders[1], /data-final-path-segment-id="seg-1"[^>]*data-final-path-slot-left="0.00"/);
});

test("dense mixed batches keep unrelated hits fixed and restore original geometry on Escape", t => {
  const f = fixture(t, { dense: true });
  const original = f.ribbon.getAttribute("d");
  f.down(); f.move(23, 1); f.move(160, 25);
  assert.equal(f.ribbon.getAttribute("d"), "M30,60L90,60L235.00,132L175.00,132Z M45,60L65,60L130,132L150,132Z M5,60L10,60L162.00,132L167.00,132Z");
  f.win.listeners.get("keydown")({ key: "Escape" });
  assert.equal(f.ribbon.getAttribute("d"), original);
  assert.equal(f.node.getAttribute("transform"), null);
  assert.equal(f.svg.getAttribute("viewBox"), "0 0 210 216");
  assert.equal(f.win.listeners.size, 0);
  assert.equal(graphOffsetsByChr(f.state).size, 0);
});

test("a second drag adds to the previous offset, clamps left, and stays scoped to the phased All target", async t => {
  const f = fixture(t, { phased: true });
  f.down(); f.move(90, 0); await f.up();
  const slots = html => [...html.matchAll(/data-final-path-segment-id="seg-1"[^>]*data-final-path-slot-left="([\d.]+)"/g)].map(m => Number(m[1]));
  assert.deepEqual(slots(f.renders[0]), [0, 90]);
  Object.assign(f.node.dataset, { finalPathSlotLeft: "90", finalPathSlotRight: "190", finalPathBaseLeft: "0" });
  f.down(); f.move(-300, 0);
  assert.equal(f.node.getAttribute("transform"), "translate(-90 0)");
  await f.up();
  assert.deepEqual(slots(f.renders[1]), [0, 0]);
});

for (const scope of ["project", "chromosome", "session"]) test(`${scope} changes clear offsets even when IDs are reused`, async t => {
  const f = fixture(t);
  f.down(); f.move(77, 0); await f.up();
  assert.equal(graphOffsetsByChr(f.state).get("Chr01").get("seg-1"), 77);
  if (scope === "project") f.state.session.projectId++;
  if (scope === "chromosome") f.state.assembly.selectedChrName = "Chr01B";
  if (scope === "session") resetAssemblyPageSession();
  f.render();
  f.state.session.projectId = 1;
  f.state.assembly.selectedChrName = "Chr01";
  assert.match(f.render(), /data-final-path-segment-id="seg-1"[^>]*data-final-path-slot-left="0.00"/);
});

test("modified clicks, context menus, stale drags and cancelled pointers never commit", async t => {
  const f = fixture(t);
  for (const patch of [{ ctrlKey: true }, { metaKey: true }, { button: 2 }]) f.down(patch);
  assert.equal(f.win.listeners.size, 0);
  for (const reason of ["pointercancel", "blur", "stale"]) {
    f.down(); f.move(20, 0);
    if (reason === "stale") { f.state.session.projectId++; await f.up(); }
    else f.win.listeners.get(reason)();
    assert.equal(f.node.getAttribute("transform"), null);
    assert.equal(f.win.listeners.size, 0);
  }
  assert.equal(f.renders.length, 0);
});

test("plain click and sub-threshold pointer movement never rerender or commit drag state", async () => {
  const originalWindow = globalThis.window;
  try {
    const win = createWindowStub(); globalThis.window = win;
    const events = new Map(), node = createSegmentNode("seg1", 100);
    assignSlots(new Map([["seg1", node]]), ["seg1"]);
    const scroll = { scrollLeft: 0, getBoundingClientRect: () => ({ left: 0 }) };
    const host = { addEventListener: (type, fn) => events.set(type, fn),
      querySelector: selector => selector === ".assembly-final-path-svg-wrap" ? scroll : null,
      querySelectorAll: () => [node] };
    const store = { getState: () => ({ assembly: { activeTab: "assembly", finalPathViewMode: "graph", selectedChrName: "Chr1" } }) };
    let renders = 0, commits = 0;
    bindFinalPathGraphDrag(host, store, { rerender: () => renders++, moveFinalPathRow: () => commits++ });
    for (const move of [false, true]) {
      events.get("pointerdown")({ button: 0, clientX: 20, clientY: 40, target: node, preventDefault() {} });
      if (move) win.listeners.get("pointermove")({ clientX: 22, clientY: 41 });
      await win.listeners.get("pointerup")({});
      assert.equal(renders, 0); assert.equal(commits, 0);
      assert.equal(win.listeners.size, 0);
    }
  } finally { globalThis.window = originalWindow; }
});
