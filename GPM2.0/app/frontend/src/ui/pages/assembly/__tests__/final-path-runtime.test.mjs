import test from "node:test";
import assert from "node:assert/strict";

import {
  buildFinalPathAppendPreview,
  addFinalPathContigRelativeToSegment,
  addFinalPathGapRelativeToSegment,
  appendTrackContigToFinalPath,
  appendFinalPathRow,
  createEmptyFinalPathRow,
  flipFinalPathSegment,
  moveFinalPathRow,
  removeFinalPathRow,
  restoreFinalPathFromGrtBaseline,
  updateFinalPathRow,
} from "../final-path-runtime.js";
import { resolveGrtResultContext } from "../grt-result-state.js";
import { normalizeGrtProjectView } from "../grt-state.js";

function createStore(assemblyOverrides = {}) {
  let state = {
    locale: "zh",
    session: {
      workspacePath: "/tmp/ws",
      projectId: 7,
      projectName: "projA",
    },
    initializer: {
      datasets: [
        { datasetId: 11, name: "hifiasm", label: "hifiasm" },
        { datasetId: 22, name: "flye", label: "flye" },
      ],
      existingProjects: [{ projectId: 7, primaryDatasetId: 11, supportDatasetIds: [22] }],
    },
    assembly: {
      selectedChrName: "Chr01",
      supportDatasetId: 22,
      finalPathViewMode: "graph",
      trackView: {},
      supportMirroredCtgs: [],
      hiddenPrimaryCtgIds: [],
      trackDragOffsets: [],
      subviewTrackDragOffsets: [],
      trackScrollState: {},
      subviewTrackScrollState: {},
      finalPathByChr: {},
      chrCtgs: [
        {
          assemblyCtgId: 9,
          name: "Ctg9",
          originId: "utig4-001122l",
          totalLength: 1200,
          datasetId: 11,
        },
      ],
      supportChrCtgs: [
        {
          assemblyCtgId: 30,
          name: "Ctg30",
          originId: "contig_98",
          totalLength: 2200,
          datasetId: 22,
        },
      ],
      ...assemblyOverrides,
    },
  };
  return {
    getState() {
      return state;
    },
    setState(nextState) {
      state = {
        ...state,
        ...nextState,
      };
    },
  };
}

function createDeps(overrides = {}) {
  return {
    confirm() {
      return true;
    },
    async persistProjectAssemblyViewState(payload) {
      return payload;
    },
    rerender() {},
    ...overrides,
  };
}

test("appendTrackContigToFinalPath creates the first ctg segment when current chr has no path", async () => {
  const store = createStore();
  const persisted = [];
  let rerenderCount = 0;

  await appendTrackContigToFinalPath(
    {},
    store,
    {
      assemblyCtgId: 9,
      trackRole: "primary",
      isMirror: false,
      datasetId: 11,
    },
    createDeps({
      async persistProjectAssemblyViewState(payload) {
        persisted.push(payload);
        return payload;
      },
      rerender() {
        rerenderCount += 1;
      },
    }),
  );

  const entry = store.getState().assembly.finalPathByChr.Chr01;
  assert.equal(entry.mode, "segments");
  assert.equal(entry.segments.length, 1);
  assert.deepEqual(entry.segments[0], {
    segmentId: "seg-1",
    type: "ctg",
    assemblyCtgId: 9,
    datasetName: "hifiasm",
    ctgName: "Ctg9",
    originId: "utig4-001122l",
    overallLen: 1200,
    start: 1,
    end: 1200,
  });
  assert.equal(entry.totalLength, 1200);
  assert.equal(persisted.length, 1);
  assert.equal(rerenderCount, 1);
});

test("appendTrackContigToFinalPath appends after existing segments instead of overwriting", async () => {
  const store = createStore({
    finalPathByChr: {
      Chr01: {
        mode: "segments",
        chrName: "Chr01",
        segments: [
          {
            segmentId: "seg-1",
            type: "ctg",
            assemblyCtgId: 30,
            datasetName: "flye",
            ctgName: "Ctg30",
            overallLen: 2200,
            start: 1,
            end: 2200,
          },
        ],
      },
    },
  });

  await appendTrackContigToFinalPath(
    {},
    store,
    {
      assemblyCtgId: 9,
      trackRole: "primary",
      isMirror: false,
      datasetId: 11,
    },
    createDeps(),
  );

  assert.equal(store.getState().assembly.finalPathByChr.Chr01.segments.length, 2);
  assert.equal(store.getState().assembly.finalPathByChr.Chr01.segments[0].assemblyCtgId, 30);
  assert.equal(store.getState().assembly.finalPathByChr.Chr01.segments[1].assemblyCtgId, 9);
});

test("a semantic Final Path edit clears both current-chromosome LGZ result switches", async () => {
  const baselineEntry = {
    mode: "segments",
    chrName: "Chr01",
    grtDisplayAvailable: true,
    segments: [{
      segmentId: "seg-1",
      type: "ctg",
      assemblyCtgId: 30,
      datasetName: "flye",
      ctgName: "Ctg30",
      originId: "contig_98",
      overallLen: 2200,
      start: 1,
      end: 2200,
    }],
  };
  const store = createStore({
    grtResultDisplayByChr: { Chr01: { main: true, subview: true } },
    grtProjectView: {
      recipe: { finalPathSchemaVersion: "2" },
      baselineFinalPathByChr: { Chr01: baselineEntry },
    },
    finalPathByChr: {
      Chr01: baselineEntry,
    },
  });
  let grtConsumerRerenders = 0;

  await appendTrackContigToFinalPath(
    {},
    store,
    { assemblyCtgId: 9, trackRole: "primary", isMirror: false, datasetId: 11 },
    createDeps({
      rerenderGrtResultConsumers() {
        grtConsumerRerenders += 1;
      },
    }),
  );

  assert.deepEqual(
    store.getState().assembly.grtResultDisplayByChr.Chr01,
    { main: false, subview: false },
  );
  const editedGrtContext = resolveGrtResultContext(store.getState().assembly);
  assert.deepEqual(
    {
      available: editedGrtContext.available,
      mainEnabled: editedGrtContext.mainEnabled,
      subviewEnabled: editedGrtContext.subviewEnabled,
    },
    { available: false, mainEnabled: false, subviewEnabled: false },
  );
  assert.equal(grtConsumerRerenders, 1);
});

test("a Final Path edit does not refresh LGZ consumers while availability stays false", async () => {
  const store = createStore({
    finalPathByChr: {
      Chr01: {
        mode: "segments",
        chrName: "Chr01",
        segments: [{ segmentId: "seg-1", type: "gap", gapSizeBp: 100 }],
      },
    },
  });
  let grtConsumerRerenders = 0;

  await appendFinalPathRow(
    {},
    store,
    createDeps({
      rerenderGrtResultConsumers() {
        grtConsumerRerenders += 1;
      },
    }),
  );

  assert.equal(grtConsumerRerenders, 0);
});

test("appendFinalPathRow writes to the active final-path haplotype key", async () => {
  const store = createStore({
    isChrPhased: true,
    activePhasedTrackKey: "B",
    activeFinalPathKey: "B",
    phasedChrTracks: [
      { haplotypeKey: "A", label: "Chr01A" },
      { haplotypeKey: "B", label: "Chr01B" },
    ],
    finalPathByChr: {
      Chr01: {
        mode: "segments",
        chrName: "Chr01",
        segments: [{ segmentId: "parent", type: "gap", gapSizeBp: 100 }],
      },
    },
  });

  await appendFinalPathRow({}, store, createDeps());

  assert.equal(store.getState().assembly.finalPathByChr.Chr01.segments.length, 1);
  assert.equal(store.getState().assembly.finalPathByChr.Chr01B.chrName, "Chr01B");
  assert.deepEqual(store.getState().assembly.finalPathByChr.Chr01B.segments, [
    { segmentId: "seg-1", type: "gap", gapSizeBp: 100 },
  ]);
});

