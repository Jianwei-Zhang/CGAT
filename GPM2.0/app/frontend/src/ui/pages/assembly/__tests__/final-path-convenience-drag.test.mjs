import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";

import { bindFinalPathGraphDrag, isPointerOutsideFinalPathCard } from "../final-path-graph-drag-runtime.js";
import { bindFinalPathCardDrag } from "../final-path-card-drag-runtime.js";
import { bindFinalPathAppendDrag, resolveFinalPathDropTarget } from "../final-path-append-drag-runtime.js";
import { createFinalPathDragCopy, createFinalPathTableDropPlaceholder } from "../final-path-append-preview.js";
import { resolveSubviewContigDropTarget } from "../contig-drop-target.js";
import {
  addSubviewCompositionMembers,
  moveSubviewCompositionMembers,
  normalizeSubviewComposition,
} from "../subview-composition-state.js";

function createClassList() {
  const names = new Set();
  return {
    add: (n) => names.add(n),
    remove: (n) => names.delete(n),
    contains: (n) => names.has(n),
    toggle: (n, force) => (force === undefined ? (names.has(n) ? (names.delete(n), false) : (names.add(n), true)) : (force ? (names.add(n), true) : (names.delete(n), false))),
  };
}

function createWindowStub() {
  const listeners = new Map();
  return {
    innerWidth: 1200,
    innerHeight: 800,
    listeners,
    addEventListener(type, fn) { listeners.set(type, fn); },
    removeEventListener(type, fn) { if (listeners.get(type) === fn) listeners.delete(type); },
    requestAnimationFrame: () => 1,
    cancelAnimationFrame() {},
  };
}

function createElementStub(tag = "div") {
  const attrs = new Map();
  const children = [];
  const el = {
    tagName: tag.toUpperCase(),
    style: {},
    dataset: {},
    classList: createClassList(),
    children,
    textContent: "",
    innerHTML: "",
    removed: false,
    setAttribute(name, value) { attrs.set(name, String(value)); },
    getAttribute(name) { return attrs.has(name) ? attrs.get(name) : null; },
    removeAttribute(name) { attrs.delete(name); },
    appendChild(child) {
      child.parentNode = el;
      children.push(child);
      return child;
    },
    querySelector(selector) {
      if (selector === "[data-final-path-drag-delete-badge]") {
        return children.find((c) => c.getAttribute("data-final-path-drag-delete-badge") === "true") || null;
      }
      return null;
    },
    remove() {
      el.removed = true;
      if (el.parentNode?.children) {
        const idx = el.parentNode.children.indexOf(el);
        if (idx >= 0) el.parentNode.children.splice(idx, 1);
      }
    },
  };
  return el;
}

test("isPointerOutsideFinalPathCard accurately detects outside coordinates and ignores invalid rects", () => {
  const rect = { left: 100, right: 900, top: 400, bottom: 600 };
  assert.equal(isPointerOutsideFinalPathCard(rect, 500, 500), false);
  assert.equal(isPointerOutsideFinalPathCard(rect, 100, 400), false);
  assert.equal(isPointerOutsideFinalPathCard(rect, 99, 500), true);
  assert.equal(isPointerOutsideFinalPathCard(rect, 901, 500), true);
  assert.equal(isPointerOutsideFinalPathCard(rect, 500, 399), true);
  assert.equal(isPointerOutsideFinalPathCard(rect, 500, 601), true);
  assert.equal(isPointerOutsideFinalPathCard(null, 50, 50), false);
  assert.equal(isPointerOutsideFinalPathCard({ left: 10, right: 10, top: 0, bottom: 50 }, 50, 50), false);
});

