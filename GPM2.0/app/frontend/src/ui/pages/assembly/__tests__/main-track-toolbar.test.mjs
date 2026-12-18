import { renderAssemblyNavigation, buildAssemblyNavigationModel } from "../../../shell/assembly-navigation.js";
import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync, existsSync } from "node:fs";
import { renderAssemblyPage, createState, readStylesheetTree } from "./tabs-semantics-harness.mjs";
import { resolveAnchoredPanelRect, placeAnchoredPanel, clearAnchoredPanelPlacement } from "../anchored-panel-placement.js";
import { ALIGNMENT_TOOLBAR_SELECTOR, bindMainTrackToolbarPopups } from "../main-track-toolbar-runtime.js";
import { MAIN_TRACK_TITLE_LAYOUT_EVENT } from "../main-track-title-layout-runtime.js";

// Parse the isolated header, not a mock of its intended hierarchy.
function parseHeader(html) {
  const start = html.lastIndexOf("<div", html.indexOf("data-main-view-header"));
  const text = html.slice(start);
  const root = { children: [] }, stack = [root];
  for (const tag of text.matchAll(/<\/?([\w-]+)\b([^>]*?)>/g)) {
    if (tag[0].startsWith("</")) { stack.pop(); if (stack.length === 1) break; continue; }
    const attrs = Object.fromEntries([...tag[2].matchAll(/([\w-]+)(?:="([^"]*)")?/g)].map(m => [m[1], m[2] ?? ""]));
    const node = { name: tag[1], attrs, children: [] }; stack.at(-1).children.push(node);
    if (!["input", "br", "hr", "img"].includes(node.name) && !tag[0].endsWith("/>")) stack.push(node);
  }
  return root.children[0];
}

for (const locale of ["zh", "en"]) test(`main toolbar contains parameters only after chromosome navigation moves to the shell (${locale})`, () => {
  const entry = { chrName: "Chr01", mode: "segments", segments: [], grtDisplayAvailable: true };
  const html = renderAssemblyPage({ ...createState({ initializer: {
    datasets: [{ datasetId: 11, name: "primary" }, { datasetId: 22, name: "A very long auxiliary dataset name" }],
    existingProjects: [{ projectId: 7, primaryDatasetId: 11, supportDatasetIds: [22], phasedAssemblyEnabled: true }],
  }, assembly: { supportDatasetId: 22, finalPathByChr: { Chr01: entry },
    grtProjectView: { recipe: { finalPathSchemaVersion: "2" }, baselineFinalPathByChr: { Chr01: entry } } } }), locale });
  const header = parseHeader(html);
  assert.equal(header.children[0].name, "div");
  const toolbar = header.children[0];
  assert.equal(header.children.length, 1);
  assert.doesNotMatch(JSON.stringify(header), /data-support-dataset-option|assembly-(?:support|primary)-dataset-id/);
  const labels = html.split("data-main-track-labels")[1].split('class="assembly-track-scroll"')[0];
  assert.equal((labels.match(/data-support-dataset-label=/g) || []).length, 2);
  assert.ok(labels.includes(locale === "zh" ? 'data-support-dataset-label="上轨数据集"' : 'data-support-dataset-label="Top dataset"'));
  assert.ok(labels.includes(locale === "zh" ? 'data-support-dataset-label="下轨数据集"' : 'data-support-dataset-label="Bottom dataset"'));
  assert.ok(Object.hasOwn(toolbar.attrs, "data-main-track-toolbar"));
  assert.deepEqual(toolbar.children.map(node => node.attrs["data-toolbar-group"]), ["display", "filter", "edit"]);
  const contents = toolbar.children.map(group => group.children.find(node => Object.hasOwn(node.attrs, "data-toolbar-group-content")));
  assert.ok(contents[0].children.flatMap(node => node.attrs.class === "assembly-toolbar-group-start" ? node.children : [node]).some(node => node.attrs["data-grt-result-controls"] === "main"));
  assert.ok(contents[2].children.flatMap(node => node.attrs.class === "assembly-toolbar-group-start" ? node.children : [node]).some(node => node.attrs["data-create-phased-track"]));
  assert.ok(contents[2].children.flatMap(node => node.attrs.class === "assembly-toolbar-group-start" ? node.children : [node]).some(node => node.attrs.class === "main-view-history-controls"));
  assert.doesNotMatch(html, /chr-strip|>Main View<|>主视图</);
  assert.doesNotMatch(html, /id="assembly-chr-picker-toggle"/);
  assert.doesNotMatch(html, /data-members-card-toggle="1"/);
  assert.doesNotMatch(html, /data-main-track-control-layout|data-main-track-quick-actions|assembly-track-panel-quick-actions/);
});

test("CSS flows Main and Local fields through bounded, breakable groups", () => {
  const css = readStylesheetTree(new URL("../../../../styles/assembly.css", import.meta.url));
  assert.match(css, /\.assembly-track-panel-head\[data-main-view-header\],\s*\.subview-panel-head\s*\{[^}]*flex-wrap: nowrap;[^}]*align-items: flex-start;[^}]*justify-content: flex-start;/);
  assert.match(css, /:is\(\.assembly-track-panel-head\[data-main-view-header\], \.subview-panel-head\) > \.assembly-view-title\s*\{[^}]*flex: none;[^}]*white-space: nowrap;/);
  const grouped = readFileSync(new URL("../../../../styles/assembly-toolbar.css", import.meta.url), "utf8");
  assert.match(grouped, /display: flex;[\s\S]*flex-wrap: wrap;[\s\S]*container-type: inline-size;/);
  assert.match(grouped, /column-gap: clamp\(12px, 2\.4cqw, 36px\)/);
  assert.match(grouped, /--toolbar-group-size: 32px;/);
  assert.match(grouped, /--toolbar-control-size: 26px;/);
  assert.match(grouped, /\.assembly-toolbar-group,[\s\S]*display: inline-flex;[\s\S]*border: 0;[\s\S]*background: var\(--surface-subtle/);
  assert.match(grouped, /\.assembly-track-panel-head\[data-main-view-header\]\s*\{[^}]*background: transparent;[^}]*border: 0;/);
  assert.match(grouped, /\.grt-result-controls:has\(\[data-grt-result-toggle\]:checked\) \.grt-result-layer-trigger/);
  assert.match(grouped, /\.assembly-toolbar-group-label\s*\{[^}]*font-size: 11px;[^}]*font-weight: 600;/);
  assert.match(grouped, /\.assembly-split-field\s*\{[^}]*display: inline-flex;/);
  assert.doesNotMatch(grouped, /data-toolbar-compact|data-toolbar-group-open/);
  assert.match(css, /\.assembly-main-scope-title\s*\{[^}]*flex: 0 1 auto;[^}]*min-width: 0;[^}]*max-width: min\(36ch, 50%\);/);
  assert.match(css, /\.assembly-members-panel-inline\s*\{[^}]*margin-inline-end: auto;/);
  assert.doesNotMatch(css, /data-main-track-control-layout|assembly-track-panel-quick-actions/);
  assert.equal(existsSync(new URL("../main-track-control-layout-runtime.js", import.meta.url)), false);
  const runtime = readFileSync(new URL("../main-track-toolbar-runtime.js", import.meta.url), "utf8");
  assert.doesNotMatch(runtime, /ResizeObserver|getComputedStyle|setState|appendChild|replaceWith|bindToolbarGroups|toolbar-groups-runtime/);
});

