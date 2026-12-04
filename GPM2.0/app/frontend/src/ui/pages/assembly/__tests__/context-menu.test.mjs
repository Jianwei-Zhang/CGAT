import test from "node:test";
import assert from "node:assert/strict";

import {
  buildAssemblyContextMenuItems,
  resolveAssemblyCtgContextTarget,
  resolveDeletedCtgContextTarget,
  resolveFinalPathGraphSegmentContextTarget,
  resolveSubviewAnchorEdgeContextTarget,
  resolveSubviewFragmentContextTarget,
  resolveSubviewTrackPairContextTarget,
  resolveTrackLabelContextTarget,
} from "../context-menu.js";

function createStore(assemblyOverrides = {}) {
  return {
    getState() {
      return {
        locale: "zh",
        assembly: {
          activeTab: "assembly",
          chrCtgs: [
            { assemblyCtgId: 2, name: "ctg-alpha" },
            { assemblyCtgId: 8, name: "ctg-beta" },
          ],
          trackSelectedCtgIds: [],
          selectedDeletedCtgRecordIds: [],
          hiddenPrimaryCtgIds: [],
          supportMirroredCtgs: [],
          supportDatasetId: null,
          subview: {
            summary: null,
            trackPairHiddenCtgs: [],
            trackPairSelectedCtgs: [],
          },
          ...assemblyOverrides,
        },
      };
    },
  };
}

function createContextMenuActionsCapture(calls = []) {
  const capture = (name) => (...args) => {
    calls.push({ name, args });
  };
  return {
    enterSubviewFromTrackSelections: capture("enterSubviewFromTrackSelections"),
    enterSubviewFromCandidates: capture("enterSubviewFromCandidates"),
    setSubviewTrackPairCtgHidden: capture("setSubviewTrackPairCtgHidden"),
    toggleSubviewContigFlip: capture("toggleSubviewContigFlip"),
    moveContextSubviewMemberToOtherLane: capture("moveContextSubviewMemberToOtherLane"),
    removeContextSubviewMember: capture("removeContextSubviewMember"),
    deleteSelectedSubviewTrackPairCtgs: capture("deleteSelectedSubviewTrackPairCtgs"),
    clearSubviewTrackPairHiddenCtgs: capture("clearSubviewTrackPairHiddenCtgs"),
    setSelectedPrimaryTrackCtgsHidden: capture("setSelectedPrimaryTrackCtgsHidden"),
    deleteSelectedTrackCtgs: capture("deleteSelectedTrackCtgs"),
    runBatchDeleteTrackCtgs: capture("runBatchDeleteTrackCtgs"),
    restoreSelectedDeletedCtgs: capture("restoreSelectedDeletedCtgs"),
    canEditTrackCtg() {
      return true;
    },
    addFinalPathContigRelativeToSegment: capture("addFinalPathContigRelativeToSegment"),
    addFinalPathGapRelativeToSegment: capture("addFinalPathGapRelativeToSegment"),
    deleteFinalPathSegment: capture("deleteFinalPathSegment"),
    flipFinalPathSegment: capture("flipFinalPathSegment"),
    openDegapSettings: capture("openDegapSettings"),
    requestDegapGapJob: capture("requestDegapGapJob"),
    requestDegapTelseekerJob: capture("requestDegapTelseekerJob"),
    toggleSupportTrackCtgMirror: capture("toggleSupportTrackCtgMirror"),
    togglePrimaryTrackCtgHidden: capture("togglePrimaryTrackCtgHidden"),
    toggleSubviewAnchorEdge: capture("toggleSubviewAnchorEdge"),
    copySubviewAnchorWithOffset: capture("copySubviewAnchorWithOffset"),
    deleteSubviewManualAnchor: capture("deleteSubviewManualAnchor"),
    appendTrackContigToFinalPath: capture("appendTrackContigToFinalPath"),
    addTrackContigToPhasedTrack: capture("addTrackContigToPhasedTrack"),
    removePhasedTrackItem: capture("removePhasedTrackItem"),
    deletePhasedTrack: capture("deletePhasedTrack"),
    importAddCtgIntoTrack: capture("importAddCtgIntoTrack"),
    setActiveHitsTrack: capture("setActiveHitsTrack"),
    setAssemblyActionFeedback: capture("setAssemblyActionFeedback"),
    openAssemblyContextMenuAt: capture("openAssemblyContextMenuAt"),
    applyEditorAction: capture("applyEditorAction"),
    promptForRenameCtg() {
      return "";
    },
    promptForDeleteShorterThanLength() {
      return "";
    },
    buildRenameCtgActionArgs() {
      return null;
    },
    confirm() {
      return true;
    },
    rerender: capture("rerender"),
  };
}

test("resolveAssemblyCtgContextTarget parses track node mirror metadata", () => {
  const target = {
    closest(selector) {
      if (selector !== "[data-track-contig-id][data-track-role]") {
        return null;
      }
      return {
        getAttribute(name) {
          if (name === "data-track-contig-id") return "30";
          if (name === "data-track-role") return "support";
          if (name === "data-track-is-mirror") return "1";
          if (name === "data-track-dataset-id") return "22";
          return null;
        },
      };
    },
  };

  assert.deepEqual(resolveAssemblyCtgContextTarget(target), {
    assemblyCtgId: 30,
    trackRole: "support",
    isMirror: true,
    datasetId: 22,
  });
});

test("resolveDeletedCtgContextTarget parses deleted ctg target metadata", () => {
  const target = {
    closest(selector) {
      if (selector !== "[data-deleted-ctg-record-id]") {
        return null;
      }
      return {
        getAttribute(name) {
          if (name === "data-deleted-ctg-record-id") return "9101";
          if (name === "data-deleted-assembly-ctg-id") return "77";
          return null;
        },
      };
    },
  };

  assert.deepEqual(resolveDeletedCtgContextTarget(target), {
    deletedCtgRecordId: 9101,
    assemblyCtgId: 77,
  });
});

test("resolveFinalPathGraphSegmentContextTarget parses graph segment metadata", () => {
  const target = {
    closest(selector) {
      if (selector === ".final-path-card[data-final-path-view-mode='graph']") {
        return {};
      }
      if (selector === "[data-final-path-segment-id][data-final-path-segment-type]") {
        return {
          getAttribute(name) {
            if (name === "data-final-path-segment-id") return "seg-2";
            if (name === "data-final-path-segment-type") return "gap";
            return null;
          },
        };
      }
      return null;
    },
  };

  assert.deepEqual(resolveFinalPathGraphSegmentContextTarget(target), {
    segmentId: "seg-2",
    segmentType: "gap",
  });
});

