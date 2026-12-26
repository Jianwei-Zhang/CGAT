import {
  alignmentBandSvgAttrs,
  alignmentBandTooltipMetrics,
  readHitIdentityPct,
  resolveAlignmentBandStyle,
  resolveDarkAlignmentBandStyle,
  sortAlignmentBands,
} from "./alignment-band-style.js";
import { formatIntegerEnUs } from "./number-format.js";
import { resolveTrackPrefs } from "./track-prefs.js";
import {
  isFinalPathCtgSegment,
  isFinalPathGapSegment,
  isFinalPathRefSegment,
  isFinalPathRefinementPatchSegment,
  isFinalPathAllSelection,
  resolveCurrentFinalPathChrName,
  resolveFinalPathRefSegmentAbsoluteRange,
  resolveFinalPathSegmentDisplayName,
} from "./final-path-state.js";

export const FINAL_PATH_REFERENCE_DENSE_THRESHOLD = 1000;
export const FINAL_PATH_REFERENCE_MAX_DENSE_BATCHES = 200;

function positiveSafeInt(value) {
  const numeric = Number(value);
  return Number.isSafeInteger(numeric) && numeric > 0 ? numeric : null;
}

function safeInt(value) {
  const numeric = Number(value);
  return Number.isSafeInteger(numeric) ? numeric : null;
}

function nonemptyExactString(value) {
  if (typeof value !== "string") {
    return "";
  }
  return value.trim().length > 0 ? value : "";
}

function normalizeStrand(value) {
  if (value === "+" || value === "-") {
    return value;
  }
  return "";
}

function normalizeFinitePositive(value) {
  if (value === null || value === undefined || String(value).trim() === "") {
    return null;
  }
  const numeric = Number(value);
  return Number.isFinite(numeric) && numeric > 0 ? numeric : null;
}

function isPatchOnlySegment(segment) {
  return (
    isFinalPathRefinementPatchSegment(segment)
    || String(segment?.grtKind || "").trim().toLowerCase() === "patch"
  );
}

export function resolveFinalPathReferenceEligibility(assembly) {
  const parentChrName = nonemptyExactString(assembly?.selectedChrName);
  const referenceGenomeId = positiveSafeInt(assembly?.referenceGenomeId) || 0;
  const chromosomes = Array.isArray(assembly?.chromosomes) ? assembly.chromosomes : [];
  const selectedChromosome = parentChrName
    ? chromosomes.find((item) => typeof item?.chrName === "string" && item.chrName === parentChrName) || null
    : null;
  const chrLength = positiveSafeInt(selectedChromosome?.chrLength) || 0;
  const explicitFalse = assembly?.hasReference === false || selectedChromosome?.hasReference === false;
  const hasReference = !explicitFalse && referenceGenomeId > 0 && Boolean(selectedChromosome) && chrLength > 0;
  const isAllPhased = isFinalPathAllSelection(assembly);
  const available = hasReference && !isAllPhased;
  // Final Path keeps Reference [R] always visible whenever reference evidence is available.
  const showReference = true;
  const enabled = available;
  const targetChrName = resolveCurrentFinalPathChrName(assembly) || parentChrName;
  const referenceChrId = positiveSafeInt(
    selectedChromosome?.referenceChrId ?? selectedChromosome?.chrId,
  );
  return {
    available,
    enabled,
    hasReference,
    showReference,
    isAllPhased,
    parentChrName,
    targetChrName,
    chrLength: hasReference ? chrLength : 0,
    referenceGenomeId: hasReference ? referenceGenomeId : 0,
    referenceChrId,
  };
}

export function normalizeFinalPathReferenceMembers(
  refTrackMembers,
  { parentChrName = "", chrLength = 0 } = {},
) {
  const resolvedChrLength = positiveSafeInt(chrLength) || 0;
  const rawList = Array.isArray(refTrackMembers) ? refTrackMembers : [];
  const parsed = [];
  for (const member of rawList) {
    if (!member || typeof member !== "object") continue;
    const memberChrName = nonemptyExactString(member.referenceChrName);
    if (parentChrName && memberChrName && memberChrName !== parentChrName) {
      continue;
    }
    const startBp = positiveSafeInt(member.segmentStartBp ?? member.startBp ?? member.anchorStart);
    const derivedEndBp = positiveSafeInt(member.segmentEndBp ?? member.endBp)
      ?? (startBp && positiveSafeInt(member.totalLength)
        ? startBp + positiveSafeInt(member.totalLength) - 1
        : null);
    if (!startBp || !derivedEndBp || derivedEndBp < startBp) {
      continue;
    }
    if (resolvedChrLength > 0 && derivedEndBp > resolvedChrLength) {
      continue;
    }
    const memberName = nonemptyExactString(member.name) || memberChrName || parentChrName;
    parsed.push({
      name: memberName,
      segmentStartBp: startBp,
      segmentEndBp: derivedEndBp,
      referenceChrId: positiveSafeInt(member.referenceChrId),
      referenceChrName: memberChrName || parentChrName,
      ...(Array.isArray(member.telomereMarks) && member.telomereMarks.length > 0
        ? { telomereMarks: member.telomereMarks }
        : {}),
      ...(Array.isArray(member.centromereMarks) && member.centromereMarks.length > 0
        ? { centromereMarks: member.centromereMarks }
        : {}),
    });
  }
  parsed.sort((a, b) => a.segmentStartBp - b.segmentStartBp || a.segmentEndBp - b.segmentEndBp);
  const hasExplicitMembers = parsed.length > 0;
  const members = hasExplicitMembers
    ? parsed
    : (resolvedChrLength > 0
      ? [{ name: parentChrName, segmentStartBp: 1, segmentEndBp: resolvedChrLength, referenceChrId: null, referenceChrName: parentChrName }]
      : []);
  const signature = hasExplicitMembers
    ? parsed.map((item) => `${item.segmentStartBp}-${item.segmentEndBp}`).join(",")
    : `full:${resolvedChrLength}`;
  return {
    members,
    hasExplicitMembers,
    signature,
  };
}

