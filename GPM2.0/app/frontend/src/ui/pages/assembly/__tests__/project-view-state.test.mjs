import test from "node:test";
import assert from "node:assert/strict";

import {
  loadProjectAssemblyViewState,
  persistProjectAssemblyViewState,
} from "../project-view-state.js";

test("first assembly entry fits the main overview without changing track filters", async () => {
  for (const trackScrollState of [undefined, {}, { viewportKey: " ", scrollLeft: 320 }]) {
    const result = await loadProjectAssemblyViewState({ workspaceRoot: "/tmp/ws", projectId: 7 }, {
      async getProjectAssemblyViewState() {
        return {
          trackView: {
            visibleSpanBp: 100000000,
            supportDsCtgLen: 1000,
            alignmentLength: 10000,
            minIdentityPct: 95,
            showTelomeres: false,
          },
          trackScrollState,
        };
      },
    });
    assert.equal(result.trackView.fullRange, true);
    assert.equal(result.trackView.allowSubViewportScale, true);
    assert.equal(result.trackView.supportDsCtgLen, 1000);
    assert.equal(result.trackView.alignmentLength, 10000);
    assert.equal(result.trackView.minIdentityPct, 95);
    assert.equal(result.trackView.showTelomeres, false);
    assert.equal(result.trackScrollState.viewportKey, "");
  }
});

test("saved main viewports restore their range and scroll instead of being forced to overview", async () => {
  for (const scrollLeft of [0, 320]) {
    for (const fullRange of [false, true]) {
      const trackScrollState = { viewportKey: "7:Chr01:saved", scrollLeft };
      const result = await loadProjectAssemblyViewState({ workspaceRoot: "/tmp/ws", projectId: 7 }, {
        async getProjectAssemblyViewState() {
          return { trackView: { visibleSpanBp: 500000, fullRange }, trackScrollState };
        },
      });
      assert.equal(result.trackView.fullRange === true, fullRange);
      assert.equal(result.trackView.visibleSpanBp, 500000);
      assert.deepEqual(result.trackScrollState, trackScrollState);
    }
  }
});

test("marker visibility persists independently and survives project reload", async () => {
  let saved;
  const request = { workspaceRoot: "/tmp/ws", projectId: 7 };
  for (const trackView of [
    { showTelomeres: false, showCentromeres: true },
    { showTelomeres: true, showCentromeres: false },
    { showTelomeres: false, showCentromeres: false },
  ]) {
    await persistProjectAssemblyViewState({ ...request, trackView }, {
      async setProjectAssemblyViewState(value) { saved = structuredClone(value); return saved; },
    });
    const reloaded = await loadProjectAssemblyViewState(request, {
      async getProjectAssemblyViewState() { return saved; },
    });
    assert.equal(reloaded.trackView.showTelomeres, trackView.showTelomeres);
    assert.equal(reloaded.trackView.showCentromeres, trackView.showCentromeres);
  }
});