test("resolveSubviewTrackPairContextTarget parses dataset and mirror metadata", () => {
  const target = {
    closest(selector) {
      if (selector !== "[data-subview-track-pair-role][data-subview-track-pair-contig-id]") {
        return null;
      }
      return {
        getAttribute(name) {
          if (name === "data-subview-track-pair-role") return "support";
          if (name === "data-subview-track-pair-contig-id") return "30";
          if (name === "data-subview-track-pair-dataset-id") return "22";
          if (name === "data-subview-track-pair-is-mirror") return "1";
          if (name === "data-subview-track-slot") return "top";
          if (name === "data-subview-track-ref-orient") return "-";
          if (name === "data-subview-track-pair-phased-track-id") return "101";
          if (name === "data-subview-track-pair-phased-track-item-id") return "9001";
          if (name === "data-subview-track-pair-phased-haplotype-key") return "A";
          if (name === "data-subview-composition-entity-key") return "assembly:30";
          return null;
        },
      };
    },
  };

  assert.deepEqual(resolveSubviewTrackPairContextTarget(target), {
    assemblyCtgId: 30,
    trackRole: "support",
    datasetId: 22,
    isMirror: true,
    slot: "top",
    refOrient: "-",
    phasedTrackId: 101,
    phasedTrackItemId: 9001,
    phasedHaplotypeKey: "A",
    compositionEntityKey: "assembly:30",
  });
});

test("buildAssemblyContextMenuItems exposes move and remove for every Subview mode", async () => {
  const host = {};
  const baseContext = {
    assemblyCtgId: 30,
    slot: "top",
    trackRole: "support",
    datasetId: 22,
  };
  for (const mode of ["2-contig", "track-pair", "composition"]) {
    const calls = [];
    const store = createStore({ subview: { summary: { mode } } });
    const items = buildAssemblyContextMenuItems({
      subviewTrackPairContext: {
        ...baseContext,
        ...(mode === "composition" ? { compositionEntityKey: "assembly:30" } : {}),
      },
      store,
      host,
      actions: createContextMenuActionsCapture(calls),
    });
    assert.deepEqual(items.map((item) => item.label), [
      "加入 Final Path",
      "移至另一轨",
      "翻转 Contig",
      "删除 Contig",
    ]);
    await items[1].run();
    assert.equal(calls.at(-1).name, "moveContextSubviewMemberToOtherLane");
    assert.equal(calls.at(-1).args[2].assemblyCtgId, 30);
    assert.equal(calls.at(-1).args[2].entityKey || "", mode === "composition" ? "assembly:30" : "");
    await items[3].run();
    assert.equal(
      calls.at(-1).name,
      mode === "track-pair" ? "setSubviewTrackPairCtgHidden" : "removeContextSubviewMember",
    );
  }
});

test("resolveSubviewAnchorEdgeContextTarget parses anchor edge metadata", () => {
  const target = {
    closest(selector) {
      if (selector !== "[data-subview-anchor-hit-key][data-subview-anchor-edge]") {
        return null;
      }
      return {
        getAttribute(name) {
          if (name === "data-subview-anchor-hit-key") return "hit-1";
          if (name === "data-subview-anchor-edge") return "left";
          if (name === "data-subview-anchor-active") return "1";
          return null;
        },
      };
    },
  };

  assert.deepEqual(resolveSubviewAnchorEdgeContextTarget(target), {
    kind: "evidence",
    hitKey: "hit-1",
    edge: "left",
    active: true,
    topEndpointKey: "",
    bottomEndpointKey: "",
    topContigId: null,
    bottomContigId: null,
    topCutBp: null,
    bottomCutBp: null,
    topLengthBp: null,
    bottomLengthBp: null,
    topName: "",
    bottomName: "",
    topSourceLabel: "",
    bottomSourceLabel: "",
    topSourceRole: "",
    bottomSourceRole: "",
    topSourceKind: "",
    bottomSourceKind: "",
    topSourceName: "",
    bottomSourceName: "",
    topX: null,
    bottomX: null,
    activeOriginalEdges: [],
  });
});

test("resolveSubviewAnchorEdgeContextTarget collects active original edges from the same subview", () => {
  let panel = null;
  const createEdgeNode = (values) => ({
    closest(selector) {
      return selector === "[data-subview-panel='1']" ? panel : null;
    },
    getAttribute(name) {
      return values[name] ?? null;
    },
  });
  const sourceNode = createEdgeNode({
    "data-subview-anchor-kind": "evidence",
    "data-subview-anchor-hit-key": "hit-left",
    "data-subview-anchor-edge": "right",
    "data-subview-anchor-active": "1",
    "data-subview-anchor-top-endpoint-key": "top-10",
    "data-subview-anchor-bottom-endpoint-key": "bottom-30",
    "data-subview-anchor-top-contig-id": "10",
    "data-subview-anchor-bottom-contig-id": "30",
    "data-subview-anchor-top-cut-bp": "400",
    "data-subview-anchor-bottom-cut-bp": "500",
    "data-subview-anchor-top-length-bp": "1000",
    "data-subview-anchor-bottom-length-bp": "900",
    "data-subview-anchor-top-name": "ctg_top",
    "data-subview-anchor-bottom-name": "ctg_bottom",
    "data-subview-anchor-top-source-label": "LGZ · primary",
    "data-subview-anchor-bottom-source-label": "User track",
    "data-subview-anchor-top-source-role": "primary",
    "data-subview-anchor-bottom-source-role": "support",
    "data-subview-anchor-top-source-kind": "mother",
    "data-subview-anchor-bottom-source-kind": "mirror",
    "data-subview-anchor-top-source-name": "hifiasm",
    "data-subview-anchor-bottom-source-name": "flye",
    "data-subview-anchor-top-x": "60.5",
    "data-subview-anchor-bottom-x": "20.25",
  });
  const partnerNode = createEdgeNode({
    "data-subview-anchor-kind": "evidence",
    "data-subview-anchor-hit-key": "hit-right",
    "data-subview-anchor-edge": "left",
    "data-subview-anchor-active": "1",
    "data-subview-anchor-top-endpoint-key": "top-10",
    "data-subview-anchor-bottom-endpoint-key": "bottom-31",
    "data-subview-anchor-top-contig-id": "10",
    "data-subview-anchor-bottom-contig-id": "31",
    "data-subview-anchor-top-cut-bp": "200",
    "data-subview-anchor-bottom-cut-bp": "700",
    "data-subview-anchor-top-length-bp": "1000",
    "data-subview-anchor-bottom-length-bp": "1100",
    "data-subview-anchor-top-x": "40.5",
    "data-subview-anchor-bottom-x": "80.25",
  });
  panel = {
    querySelectorAll() {
      return [sourceNode, partnerNode];
    },
  };
  const target = {
    closest(selector) {
      return selector === "[data-subview-anchor-hit-key][data-subview-anchor-edge]"
        ? sourceNode
        : null;
    },
  };

  const context = resolveSubviewAnchorEdgeContextTarget(target);
  assert.equal(context.topX, 60.5);
  assert.equal(context.bottomX, 20.25);
  assert.equal(context.topName, "ctg_top");
  assert.equal(context.bottomSourceLabel, "User track");
  assert.equal(context.topSourceRole, "primary");
  assert.equal(context.bottomSourceKind, "mirror");
  assert.equal(context.bottomSourceName, "flye");
  assert.deepEqual(
    context.activeOriginalEdges.map((edge) => [edge.hitKey, edge.edge, edge.topX, edge.bottomX]),
    [
      ["hit-left", "right", 60.5, 20.25],
      ["hit-right", "left", 40.5, 80.25],
    ],
  );
});

