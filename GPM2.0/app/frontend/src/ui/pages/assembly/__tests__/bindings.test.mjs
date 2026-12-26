import { __test as projectExportTest } from "../../project-export-page.js";
import { createScopePopoverFixture, withPopoverClock } from "./scope-popover-fixture.mjs";
import test from "node:test";
import assert from "node:assert/strict";

import { bindAssemblyPage as bindAssemblyPageImpl } from "../bindings.js";
import { createSupportDatasetController } from "../support-dataset-controller.js";

function createState() {
  return {
    session: {
      workspacePath: "/tmp/workspace",
      projectId: 7,
    },
    assembly: {
      loading: false,
      activeTab: "assembly",
      chromosomes: [],
      membersCardCollapsed: true,
      trackView: {
        minTickUnitKb: 10000,
        maxTickCount: 10,
        alignmentLength: 1000,
        mapq: 0,
      },
      subviewTrackView: {
        supportDsCtgLen: 0,
        minTickUnitKb: 10000,
        maxTickCount: 10,
        alignmentLength: 10000,
        mapq: 0,
      },
    },
  };
}

function createStore(initialState) {
  let state = initialState;
  return {
    getState() {
      return state;
    },
    setState(nextState) {
      state = nextState;
    },
  };
}

function createBindingDeps(overrides = {}) {
  const deps = Object.fromEntries([
    "appendFinalPathRow",
    "applySupportDatasetSelection",
    "bindBandCanvasRuntime",
    "cancelSubviewPairwiseEvidence",
    "bindAssemblyActionFeedbackDismiss",
    "bindAssemblyContextMenu",
    "bindCtgActions",
    "bindDeletedMemberChipBoxSelection",
    "bindFinalPathExport",
    "bindFinalPathGraphDrag",
    "bindSeqActions",
    "bindStickyCtgLabels",
    "bindSubviewBandTooltips",
    "bindSubviewRulerRuntime",
    "bindSubviewTrackContigDrag",
    "bindTrackBoxSelection",
    "bindTrackContigDrag",
    "bindTrackScrollSync",
    "bindTrackSelectionHotkeys",
    "bindTrackViewportResize",
    "handleNewSequenceRowAction",
    "handleSubviewCandidateRemoval",
    "handleSubviewClear",
    "handleSubviewHistoryReset",
    "handleSubviewHistoryRestoreRollback",
    "handleSubviewHistoryRollback",
    "handleSubviewSwapTrackOrder",
    "handleSubviewTrackSelectionRemoval",
    "handleTrackSubviewCandidateSelection",
    "handleTrackSubviewTrackSelection",
    "loadAssemblyView",
    "loadNewSequencesTab",
    "markNextTrackAutoFocusSuppressed",
    "persistMainTrackViewState",
    "rememberTrackViewportAnchor",
    "normalizeTrackFocusMode",
    "rerender",
    "resolveTrackContigClickAction",
    "removeFinalPathRow",
    "restoreFinalPathFromGrtBaseline",
    "runCtgSearch",
    "selectChromosome",
    "selectCtg",
    "setAssemblyActionFeedback",
    "shouldSuppressTrackContigClick",
    "syncSupportDatasetSelection",
    "togglePrimaryTrackSelection",
    "moveFinalPathRow",
    "updateFinalPathRow",
    "updateDeletedCtgSelection",
  ].map((name) => [name, () => {}]));
  return {
    ...deps,
    syncSupportDatasetSelection: () => ({ changed: false, supportDatasetId: null }),
    ...overrides,
  };
}

test("marker toggles persist independently without replacing track geometry or scrolling", () => {
  const state = createState();
  state.assembly.chromosomes = [{ chrName: "Chr01" }];
  const store = createStore(state);
  const panel = { dataset: {}, scrollLeft: 317 };
  const panels = [panel, { dataset: {}, scrollLeft: 90 }, { dataset: {}, scrollLeft: 12 }];
  const peers = [{ checked: true }, { checked: true }];
  const handlers = {};
  let listenerCount = 0;
  const inputs = ["showTelomeres", "showCentromeres"].map((field) => ({
    dataset: { trackMarkerVisibility: field }, checked: false,
    closest: () => panel,
    addEventListener: (_type, handler) => { handlers[field] = handler; listenerCount += 1; },
  }));
  const saved = [];
  const host = {
    querySelector: () => null,
    querySelectorAll: (selector) => selector === "[data-track-marker-visibility]" ? inputs
      : selector.includes(".assembly-final-path-svg") ? panels : selector.includes('="showTelomeres"') ? peers : [],
    addEventListener() {},
  };
  const deps = createBindingDeps({
    persistMainTrackViewState: () => { saved.push({ ...store.getState().assembly.trackView }); },
    rerender: () => assert.fail("marker visibility must not redraw the track"),
  });
  bindAssemblyPageImpl(host, store, deps);
  bindAssemblyPageImpl(host, store, deps);
  assert.equal(listenerCount, 2);
  handlers.showTelomeres();
  assert.equal(saved[0].showTelomeres, false);
  assert.equal(saved[0].showCentromeres, true);
  handlers.showCentromeres();
  assert.equal(saved[1].showCentromeres, false);
  assert.equal(saved[1].showTelomeres, false);
  assert.equal(panel.dataset.showTelomeres, "false");
  assert.equal(panel.dataset.showCentromeres, "false");
  assert.deepEqual(panels.map(p=>p.scrollLeft),[317,90,12]);
  assert.ok(panels.every(p=>p.dataset.showTelomeres === "false" && p.dataset.showCentromeres === "false"));
  assert.ok(peers.every(p=>p.checked === false));
});

test("bindings dispatch Subview clear and history actions", () => {
  const listeners = new Map();
  const actions = [
    "clear-composition",
    "history-rollback",
    "history-restore-rollback",
    "history-reset",
  ];
  const targets = actions.map((action) => ({
    dataset: { subviewAction: action },
    addEventListener(type, handler) {
      listeners.set(action, { type, handler });
    },
  }));
  const host = {
    querySelector() {
      return null;
    },
    querySelectorAll(selector) {
      return selector === "[data-subview-action]" ? targets : [];
    },
    addEventListener() {},
  };
  const calls = [];
  const deps = createBindingDeps({
    handleSubviewClear() {
      calls.push("clear");
    },
    handleSubviewHistoryRollback() {
      calls.push("rollback");
    },
    handleSubviewHistoryRestoreRollback() {
      calls.push("restore-rollback");
    },
    handleSubviewHistoryReset() {
      calls.push("reset");
    },
  });

  bindAssemblyPageImpl(host, createStore(createState()), deps);
  actions.forEach((action) => listeners.get(action)?.handler({ preventDefault() {} }));

  assert.deepEqual(calls, ["clear", "rollback", "restore-rollback", "reset"]);
});

test("bindings create phased track from the main track toolbar", async () => {
  let clickHandler = null;
  const createButton = {
    disabled: false,
    addEventListener(type, handler) {
      if (type === "click") {
        clickHandler = handler;
      }
    },
  };
  const host = {
    querySelector(selector) {
      return selector === "[data-create-phased-track='1']" ? createButton : null;
    },
    querySelectorAll() {
      return [];
    },
    addEventListener() {},
  };
  const store = createStore(createState());
  let createCalls = 0;
  const deps = createBindingDeps({
    createPhasedChrTrack() {
      createCalls += 1;
    },
  });

  bindAssemblyPageImpl(host, store, deps);
  assert.equal(typeof clickHandler, "function");

  await clickHandler({ preventDefault() {} });

  assert.equal(createCalls, 1);
});

test("bindings dispatch current Final Path LGZ baseline restore", async () => {
  const listeners = new Map();
  const restoreTarget = {
    dataset: { finalPathRestoreGrtBaseline: "Chr01" },
    disabled: false,
    addEventListener(type, handler) {
      listeners.set(type, handler);
    },
  };
  const host = {
    querySelector() {
      return null;
    },
    querySelectorAll(selector) {
      return selector === "[data-final-path-restore-grt-baseline]" ? [restoreTarget] : [];
    },
    addEventListener() {},
  };
  const calls = [];
  const deps = createBindingDeps({
    restoreFinalPathFromGrtBaseline(_host, _store, payload) {
      calls.push(payload);
    },
  });

  bindAssemblyPageImpl(host, createStore(createState()), deps);
  await listeners.get("click")?.({ preventDefault() {} });

  assert.deepEqual(calls, [{ targetChrName: "Chr01" }]);
});

