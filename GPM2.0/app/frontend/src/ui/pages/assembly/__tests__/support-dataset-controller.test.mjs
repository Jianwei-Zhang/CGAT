import test from "node:test";
import assert from "node:assert/strict";

import { createSupportDatasetController } from "../support-dataset-controller.js";

test("support dataset switching persists offsets for every chromosome and dataset", async () => {
  const offsets = [
    { trackRole: "primary", assemblyCtgId: 90, offsetBp: 120 },
    { trackRole: "phased", assemblyCtgId: 91, phasedTrackId: 9, phasedTrackItemId: 99, offsetBp: -40 },
    { trackRole: "support", datasetId: 2, assemblyCtgId: 92, offsetBp: 50 },
  ];
  let state = {
    session: { workspacePath: "/tmp/workspace", projectId: 7 },
    assembly: {
      selectedChrName: "Chr01", supportDatasetId: 2,
      chrCtgs: [{ assemblyCtgId: 1 }], supportChrCtgs: [{ assemblyCtgId: 2 }],
      trackDragOffsets: offsets, subview: { summary: { mode: "ctg" } },
    },
  };
  const store = {
    getState: () => state,
    setState(patch) { state = { ...state, ...patch }; },
  };
  let saved;
  let rerenderCount = 0;
  const controller = createSupportDatasetController({
    session: {},
    buildClearedSubviewState: () => ({ summary: null }),
    getSupportDatasetOptions: () => [],
    rerender() { rerenderCount += 1; },
    async persistProjectAssemblyViewState(payload) { saved = payload; },
    async loadSupportChrCtgs() {
      assert.equal(rerenderCount, 0, "must not flash an empty track before async contigs finish loading");
      assert.deepEqual(store.getState().assembly.trackDragOffsets, offsets);
      return [{ assemblyCtgId: 3 }];
    },
  });
  assert.equal(await controller.applySupportDatasetSelection({}, store, 3), true);
  assert.equal(rerenderCount, 1);
  assert.deepEqual(saved.trackDragOffsets, offsets);
  assert.deepEqual(state.assembly.trackDragOffsets, offsets);
  assert.deepEqual(state.assembly.supportChrCtgs, [{ assemblyCtgId: 3 }]);
  assert.equal(state.assembly.subview.summary, null);
});

test("bottom track dataset switching loads chosen dataset, persists trackView, and leaves mirror track untouched", async () => {
  const mirrors = [
    { datasetId: 22, chrName: "Chr01", assemblyCtgId: 501, name: "mirror_ctg", totalLength: 5000, lengthBp: 5000, startBp: 1, endBp: 5000 },
  ];
  let state = {
    session: { workspacePath: "/tmp/workspace", projectId: 7 },
    initializer: {
      existingProjects: [{ projectId: 7, primaryDatasetId: 11, supportDatasetIds: [22, 33] }],
    },
    assembly: {
      selectedChrName: "Chr01",
      supportDatasetId: 11,
      primaryTrackDatasetId: 11,
      chrCtgs: [{ assemblyCtgId: 1, name: "ds1_ctg" }],
      supportChrCtgs: [{ assemblyCtgId: 1, name: "ds1_ctg" }],
      supportMirroredCtgs: mirrors,
      trackView: { supportDsCtgLen: 15000, primaryDsCtgLen: 25000 },
      subview: { summary: { mode: "ctg" } },
    },
  };
  const store = {
    getState: () => state,
    setState(patch) { state = { ...state, ...patch }; },
  };
  let saved = null;
  let rerenderCount = 0;
  const loadedDatasets = [];
  const controller = createSupportDatasetController({
    session: {},
    buildClearedSubviewState: () => ({ summary: null }),
    getCurrentProject: (s) => s.initializer.existingProjects[0],
    getMainTrackDatasetOptions: () => [
      { datasetId: 11, label: "ds1" },
      { datasetId: 22, label: "ds2" },
      { datasetId: 33, label: "ds3" },
    ],
    getSupportDatasetOptions: () => [
      { datasetId: 22, label: "ds2" },
      { datasetId: 33, label: "ds3" },
    ],
    rerender() { rerenderCount += 1; },
    async persistProjectAssemblyViewState(payload) { saved = payload; },
    async loadSupportChrCtgs() { return []; },
    async loadPrimaryChrCtgs(_ws, _pid, _chr, datasetId) {
      assert.equal(rerenderCount, 0, "must not flash an empty primary track before async contigs load");
      loadedDatasets.push(datasetId);
      return [{ assemblyCtgId: 330, name: "ds3_ctg" }];
    },
    async loadDeletedCtgsForChr(_ws, _pid, _chr, datasetId) {
      return [{ deletedCtgRecordId: 9, datasetId }];
    },
  });

  assert.equal(await controller.applyPrimaryTrackDatasetSelection({}, store, 33), true);
  assert.equal(rerenderCount, 1);
  assert.deepEqual(loadedDatasets, [33]);
  assert.equal(state.assembly.primaryTrackDatasetId, 33);
  assert.equal(state.assembly.trackView.primaryTrackDatasetId, 33);
  assert.equal(state.assembly.trackView.supportDsCtgLen, 15000);
  assert.equal(state.assembly.trackView.primaryDsCtgLen, 25000);
  assert.equal(state.assembly.supportDatasetId, 11);
  assert.deepEqual(state.assembly.chrCtgs, [{ assemblyCtgId: 330, name: "ds3_ctg" }]);
  assert.deepEqual(state.assembly.supportMirroredCtgs, mirrors);
  assert.equal(saved.supportDatasetId, 11);
  assert.equal(saved.trackView.primaryTrackDatasetId, 33);
  assert.equal(saved.trackView.primaryDsCtgLen, 25000);
  assert.deepEqual(saved.supportMirroredCtgs, mirrors);
});