test("loadProjectAssemblyViewState normalizes segment-based finalPathByChr, finalPathViewMode, and membersCardCollapsed", async () => {
  const result = await loadProjectAssemblyViewState(
    {
      workspaceRoot: "/tmp/ws",
      projectId: 7,
    },
    {
      async getProjectAssemblyViewState() {
        return {
          supportDatasetId: 22,
          trackView: {},
          supportDsCtgLenRulesByChr: {
            Chr01: [{ startBp: 1, endBp: 5000000, supportDsCtgLen: 100000 }],
          },
          supportMirroredCtgs: [],
          hiddenPrimaryCtgIds: [],
          hiddenPrimaryCtgIdsByChr: { Chr01: [9, "9", 0], "": [1] },
          trackDragOffsets: [],
          subviewTrackDragOffsets: [],
          subviewAnchorStateByKey: {
            "2-contig|chr:Chr01|a|b": {
              activeAnchors: [{
                hitKey: "hit-1",
                edge: "left",
                descriptor: {
                  top: {
                    endpointKey: "a", contigId: 9, cutBp: 100, name: "ctg_a",
                    sourceRole: "primary", sourceKind: "mother", sourceName: "hifiasm",
                    sourceLabel: "localized text must be dropped",
                  },
                  bottom: {
                    endpointKey: "b", contigId: 10, cutBp: 200, name: "ctg_b",
                    sourceRole: "support", sourceKind: "mother", sourceName: "flye",
                  },
                },
              }],
              manualAnchors: [{
                manualAnchorId: "m1",
                endpointA: { endpointKey: "a", contigId: 9, cutBp: 100 },
                endpointB: { endpointKey: "b", contigId: 10, cutBp: 200 },
              }],
            },
            "": { activeAnchors: [{ hitKey: "bad", edge: "left" }] },
          },
          subviewHistoryByKey: {
            "2-contig|chr:Chr01|a|b": {
              version: 1,
              pairKey: "2-contig|chr:Chr01|a|b",
              current: { topKey: "a" },
              default: { topKey: "a" },
              past: [],
              forward: [],
              updatedAt: "2026-08-28T00:00:00.000Z",
            },
          },
          trackScrollState: {},
          subviewTrackScrollState: {},
          finalPathTrackScrollState: {
            viewportKey: "7:Chr01:graph:10000:10",
            scrollLeft: 320,
          },
          membersCardCollapsed: false,
          finalPathViewMode: "degap",
          degapProjectState: {
            settingsPanelDismissed: true,
            collapsedJobCardChrNames: ["Chr01", "Chr01", "Chr02"],
            jobs: [{
              jobId: "CtgA_vs_CtgB_Left-job",
              left: { assemblyCtgId: 9, start: 1200, end: 1 },
              right: { assemblyCtgId: 10, start: 1, end: 800 },
            }],
          },
          finalPathByChr: {
            Chr01: {
              mode: "segments",
              chrName: "Chr01",
              segments: [
                {
                  segmentId: "seg-1",
                  type: "ctg",
                  assemblyCtgId: 9,
                  datasetName: "",
                  ctgName: "flye_ctg9",
                  originId: "utig4-001122l",
                  overallLen: 1200,
                  start: 1,
                  end: 1200,
                },
              ],
              updatedAt: "1",
            },
            bad: {
              mode: "unknown",
            },
          },
        };
      },
    },
  );

  assert.deepEqual(result.finalPathByChr, {
    Chr01: {
      mode: "segments",
      chrName: "Chr01",
      totalLength: 1200,
      segments: [
        {
          segmentId: "seg-1",
          type: "ctg",
          assemblyCtgId: 9,
          datasetName: "",
          ctgName: "flye_ctg9",
          originId: "utig4-001122l",
          overallLen: 1200,
          start: 1,
          end: 1200,
        },
      ],
      updatedAt: "1",
    },
  });
  assert.equal(result.finalPathViewMode, "graph");
  assert.deepEqual(result.supportDsCtgLenRulesByChr, {
    Chr01: [{ startBp: 1, endBp: 5000000, supportDsCtgLen: 100000 }],
  });
  assert.deepEqual(result.hiddenPrimaryCtgIdsByChr, { Chr01: [9] });
  assert.equal(result.membersCardCollapsed, false);
  assert.deepEqual(result.finalPathTrackScrollState, {
    viewportKey: "7:Chr01:graph:10000:10",
    scrollLeft: 320,
  });
  assert.equal(result.degapProjectState.settingsPanelDismissed, true);
  assert.deepEqual(result.degapProjectState.collapsedJobCardChrNames, ["Chr01", "Chr02"]);
  assert.equal(result.degapProjectState.jobs[0].jobId, "CtgA_vs_CtgB_Left-job");
  assert.deepEqual(result.subviewAnchorStateByKey, {
    "2-contig|chr:Chr01|a|b": {
      activeAnchors: [{
        hitKey: "hit-1",
        edge: "left",
        descriptor: {
          top: {
            endpointKey: "a", contigId: 9, cutBp: 100, name: "ctg_a",
            sourceRole: "primary", sourceKind: "mother", sourceName: "hifiasm",
          },
          bottom: {
            endpointKey: "b", contigId: 10, cutBp: 200, name: "ctg_b",
            sourceRole: "support", sourceKind: "mother", sourceName: "flye",
          },
        },
      }],
      manualAnchors: [{
        manualAnchorId: "m1",
        sourceHitKey: "",
        sourceEdge: "left",
        direction: "",
        offsetBp: null,
        endpointA: { endpointKey: "a", contigId: 9, cutBp: 100 },
        endpointB: { endpointKey: "b", contigId: 10, cutBp: 200 },
      }],
    },
  });
  assert.equal(
    result.subviewHistoryByKey["2-contig|chr:Chr01|a|b"].current.topKey,
    "a",
  );
});