export function buildFinalPathReferenceLocatorTupleKey(locator) {
  if (!locator || typeof locator !== "object") {
    return "";
  }
  if (locator.datasetName && locator.contigName) {
    return JSON.stringify(["name", locator.datasetName, locator.contigName, locator.low, locator.high]);
  }
  if (locator.assemblyCtgId) {
    return JSON.stringify(["id", locator.assemblyCtgId, locator.low, locator.high]);
  }
  return "";
}

export function buildFinalPathReferenceQueryPlan(segments) {
  const list = Array.isArray(segments) ? segments : [];
  const locatorByKey = new Map();
  const segmentBindings = [];

  for (let index = 0; index < list.length; index += 1) {
    const segment = list[index];
    const segmentId = nonemptyExactString(segment?.segmentId) || `seg-${index + 1}`;
    if (!segment || typeof segment !== "object") {
      segmentBindings.push({ segmentId, segment, kind: "invalid" });
      continue;
    }
    if (isFinalPathGapSegment(segment)) {
      segmentBindings.push({ segmentId, segment, kind: "gap" });
      continue;
    }
    if (!isFinalPathCtgSegment(segment)) {
      segmentBindings.push({ segmentId, segment, kind: "invalid" });
      continue;
    }
    const start = positiveSafeInt(segment.start);
    const end = positiveSafeInt(segment.end);
    const overallLen = positiveSafeInt(segment.overallLen);
    if (!start || !end || !overallLen || start > overallLen || end > overallLen) {
      segmentBindings.push({ segmentId, segment, kind: "invalid" });
      continue;
    }
    const low = Math.min(start, end);
    const high = Math.max(start, end);
    const lengthBp = high - low + 1;
    const rev = start > end;

    if (isFinalPathRefSegment(segment)) {
      segmentBindings.push({ segmentId, segment, kind: "ref_segment", low, high, lengthBp, rev });
      continue;
    }
    if (isPatchOnlySegment(segment)) {
      segmentBindings.push({ segmentId, segment, kind: "patch", low, high, lengthBp, rev });
      continue;
    }

    const explicitSourceDataset = nonemptyExactString(segment?.source?.dataset);
    const explicitSourceContig = nonemptyExactString(segment?.source?.contig);
    const ctgId = positiveSafeInt(segment.splitFragmentCtgId) || positiveSafeInt(segment.assemblyCtgId);

    let locator = null;
    if (explicitSourceDataset && explicitSourceContig) {
      locator = {
        datasetName: explicitSourceDataset,
        contigName: explicitSourceContig,
        low,
        high,
      };
    } else if (ctgId) {
      locator = {
        assemblyCtgId: ctgId,
        low,
        high,
      };
    } else {
      const legacyDataset = nonemptyExactString(segment.datasetName);
      const legacyContig = nonemptyExactString(segment.originId) || nonemptyExactString(segment.ctgName);
      const isFragmentWithoutId = Boolean(segment.splitFromAssemblyCtgId || segment.sourceFragment);
      if (legacyDataset && legacyContig && !isFragmentWithoutId) {
        locator = {
          datasetName: legacyDataset,
          contigName: legacyContig,
          low,
          high,
        };
      }
    }

    if (!locator) {
      segmentBindings.push({ segmentId, segment, kind: "unlocatable", low, high, lengthBp, rev });
      continue;
    }
    const tupleKey = buildFinalPathReferenceLocatorTupleKey(locator);
    if (!locatorByKey.has(tupleKey)) {
      locatorByKey.set(tupleKey, locator);
    }
    segmentBindings.push({
      segmentId,
      segment,
      kind: "query",
      low,
      high,
      lengthBp,
      rev,
      locator,
      tupleKey,
    });
  }

  const tupleKeys = [...locatorByKey.keys()].sort();
  const sources = tupleKeys.map((key) => locatorByKey.get(key));
  return {
    sources,
    tupleKeys,
    segmentBindings,
  };
}

