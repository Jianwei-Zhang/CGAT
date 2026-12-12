import assert from "node:assert/strict";
import test from "node:test";
import { normalizeGrtProjectView } from "../grt-state.js";
import { buildGrtResultPlan, resolveGrtResultContext } from "../grt-result-state.js";
import { buildGrtResultScene } from "../grt-result-render.js";
import { normalizeFinalPathByChr } from "../final-path-state.js";
import { restoreFinalPathFromGrtBaseline, runFinalPathHistoryAction } from "../final-path-runtime.js";
import { buildSubviewGrtAnchorReferences } from "../subview-grt-anchor-state.js";

function fixture() {
  const parent = (id) => ({ segment_id: `p${id}`, kind: "source", length: 100, source_length: 100,
    assembly_ctg_id: id, assembly_source_start: 1, assembly_source_end: 100,
    source: { dataset: "primary", contig: `ctg${id}`, start: 1, end: 100, orientation: "+" } });
  const retained = (id) => ({ segmentId: `p${id}`, type: "ctg", serverBaseline: true,
    datasetName: "primary", ctgName: `ctg${id}`, overallLen: 100, start: 1, end: 100,
    source: parent(id).source });
  const patch = (family, length) => ({ segmentId: `auto-${family}`, type: "ctg", ctgName: "ctg1",
    datasetName: `@cgat.auto:${"a".repeat(64)}:${family}`, overallLen: length, start: 1, end: length,
    source: { dataset: `@cgat.auto:${"a".repeat(64)}:${family}`, contig: "ctg1", start: 1, end: length, orientation: "+" },
    refinement: { tool: "degap", family, candidateId: "c".repeat(64), generation: "b".repeat(64),
      ...(family === "tel" ? { operation: "prepend_tel" } : { editId: "bridge" }) } });
  const gap = (id) => ({ segment_id: id, kind: "gap", length: 100 });
  const endpoint = (id) => ({ ...parent(id).source, assembly_ctg_id: id, assembly_source_start: 1, assembly_source_end: 100 });
  const evidence = (id) => ({ evidence_id: `ev-${id}`, final_path_segment_id: id,
    source: endpoint(1), target: endpoint(2), tool: "minimap2", identity: 1, aligned_length: 100 });
  return {
    recipe: { final_path_schema_version: "3" },
    final_path_by_chr: { chr4: { chr: "chr4", grt_display_available: true, q4_sha256: "parent",
      segments: [parent(1), gap("open"), parent(2), gap("closed"), parent(3)],
      display_evidence: [evidence("p1"), evidence("closed"), evidence("auto-gap")] } },
    auto_final_path_by_chr: { chr4: { segments: [patch("tel", 20), retained(1),
      { type: "gap", segmentId: "open", gapSizeBp: 100 }, retained(2), patch("gap", 32537), retained(3)] } },
  };
}

function open(raw = fixture(), saved = null) {
  const grtProjectView = normalizeGrtProjectView(raw);
  const current = saved || { chr4: { mode: "segments", ...raw.auto_final_path_by_chr.chr4 } };
  return { selectedChrName: "chr4", grtProjectView, finalPathByChr: normalizeFinalPathByChr(current),
    grtResultDisplayByChr: { chr4: { main: true, subview: true } } };
}

test("Auto uses actual retained intervals and evidence, not LGZ gaps, aliases or synthetic anchors", () => {
  const assembly = open();
  const context = resolveGrtResultContext(assembly);
  assert.ok(context.mainEnabled && context.subviewEnabled);
  const parent = assembly.grtProjectView.baselineFinalPathByChr.chr4;
  assert.equal(buildGrtResultPlan(parent).junctions.length, 2);
  assert.equal(parent.displayEvidence.length, 3);
  assert.equal(context.baselineEntry.q4Sha256, undefined);
  const plan = buildGrtResultPlan(context.baselineEntry);
  assert.deepEqual(plan.intervals.map((i) => i.assemblyCtgId), [1, 2, 3]);
  assert.deepEqual(plan.additions.map((i) => [i.kind, i.length]), [["tel", 20], ["gap", 32537]]);
  assert.deepEqual(plan.displayEvidence.map((e) => e.evidenceId), ["ev-p1"]);
  assert.deepEqual(plan.junctions.map((j) => [j.kind, j.left.segmentId, j.right.segmentId]), [["gap", "p1", "p2"]]);
  const entries = [1,2,3].map((id) => ({ key: `lane${id}`, ctg: { assemblyCtgId: id, totalLength: 100 },
    rect: { x: 10, width: 100 }, y: 40 * id, height: 14 }));
  const scene = buildGrtResultScene({ plan, entries });
  assert.match(scene.overlaysByKey.get("lane1"), /data-grt-auto-addition="tel"/);
  assert.match(scene.overlaysByKey.get("lane2"), /CGAT Auto · degap · \+32537 bp/);
  assert.match(scene.evidenceMarkup, /ev-p1/);
  assert.doesNotMatch(scene.junctionMarkup, /lane3/);
  const evidenceOnly = buildGrtResultScene({ plan, entries, layers: { resultPath: false } });
  assert.equal(evidenceOnly.junctionMarkup, "");
  assert.equal(evidenceOnly.evidenceMarkup, scene.evidenceMarkup);
  assert.deepEqual(buildSubviewGrtAnchorReferences(assembly, []), []);
});

