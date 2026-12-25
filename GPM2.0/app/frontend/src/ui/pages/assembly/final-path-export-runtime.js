import { collectFinalPathSourceCtgs } from "./final-path-presentation.js";
import { snapshotWithoutFinalPathSelection } from "./final-path-selection-runtime.js";
import { buildDatasetSlotExportCss, getContigPalette } from "./contig-colors.js";
import { getGraphFontSize } from "../../../services/app-settings.js";
import {
  getCurrentChrFinalPath,
  isFinalPathGapSegment,
  resolveCurrentFinalPathChrName,
  resolveFinalPathSegmentDisplayName,
  resolveFinalPathSegmentLengthBp,
} from "./final-path-state.js";
import { renderFinalPathCard } from "./final-path-card.js";
import { resolveFinalPathReferenceEligibility } from "./final-path-reference.js";
import { resolveFinalPathReferenceEvidenceForExport } from "./final-path-reference-runtime.js";
import { pickDirectoryPath, pickSaveFilePath } from "../../../services/backend-api.js";
import {
  exportDegapJobs,
  exportFinalPathFasta,
  exportFinalPathAgp,
  exportManualRefinement,
  writeFinalPathExportBinaryFile,
  writeFinalPathExportTextFile,
} from "../../../services/workflow-api.js";
import { buildDegapExportPayload } from "./degap-runtime.js";
import { normalizeDegapRuntimeState } from "./degap-state.js";
import {
  buildManualRefinementExportBaseName,
  buildManualRefinementExportRequest,
  buildManualRefinementServerCommand,
  extractFileName,
  normalizeManualRefinementState,
} from "./manual-refinement-state.js";
import {
  bindDelegatedDelayedFloatingClose,
  cancelDelayedFloatingClose,
} from "../floating-menu-runtime.js";

const FINAL_PATH_EXPORT_BOUND = Symbol("finalPathExportBound");
const FINAL_PATH_EXPORT_CLOSE_TIMER = "__finalPathExportCloseTimer";
const FINAL_PATH_FALLBACK_CARD_CONTENT_INSET_PX = 22;
const FINAL_PATH_FALLBACK_CARD_LAYOUT_OFFSET_PX = 138;
function finalPathExportSvgStyleText(svgMarkup = "") {
  const palette = getContigPalette();
  const observedSlots = [...String(svgMarkup || "").matchAll(/data-ctg-ds-slot="(\d+)"/g)]
    .map((match) => Number(match[1]));
  const datasetSlotCss = buildDatasetSlotExportCss({ slots: observedSlots, palette });
  return [
    ".assembly-track-svg{display:block;background:#fff;font-family:system-ui,Segoe UI,Microsoft YaHei,sans-serif;}",
    ".track-ruler-line{stroke:#5f5f5f;stroke-width:1;}",
    ".track-tick-guide{stroke-dasharray:3,3;stroke-width:1;stroke:#d7d7d7;}",
    ".track-tick-guide.is-major{stroke:#8d8d8d;}",
    ".track-tick-guide.is-minor{display:none;}",
    `.track-tick-label{fill:#666;font-size:${getGraphFontSize() * 0.917}px;}`,
    `.track-ctg{fill:${palette.primary.fill};stroke:${palette.primary.stroke};stroke-width:1;}`,
    ".track-ctg.is-active{fill:#b9d0ea;stroke:#38516c;}",
    `.track-ctg.is-ref,.track-ctg.is-ref.is-active{fill:${palette.ref.fill};stroke:${palette.ref.stroke};}`,
    `.track-ctg.is-companion{fill:${palette.companion.fill};stroke:${palette.companion.stroke};}`,
    ".track-ctg.is-companion.is-active{fill:#dccba4;stroke:#725d39;}",
    `.track-ctg-label{fill:${palette.primary.text};font-size:${getGraphFontSize()}px;font-weight:700;}`,
    `.track-ctg-label.is-ref{fill:${palette.ref.text};}`,
    `.track-ctg-label.is-companion{fill:${palette.companion.text};}`,
    datasetSlotCss,
    ".track-ctg.is-refined,.track-ctg.is-refined[data-ctg-ds-slot]{stroke:#2b6cb0;stroke-width:1.5;}",
    `.track-ctg-label.is-outside{font-size:${getGraphFontSize() * 0.917}px;}`,
    ".final-path-gap-marker{fill:#ffffff;stroke:#1b1b1b;stroke-width:1;}",
    `.final-path-gap-label{fill:#1b1b1b;font-size:${getGraphFontSize()}px;font-weight:700;}`,
    `.final-path-ref-bar{fill:${palette.ref.fill};stroke:${palette.ref.stroke};stroke-width:1;}`,
    ".final-path-ref-ribbon{stroke-width:1;}",
    `.final-path-ref-ribbon.is-direct-ref{fill:rgba(180,188,198,0.45);stroke:${palette.ref.stroke};stroke-dasharray:4,2;}`,
    `.final-path-export-row-label{fill:#1e293b;font-size:${getGraphFontSize()}px;font-weight:700;}`,
    ".final-path-export-row-label.is-ref{fill:#475569;}",
    ".final-path-export-gutter-divider{stroke:#e2e8f0;stroke-width:1;}",
  ].filter(Boolean).join("");
}

function hasBoundFinalPathExportAncestor(host) {
  let ancestor = host?.parentElement || host?.parentNode || null;
  while (ancestor) {
    if (ancestor[FINAL_PATH_EXPORT_BOUND]) {
      return true;
    }
    ancestor = ancestor.parentElement || ancestor.parentNode || null;
  }
  return false;
}

function normalizeString(value) {
  return String(value || "").trim();
}

function resolveFinalPathExportCanvasScale() {
  const deviceScale = Number(globalThis.devicePixelRatio || 1);
  if (Number.isFinite(deviceScale) && deviceScale > 2) {
    return deviceScale;
  }
  return 2;
}

function resolveFinalPathExportDisplayName(segment) {
  return isFinalPathGapSegment(segment) ? "Gap" : resolveFinalPathSegmentDisplayName(segment);
}

function resolveFinalPathSegmentOrient(segment) {
  if (isFinalPathGapSegment(segment)) {
    return "NA";
  }
  return Number(segment?.start) > Number(segment?.end) ? "-" : "+";
}

export function buildFinalPathExportBaseName({ projectName, chrName }) {
  const normalizedProjectName = normalizeString(projectName) || "project";
  const normalizedChrName = normalizeString(chrName);
  return `${normalizedProjectName}_${normalizedChrName}_path`;
}

function padExportTimestampPart(value) {
  return String(Math.trunc(Number(value) || 0)).padStart(2, "0");
}

export function formatExportTimestamp(value = new Date()) {
  const date = value instanceof Date ? value : new Date(value);
  if (!(date instanceof Date) || Number.isNaN(date.getTime())) {
    return "";
  }
  return [
    String(date.getFullYear()).padStart(4, "0"),
    padExportTimestampPart(date.getMonth() + 1),
    padExportTimestampPart(date.getDate()),
    padExportTimestampPart(date.getHours()),
    padExportTimestampPart(date.getMinutes()),
    padExportTimestampPart(date.getSeconds()),
  ].join("");
}

