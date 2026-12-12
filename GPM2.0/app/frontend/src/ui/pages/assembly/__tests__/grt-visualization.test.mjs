import { __testRenderAssemblyMainMembersPanel as renderLegacyMembers } from "../../assembly-page.js";
import test from "node:test";
import assert from "node:assert/strict";

import { normalizeFinalPathByChr } from "../final-path-state.js";
import { renderAssemblyPage } from "../../assembly-page.js";

function createState() {
  const baselineSegment = {
    segmentId: "seg-patch",
    type: "source",
    grtKind: "patch",
    datasetId: 2,
    datasetName: "flye",
    originId: "donor_unplaced",
    ctgName: "donor_unplaced",
    assemblyCtgId: 202,
    lengthBp: 800,
    orient: "+",
    eventId: "evt-step1",
    evidenceIds: ["ev-step1", "ev-display"],
    sourceCardKey: "flye:donor_unplaced:Chr01:grt_promoted",
    placementMode: "grt_promoted",
    refAlignmentStatus: "no_hit",
    anchorSource: "grt_final_path",
    source: {
      dataset: "flye",
      contig: "donor_unplaced",
      start: 1,
      end: 800,
      orientation: "+",
    },
  };
  return {
    locale: "en",
    session: {
      workspacePath: "/tmp/workspace",
      projectId: 7,
      projectName: "grt-project",
    },
    initializer: {
      datasets: [
        { datasetId: 1, name: "hifiasm" },
        { datasetId: 2, name: "flye" },
      ],
      existingProjects: [{
        projectId: 7,
        projectName: "grt-project",
        primaryDatasetId: 1,
        supportDatasetIds: [2],
        phasedAssemblyEnabled: false,
        autoPipelineDone: true,
      }],
    },
    assembly: {
      loading: false,
      activeTab: "assembly",
      summary: "",
      selectedChrName: "Chr01",
      selectedCtgId: null,
      chromosomes: [{
        chrName: "Chr01",
        chrOrder: 1,
        chrLength: 100_000,
        ctgCount: 1,
        placedBp: 800,
      }],
      chrPickerOpen: false,
      membersCardCollapsed: false,
      chrCtgs: [{
        assemblyCtgId: 101,
        name: "primary_grt",
        originId: "primary_grt",
        totalLength: 1000,
        datasetId: 1,
        grtSourceCardKey: "flye:donor_unplaced:Chr01:grt_promoted",
        grtPlacementMode: "grt_promoted",
        grtRefAlignmentStatus: "no_hit",
      }],
      supportDatasetId: 2,
      supportChrCtgs: [{
        assemblyCtgId: 202,
        name: "donor_unplaced",
        assignedChrName: "Chr01",
        memberCount: 1,
        totalLength: 800,
        anchorStart: 10,
        refOrient: "+",
        placementMode: "grt_promoted",
        grtPlacementMode: "grt_promoted",
        grtSourceCardKey: "flye:donor_unplaced:Chr01:grt_promoted",
        refAlignmentStatus: "no_hit",
        grtRefAlignmentStatus: "no_hit",
        hits: [],
      }],
      refTrackMembers: [],
      phasedChrTracks: [],
      isChrPhased: false,
      activeHitsTrackKey: "primary",
      deletedCtgs: [],
      selectedDeletedCtgRecordIds: [],
      trackView: {
        supportDsCtgLen: 0,
        minTickUnitKb: 10_000,
        maxTickCount: 10,
        alignmentLength: 10_000,
        mapq: 0,
      },
      subviewTrackView: {
        supportDsCtgLen: 0,
        minTickUnitKb: 10_000,
        maxTickCount: 10,
        alignmentLength: 10_000,
        mapq: 0,
      },
      finalPathTrackView: { minTickUnitKb: 10_000, maxTickCount: 10 },
      finalPathByChr: {
        Chr01: {
          mode: "segments",
          chrName: "Chr01",
          segments: [{ ...baselineSegment }],
          q4Length: 800,
          q4Sha256: "q4-sha",
          updatedAt: "",
        },
      },
      finalPathViewMode: "graph",
      trackSelectedCtgIds: [],
      hiddenPrimaryCtgIds: [],
      trackDragOffsets: [],
      subviewTrackDragOffsets: [],
      supportMirroredCtgs: [],
      trackScrollState: {},
      subviewTrackScrollState: {},
      finalPathTrackScrollState: {},
      subview: {},
      newSequences: { loading: false, error: "", items: [] },
      error: "",
      actionStatus: "",
      actionError: "",
      junctionLoading: false,
      junctionStatus: "",
      junctionError: "",
      junctionReport: null,
      grtProjectView: {
        recipe: { recipeId: "recipe-1" },
        baselineFinalPathByChr: {
          Chr01: {
            mode: "segments",
            chrName: "Chr01",
            segments: [{ ...baselineSegment }],
            q4Length: 800,
            q4Sha256: "q4-sha",
          },
        },
        sourceCards: [
          {
            sourceCardKey: "flye:donor_unplaced:Chr01:grt_promoted",
            datasetName: "flye",
            contigName: "donor_unplaced",
            targetChr: "Chr01",
            placementMode: "grt_promoted",
            refAlignmentStatus: "no_hit",
          },
          {
            sourceCardKey: "flye:donor_cross:Chr01:cross_chr_grt_usage",
            datasetName: "flye",
            contigName: "donor_cross",
            targetChr: "Chr01",
            placementMode: "cross_chr_grt_usage",
            refAlignmentStatus: "multi_hit",
          },
        ],
        verification: {},
      },
    },
  };
}

