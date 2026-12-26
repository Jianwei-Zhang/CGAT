import test from "node:test";
import assert from "node:assert/strict";

import {
  FINAL_PATH_REFERENCE_DENSE_THRESHOLD,
  buildFinalPathReferenceBands,
  buildFinalPathReferenceLocatorTupleKey,
  buildFinalPathReferenceQueryPlan,
  buildFinalPathReferenceRenderShapes,
  clipIntervalByQueryWindow,
  intersectPieceWithReferenceMembers,
  normalizeFinalPathReferenceMembers,
  projectPieceToSegmentLocal,
  resolveFinalPathReferenceEligibility,
  resolveStandaloneFinalPathReferenceHits,
  validateFinalPathReferenceResponse,
} from "../final-path-reference.js";

test("resolveFinalPathReferenceEligibility enforces exact chr match, real chrLength, explicit false, and single-path gating", () => {
  const base = {
    referenceGenomeId: 3,
    selectedChrName: "Chr01",
    chromosomes: [{ chrName: "Chr01", chrLength: 90000, referenceChrId: 4 }],
    trackView: {},
  };
  const ok = resolveFinalPathReferenceEligibility(base);
  assert.equal(ok.available, true);
  assert.equal(ok.enabled, true);
  assert.equal(ok.chrLength, 90000);
  assert.equal(ok.parentChrName, "Chr01");
  assert.equal(ok.targetChrName, "Chr01");

  // Legacy showReference=false in persisted trackView is ignored; Ref stays always enabled when available.
  const legacyOff = resolveFinalPathReferenceEligibility({ ...base, trackView: { showReference: false } });
  assert.equal(legacyOff.available, true);
  assert.equal(legacyOff.enabled, true);
  assert.equal(legacyOff.showReference, true);

  // Missing reference genome ID, zero/missing chrLength, explicit hasReference=false, or non-exact chrName -> unavailable.
  assert.equal(resolveFinalPathReferenceEligibility({ ...base, referenceGenomeId: 0 }).available, false);
  assert.equal(resolveFinalPathReferenceEligibility({ ...base, chromosomes: [{ chrName: "Chr01", chrLength: 0 }] }).available, false);
  assert.equal(resolveFinalPathReferenceEligibility({ ...base, chromosomes: [{ chrName: "Chr01" }] }).available, false);
  assert.equal(resolveFinalPathReferenceEligibility({ ...base, chromosomes: [{ chrName: "chr01", chrLength: 90000 }] }).available, false);
  assert.equal(resolveFinalPathReferenceEligibility({ ...base, chromosomes: [{ chrName: "Chr01", chrLength: 90000, hasReference: false }] }).available, false);
  assert.equal(resolveFinalPathReferenceEligibility({ ...base, hasReference: false }).available, false);

  // Phased All stays unavailable even with a single haplotype.
  const phasedAllOne = resolveFinalPathReferenceEligibility({
    ...base,
    isChrPhased: true,
    phasedChrTracks: [{ haplotypeKey: "A", label: "Chr01A" }],
    activeFinalPathKey: "__all__",
  });
  assert.equal(phasedAllOne.available, false);
  assert.equal(phasedAllOne.enabled, false);

  // Phased single haplotype queries parent Chr01 and targets Chr01A.
  const phasedSingle = resolveFinalPathReferenceEligibility({
    ...base,
    isChrPhased: true,
    phasedChrTracks: [{ haplotypeKey: "A", label: "Chr01A" }, { haplotypeKey: "B", label: "Chr01B" }],
    activeFinalPathKeyByChr: { Chr01: "A" },
  });
  assert.equal(phasedSingle.available, true);
  assert.equal(phasedSingle.enabled, true);
  assert.equal(phasedSingle.parentChrName, "Chr01");
  assert.equal(phasedSingle.targetChrName, "Chr01A");
});

