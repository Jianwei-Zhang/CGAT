import { rememberChromosomeView, restoreChromosomeView } from "./chromosome-view-state.js";
import { buildMainTrackDatasetOptions, resolvePrimaryTrackDatasetId } from "./support-dataset-options.js";
import { cancelAssemblyConfirmDialog } from "./confirm-controller.js";
import { taskScopeKey } from "./subview-task-state.js";
import { hasDeferredReferenceHits } from "../../../services/workflow/reference-evidence.js";
import { hydrateAssemblyCtgDetail, restoreAssemblyLocalEvidence } from "./assembly-ready-stages.js";
import { beginAssemblyViewRequest, currentAssemblyViewRequest } from "./assembly-view-request.js";
import { reconcileLocalSubviewWithMain } from "./subview-fragment-reconcile.js";
import { loadPersistedFinalPathHistory } from "./final-path-history-state.js";
function normalizeFinalPathViewMode(value) {
  return normalizeFinalPathViewModeState(value);
}

function normalizeMembersCardCollapsed(value) {
  return value === false ? false : true;
}

function normalizeString(value) {
  return String(value || "").trim();
}

function normalizeOrient(value) {
  return normalizeString(value) === "-" ? "-" : "+";
}

function annotateGrtSourceCards(ctgs, sourceCards, chrName) {
  const normalizedChrName = normalizeString(chrName);
  const cards = Array.isArray(sourceCards) ? sourceCards : [];
  return (Array.isArray(ctgs) ? ctgs : []).map((ctg) => {
    const datasetName = normalizeString(ctg?.datasetName);
    const originId = normalizeString(ctg?.originId || ctg?.name).replace(/@[^@]+$/, "");
    const card = cards.find(
      (candidate) => candidate.targetChr === normalizedChrName
        && candidate.datasetName === datasetName
        && candidate.contigName === originId,
    );
    if (!card) {
      return ctg;
    }
    return {
      ...ctg,
      grtSourceCardKey: card.sourceCardKey,
      grtPlacementMode: card.placementMode,
      grtRefAlignmentStatus: card.refAlignmentStatus,
      grtAnchorSource: "grt_final_path",
      grtOriginalAssignment: card.originalAssignment,
    };
  });
}

export function backfillFinalPathOriginIds(finalPathByChr, chrName, primaryCtgs, supportCtgs) {
  const source = finalPathByChr && typeof finalPathByChr === "object" && !Array.isArray(finalPathByChr)
    ? finalPathByChr
    : {};
  const normalizedChrName = normalizeString(chrName);
  if (!normalizedChrName) {
    return source;
  }
  const entry = source[normalizedChrName];
  if (!entry || !Array.isArray(entry.segments) || !entry.segments.length) {
    return source;
  }

  const originByCtgId = new Map();
  const ctgs = [...(Array.isArray(primaryCtgs) ? primaryCtgs : []), ...(Array.isArray(supportCtgs) ? supportCtgs : [])];
  ctgs
    .forEach((ctg) => {
      const ctgId = Number(ctg?.assemblyCtgId || 0);
      const originId = normalizeString(ctg?.originId);
      if (ctgId > 0 && originId) {
        originByCtgId.set(ctgId, originId);
      }
    });
  const ctgBySource = new Map();
  ctgs.forEach((ctg) => {
    // An inspection copy on another chr is NOT an adopted Final Path object.
    // Preserve source locators until the user explicitly adds/adopts the copy.
    if (String(ctg.sourceFragment?.groupKey || "").startsWith("manual-fragment:chr-add:")) return;
    const datasetName = normalizeString(ctg?.datasetName).toLowerCase();
    const originId = normalizeString(ctg?.originId || ctg?.name).replace(/@[^@]+$/, "").toLowerCase();
    if (datasetName && originId) {
      ctgBySource.set(`${datasetName}\u0000${originId}`, ctg);
    }
  });

  let changed = false;
  const nextSegments = entry.segments.map((segment) => {
    if (normalizeString(segment?.type).toLowerCase() === "gap") {
      return segment;
    }
    // Split paths deliberately remain immutable source locators. Reattaching a
    // full-source interval to an arbitrary sibling would corrupt its coordinates.
    if (Number(segment?.splitFromAssemblyCtgId) > 0) return segment;
    const ctgId = Number(segment?.assemblyCtgId || 0);
    const sourceDataset = normalizeString(segment?.source?.dataset || segment?.datasetName).toLowerCase();
    const sourceContig = normalizeString(
      segment?.source?.contig || segment?.originId || segment?.ctgName,
    ).toLowerCase();
    const matchedCtg = ctgBySource.get(`${sourceDataset}\u0000${sourceContig}`) || null;
    const nextCtgId = ctgId > 0 ? ctgId : Number(matchedCtg?.assemblyCtgId || 0);
    const originId = normalizeString(segment?.originId)
      || (nextCtgId > 0 ? originByCtgId.get(nextCtgId) || "" : "")
      || normalizeString(matchedCtg?.originId);
    if (!originId && !nextCtgId) {
      return segment;
    }
    changed = true;
    return {
      ...segment,
      ...(originId ? { originId } : {}),
      ...(nextCtgId ? { assemblyCtgId: nextCtgId } : {}),
    };
  });

  if (!changed) {
    return source;
  }
  return {
    ...source,
    [normalizedChrName]: {
      ...entry,
      segments: nextSegments,
    },
  };
}

function resolveSelectedChrName(chromosomes, currentChrName, keepCurrentChr) {
  if (!chromosomes.length) {
    return "";
  }
  if (
    keepCurrentChr
    && currentChrName
    && chromosomes.some((item) => item.chrName === currentChrName)
  ) {
    return currentChrName;
  }
  return chromosomes[0].chrName;
}

function resolveSelectedCtgId(ctgs, currentCtgId, keepCurrentCtg) {
  if (!ctgs.length) {
    return null;
  }
  if (
    keepCurrentCtg
    && currentCtgId
    && ctgs.some((item) => item.assemblyCtgId === currentCtgId)
  ) {
    return currentCtgId;
  }
  return ctgs[0].assemblyCtgId;
}

function resolveSelectedMemberSeqId(detail, previousSeqId) {
  const members = detail?.members || [];
  if (!members.length) {
    return null;
  }
  if (previousSeqId && members.some((item) => item.assemblySeqId === previousSeqId)) {
    return previousSeqId;
  }
  return members[0].assemblySeqId;
}

function containsAssemblyCtgId(primaryCtgs, supportCtgs, assemblyCtgId) {
  const targetId = Number(assemblyCtgId || 0);
  if (!targetId) {
    return false;
  }
  return [...(Array.isArray(primaryCtgs) ? primaryCtgs : []), ...(Array.isArray(supportCtgs) ? supportCtgs : [])]
    .some((ctg) => Number(ctg?.assemblyCtgId || 0) === targetId);
}

