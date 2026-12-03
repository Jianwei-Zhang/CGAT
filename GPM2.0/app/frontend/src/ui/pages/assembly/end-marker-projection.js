// DB intervals are 1-based inclusive. Display bars use 0-based, half-open
// offsets; intersect before reflecting, so a discarded mark never hugs an edge.
function project(kind, start, end, low, high, reverse) {
  if (kind !== "tel" && kind !== "cen") return null;
  if (![start, end, low, high].every(n => Number.isSafeInteger(n) && n > 0)) return null;
  const a = Math.max(start, low), b = Math.min(end, high);
  if (b < a) return null;
  return { kind, start: reverse ? high - b : a - low, end: reverse ? high - a + 1 : b - low + 1 };
}

function* marks(ctg) {
  if (ctg.previewMarks) { yield* ctg.previewMarks; return; }
  for (const [kind, rows] of [["tel", ctg.telomereMarks], ["cen", ctg.centromereMarks]]) {
    for (const row of rows || []) yield { ...row, kind };
  }
}

export function sourceBarMarks(ctg, length, reverse) {
  if (!(ctg.previewMarks?.length || ctg.telomereMarks?.length || ctg.centromereMarks?.length)) return [];
  return Array.from(marks(ctg), m => project(m.kind, m.ctgStart, m.ctgEnd, 1, length, reverse)).filter(Boolean);
}

const sourceKey = (dataset, name) => JSON.stringify([dataset, name]);
export function createSegmentMarkerProjector(ctgs = []) {
  const byId = new Map(), bySource = new Map();
  for (const ctg of ctgs) {
    if (!(ctg.previewMarks?.length || ctg.telomereMarks?.length || ctg.centromereMarks?.length)) continue;
    if (ctg.assemblyCtgId && !byId.has(ctg.assemblyCtgId)) byId.set(ctg.assemblyCtgId, ctg);
    if (!ctg.datasetName) continue;
    for (const name of new Set([ctg.originId, ctg.name].filter(Boolean))) {
      const key = sourceKey(ctg.datasetName, name);
      if (!bySource.has(key)) bySource.set(key, []);
      bySource.get(key).push(ctg);
    }
  }
  return (segment, displayOrient) => {
    if (segment.type !== "ctg" || segment.sourceKind === "ref_segment") return [];
    const { start, end, source } = segment;
    const low = Math.min(start, end), high = Math.max(start, end);
    const reverse = displayOrient ? displayOrient === "-" : start > end || segment.orient === "-";
    const result = new Map();
    if (segment.sourceKind === "refinement_patch" || segment.grtKind === "patch") {
      // Operation provenance identifies a terminal extension, not a repeat span.
      // Mark the retained endpoint only, never the whole patch or a generic gap fill.
      const op = segment.refinement?.operation;
      const bp = op === "prepend_tel" ? 1 : op === "append_tel" ? segment.overallLen : null;
      const endpoint = project("tel", bp, bp, low, high, reverse);
      if (endpoint) result.set(`tel:${endpoint.start}:${endpoint.end}`, endpoint);
    }
    const id = segment.splitFragmentCtgId || segment.assemblyCtgId;
    const original = Boolean(source?.dataset && source?.contig) || !id;
    const matches = original ? bySource.get(sourceKey(source?.dataset || segment.datasetName,
      source?.contig || segment.originId || segment.ctgName)) : [byId.get(id)];
    for (const ctg of matches || []) {
      if (!ctg) continue;
      for (const m of marks(ctg)) {
        const part = project(m.kind, original ? m.startBp : m.ctgStart,
          original ? m.endBp : m.ctgEnd, low, high, reverse);
        if (part) result.set(`${part.kind}:${part.start}:${part.end}`, part);
      }
    }
    return [...result.values()];
  };
}

export const markerFields = { tel: "showTelomeres", cen: "showCentromeres" };
export const markerColors = { tel: "#b33f4a", cen: "#0f766e" };
export function markerVisibilityAttrs(prefs) {
  return `data-show-telomeres="${prefs?.showTelomeres !== false}" data-show-centromeres="${prefs?.showCentromeres !== false}"`;
}
export function markerCheckboxes(prefs, labels, escape) {
  return Object.entries(markerFields).map(([kind, field]) => {
    const label = kind === "tel" ? labels?.telomereMarkers || "Tel" : labels?.centromereMarkers || "Cen";
    return `<label><input type="checkbox" data-track-marker-visibility="${field}" ${prefs?.[field] !== false ? "checked" : ""}>${escape(label)}</label>`;
  }).join("");
}

// Minimum ink width is bounded by the containing bar (even for one-base parts).
export function markerBarRect(mark, length, rect, minWidth = 2) {
  const width = Math.min(rect.width, Math.max(minWidth, (mark.end - mark.start) / length * rect.width));
  const center = (mark.start + mark.end) / (2 * length) * rect.width;
  return { x: rect.x + Math.max(0, Math.min(rect.width - width, center - width / 2)), width };
}
