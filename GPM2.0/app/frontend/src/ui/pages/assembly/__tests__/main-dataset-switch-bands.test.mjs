import { test, assert, bindAssemblyPage, createState, createStore } from "./tabs-semantics-harness.mjs";
import { tooltipFixture } from "../../../__tests__/tooltip-fixture.mjs";
import { assemblyPageSession, resetAssemblyPageSession } from "../page-session.js";
import { buildMainTrackViewportKey } from "../scroll-position-state.js";
import { readMainTrackBandRecords } from "../band-canvas-runtime.js";
import { TRACK_BAND_CANVAS_BOUND } from "../band-canvas-scene.js";

// Mount only the pieces used by the in-place patch and the raster/viewport binders.
// The template must retain the renderer's real scene ID (dense) or JSON (sparse).
function mountSwitch(field, scrollLeft) {
  const { doc, host } = tooltipFixture();
  const create = doc.createElement;
  const node = (className = "", attrs = {}, el = create("div")) => {
    const listeners = new Map();
    el.addEventListener = (type, fn) => listeners.set(type, [...(listeners.get(type) || []), fn]);
    el.dispatchEvent = event => Promise.all((listeners.get(event.type) || []).map(fn => fn(event)));
    el.classList.toggle = (name, active) => active ? el.classList.add(name) : el.classList.remove(name);
    Object.assign(el, { className, dataset: {} });
    Object.assign(el.attrs, attrs);
    const matches = el.matches.bind(el);
    el.matches = selector => selector.startsWith("#") ? selector === `#${el.id}`
      : matches(selector.replace(":not(.subview-track-layout)", ""));
    el.replaceWith = next => { const parent = el.parentElement; el.remove(); parent.append(next); };
    return el;
  };
  const root = node("", {}, host);
  const layout = node("assembly-track-layout"), card = node("assembly-track-unified");
  const members = node("assembly-members-panel");
  const support = field === "supportDatasetId";
  const labels = value => {
    const column = node("", { "data-main-track-labels": "" });
    column.insertBefore = child => column.append(child);
    const row = node(), picker = node("is-track-picker is-open", { "data-track-combo-field": field });
    const select = node("", {}, create("select"));
    select.id = support ? "assembly-support-dataset-id" : "assembly-primary-dataset-id";
    select.value = value;
    const option = node("", { "data-support-dataset-option": "33" });
    option.dataset.supportDatasetOption = "33";
    picker.append(node("", { "data-track-combo-toggle": "" }), select, option);
    row.append(picker);
    column.append(row);
    return column;
  };

  const previous = node("assembly-track-scroll", { "data-track-role": "primary" });
  Object.assign(previous, { clientWidth: 1200, scrollLeft, dataset: { trackRole: "primary" } });
  layout.append(labels(support ? "22" : "11"), previous);
  card.append(layout, members);
  root.append(card);
  const picker = layout.querySelector(".is-track-picker");
  // The picker dispatches change synchronously, but the dataset loader and patch are async.
  const select = picker.querySelector("select");
  const dispatch = select.dispatchEvent;
  let changed;
  select.dispatchEvent = event => { changed = dispatch(event); };
  const choose = async () => {
    await picker.querySelector("[data-support-dataset-option]").dispatchEvent(new Event("click"));
    await changed;
  };

  const fills = [];
  const context = {
    setTransform() {}, clearRect() { fills.length = 0; }, beginPath() {}, lineTo() {}, closePath() {}, stroke() {},
    moveTo(x, y) { this.start = { x, y }; },
    fill() { fills.push(this.start); },
  };
  doc.createElement = tag => tag !== "template" ? create(tag) : {
    content: node(),
    set innerHTML(html) {
      const scene = html.match(/<script [^>]*data-track-band-canvas-scene([^>]*)>(.*?)<\/script>/s);
      if (!scene) {
        assert.match(html, /assembly-members-panel/);
        this.content.append(node("assembly-members-panel"));
        return;
      }
      const unified = node("assembly-track-unified"), next = node("assembly-track-layout");
      const scroll = node("assembly-track-scroll", { "data-track-role": "primary" });
      scroll.clientWidth = 1200; scroll.dataset.trackRole = "primary";
      const layer = node("track-band-canvas-layer", { "data-track-band-canvas-layer": "1" });
      const script = node("", { "data-track-band-canvas-scene": "" });
      script.dataset.trackBandCanvasSceneId = scene[1].match(/-id="(\d+)"/)?.[1];
      script.textContent = scene[2];
      const canvas = node("", { "data-track-band-canvas": "1" });
      canvas.getContext = () => context;
      layer.append(canvas, script);
      scroll.append(layer);
      next.append(labels("33"), scroll);
      unified.append(next);
      this.content.append(unified);
    },
  };
  return { root, layout, members, picker, previous, choose, fills };
}

