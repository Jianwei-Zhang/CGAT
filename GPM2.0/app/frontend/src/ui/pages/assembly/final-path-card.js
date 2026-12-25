import { registerFinalPathDenseScene } from "./final-path-dense-hit-runtime.js";
import { createSegmentMarkerProjector, filterTerminalMarksOnSpan, isDisplayableTelomereMark, markerBarRect, markerCheckboxes, markerColors, markerVisibilityAttrs } from "./end-marker-projection.js";
import { buildCentromereMarkerTooltip, buildTelomereMarkerTooltip } from "./end-markers.js";
import { buildFinalPathTooltip, describeFinalPathRefinement } from "./final-path-presentation.js";
import { contigDatasetSlotAttr, createDatasetColorCatalog } from "./contig-colors.js";
import { FINAL_PATH_SEGMENT_MIN_WIDTH_PX, resolveFinalPathVisualLayouts } from "./final-path-visual-layout.js";
import { renderViewTickControl } from "./view-navigation-ui.js";
import { renderTrackIdentity, resolveTrackRoleTooltips } from "./track-identity.js";
import {
  buildFinalPathReferenceBands,
  buildFinalPathReferenceRenderShapes,
  normalizeFinalPathReferenceMembers,
} from "./final-path-reference.js";
import { estimateGraphTextWidth, getGraphFontSize } from "../../../services/app-settings.js";
import {
  DEFAULT_MAX_TICK_COUNT,
  DEFAULT_MIN_TICK_UNIT_KB,
  MAX_TICK_COUNT_OPTIONS,
  MIN_TICK_UNIT_KB_OPTIONS,
  normalizePositiveInt,
  resolveTickBpFromScale,
  resolveTrackInnerWidthFromScale,
  resolveTrackPrefs,
} from "./track-prefs.js";
import {
  isFinalPathCtgSegment,
  isFinalPathGapSegment,
  isFinalPathRefSegment,
  normalizeFinalPathViewMode,
  resolveFinalPathSegmentDisplayName,
  resolveFinalPathSegmentLengthBp,
  resolveFinalPathTotalLengthBp,
} from "./final-path-state.js";
import { buildFinalPathLogModel, canUseFinalPathLog } from "./final-path-log-state.js";
import { formatFinalPathHistoryActionLabel } from "./final-path-history-state.js";
import { formatIntegerEnUs } from "./number-format.js";

function normalizeViewMode(viewMode) {
  return normalizeFinalPathViewMode(viewMode);
}

function normalizeString(value) {
  return String(value || "").trim();
}

function resolveFinalPathDisplayCtgName(segment) {
  return resolveFinalPathSegmentDisplayName(segment);
}

function stripFinalPathCtgAssignmentSuffix(name) {
  const text = String(name || "").trim();
  const atIndex = text.lastIndexOf("@");
  if (atIndex <= 0 || atIndex >= text.length - 1) {
    return text;
  }
  const suffix = text.slice(atIndex + 1);
  if (!suffix || /\s/.test(suffix)) {
    return text;
  }
  return text.slice(0, atIndex);
}

function resolveFinalPathVisibleCtgName(segment) {
  if (isFinalPathGapSegment(segment) || isFinalPathRefSegment(segment)) {
    return resolveFinalPathDisplayCtgName(segment);
  }
  return stripFinalPathCtgAssignmentSuffix(resolveFinalPathDisplayCtgName(segment));
}

function buildFinalPathTableRowMetrics(segments) {
  let chrCursor = 1;
  return (Array.isArray(segments) ? segments : []).map((segment) => {
    const segmentLength = Math.max(0, resolveFinalPathSegmentLengthBp(segment));
    const chrStart = segmentLength > 0 ? chrCursor : null;
    const chrEnd = segmentLength > 0 ? (chrCursor + segmentLength - 1) : null;
    if (segmentLength > 0) {
      chrCursor = chrEnd + 1;
    }
    return {
      chrStart,
      chrEnd,
    };
  });
}

function resolveFinalPathSegmentOrient(segment) {
  if (!isFinalPathCtgSegment(segment)) {
    return "";
  }
  const start = Number(segment?.start);
  const end = Number(segment?.end);
  if (!Number.isFinite(start) || !Number.isFinite(end) || start <= 0 || end <= 0) {
    return "";
  }
  return start > end ? "-" : "+";
}

function resolveFinalPathGraphLabelText(segment) {
  const displayCtgName = resolveFinalPathVisibleCtgName(segment);
  const orient = resolveFinalPathSegmentOrient(segment);
  if (!displayCtgName || !orient) {
    return displayCtgName;
  }
  return `${displayCtgName} (${orient})`;
}

function normalizeFinalPathSegments(finalPathEntry) {
  const segments = Array.isArray(finalPathEntry?.segments) ? finalPathEntry.segments : [];
  return segments
    .map((segment, index) => ({
      ...segment,
      segmentId: normalizeString(segment?.segmentId) || `seg-${index + 1}`,
    }));
}

const FINAL_PATH_LABEL_COLUMN_WIDTH_PX = 136;
const FINAL_PATH_GRAPH_VIEWPORT_PX = 1200;
const FINAL_PATH_GRAPH_HEIGHT = 154;
const FINAL_PATH_GRAPH_RULER_Y = 24;
const FINAL_PATH_GRAPH_TICK_Y1 = 28;
const FINAL_PATH_GRAPH_TICK_Y2 = 86;
const FINAL_PATH_GRAPH_BAR_Y = 70;
const FINAL_PATH_GRAPH_BAR_HEIGHT = 14;
const FINAL_PATH_GRAPH_TEXT_OFFSET_Y = 11;
const FINAL_PATH_GRAPH_BAR_RADIUS = 4;
const FINAL_PATH_DUAL_GRAPH_HEIGHT = 216;
const FINAL_PATH_DUAL_REF_BAR_Y = 46;
const FINAL_PATH_DUAL_REF_BAR_HEIGHT = 14;
const FINAL_PATH_DUAL_RIBBON_TOP_Y = 60;
const FINAL_PATH_DUAL_BAR_Y = 132;
const FINAL_PATH_DUAL_TICK_Y2 = 148;
const FINAL_PATH_GAP_LABEL_TEXT = "GAP";
const TRACK_EDGE_LABEL_PADDING = 16;

function formatRulerTickLabel(value) {
  const numeric = Number(value || 0);
  if (!Number.isFinite(numeric)) {
    return "0";
  }
  if (numeric >= 1_000_000 && numeric % 1_000_000 === 0) {
    return `${(numeric / 1_000_000).toLocaleString("en-US")}M`;
  }
  if (numeric >= 1_000) {
    const kbValue = Math.round((numeric / 1_000) * 10) / 10;
    return `${kbValue.toLocaleString("en-US", { minimumFractionDigits: 0, maximumFractionDigits: 1 })}k`;
  }
  return numeric.toLocaleString("en-US");
}

function estimateTrackTickLabelWidth(labelText) {
  const text = String(labelText || "");
  return estimateGraphTextWidth(text, 7);
}

function estimateTrackCtgLabelWidth(labelText) {
  const text = String(labelText || "");
  return estimateGraphTextWidth(text);
}

function resolveFinalPathCtgLabelPlacement({ labelText, barX, barWidth, barY, textOffsetY }) {
  return resolveFinalPathCtgLabelPlacementForBand({
    labelText,
    barX,
    barWidth,
    barY,
    textOffsetY,
  });
}

function resolveFinalPathCtgLabelPlacementForBand({
  labelText,
  barX,
  barWidth,
  barY = FINAL_PATH_GRAPH_BAR_Y,
  textOffsetY = FINAL_PATH_GRAPH_TEXT_OFFSET_Y,
}) {
  const inlineX = Number(barX || 0) + 4;
  const inlineY = Number(barY || 0) + Number(textOffsetY || 0);
  const estimatedLabelWidth = estimateTrackCtgLabelWidth(labelText);
  const fitsInsideBar = Number(barWidth || 0) >= estimatedLabelWidth + 8;
  if (fitsInsideBar) {
    return {
      x: inlineX,
      y: inlineY,
      textAnchor: "start",
      classSuffix: "",
      transformAttr: "",
      tiltAngleDeg: 0,
    };
  }

  return {
    x: inlineX,
    y: inlineY,
    textAnchor: "start",
    classSuffix: " is-hidden-label",
    transformAttr: "",
    tiltAngleDeg: 0,
    hidden: true,
  };
}

function buildTrackCtgLabelTransformAttr({
  tiltAngleDeg = 0,
  x,
  y,
}) {
  const angle = Number(tiltAngleDeg) || 0;
  if (!angle) {
    return "";
  }
  return ` transform="rotate(${angle} ${Number(x).toFixed(2)} ${Number(y).toFixed(2)})"`;
}

function resolveTrackCtgLabelRightBoundary({
  x,
  labelText,
  tiltAngleDeg = 0,
  textAnchor = "start",
}) {
  const baseX = Number(x) || 0;
  const width = estimateTrackCtgLabelWidth(labelText);
  const projectedWidth = width * Math.cos((Math.abs(Number(tiltAngleDeg) || 0) * Math.PI) / 180);
  if (textAnchor === "end") {
    return baseX;
  }
  if (textAnchor === "middle") {
    return baseX + projectedWidth / 2;
  }
  return baseX + projectedWidth;
}

function resolveTrackCtgLabelLeftBoundary({
  x,
  labelText,
  tiltAngleDeg = 0,
  textAnchor = "start",
}) {
  const baseX = Number(x) || 0;
  const width = estimateTrackCtgLabelWidth(labelText);
  const projectedWidth = width * Math.cos((Math.abs(Number(tiltAngleDeg) || 0) * Math.PI) / 180);
  if (textAnchor === "end") {
    return baseX - projectedWidth;
  }
  if (textAnchor === "middle") {
    return baseX - projectedWidth / 2;
  }
  return baseX;
}

function resolveTrackCtgLabelBounds({
  x,
  labelText,
  tiltAngleDeg = 0,
  textAnchor = "start",
}) {
  return {
    left: resolveTrackCtgLabelLeftBoundary({
      x,
      labelText,
      tiltAngleDeg,
      textAnchor,
    }),
    right: resolveTrackCtgLabelRightBoundary({
      x,
      labelText,
      tiltAngleDeg,
      textAnchor,
    }),
  };
}

function resolveFinalPathCtgLabelPlacements(
  layoutItems,
  gapMarkerLayouts,
  innerWidth,
  visualLayouts = null,
  graphMetrics = {},
) {
  const placements = Array.from({ length: layoutItems.length }, () => null);

  layoutItems.forEach((item, index, items) => {
    const { segment } = item;
    if (!isFinalPathCtgSegment(segment)) {
      return;
    }
    const graphLabelText = resolveFinalPathGraphLabelText(segment);
    if (!graphLabelText) {
      return;
    }
    const { visualStartX, barWidth } = resolveFinalPathCtgVisualLayout(
      items,
      index,
      item,
      innerWidth,
      gapMarkerLayouts,
      visualLayouts,
    );
    const preferredPlacement = resolveFinalPathCtgLabelPlacement({
      labelText: graphLabelText,
      barX: visualStartX,
      barWidth,
      barY: graphMetrics.barY,
      textOffsetY: graphMetrics.textOffsetY,
    });
    if (!preferredPlacement || preferredPlacement.hidden) {
      return;
    }
    const boundedPreferredPlacement = clampTrackCtgLabelPlacementToBounds({
      placement: preferredPlacement,
      labelText: graphLabelText,
      minVisibleX: 0,
      maxVisibleX: innerWidth,
    });
    placements[index] = boundedPreferredPlacement;
  });

  return placements;
}

function clampTrackCtgLabelPlacementToBounds({
  placement,
  labelText,
  minVisibleX = -Infinity,
  maxVisibleX = Infinity,
}) {
  if (!placement) {
    return placement;
  }
  const resolvedMinX = Number.isFinite(minVisibleX) ? Number(minVisibleX) : -Infinity;
  const resolvedMaxX = Number.isFinite(maxVisibleX) ? Number(maxVisibleX) : Infinity;
  if (!(resolvedMinX < resolvedMaxX)) {
    return placement;
  }
  const bounds = resolveTrackCtgLabelBounds({
    x: placement.x,
    labelText,
    tiltAngleDeg: placement.tiltAngleDeg,
    textAnchor: placement.textAnchor,
  });
  let shiftX = 0;
  if (bounds.left < resolvedMinX) {
    shiftX += resolvedMinX - bounds.left;
  }
  if (bounds.right + shiftX > resolvedMaxX) {
    shiftX += resolvedMaxX - (bounds.right + shiftX);
  }
  if (Math.abs(shiftX) < 0.01) {
    return placement;
  }
  const nextX = Number(placement.x) + shiftX;
  return {
    ...placement,
    x: nextX,
    transformAttr: buildTrackCtgLabelTransformAttr({
      tiltAngleDeg: placement.tiltAngleDeg,
      x: nextX,
      y: placement.y,
    }),
  };
}

