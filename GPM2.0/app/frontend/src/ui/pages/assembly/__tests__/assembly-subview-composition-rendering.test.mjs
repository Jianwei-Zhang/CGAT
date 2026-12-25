import {
  test,
  assert,
  renderAssemblyPage,
  createState,
} from "./tabs-semantics-harness.mjs";
import { buildSubviewCompositionCandidates } from "../subview-composition-candidates.js";
import {
  applySubviewComposition,
  normalizeSubviewComposition,
} from "../subview-composition-state.js";
import { buildSubviewAnchorEndpointKey } from "../subview-anchor-state.js";

function compositionState(composition, candidates, pairwiseEvidence = null, assemblyPatch = {}) {
  return createState({
    assembly: {
      subviewTrackView: { alignmentLength: 1, minIdentityPct: 0 },
      ...assemblyPatch,
      subview: {
        ...applySubviewComposition({}, composition),
        pairwiseEvidence,
      },
      subviewCompositionCandidates: candidates,
      subviewCompositionCandidatesLoaded: true,
      subviewCompositionViewport: { bpPerPx: 10, leftBp: 0, topPx: 0 },
    },
  });
}

test("composition canvas keeps world positions and exposes evidence cuts from real hit intervals", () => {
  const candidates = buildSubviewCompositionCandidates({
    primaryDatasetId: 1,
    allChrCtgs: [
      { assemblyCtgId: 1, datasetId: 1, name: "ctg1", lengthBp: 1000 },
      { assemblyCtgId: 2, datasetId: 2, name: "ctg2", lengthBp: 1000 },
    ],
  });
  const composition = normalizeSubviewComposition({
    members: [
      { ...candidates[0], lane: "top", xBp: -500 },
      { ...candidates[1], lane: "bottom", xBp: 2000 },
    ],
  });
  const html = renderAssemblyPage(compositionState(composition, candidates, {
    status: "loaded",
    hits: [{
      hitKey: "mixed-1", alignLength: 150, mapq: 60,
      queryAssemblyCtgId: 1,
      subjectAssemblyCtgId: 2,
      queryStart: 100,
      queryEnd: 200,
      subjectStart: 300,
      subjectEnd: 450,
      strand: "+",
    }],
    coverage: [{ status: "ready" }],
  }));

  assert.match(html, /data-subview-composition-scene="1"/);
  assert.match(
    html,
    /class="subview-candidate-badge" data-app-tooltip="自由组合 · 上轨 1 \/ 下轨 1"><strong class="subview-candidate-slot">C<\/strong>[\s\S]*?class="subview-candidate-name">组合<\/span><span class="subview-candidate-meta"> · 上1\/下1<\/span>[\s\S]*?data-subview-action="clear-composition"/,
  );
  assert.equal((html.match(/data-subview-action="swap-track-order"/g) || []).length, 1);
  assert.match(
    html,
    /class="assembly-track-label-row" style="top:61px"[^>]*><span>上轨<\/span><\/div>[\s\S]*?data-subview-action="swap-track-order"[\s\S]*?class="assembly-track-label-row" style="top:169px"[^>]*><span>下轨<\/span><\/div>/,
  );
  // Default-size composition ruler remains at 48; top lane starts at 65,
  // preserving the requested half-height gap (17 instead of 34 pixels).
  assert.match(html, /class="track-ruler-line" x1="0" y1="48"/);
  assert.match(html, /data-subview-composition-entity-key="assembly:1"[\s\S]*?y="65"/);
  assert.doesNotMatch(html, /data-subview-composition-swap/);
  assert.match(html, /data-subview-composition-entity-key="assembly:1"[\s\S]*data-subview-rect-x="-50\.00"/);
  assert.match(html, /data-subview-composition-entity-key="assembly:1"[\s\S]*data-subview-world-start-bp="-500"/);
  assert.match(html, /data-subview-composition-entity-key="assembly:2"[\s\S]*data-subview-rect-x="200\.00"/);
  assert.match(html, /data-subview-ruler-window-start="0\.0000"/);
  assert.match(html, /data-subview-hit-key="mixed-1"/);
  assert.match(html, /class="subview-anchor-line"[\s\S]*data-subview-anchor-object-id="edge:mixed-1:left"/);
  assert.match(html, /data-subview-anchor-hit-key="mixed-1"[\s\S]*data-subview-anchor-top-cut-bp="100"[\s\S]*data-subview-anchor-bottom-cut-bp="300"/);
  assert.match(html, /data-subview-anchor-hit-key="mixed-1"[\s\S]*data-subview-anchor-top-cut-bp="200"[\s\S]*data-subview-anchor-bottom-cut-bp="450"/);
});

