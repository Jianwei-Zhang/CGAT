import test from "node:test";
import assert from "node:assert/strict";

import { renderAssemblyPage } from "../../assembly-page.js";
import { renderEndMarkers } from "../end-markers.js";

function createState(overrides = {}) {
  return {
    session: {
      workspacePath: "/tmp/workspace",
      projectId: 7,
      projectName: "p1",
    },
    initializer: {
      datasets: [
        { datasetId: 1, name: "hifiasm" },
        { datasetId: 2, name: "flye" },
      ],
      existingProjects: [
        {
          projectId: 7,
          name: "p1",
          primaryDatasetId: 1,
          supportDatasetIds: [2],
          autoPipelineDone: true,
          fastaAvailable: true,
        },
      ],
    },
    assembly: {
      loading: false,
      activeTab: "assembly",
      summary: "",
      selectedChrName: "Chr01",
      selectedCtgId: null,
      chromosomes: [
        { chrName: "Chr01", chrOrder: 1, chrLength: 100000, ctgCount: 2, placedBp: 2000 },
      ],
      chrPickerOpen: false,
      chrCtgs: [
        {
          assemblyCtgId: 101,
          name: "primary_ctg",
          assignedChrName: "Chr01",
          memberCount: 1,
          totalLength: 1000,
          anchorStart: 1,
          refOrient: "+",
          telomereMarks: [
            {
              ruleId: "tel1",
              motif: "TTAGGG",
              minRepeat: 20,
              repeatCount: 21,
              startBp: 101,
              endBp: 226,
              strand: "+",
              ctgStart: 101,
              ctgEnd: 226,
            },
            {
              ruleId: "tel2",
              motif: "TTTAGGG",
              minRepeat: 20,
              repeatCount: 71,
              startBp: 994,
              endBp: 1000,
              strand: "+",
              ctgStart: 994,
              ctgEnd: 1000,
            },
          ],
          centromereMarks: [
            {
              cenId: "cen",
              queryName: "Chr01_centromere",
              startBp: 300,
              endBp: 620,
              strand: "+",
              alignLength: 321,
              identity: 96.5,
              mapq: 60,
              ctgStart: 300,
              ctgEnd: 620,
            },
          ],
          nRegions: [
            {
              startBp: 480,
              endBp: 484,
              lengthBp: 5,
              ctgStart: 480,
              ctgEnd: 484,
            },
          ],
          hits: [],
        },
      ],
      supportDatasetId: 2,
      supportChrCtgs: [
        {
          assemblyCtgId: 202,
          name: "support_ctg",
          assignedChrName: "Chr01",
          memberCount: 1,
          totalLength: 1000,
          anchorStart: 1,
          refOrient: "+",
          telomereMarks: [
            {
              ruleId: "tel1",
              motif: "TTAGGG",
              minRepeat: 20,
              repeatCount: 22,
              startBp: 10,
              endBp: 140,
              strand: "+",
              ctgStart: 10,
              ctgEnd: 140,
            },
          ],
          centromereMarks: [
            {
              cenId: "cen",
              queryName: "Chr01_centromere",
              startBp: 300,
              endBp: 620,
              strand: "+",
              alignLength: 321,
              identity: 96.5,
              mapq: 60,
              ctgStart: 300,
              ctgEnd: 620,
            },
          ],
          nRegions: [
            {
              startBp: 20,
              endBp: 24,
              lengthBp: 5,
              ctgStart: 20,
              ctgEnd: 24,
            },
          ],
          hits: [],
        },
      ],
      refTrackMembers: [],
      deletedCtgs: [],
      selectedDeletedCtgRecordIds: [],
      trackView: {
        supportDsCtgLen: 0,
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
      finalPathTrackView: {
        minTickUnitKb: 10000,
        maxTickCount: 10,
      },
      finalPathByChr: {},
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
    },
    ...overrides,
  };
}

test("assembly main track renders telomere markers on primary and support ctg bars", () => {
  const html = renderAssemblyPage(createState());

  assert.match(html, /data-telomere-marker="1"/);
  assert.match(html, /data-telomere-rule-id="tel1"/);
  assert.match(html, /data-telomere-motif="TTAGGG"/);
  assert.match(html, /data-telomere-contig-id="101"/);
  assert.match(html, /TTAGGG\|repeat=21\|range=101-226\|strand=\+/);
  assert.match(html, /data-telomere-contig-id="202"/);
});

test("marker visibility has independent project preferences and leaves marker data available", () => {
  const state = createState();
  state.assembly.trackView.showTelomeres = false;
  const html = renderAssemblyPage(state);
  assert.match(html, /data-show-telomeres="false" data-show-centromeres="true"/);
  assert.match(html, /data-track-marker-visibility="showTelomeres"\s*>/);
  assert.match(html, /data-track-marker-visibility="showCentromeres" checked/);
  assert.match(html, /data-n-region-marker="1"/);
});

test("assembly telomere markers keep an inspectable width at the ctg edge", () => {
  const html = renderAssemblyPage(createState());
  const markerMatch = html.match(/data-telomere-rule-id="tel2"[\s\S]*?width="([0-9.]+)"/);

  assert.ok(markerMatch, "expected edge telomere marker to render");
  assert.ok(Number(markerMatch[1]) >= 6, `expected edge marker width >= 6, got ${markerMatch[1]}`);
  assert.match(html, /TTTAGGG\|repeat=71\|range=994-1000\|strand=\+/);
});

test("assembly main track renders centromere markers on primary and support ctg bars", () => {
  const html = renderAssemblyPage(createState());

  assert.match(html, /data-centromere-marker="1"/);
  assert.match(html, /data-centromere-cen-id="cen"/);
  assert.match(html, /data-centromere-query-name="Chr01_centromere"/);
  assert.match(html, /data-centromere-contig-id="101"/);
  assert.match(html, /Chr01_centromere\|range=300-620\|identity=96.5\|strand=\+/);
  assert.match(html, /data-centromere-contig-id="202"/);
});

test("assembly tracks render n region markers with inspectable width and tab tooltip", () => {
  const html = renderAssemblyPage(createState());

  assert.match(html, /data-n-region-marker="1"/);
  assert.match(html, /data-n-region-contig-id="101"/);
  assert.match(html, /data-n-region-contig-id="202"/);
  assert.match(html, /N\t480-484\t5/);
  const markerMatch = html.match(/data-n-region-contig-id="101"[\s\S]*?width="([0-9.]+)"/);
  assert.ok(markerMatch, "expected primary n region marker to render");
  assert.ok(Number(markerMatch[1]) >= 6, `expected n marker width >= 6, got ${markerMatch[1]}`);
});


test("annotation markers show all library sources and their evidence notes", () => {
  const state = createState();
  const provenanceJson = JSON.stringify([
    { source: "official", id: "known_repeat", sha256: "a".repeat(64), note: "DOI:evidence" },
    { source: "local", id: "my_repeat", sha256: "b".repeat(64), note: "my evidence <safe>" },
  ]);
  state.assembly.chrCtgs[0].telomereMarks[0].provenanceJson = provenanceJson;
  state.assembly.chrCtgs[0].centromereMarks[0].provenanceJson = provenanceJson;
  const html = renderAssemblyPage(state);
  assert.match(html, /official: known_repeat: DOI:evidence/);
  assert.match(html, /local: my_repeat: my evidence &lt;safe&gt;/);
  assert.doesNotMatch(html, /my evidence <safe>/);
});

test("support mirror uses live annotations and does not borrow primary evidence", () => {
  const state = createState();
  state.assembly.supportMirroredCtgs = [{ datasetId: 2, assemblyCtgId: 202, chrName: "Chr01", name: "mirror", totalLength: 1000 }];
  const html = renderAssemblyPage(state);
  for (const kind of ["telomere", "centromere"]) {
    assert.equal([...html.matchAll(new RegExp(`data-${kind}-contig-id="202"`, "g"))].length, 2);
  }
});

test("assembly track filters out low-repeat and interior telomere marks while keeping terminal telomeres and interior centromeres", () => {
  const state = createState();
  state.assembly.chromosomes = [{ chrName: "Chr01", chrOrder: 1, chrLength: 10_000_000, ctgCount: 1, placedBp: 10_000_000 }];
  state.assembly.chrCtgs = [
    {
      assemblyCtgId: 301,
      name: "long_ctg",
      assignedChrName: "Chr01",
      memberCount: 1,
      totalLength: 10_000_000,
      anchorStart: 1,
      refOrient: "+",
      telomereMarks: [
        { ruleId: "tel_left", motif: "TTTAGGG", minRepeat: 15, repeatCount: 20, startBp: 1, endBp: 140, strand: "+", ctgStart: 1, ctgEnd: 140 },
        { ruleId: "tel_weak", motif: "TTAGG", minRepeat: 5, repeatCount: 5, startBp: 300, endBp: 324, strand: "+", ctgStart: 300, ctgEnd: 324 },
        { ruleId: "tel_its", motif: "TTTAGGG", minRepeat: 15, repeatCount: 40, startBp: 5_000_000, endBp: 5_000_279, strand: "+", ctgStart: 5_000_000, ctgEnd: 5_000_279 },
        { ruleId: "tel_right", motif: "CCCTAAA", minRepeat: 15, repeatCount: 25, startBp: 9_999_826, endBp: 10_000_000, strand: "-", ctgStart: 9_999_826, ctgEnd: 10_000_000 },
      ],
      centromereMarks: [
        { cenId: "cen", queryName: "Chr01_centromere", startBp: 4_500_000, endBp: 4_600_000, strand: "+", alignLength: 100_000, identity: 96.5, mapq: 60, ctgStart: 4_500_000, ctgEnd: 4_600_000 },
      ],
      nRegions: [],
      hits: [],
    },
  ];
  state.assembly.supportChrCtgs = [];
  const html = renderAssemblyPage(state);
  assert.match(html, /data-telomere-rule-id="tel_left"/);
  assert.match(html, /data-telomere-rule-id="tel_right"/);
  assert.doesNotMatch(html, /data-telomere-rule-id="tel_weak"/);
  assert.doesNotMatch(html, /data-telomere-rule-id="tel_its"/);
  assert.match(html, /data-centromere-cen-id="cen"/);
});

test("assembly main view renders Cen and Tel markers on Reference track members with tooltips and visibility attrs", () => {
  const state = createState();
  state.assembly.refTrackMembers = [
    {
      assemblyCtgId: 9001,
      name: "Chr01:1-1000",
      referenceChrName: "Chr01",
      segmentStartBp: 1,
      segmentEndBp: 1000,
      anchorStart: 1,
      totalLength: 1000,
      refOrient: "+",
      telomereMarks: [
        {
          ruleId: "ref_tel_1",
          motif: "TTTAGGG",
          minRepeat: 15,
          repeatCount: 25,
          startBp: 1,
          endBp: 175,
          ctgStart: 1,
          ctgEnd: 175,
          strand: "+",
          provenanceJson: JSON.stringify([{ source: "official", id: "plant_tel", note: "ref telomere" }]),
        },
      ],
      centromereMarks: [
        {
          cenId: "ref_cen_1",
          queryName: "Chr01_cen",
          startBp: 450,
          endBp: 550,
          ctgStart: 450,
          ctgEnd: 550,
          strand: "+",
          alignLength: 101,
          identity: 98.4,
          mapq: 60,
        },
      ],
      hits: [],
    },
  ];
  state.assembly.trackView = { showTelomeres: true, showCentromeres: false };
  const html = renderAssemblyPage(state);
  assert.match(html, /data-show-telomeres="true" data-show-centromeres="false"/);
  const refGroup = html.match(/<g[\s\S]*?data-track-role="ref"[\s\S]*?<\/g>\s*<\/g>|<g[^>]*data-track-role="ref"[\s\S]*?data-track-annotation-markers="1"[\s\S]*?<\/g>\s*<\/g>/)?.[0] || "";
  assert.match(refGroup, /data-telomere-marker="1"[\s\S]*?data-telomere-rule-id="ref_tel_1"[\s\S]*?data-telomere-contig-id="9001"/);
  assert.match(refGroup, /TTTAGGG\|repeat=25\|range=1-175\|strand=\+\|official: plant_tel: ref telomere/);
  assert.match(refGroup, /data-centromere-marker="1"[\s\S]*?data-centromere-cen-id="ref_cen_1"[\s\S]*?data-centromere-contig-id="9001"/);
  assert.match(refGroup, /Chr01_cen\|range=450-550\|identity=98\.4\|strand=\+/);

  // Verify end-markers handles Ref members cleanly when assemblyCtgId is omitted and totalLength is used.
  const direct = renderEndMarkers({
    ctg: {
      totalLength: 1000,
      telomereMarks: [{ ruleId: "r1", motif: "TTTAGGG", repeatCount: 20, ctgStart: 1, ctgEnd: 140, strand: "+" }],
      centromereMarks: [{ cenId: "c1", queryName: "cenQ", ctgStart: 400, ctgEnd: 500, strand: "+" }],
    },
    rect: { x: 0, width: 200 },
    y: 10,
    barHeight: 14,
    escapeHtml: v => String(v),
    escapeAttr: v => String(v),
  });
  assert.match(direct, /data-telomere-contig-id=""/);
  assert.match(direct, /data-centromere-contig-id=""/);
  assert.doesNotMatch(direct, /undefined/);
});