function resolveFinalPathCtgVisualLayout(
  items,
  index,
  item,
  innerWidth,
  gapMarkerLayouts = [],
  visualLayouts = null,
) {
  if (Array.isArray(visualLayouts) && visualLayouts[index]) {
    const visualLayout = visualLayouts[index];
    const visualStartX = Math.max(0, Number(visualLayout.x) || 0);
    const barWidth = Math.max(0, Number(visualLayout.width) || 0);
    return {
      visualStartX,
      visualEndX: visualStartX + barWidth,
      barWidth,
    };
  }
  let visualStartX = item.x;
  let visualEndX = item.x + item.width;
  const previousItem = items[index - 1];
  if (previousItem && isFinalPathGapSegment(previousItem.segment)) {
    const previousLayout = gapMarkerLayouts[index - 1] || resolveGapMarkerLayout(previousItem, innerWidth);
    const { markerWidth: previousMarkerWidth, markerX: previousMarkerX } = previousLayout;
    visualStartX = Math.max(visualStartX, previousMarkerX + previousMarkerWidth);
  }
  const nextItem = items[index + 1];
  if (nextItem && isFinalPathGapSegment(nextItem.segment)) {
    const nextLayout = gapMarkerLayouts[index + 1] || resolveGapMarkerLayout(nextItem, innerWidth);
    const { markerX: nextMarkerX } = nextLayout;
    visualEndX = Math.min(visualEndX, nextMarkerX);
  }
  return {
    visualStartX,
    visualEndX,
    barWidth: Math.max(1, visualEndX - visualStartX),
  };
}

function resolveTrackTickLabelBounds(tick) {
  const width = estimateTrackTickLabelWidth(tick?.labelText || "");
  if (tick?.labelAnchor === "start") {
    return { left: tick.labelX, right: tick.labelX + width };
  }
  if (tick?.labelAnchor === "end") {
    return { left: tick.labelX - width, right: tick.labelX };
  }
  return {
    left: tick.labelX - width / 2,
    right: tick.labelX + width / 2,
  };
}

function isTrackTickLabelOverlap(previousTick, endTick) {
  if (!previousTick || !endTick) {
    return false;
  }
  const previousBounds = resolveTrackTickLabelBounds(previousTick);
  const endBounds = resolveTrackTickLabelBounds(endTick);
  return previousBounds.right > endBounds.left;
}

function buildTrackTickItems({ windowStart, windowEnd, tickBp, innerWidth, domainSpanBp }) {
  const ticks = [];
  const resolvedEnd = Math.max(windowStart, windowEnd);
  const firstTick = Math.max(0, Math.ceil(Math.max(0, windowStart) / tickBp) * tickBp);
  const stride = Math.max(1, Math.ceil((resolvedEnd - firstTick) / Math.max(1, tickBp) / 512));
  for (let bp = firstTick; bp <= resolvedEnd; bp += tickBp * stride) {
    const x = ((Math.min(bp, resolvedEnd) - windowStart) / domainSpanBp) * innerWidth;
    ticks.push({ bp, x });
  }
  const hasEndTick = ticks.length > 0 && Number(ticks[ticks.length - 1].bp) === Number(resolvedEnd);
  if (!hasEndTick) {
    const endX = ((resolvedEnd - windowStart) / domainSpanBp) * innerWidth;
    ticks.push({ bp: resolvedEnd, x: endX });
  }
  return ticks;
}

function renderTrackNumberInput({
  escapeAttr,
  escapeHtml,
  field,
  id,
  label,
  openOptionLabel = "",
  value,
  options,
  extraComboFieldAttr = "",
  inputFieldAttr = "",
}) {
  const normalized = normalizePositiveInt(value) ?? 1;
  const menuId = `${id}-menu`;
  const optionButtons = options
    .map((optionValue) => {
      const active = Number(optionValue) === Number(normalized) ? " is-active" : "";
      const selected = Number(optionValue) === Number(normalized) ? "true" : "false";
      return `<button type="button" class="assembly-track-combo-option${active}" data-track-combo-option data-track-combo-value="${optionValue}" role="option" aria-selected="${selected}">${escapeHtml(String(optionValue))}</button>`;
    })
    .join("");
  const inputFieldMarkup = inputFieldAttr ? ` ${inputFieldAttr}="${escapeAttr(field)}"` : "";
  const extraComboFieldMarkup = extraComboFieldAttr ? ` ${extraComboFieldAttr}="${escapeAttr(field)}"` : "";
  return `
    <div class="assembly-track-combo" data-track-combo-field="${escapeAttr(field)}"${extraComboFieldMarkup}>
      <input
        id="${id}"
        class="assembly-track-combo-input"
        type="text"
        inputmode="numeric"
        pattern="[0-9]*"
        value="${escapeAttr(String(normalized))}"
        autocomplete="off"
        ${inputFieldMarkup}
        aria-controls="${escapeAttr(menuId)}"
        aria-expanded="false"
      >
      <button type="button" class="assembly-track-combo-toggle" data-track-combo-toggle aria-label="${escapeAttr(openOptionLabel || label)}" aria-expanded="false" aria-controls="${escapeAttr(menuId)}">
        <span class="assembly-track-control-marker" aria-hidden="true">▾</span>
      </button>
      <div id="${menuId}" class="assembly-track-combo-menu is-hidden" role="listbox">
        ${optionButtons}
      </div>
    </div>
  `;
}

function renderFinalPathHistoryControls({ escapeAttr, history = null, i18n = {}, targetChrNames = [] }) {
  const historyLabels = i18n?.finalPathHistory || {};
  const canUndo = history?.canUndo === true;
  const canRedo = history?.canRedo === true;
  const canReset = history?.canReset === true;
  const controlsAria = historyLabels.controlsAria || "Final Path operation history";
  const undoLabel = canUndo
    ? formatFinalPathHistoryActionLabel(
      historyLabels.undoAction || "Roll back previous operation: {action}",
      history?.undoOperation,
      i18n,
    )
    : (historyLabels.undoUnavailable || "No Final Path operation to roll back");
  const redoLabel = canRedo
    ? formatFinalPathHistoryActionLabel(
      historyLabels.redoAction || "Undo the latest rollback: restore the state after {action}",
      history?.redoOperation,
      i18n,
    )
    : (historyLabels.redoUnavailable || "No rollback to undo");
  const resetLabel = canReset
    ? (historyLabels.resetAction || "Reset the current Final Path to its initial state")
    : (historyLabels.resetUnavailable || "Current Final Path is already at its initial state");
  const normalizedTargetChrNames = (Array.isArray(targetChrNames) ? targetChrNames : [])
    .map((name) => normalizeString(name))
    .filter(Boolean);
  const targetChrNamesAttr = normalizedTargetChrNames.length
    ? ` data-final-path-history-chr-names="${escapeAttr(normalizedTargetChrNames.join(","))}"`
    : "";
  return `
    <div class="final-path-history-controls" data-final-path-history-controls="true"${targetChrNamesAttr} role="group" aria-label="${escapeAttr(controlsAria)}">
      <button type="button" class="final-path-history-button" data-final-path-history-action="undo" aria-label="${escapeAttr(undoLabel)}" data-app-tooltip="${escapeAttr(undoLabel)}" ${canUndo ? "" : "disabled"}>
        <svg viewBox="0 0 20 20" fill="none" aria-hidden="true" focusable="false"><path d="M7.7 5.2 3 10l4.7 4.8"></path><path d="M3.4 10h7.6a5.6 5.6 0 0 1 5.6 5.6"></path></svg>
      </button>
      <button type="button" class="final-path-history-button" data-final-path-history-action="redo" aria-label="${escapeAttr(redoLabel)}" data-app-tooltip="${escapeAttr(redoLabel)}" ${canRedo ? "" : "disabled"}>
        <svg viewBox="0 0 20 20" fill="none" aria-hidden="true" focusable="false"><path d="m12.3 5.2 4.7 4.8-4.7 4.8"></path><path d="M16.6 10H9a5.6 5.6 0 0 0-5.6 5.6"></path></svg>
      </button>
      <span class="final-path-history-separator" aria-hidden="true"></span>
      <button type="button" class="final-path-history-button is-reset" data-final-path-history-action="reset" aria-label="${escapeAttr(resetLabel)}" data-app-tooltip="${escapeAttr(resetLabel)}" ${canReset ? "" : "disabled"}>
        <svg viewBox="0 0 20 20" fill="none" aria-hidden="true" focusable="false"><path d="M3.5 10a6.5 6.5 0 1 0 1.9-4.6L3.5 7.3"></path><path d="M3.5 3.5v3.8h3.8"></path></svg>
      </button>
    </div>
  `;
}

function renderFinalPathHeadControls({
  escapeAttr,
  escapeHtml,
  ariaLabel,
  labels,
  trackControls,
  historyControls = "",
  exportMenu = "",
  restoreAction = "",
  extraComboFieldAttr = "",
  inputFieldAttr = "",
  idPrefix = "final-path-track",
}) {
  return `
    <div class="final-path-card-head-controls">
      <div class="assembly-track-inline-controls final-path-track-inline-controls" role="group" aria-label="${escapeAttr(ariaLabel)}">
        ${renderViewTickControl(trackControls, { trackControls: { minTickUnitKb: labels.minTickUnitLabel } }, "finalPathTrackView", true)}
      </div>
      ${historyControls}
      ${restoreAction}
      ${exportMenu}
    </div>
  `;
}

function renderFinalPathExportMenu({
  escapeHtml,
  labels,
  canExportFasta = true,
  canExportManualRefinement = false,
}) {
  const fastaItem = canExportFasta
    ? `
        <button type="button" class="final-path-export-item" data-final-path-export-action="fasta">${escapeHtml(labels.finalPathExportFasta || "序列(.fasta)")}</button>`
    : "";
  const refinementItems = canExportManualRefinement
    ? `
        <button type="button" class="final-path-export-item" data-final-path-export-action="refine-jobs">${escapeHtml(labels.finalPathExportRefineJobs || "refine-jobs")}</button>`
    : "";
  const extraDivider = canExportManualRefinement
    ? `
        <div class="final-path-export-divider" role="separator" aria-hidden="true"></div>`
    : "";
  return `
    <div class="final-path-export" data-final-path-export>
      <button
        type="button"
        class="button ghost tiny final-path-export-toggle"
        data-final-path-export-toggle="true"
        aria-expanded="false"
      >${escapeHtml(labels.finalPathExport || "Export")}</button>
      <div class="final-path-export-menu is-hidden" data-final-path-export-menu>
        <button type="button" class="final-path-export-item" data-final-path-export-action="png">${escapeHtml(labels.finalPathExportPng || "图(.png)")}</button>
        <button type="button" class="final-path-export-item" data-final-path-export-action="svg">${escapeHtml(labels.finalPathExportSvg || "图(.svg)")}</button>
        <button type="button" class="final-path-export-item" data-final-path-export-action="pdf">${escapeHtml(labels.finalPathExportPdf || "图(.pdf)")}</button>
        <button type="button" class="final-path-export-item" data-final-path-export-action="tsv">${escapeHtml(labels.finalPathExportTsv || "表(.tsv)")}</button>
        ${fastaItem}
        <button type="button" class="final-path-export-item" data-final-path-export-action="agp">${escapeHtml((canExportFasta ? labels.finalPathExportAgp : labels.finalPathExportAgpOnly) || "AGP")}</button>
        <button type="button" class="final-path-export-item" data-final-path-export-action="all">${escapeHtml(labels.finalPathExportAll || "All")}</button>
        ${extraDivider}
        ${refinementItems}
      </div>
    </div>
  `;
}

function formatLogNumber(value) {
  const numeric = Number(value || 0);
  if (!Number.isFinite(numeric)) {
    return "0";
  }
  return Math.trunc(numeric).toLocaleString("en-US");
}

function formatCompactBp(value) {
  const numeric = Math.max(0, Number(value || 0));
  if (!Number.isFinite(numeric)) {
    return "0 bp";
  }
  if (numeric >= 1_000_000) {
    return `${(numeric / 1_000_000).toFixed(1)} Mb`;
  }
  if (numeric >= 1_000) {
    return `${(numeric / 1_000).toFixed(1)} kb`;
  }
  return `${Math.trunc(numeric).toLocaleString("en-US")} bp`;
}

