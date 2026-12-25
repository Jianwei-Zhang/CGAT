import test from "node:test";
import assert from "node:assert/strict";

import {
  commitFinalPathHistoryOperation,
  loadPersistedFinalPathHistory,
  resetFinalPathHistory,
  resolveFinalPathHistoryStatus,
  restoreFinalPathHistoryRollback,
  rollbackFinalPathHistory,
  savePersistedFinalPathHistory,
} from "../final-path-history-state.js";
import {
  appendTrackContigToFinalPath,
  moveFinalPathRow,
  removeFinalPathRow,
  runFinalPathHistoryAction,
} from "../final-path-runtime.js";
import { graphOffsetsByChr } from "../final-path-graph-offsets.js";
import { buildFinalPathEntry } from "../final-path-state.js";
import { renderFinalPathCard } from "../final-path-card.js";
import { renderAssemblyFinalPathCard } from "../render-final-path.js";
import { getAssemblyI18n } from "../i18n.js";

function makeEntry(chrName, ctgNames) {
  return buildFinalPathEntry({
    chrName,
    segments: ctgNames.map((name, idx) => ({
      segmentId: `seg-${idx + 1}`,
      type: "ctg",
      assemblyCtgId: idx + 1,
      datasetName: "ds1",
      ctgName: name,
      overallLen: 1000,
      start: 1,
      end: 1000,
    })),
  });
}

test("final-path-history-state supports commit, undo, redo, reset, and undo-of-reset", () => {
  const e0 = makeEntry("Chr01", ["Ctg1"]);
  const e1 = makeEntry("Chr01", ["Ctg1", "Ctg2"]);
  const e2 = makeEntry("Chr01", ["Ctg2", "Ctg1"]);

  const c1 = commitFinalPathHistoryOperation({}, {
    chrName: "Chr01",
    beforeEntry: e0,
    afterEntry: e1,
    operation: { kind: "append-ctg", target: "ds1_Ctg2" },
  });
  assert.equal(c1.changed, true);

  const noop = commitFinalPathHistoryOperation(c1.historyByChr, {
    chrName: "Chr01",
    beforeEntry: e1,
    afterEntry: e1,
    operation: { kind: "update-segment", target: "ds1_Ctg2" },
  });
  assert.equal(noop.changed, false);

  const c2 = commitFinalPathHistoryOperation(c1.historyByChr, {
    chrName: "Chr01",
    beforeEntry: e1,
    afterEntry: e2,
    operation: { kind: "move-segment", target: "ds1_Ctg2" },
  });
  assert.equal(c2.changed, true);

  const statusAfterEdits = resolveFinalPathHistoryStatus(
    { finalPathByChr: { Chr01: e2 }, finalPathHistoryByChr: c2.historyByChr },
    { chrNames: ["Chr01"] },
  );
  assert.equal(statusAfterEdits.canUndo, true);
  assert.equal(statusAfterEdits.canRedo, false);
  assert.equal(statusAfterEdits.canReset, true);
  assert.equal(statusAfterEdits.undoOperation.kind, "move-segment");

  const u1 = rollbackFinalPathHistory(c2.historyByChr, {
    chrName: "Chr01",
    currentByChr: { Chr01: e2 },
  });
  assert.equal(u1.changed, true);
  assert.deepEqual(u1.nextEntry.segments.map((s) => s.ctgName), ["Ctg1", "Ctg2"]);

  const r1 = restoreFinalPathHistoryRollback(u1.historyByChr, {
    chrName: "Chr01",
    currentByChr: { Chr01: u1.nextEntry },
  });
  assert.equal(r1.changed, true);
  assert.deepEqual(r1.nextEntry.segments.map((s) => s.ctgName), ["Ctg2", "Ctg1"]);

  const reset = resetFinalPathHistory(r1.historyByChr, {
    chrName: "Chr01",
    currentByChr: { Chr01: e2 },
  });
  assert.equal(reset.changed, true);
  assert.deepEqual(reset.restoredEntriesByChr.Chr01.segments.map((s) => s.ctgName), ["Ctg1"]);

  // Reset itself is undoable.
  const undoReset = rollbackFinalPathHistory(reset.historyByChr, {
    chrName: "Chr01",
    currentByChr: { Chr01: reset.restoredEntriesByChr.Chr01 },
  });
  assert.equal(undoReset.changed, true);
  assert.deepEqual(undoReset.nextEntry.segments.map((s) => s.ctgName), ["Ctg2", "Ctg1"]);
});