test("appendTrackContigToFinalPath preserves reversed orientation from the current track ctg", async () => {
  const store = createStore({
    chrCtgs: [
      {
        assemblyCtgId: 9,
        name: "Ctg9",
        originId: "utig4-001122l",
        totalLength: 1200,
        datasetId: 11,
        refOrient: "-",
      },
    ],
  });

  await appendTrackContigToFinalPath(
    {},
    store,
    {
      assemblyCtgId: 9,
      trackRole: "primary",
      isMirror: false,
      datasetId: 11,
    },
    createDeps(),
  );

  assert.deepEqual(store.getState().assembly.finalPathByChr.Chr01.segments, [
    {
      segmentId: "seg-1",
      type: "ctg",
      assemblyCtgId: 9,
      datasetName: "hifiasm",
      ctgName: "Ctg9",
      originId: "utig4-001122l",
      overallLen: 1200,
      start: 1200,
      end: 1,
    },
  ]);
});

test("appendTrackContigToFinalPath lets subview-local orientation override source ctg orient", async () => {
  const store = createStore({
    chrCtgs: [
      {
        assemblyCtgId: 9,
        name: "Ctg9",
        originId: "utig4-001122l",
        totalLength: 1200,
        datasetId: 11,
        orient: "+",
        refOrient: "+",
      },
    ],
  });

  await appendTrackContigToFinalPath(
    {},
    store,
    {
      assemblyCtgId: 9,
      trackRole: "primary",
      isMirror: false,
      datasetId: 11,
      refOrient: "-",
    },
    createDeps(),
  );

  assert.deepEqual(store.getState().assembly.finalPathByChr.Chr01.segments, [
    {
      segmentId: "seg-1",
      type: "ctg",
      assemblyCtgId: 9,
      datasetName: "hifiasm",
      ctgName: "Ctg9",
      originId: "utig4-001122l",
      overallLen: 1200,
      start: 1200,
      end: 1,
    },
  ]);
});

test("appendTrackContigToFinalPath preserves an explicit fragment start/end range", async () => {
  const store = createStore();

  await appendTrackContigToFinalPath(
    {},
    store,
    {
      assemblyCtgId: 9,
      trackRole: "primary",
      isMirror: false,
      datasetId: 11,
      start: 101,
      end: 500,
    },
    createDeps(),
  );

  assert.deepEqual(store.getState().assembly.finalPathByChr.Chr01.segments, [
    {
      segmentId: "seg-1",
      type: "ctg",
      assemblyCtgId: 9,
      datasetName: "hifiasm",
      ctgName: "Ctg9",
      originId: "utig4-001122l",
      overallLen: 1200,
      start: 101,
      end: 500,
    },
  ]);
});

test("appendTrackContigToFinalPath preserves origin id for mirrored support contigs", async () => {
  const store = createStore({
    supportMirroredCtgs: [
      {
        assemblyCtgId: 1929,
        datasetId: 22,
        datasetName: "canu2",
        name: "Ctg1929",
        originId: "ptg0001929l",
        totalLength: 11955319,
        startBp: 1,
        endBp: 11955319,
        lengthBp: 11955319,
      },
    ],
  });

  await appendTrackContigToFinalPath(
    {},
    store,
    {
      assemblyCtgId: 1929,
      trackRole: "support",
      isMirror: true,
      datasetId: 22,
      start: 1,
      end: 11703605,
    },
    createDeps(),
  );

  assert.deepEqual(store.getState().assembly.finalPathByChr.Chr01.segments, [
    {
      segmentId: "seg-1",
      type: "ctg",
      assemblyCtgId: 1929,
      datasetName: "canu2",
      ctgName: "Ctg1929",
      originId: "ptg0001929l",
      overallLen: 11955319,
      start: 1,
      end: 11703605,
    },
  ]);
});

test("appendTrackContigToFinalPath appends ref segments as bounded final-path members", async () => {
  const store = createStore({
    refTrackMembers: [
      {
        assemblyCtgId: 9001,
        sourceKind: "ref_segment",
        referenceChrId: 1,
        referenceChrName: "Chr01",
        name: "ref_Chr01:5101-10100",
        segmentStartBp: 5101,
        segmentEndBp: 10100,
        totalLength: 5000,
        refOrient: "+",
        hits: [],
      },
    ],
  });

  await appendTrackContigToFinalPath(
    {},
    store,
    {
      assemblyCtgId: 9001,
      trackRole: "ref",
      sourceKind: "ref_segment",
      referenceChrName: "Chr01",
      segmentStart: 5101,
      segmentEnd: 10100,
    },
    createDeps(),
  );

  assert.deepEqual(store.getState().assembly.finalPathByChr.Chr01.segments, [
    {
      segmentId: "seg-1",
      type: "ctg",
      sourceKind: "ref_segment",
      assemblyCtgId: 9001,
      referenceChrId: 1,
      referenceChrName: "Chr01",
      datasetName: "",
      ctgName: "ref_Chr01:5101-10100",
      originId: "Chr01",
      overallLen: 5000,
      memberStartBp: 5101,
      memberEndBp: 10100,
      start: 1,
      end: 5000,
    },
  ]);
});

test("updateFinalPathRow keeps ref segment ranges inside the original gap-bounded member", async () => {
  const store = createStore({
    finalPathByChr: {
      Chr01: {
        mode: "segments",
        chrName: "Chr01",
        segments: [
          {
            segmentId: "seg-1",
            type: "ctg",
            sourceKind: "ref_segment",
            assemblyCtgId: 9001,
            referenceChrId: 1,
            referenceChrName: "Chr01",
            datasetName: "",
            ctgName: "ref_Chr01:5101-10100",
            originId: "Chr01",
            overallLen: 5000,
            memberStartBp: 5101,
            memberEndBp: 10100,
            start: 1,
            end: 5000,
          },
        ],
      },
    },
  });

  await updateFinalPathRow(
    {},
    store,
    {
      segmentId: "seg-1",
      field: "start",
      value: "101",
    },
    createDeps(),
  );

  assert.equal(store.getState().assembly.finalPathByChr.Chr01.segments[0].ctgName, "ref_Chr01:5201-10100");
  assert.equal(store.getState().assembly.finalPathByChr.Chr01.segments[0].start, 101);

  const result = await updateFinalPathRow(
    {},
    store,
    {
      segmentId: "seg-1",
      field: "end",
      value: "5001",
    },
    createDeps(),
  );

  assert.equal(result, null);
  assert.equal(store.getState().assembly.actionError, "Start/End 超出 Ctg 区间。");
  assert.equal(store.getState().assembly.finalPathByChr.Chr01.segments[0].end, 5000);
});

test("appendTrackContigToFinalPath backfills mirror origin id from the support contig pool", async () => {
  const store = createStore({
    supportChrCtgs: [
      {
        assemblyCtgId: 3531,
        name: "Ctg3531",
        originId: "ptg0003531l",
        totalLength: 5332933,
        datasetId: 22,
      },
    ],
    supportMirroredCtgs: [
      {
        assemblyCtgId: 3531,
        datasetId: 22,
        datasetName: "canu2",
        name: "Ctg3531",
        originId: "",
        totalLength: 5332933,
        startBp: 1,
        endBp: 5332933,
        lengthBp: 5332933,
      },
    ],
  });

  await appendTrackContigToFinalPath(
    {},
    store,
    {
      assemblyCtgId: 3531,
      trackRole: "support",
      isMirror: true,
      datasetId: 22,
      start: 1881287,
      end: 5332933,
    },
    createDeps(),
  );

  assert.equal(store.getState().assembly.finalPathByChr.Chr01.segments[0].originId, "ptg0003531l");
});