function renderFinalPathLogRatioBar({
  appended,
  hidden,
  total,
  appendedTitle,
  hiddenTitle,
  escapeAttr,
}) {
  const denominator = Math.max(0, Number(total || 0));
  const appendedValue = Math.max(0, Number(appended || 0));
  const hiddenValue = Math.max(0, Number(hidden || 0));
  if (denominator <= 0 || appendedValue + hiddenValue <= 0) {
    return `<span class="final-path-log-ratio-bar" aria-hidden="true"></span>`;
  }
  const appendedPct = Math.min(100, (appendedValue / denominator) * 100);
  const hiddenPct = Math.min(100 - appendedPct, (hiddenValue / denominator) * 100);
  const escapeTitle = typeof escapeAttr === "function"
    ? escapeAttr
    : (value) => String(value);
  const ariaLabel = [appendedTitle, hiddenTitle].filter(Boolean).join("; ");
  return `
    <span class="final-path-log-ratio-bar" role="img" aria-label="${escapeTitle(ariaLabel)}">
      <span class="final-path-log-ratio-segment is-appended" style="width: ${appendedPct.toFixed(3)}%" data-app-tooltip="${escapeTitle(appendedTitle || "")}"></span>
      <span class="final-path-log-ratio-segment is-log-hidden" style="width: ${hiddenPct.toFixed(3)}%" data-app-tooltip="${escapeTitle(hiddenTitle || "")}"></span>
    </span>
  `;
}

function renderFinalPathLogStat({
  escapeHtml,
  escapeAttr,
  title,
  value,
  appended,
  hidden,
  total,
  appendedTitle,
  hiddenTitle,
}) {
  return `
    <div class="final-path-log-stat">
      <span class="final-path-log-stat-label">${escapeHtml(title)}</span>
      ${renderFinalPathLogRatioBar({
        appended,
        hidden,
        total,
        appendedTitle,
        hiddenTitle,
        escapeAttr,
      })}
      <strong class="final-path-log-stat-value">${escapeHtml(value)}</strong>
    </div>
  `;
}

function renderFinalPathContributionStrip({ contribution, labels = {}, escapeHtml, escapeAttr }) {
  if (!contribution) {
    return "";
  }
  const hasAnyContribution =
    contribution.lgzRetainedBp > 0
    || contribution.refinementTotalBp > 0
    || contribution.otherUnattributedBp > 0
    || contribution.unresolvedGapCount > 0;
  if (!hasAnyContribution) {
    return "";
  }
  const isEn = labels?.locale === "en" || labels?.finalPathDetailType === "Type";
  const sectionTitle = labels.finalPathLogContribTitle || (isEn ? "Sequence composition" : "序列来源构成");
  const infoAriaLabel = labels.finalPathLogContribInfoLabel || (isEn ? "Sequence composition calculation notes" : "序列来源统计说明");
  const lgzLabel = labels.finalPathLogContribLgz || (isEn ? "LGZ retained" : "LGZ 保留");
  const refinementLabel = labels.finalPathLogContribRefinement || (isEn ? "Refinement" : "精修贡献");
  const otherLabel = labels.finalPathLogContribOther || (isEn ? "Other / unattributed" : "其他 / 未归因");
  const unresolvedGapsLabel = labels.finalPathLogContribUnresolvedGaps || (isEn ? "Unresolved gaps" : "未解决 Gap");

  const hasAuto = contribution.autoRefinementBp > 0 || contribution.autoTaskCount > 0;
  const hasManual = contribution.manualRefinementBp > 0 || contribution.manualTaskCount > 0;
  const refinementDetailLines = [];
  if (hasAuto) {
    refinementDetailLines.push(
      isEn
        ? `Automatic: ${formatLogNumber(contribution.autoRefinementBp)} bp (${formatLogNumber(contribution.autoTaskCount)} task(s))`
        : `自动精修：${formatLogNumber(contribution.autoRefinementBp)} bp（${formatLogNumber(contribution.autoTaskCount)} 项任务）`,
    );
  }
  if (hasManual) {
    refinementDetailLines.push(
      isEn
        ? `Manual: ${formatLogNumber(contribution.manualRefinementBp)} bp (${formatLogNumber(contribution.manualTaskCount)} task(s))`
        : `手动精修：${formatLogNumber(contribution.manualRefinementBp)} bp（${formatLogNumber(contribution.manualTaskCount)} 项任务）`,
    );
  }
  const refinementTooltip = refinementDetailLines.length ? refinementDetailLines.join("\n") : "";
  const refinementValue = contribution.refinementTaskCount > 0
    ? (isEn
      ? `${formatLogNumber(contribution.refinementTotalBp)} bp · ${formatLogNumber(contribution.refinementTaskCount)} task${contribution.refinementTaskCount === 1 ? "" : "s"}`
      : `${formatLogNumber(contribution.refinementTotalBp)} bp · ${formatLogNumber(contribution.refinementTaskCount)} 项`)
    : `${formatLogNumber(contribution.refinementTotalBp)} bp`;

  const chips = [];
  if (contribution.hasBaseline || contribution.lgzRetainedBp > 0) {
    chips.push({
      label: lgzLabel,
      value: `${formatLogNumber(contribution.lgzRetainedBp)} bp`,
      tone: "is-lgz",
      tooltip: "",
    });
  }
  chips.push({
    label: refinementLabel,
    value: refinementValue,
    tone: contribution.refinementTotalBp > 0 ? "is-refined" : "is-muted",
    tooltip: refinementTooltip,
  });
  if (contribution.otherUnattributedBp > 0) {
    chips.push({
      label: otherLabel,
      value: `${formatLogNumber(contribution.otherUnattributedBp)} bp`,
      tone: "is-other",
      tooltip: "",
    });
  }
  if (contribution.unresolvedGapCount > 0) {
    chips.push({
      label: unresolvedGapsLabel,
      value: formatLogNumber(contribution.unresolvedGapCount),
      tone: "is-gap",
      tooltip: isEn
        ? "Excluded from effective bp contribution."
        : "不计入有效序列 bp 贡献。",
    });
  }

  const baseNote = contribution.zeroBpManualTaskConfirmed
    ? (isEn
      ? `Counts actual Final Path sequences (|end - start| + 1); excludes unresolved Gap Ns. Also includes ${formatLogNumber(contribution.zeroBpManualTaskCount)} active 0 bp gap-removal task(s) (0 bp contributed).`
      : `仅统计当前 Final Path 实际序列（|end - start| + 1），不含未解决 Gap 的 N；另有 ${formatLogNumber(contribution.zeroBpManualTaskCount)} 个当前生效的 0 bp 撤 Gap 任务（不计入 bp）。`)
    : (isEn
      ? "Counts actual Final Path sequences (|end - start| + 1) with sequence-bearing tasks; excludes unresolved Gap Ns and 0 bp gap-removal tasks."
      : "仅统计当前 Final Path 中有实际序列保留或贡献的任务（|end - start| + 1）；不含未解决 Gap 的 N 与 0 bp 撤 Gap 任务。");
  const infoLines = [
    baseNote,
    ...(contribution.otherUnattributedBp === 0 ? [`${otherLabel}: 0 bp`] : []),
  ];
  const infoTooltip = infoLines.join("\n");

  return `
    <section class="final-path-log-contrib-strip" aria-label="${escapeAttr(sectionTitle)}">
      <div class="final-path-log-contrib-head">
        <span class="final-path-log-contrib-title">${escapeHtml(sectionTitle)}</span>
        <button
          type="button"
          class="final-path-log-info-btn"
          aria-label="${escapeAttr(infoAriaLabel)}"
          data-app-tooltip="${escapeAttr(infoTooltip)}"
        >i</button>
      </div>
      <div class="final-path-log-contrib-chips">
        ${chips.map((chip) => `
          <span class="final-path-log-contrib-chip ${chip.tone}"${chip.tooltip ? ` data-app-tooltip="${escapeAttr(chip.tooltip)}"` : ""}>
            <span class="final-path-log-contrib-chip-label">${escapeHtml(chip.label)}</span>
            <strong class="final-path-log-contrib-chip-value">${escapeHtml(chip.value)}</strong>
          </span>
        `).join("")}
      </div>
    </section>
  `;
}

function renderFinalPathTableSummary({
  escapeHtml,
  escapeAttr,
  labels,
  logModel,
}) {
  if (!logModel) {
    return "";
  }
  const isEn = labels?.locale === "en" || labels?.finalPathDetailType === "Type";
  const summaryTitle = labels.finalPathTableSummaryTitle || (isEn ? "Usage & composition" : "统计与构成");
  const primaryShort = labels.finalPathTableSummaryPrimary || (isEn ? "Primary" : "主组装");
  const otherChrShort = labels.finalPathLogOtherChrShort || (isEn ? "Shared" : "主轨重复");
  const otherChrRows = Array.isArray(logModel.otherChrPrimaryRows) ? logModel.otherChrPrimaryRows : [];
  const contribution = logModel.contribution || null;
  const inlinePills = [
    `<span class="final-path-table-summary-pill">${escapeHtml(primaryShort)} <strong>${escapeHtml(`${formatLogNumber(logModel.primaryCount.used)}/${formatLogNumber(logModel.primaryCount.total)}`)}</strong></span>`,
    ...(contribution && (contribution.hasBaseline || contribution.lgzRetainedBp > 0)
      ? [`<span class="final-path-table-summary-pill">LGZ <strong>${escapeHtml(formatCompactBp(contribution.lgzRetainedBp))}</strong></span>`]
      : []),
    ...(contribution && (contribution.refinementTotalBp > 0 || contribution.refinementTaskCount > 0)
      ? [`<span class="final-path-table-summary-pill is-refined">${escapeHtml(labels.finalPathLogContribRefinement || (isEn ? "Refinement" : "精修贡献"))} <strong>${escapeHtml(formatCompactBp(contribution.refinementTotalBp))}</strong></span>`]
      : []),
    ...(otherChrRows.length > 0
      ? [`<span class="final-path-table-summary-pill is-shared">${escapeHtml(otherChrShort)} <strong>${escapeHtml(formatLogNumber(otherChrRows.length))}</strong></span>`]
      : []),
  ].join("");
  const contributionSection = renderFinalPathContributionStrip({
    contribution,
    labels,
    escapeHtml,
    escapeAttr,
  });
  return `
    <details class="final-path-table-summary">
      <summary class="final-path-table-summary-toggle">
        <span class="final-path-table-summary-label">${escapeHtml(summaryTitle)}</span>
        <span class="final-path-table-summary-pills">${inlinePills}</span>
      </summary>
      <div class="final-path-table-summary-body">
        <div class="final-path-log-summary">
          <div class="final-path-log-legend" aria-hidden="true">
            <span><i class="final-path-log-swatch is-appended"></i>${escapeHtml(labels.finalPathLogAppended || "Appended")}</span>
            <span><i class="final-path-log-swatch is-log-hidden"></i>${escapeHtml(labels.finalPathLogHidden || "Hidden")}</span>
          </div>
          ${renderFinalPathLogStat({
            escapeHtml,
            escapeAttr,
            title: labels.finalPathLogPrimaryCount || "Used primary contig count",
            value: `${formatLogNumber(logModel.primaryCount.used)}/${formatLogNumber(logModel.primaryCount.total)}`,
            appended: logModel.primaryCount.appended,
            hidden: logModel.primaryCount.hidden,
            total: logModel.primaryCount.total,
            appendedTitle: `${labels.finalPathLogAppended || "Appended"}: ${formatLogNumber(logModel.primaryCount.appended)}/${formatLogNumber(logModel.primaryCount.total)}`,
            hiddenTitle: `${labels.finalPathLogHidden || "Hidden"}: ${formatLogNumber(logModel.primaryCount.hidden)}/${formatLogNumber(logModel.primaryCount.total)}`,
          })}
          ${renderFinalPathLogStat({
            escapeHtml,
            escapeAttr,
            title: labels.finalPathLogPrimaryLength || "Used primary contig length",
            value: `${formatLogNumber(logModel.primaryLength.usedBp)}/${formatLogNumber(logModel.primaryLength.totalBp)}`,
            appended: logModel.primaryLength.appendedBp,
            hidden: logModel.primaryLength.hiddenBp,
            total: logModel.primaryLength.totalBp,
            appendedTitle: `${labels.finalPathLogAppended || "Appended"}: ${formatLogNumber(logModel.primaryLength.appendedBp)}/${formatLogNumber(logModel.primaryLength.totalBp)} bp`,
            hiddenTitle: `${labels.finalPathLogHidden || "Hidden"}: ${formatLogNumber(logModel.primaryLength.hiddenBp)}/${formatLogNumber(logModel.primaryLength.totalBp)} bp`,
          })}
        </div>
        ${contributionSection}
      </div>
    </details>
  `;
}

