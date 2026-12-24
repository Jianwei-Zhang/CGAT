import { normalizeRefinementTrace } from "./refinement-trace-state.js";
import { formatContigDisplayName } from "./contig-name.js";

export const FINAL_PATH_GAP_BP = 100;
export const FINAL_PATH_ALL_KEY = "__all__";

function normalizePositiveInteger(value) {
  const numeric = Number(value);
  if (!Number.isInteger(numeric) || numeric <= 0) {
    return null;
  }
  return numeric;
}

function normalizeString(value) {
  return String(value || "").trim();
}

function normalizePositiveIntegerList(value) {
  const seen = new Set();
  return (Array.isArray(value) ? value : [])
    .map((item) => normalizePositiveInteger(item))
    .filter((item) => {
      if (!item || seen.has(item)) {
        return false;
      }
      seen.add(item);
      return true;
    });
}

function normalizeStringList(value) {
  const seen = new Set();
  return (Array.isArray(value) ? value : [])
    .map((item) => normalizeString(item))
    .filter((item) => {
      if (!item || seen.has(item)) {
        return false;
      }
      seen.add(item);
      return true;
    });
}

export function normalizeFinalPathViewMode(value, { allowLog = true } = {}) {
  const normalized = normalizeString(value).toLowerCase();
  if (allowLog && normalized === "log") {
    return "log";
  }
  if (normalized === "table") {
    return "table";
  }
  return "graph";
}

function normalizeSourceKind(value) {
  const normalized = normalizeString(value).toLowerCase();
  if (normalized === "ref_segment") {
    return "ref_segment";
  }
  if (normalized === "refinement_patch") {
    return "refinement_patch";
  }
  return "assembly_ctg";
}

function normalizeSegmentOrient(value) {
  const normalized = normalizeString(value);
  return normalized === "+" || normalized === "-" ? normalized : "";
}

function normalizeSegmentId(value, fallbackIndex = 0) {
  const normalized = normalizeString(value);
  if (normalized) {
    return normalized;
  }
  return `seg-${Math.max(1, Number(fallbackIndex) + 1)}`;
}

export function isFinalPathGapSegment(segment) {
  return normalizeString(segment?.type).toLowerCase() === "gap";
}

export function isFinalPathCtgSegment(segment) {
  return normalizeString(segment?.type).toLowerCase() !== "gap";
}

export function isFinalPathRefSegment(segment) {
  return isFinalPathCtgSegment(segment) && normalizeSourceKind(segment?.sourceKind) === "ref_segment";
}

export function isFinalPathRefinementPatchSegment(segment) {
  return isFinalPathCtgSegment(segment) && normalizeSourceKind(segment?.sourceKind) === "refinement_patch";
}

export function resolveFinalPathRefSegmentAbsoluteRange(segment) {
  if (!isFinalPathRefSegment(segment)) {
    return null;
  }
  const memberStartBp = normalizePositiveInteger(segment?.memberStartBp);
  const memberEndBp = normalizePositiveInteger(segment?.memberEndBp);
  const start = normalizePositiveInteger(segment?.start);
  const end = normalizePositiveInteger(segment?.end);
  if (!memberStartBp || !memberEndBp || !start || !end || memberEndBp < memberStartBp) {
    return null;
  }
  const absoluteStart = memberStartBp + Math.min(start, end) - 1;
  const absoluteEnd = memberStartBp + Math.max(start, end) - 1;
  if (absoluteStart > memberEndBp || absoluteEnd > memberEndBp) {
    return null;
  }
  return {
    startBp: absoluteStart,
    endBp: absoluteEnd,
  };
}

export function resolveFinalPathSegmentDisplayName(segment) {
  if (isFinalPathGapSegment(segment)) {
    return "Gap";
  }
  if (isFinalPathRefSegment(segment)) {
    const referenceChrName = normalizeString(segment?.referenceChrName) || `Chr${normalizeString(segment?.referenceChrId)}`;
    const absoluteRange = resolveFinalPathRefSegmentAbsoluteRange(segment);
    if (!referenceChrName || !absoluteRange) {
      return normalizeString(segment?.ctgName);
    }
    return `ref_${referenceChrName}:${absoluteRange.startBp}-${absoluteRange.endBp}`;
  }
  return formatContigDisplayName({
    datasetName: normalizeString(segment?.datasetName) || normalizeString(segment?.source?.dataset),
    ctgName: normalizeString(segment?.ctgName),
    originId: normalizeString(segment?.originId) || normalizeString(segment?.source?.contig),
    fallbackId: segment?.assemblyCtgId,
  });
}