test("appendTrackContigToFinalPath projects reversed display fragments into original source coordinates", async () => {
  const store = createStore({
    chrCtgs: [
      {
        assemblyCtgId: 9,
        name: "Ctg9",
        originId: "utig4-001122l",
        totalLength: 1200,
        datasetId: 11,
        refOrient: "-",
      },
    ],
  });

  await appendTrackContigToFinalPath(
    {},
    store,
    {
      assemblyCtgId: 9,
      trackRole: "primary",
      isMirror: false,
      datasetId: 11,
      start: 101,
      end: 500,
    },
    createDeps(),
  );

  assert.deepEqual(store.getState().assembly.finalPathByChr.Chr01.segments, [
    {
      segmentId: "seg-1",
      type: "ctg",
      assemblyCtgId: 9,
      datasetName: "hifiasm",
      ctgName: "Ctg9",
      originId: "utig4-001122l",
      overallLen: 1200,
      start: 1100,
      end: 701,
    },
  ]);
});

test("appendTrackContigToFinalPath canonicalizes the example2 reversed anchor fragment", async () => {
  const store = createStore({
    chrCtgs: [
      {
        assemblyCtgId: 9,
        name: "ptg000002l@Chr01",
        originId: "ptg000002l",
        totalLength: 43726252,
        datasetId: 11,
        refOrient: "-",
      },
    ],
  });

  await appendTrackContigToFinalPath(
    {},
    store,
    {
      assemblyCtgId: 9,
      trackRole: "primary",
      isMirror: false,
      datasetId: 11,
      start: 14814691,
      end: 14814725,
    },
    createDeps(),
  );

  assert.deepEqual(store.getState().assembly.finalPathByChr.Chr01.segments, [
    {
      segmentId: "seg-1",
      type: "ctg",
      assemblyCtgId: 9,
      datasetName: "hifiasm",
      ctgName: "ptg000002l@Chr01",
      originId: "ptg000002l",
      overallLen: 43726252,
      start: 28911562,
      end: 28911528,
    },
  ]);
});

test("appendTrackContigToFinalPath honors a subview-local refOrient override without mutating the source track", async () => {
  const store = createStore({
    chrCtgs: [
      {
        assemblyCtgId: 9,
        name: "Ctg9",
        originId: "utig4-001122l",
        totalLength: 1200,
        datasetId: 11,
        orient: "+",
        refOrient: "+",
      },
    ],
  });

  await appendTrackContigToFinalPath(
    {},
    store,
    {
      assemblyCtgId: 9,
      trackRole: "primary",
      isMirror: false,
      datasetId: 11,
      refOrient: "-",
      start: 101,
      end: 500,
    },
    createDeps(),
  );

  assert.equal(store.getState().assembly.chrCtgs[0].refOrient, "+");
  assert.deepEqual(store.getState().assembly.finalPathByChr.Chr01.segments, [
    {
      segmentId: "seg-1",
      type: "ctg",
      assemblyCtgId: 9,
      datasetName: "hifiasm",
      ctgName: "Ctg9",
      originId: "utig4-001122l",
      overallLen: 1200,
      start: 1100,
      end: 701,
    },
  ]);
});

test("addFinalPathContigRelativeToSegment keeps the source origin id on inserted ctg rows", async () => {
  const store = createStore({
    finalPathByChr: {
      Chr01: {
        mode: "segments",
        chrName: "Chr01",
        segments: [
          {
            segmentId: "seg-1",
            type: "ctg",
            assemblyCtgId: 9,
            datasetName: "hifiasm",
            ctgName: "Ctg9",
            originId: "utig4-001122l",
            overallLen: 1200,
            start: 1,
            end: 1200,
          },
        ],
      },
    },
  });

  await addFinalPathContigRelativeToSegment(
    {},
    store,
    {
      segmentId: "seg-1",
      placement: "before",
    },
    createDeps({
      prompt() {
        return "30";
      },
    }),
  );

  assert.equal(store.getState().assembly.finalPathByChr.Chr01.segments[0].originId, "contig_98");
});

test("appendFinalPathRow creates a default gap row", async () => {
  const store = createStore({
    finalPathByChr: {
      Chr01: {
        mode: "segments",
        chrName: "Chr01",
        segments: [
          {
            segmentId: "seg-1",
            type: "ctg",
            assemblyCtgId: 9,
            datasetName: "hifiasm",
            ctgName: "Ctg9",
            overallLen: 1200,
            start: 1,
            end: 1200,
          },
        ],
        updatedAt: "1",
      },
    },
  });
  await appendFinalPathRow({}, store, createDeps());
  const rows = store.getState().assembly.finalPathByChr.Chr01.segments;
  assert.equal(rows.length, 2);
  assert.deepEqual(rows[1], {
    segmentId: "seg-2",
    type: "gap",
    gapSizeBp: 100,
  });
});

test("appendFinalPathRow creates the first gap row when current chr has no final path yet", async () => {
  const store = createStore({
    finalPathByChr: {},
    finalPathViewMode: "table",
  });
  const persisted = [];

  await appendFinalPathRow(
    {},
    store,
    createDeps({
      async persistProjectAssemblyViewState(payload) {
        persisted.push(payload);
        return payload;
      },
    }),
  );

  assert.deepEqual(store.getState().assembly.finalPathByChr.Chr01.segments, [
    {
      segmentId: "seg-1",
      type: "gap",
      gapSizeBp: 100,
    },
  ]);
  assert.equal(persisted[0].finalPathViewMode, "table");
});

test("createEmptyFinalPathRow materializes the first real ctg row from the editable empty row", async () => {
  const store = createStore({
    finalPathByChr: {},
    finalPathViewMode: "table",
  });
  const persisted = [];

  await createEmptyFinalPathRow(
    {},
    store,
    {
      field: "ctg",
      value: "flye_Ctg30",
    },
    createDeps({
      async persistProjectAssemblyViewState(payload) {
        persisted.push(payload);
        return payload;
      },
    }),
  );

  assert.deepEqual(store.getState().assembly.finalPathByChr.Chr01.segments, [
    {
      segmentId: "seg-1",
      type: "ctg",
      assemblyCtgId: 30,
      datasetName: "flye",
      ctgName: "Ctg30",
      originId: "contig_98",
      overallLen: 2200,
      start: 1,
      end: 2200,
    },
  ]);
  assert.equal(persisted.length, 1);
  assert.equal(persisted[0].finalPathViewMode, "table");
});

test("createEmptyFinalPathRow accepts a single numeric ctg alias", async () => {
  const store = createStore({
    finalPathByChr: {},
    finalPathViewMode: "table",
    chrCtgs: [
      {
        assemblyCtgId: 2,
        name: "Ctg2",
        totalLength: 1800,
        datasetId: 11,
      },
    ],
    supportChrCtgs: [],
  });

  await createEmptyFinalPathRow(
    {},
    store,
    {
      field: "ctg",
      value: "2",
    },
    createDeps(),
  );

  assert.deepEqual(store.getState().assembly.finalPathByChr.Chr01.segments, [
    {
      segmentId: "seg-1",
      type: "ctg",
      assemblyCtgId: 2,
      datasetName: "hifiasm",
      ctgName: "Ctg2",
      overallLen: 1800,
      start: 1,
      end: 1800,
    },
  ]);
});