test("buildFinalPathReferenceQueryPlan respects locator precedence, current segment bounds, deduplication, and skips special rows", () => {
  const plan = buildFinalPathReferenceQueryPlan([
    // Explicit source wins over assemblyCtgId/splitFragmentCtgId and ignores stale source.start/end.
    {
      segmentId: "seg-1",
      type: "ctg",
      assemblyCtgId: 42,
      splitFragmentCtgId: 99,
      datasetName: "DS1",
      ctgName: "ctg1",
      overallLen: 500,
      start: 200,
      end: 101,
      source: { dataset: "DS3", contig: "ctg7", start: 1, end: 500 },
    },
    // Repeated adoption of same unordered bounds deduplicates into one source tuple.
    {
      segmentId: "seg-2",
      type: "ctg",
      overallLen: 500,
      start: 101,
      end: 200,
      source: { dataset: "DS3", contig: "ctg7" },
    },
    // Split fragment ID wins over assemblyCtgId when no explicit source.
    {
      segmentId: "seg-3",
      type: "ctg",
      assemblyCtgId: 10,
      splitFragmentCtgId: 77,
      ctgName: "frag77",
      overallLen: 200,
      start: 1,
      end: 80,
    },
    // ID-less legacy row uses exact datasetName + originId verbatim.
    {
      segmentId: "seg-4",
      type: "ctg",
      datasetName: "DS2",
      ctgName: "ctg_alias@Chr01",
      originId: "orig_ctg_9",
      overallLen: 300,
      start: 10,
      end: 90,
    },
    // Contig name alone without datasetName is unlocatable (never guessed).
    {
      segmentId: "seg-5",
      type: "ctg",
      datasetName: "",
      ctgName: "orphan_ctg",
      overallLen: 300,
      start: 1,
      end: 100,
    },
    // Special rows skipped from backend query.
    { segmentId: "seg-gap", type: "gap", gapSizeBp: 100 },
    {
      segmentId: "seg-ref",
      type: "ctg",
      sourceKind: "ref_segment",
      referenceChrName: "Chr01",
      memberStartBp: 1001,
      memberEndBp: 2000,
      overallLen: 1000,
      start: 1,
      end: 500,
    },
    {
      segmentId: "seg-patch",
      type: "ctg",
      sourceKind: "refinement_patch",
      ctgName: "patch1",
      overallLen: 400,
      start: 1,
      end: 400,
    },
    {
      segmentId: "seg-draft",
      type: "ctg",
      overallLen: null,
      start: null,
      end: null,
    },
  ]);

  assert.equal(plan.sources.length, 3);
  assert.deepEqual(plan.sources, [
    { assemblyCtgId: 77, low: 1, high: 80 },
    { datasetName: "DS2", contigName: "orig_ctg_9", low: 10, high: 90 },
    { datasetName: "DS3", contigName: "ctg7", low: 101, high: 200 },
  ]);
  const byId = new Map(plan.segmentBindings.map((b) => [b.segmentId, b]));
  assert.equal(byId.get("seg-1").rev, true);
  assert.equal(byId.get("seg-2").rev, false);
  assert.equal(byId.get("seg-1").tupleKey, byId.get("seg-2").tupleKey);
  assert.equal(byId.get("seg-5").kind, "unlocatable");
  assert.equal(byId.get("seg-gap").kind, "gap");
  assert.equal(byId.get("seg-ref").kind, "ref_segment");
  assert.equal(byId.get("seg-patch").kind, "patch");
  assert.equal(byId.get("seg-draft").kind, "invalid");
});