export function buildFinalPathGapSegment({ segmentId = "", gapSizeBp = FINAL_PATH_GAP_BP, refinement = null } = {}, index = 0) {
  const normalizedGapSizeBp = normalizePositiveInteger(gapSizeBp) || FINAL_PATH_GAP_BP;
  return {
    segmentId: normalizeSegmentId(segmentId, index),
    type: "gap",
    gapSizeBp: normalizedGapSizeBp,
    ...(normalizeRefinementTrace(refinement) ? { refinement: normalizeRefinementTrace(refinement) } : {}),
  };
}

export function buildFinalPathCtgSegment(
  {
    segmentId = "",
    sourceKind = "assembly_ctg",
    assemblyCtgId = null,
    referenceChrId = null,
    referenceChrName = "",
    memberStartBp = null,
    memberEndBp = null,
    datasetName = "",
    ctgName = "",
    originId = "",
    overallLen = null,
    orient = "",
    start = null,
    end = null,
    grtKind = "",
    refinement = null,
    refinementPatchSha256 = "",
    eventId = "",
    evidenceIds = [],
    sourceCardKey = "",
    placementMode = "",
    refAlignmentStatus = "",
    anchorSource = "",
    source = null,
    serverBaseline = false,
    splitFragmentCtgId = null,
    splitFromAssemblyCtgId = null,
  } = {},
  index = 0,
) {
  const normalizedSourceKind = normalizeSourceKind(sourceKind);
  const normalizedAssemblyCtgId = normalizePositiveInteger(assemblyCtgId);
  const normalizedReferenceChrId = normalizePositiveInteger(referenceChrId);
  const normalizedReferenceChrName = normalizeString(referenceChrName);
  const normalizedMemberStartBp = normalizePositiveInteger(memberStartBp);
  const normalizedMemberEndBp = normalizePositiveInteger(memberEndBp);
  const normalizedDatasetName = normalizeString(datasetName);
  const normalizedCtgName = normalizeString(ctgName);
  const normalizedOriginId = normalizeString(originId);
  const normalizedOverallLen = normalizePositiveInteger(overallLen);
  const normalizedStart = normalizePositiveInteger(start);
  const normalizedEnd = normalizePositiveInteger(end);
  const normalizedOrient = normalizeSegmentOrient(orient);
  const normalizedRefinementPatchSha256 = normalizeString(refinementPatchSha256);
  const traceMetadata = {
    ...(normalizeRefinementTrace(refinement) ? { refinement: normalizeRefinementTrace(refinement) } : {}),
    ...(normalizedSourceKind === "refinement_patch" ? { sourceKind: "refinement_patch" } : {}),
    ...(normalizedSourceKind === "refinement_patch" && normalizedRefinementPatchSha256
      ? { refinementPatchSha256: normalizedRefinementPatchSha256 }
      : {}),
    ...(normalizePositiveInteger(splitFragmentCtgId) ? { splitFragmentCtgId: normalizePositiveInteger(splitFragmentCtgId) } : {}),
    ...(normalizePositiveInteger(splitFromAssemblyCtgId) ? { splitFromAssemblyCtgId: normalizePositiveInteger(splitFromAssemblyCtgId) } : {}),
    ...(normalizeString(grtKind) ? { grtKind: normalizeString(grtKind) } : {}),
    ...(normalizeString(eventId) ? { eventId: normalizeString(eventId) } : {}),
    ...(normalizeStringList(evidenceIds).length
      ? { evidenceIds: normalizeStringList(evidenceIds) }
      : {}),
    ...(normalizeString(sourceCardKey) ? { sourceCardKey: normalizeString(sourceCardKey) } : {}),
    ...(normalizeString(placementMode) ? { placementMode: normalizeString(placementMode) } : {}),
    ...(normalizeString(refAlignmentStatus)
      ? { refAlignmentStatus: normalizeString(refAlignmentStatus) }
      : {}),
    ...(normalizeString(anchorSource) ? { anchorSource: normalizeString(anchorSource) } : {}),
    ...(source && typeof source === "object" && !Array.isArray(source) ? { source: { ...source } } : {}),
    ...(serverBaseline === true ? { serverBaseline: true } : {}),
  };
  const isDraft = normalizedSourceKind !== "ref_segment"
    && !normalizedAssemblyCtgId
    && !normalizedDatasetName
    && !normalizedCtgName
    && !normalizedOriginId
    && !normalizedOverallLen
    && !normalizedStart
    && !normalizedEnd;
  if (isDraft) {
    return {
      segmentId: normalizeSegmentId(segmentId, index),
      type: "ctg",
      assemblyCtgId: null,
      datasetName: "",
      ctgName: "",
      overallLen: null,
      start: null,
      end: null,
      ...traceMetadata,
    };
  }
  if (
    !normalizedOverallLen
    || !normalizedStart
    || !normalizedEnd
    || normalizedStart > normalizedOverallLen
    || normalizedEnd > normalizedOverallLen
  ) {
    return null;
  }
  const shouldSwapRange =
    (normalizedOrient === "-" && normalizedStart < normalizedEnd)
    || (normalizedOrient === "+" && normalizedStart > normalizedEnd);
  const orientedStart = shouldSwapRange ? normalizedEnd : normalizedStart;
  const orientedEnd = shouldSwapRange ? normalizedStart : normalizedEnd;
  if (normalizedSourceKind === "ref_segment") {
    if (
      !normalizedReferenceChrName
      || !normalizedMemberStartBp
      || !normalizedMemberEndBp
      || normalizedMemberEndBp < normalizedMemberStartBp
    ) {
      return null;
    }
    const derivedOverallLen = normalizedMemberEndBp - normalizedMemberStartBp + 1;
    if (normalizedOverallLen !== derivedOverallLen) {
      return null;
    }
    const refSegment = {
      segmentId: normalizeSegmentId(segmentId, index),
      type: "ctg",
      sourceKind: "ref_segment",
      assemblyCtgId: normalizedAssemblyCtgId || null,
      ...(normalizedReferenceChrId ? { referenceChrId: normalizedReferenceChrId } : {}),
      referenceChrName: normalizedReferenceChrName,
      datasetName: "",
      ctgName: "",
      originId: normalizedOriginId || normalizedReferenceChrName,
      overallLen: normalizedOverallLen,
      memberStartBp: normalizedMemberStartBp,
      memberEndBp: normalizedMemberEndBp,
      start: orientedStart,
      end: orientedEnd,
      ...traceMetadata,
    };
    return {
      ...refSegment,
      ctgName: resolveFinalPathSegmentDisplayName(refSegment),
    };
  }
  if (!normalizedCtgName) {
    return null;
  }
  return {
    segmentId: normalizeSegmentId(segmentId, index),
    type: "ctg",
    assemblyCtgId: normalizedAssemblyCtgId || null,
    datasetName: normalizedDatasetName,
    ctgName: normalizedCtgName,
    ...(normalizedOriginId ? { originId: normalizedOriginId } : {}),
    overallLen: normalizedOverallLen,
    start: orientedStart,
    end: orientedEnd,
    ...traceMetadata,
  };
}

