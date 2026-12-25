import { isPrecomputedPathCurrent, resolvePrecomputedPath } from "./grt-result-state.js";
import { collectFinalPathSourceCtgs } from "./final-path-presentation.js";
import { normalizeSupportDatasetId } from "./selection-state.js";
import { renderFinalPathCard } from "./final-path-card.js";
import { renderDegapJobCard, renderDegapRuntime } from "./degap-card.js";
import {
  renderManualRefinementCard,
  renderManualRefinementSettingsModal,
  renderManualRefinementToast,
} from "./manual-refinement-card.js";
import {
  FINAL_PATH_ALL_KEY,
  buildFinalPathEntry,
  getCurrentChrFinalPath,
  normalizeFinalPathViewMode,
  resolveCurrentFinalPathChrName,
  resolveFinalPathSelectionKey,
} from "./final-path-state.js";
import { buildFinalPathLogModel } from "./final-path-log-state.js";
import { resolveFinalPathHistoryStatus } from "./final-path-history-state.js";
import { getFinalPathGraphPreviewState } from "./final-path-graph-drag-runtime.js";
import { readFinalPathReferenceView } from "./final-path-reference-runtime.js";

const DEFAULT_TRACK_VIEWPORT_PX = 1200;

function resolveProjectTelomereMotifs(assembly) {
  if (Array.isArray(assembly?.telomereMotifs)) {
    const unique = [];
    for (const raw of assembly.telomereMotifs) {
      const motif = String(raw || "").trim().toUpperCase();
      if (motif && !unique.includes(motif)) {
        unique.push(motif);
      }
    }
    return unique;
  }
  const discovered = new Set();
  for (const list of [assembly?.chrCtgs, assembly?.supportChrCtgs]) {
    if (!Array.isArray(list)) continue;
    for (const ctg of list) {
      if (!Array.isArray(ctg?.telomereMarks)) continue;
      for (const mark of ctg.telomereMarks) {
        const motif = String(mark?.motif || "").trim().toUpperCase();
        if (motif) {
          discovered.add(motif);
        }
      }
    }
  }
  return discovered.size ? Array.from(discovered).sort() : undefined;
}

function buildPhasedFinalPathOptions(assembly) {
  if (!assembly?.isChrPhased) {
    return [];
  }
  const tracks = Array.isArray(assembly?.phasedChrTracks) ? assembly.phasedChrTracks : [];
  if (!tracks.length) {
    return [];
  }
  const activeKey = resolveFinalPathSelectionKey(assembly) || FINAL_PATH_ALL_KEY;
  const allOption = {
    key: FINAL_PATH_ALL_KEY,
    label: "All",
    chrName: String(assembly?.selectedChrName || "").trim(),
    active: activeKey === FINAL_PATH_ALL_KEY,
  };
  return [allOption, ...tracks
    .map((track) => {
      const key = String(track?.haplotypeKey || "").trim();
      const chrName = String(track?.label || "").trim();
      if (!key || !chrName) {
        return null;
      }
      return {
        key,
        chrName,
        active: key === activeKey,
      };
    })
    .filter(Boolean)];
}

function buildFinalPathDisplayEntries(assembly) {
  const selectedChrName = String(assembly?.selectedChrName || "").trim();
  const finalPathByChr = assembly?.finalPathByChr || {};
  const tracks = Array.isArray(assembly?.phasedChrTracks) ? assembly.phasedChrTracks : [];
  if (!assembly?.isChrPhased || !tracks.length) {
    const chrName = resolveCurrentFinalPathChrName(assembly) || selectedChrName;
    const entry = getCurrentChrFinalPath(assembly)
      || (chrName ? buildFinalPathEntry({ chrName, segments: [], updatedAt: "" }) : null);
    return entry ? [{ key: "", label: chrName, chrName, finalPathEntry: entry }] : [];
  }
  const selectedKey = resolveFinalPathSelectionKey(assembly);
  const selectedTracks = selectedKey === FINAL_PATH_ALL_KEY
    ? tracks
    : tracks.filter((track) => String(track?.haplotypeKey || "").trim() === selectedKey);
  return selectedTracks
    .map((track) => {
      const key = String(track?.haplotypeKey || "").trim();
      const chrName = String(track?.label || "").trim();
      if (!key || !chrName) {
        return null;
      }
      return {
        key,
        label: chrName,
        chrName,
        finalPathEntry: finalPathByChr[chrName]
          || buildFinalPathEntry({ chrName, segments: [], updatedAt: "" }),
      };
    })
    .filter(Boolean);
}