test("projectPieceToSegmentLocal computes exact coordinates for all four strand pairs and 1-bp intervals", () => {
  // Design §5 worked example: request 101..200, piece 121..150, strand="-"
  const revAdoptionMinus = projectPieceToSegmentLocal({
    queryStart: 121,
    queryEnd: 150,
    queryOffset: 0,
    refStart: 501,
    refEnd: 530,
    strand: "-",
    low: 101,
    high: 200,
    rev: true,
  });
  assert.deepEqual(
    { low: revAdoptionMinus.segLocalLow, high: revAdoptionMinus.segLocalHigh, rev: revAdoptionMinus.effectiveReverse },
    { low: 50, high: 80, rev: false },
  );

  const fwdAdoptionMinus = projectPieceToSegmentLocal({
    queryStart: 121,
    queryEnd: 150,
    queryOffset: 0,
    refStart: 501,
    refEnd: 530,
    strand: "-",
    low: 101,
    high: 200,
    rev: false,
  });
  assert.deepEqual(
    { low: fwdAdoptionMinus.segLocalLow, high: fwdAdoptionMinus.segLocalHigh, rev: fwdAdoptionMinus.effectiveReverse },
    { low: 20, high: 50, rev: true },
  );

  const fwdAdoptionPlus = projectPieceToSegmentLocal({
    queryStart: 121,
    queryEnd: 150,
    queryOffset: 0,
    refStart: 501,
    refEnd: 530,
    strand: "+",
    low: 101,
    high: 200,
    rev: false,
  });
  assert.deepEqual(
    { low: fwdAdoptionPlus.segLocalLow, high: fwdAdoptionPlus.segLocalHigh, rev: fwdAdoptionPlus.effectiveReverse },
    { low: 20, high: 50, rev: false },
  );

  const revAdoptionPlus = projectPieceToSegmentLocal({
    queryStart: 121,
    queryEnd: 150,
    queryOffset: 0,
    refStart: 501,
    refEnd: 530,
    strand: "+",
    low: 101,
    high: 200,
    rev: true,
  });
  assert.deepEqual(
    { low: revAdoptionPlus.segLocalLow, high: revAdoptionPlus.segLocalHigh, rev: revAdoptionPlus.effectiveReverse },
    { low: 50, high: 80, rev: true },
  );

  // One-base interval with non-zero queryOffset.
  const oneBp = projectPieceToSegmentLocal({
    queryStart: 501,
    queryEnd: 501,
    queryOffset: 400,
    refStart: 999,
    refEnd: 999,
    strand: "+",
    low: 101,
    high: 101,
    rev: true,
  });
  assert.deepEqual(
    { low: oneBp.segLocalLow, high: oneBp.segLocalHigh, len: oneBp.segmentLength, rev: oneBp.effectiveReverse },
    { low: 0, high: 1, len: 1, rev: true },
  );
});

test("clipIntervalByQueryWindow and intersectPieceWithReferenceMembers handle unequal spans, minus strand, and Ref gaps", () => {
  // Exact full hit does not flag approximate.
  const full = clipIntervalByQueryWindow({
    queryStart: 101,
    queryEnd: 200,
    refStart: 1001,
    refEnd: 1200,
    strand: "+",
    windowLow: 1,
    windowHigh: 500,
    approximate: false,
  });
  assert.deepEqual(full, {
    queryStart: 101,
    queryEnd: 200,
    refStart: 1001,
    refEnd: 1200,
    strand: "+",
    approximate: false,
  });

  // Partial clip on unequal spans (Q=100, R=200), + strand, [121,150]: u=20, v=50 -> floor(40)=40, ceil(100)-1=99 -> [1041, 1100].
  const partialPlus = clipIntervalByQueryWindow({
    queryStart: 101,
    queryEnd: 200,
    refStart: 1001,
    refEnd: 1200,
    strand: "+",
    windowLow: 121,
    windowHigh: 150,
  });
  assert.deepEqual(partialPlus, {
    queryStart: 121,
    queryEnd: 150,
    refStart: 1041,
    refEnd: 1100,
    strand: "+",
    approximate: true,
  });

  // Partial clip on equal spans STILL flags approximate (no CIGAR).
  const partialEqual = clipIntervalByQueryWindow({
    queryStart: 1,
    queryEnd: 100,
    refStart: 1,
    refEnd: 100,
    strand: "-",
    windowLow: 21,
    windowHigh: 50,
  });
  // u = 100 - 50 = 50, v = 100 - 21 + 1 = 80 -> ref [51, 80]
  assert.deepEqual(partialEqual, {
    queryStart: 21,
    queryEnd: 50,
    refStart: 51,
    refEnd: 80,
    strand: "-",
    approximate: true,
  });

  // Intersect a piece crossing a Ref gap between members [1, 100] and [201, 300].
  const splitPieces = intersectPieceWithReferenceMembers(
    { queryStart: 1, queryEnd: 300, refStart: 51, refEnd: 250, strand: "+", approximate: false },
    [{ segmentStartBp: 1, segmentEndBp: 100 }, { segmentStartBp: 201, segmentEndBp: 300 }],
  );
  assert.equal(splitPieces.length, 2);
  assert.deepEqual(
    splitPieces.map((p) => [p.refStart, p.refEnd, p.approximate]),
    [[51, 100, true], [201, 250, true]],
  );
  // Inverse-mapped query coordinates stay within [1, 300] and never bridge the gap.
  assert.ok(splitPieces[0].queryEnd < splitPieces[1].queryStart);

  // Piece completely inside one member is returned verbatim (no re-interpolation or approximate flag).
  const intact = intersectPieceWithReferenceMembers(
    { queryStart: 10, queryEnd: 40, refStart: 20, refEnd: 50, strand: "+", approximate: false },
    [{ segmentStartBp: 1, segmentEndBp: 100 }],
  );
  assert.equal(intact.length, 1);
  assert.equal(intact[0].approximate, false);
});