test("renders passive LGZ placement status and a current-path baseline reset", () => {
  const html = renderLegacyMemberFixture(createState());

  assert.doesNotMatch(html, /data-grt-trace-panel="true"/);
  assert.doesNotMatch(html, /Server precomputed baseline/);
  assert.doesNotMatch(html, /data-grt-trace-kind=/);
  assert.doesNotMatch(html, /data-grt-locate-/);
  assert.match(html, /grt_promoted/);
  assert.match(html, /Reference status: no_hit/);
  assert.match(html, /Anchor source: LGZ Final Path/);
  assert.match(html, /class="grt-status-badge is-grt_promoted"/);
  assert.doesNotMatch(html, /class="grt-status-badge is-grt_promoted"[^>]*role="button"/);
  assert.match(html, /data-final-path-restore-grt-baseline="Chr01"/);
  assert.doesNotMatch(html, /Program error/);
});

test("does not render persistent trace controls from LGZ metadata", () => {
  const state = createState();
  state.assembly.grtProjectView.sourceCards = [];
  const html = renderAssemblyPage(state);

  assert.doesNotMatch(html, /data-grt-trace/);
  assert.doesNotMatch(html, /data-grt-locate/);
  assert.doesNotMatch(html, /object-attempt/);
});

function createMappedState() {
  const state = createState();
  const baseline = state.assembly.grtProjectView.baselineFinalPathByChr.Chr01;
  state.assembly.grtProjectView.recipe.finalPathSchemaVersion = "2";
  baseline.grtDisplayAvailable = true;
  baseline.segments[0].assemblySourceStart = 1;
  baseline.segments[0].assemblySourceEnd = 800;
  state.assembly.grtResultDisplayByChr = {
    Chr01: { main: true, subview: false },
  };
  state.assembly.subview = {
    mode: "2-contig",
    selectedAContigId: 101,
    selectedARole: "primary",
    selectedBContigId: 202,
    selectedBRole: "support",
    message: "",
    error: "",
    summary: {
      mode: "2-contig",
      top: { contigId: 202, role: "support", contigName: "donor_unplaced" },
      bottom: { contigId: 101, role: "primary", contigName: "primary_grt" },
    },
  };

  return state;
}