function isDatasetFastaAvailable(datasets, datasetId) {
  const normalizedDatasetId = normalizeSupportDatasetId(datasetId);
  if (normalizedDatasetId === null || !Array.isArray(datasets)) {
    return false;
  }
  const matched = datasets.find((dataset) => Number(dataset?.datasetId || 0) === normalizedDatasetId);
  if (!matched) {
    return true;
  }
  return matched.fastaAvailable !== false;
}

function canProjectExportFinalPathFasta(state, currentProject) {
  if (state?.assembly?.grtProjectView?.backbone?.fasta_available === false) return false;
  if (!currentProject) {
    return true;
  }
  const datasetIds = [
    normalizeSupportDatasetId(currentProject.primaryDatasetId),
    ...(Array.isArray(currentProject.supportDatasetIds) ? currentProject.supportDatasetIds : [])
      .map((datasetId) => normalizeSupportDatasetId(datasetId)),
  ].filter((datasetId) => datasetId !== null);
  if (!datasetIds.length) {
    return false;
  }
  return datasetIds.every((datasetId) =>
    isDatasetFastaAvailable(state.initializer?.datasets || [], datasetId),
  );
}

export function renderAssemblyFinalPathCard(state, deps = {}) {
  const {
    escapeAttr,
    escapeHtml,
    getAssemblyI18n,
    getCurrentProject,
    getDatasetNameById,
    getMeasuredTrackViewportPx: getMeasuredTrackViewportPxImpl,
  } = deps;
  if (
    typeof escapeAttr !== "function"
    || typeof escapeHtml !== "function"
    || typeof getAssemblyI18n !== "function"
    || typeof getCurrentProject !== "function"
    || typeof getDatasetNameById !== "function"
  ) {
    throw new Error("render-final-path.js missing required render dependencies");
  }
  const getMeasuredTrackViewportPx = (role = "final-path") => {
    const value = Number(getMeasuredTrackViewportPxImpl?.(role));
    return Number.isFinite(value) && value > 0 ? value : DEFAULT_TRACK_VIEWPORT_PX;
  };
  const assembly = state.assembly;
  if (assembly.loading) {
    return "";
  }
  const session = state.session || {};
  const i18n = getAssemblyI18n(state);
  const currentProject = getCurrentProject(state);
  const primaryDatasetName = getDatasetNameById(
    state.initializer?.datasets || [],
    currentProject?.primaryDatasetId,
  );
  const currentChrLabel = String(assembly.selectedChrName || "current-chr");
  const currentFinalPathChrName = resolveCurrentFinalPathChrName(assembly) || currentChrLabel;
  const finalPathDisplayEntries = buildFinalPathDisplayEntries(assembly);
  const currentFinalPath = finalPathDisplayEntries[0]?.finalPathEntry
    || getCurrentChrFinalPath(assembly)
    || (currentFinalPathChrName
      ? buildFinalPathEntry({
        chrName: currentFinalPathChrName,
        segments: [],
        updatedAt: "",
      })
      : null);
  const phasedFinalPathOptions = buildPhasedFinalPathOptions(assembly);
  const normalizedViewMode = normalizeFinalPathViewMode(assembly.finalPathViewMode);
  const needsTableSummary = normalizedViewMode === "table";
  const graphPreviewState = getFinalPathGraphPreviewState();
  const graphPreviewSegmentOrder =
    normalizedViewMode === "graph"
    && String(graphPreviewState?.selectedChrName || "").trim() === currentFinalPathChrName
      ? graphPreviewState.previewSegmentOrder
      : null;
  const manualRefinementResults = needsTableSummary
    && Array.isArray(state?.projectExport?.manualRefinementResults)
    && Number(state?.projectExport?.projectId || 0) === Number(session.projectId || 0)
    ? state.projectExport.manualRefinementResults
    : null;
  const finalPathLogModel = needsTableSummary
    ? buildFinalPathLogModel({
      chrName: currentFinalPathChrName,
      finalPathEntry: currentFinalPath,
      finalPathByChr: assembly.finalPathByChr,
      primaryCtgs: assembly.chrCtgs,
      hiddenPrimaryCtgIds: assembly.hiddenPrimaryCtgIds,
      primaryDatasetName,
      grtBaselineEntry: assembly.grtProjectView?.baselineFinalPathByChr?.[currentFinalPathChrName] || null,
      manualRefinementResults,
    })
    : null;
  const finalPathEntriesWithLog = finalPathDisplayEntries.map((entry) => ({
    ...entry,
    graphPreviewSegmentOrder:
      normalizedViewMode === "graph"
      && String(graphPreviewState?.selectedChrName || "").trim() === entry.chrName
        ? graphPreviewState.previewSegmentOrder
        : null,
    finalPathLogModel: needsTableSummary
      ? buildFinalPathLogModel({
        chrName: entry.chrName,
        finalPathEntry: entry.finalPathEntry,
        finalPathByChr: assembly.finalPathByChr,
        primaryCtgs: assembly.chrCtgs,
        hiddenPrimaryCtgIds: assembly.hiddenPrimaryCtgIds,
        primaryDatasetName,
        grtBaselineEntry: assembly.grtProjectView?.baselineFinalPathByChr?.[entry.chrName] || null,
        manualRefinementResults,
      })
      : null,
  }));
  const degapRenderDeps = { escapeAttr, escapeHtml, i18n };
  // Existing DEGAP jobs still belong to their own chromosome. Empty legacy
  // cards render nothing, so they do not bring back the old default panel.
  const graphAddonByChr = Object.fromEntries(finalPathEntriesWithLog.map(({ chrName }) => [
    chrName, renderDegapJobCard({ chrName, degap: assembly.degap }, degapRenderDeps),
  ]));
  const isAllPhasedFinalPath = finalPathEntriesWithLog.length > 1;
  const projectTelomereMotifs = resolveProjectTelomereMotifs(assembly);
  if (isAllPhasedFinalPath) {
    finalPathEntriesWithLog.forEach((entry) => {
      graphAddonByChr[entry.chrName] += renderManualRefinementCard(
        {
          chrName: entry.chrName,
          finalPathEntry: entry.finalPathEntry,
          manualRefinement: assembly.degap?.manualRefinement,
          telomereMotifs: projectTelomereMotifs,
          locale: state.locale,
          includeSettingsModal: false,
        },
        { escapeAttr, escapeHtml },
      );
    });
  }
  const grtBaselineEntry = !assembly.isChrPhased && finalPathEntriesWithLog.length === 1
    ? resolvePrecomputedPath(assembly, currentFinalPathChrName)
    : null;
  const grtBaselineRestore = grtBaselineEntry
    ? {
      available: true,
      targetChrName: currentFinalPathChrName,
      current: isPrecomputedPathCurrent(currentFinalPath, grtBaselineEntry),
    }
    : { available: false };
  const finalPathHistory = resolveFinalPathHistoryStatus(assembly, {
    chrNames: finalPathEntriesWithLog.map((entry) => entry.chrName),
  });
  const referenceView = normalizedViewMode === "graph" && !isAllPhasedFinalPath
    ? readFinalPathReferenceView(state, {
      store: deps.store || null,
      finalPathEntry: currentFinalPath,
    })
    : null;
  return renderFinalPathCard(
    {
      projectName: String(session.projectName || session.projectId || "project"),
      chrName: currentFinalPathChrName,
      finalPathEntry: currentFinalPath,
      viewMode: assembly.finalPathViewMode,
      trackView: { ...assembly.finalPathTrackView, showTelomeres: assembly.trackView?.showTelomeres,
        showCentromeres: assembly.trackView?.showCentromeres },
      alignmentTrackView: assembly.trackView,
      referenceView,
      trackViewportPx: getMeasuredTrackViewportPx("final-path"),
      primaryDatasetName,
      ctgColorContext: { primaryDatasetId: currentProject?.primaryDatasetId,
        supportDatasetIds: currentProject?.supportDatasetIds || [],
        datasets: state.initializer?.datasets || [],
        primaryCtgs: assembly.chrCtgs, supportCtgs: assembly.supportChrCtgs,
        supportMirroredCtgs: assembly.supportMirroredCtgs, sourceCtgs: collectFinalPathSourceCtgs(assembly),
        markerSources: assembly.finalPathMarkerSources },
      graphPreviewSegmentOrder,
      graphAddonByChr,
      degapRuntimeBody: renderDegapRuntime({ degap: assembly.degap }, degapRenderDeps),
      finalPathToastBody: renderManualRefinementToast(
        { manualRefinement: assembly.degap?.manualRefinement },
        { escapeHtml },
      ),
      manualRefinementBody: isAllPhasedFinalPath
        ? renderManualRefinementSettingsModal(
          { manualRefinement: assembly.degap?.manualRefinement, locale: state.locale },
          { escapeAttr, escapeHtml },
        )
        : renderManualRefinementCard(
          {
            chrName: currentFinalPathChrName,
            finalPathEntry: currentFinalPath,
            manualRefinement: assembly.degap?.manualRefinement,
            telomereMotifs: projectTelomereMotifs,
            locale: state.locale,
          },
          { escapeAttr, escapeHtml },
        ),
      canExportFasta: canProjectExportFinalPathFasta(state, currentProject),
      canExportManualRefinement: true,
      canExportDegapJobs: false,
      finalPathLogModel,
      phasedFinalPathOptions,
      finalPathEntries: finalPathEntriesWithLog,
      grtBaselineRestore,
      finalPathHistory,
      controlledTooltips: true,
    },
    {
      escapeAttr,
      escapeHtml,
      i18n,
    },
  );
}
