import test from "node:test";
import { readFileSync } from "node:fs";
import assert from "node:assert/strict";
import { tooltipFixture } from "../../../__tests__/tooltip-fixture.mjs";
import { restoreSvgTooltipTitles } from "../../../tooltip-export.js";
import { renderFinalPathGraph } from "../final-path-card.js";
import { bindFinalPathDenseHitRuntime } from "../final-path-dense-hit-runtime.js";
import { bindFinalPathGraphDrag } from "../final-path-graph-drag-runtime.js";
import { graphOffsetsByChr } from "../final-path-graph-offsets.js";
import { buildFinalPathReferenceLocatorTupleKey } from "../final-path-reference.js";
import { resolveAlignmentBandStyle, resolveDarkAlignmentBandStyle } from "../alignment-band-style.js";

const attrs = tag => Object.fromEntries([...tag.matchAll(/([\w-]+)="([^"]*)"/g)].map(([, k, v]) => [k, v]));
function fixture(dense, primaryDatasetName = "DS1") {
  const h = tooltipFixture(), listeners = new Map();
  h.host.addEventListener = (type, callback) => listeners.set(type, callback);
  const seg = { segmentId: "seg", type: "ctg", datasetName: "DS1", ctgName: "ctg1", overallLen: 50000,
    start: 1, end: 50000, source: { dataset: "DS1", contig: "ctg1" } };
  const entry = { mode: "segments", chrName: "Chr01", totalLength: 50000, segments: [seg] };
  const state = { session: { projectId: dense ? 3 : 4 }, assembly: { activeTab: "assembly", finalPathViewMode: "graph",
    selectedChrName: entry.chrName, finalPathByChr: { Chr01: entry } } };
  const key = buildFinalPathReferenceLocatorTupleKey({ datasetName: "DS1", contigName: "ctg1", low: 1, high: 50000 });
  const hits = Array.from({ length: dense ? 1000 : 1 }, (_, i) => ({
    hitId: i + 1, sourceSeqId: 10, queryStart: 1001, queryEnd: 2000, queryOffset: 0,
    refStart: 1001, refEnd: 2000, strand: "+", identityPct: !dense || i === 999 ? 98 : 93, alignLength: 12000,
  }));
  const referenceView = { available: true, enabled: true, parentChrName: "Chr01", targetChrName: "Chr01",
    chrLength: 50000, status: "ready", itemsByTupleKey: new Map([[key, { status: "resolved", hits }]]) };
  const create = (tag, markup, computed = {}) => {
    const node = h.create(tag, attrs(markup), computed, true);
    node.dataset = Object.fromEntries(Object.entries(node.attrs).filter(([key]) => key.startsWith("data-"))
      .map(([key, value]) => [key.slice(5).replace(/-(.)/g, (_, c) => c.toUpperCase()), value]));
    node.style.setProperty = (key, value) => { node.style[key] = value; };
    node.style.removeProperty = key => delete node.style[key];
    return node;
  };
  const render = () => {
    const html = renderFinalPathGraph({ escapeHtml: String, escapeAttr: String, controlledTooltips: true,
      primaryDatasetName, finalPathEntry: entry, trackViewportPx: 1000, graphOffsets: graphOffsetsByChr(state).get("Chr01"),
      alignmentTrackView: { alignmentLength: 10000, minIdentityPct: 0 }, referenceView });
    const wrap = h.create("div", { class: "assembly-final-path-svg-wrap" });
    const svg = create("svg", html.match(/<svg[^>]*data-final-path-graph-svg[^>]*>/)[0]);
    svg.setAttribute("data-final-path-graph-svg", "");
    svg.getScreenCTM = () => ({ a: 1, b: 0, c: 0, d: 1, inverse: () => ({}) });
    svg.createSVGPoint = () => ({ matrixTransform() { return this; } });
    const group = create("g", html.match(/<g class="final-path-ref-ribbons[^>]*>/)[0]);
    const segment = create("g", html.match(/<g[^>]*data-final-path-segment-id="seg"[^>]*>/)[0]);
    const bar = create("rect", 'class="track-ctg"', { fill: "rgb(10, 90, 170)" });
    const ribbon = dense ? create("rect", html.match(/<rect class="final-path-dense-hit-surface"[^>]*>/)[0])
      : create("polygon", html.match(/<polygon class="final-path-ref-ribbon[^>]*>/)[0], { fill: resolveAlignmentBandStyle("primary", 98).fill });
    if (dense) for (const [tag] of html.matchAll(/<path [^>]*data-fp-ref-batch="1"[^>]*>/g)) group.append(create("path", tag));
    h.host.replaceChildren(wrap); wrap.append(svg); svg.append(group, segment); segment.append(bar); group.append(ribbon);
    segment.ownerSVGElement = ribbon.ownerSVGElement = svg;
    bindFinalPathDenseHitRuntime(h.host);
    const coords = dense ? group.querySelector("path").getAttribute("d").split(" ")[0].slice(1, -1).split("L")
      : ribbon.getAttribute("points").split(" ");
    const [clientX, clientY] = [0, 1].map(i => coords.reduce((sum, point) => sum + Number(point.split(",")[i]), 0) / 4);
    Object.assign(h, { ribbon, bar, segment, svg, point: { clientX, clientY } });
  };
  bindFinalPathGraphDrag(h.host, { getState: () => state }, { rerender: render });
  render();
  h.send = (type, target, patch = {}) => {
    const event = { type, target, button: 0, buttons: 0, pointerId: 1, preventDefault() {}, ...h.point, ...patch };
    for (const fn of [...(h.windowEvents.get(type) || [])]) fn(event);
    h.fire(type, target, event);
    listeners.get(type)?.(event);
  };
  return h;
}

for (const dense of [false, true]) test(`Final Path ${dense ? "dense" : "sparse"}: bar and Ref tooltips survive drag, cancel, rerender and release suppression`, () => {
  const h = fixture(dense);
  function check() {
    for (const [target, pattern] of [[h.bar, /ctg1/], [h.ribbon, /Identity: 98\.00%/]]) {
      h.send("pointermove", target);
      assert.equal(h.panel.getAttribute("aria-hidden"), "false");
      assert.match(h.panel.textContent, pattern);
      assert.notEqual(h.panel.style.background, "#ffffff");
      h.send("pointerup", target);
      assert.equal(h.panel.getAttribute("aria-hidden"), "true");
      h.send("pointermove", target);
      assert.equal(h.panel.getAttribute("aria-hidden"), "false");
    }
    if (dense) {
      assert.equal(h.ribbon.style["--alignment-band-fill"], resolveAlignmentBandStyle("primary", 98).fill);
      assert.equal(h.ribbon.style["--alignment-band-dark-fill"], resolveDarkAlignmentBandStyle("primary", 98).fill);
      const clone = restoreSvgTooltipTitles(h.svg.cloneNode(true));
      assert.equal(clone.querySelector("[data-final-path-dense-hit-surface]"), null);
      assert.equal(clone.querySelector("[data-fp-ref-scene-id]"), null);
      assert.ok(clone.querySelector("path"));
      assert.ok(h.ribbon.hasAttribute("data-app-tooltip"));
    }
  }
  const original = h.point;
  check();
  for (const cancel of [true, false]) {
    const old = h.svg;
    h.send("pointerdown", h.bar, { buttons: 1 });
    h.send("pointermove", h.ribbon, { buttons: 1, clientX: original.clientX + 180 });
    assert.equal(h.segment.getAttribute("transform"), "translate(180 0)");
    assert.equal(h.panel.getAttribute("aria-hidden"), "true");
    if (dense) assert.equal(h.ribbon.hasAttribute("data-app-tooltip"), false);
    h.send(cancel ? "pointercancel" : "pointerup", h.bar);
    assert.equal(old.hasAttribute("data-fp-segment-drag"), false);
    assert.equal(h.point.clientX, original.clientX + (cancel ? 0 : 90));
    if (!cancel && dense) {
      h.send("pointermove", h.ribbon, original);
      assert.equal(h.ribbon.hasAttribute("data-app-tooltip"), false, "stale coordinates must miss");
    }
    check();
  }
  assert.equal(h.events.get("pointermove").length, 1);
  assert.equal(h.windowEvents.get("pointermove").length, dense ? 1 : 0);
});

test("Final Path sparse ribbons use Main hover strokes for both themes, including direct Ref", () => {
  assert.equal(fixture(false).ribbon.className, "final-path-ref-ribbon");
  assert.equal(fixture(false, "DS2").ribbon.className, "final-path-ref-ribbon is-companion");
  const css = readFileSync(new URL("../../../../styles/final-path.css", import.meta.url), "utf8");
  const rules = new Map();
  for (const [, selectors, body] of css.matchAll(/([^{}]+)\{([^{}]*)\}/g)) {
    for (const selector of selectors.split(",")) rules.set(selector.trim(), body);
  }
  for (const theme of ["", ':root[data-theme="dark"] ']) {
    const ribbon = theme + ".final-path-ref-ribbon";
    const hover = rules.get(`${ribbon}:hover`);
    assert.match(hover, /stroke-width:\s*2;/);
    assert.match(hover, /vector-effect:\s*non-scaling-stroke;/);
    for (const variant of ["", ".is-direct-ref", ".is-companion"]) {
      const rule = rules.get(`${ribbon}${variant}:hover`);
      const color = variant === ".is-companion" ? "rgba(124, 100, 64, 0.88)" : "rgba(46, 86, 127, 0.88)";
      assert.ok(rule.includes(`stroke: ${color};`));
      assert.doesNotMatch(rule, /brightness/);
    }
  }
  assert.match(rules.get('[data-fp-segment-drag] [data-final-path-dense-hover-proxy="1"]'), /display:\s*none/);
});

for (const companion of [false, true]) test(`Final Path dense ${companion ? "companion" : "primary"} outline stays in the ribbon layer and out of exports`, () => {
  const h = fixture(true, companion ? "DS2" : "DS1");
  const layer = h.ribbon.parentElement;
  let insertions = 0;
  h.ribbon.insertAdjacentElement = (position, node) => {
    assert.equal(position, "afterend");
    insertions++;
    layer.append(node);
  };
  h.send("pointerover", h.ribbon);
  const proxy = h.svg.querySelector("[data-final-path-dense-hover-proxy]");
  assert.equal(layer.children.at(-2), h.ribbon);
  assert.equal(layer.children.at(-1), proxy);
  assert.equal(proxy.classList.contains("is-companion"), companion);
  assert.equal(proxy.getAttribute("stroke"), companion ? "rgba(124, 100, 64, 0.88)" : "rgba(46, 86, 127, 0.88)");
  assert.equal(proxy.getAttribute("stroke-width"), "2");
  assert.equal(proxy.getAttribute("fill"), "none");
  assert.equal(proxy.getAttribute("pointer-events"), "none");
  assert.equal(proxy.getAttribute("aria-hidden"), "true");
  const points = proxy.getAttribute("points");
  assert.equal(points.split(" ").length, 4);
  const clone = restoreSvgTooltipTitles(h.svg.cloneNode(true));
  assert.equal(clone.querySelector("[data-final-path-dense-hover-proxy]"), null);
  for (const type of ["pointerout", "pointerdown"]) {
    h.send(type, h.ribbon);
    assert.equal(proxy.style.display, "none");
    assert.equal(proxy.getAttribute("points"), "");
    h.send("pointermove", h.ribbon);
    assert.equal(proxy.style.display, "");
    assert.equal(proxy.getAttribute("points"), points);
  }
  h.svg.setAttribute("data-fp-segment-drag", "1");
  h.send("pointermove", h.ribbon);
  assert.equal(proxy.style.display, "none");
  assert.equal(proxy.getAttribute("points"), "");
  assert.equal(insertions, 1);
});