function resolveSegmentLayoutItems(segments, domainSpanBp, innerWidth) {
  let cursorBp = 0;
  return segments.map((segment) => {
    const segmentLength = resolveFinalPathSegmentLengthBp(segment);
    const startBp = cursorBp;
    const endBp = cursorBp + segmentLength;
    cursorBp = endBp;
    const x = (startBp / domainSpanBp) * innerWidth;
    const width = Math.max(0, ((endBp - startBp) / domainSpanBp) * innerWidth);
    return {
      segment,
      segmentLength,
      startBp,
      endBp,
      x,
      width,
    };
  });
}


function resolveGapMarkerBaseLayout(item, innerWidth) {
  const rawMarkerWidth = Math.max(FINAL_PATH_SEGMENT_MIN_WIDTH_PX, item?.width || 0);
  const markerWidth = Math.max(1, Math.min(innerWidth, rawMarkerWidth));
  const rawMarkerX = (item?.x || 0) + (item?.width || 0) / 2 - markerWidth / 2;
  return {
    markerWidth,
    rawMarkerX,
  };
}

function resolveGapMarkerLayout(item, innerWidth) {
  const { markerWidth, rawMarkerX } = resolveGapMarkerBaseLayout(item, innerWidth);
  const markerX = Math.min(Math.max(0, rawMarkerX), Math.max(0, innerWidth - markerWidth));
  return {
    markerWidth,
    markerX,
  };
}

function resolveGapMarkerLayouts(items, innerWidth, visualLayouts = null) {
  if (Array.isArray(visualLayouts) && visualLayouts.length === items.length) {
    return items.map((item, index) => {
      if (!isFinalPathGapSegment(item?.segment)) {
        return null;
      }
      const visualLayout = visualLayouts[index] || { x: 0, width: 0 };
      return {
        markerWidth: Math.max(0, Number(visualLayout.width) || 0),
        markerX: Math.max(0, Number(visualLayout.x) || 0),
      };
    });
  }
  const layouts = Array.from({ length: items.length }, () => null);
  let index = 0;
  while (index < items.length) {
    if (!isFinalPathGapSegment(items[index]?.segment)) {
      index += 1;
      continue;
    }
    let clusterEnd = index;
    while (clusterEnd + 1 < items.length && isFinalPathGapSegment(items[clusterEnd + 1]?.segment)) {
      clusterEnd += 1;
    }
    const bases = items.slice(index, clusterEnd + 1).map((item) => resolveGapMarkerBaseLayout(item, innerWidth));
    const totalWidth = bases.reduce((sum, base) => sum + base.markerWidth, 0);
    let positions = [];
    if (totalWidth >= innerWidth) {
      let cursor = 0;
      positions = bases.map((base) => {
        const currentX = cursor;
        cursor += base.markerWidth;
        return currentX;
      });
    } else {
      positions[0] = bases[0].rawMarkerX;
      for (let offset = 1; offset < bases.length; offset += 1) {
        positions[offset] = Math.max(
          bases[offset].rawMarkerX,
          positions[offset - 1] + bases[offset - 1].markerWidth,
        );
      }
      const lastIndex = positions.length - 1;
      const overflow = positions[lastIndex] + bases[lastIndex].markerWidth - innerWidth;
      if (overflow > 0) {
        positions = positions.map((value) => value - overflow);
      }
      if (positions[0] < 0) {
        let cursor = 0;
        positions = bases.map((base) => {
          const currentX = cursor;
          cursor += base.markerWidth;
          return currentX;
        });
      }
    }
    for (let offset = 0; offset < bases.length; offset += 1) {
      layouts[index + offset] = {
        markerWidth: bases[offset].markerWidth,
        markerX: positions[offset],
      };
    }
    index = clusterEnd + 1;
  }
  return layouts;
}

function resolveGapLabelLayout(markerX, markerWidth, innerWidth) {
  const markerRight = markerX + markerWidth;
  if (markerX <= 0) {
    return {
      labelX: markerX,
      labelAnchor: "start",
    };
  }
  if (markerRight >= innerWidth) {
    return {
      labelX: markerRight,
      labelAnchor: "end",
    };
  }
  return {
    labelX: markerX + markerWidth / 2,
    labelAnchor: "middle",
  };
}

function resolveGapLabelBounds({
  x,
  labelText = FINAL_PATH_GAP_LABEL_TEXT,
  textAnchor = "middle",
}) {
  const baseX = Number(x) || 0;
  const width = estimateTrackTickLabelWidth(labelText);
  if (textAnchor === "end") {
    return { left: baseX - width, right: baseX };
  }
  if (textAnchor === "start") {
    return { left: baseX, right: baseX + width };
  }
  return {
    left: baseX - width / 2,
    right: baseX + width / 2,
  };
}

function doHorizontalLabelBoundsOverlap(leftBounds, rightBounds) {
  if (!leftBounds || !rightBounds) {
    return false;
  }
  return Number(leftBounds.left) < Number(rightBounds.right)
    && Number(leftBounds.right) > Number(rightBounds.left);
}

function resolveGapLabelLayouts(items, gapMarkerLayouts, innerWidth, occupiedBounds = []) {
  const candidateLayouts = Array.from({ length: items.length }, () => null);
  let index = 0;
  while (index < items.length) {
    if (!isFinalPathGapSegment(items[index]?.segment)) {
      index += 1;
      continue;
    }
    let clusterEnd = index;
    while (clusterEnd + 1 < items.length && isFinalPathGapSegment(items[clusterEnd + 1]?.segment)) {
      clusterEnd += 1;
    }
    const firstLayout = gapMarkerLayouts[index];
    const lastLayout = gapMarkerLayouts[clusterEnd];
    if (firstLayout && lastLayout) {
      if (index === clusterEnd) {
        candidateLayouts[index] = resolveGapLabelLayout(firstLayout.markerX, firstLayout.markerWidth, innerWidth);
      } else {
        candidateLayouts[index] = {
          labelX: firstLayout.markerX,
          labelAnchor: "start",
        };
      }
    }
    index = clusterEnd + 1;
  }
  const visibleBounds = (Array.isArray(occupiedBounds) ? occupiedBounds : []).filter(Boolean);
  return candidateLayouts.map((layout) => {
    if (!layout) {
      return null;
    }
    const bounds = resolveGapLabelBounds({
      x: layout.labelX,
      textAnchor: layout.labelAnchor,
    });
    if (visibleBounds.some((occupied) => doHorizontalLabelBoundsOverlap(bounds, occupied))) {
      return null;
    }
    visibleBounds.push(bounds);
    return layout;
  });
}

