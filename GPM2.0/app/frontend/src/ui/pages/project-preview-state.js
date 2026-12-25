import {
  chromosomeEndMarginBp,
  createSegmentMarkerProjector,
  filterTerminalMarksOnSpan,
  sourceBarMarks,
} from "./assembly/end-marker-projection.js";
import {
  isFinalPathGapSegment,
  isFinalPathRefSegment,
  resolveFinalPathRefSegmentAbsoluteRange,
  resolveFinalPathSegmentLengthBp,
} from "./assembly/final-path-state.js";

import { DEFAULT_CONTIG_PALETTE, createDatasetColorCatalog } from "./assembly/contig-colors.js";
const text = value => String(value ?? "").trim();
const positive = value => Number.isSafeInteger(Number(value)) && Number(value) > 0 ? Number(value) : 0;

export function previewProjectKey(state) {
  const path = text(state?.session?.workspacePath), id = positive(state?.session?.projectId);
  return path && id ? JSON.stringify([path, id]) : "";
}

export function previewSourceRange(segment) {
  const source = segment?.source || {};
  const sourceLocated = Boolean(text(source.dataset) && text(source.contig));
  const original = sourceLocated || !positive(segment?.assemblyCtgId);
  const start = positive(segment?.start ?? source.start);
  const end = positive(segment?.end ?? source.end);
  return {
    datasetName: text(sourceLocated ? source.dataset : segment?.datasetName),
    contigName: text(sourceLocated ? source.contig : segment?.originId || segment?.ctgName),
    assemblyCtgId: positive(segment?.assemblyCtgId),
    original,
    start: Math.min(start, end), end: Math.max(start, end),
    valid: start > 0 && end > 0,
    // Committed editable rows encode orientation in their ordered endpoints.
    // Raw locator-only inputs can instead carry an explicit source orientation.
    orient: segment?.orient || (start > end ? "-" : segment?.segmentId ? "+" : source.orientation || "+"),
  };
}

function sourceItem(ctg, chrName) {
  const length = positive(ctg.totalLength);
  if (!length) return null;
  const anchor = ctg.anchorStart;
  const positioned = text(ctg.assignedChrName) === chrName
    && anchor !== null && anchor !== undefined && Number.isFinite(Number(anchor));
  return {
    ctg, name: text(ctg.name || ctg.originId), length,
    datasetName: text(ctg.datasetName),
    start: positioned ? Number(anchor) : null,
    reverse: ctg.refOrient === "-", highlights: [],
  };
}

// Original-source coordinates and contig-local coordinates are different.
// Convert through the fragment and its orientation before painting the used area.
function localInterval(item, source) {
  if (!source.valid) return null;
  let low = source.start, high = source.end;
  let coveredStart = low, coveredEnd = high;
  if (source.original) {
    const fragment = item.ctg.sourceFragment;
    // A composite contig cannot be projected from an original source using
    // a length alone. Leave that provenance explicitly unpositioned instead.
    if (!fragment && positive(item.ctg.memberCount) > 1) return null;
    const sourceStart = positive(fragment?.sourceStart) || 1;
    const sourceEnd = positive(fragment?.sourceEnd) || item.length;
    low = Math.max(low, sourceStart); high = Math.min(high, sourceEnd);
    if (high < low) return null;
    coveredStart = low; coveredEnd = high;
    if (item.ctg.orient === "-") {
      [low, high] = [sourceEnd - high + 1, sourceEnd - low + 1];
    } else {
      [low, high] = [low - sourceStart + 1, high - sourceStart + 1];
    }
  }
  low = Math.max(1, low); high = Math.min(item.length, high);
  if (high < low) return null;
  const interval = item.reverse
    ? { start: item.length - high, end: item.length - low + 1 }
    : { start: low - 1, end: high };
  return { ...interval, coveredStart: source.original ? coveredStart : low,
    coveredEnd: source.original ? coveredEnd : high };
}