test("LGZ result bindings toggle only the selected main-view scope", () => {
  const listeners = new Map();
  const layerListeners = new Map();
  const toggle = {
    checked: true,
    dataset: { grtResultToggle: "main" },
    addEventListener(type, handler) {
      listeners.set(type, handler);
    },
  };
  const layerToggle = {
    checked: false,
    dataset: {
      grtResultLayer: "alignmentEvidence",
      grtResultLayerScope: "main",
    },
    addEventListener(type, handler) {
      layerListeners.set(type, handler);
    },
  };
  const resultCard = { dataset: { grtResultSceneVisible: "1" } };
  const host = {
    querySelector(selector) {
      return selector === '[data-grt-result-card="main"]' ? resultCard : null;
    },
    querySelectorAll(selector) {
      if (selector === "[data-grt-result-toggle]") return [toggle];
      if (selector === "[data-grt-result-layer]") return [layerToggle];
      return [];
    },
    addEventListener() {},
  };
  const segment = {
    segmentId: "seg-1",
    type: "ctg",
    datasetName: "primary",
    ctgName: "ctg1",
    originId: "ctg1",
    overallLen: 100,
    start: 1,
    end: 100,
    source: { dataset: "primary", contig: "ctg1", start: 1, end: 100, orientation: "+" },
  };
  const entry = { mode: "segments", chrName: "Chr01", segments: [segment] };
  const state = createState();
  state.assembly.selectedChrName = "Chr01";
  state.assembly.isChrPhased = false;
  state.assembly.finalPathByChr = { Chr01: structuredClone(entry) };
  state.assembly.grtProjectView = {
    recipe: { finalPathSchemaVersion: "2" },
    baselineFinalPathByChr: {
      Chr01: { ...entry, grtDisplayAvailable: true },
    },
  };
  state.assembly.grtResultDisplayByChr = { Chr01: { main: false, subview: false } };
  const store = createStore(state);
  let rerenders = 0;

  bindAssemblyPageImpl(host, store, createBindingDeps({
    rerender() {
      rerenders += 1;
    },
  }));
  listeners.get("change")?.();

  assert.deepEqual(
    store.getState().assembly.grtResultDisplayByChr.Chr01,
    {
      main: true,
      subview: false,
      mainLayers: { resultPath: true, alignmentEvidence: true },
      subviewLayers: { resultPath: true, alignmentEvidence: true },
    },
  );
  assert.equal(store.getState().assembly.grtResultToast, null);
  assert.equal(rerenders, 1);

  layerListeners.get("change")?.();
  assert.deepEqual(
    store.getState().assembly.grtResultDisplayByChr.Chr01.mainLayers,
    { resultPath: true, alignmentEvidence: false },
  );
  assert.deepEqual(
    store.getState().assembly.grtResultDisplayByChr.Chr01.subviewLayers,
    { resultPath: true, alignmentEvidence: true },
  );
  assert.equal(rerenders, 2);
});

test("Subview LGZ result binding shows each empty-result toast for exactly three seconds", () => {
  const listeners = new Map();
  const toggle = {
    checked: true,
    dataset: { grtResultToggle: "subview" },
    addEventListener(type, handler) {
      listeners.set(type, handler);
    },
  };
  const resultPanel = {
    dataset: { grtResultSceneVisible: "0" },
    querySelector() {
      return null;
    },
  };
  const resultCard = {
    closest() {
      return resultPanel;
    },
  };
  const host = {
    querySelector(selector) {
      return selector === '[data-grt-result-card="subview"]' ? resultCard : null;
    },
    querySelectorAll(selector) {
      return selector === "[data-grt-result-toggle]" ? [toggle] : [];
    },
    addEventListener() {},
  };
  const segment = {
    segmentId: "seg-1",
    type: "ctg",
    datasetName: "primary",
    ctgName: "ctg1",
    originId: "ctg1",
    overallLen: 100,
    start: 1,
    end: 100,
    source: { dataset: "primary", contig: "ctg1", start: 1, end: 100, orientation: "+" },
  };
  const entry = { mode: "segments", chrName: "Chr01", segments: [segment] };
  const state = createState();
  state.assembly.selectedChrName = "Chr01";
  state.assembly.isChrPhased = false;
  state.assembly.finalPathByChr = { Chr01: structuredClone(entry) };
  state.assembly.grtProjectView = {
    recipe: { finalPathSchemaVersion: "2" },
    baselineFinalPathByChr: { Chr01: { ...entry, grtDisplayAvailable: true } },
  };
  state.assembly.grtResultDisplayByChr = {};
  const store = createStore(state);
  let timeoutCallback = null;
  let timeoutDelay = null;
  let rerenders = 0;

  bindAssemblyPageImpl(host, store, createBindingDeps({
    rerender() {
      rerenders += 1;
    },
    timerApi: {
      clearTimeout() {},
      setTimeout(callback, delay) {
        timeoutCallback = callback;
        timeoutDelay = delay;
        return 41;
      },
    },
  }));
  listeners.get("change")?.();

  assert.equal(timeoutDelay, 3000);
  assert.equal(store.getState().assembly.grtResultToast.scope, "subview");
  assert.equal(rerenders, 2);

  timeoutCallback?.();
  assert.equal(store.getState().assembly.grtResultToast, null);
  assert.equal(rerenders, 3);
});

function createGrtSwitchHarness(scope = "subview") {
  const listeners = new Map();
  const layerListeners = new Map();
  const toggle = {
    checked: true,
    dataset: { grtResultToggle: scope },
    addEventListener(type, handler) {
      listeners.set(type, handler);
    },
  };
  const layerToggle = {
    checked: false,
    dataset: { grtResultLayer: "resultPath", grtResultLayerScope: scope },
    addEventListener(type, handler) {
      layerListeners.set(type, handler);
    },
  };
  const resultCard = { dataset: { grtResultSceneVisible: "1" } };
  const host = {
    querySelector(selector) {
      return selector === `[data-grt-result-card="${scope}"]` ? resultCard : null;
    },
    querySelectorAll(selector) {
      if (selector === "[data-grt-result-toggle]") return [toggle];
      if (selector === "[data-grt-result-layer]") return [layerToggle];
      return [];
    },
    addEventListener() {},
  };
  const segment = {
    segmentId: "seg-1",
    type: "ctg",
    datasetName: "primary",
    ctgName: "ctg1",
    originId: "ctg1",
    overallLen: 100,
    start: 1,
    end: 100,
    source: { dataset: "primary", contig: "ctg1", start: 1, end: 100, orientation: "+" },
  };
  const entry = { mode: "segments", chrName: "Chr01", segments: [segment] };
  const state = createState();
  state.assembly.selectedChrName = "Chr01";
  state.assembly.isChrPhased = false;
  state.assembly.finalPathByChr = { Chr01: structuredClone(entry) };
  state.assembly.grtProjectView = {
    recipe: { finalPathSchemaVersion: "2" },
    baselineFinalPathByChr: { Chr01: { ...entry, grtDisplayAvailable: true } },
  };
  state.assembly.grtResultDisplayByChr = {};
  return { host, listeners, layerListeners, state, store: createStore(state) };
}

test("LGZ result switches patch overlay layers in place instead of rebuilding the view", () => {
  const harness = createGrtSwitchHarness("subview");
  const patchedScopes = [];
  let rerenders = 0;
  bindAssemblyPageImpl(
    harness.host,
    harness.store,
    createBindingDeps({
      patchGrtResultOverlays(_host, _store, scope) {
        patchedScopes.push(scope);
        return true;
      },
      rerender() {
        rerenders += 1;
      },
    }),
  );

  harness.listeners.get("change")?.();
  harness.layerListeners.get("change")?.();

  // Toggling only repaints the LGZ layers, so the plot keeps its scroll state.
  assert.deepEqual(patchedScopes, ["subview", "subview"]);
  assert.equal(rerenders, 0);
});

test("LGZ result switches fall back to a rerender when overlay patching cannot apply", () => {
  const harness = createGrtSwitchHarness("subview");
  const patchedScopes = [];
  let rerenders = 0;
  bindAssemblyPageImpl(
    harness.host,
    harness.store,
    createBindingDeps({
      patchGrtResultOverlays(_host, _store, scope) {
        patchedScopes.push(scope);
        return false;
      },
      rerender() {
        rerenders += 1;
      },
    }),
  );

  harness.listeners.get("change")?.();
  harness.layerListeners.get("change")?.();

  assert.deepEqual(patchedScopes, ["subview", "subview"]);
  assert.equal(rerenders, 2);
});

