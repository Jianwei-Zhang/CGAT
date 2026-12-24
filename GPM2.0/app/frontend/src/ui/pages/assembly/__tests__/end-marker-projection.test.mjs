import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import {
  chromosomeEndMarginBp,
  createSegmentMarkerProjector,
  filterTerminalMarksOnSpan,
  isDisplayableTelomereMark,
  markerBarRect,
  markerCheckboxes,
  renderPreviewMarkerToggleButtons,
} from "../end-marker-projection.js";
import { buildProjectPreviewModel } from "../../project-preview-state.js";
import { runFinalPathExportStep, buildViewportScopedSvgMarkup } from "../final-path-export-runtime.js";
import { PDFDocument } from "pdf-lib";

const ctg = { assemblyCtgId: 8, datasetName:"support", name:"frag", originId:"src", previewMarks:[
  {kind:"tel",startBp:101,endBp:110,ctgStart:91,ctgEnd:100},
  {kind:"cen",startBp:185,endBp:200,ctgStart:1,ctgEnd:16},
] };
test("reverse fragments: source and local slices clip in their own coordinate systems", () => {
  const project = createSegmentMarkerProjector([ctg]);
  const local = {type:"ctg", assemblyCtgId:8, start:95,end:10};
  assert.deepEqual(project(local), [{kind:"tel",start:0,end:5},{kind:"cen",start:79,end:86}]);
  const original = {...local, source:{dataset:"support",contig:"src"},start:108,end:190};
  assert.deepEqual(project(original), [{kind:"tel",start:0,end:3},{kind:"cen",start:77,end:83}]);
  assert.deepEqual(project({...original,source:{dataset:"other",contig:"src"}}), []);
  assert.deepEqual(project({...local,start:20,end:50}),[]);
});

test("extension provenance marks the retained terminal base only", () => {
  const project = createSegmentMarkerProjector();
  const patch = {type:"ctg",sourceKind:"refinement_patch",overallLen:50,start:50,end:5};
  assert.deepEqual(project(patch), []);
  assert.deepEqual(project({...patch,refinement:{operation:"append_tel"}}),[{kind:"tel",start:0,end:1}]);
  assert.deepEqual(project({...patch,refinement:{operation:"prepend_tel"}}),[]);
});

for (const kind of ["png","svg","pdf"]) test(`Final Path ${kind} uses shared prefs in fallback graph snapshot`, async () => {
  const png = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+cuk0AAAAASUVORK5CYII=";
  let markup, bytes;
  await runFinalPathExportStep({step:{kind,outputPath:`out.${kind}`},host:{querySelector:()=>null},
    state:{assembly:{finalPathMarkerSources:[ctg],selectedChrName:"A",trackView:{showTelomeres:false},finalPathTrackView:{showTelomeres:true}}},
    finalPathEntry:{chrName:"A",segments:[{type:"ctg",assemblyCtgId:8,segmentId:"s",ctgName:"frag",overallLen:100,start:95,end:10}]},
    deps:{renderFinalPathViewportPng:async snap=>{markup=buildViewportScopedSvgMarkup(snap);return png;},
      writeFinalPathExportTextFile:async args=>{markup=args.text;},writeFinalPathExportBinaryFile:async args=>{bytes=args.bytesBase64;}}});
  assert.match(markup, /<rect data-path-mark="cen"/);
  assert.doesNotMatch(markup, /<rect data-path-mark="tel"/);
  if (kind === "pdf") assert.equal((await PDFDocument.load(bytes)).getPageCount(),1);
});