test("resolveSubviewFragmentContextTarget parses fragment metadata", () => {
  const target = {
    closest(selector) {
      if (selector !== "[data-subview-fragment-key][data-subview-fragment-contig-id]") {
        return null;
      }
      return {
        getAttribute(name) {
          if (name === "data-subview-fragment-key") return "8:1-500";
          if (name === "data-subview-fragment-contig-id") return "8";
          if (name === "data-subview-fragment-role") return "primary";
          if (name === "data-subview-fragment-start") return "1";
          if (name === "data-subview-fragment-end") return "500";
          if (name === "data-subview-fragment-ctg-name") return "Ctg8";
          if (name === "data-subview-fragment-dataset-id") return "11";
          if (name === "data-subview-fragment-is-mirror") return "0";
          if (name === "data-subview-fragment-slot") return "bottom";
          if (name === "data-subview-fragment-ref-orient") return "-";
          if (name === "data-subview-fragment-source-kind") return "ref_segment";
          if (name === "data-subview-fragment-reference-chr-id") return "1";
          if (name === "data-subview-fragment-reference-chr-name") return "Chr01";
          if (name === "data-subview-fragment-segment-start-bp") return "1001";
          if (name === "data-subview-fragment-segment-end-bp") return "2000";
          if (name === "data-subview-fragment-phased-track-id") return "102";
          if (name === "data-subview-fragment-phased-track-item-id") return "9002";
          if (name === "data-subview-fragment-phased-haplotype-key") return "B";
          return null;
        },
      };
    },
  };

  assert.deepEqual(resolveSubviewFragmentContextTarget(target), {
    fragmentKey: "8:1-500",
    assemblyCtgId: 8,
    trackRole: "primary",
    start: 1,
    end: 500,
    ctgName: "Ctg8",
    datasetId: 11,
    isMirror: false,
    slot: "bottom",
    refOrient: "-",
    sourceKind: "ref_segment",
    referenceChrId: 1,
    referenceChrName: "Chr01",
    segmentStartBp: 1001,
    segmentEndBp: 2000,
    phasedTrackId: 102,
    phasedTrackItemId: 9002,
    phasedHaplotypeKey: "B",
  });
});

test("resolveTrackLabelContextTarget parses the ref track label without mirror metadata", () => {
  const target = {
    closest(selector) {
      if (selector !== "[data-track-label-role][data-track-label-selectable='1']") {
        return null;
      }
      return {
        getAttribute(name) {
          if (name === "data-track-label-role") return "ref";
          if (name === "data-track-label-source") return "mother";
          if (name === "data-track-label-is-mirror") return "0";
          if (name === "data-track-label-dataset-id") return "0";
          return null;
        },
      };
    },
  };

  assert.deepEqual(resolveTrackLabelContextTarget(target), {
    trackRole: "ref",
    source: "mother",
    isMirror: false,
    datasetId: null,
    phasedTrackId: null,
    phasedHaplotypeKey: "",
  });
});

test("buildAssemblyContextMenuItems keeps ref track context free of mirror and edit actions", () => {
  const items = buildAssemblyContextMenuItems({
    ctgContext: {
      assemblyCtgId: 9001,
      trackRole: "ref",
      isMirror: false,
      datasetId: null,
      sourceKind: "ref_segment",
      referenceChrName: "Chr01",
      segmentStart: 1,
      segmentEnd: 5000,
    },
    trackLabelContext: null,
    subviewTrackPairContext: null,
    subviewHitContext: null,
    subviewAnchorEdgeContext: null,
    subviewFragmentContext: null,
    deletedCtgContext: null,
    finalPathSegmentContext: null,
    memberNode: null,
    host: {},
    store: createStore({
      refTrackMembers: [
        {
          assemblyCtgId: 9001,
          sourceKind: "ref_segment",
          name: "ref_Chr01:1-5000",
        },
      ],
    }),
    actions: createContextMenuActionsCapture([]),
  });

  const labels = items.map((item) => item.label);
  assert.equal(labels.some((label) => /mirror/i.test(label)), false);
  assert.equal(labels.some((label) => /重命名|rename/i.test(label)), false);
  assert.equal(labels.some((label) => /翻转|flip/i.test(label)), false);
});

test("buildAssemblyContextMenuItems passes ref fragment metadata through append-to-path", async () => {
  const calls = [];
  const host = {};
  const store = createStore({
    refTrackMembers: [
      {
        assemblyCtgId: 9001,
        sourceKind: "ref_segment",
        referenceChrId: 1,
        referenceChrName: "Chr01",
        segmentStartBp: 1001,
        segmentEndBp: 2000,
        name: "ref_Chr01:1001-2000",
      },
    ],
  });

  const items = buildAssemblyContextMenuItems({
    ctgContext: null,
    trackLabelContext: null,
    subviewTrackPairContext: null,
    subviewHitContext: null,
    subviewAnchorEdgeContext: null,
    subviewFragmentContext: {
      fragmentKey: "9001:1-500",
      assemblyCtgId: 9001,
      slot: "top",
      trackRole: "ref",
      start: 1,
      end: 500,
      ctgName: "ref_Chr01:1001-2000",
      datasetId: null,
      isMirror: false,
      refOrient: "-",
      sourceKind: "ref_segment",
      referenceChrId: 1,
      referenceChrName: "Chr01",
      segmentStartBp: 1001,
      segmentEndBp: 2000,
    },
    deletedCtgContext: null,
    finalPathSegmentContext: null,
    memberNode: null,
    store,
    host,
    actions: createContextMenuActionsCapture(calls),
  });

  const item = items.find((entry) => entry.label === "加入 Final Path");
  assert.ok(item);
  await item.run();
  assert.deepEqual(calls.at(-1), {
    name: "appendTrackContigToFinalPath",
    args: [
      host,
      store,
      {
        assemblyCtgId: 9001,
        slot: "top",
        trackRole: "ref",
        datasetId: null,
        isMirror: false,
        refOrient: "-",
        start: 1,
        end: 500,
        sourceKind: "ref_segment",
        referenceChrId: 1,
        referenceChrName: "Chr01",
        segmentStartBp: 1001,
        segmentEndBp: 2000,
      },
    ],
  });
});

test("buildAssemblyContextMenuItems shows batch actions when multiple primary track ctgs are selected", async () => {
  const store = createStore({
    trackSelectedCtgIds: [2, 8],
  });
  const calls = [];
  const host = {};

  const items = buildAssemblyContextMenuItems({
    ctgContext: null,
    trackLabelContext: null,
    subviewTrackPairContext: null,
    deletedCtgContext: null,
    memberNode: null,
    store,
    host,
    actions: createContextMenuActionsCapture(calls),
  });

  assert.ok(items.some((item) => item.label === "隐藏已框选 Contig（2）"));
  assert.ok(items.some((item) => item.label === "解除隐藏已框选 Contig（2）"));
  assert.ok(items.some((item) => item.label === "删除已框选 Contig（2）"));
  const deleteItem = items.find((item) => item.label === "删除已框选 Contig（2）");
  await deleteItem.run();
  assert.deepEqual(calls.at(-1), {
    name: "deleteSelectedTrackCtgs",
    args: [host, store, [2, 8]],
  });
});