test("Final Path view switches use the card refresh boundary", async () => {
  const listeners = new Map();
  const tableButton = {
    dataset: { finalPathViewMode: "table" },
    addEventListener(type, handler) {
      listeners.set(type, handler);
    },
  };
  const host = {
    querySelector() {
      return null;
    },
    querySelectorAll(selector) {
      return selector === "button[data-final-path-view-mode]" ? [tableButton] : [];
    },
    addEventListener() {},
  };
  const state = createState();
  state.assembly.finalPathViewMode = "graph";
  const store = createStore(state);
  let fullRerenders = 0;
  let cardRerenders = 0;
  let persistCalls = 0;
  const deps = createBindingDeps({
    rerender() {
      fullRerenders += 1;
    },
    rerenderFinalPathCard() {
      cardRerenders += 1;
    },
    async persistMainTrackViewState() {
      persistCalls += 1;
    },
  });

  bindAssemblyPageImpl(host, store, deps);
  await listeners.get("click")?.({ preventDefault() {} });

  assert.equal(store.getState().assembly.finalPathViewMode, "table");
  assert.equal(cardRerenders, 1);
  assert.equal(fullRerenders, 0);
  assert.equal(persistCalls, 1);
});

test("partial Final Path binding preserves unrelated page lifecycle state", () => {
  const host = {
    querySelector() {
      return null;
    },
    querySelectorAll() {
      return [];
    },
    addEventListener() {},
  };
  const store = createStore(createState());
  let supportSyncCalls = 0;
  let viewportResizeCalls = 0;
  let hotkeyCalls = 0;
  const scrollScopes = [];
  const deps = createBindingDeps({
    syncSupportDatasetSelection() {
      supportSyncCalls += 1;
      return { changed: false, supportDatasetId: null };
    },
    bindTrackViewportResize() {
      viewportResizeCalls += 1;
    },
    bindTrackSelectionHotkeys() {
      hotkeyCalls += 1;
    },
    bindTrackScrollSync(_host, _store, options) {
      scrollScopes.push(options?.scope);
      return false;
    },
  });

  bindAssemblyPageImpl(host, store, deps, { scope: "final-path" });

  assert.equal(supportSyncCalls, 0);
  assert.equal(viewportResizeCalls, 0);
  assert.equal(hotkeyCalls, 0);
  assert.deepEqual(scrollScopes, ["final-path"]);
});

test("support ds ctg len rules dialog only closes from X and confirms dirty drafts", async () => {
  const makeButton = () => {
    const listeners = new Map();
    return {
      listeners,
      addEventListener(type, handler) {
        listeners.set(type, handler);
      },
    };
  };
  const closeButton = makeButton();
  const saveButton = makeButton();
  const resetButton = makeButton();
  const addButton = makeButton();
  const overlayListeners = new Map();
  const rowInputs = {
    startMb: { value: "0" },
    endMb: { value: "10" },
    supportDsCtgLen: { value: "100000" },
  };
  const row = {
    querySelector(selector) {
      const match = selector.match(/data-support-ds-rule-field='([^']+)'/);
      return match ? rowInputs[match[1]] : null;
    },
  };
  const dialog = {
    dataset: {
      supportDsCtgLenRulesChrLength: "10000000",
      supportDsCtgLenRulesDeleteLabel: "删除",
      supportDsCtgLenRulesBaseline: JSON.stringify([
        { startMb: "0", endMb: "10", supportDsCtgLen: "100000" },
      ]),
      supportDsCtgLenRulesUnsavedMessage: "修改尚未保存，确定关闭并放弃修改吗？",
    },
    ownerDocument: {
      createElement() {
        return { dataset: {}, innerHTML: "" };
      },
    },
    querySelector(selector) {
      if (selector === "[data-support-ds-ctg-len-rules-close]") {
        return closeButton;
      }
      if (selector === "[data-support-ds-ctg-len-rules-save]") {
        return saveButton;
      }
      if (selector === "[data-support-ds-ctg-len-rules-reset]") {
        return resetButton;
      }
      if (selector === "[data-support-ds-ctg-len-rules-add]") {
        return addButton;
      }
      if (selector === "[data-support-ds-ctg-len-rules-body]") {
        return { appendChild() {} };
      }
      return null;
    },
    querySelectorAll(selector) {
      return selector === "[data-support-ds-ctg-len-rules-row]" ? [row] : [];
    },
    addEventListener() {},
  };
  const overlay = {
    addEventListener(type, handler) {
      overlayListeners.set(type, handler);
    },
  };
  const host = {
    querySelector(selector) {
      if (selector === "[data-support-ds-ctg-len-rules-dialog]") {
        return dialog;
      }
      if (selector === "[data-support-ds-ctg-len-rules-overlay]") {
        return overlay;
      }
      return null;
    },
    querySelectorAll() {
      return [];
    },
    addEventListener() {},
  };
  const baseState = createState();
  const store = createStore({
    ...baseState,
    assembly: {
      ...baseState.assembly,
      selectedChrName: "Chr01",
      chromosomes: [{ chrName: "Chr01", chrLength: 10_000_000 }],
      supportDsCtgLenRulesDialogOpen: true,
      supportDsCtgLenRulesByChr: {},
      trackView: {
        minTickUnitKb: 10000,
        maxTickCount: 10,
        alignmentLength: 1000,
        mapq: 0,
        supportDsCtgLen: 0,
      },
    },
  });
  let rerenderCount = 0;
  let persistCount = 0;
  const confirms = [];
  const deps = createBindingDeps({
    rerenderAssemblyMainTab() {
      rerenderCount += 1;
    },
    async persistMainTrackViewState() {
      persistCount += 1;
    },
    async requestAssemblyConfirm(_host, _store, message) {
      confirms.push(message);
      return confirms.length > 1;
    },
  });
  const originalConfirm = globalThis.confirm;
  globalThis.confirm = () => {
    throw new Error("native confirm should not be used");
  };

  try {
    bindAssemblyPageImpl(host, store, deps);
    assert.equal(overlayListeners.size, 0);

    rowInputs.supportDsCtgLen.value = "200000";
    await saveButton.listeners.get("click")?.({ preventDefault() {} });
    assert.equal(store.getState().assembly.supportDsCtgLenRulesDialogOpen, true);
    assert.equal(persistCount, 1);
    assert.equal(rerenderCount, 1);

    await resetButton.listeners.get("click")?.({ preventDefault() {} });
    assert.equal(store.getState().assembly.supportDsCtgLenRulesDialogOpen, true);
    assert.equal(persistCount, 2);
    assert.equal(rerenderCount, 2);

    rowInputs.supportDsCtgLen.value = "300000";
    await closeButton.listeners.get("click")?.({ preventDefault() {} });
    assert.equal(store.getState().assembly.supportDsCtgLenRulesDialogOpen, true);
    assert.deepEqual(confirms, ["修改尚未保存，确定关闭并放弃修改吗？"]);

    await closeButton.listeners.get("click")?.({ preventDefault() {} });
    assert.equal(store.getState().assembly.supportDsCtgLenRulesDialogOpen, false);
    assert.equal(confirms.length, 2);
  } finally {
    globalThis.confirm = originalConfirm;
  }
});

test("bindings keep project export jump chromosome when loading an empty assembly cache", () => {
  const host = {
    querySelector() {
      return null;
    },
    querySelectorAll() {
      return [];
    },
    addEventListener() {},
  };
  const store = createStore({
    ...createState(),
    assembly: {
      ...createState().assembly,
      selectedChrName: "2",
      projectExportScrollToBottom: true,
    },
  });
  const calls = [];
  const deps = createBindingDeps({
    loadAssemblyView(_host, _store, options) {
      calls.push(options);
    },
  });

  bindAssemblyPageImpl(host, store, deps);

  assert.deepEqual(calls, [
    { keepCurrentChr: true, keepCurrentCtg: false },
  ]);
});