export function resolveFinalPathSegmentLengthBp(segment) {
  if (!segment || typeof segment !== "object") {
    return 0;
  }
  if (isFinalPathGapSegment(segment)) {
    return normalizePositiveInteger(segment.gapSizeBp) || FINAL_PATH_GAP_BP;
  }
  const start = normalizePositiveInteger(segment.start);
  const end = normalizePositiveInteger(segment.end);
  if (!start || !end) {
    return 0;
  }
  return Math.abs(end - start) + 1;
}

function normalizeSegment(segment, index = 0) {
  if (!segment || typeof segment !== "object") {
    return null;
  }
  if (isFinalPathGapSegment(segment)) {
    return buildFinalPathGapSegment(
      {
        segmentId: segment.segmentId,
        gapSizeBp: segment.gapSizeBp,
        refinement: segment.refinement,
      },
      index,
    );
  }
  return buildFinalPathCtgSegment(
    {
      segmentId: segment.segmentId,
      sourceKind: segment.sourceKind,
      assemblyCtgId: segment.serverBaseline === true ? null : segment.assemblyCtgId,
      referenceChrId: segment.referenceChrId,
      referenceChrName: segment.referenceChrName,
      memberStartBp: segment.memberStartBp,
      memberEndBp: segment.memberEndBp,
      datasetName: segment.datasetName,
      ctgName: segment.ctgName,
      originId: segment.originId,
      overallLen: segment.overallLen,
      orient: segment.orient,
      start: segment.start,
      end: segment.end,
      grtKind: segment.grtKind,
      refinement: segment.refinement,
      refinementPatchSha256: segment.refinementPatchSha256 ?? segment.refinement_patch_sha256,
      eventId: segment.eventId,
      evidenceIds: segment.evidenceIds,
      sourceCardKey: segment.sourceCardKey,
      placementMode: segment.placementMode,
      refAlignmentStatus: segment.refAlignmentStatus,
      anchorSource: segment.anchorSource,
      source: segment.source,
      serverBaseline: segment.serverBaseline,
      splitFragmentCtgId: segment.splitFragmentCtgId,
      splitFromAssemblyCtgId: segment.splitFromAssemblyCtgId,
    },
    index,
  );
}