export function validateFinalPathReferenceResponse(response, expected = {}) {
  if (!response || typeof response !== "object" || Array.isArray(response)) {
    throw new Error("Invalid final-path reference response: expected object");
  }
  const expectedProjectId = positiveSafeInt(expected.projectId);
  const expectedChrName = nonemptyExactString(expected.chrName);
  const expectedSources = Array.isArray(expected.sources) ? expected.sources : [];
  if (expectedProjectId && positiveSafeInt(response.projectId) !== expectedProjectId) {
    throw new Error("Invalid final-path reference response: projectId mismatch");
  }
  if (expectedChrName && response.chrName !== expectedChrName) {
    throw new Error("Invalid final-path reference response: chrName mismatch");
  }
  const referenceChrId = positiveSafeInt(response.referenceChrId);
  const chrLength = positiveSafeInt(response.chrLength);
  if (!referenceChrId || !chrLength) {
    throw new Error("Invalid final-path reference response: invalid referenceChrId or chrLength");
  }
  if (!Array.isArray(response.items) || response.items.length !== expectedSources.length) {
    throw new Error("Invalid final-path reference response: items length mismatch");
  }
  const itemsByTupleKey = new Map();
  for (let i = 0; i < response.items.length; i += 1) {
    const item = response.items[i];
    const source = expectedSources[i];
    if (!item || typeof item !== "object" || item.sourceIndex !== i) {
      throw new Error(`Invalid final-path reference response: sourceIndex mismatch at ${i}`);
    }
    if (item.status !== "resolved" && item.status !== "unresolved") {
      throw new Error(`Invalid final-path reference response: invalid status at ${i}`);
    }
    if (!Array.isArray(item.hits)) {
      throw new Error(`Invalid final-path reference response: hits must be array at ${i}`);
    }
    if (item.status === "unresolved" && item.hits.length > 0) {
      throw new Error(`Invalid final-path reference response: unresolved item has hits at ${i}`);
    }
    const validatedHits = item.hits.map((hit, hitIndex) => {
      if (!hit || typeof hit !== "object") {
        throw new Error(`Invalid final-path reference hit at item ${i}, hit ${hitIndex}`);
      }
      const hitId = positiveSafeInt(hit.hitId);
      const sourceSeqId = positiveSafeInt(hit.sourceSeqId);
      const queryStart = positiveSafeInt(hit.queryStart);
      const queryEnd = positiveSafeInt(hit.queryEnd);
      const queryOffset = safeInt(hit.queryOffset);
      const refStart = positiveSafeInt(hit.refStart);
      const refEnd = positiveSafeInt(hit.refEnd);
      const strand = normalizeStrand(hit.strand);
      const alignLength = normalizeFinitePositive(hit.alignLength);
      if (
        !hitId || !sourceSeqId || !queryStart || !queryEnd || queryStart > queryEnd
        || queryOffset === null || !refStart || !refEnd || refStart > refEnd || refEnd > chrLength
        || !strand || alignLength === null
      ) {
        throw new Error(`Invalid final-path reference hit coordinates at item ${i}, hit ${hitIndex}`);
      }
      const localStart = queryStart - queryOffset;
      const localEnd = queryEnd - queryOffset;
      if (localStart < source.low || localEnd > source.high || localStart > localEnd) {
        throw new Error(`Final-path reference hit out of requested bounds at item ${i}, hit ${hitIndex}`);
      }
      let identityPct = null;
      if (hit.identityPct !== null && hit.identityPct !== undefined && String(hit.identityPct).trim() !== "") {
        const numericIdentity = Number(hit.identityPct);
        if (!Number.isFinite(numericIdentity) || numericIdentity < 0 || numericIdentity > 100) {
          throw new Error(`Invalid final-path reference hit identityPct at item ${i}, hit ${hitIndex}`);
        }
        identityPct = numericIdentity;
      }
      return {
        hitId,
        sourceSeqId,
        queryStart,
        queryEnd,
        queryOffset,
        refStart,
        refEnd,
        strand,
        identityPct,
        alignLength,
        approximate: Boolean(hit.approximate),
      };
    });
    const tupleKey = buildFinalPathReferenceLocatorTupleKey(source);
    itemsByTupleKey.set(tupleKey, {
      status: item.status,
      hits: validatedHits,
    });
  }
  return {
    projectId: positiveSafeInt(response.projectId),
    chrName: response.chrName,
    referenceChrId,
    chrLength,
    itemsByTupleKey,
  };
}