test("popup rectangles clamp to narrow viewports and open above a low toolbar", () => {
  for (const viewportWidth of [120, 320, 500, 1000]) {
    const rect = resolveAnchoredPanelRect({ anchor: { left: viewportWidth - 80, right: viewportWidth - 10, top: 400, bottom: 430 },
      width: 240, height: 200, viewportWidth, viewportHeight: 480 });
    assert.ok(rect.left >= 0 && rect.left + rect.width <= viewportWidth);
    assert.equal(rect.upward, true);
    assert.equal(rect.top, 196);
    assert.ok(rect.top + Math.min(200, rect.maxHeight) <= 480);
  }
  assert.equal(resolveAnchoredPanelRect({ anchor: { top: 500, bottom: 520, left: 30, right: 60 },
    width: 100, height: 100, viewportWidth: 300, viewportHeight: 480 }), null);
});

function popupFixture() {
  const events = new Map(), windows = new Map(), win = { innerWidth: 800, innerHeight: 500,
    addEventListener: (type, fn) => windows.set(type, fn) };
  let left = 100, reads = 0, open = false;
  const anchor = { ownerDocument: { defaultView: win }, getBoundingClientRect() {
    reads++; return { left, right: left + 86, width: 86, top: 40, bottom: 70 }; },
    querySelector: () => panel };
  const panel = { style: {}, scrollHeight: 200, getBoundingClientRect: () => ({ width: 240, height: 200 }) };
  const host = { closest() { return this; }, querySelector: () => ({}),
    querySelectorAll(selector) { return selector.includes(".is-open") && open ? [anchor] : []; },
    ownerDocument: { defaultView: win }, addEventListener: (type, fn) => events.set(type, fn) };
  return { host, panel, anchor, win, events, windows, setLeft: value => { left = value; },
    setOpen: value => { open = value; }, reads: () => reads };
}

test("popup tracking is bounded and resizing closed controls never measures/reorders the toolbar", () => {
  const f = popupFixture(); bindMainTrackToolbarPopups(f.host); bindMainTrackToolbarPopups(f.host);
  assert.equal(f.events.size, 5); assert.equal(f.windows.size, 2);
  for (let i = 0; i < 30; i++) { f.windows.get("resize")(); f.events.get(MAIN_TRACK_TITLE_LAYOUT_EVENT)(); }
  assert.equal(f.reads(), 0);
  f.setOpen(true); f.windows.get("resize")();
  assert.equal(f.panel.style.position, "fixed"); assert.equal(f.panel.style.left, "100px");
  f.setLeft(20); f.events.get("scroll")();
  assert.equal(f.panel.style.left, "20px");
});