test("updateFinalPathRow validates Ctg and supports Gap row", async () => {
  const store = createStore({
    finalPathByChr: {
      Chr01: {
        mode: "segments",
        chrName: "Chr01",
        segments: [
          {
            segmentId: "seg-1",
            type: "ctg",
            assemblyCtgId: 9,
            datasetName: "hifiasm",
            ctgName: "Ctg9",
            overallLen: 1200,
            start: 1,
            end: 1200,
          },
        ],
        updatedAt: "1",
      },
    },
  });
  await appendFinalPathRow({}, store, createDeps());
  const draftId = "seg-2";

  const invalidResult = await updateFinalPathRow(
    {},
    store,
    {
      segmentId: draftId,
      field: "ctg",
      value: "not-exists",
    },
    createDeps(),
  );
  assert.equal(invalidResult, null);
  assert.deepEqual(store.getState().assembly.finalPathByChr.Chr01.segments[1], {
    segmentId: "seg-2",
    type: "gap",
    gapSizeBp: 100,
  });

  await updateFinalPathRow(
    {},
    store,
    {
      segmentId: draftId,
      field: "ctg",
      value: "flye_Ctg30",
    },
    createDeps(),
  );
  assert.deepEqual(store.getState().assembly.finalPathByChr.Chr01.segments[1], {
    segmentId: "seg-2",
    type: "ctg",
    assemblyCtgId: 30,
    datasetName: "flye",
    ctgName: "Ctg30",
    originId: "contig_98",
    overallLen: 2200,
    start: 1,
    end: 2200,
  });

  await updateFinalPathRow(
    {},
    store,
    {
      segmentId: draftId,
      field: "start",
      value: 2200,
    },
    createDeps(),
  );
  await updateFinalPathRow(
    {},
    store,
    {
      segmentId: draftId,
      field: "end",
      value: 1,
    },
    createDeps(),
  );
  assert.deepEqual(store.getState().assembly.finalPathByChr.Chr01.segments[1], {
    segmentId: "seg-2",
    type: "ctg",
    assemblyCtgId: 30,
    datasetName: "flye",
    ctgName: "Ctg30",
    originId: "contig_98",
    overallLen: 2200,
    start: 2200,
    end: 1,
  });

  await updateFinalPathRow(
    {},
    store,
    {
      segmentId: draftId,
      field: "ctg",
      value: "Gap",
    },
    createDeps(),
  );
  assert.deepEqual(store.getState().assembly.finalPathByChr.Chr01.segments[1], {
    segmentId: "seg-2",
    type: "gap",
    gapSizeBp: 100,
  });
});

test("updateFinalPathRow swaps start and end when orient changes", async () => {
  const store = createStore({
    finalPathByChr: {
      Chr01: {
        mode: "segments",
        chrName: "Chr01",
        segments: [
          {
            segmentId: "seg-1",
            type: "ctg",
            assemblyCtgId: 9,
            datasetName: "hifiasm",
            ctgName: "Ctg9",
            overallLen: 1200,
            start: 100,
            end: 300,
          },
        ],
      },
    },
  });

  await updateFinalPathRow(
    {},
    store,
    {
      segmentId: "seg-1",
      field: "orient",
      value: "-",
    },
    createDeps(),
  );

  assert.deepEqual(store.getState().assembly.finalPathByChr.Chr01.segments[0], {
    segmentId: "seg-1",
    type: "ctg",
    assemblyCtgId: 9,
    datasetName: "hifiasm",
    ctgName: "Ctg9",
    overallLen: 1200,
    start: 300,
    end: 100,
  });
});

test("updateFinalPathRow keeps the row unchanged when orient matches the current direction", async () => {
  const store = createStore({
    finalPathByChr: {
      Chr01: {
        mode: "segments",
        chrName: "Chr01",
        segments: [
          {
            segmentId: "seg-1",
            type: "ctg",
            assemblyCtgId: 9,
            datasetName: "hifiasm",
            ctgName: "Ctg9",
            overallLen: 1200,
            start: 300,
            end: 100,
          },
        ],
      },
    },
  });

  await updateFinalPathRow(
    {},
    store,
    {
      segmentId: "seg-1",
      field: "orient",
      value: "-",
    },
    createDeps(),
  );

  assert.deepEqual(store.getState().assembly.finalPathByChr.Chr01.segments[0], {
    segmentId: "seg-1",
    type: "ctg",
    assemblyCtgId: 9,
    datasetName: "hifiasm",
    ctgName: "Ctg9",
    overallLen: 1200,
    start: 300,
    end: 100,
  });
});

test("updateFinalPathRow toggles initial explicit negative orient back to forward", async () => {
  const store = createStore({
    finalPathByChr: {
      Chr01: {
        mode: "segments",
        chrName: "Chr01",
        segments: [
          {
            segmentId: "seg-1",
            type: "ctg",
            assemblyCtgId: 9,
            datasetName: "hifiasm",
            ctgName: "Ctg9",
            overallLen: 1200,
            orient: "-",
            start: 1,
            end: 1200,
          },
        ],
      },
    },
  });

  await updateFinalPathRow(
    {},
    store,
    {
      segmentId: "seg-1",
      field: "orient",
      value: "+",
    },
    createDeps(),
  );

  assert.deepEqual(store.getState().assembly.finalPathByChr.Chr01.segments[0], {
    segmentId: "seg-1",
    type: "ctg",
    assemblyCtgId: 9,
    datasetName: "hifiasm",
    ctgName: "Ctg9",
    overallLen: 1200,
    start: 1,
    end: 1200,
  });
});

test("addFinalPathContigRelativeToSegment inserts a prompted ctg with forward full length", async () => {
  const store = createStore({
    finalPathByChr: {
      Chr01: {
        mode: "segments",
        chrName: "Chr01",
        segments: [
          {
            segmentId: "seg-1",
            type: "ctg",
            assemblyCtgId: 9,
            datasetName: "hifiasm",
            ctgName: "Ctg9",
            overallLen: 1200,
            start: 1,
            end: 1200,
          },
        ],
      },
    },
  });

  let resolvePrompt;
  const pendingPrompt = new Promise(resolve => { resolvePrompt = resolve; });
  const pending = addFinalPathContigRelativeToSegment(
    {},
    store,
    {
      segmentId: "seg-1",
      placement: "before",
    },
    createDeps({
      prompt() {
        return pendingPrompt;
      },
    }),
  );

  assert.equal(store.getState().assembly.finalPathByChr.Chr01.segments.length, 1);
  resolvePrompt("30");
  await pending;

  assert.deepEqual(store.getState().assembly.finalPathByChr.Chr01.segments, [
    {
      segmentId: "seg-2",
      type: "ctg",
      assemblyCtgId: 30,
      datasetName: "flye",
      ctgName: "Ctg30",
      originId: "contig_98",
      overallLen: 2200,
      start: 1,
      end: 2200,
    },
    {
      segmentId: "seg-1",
      type: "ctg",
      assemblyCtgId: 9,
      datasetName: "hifiasm",
      ctgName: "Ctg9",
      overallLen: 1200,
      start: 1,
      end: 1200,
    },
  ]);
});

test("addFinalPathGapRelativeToSegment inserts a new gap even when the target side already has a gap", async () => {
  const store = createStore({
    finalPathByChr: {
      Chr01: {
        mode: "segments",
        chrName: "Chr01",
        segments: [
          {
            segmentId: "seg-1",
            type: "ctg",
            assemblyCtgId: 9,
            datasetName: "hifiasm",
            ctgName: "Ctg9",
            overallLen: 1200,
            start: 1,
            end: 1200,
          },
          {
            segmentId: "seg-2",
            type: "gap",
            gapSizeBp: 100,
          },
        ],
      },
    },
  });
  await addFinalPathGapRelativeToSegment(
    {},
    store,
    {
      segmentId: "seg-1",
      placement: "after",
    },
    createDeps(),
  );

  assert.deepEqual(
    store.getState().assembly.finalPathByChr.Chr01.segments.map((segment) => segment.type),
    ["ctg", "gap", "gap"],
  );
  assert.notEqual(
    store.getState().assembly.finalPathByChr.Chr01.segments[1].segmentId,
    store.getState().assembly.finalPathByChr.Chr01.segments[2].segmentId,
  );
});