test("bindFinalPathGraphDrag removes a segment when dragged outside the Final Path card and cancels cleanly on re-entry or Escape", async () => {
  const origWin = globalThis.window;
  const origDoc = globalThis.document;
  const win = createWindowStub();
  const bodyChildren = [];
  const doc = {
    body: { appendChild: (n) => { n.parentNode = { children: bodyChildren }; bodyChildren.push(n); return n; } },
    createElement: (tag) => createElementStub(tag),
  };
  globalThis.window = win;
  globalThis.document = doc;

  try {
    const cardRect = { left: 100, right: 900, top: 400, bottom: 580 };
    const cardNode = {
      classList: createClassList(),
      getBoundingClientRect: () => cardRect,
      querySelector: (sel) => (sel === ".assembly-final-path-svg-wrap" ? scrollWrap : null),
      querySelectorAll: (sel) => (sel.includes("data-final-path-segment-id") ? [seg1, seg2] : []),
    };
    const scrollWrap = { scrollLeft: 0, getBoundingClientRect: () => ({ left: 120 }) };
    const makeSeg = (id, left, right, type = "ctg", label = id) => ({
      ownerDocument: doc,
      dataset: {
        finalPathSegmentId: id,
        finalPathSegmentType: type,
        finalPathSlotLeft: String(left),
        finalPathSlotRight: String(right),
        finalPathSlotMid: String((left + right) / 2),
        finalPathTargetChrName: "Chr01",
      },
      classList: createClassList(),
      setAttribute() {},
      removeAttribute() {},
      getAttribute: () => "",
      querySelector: (sel) => (sel === "text" ? { textContent: label } : null),
      closest: (sel) => (sel.includes(".final-path-card") ? cardNode : null),
    });
    const seg1 = makeSeg("seg-1", 0, 100, "ctg", "Ctg1 (+)");
    const seg2 = makeSeg("seg-2", 100, 140, "gap", "GAP");
    const hostListeners = new Map();
    const host = {
      addEventListener: (type, fn) => hostListeners.set(type, fn),
      querySelector: (sel) => (sel === ".assembly-final-path-svg-wrap" ? scrollWrap : sel === ".final-path-card" ? cardNode : null),
      querySelectorAll: (sel) => (sel.includes("data-final-path-segment-id") ? [seg1, seg2] : []),
    };
    const store = {
      getState: () => ({
        locale: "zh",
        assembly: { activeTab: "assembly", finalPathViewMode: "graph", selectedChrName: "Chr01" },
      }),
    };
    const removed = [];
    const moved = [];
    bindFinalPathGraphDrag(host, store, {
      moveFinalPathRow: async (_h, _s, payload) => { moved.push(payload); },
      removeFinalPathRow: async (_h, _s, payload) => { removed.push(payload); },
      rerender: () => {},
    });

    // Wobble after horizontal lock never creates a ghost. A deliberate breakout
    // restores the bar and re-entering near it cancels without moving the path.
    const down = () => hostListeners.get("pointerdown")({
      button: 0, clientX: 160, clientY: 480, preventDefault() {}, target: { closest: () => seg1 },
    });
    const move = (clientX, clientY) => win.listeners.get("pointermove")({ clientX, clientY });
    down();
    move(180, 480);
    move(184, 505);
    move(190, 455);
    assert.equal(bodyChildren.length, 0);
    move(350, 436);
    assert.equal(bodyChildren.length, 1);
    move(370, 350);
    assert.equal(cardNode.classList.contains("is-drag-delete-outside"), true);
    move(370, 475);
    assert.equal(bodyChildren.length, 0);
    assert.equal(seg1.classList.contains("is-drag-delete-source"), false);
    assert.equal(cardNode.classList.contains("is-drag-delete-outside"), false);
    assert.equal(win.listeners.size, 0);
    assert.equal(removed.length, 0);
    assert.equal(moved.length, 0);

    // A final pointerup inside the card supersedes a stale outside hover.
    down();
    move(160, 350);
    await win.listeners.get("pointerup")({ clientX: 160, clientY: 420 });
    assert.equal(removed.length, 0);
    assert.equal(bodyChildren.length, 0);

    // 1. Lift seg-1 vertically inside card -> spawns pure floating bar while original stays unmoved
    hostListeners.get("pointerdown")({
      button: 0, ctrlKey: false, metaKey: false, clientX: 160, clientY: 480,
      preventDefault() {}, target: { closest: () => seg1 },
    });
    win.listeners.get("pointermove")({ clientX: 160, clientY: 460 });
    assert.equal(bodyChildren.length, 1);
    assert.equal(bodyChildren[0].getAttribute("data-final-path-graph-drag-ghost"), "1");
    assert.match(bodyChildren[0].className, /is-bar-only/);
    assert.equal(cardNode.classList.contains("is-drag-delete-outside"), false);

    // Move seg-1 outside card (above top edge) and release -> marks delete and deletes seg-1
    win.listeners.get("pointermove")({ clientX: 160, clientY: 320 });
    assert.equal(cardNode.classList.contains("is-drag-delete-outside"), true);
    assert.equal(seg1.classList.contains("is-drag-delete-source"), true);
    assert.equal(bodyChildren[0].classList.contains("is-drag-delete"), true);
    await win.listeners.get("pointerup")();
    assert.deepEqual(removed, [{ segmentId: "seg-1", targetChrName: "Chr01" }]);
    assert.equal(moved.length, 0);
    assert.equal(cardNode.classList.contains("is-drag-delete-outside"), false);
    assert.equal(bodyChildren.length, 0);

    // 2. Drag GAP outside then press Escape -> no delete, visuals cleaned
    hostListeners.get("pointerdown")({
      button: 0, ctrlKey: false, metaKey: false, clientX: 230, clientY: 480,
      preventDefault() {}, target: { closest: () => seg2 },
    });
    win.listeners.get("pointermove")({ clientX: 230, clientY: 650 });
    assert.equal(cardNode.classList.contains("is-drag-delete-outside"), true);
    win.listeners.get("keydown")({ key: "Escape", preventDefault() {}, stopImmediatePropagation() {} });
    assert.equal(removed.length, 1);
    assert.equal(cardNode.classList.contains("is-drag-delete-outside"), false);
    assert.equal(bodyChildren.length, 0);
  } finally {
    globalThis.window = origWin;
    globalThis.document = origDoc;
  }
});