test("fixed popup sizing recovers after shrinking and clearing only removes placement styles", () => {
  const f = popupFixture(); f.panel.style.color = "red";
  placeAnchoredPanel(f.anchor, f.panel);
  f.win.innerWidth = 160; f.setLeft(20); placeAnchoredPanel(f.anchor, f.panel);
  assert.equal(f.panel.style.width, "144px");
  f.win.innerWidth = 800; placeAnchoredPanel(f.anchor, f.panel);
  assert.equal(f.panel.style.width, "240px");
  clearAnchoredPanelPlacement(f.panel);
  assert.equal(f.panel.style.position, ""); assert.equal(f.panel.style.width, "");
  assert.equal(f.panel.style.color, "red");
});

test("upward popovers measure the reflowed narrow grid before choosing their top", () => {
  const win = { innerWidth: 320, innerHeight: 480 };
  const anchor = { ownerDocument: { defaultView: win }, getBoundingClientRect: () => ({ left: 10, right: 180, top: 400, bottom: 430 }) };
  const panel = { style: {}, getBoundingClientRect() { return { width: this.style.width ? Number.parseFloat(this.style.width) : 720, height: this.style.width ? 360 : 140 }; },
    get scrollHeight() { return this.style.width ? 360 : 140; } };
  const result = placeAnchoredPanel(anchor, panel, { preferredWidth: 720, matchAnchorWidth: false });
  assert.equal(result.upward, true); assert.equal(result.width, 304);
  assert.equal(result.top, 36); assert.equal(result.top + 360, 396);
});

test("both parameter bars share fixed popup placement and local-only hosts can bind", () => {
  assert.equal(ALIGNMENT_TOOLBAR_SELECTOR, ":is([data-main-track-toolbar], [data-subview-toolbar], [data-main-track-labels])");
  const f = popupFixture();
  f.host.querySelector = selector => {
    assert.equal(selector, ALIGNMENT_TOOLBAR_SELECTOR);
    return {}; // A Local View parameter bar, even without a Main View bar.
  };
  const queried = [];
  const queryAll = f.host.querySelectorAll;
  f.host.querySelectorAll = selector => { queried.push(selector); return queryAll(selector); };
  bindMainTrackToolbarPopups(f.host);
  f.setOpen(true);
  f.events.get("scroll")();
  assert.equal(f.panel.style.position, "fixed");
  assert.ok(queried.every(selector => selector === ":is([data-main-track-toolbar], [data-subview-toolbar]) [data-track-combo-field]" || selector.startsWith(`${ALIGNMENT_TOOLBAR_SELECTOR} `)));
  const bindings = readFileSync(new URL("../bindings.js", import.meta.url), "utf8");
  assert.equal(bindings.match(/comboNode\.closest\?\.\(ALIGNMENT_TOOLBAR_SELECTOR\)/g)?.length, 2);
});

test("tooltip-only Local View help has no disclosure popup placement binding", () => {
  const f = popupFixture(), queried = [];
  f.host.querySelectorAll = selector => { queried.push(selector); return []; };
  bindMainTrackToolbarPopups(f.host);
  f.events.get("toggle")();
  assert.ok(queried.length > 0);
  assert.ok(queried.every(selector => !selector.includes("subview-panel-help")));
});

for (const locale of ["zh", "en"]) for (const mode of ["loaded", "loading", "empty", "unplaced"]) {
  test(`scope controls occur only in the shell for ${mode} (${locale})`, () => {
    const chrName = mode === "unplaced" ? "unplaced" : "Chromosome_with_a_very_long_name.1";
    const state = { ...createState({ assembly: { selectedChrName: chrName,
      loading: mode === "loading", chromosomes: mode === "empty" ? [] : [{ chrName, chrLength: 10000, ctgCount: 0, placedBp: 0 }],
    } }), locale };
    const html = renderAssemblyPage(state), header = parseHeader(html);
    assert.equal(header.children.length, 1);
    assert.ok(header.children[0].children.every(node => node.attrs["data-assembly-popup"] !== "members"));
    assert.doesNotMatch(html, /id="assembly-chr-picker-toggle"/);
    assert.doesNotMatch(html, /data-members-card-toggle="1"/);
    assert.doesNotMatch(html, /chr-strip|>Main View<|>主视图</);
    const navigation = renderAssemblyNavigation(state);
    assert.equal(navigation.match(/id="assembly-chromosome-select"/g)?.length, 1);
    assert.ok(mode === "empty" || navigation.includes(chrName));
    if (mode === "loading") {
      assert.doesNotMatch(html, /data-track-contig-id=/);
    }
    if (mode === "empty") assert.equal(buildAssemblyNavigationModel(state).chromosomes[0].disabled, true);
  });
}


test("shell chromosome choices preserve names, counts, lengths and selected state", () => {
  const state = createState({ assembly: { chrPickerOpen: true } });
  const model = buildAssemblyNavigationModel(state);
  assert.ok(model.chromosomes.some(item => item.selected));
  for (const option of model.chromosomes.filter(item => !item.disabled)) assert.match(option.description, /\d+ Contigs · [\d,.]+ Mb/);
  assert.doesNotMatch(renderAssemblyPage(state), /id="assembly-chr-picker-toggle"/);
});