function containsDeletedCtgRecordId(deletedCtgs, deletedCtgRecordId) {
  const targetId = Number(deletedCtgRecordId || 0);
  if (!targetId) {
    return false;
  }
  return (Array.isArray(deletedCtgs) ? deletedCtgs : []).some(
    (ctg) => Number(ctg?.deletedCtgRecordId || 0) === targetId,
  );
}

function createEmptySideData() {
  return {
    detail: null,
    candidates: {
      moveTargetCtgs: [],
      addSeqCandidates: [],
    },
  };
}

function buildReferenceTrackMemberRuntimeId(item, index) {
  const existingId = Number(item?.assemblyCtgId || 0);
  if (Number.isFinite(existingId) && existingId > 0) {
    return Math.trunc(existingId);
  }
  const referenceChrId = Math.max(1, Number(item?.referenceChrId || 1));
  const segmentOrder = Math.max(1, Number(item?.segmentOrder || index + 1));
  return Math.trunc(2_000_000_000 + referenceChrId * 100_000 + segmentOrder);
}

function normalizeReferenceTrackMembers(items) {
  return (Array.isArray(items) ? items : []).map((item, index) => {
    const segmentStartBp = Math.max(1, Number(item?.segmentStartBp || item?.anchorStart || 1));
    const segmentEndBp = Math.max(
      segmentStartBp,
      Number(item?.segmentEndBp || (segmentStartBp + Math.max(1, Number(item?.totalLength || 1)) - 1)),
    );
    return {
      ...item,
      sourceKind: String(item?.sourceKind || "ref_segment"),
      assemblyCtgId: buildReferenceTrackMemberRuntimeId(item, index),
      anchorStart: segmentStartBp,
      segmentStartBp,
      segmentEndBp,
      totalLength: Math.max(1, Number(item?.totalLength || (segmentEndBp - segmentStartBp + 1))),
      lengthBp: Math.max(1, Number(item?.lengthBp || item?.totalLength || (segmentEndBp - segmentStartBp + 1))),
      startBp: segmentStartBp,
      endBp: segmentEndBp,
      ...(hasDeferredReferenceHits(item) ? {} : { hits: Array.isArray(item?.hits) ? item.hits.map((hit) => ({ ...hit })) : [] }),
    };
  });
}

function normalizePhasedChrTracks(tracks, chrCtgs) {
  const ctgById = new Map(
    (Array.isArray(chrCtgs) ? chrCtgs : [])
      .map((ctg) => [Number(ctg?.assemblyCtgId || 0), ctg])
      .filter(([ctgId]) => ctgId > 0),
  );
  return (Array.isArray(tracks) ? tracks : [])
    .map((track) => ({
      ...track,
      phasedTrackId: Number(track?.phasedTrackId || 0),
      displayOrder: Number(track?.displayOrder || 0),
      haplotypeKey: normalizeString(track?.haplotypeKey),
      label: normalizeString(track?.label),
      items: (Array.isArray(track?.items) ? track.items : [])
        .map((item) => {
          const assemblyCtgId = Number(item?.assemblyCtgId || 0);
          const sourceCtg = ctgById.get(assemblyCtgId) || null;
          return {
            ...item,
            itemId: Number(item?.itemId || item?.phasedTrackItemId || 0),
            phasedTrackId: Number(item?.phasedTrackId || track?.phasedTrackId || 0),
            assemblyCtgId,
            displayOrder: Number(item?.displayOrder || 0),
            gapBeforePx: Number(item?.gapBeforePx ?? 20),
            orient: normalizeOrient(item?.orient ?? sourceCtg?.orient ?? sourceCtg?.refOrient),
            sourceCtg,
            missingSourceCtg: !sourceCtg,
          };
        })
        .sort((left, right) => left.displayOrder - right.displayOrder || left.itemId - right.itemId),
    }))
    .filter((track) => track.phasedTrackId > 0 && track.haplotypeKey)
    .sort((left, right) => left.displayOrder - right.displayOrder || left.phasedTrackId - right.phasedTrackId);
}

async function loadPhasedChrTracksForAssembly(deps, {
  state,
  currentProject,
  selectedChrName,
  chrCtgs,
}) {
  if (
    !currentProject?.phasedAssemblyEnabled
    || !selectedChrName
    || typeof deps?.listPhasedChrTracks !== "function"
  ) {
    return [];
  }
  const result = await deps.listPhasedChrTracks({
    workspaceRoot: state.session.workspacePath,
    projectId: state.session.projectId,
    parentChrName: selectedChrName,
  });
  return normalizePhasedChrTracks(result?.tracks, chrCtgs);
}

function resolveActivePhasedTrackKey(activeKeyByChr, selectedChrName, phasedChrTracks) {
  const availableKeys = new Set(phasedChrTracks.map((track) => track.haplotypeKey));
  const requested = normalizeString(activeKeyByChr?.[selectedChrName]);
  if (requested && availableKeys.has(requested)) {
    return requested;
  }
  return phasedChrTracks[0]?.haplotypeKey || "";
}

function resolveActiveHitsTrackKey(activeKeyByChr, selectedChrName, phasedChrTracks) {
  const requested = normalizeString(activeKeyByChr?.[selectedChrName]);
  if (requested === "__none") {
    return "";
  }
  if (requested === "primary") {
    return "primary";
  }
  if (requested && phasedChrTracks.some((track) => track.haplotypeKey === requested)) {
    return requested;
  }
  return "primary";
}

async function listReferenceTrackMembersOrEmpty(deps, args) {
  if (typeof deps?.listReferenceTrackMembers !== "function") {
    return { items: [] };
  }
  try {
    const result = await deps.listReferenceTrackMembers({ ...args, deferHits: true, geometryOnly: true });
    return {
      items: normalizeReferenceTrackMembers(result?.items),
    };
  } catch {
    return { items: [] };
  }
}

function assertDataRuntimeDeps(deps, requirements) {
  const functionNames = Array.isArray(requirements) ? requirements : (requirements?.functions || []);
  const valueNames = Array.isArray(requirements) ? [] : (requirements?.values || []);
  const missingFunctions = functionNames.filter((name) => typeof deps?.[name] !== "function");
  const missingValues = valueNames.filter((name) => deps?.[name] == null);
  const missing = [...missingFunctions, ...missingValues];
  if (!missing.length) {
    return;
  }
  throw new TypeError(`Missing assembly data runtime deps: ${missing.join(", ")}`);
}