test("Main, Local and the reset button agree on Auto before and after a manual edit", () => {
  const state = createMappedState();
  const { assembly } = state;
  const parent = assembly.grtProjectView.baselineFinalPathByChr.Chr01;
  const auto = { ...parent, autoRefined: true, segments: [
    { ...parent.segments[0], type: "ctg", overallLen: 800, start: 1, end: 800, serverBaseline: true },
    { type: "ctg", segmentId: "extension", autoAddition: "tel", datasetName: "@cgat.auto:tel",
      source: { dataset: "@cgat.auto:tel", contig: "tail", orientation: "+", start: 1, end: 50 },
      ctgName: "tail", overallLen: 50, start: 1, end: 50, refinement: { tool: "degap", operation: "append_tel" } },
  ] };
  assembly.grtProjectView.autoFinalPathByChr = { Chr01: auto };
  assembly.finalPathByChr = normalizeFinalPathByChr({ Chr01: auto });
  assembly.grtResultDisplayByChr.Chr01.subview = true;
  const html = renderAssemblyPage(state);
  assert.match(html, /data-grt-result-toggle="main" checked/);
  assert.match(html, /data-grt-result-toggle="subview" checked/);
  assert.match(html, /data-grt-result-overlay-key="support:202:0">[\s\S]*?data-grt-auto-addition="tel"/);
  assert.match(html, /data-grt-result-overlay-key="top">[\s\S]*?data-grt-auto-addition="tel"/);
  assert.match(html, /data-final-path-restore-grt-baseline="Chr01"[^>]+Already using the CGAT Auto path[^>]+disabled/);
  assembly.finalPathByChr.Chr01.segments[1].end = 20;
  const edited = renderAssemblyPage(state);
  assert.doesNotMatch(edited, /data-grt-result-toggle=|data-grt-auto-addition=/);
  assert.match(edited, /data-final-path-restore-grt-baseline="Chr01"[^>]+Restore the CGAT Auto path/);
  assembly.grtProjectView.autoFinalPathByChr.Chr01 = null;
  assert.doesNotMatch(renderAssemblyPage(state), /data-final-path-restore-grt-baseline=/);
});

