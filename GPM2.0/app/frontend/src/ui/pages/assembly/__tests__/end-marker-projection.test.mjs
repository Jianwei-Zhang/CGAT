import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { createSegmentMarkerProjector, markerBarRect, markerCheckboxes, renderPreviewMarkerToggleButtons } from "../end-marker-projection.js";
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
  const labels = { telomereMarkers: "Tel 标记", centromereMarkers: "着丝粒候选区域" };
  const assemblyMarkup = markerCheckboxes({ showTelomeres: true, showCentromeres: false }, labels, escape);
  assert.match(assemblyMarkup, /class="end-marker-pill is-tel is-active"[^>]*data-app-tooltip="Tel 标记"/);
  assert.match(assemblyMarkup, /class="end-marker-pill is-cen"[^>]*data-app-tooltip="着丝粒候选区域"/);
  assert.match(assemblyMarkup, /end-marker-pill-dot/);

  const previewMarkup = renderPreviewMarkerToggleButtons({ showTelomeres: false, showCentromeres: true }, labels, escape);
  assert.match(previewMarkup, /class="end-marker-pill is-tel"[^>]*data-preview-marker-toggle="showTelomeres" aria-pressed="false"/);
  assert.match(previewMarkup, /class="end-marker-pill is-cen is-active"[^>]*data-preview-marker-toggle="showCentromeres" aria-pressed="true"/);

  const baseCss = readFileSync(new URL("../../../../styles/base.css", import.meta.url), "utf8");
  const assemblyCss = readFileSync(new URL("../../../../styles/assembly.css", import.meta.url), "utf8");
  const previewCss = readFileSync(new URL("../../../../styles/project-preview.css", import.meta.url), "utf8");
  assert.match(baseCss, /--end-marker-tel-color:\s*#b33f4a;/);
  assert.match(baseCss, /--end-marker-cen-color:\s*#0f766e;/);
  assert.doesNotMatch(assemblyCss, /\.track-telomere-marker\.is-rule-/);
  assert.match(assemblyCss, /\.track-telomere-marker\s*\{[^}]*fill:\s*var\(--end-marker-tel-color/);
  assert.match(assemblyCss, /\.track-centromere-marker\s*\{[^}]*fill:\s*var\(--end-marker-cen-color/);
  assert.match(previewCss, /\[data-preview-mark="tel"\]\s*\{[^}]*var\(--end-marker-tel-color/);
  assert.match(previewCss, /\[data-preview-mark="cen"\]\s*\{[^}]*var\(--end-marker-cen-color/);
});