export async function handleNewSequenceRowAction(host, store, payload, deps) {
  assertDataRuntimeDeps(deps, [
    "rerender",
    "setAssemblyActionFeedback",
  ]);
  const { action, assemblySeqId, seqName } = payload || {};
  if (action === "locate-seq") {
    const state = store.getState();
    if (!state.session.workspacePath || !state.session.projectId) {
      deps.setAssemblyActionFeedback(host, store, {
        actionError: tAssembly(state, "runtime.locateSeqMissingSession"),
        actionStatus: "",
      });
      return;
    }
    store.setState({
      assembly: {
        ...state.assembly,
        activeTab: "assembly",
        selectedMemberSeqId: assemblySeqId,
        actionError: "",
        actionStatus: tAssembly(state, "runtime.locatedSeqActionStatus", {
          seqLabel: seqName || assemblySeqId,
        }),
        summary: tAssembly(state, "runtime.locatedSeqSummary", {
          seqLabel: seqName || assemblySeqId,
        }),
      },
    });
    deps.rerender(host, store);
  }
}

export async function loadAssemblyView(host, store, options, deps) {
  assertDataRuntimeDeps(deps, {
    functions: [
      "buildClearedSubviewState",
      "buildSubviewTrackPairHiddenCtgKey",
      "buildSubviewTrackPairPoolsFromAssembly",
      "filterPrimaryTrackSelectionCtgIds",
      "filterSubviewTrackDragOffsetsBySummary",
      "filterSubviewTrackPairHiddenCtgs",
      "filterSubviewTrackPairSelectionCtgs",
      "getCurrentProject",
      "getProjectAssemblyViewState",
      "getSupportDatasetOptions",
      "listChrViewCtgs",
      "listProjectChromosomes",
      "loadDatasetChrCtgs",
      "loadDeletedCtgsForChr",
      "loadSideDataForCtg",
      "mapAssemblyError",
      "normalizeDeletedCtgRecordIds",
      "normalizeSupportDatasetId",
      "normalizeSupportMirroredCtgs",
      "normalizeTrackSelectionCtgIds",
      "rerender",
    ],
    values: [],
  });
  const { keepCurrentChr, keepCurrentCtg } = options || {};
  const renderLoading = options?.renderLoading !== false;
  const renderResult = options?.renderResult !== false;
  const state = store.getState();
  if (!state.session.workspacePath || !state.session.projectId) {
    return;
  }
  const request = beginAssemblyViewRequest(store);
  const isCurrentRequest = () => {
    const current = store.getState();
    return currentAssemblyViewRequest(store) === request
      && current.session.workspacePath === state.session.workspacePath
      && current.session.projectId === state.session.projectId
      && current.activeRoute === state.activeRoute;
  };
  if (renderLoading) {
    store.setState({
      assembly: {
        ...state.assembly,
        loading: true,
        error: "",
        summary: tAssembly(state, "status.loadingChromosomes"),
      },
    });
    deps.rerender(host, store);
  }

  try {
    const normalizeFinalPathByChrImpl = deps.normalizeFinalPathByChr || normalizeFinalPathByChr;
    const currentProject = deps.getCurrentProject(state);
    const primaryDatasetId = deps.normalizeSupportDatasetId(currentProject?.primaryDatasetId);
    const supportDatasetOptions = deps.getSupportDatasetOptions(state, currentProject);
    const mainTrackDatasetOptions = typeof deps.getMainTrackDatasetOptions === "function"
      ? deps.getMainTrackDatasetOptions(state, currentProject)
      : buildMainTrackDatasetOptions(currentProject, state.initializer?.datasets || []);
    const mainTrackDatasetIdSet = new Set([
      ...mainTrackDatasetOptions.map((item) => item.datasetId),
      ...supportDatasetOptions.map((item) => item.datasetId),
      ...(primaryDatasetId !== null ? [primaryDatasetId] : []),
    ]);
    const projectArgs = { workspaceRoot: state.session.workspacePath, projectId: state.session.projectId };
    const [projectAssemblyViewState, rawGrtProjectView, chromosomeResult, refinementScopesResult, manualRefinementResultsResult] = await Promise.all([
      Promise.resolve().then(() => deps.getProjectAssemblyViewState(projectArgs)),
      typeof deps.getGrtProjectView === "function"
        ? Promise.resolve().then(() => deps.getGrtProjectView(projectArgs))
        : state.assembly.grtProjectView || {},
      Promise.resolve().then(() => deps.listProjectChromosomes({ ...projectArgs, includeMarkerSources: true })),
      typeof deps.listProjectRefinementScopes === "function"
        ? Promise.resolve().then(() => deps.listProjectRefinementScopes(projectArgs)).catch(() => null)
        : null,
      typeof deps.listManualRefinementResults === "function"
        ? Promise.resolve().then(() => deps.listManualRefinementResults(projectArgs)).catch(() => null)
        : null,
    ]);
    if (!isCurrentRequest()) return;
    const grtProjectView = typeof deps.normalizeGrtProjectView === "function"
      ? deps.normalizeGrtProjectView(rawGrtProjectView)
      : {
          baselineFinalPathByChr: rawGrtProjectView.baselineFinalPathByChr || {},
          sourceCards: rawGrtProjectView.sourceCards || [],
          verification: rawGrtProjectView.verification || {},
          recipe: rawGrtProjectView.recipe || {},
        };
    const persistedSupportMirroredCtgs = deps.normalizeSupportMirroredCtgs(
      projectAssemblyViewState?.supportMirroredCtgs,
    );
    const persistedSupportDsCtgLenRulesByChr =
      projectAssemblyViewState?.supportDsCtgLenRulesByChr
      && typeof projectAssemblyViewState.supportDsCtgLenRulesByChr === "object"
      && !Array.isArray(projectAssemblyViewState.supportDsCtgLenRulesByChr)
        ? projectAssemblyViewState.supportDsCtgLenRulesByChr
        : {};
    const persistedSupportDatasetId = deps.normalizeSupportDatasetId(
      projectAssemblyViewState?.supportDatasetId,
    );
    const savedFinalPathByChr = normalizeFinalPathByChrImpl(
      projectAssemblyViewState?.finalPathByChr,
    );
    const baselineFinalPathByChr = normalizeFinalPathByChrImpl(
      grtProjectView.baselineFinalPathByChr,
    );
    const persistedFinalPathByChr = Object.keys(savedFinalPathByChr).length
      ? savedFinalPathByChr
      : baselineFinalPathByChr;
    const canonicalFinalPathByChr = canonicalizeFinalPathOverallLengths(
      persistedFinalPathByChr,
      baselineFinalPathByChr,
    );
    const persistedHiddenPrimaryCtgIdsByChr = normalizeHiddenPrimaryCtgIdsByChr(
      projectAssemblyViewState?.hiddenPrimaryCtgIdsByChr,
    );
    const persistedFinalPathViewMode = normalizeFinalPathViewMode(
      projectAssemblyViewState?.finalPathViewMode,
    );
    const persistedMembersCardCollapsed = normalizeMembersCardCollapsed(
      projectAssemblyViewState?.membersCardCollapsed,
    );
    const persistedDegapProjectState = normalizeDegapProjectState(
      projectAssemblyViewState?.degapProjectState,
    );
    const persistedTrackView = projectAssemblyViewState?.trackView || state.assembly.trackView;
    const persistedTrackScrollState = projectAssemblyViewState?.trackScrollState
      || state.assembly.trackScrollState;
    const persistedSubviewTrackScrollState = projectAssemblyViewState?.subviewTrackScrollState
      || state.assembly.subviewTrackScrollState;
    const persistedFinalPathTrackScrollState = projectAssemblyViewState?.finalPathTrackScrollState
      || state.assembly.finalPathTrackScrollState;
    const currentSupportDatasetId = deps.normalizeSupportDatasetId(state.assembly.supportDatasetId);
    const supportDatasetId = persistedSupportDatasetId !== null && mainTrackDatasetIdSet.has(persistedSupportDatasetId)
      ? persistedSupportDatasetId
      : currentSupportDatasetId !== null && mainTrackDatasetIdSet.has(currentSupportDatasetId)
        ? currentSupportDatasetId
        : supportDatasetOptions[0]?.datasetId || null;
    const persistedPrimaryTrackDatasetId = deps.normalizeSupportDatasetId(
      projectAssemblyViewState?.trackView?.primaryTrackDatasetId,
    );
    const currentPrimaryTrackDatasetId = deps.normalizeSupportDatasetId(
      state.assembly.primaryTrackDatasetId ?? state.assembly.trackView?.primaryTrackDatasetId,
    );
    const primaryTrackDatasetId =
      persistedPrimaryTrackDatasetId !== null && mainTrackDatasetIdSet.has(persistedPrimaryTrackDatasetId)
        ? persistedPrimaryTrackDatasetId
        : currentPrimaryTrackDatasetId !== null && mainTrackDatasetIdSet.has(currentPrimaryTrackDatasetId)
          ? currentPrimaryTrackDatasetId
          : primaryDatasetId ?? mainTrackDatasetOptions[0]?.datasetId ?? null;
    const resolvedTrackView =
      primaryTrackDatasetId !== null && persistedTrackView && typeof persistedTrackView === "object"
        ? (persistedPrimaryTrackDatasetId !== null || primaryTrackDatasetId !== primaryDatasetId
            ? { ...persistedTrackView, primaryTrackDatasetId }
            : persistedTrackView)
        : persistedTrackView;
    const shouldResetSubview =
      supportDatasetId !== currentSupportDatasetId
      || (currentPrimaryTrackDatasetId !== null && primaryTrackDatasetId !== currentPrimaryTrackDatasetId);
    const nextSubview = shouldResetSubview || !state.assembly.subview || typeof state.assembly.subview !== "object"
      ? deps.buildClearedSubviewState(state.assembly)
      : state.assembly.subview;

    const selectedChrName = resolveSelectedChrName(
      chromosomeResult.items,
      state.assembly.selectedChrName,
      keepCurrentChr,
    );
    const chrArgs = { ...projectArgs, chrName: selectedChrName };
    const primaryPromise = selectedChrName
      ? Promise.resolve().then(() => deps.listChrViewCtgs({ ...chrArgs, datasetId: primaryTrackDatasetId }))
      : Promise.resolve({ items: [] });
    const [historyResult, chrCtgResult, phasedChrTracks, refTrackMemberResult, supportChrCtgs,
      deletedCtgs, sideData] = await Promise.all([
      selectedChrName && typeof deps.getMainViewHistoryStatus === "function"
        ? Promise.resolve().then(() => deps.getMainViewHistoryStatus(chrArgs))
        : createEmptyMainViewHistoryStatus(selectedChrName),
      primaryPromise,
      primaryPromise.then((result) => loadPhasedChrTracksForAssembly(deps, {
        state, currentProject, selectedChrName, chrCtgs: result.items,
      })),
      selectedChrName ? listReferenceTrackMembersOrEmpty(deps, chrArgs) : { items: [] },
      selectedChrName && supportDatasetId
        ? Promise.resolve().then(() => deps.loadDatasetChrCtgs(
            projectArgs.workspaceRoot, projectArgs.projectId, selectedChrName, supportDatasetId,
          ))
        : [],
      selectedChrName
        ? Promise.resolve().then(() => deps.loadDeletedCtgsForChr(
            projectArgs.workspaceRoot, projectArgs.projectId, selectedChrName, primaryTrackDatasetId,
          ))
        : [],
      primaryPromise.then((result) => !renderResult && isCurrentRequest()
        ? deps.loadSideDataForCtg(projectArgs.workspaceRoot, projectArgs.projectId,
            resolveSelectedCtgId(result.items, state.assembly.selectedCtgId, keepCurrentCtg))
        : createEmptySideData()),
    ]);
    if (!isCurrentRequest()) return;
    const mainViewHistory = normalizeMainViewHistoryStatus(historyResult, { chrName: selectedChrName });
    const isChrPhased = Boolean(currentProject?.phasedAssemblyEnabled && phasedChrTracks.length);
    const activePhasedTrackKey = resolveActivePhasedTrackKey(
      state.assembly.activePhasedTrackKeyByChr,
      selectedChrName,
      phasedChrTracks,
    );
    const activeHitsTrackKey = resolveActiveHitsTrackKey(
      state.assembly.activeHitsTrackKeyByChr,
      selectedChrName,
      phasedChrTracks,
    );
    const annotatedPrimaryCtgs = annotateGrtSourceCards(
      chrCtgResult.items,
      grtProjectView.sourceCards,
      selectedChrName,
    );
    const annotatedSupportCtgs = annotateGrtSourceCards(
      supportChrCtgs,
      grtProjectView.sourceCards,
      selectedChrName,
    );
    const hydratedFinalPathByChr = backfillFinalPathOriginIds(
      canonicalFinalPathByChr,
      selectedChrName,
      annotatedPrimaryCtgs,
      annotatedSupportCtgs,
    );
    // These offsets belong to the whole project, including unloaded chromosomes.
    const persistedTrackDragOffsets = normalizeTrackDragOffsets(
      projectAssemblyViewState?.trackDragOffsets,
    );
    const persistedSubviewTrackDragOffsets = deps.filterSubviewTrackDragOffsetsBySummary(
      projectAssemblyViewState?.subviewTrackDragOffsets,
      nextSubview?.summary ?? null,
    );
    const persistedSubviewAnchorStateByKey =
      projectAssemblyViewState?.subviewAnchorStateByKey
      && typeof projectAssemblyViewState.subviewAnchorStateByKey === "object"
      && !Array.isArray(projectAssemblyViewState.subviewAnchorStateByKey)
        ? projectAssemblyViewState.subviewAnchorStateByKey
        : {};
    const persistedSubviewHistoryByKey =
      projectAssemblyViewState?.subviewHistoryByKey
      && typeof projectAssemblyViewState.subviewHistoryByKey === "object"
      && !Array.isArray(projectAssemblyViewState.subviewHistoryByKey)
        ? projectAssemblyViewState.subviewHistoryByKey
        : {};
    const selectedCtgId = resolveSelectedCtgId(
      annotatedPrimaryCtgs,
      state.assembly.selectedCtgId,
      keepCurrentCtg,
    );

    const selectedMemberSeqId = resolveSelectedMemberSeqId(
      sideData.detail,
      state.assembly.selectedMemberSeqId,
    );
    const filteredTrackSelections = deps.normalizeTrackSelectionCtgIds(state.assembly.trackSelectedCtgIds).filter((ctgId) =>
      containsAssemblyCtgId(annotatedPrimaryCtgs, [], ctgId),
    );
    const persistedHiddenPrimaryCtgIds = deps.filterPrimaryTrackSelectionCtgIds(
      persistedHiddenPrimaryCtgIdsByChr[selectedChrName]
        || hydratedFinalPathByChr[selectedChrName]?.hiddenPrimaryCtgIds
        || projectAssemblyViewState?.hiddenPrimaryCtgIds,
      {
        ...state.assembly,
        chrCtgs: annotatedPrimaryCtgs,
      },
    );
    const filteredSubviewTrackDragOffsets = persistedSubviewTrackDragOffsets;
    const subviewTrackPairPools = deps.buildSubviewTrackPairPoolsFromAssembly({
      ...state.assembly,
      chrCtgs: annotatedPrimaryCtgs,
      refTrackMembers: refTrackMemberResult.items,
      supportChrCtgs: annotatedSupportCtgs,
      selectedChrName,
    });
    const filteredSubviewTrackPairHiddenCtgs = deps.filterSubviewTrackPairHiddenCtgs(
      nextSubview?.trackPairHiddenCtgs,
      subviewTrackPairPools,
    );
    const filteredSubviewTrackPairHiddenKeySet = new Set(
      filteredSubviewTrackPairHiddenCtgs.map((entry) =>
        deps.buildSubviewTrackPairHiddenCtgKey(entry.trackRole, entry.contigId),
      ),
    );
    const filteredSubviewTrackPairSelections = deps.filterSubviewTrackPairSelectionCtgs(
      nextSubview?.trackPairSelectedCtgs,
      subviewTrackPairPools,
    ).filter(
      (entry) => !filteredSubviewTrackPairHiddenKeySet.has(
        deps.buildSubviewTrackPairHiddenCtgKey(entry.trackRole, entry.contigId),
      ),
    );
    const filteredDeletedSelections = deps.normalizeDeletedCtgRecordIds(
      state.assembly.selectedDeletedCtgRecordIds,
    ).filter((recordId) => containsDeletedCtgRecordId(deletedCtgs, recordId));

    store.setState({
      assembly: {
        ...store.getState().assembly,
        loading: false,
        error: "",
        ...(refinementScopesResult && typeof refinementScopesResult === "object"
          ? { refinementScopes: refinementScopesResult }
          : {}),
        ...(Array.isArray(manualRefinementResultsResult)
          ? { manualRefinementResults: manualRefinementResultsResult }
          : {}),
        sourceEditingReloadRequired: false,
        referenceGenomeId: chromosomeResult.referenceGenomeId || 0,
        unplacedCtgCount: chromosomeResult.unplacedCtgCount || 0,
        unplacedBp: chromosomeResult.unplacedBp || 0,
        chromosomes: chromosomeResult.items,
        finalPathMarkerSources: chromosomeResult.markerSources || [],
        telomereMotifs: Array.isArray(chromosomeResult.telomereMotifs)
          ? chromosomeResult.telomereMotifs
          : undefined,
        chrPickerOpen: false,
        selectedChrName,
        mainViewHistory,
        chrCtgs: annotatedPrimaryCtgs,
        phasedChrTracks,
        isChrPhased,
        activePhasedTrackKey,
        activeHitsTrackKey,
        refTrackMembers: refTrackMemberResult.items,
        supportDatasetId,
        primaryTrackDatasetId,
        trackView: resolvedTrackView,
        supportDsCtgLenRulesByChr: persistedSupportDsCtgLenRulesByChr,
        supportDsCtgLenRulesDialogOpen: false,
        supportChrCtgs: annotatedSupportCtgs,
        deletedCtgs,
        selectedDeletedCtgRecordIds: filteredDeletedSelections,
        trackSelectedCtgIds: filteredTrackSelections,
        supportMirroredCtgs: persistedSupportMirroredCtgs,
        finalPathByChr: hydratedFinalPathByChr,
        grtProjectView,
        finalPathViewMode: persistedFinalPathViewMode,
        degapProjectState: persistedDegapProjectState,
        degap: {
          ...store.getState().assembly.degap,
          jobs: persistedDegapProjectState.jobs,
          settingsPanelDismissed: persistedDegapProjectState.settingsPanelDismissed,
          collapsedJobCardChrNames: persistedDegapProjectState.collapsedJobCardChrNames,
          manualRefinement: normalizeManualRefinementState(persistedDegapProjectState.manualRefinement),
          pendingJobIntent: null,
        },
        membersCardCollapsed: persistedMembersCardCollapsed,
        hiddenPrimaryCtgIds: persistedHiddenPrimaryCtgIds,
        hiddenPrimaryCtgIdsByChr: persistedHiddenPrimaryCtgIdsByChr,
        trackDragOffsets: persistedTrackDragOffsets,
        subviewTrackDragOffsets: filteredSubviewTrackDragOffsets,
        subviewAnchorStateByKey: persistedSubviewAnchorStateByKey,
        subviewHistoryByKey: persistedSubviewHistoryByKey,
        finalPathHistoryByChr: loadPersistedFinalPathHistory(
          state.session?.workspacePath,
          state.session?.projectId,
        ),
        subviewCompositionCandidates: [],
        subviewCompositionCandidatesLoaded: false,
        trackScrollState: persistedTrackScrollState,
        subviewTrackScrollState: persistedSubviewTrackScrollState,
        finalPathTrackScrollState: persistedFinalPathTrackScrollState,
        selectedCtgId,
        ctgDetail: sideData.detail,
        ctgDetailLoading: renderResult && Boolean(selectedCtgId),
        ctgDetailError: "",
        subviewRestoring: false, subviewRestoringSummary: null, subviewRestoreError: "",
        editCandidates: sideData.candidates,
        selectedMemberSeqId,
        subview: {
          ...nextSubview,
          trackPairHiddenCtgs: filteredSubviewTrackPairHiddenCtgs,
          trackPairSelectedCtgs: filteredSubviewTrackPairSelections,
        },
        summary: tAssembly(state, "runtime.loadViewLoadedSummary", {
          count: chromosomeResult.items.length,
        }),
      },
    });
    const tasksReady = await deps.prepareLocalViewTasks?.(store) ?? true;
    if (!isCurrentRequest()) return;
    const loadedAssembly = store.getState().assembly;
    const compositionKey = deps.buildSubviewCompositionHistoryKey?.(selectedChrName) || "";
    if (tasksReady && compositionKey && loadedAssembly.subviewHistoryByKey?.[compositionKey]
      && !Object.hasOwn(loadedAssembly.localViewTasks?.scopes || {}, taskScopeKey(loadedAssembly))) {
      const activated = deps.activateSubviewCompositionHistory?.(loadedAssembly, {
        stateOrLocale: store.getState(),
      });
      if (activated?.assembly) store.setState({ assembly: activated.assembly });
    }
    store.setState({ assembly: reconcileLocalSubviewWithMain(store.getState().assembly) });
    if (renderResult) {
      const restoring = Boolean(store.getState().assembly.subview?.summary && deps.refreshSubviewPairwiseEvidence);
      store.setState({ assembly: { ...store.getState().assembly, subviewRestoring: restoring, subviewRestoringSummary: store.getState().assembly.subview?.summary } });
      if (!isCurrentRequest()) return;
      // The Main evidence/identity/history barrier is complete. Render it once,
      // but never expose a persisted Local graph as if runtime hits were ready.
      deps.rerender(host, store);
      await Promise.all([
        hydrateAssemblyCtgDetail(host, store, deps, { afterPaint: true }),
        restoring ? restoreAssemblyLocalEvidence(host, store, deps, { afterPaint: true }) : null,
      ]);
      return;
    }
  } catch (error) {
    if (!isCurrentRequest()) return;
    const mappedError = deps.mapAssemblyError({ error, stateOrLocale: store.getState() });
    store.setState({
      assembly: {
        ...store.getState().assembly,
        loading: false,
        ctgDetailLoading: false, ctgDetailError: "",
        subviewRestoring: false, subviewRestoringSummary: null, subviewRestoreError: "",
        supportChrCtgs: [],
        refTrackMembers: [],
        phasedChrTracks: [],
        isChrPhased: false,
        deletedCtgs: [],
        selectedDeletedCtgRecordIds: [],
        error: mappedError.userMessage,
        summary: tAssembly(store.getState(), "status.assemblyLoadFailed"),
      },
    });
  }

  if (renderResult) deps.rerender(host, store);
}

