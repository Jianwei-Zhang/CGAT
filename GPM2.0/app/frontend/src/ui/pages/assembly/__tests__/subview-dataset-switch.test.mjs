import test from "node:test";
import assert from "node:assert/strict";
import { createStore } from "../../../../state/store.js";
import { createState, renderAssemblyPage } from "./tabs-semantics-harness.mjs";
import { createSupportDatasetController } from "../support-dataset-controller.js";
import { applySubviewComposition } from "../subview-composition-state.js";
import { buildSubviewTrackPairPoolsFromAssembly } from "../subview-state.js";
import { loadMissingSubviewTracks } from "../subview-source-tracks.js";
import { createSubviewPairwiseController } from "../subview-pairwise-controller.js";
import { changeSubviewWindow, getSubviewWindowStore, hydrateSubviewTasks, installSubviewWorkspace,
  openBlankSubviewWindow, startSubviewWindowDraft } from "../subview-workspace-state.js";

const rows = id => [{ assemblyCtgId: id * 10, datasetId: id, name: `ctg_ds${id}`, totalLength: 1200, anchorStart: 1 }];
function fixture(primary = 3, support = 4) {
  const state = createState({ initializer: {
    existingProjects: [{ projectId: 7, primaryDatasetId: 3, supportDatasetIds: [2, 4, 5] }],
    datasets: [2, 3, 4, 5].map(datasetId => ({ datasetId, name: `ds${datasetId}` })),
  }, assembly: { primaryTrackDatasetId: primary, supportDatasetId: support, chrCtgs: rows(primary),
    supportChrCtgs: rows(support), trackView: { primaryDsCtgLen: 0, supportDsCtgLen: 0 }, subview: null } });
  const store = createStore(state);
  installSubviewWorkspace(store);
  const controller = createSupportDatasetController({ session: {}, buildClearedSubviewState: () => null,
    getSupportDatasetOptions: () => [], rerender() {}, async persistProjectAssemblyViewState() {},
    async loadSupportChrCtgs(_root, _project, _chr, id) { return rows(id); } });
  return { store, assembly: () => store.getState().assembly,
    top: id => controller.applySupportDatasetSelection(null, store, id),
    bottom: id => controller.applyPrimaryTrackDatasetSelection(null, store, id) };
}

function compare(f, mode) {
  const summary = mode === "2-contig" ? { mode, top: { role: "support", contigId: 40 }, bottom: { role: "primary", contigId: 30 } }
    : { mode, topTrack: { role: "support", datasetId: 4 }, bottomTrack: { role: "primary" } };
  f.store.setState({ assembly: { ...startSubviewWindowDraft(f.assembly()), subview: { summary },
    subviewTrackDragOffsets: [{ offsetBp: 40 }] } });
  return f.assembly().subviewWorkspace.activeId;
}

for (const mode of ["2-contig", "track-pair"]) test(`${mode} stays on original sources when both Main datasets change`, async () => {
  const f = fixture(), id = compare(f, mode), scoped = getSubviewWindowStore(f.store, id);
  const summary = f.assembly().subview.summary;
  const check = () => {
    assert.equal(f.assembly().subviewWorkspace.activeId, id);
    assert.equal(f.assembly().subview.summary, summary);
    assert.equal(f.assembly().subviewTrackDragOffsets[0].offsetBp, 40);
    const pools = buildSubviewTrackPairPoolsFromAssembly(scoped.getState().assembly);
    assert.equal(pools.primaryCtgs[0].assemblyCtgId, 30);
    assert.equal(pools.supportCtgs[0].assemblyCtgId, 40);
    const local = renderAssemblyPage(f.store.getState()).split('data-local-view-window="')[1];
    assert.match(local, /ctg_ds3/); assert.match(local, /ctg_ds4/);
  };
  check(); await f.top(5); check(); await f.bottom(2); check();
  assert.equal(f.assembly().chrCtgs[0].assemblyCtgId, 20);
  assert.equal(f.assembly().supportChrCtgs[0].assemblyCtgId, 50);
  assert.ok(!JSON.stringify(f.assembly().localViewTasks).includes("retainedTracks"));
  const cold = fixture(2, 5);
  hydrateSubviewTasks(cold.store, f.assembly().localViewTasks, cold.assembly().localViewTasks);
  changeSubviewWindow(cold.store, id, "activate");
  const restored = getSubviewWindowStore(cold.store, id);
  assert.equal(await loadMissingSubviewTracks(restored, async ({ datasetId }) => ({ items: rows(datasetId) })), true);
  assert.equal(buildSubviewTrackPairPoolsFromAssembly(restored.getState().assembly).primaryCtgs[0].assemblyCtgId, 30);
  await f.top(4); await f.bottom(3); check();
  assert.deepEqual(f.assembly().subviewWorkspace.retainedTracks, {});
});