test("bindFinalPathCardDrag deletes a single table row when dragged outside the Final Path card", () => {
  const origWin = globalThis.window;
  const origDoc = globalThis.document;
  const win = createWindowStub();
  const bodyChildren = [];
  const doc = {
    body: { appendChild: (n) => { n.parentNode = { children: bodyChildren }; bodyChildren.push(n); return n; } },
    createElement: (tag) => createElementStub(tag),
  };
  globalThis.window = win;
  globalThis.document = doc;

  try {
    const cardRect = { left: 100, right: 900, top: 300, bottom: 500 };
    const cardContainer = {
      classList: createClassList(),
      getBoundingClientRect: () => cardRect,
    };
    const ghostNode = createElementStub("div");
    const sourceCard = {
      getBoundingClientRect: () => ({ left: 120, top: 340, width: 700, height: 48 }),
      cloneNode: () => ghostNode,
    };
    const cardList = {
      closest: (sel) => (sel === ".final-path-card" ? cardContainer : null),
      querySelectorAll: (sel) => (sel === "[data-final-path-row-id]" ? [sourceRow] : []),
    };
    const sourceRow = {
      ownerDocument: doc,
      dataset: { finalPathRowId: "seg-1", finalPathTargetChrName: "Chr01" },
      classList: createClassList(),
      querySelector: (sel) => (sel === "[data-final-path-card-body]" ? sourceCard : null),
      closest: (sel) => (sel === "[data-final-path-card-list]" ? cardList : sel === ".final-path-card" ? cardContainer : null),
    };
    const handle = {
      dataset: { finalPathRowDragId: "seg-1", finalPathTargetChrName: "Chr01" },
      closest: (sel) => (sel === "[data-final-path-row-id]" ? sourceRow : sel === "[data-final-path-target-chr-name]" ? sourceRow : null),
    };
    const hostListeners = new Map();
    const host = { addEventListener: (type, fn) => hostListeners.set(type, fn) };
    const store = { getState: () => ({ locale: "zh", assembly: { activeTab: "assembly" } }) };
    const removed = [];
    const moved = [];
    bindFinalPathCardDrag(host, store, {
      moveFinalPathRow: (_h, _s, p) => moved.push(p),
      removeFinalPathRow: (_h, _s, p) => removed.push(p),
    });

    hostListeners.get("pointerdown")({
      button: 0, ctrlKey: false, metaKey: false, clientX: 150, clientY: 360,
      preventDefault() {}, target: { closest: (sel) => (sel === "[data-final-path-row-drag-id]" ? handle : null) },
    });
    // Move outside left edge of card
    win.listeners.get("pointermove")({ clientX: 40, clientY: 360 });
    assert.equal(cardContainer.classList.contains("is-drag-delete-outside"), true);
    assert.equal(sourceRow.classList.contains("is-drag-delete-pending"), true);
    assert.equal(ghostNode.classList.contains("is-drag-delete"), true);
    assert.ok(ghostNode.querySelector("[data-final-path-drag-delete-badge]"));

    // Move back inside -> clears delete state
    win.listeners.get("pointermove")({ clientX: 200, clientY: 360 });
    assert.equal(cardContainer.classList.contains("is-drag-delete-outside"), false);
    assert.equal(ghostNode.classList.contains("is-drag-delete"), false);

    // Move outside below card and release -> deletes the single row
    win.listeners.get("pointermove")({ clientX: 200, clientY: 560 });
    win.listeners.get("pointerup")();
    assert.deepEqual(removed, [{ segmentId: "seg-1", targetChrName: "Chr01" }]);
    assert.equal(moved.length, 0);
    assert.equal(cardContainer.classList.contains("is-drag-delete-outside"), false);
    assert.equal(ghostNode.removed, true);
  } finally {
    globalThis.window = origWin;
    globalThis.document = origDoc;
  }
});

test("resolveSubviewContigDropTarget maps horizontal pointer coordinates into exact dropXbp", () => {
  const windowNode = { dataset: { localViewWindow: "local-1" }, closest: () => null };
  const svg = {
    dataset: { subviewDropTopY: "100", subviewDropBottomY: "250" },
    getAttribute: (attr) => (attr === "height" ? "350" : attr === "width" ? "1000" : null),
    getBoundingClientRect: () => ({ left: 100, top: 200, width: 500, height: 350 }),
  };
  const surface = {
    dataset: {
      subviewDomainSpanBp: "1000000",
      subviewInnerWidth: "1000",
      subviewViewboxMinX: "200",
      subviewWindowStartBp: "50000",
    },
    scrollLeft: 0,
    querySelector: () => svg,
    getBoundingClientRect: () => ({ left: 100, top: 200, bottom: 550, width: 500 }),
  };
  const node = {
    closest: (sel) => (sel === "[data-local-view-window]" ? windowNode : sel === ".subview-track-scroll" ? surface : null),
  };
  // x = 350 -> (350 - 100) * (1000 / 500) = 500 svgLocalX; worldX = 200 + 500 = 700; bpPerPx = 1000 -> dropXbp = 50000 + 700000 = 750000
  const hit = resolveSubviewContigDropTarget(node, 310, 350);
  assert.equal(hit.lane, "top");
  assert.equal(hit.bpPerPx, 1000);
  assert.equal(hit.dropXbp, 750000);
  assert.equal(hit.indicatorClientX, 350);
});