export async function selectChromosome(host, store, chrName, deps) {
  assertDataRuntimeDeps(deps, [
    "buildClearedSubviewState",
    "getCurrentProject",
    "listChrViewCtgs",
    "loadDatasetChrCtgs",
    "loadDeletedCtgsForChr",
    "loadSideDataForCtg",
    "mapAssemblyError",
    "normalizeSupportDatasetId",
    "rerender",
  ]);
  let state = store.getState();
  if (!state.session.workspacePath || !state.session.projectId) {
    return;
  }
  cancelAssemblyConfirmDialog(store);
  state = store.getState();
  const request = beginAssemblyViewRequest(store);
  if (typeof deps.waitForProjectViewMutations === "function") {
    await deps.waitForProjectViewMutations();
    const latest = store.getState();
    if (currentAssemblyViewRequest(store) !== request
      || latest.session?.workspacePath !== state.session.workspacePath
      || latest.session?.projectId !== state.session.projectId) return;
    // A completed phase mutation may have compacted Final Path entries while
    // navigation waited. Never spread the older pre-barrier assembly snapshot.
    state = latest;
  }
  rememberChromosomeView(store, state);
  const previousView = restoreChromosomeView(store, chrName, state);
  const isCurrentRequest = () => {
    const current = store.getState();
    return currentAssemblyViewRequest(store) === request
      && current.session.workspacePath === state.session.workspacePath
      && current.session.projectId === state.session.projectId
      && current.assembly.selectedChrName === chrName
      && current.activeRoute === state.activeRoute;
  };
  const hiddenPrimaryCtgIdsByChr = normalizeHiddenPrimaryCtgIdsByChr(
    state.assembly.hiddenPrimaryCtgIdsByChr,
  );

  store.setState({
    assembly: {
      ...state.assembly,
      ...(previousView?.trackView ? { trackView: previousView.trackView } : {}),
      ...(previousView?.trackScrollState ? { trackScrollState: previousView.trackScrollState } : {}),
      ...(previousView?.finalPathTrackScrollState ? { finalPathTrackScrollState: previousView.finalPathTrackScrollState } : {}),
      loading: true,
      error: "",
      chrPickerOpen: state.assembly.chrPickerOpen === true,
      selectedChrName: chrName,
      mainViewHistory: createEmptyMainViewHistoryStatus(chrName),
      historyHighlightCtgId: null,
      chrCtgs: [],
      refTrackMembers: [],
      phasedChrTracks: [],
      isChrPhased: false,
      activePhasedTrackKey: "",
      activeHitsTrackKey: "primary",
      supportChrCtgs: [],
      deletedCtgs: [],
      selectedDeletedCtgRecordIds: [],
      trackSelectedCtgIds: [],
      hiddenPrimaryCtgIds: hiddenPrimaryCtgIdsByChr[chrName] || [],
      subviewTrackDragOffsets: [],
      subviewCompositionCandidates: [],
      subviewCompositionCandidatesLoaded: false,
      selectedCtgId: null,
      selectedMemberSeqId: null,
      ctgDetail: null, ctgDetailLoading: false, ctgDetailError: "",
      subviewRestoring: false, subviewRestoringSummary: null, subviewRestoreError: "",
      editCandidates: createEmptySideData().candidates,
      subview: deps.buildClearedSubviewState(state.assembly),
      summary: tAssembly(state, "runtime.loadChrSummary", { chrName }),
    },
  });
  deps.rerender(host, store);

  try {
    const currentProject = deps.getCurrentProject(state);
    const primaryDatasetId = resolvePrimaryTrackDatasetId(state.assembly, currentProject);
    const supportDatasetId = deps.normalizeSupportDatasetId(state.assembly.supportDatasetId);
    const args = {
      workspaceRoot: state.session.workspacePath,
      projectId: state.session.projectId,
      chrName,
    };
    // Required chromosome reads are independent. Phased normalization follows
    // primary loading; selected details now belong to the post-paint stage.
    const primaryPromise = Promise.resolve().then(() => deps.listChrViewCtgs({
      ...args,
      datasetId: primaryDatasetId,
    }));
    const phasedPromise = currentProject?.phasedAssemblyEnabled
      && typeof deps.listPhasedChrTracks === "function"
      ? Promise.resolve().then(() => deps.listPhasedChrTracks({
          workspaceRoot: args.workspaceRoot,
          projectId: args.projectId,
          parentChrName: chrName,
        }))
      : Promise.resolve({ tracks: [] });
    const [chrCtgResult, historyResult, phasedResult, refTrackMemberResult, supportChrCtgs,
      deletedCtgs, sideData] = await Promise.all([
      primaryPromise,
      typeof deps.getMainViewHistoryStatus === "function"
        ? Promise.resolve().then(() => deps.getMainViewHistoryStatus(args))
        : createEmptyMainViewHistoryStatus(chrName),
      phasedPromise,
      listReferenceTrackMembersOrEmpty(deps, args),
      supportDatasetId !== null
        ? Promise.resolve().then(() => deps.loadDatasetChrCtgs(
            args.workspaceRoot, args.projectId, chrName, supportDatasetId,
          ))
        : [],
      Promise.resolve().then(() => deps.loadDeletedCtgsForChr(
        args.workspaceRoot, args.projectId, chrName, primaryDatasetId,
      )),
      createEmptySideData(),
    ]);
    if (!isCurrentRequest()) return;
    const mainViewHistory = normalizeMainViewHistoryStatus(historyResult, { chrName });
    const phasedChrTracks = normalizePhasedChrTracks(phasedResult?.tracks, chrCtgResult.items);
    const isChrPhased = Boolean(currentProject?.phasedAssemblyEnabled && phasedChrTracks.length);
    const activePhasedTrackKey = resolveActivePhasedTrackKey(
      state.assembly.activePhasedTrackKeyByChr,
      chrName,
      phasedChrTracks,
    );
    const activeHitsTrackKey = resolveActiveHitsTrackKey(
      state.assembly.activeHitsTrackKeyByChr,
      chrName,
      phasedChrTracks,
    );
    const grtSourceCards = state.assembly.grtProjectView?.sourceCards || [];
    const annotatedPrimaryCtgs = annotateGrtSourceCards(
      chrCtgResult.items,
      grtSourceCards,
      chrName,
    );
    const annotatedSupportCtgs = annotateGrtSourceCards(
      supportChrCtgs,
      grtSourceCards,
      chrName,
    );
    const hydratedFinalPathByChr = backfillFinalPathOriginIds(
      state.assembly.finalPathByChr,
      chrName,
      annotatedPrimaryCtgs,
      annotatedSupportCtgs,
    );
    const selectedCtgId = resolveSelectedCtgId(annotatedPrimaryCtgs, previousView?.selectedCtgId ?? null, true);
    const filterPrimaryHiddenIds = typeof deps.filterPrimaryTrackSelectionCtgIds === "function"
      ? deps.filterPrimaryTrackSelectionCtgIds
      : (values) => values;
    const filteredHiddenPrimaryCtgIds = filterPrimaryHiddenIds(
      hiddenPrimaryCtgIdsByChr[chrName]
        || state.assembly.finalPathByChr?.[chrName]?.hiddenPrimaryCtgIds
        || [],
      {
        ...state.assembly,
        chrCtgs: annotatedPrimaryCtgs,
        mainViewHistory,
      },
    );

    store.setState({
      assembly: {
        ...store.getState().assembly,
        loading: false,
        mainViewHistory,
        chrCtgs: annotatedPrimaryCtgs,
        phasedChrTracks,
        isChrPhased,
        activePhasedTrackKey,
        activeHitsTrackKey,
        refTrackMembers: refTrackMemberResult.items,
        supportChrCtgs: annotatedSupportCtgs,
        finalPathByChr: hydratedFinalPathByChr,
        deletedCtgs,
        selectedDeletedCtgRecordIds: (previousView?.selectedDeletedCtgRecordIds || []).filter(id =>
          deletedCtgs.some(ctg => Number(ctg.deletedCtgRecordId) === Number(id))),
        trackSelectedCtgIds: filterPrimaryHiddenIds(previousView?.trackSelectedCtgIds || [], {
          ...store.getState().assembly, chrCtgs: annotatedPrimaryCtgs, mainViewHistory,
        }),
        hiddenPrimaryCtgIds: filteredHiddenPrimaryCtgIds,
        hiddenPrimaryCtgIdsByChr,
        subviewTrackDragOffsets: [],
        selectedCtgId,
        ctgDetail: sideData.detail, ctgDetailLoading: Boolean(selectedCtgId), ctgDetailError: "",
        editCandidates: sideData.candidates,
        selectedMemberSeqId: previousView?.selectedMemberSeqId ?? resolveSelectedMemberSeqId(sideData.detail, null),
        subview: deps.buildClearedSubviewState(state.assembly),
        summary: tAssembly(store.getState(), "runtime.chrLoadedSummary", { chrName }),
      },
    });
    const tasksReady = await deps.prepareLocalViewTasks?.(store) ?? true;
    if (!isCurrentRequest()) return;
    const loadedAssembly = store.getState().assembly;
    const compositionKey = deps.buildSubviewCompositionHistoryKey?.(chrName) || "";
    if (tasksReady && compositionKey && loadedAssembly.subviewHistoryByKey?.[compositionKey]
      && !Object.hasOwn(loadedAssembly.localViewTasks?.scopes || {}, taskScopeKey(loadedAssembly))) {
      const activated = deps.activateSubviewCompositionHistory?.(loadedAssembly, {
        stateOrLocale: store.getState(),
      });
      if (activated?.assembly) store.setState({ assembly: activated.assembly });
    }
    store.setState({ assembly: reconcileLocalSubviewWithMain(store.getState().assembly) });
    const restoring = Boolean(store.getState().assembly.subview?.summary && deps.refreshSubviewPairwiseEvidence);
    store.setState({ assembly: { ...store.getState().assembly, subviewRestoring: restoring, subviewRestoringSummary: store.getState().assembly.subview?.summary } });
    if (!isCurrentRequest()) return;
    deps.rerender(host, store);
    await Promise.all([
      hydrateAssemblyCtgDetail(host, store, deps, { afterPaint: true }),
      restoring ? restoreAssemblyLocalEvidence(host, store, deps, { afterPaint: true }) : null,
    ]);
    return;
  } catch (error) {
    if (!isCurrentRequest()) {
      return;
    }
    const mappedError = deps.mapAssemblyError({ error, stateOrLocale: store.getState() });
    store.setState({
      assembly: {
        ...store.getState().assembly,
        loading: false,
        ctgDetailLoading: false, ctgDetailError: "",
        subviewRestoring: false, subviewRestoringSummary: null, subviewRestoreError: "",
        supportChrCtgs: [],
        refTrackMembers: [],
        phasedChrTracks: [],
        isChrPhased: false,
        deletedCtgs: [],
        selectedDeletedCtgRecordIds: [],
        error: mappedError.userMessage,
        summary: tAssembly(store.getState(), "runtime.chrLoadFailedSummary", { chrName }),
      },
    });
  }

  deps.rerender(host, store);
}