test("addFinalPathGapRelativeToSegment keeps repeated gap insertions as independent segments", async () => {
  const store = createStore({
    finalPathByChr: {
      Chr01: {
        mode: "segments",
        chrName: "Chr01",
        segments: [
          {
            segmentId: "seg-1",
            type: "ctg",
            assemblyCtgId: 9,
            datasetName: "hifiasm",
            ctgName: "Ctg9",
            overallLen: 1200,
            start: 1,
            end: 1200,
          },
        ],
      },
    },
  });

  await addFinalPathGapRelativeToSegment(
    {},
    store,
    {
      segmentId: "seg-1",
      placement: "after",
    },
    createDeps(),
  );
  await addFinalPathGapRelativeToSegment(
    {},
    store,
    {
      segmentId: "seg-1",
      placement: "after",
    },
    createDeps(),
  );

  assert.deepEqual(
    store.getState().assembly.finalPathByChr.Chr01.segments.map((segment) => segment.type),
    ["ctg", "gap", "gap"],
  );
  assert.notEqual(
    store.getState().assembly.finalPathByChr.Chr01.segments[1].segmentId,
    store.getState().assembly.finalPathByChr.Chr01.segments[2].segmentId,
  );
});

test("addFinalPathGapRelativeToSegment preserves the current graph scroll position during rerender", async () => {
  const persisted = [];
  const store = createStore({
    finalPathTrackView: {
      minTickUnitKb: 10000,
      maxTickCount: 10,
    },
    finalPathTrackScrollState: {
      viewportKey: "7:Chr01:graph:10000:10",
      scrollLeft: 120,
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
            datasetName: "hifiasm",
            ctgName: "Ctg9",
            overallLen: 1200,
            start: 1,
            end: 1200,
          },
        ],
      },
    },
  });
  const host = {
    querySelector(selector) {
      if (selector === "[data-final-path-graph-viewport]" || selector === ".assembly-final-path-svg-wrap") {
        return { scrollLeft: 640 };
      }
      return null;
    },
  };

  await addFinalPathGapRelativeToSegment(
    host,
    store,
    {
      segmentId: "seg-1",
      placement: "after",
    },
    createDeps({
      async persistProjectAssemblyViewState(payload) {
        persisted.push(payload);
        return payload;
      },
    }),
  );

  assert.deepEqual(store.getState().assembly.finalPathTrackScrollState, {
    viewportKey: "7:Chr01:graph:10000:10",
    scrollLeft: 640,
  });
  assert.deepEqual(persisted[0].finalPathTrackScrollState, {
    viewportKey: "7:Chr01:graph:10000:10",
    scrollLeft: 640,
  });
});

test("flipFinalPathSegment swaps ctg start and end", async () => {
  const store = createStore({
    finalPathByChr: {
      Chr01: {
        mode: "segments",
        chrName: "Chr01",
        segments: [
          {
            segmentId: "seg-1",
            type: "ctg",
            assemblyCtgId: 30,
            datasetName: "flye",
            ctgName: "Ctg30",
            overallLen: 2200,
            start: 50,
            end: 300,
          },
        ],
      },
    },
  });

  await flipFinalPathSegment(
    {},
    store,
    {
      segmentId: "seg-1",
    },
    createDeps(),
  );

  assert.deepEqual(store.getState().assembly.finalPathByChr.Chr01.segments, [
    {
      segmentId: "seg-1",
      type: "ctg",
      assemblyCtgId: 30,
      datasetName: "flye",
      ctgName: "Ctg30",
      overallLen: 2200,
      start: 300,
      end: 50,
    },
  ]);
});

test("moveFinalPathRow supports before/after placement and removeFinalPathRow keeps remaining order", async () => {
  const store = createStore({
    finalPathByChr: {
      Chr01: {
        mode: "segments",
        chrName: "Chr01",
        segments: [
          {
            segmentId: "seg-1",
            type: "ctg",
            assemblyCtgId: 9,
            datasetName: "hifiasm",
            ctgName: "Ctg9",
            overallLen: 1200,
            start: 1,
            end: 1200,
          },
          {
            segmentId: "seg-2",
            type: "gap",
            gapSizeBp: 100,
          },
          {
            segmentId: "seg-3",
            type: "ctg",
            assemblyCtgId: 30,
            datasetName: "flye",
            ctgName: "Ctg30",
            overallLen: 2200,
            start: 1,
            end: 2200,
          },
        ],
      },
    },
  });
  await moveFinalPathRow(
    {},
    store,
    {
      sourceSegmentId: "seg-1",
      targetSegmentId: "seg-2",
      placement: "after",
    },
    createDeps(),
  );
  assert.deepEqual(
    store.getState().assembly.finalPathByChr.Chr01.segments.map((row) => row.segmentId),
    ["seg-2", "seg-1", "seg-3"],
  );

  await moveFinalPathRow(
    {},
    store,
    {
      sourceSegmentId: "seg-3",
      targetSegmentId: "seg-2",
      placement: "before",
    },
    createDeps(),
  );
  assert.deepEqual(
    store.getState().assembly.finalPathByChr.Chr01.segments.map((row) => row.segmentId),
    ["seg-3", "seg-2", "seg-1"],
  );

  await removeFinalPathRow(
    {},
    store,
    {
      segmentId: "seg-1",
    },
    createDeps(),
  );
  assert.deepEqual(
    store.getState().assembly.finalPathByChr.Chr01.segments.map((row) => row.segmentId),
    ["seg-3", "seg-2"],
  );
});

function createGrtRestoreState() {
  const baselineEntry = {
    mode: "segments",
    chrName: "Chr01",
    grtDisplayAvailable: true,
    segments: [
      {
        segmentId: "baseline-ctg",
        type: "ctg",
        datasetName: "flye",
        ctgName: "Ctg30",
        originId: "contig_98",
        overallLen: 2200,
        start: 1,
        end: 2200,
        source: {
          dataset: "flye",
          contig: "contig_98",
          start: 1,
          end: 2200,
          orientation: "+",
        },
      },
    ],
    q4Length: 2200,
    q4Sha256: "baseline-sha",
  };
  return {
    baselineEntry,
    store: createStore({
      finalPathByChr: {
        Chr01: {
          ...baselineEntry,
          segments: [{ ...baselineEntry.segments[0], start: 2200, end: 1 }],
          q4Sha256: "edited-sha",
        },
        Chr02: {
          mode: "segments",
          chrName: "Chr02",
          segments: [{ segmentId: "other", type: "gap", gapSizeBp: 10 }],
        },
      },
      grtProjectView: {
        recipe: { finalPathSchemaVersion: "2" },
        baselineFinalPathByChr: { Chr01: baselineEntry },
      },
      grtResultDisplayByChr: { Chr01: { main: false, subview: false } },
    }),
  };
}

test("restoreFinalPathFromGrtBaseline is cancellable and leaves the edited path untouched", async () => {
  const { store } = createGrtRestoreState();
  let persistCount = 0;
  let rerenderCount = 0;
  const result = await restoreFinalPathFromGrtBaseline(
    {},
    store,
    { targetChrName: "Chr01" },
    createDeps({
      confirm() {
        return false;
      },
      async persistProjectAssemblyViewState() {
        persistCount += 1;
      },
      rerender() {
        rerenderCount += 1;
      },
    }),
  );

  assert.equal(result, null);
  assert.equal(persistCount, 0);
  assert.equal(rerenderCount, 0);
  assert.equal(store.getState().assembly.finalPathByChr.Chr01.q4Sha256, "edited-sha");
});