test("validateFinalPathReferenceResponse validates wire contract and rejects out-of-bounds or mismatched replies", () => {
  const sources = [{ datasetName: "DS3", contigName: "ctg7", low: 101, high: 200 }];
  const valid = validateFinalPathReferenceResponse(
    {
      projectId: 7,
      chrName: "Chr01",
      referenceChrId: 4,
      chrLength: 90000,
      items: [{
        sourceIndex: 0,
        status: "resolved",
        hits: [{
          hitId: 53,
          sourceSeqId: 88,
          queryStart: 121,
          queryEnd: 150,
          queryOffset: 0,
          refStart: 501,
          refEnd: 530,
          strand: "-",
          identityPct: 97.5,
          alignLength: 12000,
          approximate: false,
        }],
      }],
    },
    { projectId: 7, chrName: "Chr01", sources },
  );
  assert.equal(valid.referenceChrId, 4);
  assert.equal(valid.itemsByTupleKey.size, 1);

  assert.throws(() => validateFinalPathReferenceResponse(
    { projectId: 8, chrName: "Chr01", referenceChrId: 4, chrLength: 90000, items: [{ sourceIndex: 0, status: "resolved", hits: [] }] },
    { projectId: 7, chrName: "Chr01", sources },
  ), /projectId/);

  assert.throws(() => validateFinalPathReferenceResponse(
    {
      projectId: 7,
      chrName: "Chr01",
      referenceChrId: 4,
      chrLength: 90000,
      items: [{
        sourceIndex: 0,
        status: "resolved",
        hits: [{
          hitId: 53,
          sourceSeqId: 88,
          queryStart: 50, // < low=101
          queryEnd: 150,
          queryOffset: 0,
          refStart: 501,
          refEnd: 530,
          strand: "+",
          identityPct: 97.5,
          alignLength: 12000,
          approximate: false,
        }],
      }],
    },
    { projectId: 7, chrName: "Chr01", sources },
  ), /out of requested bounds/);

  assert.throws(() => validateFinalPathReferenceResponse(
    {
      projectId: 7,
      chrName: "Chr01",
      referenceChrId: 4,
      chrLength: 90000,
      items: [{
        sourceIndex: 0,
        status: "unresolved",
        hits: [{
          hitId: 1, sourceSeqId: 2, queryStart: 120, queryEnd: 130, queryOffset: 0,
          refStart: 10, refEnd: 20, strand: "+", identityPct: 99, alignLength: 10000, approximate: false,
        }],
      }],
    },
    { projectId: 7, chrName: "Chr01", sources },
  ), /unresolved item has hits/);
});