test("persistProjectAssemblyViewState sends and returns normalized segment-based finalPathByChr and membersCardCollapsed", async () => {
  const sent = [];

  const result = await persistProjectAssemblyViewState(
    {
      workspaceRoot: "/tmp/ws",
      projectId: 7,
      supportDatasetId: 22,
      trackView: {},
      supportDsCtgLenRulesByChr: {
        Chr01: [{ startBp: 1, endBp: 5000000, supportDsCtgLen: 100000 }],
      },
      supportMirroredCtgs: [],
      hiddenPrimaryCtgIds: [],
      hiddenPrimaryCtgIdsByChr: { Chr01: [9, "9", 0], "": [1] },
      trackDragOffsets: [],
      subviewTrackDragOffsets: [],
      subviewAnchorStateByKey: {
        "2-contig|chr:Chr01|a|b": {
          activeAnchors: [{ hitKey: "hit-1", edge: "right" }],
          manualAnchors: [{
            endpointA: { endpointKey: "b", contigId: 10, cutBp: 200 },
            endpointB: { endpointKey: "a", contigId: 9, cutBp: 100 },
          }],
        },
      },
      subviewHistoryByKey: {
        "2-contig|chr:Chr01|a|b": {
          version: 1,
          pairKey: "2-contig|chr:Chr01|a|b",
          current: { topKey: "a" },
          default: { topKey: "a" },
          past: [],
          forward: [],
          updatedAt: "2026-08-28T00:00:00.000Z",
        },
        "composition:Chr02": {
          version: 2,
          pairKey: "composition:Chr02",
          current: {
            kind: "composition",
            composition: {
              members: [{
                assemblyCtgId: 11,
                source: { role: "primary", datasetId: 1 },
                label: "ctg11",
                lengthBp: 1000,
                lane: "top",
                xBp: -250,
              }],
            },
          },
          default: {
            kind: "composition",
            composition: { members: [] },
          },
          past: [],
          forward: [],
          viewport: { bpPerPx: 25, leftBp: 500, topPx: 0 },
          updatedAt: "2026-09-05T00:00:00.000Z",
        },
      },
      trackScrollState: {},
      subviewTrackScrollState: {},
      finalPathTrackScrollState: {
        viewportKey: "7:Chr01:graph:10000:10",
        scrollLeft: 320,
      },
      membersCardCollapsed: false,
      finalPathViewMode: "table",
      degapProjectState: {
        settingsPanelDismissed: true,
        collapsedJobCardChrNames: ["Chr01"],
        jobs: [{
          jobId: "CtgA_vs_CtgB_Right-job",
          left: { assemblyCtgId: 9, start: 1, end: 1200 },
          right: { assemblyCtgId: 10, start: 800, end: 1 },
        }],
      },
      finalPathByChr: {
        Chr01: {
          mode: "segments",
          chrName: "Chr01",
          segments: [
            {
              segmentId: "seg-1",
              type: "ctg",
              assemblyCtgId: 9,
              datasetName: "",
              ctgName: "flye_ctg9",
              originId: "utig4-001122l",
              overallLen: 1200,
              start: 1,
              end: 1200,
            },
          ],
          updatedAt: "1",
        },
        broken: {
          mode: "unknown",
        },
      },
    },
    {
      async setProjectAssemblyViewState(payload) {
        sent.push(payload);
        return payload;
      },
    },
  );

  assert.deepEqual(sent[0].finalPathByChr, {
    Chr01: {
      mode: "segments",
      chrName: "Chr01",
      totalLength: 1200,
      segments: [
        {
          segmentId: "seg-1",
          type: "ctg",
          assemblyCtgId: 9,
          datasetName: "",
          ctgName: "flye_ctg9",
          originId: "utig4-001122l",
          overallLen: 1200,
          start: 1,
          end: 1200,
        },
      ],
      updatedAt: "1",
    },
  });
  assert.deepEqual(result.finalPathByChr, sent[0].finalPathByChr);
  assert.deepEqual(sent[0].supportDsCtgLenRulesByChr, {
    Chr01: [{ startBp: 1, endBp: 5000000, supportDsCtgLen: 100000 }],
  });
  assert.deepEqual(result.supportDsCtgLenRulesByChr, sent[0].supportDsCtgLenRulesByChr);
  assert.equal(sent[0].finalPathViewMode, "table");
  assert.deepEqual(sent[0].hiddenPrimaryCtgIdsByChr, { Chr01: [9] });
  assert.deepEqual(result.hiddenPrimaryCtgIdsByChr, { Chr01: [9] });
  assert.equal(result.finalPathViewMode, "table");
  assert.deepEqual(sent[0].subviewAnchorStateByKey, {
    "2-contig|chr:Chr01|a|b": {
      activeAnchors: [{ hitKey: "hit-1", edge: "right" }],
      manualAnchors: [{
        manualAnchorId: "manual:a:100:b:200",
        sourceHitKey: "",
        sourceEdge: "left",
        direction: "",
        offsetBp: null,
        endpointA: { endpointKey: "a", contigId: 9, cutBp: 100 },
        endpointB: { endpointKey: "b", contigId: 10, cutBp: 200 },
      }],
    },
  });
  assert.deepEqual(result.subviewAnchorStateByKey, sent[0].subviewAnchorStateByKey);
  assert.deepEqual(result.subviewHistoryByKey, sent[0].subviewHistoryByKey);
  assert.deepEqual(sent[0].subviewHistoryByKey["composition:Chr02"].viewport, {
    bpPerPx: 25,
    leftBp: 500,
    topPx: 0,
  });
  assert.equal(sent[0].membersCardCollapsed, false);
  assert.equal(result.membersCardCollapsed, false);
  assert.deepEqual(sent[0].finalPathTrackScrollState, {
    viewportKey: "7:Chr01:graph:10000:10",
    scrollLeft: 320,
  });
  assert.deepEqual(result.finalPathTrackScrollState, {
    viewportKey: "7:Chr01:graph:10000:10",
    scrollLeft: 320,
  });
  assert.equal(sent[0].degapProjectState.settingsPanelDismissed, true);
  assert.deepEqual(sent[0].degapProjectState.collapsedJobCardChrNames, ["Chr01"]);
  assert.deepEqual(result.degapProjectState.collapsedJobCardChrNames, ["Chr01"]);
  assert.equal(result.degapProjectState.jobs[0].jobId, "CtgA_vs_CtgB_Right-job");
});