test("composition canvas renders each effective direction once in labels and hover titles", () => {
  const candidates = buildSubviewCompositionCandidates({
    primaryDatasetId: 1,
    allChrCtgs: [
      { assemblyCtgId: 1, datasetId: 1, name: "ctg1@Chr01 (+)", lengthBp: 1000, orient: "-" },
      { assemblyCtgId: 2, datasetId: 2, name: "ctg2@Chr01 (-)", lengthBp: 1000, orient: "-" },
    ],
  });
  const composition = normalizeSubviewComposition({
    members: [
      { ...candidates[0], lane: "top", xBp: 0 },
      { ...candidates[1], lane: "bottom", xBp: 0, flipped: true },
    ],
  });
  const html = renderAssemblyPage(compositionState(composition, candidates));

  assert.match(html, /data-subview-composition-entity-key="assembly:1"[\s\S]*?<desc data-app-tooltip-source>ctg1@Chr01 \(-\) \| Start: 0 bp \| Length: 1000 bp \|/);
  assert.match(html, /data-subview-composition-entity-key="assembly:1"[\s\S]*?>ctg1 \(-\)<\/text>/);
  assert.match(html, /data-subview-composition-entity-key="assembly:2"[\s\S]*?<desc data-app-tooltip-source>ctg2@Chr01 \(\+\) \| Start: 0 bp \| Length: 1000 bp \|/);
  assert.match(html, /data-subview-composition-entity-key="assembly:2"[\s\S]*?>ctg2 \(\+\)<\/text>/);
  assert.doesNotMatch(html, />ctg1@Chr01 \(-\)<\/text>|>ctg2@Chr01 \(\+\)<\/text>/);
  assert.doesNotMatch(html, /ctg1@Chr01 \(\+\) \(-\)|ctg2@Chr01 \(-\) \(\+\)/);
  assert.equal(composition.members[0].label, "ctg1@Chr01 (+)");
  assert.equal(composition.members[1].label, "ctg2@Chr01 (-)");
});

test("composition canvas projects each reference member against the paired contig only", () => {
  const candidates = buildSubviewCompositionCandidates({
    primaryDatasetId: 1,
    allChrCtgs: [{
      assemblyCtgId: 1,
      datasetId: 1,
      name: "ctg1",
      lengthBp: 1000,
      hits: [{
        hitKey: "ref-hit-1", blockLength: 100, mapq: 60,
        refStart: 1000,
        refEnd: 1100,
        ctgStart: 200,
        ctgEnd: 300,
        strand: "+",
      }],
    }],
    refCtgs: [{
      assemblyCtgId: 1,
      name: "Chr01:900-1200",
      referenceChrName: "Chr01",
      segmentStartBp: 900,
      segmentEndBp: 1200,
      lengthBp: 301,
    }],
  });
  const composition = normalizeSubviewComposition({
    members: [
      { ...candidates[0], lane: "top", xBp: 0 },
      { ...candidates[1], lane: "bottom", xBp: 0 },
    ],
  });
  const html = renderAssemblyPage(compositionState(composition, candidates));

  assert.match(html, /data-subview-composition-entity-key="assembly:1"/);
  assert.match(html, /data-subview-composition-entity-key="ref:Chr01:900-1200"/);
  assert.match(html, /data-subview-hit-key="reference:assembly:1\|ref:Chr01:900-1200\|ref-hit-1"/);
});