export function renderFinalPathGraph({
  escapeAttr,
  escapeHtml,
  finalPathEntry,
  trackControls,
  trackViewportPx,
  primaryDatasetName = "",
  ctgColorContext = {},
  graphOffsets = null,
  scaleDomainSpanBp = null,
  fitToViewport = true,
  showRuler = true,
  compact = false,
  rightLengthLabel = "",
  targetChrName = "",
  allGraphLabel = "",
  labels = {},
  trackLabels = {},
  referenceLabels = {},
  referenceView = null,
  alignmentTrackView = null,
  controlledTooltips = false,
}) {
  const segments = normalizeFinalPathSegments(finalPathEntry);
  const datasetColorCatalog = createDatasetColorCatalog({ ...ctgColorContext, primaryDatasetName, segments });
  const resolveColorRole = (segment) => datasetColorCatalog.resolveRole(segment);
  const projectMarks = createSegmentMarkerProjector([...(ctgColorContext.sourceCtgs || []), ...(ctgColorContext.markerSources || [])]);
  const actualSpanBp = Math.max(1, normalizePositiveInt(resolveFinalPathTotalLengthBp(finalPathEntry)) ?? 1);
  const isDualReferenceMode = !compact
    && referenceView?.enabled === true
    && normalizePositiveInt(referenceView?.chrLength) !== null;
  const refChrLength = isDualReferenceMode ? normalizePositiveInt(referenceView.chrLength) : null;
  const domainSpanBp = Math.max(
    actualSpanBp,
    normalizePositiveInt(scaleDomainSpanBp) ?? actualSpanBp,
    refChrLength ?? 1,
  );
  const baseViewportPx = normalizePositiveInt(trackViewportPx) ?? FINAL_PATH_GRAPH_VIEWPORT_PX;
  const resolvedTrackPrefs = resolveTrackPrefs(trackControls);
  const normalizedLengthLabel = normalizeString(rightLengthLabel);
  const lengthLabelWidth = normalizedLengthLabel ? estimateTrackTickLabelWidth(normalizedLengthLabel) + 18 : 0;
  const fallbackInnerWidth = Math.max(1, baseViewportPx - lengthLabelWidth);
  const innerWidth = fitToViewport ? fallbackInnerWidth : resolveTrackInnerWidthFromScale({
    domainSpanBp,
    minTickUnitKb: resolvedTrackPrefs.minTickUnitKb,
    maxTickCount: resolvedTrackPrefs.maxTickCount,
    baseViewportPx,
    fallbackInnerWidth: baseViewportPx,
  });
  const graphMetrics = compact
    ? compact === "degap"
      ? {
        height: 78,
        rulerY: 14,
        tickY1: 16,
        tickY2: 58,
        barY: 42,
        barHeight: 12,
        textOffsetY: 9,
        barRadius: 2,
      }
      : {
        height: 52,
        rulerY: 10,
        tickY1: 12,
        tickY2: 38,
        barY: 22,
        barHeight: 12,
        textOffsetY: 9,
        barRadius: 2,
      }
    : isDualReferenceMode
      ? {
        height: FINAL_PATH_DUAL_GRAPH_HEIGHT,
        rulerY: FINAL_PATH_GRAPH_RULER_Y,
        tickY1: FINAL_PATH_GRAPH_TICK_Y1,
        tickY2: FINAL_PATH_DUAL_TICK_Y2,
        refBarY: FINAL_PATH_DUAL_REF_BAR_Y,
        refBarHeight: FINAL_PATH_DUAL_REF_BAR_HEIGHT,
        ribbonTopY: FINAL_PATH_DUAL_RIBBON_TOP_Y,
        barY: FINAL_PATH_DUAL_BAR_Y,
        barHeight: FINAL_PATH_GRAPH_BAR_HEIGHT,
        textOffsetY: FINAL_PATH_GRAPH_TEXT_OFFSET_Y,
        barRadius: FINAL_PATH_GRAPH_BAR_RADIUS,
      }
      : {
        height: FINAL_PATH_GRAPH_HEIGHT,
        rulerY: FINAL_PATH_GRAPH_RULER_Y,
        tickY1: FINAL_PATH_GRAPH_TICK_Y1,
        tickY2: FINAL_PATH_GRAPH_TICK_Y2,
        barY: FINAL_PATH_GRAPH_BAR_Y,
        barHeight: FINAL_PATH_GRAPH_BAR_HEIGHT,
        textOffsetY: FINAL_PATH_GRAPH_TEXT_OFFSET_Y,
        barRadius: FINAL_PATH_GRAPH_BAR_RADIUS,
      };
  const graphScale = Math.max(1, getGraphFontSize() / 12);
  for (const key of Object.keys(graphMetrics)) graphMetrics[key] *= graphScale;
  const tickBp = resolveTickBpFromScale({
    domainSpanBp,
    minTickUnitKb: resolvedTrackPrefs.minTickUnitKb,
    maxTickCount: resolvedTrackPrefs.maxTickCount,
    tickMode: resolvedTrackPrefs.tickMode,
    tickIntervalBp: resolvedTrackPrefs.tickIntervalBp,
    visibleSpanBp: domainSpanBp,
    baseViewportPx,
    fallbackTickBp: resolvedTrackPrefs.minTickUnitKb * 1000,
  });
  const tickItems = buildTrackTickItems({
    windowStart: 0,
    windowEnd: domainSpanBp,
    tickBp,
    innerWidth,
    domainSpanBp,
  }).map((tick, index, items) => {
    const isFirst = index === 0;
    const isLast = index === items.length - 1;
    const labelText = isLast ? `${tick.bp.toLocaleString("en-US")} bp` : formatRulerTickLabel(tick.bp);
    const labelX = isFirst
      ? Math.min(innerWidth, tick.x + TRACK_EDGE_LABEL_PADDING)
      : isLast
        ? Math.max(0, tick.x - TRACK_EDGE_LABEL_PADDING)
        : tick.x;
    return {
      ...tick,
      labelText,
      labelX,
      labelAnchor: isFirst ? "start" : isLast ? "end" : "middle",
      showLabel: true,
    };
  });
  const endTick = tickItems[tickItems.length - 1];
  let lastLabel = null;
  for (const tick of tickItems) {
    if (tick !== endTick && (isTrackTickLabelOverlap(tick, endTick) || isTrackTickLabelOverlap(lastLabel, tick))) {
      tick.showLabel = false;
    } else lastLabel = tick;
  }
  const tickLines = tickItems
    .map((tick) => `<line class="track-tick-guide is-major" x1="${tick.x.toFixed(2)}" y1="${graphMetrics.tickY1.toFixed(2)}" x2="${tick.x.toFixed(2)}" y2="${graphMetrics.tickY2.toFixed(2)}" />`)
    .join("");
  const tickLabels = tickItems
    .filter((tick) => tick.showLabel)
    .map((tick) => `<text class="track-tick-label" x="${tick.labelX.toFixed(2)}" y="${(graphMetrics.rulerY - 4).toFixed(2)}" text-anchor="${tick.labelAnchor}">${escapeHtml(tick.labelText)}</text>`)
    .join("");

  const layoutItems = resolveSegmentLayoutItems(segments, domainSpanBp, innerWidth);
  const rawBottomBudget = isDualReferenceMode ? (innerWidth * actualSpanBp) / domainSpanBp : innerWidth;
  const minSegmentBudget = Math.min(innerWidth, FINAL_PATH_SEGMENT_MIN_WIDTH_PX * layoutItems.length);
  const bottomBudget = isDualReferenceMode
    ? Math.min(innerWidth, Math.max(rawBottomBudget, minSegmentBudget))
    : innerWidth;
  // Offset only the final visual geometry. The ruler, biological intervals and
  // widths (including minimum-width gaps) keep their original scale and order.
  const baseLayouts = resolveFinalPathVisualLayouts(layoutItems, bottomBudget);
  const visualLayouts = baseLayouts.map((layout, index) => {
    const offset = graphOffsets?.get(layoutItems[index].segment.segmentId);
    return Number.isFinite(offset) ? { ...layout, x: Math.max(0, layout.x + offset) } : layout;
  });
  const visualWidth = visualLayouts.reduce((max, { x, width }) => Math.max(max, x + width), innerWidth);
  const gapMarkerLayouts = resolveGapMarkerLayouts(layoutItems, bottomBudget, visualLayouts);
  const ctgLabelPlacements = resolveFinalPathCtgLabelPlacements(
    layoutItems,
    gapMarkerLayouts,
    visualWidth,
    visualLayouts,
    graphMetrics,
  );
  const occupiedCtgLabelBounds = layoutItems.reduce((bounds, item, index, items) => {
    const { segment } = item;
    if (!isFinalPathCtgSegment(segment)) {
      return bounds;
    }
    const graphLabelText = resolveFinalPathGraphLabelText(segment);
    const labelPlacement = ctgLabelPlacements[index];
    if (!graphLabelText || !labelPlacement || labelPlacement.hidden) {
      return bounds;
    }
    bounds.push(resolveTrackCtgLabelBounds({
      x: labelPlacement.x,
      labelText: graphLabelText,
      tiltAngleDeg: labelPlacement.tiltAngleDeg,
      textAnchor: labelPlacement.textAnchor,
    }));
    return bounds;
  }, []);
  const gapLabelLayouts = resolveGapLabelLayouts(
    layoutItems,
    gapMarkerLayouts,
    visualWidth,
    occupiedCtgLabelBounds,
  );
  const maxLabelRight = layoutItems.reduce((layoutMax, item, index, items) => {
    const { segment } = item;
    if (!isFinalPathCtgSegment(segment)) {
      return layoutMax;
    }
    const graphLabelText = resolveFinalPathGraphLabelText(segment);
    if (!graphLabelText) {
      return layoutMax;
    }
    const labelPlacement = ctgLabelPlacements[index];
    if (!labelPlacement || labelPlacement.hidden) {
      return layoutMax;
    }
    const labelRight = resolveTrackCtgLabelRightBoundary({
      x: labelPlacement.x,
      labelText: graphLabelText,
      tiltAngleDeg: labelPlacement.tiltAngleDeg,
      textAnchor: labelPlacement.textAnchor,
    });
    return Math.max(layoutMax, labelRight);
  }, visualWidth);
  const lengthLabelX = normalizedLengthLabel
    ? Math.min(innerWidth + 8, ((actualSpanBp / domainSpanBp) * innerWidth) + 8)
    : 0;
  const lengthLabelRight = normalizedLengthLabel ? lengthLabelX + estimateTrackTickLabelWidth(normalizedLengthLabel) : 0;
  const renderInnerWidth = Math.max(
    fitToViewport ? baseViewportPx : innerWidth,
    Math.ceil(maxLabelRight),
    Math.ceil(lengthLabelRight),
  );
  const normalizedTargetChrName = normalizeString(targetChrName);
  const targetChrAttr = normalizedTargetChrName
    ? `data-final-path-target-chr-name="${escapeAttr(normalizedTargetChrName)}"`
    : "";
  const normalizedAllGraphLabel = normalizeString(allGraphLabel);

  const segmentNodes = layoutItems
    .map((item, index, items) => {
      const { segment } = item;
      const segmentId = normalizeString(segment.segmentId);
      const baseLeft = baseLayouts[index].x.toFixed(2);
      if (isFinalPathGapSegment(segment)) {
        const { markerWidth, markerX } = gapMarkerLayouts[index] || resolveGapMarkerLayout(item, innerWidth);
        const labelLayout = gapLabelLayouts[index];
        const slotLeft = markerX;
        const slotRight = markerX + markerWidth;
        const slotMid = slotLeft + ((slotRight - slotLeft) / 2);
        const tooltipText = `GAP | Length: ${String(item.segmentLength || resolveFinalPathSegmentLengthBp(segment) || 0)} bp`;
        return `
          <g
            data-final-path-segment-id="${escapeAttr(segmentId)}"
            data-final-path-segment-type="gap"
            data-final-path-base-left="${baseLeft}"
           ${targetChrAttr}
            data-final-path-slot-left="${escapeAttr(slotLeft.toFixed(2))}"
            data-final-path-slot-right="${escapeAttr(slotRight.toFixed(2))}"
            data-final-path-slot-mid="${escapeAttr(slotMid.toFixed(2))}"
            class="final-path-gap-segment"
          >
            <rect
              class="final-path-gap-marker"
              x="${markerX.toFixed(2)}"
              y="${(graphMetrics.barY - 1).toFixed(2)}"
              width="${markerWidth.toFixed(2)}"
              height="${(graphMetrics.barHeight + 2).toFixed(2)}"
              rx="1"
              ry="1"
            >${controlledTooltips ? `<desc data-app-tooltip-source>${escapeHtml(tooltipText)}</desc>` : `<title>${escapeHtml(tooltipText)}</title>`}</rect>
            ${labelLayout
              ? `<text class="final-path-gap-label" x="${labelLayout.labelX.toFixed(2)}" y="${(graphMetrics.barY - 4).toFixed(2)}" text-anchor="${labelLayout.labelAnchor}">GAP</text>`
              : ""}
          </g>
        `;
      }
      if (!isFinalPathCtgSegment(segment)) {
        return "";
      }
      const displayCtgName = resolveFinalPathDisplayCtgName(segment);
      const graphLabelText = resolveFinalPathGraphLabelText(segment);
      if (!displayCtgName || item.segmentLength <= 0) {
        return "";
      }
      const tooltipText = buildFinalPathTooltip(segment, {
        labels, sourceCtgs: ctgColorContext.sourceCtgs || [...(ctgColorContext.primaryCtgs || []),
          ...(ctgColorContext.supportCtgs || []), ...(ctgColorContext.supportMirroredCtgs || [])],
      });
      const refinementInfo = describeFinalPathRefinement(segment, labels?.locale || (labels?.finalPathDetailType === "Type" ? "en" : "zh"));
      const refinementClass = refinementInfo ? " is-refined" : "";
      const resolvedColor = datasetColorCatalog.resolve(segment);
      const colorRole = resolvedColor.role;
      const toneClass = colorRole === "ref" ? " is-ref" : (colorRole === "companion" ? " is-companion" : "");
      const dsSlotAttr = contigDatasetSlotAttr(resolvedColor.slot, { role: colorRole });
      const groupClass = `track-ctg-group${toneClass}${refinementClass}`;
      const ctgClass = `track-ctg${toneClass}${refinementClass}`;
      const { visualStartX, barWidth } = resolveFinalPathCtgVisualLayout(
        items,
        index,
        item,
        innerWidth,
        gapMarkerLayouts,
        visualLayouts,
      );
      const slotLeft = visualStartX;
      const slotRight = visualStartX + barWidth;
      const slotMid = slotLeft + ((slotRight - slotLeft) / 2);
      const labelPlacement = ctgLabelPlacements[index];
      return `
        <g
          class="${groupClass}"${dsSlotAttr}
          data-final-path-segment-id="${escapeAttr(segmentId)}"
          data-final-path-segment-type="ctg"
          data-final-path-base-left="${baseLeft}"
          data-final-path-segment-index="${index}"
          aria-label="${escapeAttr(tooltipText)}"
          ${controlledTooltips ? `data-final-path-tooltip="${escapeAttr(tooltipText)}"` : ""}
         ${targetChrAttr}
          data-final-path-source-kind="${escapeAttr(String(segment?.sourceKind || "assembly_ctg"))}"
          data-final-path-contig-id="${escapeAttr(String(segment?.assemblyCtgId || ""))}"
          data-final-path-slot-left="${escapeAttr(slotLeft.toFixed(2))}"
          data-final-path-slot-right="${escapeAttr(slotRight.toFixed(2))}"
          data-final-path-slot-mid="${escapeAttr(slotMid.toFixed(2))}"
        >
          <rect
            class="${ctgClass}"${dsSlotAttr}
            x="${visualStartX.toFixed(2)}"
            y="${graphMetrics.barY}"
            width="${barWidth.toFixed(2)}"
            height="${graphMetrics.barHeight}"
            rx="${graphMetrics.barRadius}"
            ry="${graphMetrics.barRadius}"
          >
            ${controlledTooltips ? `<desc>${escapeHtml(tooltipText)}</desc>` : `<title>${escapeHtml(tooltipText)}</title>`}
          </rect>
          ${filterTerminalMarksOnSpan(projectMarks(segment), item.startBp, actualSpanBp).map(mark => {
            const ink = markerBarRect(mark, resolveFinalPathSegmentLengthBp(segment), { x: visualStartX, width: barWidth });
            return `<rect data-path-mark="${mark.kind}" x="${ink.x.toFixed(2)}" y="${graphMetrics.barY + 1}" width="${ink.width.toFixed(2)}" height="${graphMetrics.barHeight - 2}" rx="1.5" ry="1.5" fill="${markerColors[mark.kind]}" fill-opacity="0.92" pointer-events="none"/>`;
          }).join("")}
          ${labelPlacement && !labelPlacement.hidden
            ? `<text class="track-ctg-label${toneClass}${labelPlacement.classSuffix}"${dsSlotAttr} x="${labelPlacement.x.toFixed(2)}" y="${labelPlacement.y.toFixed(2)}"${labelPlacement.transformAttr} text-anchor="${labelPlacement.textAnchor}">${escapeHtml(graphLabelText)}</text>`
            : ""}
        </g>
      `;
    })
    .join("");
  const lengthLabelNode = normalizedLengthLabel
    ? `<text class="final-path-length-label" x="${lengthLabelX.toFixed(2)}" y="${(graphMetrics.barY + graphMetrics.textOffsetY).toFixed(2)}">${escapeHtml(normalizedLengthLabel)}</text>`
    : "";
  const rulerNodes = showRuler
    ? `
          <line class="track-ruler-line" x1="0" y1="${graphMetrics.rulerY}" x2="${innerWidth}" y2="${graphMetrics.rulerY}" />
          ${tickLines}
          ${tickLabels}
      `
    : "";

  let refTrackNodes = "";
  let refRibbonNodes = "";
  let refStatusBar = "";
  if (isDualReferenceMode) {
    const segmentVisualById = new Map();
    layoutItems.forEach((item, index, items) => {
      if (!isFinalPathCtgSegment(item.segment)) {
        return;
      }
      const segmentId = normalizeString(item.segment.segmentId);
      if (!segmentId) {
        return;
      }
      const { visualStartX, barWidth } = resolveFinalPathCtgVisualLayout(
        items,
        index,
        item,
        innerWidth,
        gapMarkerLayouts,
        visualLayouts,
      );
      segmentVisualById.set(segmentId, { visualStartX, barWidth, index });
    });

    const refMembersNormalized = normalizeFinalPathReferenceMembers(referenceView.refMembers, {
      parentChrName: referenceView.parentChrName,
      chrLength: refChrLength,
    });
    const refBarRadius = (graphMetrics.barRadius / 2).toFixed(2);
    const refBarLabelY = (graphMetrics.refBarY + graphMetrics.textOffsetY).toFixed(2);
    const refMarkY = (graphMetrics.refBarY + 1).toFixed(2);
    const refMarkHeight = Math.max(1, graphMetrics.refBarHeight - 2).toFixed(2);
    const refBarRects = refMembersNormalized.members
      .map((member) => {
        const x = (innerWidth * (member.segmentStartBp - 1)) / domainSpanBp;
        const endX = (innerWidth * member.segmentEndBp) / domainSpanBp;
        const width = Math.max(1, endX - x);
        const memberName = normalizeString(member.name || member.referenceChrName || referenceView.parentChrName) || "Reference";
        const memberLenBp = Math.max(0, member.segmentEndBp - member.segmentStartBp + 1);
        const refTooltip = `${memberName} | start=${formatIntegerEnUs(member.segmentStartBp)} | end=${formatIntegerEnUs(member.segmentEndBp)} | length=${formatIntegerEnUs(memberLenBp)} bp`;
        const tooltipAttr = controlledTooltips
          ? ` data-app-tooltip="${escapeAttr(refTooltip)}"`
          : "";
        const titleNode = !controlledTooltips
          ? `<title>${escapeHtml(refTooltip)}</title>`
          : "";
        const renderRefMarks = (marks, kind) => {
          if (!Array.isArray(marks) || marks.length === 0 || !(memberLenBp > 0)) return "";
          const filtered = kind === "tel"
            ? marks.filter((mark) => isDisplayableTelomereMark(mark, memberLenBp))
            : marks;
          return filtered
            .map((mark) => {
              const start = normalizePositiveInt(mark?.ctgStart ?? mark?.ctg_start ?? mark?.startBp ?? mark?.start_bp);
              const end = normalizePositiveInt(mark?.ctgEnd ?? mark?.ctg_end ?? mark?.endBp ?? mark?.end_bp);
              if (!start || !end || end < start || start > memberLenBp) return "";
              const high = Math.min(end, memberLenBp);
              const ink = markerBarRect({ start: start - 1, end: high }, memberLenBp, { x, width });
              const markTooltip = kind === "tel"
                ? buildTelomereMarkerTooltip(mark, { ctgStart: start, ctgEnd: high })
                : buildCentromereMarkerTooltip(mark, { ctgStart: start, ctgEnd: high, i18n: { trackControls: trackLabels } });
              const markClass = kind === "tel" ? "track-telomere-marker" : "track-centromere-marker";
              const markTooltipAttr = controlledTooltips
                ? ` data-app-tooltip="${escapeAttr(markTooltip)}"`
                : "";
              const markTitleNode = !controlledTooltips
                ? `<title>${escapeHtml(markTooltip)}</title>`
                : "";
              return `<rect class="${markClass}" data-path-mark="${kind}" data-final-path-ref-mark="${kind}" x="${ink.x.toFixed(2)}" y="${refMarkY}" width="${ink.width.toFixed(2)}" height="${refMarkHeight}" rx="1.5" ry="1.5" fill="${markerColors[kind]}" fill-opacity="0.92"${markTooltipAttr}>${markTitleNode}</rect>`;
            })
            .filter(Boolean)
            .join("");
        };
        const refMarkNodes = `${renderRefMarks(member.centromereMarks, "cen")}${renderRefMarks(member.telomereMarks, "tel")}`;
        const labelFits = memberName && width >= estimateGraphTextWidth(memberName) + 12;
        const labelNode = labelFits
          ? `<text class="track-ctg-label is-ref final-path-ref-bar-label" x="${(x + (width / 2)).toFixed(2)}" y="${refBarLabelY}" text-anchor="middle" pointer-events="none">${escapeHtml(memberName)}</text>`
          : "";
        return `<rect class="final-path-ref-bar" x="${x.toFixed(2)}" y="${graphMetrics.refBarY.toFixed(2)}" width="${width.toFixed(2)}" height="${graphMetrics.refBarHeight.toFixed(2)}" rx="${refBarRadius}" ry="${refBarRadius}" aria-label="${escapeAttr(refTooltip)}" data-final-path-ref-name="${escapeAttr(memberName)}" data-final-path-ref-start-bp="${member.segmentStartBp}" data-final-path-ref-end-bp="${member.segmentEndBp}"${tooltipAttr}>${titleNode}</rect>${refMarkNodes}${labelNode}`;
      })
      .join("");
    refTrackNodes = `<g class="final-path-ref-track" data-final-path-ref-track="1">${refBarRects}</g>`;

    const bandResult = buildFinalPathReferenceBands({
      segments,
      itemsByTupleKey: referenceView.itemsByTupleKey,
      parentChrName: referenceView.parentChrName,
      chrLength: refChrLength,
      referenceChrId: referenceView.referenceChrId,
      refMembers: refMembersNormalized.members,
      hasExplicitRefMembers: Boolean(referenceView.hasExplicitRefMembers || refMembersNormalized.hasExplicitMembers),
      trackView: alignmentTrackView || trackControls,
      resolveColorRole,
    });
    const renderShapes = buildFinalPathReferenceRenderShapes({
      bands: bandResult.bands,
      segmentVisualById,
      innerWidth,
      domainSpanBp,
      topY: graphMetrics.ribbonTopY,
      bottomY: graphMetrics.barY,
      parentChrName: referenceView.parentChrName,
      labels: referenceLabels,
    });

    if (renderShapes.mode === "dense") {
      // Batches retain shape order but can mix segments. Record one compact
      // layout index per subpath so a live drag never moves a neighbour's hit.
      const indices = renderShapes.shapes.map(shape => segmentVisualById.get(shape.band.segmentId).index);
      let start = 0;
      const batchNodes = renderShapes.batches
        .map((batch) => {
          const segmentIndices = indices.slice(start, start + batch.count).join(" ");
          start += batch.count;
          return `<path class="${batch.className}" data-fp-ref-batch="1" data-fp-ref-batch-count="${batch.count}" data-fp-ref-direction="${batch.direction}" data-fp-ref-segment-indices="${segmentIndices}" d="${batch.d}" ${batch.svgAttrs} pointer-events="none" />`;
        })
        .join("");
      const sceneId = registerFinalPathDenseScene(renderShapes.shapes, indices);
      refRibbonNodes = `<g class="final-path-ref-ribbons is-dense" data-final-path-ref-ribbons="1" data-final-path-ref-mode="dense" data-final-path-ref-count="${renderShapes.shapes.length}" data-fp-ref-scene-id="${sceneId}">
        ${batchNodes}
        <rect class="final-path-dense-hit-surface" data-final-path-dense-hit-surface="1" x="0" y="${graphMetrics.ribbonTopY}" width="${renderInnerWidth}" height="${graphMetrics.barY - graphMetrics.ribbonTopY}" fill="transparent" pointer-events="all" aria-hidden="true" />
      </g>`;
    } else {
      const polygonNodes = renderShapes.shapes
        .map((shape) => {
          const tooltipAttr = controlledTooltips && shape.tooltipText
            ? ` data-app-tooltip="${escapeAttr(shape.tooltipText)}"`
            : "";
          const titleNode = !controlledTooltips && shape.tooltipText
            ? `<title>${escapeHtml(shape.tooltipText)}</title>`
            : "";
          return `<polygon class="${shape.className}" data-fp-ref-segment-id="${escapeAttr(shape.band.segmentId)}" data-fp-ref-direction="${shape.band.effectiveReverse ? "reverse" : "forward"}" data-fp-ref-approximate="${shape.band.approximate ? "1" : "0"}" points="${shape.points}" ${shape.svgAttrs}${tooltipAttr}>${titleNode}</polygon>`;
        })
        .join("");
      refRibbonNodes = `<g class="final-path-ref-ribbons" data-final-path-ref-ribbons="1" data-final-path-ref-mode="sparse" data-final-path-ref-count="${renderShapes.shapes.length}">${polygonNodes}</g>`;
    }

    const statusNotes = [];
    let statusKind = referenceView.status || "ready";
    if (referenceView.status === "loading") {
      statusNotes.push(String(referenceLabels.loading || "Loading reference synteny evidence…"));
    } else if (referenceView.status === "error") {
      statusNotes.push(String(referenceLabels.error || "Failed to load reference synteny evidence"));
    } else {
      if (bandResult.totalAlignmentBands === 0 && bandResult.directRefBands === 0 && bandResult.queryCount > 0) {
        statusKind = "empty";
        statusNotes.push(String(referenceLabels.empty || "No reference alignment evidence for the current path"));
      } else if (bandResult.totalAlignmentBands > 0 && bandResult.visibleAlignmentBands === 0 && bandResult.directRefBands === 0) {
        statusKind = "filtered";
        statusNotes.push(
          String(referenceLabels.filteredEmpty || "No synteny ribbons match the current filters ({total} available)")
            .replace("{total}", String(bandResult.totalAlignmentBands)),
        );
      }
      if (referenceView.sourceMode === "fallback" && (referenceView.partialCoverage || bandResult.unresolvedSegmentCount > 0)) {
        statusNotes.push(String(referenceLabels.fallbackPartial || "Showing reference alignments from loaded contigs only (partial coverage)"));
      } else if (bandResult.unresolvedSegmentCount > 0 || bandResult.unlocatableSegmentCount > 0) {
        statusNotes.push(String(referenceLabels.partialCoverage || "Partial reference coverage (some segments lack alignment data)"));
      }
    }
    if (statusNotes.length > 0) {
      const retryButton = referenceView.status === "error"
        ? `<button type="button" class="button ghost tiny final-path-ref-retry" data-final-path-reference-retry="1">${escapeHtml(String(referenceLabels.retry || "Retry"))}</button>`
        : "";
      refStatusBar = `<div class="final-path-ref-status-bar${referenceView.status === "error" ? " is-error" : ""}" data-final-path-ref-status="${escapeAttr(statusKind)}"><span class="final-path-ref-status-text">${escapeHtml(statusNotes.join(" · "))}</span>${retryButton}</div>`;
    }
  }

  const refTrackLabel = normalizeString(referenceView?.parentChrName) || "Reference";
  const dualBottomLabel = normalizedAllGraphLabel
    || (normalizeString(referenceView?.targetChrName) && normalizeString(referenceView?.targetChrName) !== normalizeString(referenceView?.parentChrName)
      ? normalizeString(referenceView.targetChrName)
      : "Final Path");
  const labelGutterMarkup = isDualReferenceMode
    ? `
      <div
        class="assembly-final-path-label-spacer assembly-track-label-column is-dual-reference"
        style="width:${FINAL_PATH_LABEL_COLUMN_WIDTH_PX}px"
      >
        <div
          class="final-path-track-label-row is-ref"
          data-final-path-ref-label="1"
          style="top:${(graphMetrics.refBarY + 4).toFixed(2)}px;height:${graphMetrics.refBarHeight.toFixed(2)}px"
          data-app-tooltip="${escapeAttr(refTrackLabel)}"
          data-app-tooltip-overflow=".assembly-track-label-name"
          aria-label="${escapeAttr(`${refTrackLabel} [R]`)}"
        >${renderTrackIdentity(refTrackLabel, "ref", { roleTooltips: resolveTrackRoleTooltips(trackLabels) })}</div>
        <div
          class="final-path-track-label-row is-final-path"
          data-final-path-path-label="1"
          style="top:${(graphMetrics.barY + 4).toFixed(2)}px;height:${graphMetrics.barHeight.toFixed(2)}px"
          data-app-tooltip="${escapeAttr(dualBottomLabel)}"
          data-app-tooltip-overflow="strong"
          ${normalizedAllGraphLabel ? `data-final-path-all-graph-label="${escapeAttr(normalizedAllGraphLabel)}"` : ""}
        ><strong>${escapeHtml(dualBottomLabel)}</strong></div>
      </div>
    `
    : `
      <div
        class="assembly-final-path-label-spacer assembly-track-label-column"
        data-app-tooltip="${escapeAttr(normalizedAllGraphLabel || "Final Path")}" data-app-tooltip-overflow="strong"
        style="width:${FINAL_PATH_LABEL_COLUMN_WIDTH_PX}px"
        ${normalizedAllGraphLabel ? `data-final-path-all-graph-label="${escapeAttr(normalizedAllGraphLabel)}"` : ""}
      ><strong>${escapeHtml(normalizedAllGraphLabel || "Final Path")}</strong></div>
    `;

  return `
    <div class="assembly-final-path-layout assembly-track-layout">
      ${labelGutterMarkup}
      <div class="assembly-track-scroll assembly-final-path-svg-wrap" data-final-path-graph-viewport>
        <svg
          class="assembly-track-svg assembly-final-path-svg" ${markerVisibilityAttrs(trackControls)}
          data-final-path-graph-svg
         ${isDualReferenceMode ? ' data-final-path-dual-reference="1"' : ""}
         ${targetChrAttr}
          width="${renderInnerWidth}"
          height="${graphMetrics.height}"
          viewBox="0 0 ${renderInnerWidth} ${graphMetrics.height}"
          preserveAspectRatio="xMinYMin meet"
        >
          ${rulerNodes}
          ${refRibbonNodes}
          ${refTrackNodes}
          ${segmentNodes}
          ${lengthLabelNode}
        </svg>
      </div>
    </div>
    ${refStatusBar}
  `;
}