test("resolveStandaloneFinalPathReferenceHits uses original queryStart/End (never display ctgStart/End), handles fragment offsets, and deduplicates mirrors", () => {
  const hit = {
    hitId: 11,
    sourceSeqId: 50,
    // Display-oriented ctgStart/ctgEnd are deliberately reversed/different from original queryStart/queryEnd!
    ctgStart: 800,
    ctgEnd: 900,
    queryStart: 1001,
    queryEnd: 1200,
    refStart: 5001,
    refEnd: 5200,
    strand: "-",
    blockLength: 15000,
    identityPct: 96.4,
  };
  const assembly = {
    chrCtgs: [
      {
        assemblyCtgId: 77,
        datasetName: "DS1",
        name: "ctg_frag",
        sourceFragment: { sourceStart: 1001, sourceSeqId: 50, contigName: "ctg_orig" },
        hits: [hit],
      },
      // Ambiguous split fragment missing sourceStart must be ignored.
      {
        assemblyCtgId: 78,
        datasetName: "DS1",
        name: "ctg_bad_frag",
        isSplitFragment: true,
        hits: [hit],
      },
    ],
    supportChrCtgs: [
      {
        assemblyCtgId: 88,
        datasetName: "DS2",
        originId: "sup_ctg",
        hits: [{ ...hit, hitId: 22, queryStart: 101, queryEnd: 200, ctgStart: 900, ctgEnd: 999 }],
      },
    ],
    supportMirroredCtgs: [
      // Duplicate mirror of DS2:sup_ctg
      {
        assemblyCtgId: 88,
        datasetName: "DS2",
        originId: "sup_ctg",
        hits: [{ ...hit, hitId: 22, queryStart: 101, queryEnd: 200, ctgStart: 900, ctgEnd: 999 }],
      },
    ],
  };

  const sources = [
    { assemblyCtgId: 77, low: 1, high: 200 },
    { assemblyCtgId: 78, low: 1, high: 200 },
    { datasetName: "DS2", contigName: "sup_ctg", low: 101, high: 200 },
  ];
  const result = resolveStandaloneFinalPathReferenceHits({
    sources,
    assembly,
    parentChrName: "Chr01",
    chrLength: 90000,
  });

  assert.equal(result.sourceMode, "fallback");
  assert.equal(result.partialCoverage, true);
  assert.equal(result.resolvedCount, 2);
  assert.equal(result.unresolvedCount, 1);

  const fragItem = result.itemsByTupleKey.get(buildFinalPathReferenceLocatorTupleKey(sources[0]));
  assert.equal(fragItem.status, "resolved");
  assert.equal(fragItem.hits.length, 1);
  assert.equal(fragItem.hits[0].queryStart, 1001);
  assert.equal(fragItem.hits[0].queryEnd, 1200);
  assert.equal(fragItem.hits[0].queryOffset, 1000);

  const badFragItem = result.itemsByTupleKey.get(buildFinalPathReferenceLocatorTupleKey(sources[1]));
  assert.equal(badFragItem.status, "unresolved");

  const supItem = result.itemsByTupleKey.get(buildFinalPathReferenceLocatorTupleKey(sources[2]));
  assert.equal(supItem.status, "resolved");
  assert.equal(supItem.hits.length, 1, "mirrored hit should be deduplicated");
});