test("addSubviewCompositionMembers and moveSubviewCompositionMembers place at exact dropXbp or insert cleanly without overlap", () => {
  const base = normalizeSubviewComposition({
    layoutGapBp: 20000,
    members: [
      { assemblyCtgId: 1, label: "Ctg1", lengthBp: 100000, lane: "top", xBp: 0, order: 0 },
      { assemblyCtgId: 2, label: "Ctg2", lengthBp: 100000, lane: "top", xBp: 120000, order: 1 },
    ],
  });

  // 1. Drop in open space on empty bottom lane at 500kb -> centered at 450kb
  const openEmpty = addSubviewCompositionMembers(
    base,
    [{ assemblyCtgId: 3, label: "Ctg3", lengthBp: 100000 }],
    "bottom",
    { dropXbp: 500000 },
  );
  const ctg3 = openEmpty.composition.members.find((m) => m.assemblyCtgId === 3);
  assert.equal(ctg3.lane, "bottom");
  assert.equal(ctg3.xBp, 450000);

  // 2. Drop between Ctg1 [0..100k] and Ctg2 [120k..220k] near 110k -> inserts at 120k and shifts Ctg2 right without overlap
  const between = addSubviewCompositionMembers(
    base,
    [{ assemblyCtgId: 4, label: "Ctg4", lengthBp: 80000 }],
    "top",
    { dropXbp: 110000 },
  );
  const topAfterBetween = between.composition.members
    .filter((m) => m.lane === "top")
    .sort((a, b) => a.xBp - b.xBp);
  assert.deepEqual(topAfterBetween.map((m) => m.assemblyCtgId), [1, 4, 2]);
  assert.equal(topAfterBetween[0].xBp, 0);
  assert.equal(topAfterBetween[1].xBp, 120000);
  assert.equal(topAfterBetween[2].xBp, 220000); // 120k + 80k + 20k gap

  // 3. Drop before Ctg1 (left of midpoint 50k) -> inserts at 0 and shifts Ctg1 & Ctg2 right cleanly
  const beforeFirst = addSubviewCompositionMembers(
    base,
    [{ assemblyCtgId: 5, label: "Ctg5", lengthBp: 50000 }],
    "top",
    { dropXbp: 20000 },
  );
  const topBefore = beforeFirst.composition.members
    .filter((m) => m.lane === "top")
    .sort((a, b) => a.xBp - b.xBp);
  assert.deepEqual(topBefore.map((m) => m.assemblyCtgId), [5, 1, 2]);
  assert.equal(topBefore[0].xBp, 0);
  assert.equal(topBefore[1].xBp, 70000); // 50k + 20k gap
  assert.equal(topBefore[2].xBp, 190000);

  // 4. Move member to other lane with dropXbp
  const moved = moveSubviewCompositionMembers(openEmpty.composition, [ctg3.entityKey], "top", { dropXbp: 400000 });
  const movedCtg3 = moved.composition.members.find((m) => m.assemblyCtgId === 3);
  assert.equal(movedCtg3.lane, "top");
  assert.equal(movedCtg3.xBp, 350000); // centered at 400k in open space (no overlap with [0..220k])
});

test("resolveFinalPathDropTarget resolves precise insertIndex for Graph Mode and Table Mode (including empty table)", () => {
  // Graph Mode
  const graphCard = { dataset: { finalPathViewMode: "graph", finalPathTargetChrName: "Chr01" } };
  const svg = {
    getAttribute: (a) => (a === "width" ? "600" : null),
    getBoundingClientRect: () => ({ left: 100, width: 600 }),
  };
  const graphSegs = [
    { dataset: { finalPathSegmentId: "s1", finalPathSlotLeft: "0", finalPathSlotRight: "200", finalPathSlotMid: "100" } },
    { dataset: { finalPathSegmentId: "s2", finalPathSlotLeft: "200", finalPathSlotRight: "400", finalPathSlotMid: "300" } },
    { dataset: { finalPathSegmentId: "s3", finalPathSlotLeft: "400", finalPathSlotRight: "600", finalPathSlotMid: "500" } },
  ];
  const graphSurface = {
    matches: (sel) => sel.includes("data-final-path-graph-viewport"),
    closest: (sel) => (sel === ".final-path-card" || sel.includes("data-final-path-target-chr-name") ? graphCard : null),
    querySelector: () => svg,
    querySelectorAll: () => graphSegs,
    getBoundingClientRect: () => ({ left: 100, width: 600 }),
  };
  const graphHitNode = { closest: () => graphSurface };
  assert.equal(resolveFinalPathDropTarget(graphHitNode, { x: 150, y: 500 }).insertIndex, 0);
  assert.equal(resolveFinalPathDropTarget(graphHitNode, { x: 250, y: 500 }).insertIndex, 1);
  assert.equal(resolveFinalPathDropTarget(graphHitNode, { x: 450, y: 500 }).insertIndex, 2);
  assert.equal(resolveFinalPathDropTarget(graphHitNode, { x: 650, y: 500 }).insertIndex, 3);

  // Table Mode (including dropping on .final-path-card-table-body wrapper)
  const tableCard = { dataset: { finalPathViewMode: "table", finalPathTargetChrName: "Chr01" } };
  const rows = [
    { getBoundingClientRect: () => ({ top: 200, bottom: 240 }) }, // mid 220
    { getBoundingClientRect: () => ({ top: 245, bottom: 285 }) }, // mid 265
  ];
  const tableList = {
    matches: (sel) => sel.includes("data-final-path-card-list"),
    closest: (sel) => (sel === ".final-path-card" || sel.includes("data-final-path-target-chr-name") ? tableCard : null),
    querySelectorAll: () => rows,
  };
  const tableBody = {
    matches: (sel) => sel.includes(".final-path-card-table-body"),
    querySelector: (sel) => (sel === "[data-final-path-card-list]" ? tableList : null),
  };
  const tableHitNode = { closest: () => tableBody };
  assert.equal(resolveFinalPathDropTarget(tableHitNode, { x: 300, y: 210 }).insertIndex, 0);
  assert.equal(resolveFinalPathDropTarget(tableHitNode, { x: 300, y: 250 }).insertIndex, 1);
  assert.equal(resolveFinalPathDropTarget(tableHitNode, { x: 300, y: 310 }).insertIndex, 2);
});