test("edited, phased, unverifiable, or unplaced paths cannot enable the Auto overlay", () => {
  for (const change of [
    (a) => { a.finalPathByChr.chr4.segments[1].start = 5; },
    (a) => { a.finalPathByChr.chr4.segments[4].source.dataset = "foreign"; },
    (a) => { a.finalPathByChr.chr4.segments[4].refinement.mode = "manual"; },
    (a) => { a.isChrPhased = true; },
    (a) => { a.grtProjectView.recipe.finalPathSchemaVersion = "1"; },
  ]) {
    const a = open();
    change(a);
    assert.equal(resolveGrtResultContext(a).available, false);
    assert.equal(a.grtProjectView.autoFinalPathByChr.chr4.segments[1].start, 1);
  }
  for (const change of [
    (r) => { r.auto_final_path_by_chr.chr4 = null; },
    (r) => { delete r.auto_final_path_by_chr.chr4.segments[4].refinement; },
    (r) => { r.final_path_by_chr.chr4.grt_display_available = false; },
    (r) => { delete r.final_path_by_chr.chr4; },
  ]) {
    const raw = fixture();
    change(raw);
    assert.equal(resolveGrtResultContext(open(raw, open().finalPathByChr)).available, false);
  }
  const raw = fixture();
  delete raw.auto_final_path_by_chr;
  const a = open(raw, open().finalPathByChr);
  assert.equal(resolveGrtResultContext(a).baselineEntry, null);
  a.finalPathByChr = normalizeFinalPathByChr(a.grtProjectView.baselineFinalPathByChr);
  assert.equal(resolveGrtResultContext(a).available, true);
});

test("restore, undo, redo and reopen use the same verified Auto path without adopting an edited row", async () => {
  const assembly = open();
  assembly.finalPathByChr.chr4.segments.splice(4, 1);
  assembly.finalPathByChr.chr4.hiddenPrimaryCtgIds = [8];
  let state = { locale: "en", session: { workspacePath: "fixture", projectId: 1 }, assembly };
  const store = { getState: () => state, setState: (patch) => { state = { ...state, ...patch }; } };
  const writes = [];
  const deps = { rerender() {}, confirm(message) { assert.match(message, /chr4.*CGAT Auto/); return true; },
    persistProjectAssemblyViewState(payload) { writes.push(structuredClone(payload.finalPathByChr)); return payload; } };
  const restore = () => restoreFinalPathFromGrtBaseline({}, store, { targetChrName: "chr4" }, deps);
  const result = await restore();
  assert.equal(result.totalLength, 32957);
  assert.equal(result.serverBaseline, undefined);
  assert.equal(result.q4Sha256, undefined);
  assert.deepEqual(result.hiddenPrimaryCtgIds, [8]);
  assert.ok(result.segments.every((s) => !s.assemblyCtgId && !s.autoAddition));
  assert.equal(result.segments[4].refinement.editId, "bridge");
  assert.equal(resolveGrtResultContext(state.assembly).available, true);
  await restore();
  assert.equal(writes.length, 1);
  await runFinalPathHistoryAction({}, store, { action: "undo" }, deps);
  assert.equal(resolveGrtResultContext(state.assembly).available, false);
  await runFinalPathHistoryAction({}, store, { action: "redo" }, deps);
  assert.equal(writes.length, 3);
  const reopened = open(fixture(), JSON.parse(JSON.stringify(writes.at(-1))));
  assert.equal(resolveGrtResultContext(reopened).available, true);
  state.assembly.grtProjectView.autoFinalPathByChr.chr4 = null;
  assert.equal(await restore(), null);
  assert.equal(writes.length, 3);
});