// Final Path has its own origin. Anchor the reference to the longest adopted
// interval with known reference placement, not to Final Path coordinate zero.
// One intact reference cannot follow every rearrangement/reuse independently.
function referencePlacement(rows, highlights, chrName, refLength, primaryDatasetId) {
  const candidates = highlights.map(patch => {
    const reverse = patch.part.segment.orient === "-";
    const start = reverse ? patch.part.start + patch.end - refLength : patch.part.start - patch.start;
    return { start, reverse, length: patch.end - patch.start, primary: true, part: patch.part };
  });
  for (const row of rows) {
    for (const item of row.positioned) {
      const anchor = item.ctg.anchorStart;
      if (!item.alignment || text(item.ctg.assignedChrName) !== chrName
        || anchor === null || anchor === undefined || !Number.isFinite(Number(anchor))) continue;
      const start = item.reverse
        ? item.start + item.length + Number(anchor) - refLength
        : item.start - Number(anchor);
      candidates.push({ start, reverse: item.reverse,
        length: item.alignment.usedEnd - item.alignment.usedStart,
        primary: positive(item.ctg.datasetId) === positive(primaryDatasetId),
        part: item.highlights[0].part });
    }
  }
  const best = candidates.sort((a, b) => b.length - a.length || Number(b.primary) - Number(a.primary))[0];
  return best ? { start: best.start, reverse: best.reverse,
    alignment: { pathName: best.part.pathName, index: best.part.index, offset: best.start - best.part.start } }
    : { start: 0, reverse: false, alignment: null };
}