function buildSharedPrimaryLookup(logModel) {
  const byRowIndex = new Map();
  const byCtgId = new Map();
  const byOrigin = new Map();
  const rows = Array.isArray(logModel?.otherChrPrimaryRows) ? logModel.otherChrPrimaryRows : [];
  rows.forEach((row) => {
    const chrNames = (Array.isArray(row?.usedByChrNames) ? row.usedByChrNames : [])
      .map((name) => normalizeString(name))
      .filter(Boolean);
    const rowIndex = Number(row?.rowIndex);
    if (Number.isInteger(rowIndex) && rowIndex > 0) {
      byRowIndex.set(rowIndex, chrNames);
    }
    const assemblyCtgId = Number(row?.assemblyCtgId);
    if (Number.isInteger(assemblyCtgId) && assemblyCtgId > 0) {
      byCtgId.set(assemblyCtgId, chrNames);
    }
    const originId = normalizeString(row?.originId).toLowerCase();
    if (originId) {
      byOrigin.set(originId, chrNames);
    }
  });
  return { byRowIndex, byCtgId, byOrigin };
}

function renderFinalPathTable({
  escapeAttr,
  escapeHtml,
  finalPathEntry,
  labels,
  primaryDatasetName = "",
  ctgColorContext = {},
  targetChrName = "",
  indexHeaderLabel = "",
  logModel = null,
}) {
  const segments = normalizeFinalPathSegments(finalPathEntry);
  const datasetColorCatalog = createDatasetColorCatalog({ ...ctgColorContext, primaryDatasetName, segments });
  const normalizedTargetChrName = normalizeString(targetChrName);
  const targetChrAttr = normalizedTargetChrName
    ? ` data-final-path-target-chr-name="${escapeAttr(normalizedTargetChrName)}"`
    : "";
  const firstHeaderLabel = normalizeString(indexHeaderLabel) || labels.finalPathIndexCol || "#";
  const rowMetrics = buildFinalPathTableRowMetrics(segments);
  const isEn = labels?.locale === "en" || labels?.finalPathDetailType === "Type";
  const sharedPrimaryLookup = buildSharedPrimaryLookup(logModel);
  const sharedShortLabel = labels.finalPathLogOtherChrShort || (isEn ? "Shared" : "主轨重复");
  const summaryMarkup = canUseFinalPathLog(finalPathEntry) && logModel
    ? renderFinalPathTableSummary({
      escapeHtml,
      escapeAttr,
      labels,
      logModel,
    })
    : "";
  const rows = segments.length
    ? segments.map((segment, index) => {
      const segmentId = normalizeString(segment.segmentId) || `seg-${index + 1}`;
      const isGap = isFinalPathGapSegment(segment);
      const isRefSegment = isFinalPathRefSegment(segment);
      const resolvedColor = isGap ? null : datasetColorCatalog.resolve(segment);
      const colorRole = resolvedColor ? resolvedColor.role : "";
      const dsSlotAttr = resolvedColor ? contigDatasetSlotAttr(resolvedColor.slot, { role: colorRole }) : "";
      const roleClass = colorRole === "ref" ? " is-ref" : (colorRole === "companion" ? " is-companion" : "");
      const metrics = rowMetrics[index] || {};
      const displayName = isGap ? "Gap" : resolveFinalPathVisibleCtgName(segment);
      const fullDisplayName = isGap ? displayName : resolveFinalPathDisplayCtgName(segment);
      const originIdText = isGap ? "" : normalizeString(segment?.originId);
      const overallLenText = isGap ? "" : normalizeString(segment?.overallLen);
      const orientText = isGap ? "" : resolveFinalPathSegmentOrient(segment);
      const startValue = isGap ? "1" : normalizeString(segment?.start);
      const endValue = isGap ? "100" : normalizeString(segment?.end);
      const chrStartValue = normalizeString(metrics?.chrStart);
      const chrEndValue = normalizeString(metrics?.chrEnd);
      const orientControl = isGap
        ? `
                <select
                  data-final-path-cell="orient"
                  data-final-path-segment-id="${escapeAttr(segmentId)}"
                 ${targetChrAttr}
                  disabled
                >
                  <option value="" selected></option>
                </select>
              `
        : `
                <select
                  data-final-path-cell="orient"
                  data-final-path-segment-id="${escapeAttr(segmentId)}"
                 ${targetChrAttr}
                >
                  <option value="+" ${orientText === "+" ? "selected" : ""}>+</option>
                  <option value="-" ${orientText === "-" ? "selected" : ""}>-</option>
                </select>
              `;
      const refinementInfo = isGap ? null : describeFinalPathRefinement(segment, labels?.locale || (labels?.finalPathDetailType === "Type" ? "en" : "zh"));
      const refinementClass = refinementInfo ? " is-refined" : "";
      const refinementBadge = refinementInfo
        ? `<span class="final-path-refinement-tag" data-app-tooltip="${escapeAttr(refinementInfo.detailLines.join("\n"))}">${escapeHtml(refinementInfo.shortLabel)}</span>`
        : "";
      const sharedChrNames = !isGap && !isRefSegment
        ? (sharedPrimaryLookup.byRowIndex.get(index + 1)
          || sharedPrimaryLookup.byCtgId.get(Number(segment?.assemblyCtgId))
          || (originIdText ? sharedPrimaryLookup.byOrigin.get(originIdText.toLowerCase()) : null)
          || null)
        : null;
      const sharedTooltip = sharedChrNames
        ? (isEn
          ? (sharedChrNames.length
            ? `Repeated primary contig (also used in ${sharedChrNames.join(", ")})`
            : "Repeated primary contig")
          : (sharedChrNames.length
            ? `重复主组装 Contig（亦用于 ${sharedChrNames.join(", ")}）`
            : "重复主组装 Contig"))
        : "";
      const sharedPrimaryBadge = sharedChrNames
        ? `<span class="final-path-shared-tag" data-app-tooltip="${escapeAttr(sharedTooltip)}">${escapeHtml(sharedShortLabel)}</span>`
        : "";
      const ctgBadges = `${refinementBadge}${sharedPrimaryBadge}`;
      const rowTypeClass = isGap ? " is-gap" : `${roleClass}${refinementClass}`;
      return `
        <div data-final-path-row-id="${escapeAttr(segmentId)}" data-final-path-segment-id="${escapeAttr(segmentId)}" data-final-path-segment-type="${escapeAttr(segment.type)}"${targetChrAttr}${dsSlotAttr} class="final-path-sort-row${rowTypeClass}">
          <div class="final-path-row-index-cell">
            <span class="final-path-card-index">${index + 1}</span>
          </div>
          <div class="final-path-sort-card" data-final-path-card-body="${escapeAttr(segmentId)}"${targetChrAttr}>
            <div class="final-path-sort-card-grid">
              <div class="final-path-card-cell final-path-card-drag-cell">
                <button type="button" class="button ghost tiny final-path-row-drag-handle" data-final-path-row-drag-id="${escapeAttr(segmentId)}"${targetChrAttr} data-app-tooltip="drag">↕</button>
              </div>
              <div class="final-path-card-cell${ctgBadges ? " final-path-ctg-cell" : ""}">
                <input
                  type="text"
                  data-final-path-cell="ctg"
                  data-final-path-segment-id="${escapeAttr(segmentId)}"
                 ${targetChrAttr}
                  value="${escapeAttr(displayName)}"
                  data-app-tooltip="${escapeAttr(fullDisplayName)}" data-app-tooltip-overflow
                  autocomplete="off"
                  ${isRefSegment ? "disabled" : ""}
                />
                ${ctgBadges}
              </div>
              <div class="final-path-card-cell">
                <input
                  type="text"
                  data-final-path-cell="origin-id"
                  data-final-path-segment-id="${escapeAttr(segmentId)}"
                 ${targetChrAttr}
                  value="${escapeAttr(originIdText)}"
                  disabled
                />
              </div>
              <div class="final-path-card-cell">
                <input
                  type="text"
                  data-final-path-cell="overall-len"
                  data-final-path-segment-id="${escapeAttr(segmentId)}"
                 ${targetChrAttr}
                  value="${escapeAttr(overallLenText)}"
                  disabled
                />
              </div>
              <div class="final-path-card-cell">
                ${orientControl}
              </div>
              <div class="final-path-card-cell">
                <input
                  type="number"
                  min="1"
                  data-final-path-cell="start"
                  data-final-path-segment-id="${escapeAttr(segmentId)}"
                 ${targetChrAttr}
                  value="${escapeAttr(startValue)}"
                  ${isGap ? "disabled" : ""}
                />
              </div>
              <div class="final-path-card-cell">
                <input
                  type="number"
                  min="1"
                  data-final-path-cell="end"
                  data-final-path-segment-id="${escapeAttr(segmentId)}"
                 ${targetChrAttr}
                  value="${escapeAttr(endValue)}"
                  ${isGap ? "disabled" : ""}
                />
              </div>
              <div class="final-path-card-cell">
                <input
                  type="number"
                  min="1"
                  data-final-path-derived-cell="chr-start"
                  data-final-path-segment-id="${escapeAttr(segmentId)}"
                 ${targetChrAttr}
                  value="${escapeAttr(chrStartValue)}"
                  disabled
                />
              </div>
              <div class="final-path-card-cell">
                <input
                  type="number"
                  min="1"
                  data-final-path-derived-cell="chr-end"
                  data-final-path-segment-id="${escapeAttr(segmentId)}"
                 ${targetChrAttr}
                  value="${escapeAttr(chrEndValue)}"
                  disabled
                />
              </div>
              <div class="final-path-card-cell final-path-card-delete-cell">
                <button type="button" class="button ghost tiny danger" data-final-path-remove-row="${escapeAttr(segmentId)}"${targetChrAttr}>&#128465;</button>
              </div>
            </div>
          </div>
        </div>
      `;
    }).join("")
    : `
        <div data-final-path-empty-row="true" class="final-path-sort-row is-empty">
          <div class="final-path-row-index-cell">
            <span class="final-path-card-index">1</span>
          </div>
          <div class="final-path-sort-card final-path-sort-card-empty">
            <div class="final-path-sort-card-grid">
              <div class="final-path-card-cell final-path-card-drag-cell"></div>
              <div class="final-path-card-cell">
                <input type="text" data-final-path-empty-cell="ctg" value="" autocomplete="off"${targetChrAttr} />
              </div>
              <div class="final-path-card-cell">
                <input type="text" data-final-path-empty-cell="origin-id"${targetChrAttr} value="" disabled />
              </div>
              <div class="final-path-card-cell">
                <input type="text" data-final-path-empty-cell="overall-len"${targetChrAttr} value="" disabled />
              </div>
              <div class="final-path-card-cell">
                <input type="text" data-final-path-empty-cell="orient"${targetChrAttr} value="" disabled />
              </div>
              <div class="final-path-card-cell">
                <input type="number" data-final-path-empty-cell="start"${targetChrAttr} value="" disabled />
              </div>
              <div class="final-path-card-cell">
                <input type="number" data-final-path-empty-cell="end"${targetChrAttr} value="" disabled />
              </div>
              <div class="final-path-card-cell">
                <input type="number" data-final-path-empty-cell="chr-start"${targetChrAttr} value="" disabled />
              </div>
              <div class="final-path-card-cell">
                <input type="number" data-final-path-empty-cell="chr-end"${targetChrAttr} value="" disabled />
              </div>
              <div class="final-path-card-cell final-path-card-delete-cell"></div>
            </div>
          </div>
        </div>
      `;
  return `
    <div class="final-path-card-table-body">
      ${summaryMarkup}
      <div class="final-path-card-list-shell">
        <div class="final-path-card-list-head" role="presentation">
          <div>${escapeHtml(firstHeaderLabel)}</div>
          <div class="final-path-card-list-head-card">
            <div aria-hidden="true"></div>
            <div>${escapeHtml(labels.finalPathCtgCol || "Contig")}</div>
            <div>${escapeHtml(labels.finalPathOriginIdCol || "Origin ID")}</div>
            <div>${escapeHtml(labels.finalPathOverallLenCol || "Contig length")}</div>
            <div>${escapeHtml(labels.finalPathOrientCol || "Orientation")}</div>
            <div>${escapeHtml(labels.finalPathCtgStartCol || "Contig start")}</div>
            <div>${escapeHtml(labels.finalPathCtgEndCol || "Contig end")}</div>
            <div>${escapeHtml(labels.finalPathChrStartCol || "Path start")}</div>
            <div>${escapeHtml(labels.finalPathChrEndCol || "Path end")}</div>
            <div aria-hidden="true"></div>
          </div>
        </div>
        <div class="final-path-card-list" data-final-path-card-list${targetChrAttr}>
          ${rows}
        </div>
      </div>
      <div class="final-path-table-actions">
        <button type="button" class="button ghost final-path-add-button" data-final-path-add-row${targetChrAttr}>＋</button>
      </div>
    </div>
  `;
}

