import { LGZ_FULL_NAME } from "../../algorithm-names.js";
import { projectGrtSourcePositionToRect } from "./grt-result-state.js";

function normalizePositiveInteger(value) {
  const number = Number(value);
  return Number.isInteger(number) && number > 0 ? number : null;
}

function escapeFallback(value) {
  return String(value ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/\"/g, "&quot;");
}

function intervalsForEntry(plan, entry) {
  const contigId = normalizePositiveInteger(entry?.ctg?.assemblyCtgId);
  return (Array.isArray(plan?.visualIntervals) ? plan.visualIntervals : [])
    .filter((interval) => entry.matchesSourceInterval ? entry.matchesSourceInterval(interval) : interval.assemblyCtgId === contigId)
    .flatMap((interval) => entry.clipSourceInterval ? [entry.clipSourceInterval(interval)].filter(Boolean) : [interval]);
}

function renderIntervalOverlay(interval, entry, escapeHtml, resultName) {
  const firstX = projectEntryPosition(entry, interval.sourceStart, interval);
  const secondX = projectEntryPosition(entry, interval.sourceEnd, interval);
  if (!Number.isFinite(firstX) || !Number.isFinite(secondX)) return "";
  const x = Math.min(firstX, secondX);
  const ctgLength = normalizePositiveInteger(entry?.ctg?.lengthBp ?? entry?.ctg?.totalLength) || 1;
  const baseWidth = Math.max(0, Number(entry?.rect?.width) || 0) / ctgLength;
  const naturalWidth = Math.max(2, Math.abs(secondX - firstX) + baseWidth);
  const width = entry.projectSourcePosition ? Math.min(naturalWidth, Math.max(0, entry.rect.x + entry.rect.width - x)) : naturalWidth;
  const count = Math.max(1, interval.occurrences?.length || 1);
  const rangeList = (interval.occurrences || [interval])
    .map((occurrence) => `${occurrence.sourceStart}-${occurrence.sourceEnd} (${occurrence.orientation})`)
    .join("; ");
  const title = `${resultName} result · ${interval.datasetName}:${interval.contigName} · ${rangeList}`;
  const countMarkup = count > 1
    ? `<text class="grt-result-repeat-count" x="${(x + width / 2).toFixed(2)}" y="${(entry.y - 3).toFixed(2)}" text-anchor="middle">×${count}</text>`
    : "";
  return `<g class="grt-result-interval-group" data-grt-result-interval="1">
    <rect class="grt-result-interval" x="${x.toFixed(2)}" y="${entry.y.toFixed(2)}" width="${width.toFixed(2)}" height="${entry.height.toFixed(2)}" rx="3" ry="3" pointer-events="none" />
    <rect class="grt-result-hover-proxy" x="${x.toFixed(2)}" y="${entry.y.toFixed(2)}" width="${width.toFixed(2)}" height="${entry.height.toFixed(2)}" fill="transparent" pointer-events="all" data-subview-band-tooltip="${escapeFallback(title)}"></rect>
    ${countMarkup}
  </g>`;
}

function projectEntryPosition(entry, position, interval) {
  return entry.projectSourcePosition ? entry.projectSourcePosition(position, interval)
    : projectGrtSourcePositionToRect(position, interval, entry.ctg, entry.rect);
}
function buildEndpoint(endpoint, sourcePosition, entries) {
  const candidates = entries.filter((entry) => (!endpoint.localEntryKey || endpoint.localEntryKey === entry.key)
    && (entry.matchesSourceInterval ? entry.matchesSourceInterval(endpoint)
      : normalizePositiveInteger(entry?.ctg?.assemblyCtgId) === endpoint.assemblyCtgId));
  const projected = candidates.map((entry) => ({ entry, x: projectEntryPosition(entry, sourcePosition, endpoint) }))
    .filter((value) => value.x !== null && Number.isFinite(value.x));
  // Different Local View presentations containing the same point are ambiguous;
  // never pick one arbitrary copy for a structural junction.
  if (!endpoint.localEntryKey && projected.some((value) => value.entry.projectSourcePosition) && projected.length !== 1) return null;
  return projected.find((value) => value.entry.isMirror !== true) || projected[0] || null;
}

function renderJunction(junction, entries, escapeHtml, gapLabel, resultName) {
  const left = buildEndpoint(junction.left, junction.left.exitSourcePosition, entries);
  const right = buildEndpoint(junction.right, junction.right.entrySourcePosition, entries);
  if (!left || !right) return "";
  const leftEntryKey = String(left.entry?.key || "");
  const rightEntryKey = String(right.entry?.key || "");
  const endpointAttrs = `data-grt-result-junction-left-entry-key="${escapeHtml(leftEntryKey)}" data-grt-result-junction-right-entry-key="${escapeHtml(rightEntryKey)}"`;
  const sameEntry = left.entry === right.entry;
  const leftCenterY = left.entry.y + left.entry.height / 2;
  const rightCenterY = right.entry.y + right.entry.height / 2;
  const gapCaption = `${gapLabel} · ${junction.gapSizeBp} bp`;
  const title = junction.kind === "gap"
    ? `${gapLabel.replace(/\bLGZ\b/g, LGZ_FULL_NAME)} · ${junction.gapSizeBp} bp`
    : `${resultName} result · ${junction.left.datasetName}:${junction.left.contigName} → ${junction.right.datasetName}:${junction.right.contigName}`;
  const cssClass = junction.kind === "gap" ? " is-gap" : "";
  if (sameEntry) {
    const controlY = Math.max(3, left.entry.y - 24);
    const path = `M ${left.x.toFixed(2)} ${leftCenterY.toFixed(2)} Q ${((left.x + right.x) / 2).toFixed(2)} ${controlY.toFixed(2)} ${right.x.toFixed(2)} ${rightCenterY.toFixed(2)}`;
    const label = junction.kind === "gap"
      ? `<text class="grt-result-gap-label" x="${((left.x + right.x) / 2).toFixed(2)}" y="${Math.max(10, controlY - 2).toFixed(2)}" text-anchor="middle">${escapeHtml(gapCaption)}</text>`
      : "";
    return `<g class="grt-result-junction-group${cssClass}" data-grt-result-junction="${junction.kind}" ${endpointAttrs}>
      <path class="grt-result-junction${cssClass}" d="${path}" pointer-events="none" />
      <path class="grt-result-hover-proxy" d="${path}" fill="none" stroke="transparent" stroke-width="8" pointer-events="stroke" data-subview-band-tooltip="${escapeFallback(title)}"></path>
      ${label}
    </g>`;
  }
  const fromTop = leftCenterY <= rightCenterY;
  const y1 = fromTop ? left.entry.y + left.entry.height : left.entry.y;
  const y2 = fromTop ? right.entry.y : right.entry.y + right.entry.height;
  // Same-lane junctions used to place the caption inside the CTG bar.
  const labelY = Math.abs(leftCenterY - rightCenterY) < 1
    ? Math.max(10, Math.min(left.entry.y, right.entry.y) - 8)
    : (y1 + y2) / 2 - 4;
  const label = junction.kind === "gap"
    ? `<text class="grt-result-gap-label" data-grt-result-junction-label="1" x="${((left.x + right.x) / 2).toFixed(2)}" y="${labelY.toFixed(2)}" text-anchor="middle">${escapeHtml(gapCaption)}</text>`
    : "";
  return `<g class="grt-result-junction-group${cssClass}" data-grt-result-junction="${junction.kind}" ${endpointAttrs}>
    <line class="grt-result-junction${cssClass}" data-grt-result-junction-line="1" x1="${left.x.toFixed(2)}" y1="${y1.toFixed(2)}" x2="${right.x.toFixed(2)}" y2="${y2.toFixed(2)}" pointer-events="none" />
    <line class="grt-result-hover-proxy" data-grt-result-junction-line="1" x1="${left.x.toFixed(2)}" y1="${y1.toFixed(2)}" x2="${right.x.toFixed(2)}" y2="${y2.toFixed(2)}" stroke="transparent" stroke-width="8" pointer-events="stroke" data-subview-band-tooltip="${escapeFallback(title)}"></line>
    ${label}
  </g>`;
}

function renderDisplayEvidence(evidence, entries, escapeHtml, resultName) {
  const source = evidence?.source;
  const target = evidence?.target;
  if (!source || !target) return "";
  const sourceFirstPosition = source.orientation === "-" ? source.end : source.start;
  const sourceSecondPosition = source.orientation === "-" ? source.start : source.end;
  const targetFirstPosition = target.orientation === "-" ? target.end : target.start;
  const targetSecondPosition = target.orientation === "-" ? target.start : target.end;
  const sourceFirst = buildEndpoint(source, sourceFirstPosition, entries);
  const sourceSecond = buildEndpoint(source, sourceSecondPosition, entries);
  const targetFirst = buildEndpoint(target, targetFirstPosition, entries);
  const targetSecond = buildEndpoint(target, targetSecondPosition, entries);
  if (!sourceFirst || !sourceSecond || !targetFirst || !targetSecond) return "";
  if (sourceFirst.entry === targetFirst.entry) return "";
  const sourceAbove = sourceFirst.entry.y <= targetFirst.entry.y;
  const sourceY = sourceAbove
    ? sourceFirst.entry.y + sourceFirst.entry.height
    : sourceFirst.entry.y;
  const targetY = sourceAbove
    ? targetFirst.entry.y
    : targetFirst.entry.y + targetFirst.entry.height;
  const tool = String(evidence.tool || "").toLowerCase();
  const association = String(evidence.association || "").toLowerCase();
  const roleLabel = String(evidence.role || "").replaceAll("_", " ");
  const identity = Number(evidence.identity);
  const identityText = Number.isFinite(identity) ? `${(identity * 100).toFixed(2)}%` : "—";
  const associationText = association === "supporting_precursor"
    ? " · structural precursor"
    : "";
  const title = `${resultName} local evidence · ${tool === "mummer" ? "MUMmer" : "minimap2"} · ${roleLabel} · identity ${identityText}${associationText}${evidence.projectionApproximate ? " · approximate projection" : ""}`;
  const points = [
    `${sourceFirst.x.toFixed(2)},${sourceY.toFixed(2)}`,
    `${sourceSecond.x.toFixed(2)},${sourceY.toFixed(2)}`,
    `${targetSecond.x.toFixed(2)},${targetY.toFixed(2)}`,
    `${targetFirst.x.toFixed(2)},${targetY.toFixed(2)}`,
  ].join(" ");
  const classNames = [
    "grt-display-evidence-band",
    tool === "mummer" ? "is-mummer" : "is-minimap2",
    association === "supporting_precursor" ? "is-supporting-precursor" : "",
  ].filter(Boolean).join(" ");
  const sourceEntryKey = String(sourceFirst.entry?.key || "");
  const targetEntryKey = String(targetFirst.entry?.key || "");
  return `<polygon class="${classNames}" points="${points}" pointer-events="visibleFill" data-grt-display-evidence="${escapeHtml(evidence.evidenceId || "")}" data-grt-display-evidence-source-entry-key="${escapeHtml(sourceEntryKey)}" data-grt-display-evidence-target-entry-key="${escapeHtml(targetEntryKey)}" data-subview-band-tooltip="${escapeFallback(title)}"></polygon>`;
}

// Mark a patch at its real flanking source boundaries. Its sequence is not
// a Main/Local contig, so it has neither a projected width nor a copyable link.
function appendAdditionMarkers(plan, entries, overlaysByKey) {
  if (!plan?.additions?.length) return;
  const byOrder = new Map(plan.intervals.map((interval) => [interval.pathOrder, interval]));
  for (const { pathOrder, kind, tool, length } of plan.additions) {
    const title = escapeFallback(`CGAT Auto · ${tool} · +${length} bp`);
    for (const direction of [-1, 1]) {
      const interval = byOrder.get(pathOrder + direction);
      if (!interval) continue;
      const position = direction < 0 ? interval.exitSourcePosition : interval.entrySourcePosition;
      const point = buildEndpoint(interval, position, entries);
      if (!point) continue;
      const { key, y, height } = point.entry;
      const marker = `<circle data-grt-auto-addition="${kind}" cx="${point.x.toFixed(2)}" cy="${(y + height / 2).toFixed(2)}" r="4"
        fill="var(--grt-result-stroke, #047857)" stroke="var(--surface-panel, white)" stroke-width="1.5"
        pointer-events="all" data-subview-band-tooltip="${title}" />`;
      overlaysByKey.set(key, overlaysByKey.get(key) + marker);
    }
  }
}

export function buildGrtResultScene({
  plan,
  entries = [],
  maskVisibleCtgs = false,
  layers = {},
  escapeHtml = escapeFallback,
  gapLabel = "LGZ gap",
  resultName = LGZ_FULL_NAME,
} = {}) {
  const allEntries = Array.isArray(entries) ? entries : [];
  const resultPathVisible = layers?.resultPath !== false;
  const alignmentEvidenceVisible = layers?.alignmentEvidence !== false;
  const visibleEntries = allEntries.filter(
    (entry) => intervalsForEntry(plan, entry).length > 0,
  );
  const evidenceName = resultName === "CGAT Auto" ? LGZ_FULL_NAME : resultName;
  const evidenceMarkup = alignmentEvidenceVisible
    ? (Array.isArray(plan?.displayEvidence) ? plan.displayEvidence : [])
      .map((evidence) => renderDisplayEvidence(evidence, allEntries, escapeHtml, evidenceName))
      .join("")
    : "";
  if ((!resultPathVisible || !visibleEntries.length) && !evidenceMarkup) {
    return {
      hasVisibleResult: false,
      hasVisibleJunction: false,
      overlaysByKey: new Map(),
      junctionMarkup: "",
      evidenceMarkup: "",
    };
  }
  const overlaysByKey = new Map();
  if (resultPathVisible) {
    visibleEntries.forEach((entry) => {
      const maskMarkup = maskVisibleCtgs
        ? `<rect class="grt-result-mask" x="${entry.rect.x.toFixed(2)}" y="${entry.y.toFixed(2)}" width="${entry.rect.width.toFixed(2)}" height="${entry.height.toFixed(2)}" rx="3" ry="3" pointer-events="none" />`
        : "";
      const intervalsMarkup = intervalsForEntry(plan, entry)
        .map((interval) => renderIntervalOverlay(interval, entry, escapeHtml, resultName))
        .join("");
      overlaysByKey.set(entry.key, `${maskMarkup}${intervalsMarkup}`);
    });
    appendAdditionMarkers(plan, visibleEntries, overlaysByKey);
  }
  const junctionMarkup = resultPathVisible
    ? (Array.isArray(plan?.junctions) ? plan.junctions : [])
      .map((junction) => renderJunction(junction, visibleEntries, escapeHtml, gapLabel, resultName))
      .join("")
    : "";
  return {
    hasVisibleResult: true,
    hasVisibleJunction: Boolean(junctionMarkup),
    evidenceMarkup,
    overlaysByKey,
    junctionMarkup,
  };
}

// Keep one stable container per overlay in the DOM, whether the precomputed
// result is shown or hidden. Toggling the LGZ switch then patches these layers
// in place instead of rebuilding the panel (which drops the current scroll).
export function renderGrtResultOverlayGroup({
  entryKey = "",
  layer = "",
  markup = "",
  escapeAttr = escapeFallback,
} = {}) {
  const normalizedKey = String(entryKey || "").trim();
  const normalizedLayer = String(layer || "").trim();
  const attribute = normalizedKey
    ? ` data-grt-result-overlay-key="${escapeAttr(normalizedKey)}"`
    : ` data-grt-result-overlay-layer="${escapeAttr(normalizedLayer)}"`;
  return `<g class="grt-result-overlay"${attribute}>${markup}</g>`;
}