test("loadProjectAssemblyViewState defaults membersCardCollapsed to true", async () => {
  const result = await loadProjectAssemblyViewState(
    {
      workspaceRoot: "/tmp/ws",
      projectId: 7,
    },
    {
      async getProjectAssemblyViewState() {
        return {
          supportDatasetId: null,
          trackView: {},
        };
      },
    },
  );

  assert.equal(result.membersCardCollapsed, true);
});

test("project view round-trip preserves LGZ anchor origin and assembly coordinates", async () => {
  let payload;
  const result = await persistProjectAssemblyViewState({
    workspaceRoot: "/tmp/ws",
    projectId: 7,
    subviewAnchorStateByKey: {
      pair: {
        manualAnchors: [{
          manualAnchorId: "grt-copy:origin",
          coordinateSpace: "assembly",
          origin: {
            kind: "grt",
            originId: "origin",
            baselineKey: "baseline",
            chrName: "Chr01",
            connectionKind: "gap",
            endpointSources: [
              { assemblyCtgId: 1, sourcePosition: 100, segmentId: "left", pathOrder: 0 },
              { assemblyCtgId: 2, sourcePosition: 200, segmentId: "right", pathOrder: 2 },
            ],
          },
          endpointA: {
            endpointKey: "top", contigId: 1, cutBp: 901, lengthBp: 1000, baseOrientation: "-",
          },
          endpointB: {
            endpointKey: "bottom", contigId: 2, cutBp: 200, lengthBp: 1000, baseOrientation: "+",
          },
        }],
      },
    },
  }, {
    async setProjectAssemblyViewState(value) { payload = value; return value; },
  });

  const sent = payload.subviewAnchorStateByKey.pair.manualAnchors[0];
  const returned = result.subviewAnchorStateByKey.pair.manualAnchors[0];
  assert.equal(sent.coordinateSpace, "assembly");
  assert.equal(sent.origin.originId, "origin");
  assert.equal(sent.origin.connectionKind, "gap");
  assert.equal(sent.endpointA.baseOrientation, "+");
  assert.equal(sent.endpointB.baseOrientation, "-");
  assert.deepEqual(returned, sent);
});