test("automatic support reconciliation waits for project hydration and skips loading rebinds", () => {
  for (const [chromosomes, loading, error = ""] of [
    [[], false], [[], true], [[], false, "load failed"],
    [[{ chrName: "Chr01" }], true], [[{ chrName: "Chr01" }], false],
  ]) {
    const state = createState();
    state.assembly = { ...state.assembly, chromosomes, loading, error };
    const store = createStore(state);
    let syncCalls = 0;
    let selectionCalls = 0;
    let loads = 0;
    bindAssemblyPageImpl({ querySelector: () => null, querySelectorAll: () => [], addEventListener() {} },
      store, createBindingDeps({
        syncSupportDatasetSelection() {
          syncCalls += 1;
          return { changed: true, supportDatasetId: 2 };
        },
        applySupportDatasetSelection() { selectionCalls += 1; },
        loadAssemblyView() { loads += 1; },
      }));
    const hydrated = chromosomes.length > 0 && !loading;
    assert.equal(syncCalls, hydrated ? 1 : 0);
    assert.equal(selectionCalls, hydrated ? 1 : 0);
    assert.equal(loads, chromosomes.length === 0 && !loading && !error ? 1 : 0);
  }
});

test("failed initial assembly load waits for an explicit retry", async () => {
  const listeners = new Map();
  const retryButton = {
    addEventListener(type, handler) {
      listeners.set(type, handler);
    },
  };
  const host = {
    querySelector(selector) {
      return selector === "[data-assembly-load-retry='1']" ? retryButton : null;
    },
    querySelectorAll() {
      return [];
    },
    addEventListener() {},
  };
  const state = createState();
  state.assembly = {
    ...state.assembly,
    chromosomes: [],
    loading: false,
    error: "workspace missing project.sqlite",
  };
  const store = createStore(state);
  const calls = [];

  bindAssemblyPageImpl(host, store, createBindingDeps({
    async loadAssemblyView(_host, _store, options) {
      calls.push(options);
    },
  }));

  assert.deepEqual(calls, []);
  let prevented = false;
  await listeners.get("click")?.({ preventDefault() { prevented = true; } });
  assert.equal(prevented, true);
  assert.deepEqual(calls, [{ keepCurrentChr: false, keepCurrentCtg: false }]);
});

test("cold project entry loads saved support and offsets before any support-selection persistence", async () => {
  const persistedOffsets = [{ trackRole: "primary", assemblyCtgId: 9, offsetBp: -123.45 }];
  const persisted = { supportDatasetId: 3, trackDragOffsets: persistedOffsets };
  const state = createState();
  state.assembly = { ...state.assembly, supportDatasetId: null, trackDragOffsets: [] };
  const store = createStore(state);
  const host = { querySelector: () => null, querySelectorAll: () => [], addEventListener() {} };
  const writes = [];
  const pending = [];
  let loads = 0;
  let deps;
  const controller = createSupportDatasetController({
    session: {},
    getSupportDatasetOptions: () => [{ datasetId: 2 }, { datasetId: 3 }],
    buildClearedSubviewState: () => ({ summary: null }),
    rerender: () => bindAssemblyPageImpl(host, store, deps),
    async loadSupportChrCtgs() { return []; },
    async persistProjectAssemblyViewState(payload) {
      writes.push(payload);
      Object.assign(persisted, payload);
    },
  });
  deps = createBindingDeps({
    ...controller,
    applySupportDatasetSelection(...args) {
      const result = controller.applySupportDatasetSelection(...args);
      pending.push(result);
      return result;
    },
    loadAssemblyView() {
      loads += 1;
      const current = store.getState();
      store.setState({ ...current, assembly: {
        ...current.assembly, ...persisted, chromosomes: [{ chrName: "Chr01" }],
        selectedChrName: "Chr01", loading: false,
      } });
      bindAssemblyPageImpl(host, store, deps);
    },
  });
  bindAssemblyPageImpl(host, store, deps);
  await Promise.all(pending);
  assert.equal(loads, 1);
  assert.equal(writes.length, 0, "entering a project must not overwrite it with empty view defaults");
  assert.equal(store.getState().assembly.supportDatasetId, 3);
  assert.deepEqual(persisted.trackDragOffsets, persistedOffsets);

  await controller.applySupportDatasetSelection(host, store, 2);
  assert.equal(writes.length, 1, "explicit support changes still persist after loading");
  assert.equal(persisted.supportDatasetId, 2);
  assert.deepEqual(persisted.trackDragOffsets, persistedOffsets);
});

test("bindings close the chromosome picker 400ms after leaving, without rerendering", () => {
  withPopoverClock(timers => {
    const f = createScopePopoverFixture();
    const store = createStore({ ...createState(), assembly: { ...createState().assembly, chrPickerOpen: true } });
    let rerenderCount = 0;
    bindAssemblyPageImpl(f.host, store, createBindingDeps({ rerender: () => rerenderCount++ }));
    f.emit("pointerout", f.triggers.chromosomes, { relatedTarget: null });
    assert.equal(timers.size, 1);
    const [timer] = timers.values(); assert.equal(timer.delay, 400);
    assert.equal(store.getState().assembly.chrPickerOpen, true);
    timer.fn();
    assert.equal(store.getState().assembly.chrPickerOpen, false);
    assert.equal(f.panels.chromosomes.hidden, true);
    assert.equal(rerenderCount, 0);
  });
});

test("bindings cancel chromosome auto-close on reentry across the trigger/panel", () => {
  withPopoverClock(timers => {
    const f = createScopePopoverFixture(), store = createStore({ ...createState(), assembly: { ...createState().assembly, chrPickerOpen: true } });
    bindAssemblyPageImpl(f.host, store, createBindingDeps({ rerender() { throw Error("no redraw"); } }));
    f.emit("pointerout", f.triggers.chromosomes, { relatedTarget: null }); assert.equal(timers.size, 1);
    f.emit("pointerover", f.child("chromosomes")); assert.equal(timers.size, 0);
    assert.equal(store.getState().assembly.chrPickerOpen, true);
  });
});

test("bindings keep the final-path add button visible after appending a table row", async () => {
  const addListeners = new Map();
  let addButtonRect = {
    top: 960,
    bottom: 984,
    height: 24,
  };
  const addButton = {
    getBoundingClientRect() {
      return addButtonRect;
    },
    addEventListener(type, handler) {
      addListeners.set(type, handler);
    },
  };
  const finalPathList = {
    scrollTop: 0,
    clientHeight: 120,
    scrollHeight: 520,
  };
  const host = {
    querySelector(selector) {
      if (selector === "[data-final-path-card-list]") {
        return finalPathList;
      }
      if (selector === "[data-final-path-add-row]") {
        return addButton;
      }
      return null;
    },
    querySelectorAll(selector) {
      if (selector === "[data-final-path-add-row]") {
        return [addButton];
      }
      return [];
    },
    addEventListener() {},
  };
  const store = createStore(createState());
  const deps = createBindingDeps({
    appendFinalPathRow: async () => {
      finalPathList.scrollHeight = 780;
      addButtonRect = {
        top: 1110,
        bottom: 1134,
        height: 24,
      };
    },
  });

  const originalWindow = globalThis.window;
  const scrollCalls = [];
  globalThis.window = {
    innerHeight: 1000,
    scrollBy(options) {
      scrollCalls.push(options);
    },
    addEventListener() {},
    removeEventListener() {},
    setTimeout,
    clearTimeout,
    print() {},
  };

  try {
    bindAssemblyPageImpl(host, store, deps);
    await addListeners.get("click")?.({
      preventDefault() {},
    });
  } finally {
    globalThis.window = originalWindow;
  }

  assert.equal(finalPathList.scrollTop, 780);
  assert.deepEqual(scrollCalls, [{ left: 0, top: 150, behavior: "auto" }]);
});

test("bindings wire final path graph drag alongside the existing table drag runtime", () => {
  const host = {
    querySelector() {
      return null;
    },
    querySelectorAll() {
      return [];
    },
    addEventListener() {},
  };
  const store = createStore(createState());
  let graphDragBound = 0;
  let graphDragRerender = null;
  const rerenderFinalPathCard = () => {};
  const deps = createBindingDeps({
    bindFinalPathGraphDrag(_host, _store, options) {
      graphDragBound += 1;
      graphDragRerender = options?.rerender;
    },
    rerenderFinalPathCard,
  });

  bindAssemblyPageImpl(host, store, deps);

  assert.equal(graphDragBound, 1);
  assert.equal(graphDragRerender, rerenderFinalPathCard);
});

test("bindings wire final path export alongside the existing final path runtimes", () => {
  const host = {
    querySelector() {
      return null;
    },
    querySelectorAll() {
      return [];
    },
    addEventListener() {},
  };
  const store = createStore(createState());
  let exportBound = 0;
  const deps = createBindingDeps({
    bindFinalPathExport() {
      exportBound += 1;
    },
  });

  bindAssemblyPageImpl(host, store, deps);

  assert.equal(exportBound, 1);
});