function normalizeExportTimestamp(value) {
  const text = normalizeString(value);
  if (/^\d{14}$/.test(text)) {
    return text;
  }
  return formatExportTimestamp(value);
}

export function resolveExportTimestamp(deps = {}) {
  const source = typeof deps.getExportTimestamp === "function"
    ? deps.getExportTimestamp()
    : deps.exportTimestamp;
  return normalizeExportTimestamp(source) || formatExportTimestamp(new Date());
}

export function buildTimestampedExportBaseName(baseName, timestamp) {
  const normalizedBaseName = normalizeString(baseName) || "project";
  const normalizedTimestamp = normalizeExportTimestamp(timestamp);
  return normalizedTimestamp ? `${normalizedBaseName}_${normalizedTimestamp}` : normalizedBaseName;
}

export function appendTimestampToOutputPath(outputPath, timestamp) {
  const normalizedPath = normalizeString(outputPath);
  const normalizedTimestamp = normalizeExportTimestamp(timestamp);
  if (!normalizedPath || !normalizedTimestamp) {
    return normalizedPath;
  }
  const separatorIndex = Math.max(normalizedPath.lastIndexOf("/"), normalizedPath.lastIndexOf("\\"));
  const directoryPrefix = separatorIndex >= 0 ? normalizedPath.slice(0, separatorIndex + 1) : "";
  const fileName = separatorIndex >= 0 ? normalizedPath.slice(separatorIndex + 1) : normalizedPath;
  if (!fileName) {
    return normalizedPath;
  }
  const extensionIndex = fileName.lastIndexOf(".");
  const stem = extensionIndex > 0 ? fileName.slice(0, extensionIndex) : fileName;
  const extension = extensionIndex > 0 ? fileName.slice(extensionIndex) : "";
  if (/_\d{14}$/.test(stem)) {
    return normalizedPath;
  }
  return `${directoryPrefix}${stem}_${normalizedTimestamp}${extension}`;
}

export function buildFinalPathTsvText(finalPathEntry) {
  const rows = [
    "#\tCtg\tOrigin ID\toverall_len\torient\tCtg_start\tCtg_end\tChr_start\tChr_end",
  ];
  let chrCursor = 1;
  const segments = Array.isArray(finalPathEntry?.segments) ? finalPathEntry.segments : [];
  segments.forEach((segment, index) => {
    const chrStart = chrCursor;
    const chrEnd = chrStart + Math.max(0, resolveFinalPathSegmentLengthBp(segment)) - 1;
    chrCursor = chrEnd + 1;
    if (isFinalPathGapSegment(segment)) {
      rows.push(`${index + 1}\tGap\tNA\t100\tNA\t1\t100\t${chrStart}\t${chrEnd}`);
      return;
    }
    rows.push([
      index + 1,
      resolveFinalPathExportDisplayName(segment),
      normalizeString(segment?.originId),
      normalizeString(segment?.overallLen),
      resolveFinalPathSegmentOrient(segment),
      normalizeString(segment?.start),
      normalizeString(segment?.end),
      chrStart,
      chrEnd,
    ].join("\t"));
  });
  return `${rows.join("\n")}\n`;
}

export function resolveFinalPathViewportSnapshot({ viewportNode, svgNode }) {
  return {
    width: Number(viewportNode?.clientWidth || 0),
    height: Number(viewportNode?.clientHeight || 0),
    scrollLeft: Number(viewportNode?.scrollLeft || 0),
    scrollTop: Number(viewportNode?.scrollTop || 0),
    svgMarkup: snapshotWithoutFinalPathSelection(svgNode),
  };
}

function joinOutputPath(directoryPath, fileName) {
  const base = String(directoryPath || "").trim().replace(/[\\/]+$/, "");
  if (!base) {
    return String(fileName || "").trim();
  }
  const separator = base.includes("\\") ? "\\" : "/";
  return `${base}${separator}${String(fileName || "").trim()}`;
}

function escapeHtml(value) {
  return String(value)
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;");
}

function escapeAttr(value) {
  return escapeHtml(value).replaceAll('"', "&quot;");
}

function normalizePositiveNumber(value, fallback = 0) {
  const numeric = Number(value);
  return Number.isFinite(numeric) && numeric > 0 ? numeric : fallback;
}

function normalizeDatasetId(value) {
  const numeric = Number(value);
  return Number.isFinite(numeric) && numeric > 0 ? numeric : null;
}

function getCurrentProject(state) {
  const projectId = Number(state?.session?.projectId || 0);
  if (!projectId || !Array.isArray(state?.initializer?.existingProjects)) {
    return null;
  }
  return state.initializer.existingProjects.find((project) => Number(project?.projectId || 0) === projectId) || null;
}

function isDatasetFastaAvailable(datasets, datasetId) {
  const normalizedDatasetId = normalizeDatasetId(datasetId);
  if (normalizedDatasetId === null || !Array.isArray(datasets)) {
    return false;
  }
  const matched = datasets.find((dataset) => Number(dataset?.datasetId || 0) === normalizedDatasetId);
  if (!matched) {
    return true;
  }
  return matched.fastaAvailable !== false;
}

function canProjectExportFinalPathFasta(state) {
  if (state?.assembly?.grtProjectView?.backbone?.fasta_available === false) return false;
  const currentProject = getCurrentProject(state);
  if (!currentProject) {
    return true;
  }
  const datasetIds = [
    normalizeDatasetId(currentProject.primaryDatasetId),
    ...(Array.isArray(currentProject.supportDatasetIds) ? currentProject.supportDatasetIds : [])
      .map((datasetId) => normalizeDatasetId(datasetId)),
  ].filter((datasetId) => datasetId !== null);
  if (!datasetIds.length) {
    return false;
  }
  return datasetIds.every((datasetId) =>
    isDatasetFastaAvailable(state?.initializer?.datasets || [], datasetId),
  );
}

function getDatasetNameById(datasets, datasetId) {
  const normalizedDatasetId = Number(datasetId || 0);
  if (!normalizedDatasetId || !Array.isArray(datasets)) {
    return "";
  }
  const matched = datasets.find((dataset) => Number(dataset?.datasetId || 0) === normalizedDatasetId);
  return String(matched?.name || matched?.label || "");
}

function resolveFallbackFinalPathTrackViewportPx({ host, deps = {} }) {
  const measuredViewportPx = normalizePositiveNumber(deps.getMeasuredTrackViewportPx?.(), 0);
  if (measuredViewportPx > 0) {
    return Math.round(measuredViewportPx);
  }
  const primaryTrackViewportPx = normalizePositiveNumber(
    host?.querySelector?.(".assembly-track-scroll[data-track-role='primary']")?.clientWidth,
    0,
  );
  if (primaryTrackViewportPx > 0) {
    return Math.round(primaryTrackViewportPx);
  }
  const docPrimaryTrackViewportPx = normalizePositiveNumber(
    globalThis.document?.querySelector?.(".assembly-track-scroll[data-track-role='primary']")?.clientWidth,
    0,
  );
  if (docPrimaryTrackViewportPx > 0) {
    return Math.round(docPrimaryTrackViewportPx);
  }
  return 0;
}