function renderPhasedFinalPathSelector({ escapeAttr, escapeHtml, labels, options = [] }) {
  const normalizedOptions = (Array.isArray(options) ? options : [])
    .map((option) => {
      const key = normalizeString(option?.key);
      const chrName = normalizeString(option?.chrName);
      if (!key || !chrName) {
        return null;
      }
      return {
        key,
        label: normalizeString(option?.label) || key,
        chrName,
        active: Boolean(option?.active),
      };
    })
    .filter(Boolean);
  if (!normalizedOptions.length) {
    return "";
  }
  const label = labels.finalPathPhasedSelector || "Haplotype path";
  const activeOption = normalizedOptions.find((option) => option.active) || normalizedOptions[0];
  return `
    <div
      class="final-path-phased-selector"
      data-phased-final-path-menu="true"
      data-phased-final-path-current-key="${escapeAttr(activeOption.key)}"
    >
      <button
        type="button"
        class="button ghost tiny final-path-phased-selector-toggle"
        data-phased-final-path-toggle="true"
        aria-label="${escapeAttr(label)}"
        aria-expanded="false"
      >${escapeHtml(activeOption.label || activeOption.key)} <span aria-hidden="true">▾</span></button>
      <div class="final-path-phased-selector-menu is-hidden" data-phased-final-path-options="true">
        ${normalizedOptions.map((option) => `
        <button
          type="button"
          class="final-path-phased-selector-option${option.active ? " is-active" : ""}"
          data-phased-final-path-key="${escapeAttr(option.key)}"
          data-phased-final-path-chr-name="${escapeAttr(option.chrName)}"
          aria-selected="${option.active ? "true" : "false"}"
          data-app-tooltip="${escapeAttr(option.chrName)}"
        >${escapeHtml(option.label || option.key)}</button>
      `).join("")}
      </div>
    </div>
  `;
}