test("bindings order band canvas, subview tooltip, and virtual ruler runtimes", () => {
  const host = {
    querySelector() {
      return null;
    },
    querySelectorAll() {
      return [];
    },
    addEventListener() {},
  };
  const store = createStore(createState());
  const calls = [];
  const deps = createBindingDeps({
    bindBandCanvasRuntime() {
      calls.push("canvas");
    },
    bindSubviewBandTooltips() {
      calls.push("tooltips");
    },
    bindSubviewRulerRuntime() {
      calls.push("ruler");
    },
  });

  bindAssemblyPageImpl(host, store, deps);

  assert.deepEqual(calls.slice(0, 2), ["canvas", "tooltips"]);
  assert.equal(calls.at(-1), "ruler");
});

test("ordinary track contig clicks do not load details, alter state or rerender", async () => {
  const listenerMap = new Map();
  const trackTarget = {
    dataset: {
      trackContigId: "30",
      trackRole: "support",
    },
    addEventListener(type, handler) {
      listenerMap.set(type, handler);
    },
  };
  const host = {
    querySelector() {
      return null;
    },
    querySelectorAll(selector) {
      if (selector === "[data-track-contig-id][data-track-role]") {
        return [trackTarget];
      }
      return [];
    },
    addEventListener() {},
  };
  const store = createStore(createState());
  const stateBeforeClick = store.getState();
  const selectCalls = [];
  let suppressCount = 0;
  const deps = createBindingDeps({
    markNextTrackAutoFocusSuppressed() {
      suppressCount += 1;
    },
    resolveTrackContigClickAction() {
      assert.fail("ordinary clicks must not dispatch selection actions");
    },
    rerender() {
      assert.fail("ordinary clicks must not rerender");
    },
    async selectCtg(_host, _store, contigId, options) {
      selectCalls.push({ contigId, options });
    },
  });
  const prevented = [];

  bindAssemblyPageImpl(host, store, deps);
  await listenerMap.get("click")?.({
    ctrlKey: false,
    metaKey: false,
    preventDefault() {
      prevented.push(true);
    },
  });

  assert.deepEqual(selectCalls, []);
  assert.equal(store.getState(), stateBeforeClick);
  assert.equal(suppressCount, 0);
  assert.equal(prevented.length, 0);
});

test("quiet member selection never rewinds user scrolling performed while details load", async () => {
  const listenerMap = new Map();
  let currentRegion = {
    scrollTop: 184,
    scrollLeft: 12,
  };
  const chipButton = {
    dataset: {
      assemblyCtgId: "18",
      trackFocusMode: "start",
    },
    addEventListener(type, handler) {
      listenerMap.set(type, handler);
    },
    closest(selector) {
      if (selector === ".assembly-member-chip-region") {
        return currentRegion;
      }
      return null;
    },
  };
  const host = {
    querySelector(selector) {
      if (selector === ".assembly-member-chip-region") {
        return currentRegion;
      }
      return null;
    },
    querySelectorAll(selector) {
      if (selector === "[data-assembly-ctg-id]") {
        return [chipButton];
      }
      return [];
    },
    addEventListener() {},
  };
  const store = createStore(createState());
  let release; const pending = new Promise(resolve => { release = resolve; });
  const deps = createBindingDeps({
    normalizeTrackFocusMode(value) {
      return value;
    },
    async selectCtg(_host, _store, _id, options) {
      assert.equal(options.quiet, true); await pending;
    },
    updateDeletedCtgSelection() {},
  });

  bindAssemblyPageImpl(host, store, deps);
  const selecting = listenerMap.get("click")?.({
    ctrlKey: false,
    metaKey: false,
    preventDefault() {},
  });

  currentRegion.scrollTop = 260; release(); await selecting;
  assert.equal(currentRegion.scrollTop, 260);
  assert.equal(currentRegion.scrollLeft, 12);
});

test("bindings toggle and persist members openness without replacing the mounted panel", () => {
  const f = createScopePopoverFixture(), store = createStore(createState());
  const persistCalls = [];
  bindAssemblyPageImpl(f.host, store, createBindingDeps({
    rerender() { throw Error("a toggle must not rebuild the page"); },
    persistMainTrackViewState: async (_host, currentStore) => persistCalls.push(currentStore.getState().assembly.membersCardCollapsed),
  }));
  f.emit("click", f.triggers.members);
  assert.equal(store.getState().assembly.membersCardCollapsed, false);
  assert.equal(f.panels.members.hidden, false);
  assert.equal(f.panels.members.scrollTop, 75);
  assert.deepEqual(persistCalls, [false]);
});

test("typing main alignment length then entering subview-ctg commits the latest main-track value first", async () => {
  const alignmentInputListeners = new Map();
  const trackTargetListeners = new Map();
  const alignmentInput = {
    value: "100000",
    closest() {
      return null;
    },
    focus() {},
    addEventListener(type, handler) {
      alignmentInputListeners.set(type, handler);
    },
    setAttribute() {},
  };
  const trackTarget = {
    dataset: {
      trackRole: "primary",
      trackContigId: "2",
    },
    addEventListener(type, handler) {
      trackTargetListeners.set(type, handler);
    },
  };
  const host = {
    querySelector(selector) {
      if (selector === "#assembly-track-alignment-length") {
        return alignmentInput;
      }
      return null;
    },
    querySelectorAll(selector) {
      if (selector === "[data-track-contig-id][data-track-role]") {
        return [trackTarget];
      }
      return [];
    },
    addEventListener() {},
  };
  const store = createStore({
    ...createState(),
    initializer: {
      datasets: [
        { datasetId: 11, name: "hifiasm", label: "hifiasm" },
        { datasetId: 22, name: "flye", label: "flye" },
      ],
      existingProjects: [{ projectId: 7, primaryDatasetId: 11, supportDatasetIds: [22] }],
    },
    assembly: {
      ...createState().assembly,
      supportDatasetId: 22,
      trackView: {
        minTickUnitKb: 10000,
        maxTickCount: 10,
        alignmentLength: 10000,
        mapq: 0,
      },
      subviewTrackView: {
        supportDsCtgLen: 0,
        minTickUnitKb: 10000,
        maxTickCount: 10,
        alignmentLength: 10000,
        mapq: 0,
      },
      chrCtgs: [
        { assemblyCtgId: 2, name: "ctg-alpha", anchorStart: 100 },
      ],
      supportChrCtgs: [
        { assemblyCtgId: 30, name: "support-ctg", totalLength: 15000, anchorStart: 320 },
      ],
      subview: {
        mode: "2-contig",
        selectedAContigId: 30,
        selectedARole: "support",
        selectedBContigId: null,
        selectedBRole: "",
        message: "",
        error: "",
        summary: null,
      },
    },
  });
  let persistCalls = 0;
  const deps = createBindingDeps({
    resolveTrackContigClickAction() {
      return {
        type: "select-subview-candidate",
        trackRole: "primary",
        contigId: 2,
      };
    },
    handleTrackSubviewCandidateSelection(_host, currentStore) {
      const currentState = currentStore.getState();
      currentStore.setState({
        ...currentState,
        assembly: {
          ...currentState.assembly,
          subviewTrackView: {
            ...currentState.assembly.subviewTrackView,
            alignmentLength: currentState.assembly.trackView.alignmentLength,
          },
        },
      });
    },
    async persistMainTrackViewState() {
      persistCalls += 1;
    },
  });
  const originalWindow = globalThis.window;
  globalThis.window = {
    addEventListener() {},
    removeEventListener() {},
    setTimeout,
    clearTimeout,
    print() {},
  };

  try {
    bindAssemblyPageImpl(host, store, deps);
    alignmentInputListeners.get("blur")?.();
    await trackTargetListeners.get("click")?.({
      ctrlKey: true,
      metaKey: false,
      preventDefault() {},
    });
    await new Promise((resolve) => setTimeout(resolve, 0));
  } finally {
    globalThis.window = originalWindow;
  }

  assert.equal(store.getState().assembly.trackView.alignmentLength, 100000);
  assert.equal(store.getState().assembly.subviewTrackView.alignmentLength, 100000);
  assert.ok(persistCalls >= 1);
});