test("restoreFinalPathFromGrtBaseline replaces only the current chromosome and preserves hidden state", async () => {
  const { store, baselineEntry } = createGrtRestoreState();
  store.setState({
    assembly: {
      ...store.getState().assembly,
      hiddenPrimaryCtgIds: [9],
    },
  });
  const persisted = [];
  const confirms = [];
  let grtConsumerRerenders = 0;
  const result = await restoreFinalPathFromGrtBaseline(
    {},
    store,
    { targetChrName: "Chr01" },
    createDeps({
      confirm(message) {
        confirms.push(message);
        return true;
      },
      async persistProjectAssemblyViewState(payload) {
        persisted.push(payload);
        return payload;
      },
      rerenderGrtResultConsumers() {
        grtConsumerRerenders += 1;
      },
    }),
  );

  assert.equal(result.segments[0].assemblyCtgId, 30);
  assert.equal(result.segments[0].start, 1);
  assert.equal(result.segments[0].end, 2200);
  assert.deepEqual(store.getState().assembly.finalPathByChr.Chr02.segments, [
    { segmentId: "other", type: "gap", gapSizeBp: 10 },
  ]);
  assert.deepEqual(persisted[0].finalPathByChr.Chr01.segments, result.segments);
  assert.deepEqual(persisted[0].hiddenPrimaryCtgIds, [9]);
  assert.equal(confirms.length, 1);
  assert.match(confirms[0], /Chr01/);
  assert.equal(store.getState().assembly.actionError, "");
  assert.match(store.getState().assembly.actionStatus, /预计算路径/);
  assert.equal(result.q4Sha256, baselineEntry.q4Sha256);
  assert.deepEqual(
    store.getState().assembly.grtResultDisplayByChr.Chr01,
    { main: false, subview: false },
  );
  const restoredGrtContext = resolveGrtResultContext(store.getState().assembly);
  assert.deepEqual(
    {
      available: restoredGrtContext.available,
      mainEnabled: restoredGrtContext.mainEnabled,
      subviewEnabled: restoredGrtContext.subviewEnabled,
    },
    { available: true, mainEnabled: false, subviewEnabled: false },
  );
  assert.equal(grtConsumerRerenders, 1);
});

test("restoreFinalPathFromGrtBaseline reports persistence errors without replacing the path", async () => {
  const { store } = createGrtRestoreState();
  let rerenderCount = 0;
  const result = await restoreFinalPathFromGrtBaseline(
    {},
    store,
    { targetChrName: "Chr01" },
    createDeps({
      async persistProjectAssemblyViewState() {
        throw new Error("server unavailable");
      },
      rerender() {
        rerenderCount += 1;
      },
    }),
  );

  assert.equal(result, null);
  assert.equal(store.getState().assembly.finalPathByChr.Chr01.q4Sha256, "edited-sha");
  assert.match(store.getState().assembly.actionError, /server unavailable/);
  assert.equal(rerenderCount, 1);
});


test("addFinalPathContigRelativeToSegment does not persist when async input is cancelled", async () => {
  const store = createStore();
  await appendTrackContigToFinalPath({}, store, { assemblyCtgId: 9, trackRole: "primary", datasetId: 11 }, createDeps());
  const before = structuredClone(store.getState());
  let persisted = false;
  const result = await addFinalPathContigRelativeToSegment({}, store, {
    segmentId: "seg-1", placement: "before",
  }, createDeps({
    async prompt() { return null; },
    async persistProjectAssemblyViewState() { persisted = true; },
  }));
  assert.equal(result, null);
  assert.equal(persisted, false);
  assert.deepEqual(store.getState(), before);
});

for (const reversed of [false, true]) {
  test(`appending a joined local fragment adds only its real source intervals once, reverse=${reversed}`, async () => {
    const { normalizeSubviewComposition, applySubviewComposition } = await import("../subview-composition-state.js");
    const { mergeLocalMember, isolateLocalMemberInterval } = await import("../subview-fragment-model.js");
    const sourceFragment = { sourceSeqId: 100, groupKey: "manual-fragment:joined", sourceLength: 1200 };
    const real = [
      { assemblyCtgId: 9, name: "Ctg9", originId: "ctg-source", totalLength: 400, datasetId: 11,
        sourceFragment: { ...sourceFragment, sourceStart: 1, sourceEnd: 400 } },
      { assemblyCtgId: 10, name: "Ctg10", originId: "ctg-source", totalLength: 800, datasetId: 11,
        sourceFragment: { ...sourceFragment, sourceStart: 401, sourceEnd: 1200 } },
    ];
    const composition = normalizeSubviewComposition({ members: real.map((ctg, index) => ({ ...ctg,
      source: { role: "primary", datasetId: 11 }, xBp: index * 400, baseOrientation: reversed ? "-" : "+" })) });
    const joined = mergeLocalMember(composition, "assembly:9", reversed ? "left" : "right");
    assert.equal(joined.changed, true);
    const store = createStore({ chrCtgs: real, subview: applySubviewComposition({}, joined.composition) });
    const persisted = [];
    await appendTrackContigToFinalPath({}, store, { assemblyCtgId: 9, trackRole: "primary", datasetId: 11,
      localFragmentEntityKey: joined.member.entityKey, start: 201, end: 1000 }, createDeps({
      async persistProjectAssemblyViewState(payload) { persisted.push(payload); return payload; },
    }));
    const segments = store.getState().assembly.finalPathByChr.Chr01.segments;
    assert.equal(segments.length, 2);
    assert.deepEqual(segments.map((segment) => segment.segmentId), ["seg-1", "seg-2"]);
    assert.equal(segments.reduce((sum, segment) => sum + Math.abs(segment.end - segment.start) + 1, 0), 800);
    assert.deepEqual(segments.map((segment) => segment.assemblyCtgId), reversed ? [10, 9] : [9, 10]);
    assert.deepEqual(segments.map((segment) => [segment.start, segment.end]), reversed ? [[600, 1], [400, 201]] : [[201, 400], [1, 600]]);
    assert.equal(persisted.length, 1, "joined fragment append is one atomic Final Path edit");
    assert.deepEqual(store.getState().assembly.chrCtgs, real);
  });
}


for (const role of ["primary", "support", "phased"]) for (const orient of ["+", "-"]) {
  test(`Main ${role} anchor interval uses source coordinates, orientation ${orient}`, async () => {
    const store = createStore({ chrCtgs: [{ assemblyCtgId: 9, name: "bounded", totalLength: 1200, orient, datasetId: 11 }] });
    await appendTrackContigToFinalPath({}, store, { assemblyCtgId: 9, trackRole: role,
      start: 101, end: 350, coordinateSpace: "source", refOrient: orient }, createDeps());
    const segment = store.getState().assembly.finalPathByChr.Chr01.segments[0];
    assert.deepEqual([segment.start, segment.end], orient === "-" ? [350, 101] : [101, 350]);
    assert.equal(Math.abs(segment.end - segment.start) + 1, 250);
  });
}

for (const orient of ["+", "-"]) test(`Main split child source interval rebases to its actual backing contig, ${orient}`, async () => {
  const store = createStore({ chrCtgs: [{ assemblyCtgId: 9, name: "child", totalLength: 500, orient,
    sourceFragment: { sourceStart: 1001, sourceEnd: 1500 } }] });
  await appendTrackContigToFinalPath({}, store, { assemblyCtgId: 9, trackRole: "primary",
    start: 1101, end: 1250, coordinateSpace: "source" }, createDeps());
  const segment = store.getState().assembly.finalPathByChr.Chr01.segments[0];
  assert.deepEqual([segment.start, segment.end], orient === "-" ? [250, 101] : [101, 250]);
  assert.equal(Math.abs(segment.end - segment.start) + 1, 150);
});