test("buildAssemblyContextMenuItems deletes primary track ctgs shorter than prompted threshold from the track label", async () => {
  const store = createStore({
    chrCtgs: [
      { assemblyCtgId: 2, name: "ctg-short-a", totalLength: 99999 },
      { assemblyCtgId: 8, name: "ctg-long", totalLength: 100000 },
      { assemblyCtgId: 13, name: "ctg-short-b", totalLength: 500 },
    ],
  });
  const calls = [];
  const host = {};
  const actions = createContextMenuActionsCapture(calls);
  actions.promptForDeleteShorterThanLength = () => "100000";
  actions.confirm = (message) => {
    calls.push({ name: "confirm", args: [message] });
    return true;
  };

  const items = buildAssemblyContextMenuItems({
    ctgContext: null,
    trackLabelContext: {
      trackRole: "primary",
      source: "mother",
      isMirror: false,
      datasetId: null,
    },
    subviewTrackPairContext: null,
    deletedCtgContext: null,
    memberNode: null,
    store,
    host,
    actions,
  });

  const item = items.find((entry) => entry.label === "删除小于指定长度的 Contig...");
  assert.ok(item);
  await item.run();

  assert.deepEqual(calls, [
    {
      name: "deleteSelectedTrackCtgs",
      args: [host, store, [2, 13], {
        confirmMessage: "将删除当前染色体中 2 个小于 100000 bp 的主数据集 Contig，是否继续？",
      }],
    },
  ]);
});

test("buildAssemblyContextMenuItems waits for async shorter-than threshold input", async () => {
  const store = createStore({
    chrCtgs: [
      { assemblyCtgId: 2, name: "ctg-short-a", totalLength: 99999 },
      { assemblyCtgId: 8, name: "ctg-long", totalLength: 100000 },
      { assemblyCtgId: 13, name: "ctg-short-b", totalLength: 500 },
    ],
  });
  const calls = [];
  const host = {};
  const actions = createContextMenuActionsCapture(calls);
  let resolveThreshold = null;
  actions.promptForDeleteShorterThanLength = () => new Promise((resolve) => {
    resolveThreshold = resolve;
  });
  actions.confirm = (message) => {
    calls.push({ name: "confirm", args: [message] });
    return true;
  };

  const items = buildAssemblyContextMenuItems({
    ctgContext: null,
    trackLabelContext: {
      trackRole: "primary",
      source: "mother",
      isMirror: false,
      datasetId: null,
    },
    subviewTrackPairContext: null,
    deletedCtgContext: null,
    memberNode: null,
    store,
    host,
    actions,
  });

  const item = items.find((entry) => entry.label === "删除小于指定长度的 Contig...");
  assert.ok(item);
  const pending = item.run();
  await Promise.resolve();
  assert.deepEqual(calls, []);

  resolveThreshold("100000");
  await pending;
  assert.deepEqual(calls, [
    {
      name: "deleteSelectedTrackCtgs",
      args: [host, store, [2, 13], {
        confirmMessage: "将删除当前染色体中 2 个小于 100000 bp 的主数据集 Contig，是否继续？",
      }],
    },
  ]);
});

test("buildAssemblyContextMenuItems reports when no primary ctgs are shorter than the threshold", async () => {
  const store = createStore({
    chrCtgs: [
      { assemblyCtgId: 2, name: "ctg-a", totalLength: 100000 },
      { assemblyCtgId: 8, name: "ctg-b", totalLength: 200000 },
    ],
  });
  const calls = [];
  const host = {};
  const actions = createContextMenuActionsCapture(calls);
  actions.promptForDeleteShorterThanLength = () => "100000";
  actions.confirm = (message) => {
    calls.push({ name: "confirm", args: [message] });
    return true;
  };

  const items = buildAssemblyContextMenuItems({
    ctgContext: null,
    trackLabelContext: {
      trackRole: "primary",
      source: "mother",
      isMirror: false,
      datasetId: null,
    },
    subviewTrackPairContext: null,
    deletedCtgContext: null,
    memberNode: null,
    store,
    host,
    actions,
  });

  const item = items.find((entry) => entry.label === "删除小于指定长度的 Contig...");
  assert.ok(item);
  await item.run();

  assert.deepEqual(calls, [
    {
      name: "setAssemblyActionFeedback",
      args: [host, store, {
        actionStatus: "没有小于 100000 bp 的主数据集 Contig。",
      }],
    },
  ]);
});

test("buildAssemblyContextMenuItems exposes track-pair move, flip, and remove actions", async () => {
  const store = createStore({
    subview: {
      summary: {
        mode: "track-pair",
      },
      trackPairHiddenCtgs: [],
      trackPairSelectedCtgs: [],
    },
    supportChrCtgs: [
      {
        assemblyCtgId: 30,
        name: "support-top",
        assignedChrName: "Chr01",
        memberCount: 1,
        totalLength: 20000,
        anchorStart: 320,
      },
    ],
  });
  const calls = [];
  const host = {};

  const items = buildAssemblyContextMenuItems({
    ctgContext: null,
    trackLabelContext: null,
    subviewTrackPairContext: {
      trackRole: "support",
      assemblyCtgId: 30,
      slot: "top",
    },
    deletedCtgContext: null,
    memberNode: null,
    store,
    host,
    actions: createContextMenuActionsCapture(calls),
  });

  assert.ok(items.some((item) => item.label === "移至另一轨"));
  assert.ok(items.some((item) => item.label === "翻转 Contig"));
  assert.ok(items.some((item) => item.label === "删除 Contig"));
  const flipItem = items.find((item) => item.label === "翻转 Contig");
  const removeItem = items.find((item) => item.label === "删除 Contig");
  await flipItem.run();
  assert.deepEqual(calls.at(-1), {
    name: "toggleSubviewContigFlip",
    args: [host, store, {
      slot: "top",
      assemblyCtgId: 30,
    }],
  });
  await removeItem.run();
  assert.deepEqual(calls.at(-1), {
    name: "setSubviewTrackPairCtgHidden",
    args: [host, store, { trackRole: "support", contigId: 30, hidden: true }],
  });
});

test("buildAssemblyContextMenuItems shows restore action for deleted contig selections", async () => {
  const store = createStore({
    selectedDeletedCtgRecordIds: [9101],
  });
  const calls = [];
  const host = {};

  const items = buildAssemblyContextMenuItems({
    ctgContext: null,
    trackLabelContext: null,
    subviewTrackPairContext: null,
    deletedCtgContext: null,
    memberNode: null,
    store,
    host,
    actions: createContextMenuActionsCapture(calls),
  });

  const item = items.find((entry) => entry.label === "撤销删除已框选 Contig（1）");
  assert.ok(item);
  await item.run();
  assert.deepEqual(calls.at(-1), {
    name: "restoreSelectedDeletedCtgs",
    args: [host, store, [9101]],
  });
});