test("schema 2 renders independent LGZ result switches and exact main-track overlays", () => {
  const state = createMappedState();
  const html = renderAssemblyPage(state);

  for (const [, svg] of html.matchAll(/<svg class="assembly-track-svg[^>]*>([\s\S]*?)<\/svg>/g)) {
    if (!svg.includes('data-grt-result-overlay-layer="junction"')) continue;
    const evidence = svg.indexOf('data-grt-result-overlay-layer="evidence"');
    const junction = svg.indexOf('data-grt-result-overlay-layer="junction"');
    const firstBar = svg.indexOf('data-grt-result-entry-key=');
    const lastBar = svg.lastIndexOf('data-grt-result-entry-key=');
    assert.ok(evidence >= 0 && evidence < firstBar, "evidence stays behind contigs");
    assert.ok(junction > lastBar, "Gap labels and junctions stay above every contig overlay");
  }
  assert.match(html, /data-grt-result-toggle="main" checked/);
  assert.match(html, /data-grt-result-toggle="subview"/);
  assert.match(html, /aria-label="Show the CGAT Auto path, including automatic gap closures and telomere extensions, and retained alignment evidence"/);
  assert.match(html, />Precomputed Result<\/span>/);
  assert.match(html, /data-grt-result-layer="resultPath" data-grt-result-layer-scope="main" checked/);
  assert.match(html, /data-grt-result-layer="alignmentEvidence" data-grt-result-layer-scope="subview" checked/);
  assert.match(html, /Precomputed Path/);
  assert.match(html, /Alignment Evidence/);
  const subviewToggleIndex = html.indexOf('data-grt-result-toggle="subview"');
  assert.ok(subviewToggleIndex >= 0);
  assert.doesNotMatch(html, /data-view-tick-control|data-view-tick-interval/);
  const localHeader = html.slice(html.indexOf('<div class="subview-panel-head">'));
  const subviewTitle = localHeader.match(/<h4 class="assembly-view-title">[\s\S]*?<\/h4>/)?.[0];
  assert.ok(subviewTitle);
  assert.doesNotMatch(subviewTitle, /data-grt-result-toggle=/);
  assert.match(localHeader, /data-subview-toolbar/);
  assert.match(html, /data-grt-result-entry-key="support:202:0"/);
  assert.match(html, /data-grt-result-entry-key="top"/);
  assert.match(html, /data-grt-result-entry-key="bottom"/);
  assert.match(html, /class="grt-result-mask"/);
  assert.match(html, /data-grt-result-interval="1"/);
  assert.doesNotMatch(html, /data-grt-result-toggle="subview" checked/);
});

test("schema 2 keeps LGZ overlay containers in the DOM while the switches are off", () => {
  const state = createState();
  const baseline = state.assembly.grtProjectView.baselineFinalPathByChr.Chr01;
  state.assembly.grtProjectView.recipe.finalPathSchemaVersion = "2";
  baseline.grtDisplayAvailable = true;
  baseline.segments[0].assemblySourceStart = 1;
  baseline.segments[0].assemblySourceEnd = 800;
  state.assembly.grtResultDisplayByChr = { Chr01: { main: false, subview: false } };
  state.assembly.subview = {
    mode: "2-contig",
    selectedAContigId: 101,
    selectedARole: "primary",
    selectedBContigId: 202,
    selectedBRole: "support",
    message: "",
    error: "",
    summary: {
      mode: "2-contig",
      top: { contigId: 202, role: "support", contigName: "donor_unplaced" },
      bottom: { contigId: 101, role: "primary", contigName: "primary_grt" },
    },
  };

  // Hidden results keep empty layer containers so the switch can patch them in
  // place instead of rebuilding the panel (which would drop the scroll state).
  const hidden = renderAssemblyPage(state);
  assert.match(hidden, /<g class="grt-result-overlay" data-grt-result-overlay-layer="junction"><\/g>/);
  assert.match(hidden, /<g class="grt-result-overlay" data-grt-result-overlay-key="top"><\/g>/);
  assert.match(hidden, /<g class="grt-result-overlay" data-grt-result-overlay-key="bottom"><\/g>/);
  assert.doesNotMatch(hidden, /data-grt-result-overlay-(?:key|layer)="[^"]+">[^<]/);
  assert.doesNotMatch(hidden, /class="grt-result-mask"/);
  assert.doesNotMatch(hidden, /data-grt-result-interval="1"/);

  state.assembly.grtResultDisplayByChr = { Chr01: { main: true, subview: true } };
  const shown = renderAssemblyPage(state);
  assert.match(shown, /data-grt-result-overlay-key="top">[\s\S]*?data-grt-result-interval="1"/);
  assert.doesNotMatch(shown, /<g class="grt-result-overlay" data-grt-result-overlay-key="top"><\/g>/);
  assert.match(shown, /class="grt-result-mask"/);
});

test("legacy schema 1 keeps both LGZ result switches hidden", () => {
  const html = renderAssemblyPage(createState());

  assert.doesNotMatch(html, /data-grt-result-toggle=/);
  assert.doesNotMatch(html, /class="grt-result-mask"/);
});


test("LGZ evidence and result hover proxies use the same styled alignment tooltip payload", () => {
  const state = createState();
  state.assembly.grtProjectView.recipe.finalPathSchemaVersion = "2";
  const baseline = state.assembly.grtProjectView.baselineFinalPathByChr.Chr01;
  baseline.grtDisplayAvailable = true;
  baseline.segments[0].assemblySourceStart = 1; baseline.segments[0].assemblySourceEnd = 800;
  state.assembly.grtResultDisplayByChr = { Chr01: { main: true, subview: true } };
  const html = renderAssemblyPage(state);
  const proxies = [...html.matchAll(/<(?:polygon|rect|path|line) class="(?:grt-result-hover-proxy|grt-display-evidence-band)[^>]*>/g)];
  assert.ok(proxies.length > 0);
  for (const [proxy] of proxies) assert.match(proxy, proxy.includes("grt-display-evidence-band")
    ? /data-subview-band-tooltip="Linking Inter-assembly Units for Genome Zipping/
    : /data-subview-band-tooltip="CGAT Auto/);
  assert.doesNotMatch(html, /class="(?:grt-result-hover-proxy|grt-display-evidence-band)[^>]*><title>/);
});

// Legacy primary-card renderer remains a compatibility target for member-only DOM patches.
// Production no longer puts this panel in the toolbar (covered in track-members.test.mjs).
function renderLegacyMemberFixture(state) {
  return renderAssemblyPage(state) + renderLegacyMembers(state);
}