test("final-path-history-state tracks phased All mode across haplotypes by sequence order", () => {
  const a0 = makeEntry("Chr01A", ["CtgA1"]);
  const a1 = makeEntry("Chr01A", ["CtgA1", "CtgA2"]);
  const b0 = makeEntry("Chr01B", ["CtgB1"]);
  const b1 = makeEntry("Chr01B", ["CtgB1", "CtgB2"]);

  const s1 = commitFinalPathHistoryOperation({}, {
    chrName: "Chr01A",
    beforeEntry: a0,
    afterEntry: a1,
    operation: { kind: "append-ctg", target: "ds1_CtgA2" },
  });
  const s2 = commitFinalPathHistoryOperation(s1.historyByChr, {
    chrName: "Chr01B",
    beforeEntry: b0,
    afterEntry: b1,
    operation: { kind: "append-ctg", target: "ds1_CtgB2" },
  });

  const u1 = rollbackFinalPathHistory(s2.historyByChr, {
    chrNames: ["Chr01A", "Chr01B"],
    currentByChr: { Chr01A: a1, Chr01B: b1 },
  });
  assert.equal(u1.targetChrName, "Chr01B");
  assert.deepEqual(u1.nextEntry.segments.map((s) => s.ctgName), ["CtgB1"]);

  const u2 = rollbackFinalPathHistory(u1.historyByChr, {
    chrNames: ["Chr01A", "Chr01B"],
    currentByChr: { Chr01A: a1, Chr01B: u1.nextEntry },
  });
  assert.equal(u2.targetChrName, "Chr01A");
  assert.deepEqual(u2.nextEntry.segments.map((s) => s.ctgName), ["CtgA1"]);
});

test("final-path-history-state round-trips through localStorage safely", () => {
  const originalStorage = globalThis.localStorage;
  const backing = new Map();
  globalThis.localStorage = {
    getItem: (k) => (backing.has(k) ? backing.get(k) : null),
    setItem: (k, v) => backing.set(k, String(v)),
  };
  try {
    const e0 = makeEntry("Chr01", ["Ctg1"]);
    const e1 = makeEntry("Chr01", ["Ctg1", "Ctg2"]);
    const committed = commitFinalPathHistoryOperation({}, {
      chrName: "Chr01",
      beforeEntry: e0,
      afterEntry: e1,
      operation: { kind: "append-ctg", target: "ds1_Ctg2" },
    });
    savePersistedFinalPathHistory("/ws", 42, committed.historyByChr);
    const loaded = loadPersistedFinalPathHistory("/ws", 42);
    assert.equal(loaded.Chr01.past.length, 1);
    assert.equal(loaded.Chr01.past[0].operation.kind, "append-ctg");
  } finally {
    globalThis.localStorage = originalStorage;
  }
});