export function buildFinalPathEntry({
  chrName,
  segments = [],
  totalLength = null,
  updatedAt = "",
  hiddenPrimaryCtgIds = [],
  q4Length = null,
  q4Sha256 = "",
  serverBaseline = false,
}) {
  const normalizedChrName = normalizeString(chrName);
  if (!normalizedChrName) {
    return null;
  }
  const normalizedSegments = (Array.isArray(segments) ? segments : [])
    .map((segment, index) => normalizeSegment(segment, index))
    .filter((segment) => segment !== null);
  const computedTotalLength = normalizedSegments.reduce(
    (sum, segment) => sum + resolveFinalPathSegmentLengthBp(segment),
    0,
  );
  const normalizedTotalLength = normalizePositiveInteger(totalLength) || computedTotalLength;
  const normalizedHiddenPrimaryCtgIds = normalizePositiveIntegerList(hiddenPrimaryCtgIds);
  return {
    mode: "segments",
    chrName: normalizedChrName,
    segments: normalizedSegments,
    totalLength: normalizedTotalLength,
    updatedAt: String(updatedAt || ""),
    ...(normalizedHiddenPrimaryCtgIds.length ? { hiddenPrimaryCtgIds: normalizedHiddenPrimaryCtgIds } : {}),
    ...(normalizePositiveInteger(q4Length) ? { q4Length: normalizePositiveInteger(q4Length) } : {}),
    ...(normalizeString(q4Sha256) ? { q4Sha256: normalizeString(q4Sha256) } : {}),
    ...(serverBaseline === true ? { serverBaseline: true } : {}),
  };
}

function normalizeSegmentEntry(chrName, entry) {
  const mode = normalizeString(entry?.mode).toLowerCase();
  if (mode !== "segments" || !Array.isArray(entry?.segments)) {
    return null;
  }
  return buildFinalPathEntry({
    chrName: normalizeString(entry?.chrName) || chrName,
    segments: entry?.segments,
    totalLength: entry?.totalLength,
    updatedAt: entry?.updatedAt,
    hiddenPrimaryCtgIds: entry?.hiddenPrimaryCtgIds,
    q4Length: entry?.q4Length,
    q4Sha256: entry?.q4Sha256,
    serverBaseline: entry?.serverBaseline,
  });
}

export function normalizeFinalPathByChr(value) {
  const source = value && typeof value === "object" && !Array.isArray(value) ? value : {};
  const next = {};
  for (const [chrName, entry] of Object.entries(source)) {
    const normalizedEntry = normalizeSegmentEntry(chrName, entry);
    if (!normalizedEntry) {
      continue;
    }
    next[normalizedEntry.chrName] = normalizedEntry;
  }
  return next;
}

function normalizeCanonicalFinalPathByChr(value) {
  const source = value && typeof value === "object" && !Array.isArray(value) ? value : {};
  const normalizedSource = Object.fromEntries(Object.entries(source).map(([chrName, entry]) => {
    if (
      entry
      && typeof entry === "object"
      && !Array.isArray(entry)
      && !Object.prototype.hasOwnProperty.call(entry, "mode")
      && Array.isArray(entry.segments)
    ) {
      return [chrName, { mode: "segments", ...entry }];
    }
    return [chrName, entry];
  }));
  return normalizeFinalPathByChr(normalizedSource);
}