export async function selectCtg(host, store, assemblyCtgId, options = {}, deps) {
  assertDataRuntimeDeps(deps, [
    "loadSideDataForCtg",
    "mapAssemblyError",
    "normalizeTrackFocusMode",
    "rerender",
    "setPendingTrackAutoFocusMode",
  ]);
  const state = store.getState();
  if (!Number.isSafeInteger(assemblyCtgId) || assemblyCtgId <= 0) return;
  if (!state.session.workspacePath || !state.session.projectId) {
    return;
  }
  // Member selection is a paint/detail operation, not an Assembly reload. Keep
  // the mounted plots, popovers, focus and viewport while side data is pending.
  const quiet = options.quiet !== false && typeof deps.patchSelection === "function";
  if (quiet && state.assembly.loading) return;
  deps.setPendingTrackAutoFocusMode(
    options?.preserveViewport === true
      ? null
      : deps.normalizeTrackFocusMode(options.focusMode),
  );
  const refresh = (focus = false) => quiet
    ? deps.patchSelection(host, store, { focus })
    : deps.rerender(host, store);
  store.setState({
    assembly: {
      ...state.assembly,
      loading: !quiet,
      error: "",
      selectedCtgId: assemblyCtgId,
      trackSelectedCtgIds: [],
      selectedDeletedCtgRecordIds: [],
      ctgDetail: null, ctgDetailLoading: Boolean(assemblyCtgId), ctgDetailError: "",
      editCandidates: createEmptySideData().candidates,
      selectedMemberSeqId: null,
      summary: tAssembly(state, "runtime.loadCtgDetailSummary", { assemblyCtgId }),
    },
  });
  refresh(true);

  await hydrateAssemblyCtgDetail(host, store, {
    ...deps, patchSelection: () => {
      const latest = store.getState();
      store.setState({ assembly: { ...latest.assembly, loading: false,
        summary: tAssembly(latest, latest.assembly.ctgDetailError
          ? "runtime.ctgDetailLoadFailedSummary" : "runtime.ctgDetailLoadedSummary", { assemblyCtgId }),
      } });
      refresh();
    },
  });
}