function resolveElementOuterWidthPx(node) {
  const rectWidth = normalizePositiveNumber(node?.getBoundingClientRect?.().width, 0);
  if (rectWidth > 0) {
    return Math.round(rectWidth);
  }
  const offsetWidth = normalizePositiveNumber(node?.offsetWidth, 0);
  if (offsetWidth > 0) {
    return Math.round(offsetWidth);
  }
  const clientWidth = normalizePositiveNumber(node?.clientWidth, 0);
  if (clientWidth > 0) {
    return Math.round(clientWidth + 2);
  }
  return 0;
}

function resolveFallbackFinalPathCardWidthPx({ host, trackViewportPx = 0 }) {
  const liveCardOuterWidth = resolveElementOuterWidthPx(host?.querySelector?.(".final-path-card"));
  if (liveCardOuterWidth > 0) {
    return liveCardOuterWidth;
  }
  const documentCardOuterWidth = resolveElementOuterWidthPx(globalThis.document?.querySelector?.(".final-path-card"));
  if (documentCardOuterWidth > 0) {
    return documentCardOuterWidth;
  }
  const liveCardBodyWidth = normalizePositiveNumber(host?.querySelector?.(".final-path-card-body")?.clientWidth, 0);
  if (liveCardBodyWidth > 0) {
    return Math.round(liveCardBodyWidth + FINAL_PATH_FALLBACK_CARD_CONTENT_INSET_PX);
  }
  const documentCardBodyWidth = normalizePositiveNumber(
    globalThis.document?.querySelector?.(".final-path-card-body")?.clientWidth,
    0,
  );
  if (documentCardBodyWidth > 0) {
    return Math.round(documentCardBodyWidth + FINAL_PATH_FALLBACK_CARD_CONTENT_INSET_PX);
  }
  const derivedCardWidth = normalizePositiveNumber(trackViewportPx, 0);
  if (derivedCardWidth > 0) {
    return Math.round(
      derivedCardWidth
      + FINAL_PATH_FALLBACK_CARD_LAYOUT_OFFSET_PX
      + FINAL_PATH_FALLBACK_CARD_CONTENT_INSET_PX,
    );
  }
  return 0;
}

function buildDualReferenceExportRowLabels(referenceView) {
  if (!referenceView?.enabled) {
    return null;
  }
  const graphScale = Math.max(1, getGraphFontSize() / 12);
  const parentChrName = normalizeString(referenceView.parentChrName) || "Reference";
  const targetChrName = normalizeString(referenceView.targetChrName);
  const bottomLabel = targetChrName && targetChrName !== parentChrName
    ? targetChrName
    : "Final Path";
  return {
    gutterWidth: 136,
    rows: [
      { label: `${parentChrName} [R]`, y: (46 + 11) * graphScale, isRef: true },
      { label: bottomLabel, y: (132 + 11) * graphScale, isRef: false },
    ],
  };
}

function buildFallbackFinalPathGraphCardHtml({
  state,
  finalPathEntry,
  trackViewportPx = 0,
  referenceView = null,
}) {
  const assembly = state?.assembly || {};
  const currentProject = getCurrentProject(state);
  const primaryDatasetName = getDatasetNameById(
    state?.initializer?.datasets || [],
    currentProject?.primaryDatasetId,
  );
  return renderFinalPathCard(
    {
      projectName: state?.session?.projectName || state?.session?.projectId || "project",
      chrName: resolveCurrentFinalPathChrName(assembly) || finalPathEntry?.chrName,
      finalPathEntry,
      viewMode: "graph",
      trackView: { ...assembly.finalPathTrackView, showTelomeres: assembly.trackView?.showTelomeres,
        showCentromeres: assembly.trackView?.showCentromeres },
      alignmentTrackView: assembly.trackView,
      referenceView,
      trackViewportPx,
      primaryDatasetName,
      ctgColorContext: { primaryDatasetId: currentProject?.primaryDatasetId,
        supportDatasetIds: currentProject?.supportDatasetIds || [],
        datasets: state?.initializer?.datasets || [],
        primaryCtgs: assembly.chrCtgs, supportCtgs: assembly.supportChrCtgs,
        supportMirroredCtgs: assembly.supportMirroredCtgs, sourceCtgs: collectFinalPathSourceCtgs(assembly),
        markerSources: assembly.finalPathMarkerSources },
      controlledTooltips: false,
    },
    {
      escapeAttr,
      escapeHtml,
      i18n: {},
    },
  );
}

function resolveHtmlStringFinalPathViewportSnapshot(graphCardHtml, trackViewportPx = 0, exportRowLabels = null) {
  const svgMarkup = String(graphCardHtml.match(/<svg\b[^>]*data-final-path-graph-svg[^>]*>[\s\S]*?<\/svg>/i)?.[0] || "");
  const resolvedViewportWidth = normalizePositiveNumber(trackViewportPx, 0);
  const defaultHeight = exportRowLabels ? Math.round(216 * Math.max(1, getGraphFontSize() / 12)) : 154;
  return {
    width: resolvedViewportWidth || normalizePositiveNumber(svgMarkup.match(/\bwidth="([^"]+)"/i)?.[1], 1200),
    height: normalizePositiveNumber(svgMarkup.match(/\bheight="([^"]+)"/i)?.[1], defaultHeight),
    scrollLeft: 0,
    scrollTop: 0,
    svgMarkup,
    ...(exportRowLabels ? { exportRowLabels } : {}),
  };
}

function resolveFallbackFinalPathViewportSnapshot({
  host,
  state,
  finalPathEntry,
  deps = {},
  referenceView = null,
  viewportOverride = null,
}) {
  const trackViewportPx = normalizePositiveNumber(viewportOverride?.width, 0)
    || resolveFallbackFinalPathTrackViewportPx({ host, deps });
  const fallbackCardWidthPx = resolveFallbackFinalPathCardWidthPx({ host, trackViewportPx });
  const exportRowLabels = buildDualReferenceExportRowLabels(referenceView);
  const graphCardHtml = buildFallbackFinalPathGraphCardHtml({
    state,
    finalPathEntry,
    trackViewportPx,
    referenceView,
  });
  const doc = globalThis.document;
  if (doc?.createElement && doc?.body?.appendChild) {
    const container = doc.createElement("div");
    try {
      if (container?.style) {
        container.style.position = "absolute";
        container.style.left = "-100000px";
        container.style.top = "0";
        container.style.visibility = "hidden";
        container.style.pointerEvents = "none";
        container.style.width = `${normalizePositiveNumber(
          fallbackCardWidthPx,
          normalizePositiveNumber(globalThis.window?.innerWidth, 1200),
        )}px`;
      }
      container.innerHTML = graphCardHtml;
      doc.body.appendChild(container);
      const snapshot = resolveFinalPathViewportSnapshot({
        viewportNode: container.querySelector?.("[data-final-path-graph-viewport]"),
        svgNode: container.querySelector?.("[data-final-path-graph-svg]"),
      });
      if (
        snapshot.width > 0
        && snapshot.height > 0
        && String(snapshot.svgMarkup || "").trim().startsWith("<svg")
      ) {
        const svgHeight = normalizePositiveNumber(snapshot.svgMarkup.match(/\bheight="([^"]+)"/i)?.[1], snapshot.height);
        return {
          ...snapshot,
          width: normalizePositiveNumber(viewportOverride?.width, 0) || snapshot.width,
          height: Math.max(svgHeight, normalizePositiveNumber(viewportOverride?.height, 0) || snapshot.height),
          scrollLeft: Math.max(0, Number(viewportOverride?.scrollLeft ?? snapshot.scrollLeft ?? 0)),
          scrollTop: Math.max(0, Number(viewportOverride?.scrollTop ?? snapshot.scrollTop ?? 0)),
          ...(exportRowLabels ? { exportRowLabels } : {}),
        };
      }
    } finally {
      if (typeof container.remove === "function") {
        container.remove();
      } else if (typeof doc.body.removeChild === "function") {
        try {
          doc.body.removeChild(container);
        } catch {
          // ignore cleanup failures for detached test stubs
        }
      }
    }
  }
  const htmlSnapshot = resolveHtmlStringFinalPathViewportSnapshot(graphCardHtml, trackViewportPx, exportRowLabels);
  if (!viewportOverride) {
    return htmlSnapshot;
  }
  return {
    ...htmlSnapshot,
    width: normalizePositiveNumber(viewportOverride.width, 0) || htmlSnapshot.width,
    height: Math.max(htmlSnapshot.height, normalizePositiveNumber(viewportOverride.height, 0)),
    scrollLeft: Math.max(0, Number(viewportOverride.scrollLeft || 0)),
    scrollTop: Math.max(0, Number(viewportOverride.scrollTop || 0)),
  };
}

