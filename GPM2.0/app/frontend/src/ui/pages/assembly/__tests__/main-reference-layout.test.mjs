import { test, assert, createState, __testRenderAssemblyMainTrackSections as render } from "./tabs-semantics-harness.mjs";
import { buildDualTrackModel } from "../track-layout.js";
import { collectContigDragTargets, buildSourceFragmentDragPayload, setTrackDragGroupOffsets } from "../source-fragment-drag.js";
import { rebaseTrackDragOffsetsForStableCtgPositions } from "../track-drag-offset-rebase.js";
import { createMainTrackStateController } from "../main-track-state-controller.js";
import { normalizeTrackDragOffsets } from "../selection-state.js";

function example() {
  const row = { assignedChrName: "A", datasetId: 11, orient: "+", placementMode: "auto", memberCount: 1 };
  return [
    { ...row, assemblyCtgId: 1, name: "small", anchorStart: 20_001, totalLength: 50 },
    { ...row, assemblyCtgId: 2, name: "next", anchorStart: 20_101, totalLength: 40_000,
      hits: [{ ctgStart: 1, ctgEnd: 40_000, refStart: 20_101, refEnd: 59_900, blockLength: 40_000, strand: "+" }] },
    { ...row, assemblyCtgId: 3, name: "late", anchorStart: 101, totalLength: 50_000,
      placementMode: "cross_chr_grt_usage", chrOrder: 88, orient: "-",
      hits: [{ ctgStart: 201, ctgEnd: 17_000, refStart: 301, refEnd: 17_100, blockLength: 16_800, strand: "-" }] },
  ];
}

function stateFor(rows, support = false, overrides = {}) {
  const primaryDatasetId = support ? 22 : 11;
  return createState({
    initializer: {
      datasets: [{ datasetId: 11, name: "One" }, { datasetId: 22, name: "Two" }],
      existingProjects: [{ projectId: 7, primaryDatasetId, supportDatasetIds: [support ? 11 : 22] }],
    },
    assembly: {
      selectedChrName: "A", selectedCtgId: 3, chromosomes: [{ chrName: "A", chrLength: 100_000 }],
      chrCtgs: support ? [] : rows, supportChrCtgs: support ? rows : [], supportDatasetId: support ? 11 : null,
      trackView: { primaryTrackDatasetId: primaryDatasetId, alignmentLength: 100, visibleSpanBp: 100_000 },
      refTrackMembers: [{ segmentStartBp: 1, segmentEndBp: 20_050 }, { segmentStartBp: 20_052, segmentEndBp: 100_000 }],
      ...overrides,
    },
  });
}

function model(assembly, visible = assembly.chrCtgs) {
  return buildDualTrackModel({ primaryCtgs: visible, companionCtgs: assembly.supportChrCtgs,
    preserveInputOrder: true, mainView: assembly, selectedPrimaryCtgId: 3 }).primary.ctgs;
}

function bars(html, id) {
  return Array.from(html.matchAll(new RegExp(`<g [^>]*data-track-contig-id="${id}"[^>]*>`, "g")), ([tag]) => {
    const getAttribute = (key) => tag.match(new RegExp(`${key}="([^"]*)"`))?.[1];
    return { getAttribute, width: Number(getAttribute("data-track-rect-width")),
      x: Number(getAttribute("data-track-rect-x")), y: Number(getAttribute("data-track-rect-y")) };
  });
}

function assertGaps(items, gap) {
  for (let i = 1; i < items.length; i++) {
    const actual = items[i].x - items[i - 1].x - items[i - 1].width;
    assert.ok(Math.abs(actual - gap) < 0.021, `expected gap ${gap}, got ${actual}`);
  }
}

test("Main uses one-based target origins, not cumulative chimeric lengths or raw reverse query coordinates", () => {
  const rows = example(), original = structuredClone(rows);
  const { assembly } = stateFor(rows);
  const ctgs = model(assembly);
  assert.deepEqual(ctgs.map((c) => [c.assemblyCtgId, c.startBp, c.endBp, c.laneIndex]),
    [[3, 100, 50_099, 0], [1, 20_000, 20_049, 0], [2, 20_100, 60_099, 0]]);
  assertGaps(ctgs, 20);
  assert.equal(ctgs[0].isSelected, true);
  assert.equal(ctgs[0].orient, "-");
  assert.deepEqual(ctgs[0].hits, rows[2].hits);
  assert.deepEqual(model(assembly, [rows[1]]).map((c) => c.startBp), [20_100]);
  assert.deepEqual(rows, original);
  const local = buildDualTrackModel({ primaryCtgs: rows, preserveInputOrder: true });
  assert.deepEqual(local.primary.ctgs.map((c) => c.startBp), [0, 50, 40_050]);
});