function buildFinalPathSourceIdentityKey(segment) {
  const source = segment?.source && typeof segment.source === "object" && !Array.isArray(segment.source)
    ? segment.source
    : {};
  const datasetName = normalizeString(source.dataset || segment?.datasetName).toLowerCase();
  const contigName = normalizeString(source.contig || segment?.originId)
    .replace(/@[^@]+$/, "")
    .toLowerCase();
  return datasetName && contigName ? `${datasetName}\u0000${contigName}` : "";
}

function rememberAuthoritativeLength(catalog, key, length, label) {
  if (!key || !length) {
    return;
  }
  const existing = catalog.get(key);
  if (existing && existing !== length) {
    throw new TypeError(`Conflicting authoritative Final Path source length for ${label}`);
  }
  catalog.set(key, length);
}

export function canonicalizeFinalPathOverallLengths(value, authoritativeValue) {
  const current = normalizeCanonicalFinalPathByChr(value);
  const authoritative = normalizeCanonicalFinalPathByChr(authoritativeValue);
  const lengthBySegmentId = new Map();
  const lengthBySourceIdentity = new Map();

  Object.entries(authoritative).forEach(([chrName, entry]) => {
    entry.segments.forEach((segment) => {
      if (isFinalPathGapSegment(segment) || isFinalPathRefSegment(segment) || isFinalPathRefinementPatchSegment(segment)) {
        return;
      }
      const overallLen = normalizePositiveInteger(segment?.overallLen);
      const segmentId = normalizeString(segment?.segmentId);
      rememberAuthoritativeLength(
        lengthBySegmentId,
        segmentId ? `${chrName}\u0000${segmentId}` : "",
        overallLen,
        `${chrName}:${segmentId}`,
      );
      const sourceKey = buildFinalPathSourceIdentityKey(segment);
      rememberAuthoritativeLength(
        lengthBySourceIdentity,
        sourceKey,
        overallLen,
        sourceKey.replace("\u0000", ":"),
      );
    });
  });

  return Object.fromEntries(Object.entries(current).map(([chrName, entry]) => {
    const segments = entry.segments.map((segment) => {
      if (
        isFinalPathGapSegment(segment)
        || isFinalPathRefSegment(segment)
        || isFinalPathRefinementPatchSegment(segment)
        || (segment?.serverBaseline !== true && entry?.serverBaseline !== true)
      ) {
        return segment;
      }
      const segmentId = normalizeString(segment?.segmentId);
      const sourceKey = buildFinalPathSourceIdentityKey(segment);
      const overallLen = lengthBySegmentId.get(`${chrName}\u0000${segmentId}`)
        || lengthBySourceIdentity.get(sourceKey)
        || null;
      if (!overallLen) {
        return segment;
      }
      const start = normalizePositiveInteger(segment?.start);
      const end = normalizePositiveInteger(segment?.end);
      if (!start || !end || start > overallLen || end > overallLen) {
        throw new TypeError(
          `Final Path segment ${chrName}:${segmentId} exceeds authoritative source length ${overallLen}`,
        );
      }
      return segment.overallLen === overallLen ? segment : { ...segment, overallLen };
    });
    return [chrName, { ...entry, segments }];
  }));
}

function buildFinalPathSemanticSegment(segment) {
  if (isFinalPathGapSegment(segment)) {
    return {
      type: "gap",
      gapSizeBp: normalizePositiveInteger(segment?.gapSizeBp) || FINAL_PATH_GAP_BP,
    };
  }
  const sourceKind = normalizeSourceKind(segment?.sourceKind);
  const source = segment?.source && typeof segment.source === "object" && !Array.isArray(segment.source)
    ? segment.source
    : {};
  return {
    type: "ctg",
    sourceKind,
    ...(sourceKind === "refinement_patch"
      ? { refinementPatchSha256: normalizeString(segment?.refinementPatchSha256 ?? segment?.refinement_patch_sha256) }
      : {}),
    datasetName: normalizeString(segment?.datasetName),
    sourceContig: normalizeString(source.contig) || normalizeString(segment?.originId) || normalizeString(segment?.ctgName),
    sourceStart: normalizePositiveInteger(source.start) || normalizePositiveInteger(segment?.start),
    sourceEnd: normalizePositiveInteger(source.end) || normalizePositiveInteger(segment?.end),
    orient: normalizeSegmentOrient(source.orientation || segment?.orient),
    referenceChrId: normalizePositiveInteger(segment?.referenceChrId),
    referenceChrName: normalizeString(segment?.referenceChrName),
    memberStartBp: normalizePositiveInteger(segment?.memberStartBp),
    memberEndBp: normalizePositiveInteger(segment?.memberEndBp),
    overallLen: normalizePositiveInteger(segment?.overallLen),
    start: normalizePositiveInteger(segment?.start),
    end: normalizePositiveInteger(segment?.end),
  };
}