test("Table Mode drop mounts an in-place live preview row with projected contig details and commits exact insertIndex", () => {
  const win = createWindowStub();
  const listeners = new Map();
  const bodyChildren = [];
  const tableCard = { dataset: { finalPathViewMode: "table", finalPathTargetChrName: "Chr01" } };
  const row1 = { dataset: { finalPathRowId: "seg-1" }, getBoundingClientRect: () => ({ top: 300, bottom: 340 }) };
  const row2 = { dataset: { finalPathRowId: "seg-2" }, getBoundingClientRect: () => ({ top: 345, bottom: 385 }) };
  const listChildren = [row1, row2];
  const tableList = {
    classList: createClassList(),
    matches: (sel) => sel.includes("data-final-path-card-list"),
    closest: (sel) => (sel === ".final-path-card" || sel.includes("data-final-path-target-chr-name") ? tableCard : null),
    querySelector: () => null,
    querySelectorAll: (sel) => (sel === "[data-final-path-row-id]" ? listChildren.filter((c) => c.dataset?.finalPathRowId) : []),
    insertBefore(node, ref) {
      node.parentNode = { children: listChildren };
      const idx = listChildren.indexOf(ref);
      if (idx >= 0) listChildren.splice(idx, 0, node);
      else listChildren.push(node);
      return node;
    },
    appendChild(node) {
      node.parentNode = { children: listChildren };
      listChildren.push(node);
      return node;
    },
    getBoundingClientRect: () => ({ left: 100, top: 300, width: 800, height: 100 }),
  };
  let hit = { closest: () => tableList };
  const doc = {
    defaultView: win,
    elementFromPoint: () => hit,
    body: { appendChild: (n) => { n.parentNode = { children: bodyChildren }; bodyChildren.push(n); return n; } },
    createElement: (tag) => createElementStub(tag),
  };
  const root = {
    ownerDocument: doc,
    isConnected: true,
    dataset: {},
    closest: () => null,
    addEventListener: (type, fn) => listeners.set(type, fn),
    removeEventListener: (type) => listeners.delete(type),
    setPointerCapture() {},
    releasePointerCapture() {},
  };
  const attrs = { "data-track-contig-id": "9", "data-track-role": "primary", "data-track-ref-orient": "+" };
  const source = {
    isConnected: true,
    getAttribute: (name) => attrs[name] ?? null,
    closest: (sel) => (sel.includes("data-track-contig-id") ? source : null),
  };
  const state = {
    activeRoute: "assembly",
    session: { workspacePath: "/ws", projectId: 1 },
    initializer: { datasets: [{ datasetId: 1, name: "ds1" }], existingProjects: [{ projectId: 1, primaryDatasetId: 1 }] },
    assembly: {
      activeTab: "assembly",
      selectedChrName: "Chr01",
      chrCtgs: [{ assemblyCtgId: 9, datasetId: 1, name: "Ctg9", originId: "orig9", totalLength: 5000, orient: "+" }],
      supportChrCtgs: [],
      supportMirroredCtgs: [],
      finalPathByChr: {
        Chr01: {
          mode: "segments",
          chrName: "Chr01",
          segments: [
            { segmentId: "seg-1", type: "ctg", assemblyCtgId: 1, datasetName: "ds1", ctgName: "Ctg1", overallLen: 1000, start: 1, end: 1000 },
            { segmentId: "seg-2", type: "ctg", assemblyCtgId: 2, datasetName: "ds1", ctgName: "Ctg2", overallLen: 1000, start: 1, end: 1000 },
          ],
        },
      },
    },
  };
  const store = { getState: () => state };
  const appends = [];
  const labels = {
    drag: "drag",
    drop: "append {path}",
    dropStart: "start {path} #{pos}",
    dropAt: "insert {path} #{pos}",
    dropFirst: "first {path}",
    dropEndAt: "end {path} #{pos}",
    newItemBadge: "新增",
  };
  bindFinalPathAppendDrag(root, store, {
    labels: () => labels,
    append: (_r, _s, _ctx, opts) => appends.push(opts),
    preview: (d, st, ctx, target, lbls) => createFinalPathTableDropPlaceholder(d, st, ctx, target, lbls),
  });

  listeners.get("pointerdown")({
    target: source, pointerId: 1, button: 0, clientX: 200, clientY: 100,
    preventDefault() {}, stopImmediatePropagation() {},
  });
  // Drag between row1 (mid 320) and row2 (mid 365) -> insertIndex = 1
  win.listeners.get("pointermove")({
    target: source, pointerId: 1, button: 0, clientX: 220, clientY: 340,
    preventDefault() {}, stopImmediatePropagation() {},
  });
  assert.equal(tableList.classList.contains("is-final-path-table-drop-active"), true);
  assert.equal(listChildren.length, 3);
  const placeholder = listChildren[1];
  assert.equal(placeholder.getAttribute("data-final-path-drop-placeholder"), "1");
  assert.match(placeholder.innerHTML, /\+2/);
  assert.match(placeholder.innerHTML, /ds1:Ctg9/);
  assert.match(placeholder.innerHTML, /新增/);

  // Release -> commits insertIndex: 1 and cleans up placeholder cleanly
  win.listeners.get("pointerup")({
    target: source, pointerId: 1, button: 0, clientX: 220, clientY: 340,
    preventDefault() {}, stopImmediatePropagation() {},
  });
  assert.deepEqual(appends, [{ targetChrName: "Chr01", insertIndex: 1 }]);
  assert.equal(listChildren.length, 2);
  assert.equal(tableList.classList.contains("is-final-path-table-drop-active"), false);
});