for (const range of [[null, 200], [0, 200], [1.5, 200], [501, 1500], [1100, 1600], [1250, 1101]]) {
  test(`invalid explicit source interval ${range} cannot silently append the full contig`, async () => {
    const store = createStore({ chrCtgs: [{ assemblyCtgId: 9, totalLength: 500,
      sourceFragment: { sourceStart: 1001, sourceEnd: 1500 } }] });
    let writes = 0;
    await appendTrackContigToFinalPath({}, store, { assemblyCtgId: 9, trackRole: "primary",
      start: range[0], end: range[1], coordinateSpace: "source" }, createDeps({ persistProjectAssemblyViewState() { writes++; } }));
    assert.equal(writes, 0);
    assert.deepEqual(store.getState().assembly.finalPathByChr, {});
  });
}

for (const baseOrientation of ["+", "-"]) for (const flipped of [false, true]) {
  test(`composition anchor slice keeps its base range and effective orientation ${baseOrientation}/${flipped}`, async () => {
    const { normalizeSubviewComposition } = await import("../subview-composition-state.js");
    const member = normalizeSubviewComposition({ members: [{ assemblyCtgId: 9, lengthBp: 1200,
      lane: "top", source: { role: "primary", datasetId: 11 }, baseOrientation, flipped }] }).members[0];
    const store = createStore({ subview: { summary: { mode: "composition", members: [member] } } });
    await appendTrackContigToFinalPath({}, store, { assemblyCtgId: 9, trackRole: "primary",
      localFragmentEntityKey: member.entityKey, start: 101, end: 350, coordinateSpace: "base" }, createDeps());
    const segment = store.getState().assembly.finalPathByChr.Chr01.segments[0];
    const source = baseOrientation === "-" ? [851, 1100] : [101, 350];
    const reverse = (baseOrientation === "-") !== flipped;
    assert.deepEqual([segment.start, segment.end], reverse ? source.reverse() : source);
    assert.equal(Math.abs(segment.end - segment.start) + 1, 250);
  });
}

test("drag target explicitly selects the intended haplotype path, keeping the current path unchanged", async () => {
  const store = createStore();
  await appendTrackContigToFinalPath({}, store, { assemblyCtgId: 9, trackRole: "primary", start: 10, end: 20 },
    createDeps(), { targetChrName: "Chr01B" });
  assert.equal(store.getState().assembly.finalPathByChr.Chr01, undefined);
  assert.equal(store.getState().assembly.finalPathByChr.Chr01B.totalLength, 11);
});


test("append preview is pure, matches the committed interval, and never mutates either source view", async () => {
  const store = createStore({ trackDragOffsets: [{ contigId: 9, offsetBp: 123 }],
    subviewTrackDragOffsets: [{ contigId: 9, offsetBp: 456 }],
    subview: { summary: { mode: "2-contig", top: { contigId: 9 } }, flippedCtgs: [{ contigId: 9 }] },
    trackSelectedCtgIds: [9], subviewCompositionViewport: { leftBp: 18, bpPerPx: 2 } });
  const before = structuredClone(store.getState());
  const context = { assemblyCtgId: 9, trackRole: "primary", start: 101, end: 350, coordinateSpace: "source" };
  const candidate = buildFinalPathAppendPreview(store.getState(), context, { targetChrName: "Chr01" });
  assert.deepEqual(store.getState(), before, "preview cannot publish a temporary path or alter a source view");
  assert.equal(candidate.entry.totalLength, 250);
  await appendTrackContigToFinalPath({}, store, context, createDeps());
  assert.deepEqual(store.getState().assembly.finalPathByChr.Chr01.segments, candidate.entry.segments);
  for (const field of ["chrCtgs", "supportChrCtgs", "trackDragOffsets", "subviewTrackDragOffsets",
    "trackSelectedCtgIds", "subview", "trackView", "trackScrollState", "subviewTrackScrollState", "subviewCompositionViewport"])
    assert.deepEqual(store.getState().assembly[field], before.assembly[field], field);
});


test("a delayed append persistence response cannot overwrite a newly opened project", async () => {
  const store = createStore(); let resolve;
  const pending = appendTrackContigToFinalPath({}, store, { assemblyCtgId: 9, trackRole: "primary" },
    createDeps({ persistProjectAssemblyViewState: () => new Promise(done => { resolve = done; }),
      rerender() { assert.fail("old response must not repaint the new project"); } }));
  store.setState({ session: { projectId: 8, workspacePath: "/other" }, assembly: { selectedChrName: "Chr01", finalPathByChr: {} } });
  const before = structuredClone(store.getState()); resolve({}); await pending;
  assert.deepEqual(store.getState(), before);
});

test("restoreFinalPathFromGrtBaseline restores a 5-dataset schema-2 serverBaseline chromosome even when Main View displays 2 unrelated datasets", async () => {
  const rawGrtView = {
    recipe: { schema_version: "4", final_path_schema_version: "2" },
    final_path_by_chr: {
      A01: {
        chr: "A01",
        grt_display_available: true,
        q4_length: 5000,
        q4_sha256: "a01-q4-sha",
        segments: [
          {
            segment_id: "seg-ds1",
            kind: "source",
            length: 1000,
            source_length: 1500,
            assembly_ctg_id: 101,
            assembly_source_start: 1,
            assembly_source_end: 1500,
            source: { dataset: "DS1_hifiasm", contig: "ptg001", start: 1, end: 1000, orientation: "+" },
          },
          {
            segment_id: "seg-ds2",
            kind: "source",
            length: 1000,
            source_length: 1600,
            assembly_ctg_id: 202,
            assembly_source_start: 1,
            assembly_source_end: 1600,
            source: { dataset: "DS2_canu", contig: "tig002", start: 101, end: 1100, orientation: "-" },
          },
          {
            segment_id: "seg-ds3",
            kind: "source",
            length: 1000,
            source_length: 1700,
            assembly_ctg_id: 303,
            assembly_source_start: 1,
            assembly_source_end: 1700,
            source: { dataset: "DS3_verkko", contig: "utig003", start: 1, end: 1000, orientation: "+" },
          },
          {
            segment_id: "seg-ds4",
            kind: "source",
            length: 1000,
            source_length: 1800,
            assembly_ctg_id: 404,
            assembly_source_start: 1,
            assembly_source_end: 1800,
            source: { dataset: "DS4_nextdenovo", contig: "ctg004", start: 201, end: 1200, orientation: "+" },
          },
          {
            segment_id: "seg-ds5",
            kind: "source",
            length: 1000,
            source_length: 1900,
            assembly_ctg_id: 505,
            assembly_source_start: 1,
            assembly_source_end: 1900,
            source: { dataset: "DS5_flye", contig: "contig005", start: 1, end: 1000, orientation: "-" },
          },
        ],
      },
    },
  };
  const grtProjectView = normalizeGrtProjectView(rawGrtView);
  const store = createStore({
    selectedChrName: "A01",
    // Main View only shows 2 unrelated datasets/contigs (hifiasm/Ctg9 and flye/Ctg30).
    finalPathByChr: {
      A01: { mode: "segments", chrName: "A01", segments: [] },
      C07: { mode: "segments", chrName: "C07", segments: [{ segmentId: "c07-gap", type: "gap", gapSizeBp: 100 }] },
    },
    grtProjectView,
    grtResultDisplayByChr: { A01: { main: false, subview: false } },
  });
  const persisted = [];

  const result = await restoreFinalPathFromGrtBaseline(
    {},
    store,
    { targetChrName: "A01" },
    createDeps({
      async persistProjectAssemblyViewState(payload) {
        persisted.push(payload);
        return payload;
      },
    }),
  );

  assert.ok(result, "multi-dataset serverBaseline restore must succeed");
  assert.equal(store.getState().assembly.actionError, "");
  assert.equal(result.segments.length, 5);
  assert.deepEqual(
    result.segments.map((segment) => [segment.datasetName, segment.originId, segment.start, segment.end, segment.serverBaseline]),
    [
      ["DS1_hifiasm", "ptg001", 1, 1000, true],
      ["DS2_canu", "tig002", 1100, 101, true],
      ["DS3_verkko", "utig003", 1, 1000, true],
      ["DS4_nextdenovo", "ctg004", 201, 1200, true],
      ["DS5_flye", "contig005", 1000, 1, true],
    ],
  );
  // Persisted serverBaseline rows preserve the schema-2 contract (display assemblyCtgId stays in grtProjectView).
  assert.ok(result.segments.every((segment) => segment.assemblyCtgId === null));
  assert.deepEqual(
    grtProjectView.baselineFinalPathByChr.A01.segments.map((segment) => segment.assemblyCtgId),
    [101, 202, 303, 404, 505],
  );
  assert.equal(persisted.length, 1);
  assert.deepEqual(store.getState().assembly.finalPathByChr.C07.segments, [
    { segmentId: "c07-gap", type: "gap", gapSizeBp: 100 },
  ]);
  assert.equal(resolveGrtResultContext(store.getState().assembly).available, true);
});