export async function runCtgSearch(host, store, rawKeyword, deps) {
  assertDataRuntimeDeps(deps, [
    "mapAssemblyError",
    "rerender",
    "selectCtg",
  ]);
  const keyword = String(rawKeyword || "").trim();
  if (!keyword) {
    const mappedError = deps.mapAssemblyError({
      error: {
        code: "CTG_SEARCH_KEYWORD_REQUIRED",
        message: "ctg search keyword is required",
      },
      stateOrLocale: store.getState(),
    });
    store.setState({
      assembly: {
        ...store.getState().assembly,
        actionError: "",
        actionStatus: mappedError.userMessage,
      },
    });
    deps.rerender(host, store);
    return;
  }
  const state = store.getState();
  const keywordLower = keyword.toLowerCase();
  const numericId = Number(keyword);
  const matched = state.assembly.chrCtgs.find((ctg) => {
    if (Number.isFinite(numericId) && numericId > 0 && ctg.assemblyCtgId === Math.trunc(numericId)) {
      return true;
    }
    return String(ctg.name || "").toLowerCase().includes(keywordLower);
  });
  if (!matched) {
    const mappedError = deps.mapAssemblyError({
      error: {
        code: "CURRENT_CHR_NO_MATCHING_CTG",
        message: `current chromosome search miss for keyword ${keyword}`,
      },
      stateOrLocale: state,
    });
    store.setState({
      assembly: {
        ...state.assembly,
        actionStatus: "",
        actionError: mappedError.userMessage,
      },
    });
    deps.rerender(host, store);
    return;
  }
  await deps.selectCtg(host, store, matched.assemblyCtgId);
}