test("markerBarRect enforces a 6px minimum visible width bounded by bar width and unified toggles share pill semantics", () => {
  const tinyOnWide = markerBarRect({ start: 0, end: 10 }, 10_000_000, { x: 100, width: 400 });
  assert.equal(tinyOnWide.width, 6);
  assert.equal(tinyOnWide.x, 100);

  const tinyOnNarrow = markerBarRect({ start: 0, end: 10 }, 10_000_000, { x: 50, width: 4 });
  assert.equal(tinyOnNarrow.width, 4);
  assert.equal(tinyOnNarrow.x, 50);

  const escape = (v) => String(v);
  const labels = { telomereMarkers: "端粒标记", centromereMarkers: "着丝粒候选区域" };
  const assemblyMarkup = markerCheckboxes({ showTelomeres: true, showCentromeres: false }, labels, escape);
  assert.match(assemblyMarkup, /class="end-marker-pill is-cen"[^>]*data-app-tooltip="着丝粒候选区域"/);
  assert.match(assemblyMarkup, /class="end-marker-pill is-tel is-active"[^>]*data-app-tooltip="端粒标记"/);
  assert.ok(
    assemblyMarkup.indexOf('data-track-marker-visibility="showCentromeres"') <
      assemblyMarkup.indexOf('data-track-marker-visibility="showTelomeres"'),
    "Cen checkbox must appear before Tel checkbox",
  );
  assert.ok(
    assemblyMarkup.indexOf("is-cen") < assemblyMarkup.indexOf("is-tel"),
    "Cen pill must appear before Tel pill",
  );
  assert.match(assemblyMarkup, /end-marker-pill-dot/);

  const previewMarkup = renderPreviewMarkerToggleButtons({ showTelomeres: false, showCentromeres: true }, labels, escape);
  assert.match(previewMarkup, /class="end-marker-pill is-cen is-active"[^>]*data-preview-marker-toggle="showCentromeres" aria-pressed="true"/);
  assert.match(previewMarkup, /class="end-marker-pill is-tel"[^>]*data-preview-marker-toggle="showTelomeres" aria-pressed="false"/);
  assert.ok(
    previewMarkup.indexOf('data-preview-marker-toggle="showCentromeres"') <
      previewMarkup.indexOf('data-preview-marker-toggle="showTelomeres"'),
    "Cen toggle button must appear before Tel toggle button",
  );

  const baseCss = readFileSync(new URL("../../../../styles/base.css", import.meta.url), "utf8");
  const assemblyCss = readFileSync(new URL("../../../../styles/assembly.css", import.meta.url), "utf8");
  const previewCss = readFileSync(new URL("../../../../styles/project-preview.css", import.meta.url), "utf8");
  assert.match(baseCss, /--end-marker-tel-color:\s*#b33f4a;/);
  assert.match(baseCss, /--end-marker-cen-color:\s*#0f766e;/);
  assert.doesNotMatch(assemblyCss, /\.track-telomere-marker\.is-rule-/);
  assert.match(assemblyCss, /\.track-telomere-marker\s*\{[^}]*fill:\s*var\(--end-marker-tel-color/);
  assert.match(assemblyCss, /\.track-telomere-marker\s*\{[^}]*stroke:\s*none;/);
  assert.match(assemblyCss, /\.track-centromere-marker\s*\{[^}]*fill:\s*var\(--end-marker-cen-color/);
  assert.match(assemblyCss, /\.track-centromere-marker\s*\{[^}]*stroke:\s*none;/);
  assert.match(previewCss, /\[data-preview-mark="tel"\]\s*\{[^}]*var\(--end-marker-tel-color/);
  assert.match(previewCss, /\[data-preview-mark="cen"\]\s*\{[^}]*var\(--end-marker-cen-color/);
});

test("telomere display guards suppress low-repeat and interior marks while preserving terminal telomeres and interior centromeres", () => {
  const tenMb = 10_000_000;
  assert.equal(isDisplayableTelomereMark({ motif: "TTAGG", repeatCount: 5, ctgStart: 1, ctgEnd: 25 }, tenMb), false);
  assert.equal(isDisplayableTelomereMark({ motif: "TTTAGGG", repeatCount: 14, ctgStart: 1, ctgEnd: 98 }, tenMb), false);
  assert.equal(isDisplayableTelomereMark({ motif: "TTTAGGG", repeatCount: 15, ctgStart: 1, ctgEnd: 105 }, tenMb), true);
  assert.equal(isDisplayableTelomereMark({ motif: "TTTAGGG", repeatCount: 30, ctgStart: 5_000_000, ctgEnd: 5_000_209 }, tenMb), false);
  assert.equal(isDisplayableTelomereMark({ motif: "CCCTAAA", repeatCount: 20, ctgStart: 9_999_861, ctgEnd: 10_000_000 }, tenMb), true);

  const pathLen = 60_000_000;
  const filtered = filterTerminalMarksOnSpan(
    [
      { kind: "tel", start: 0, end: 140 },
      { kind: "tel", start: 29_999_900, end: 30_000_000 },
      { kind: "cen", start: 25_000_000, end: 26_000_000 },
      { kind: "tel", start: 59_999_860, end: 60_000_000 },
    ],
    0,
    pathLen,
  );
  assert.deepEqual(filtered, [
    { kind: "tel", start: 0, end: 140 },
    { kind: "cen", start: 25_000_000, end: 26_000_000 },
    { kind: "tel", start: 59_999_860, end: 60_000_000 },
  ]);

  assert.equal(chromosomeEndMarginBp(60_000_000), 1_000_000);
  assert.equal(chromosomeEndMarginBp(2_000_000), 100_000);
  assert.equal(chromosomeEndMarginBp(100_000), 50_000);

  const cards = buildProjectPreviewModel({
    chromosomes: [{ chrName: "C01", chrLength: 60_000_000 }],
    referenceGenomeId: 1,
    project: { primaryDatasetId: 1, supportDatasetIds: [2] },
    datasets: [
      { datasetId: 1, name: "DS1_hifiasm" },
      { datasetId: 2, name: "DS4_nextdenovo" },
    ],
    ctgs: [
      {
        assemblyCtgId: 1,
        datasetId: 1,
        datasetName: "DS1_hifiasm",
        name: "ctg_full",
        totalLength: 60_000_000,
        assignedChrName: "C01",
        anchorStart: 0,
        previewMarks: [
          { kind: "tel", startBp: 1, endBp: 210, ctgStart: 1, ctgEnd: 210 },
          { kind: "tel", startBp: 15_000_000, endBp: 15_000_210, ctgStart: 15_000_000, ctgEnd: 15_000_210 },
          { kind: "cen", startBp: 28_000_000, endBp: 29_000_000, ctgStart: 28_000_000, ctgEnd: 29_000_000 },
          { kind: "tel", startBp: 59_999_791, endBp: 60_000_000, ctgStart: 59_999_791, ctgEnd: 60_000_000 },
        ],
      },
      {
        assemblyCtgId: 2,
        datasetId: 2,
        datasetName: "DS4_nextdenovo",
        name: "ctg_mid_frag",
        totalLength: 3_000_000,
        assignedChrName: "C01",
        anchorStart: 25_000_000,
        previewMarks: [
          { kind: "tel", startBp: 1, endBp: 210, ctgStart: 1, ctgEnd: 210 },
          { kind: "cen", startBp: 1_000_000, endBp: 1_100_000, ctgStart: 1_000_000, ctgEnd: 1_100_000 },
        ],
      },
    ],
    finalPathByChr: {
      C01: {
        segments: [
          { type: "ctg", assemblyCtgId: 1, datasetName: "DS1_hifiasm", start: 1, end: 30_000_000, overallLen: 60_000_000 },
          { type: "ctg", assemblyCtgId: 2, datasetName: "DS4_nextdenovo", start: 1, end: 3_000_000, overallLen: 3_000_000 },
          { type: "ctg", assemblyCtgId: 1, datasetName: "DS1_hifiasm", start: 33_000_001, end: 60_000_000, overallLen: 60_000_000 },
        ],
      },
    },
  });
  const card = cards[0];
  const pathTelCount = card.paths[0].parts.flatMap((p) => p.marks || []).filter((m) => m.kind === "tel").length;
  const pathCenCount = card.paths[0].parts.flatMap((p) => p.marks || []).filter((m) => m.kind === "cen").length;
  assert.equal(pathTelCount, 2, "Final Path must keep only 5' and 3' terminal telomeres and suppress buried junction/interior telomeres");
  assert.equal(pathCenCount, 2, "Final Path must preserve interior centromeres");

  const ds1Marks = card.tracks.find((t) => t.name === "DS1_hifiasm").positioned[0].marks || [];
  assert.equal(ds1Marks.filter((m) => m.kind === "tel").length, 2);
  assert.equal(ds1Marks.filter((m) => m.kind === "cen").length, 1);

  const ds4Marks = card.tracks.find((t) => t.name === "DS4_nextdenovo").positioned[0].marks || [];
  assert.equal(ds4Marks.filter((m) => m.kind === "tel").length, 0, "Fragmented interior contig in DS4 must not show interior telomere bars");
  assert.equal(ds4Marks.filter((m) => m.kind === "cen").length, 1);
});