function interpolateAxisInterval({ srcStart, srcEnd, dstStart, dstEnd, clipStart, clipEnd, strand }) {
  const Q = BigInt(srcEnd - srcStart + 1);
  const R = BigInt(dstEnd - dstStart + 1);
  let u;
  let v;
  if (strand === "-") {
    u = BigInt(srcEnd - clipEnd);
    v = BigInt(srcEnd - clipStart + 1);
  } else {
    u = BigInt(clipStart - srcStart);
    v = BigInt(clipEnd - srcStart + 1);
  }
  const floorOffset = Number((u * R) / Q);
  const ceilOffset = Number((v * R + Q - 1n) / Q) - 1;
  const outStart = Math.max(dstStart, Math.min(dstEnd, dstStart + floorOffset));
  const outEnd = Math.max(outStart, Math.min(dstEnd, dstStart + ceilOffset));
  return { start: outStart, end: outEnd };
}

export function clipIntervalByQueryWindow({
  queryStart,
  queryEnd,
  refStart,
  refEnd,
  strand,
  windowLow,
  windowHigh,
  approximate = false,
}) {
  const q0 = positiveSafeInt(queryStart);
  const q1 = positiveSafeInt(queryEnd);
  const r0 = positiveSafeInt(refStart);
  const r1 = positiveSafeInt(refEnd);
  const winLow = positiveSafeInt(windowLow);
  const winHigh = positiveSafeInt(windowHigh);
  const resolvedStrand = normalizeStrand(strand);
  if (!q0 || !q1 || q0 > q1 || !r0 || !r1 || r0 > r1 || !winLow || !winHigh || winLow > winHigh || !resolvedStrand) {
    return null;
  }
  const a = Math.max(winLow, q0);
  const b = Math.min(winHigh, q1);
  if (a > b) {
    return null;
  }
  if (a === q0 && b === q1) {
    return {
      queryStart: a,
      queryEnd: b,
      refStart: r0,
      refEnd: r1,
      strand: resolvedStrand,
      approximate: Boolean(approximate),
    };
  }
  const clipped = interpolateAxisInterval({
    srcStart: q0,
    srcEnd: q1,
    dstStart: r0,
    dstEnd: r1,
    clipStart: a,
    clipEnd: b,
    strand: resolvedStrand,
  });
  return {
    queryStart: a,
    queryEnd: b,
    refStart: clipped.start,
    refEnd: clipped.end,
    strand: resolvedStrand,
    approximate: true,
  };
}

export function intersectPieceWithReferenceMembers(piece, members) {
  if (!piece || !Array.isArray(members) || members.length === 0) {
    return piece ? [piece] : [];
  }
  const results = [];
  for (const member of members) {
    const mStart = positiveSafeInt(member?.segmentStartBp);
    const mEnd = positiveSafeInt(member?.segmentEndBp);
    if (!mStart || !mEnd || mEnd < mStart) continue;
    const rs = Math.max(piece.refStart, mStart);
    const re = Math.min(piece.refEnd, mEnd);
    if (rs > re) continue;
    if (rs === piece.refStart && re === piece.refEnd) {
      results.push(piece);
      continue;
    }
    const inv = interpolateAxisInterval({
      srcStart: piece.refStart,
      srcEnd: piece.refEnd,
      dstStart: piece.queryStart,
      dstEnd: piece.queryEnd,
      clipStart: rs,
      clipEnd: re,
      strand: piece.strand,
    });
    results.push({
      ...piece,
      queryStart: inv.start,
      queryEnd: inv.end,
      refStart: rs,
      refEnd: re,
      approximate: true,
    });
  }
  return results;
}

export function projectPieceToSegmentLocal({
  queryStart,
  queryEnd,
  queryOffset = 0,
  refStart,
  refEnd,
  strand,
  low,
  high,
  rev,
}) {
  const qStart = positiveSafeInt(queryStart);
  const qEnd = positiveSafeInt(queryEnd);
  const offset = safeInt(queryOffset);
  const rStart = positiveSafeInt(refStart);
  const rEnd = positiveSafeInt(refEnd);
  const segLow = positiveSafeInt(low);
  const segHigh = positiveSafeInt(high);
  const resolvedStrand = normalizeStrand(strand);
  if (
    !qStart || !qEnd || qStart > qEnd || offset === null
    || !rStart || !rEnd || rStart > rEnd
    || !segLow || !segHigh || segLow > segHigh || !resolvedStrand
  ) {
    return null;
  }
  const x = qStart - offset;
  const y = qEnd - offset;
  if (x < segLow || y > segHigh || x > y) {
    return null;
  }
  const segmentLength = segHigh - segLow + 1;
  const isReversedAdoption = Boolean(rev);
  const segLocalLow = isReversedAdoption ? (segHigh - y) : (x - segLow);
  const segLocalHigh = isReversedAdoption ? (segHigh - x + 1) : (y - segLow + 1);
  if (segLocalLow < 0 || segLocalHigh > segmentLength || segLocalLow >= segLocalHigh) {
    return null;
  }
  const effectiveReverse = isReversedAdoption !== (resolvedStrand === "-");
  return {
    segLocalLow,
    segLocalHigh,
    segmentLength,
    effectiveReverse,
    refStart: rStart,
    refEnd: rEnd,
    queryStart: x,
    queryEnd: y,
    strand: resolvedStrand,
  };
}