test("late source reads cannot replace Main rows or populate a different Chr", async () => {
  const original = fixture(), id = compare(original, "track-pair");
  const cold = fixture(2, 5);
  hydrateSubviewTasks(cold.store, original.assembly().localViewTasks, cold.assembly().localViewTasks);
  const scoped = getSubviewWindowStore(cold.store, id);
  const pending = loadMissingSubviewTracks(scoped, async ({ datasetId }) => ({ items: rows(datasetId) }));
  for (const selectedChrName of ["Chr02", "Chr01"]) cold.store.setState({ assembly: { ...cold.assembly(), selectedChrName } });
  assert.equal(await pending, false);
  assert.equal(cold.assembly().subviewWorkspace.retainedTracks, undefined);
  assert.equal(cold.assembly().chrCtgs[0].assemblyCtgId, 20);
});

test("cold track comparison queries evidence for the saved datasets, not the newly selected Main rows", async () => {
  const original = fixture(), id = compare(original, "track-pair");
  const cold = fixture(2, 5);
  hydrateSubviewTasks(cold.store, original.assembly().localViewTasks, cold.assembly().localViewTasks);
  changeSubviewWindow(cold.store, id, "activate");
  const requests = [];
  const controller = createSubviewPairwiseController({ session: { subviewPairwiseEvidenceRequestSeq: 0 },
    rerenderSubviewPanel() {}, scheduleDeferredSubviewPanelRerender() {},
    async listChrViewCtgs({ datasetId }) { return { items: rows(datasetId) }; },
    async getTrackPairwiseEvidence(args) { requests.push(args); return { hits: [] }; },
  });
  await controller.refreshSubviewPairwiseEvidence(null, cold.store);
  assert.equal(requests.length, 1);
  assert.deepEqual(requests[0].topAssemblyCtgIds, [40]);
  assert.deepEqual(requests[0].bottomAssemblyCtgIds, [30]);
  assert.equal(cold.assembly().supportChrCtgs[0].assemblyCtgId, 50);
  assert.equal(cold.assembly().chrCtgs[0].assemblyCtgId, 20);
});

test("switching either track preserves blank, active and background compositions, including off-track members", async () => {
  const f = fixture();
  const id = openBlankSubviewWindow(f.store);
  const subview = applySubviewComposition({}, { members: [{ assemblyCtgId: 30, lengthBp: 1200,
    source: { role: "primary", datasetId: 3 }, lane: "bottom", xBp: 56 }] });
  f.store.setState({ assembly: { ...f.assembly(), subview } });
  await f.bottom(2); await f.top(5);
  assert.equal(f.assembly().subview, subview);
  changeSubviewWindow(f.store, id, "open-floating");
  const blank = openBlankSubviewWindow(f.store);
  await f.top(4); await f.bottom(5);
  const ws = f.assembly().subviewWorkspace;
  assert.equal(ws.activeId, blank);
  assert.deepEqual(ws.windows.map(w => [w.id, w.opened, w.floating]), [[id, true, true], [blank, true, false]]);
  assert.deepEqual(ws.windows[0].snapshot.subview.summary.members, subview.summary.members);
  assert.deepEqual(ws.windows[1].snapshot.subview.summary.members, []);
});