test("buildFinalPathReferenceBands applies inclusive Main filters, handles ref_segment 1:1, and leaves patches/gaps unbanded", () => {
  const segments = [
    {
      segmentId: "seg-ctg",
      type: "ctg",
      datasetName: "DS1",
      ctgName: "ctg1",
      overallLen: 500,
      start: 1,
      end: 500,
      source: { dataset: "DS1", contig: "ctg1" },
    },
    { segmentId: "seg-gap", type: "gap", gapSizeBp: 100 },
    {
      segmentId: "seg-patch",
      type: "ctg",
      sourceKind: "refinement_patch",
      ctgName: "patch1",
      overallLen: 300,
      start: 1,
      end: 300,
    },
    {
      segmentId: "seg-ref",
      type: "ctg",
      sourceKind: "ref_segment",
      referenceChrName: "Chr01",
      referenceChrId: 4,
      memberStartBp: 5001,
      memberEndBp: 6000,
      overallLen: 1000,
      start: 200,
      end: 101,
    },
  ];
  const tupleKey = buildFinalPathReferenceLocatorTupleKey({
    datasetName: "DS1",
    contigName: "ctg1",
    low: 1,
    high: 500,
  });
  const itemsByTupleKey = new Map([
    [tupleKey, {
      status: "resolved",
      hits: [
        // Passes default alignmentLength=10000, minIdentityPct=90 inclusively
        {
          hitId: 1, sourceSeqId: 10, queryStart: 1, queryEnd: 200, queryOffset: 0,
          refStart: 1001, refEnd: 1200, strand: "+", identityPct: 90, alignLength: 10000, approximate: false,
        },
        // Fails alignLength < 10000
        {
          hitId: 2, sourceSeqId: 10, queryStart: 201, queryEnd: 300, queryOffset: 0,
          refStart: 1201, refEnd: 1300, strand: "-", identityPct: 99, alignLength: 9999, approximate: false,
        },
        // Fails identityPct < 90
        {
          hitId: 3, sourceSeqId: 10, queryStart: 301, queryEnd: 400, queryOffset: 0,
          refStart: 1301, refEnd: 1400, strand: "-", identityPct: 89.9, alignLength: 20000, approximate: false,
        },
      ],
    }],
  ]);

  const result = buildFinalPathReferenceBands({
    segments,
    itemsByTupleKey,
    parentChrName: "Chr01",
    chrLength: 10000,
    referenceChrId: 4,
    trackView: { alignmentLength: 10000, minIdentityPct: 90 },
  });

  assert.equal(result.totalAlignmentBands, 3);
  assert.equal(result.visibleAlignmentBands, 1);
  assert.equal(result.directRefBands, 1);
  assert.equal(result.bands.length, 2);

  const direct = result.bands.find((b) => b.kind === "direct_ref");
  assert.ok(direct);
  assert.equal(direct.refStart, 5101);
  assert.equal(direct.refEnd, 5200);
  assert.equal(direct.effectiveReverse, true);
  assert.equal(direct.identityPct, null);
  assert.equal(direct.alignLength, null);
});

test("buildFinalPathReferenceRenderShapes computes exact hand-verified polygon endpoints and switches to bounded dense path batches at >= 1000", () => {
  const segmentVisualById = new Map([
    ["seg-1", { visualStartX: 100, barWidth: 200 }],
  ]);
  const sparse = buildFinalPathReferenceRenderShapes({
    bands: [
      {
        kind: "alignment",
        segmentId: "seg-1",
        sourceLabel: "DS1:ctg1",
        tone: "primary",
        segLocalLow: 20,
        segLocalHigh: 50,
        segmentLength: 100,
        refStart: 101,
        refEnd: 200,
        effectiveReverse: false,
        identityPct: 95,
        alignLength: 12000,
        approximate: false,
      },
      {
        kind: "alignment",
        segmentId: "seg-1",
        sourceLabel: "DS1:ctg1",
        tone: "primary",
        segLocalLow: 50,
        segLocalHigh: 80,
        segmentLength: 100,
        refStart: 201,
        refEnd: 300,
        effectiveReverse: true,
        identityPct: 98,
        alignLength: 15000,
        approximate: true,
      },
    ],
    segmentVisualById,
    innerWidth: 1000,
    domainSpanBp: 1000,
    topY: 60,
    bottomY: 132,
    parentChrName: "Chr01",
  });

  assert.equal(sparse.mode, "sparse");
  assert.equal(sparse.shapes.length, 2);
  // Forward: T0=100, T1=200, B0=100+200*0.2=140, B1=100+200*0.5=200 -> "100.00,60.00 200.00,60.00 200.00,132.00 140.00,132.00"
  assert.equal(sparse.shapes[0].points, "100.00,60.00 200.00,60.00 200.00,132.00 140.00,132.00");
  // Reverse (crossed): T0=200, T1=300, B0=200, B1=260 -> "200.00,60.00 300.00,60.00 200.00,132.00 260.00,132.00"
  assert.equal(sparse.shapes[1].points, "200.00,60.00 300.00,60.00 200.00,132.00 260.00,132.00");
  assert.match(sparse.shapes[1].tooltipText, /Approximate projection/);

  // Dense mode at >= 1,000 ribbons retains 100% of evidence in bounded batches.
  const denseBands = Array.from({ length: FINAL_PATH_REFERENCE_DENSE_THRESHOLD + 50 }, (_, index) => ({
    kind: "alignment",
    segmentId: "seg-1",
    sourceLabel: "DS1:ctg1",
    tone: "primary",
    segLocalLow: (index % 50) * 2,
    segLocalHigh: (index % 50) * 2 + 1,
    segmentLength: 100,
    refStart: index + 1,
    refEnd: index + 1,
    effectiveReverse: false,
    identityPct: 95,
    alignLength: 12000,
    approximate: false,
  }));
  const dense = buildFinalPathReferenceRenderShapes({
    bands: denseBands,
    segmentVisualById,
    innerWidth: 1000,
    domainSpanBp: 2000,
    topY: 60,
    bottomY: 132,
    parentChrName: "Chr01",
  });
  assert.equal(dense.mode, "dense");
  assert.equal(dense.shapes.length, FINAL_PATH_REFERENCE_DENSE_THRESHOLD + 50);
  assert.ok(dense.batches.length >= 1 && dense.batches.length <= 201);
  const totalInBatches = dense.batches.reduce((sum, batch) => sum + batch.count, 0);
  assert.equal(totalInBatches, FINAL_PATH_REFERENCE_DENSE_THRESHOLD + 50, "dense batches must retain all evidence with no top-N cutoff");
});