function collectFallbackPoolCtgs(assembly) {
  const pools = [
    ...(Array.isArray(assembly?.chrCtgs) ? assembly.chrCtgs : []),
    ...(Array.isArray(assembly?.supportChrCtgs) ? assembly.supportChrCtgs : []),
    ...(Array.isArray(assembly?.supportMirroredCtgs) ? assembly.supportMirroredCtgs : []),
  ];
  return pools.filter((item) => item && typeof item === "object");
}

function resolveFallbackCtgQueryOffset(ctg) {
  if (ctg?.sourceFragment && typeof ctg.sourceFragment === "object") {
    const sourceStart = positiveSafeInt(ctg.sourceFragment.sourceStart);
    if (!sourceStart) {
      return null;
    }
    return sourceStart - 1;
  }
  if (ctg?.isSplitFragment) {
    return null;
  }
  return 0;
}

function matchesFallbackNameLocator(ctg, datasetName, contigName) {
  const ctgDataset = nonemptyExactString(ctg?.datasetName);
  if (!ctgDataset || ctgDataset !== datasetName) {
    return false;
  }
  const candidates = [
    nonemptyExactString(ctg?.originId),
    nonemptyExactString(ctg?.name),
    nonemptyExactString(ctg?.sourceFragment?.contigName),
  ].filter(Boolean);
  return candidates.includes(contigName);
}

export function resolveStandaloneFinalPathReferenceHits({
  sources,
  assembly,
  parentChrName = "",
  chrLength = 0,
  refMembers = [],
  hasExplicitRefMembers = false,
}) {
  const pool = collectFallbackPoolCtgs(assembly);
  const resolvedChrLength = positiveSafeInt(chrLength) || 0;
  const itemsByTupleKey = new Map();
  let resolvedCount = 0;
  let unresolvedCount = 0;

  for (const source of Array.isArray(sources) ? sources : []) {
    const tupleKey = buildFinalPathReferenceLocatorTupleKey(source);
    if (!tupleKey) continue;
    const isNameLocator = Boolean(source.datasetName && source.contigName);
    const matchedCtgs = [];
    for (const ctg of pool) {
      if (isNameLocator) {
        if (!matchesFallbackNameLocator(ctg, source.datasetName, source.contigName)) {
          continue;
        }
        matchedCtgs.push({ ctg, queryOffset: 0 });
      } else {
        if (positiveSafeInt(ctg.assemblyCtgId) !== source.assemblyCtgId) {
          continue;
        }
        const queryOffset = resolveFallbackCtgQueryOffset(ctg);
        if (queryOffset === null) {
          continue;
        }
        matchedCtgs.push({ ctg, queryOffset });
      }
    }

    if (!matchedCtgs.length) {
      itemsByTupleKey.set(tupleKey, { status: "unresolved", hits: [] });
      unresolvedCount += 1;
      continue;
    }

    const dedupe = new Set();
    const collectedHits = [];

    for (const { ctg, queryOffset } of matchedCtgs) {
      const absLow = source.low + queryOffset;
      const absHigh = source.high + queryOffset;
      const rawHits = Array.isArray(ctg.hits) ? ctg.hits : [];
      const fallbackSourceSeqId = positiveSafeInt(
        ctg?.sourceFragment?.sourceSeqId ?? ctg?.originSourceSeqId ?? ctg?.assemblyCtgId,
      ) || 1;
      const ctgSourceIdentity = nonemptyExactString(ctg.datasetName)
        + "\u0000"
        + (nonemptyExactString(ctg.originId) || nonemptyExactString(ctg.name) || String(fallbackSourceSeqId));

      for (let hitIdx = 0; hitIdx < rawHits.length; hitIdx += 1) {
        const hit = rawHits[hitIdx];
        if (!hit || typeof hit !== "object") continue;
        // Require original query coordinates; NEVER fall back to display-oriented ctgStart/ctgEnd.
        const rawQueryStart = positiveSafeInt(hit.queryStart ?? hit.query_start);
        const rawQueryEnd = positiveSafeInt(hit.queryEnd ?? hit.query_end);
        const rawRefStart = positiveSafeInt(hit.refStart ?? hit.ref_start);
        const rawRefEnd = positiveSafeInt(hit.refEnd ?? hit.ref_end);
        const strand = normalizeStrand(hit.strand);
        const hitChrName = nonemptyExactString(hit.referenceChrName ?? hit.chrName);
        if (parentChrName && hitChrName && hitChrName !== parentChrName) {
          continue;
        }
        if (
          !rawQueryStart || !rawQueryEnd || rawQueryStart > rawQueryEnd
          || !rawRefStart || !rawRefEnd || rawRefStart > rawRefEnd
          || (resolvedChrLength > 0 && rawRefEnd > resolvedChrLength)
          || !strand
        ) {
          continue;
        }
        const clipped = clipIntervalByQueryWindow({
          queryStart: rawQueryStart,
          queryEnd: rawQueryEnd,
          refStart: rawRefStart,
          refEnd: rawRefEnd,
          strand,
          windowLow: absLow,
          windowHigh: absHigh,
          approximate: Boolean(hit.approximate || hit.referenceProjectionApproximate),
        });
        if (!clipped) continue;
        const pieces = hasExplicitRefMembers
          ? intersectPieceWithReferenceMembers(clipped, refMembers)
          : [clipped];
        const hitId = positiveSafeInt(hit.hitId ?? hit.hit_id ?? hit.id) || (hitIdx + 1);
        const sourceSeqId = positiveSafeInt(hit.sourceSeqId ?? hit.source_seq_id) || fallbackSourceSeqId;
        const alignLength = normalizeFinitePositive(
          hit.alignLength ?? hit.align_length ?? hit.blockLength ?? hit.block_length,
        );
        const identityPct = readHitIdentityPct(hit);

        for (const piece of pieces) {
          const dedupeKey = JSON.stringify([
            ctgSourceIdentity,
            hitId,
            piece.queryStart,
            piece.queryEnd,
            piece.refStart,
            piece.refEnd,
            piece.strand,
          ]);
          if (dedupe.has(dedupeKey)) continue;
          dedupe.add(dedupeKey);
          collectedHits.push({
            hitId,
            sourceSeqId,
            queryStart: piece.queryStart,
            queryEnd: piece.queryEnd,
            queryOffset,
            refStart: piece.refStart,
            refEnd: piece.refEnd,
            strand: piece.strand,
            identityPct,
            alignLength,
            approximate: Boolean(piece.approximate),
          });
        }
      }
    }

    collectedHits.sort((a, b) => (
      a.sourceSeqId - b.sourceSeqId
      || a.hitId - b.hitId
      || a.queryStart - b.queryStart
      || a.refStart - b.refStart
    ));
    itemsByTupleKey.set(tupleKey, {
      status: "resolved",
      hits: collectedHits,
    });
    resolvedCount += 1;
  }

  return {
    itemsByTupleKey,
    resolvedCount,
    unresolvedCount,
    sourceMode: "fallback",
    partialCoverage: true,
  };
}