test("buildAssemblyContextMenuItems does not show enter-subview-ctg when two contig candidates are selected", () => {
  const store = createStore({
    subview: {
      mode: "2-contig",
      selectedAContigId: 2,
      selectedARole: "primary",
      selectedBContigId: 30,
      selectedBRole: "support",
      message: "",
      error: "",
      summary: null,
      trackPairHiddenCtgs: [],
      trackPairSelectedCtgs: [],
    },
  });
  const items = buildAssemblyContextMenuItems({
    ctgContext: null,
    trackLabelContext: null,
    subviewTrackPairContext: null,
    deletedCtgContext: null,
    memberNode: null,
    store,
    host: {},
    actions: createContextMenuActionsCapture(),
  });

  assert.ok(items.every((item) => item.label !== "进入局部视图 · Contig"));
});

test("buildAssemblyContextMenuItems does not show track-mode Subview entry in main-view context menu", () => {
  const store = createStore({
    subview: {
      selectedTrackSelections: [
        { role: "primary", source: "mother", datasetId: 11, isMirror: false },
        { role: "support", source: "mother", datasetId: 22, isMirror: false },
      ],
      trackPairHiddenCtgs: [],
      trackPairSelectedCtgs: [],
      summary: null,
    },
  });
  const items = buildAssemblyContextMenuItems({
    ctgContext: null,
    trackLabelContext: null,
    subviewTrackPairContext: null,
    deletedCtgContext: null,
    memberNode: null,
    store,
    host: {},
    actions: createContextMenuActionsCapture(),
  });

  assert.ok(items.every((item) => item.label !== "进入局部视图 · 轨道"));
});

test("buildAssemblyContextMenuItems exposes anchor-on when a subview edge is inactive", async () => {
  const calls = [];
  const host = {};
  const store = createStore();
  const items = buildAssemblyContextMenuItems({
    ctgContext: null,
    trackLabelContext: null,
    subviewTrackPairContext: null,
    deletedCtgContext: null,
    finalPathSegmentContext: null,
    subviewAnchorEdgeContext: {
      hitKey: "hit-1",
      edge: "left",
      active: false,
    },
    memberNode: null,
    store,
    host,
    actions: createContextMenuActionsCapture(calls),
  });

  assert.deepEqual(items.map((item) => item.label), ["启用锚点"]);
  await items[0].run();
  assert.deepEqual(calls.at(-1), {
    name: "toggleSubviewAnchorEdge",
    args: [host, store, { hitKey: "hit-1", edge: "left", active: true }],
  });
});

test("buildAssemblyContextMenuItems exposes anchor-off when a subview edge is active", () => {
  const items = buildAssemblyContextMenuItems({
    ctgContext: null,
    trackLabelContext: null,
    subviewTrackPairContext: null,
    deletedCtgContext: null,
    finalPathSegmentContext: null,
    subviewAnchorEdgeContext: {
      hitKey: "hit-1",
      edge: "left",
      active: true,
    },
    memberNode: null,
    store: createStore(),
    host: {},
    actions: createContextMenuActionsCapture(),
  });

  assert.deepEqual(items.map((item) => item.label), ["关闭锚点", "复制偏移锚点"]);
});

test("buildAssemblyContextMenuItems exposes unified fragment actions in 2-contig mode", async () => {
  const calls = [];
  const host = {};
  const store = createStore();
  const items = buildAssemblyContextMenuItems({
    ctgContext: null,
    trackLabelContext: null,
    subviewTrackPairContext: null,
    deletedCtgContext: null,
    finalPathSegmentContext: null,
    subviewFragmentContext: {
      fragmentKey: "8:1-500",
      assemblyCtgId: 8,
      slot: "bottom",
      trackRole: "primary",
      start: 1,
      end: 500,
      ctgName: "Ctg8",
      datasetId: 11,
      isMirror: false,
      refOrient: "-",
    },
    memberNode: null,
    store,
    host,
    contextPoint: { clientX: 100, clientY: 120 },
    actions: createContextMenuActionsCapture(calls),
  });

  assert.deepEqual(items.map((item) => item.label), [
    "加入 Final Path",
    "移至另一轨",
    "翻转 Contig",
    "删除 Contig",
  ]);

  await items[0].run();
  assert.deepEqual(calls.at(-1), {
    name: "appendTrackContigToFinalPath",
    args: [host, store, {
      assemblyCtgId: 8,
      slot: "bottom",
      trackRole: "primary",
      datasetId: 11,
      isMirror: false,
      refOrient: "-",
      start: 1,
      end: 500,
      sourceKind: undefined,
      referenceChrId: undefined,
      referenceChrName: undefined,
      segmentStartBp: undefined,
      segmentEndBp: undefined,
    }],
  });

  assert.equal(items[2].disabled, true, "legacy handlers cannot safely edit a clicked interval");
  const callCount = calls.length;
  assert.equal(await items[2].run(), false);
  assert.equal(calls.length, callCount, "must not flip the whole parent as a fallback");
});

test("buildAssemblyContextMenuItems offers phased append targets for subview-ctg fragments", async () => {
  const calls = [];
  const host = {};
  const store = createStore({
    selectedChrName: "Chr01",
    isChrPhased: true,
    phasedChrTracks: [
      { phasedTrackId: 101, haplotypeKey: "A", label: "Chr01A", items: [] },
      { phasedTrackId: 102, haplotypeKey: "B", label: "Chr01B", items: [] },
    ],
  });
  const items = buildAssemblyContextMenuItems({
    ctgContext: null,
    trackLabelContext: null,
    subviewTrackPairContext: null,
    deletedCtgContext: null,
    finalPathSegmentContext: null,
    subviewFragmentContext: {
      fragmentKey: "8:1-500",
      assemblyCtgId: 8,
      slot: "bottom",
      trackRole: "primary",
      start: 1,
      end: 500,
      ctgName: "Ctg8",
      datasetId: 11,
      isMirror: false,
      refOrient: "-",
    },
    memberNode: null,
    store,
    host,
    actions: createContextMenuActionsCapture(calls),
  });

  assert.deepEqual(
    items.map((item) => item.label).filter((label) => label.startsWith("加入 Final Path ")),
    ["加入 Final Path A", "加入 Final Path B"],
  );
  assert.equal(items.some((item) => item.label === "加入 Final Path"), false);

  await items.find((item) => item.label === "加入 Final Path B").run();
  assert.deepEqual(calls.at(-1), {
    name: "appendTrackContigToFinalPath",
    args: [
      host,
      store,
      {
        assemblyCtgId: 8,
        slot: "bottom",
        trackRole: "primary",
        datasetId: 11,
        isMirror: false,
        refOrient: "-",
        start: 1,
        end: 500,
        sourceKind: undefined,
        referenceChrId: undefined,
        referenceChrName: undefined,
        segmentStartBp: undefined,
        segmentEndBp: undefined,
      },
      {
        targetChrName: "Chr01B",
        activePhasedTrackKey: "B",
      },
    ],
  });
});

