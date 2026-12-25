import { createAssemblyDomPatchController } from "../dom-patch-runtime.js";
import { test, assert, createState } from "./tabs-semantics-harness.mjs";
import { tooltipFixture } from "../../../__tests__/tooltip-fixture.mjs";
import { __testRenderAssemblyMainTrackSections as render } from "../../assembly-page.js";
import { bindAlignmentTooltips } from "../alignment-tooltip-runtime.js";
import { bindBandCanvasRuntime, readMainTrackBandRecords } from "../band-canvas-runtime.js";
import { patchMainAlignmentAnchors, resolveMainAlignmentContextTarget, toggleMainAlignmentAnchorState } from "../main-alignment-anchors.js";
import { highlightContigSplitAnchor, highlightContigSplitBoundary } from "../contig-split-boundary.js";
import { resolveMainDenseHitFromBands } from "../main-dense-hit-runtime.js";

function stateFor(count, support = false) {
  const hits = Array.from({ length: count }, (_, i) => {
    const start = 10001 + i * 500000;
    return { queryStart: start, queryEnd: start + 19999, ctgStart: start, ctgEnd: start + 19999,
      refStart: start, refEnd: start + 19999, blockLength: 20000, strand: "+", identityPct: 99 - i % 10 };
  });
  const ctg = { assemblyCtgId: 8, name: "alpha", assignedChrName: "Chr01", totalLength: 311028552, anchorStart: 1, hits };
  return createState({ chrCtgs: [ctg], chromosomes: [{ chrName: "Chr01", chrLength: ctg.totalLength, chrOrder: 1 }],
    ...(support ? { supportDatasetId: 22, supportChrCtgs: [{ ...ctg, name: "beta", datasetId: 22 }] } : {}) });
}