function resolveEffectiveFinalPathViewportSnapshot({ host, state, finalPathEntry, deps = {} }) {
  const liveSnapshot = resolveFinalPathViewportSnapshot({
    viewportNode: host?.querySelector?.("[data-final-path-graph-viewport]"),
    svgNode: host?.querySelector?.("[data-final-path-graph-svg]"),
  });
  if (
    liveSnapshot.width > 0
    && liveSnapshot.height > 0
    && String(liveSnapshot.svgMarkup || "").trim().startsWith("<svg")
  ) {
    return liveSnapshot;
  }
  return resolveFallbackFinalPathViewportSnapshot({
    host,
    state,
    finalPathEntry,
    deps,
  });
}

async function resolveEffectiveFinalPathViewportSnapshotAsync({
  host,
  state,
  finalPathEntry,
  store = null,
  deps = {},
}) {
  const eligibility = resolveFinalPathReferenceEligibility(state?.assembly);
  if (!eligibility.enabled) {
    return resolveEffectiveFinalPathViewportSnapshot({ host, state, finalPathEntry, deps });
  }
  const resolvedReferenceView = await resolveFinalPathReferenceEvidenceForExport({
    state,
    finalPathEntry,
    store,
    deps,
  });
  const liveViewport = host?.querySelector?.("[data-final-path-graph-viewport]");
  const liveWidth = normalizePositiveNumber(liveViewport?.clientWidth, 0);
  const liveHeight = normalizePositiveNumber(liveViewport?.clientHeight, 0);
  const viewportOverride = liveWidth > 0
    ? {
      width: liveWidth,
      height: liveHeight,
      scrollLeft: Math.max(0, Number(liveViewport?.scrollLeft || 0)),
      scrollTop: Math.max(0, Number(liveViewport?.scrollTop || 0)),
    }
    : null;
  // Share the scene builder across live Graph and Table-triggered exports so
  // resolved reference evidence, light styles, and clean non-drag geometry match.
  return resolveFallbackFinalPathViewportSnapshot({
    host,
    state,
    finalPathEntry,
    deps,
    referenceView: resolvedReferenceView,
    viewportOverride,
  });
}

function createFinalPathExportJob({ kind, chrName, targetPath, steps, displaySteps }) {
  return {
    open: true,
    kind,
    chrName,
    status: "running",
    currentStep: "",
    completedOutputs: [],
    completedStepIds: [],
    error: "",
    cancelRequested: false,
    targetPath,
    steps: Array.isArray(steps) ? steps : [],
    displaySteps: Array.isArray(displaySteps) ? displaySteps : [],
  };
}

function setFinalPathExportJob(host, store, nextJob, deps = {}) {
  const state = store.getState();
  store.setState({
    ...state,
    assembly: {
      ...state.assembly,
      finalPathExportJob: nextJob,
    },
  });
  if (typeof deps.rerender === "function") {
    deps.rerender(host, store);
  }
}

function resolveExportErrorMessage(error, state, deps = {}) {
  if (typeof deps.mapAssemblyError === "function") {
    const mappedError = deps.mapAssemblyError({ error, stateOrLocale: state });
    if (mappedError?.rawMessage && mappedError.category !== "runtime") {
      return mappedError.rawMessage;
    }
    return mappedError?.userMessage || String(error?.message || error || "");
  }
  return String(error?.message || error || "");
}

function resolveManualRefinementScopeFromKind(kind) {
  const normalizedKind = normalizeString(kind).toLowerCase();
  if (normalizedKind === "refinement-current-chr" || normalizedKind === "refine-jobs") {
    return "current-chr";
  }
  return "";
}

function isSameProjectSession(state, { workspaceRoot, projectId }) {
  return (
    normalizeString(state?.session?.workspacePath) === normalizeString(workspaceRoot)
    && Number(state?.session?.projectId || 0) === Number(projectId || 0)
  );
}

export function planFinalPathExportSteps({
  kind,
  baseName,
  targetPath,
  canExportFasta = true,
}) {
  const normalizedKind = normalizeString(kind).toLowerCase();
  const kinds = ["png", "tsv", ...(canExportFasta ? ["fasta"] : []), "agp"];
  const planned = normalizedKind === "all" ? kinds
    : [...kinds, "svg", "pdf", "refinement-current-chr", "refine-jobs", "degap-jobs"].filter(kind => kind === normalizedKind);
  return planned.map(kind => ({ kind,
    ...(kind === "agp" ? { includeComponents: canExportFasta } : {}),
    outputPath: normalizedKind === "all" ? joinOutputPath(targetPath, `${baseName}.${kind}`) : targetPath,
  }));
}

function resolveDegapJobDisplayLabel(job) {
  if (normalizeString(job?.jobType) === "telseeker_ctg") {
    const side = normalizeString(job?.endpointEnd).toUpperCase() === "R" ? "right" : "left";
    return `telseeker-ctg ${side} ${normalizeString(job?.endpointCtg) || normalizeString(job?.jobId)}`;
  }
  const side = normalizeString(job?.side || job?.flag).toLowerCase() === "right" ? "right" : "left";
  const leftCtg = normalizeString(job?.leftCtg) || "left-ctg";
  const rightCtg = normalizeString(job?.rightCtg) || "right-ctg";
  return `gapfiller ${side} ${leftCtg} -> ${rightCtg}`;
}

export function buildDegapJobsDisplaySteps(state) {
  const assembly = state?.assembly || {};
  const chrName = resolveCurrentFinalPathChrName(assembly);
  const degap = normalizeDegapRuntimeState(assembly.degap);
  const jobs = degap.jobs.filter((job) => normalizeString(job.chrName) === chrName);
  if (!jobs.length) {
    return [];
  }
  return [
    { id: "degap-prepare", kind: "degap-prepare", label: "prepare_degap_shared.sh" },
    ...jobs.map((job) => ({
      id: `degap-job:${normalizeString(job.jobId)}`,
      kind: "degap-job",
      label: resolveDegapJobDisplayLabel(job),
    })),
    { id: "degap-manifest", kind: "degap-manifest", label: "jobs.tsv" },
  ];
}