test("Local View composition and pair modes render Ref Cen and Tel markers and honor visibility toggles", () => {
  const refMember = {
    assemblyCtgId: 9201,
    name: "Chr01:1-1000",
    referenceChrName: "Chr01",
    segmentStartBp: 1,
    segmentEndBp: 1000,
    anchorStart: 1,
    totalLength: 1000,
    lengthBp: 1000,
    refOrient: "+",
    telomereMarks: [
      { ruleId: "ref_tel_local", motif: "TTTAGGG", minRepeat: 15, repeatCount: 20, startBp: 1, endBp: 140, ctgStart: 1, ctgEnd: 140, strand: "+" },
    ],
    centromereMarks: [
      { cenId: "ref_cen_local", queryName: "Chr01_cen_local", startBp: 450, endBp: 550, ctgStart: 450, ctgEnd: 550, strand: "+", identity: 97.5 },
    ],
    hits: [],
  };
  const candidates = buildSubviewCompositionCandidates({
    primaryDatasetId: 1,
    allChrCtgs: [{ assemblyCtgId: 1, datasetId: 1, name: "ctg1", lengthBp: 1000, hits: [] }],
    refCtgs: [refMember],
  });
  const composition = normalizeSubviewComposition({
    members: [
      { ...candidates[0], lane: "top", xBp: 0 },
      { ...candidates[1], lane: "bottom", xBp: 0 },
    ],
  });
  const state = compositionState(composition, candidates);
  state.assembly.trackView = { showTelomeres: true, showCentromeres: false };
  const compHtml = renderAssemblyPage(state);
  assert.match(compHtml, /data-subview-panel="1" data-show-centromeres="false" data-show-telomeres="true"/);
  assert.match(compHtml, /data-telomere-rule-id="ref_tel_local"[\s\S]*?data-telomere-contig-id="9201"/);
  assert.match(compHtml, /data-centromere-cen-id="ref_cen_local"[\s\S]*?data-centromere-contig-id="9201"/);

  // Pair (2-contig) mode with Ref track member also renders Ref Cen & Tel marks.
  const pairState = compositionState(null, []);
  pairState.assembly.refTrackMembers = [refMember];
  pairState.assembly.chrCtgs = [{ assemblyCtgId: 1, datasetId: 1, name: "ctg1", totalLength: 1000, lengthBp: 1000, anchorStart: 1, refOrient: "+", hits: [] }];
  pairState.assembly.trackView = { showTelomeres: false, showCentromeres: true };
  pairState.assembly.subview = {
    mode: "2-contig",
    summary: {
      mode: "2-contig",
      selections: [
        { role: "primary", contigId: 1 },
        { role: "ref", contigId: 9201 },
      ],
    },
  };
  const pairHtml = renderAssemblyPage(pairState);
  assert.match(pairHtml, /data-subview-panel="1" data-show-centromeres="true" data-show-telomeres="false"/);
  assert.match(pairHtml, /data-telomere-rule-id="ref_tel_local"[\s\S]*?data-telomere-contig-id="9201"/);
  assert.match(pairHtml, /data-centromere-cen-id="ref_cen_local"[\s\S]*?data-centromere-contig-id="9201"/);
});

test("saved members become unavailable only after candidate loading has completed", () => {
  const composition = normalizeSubviewComposition({
    members: [{
      assemblyCtgId: 9,
      source: { role: "support", datasetId: 2 },
      label: "gone",
      lengthBp: 100,
      lane: "top",
      xBp: 0,
    }],
  });
  const loadedHtml = renderAssemblyPage(compositionState(composition, []));
  const loadingState = compositionState(composition, []);
  loadingState.assembly.subviewCompositionCandidatesLoaded = false;
  const loadingHtml = renderAssemblyPage(loadingState);

  assert.match(loadedHtml, /class="track-ctg-group[^"]* is-unavailable"/);
  assert.doesNotMatch(loadingHtml, /class="track-ctg-group[^"]* is-unavailable"/);
});

