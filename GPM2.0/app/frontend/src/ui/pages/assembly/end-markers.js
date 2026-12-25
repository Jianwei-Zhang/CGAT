import { normalizePositiveInt } from "./track-prefs.js";
import { isDisplayableTelomereMark, markerBarRect } from "./end-marker-projection.js";

function resolveTelomereRuleClass(ruleId) {
  const text = String(ruleId || "");
  let hash = 0;
  for (let index = 0; index < text.length; index += 1) {
    hash = ((hash * 31) + text.charCodeAt(index)) % 9973;
  }
  return `is-rule-${(Math.abs(hash) % 6) + 1}`;
}

function markGeometry(mark, ctg, rect, flipped) {
  const start = normalizePositiveInt(mark.ctgStart ?? mark.ctg_start ?? mark.startBp ?? mark.start_bp);
  const end = normalizePositiveInt(mark.ctgEnd ?? mark.ctg_end ?? mark.endBp ?? mark.end_bp);
  const length = normalizePositiveInt(ctg.lengthBp ?? ctg.totalLength);
  if (!length || !start || !end || end < start || start > length || !(rect.width > 0)) return null;
  const high = Math.min(end, length);
  const interval = flipped ? { start: length - high, end: length - start + 1 } : { start: start - 1, end: high };
  return { ctgStart: start, ctgEnd: high, ink: markerBarRect(interval, length, rect, 6) };
}

function annotationProvenanceTooltip(mark) {
  try {
    const entries = JSON.parse(mark?.provenanceJson ?? mark?.provenance_json ?? "[]");
    if (!Array.isArray(entries)) return [];
    return entries.map((entry) => [entry.source, entry.id, entry.note].filter(Boolean).join(": "));
  } catch {
    return [];
  }
}

export function buildTelomereMarkerTooltip(mark, { ctgStart = null, ctgEnd = null } = {}) {
  const ruleId = String(mark?.ruleId ?? mark?.rule_id ?? "");
  const motif = String(mark?.motif ?? "");
  const strand = String(mark?.strand ?? "");
  const repeatCount = normalizePositiveInt(mark?.repeatCount ?? mark?.repeat_count) ?? "";
  return [
    motif || ruleId || "tel",
    repeatCount ? `repeat=${repeatCount}` : "",
    ctgStart && ctgEnd ? `range=${ctgStart}-${ctgEnd}` : "",
    strand ? `strand=${strand}` : "",
    ...annotationProvenanceTooltip(mark),
  ].filter(Boolean).join("|");
}

export function buildCentromereMarkerTooltip(mark, { ctgStart = null, ctgEnd = null, i18n = null } = {}) {
  const cenId = String(mark?.cenId ?? mark?.cen_id ?? "cen");
  const queryName = String(mark?.queryName ?? mark?.query_name ?? "");
  const strand = String(mark?.strand ?? "");
  const identityValue = Number(mark?.identity);
  const identity = Number.isFinite(identityValue) ? String(identityValue) : String(mark?.identity ?? "");
  const evidence = annotationProvenanceTooltip(mark);
  return [
    i18n?.trackControls?.centromereMarkers || "Cen",
    evidence.length ? "" : queryName || cenId || "cen",
    ctgStart && ctgEnd ? `range=${ctgStart}-${ctgEnd}` : "",
    identity ? `identity=${identity}` : "",
    strand ? `strand=${strand}` : "",
    ...evidence,
  ].filter(Boolean).join("|");
}

export function renderTelomereMarkersForTrackCtg({ ctg, rect, y, barHeight, flipped = false, escapeHtml, escapeAttr }) {
  if (!Array.isArray(ctg?.telomereMarks) || ctg.telomereMarks.length === 0) {
    return "";
  }
  const ctgLength = normalizePositiveInt(ctg.lengthBp ?? ctg.totalLength) || 0;
  return ctg.telomereMarks
    .filter((mark) => isDisplayableTelomereMark(mark, ctgLength))
    .map((mark) => {
      const geometry = markGeometry(mark, ctg, rect, flipped);
      if (!geometry) return "";
      const { ctgStart, ctgEnd, ink: visibleMarkerRect } = geometry;
      const ruleId = String(mark?.ruleId ?? mark?.rule_id ?? "");
      const motif = String(mark?.motif ?? "");
      const strand = String(mark?.strand ?? "");
      const tooltip = buildTelomereMarkerTooltip(mark, { ctgStart, ctgEnd });
      return `<rect
            class="track-telomere-marker ${resolveTelomereRuleClass(ruleId)}"
            data-telomere-marker="1"
            data-telomere-rule-id="${escapeAttr(ruleId)}"
            data-telomere-motif="${escapeAttr(motif)}"
            data-telomere-contig-id="${escapeAttr(String(ctg.assemblyCtgId ?? ""))}"
            data-telomere-ctg-start="${escapeAttr(String(ctgStart ?? ""))}"
            data-telomere-ctg-end="${escapeAttr(String(ctgEnd ?? ""))}"
            data-telomere-strand="${escapeAttr(strand)}"
            x="${visibleMarkerRect.x.toFixed(2)}"
            y="${(y + 1).toFixed(2)}"
            width="${visibleMarkerRect.width.toFixed(2)}"
            height="${Math.max(1, barHeight - 2)}"
            rx="1.5"
            ry="1.5"
          ><desc data-app-tooltip-source>${escapeHtml(tooltip)}</desc></rect>`;
    })
    .filter(Boolean)
    .join("");
}

export function renderCentromereMarkersForTrackCtg({ ctg, rect, y, barHeight, flipped = false, escapeHtml, escapeAttr, i18n }) {
  if (
    !Array.isArray(ctg?.centromereMarks)
    || ctg.centromereMarks.length === 0
  ) {
    return "";
  }
  return ctg.centromereMarks
    .map((mark) => {
      const geometry = markGeometry(mark, ctg, rect, flipped);
      if (!geometry) return "";
      const { ctgStart, ctgEnd, ink: visibleMarkerRect } = geometry;
      const cenId = String(mark?.cenId ?? mark?.cen_id ?? "cen");
      const queryName = String(mark?.queryName ?? mark?.query_name ?? "");
      const strand = String(mark?.strand ?? "");
      const tooltip = buildCentromereMarkerTooltip(mark, { ctgStart, ctgEnd, i18n });
      return `<rect
            class="track-centromere-marker"
            data-centromere-marker="1"
            data-centromere-cen-id="${escapeAttr(cenId)}"
            data-centromere-query-name="${escapeAttr(queryName)}"
            data-centromere-contig-id="${escapeAttr(String(ctg.assemblyCtgId ?? ""))}"
            data-centromere-ctg-start="${escapeAttr(String(ctgStart ?? ""))}"
            data-centromere-ctg-end="${escapeAttr(String(ctgEnd ?? ""))}"
            data-centromere-strand="${escapeAttr(strand)}"
            x="${visibleMarkerRect.x.toFixed(2)}"
            y="${(y + 1).toFixed(2)}"
            width="${visibleMarkerRect.width.toFixed(2)}"
            height="${Math.max(1, barHeight - 2)}"
            rx="1.5"
            ry="1.5"
          ><desc data-app-tooltip-source>${escapeHtml(tooltip)}</desc></rect>`;
    })
    .filter(Boolean)
    .join("");
}
export function renderEndMarkers(options) {
  return renderTelomereMarkersForTrackCtg(options) + renderCentromereMarkersForTrackCtg(options);
}