export function buildViewportScopedSvgMarkup(snapshot) {
  const width = Math.max(1, Math.round(Number(snapshot?.width || 0)));
  const height = Math.max(1, Math.round(Number(snapshot?.height || 0)));
  const scrollLeft = Math.max(0, Number(snapshot?.scrollLeft || 0));
  const scrollTop = Math.max(0, Number(snapshot?.scrollTop || 0));
  const svgMarkup = String(snapshot?.svgMarkup || "").trim();
  if (!svgMarkup.startsWith("<svg")) {
    throw new Error("final-path export snapshot is missing svg markup");
  }
  let sanitizedMarkup = svgMarkup;
  const openTagEnd = sanitizedMarkup.indexOf(">");
  const openTag = openTagEnd >= 0 ? sanitizedMarkup.slice(0, openTagEnd + 1) : "";
  for (const [kind, attr] of [["tel", "telomeres"], ["cen", "centromeres"]]) {
    if (openTag.includes(`data-show-${attr}="false"`)) {
      sanitizedMarkup = sanitizedMarkup.replace(
        new RegExp(`<rect\\b[^>]*data-path-mark="${kind}"[^>]*\\/>|<rect\\b[^>]*data-path-mark="${kind}"[^>]*>[\\s\\S]*?<\\/rect>`, "g"),
        "",
      );
    }
  }

  const exportRowLabels = snapshot?.exportRowLabels;
  const gutterWidth = Math.max(0, Math.round(Number(exportRowLabels?.gutterWidth || 0)));
  const labelRows = Array.isArray(exportRowLabels?.rows) ? exportRowLabels.rows : [];
  if (gutterWidth > 0 && labelRows.length > 0 && openTagEnd >= 0) {
    const closingIndex = sanitizedMarkup.lastIndexOf("</svg>");
    const innerContent = closingIndex > openTagEnd
      ? sanitizedMarkup.slice(openTagEnd + 1, closingIndex)
      : "";
    const totalWidth = width + gutterWidth;
    const gutterLabelNodes = labelRows
      .map((row) => `<text class="final-path-export-row-label${row?.isRef ? " is-ref" : ""}" x="${Math.max(0, gutterWidth - 10)}" y="${Number(row?.y || 0).toFixed(2)}" text-anchor="end">${escapeHtml(String(row?.label || ""))}</text>`)
      .join("");
    return `<svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink" class="assembly-track-svg assembly-final-path-svg" width="${totalWidth}" height="${height}" viewBox="0 0 ${totalWidth} ${height}"><style>${finalPathExportSvgStyleText(sanitizedMarkup)}</style><defs><clipPath id="fp-export-gutter-clip"><rect x="0" y="0" width="${Math.max(1, gutterWidth - 6)}" height="${height}" /></clipPath><clipPath id="fp-export-plot-clip"><rect x="${gutterWidth}" y="0" width="${width}" height="${height}" /></clipPath></defs><rect x="0" y="0" width="${totalWidth}" height="${height}" fill="#fff" /><g class="final-path-export-gutter" clip-path="url(#fp-export-gutter-clip)">${gutterLabelNodes}</g><line class="final-path-export-gutter-divider" x1="${gutterWidth}" y1="0" x2="${gutterWidth}" y2="${height}" /><g class="final-path-export-plot" clip-path="url(#fp-export-plot-clip)"><g transform="translate(${(gutterWidth - scrollLeft).toFixed(2)} ${(-scrollTop).toFixed(2)})">${innerContent}</g></g></svg>`;
  }

  let scopedMarkup = sanitizedMarkup
    .replace(/width="[^"]*"/i, `width="${width}"`)
    .replace(/height="[^"]*"/i, `height="${height}"`);
  if (/viewBox="[^"]*"/i.test(scopedMarkup)) {
    scopedMarkup = scopedMarkup.replace(
      /viewBox="[^"]*"/i,
      `viewBox="${scrollLeft} ${scrollTop} ${width} ${height}"`,
    );
  } else {
    scopedMarkup = scopedMarkup.replace(
      "<svg",
      `<svg viewBox="${scrollLeft} ${scrollTop} ${width} ${height}"`,
    );
  }
  if (!/\sxmlns=("[^"]*"|'[^']*')/i.test(scopedMarkup)) {
    scopedMarkup = scopedMarkup.replace(
      "<svg",
      '<svg xmlns="http://www.w3.org/2000/svg"',
    );
  }
  if (!/\sxmlns:xlink=("[^"]*"|'[^']*')/i.test(scopedMarkup)) {
    scopedMarkup = scopedMarkup.replace(
      "<svg",
      '<svg xmlns:xlink="http://www.w3.org/1999/xlink"',
    );
  }
  scopedMarkup = scopedMarkup.replace(
    /(>)([\s\S]*)$/m,
    `><style>${finalPathExportSvgStyleText(sanitizedMarkup)}</style><rect x="${scrollLeft}" y="${scrollTop}" width="${width}" height="${height}" fill="#fff" />$2`,
  );
  return scopedMarkup;
}

export async function renderFinalPathViewportPng(snapshot) {
  const scopedSvgMarkup = buildViewportScopedSvgMarkup(snapshot);
  const blob = new Blob([scopedSvgMarkup], { type: "image/svg+xml;charset=utf-8" });
  const objectUrl = URL.createObjectURL(blob);
  try {
    const image = await new Promise((resolve, reject) => {
      const nextImage = new Image();
      nextImage.onload = () => resolve(nextImage);
      nextImage.onerror = () => reject(new Error("failed to decode final-path svg"));
      nextImage.src = objectUrl;
    });
    const canvas = document.createElement("canvas");
    const gutterWidth = Math.max(0, Math.round(Number(snapshot?.exportRowLabels?.gutterWidth || 0)));
    const exportWidth = Math.max(1, Math.round(Number(snapshot?.width || 0)) + gutterWidth);
    const exportHeight = Math.max(1, Math.round(Number(snapshot?.height || 0)));
    const canvasScale = resolveFinalPathExportCanvasScale();
    canvas.width = Math.max(1, Math.round(exportWidth * canvasScale));
    canvas.height = Math.max(1, Math.round(exportHeight * canvasScale));
    const context = canvas.getContext("2d");
    if (!context) {
      throw new Error("failed to create final-path export canvas context");
    }
    context.scale(canvasScale, canvasScale);
    context.clearRect(0, 0, exportWidth, exportHeight);
    if ("imageSmoothingEnabled" in context) {
      context.imageSmoothingEnabled = true;
    }
    if ("imageSmoothingQuality" in context) {
      context.imageSmoothingQuality = "high";
    }
    context.drawImage(image, 0, 0, exportWidth, exportHeight);
    return canvas.toDataURL("image/png").replace(/^data:image\/png;base64,/, "");
  } finally {
    URL.revokeObjectURL(objectUrl);
  }
}