test("normalizeFinalPathReferenceMembers filters by parent chromosome and produces full fallback when empty", () => {
  const full = normalizeFinalPathReferenceMembers([], { parentChrName: "Chr01", chrLength: 50000 });
  assert.equal(full.hasExplicitMembers, false);
  assert.deepEqual(full.members.map((m) => [m.segmentStartBp, m.segmentEndBp]), [[1, 50000]]);

  const explicit = normalizeFinalPathReferenceMembers(
    [
      { referenceChrName: "Chr02", segmentStartBp: 1, segmentEndBp: 1000 },
      { referenceChrName: "Chr01", segmentStartBp: 20001, segmentEndBp: 40000 },
      { referenceChrName: "Chr01", segmentStartBp: 1, segmentEndBp: 15000 },
    ],
    { parentChrName: "Chr01", chrLength: 50000 },
  );
  assert.equal(explicit.hasExplicitMembers, true);
  assert.deepEqual(explicit.members.map((m) => [m.segmentStartBp, m.segmentEndBp]), [[1, 15000], [20001, 40000]]);
});

test("normalizeFinalPathReferenceMembers preserves telomereMarks and centromereMarks when present", () => {
  const telomereMarks = [{ ruleId: "r1", motif: "TTTAGGG", repeatCount: 20, startBp: 1, endBp: 140, ctgStart: 1, ctgEnd: 140, strand: "+" }];
  const centromereMarks = [{ cenId: "c1", queryName: "Chr01_cen", startBp: 24000, endBp: 26000, ctgStart: 24000, ctgEnd: 26000, strand: "+" }];
  const normalized = normalizeFinalPathReferenceMembers(
    [
      { referenceChrName: "Chr01", segmentStartBp: 1, segmentEndBp: 50000, telomereMarks, centromereMarks },
      { referenceChrName: "Chr01", segmentStartBp: 50001, segmentEndBp: 100000 },
    ],
    { parentChrName: "Chr01", chrLength: 100000 },
  );
  assert.deepEqual(normalized.members[0].telomereMarks, telomereMarks);
  assert.deepEqual(normalized.members[0].centromereMarks, centromereMarks);
  assert.equal(normalized.members[1].telomereMarks, undefined);
  assert.equal(normalized.members[1].centromereMarks, undefined);
});