test("composition canvas keeps baseline LGZ anchors when result display is off and Final Path diverges", () => {
  const candidates = buildSubviewCompositionCandidates({
    primaryDatasetId: 1,
    allChrCtgs: [
      { assemblyCtgId: 1, datasetId: 1, name: "ctg1", lengthBp: 1000 },
      { assemblyCtgId: 2, datasetId: 2, name: "ctg2", lengthBp: 1000 },
    ],
  });
  const composition = normalizeSubviewComposition({
    members: [
      { ...candidates[0], lane: "top", xBp: 0 },
      { ...candidates[1], lane: "bottom", xBp: 0 },
    ],
    manualAnchors: [{
      manualAnchorId: "grt-copy:origin",
      coordinateSpace: "assembly",
      origin: { kind: "grt", originId: "origin", baselineKey: "base", chrName: "Chr01", connectionKind: "link" },
      endpointA: {
        endpointKey: buildSubviewAnchorEndpointKey({
          role: candidates[0].source.role,
          contigId: candidates[0].assemblyCtgId,
          datasetId: candidates[0].source.datasetId,
          source: candidates[0].source.sourceType,
        }),
        contigId: 1, cutBp: 100, lengthBp: 1000,
      },
      endpointB: {
        endpointKey: buildSubviewAnchorEndpointKey({
          role: candidates[1].source.role,
          contigId: candidates[1].assemblyCtgId,
          datasetId: candidates[1].source.datasetId,
          source: candidates[1].source.sourceType,
        }),
        contigId: 2, cutBp: 200, lengthBp: 1000,
      },
    }],
  });
  const baseline = {
    mode: "segments",
    chrName: "Chr01",
    grtDisplayAvailable: true,
    segments: [
      {
        segmentId: "left", type: "ctg", assemblyCtgId: 1,
        assemblySourceStart: 1, assemblySourceEnd: 1000, start: 1, end: 100,
        source: { dataset: "primary", contig: "ctg1", start: 1, end: 100, orientation: "+" },
      },
      {
        segmentId: "right", type: "ctg", assemblyCtgId: 2,
        assemblySourceStart: 1, assemblySourceEnd: 1000, start: 200, end: 300,
        source: { dataset: "support", contig: "ctg2", start: 200, end: 300, orientation: "+" },
      },
    ],
  };
  const html = renderAssemblyPage(compositionState(composition, candidates, null, {
    selectedChrName: "Chr01",
    finalPathByChr: { Chr01: { mode: "segments", chrName: "Chr01", segments: [] } },
    grtProjectView: { baselineFinalPathByChr: { Chr01: baseline } },
    grtResultDisplayByChr: { Chr01: { main: false, subview: false } },
  }));

  assert.match(html, /data-subview-composition-scene="1"/);
  assert.match(html, /data-subview-anchor-kind="grt"/);
  assert.match(html, /class="subview-anchor-line is-active"[\s\S]*data-subview-anchor-object-id="manual:grt-copy:origin"/);
  assert.match(html, /data-subview-anchor-top-contig-id="1"/);
  assert.match(html, /data-subview-anchor-bottom-contig-id="2"/);
  assert.match(html, /data-subview-fragment-contig-id="1"/);
  assert.match(html, /data-subview-fragment-contig-id="2"/);
  assert.match(html, /class="main-anchor-fragment-separator subview-anchor-separator"/);
  assert.match(html, /class="subview-anchor-line is-active"[\s\S]*data-subview-anchor-preview="1"/);
});