test("Main/Local/Final Path drag ghost renders purely as a floating CTG bar without a bulky card caption", () => {
  const win = createWindowStub();
  const listeners = new Map();
  const bodyChildren = [];
  const doc = {
    defaultView: win,
    elementFromPoint: () => null,
    body: { appendChild: (n) => { n.parentNode = { children: bodyChildren }; bodyChildren.push(n); return n; } },
    createElement: (tag) => { const el = createElementStub(tag); el.ownerDocument = doc; return el; },
    createElementNS: (_ns, tag) => { const el = createElementStub(tag); el.ownerDocument = doc; return el; },
  };
  const root = {
    ownerDocument: doc,
    isConnected: true,
    dataset: {},
    closest: () => null,
    addEventListener: (type, fn) => listeners.set(type, fn),
    removeEventListener: (type) => listeners.delete(type),
    setPointerCapture() {},
    releasePointerCapture() {},
  };
  const attrs = { "data-track-contig-id": "9", "data-track-role": "primary", "data-track-ref-orient": "+" };
  const barRect = {
    getBBox: () => ({ x: 10, y: 20, width: 640, height: 14 }),
    getBoundingClientRect: () => ({ left: 40, top: 93, width: 640, height: 14 }),
  };
  const clonedBar = createElementStub("g");
  const source = {
    isConnected: true,
    getAttribute: (name) => attrs[name] ?? null,
    cloneNode: () => clonedBar,
    querySelector: () => barRect,
    closest: (sel) => (sel.includes("data-track-contig-id") ? source : null),
  };
  const state = {
    activeRoute: "assembly",
    session: { workspacePath: "/ws", projectId: 1 },
    assembly: { activeTab: "assembly", selectedChrName: "Chr01", chrCtgs: [] },
  };
  bindFinalPathAppendDrag(root, { getState: () => state }, {
    labels: () => ({ drag: "drag", drop: "drop {path}" }),
    append: () => {},
  });

  listeners.get("pointerdown")({
    target: source, pointerId: 1, button: 0, clientX: 200, clientY: 100,
    preventDefault() {}, stopImmediatePropagation() {},
  });
  win.listeners.get("pointermove")({
    target: source, pointerId: 1, button: 0, clientX: 200, clientY: 160,
    preventDefault() {}, stopImmediatePropagation() {},
  });
  assert.equal(bodyChildren.length, 1);
  const ghost = bodyChildren[0];
  assert.equal(ghost.classList.contains("is-bar-only"), true);
  assert.equal(ghost.children.length, 1);
  const svg = ghost.children[0];
  assert.equal(svg.tagName, "SVG");
  assert.equal(svg.getAttribute("width"), "640");
  assert.equal(svg.getAttribute("height"), "14");
  assert.equal(svg.getAttribute("preserveAspectRatio"), "xMinYMid meet");
  assert.equal(svg.getAttribute("viewBox"), "10 20 640 14");
  // Grabbed at clientX=200 on bar left=40 -> grabOffsetX=160 -> left stays aligned at 40
  assert.equal(ghost.style.left, "40px");
  assert.equal(ghost.textContent, "");
  win.listeners.get("pointerup")({
    target: source, pointerId: 1, button: 0, clientX: 200, clientY: 160,
    preventDefault() {}, stopImmediatePropagation() {},
  });
  assert.equal(bodyChildren.length, 0);
});