function switchState(dense, fullRange) {
  const hits = Array.from({ length: dense ? 220 : 4 }, (_, i) => {
    const start = 20_000_001 + i * 500_000, end = start + 59_999;
    return { queryStart: start, queryEnd: end, ctgStart: start, ctgEnd: end, refStart: start, refEnd: end,
      blockLength: 60000, strand: "+", identityPct: 98 };
  });
  const ctg = datasetId => ({ datasetId, assemblyCtgId: datasetId, assignedChrName: "Chr01", name: `ctg${datasetId}`,
    totalLength: 311_028_552, anchorStart: 1, hits });
  const state = createState({
    initializer: { existingProjects: [{ projectId: 7, primaryDatasetId: 11, supportDatasetIds: [22, 33] }] },
    chromosomes: [{ chrName: "Chr01", chrLength: ctg(11).totalLength, chrOrder: 1 }], chrCtgs: [ctg(11)], selectedCtgId: 11,
    supportDatasetId: 22, supportChrCtgs: [ctg(22)],
  });
  Object.assign(state.assembly.trackView, { fullRange, minTickUnitKb: 1000 });
  return { state, ctg, hits };
}

for (const field of ["supportDatasetId", "primaryTrackDatasetId"]) {
  for (const dense of [false, true]) for (const fullRange of [false, true]) {
    test(`Main ${field} change paints both corridors without a drag (${dense ? "dense" : "sparse"}, ${fullRange ? "full" : "windowed"})`, async t => {
      const scrollLeft = fullRange ? 0 : 2200;
      const h = mountSwitch(field, scrollLeft);
      const { state, ctg, hits } = switchState(dense, fullRange);
      state.assembly.trackScrollState = { viewportKey: buildMainTrackViewportKey(state), scrollLeft };
      const store = createStore(state), frames = [];
      const { window, requestAnimationFrame } = globalThis;
      t.after(() => { resetAssemblyPageSession(); Object.assign(globalThis, { window, requestAnimationFrame }); });
      const invoke = async (command, args) => ({ items: command === "list_chr_view_ctgs" ? [ctg(args.datasetId)] : [] });
      globalThis.window = { __TAURI__: { core: { invoke } } };
      globalThis.requestAnimationFrame = callback => frames.push(callback);

      bindAssemblyPage(h.root, store, { scope: "main" });
      await h.choose();
      for (const frame of frames.splice(0)) frame();

      const assembly = store.getState().assembly;
      assert.equal(assembly[field], 33);
      const changedCtgs = field === "supportDatasetId" ? assembly.supportChrCtgs : assembly.chrCtgs;
      assert.equal(changedCtgs[0].datasetId, 33);
      assert.equal(h.root.querySelector(".assembly-track-layout"), h.layout);
      assert.equal(h.layout.querySelector(".is-track-picker.is-open"), h.picker);
      assert.equal(h.members.isConnected, false);

      const scroll = h.layout.querySelector(".assembly-track-scroll");
      assert.notEqual(scroll, h.previous);
      assert.equal(scroll.scrollLeft, scrollLeft);
      assert.equal(readMainTrackBandRecords(scroll).length, hits.length * 2);
      assert.ok(scroll.classList.contains("is-track-band-canvas-ready"));
      const bound = scroll.querySelector(".track-band-canvas-layer")[TRACK_BAND_CANVAS_BOUND];
      assert.equal(Boolean(bound.registeredId), dense);
      assert.equal(bound.paintedBounds.windowed, !fullRange);
      assert.equal(assemblyPageSession.suppressNextTrackAutoFocus, false);
      const left = scrollLeft + bound.paintedScene.viewBoxMinX - bound.paintedBounds.left;
      const visible = h.fills.filter(({ x }) => x >= left && x < left + scroll.clientWidth);
      assert.equal(new Set(visible.map(({ y }) => y)).size, 2, "support and primary fills must both be drawn");
    });
  }
}