test("manual, ordinary, fragmented, invalid or unsupported rows keep packed order, including old offsets", () => {
  for (const patch of [{ placementMode: "manual" }, { sourceFragment: { groupKey: "split" } },
    { anchorStart: null }, { anchorStart: -20 }, { anchorStart: 0 }, { anchorStart: 100_001 },
    { assignedChrName: "B" }, { placementMode: "auto" }, { hits: [] }, { orient: "+" },
    { anchorStart: 301 }]) {
    const rows = example();
    Object.assign(rows[2], patch);
    assert.deepEqual(model(stateFor(rows).assembly).map((c) => c.startBp), [0, 50, 40_050]);
  }
  const rows = example();
  const phasedChrTracks = [{ items: [{ assemblyCtgId: 2 }] }];
  assert.deepEqual(model(stateFor(rows, false, { phasedChrTracks }).assembly).map((c) => c.startBp), [0, 50, 40_050]);
  rows[0].placementMode = "manual";
  assert.deepEqual(model(stateFor(rows).assembly, rows.slice(1)).map((c) => c.startBp), [0, 40_000]);
  for (const offset of [{ offsetBp: -30_000 }, { offsetPx: 80 }]) {
    const trackDragOffsets = [{ trackRole: "primary", assemblyCtgId: 3, ...offset }];
    const old = example();
    old[2].placementMode = "auto";
    const xs = (items) => bars(render(stateFor(items, false, { trackDragOffsets })), 3)[0].x;
    assert.equal(xs(example()), xs(old));
  }
});

for (const support of [false, true]) {
  test(`Main ${support ? "support" : "primary"} SVG keeps widths and separates colliding anchors on one row`, () => {
    const state = stateFor(example(), support);
    const html = render(state);
    const [small, next, late] = [1, 2, 3].map((id) => bars(html, id)[0]);
    assert.ok(late.x < small.x && small.x < next.x);
    assert.equal(late.y, next.y);
    assert.equal(small.y, next.y);
    assertGaps([late, small, next], 20);
    assert.equal(small.width, 3);
    assert.equal(next.getAttribute("data-track-reference-anchor-bp"), "20101");
    const points = html.match(/<polygon [^>]*data-band-contig-id="2"[^>]*points="([^"]+)"/)[1];
    const [a, b, c, d] = points.split(" ").map((pt) => Number(pt.split(",")[0]));
    // The contig end of the band follows the shifted bar; Ref stays put.
    assert.ok(Math.abs(Math.max(a, d) - next.x) < 0.02);
    assert.ok(Math.abs(a - d) > 20);
    assert.ok(Math.abs(Math.max(b, c) - next.x - next.width) < 0.02);
    const targets = collectContigDragTargets({}, late);
    assert.equal(targets[0].referenceAnchorBp, 101);
    const payload = buildSourceFragmentDragPayload(targets, [0], 1000, Math.round);
    const saved = normalizeTrackDragOffsets(JSON.parse(JSON.stringify(setTrackDragGroupOffsets([], payload))));
    assert.equal(saved[0].referenceAnchorBp, 101);
    const moved = render(stateFor(example(), support, { trackDragOffsets: saved }));
    const width = Number(html.match(/data-track-inner-width="([^"]+)"/)[1]);
    const span = Number(html.match(/data-track-domain-span-bp="([^"]+)"/)[1]);
    assert.ok(Math.abs(bars(moved, 3)[0].x - late.x - width / span * 1000) < 0.02);
    assert.equal(bars(moved, 2)[0].x, next.x);
    assert.deepEqual(rebaseTrackDragOffsetsForStableCtgPositions({ trackRole: saved[0].trackRole,
      previousCtgs: example(), nextCtgs: example().slice(1), trackDragOffsets: saved }), saved);
  });

  test(`Main ${support ? "support" : "primary"} returns to a free anchor after a dense group`, () => {
    const rows = example();
    const free = { ...rows[0], assemblyCtgId: 4, name: "free", anchorStart: 98_001, totalLength: 900 };
    const at = (items) => bars(render(stateFor(items, support)), 4)[0].x;
    assert.equal(at([...rows, free]), at([rows[2], free]));
  });

  test(`Main ${support ? "support" : "primary"} dragging a spaced card starts at its visible position`, () => {
    const html = render(stateFor(example(), support));
    const before = bars(html, 2)[0];
    const targets = collectContigDragTargets({}, before);
    const payload = buildSourceFragmentDragPayload(targets, [0], 1000, Math.round);
    const saved = setTrackDragGroupOffsets([], payload);
    const moved = render(stateFor(example(), support, { trackDragOffsets: saved }));
    const pxPerBp = Number(html.match(/data-track-inner-width="([^"]+)"/)[1]) / 100_000;
    assert.ok(Math.abs(bars(moved, 2)[0].x - before.x - pxPerBp * 1000) < 0.03);
    assert.equal(bars(moved, 2)[0].getAttribute("data-track-reference-anchor-bp"), "20101");
    assert.ok(payload.offsetBp > 1000);
    assert.equal(payload.autoShiftBp, undefined);
  });

  test(`Main ${support ? "support" : "primary"} scales spacing in full range without another lane`, () => {
    const rows = example();
    rows[1].totalLength = 90_000;
    const state = stateFor(rows, support);
    state.assembly.trackView.fullRange = true;
    const html = render(state);
    const width = Number(html.match(/data-track-inner-width="([^"]+)"/)[1]);
    const items = [3, 1, 2].map((id) => bars(html, id)[0]);
    assert.equal(new Set(items.map((b) => b.y)).size, 1);
    assert.ok(width < 1200 && width > 0);
    assertGaps(items, 20 * width / 1200);
    assert.ok(items[2].x + items[2].width <= 1201);
  });
}

