import { normalizeTrackDragOffsets } from "./selection-state.js";

// These instances are appended after imported member_order has been assigned.
// Do not infer them from names, order gaps or an ordinary co-assignment.
const EXTRA_PLACEMENTS = new Set(["cross_chr_grt_usage", "grt_promoted", "refinement"]);

function hasTargetAnchor(ctg, chrLength) {
  // Main View supplies hits for the selected chromosome only. ctgStart is
  // already in display orientation, including for reverse source instances.
  const orient = ctg.orient ?? ctg.refOrient;
  return (orient === "+" || orient === "-") && Array.isArray(ctg.hits) && ctg.hits.some((hit) =>
    hit && !hit.referenceProjectionApproximate && hit.strand === orient
    && hit.ctgStart >= 1 && hit.ctgStart <= hit.ctgEnd && hit.ctgEnd <= ctg.totalLength
    && hit.refStart >= 1 && hit.refStart <= hit.refEnd && hit.refEnd <= chrLength
    && hit.refStart - hit.ctgStart + 1 === ctg.anchorStart);
}

export function layoutMainTrack(packed, assembly, role) {
  if (!assembly || !packed.length) return packed;
  // Check the full row so length filtering cannot turn automatic placement
  // on/off, or hide the manual member that protects a curated order.
  const source = role === "primary" ? assembly.chrCtgs : assembly.supportChrCtgs;
  const rows = source || packed;
  const chrLength = assembly.chromosomes?.find((chr) => chr.chrName === assembly.selectedChrName)?.chrLength;
  if (!(chrLength > 0) || !rows.some((ctg) => EXTRA_PLACEMENTS.has(ctg.placementMode))) return packed;
  // Phased items follow the primary rectangles but have their own manual order.
  if (role === "primary" && assembly.phasedChrTracks?.some((track) => track.items?.length)) return packed;

  const offsets = normalizeTrackDragOffsets(assembly.trackDragOffsets).filter((item) =>
    item.trackRole === role && (role !== "support" || !item.datasetId || item.datasetId === Number(assembly.supportDatasetId)));
  const byId = new Map(offsets.map((item) => [item.assemblyCtgId, item]));
  for (const ctg of rows) {
    const saved = byId.get(ctg.assemblyCtgId);
    if (saved && !saved.referenceAnchorBp) return packed;
    if (ctg.assignedChrName !== assembly.selectedChrName || ctg.sourceFragment
      || !Number.isSafeInteger(ctg.anchorStart) || ctg.anchorStart <= 0 || ctg.anchorStart > chrLength) return packed;
    if (ctg.placementMode !== "auto"
      && !(EXTRA_PLACEMENTS.has(ctg.placementMode) && hasTargetAnchor(ctg, chrLength))) return packed;
  }

  return packed.map((ctg) => {
    const referenceAnchorBp = byId.get(ctg.assemblyCtgId)?.referenceAnchorBp ?? ctg.anchorStart;
    const startBp = referenceAnchorBp - 1;
    return { ...ctg, referenceAnchorBp, startBp, endBp: startBp + ctg.lengthBp - 1 };
  }).sort((a, b) => a.startBp - b.startBp);
}