test("typing main alignment length then entering subview-track commits the latest main-track value first", async () => {
  const alignmentInputListeners = new Map();
  const trackLabelListeners = new Map();
  const alignmentInput = {
    value: "100000",
    closest() {
      return null;
    },
    focus() {},
    addEventListener(type, handler) {
      alignmentInputListeners.set(type, handler);
    },
    setAttribute() {},
  };
  const trackLabel = {
    dataset: {
      trackLabelRole: "primary",
      trackLabelSource: "mother",
      trackLabelDatasetId: "",
      trackLabelIsMirror: "0",
    },
    addEventListener(type, handler) {
      trackLabelListeners.set(type, handler);
    },
  };
  const host = {
    querySelector(selector) {
      if (selector === "#assembly-track-alignment-length") {
        return alignmentInput;
      }
      return null;
    },
    querySelectorAll(selector) {
      if (selector === "[data-track-label-role][data-track-label-selectable='1']") {
        return [trackLabel];
      }
      return [];
    },
    addEventListener() {},
  };
  const baseState = createState();
  const store = createStore({
    ...baseState,
    assembly: {
      ...baseState.assembly,
      trackView: {
        minTickUnitKb: 10000,
        maxTickCount: 10,
        alignmentLength: 10000,
        mapq: 0,
      },
      subviewTrackView: {
        supportDsCtgLen: 0,
        minTickUnitKb: 10000,
        maxTickCount: 10,
        alignmentLength: 10000,
        mapq: 0,
      },
      subview: {
        ...baseState.assembly.subview,
        selectedTrackSelections: [
          { role: "support", source: "mother", datasetId: 22, isMirror: false },
        ],
        selectedTrackARole: "support",
        selectedTrackBRole: "",
        summary: null,
      },
    },
  });
  let persistCalls = 0;
  const deps = createBindingDeps({
    handleTrackSubviewTrackSelection(_host, currentStore, payload) {
      assert.equal(payload.trackRole, "primary");
      const currentState = currentStore.getState();
      currentStore.setState({
        ...currentState,
        assembly: {
          ...currentState.assembly,
          subviewTrackView: {
            ...currentState.assembly.subviewTrackView,
            alignmentLength: currentState.assembly.trackView.alignmentLength,
          },
        },
      });
    },
    async persistMainTrackViewState() {
      persistCalls += 1;
    },
  });
  const originalWindow = globalThis.window;
  globalThis.window = {
    addEventListener() {},
    removeEventListener() {},
    setTimeout,
    clearTimeout,
    print() {},
  };

  try {
    bindAssemblyPageImpl(host, store, deps);
    alignmentInputListeners.get("blur")?.();
    trackLabelListeners.get("click")?.({
      preventDefault() {},
    });
    await new Promise((resolve) => setTimeout(resolve, 0));
  } finally {
    globalThis.window = originalWindow;
  }

  assert.equal(store.getState().assembly.trackView.alignmentLength, 100000);
  assert.equal(store.getState().assembly.subviewTrackView.alignmentLength, 100000);
  assert.ok(persistCalls >= 1);
});

test("bindings route phased track labels into subview-track selection with phased identity", async () => {
  const trackLabelListeners = new Map();
  const trackLabel = {
    dataset: {
      trackLabelRole: "phased",
      trackLabelSource: "mother",
      trackLabelDatasetId: "0",
      trackLabelIsMirror: "0",
      trackLabelPhasedTrackId: "101",
      trackLabelPhasedHaplotypeKey: "A",
    },
    addEventListener(type, handler) {
      trackLabelListeners.set(type, handler);
    },
  };
  const host = {
    querySelector() {
      return null;
    },
    querySelectorAll(selector) {
      if (selector === "[data-track-label-role][data-track-label-selectable='1']") {
        return [trackLabel];
      }
      return [];
    },
    addEventListener() {},
  };
  const store = createStore(createState());
  const calls = [];
  const deps = createBindingDeps({
    handleTrackSubviewTrackSelection(_host, _store, payload) {
      calls.push(payload);
    },
  });

  bindAssemblyPageImpl(host, store, deps);
  trackLabelListeners.get("click")?.({
    preventDefault() {},
  });

  assert.deepEqual(calls, [
    {
      trackRole: "phased",
      source: "mother",
      datasetId: "0",
      isMirror: false,
      phasedTrackId: "101",
      haplotypeKey: "A",
    },
  ]);
});

test("composition scale controls increase the visible bp span while retaining the viewport center", async () => {
  for (const [field, selector, before, after] of [
    ["minTickUnitKb", "#subview-track-min-tick-unit-kb", 1, 2],
    ["maxTickCount", "#subview-track-max-tick-count", 10, 20],
  ]) {
    const listeners = new Map();
    const input = {
      value: String(after), closest: () => null, setAttribute() {},
      addEventListener: (type, handler) => listeners.set(type, handler),
    };
    const host = {
      querySelector: (query) => query === selector ? input
        : query === ".subview-track-scroll" ? { clientWidth: 600 } : null,
      querySelectorAll: () => [], addEventListener() {},
    };
    const state = createState();
    state.assembly.subviewTrackView.minTickUnitKb = 1;
    state.assembly.subviewTrackView[field] = before;
    const members = [{ assemblyCtgId: 1, source: { role: "primary", datasetId: 11 },
      lengthBp: 100_000, lane: "top", xBp: -50_000 }];
    state.assembly.subview = { summary: { mode: "composition", members } };
    state.assembly.subviewCompositionViewport = { bpPerPx: 2, leftBp: 100, topPx: 0 };
    const store = createStore(state);
    let persisted = 0;
    const deps = createBindingDeps({
      persistProjectAssemblyViewStateFromStore() { persisted += 1; },
    });
    bindAssemblyPageImpl(host, store, deps, { scope: "subview" });
    listeners.get("change")();
    await new Promise(resolve => setTimeout(resolve, 0));
    const viewport = store.getState().assembly.subviewCompositionViewport;
    assert.equal(viewport.bpPerPx * 600, 20_000, field);
    assert.equal(viewport.leftBp + 600 * viewport.bpPerPx / 2, 700, field);
    assert.equal(persisted, 1);
    assert.deepEqual(store.getState().assembly.subview.summary.members, members);
    // The same control must stop zooming out once all content fits. An
    // inherited viewport can disagree with the toolbar before this edit.
    const shortMembers = [{ ...members[0], lengthBp: 1200, xBp: 0 }];
    const current = store.getState().assembly;
    store.setState({ assembly: { ...current,
      subview: { summary: { mode: "composition", members: shortMembers } },
    } });
    bindAssemblyPageImpl(host, store, deps, { scope: "subview" });
    input.value = String(after * 2);
    listeners.get("change")();
    await new Promise(resolve => setTimeout(resolve, 0));
    const fittedViewport = store.getState().assembly.subviewCompositionViewport;
    assert.equal(fittedViewport.bpPerPx * 600, 1200, field);
    assert.equal(fittedViewport.leftBp, 0, field);
    assert.deepEqual(store.getState().assembly.subview.summary.members, shortMembers);
  }
});

test("raising subview alignment length within cached pairwise coverage does not request a reload", async () => {
  const inputListeners = new Map();
  const subviewAlignmentInput = {
    value: "20000",
    closest() {
      return null;
    },
    focus() {},
    addEventListener(type, handler) {
      inputListeners.set(type, handler);
    },
    setAttribute() {},
  };
  const host = {
    querySelector(selector) {
      if (selector === "#subview-track-alignment-length") {
        return subviewAlignmentInput;
      }
      return null;
    },
    querySelectorAll() {
      return [];
    },
    addEventListener() {},
  };
  const baseState = createState();
  const store = createStore({
    ...baseState,
    assembly: {
      ...baseState.assembly,
      subviewTrackView: {
        ...baseState.assembly.subviewTrackView,
        alignmentLength: 10000,
      },
      subview: {
        ...baseState.assembly.subview,
        summary: {
          mode: "2-contig",
          top: { contigId: 30, role: "support" },
          bottom: { contigId: 2, role: "primary" },
        },
        pairwiseEvidence: {
          key: "2-contig:support:30:primary:2",
          status: "loaded",
          loadedMinAlignmentLength: 10000,
          loadedMinIdentityPct: 0,
          hits: [{ alignLength: 12000, identityPct: 94, mapq: 40 }],
        },
      },
    },
  });
  let refreshCalls = 0;
  const deps = createBindingDeps({
    refreshSubviewPairwiseEvidence() {
      refreshCalls += 1;
    },
  });
  const originalWindow = globalThis.window;
  globalThis.window = {
    addEventListener() {},
    removeEventListener() {},
    setTimeout,
    clearTimeout,
    print() {},
  };

  try {
    bindAssemblyPageImpl(host, store, deps);
    inputListeners.get("blur")?.();
    await new Promise((resolve) => setTimeout(resolve, 0));
  } finally {
    globalThis.window = originalWindow;
  }

  assert.equal(store.getState().assembly.subviewTrackView.alignmentLength, 20000);
  assert.equal(refreshCalls, 0);
});