test("Local View drag copy disables pointer-events on cloned rects and ghost CSS blocks descendant hit-testing", () => {
  const doc = {
    defaultView: { innerWidth: 1440 },
    createElementNS: (_ns, tag) => createElementStub(tag),
  };
  const clonedRect = createElementStub("rect");
  clonedRect.setAttribute("pointer-events", "all");
  const clonedBar = createElementStub("g");
  clonedBar.appendChild(clonedRect);
  clonedBar.querySelectorAll = (sel) => (sel === "[pointer-events]" ? [clonedRect] : []);
  const liveRect = {
    getBBox: () => ({ x: 0, y: 10, width: 320, height: 14 }),
    getBoundingClientRect: () => ({ left: 20, top: 80, width: 320, height: 14 }),
  };
  const localBar = {
    cloneNode: () => clonedBar,
    querySelector: () => liveRect,
    closest: (sel) => (sel.includes("data-subview-track-pair-contig-id") ? localBar : null),
  };

  const copySvg = createFinalPathDragCopy(doc, localBar, { clientX: 120, clientY: 87 });
  assert.ok(copySvg);
  assert.equal(copySvg.getAttribute("pointer-events"), "none");
  assert.equal(clonedBar.getAttribute("pointer-events"), "none");
  assert.equal(clonedRect.getAttribute("pointer-events"), "none");

  const subviewCss = readFileSync(new URL("../../../../styles/subview.css", import.meta.url), "utf8");
  assert.match(subviewCss, /\.final-path-append-ghost\s*\*\s*\{\s*pointer-events:\s*none\s*!important;/);
  const finalPathCss = readFileSync(new URL("../../../../styles/final-path.css", import.meta.url), "utf8");
  assert.match(finalPathCss, /\.final-path-drop-placeholder-row\s*\*\s*\{\s*pointer-events:\s*none\s*!important;/);
});

test("Local View to Final Path drop skips own ghost overlay hits and does not flicker when bottom scroll is clamped", () => {
  const rafQueue = [];
  const win = {
    innerWidth: 1200,
    innerHeight: 800,
    listeners: new Map(),
    addEventListener(type, fn) { this.listeners.set(type, fn); },
    removeEventListener(type) { this.listeners.delete(type); },
    requestAnimationFrame(fn) { rafQueue.push(fn); return rafQueue.length; },
    cancelAnimationFrame() {},
  };
  const listeners = new Map();
  const bodyChildren = [];
  const listChildren = [];
  const row1 = {
    dataset: { finalPathRowId: "seg-1" },
    getBoundingClientRect: () => ({ top: 720, bottom: 750 }),
  };
  const row2 = {
    dataset: { finalPathRowId: "seg-2" },
    getBoundingClientRect: () => ({ top: 755, bottom: 785 }),
  };
  listChildren.push(row1, row2);
  let clampedScrollTop = 500;
  const stagePanel = {
    get scrollTop() { return clampedScrollTop; },
    set scrollTop(value) { clampedScrollTop = Math.min(500, Math.max(0, Number(value) || 0)); },
    getBoundingClientRect: () => ({ top: 0, bottom: 800 }),
  };
  const card = { dataset: { finalPathViewMode: "table", finalPathTargetChrName: "Chr01" } };
  const tableList = {
    classList: createClassList(),
    matches: (sel) => sel.includes("data-final-path-card-list"),
    closest: (sel) => {
      if (sel === ".final-path-card") return card;
      if (sel.includes("data-final-path-target-chr-name")) return card;
      if (sel === ".stage-panel") return stagePanel;
      return null;
    },
    querySelectorAll: (sel) => (sel.includes("data-final-path-row-id") ? [row1, row2] : []),
    querySelector: () => null,
    insertBefore: (node, ref) => {
      node.parentNode = { children: listChildren };
      const idx = listChildren.indexOf(ref);
      if (idx >= 0) listChildren.splice(idx, 0, node);
      else listChildren.push(node);
      return node;
    },
    appendChild: (node) => {
      node.parentNode = { children: listChildren };
      listChildren.push(node);
      return node;
    },
    getBoundingClientRect: () => ({ left: 100, top: 720, width: 800, height: 70 }),
  };
  const finalTargetNode = { closest: () => tableList };
  const doc = {
    defaultView: win,
    // Simulate a hostile WebView returning the ghost itself on elementFromPoint.
    elementFromPoint: () => bodyChildren[0] || finalTargetNode,
    elementsFromPoint: () => [...bodyChildren, finalTargetNode],
    body: {
      appendChild: (n) => {
        n.parentNode = { children: bodyChildren };
        n.contains = (child) => child === n || (n.children || []).includes(child);
        bodyChildren.push(n);
        return n;
      },
    },
    createElement: (tag) => { const el = createElementStub(tag); el.ownerDocument = doc; return el; },
    createElementNS: (_ns, tag) => { const el = createElementStub(tag); el.ownerDocument = doc; return el; },
  };
  const owner = {
    ownerDocument: doc,
    isConnected: true,
    dataset: { localViewWindow: "local-1" },
    closest: (sel) => (sel === "[data-local-view-window]" ? owner : null),
    addEventListener: (type, fn) => listeners.set(type, fn),
    removeEventListener: (type) => listeners.delete(type),
    setPointerCapture() {},
    releasePointerCapture() {},
  };
  const localAttrs = {
    "data-subview-track-pair-role": "primary",
    "data-subview-track-pair-contig-id": "9",
    "data-subview-track-slot": "top",
    "data-subview-track-ref-orient": "+",
    "data-subview-track-pair-dataset-id": "1",
  };
  const localBar = {
    isConnected: true,
    getAttribute: (name) => localAttrs[name] ?? null,
    cloneNode: () => createElementStub("g"),
    querySelector: () => ({
      getBBox: () => ({ x: 0, y: 0, width: 200, height: 14 }),
      getBoundingClientRect: () => ({ left: 100, top: 100, width: 200, height: 14 }),
    }),
    closest: (sel) => {
      if (sel === "[data-local-view-window]") return owner;
      if (sel.includes("data-subview-fragment") && !sel.includes("data-subview-track-pair-contig-id")) return null;
      if (sel.includes("data-subview-track-pair")) return localBar;
      return null;
    },
  };
  const state = {
    activeRoute: "assembly",
    session: { workspacePath: "/ws", projectId: 1 },
    initializer: { datasets: [{ datasetId: 1, name: "ds1" }], existingProjects: [{ projectId: 1, primaryDatasetId: 1 }] },
    assembly: {
      activeTab: "assembly",
      selectedChrName: "Chr01",
      chrCtgs: [{ assemblyCtgId: 9, datasetId: 1, name: "Ctg9", originId: "orig9", totalLength: 5000, orient: "+" }],
      supportChrCtgs: [],
      supportMirroredCtgs: [],
      finalPathByChr: {
        Chr01: {
          mode: "segments",
          chrName: "Chr01",
          segments: [
            { segmentId: "seg-1", type: "ctg", assemblyCtgId: 1, datasetName: "ds1", ctgName: "Ctg1", overallLen: 1000, start: 1, end: 1000 },
            { segmentId: "seg-2", type: "ctg", assemblyCtgId: 2, datasetName: "ds1", ctgName: "Ctg2", overallLen: 1000, start: 1, end: 1000 },
          ],
        },
      },
    },
  };
  const appends = [];
  let previewCalls = 0;
  bindFinalPathAppendDrag(owner, { getState: () => state }, {
    labels: () => ({ drag: "drag", drop: "drop {path}", newItemBadge: "新增" }),
    append: (_r, _s, ctx, opts) => appends.push({ ctx, opts }),
    preview: (d, st, ctx, target, lbls) => {
      previewCalls += 1;
      return createFinalPathTableDropPlaceholder(d, st, ctx, target, lbls);
    },
  });

  listeners.get("pointerdown")({
    target: localBar, pointerId: 1, button: 0, clientX: 200, clientY: 107,
    preventDefault() {}, stopImmediatePropagation() {},
  });
  // Drag into the bottom 48px zone (y=775 > 800-48) between row1 and row2 or after row2 (y=775 > 770 -> insertIndex 2)
  win.listeners.get("pointermove")({
    target: localBar, pointerId: 1, button: 0, clientX: 220, clientY: 775,
    preventDefault() {}, stopImmediatePropagation() {},
  });
  assert.equal(listChildren.length, 3);
  assert.equal(previewCalls, 1);

  // Pump scrollFrame while already clamped at bottom -> placeholder must stay mounted with zero flicker
  const frameCallback = rafQueue.shift();
  assert.equal(typeof frameCallback, "function");
  frameCallback();
  assert.equal(listChildren.length, 3);
  assert.equal(previewCalls, 1);

  // Release -> drop must succeed even though elementFromPoint returns the ghost
  win.listeners.get("pointerup")({
    target: localBar, pointerId: 1, button: 0, clientX: 220, clientY: 775,
    preventDefault() {}, stopImmediatePropagation() {},
  });
  assert.equal(appends.length, 1);
  assert.equal(appends[0].ctx.assemblyCtgId, 9);
  assert.deepEqual(appends[0].opts, { targetChrName: "Chr01", insertIndex: 2 });
  assert.equal(listChildren.length, 2);
});

test("detached bar copies carry independent live Tel/Cen flags from Main, Local and Final Path", () => {
  const doc = { createElementNS: (_ns, tag) => createElementStub(tag) };
  const rect = { getBBox: () => ({ x: 0, y: 0, width: 100, height: 14 }) };
  for (const selector of ["[data-track-contig-id]", "[data-subview-track-pair-contig-id]", "[data-final-path-segment-id]"]) {
    for (const tel of [true, false]) for (const cen of [true, false]) {
      const attrs = { "data-show-telomeres": String(tel), "data-show-centromeres": String(cen) };
      const panel = { getAttribute: attr => attrs[attr] };
      const bar = { cloneNode: () => createElementStub("g"), querySelector: () => rect,
        closest: key => key.includes(selector) ? bar : key.startsWith("[data-show-") ? panel : null };
      const copy = createFinalPathDragCopy(doc, bar);
      assert.equal(copy.getAttribute("data-show-telomeres"), String(tel));
      assert.equal(copy.getAttribute("data-show-centromeres"), String(cen));
    }
  }
});
