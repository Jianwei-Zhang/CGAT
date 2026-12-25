// Shared telomere display guards (aligned with Server tel_scan / App Rust end_marks):
// only tandem tracts >= 100 bp located within 50 kb of a contig/chromosome end are shown.
export const TELOMERE_MIN_BP = 100;
export const TELOMERE_TERMINAL_WINDOW_BP = 50_000;
export const TELOMERE_CHROMOSOME_END_MAX_MARGIN_BP = 1_000_000;
export const TELOMERE_CHROMOSOME_END_RATIO = 0.05;

export function telomereMarkMeetsMinLength(mark) {
  const repeatCount = Number(mark?.repeatCount ?? mark?.repeat_count);
  const motif = String(mark?.motif ?? "").trim();
  if (Number.isFinite(repeatCount) && repeatCount > 0 && motif.length > 0) {
    return repeatCount * motif.length >= TELOMERE_MIN_BP;
  }
  return true;
}

export function isDisplayableTelomereMark(mark, contigLengthBp = 0, { useSourceCoords = false } = {}) {
  if (!telomereMarkMeetsMinLength(mark)) return false;
  const length = Number(contigLengthBp);
  if (!Number.isSafeInteger(length) || length <= 0) return true;
  const start = Number(
    useSourceCoords
      ? (mark?.startBp ?? mark?.start_bp ?? mark?.ctgStart ?? mark?.ctg_start)
      : (mark?.ctgStart ?? mark?.ctg_start ?? mark?.startBp ?? mark?.start_bp),
  );
  const end = Number(
    useSourceCoords
      ? (mark?.endBp ?? mark?.end_bp ?? mark?.ctgEnd ?? mark?.ctg_end)
      : (mark?.ctgEnd ?? mark?.ctg_end ?? mark?.endBp ?? mark?.end_bp),
  );
  if (!Number.isSafeInteger(start) || !Number.isSafeInteger(end) || start <= 0 || end < start) {
    return true;
  }
  const clampedEnd = Math.min(end, length);
  return start <= TELOMERE_TERMINAL_WINDOW_BP || (length - clampedEnd) < TELOMERE_TERMINAL_WINDOW_BP;
}

export function chromosomeEndMarginBp(chrSpanBp) {
  const span = Math.max(1, Number(chrSpanBp) || 1);
  return Math.min(
    TELOMERE_CHROMOSOME_END_MAX_MARGIN_BP,
    Math.max(TELOMERE_TERMINAL_WINDOW_BP, Math.round(span * TELOMERE_CHROMOSOME_END_RATIO)),
  );
}

export function filterTerminalMarksOnSpan(
  marks,
  offsetBp,
  totalLengthBp,
  windowBp = TELOMERE_TERMINAL_WINDOW_BP,
) {
  if (!Array.isArray(marks) || marks.length === 0) return [];
  const total = Number(totalLengthBp);
  const offset = Number(offsetBp);
  const windowSize = Number(windowBp);
  if (!Number.isFinite(total) || total <= 0 || !Number.isFinite(offset) || !Number.isFinite(windowSize) || windowSize <= 0) {
    return marks;
  }
  return marks.filter((mark) => {
    if (mark?.kind !== "tel") return true;
    const start = offset + Number(mark.start);
    const end = offset + Number(mark.end);
    if (!Number.isFinite(start) || !Number.isFinite(end)) return false;
    return start < windowSize || (total - end) < windowSize;
  });
}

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
  const ctgLen = Number(length) || Number(ctg.totalLength ?? ctg.lengthBp) || 0;
  return Array.from(marks(ctg), (m) => {
    if (m.kind === "tel" && !isDisplayableTelomereMark(m, ctgLen)) return null;
    return project(m.kind, m.ctgStart, m.ctgEnd, 1, length, reverse);
  }).filter(Boolean);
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
      const ctgLen = original && ctg.sourceFragment ? 0 : (Number(ctg.totalLength ?? ctg.lengthBp) || 0);
      for (const m of marks(ctg)) {
        if (m.kind === "tel" && !isDisplayableTelomereMark(m, ctgLen, { useSourceCoords: original })) continue;
        const part = project(m.kind, original ? m.startBp : m.ctgStart,
          original ? m.endBp : m.ctgEnd, low, high, reverse);
        if (part) result.set(`${part.kind}:${part.start}:${part.end}`, part);
      }
    }
    return [...result.values()];
  };
}

export const DEFAULT_END_MARKER_MIN_WIDTH_PX = 6;
export const markerFields = { cen: "showCentromeres", tel: "showTelomeres" };
export const markerColors = { tel: "#b84323", cen: "#0b62a4" };
export function markerVisibilityAttrs(prefs) {
  return `data-show-centromeres="${prefs?.showCentromeres !== false}" data-show-telomeres="${prefs?.showTelomeres !== false}"`;
}
export function markerCheckboxes(prefs, labels, escape) {
  return Object.entries(markerFields).map(([kind, field]) => {
    const fullLabel = kind === "tel" ? labels?.telomereMarkers || "Tel" : labels?.centromereMarkers || "Cen";
    const shortLabel = kind === "tel" ? "Tel" : "Cen";
    const checked = prefs?.[field] !== false;
    return `<label class="end-marker-pill is-${kind}${checked ? " is-active" : ""}" data-end-marker-kind="${kind}" data-app-tooltip="${escape(fullLabel)}" aria-label="${escape(fullLabel)}"><input type="checkbox" class="end-marker-pill-input" data-track-marker-visibility="${field}" ${checked ? "checked" : ""}><span class="end-marker-pill-dot" aria-hidden="true"></span><span class="end-marker-pill-text">${shortLabel}</span></label>`;
  }).join("");
}

export function renderPreviewMarkerToggleButtons(prefs, labels, escape) {
  return Object.entries(markerFields).map(([kind, field]) => {
    const fullLabel = kind === "tel" ? labels?.telomereMarkers || "Tel" : labels?.centromereMarkers || "Cen";
    const shortLabel = kind === "tel" ? "Tel" : "Cen";
    const active = prefs?.[field] !== false;
    return `<button type="button" class="end-marker-pill is-${kind}${active ? " is-active" : ""}" data-end-marker-kind="${kind}" data-preview-marker-toggle="${field}" aria-pressed="${active}" data-app-tooltip="${escape(fullLabel)}" aria-label="${escape(fullLabel)}"><span class="end-marker-pill-dot" aria-hidden="true"></span><span class="end-marker-pill-text">${shortLabel}</span></button>`;
  }).join("");
}

// Minimum ink width is bounded by the containing bar (even for one-base parts),
// matching Main View's inspectable 6px floor across Preview and Final Path.
export function markerBarRect(mark, length, rect, minWidth = DEFAULT_END_MARKER_MIN_WIDTH_PX) {
  const width = Math.min(rect.width, Math.max(minWidth, (mark.end - mark.start) / length * rect.width));
  const center = (mark.start + mark.end) / (2 * length) * rect.width;
  return { x: rect.x + Math.max(0, Math.min(rect.width - width, center - width / 2)), width };
}