test("lowering subview alignment length below cached pairwise coverage requests a reload", async () => {
  const inputListeners = new Map();
  const subviewAlignmentInput = {
    value: "5000",
    closest() {
      return null;
    },
    focus() {},
    addEventListener(type, handler) {
      inputListeners.set(type, handler);
    },
    setAttribute() {},
  };
  const host = {
    querySelector(selector) {
      if (selector === "#subview-track-alignment-length") {
        return subviewAlignmentInput;
      }
      return null;
    },
    querySelectorAll() {
      return [];
    },
    addEventListener() {},
  };
  const baseState = createState();
  const store = createStore({
    ...baseState,
    assembly: {
      ...baseState.assembly,
      subviewTrackView: {
        ...baseState.assembly.subviewTrackView,
        alignmentLength: 10000,
      },
      subview: {
        ...baseState.assembly.subview,
        summary: {
          mode: "2-contig",
          top: { contigId: 30, role: "support" },
          bottom: { contigId: 2, role: "primary" },
        },
        pairwiseEvidence: {
          key: "2-contig:support:30:primary:2",
          status: "loaded",
          loadedMinAlignmentLength: 10000,
          loadedMinIdentityPct: 0,
          hits: [{ alignLength: 12000, identityPct: 94, mapq: 40 }],
        },
      },
    },
  });
  let refreshCalls = 0;
  const deps = createBindingDeps({
    refreshSubviewPairwiseEvidence() {
      refreshCalls += 1;
    },
  });
  const originalWindow = globalThis.window;
  globalThis.window = {
    addEventListener() {},
    removeEventListener() {},
    setTimeout,
    clearTimeout,
    print() {},
  };

  try {
    bindAssemblyPageImpl(host, store, deps);
    inputListeners.get("blur")?.();
    await new Promise((resolve) => setTimeout(resolve, 0));
  } finally {
    globalThis.window = originalWindow;
  }

  assert.equal(store.getState().assembly.subviewTrackView.alignmentLength, 5000);
  assert.equal(refreshCalls, 1);
});

test("clicking the subview loading cancel button calls the cancel handler", async () => {
  const cancelListeners = new Map();
  const cancelButton = {
    addEventListener(type, handler) {
      cancelListeners.set(type, handler);
    },
  };
  const host = {
    querySelector() {
      return null;
    },
    querySelectorAll(selector) {
      if (selector === "[data-subview-pairwise-cancel='1']") {
        return [cancelButton];
      }
      return [];
    },
    addEventListener() {},
  };
  const store = createStore(createState());
  let cancelCalls = 0;
  const deps = createBindingDeps({
    cancelSubviewPairwiseEvidence() {
      cancelCalls += 1;
    },
  });

  bindAssemblyPageImpl(host, store, deps);
  await cancelListeners.get("click")?.({
    preventDefault() {},
  });

  assert.equal(cancelCalls, 1);
});

test("confirmation dialog confirm button passes prompt input value", async () => {
  const listeners = new Map();
  const confirmButton = {
    dataset: {
      assemblyConfirmAction: "confirm",
      assemblyConfirmId: "dialog-1",
    },
    addEventListener(type, handler) {
      listeners.set(type, handler);
    },
  };
  const promptInput = {
    dataset: {
      assemblyConfirmInput: "dialog-1",
    },
    value: "100000",
  };
  const asNodeList = (nodes) => ({
    forEach(callback) {
      nodes.forEach(callback);
    },
    [Symbol.iterator]() {
      return nodes[Symbol.iterator]();
    },
  });
  const host = {
    querySelector() {
      return null;
    },
    querySelectorAll(selector) {
      if (selector === "[data-assembly-confirm-action][data-assembly-confirm-id]") {
        return asNodeList([confirmButton]);
      }
      if (selector === "[data-assembly-confirm-input]") {
        return asNodeList([promptInput]);
      }
      return [];
    },
    addEventListener() {},
  };
  const store = createStore(createState());
  const calls = [];
  const deps = createBindingDeps({
    resolveAssemblyConfirmDialog(_host, _store, payload) {
      calls.push(payload);
    },
  });

  bindAssemblyPageImpl(host, store, deps);
  await listeners.get("click")?.({
    preventDefault() {},
  });

  assert.deepEqual(calls, [
    {
      id: "dialog-1",
      confirmed: true,
      value: "100000",
    },
  ]);
});

test("confirmation dialog confirm button passes Anchor offset fields together", async () => {
  const listeners = new Map();
  const confirmButton = {
    dataset: {
      assemblyConfirmAction: "confirm",
      assemblyConfirmId: "anchor-offset",
    },
    addEventListener(type, handler) {
      listeners.set(type, handler);
    },
  };
  const promptInput = {
    dataset: {
      assemblyConfirmInput: "anchor-offset",
    },
    value: "75",
  };
  const rightDirection = {
    dataset: {
      assemblyAnchorOffsetDirection: "anchor-offset",
    },
    checked: false,
    value: "right",
  };
  const leftDirection = {
    dataset: {
      assemblyAnchorOffsetDirection: "anchor-offset",
    },
    checked: true,
    value: "left",
  };
  const asNodeList = (nodes) => ({
    forEach(callback) {
      nodes.forEach(callback);
    },
    [Symbol.iterator]() {
      return nodes[Symbol.iterator]();
    },
  });
  const host = {
    querySelector() {
      return null;
    },
    querySelectorAll(selector) {
      if (selector === "[data-assembly-confirm-action][data-assembly-confirm-id]") {
        return asNodeList([confirmButton]);
      }
      if (selector === "[data-assembly-confirm-input]") {
        return asNodeList([promptInput]);
      }
      if (selector === "[data-assembly-anchor-offset-direction]") {
        return asNodeList([rightDirection, leftDirection]);
      }
      return [];
    },
    addEventListener() {},
  };
  const store = createStore(createState());
  const calls = [];
  const deps = createBindingDeps({
    resolveAssemblyConfirmDialog(_host, _store, payload) {
      calls.push(payload);
    },
  });

  bindAssemblyPageImpl(host, store, deps);
  await listeners.get("click")?.({
    preventDefault() {},
  });

  assert.deepEqual(calls, [
    {
      id: "anchor-offset",
      confirmed: true,
      value: {
        direction: "left",
        offsetBp: "75",
      },
    },
  ]);
});

test("Anchor offset dialog validates both endpoints while the automatic value is edited", async () => {
  const confirmListeners = new Map();
  const inputListeners = new Map();
  const directionListeners = new Map();
  const confirmButton = {
    dataset: {
      assemblyConfirmAction: "confirm",
      assemblyConfirmId: "anchor-offset-live",
    },
    disabled: false,
    addEventListener(type, handler) {
      confirmListeners.set(type, handler);
    },
  };
  const promptInput = {
    dataset: {
      assemblyConfirmInput: "anchor-offset-live",
    },
    value: "200",
    addEventListener(type, handler) {
      inputListeners.set(type, handler);
    },
  };
  const leftDirection = {
    dataset: {
      assemblyAnchorOffsetDirection: "anchor-offset-live",
    },
    checked: true,
    value: "left",
    addEventListener(type, handler) {
      directionListeners.set(type, handler);
    },
  };
  const rightDirection = {
    dataset: {
      assemblyAnchorOffsetDirection: "anchor-offset-live",
    },
    checked: false,
    value: "right",
    addEventListener() {},
  };
  let errorHidden = true;
  const errorNode = {
    dataset: {
      assemblyAnchorOffsetError: "anchor-offset-live",
    },
    textContent: "",
    classList: {
      toggle(_name, hidden) {
        errorHidden = hidden;
      },
    },
  };
  const asNodeList = (nodes) => ({
    forEach(callback) {
      nodes.forEach(callback);
    },
    [Symbol.iterator]() {
      return nodes[Symbol.iterator]();
    },
  });
  const host = {
    querySelector() {
      return null;
    },
    querySelectorAll(selector) {
      if (selector === "[data-assembly-confirm-action][data-assembly-confirm-id]") {
        return asNodeList([confirmButton]);
      }
      if (selector === "[data-assembly-confirm-input]") {
        return asNodeList([promptInput]);
      }
      if (selector === "[data-assembly-anchor-offset-direction]") {
        return asNodeList([rightDirection, leftDirection]);
      }
      if (selector === "[data-assembly-anchor-offset-error]") {
        return asNodeList([errorNode]);
      }
      return asNodeList([]);
    },
    addEventListener() {},
  };
  const baseState = createState();
  const store = createStore({
    ...baseState,
    assembly: {
      ...baseState.assembly,
      confirmDialog: {
        open: true,
        id: "anchor-offset-live",
        mode: "anchor-offset",
        anchorOffsetSourceEdge: {
          hitKey: "hit-1",
          edge: "left",
          topEndpointKey: "top",
          bottomEndpointKey: "bottom",
          topContigId: 30,
          bottomContigId: 8,
          topCutBp: 400,
          bottomCutBp: 100,
          topLengthBp: 1000,
          bottomLengthBp: 500,
        },
      },
    },
  });
  const calls = [];
  bindAssemblyPageImpl(host, store, createBindingDeps({
    resolveAssemblyConfirmDialog(_host, _store, payload) {
      calls.push(payload);
    },
  }));

  inputListeners.get("input")?.();
  assert.equal(confirmButton.disabled, true);
  assert.match(errorNode.textContent, /超出 Contig 范围/);
  assert.equal(errorHidden, false);

  promptInput.value = "50";
  inputListeners.get("input")?.();
  assert.equal(confirmButton.disabled, false);
  assert.equal(errorNode.textContent, "");
  assert.equal(errorHidden, true);

  await confirmListeners.get("click")?.({ preventDefault() {} });
  assert.deepEqual(calls, [
    {
      id: "anchor-offset-live",
      confirmed: true,
      value: {
        direction: "left",
        offsetBp: "50",
      },
    },
  ]);
  assert.equal(typeof directionListeners.get("change"), "function");
});