export function buildFinalPathReferenceBands({
  segments,
  itemsByTupleKey = null,
  parentChrName = "",
  chrLength = 0,
  referenceChrId = null,
  refMembers = [],
  hasExplicitRefMembers = false,
  trackView = null,
  resolveColorRole = null,
}) {
  const plan = buildFinalPathReferenceQueryPlan(segments);
  const prefs = resolveTrackPrefs(trackView);
  const minAlignLength = prefs.alignmentLength;
  const minIdentityPct = prefs.minIdentityPct;
  const resolvedChrLength = positiveSafeInt(chrLength) || 0;
  const expectedRefChrId = positiveSafeInt(referenceChrId);
  const lookup = itemsByTupleKey instanceof Map ? itemsByTupleKey : new Map();

  const bands = [];
  let totalAlignmentBands = 0;
  let visibleAlignmentBands = 0;
  let directRefBands = 0;
  let unresolvedSegmentCount = 0;
  let unlocatableSegmentCount = 0;

  for (const binding of plan.segmentBindings) {
    const { segment, segmentId, kind } = binding;
    if (kind === "gap" || kind === "patch" || kind === "invalid") {
      continue;
    }
    if (kind === "unlocatable") {
      unlocatableSegmentCount += 1;
      continue;
    }
    const sourceLabel = resolveFinalPathSegmentDisplayName(segment);
    const tone = typeof resolveColorRole === "function" ? resolveColorRole(segment) : "primary";

    if (kind === "ref_segment") {
      const segRefChrName = nonemptyExactString(segment.referenceChrName);
      const segRefChrId = positiveSafeInt(segment.referenceChrId);
      if (
        !parentChrName
        || segRefChrName !== parentChrName
        || (expectedRefChrId && segRefChrId && segRefChrId !== expectedRefChrId)
      ) {
        continue;
      }
      const absRange = resolveFinalPathRefSegmentAbsoluteRange(segment);
      if (!absRange || absRange.startBp < 1 || (resolvedChrLength > 0 && absRange.endBp > resolvedChrLength)) {
        continue;
      }
      const directPiece = {
        queryStart: binding.low,
        queryEnd: binding.high,
        queryOffset: 0,
        refStart: absRange.startBp,
        refEnd: absRange.endBp,
        strand: "+",
        approximate: false,
      };
      const memberPieces = hasExplicitRefMembers
        ? intersectPieceWithReferenceMembers(directPiece, refMembers)
        : [directPiece];
      for (const piece of memberPieces) {
        const projected = projectPieceToSegmentLocal({
          queryStart: piece.queryStart,
          queryEnd: piece.queryEnd,
          queryOffset: 0,
          refStart: piece.refStart,
          refEnd: piece.refEnd,
          strand: "+",
          low: binding.low,
          high: binding.high,
          rev: binding.rev,
        });
        if (!projected) continue;
        directRefBands += 1;
        bands.push({
          kind: "direct_ref",
          segmentId,
          sourceLabel,
          tone: "ref",
          ...projected,
          identityPct: null,
          alignLength: null,
          approximate: Boolean(piece.approximate),
        });
      }
      continue;
    }

    const item = lookup.get(binding.tupleKey);
    if (!item) {
      continue;
    }
    if (item.status === "unresolved") {
      unresolvedSegmentCount += 1;
      continue;
    }
    const hits = Array.isArray(item.hits) ? item.hits : [];
    for (const hit of hits) {
      const pieces = hasExplicitRefMembers
        ? intersectPieceWithReferenceMembers(hit, refMembers)
        : [hit];
      for (const piece of pieces) {
        const projected = projectPieceToSegmentLocal({
          queryStart: piece.queryStart,
          queryEnd: piece.queryEnd,
          queryOffset: piece.queryOffset,
          refStart: piece.refStart,
          refEnd: piece.refEnd,
          strand: piece.strand,
          low: binding.low,
          high: binding.high,
          rev: binding.rev,
        });
        if (!projected) continue;
        totalAlignmentBands += 1;
        const alignLength = normalizeFinitePositive(piece.alignLength);
        const identityPct = readHitIdentityPct(piece);
        if (alignLength === null || alignLength < minAlignLength) {
          continue;
        }
        if (minIdentityPct > 0 && (identityPct === null || identityPct < minIdentityPct)) {
          continue;
        }
        visibleAlignmentBands += 1;
        bands.push({
          kind: "alignment",
          segmentId,
          sourceLabel,
          tone,
          hitId: piece.hitId,
          sourceSeqId: piece.sourceSeqId,
          ...projected,
          identityPct,
          alignLength,
          approximate: Boolean(piece.approximate),
        });
      }
    }
  }

  return {
    bands,
    totalAlignmentBands,
    visibleAlignmentBands,
    directRefBands,
    unresolvedSegmentCount,
    unlocatableSegmentCount,
    queryCount: plan.sources.length,
  };
}