test("final-path-runtime records positional insert, reorder, remove and supports undo/redo/reset", async () => {
  let state = {
    locale: "zh",
    session: { workspacePath: "/ws", projectId: 7 },
    initializer: {
      datasets: [{ datasetId: 1, name: "ds1" }],
      existingProjects: [{ projectId: 7, primaryDatasetId: 1 }],
    },
    assembly: {
      selectedChrName: "Chr01",
      finalPathViewMode: "graph",
      chrCtgs: [
        { assemblyCtgId: 1, datasetId: 1, name: "Ctg1", totalLength: 1000, orient: "+" },
        { assemblyCtgId: 2, datasetId: 1, name: "Ctg2", totalLength: 2000, orient: "+" },
        { assemblyCtgId: 3, datasetId: 1, name: "Ctg3", totalLength: 1500, orient: "+" },
      ],
      supportChrCtgs: [],
      supportMirroredCtgs: [],
      finalPathByChr: {
        Chr01: makeEntry("Chr01", ["Ctg1", "Ctg2"]),
      },
      finalPathHistoryByChr: {},
    },
  };
  const store = {
    getState: () => state,
    setState: (patch) => { state = { ...state, ...patch }; },
  };
  const deps = {
    persistProjectAssemblyViewState: async (payload) => ({ finalPathByChr: payload.finalPathByChr }),
    rerender: () => {},
  };

  // Insert Ctg3 at index 1 (between Ctg1 and Ctg2)
  await appendTrackContigToFinalPath(
    {},
    store,
    { assemblyCtgId: 3, trackRole: "primary", datasetId: 1 },
    deps,
    { targetChrName: "Chr01", insertIndex: 1 },
  );
  assert.deepEqual(
    state.assembly.finalPathByChr.Chr01.segments.map((s) => s.ctgName),
    ["Ctg1", "Ctg3", "Ctg2"],
  );
  assert.equal(state.assembly.finalPathHistoryByChr.Chr01.past.at(-1).operation.kind, "insert-ctg");

  // Remove Ctg3
  const ctg3Id = state.assembly.finalPathByChr.Chr01.segments[1].segmentId;
  const offsets = graphOffsetsByChr(state);
  offsets.set("Chr01", new Map([[ctg3Id, 120], ["seg-1", 50]]));
  await removeFinalPathRow({}, store, { segmentId: ctg3Id, targetChrName: "Chr01" }, deps);
  assert.deepEqual([...offsets.get("Chr01")], [["seg-1", 50]]);
  assert.deepEqual(
    state.assembly.finalPathByChr.Chr01.segments.map((s) => s.ctgName),
    ["Ctg1", "Ctg2"],
  );
  assert.equal(state.assembly.finalPathHistoryByChr.Chr01.past.at(-1).operation.kind, "remove-segment");

  // Reorder Ctg2 before Ctg1
  await moveFinalPathRow({}, store, {
    sourceSegmentId: "seg-2",
    targetSegmentId: "seg-1",
    placement: "before",
    targetChrName: "Chr01",
  }, deps);
  assert.deepEqual(
    state.assembly.finalPathByChr.Chr01.segments.map((s) => s.ctgName),
    ["Ctg2", "Ctg1"],
  );

  // Undo reorder -> ["Ctg1", "Ctg2"]
  await runFinalPathHistoryAction({}, store, { action: "undo", chrNames: ["Chr01"] }, deps);
  assert.deepEqual(
    state.assembly.finalPathByChr.Chr01.segments.map((s) => s.ctgName),
    ["Ctg1", "Ctg2"],
  );

  // Undo remove -> ["Ctg1", "Ctg3", "Ctg2"]
  await runFinalPathHistoryAction({}, store, { action: "undo", chrNames: ["Chr01"] }, deps);
  assert.deepEqual(
    state.assembly.finalPathByChr.Chr01.segments.map((s) => s.ctgName),
    ["Ctg1", "Ctg3", "Ctg2"],
  );

  // Redo remove -> ["Ctg1", "Ctg2"]
  await runFinalPathHistoryAction({}, store, { action: "redo", chrNames: ["Chr01"] }, deps);
  assert.deepEqual(
    state.assembly.finalPathByChr.Chr01.segments.map((s) => s.ctgName),
    ["Ctg1", "Ctg2"],
  );

  // Undo back to ["Ctg1", "Ctg3", "Ctg2"] and then Reset -> initial ["Ctg1", "Ctg2"]
  await runFinalPathHistoryAction({}, store, { action: "undo", chrNames: ["Chr01"] }, deps);
  assert.deepEqual([...offsets.get("Chr01")], [["seg-1", 50]], "undo must not resurrect removed offsets");
  await runFinalPathHistoryAction({}, store, { action: "reset", chrNames: ["Chr01"] }, deps);
  assert.equal(offsets.size, 0, "reset also clears offsets of retained segments");
  assert.deepEqual(
    state.assembly.finalPathByChr.Chr01.segments.map((s) => s.ctgName),
    ["Ctg1", "Ctg2"],
  );
});

test("renderFinalPathCard and renderAssemblyFinalPathCard render rollback controls in graph and table modes", () => {
  const i18n = getAssemblyI18n({ locale: "zh" });
  const entry = makeEntry("Chr01", ["Ctg1", "Ctg2"]);
  const htmlGraph = renderFinalPathCard(
    {
      projectName: "demo",
      chrName: "Chr01",
      finalPathEntry: entry,
      viewMode: "graph",
      finalPathHistory: {
        canUndo: true,
        canRedo: false,
        canReset: true,
        undoOperation: { kind: "remove-segment", target: "ds1_Ctg3" },
        redoOperation: null,
      },
    },
    { i18n },
  );
  assert.match(htmlGraph, /class="final-path-history-controls"/);
  assert.match(htmlGraph, /data-final-path-history-action="undo"[^>]*data-app-tooltip="回退上一步：删除 ds1_Ctg3"[^>]*>/);
  assert.match(htmlGraph, /data-final-path-history-action="redo"[^>]*disabled/);
  assert.match(htmlGraph, /data-final-path-history-action="reset"(?![^>]*disabled)/);

  const htmlTable = renderAssemblyFinalPathCard(
    {
      locale: "en",
      session: { projectName: "demo", projectId: 1 },
      initializer: { datasets: [] },
      assembly: {
        loading: false,
        selectedChrName: "Chr01",
        finalPathViewMode: "table",
        finalPathByChr: { Chr01: entry },
        finalPathHistoryByChr: {},
        chrCtgs: [],
        supportChrCtgs: [],
        supportMirroredCtgs: [],
      },
    },
    {
      escapeAttr: (v) => String(v ?? ""),
      escapeHtml: (v) => String(v ?? ""),
      getAssemblyI18n,
      getCurrentProject: () => null,
      getDatasetNameById: () => "",
    },
  );
  assert.match(htmlTable, /class="final-path-history-controls"/);
  assert.match(htmlTable, /data-final-path-history-chr-names="Chr01"/);
});