test("buildAssemblyContextMenuItems offers all phased append targets for phased subview fragments", async () => {
  const calls = [];
  const host = {};
  const store = createStore({
    selectedChrName: "Chr01",
    isChrPhased: true,
    phasedChrTracks: [
      { phasedTrackId: 101, haplotypeKey: "A", label: "Chr01A", items: [] },
      { phasedTrackId: 102, haplotypeKey: "B", label: "Chr01B", items: [] },
    ],
  });
  const items = buildAssemblyContextMenuItems({
    ctgContext: null,
    trackLabelContext: null,
    subviewTrackPairContext: null,
    deletedCtgContext: null,
    finalPathSegmentContext: null,
    subviewFragmentContext: {
      fragmentKey: "2:1-500",
      assemblyCtgId: 2,
      slot: "top",
      trackRole: "phased",
      start: 1,
      end: 500,
      ctgName: "Ctg2",
      datasetId: 11,
      isMirror: false,
      refOrient: "+",
      phasedTrackId: 101,
      phasedTrackItemId: 9001,
      phasedHaplotypeKey: "A",
    },
    memberNode: null,
    store,
    host,
    actions: createContextMenuActionsCapture(calls),
  });

  assert.deepEqual(
    items.map((item) => item.label).filter((label) => label.startsWith("加入 Final Path ")),
    ["加入 Final Path A", "加入 Final Path B"],
  );

  await items.find((item) => item.label === "加入 Final Path B").run();
  assert.equal(calls.at(-1).name, "appendTrackContigToFinalPath");
  assert.equal(calls.at(-1).args[2].phasedHaplotypeKey, "A");
  assert.deepEqual(calls.at(-1).args[3], {
    targetChrName: "Chr01B",
    activePhasedTrackKey: "B",
  });
});

test("buildAssemblyContextMenuItems offers all phased append targets in subview-track mode", async () => {
  const calls = [];
  const host = {};
  const store = createStore({
    selectedChrName: "Chr01",
    isChrPhased: true,
    phasedChrTracks: [
      { phasedTrackId: 101, haplotypeKey: "A", label: "Chr01A", items: [] },
      { phasedTrackId: 102, haplotypeKey: "B", label: "Chr01B", items: [] },
    ],
    subview: {
      summary: {
        mode: "track-pair",
        topTrack: { role: "phased", phasedTrackId: 101, haplotypeKey: "A" },
        bottomTrack: { role: "primary" },
      },
      trackPairHiddenCtgs: [],
      trackPairSelectedCtgs: [],
    },
  });
  const items = buildAssemblyContextMenuItems({
    ctgContext: null,
    trackLabelContext: null,
    subviewTrackPairContext: {
      assemblyCtgId: 2,
      slot: "top",
      trackRole: "phased",
      datasetId: null,
      isMirror: false,
      refOrient: "+",
      phasedTrackId: 101,
      phasedTrackItemId: 9001,
      phasedHaplotypeKey: "A",
    },
    deletedCtgContext: null,
    memberNode: null,
    store,
    host,
    actions: createContextMenuActionsCapture(calls),
  });

  assert.deepEqual(
    items.map((item) => item.label).filter((label) => label.startsWith("加入 Final Path ")),
    ["加入 Final Path A", "加入 Final Path B"],
  );

  await items.find((item) => item.label === "加入 Final Path B").run();
  assert.deepEqual(calls.at(-1), {
    name: "appendTrackContigToFinalPath",
    args: [
      host,
      store,
      {
        assemblyCtgId: 2,
        slot: "top",
        trackRole: "phased",
        datasetId: null,
        isMirror: false,
        refOrient: "+",
        phasedTrackId: 101,
        phasedTrackItemId: 9001,
        phasedHaplotypeKey: "A",
      },
      {
        targetChrName: "Chr01B",
        activePhasedTrackKey: "B",
      },
    ],
  });
});

test("buildAssemblyContextMenuItems exposes fragment-local subview actions in track-pair mode", async () => {
  const calls = [];
  const host = {};
  const store = createStore({
    subview: {
      summary: {
        mode: "track-pair",
      },
      trackPairHiddenCtgs: [],
      trackPairSelectedCtgs: [],
    },
  });
  const items = buildAssemblyContextMenuItems({
    ctgContext: null,
    trackLabelContext: null,
    subviewTrackPairContext: null,
    deletedCtgContext: null,
    finalPathSegmentContext: null,
    subviewFragmentContext: {
      fragmentKey: "30:1-500",
      assemblyCtgId: 30,
      slot: "top",
      trackRole: "support",
      start: 1,
      end: 500,
      ctgName: "Ctg30",
      datasetId: 22,
      isMirror: false,
      refOrient: "-",
    },
    memberNode: null,
    store,
    host,
    contextPoint: { clientX: 100, clientY: 120 },
    actions: createContextMenuActionsCapture(calls),
  });

  assert.deepEqual(items.map((item) => item.label), [
    "加入 Final Path",
    "移至另一轨",
    "翻转 Contig",
    "删除 Contig",
  ]);

  for (const item of items.slice(1)) {
    assert.equal(item.disabled, true);
    assert.equal(await item.run(), false);
  }
  assert.equal(calls.length, 0, "a missing interval editor must not silently mutate the whole parent");
});

test("buildAssemblyContextMenuItems exposes final-path graph ctg actions", async () => {
  const calls = [];
  const host = {};
  const store = createStore();

  const items = buildAssemblyContextMenuItems({
    ctgContext: null,
    trackLabelContext: null,
    subviewTrackPairContext: null,
    deletedCtgContext: null,
    finalPathSegmentContext: {
      segmentId: "seg-1",
      segmentType: "ctg",
    },
    memberNode: null,
    store,
    host,
    actions: createContextMenuActionsCapture(calls),
  });

  assert.deepEqual(
    items.map((item) => item.label),
    ["删除", "翻转", "添加 Gap", "添加 Contig"],
  );
  assert.deepEqual(items[2].children.map((item) => item.label), ["在左侧", "在右侧"]);
  assert.deepEqual(items[3].children.map((item) => item.label), ["在左侧", "在右侧"]);

  await items[2].children[0].run();
  assert.deepEqual(calls.at(-1), {
    name: "addFinalPathGapRelativeToSegment",
    args: [host, store, { segmentId: "seg-1", placement: "before" }],
  });

  await items[3].children[1].run();
  assert.deepEqual(calls.at(-1), {
    name: "addFinalPathContigRelativeToSegment",
    args: [host, store, { segmentId: "seg-1", placement: "after" }],
  });
});