test("reference-based drag does not switch bases after removing the extra instance", () => {
  const rows = example();
  const trackDragOffsets = [{ trackRole: "primary", assemblyCtgId: 2, offsetBp: 1200, referenceAnchorBp: 20_101 }];
  const before = bars(render(stateFor(rows, false, { trackDragOffsets })), 2)[0];
  const after = bars(render(stateFor(rows.slice(0, 2), false, { trackDragOffsets })), 2)[0];
  assert.equal(after.x, before.x);
  assert.equal(after.getAttribute("data-track-reference-anchor-bp"), "20101");
});

test("mirror creation and rendering share support geometry and isolate dataset-scoped offsets", async () => {
  const rows = example();
  let mirror;
  const controller = createMainTrackStateController({
    buildDualTrackModel, getDatasetNameById: () => "One",
    runMainViewLayoutAction: (_host, _store, { args }) => { mirror = args.mirrorEntry; },
  });
  await controller.toggleSupportTrackCtgMirror(null, { getState: () => stateFor(rows, true) },
    { datasetId: 11, assemblyCtgId: 2, shouldMirror: true });
  assert.equal(mirror.laneIndex, 0);
  assert.equal(mirror.startBp, 20_100);
  assert.equal(mirror.referenceAnchorBp, 20_101);
  const html = render(stateFor(rows, true, { supportMirroredCtgs: [mirror],
    trackDragOffsets: [{ trackRole: "support", datasetId: 22, assemblyCtgId: 2, offsetBp: 100 }] }));
  const [support, copy] = bars(html, 2);
  assert.equal(support.x, copy.x);
  assert.equal(copy.getAttribute("data-track-reference-anchor-bp"), "20101");
});

test("saved reference mirrors ignore obsolete overlap lanes when the source dataset is inactive", () => {
  const mirrors = example().map((ctg, i) => ({ ...ctg, chrName: "A", datasetId: 33,
    startBp: ctg.anchorStart - 1, endBp: ctg.anchorStart + ctg.totalLength - 2,
    lengthBp: ctg.totalLength, referenceAnchorBp: ctg.anchorStart, laneIndex: i,
  }));
  const html = render(stateFor([], false, { supportMirroredCtgs: mirrors }));
  const cards = [3, 1, 2].map((id) => bars(html, id)[0]);
  assert.equal(new Set(cards.map((item) => item.y)).size, 1);
  assertGaps(cards, 20);
});
