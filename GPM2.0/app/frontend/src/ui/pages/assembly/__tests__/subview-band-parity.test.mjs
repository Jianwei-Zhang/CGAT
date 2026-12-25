import { test } from "node:test";
import assert from "node:assert/strict";
import { tooltipFixture } from "../../../__tests__/tooltip-fixture.mjs";
import { createIdentityRenderState } from "./identity-render-fixture.mjs";
import { bindBandCanvasRuntime, registerBandCanvasScene, syncBandCanvasViewport } from "../band-canvas-runtime.js";
import { readDenseBandRecords, readDenseAnchorScene } from "../subview-dense-hit-runtime.js";
import { renderAssemblySubviewPanel } from "../render-tracks.js";
import { renderSubviewInWorker } from "../subview-render-worker.js";
import { resolveSubviewAnchorEdgeContextTarget } from "../context-menu.js";
import { getAssemblyI18n } from "../i18n.js";
import { createAssemblyDomPatchController } from "../dom-patch-runtime.js";

const deps = {
  registerSubviewScenes: true, getAssemblyI18n, getMeasuredTrackViewportPx: () => 1200,
  escapeAttr: value => String(value).replaceAll('"', "&quot;"), escapeHtml: String, formatBp: String,
  getCurrentProject: state => state.initializer.existingProjects[0], getDatasetNameById: () => "",
  getSupportDatasetOptions: () => [],
};
const attrs = tag => Object.fromEntries([...tag.matchAll(/([\w-]+)="([^"]*)"/g)].map(([, k, v]) => [k, v]));
function fixture(mode, count) {
  const state = createIdentityRenderState(mode);
  const evidence = state.assembly.subview.pairwiseEvidence;
  evidence.hits = Array.from({ length: count }, (_, i) => ({ ...evidence.hits[0], hitKey: `<a&${i}`,
    identityPct: i === count - 1 ? 99 : 90, ...(count < 1000 ? { queryEnd: 501, subjectEnd: 501 } : {}) }));
  return state;
}
function mount({ main = false, script, text = "", anchors, width = 1200, canvasAvailable = true }) {
  const h = tooltipFixture();
  const scroll = h.create("div", { class: `assembly-track-scroll${main ? "" : " subview-track-scroll"}`,
    "data-track-role": main ? "primary" : "subview" });
  const svg = h.create("svg", { class: "assembly-track-svg" }, {}, true);
  const layer = h.create("div", { "data-track-band-canvas-layer": "1" });
  const canvas = h.create("canvas", { "data-track-band-canvas": "1" });
  const scene = h.create("script", { ...script, "data-track-band-canvas-scene": "" });
  scene.textContent = text;
  const surface = h.create("rect", { [main ? "data-main-dense-hit-surface" : "data-subview-dense-hit-surface"]: "1", fill: "transparent" }, {}, true);
  surface.ownerSVGElement = svg;
  surface.style.setProperty = (name, value) => { surface.style[name] = value; };
  surface.style.removeProperty = name => delete surface.style[name];
  const draws = [], context = new Proxy({ moveTo: x => draws.push(x) }, { get: (obj, key) => obj[key] ?? (() => {}) });
  canvas.getContext = () => canvasAvailable ? context : null;
  const listeners = {};
  scroll.addEventListener = (type, fn) => { listeners[type] = fn; };
  h.win.ResizeObserver = class { constructor(fn) { listeners.resize = fn; } observe() {} };
  scroll.clientWidth = width; scroll.scrollLeft = 0;
  scroll.dataset = main ? { mainBandRendering: "dense" } : { subviewBandRendering: "dense" };
  h.host.append(scroll); scroll.append(layer, svg); layer.append(canvas, scene); svg.append(surface);
  svg.insertBefore = node => svg.append(node);
  if (anchors) {
    const node = h.create("script", { "data-subview-dense-anchor-scene": "1" });
    node.textContent = anchors; scroll.append(node);
  }
  svg.getScreenCTM = () => ({ a: 1, b: 0, c: 0, d: 1, inverse: () => ({}) });
  svg.createSVGPoint = () => ({ matrixTransform() { return { x: this.x + scroll.scrollLeft, y: this.y }; } });
  bindBandCanvasRuntime(h.host, { synchronous: true });
  const fire = (type, clientX, clientY, buttons = 0) => {
    const event = { type, target: surface, clientX, clientY, buttons };
    for (const fn of h.windowEvents.get(type) || []) fn(event);
    h.fire(type, surface, event);
  };
  return { ...h, scroll, svg, canvas, surface, draws, listeners, fire };
}

for (const mode of ["2-contig", "track-pair", "composition"]) {
  for (const count of [1, 130]) test(`${mode}: thin evidence edges share polygon tooltip and colors (${count} bands)`, () => {
    const html = renderAssemblySubviewPanel(fixture(mode, count), deps);
    const bands = new Map([...html.matchAll(/<polygon class="track-collinearity-band[^>]*>/g)].map(([tag]) => {
      const band = attrs(tag); return [band["data-subview-hit-key"], band];
    }));
    const edges = [...html.matchAll(/<line\s+class="subview-anchor-hit-zone[^>]*>/g)];
    assert.equal(edges.length, count * 2);
    const h = tooltipFixture();
    for (const [tag] of edges) {
      const edge = attrs(tag), band = bands.get(edge["data-subview-anchor-hit-key"]);
      assert.ok(edge["data-subview-band-tooltip"]);
      assert.equal(edge["data-subview-band-tooltip"], band["data-subview-band-tooltip"]);
      assert.equal(edge.style, band.style);
      const line = h.create("line", edge, { "--alignment-band-fill": edge.style.match(/--alignment-band-fill:([^;]+)/)[1] }, true);
      h.fire("pointerover", line);
      assert.match(h.panel.textContent, /Identity:/);
      assert.notEqual(h.panel.style.background, "#ffffff");
    }
  });
  for (const worker of [false, true]) test(`${mode}: ${worker ? "worker JSON" : "registered layout"} picks topmost fill and exact anchor`, () => {
    const state = fixture(mode, 1000);
    const html = worker ? renderSubviewInWorker(state, { widths: { subview: 1200 } }).skeleton
      : renderAssemblySubviewPanel(state, { ...deps, subviewLayoutOnly: true });
    const [, tag, text] = html.match(/(<script [^>]*data-track-band-canvas-scene[^>]*>)(.*?)<\/script>/);
    if (worker) {
      assert.doesNotMatch(tag, /scene-id/);
      assert.equal(JSON.parse(text).bands.length, 1000);
    } else {
      assert.equal(text, ""); assert.match(tag, /scene-id=/);
      assert.doesNotMatch(html, /subview-panel-head|data-subview-toolbar|data-local-view-window/);
    }
    const anchors = html.match(/data-subview-dense-anchor-scene="1">(.*?)<\/script>/)[1];
    const h = mount({ script: attrs(tag), text, anchors });
    const bands = readDenseBandRecords(h.scroll);
    assert.equal(bands.length, 1000);
    assert.equal(readDenseBandRecords(h.scroll), bands);
    assert.equal(readDenseAnchorScene(h.scroll).length, 2000);
    const top = bands.at(-1);
    assert.match(top.hitKey, /<a&999/);
    const [a, b, , d] = top.points, x = (a[0] + b[0]) / 2, y = (a[1] + d[1]) / 2;
    h.fire("pointermove", x, y);
    assert.equal(h.surface.getAttribute("data-subview-dense-hit-kind"), "band");
    assert.match(h.panel.textContent, /99\.00%/);
    const color = h.panel.style.background;
    assert.notEqual(color, "#ffffff");
    h.fire("pointerup", x, y); h.fire("pointermove", a[0], y);
    assert.equal(h.panel.getAttribute("aria-hidden"), "false");
    assert.equal(h.panel.style.background, color);
    h.fire("pointerdown", a[0], y, 1);
    const edge = resolveSubviewAnchorEdgeContextTarget(h.surface);
    assert.equal(edge.hitKey, top.hitKey);
    assert.equal(edge.edge, "left");
    assert.equal(edge.topCutBp, 500);
    h.fire("pointerup", a[0], y); h.fire("pointermove", a[0], y);
    assert.equal(h.panel.getAttribute("aria-hidden"), "false");
    h.fire("pointermove", -100, y);
    assert.equal(h.panel.getAttribute("aria-hidden"), "true");
  });
}

test("Local dense hover follows the surface below bars and reuses the outline for both tones", () => {
  const bands = ["primary", "companion"].map((tone, i) => ({
    tone, tooltipText: tone, points: [[20, 20], [80, 20], [80, 60], [20, 60]].map(([x, y]) => [x + 100 * i, y]),
  }));
  const h = mount({ text: JSON.stringify({ width: 1200, height: 100, bands }) });
  const bar = h.create("rect", { class: "track-ctg" }, {}, true);
  h.svg.append(bar);
  h.surface.insertAdjacentElement = (where, node) => {
    assert.equal(where, "afterend");
    h.svg.append(node, bar);
  };
  h.fire("pointermove", 50, 40);
  const proxy = h.svg.querySelector("[data-subview-dense-hover-proxy]");
  assert.deepEqual(h.svg.children, [h.surface, proxy, bar]);
  assert.equal(proxy.getAttribute("stroke"), "rgba(46, 86, 127, 0.88)");
  assert.equal(proxy.getAttribute("stroke-width"), "2");
  assert.equal(proxy.getAttribute("fill"), "none");
  h.doc.documentElement.dataset = { theme: "dark" };
  h.fire("pointermove", 150, 40);
  assert.equal(proxy.getAttribute("stroke"), "rgba(124, 100, 64, 0.88)");
  assert.ok(proxy.classList.contains("is-companion"));
  assert.equal(proxy.getAttribute("points"), "120,20 180,20 180,60 120,60");
  assert.deepEqual(h.svg.children, [h.surface, proxy, bar]);
});

for (const kind of ["main-track", "subview-ctg", "subview-track-pair", "subview-composition"]) {
  test(`${kind}: detached 200k scene mounts and picks a crossing with both ends outside a 1200px viewport at DPR 2`, t => {
    const original = globalThis.devicePixelRatio;
    t.after(() => { globalThis.devicePixelRatio = original; });
    globalThis.devicePixelRatio = 2;
    const main = kind === "main-track";
    const id = registerBandCanvasScene({ width: 200000, height: 100, kind, bands: [{
      points: [[99000, 20], [99100, 20], [102100, 80], [102000, 80]], identityPct: 96,
      tooltipText: "crossing", hitKey: "abc", contigId: 7, tone: "primary",
    }] });
    const h = mount({ main, script: { "data-track-band-canvas-scene-id": id }, width: 0 });
    assert.ok(h.canvas.width > 1 && h.canvas.width < 10000);
    assert.deepEqual(h.draws, []);
    h.scroll.clientWidth = 1200; h.scroll.scrollLeft = 100000;
    h.listeners.resize();
    assert.equal(h.canvas.style.left, "99100px");
    assert.equal(h.canvas.width, 6000);
    assert.deepEqual(h.draws, [-100]);
    h.fire("pointermove", 550, 50);
    assert.equal(h.panel.textContent, "crossing");
    h.scroll.scrollLeft = 175000; h.listeners.scroll();
    h.fire("pointermove", 550, 50);
    assert.equal(h.panel.getAttribute("aria-hidden"), "true");
    h.scroll.scrollLeft = 100000; h.listeners.scroll();
    assert.deepEqual(h.draws, [-100, -100]);
    h.fire("pointermove", 550, 50);
    assert.equal(h.panel.getAttribute("aria-hidden"), "false");
  });
}

test("dense Local worker scene retains a non-interactive SVG paint fallback on Canvas failure", () => {
  const h = mount({ canvasAvailable: false, text: JSON.stringify({ width: 50000, height: 100, bands: [
    { points: [[20, 20], [80, 20], [80, 60], [20, 60]], tooltipText: "fallback" },
  ] }) });
  assert.equal(h.svg.querySelector("g").getAttribute("pointer-events"), "none");
  assert.ok(h.svg.querySelector("polygon"));
  h.fire("pointermove", 50, 40);
  assert.equal(h.panel.textContent, "fallback");
});

test("scoped native Local layout patch preserves panel, toolbar and navigation and binds the mounted plot", () => {
  const h = tooltipFixture(), create = h.create;
  const peer = create("section", { "data-local-view-window": "peer" });
  const panel = create("article", { "data-subview-panel": "1" }), head = create("div"), nav = create("div");
  const old = create("div", { class: "subview-track-layout" }), next = old.cloneNode(true);
  peer.append(panel); panel.append(head, nav, old);
  old.replaceWith = node => { old.remove(); panel.append(node); };
  h.doc.createElement = () => ({ content: { querySelector: selector => selector === ".subview-track-layout" ? next : null } });
  let bound, bindOptions;
  const runtime = createAssemblyDomPatchController({
    renderAssemblySubviewPanel: (_state, _store, options) => { assert.equal(options.layoutOnly, true); return "layout"; },
    bindBandCanvasRuntime: (node, options) => { assert.ok(node.isConnected); bound = node; bindOptions = options; },
  });
  runtime.patchSubviewPanelDom(peer, { localViewRootStore: {}, getState: () => ({}) }, { layoutOnly: true });
  assert.deepEqual(panel.children, [head, nav, next]);
  assert.equal(bound, next);
  assert.equal(bindOptions, undefined);
});

test("provisional zero-width windowed Canvas repaints at scrollLeft=0 once connected with live clientWidth", () => {
  const id = registerBandCanvasScene({ width: 14000, height: 100, kind: "subview-track-pair", bands: [{
    points: [[100, 20], [200, 20], [200, 80], [100, 80]], identityPct: 98,
    tooltipText: "left-edge", hitKey: "left-1", contigId: 1, tone: "primary",
  }] });
  const h = mount({ main: false, script: { "data-track-band-canvas-scene-id": id }, width: 0 });
  assert.equal(h.draws.length, 1);
  h.scroll.clientWidth = 1850;
  h.scroll.scrollLeft = 0;
  syncBandCanvasViewport(h.scroll);
  assert.equal(h.draws.length, 2);
});

for (const mode of ["2-contig", "track-pair", "composition"]) {
  test(`${mode}: worker retains full vector scene at deep zoom without a full-width OffscreenCanvas`, t => {
    const original = globalThis.OffscreenCanvas;
    let allocations = 0;
    globalThis.OffscreenCanvas = class { constructor() { allocations++; } };
    t.after(() => { globalThis.OffscreenCanvas = original; });
    const state = fixture(mode, 1000);
    state.assembly.subviewTrackView = { ...state.assembly.subviewTrackView,
      visibleSpanBp: 96, allowSubViewportScale: true, fullRange: false };
    state.assembly.subviewCompositionViewport = { bpPerPx: 0.08, leftBp: 8000, topPx: 0 };
    const packet = renderSubviewInWorker(state, { widths: { subview: 1200 }, dpr: 2 });
    assert.equal(allocations, 0);
    assert.deepEqual(packet.rasters, []);
    const scene = JSON.parse(packet.skeleton.match(/data-track-band-canvas-scene>(.*?)<\/script>/)[1]);
    assert.ok(scene.width >= 200000);
    assert.equal(scene.bands.length, 1000);
    assert.ok(scene.bands[0].points.every(([x]) => x > 1200));
  });
}