export async function runFinalPathExportJob({ job, runStep, onUpdate, isCancelRequested = () => false }) {
  const nextJob = {
    ...job,
    status: "running",
    completedOutputs: Array.isArray(job?.completedOutputs) ? job.completedOutputs : [],
    completedStepIds: Array.isArray(job?.completedStepIds) ? job.completedStepIds : [],
  };
  const steps = Array.isArray(job?.steps) ? job.steps : [];
  for (const step of steps) {
    if (nextJob.cancelRequested || isCancelRequested()) {
      nextJob.status = "canceled";
      await onUpdate({ ...nextJob });
      return nextJob;
    }
    nextJob.currentStep = step.kind;
    await onUpdate({ ...nextJob });
    const result = await runStep(step, nextJob);
    const outputPaths = Array.isArray(result?.outputPaths) ? result.outputPaths : [result?.outputPath];
    const nextOutputPaths = outputPaths.map(normalizeString).filter(Boolean);
    if (nextOutputPaths.length) {
      nextJob.completedOutputs = [...nextJob.completedOutputs, ...nextOutputPaths];
    }
    const completedStepIds = Array.isArray(result?.completedStepIds) ? result.completedStepIds : [];
    const nextCompletedStepIds = completedStepIds.map(normalizeString).filter(Boolean);
    if (nextCompletedStepIds.length) {
      nextJob.completedStepIds = [...nextJob.completedStepIds, ...nextCompletedStepIds];
    }
    if (result?.batchSha256) {
      nextJob.batchSha256 = normalizeString(result.batchSha256);
    }
    if (result?.serverCommand) {
      nextJob.serverCommand = normalizeString(result.serverCommand);
    }
    if (Number.isFinite(Number(result?.lociCount))) {
      nextJob.lociCount = Number(result.lociCount);
    }
    if (Number.isFinite(Number(result?.tasksCount))) {
      nextJob.tasksCount = Number(result.tasksCount);
    }
  }
  nextJob.status = "success";
  await onUpdate({ ...nextJob });
  return nextJob;
}

export function requestCancelFinalPathExport(assembly) {
  const job = assembly?.finalPathExportJob;
  if (!job || job.status !== "running") {
    return assembly;
  }
  return {
    ...assembly,
    finalPathExportJob: {
      ...job,
      cancelRequested: true,
    },
  };
}

export function closeFinalPathExportDialog(assembly) {
  return {
    ...assembly,
    finalPathExportJob: null,
  };
}

export async function pickAgpExportPath(pickSaveFile, baseName, state) {
  const path = await pickSaveFile({ defaultPath: `${baseName}.agp`, filters: [{ name: "AGP", extensions: ["agp"] }] }, state);
  return path && !/\.agp$/i.test(path) ? `${path}.agp` : path;
}

export async function resolveFinalPathExportTarget({ state, kind, baseName, deps = {} }) {
  const pickSaveFilePathImpl = deps.pickSaveFilePath || pickSaveFilePath;
  const pickDirectoryPathImpl = deps.pickDirectoryPath || pickDirectoryPath;
  const normalizedKind = normalizeString(kind).toLowerCase();

  if (["png", "svg", "pdf"].includes(normalizedKind)) {
    return pickSaveFilePathImpl({
      defaultPath: `${baseName}.${normalizedKind}`,
      filters: [{ name: normalizedKind.toUpperCase(), extensions: [normalizedKind] }],
    }, state);
  }
  if (normalizedKind === "tsv") {
    return pickSaveFilePathImpl({
      defaultPath: `${baseName}.tsv`,
      filters: [{ name: "TSV", extensions: ["tsv"] }],
    }, state);
  }
  if (normalizedKind === "agp") {
    return pickAgpExportPath(pickSaveFilePathImpl, baseName, state);
  }
  if (normalizedKind === "fasta") {
    return pickSaveFilePathImpl({
      defaultPath: `${baseName}.fasta`,
      filters: [{ name: "FASTA", extensions: ["fasta", "fa"] }],
    }, state);
  }
  if (normalizedKind === "refinement-current-chr" || normalizedKind === "refine-jobs") {
    return pickSaveFilePathImpl({
      defaultPath: `${baseName}.zip`,
      filters: [{ name: "ZIP", extensions: ["zip"] }],
    }, state);
  }
  if (normalizedKind === "all") {
    return pickDirectoryPathImpl(state);
  }
  if (normalizedKind === "degap-jobs") {
    return pickDirectoryPathImpl(state);
  }
  return "";
}

export function confirmedAgpOutputs(result, state) {
  if (!Array.isArray(result?.outputPaths) || !result.outputPaths.length || !result.outputPaths.every(path => typeof path === "string" && path.trim())) {
    throw new Error(state?.locale === "en" ? "AGP export returned no confirmed file list." : "AGP 导出未返回已写出的文件清单。");
  }
  return result.outputPaths;
}