export function renderFinalPathCard(
  {
    projectName,
    chrName,
    finalPathEntry,
    viewMode = "graph",
    trackView = null,
    alignmentTrackView = null,
    referenceView = null,
    trackViewportPx = null,
    primaryDatasetName = "",
    ctgColorContext = {},
    graphOffsetsByChr = null,
    graphAddonByChr = {},
    degapRuntimeBody = "",
    finalPathToastBody = "",
    manualRefinementBody = "",
    canExportFasta = true,
    canExportManualRefinement = false,
    canExportDegapJobs = false,
    finalPathLogModel = null,
    phasedFinalPathOptions = [],
    finalPathEntries = [],
    grtBaselineRestore = null,
    finalPathHistory = null,
    controlledTooltips = false,
  },
  deps = {},
) {
  const escapeHtml = typeof deps.escapeHtml === "function"
    ? deps.escapeHtml
    : (value) => String(value);
  const escapeAttr = typeof deps.escapeAttr === "function"
    ? deps.escapeAttr
    : (value) => String(value);
  const i18n = deps.i18n || {};
  const labels = i18n.page || {};
  const trackLabels = i18n.trackControls || {};
  const referenceLabels = i18n.finalPathReference || {};
  const normalizedProjectName = normalizeString(projectName) || "project";
  const normalizedChrName = normalizeString(chrName || finalPathEntry?.chrName);
  if (!normalizedChrName) {
    return "";
  }
  const displayEntries = (Array.isArray(finalPathEntries) ? finalPathEntries : [])
    .map((entry) => {
      const entryChrName = normalizeString(entry?.chrName || entry?.finalPathEntry?.chrName);
      const entryFinalPath = entry?.finalPathEntry || null;
      if (!entryChrName || !entryFinalPath) {
        return null;
      }
      return {
        key: normalizeString(entry?.key),
        label: normalizeString(entry?.label) || entryChrName,
        chrName: entryChrName,
        finalPathEntry: entryFinalPath,
        finalPathLogModel: entry?.finalPathLogModel || null,
      };
    })
    .filter(Boolean);
  const normalizedViewMode = normalizeViewMode(viewMode);
  const title = `${normalizedProjectName}_${normalizedChrName} Final Path`;
  const graphLabel = String(labels.finalPathGraph || "Graph");
  const tableLabel = String(labels.finalPathTable || "Table");
  const phasedSelector = renderPhasedFinalPathSelector({
    escapeAttr,
    escapeHtml,
    labels,
    options: phasedFinalPathOptions,
  });
  const exportMenu = renderFinalPathExportMenu({
    escapeHtml,
    labels,
    canExportFasta,
    canExportManualRefinement,
    canExportDegapJobs,
  });
  const trackControlLabels = {
    minTickUnitLabel: String(trackLabels.minTickUnitKb || "Min Tick Unit (kb)"),
    maxTickCountLabel: String(trackLabels.maxTickCount || "Max Tick Count"),
    openMinTickUnitLabel: String(trackLabels.openOptionCandidates || "Open {label} candidates").replace(
      "{label}",
      String(trackLabels.minTickUnitKb || "Min Tick Unit (kb)"),
    ),
    openMaxTickCountLabel: String(trackLabels.openOptionCandidates || "Open {label} candidates").replace(
      "{label}",
      String(trackLabels.maxTickCount || "Max Tick Count"),
    ),
  };
  const trackControls = resolveTrackPrefs({
    minTickUnitKb: DEFAULT_MIN_TICK_UNIT_KB,
    maxTickCount: DEFAULT_MAX_TICK_COUNT,
    ...(trackView || {}),
  });
  const isAllMode = displayEntries.length > 1;
  const singleEntry = displayEntries[0] || {
    key: "",
    label: normalizedChrName,
    chrName: normalizedChrName,
    finalPathEntry,
    finalPathLogModel,
  };
  const canRestoreGrtBaseline = !isAllMode
    && grtBaselineRestore?.available === true
    && normalizeString(grtBaselineRestore?.targetChrName) === normalizeString(singleEntry.chrName);
  const restoreGrtBaselineDisabled = grtBaselineRestore?.current === true;
  const restoreGrtBaselineHint = restoreGrtBaselineDisabled
    ? (labels.finalPathRestoreGrtBaselineCurrent || "Already using the precomputed path")
    : (labels.finalPathRestoreGrtBaselineHint || "Restore the imported precomputed Final Path");
  const restoreAction = canRestoreGrtBaseline
    ? `<button
        type="button"
        class="button ghost tiny final-path-restore-grt-baseline"
        data-final-path-restore-grt-baseline="${escapeAttr(singleEntry.chrName)}"
        aria-label="${escapeAttr(restoreGrtBaselineHint)}"
        data-app-tooltip="${escapeAttr(restoreGrtBaselineHint)}"
        ${restoreGrtBaselineDisabled ? "disabled" : ""}
      >${escapeHtml(labels.finalPathRestoreGrtBaseline || "↺ Precomputed path")}</button>`
    : "";
  const historyControls = renderFinalPathHistoryControls({
    escapeAttr,
    history: finalPathHistory,
    i18n,
    targetChrNames: displayEntries.length ? displayEntries.map((entry) => entry.chrName) : [singleEntry.chrName],
  });
  const headControls = normalizedViewMode === "graph"
    ? renderFinalPathHeadControls({
      escapeAttr,
      escapeHtml,
      ariaLabel: `${title} controls`,
      labels: trackControlLabels,
      trackControls,
      historyControls,
      restoreAction,
      exportMenu,
    })
    : `<div class="final-path-card-head-controls is-table-mode">${historyControls}${restoreAction}${exportMenu}</div>`;

  const renderSingleBody = (entry, { allMode = false } = {}) => {
    const entryLogModel = normalizedViewMode === "table" && canUseFinalPathLog(entry.finalPathEntry)
      ? (entry.finalPathLogModel || buildFinalPathLogModel({
        chrName: entry.chrName,
        finalPathEntry: entry.finalPathEntry,
        primaryDatasetName,
      }))
      : null;
    const bodyMarkup = normalizedViewMode === "table"
      ? renderFinalPathTable({
        escapeAttr,
        escapeHtml,
        finalPathEntry: entry.finalPathEntry,
        labels,
        primaryDatasetName,
        ctgColorContext,
        targetChrName: allMode ? entry.chrName : "",
        indexHeaderLabel: allMode ? entry.label : "",
        logModel: entryLogModel,
      })
      : renderFinalPathGraph({
        escapeAttr,
        escapeHtml,
        finalPathEntry: entry.finalPathEntry,
        trackControls,
        trackViewportPx,
        primaryDatasetName,
        ctgColorContext,
        graphOffsets: graphOffsetsByChr?.get(entry.chrName),
        targetChrName: allMode ? entry.chrName : "",
        allGraphLabel: allMode ? entry.label : "",
        labels,
        trackLabels,
        referenceLabels,
        referenceView: allMode ? null : referenceView,
        alignmentTrackView,
        controlledTooltips,
      });
    const graphAddon = normalizedViewMode === "graph"
      && graphAddonByChr
      && typeof graphAddonByChr === "object"
      && !Array.isArray(graphAddonByChr)
        ? String(graphAddonByChr[entry.chrName] || "")
        : "";
    const bodyWithAddon = `${bodyMarkup}${graphAddon}`;
    if (!allMode) {
      return bodyWithAddon;
    }
    return `
      <section class="final-path-all-card is-${escapeAttr(normalizedViewMode)}" data-final-path-all-card="${escapeAttr(entry.chrName)}" data-final-path-target-chr-name="${escapeAttr(entry.chrName)}">
        ${bodyWithAddon}
      </section>
    `;
  };

  const body = isAllMode
    ? `<div class="final-path-all-card-stack" data-final-path-all-stack="true">${displayEntries.map((entry) => renderSingleBody(entry, { allMode: true })).join("")}</div>`
    : renderSingleBody(singleEntry);

  const showReferenceToggle = normalizedViewMode === "graph" && !isAllMode && referenceView?.available === true;
  const referenceToggleActive = referenceView?.enabled === true;
  const referenceToggleHint = String(referenceLabels.toggleHint || "Reference synteny track");
  const referenceTogglePill = showReferenceToggle
    ? `<button type="button" class="end-marker-pill is-ref-synteny${referenceToggleActive ? " is-active" : ""}" data-final-path-reference-toggle="1" aria-pressed="${referenceToggleActive ? "true" : "false"}" data-app-tooltip="${escapeAttr(referenceToggleHint)}" aria-label="${escapeAttr(referenceToggleHint)}"><span class="end-marker-pill-dot" aria-hidden="true"></span><span class="end-marker-pill-text">Ref [R]</span></button>`
    : "";

  return `
    <article class="card final-path-card" data-final-path-view-mode="${escapeAttr(normalizedViewMode)}" data-final-path-target-chr-name="${escapeAttr(singleEntry.chrName)}">
      <div class="assembly-members-panel-head final-path-card-head">
        <div class="final-path-card-title-row">
          <strong>${escapeHtml(title)}</strong>
          ${phasedSelector}
          ${normalizedViewMode === "graph" ? `<span class="end-marker-controls">${markerCheckboxes(trackControls, trackLabels, escapeHtml)}${referenceTogglePill}</span>` : ""}
          <div class="final-path-card-toggle" role="tablist" aria-label="${escapeAttr(title)}">
            <button
              type="button"
              class="button ghost tiny${normalizedViewMode === "graph" ? " is-active" : ""} final-path-card-toggle-button"
              data-final-path-view-mode="graph"
            >${escapeHtml(graphLabel)}</button>
            <button
              type="button"
              class="button ghost tiny${normalizedViewMode === "table" ? " is-active" : ""} final-path-card-toggle-button"
              data-final-path-view-mode="table"
            >${escapeHtml(tableLabel)}</button>
          </div>
        </div>
        ${headControls}
      </div>
      <div class="final-path-card-body">
        ${String(finalPathToastBody || "")}
        ${String(degapRuntimeBody || "")}
        ${body}
        ${String(manualRefinementBody || "")}
      </div>
    </article>
  `;
}