export function buildProjectPreviewModel({ chromosomes = [], referenceGenomeId = 0, ctgs = [],
  datasets = [], project = {}, finalPathByChr = {}, phasedChrTracksByChr = {} } = {}) {
  const projectMarks = createSegmentMarkerProjector(ctgs);
  const byId = new Map(), bySource = new Map(), byChr = new Map();
  const sourceKey = (dataset, contig) => JSON.stringify([text(dataset), text(contig)]);
  ctgs.forEach(ctg => {
    for (const name of new Set([text(ctg.assignedChrName), ...(ctg.coAssignedChrNames || []).map(text)].filter(Boolean))) {
      if (!byChr.has(name)) byChr.set(name, []);
      byChr.get(name).push(ctg);
    }
    if (positive(ctg.assemblyCtgId)) byId.set(positive(ctg.assemblyCtgId), ctg);
    for (const name of new Set([text(ctg.originId), text(ctg.name)].filter(Boolean))) {
      const key = sourceKey(ctg.datasetName, name), items = bySource.get(key) || [];
      items.push(ctg); bySource.set(key, items);
    }
  });
  const findSource = source => source.original
    ? bySource.get(sourceKey(source.datasetName, source.contigName)) || []
    : [byId.get(source.assemblyCtgId)].filter(Boolean);
  const primaryDataset = datasets.find(ds => positive(ds.datasetId) === positive(project.primaryDatasetId));
  const primaryName = text(primaryDataset?.name || primaryDataset?.label
    || ctgs.find(ctg => positive(ctg.datasetId) === positive(project.primaryDatasetId))?.datasetName);
  const allSegments = Object.values(finalPathByChr).flatMap(entry => Array.isArray(entry?.segments) ? entry.segments : []);
  const datasetCatalog = createDatasetColorCatalog({
    primaryDatasetId: project.primaryDatasetId,
    primaryDatasetName: primaryName,
    supportDatasetIds: project.supportDatasetIds,
    datasets,
    primaryCtgs: ctgs.filter(ctg => positive(ctg.datasetId) === positive(project.primaryDatasetId)),
    supportCtgs: ctgs.filter(ctg => positive(ctg.datasetId) !== positive(project.primaryDatasetId)),
    sourceCtgs: ctgs,
    segments: allSegments,
  });
  const catalog = new Map();
  const registerDataset = (name, id = 0) => {
    const key = text(name) || `ds:${positive(id) || "unknown"}`;
    const role = positive(id) && positive(id) === positive(project.primaryDatasetId)
      || primaryName && text(name).toLowerCase() === primaryName.toLowerCase() ? "primary" : "companion";
    const resolved = datasetCatalog.resolve({ datasetId: positive(id) || null, datasetName: text(name), role });
    if (!catalog.has(key)) {
      catalog.set(key, {
        key,
        name: text(name) || (id ? `ds ${id}` : ""),
        datasetId: positive(id),
        datasetSlot: resolved.slot,
        role,
        color: DEFAULT_CONTIG_PALETTE[role].fill,
      });
    } else if (positive(id) && !catalog.get(key).datasetId) {
      const existing = catalog.get(key);
      existing.datasetId = positive(id);
      existing.datasetSlot = resolved.slot;
    }
    return catalog.get(key);
  };
  const projectIds = new Set([project.primaryDatasetId, ...(project.supportDatasetIds || [])].map(positive).filter(Boolean));
  const projectDatasets = datasets.filter(ds => projectIds.has(positive(ds.datasetId)));
  projectDatasets.sort((a, b) => Number(b.datasetId === project.primaryDatasetId) - Number(a.datasetId === project.primaryDatasetId));
  projectDatasets.forEach(ds => registerDataset(ds.name || ds.label, ds.datasetId));
  ctgs.forEach(ctg => registerDataset(ctg.datasetName, ctg.datasetId));
  Object.values(finalPathByChr).forEach(entry => (entry?.segments || []).forEach(segment => {
    if (!isFinalPathGapSegment(segment) && !isFinalPathRefSegment(segment)) registerDataset(previewSourceRange(segment).datasetName);
  }));
  const ordered = chromosomes.slice().sort((a, b) => Number(a.chrOrder || 0) - Number(b.chrOrder || 0)
    || text(a.chrName).localeCompare(text(b.chrName), undefined, { numeric: true }));
  return ordered.map(chr => {
    const chrName = text(chr.chrName), refLength = positive(chr.chrLength);
    const hasReference = positive(referenceGenomeId) > 0 && refLength > 0;
    const tracks = new Map();
    const trackFor = ds => {
      if (!tracks.has(ds.key)) tracks.set(ds.key, { ...ds, items: [] });
      return tracks.get(ds.key);
    };
    projectDatasets.forEach(ds => trackFor(registerDataset(ds.name || ds.label, ds.datasetId)));
    const included = new Map();
    const includeCtg = ctg => {
      if (included.has(ctg)) return included.get(ctg);
      const item = sourceItem(ctg, chrName);
      if (item) {
        trackFor(registerDataset(item.datasetName, ctg.datasetId)).items.push(item);
        included.set(ctg, item);
      }
      return item;
    };
    (byChr.get(chrName) || []).forEach(includeCtg);
    const phasedNames = (phasedChrTracksByChr[chrName] || []).map(track => text(track.label));
    const pathNames = phasedNames.some(name => finalPathByChr[name]) ? phasedNames : [chrName];
    const refHighlights = [], paths = [];
    let unresolvedCount = 0;
    for (const name of pathNames) {
      const entry = finalPathByChr[name];
      if (!entry) continue;
      let cursor = 0;
      const parts = [];
      for (const segment of entry.segments || []) {
        const length = resolveFinalPathSegmentLengthBp(segment);
        if (!(length > 0)) { unresolvedCount++; continue; }
        const part = { segment, pathName: name, index: parts.length, start: cursor, length, gap: isFinalPathGapSegment(segment), role: "ref", color: DEFAULT_CONTIG_PALETTE.ref.fill };
        const marks = projectMarks(segment, previewSourceRange(segment).orient);
        if (marks.length) part.marks = marks;
        cursor += length;
        if (!part.gap && isFinalPathRefSegment(segment)) {
          const range = resolveFinalPathRefSegmentAbsoluteRange(segment);
          if (hasReference && text(segment.referenceChrName) === chrName && range) {
            refHighlights.push({ start: range.startBp - 1, end: range.endBp, part });
          } else {
            unresolvedCount++;
          }
        } else if (!part.gap) {
          const source = previewSourceRange(segment);
          const ds = registerDataset(source.datasetName, segment.datasetId ?? segment.source?.datasetId);
          const resolvedPart = datasetCatalog.resolve(segment, { datasetName: source.datasetName });
          part.role = resolvedPart.role;
          // Unknown dataset names are support, not an accidental extra primary track.
          if (!primaryName && !positive(segment.assemblyCtgId)) part.role = ds.role;
          part.datasetId = positive(resolvedPart.datasetId) || ds.datasetId || 0;
          part.datasetSlot = part.role === "primary" && !primaryName && !positive(segment.assemblyCtgId)
            ? ds.datasetSlot
            : resolvedPart.slot;
          part.color = DEFAULT_CONTIG_PALETTE[part.role].fill; part.source = source;
          const covered = [];
          if (source.valid) {
            for (const ctg of findSource(source)) {
              const item = includeCtg(ctg);
              if (!item) continue;
              const interval = localInterval(item, source);
              if (interval) {
                item.highlights.push({ ...interval, part });
                covered.push([interval.coveredStart, interval.coveredEnd]);
                const matchedTrack = trackFor(registerDataset(item.datasetName, ctg.datasetId));
                part.color = matchedTrack.color;
                part.datasetId = matchedTrack.datasetId;
                part.datasetSlot = matchedTrack.datasetSlot;
              }
            }
          }
          let coveredLength = 0, coveredEnd = 0;
          for (const [start, end] of covered.sort((a, b) => a[0] - b[0])) {
            coveredLength += Math.max(0, end - Math.max(start, coveredEnd + 1) + 1);
            coveredEnd = Math.max(coveredEnd, end);
          }
          if (coveredLength < source.end - source.start + 1 && source.valid) {
            // The source may be hidden/cut out of the editable main view. Keep
            // it visible in a clearly unpositioned original-source strip.
            const ghostKey = JSON.stringify([source.datasetName, source.contigName, source.original ? 0 : source.assemblyCtgId]);
            const track = trackFor(ds);
            let ghost = track.items.find(item => item.ghostKey === ghostKey);
            if (!ghost) {
              ghost = { ghostKey, name: source.contigName, datasetName: source.datasetName,
                length: Math.max(positive(segment.overallLen), source.end), start: null, reverse: false,
                highlights: [], ctg: {} };
              track.items.push(ghost);
            }
            ghost.length = Math.max(ghost.length, source.end);
            ghost.highlights.push({ start: source.start - 1, end: source.end, part });
          } else if (!source.valid) {
            unresolvedCount++;
          }
        }
        parts.push(part);
      }
      for (const part of parts) {
        if (!part.marks?.length) continue;
        const kept = filterTerminalMarksOnSpan(part.marks, part.start, cursor);
        if (kept.length) part.marks = kept;
        else delete part.marks;
      }
      const track = (phasedChrTracksByChr[chrName] || []).find(track => text(track.label) === name);
      paths.push({ name, phasedTrackKey: text(track?.haplotypeKey), length: cursor, parts });
    }
    // Keep complete source bodies independent of the path's short-fragment
    // visual floor. Adopted placements are evidence for choosing ONE origin,
    // never a reason to duplicate/crop a source for every use of that source.
    const placements = item => item.highlights.map(patch => {
      const source = patch.part.source;
      const localStart = item.reverse ? item.length - patch.end : patch.start;
      const localEnd = item.reverse ? item.length - patch.start : patch.end;
      const reverse = source.original ? (source.orient === "-") !== (item.ctg.orient === "-") : source.orient === "-";
      const usedStart = reverse ? item.length - localEnd : localStart;
      const usedEnd = reverse ? item.length - localStart : localEnd;
      const offset = source.orient === "-"
        ? source.end - (patch.coveredEnd ?? source.end)
        : (patch.coveredStart ?? source.start) - source.start;
      return { ...item, reverse, start: patch.part.start + offset - usedStart,
        alignment: { pathName: patch.part.pathName, index: patch.part.index, offset, usedStart, usedEnd },
        highlights: [{ ...patch, start: usedStart, end: usedEnd }] };
    }).sort((a, b) => (b.alignment.usedEnd - b.alignment.usedStart) - (a.alignment.usedEnd - a.alignment.usedStart));
    const candidates = [...tracks.values()].map(track => ({ positioned: track.items.flatMap(placements) }));
    const reference = referencePlacement(candidates, refHighlights, chrName, refLength, project.primaryDatasetId);
    if (hasReference && Array.isArray(chr.refPreviewMarks) && chr.refPreviewMarks.length) {
      const normalizedRefPreviewMarks = chr.refPreviewMarks
        .filter(mark => mark && typeof mark === "object")
        .map(mark => {
          const startBp = positive(mark.ctgStart ?? mark.ctg_start ?? mark.startBp ?? mark.start_bp);
          const endBp = positive(mark.ctgEnd ?? mark.ctg_end ?? mark.endBp ?? mark.end_bp);
          return {
            ...mark,
            startBp: positive(mark.startBp ?? mark.start_bp) || startBp,
            endBp: positive(mark.endBp ?? mark.end_bp) || endBp,
            ctgStart: startBp,
            ctgEnd: endBp,
          };
        });
      const refMarks = sourceBarMarks({ previewMarks: normalizedRefPreviewMarks }, refLength, reference.reverse);
      if (refMarks.length) reference.marks = refMarks;
    }
    const rows = [...tracks.values()].map(track => {
      const aliases = new Set();
      const items = track.items.flatMap(item => {
        const adopted = placements(item)[0];
        const placedOnReference = hasReference && item.start !== null;
        // A hidden source descriptor has interval provenance but no trustworthy
        // whole-source placement. Keep it explicitly unpositioned.
        if (!placedOnReference && !item.ghostKey && adopted) {
          const reversed = item.reverse !== adopted.reverse;
          item = { ...item, start: adopted.start, reverse: adopted.reverse,
            highlights: item.highlights.map(patch => reversed
              ? { ...patch, start: item.length - patch.end, end: item.length - patch.start } : patch) };
        } else if (placedOnReference) {
          item = { ...item,
            start: reference.start + (reference.reverse ? refLength - item.start - item.length : item.start),
            reverse: item.reverse !== reference.reverse,
            highlights: item.highlights.map(patch => reference.reverse
              ? { ...patch, start: item.length - patch.end, end: item.length - patch.start } : patch) };
        }
        if (adopted) item.alignment = adopted.alignment;
        const marks = sourceBarMarks(item.ctg, item.length, item.reverse);
        if (marks.length) item.marks = marks;
        item.displayOrient = (item.ctg.orient === "-") !== item.reverse ? "-" : "+";
        // Mirrors of the same original interval can be provenance aliases.
        // Suppress only aliases with identical provenance AND placement;
        // distinct placements and genuinely different fragments stay.
        const fragment = item.ctg.sourceFragment;
        const identity = JSON.stringify([item.datasetName, text(item.ctg.originId || item.name),
          fragment?.sourceStart, fragment?.sourceEnd, item.length]);
        const aliasKey = JSON.stringify([identity, item.start, item.reverse]);
        if (aliases.has(aliasKey)) return [];
        aliases.add(aliasKey);
        return [item];
      });
      // The overview is one compact composition strip per dataset, not an
      // alignment browser. Keep overlaps on that strip instead of adding lanes;
      // paint large backgrounds first so smaller source boundaries stay visible.
      const positioned = items.filter(item => item.start !== null)
        .sort((a, b) => b.length - a.length || a.start - b.start);
      positioned.forEach(item => { item.lane = 0; });
      return { ...track, items, positioned, unpositioned: items.filter(item => item.start === null), laneCount: 1 };
    });
    const extents = rows.flatMap(row => row.positioned);
    const start = extents.reduce((min, item) => Math.min(min, item.start), Math.min(0, hasReference ? reference.start : 0));
    const end = extents.reduce((max, item) => Math.max(max, item.start + item.length),
      paths.reduce((max, path) => Math.max(max, path.length), Math.max(1, hasReference ? reference.start + refLength : 0)));
    const chrSpan = Math.max(1, end - start);
    const chrEndMargin = chromosomeEndMarginBp(chrSpan);
    for (const row of rows) {
      for (const item of row.positioned) {
        if (!item.marks?.length) continue;
        const kept = filterTerminalMarksOnSpan(item.marks, item.start - start, chrSpan, chrEndMargin);
        if (kept.length) item.marks = kept;
        else delete item.marks;
      }
    }
    return { chrName, refLength, hasReference, reference, refHighlights, tracks: rows, paths,
      domain: { start, end }, unresolvedCount,
      unpositionedCount: rows.reduce((sum, row) => sum + row.unpositioned.length, 0) };
  });
}

export function requestPreviewChromosome(store, chrName, path = null) {
  const state = store.getState(), name = text(chrName);
  const key = previewProjectKey(state);
  if (!key || state.projectPreview?.key !== key || !name
    || !state.projectPreview?.chromosomes?.some(chr => text(chr.chrName) === name)) return false;
  store.setState({ activeRoute: "assembly", assembly: { ...state.assembly,
    activeTab: "assembly", previewRequestedChrName: name, projectExportScrollToBottom: false,
    ...(path ? { activePhasedTrackKey: path.phasedTrackKey || "", activeFinalPathKey: path.phasedTrackKey || "",
      activePhasedTrackKeyByChr: { ...state.assembly?.activePhasedTrackKeyByChr, [name]: path.phasedTrackKey || "" },
      activeFinalPathKeyByChr: { ...state.assembly?.activeFinalPathKeyByChr, [name]: path.phasedTrackKey || "" } } : {}) } });
  return true;
}