test("buildAssemblyContextMenuItems exposes Add Gap Refinement Task with 4 tools and omits legacy DEGAP", async () => {
  const calls = [];
  const host = {};
  const store = createStore({
    selectedChrName: "Chr01",
    finalPathByChr: {
      Chr01: {
        mode: "segments",
        chrName: "Chr01",
        segments: [
          { segmentId: "seg-1", type: "ctg", assemblyCtgId: 2, ctgName: "left", overallLen: 100, start: 1, end: 100 },
          { segmentId: "seg-2", type: "gap", gapSizeBp: 100 },
          { segmentId: "seg-3", type: "ctg", assemblyCtgId: 8, ctgName: "right", overallLen: 100, start: 1, end: 100 },
        ],
      },
    },
    degap: {
      manualRefinement: {
        loci: [{ chr: "Chr01", kind: "gap", segmentId: "seg-2", tools: ["degap"] }],
      },
    },
  });

  const items = buildAssemblyContextMenuItems({
    ctgContext: null,
    trackLabelContext: null,
    subviewTrackPairContext: null,
    deletedCtgContext: null,
    finalPathSegmentContext: {
      segmentId: "seg-2",
      segmentType: "gap",
    },
    memberNode: null,
    store,
    host,
    actions: {
      ...createContextMenuActionsCapture(calls),
      registerManualRefinementLocus: (...args) => calls.push({ name: "registerManualRefinementLocus", args }),
    },
  });

  assert.deepEqual(items.map((item) => item.label), ["删除", "添加 Gap 精修任务"]);
  assert.deepEqual(items[1].children.map((item) => item.label), [
    "✓ DEGAP GapFiller",
    "TGS-GapCloser",
    "quarTeT",
    "LR_Gapcloser",
  ]);
  assert.equal(items[1].children[0].disabled, false);
  assert.equal(items[1].children[0].selected, true);
  assert.equal(items[1].children[1].disabled, false);
  assert.equal(items[1].children[1].selected, false);
  assert.equal(items[1].children.every((child) => child.keepOpen === true && child.toggleable === true), true);

  await items[0].run();
  assert.deepEqual(calls.at(-1), {
    name: "deleteFinalPathSegment",
    args: [host, store, { segmentId: "seg-2" }],
  });
  await items[1].children[1].run();
  assert.deepEqual(calls.at(-1), {
    name: "registerManualRefinementLocus",
    args: [host, store, {
      chrName: "Chr01",
      kind: "gap",
      segmentId: "seg-2",
      tool: "tgsgapcloser",
      toggle: true,
    }],
  });
});

test("buildAssemblyContextMenuItems places DEGAP TelSeeker directly in top-level menu for terminal contigs", async () => {
  const calls = [];
  const host = {};
  const store = createStore({
    selectedChrName: "Chr01",
    finalPathByChr: {
      Chr01: {
        mode: "segments",
        chrName: "Chr01",
        segments: [
          { segmentId: "left", type: "ctg", assemblyCtgId: 2, ctgName: "left", overallLen: 100, start: 1, end: 100 },
          { segmentId: "gap-1", type: "gap", gapSizeBp: 100 },
          { segmentId: "middle", type: "ctg", assemblyCtgId: 8, ctgName: "middle", overallLen: 100, start: 1, end: 100 },
          { segmentId: "gap-2", type: "gap", gapSizeBp: 100 },
          { segmentId: "right", type: "ctg", assemblyCtgId: 9, ctgName: "right", overallLen: 100, start: 1, end: 100 },
        ],
      },
    },
  });
  const actions = {
    ...createContextMenuActionsCapture(calls),
    registerManualRefinementLocus: (...args) => calls.push({ name: "registerManualRefinementLocus", args }),
  };
  const buildItems = (segmentId) => buildAssemblyContextMenuItems({
    ctgContext: null,
    trackLabelContext: null,
    subviewTrackPairContext: null,
    deletedCtgContext: null,
    finalPathSegmentContext: { segmentId, segmentType: "ctg" },
    memberNode: null,
    store,
    host,
    actions,
  });

  const leftItems = buildItems("left");
  assert.deepEqual(leftItems.map((item) => item.label), [
    "删除",
    "翻转",
    "添加 Gap",
    "添加 Contig",
    "添加左端粒精修任务",
  ]);
  assert.deepEqual(
    leftItems.at(-1).children.map((item) => item.label),
    ["DEGAP TelSeeker", "Teloclip", "Telocomp"],
  );
  await leftItems.at(-1).children[1].run();
  assert.deepEqual(calls.at(-1), {
    name: "registerManualRefinementLocus",
    args: [host, store, {
      chrName: "Chr01",
      kind: "tel_left",
      segmentId: "left",
      tool: "teloclip",
      toggle: true,
    }],
  });

  assert.doesNotMatch(buildItems("middle").map((item) => item.label).join("|"), /端粒/);
});

test("buildAssemblyContextMenuItems exposes both left and right multi-tool telomere submenus for a single-contig path", async () => {
  const calls = [];
  const host = {};
  const store = createStore({
    selectedChrName: "Chr01",
    finalPathByChr: {
      Chr01: {
        mode: "segments",
        chrName: "Chr01",
        segments: [{ segmentId: "only", type: "ctg", assemblyCtgId: 2, ctgName: "only", overallLen: 100, start: 1, end: 100 }],
      },
    },
  });
  const items = buildAssemblyContextMenuItems({
    ctgContext: null,
    trackLabelContext: null,
    subviewTrackPairContext: null,
    deletedCtgContext: null,
    finalPathSegmentContext: { segmentId: "only", segmentType: "ctg" },
    memberNode: null,
    store,
    host,
    actions: {
      ...createContextMenuActionsCapture(calls),
      registerManualRefinementLocus: (...args) => calls.push({ name: "registerManualRefinementLocus", args }),
    },
  });
  assert.deepEqual(items.slice(-2).map((item) => item.label), [
    "添加左端粒精修任务",
    "添加右端粒精修任务",
  ]);
  await items.at(-1).children[2].run();
  assert.deepEqual(calls.at(-1), {
    name: "registerManualRefinementLocus",
    args: [host, store, {
      chrName: "Chr01",
      kind: "tel_right",
      segmentId: "only",
      tool: "telocomp",
      toggle: true,
    }],
  });
});

test("buildAssemblyContextMenuItems exposes append-to-path for any main-view ctg container", async () => {
  const calls = [];
  const host = {};
  const store = createStore({
    supportDatasetId: 22,
  });

  const items = buildAssemblyContextMenuItems({
    ctgContext: {
      assemblyCtgId: 30,
      trackRole: "support",
      datasetId: 22,
      isMirror: true,
    },
    trackLabelContext: null,
    subviewTrackPairContext: null,
    deletedCtgContext: null,
    memberNode: null,
    store,
    host,
    actions: createContextMenuActionsCapture(calls),
  });

  const item = items.find((entry) => entry.label === "加入 Final Path");
  assert.ok(item);
  await item.run();
  assert.deepEqual(calls.at(-1), {
    name: "appendTrackContigToFinalPath",
    args: [
      host,
      store,
      {
        assemblyCtgId: 30,
        trackRole: "support",
        datasetId: 22,
        isMirror: true,
      },
    ],
  });
});

test("buildAssemblyContextMenuItems routes main-view flip through local editor refresh", async () => {
  const calls = [];
  const host = {};
  const store = createStore();

  const items = buildAssemblyContextMenuItems({
    ctgContext: {
      assemblyCtgId: 2,
      trackRole: "primary",
    },
    trackLabelContext: null,
    subviewTrackPairContext: null,
    deletedCtgContext: null,
    memberNode: null,
    store,
    host,
    actions: createContextMenuActionsCapture(calls),
  });

  const item = items.find((entry) => entry.label === "翻转 Contig");
  assert.ok(item);
  await item.run();
  assert.deepEqual(calls.at(-1), {
    name: "applyEditorAction",
    args: [host, store, {
      action: "flip-ctg",
      args: { assemblyCtgId: 2 },
      keepCurrentCtg: true,
      localRefresh: true,
    }],
  });
});