for (const candidatesLoaded of [true, false]) {
  test(`composition retains source-fragment drag identity with candidate catalog loaded=${candidatesLoaded}`, () => {
    const candidates = buildSubviewCompositionCandidates({ primaryDatasetId: 1,
      allChrCtgs: [1, 2].map((assemblyCtgId) => ({ assemblyCtgId, datasetId: 1,
        name: `part${assemblyCtgId}`, lengthBp: 1000,
        sourceFragment: { sourceSeqId: 1, groupKey: "n-fragment:chr:one" },
      })),
    });
    const composition = normalizeSubviewComposition({ members: candidates.map((candidate, i) => ({
      ...candidate, xBp: i * 1200, lane: "top",
    })) });
    const state = compositionState(composition, candidatesLoaded ? candidates : []);
    state.assembly.subviewCompositionCandidatesLoaded = candidatesLoaded;
    const html = renderAssemblyPage(state);
    for (const id of [1, 2]) {
      const group = html.match(new RegExp(`<g[^>]*data-subview-composition-entity-key="assembly:${id}"[^>]*>`))?.[0];
      assert.ok(group);
      assert.match(group, /data-source-fragment-seq-id="1"/);
      assert.match(group, /data-source-fragment-group="n-fragment:chr:one"/);
    }
  });
}

test("composition box selections highlight exactly the selected local member instances", () => {
  const candidates = buildSubviewCompositionCandidates({ primaryDatasetId: 1,
    allChrCtgs: [{ assemblyCtgId: 1, datasetId: 1, name: "one", lengthBp: 100 },
      { assemblyCtgId: 2, datasetId: 2, name: "two", lengthBp: 100 }] });
  const composition = normalizeSubviewComposition({ members: candidates });
  const state = compositionState(composition, candidates);
  state.assembly.subview.trackPairSelectedCtgs = [
    { trackRole: "primary", contigId: 1, compositionEntityKey: "assembly:1", slot: "top" },
  ];
  const html = renderAssemblyPage(state);
  assert.match(html, /class="track-ctg-group[^"]*is-multi-selected"[^>]*data-subview-composition-entity-key="assembly:1"/);
  assert.doesNotMatch(html, /class="track-ctg-group[^"]*is-multi-selected"[^>]*data-subview-composition-entity-key="assembly:2"/);
});


for (const removeFirst of [false, true]) {
  test(`split local intervals keep evidence from each backing part without crossing deleted sequence, deleted=${removeFirst}`, async () => {
    const { splitLocalMember, deleteLocalMember } = await import("../subview-fragment-model.js");
    const { createIdentityRenderState } = await import("./identity-render-fixture.mjs");
    const state = createIdentityRenderState("composition");
    let comp = normalizeSubviewComposition({ members: state.assembly.subview.summary.members });
    const split = splitLocalMember(comp, "assembly:30", 8000);
    comp = removeFirst ? deleteLocalMember(split.composition, split.members[0].entityKey).composition : split.composition;
    state.assembly.subview = applySubviewComposition(state.assembly.subview, comp);
    const html = renderAssemblyPage(state);
    const bands = [...html.matchAll(/<polygon[^>]+data-subview-hit-key="([^"]+)"[^>]*>/g)].map((match) => match[1]);
    assert.equal(bands.length, removeFirst ? 4 : 9);
    if (removeFirst) {
      assert.ok(bands.every((key) => !key.startsWith("evidence-1|") && !key.startsWith("evidence-4|")));
      assert.doesNotMatch(html, new RegExp(`data-subview-composition-entity-key="${split.members[0].entityKey}"`));
    } else {
      assert.ok(bands.some((key) => key.includes(split.members[0].entityKey)));
      assert.ok(bands.some((key) => key.includes(split.members[1].entityKey)));
    }
    assert.match(html, /source 8,001-16,000/);
    assert.match(html, /data-subview-fragment-entity-key="local:/);
  });
}