test("loadProjectAssemblyViewState falls back legacy finalPathViewMode log to graph without mutating finalPathByChr", async () => {
  const rawEntry = {
    mode: "segments",
    chrName: "Chr01",
    totalLength: 1200,
    segments: [
      {
        segmentId: "seg-1",
        type: "ctg",
        assemblyCtgId: 9,
        datasetName: "hifiasm",
        ctgName: "ptg000009l",
        originId: "ptg000009l",
        overallLen: 1200,
        start: 1,
        end: 1200,
      },
    ],
    updatedAt: "1",
  };
  const result = await loadProjectAssemblyViewState(
    {
      workspaceRoot: "/tmp/ws",
      projectId: 7,
    },
    {
      async getProjectAssemblyViewState() {
        return {
          finalPathViewMode: "log",
          finalPathByChr: { Chr01: rawEntry },
        };
      },
    },
  );

  assert.equal(result.finalPathViewMode, "graph");
  assert.deepEqual(result.finalPathByChr, { Chr01: rawEntry });
});

test("trackView.showReference false persists across project reload while default ON stays omitted", async () => {
  let saved;
  const request = { workspaceRoot: "/tmp/ws", projectId: 7 };
  await persistProjectAssemblyViewState(
    { ...request, trackView: { showReference: false } },
    {
      async setProjectAssemblyViewState(value) {
        saved = structuredClone(value);
        return saved;
      },
    },
  );
  assert.equal(saved.trackView.showReference, false);
  const reloadedOff = await loadProjectAssemblyViewState(request, {
    async getProjectAssemblyViewState() {
      return saved;
    },
  });
  assert.equal(reloadedOff.trackView.showReference, false);

  await persistProjectAssemblyViewState(
    { ...request, trackView: { showReference: true } },
    {
      async setProjectAssemblyViewState(value) {
        saved = structuredClone(value);
        return saved;
      },
    },
  );
  assert.equal(Object.hasOwn(saved.trackView, "showReference"), false);
  const reloadedOn = await loadProjectAssemblyViewState(request, {
    async getProjectAssemblyViewState() {
      return saved;
    },
  });
  assert.equal(Object.hasOwn(reloadedOn.trackView, "showReference"), false);
});