test("restoreFinalPathFromGrtBaseline preserves positive assemblyCtgId on non-serverBaseline multi-dataset baselines and still rejects unresolvable non-serverBaseline segments", async () => {
  const multiDatasetNonServerBaseline = {
    mode: "segments",
    chrName: "A01",
    segments: [
      {
        segmentId: "seg-1",
        type: "ctg",
        assemblyCtgId: 101,
        datasetName: "DS3_verkko",
        ctgName: "utig003",
        originId: "utig003",
        overallLen: 1500,
        start: 1,
        end: 1000,
        source: { dataset: "DS3_verkko", contig: "utig003", start: 1, end: 1000, orientation: "+" },
      },
      {
        segmentId: "seg-2",
        type: "ctg",
        assemblyCtgId: 404,
        datasetName: "DS4_nextdenovo",
        ctgName: "ctg004",
        originId: "ctg004",
        overallLen: 1800,
        start: 1,
        end: 1200,
        source: { dataset: "DS4_nextdenovo", contig: "ctg004", start: 1, end: 1200, orientation: "+" },
      },
    ],
  };
  const okStore = createStore({
    selectedChrName: "A01",
    finalPathByChr: { A01: { mode: "segments", chrName: "A01", segments: [] } },
    grtProjectView: {
      recipe: { finalPathSchemaVersion: "2" },
      baselineFinalPathByChr: { A01: multiDatasetNonServerBaseline },
    },
  });

  const restored = await restoreFinalPathFromGrtBaseline({}, okStore, { targetChrName: "A01" }, createDeps());
  assert.ok(restored);
  assert.deepEqual(restored.segments.map((segment) => segment.assemblyCtgId), [101, 404]);

  // A serverBaseline chromosome with unmapped source / refinement_patch segments also restores cleanly.
  const refinedPatchBaseline = normalizeGrtProjectView({
    recipe: { schema_version: "7", final_path_schema_version: "2" },
    final_path_by_chr: {
      A01: {
        chr: "A01",
        grt_display_available: false,
        q4_length: 1500,
        q4_sha256: "patch-sha",
        segments: [
          {
            segment_id: "seg-unmapped",
            kind: "source",
            length: 1000,
            source_length: 1000,
            source: { dataset: "DS5_flye", contig: "contig_missing_from_main", start: 1, end: 1000, orientation: "+" },
          },
          {
            segment_id: "seg-patch",
            kind: "patch",
            source_kind: "refinement_patch",
            refinement_patch_sha256: "a".repeat(64),
            length: 500,
            source_length: 500,
            source: { dataset: "refinement", contig: "patch_1", start: 1, end: 500, orientation: "+" },
          },
        ],
      },
    },
  });
  const patchStore = createStore({
    selectedChrName: "A01",
    finalPathByChr: { A01: { mode: "segments", chrName: "A01", segments: [] } },
    grtProjectView: refinedPatchBaseline,
  });
  const restoredPatch = await restoreFinalPathFromGrtBaseline({}, patchStore, { targetChrName: "A01" }, createDeps());
  assert.ok(restoredPatch);
  assert.equal(restoredPatch.segments.length, 2);
  assert.equal(restoredPatch.segments[1].sourceKind, "refinement_patch");

  // Non-serverBaseline entry with missing assemblyCtgId and absent from Main View still fails cleanly.
  const missingStore = createStore({
    selectedChrName: "A01",
    finalPathByChr: { A01: { mode: "segments", chrName: "A01", segments: [] } },
    grtProjectView: {
      recipe: { finalPathSchemaVersion: "1" },
      baselineFinalPathByChr: {
        A01: {
          mode: "segments",
          chrName: "A01",
          segments: [{
            segmentId: "seg-missing",
            type: "ctg",
            datasetName: "DS_OTHER",
            ctgName: "missing_tig",
            originId: "missing_tig",
            overallLen: 1000,
            start: 1,
            end: 1000,
          }],
        },
      },
    },
  });
  const failed = await restoreFinalPathFromGrtBaseline({}, missingStore, { targetChrName: "A01" }, createDeps());
  assert.equal(failed, null);
  assert.match(missingStore.getState().assembly.actionError, /不在当前主视图中/);
});

test("updateFinalPathRow accepts DS:ctg_id, legacy DS_ctg_id, and bare ctg_id and disambiguates with DS:ctg_id", async () => {
  const store = createStore({
    selectedChrName: "Chr01",
    chrCtgs: [
      { assemblyCtgId: 101, datasetId: 11, datasetName: "hifiasm", name: "ptg000001l", originId: "ptg000001l", totalLength: 1000 },
    ],
    supportChrCtgs: [
      { assemblyCtgId: 202, datasetId: 22, datasetName: "flye", name: "ptg000001l", originId: "ptg000001l", totalLength: 2000 },
      { assemblyCtgId: 203, datasetId: 22, datasetName: "flye", name: "unique_ctg", originId: "unique_ctg", totalLength: 3000 },
    ],
    finalPathByChr: {
      Chr01: {
        mode: "segments",
        chrName: "Chr01",
        segments: [
          { segmentId: "seg-1", type: "ctg", assemblyCtgId: 101, datasetName: "hifiasm", ctgName: "ptg000001l", overallLen: 1000, start: 1, end: 1000 },
        ],
      },
    },
  });
  const deps = createDeps();

  // Ambiguous bare name rejects and suggests dsName:CtgName
  const ambiguous = await updateFinalPathRow({}, store, { segmentId: "seg-1", field: "ctg", value: "ptg000001l" }, deps);
  assert.equal(ambiguous, null);
  assert.match(store.getState().assembly.actionError, /dsName:CtgName/);

  // Canonical DS:ctg_id resolves cleanly
  const colonRes = await updateFinalPathRow({}, store, { segmentId: "seg-1", field: "ctg", value: "flye:ptg000001l" }, deps);
  assert.ok(colonRes);
  assert.equal(store.getState().assembly.finalPathByChr.Chr01.segments[0].assemblyCtgId, 202);

  // Legacy DS_ctg_id still resolves cleanly
  const legacyRes = await updateFinalPathRow({}, store, { segmentId: "seg-1", field: "ctg", value: "hifiasm_ptg000001l" }, deps);
  assert.ok(legacyRes);
  assert.equal(store.getState().assembly.finalPathByChr.Chr01.segments[0].assemblyCtgId, 101);

  // Unique bare ctg_id still resolves cleanly
  const bareRes = await updateFinalPathRow({}, store, { segmentId: "seg-1", field: "ctg", value: "unique_ctg" }, deps);
  assert.ok(bareRes);
  assert.equal(store.getState().assembly.finalPathByChr.Chr01.segments[0].assemblyCtgId, 203);
});