function formatRibbonTooltip(band, { parentChrName = "", labels = {} } = {}) {
  const refPrefix = parentChrName ? `${parentChrName}:` : "";
  const refInterval = `${refPrefix}${formatIntegerEnUs(band.refStart)}–${formatIntegerEnUs(band.refEnd)}`;
  const directionLabel = band.effectiveReverse
    ? (labels.directionReverse || "Reverse (-)")
    : (labels.directionForward || "Forward (+)");
  const lines = [
    `${labels.source || "Source"}: ${band.sourceLabel}`,
    `${labels.referenceInterval || "Reference interval"}: ${refInterval}`,
    `${labels.direction || "Direction"}: ${directionLabel}`,
  ];
  if (band.kind === "direct_ref") {
    lines.push(labels.directReferenceSource || "Direct reference source (1:1 reference segment)");
  } else {
    lines.push(alignmentBandTooltipMetrics(band));
  }
  if (band.approximate) {
    lines.push(labels.approximateProjection || "Approximate projection: endpoint interpolation (no exact alignment mapping)");
  }
  return lines.join("\n");
}

function buildPolygonPoints({ t0, t1, b0, b1, topY, bottomY, effectiveReverse }) {
  const ty = topY.toFixed(2);
  const by = bottomY.toFixed(2);
  const xTop0 = t0.toFixed(2);
  const xTop1 = t1.toFixed(2);
  const xBot0 = b0.toFixed(2);
  const xBot1 = b1.toFixed(2);
  if (effectiveReverse) {
    return `${xTop0},${ty} ${xTop1},${ty} ${xBot0},${by} ${xBot1},${by}`;
  }
  return `${xTop0},${ty} ${xTop1},${ty} ${xBot1},${by} ${xBot0},${by}`;
}

function buildPathSubcommand({ t0, t1, b0, b1, topY, bottomY, effectiveReverse }) {
  const ty = topY.toFixed(2);
  const by = bottomY.toFixed(2);
  const xTop0 = t0.toFixed(2);
  const xTop1 = t1.toFixed(2);
  const xBot0 = b0.toFixed(2);
  const xBot1 = b1.toFixed(2);
  if (effectiveReverse) {
    return `M${xTop0},${ty}L${xTop1},${ty}L${xBot0},${by}L${xBot1},${by}Z`;
  }
  return `M${xTop0},${ty}L${xTop1},${ty}L${xBot1},${by}L${xBot0},${by}Z`;
}