test("buildAssemblyContextMenuItems exposes append-to-path for subview ctg containers", async () => {
  const calls = [];
  const host = {};
  const store = createStore({
    supportDatasetId: 22,
    subview: {
      summary: {
        mode: "track-pair",
      },
      trackPairHiddenCtgs: [],
      trackPairSelectedCtgs: [],
    },
  });

  const items = buildAssemblyContextMenuItems({
    ctgContext: null,
    trackLabelContext: null,
    subviewTrackPairContext: {
      assemblyCtgId: 30,
      slot: "top",
      trackRole: "support",
      datasetId: 22,
      isMirror: false,
      refOrient: "-",
    },
    deletedCtgContext: null,
    memberNode: null,
    store,
    host,
    actions: createContextMenuActionsCapture(calls),
  });

  const item = items.find((entry) => entry.label === "加入 Final Path");
  assert.ok(item);
  await item.run();
  assert.deepEqual(calls.at(-1), {
    name: "appendTrackContigToFinalPath",
    args: [
      host,
      store,
      {
        assemblyCtgId: 30,
        slot: "top",
        trackRole: "support",
        datasetId: 22,
        isMirror: false,
        refOrient: "-",
      },
    ],
  });
});

test("buildAssemblyContextMenuItems renders english labels when locale is en", () => {
  const store = createStore({
    trackSelectedCtgIds: [2, 8],
  });
  const items = buildAssemblyContextMenuItems({
    ctgContext: null,
    trackLabelContext: null,
    subviewTrackPairContext: null,
    deletedCtgContext: null,
    memberNode: null,
    store: {
      getState() {
        return {
          ...store.getState(),
          locale: "en",
        };
      },
    },
    host: {},
    actions: createContextMenuActionsCapture([]),
  });

  assert.ok(items.some((item) => item.label === "Hide Selected Contigs (2)"));
  assert.ok(items.some((item) => item.label === "Show Selected Contigs (2)"));
  assert.ok(items.some((item) => item.label === "Delete Selected Contigs (2)"));

  const subviewItems = buildAssemblyContextMenuItems({
    subviewTrackPairContext: {
      assemblyCtgId: 30,
      slot: "top",
      trackRole: "support",
      datasetId: 22,
      compositionEntityKey: "assembly:30",
    },
    store: {
      getState() {
        return {
          ...store.getState(),
          locale: "en",
          assembly: {
            ...store.getState().assembly,
            subview: { summary: { mode: "composition" } },
          },
        };
      },
    },
    host: {},
    actions: createContextMenuActionsCapture([]),
  });
  assert.ok(subviewItems.some((item) => item.label === "Move to Other Track"));
  assert.ok(subviewItems.some((item) => item.label === "Delete Contig"));
});


test("contig rename waits for app input and cancelling does not edit", async () => {
  for (const value of ["new contig", null]) {
    const calls = [];
    let resolvePrompt;
    let builtArgs = false;
    const pendingPrompt = new Promise(resolve => { resolvePrompt = resolve; });
    const items = buildAssemblyContextMenuItems({
      ctgContext: { assemblyCtgId: 2, trackRole: "primary", isMirror: false },
      store: createStore(),
      host: {},
      actions: {
        ...createContextMenuActionsCapture(calls),
        promptForRenameCtg: () => pendingPrompt,
        buildRenameCtgActionArgs(id, name) {
          builtArgs = true;
          assert.equal(name, value);
          return name ? { assemblyCtgId: id, name } : null;
        },
      },
    });
    const rename = items.find(item => /重命名/.test(item.label));
    assert.ok(rename);
    const pending = rename.run();
    assert.equal(builtArgs, false);
    assert.deepEqual(calls, []);
    resolvePrompt(value);
    await pending;
    assert.equal(builtArgs, true);
    assert.equal(calls.length, value === null ? 0 : 1);
    if (value !== null) assert.equal(calls[0].args[2].action, "rename-ctg");
  }
});

for (const locale of ["en", "zh"]) {
  test(`${locale} Final Path add menus form phrases without repeating the parent action`, async () => {
    const calls = [], host = {};
    const baseStore = createStore();
    const store = { getState: () => ({ ...baseStore.getState(), locale }) };
    const items = buildAssemblyContextMenuItems({
      finalPathSegmentContext: { segmentId: "seg_miXeD", segmentType: "ctg" },
      store, host, actions: createContextMenuActionsCapture(calls),
    });
    assert.deepEqual(items.map(item => item.label), locale === "en"
      ? ["Delete", "Flip", "Add a Gap", "Add a Contig"]
      : ["删除", "翻转", "添加 Gap", "添加 Contig"]);
    for (const [index, action] of [[2, "addFinalPathGapRelativeToSegment"], [3, "addFinalPathContigRelativeToSegment"]]) {
      const parent = items[index];
      assert.deepEqual(parent.children.map(item => item.label), locale === "en" ? ["to the Left", "to the Right"] : ["在左侧", "在右侧"]);
      for (const [side, placement] of [[0, "before"], [1, "after"]]) {
        assert.equal(parent.children[side].label.includes(parent.label), false);
        await parent.children[side].run();
        assert.deepEqual(calls.at(-1), { name: action, args: [host, store, { segmentId: "seg_miXeD", placement }] });
      }
    }
  });
}

test("primary and auxiliary mother-track labels share member management, while mirrors/ref/phased do not", async () => {
  const calls = [];
  const actions = { ...createContextMenuActionsCapture(calls), openTrackMembers: (...args) => calls.push({ name: "members", args }) };
  for (const trackRole of ["primary", "support", "ref", "phased"]) {
    for (const isMirror of [false, true]) {
      const scope = { trackRole, datasetId: 22, isMirror };
      const items = buildAssemblyContextMenuItems({ trackLabelContext: scope, store: createStore({ supportDatasetId: 22 }), host: {}, actions });
      const entry = items.find(item => item.label === "轨道成员");
      assert.equal(Boolean(entry), !isMirror && ["primary", "support"].includes(trackRole));
      if (entry) { await entry.run(); assert.equal(calls.at(-1).args[2], scope); }
    }
  }
});

test("support contig delete explicitly names the active dataset rather than using primary selection", async () => {
  const calls = [], actions = createContextMenuActionsCapture(calls);
  const items = buildAssemblyContextMenuItems({ ctgContext: { assemblyCtgId: 30, trackRole: "support", datasetId: 22, isMirror: false },
    store: createStore({ supportDatasetId: 22, trackSelectedCtgIds: [2,8], supportChrCtgs: [{ assemblyCtgId: 30 }] }), host: {}, actions });
  const entry = items.find(item => item.label === "删除 Contig"); assert.ok(entry); await entry.run();
  assert.equal(calls.at(-1).name, "deleteSelectedTrackCtgs");
  assert.deepEqual(calls.at(-1).args[2], [30]); assert.deepEqual(calls.at(-1).args[3], { trackRole: "support", datasetId: 22 });
});