export async function runFinalPathExportStep({
  step,
  finalPathEntry,
  state,
  host,
  store = null,
  deps = {},
  frozenRefinement = null,
}) {
  const assembly = state.assembly || {};
  const writeTextFileImpl = deps.writeFinalPathExportTextFile || writeFinalPathExportTextFile;
  const writeBinaryFileImpl = deps.writeFinalPathExportBinaryFile || writeFinalPathExportBinaryFile;
  const exportFastaImpl = deps.exportFinalPathFasta || exportFinalPathFasta;
  const exportDegapJobsImpl = deps.exportDegapJobs || exportDegapJobs;
  const exportManualRefinementImpl = deps.exportManualRefinement || exportManualRefinement;
  const renderPngImpl = deps.renderFinalPathViewportPng || renderFinalPathViewportPng;
  const viewportSnapshot = () => resolveEffectiveFinalPathViewportSnapshotAsync({
    host,
    state,
    finalPathEntry,
    store,
    deps,
  });

  if (step?.kind === "svg") {
    const snapshot = await viewportSnapshot();
    await writeTextFileImpl({ outputPath: step.outputPath, text: buildViewportScopedSvgMarkup(snapshot), stateOrLocale: state });
    return { outputPath: step.outputPath };
  }
  if (step?.kind === "pdf") {
    const snapshot = await viewportSnapshot();
    const { PDFDocument } = await import("pdf-lib");
    const pdf = await PDFDocument.create();
    const image = await pdf.embedPng(await renderPngImpl(snapshot));
    const gutterWidth = Math.max(0, Math.round(Number(snapshot?.exportRowLabels?.gutterWidth || 0)));
    const width = (snapshot.width + gutterWidth) * 0.75, height = snapshot.height * 0.75;
    pdf.addPage([width, height]).drawImage(image, { x: 0, y: 0, width, height });
    await writeBinaryFileImpl({ outputPath: step.outputPath, bytesBase64: await pdf.saveAsBase64(), stateOrLocale: state });
    return { outputPath: step.outputPath };
  }
  if (step?.kind === "png") {
    const snapshot = await viewportSnapshot();
    await writeBinaryFileImpl({
      outputPath: step.outputPath,
      bytesBase64: await renderPngImpl(snapshot),
      stateOrLocale: state,
    });
    return { outputPath: step.outputPath };
  }
  if (step?.kind === "tsv") {
    await writeTextFileImpl({
      outputPath: step.outputPath,
      text: buildFinalPathTsvText(finalPathEntry),
      stateOrLocale: state,
    });
    return { outputPath: step.outputPath };
  }
  if (step?.kind === "fasta" || step?.kind === "agp") {
    const exportPath = step.kind === "agp" ? (deps.exportFinalPathAgp || exportFinalPathAgp) : exportFastaImpl;
    const result = await exportPath({
      workspaceRoot: state.session?.workspacePath || "",
      projectId: Number(state.session?.projectId || 0),
      chrName: resolveCurrentFinalPathChrName(assembly),
      finalPathEntry,
      outputPath: step.outputPath,
      ...(step.kind === "agp" ? { includeComponents: step.includeComponents } : {}),
      stateOrLocale: state,
    });
    return step.kind === "agp" ? { outputPaths: confirmedAgpOutputs(result, state) } : { outputPath: step.outputPath };
  }
  if (step?.kind === "refinement-current-chr" || step?.kind === "refine-jobs") {
    const scope = frozenRefinement?.scope || resolveManualRefinementScopeFromKind(step.kind);
    const workspaceRoot = normalizeString(frozenRefinement?.workspaceRoot ?? state.session?.workspacePath);
    const projectId = Number(frozenRefinement?.projectId ?? state.session?.projectId ?? 0);
    const chrName = normalizeString(frozenRefinement?.chrName ?? resolveCurrentFinalPathChrName(assembly));
    if (!workspaceRoot || !projectId) {
      throw new Error(state?.locale === "en"
        ? "Open a project before exporting refinement tasks."
        : "请先打开有效项目再导出精修任务。");
    }
    let request = frozenRefinement?.request || null;
    if (!request) {
      const manual = normalizeManualRefinementState(normalizeDegapRuntimeState(assembly.degap).manualRefinement);
      const built = buildManualRefinementExportRequest(manual, {
        scope,
        chrName,
        locale: state?.locale,
      });
      if (!built.ok) {
        throw new Error(built.error);
      }
      request = built.request;
    }
    const summary = await exportManualRefinementImpl({
      workspaceRoot,
      projectId,
      outputPath: step.outputPath,
      request,
      stateOrLocale: state,
    });
    const batchSha256 = normalizeString(summary?.batch_sha256 || summary?.batchSha256);
    const lociCount = Number(summary?.loci ?? request?.loci?.length ?? 0);
    const tasksCount = Number(summary?.tasks ?? request?.loci?.length ?? 0);
    return {
      outputPath: step.outputPath,
      batchSha256,
      lociCount,
      tasksCount,
      serverCommand: buildManualRefinementServerCommand(step.outputPath),
    };
  }
  if (step?.kind === "degap-jobs") {
    const payload = buildDegapExportPayload(state);
    const result = await exportDegapJobsImpl({
      ...payload,
      outputDir: step.outputPath,
      stateOrLocale: state,
    });
    const scripts = Array.isArray(result?.scripts) ? result.scripts : [];
    return {
      outputPath: result?.manifestPath || step.outputPath,
      outputPaths: [
        ...[result?.runScriptPath, result?.collectScriptPath].filter(Boolean),
        result?.prepareScriptPath,
        ...scripts.map((script) => script?.scriptPath),
        result?.manifestPath,
      ],
      completedStepIds: [
        "degap-prepare",
        ...scripts
          .map((script) => normalizeString(script?.jobId))
          .filter(Boolean)
          .map((jobId) => `degap-job:${jobId}`),
        "degap-manifest",
      ],
    };
  }
  return { outputPath: "" };
}

export async function launchFinalPathExportJob({
  host,
  store,
  kind,
  deps = {},
}) {
  const state = store.getState();
  const assembly = state.assembly || {};
  const runningJob = assembly.finalPathExportJob;
  if (runningJob?.open && runningJob.status === "running") {
    return false;
  }
  const normalizedKind = normalizeString(kind).toLowerCase();
  if (!normalizedKind || normalizedKind === "log") {
    return false;
  }
  const refinementScope = resolveManualRefinementScopeFromKind(normalizedKind);
  const finalPathEntry = getCurrentChrFinalPath(assembly);
  if (!refinementScope && !finalPathEntry) {
    return false;
  }
  const currentChrName = resolveCurrentFinalPathChrName(assembly);
  const frozenWorkspaceRoot = normalizeString(state.session?.workspacePath);
  const frozenProjectId = Number(state.session?.projectId || 0);
  const frozenProjectName = normalizeString(state.session?.projectName || frozenProjectId || "project");
  let frozenRefinement = null;
  if (refinementScope) {
    const manual = normalizeManualRefinementState(normalizeDegapRuntimeState(assembly.degap).manualRefinement);
    const built = buildManualRefinementExportRequest(manual, {
      scope: refinementScope,
      chrName: currentChrName,
      locale: state?.locale,
    });
    if (!frozenWorkspaceRoot || !frozenProjectId || !built.ok) {
      const errorMessage = !frozenWorkspaceRoot || !frozenProjectId
        ? (state?.locale === "en" ? "Open a project before exporting refinement tasks." : "请先打开有效项目再导出精修任务。")
        : built.error;
      setFinalPathExportJob(host, store, {
        ...createFinalPathExportJob({
          kind: normalizedKind,
          chrName: currentChrName,
          targetPath: "",
          steps: [],
          displaySteps: [],
        }),
        status: "error",
        error: errorMessage,
      }, deps);
      return false;
    }
    frozenRefinement = {
      workspaceRoot: frozenWorkspaceRoot,
      projectId: frozenProjectId,
      projectName: frozenProjectName,
      scope: refinementScope,
      chrName: currentChrName,
      readsMode: manual.readsMode,
      loci: built.loci,
      request: built.request,
    };
  }
  const exportTimestamp = resolveExportTimestamp(deps);
  const baseName = buildTimestampedExportBaseName(
    refinementScope
      ? buildManualRefinementExportBaseName({
        projectName: frozenProjectName,
        chrName: currentChrName,
        scope: refinementScope,
      })
      : buildFinalPathExportBaseName({
        projectName: state.session?.projectName,
        chrName: currentChrName,
      }),
    exportTimestamp,
  );
  const resolveTarget = deps.resolveFinalPathExportTarget || resolveFinalPathExportTarget;
  const runStep = deps.runFinalPathExportStep || runFinalPathExportStep;
  let targetPath = await resolveTarget({
    state,
    kind: normalizedKind,
    baseName,
    deps,
  });
  if (!targetPath) {
    return false;
  }
  if (refinementScope && !isSameProjectSession(store.getState(), frozenRefinement)) {
    return false;
  }
  if (!refinementScope && normalizedKind !== "all" && normalizedKind !== "degap-jobs") {
    targetPath = appendTimestampToOutputPath(targetPath, exportTimestamp);
  }
  const steps = planFinalPathExportSteps({
    kind: normalizedKind,
    baseName,
    targetPath,
    canExportFasta: canProjectExportFinalPathFasta(state),
  });
  if (!steps.length) {
    return false;
  }
  const job = createFinalPathExportJob({
    kind: normalizedKind,
    chrName: currentChrName,
    targetPath,
    steps,
    displaySteps: normalizedKind === "degap-jobs" ? buildDegapJobsDisplaySteps(state) : [],
  });
  setFinalPathExportJob(host, store, job, deps);
  await Promise.resolve();
  try {
    if (refinementScope && typeof deps.flushAssemblyProjectState === "function") {
      await deps.flushAssemblyProjectState(host, store);
      if (!isSameProjectSession(store.getState(), frozenRefinement)) {
        return false;
      }
    }
    const finalJob = await runFinalPathExportJob({
      job,
      isCancelRequested: () => Boolean(store.getState().assembly?.finalPathExportJob?.cancelRequested),
      runStep: async (step) => {
        if (refinementScope && !isSameProjectSession(store.getState(), frozenRefinement)) {
          throw new Error(state?.locale === "en"
            ? "Active project changed during export; canceled to protect project data."
            : "导出期间当前项目已切换，已取消导出以避免跨项目写入。");
        }
        return runStep({
          step,
          finalPathEntry,
          state: step.kind === "agp" || step.kind === "fasta" ? state : store.getState(),
          host,
          store,
          deps,
          frozenRefinement,
        });
      },
      onUpdate: async (nextJob) => {
        if (!refinementScope || isSameProjectSession(store.getState(), frozenRefinement)) {
          setFinalPathExportJob(host, store, nextJob, deps);
        }
        await Promise.resolve();
      },
    });
    if (
      refinementScope
      && finalJob?.status === "success"
      && isSameProjectSession(store.getState(), frozenRefinement)
      && typeof deps.onManualRefinementExported === "function"
    ) {
      deps.onManualRefinementExported(host, store, {
        batchSha256: finalJob.batchSha256 || "exported",
        exportedAt: new Date().toISOString(),
        outputPath: targetPath,
        outputFileName: extractFileName(targetPath) || "refinement_tasks.zip",
        scope: frozenRefinement.scope,
        chrName: frozenRefinement.chrName,
        lociCount: Number(finalJob.lociCount ?? frozenRefinement.request.loci.length),
        tasksCount: Number(finalJob.tasksCount ?? frozenRefinement.request.loci.length),
        readsMode: frozenRefinement.readsMode,
        loci: frozenRefinement.loci,
        status: "exported_awaiting_server",
      });
    }
  } catch (error) {
    if (refinementScope && !isSameProjectSession(store.getState(), frozenRefinement)) {
      return false;
    }
    const currentState = store.getState();
    const currentJob = currentState.assembly?.finalPathExportJob || job;
    setFinalPathExportJob(host, store, {
      ...currentJob,
      status: "error",
      error: resolveExportErrorMessage(error, currentState, deps),
    }, deps);
    return false;
  }
  return true;
}