function resolveShapeStyleMeta(band) {
  if (band.kind === "direct_ref") {
    return {
      styleKey: `direct_ref:${band.effectiveReverse ? "rev" : "fwd"}`,
      className: `final-path-ref-ribbon is-direct-ref${band.effectiveReverse ? " is-reverse" : ""}`,
      svgAttrs: 'data-band-kind="direct_ref"',
    };
  }
  const identity = readHitIdentityPct(band);
  const tone = String(band.tone || "primary");
  const light = resolveAlignmentBandStyle(tone, identity);
  const dark = resolveDarkAlignmentBandStyle(tone, identity);
  return {
    styleKey: `${tone}:${light.fill}:${light.stroke}:${dark.fill}:${dark.stroke}:${band.effectiveReverse ? "rev" : "fwd"}`,
    className: `final-path-ref-ribbon${tone === "companion" ? " is-companion" : ""}${band.effectiveReverse ? " is-reverse" : ""}`,
    svgAttrs: alignmentBandSvgAttrs(band, tone),
  };
}

function envelopesOverlap(list, minX, maxX) {
  for (let i = 0; i < list.length; i += 1) {
    if (minX <= list[i][1] && maxX >= list[i][0]) {
      return true;
    }
  }
  return false;
}

export function buildFinalPathReferenceRenderShapes({
  bands = [],
  segmentVisualById,
  innerWidth,
  domainSpanBp,
  topY,
  bottomY,
  parentChrName = "",
  labels = {},
  denseThreshold = FINAL_PATH_REFERENCE_DENSE_THRESHOLD,
  maxDenseBatches = FINAL_PATH_REFERENCE_MAX_DENSE_BATCHES,
}) {
  const W = Math.max(1, Number(innerWidth) || 1);
  const D = Math.max(1, Number(domainSpanBp) || 1);
  const alignmentBands = [];
  const directBands = [];
  for (const band of Array.isArray(bands) ? bands : []) {
    if (band?.kind === "direct_ref") {
      directBands.push(band);
    } else if (band) {
      alignmentBands.push(band);
    }
  }
  const orderedBands = [...sortAlignmentBands(alignmentBands), ...directBands];
  const shapes = [];

  for (const band of orderedBands) {
    const visual = segmentVisualById instanceof Map
      ? segmentVisualById.get(band.segmentId)
      : segmentVisualById?.[band.segmentId];
    if (!visual || !(visual.barWidth > 0) || !(band.segmentLength > 0)) {
      continue;
    }
    const t0 = (W * (band.refStart - 1)) / D;
    const t1 = (W * band.refEnd) / D;
    const b0 = visual.visualStartX + (visual.barWidth * band.segLocalLow) / band.segmentLength;
    const b1 = visual.visualStartX + (visual.barWidth * band.segLocalHigh) / band.segmentLength;
    const style = resolveShapeStyleMeta(band);
    const minX = Math.min(t0, t1, b0, b1);
    const maxX = Math.max(t0, t1, b0, b1);
    shapes.push({
      band,
      t0,
      t1,
      b0,
      b1,
      minX,
      maxX,
      styleKey: style.styleKey,
      className: style.className,
      svgAttrs: style.svgAttrs,
      points: buildPolygonPoints({
        t0,
        t1,
        b0,
        b1,
        topY,
        bottomY,
        effectiveReverse: band.effectiveReverse,
      }),
      subpath: buildPathSubcommand({
        t0,
        t1,
        b0,
        b1,
        topY,
        bottomY,
        effectiveReverse: band.effectiveReverse,
      }),
      tooltipText: formatRibbonTooltip(band, { parentChrName, labels }),
    });
  }

  const threshold = positiveSafeInt(denseThreshold) || FINAL_PATH_REFERENCE_DENSE_THRESHOLD;
  if (shapes.length < threshold) {
    return {
      mode: "sparse",
      shapes,
      batches: [],
    };
  }

  const batchCap = positiveSafeInt(maxDenseBatches) || FINAL_PATH_REFERENCE_MAX_DENSE_BATCHES;
  const batches = [];
  let currentBatch = null;

  for (const shape of shapes) {
    const sameGroup = currentBatch && currentBatch.styleKey === shape.styleKey;
    const mustSplitForOverlap = sameGroup
      && batches.length < batchCap
      && envelopesOverlap(currentBatch.envelopes, shape.minX, shape.maxX);
    if (!sameGroup || mustSplitForOverlap) {
      currentBatch = {
        styleKey: shape.styleKey,
        className: `${shape.className} final-path-ref-ribbon-batch`,
        svgAttrs: shape.svgAttrs,
        direction: shape.band.effectiveReverse ? "reverse" : "forward",
        count: 0,
        dParts: [],
        envelopes: [],
      };
      batches.push(currentBatch);
    }
    currentBatch.dParts.push(shape.subpath);
    currentBatch.envelopes.push([shape.minX, shape.maxX]);
    currentBatch.count += 1;
  }

  return {
    mode: "dense",
    shapes,
    batches: batches.map((batch) => ({
      styleKey: batch.styleKey,
      className: batch.className,
      svgAttrs: batch.svgAttrs,
      direction: batch.direction,
      count: batch.count,
      d: batch.dParts.join(" "),
    })),
  };
}