function attrs(tag) {
  return Object.fromEntries([...tag.matchAll(/([\w-]+)="([^"]*)"/g)].map(([, k, v]) => [k, v.replaceAll("&quot;", '"')]));
}

function mountDense(h, html, { canvasAvailable = true } = {}) {
  const layout = h.create("div", { class: "assembly-track-layout" });
  const scroll = h.create("div", { class: "assembly-track-scroll", "data-track-role": "primary", "data-main-band-rendering": "dense" });
  const svg = h.create("svg", { class: "assembly-track-svg" }, {}, true);
  const layer = h.create("div", { "data-track-band-canvas-layer": "1", "data-track-band-canvas-scene-kind": "main-track" });
  const scene = h.create("script", attrs(html.match(/<script [^>]*data-track-band-canvas-scene-id[^>]*>/)[0]));
  scene.setAttribute("data-track-band-canvas-scene", "");
  scroll.clientWidth = 1200;
  const canvas = h.create("canvas", { "data-track-band-canvas": "1" });
  canvas.getContext = () => Object.fromEntries(["setTransform", "clearRect", "beginPath", "moveTo", "lineTo", "closePath", "fill", "stroke"].map(k => [k, () => {}]));
  if (!canvasAvailable) canvas.getContext = () => null;
  svg.insertBefore = node => svg.append(node);
  h.host.replaceChildren(layout); layout.append(scroll); scroll.append(layer, svg); layer.append(canvas, scene);
  svg.getScreenCTM = () => ({ a: 1, b: 0, inverse: () => ({}) });
  svg.createSVGPoint = () => ({ matrixTransform() { return this; } });
  const surfaces = [...html.matchAll(/<rect [^>]*data-main-dense-hit-surface="1"[^>]*>/g)].map(([tag]) => {
    const surface = h.create("rect", attrs(tag), {}, true);
    surface.ownerSVGElement = svg;
    surface.style.setProperty = (name, value) => { surface.style[name] = value; };
    surface.style.removeProperty = name => delete surface.style[name];
    svg.append(surface);
    return surface;
  });
  const anchors = h.create("g", { "data-main-dense-active-anchors": "1" }, {}, true);
  svg.append(anchors);
  bindBandCanvasRuntime(layout, { synchronous: true }); bindAlignmentTooltips(layout);
  assert.equal(scroll.classList.contains("is-track-band-canvas-ready"), canvasAvailable);
  const fire = (type, target, extra) => {
    for (const listener of h.windowEvents.get(type) || []) listener({ type, target, ...extra });
    h.fire(type, target, extra);
  };
  return { scroll, svg, anchors, surfaces, fire, bands: readMainTrackBandRecords(scroll) };
}

function edgePoint(band) {
  const [a, , , d] = band.points;
  return { clientX: (a[0] + d[0]) / 2, clientY: (a[1] + d[1]) / 2 };
}

test("sparse narrow Main bands and their transparent anchor strokes share the tooltip before and after layout-only zoom", () => {
  const h = tooltipFixture();
  for (const layoutOnly of [false, true]) {
    const html = render(stateFor(1), { layoutOnly });
    assert.equal(html.includes("data-main-view-header"), !layoutOnly);
    const polygon = attrs(html.match(/<polygon class="track-collinearity-band[^>]*>/)[0]);
    const zones = [...html.matchAll(/<polyline class="subview-anchor-hit-zone"[^>]*>/g)].map(([tag]) => attrs(tag));
    assert.equal(zones.length, 2);
    assert.ok(Number(zones[0]["stroke-width"]) < 6);
    for (const target of [polygon, ...zones]) {
      assert.equal(target["data-subview-band-tooltip"], polygon["data-subview-band-tooltip"]);
      const color = target.style.match(/--alignment-band-fill:([^;]+)/)[1];
      const node = h.create(target === polygon ? "polygon" : "polyline", target, { fill: "transparent", "--alignment-band-fill": color }, true);
      h.fire("pointerover", node);
      assert.match(h.panel.textContent, /alpha.*\nChr01: 10001–30000/);
      assert.notEqual(h.panel.style.background, "#ffffff");
      h.fire("pointerdown", node, { buttons: 1 }); h.fire("pointerup", node);
      h.fire("pointermove", node);
      assert.equal(h.panel.getAttribute("aria-hidden"), "false");
    }
  }
});

test("threshold counts rendered records, preserves sparse JSON and avoids per-hit markup on both Main corridors", () => {
  const sparse = render(stateFor(399));
  assert.equal(sparse.match(/<polygon class="track-collinearity-band/g).length, 399);
  assert.equal(JSON.parse(sparse.match(/data-track-band-canvas-scene>(.*?)<\/script>/)[1]).bands.length, 399);
  const html = render(stateFor(200, true), { layoutOnly: true });
  assert.match(html, /data-main-band-rendering="dense"/);
  assert.doesNotMatch(html, /track-collinearity-band|subview-anchor-hit-zone|data-main-view-header|data-main-anchor-line|"bands":/);
  const h = tooltipFixture(), { surfaces, bands, fire, svg } = mountDense(h, html);
  assert.equal(surfaces.length, 2);
  assert.equal(bands.length, 400);
  assert.ok(bands.every((b, i) => !i || b.identityPct >= bands[i - 1].identityPct));
  for (const role of ["primary", "support"]) {
    const record = bands.find(b => b.trackRole === role && b.queryStart === 10001);
    const point = edgePoint(record);
    const surface = surfaces.find(s => Number(s.attrs.y) < point.clientY && Number(s.attrs.y) + Number(s.attrs.height) > point.clientY);
    fire("pointerover", surface, point);
    assert.match(h.panel.textContent, role === "primary" ? /alpha/ : /beta/);
    assert.equal(surface.getAttribute("data-band-track-role"), role);
    assert.equal(svg.querySelector("[data-main-dense-hover-proxy]").getAttribute("stroke"),
      role === "support" ? "rgba(124, 100, 64, 0.88)" : "rgba(46, 86, 127, 0.88)");
  }
});

test("dense window capture resolves the current hit before the App tooltip; layout replacement and drag release retain one owner", () => {
  const h = tooltipFixture(), state = stateFor(400);
  for (const layoutOnly of [false, true]) {
    if (layoutOnly) state.assembly.trackView.visibleSpanBp = 10000000;
    const { surfaces: [surface], bands, fire, svg } = mountDense(h, render(state, { layoutOnly }));
    assert.equal(h.windowEvents.get("pointermove").length, 1);
    assert.equal(h.events.get("pointermove").length, 1);
    const first = edgePoint(bands.find(b => b.queryStart === 10001));
    fire("pointerover", surface, first);
    assert.match(h.panel.textContent, /Chr01: 10001–30000/);
    assert.notEqual(h.panel.style.background, "#ffffff");
    assert.ok(svg.querySelector('[data-main-dense-hover-proxy="1"]').getAttribute("points"));
    fire("pointerdown", surface, { ...first, buttons: 1 });
    fire("pointermove", surface, { ...first, buttons: 1 });
    assert.equal(h.panel.getAttribute("aria-hidden"), "true");
    fire("pointermove", surface, first); // Release outside the app: no pointerup delivered.
    assert.equal(h.panel.getAttribute("aria-hidden"), "false");
    fire("pointerup", surface, first);
    fire("pointermove", surface, edgePoint(bands.find(b => b.queryStart === 5010001)));
    assert.match(h.panel.textContent, /Chr01: 5010001–5030000/);
    fire("pointermove", surface, { ...first, clientX: -50 });
    assert.equal(surface.hasAttribute("data-subview-band-tooltip"), false);
    assert.equal(h.panel.getAttribute("aria-hidden"), "true");
  }
});

test("dense narrow edge context, active-only anchor patch and split preview use the rendered endpoints", () => {
  const state = stateFor(400), h = tooltipFixture();
  const { surfaces: [surface], bands, fire, anchors, svg } = mountDense(h, render(state));
  const band = bands.find(b => b.queryStart === 10001);
  fire("contextmenu", surface, edgePoint(band));
  const context = resolveMainAlignmentContextTarget(surface);
  assert.equal(context.edge, "left");
  state.assembly = toggleMainAlignmentAnchorState(state.assembly, context);
  patchMainAlignmentAnchors(h.host, state.assembly, { readDenseBands: readMainTrackBandRecords });
  assert.equal(anchors.innerHTML.match(/data-main-anchor-line/g).length, 1);
  assert.ok(anchors.innerHTML.includes(`points="${band.anchors.left}"`));
  const html = render(state, { layoutOnly: true });
  assert.equal(html.match(/data-main-anchor-line/g).length, 1);
  const boundary = { assemblyCtgId: 8, left: 10000, reverse: false };
  const anchor = { assemblyCtgId: 8, cutAfter: 10000, edge: "start", queryStart: 10001, queryEnd: 30000, refBp: 10001 };
  for (const highlight of [() => highlightContigSplitBoundary(h.host, boundary, "left"), () => highlightContigSplitAnchor(h.host, anchor)]) {
    const remove = highlight();
    assert.equal(svg.querySelector(".track-split-preview-line").getAttribute("points"), band.anchors.left);
    remove(); assert.equal(svg.querySelector(".track-split-preview-line"), null);
  }
  state.assembly = toggleMainAlignmentAnchorState(state.assembly, context);
  patchMainAlignmentAnchors(h.host, state.assembly, { readDenseBands: readMainTrackBandRecords });
  assert.equal(anchors.innerHTML, "");
});

test("dense bin lookup honors paint order, skips hidden bands and handles very wide diagonals", () => {
  const points = [[0, 0], [10, 0], [100000010, 100], [100000000, 100]];
  const bands = [{ points }, { points }, { points, hiddenByPrimaryCtg: true }];
  assert.equal(resolveMainDenseHitFromBands(bands, { x: 50000005, y: 50, strokeTolerance: 1 }).index, 1);
});

test("hide patches registered primary bands without hiding a shared surface; unhide rerenders authoritative hits", () => {
  const state = stateFor(400, true), h = tooltipFixture();
  const { surfaces, scroll, bands, fire } = mountDense(h, render(state));
  scroll.dataset = { mainBandRendering: "dense" };
  const group = h.create("g", { "data-track-role": "primary", "data-track-contig-id": "8" }, {}, true);
  group.dataset = { trackContigId: "8" }; scroll.append(group);
  const point = edgePoint(bands.find(b => b.trackRole === "primary"));
  const surface = surfaces.find(s => Number(s.attrs.y) <= point.clientY && Number(s.attrs.y) + Number(s.attrs.height) >= point.clientY);
  fire("pointerover", surface, point);
  surface.dataset = { mainDenseHitSurface: "1", bandContigId: "8" };
  const controller = createAssemblyDomPatchController({ filterPrimaryTrackSelectionCtgIds: ids => ids,
    getAssemblyI18n: () => ({ page: {} }), bindBandCanvasRuntime: host => bindBandCanvasRuntime(host, { synchronous: true }) });
  const store = { getState: () => state };
  assert.equal(controller.patchPrimaryHiddenCtgDom(h.host, store, [8], { changedIds: [8] }), true);
  assert.notEqual(surface.style.display, "none");
  assert.equal(surface.hasAttribute("data-band-contig-id"), false);
  const remaining = readMainTrackBandRecords(scroll);
  assert.equal(remaining.length, 400);
  assert.ok(remaining.every(b => b.trackRole === "support"));
  fire("pointermove", surface, point);
  assert.equal(h.panel.getAttribute("aria-hidden"), "true");
  assert.equal(controller.patchPrimaryHiddenCtgDom(h.host, store, [], { changedIds: [8] }), false);
  assert.equal(mountDense(h, render(state)).bands.length, 800);
});

test("unavailable Canvas preserves dense paint and keeps hit ownership on the corridor", () => {
  const h = tooltipFixture();
  const { svg, surfaces, bands, fire } = mountDense(h, render(stateFor(400)), { canvasAvailable: false });
  const fallback = svg.querySelector("[data-main-band-fallback]");
  assert.equal(fallback.getAttribute("pointer-events"), "none");
  assert.equal(fallback.children.length, 400);
  fire("pointerover", surfaces[0], edgePoint(bands.at(-1)));
  assert.equal(h.panel.getAttribute("aria-hidden"), "false");
});