export async function loadSideDataForCtg(workspaceRoot, projectId, assemblyCtgId, deps) {
  assertDataRuntimeDeps(deps, ["getCtgDetail"]);
  if (!assemblyCtgId) return createEmptySideData();
  const detail = await deps.getCtgDetail({ workspaceRoot, projectId, assemblyCtgId });
  // No UI consumes editCandidates. Actual Local composition pickers already
  // load their own full catalog on opening; do not prefetch every move target.
  return { detail, candidates: createEmptySideData().candidates };
}

export async function loadDatasetChrCtgs(workspaceRoot, projectId, chrName, datasetId, deps) {
  assertDataRuntimeDeps(deps, [
    "listChrViewCtgs",
    "normalizeSupportDatasetId",
  ]);
  const normalizedDatasetId = deps.normalizeSupportDatasetId(datasetId);
  const normalizedChrName = String(chrName || "").trim();
  if (!workspaceRoot || !projectId || !normalizedChrName || normalizedDatasetId === null) {
    return [];
  }
  try {
    const result = await deps.listChrViewCtgs({
      workspaceRoot,
      projectId,
      chrName: normalizedChrName,
      datasetId: normalizedDatasetId,
    });
    return Array.isArray(result?.items) ? result.items : [];
  } catch {
    return [];
  }
}

export async function loadDeletedCtgsForChr(workspaceRoot, projectId, chrName, datasetId = null, deps) {
  assertDataRuntimeDeps(deps, [
    "listDeletedCtgs",
  ]);
  const normalizedChrName = String(chrName || "").trim();
  if (!workspaceRoot || !projectId || !normalizedChrName) {
    return [];
  }
  try {
    const result = await deps.listDeletedCtgs({
      workspaceRoot,
      projectId,
      chrName: normalizedChrName,
      datasetId,
    });
    return Array.isArray(result?.items) ? result.items : [];
  } catch {
    return [];
  }
}
import {
  canonicalizeFinalPathOverallLengths,
  normalizeFinalPathByChr,
  normalizeFinalPathViewMode as normalizeFinalPathViewModeState,
} from "./final-path-state.js";
import { normalizeDegapProjectState } from "./degap-state.js";
import { normalizeManualRefinementState } from "./manual-refinement-state.js";
import { tAssembly } from "./i18n.js";
import { normalizeHiddenPrimaryCtgIdsByChr, normalizeTrackDragOffsets } from "./selection-state.js";
import {
  createEmptyMainViewHistoryStatus,
  normalizeMainViewHistoryStatus,
} from "./main-view-history-state.js";