/**
 * Return the path-content projection used to decide whether a project path
 * differs from its immutable Server baseline. Runtime-only assembly IDs,
 * trace metadata, hidden-member state, and timestamps are deliberately not
 * part of this projection.
 */
export function buildFinalPathSemanticFingerprint(entry) {
  const normalized = normalizeFinalPathByChr({
    [normalizeString(entry?.chrName) || "__entry__"]: entry,
  });
  const normalizedEntry = Object.values(normalized)[0];
  if (!normalizedEntry) {
    return "";
  }
  return JSON.stringify({
    chrName: normalizedEntry.chrName,
    segments: normalizedEntry.segments.map(buildFinalPathSemanticSegment),
  });
}

export function areFinalPathEntriesSemanticallyEqual(left, right) {
  const leftFingerprint = buildFinalPathSemanticFingerprint(left);
  const rightFingerprint = buildFinalPathSemanticFingerprint(right);
  return Boolean(leftFingerprint) && leftFingerprint === rightFingerprint;
}

export function resolveFinalPathTotalLengthBp(entry) {
  const normalizedTotal = normalizePositiveInteger(entry?.totalLength);
  if (normalizedTotal) {
    return normalizedTotal;
  }
  const segments = Array.isArray(entry?.segments) ? entry.segments : [];
  return segments.reduce((sum, segment) => sum + resolveFinalPathSegmentLengthBp(segment), 0);
}

export function getCurrentChrFinalPath(assembly) {
  const normalized = normalizeFinalPathByChr(assembly?.finalPathByChr);
  const selectedChrName = resolveCurrentFinalPathChrName(assembly);
  if (!selectedChrName) {
    return null;
  }
  return normalized[selectedChrName] || null;
}

export function resolveFinalPathSelectionKey(assembly) {
  const selectedChrName = normalizeString(assembly?.selectedChrName);
  if (!selectedChrName) {
    return "";
  }
  const tracks = Array.isArray(assembly?.phasedChrTracks) ? assembly.phasedChrTracks : [];
  if (!assembly?.isChrPhased || !tracks.length) {
    return "";
  }
  const byChr = assembly?.activeFinalPathKeyByChr && typeof assembly.activeFinalPathKeyByChr === "object"
    ? assembly.activeFinalPathKeyByChr
    : {};
  const rawKey = normalizeString(byChr[selectedChrName] || assembly?.activeFinalPathKey);
  if (!rawKey || rawKey === FINAL_PATH_ALL_KEY) {
    return FINAL_PATH_ALL_KEY;
  }
  const matched = tracks.find((track) => normalizeString(track?.haplotypeKey) === rawKey);
  return matched ? rawKey : FINAL_PATH_ALL_KEY;
}

export function isFinalPathAllSelection(assembly) {
  return resolveFinalPathSelectionKey(assembly) === FINAL_PATH_ALL_KEY;
}

export function resolveCurrentFinalPathChrName(assembly) {
  const selectedChrName = normalizeString(assembly?.selectedChrName);
  if (!selectedChrName) {
    return "";
  }
  const tracks = Array.isArray(assembly?.phasedChrTracks) ? assembly.phasedChrTracks : [];
  if (!assembly?.isChrPhased || !tracks.length) {
    return selectedChrName;
  }
  const activeKey = resolveFinalPathSelectionKey(assembly);
  const activeTrack = tracks.find((track) => normalizeString(track?.haplotypeKey) === activeKey) || tracks[0];
  return normalizeString(activeTrack?.label) || selectedChrName;
}