export async function runFinalPathExportAction({
  host,
  store,
  kind,
  deps = {},
}) {
  const state = store.getState();
  const assembly = state.assembly || {};
  const finalPathEntry = getCurrentChrFinalPath(assembly);
  if (!finalPathEntry) {
    return false;
  }
  const normalizedKind = normalizeString(kind).toLowerCase();
  if (!normalizedKind || normalizedKind === "log") {
    return false;
  }
  const exportTimestamp = resolveExportTimestamp(deps);
  const baseName = buildTimestampedExportBaseName(
    buildFinalPathExportBaseName({
      projectName: state.session?.projectName,
      chrName: resolveCurrentFinalPathChrName(assembly),
    }),
    exportTimestamp,
  );
  let targetPath = await resolveFinalPathExportTarget({
    state,
    kind: normalizedKind,
    baseName,
    deps,
  });
  if (!targetPath) {
    return false;
  }
  if (normalizedKind !== "all" && normalizedKind !== "degap-jobs") {
    targetPath = appendTimestampToOutputPath(targetPath, exportTimestamp);
  }
  const job = createFinalPathExportJob({
    kind: normalizedKind,
    chrName: resolveCurrentFinalPathChrName(assembly),
    targetPath,
    steps: planFinalPathExportSteps({
      kind: normalizedKind,
      baseName,
      targetPath,
      canExportFasta: canProjectExportFinalPathFasta(state),
    }),
    displaySteps: normalizedKind === "degap-jobs" ? buildDegapJobsDisplaySteps(state) : [],
  });
  if (!job.steps.length) {
    return false;
  }
  const finalJob = await runFinalPathExportJob({
    job,
    runStep: async (step) => runFinalPathExportStep({
      step,
      finalPathEntry,
      state,
      host,
      store,
      deps,
    }),
    onUpdate: async () => {},
  });
  return finalJob.status === "success";
}

export function bindFinalPathExport(host, store, deps = {}) {
  if (typeof host?.addEventListener !== "function") {
    return;
  }
  if (host?.[FINAL_PATH_EXPORT_BOUND] || hasBoundFinalPathExportAncestor(host)) {
    return;
  }
  const setExportMenuOpen = (exportRoot, shouldOpen) => {
    const menuNode = exportRoot?.querySelector?.("[data-final-path-export-menu]");
    const toggleNode = exportRoot?.querySelector?.("[data-final-path-export-toggle]");
    if (!menuNode) {
      return;
    }
    menuNode.classList.toggle("is-hidden", !shouldOpen);
    if (toggleNode) {
      toggleNode.setAttribute("aria-expanded", shouldOpen ? "true" : "false");
    }
  };
  const closeAllExportMenus = () => {
    cancelDelayedFloatingClose(host, FINAL_PATH_EXPORT_CLOSE_TIMER);
    const exportRoots = host.querySelectorAll?.("[data-final-path-export]") || [];
    exportRoots.forEach((exportRoot) => setExportMenuOpen(exportRoot, false));
  };
  const exportAction = typeof deps.exportFinalPathArtifacts === "function"
    ? deps.exportFinalPathArtifacts
    : async () => {};
  host.addEventListener(
    "pointerdown",
    (event) => {
      if (event.target?.closest?.("[data-final-path-export]")) {
        return;
      }
      closeAllExportMenus();
    },
    true,
  );
  host.addEventListener("click", async (event) => {
    const closeNode = event.target?.closest?.("[data-final-path-export-close]");
    if (closeNode) {
      const state = store.getState();
      const assembly = state.assembly || {};
      const nextAssembly = assembly.finalPathExportJob?.status === "running"
        ? requestCancelFinalPathExport(assembly)
        : closeFinalPathExportDialog(assembly);
      store.setState({
        ...state,
        assembly: nextAssembly,
      });
      if (typeof deps.rerender === "function") {
        deps.rerender(host, store);
      }
      return;
    }
    const toggleNode = event.target?.closest?.("[data-final-path-export-toggle]");
    if (toggleNode) {
      const exportNode = toggleNode.closest?.("[data-final-path-export]");
      const menuNode = exportNode?.querySelector?.("[data-final-path-export-menu]");
      if (!menuNode) {
        return;
      }
      const shouldOpen = menuNode.classList.contains("is-hidden");
      setExportMenuOpen(exportNode, shouldOpen);
      return;
    }
    const actionNode = event.target?.closest?.("[data-final-path-export-action]");
    if (!actionNode) {
      return;
    }
    setExportMenuOpen(actionNode.closest?.("[data-final-path-export]"), false);
    await exportAction({
      host,
      store,
      kind: normalizeString(actionNode.dataset.finalPathExportAction).toLowerCase(),
      deps,
    });
  });
  bindDelegatedDelayedFloatingClose(host, {
    rootSelector: "[data-final-path-export]",
    timerKey: FINAL_PATH_EXPORT_CLOSE_TIMER,
    close: (exportRoot) => setExportMenuOpen(exportRoot, false),
  });
  host[FINAL_PATH_EXPORT_BOUND] = true;
}