test("homepage chromosome navigation is repeatable without clearing live assembly state", () => {
  let state = { ...createState(), activeRoute: "importer", assembly: { ...createState().assembly,
    selectedChrName: "", finalPathByChr: { Chr01: { segments: [{ id: "kept" }] } },
    trackDragOffsets: [{ contigId: 17, offsetBp: 100 }], subview: { summary: { mode: "composition" } },
  } };
  const store = { getState: () => state, setState: patch => { state = { ...state, ...patch }; } };
  const host = { querySelector: () => null, querySelectorAll: () => [], addEventListener() {} };
  const calls = [];
  const data = [{ assemblyCtgId: 17 }];
  const paths = state.assembly.finalPathByChr, offsets = state.assembly.trackDragOffsets;
  const deps = createBindingDeps({
    loadAssemblyView(_host, _store, options) {
      calls.push(["load", state.assembly.selectedChrName, options]);
      store.setState({ assembly: { ...state.assembly, loading: false, error: "",
        chromosomes: [{ chrName: "Chr01" }, { chrName: "Chr02" }], chrCtgs: data } });
    },
    selectChromosome(_host, _store, chrName) {
      calls.push(["select", chrName]);
      store.setState({ assembly: { ...state.assembly, selectedChrName: chrName } });
    },
  });
  for (const chrName of ["Chr01", "Chr01", "Chr02", "Chr02", "Chr01"]) {
    store.setState({ activeRoute: "importer" });
    assert.equal(projectExportTest.jumpToAssemblyChr(store, chrName), true);
    assert.equal(state.assembly.previewRequestedChrName, chrName);
    assert.equal(state.assembly.finalPathByChr, paths);
    assert.equal(state.assembly.trackDragOffsets, offsets);
    bindAssemblyPageImpl(host, store, deps);
    assert.equal(state.assembly.previewRequestedChrName, "");
    assert.equal(state.assembly.selectedChrName, chrName);
    assert.equal(state.assembly.chrCtgs, data);
    bindAssemblyPageImpl(host, store, deps); // Rebinding must not navigate twice.
  }
  assert.deepEqual(calls, [["load", "Chr01", { keepCurrentChr: true, keepCurrentCtg: false }],
    ["select", "Chr02"], ["select", "Chr01"]]);
  store.setState({ activeRoute: "importer", assembly: { ...state.assembly, error: "old failure" } });
  projectExportTest.jumpToAssemblyChr(store, "Chr02");
  bindAssemblyPageImpl(host, store, deps);
  assert.equal(state.assembly.error, "");
  assert.deepEqual(calls.at(-1), ["load", "Chr02", { keepCurrentChr: true, keepCurrentCtg: false }]);
});

test("bindings retry reference errors but isolate both Main and Final Path filter edits", () => {
  let state = createState();
  state.assembly.referenceGenomeId = 2;
  state.assembly.selectedChrName = "Chr01";
  state.assembly.chromosomes = [{ chrName: "Chr01", chrLength: 90000 }];
  state.assembly.finalPathViewMode = "graph";
  state.assembly.trackView = { alignmentLength: 10000, minIdentityPct: 0 };
  const store = createStore(state);

  const retryListeners = new Map();
  const retryBtn = {
    dataset: { finalPathReferenceRetry: "1" },
    addEventListener(type, fn) { retryListeners.set(type, fn); },
  };
  const inputs = new Map();
  for (const prefix of ["assembly", "final-path"]) {
    for (const suffix of ["alignment-length", "identity-pct"]) {
      const listeners = new Map();
      const input = {
        value: suffix === "identity-pct" ? "0" : "10000",
        addEventListener(type, fn) { listeners.set(type, fn); },
        closest() { return null; },
        setAttribute(name, value) { this[name] = value; },
        enter(value) {
          this.value = String(value);
          listeners.get("keydown")({ key: "Enter", target: this, preventDefault() {} });
        },
      };
      inputs.set(`#${prefix}-track-${suffix}`, input);
    }
  }
  const host = {
    querySelector(selector) { return inputs.get(selector) || null; },
    querySelectorAll(selector) {
      if (selector === "[data-final-path-reference-retry='1']") return [retryBtn];
      return [];
    },
    addEventListener() {},
  };

  let fpRerenders = 0;
  let mainRerenders = 0;
  const ensureCalls = [];
  const deps = createBindingDeps({
    rerenderAssemblyMainTab() { mainRerenders += 1; },
    rerenderFinalPathCard() { fpRerenders += 1; },
    ensureFinalPathReferenceEvidence(_host, _store, _deps, opts) {
      ensureCalls.push(opts || {});
    },
  });

  bindAssemblyPageImpl(host, store, deps);
  assert.equal(ensureCalls.length, 1);
  assert.equal(Boolean(ensureCalls[0].forceRetry), false);

  // Clicking Retry calls ensureFinalPathReferenceEvidence with forceRetry: true.
  retryListeners.get("click")({ preventDefault() {} });
  assert.equal(ensureCalls.length, 2);
  assert.equal(ensureCalls[1].forceRetry, true);

  const originalMain = store.getState().assembly.trackView;
  const length = inputs.get("#final-path-track-alignment-length");
  const identity = inputs.get("#final-path-track-identity-pct");
  length.enter(15001);
  identity.enter(93);
  const finalPrefs = store.getState().assembly.finalPathTrackView;
  assert.equal(finalPrefs.alignmentLength, 15001);
  assert.equal(finalPrefs.minIdentityPct, 93);
  assert.equal(identity["data-track-nonzero"], "true");
  length.enter(0);
  identity.enter(101);
  assert.equal(length.value, "15001");
  assert.equal(identity.value, "93");
  assert.equal(store.getState().assembly.trackView, originalMain);
  assert.deepEqual([mainRerenders, fpRerenders], [0, 2]);

  inputs.get("#assembly-track-alignment-length").enter(25000);
  inputs.get("#assembly-track-identity-pct").enter(95);
  assert.equal(store.getState().assembly.trackView.alignmentLength, 25000);
  assert.equal(store.getState().assembly.trackView.minIdentityPct, 95);
  assert.equal(store.getState().assembly.finalPathTrackView, finalPrefs);
  assert.deepEqual([mainRerenders, fpRerenders], [2, 2]);
  identity.enter(0);
  assert.equal(identity["data-track-nonzero"], "false");
  assert.equal(store.getState().assembly.finalPathTrackView.minIdentityPct, 0);
  assert.equal(store.getState().assembly.trackView.minIdentityPct, 95);
  assert.deepEqual([mainRerenders, fpRerenders], [2, 3]);
  assert.equal(ensureCalls.length, 2, "filter edits must not request reference evidence");
});
