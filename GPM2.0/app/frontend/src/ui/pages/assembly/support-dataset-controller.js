import {
  buildSupportDsStorageKey,
  loadSupportDsState,
  reconcileSupportDsSelection,
  saveSupportDsState,
} from "./support-ds-session.js";
import {
  normalizeHiddenPrimaryCtgIdsByChr,
  normalizeSupportDatasetId,
} from "./selection-state.js";
import { normalizeFinalPathViewMode } from "./final-path-state.js";
import { normalizeViewportScrollState } from "./scroll-position-state.js";
import { resolvePrimaryTrackDatasetId } from "./support-dataset-options.js";

function buildPersistPayloadFromAssembly(state, nextAssemblyState, supportDatasetId) {
  const trackView = nextAssemblyState.trackView && typeof nextAssemblyState.trackView === "object"
    ? nextAssemblyState.trackView
    : {};
  const primaryTrackDatasetId = normalizeSupportDatasetId(
    nextAssemblyState.primaryTrackDatasetId ?? trackView.primaryTrackDatasetId,
  );
  const nextTrackView = primaryTrackDatasetId !== null
    ? { ...trackView, primaryTrackDatasetId }
    : trackView;
  return {
    workspaceRoot: state.session.workspacePath,
    projectId: state.session.projectId,
    supportDatasetId,
    trackView: nextTrackView,
    supportDsCtgLenRulesByChr:
      nextAssemblyState.supportDsCtgLenRulesByChr
      && typeof nextAssemblyState.supportDsCtgLenRulesByChr === "object"
      && !Array.isArray(nextAssemblyState.supportDsCtgLenRulesByChr)
        ? nextAssemblyState.supportDsCtgLenRulesByChr
        : {},
    supportMirroredCtgs: Array.isArray(nextAssemblyState.supportMirroredCtgs)
      ? nextAssemblyState.supportMirroredCtgs
      : [],
    hiddenPrimaryCtgIds: Array.isArray(nextAssemblyState.hiddenPrimaryCtgIds)
      ? nextAssemblyState.hiddenPrimaryCtgIds
      : [],
    hiddenPrimaryCtgIdsByChr: normalizeHiddenPrimaryCtgIdsByChr(
      nextAssemblyState.hiddenPrimaryCtgIdsByChr,
    ),
    trackDragOffsets: Array.isArray(nextAssemblyState.trackDragOffsets)
      ? nextAssemblyState.trackDragOffsets
      : [],
    subviewTrackDragOffsets: Array.isArray(nextAssemblyState.subviewTrackDragOffsets)
      ? nextAssemblyState.subviewTrackDragOffsets
      : [],
    subviewAnchorStateByKey:
      nextAssemblyState.subviewAnchorStateByKey
      && typeof nextAssemblyState.subviewAnchorStateByKey === "object"
      && !Array.isArray(nextAssemblyState.subviewAnchorStateByKey)
        ? nextAssemblyState.subviewAnchorStateByKey
        : {},
    subviewHistoryByKey:
      nextAssemblyState.subviewHistoryByKey
      && typeof nextAssemblyState.subviewHistoryByKey === "object"
      && !Array.isArray(nextAssemblyState.subviewHistoryByKey)
        ? nextAssemblyState.subviewHistoryByKey
        : {},
    trackScrollState: normalizeViewportScrollState(nextAssemblyState.trackScrollState),
    subviewTrackScrollState: normalizeViewportScrollState(
      nextAssemblyState.subviewTrackScrollState,
    ),
    finalPathTrackScrollState: normalizeViewportScrollState(
      nextAssemblyState.finalPathTrackScrollState,
    ),
    membersCardCollapsed: nextAssemblyState.membersCardCollapsed === false ? false : true,
    finalPathViewMode: normalizeFinalPathViewMode(nextAssemblyState.finalPathViewMode),
    finalPathByChr:
      nextAssemblyState.finalPathByChr
      && typeof nextAssemblyState.finalPathByChr === "object"
      && !Array.isArray(nextAssemblyState.finalPathByChr)
        ? nextAssemblyState.finalPathByChr
        : {},
    degapProjectState:
      nextAssemblyState.degapProjectState
      && typeof nextAssemblyState.degapProjectState === "object"
      && !Array.isArray(nextAssemblyState.degapProjectState)
        ? nextAssemblyState.degapProjectState
        : {},
  };
}

export function createSupportDatasetController({
  buildClearedSubviewState,
  getCurrentProject = () => null,
  getMainTrackDatasetOptions = null,
  getSupportDatasetOptions,
  loadDeletedCtgsForChr = null,
  loadPrimaryChrCtgs = null,
  loadSupportChrCtgs,
  persistProjectAssemblyViewState,
  rerender,
  session,
}) {
  function resolveCandidateOptions(state) {
    const supportDatasetOptions = getSupportDatasetOptions(state);
    const mainTrackDatasetOptions = typeof getMainTrackDatasetOptions === "function"
      ? getMainTrackDatasetOptions(state)
      : supportDatasetOptions;
    const candidateOptions = mainTrackDatasetOptions.length
      ? mainTrackDatasetOptions
      : supportDatasetOptions;
    return { supportDatasetOptions, candidateOptions };
  }

  function syncSupportDatasetSelection(store, storage = null) {
    const state = store.getState();
    const workspacePath = String(state?.session?.workspacePath || "").trim();
    const projectId = Number(state?.session?.projectId || 0);
    const storageKey = buildSupportDsStorageKey(workspacePath, projectId);

    if (!storageKey) {
      session.lastSupportDsSessionKey = "";
      session.lastSupportDsSelection = null;
      return { changed: false, supportDatasetId: null };
    }

    const { supportDatasetOptions, candidateOptions } = resolveCandidateOptions(state);
    const candidateIds = new Set(candidateOptions.map((dataset) => dataset.datasetId));
    const currentSelection = normalizeSupportDatasetId(state.assembly.supportDatasetId);
    const defaultSupportSelection = supportDatasetOptions[0]?.datasetId || null;

    if (storageKey !== session.lastSupportDsSessionKey) {
      session.lastSupportDsSessionKey = storageKey;
      if (currentSelection !== null && candidateIds.has(currentSelection)) {
        saveSupportDsState(
          workspacePath,
          projectId,
          { supportDatasetId: currentSelection },
          storage || undefined,
        );
        session.lastSupportDsSelection = currentSelection;
        return { changed: false, supportDatasetId: currentSelection };
      }
      const savedState = loadSupportDsState(
        workspacePath,
        projectId,
        storage || undefined,
      );
      const restoredDatasetId = normalizeSupportDatasetId(savedState?.supportDatasetId);
      const nextSelection = restoredDatasetId !== null && candidateIds.has(restoredDatasetId)
        ? restoredDatasetId
        : defaultSupportSelection;
      if (nextSelection !== null && nextSelection !== restoredDatasetId) {
        saveSupportDsState(
          workspacePath,
          projectId,
          { supportDatasetId: nextSelection },
          storage || undefined,
        );
      }
      session.lastSupportDsSelection = nextSelection;
      if (normalizeSupportDatasetId(state.assembly.supportDatasetId) !== nextSelection) {
        return { changed: true, supportDatasetId: nextSelection };
      }
      return { changed: false, supportDatasetId: nextSelection };
    }

    const reconciliation = reconcileSupportDsSelection({
      workspacePath,
      projectId,
      currentSelection,
      candidateIds,
      storage: storage || undefined,
    });
    if (reconciliation.invalidated) {
      const fallbackSelection = defaultSupportSelection;
      session.lastSupportDsSelection = fallbackSelection;
      if (currentSelection !== fallbackSelection) {
        return { changed: true, supportDatasetId: fallbackSelection };
      }
    }
    if (currentSelection === null && defaultSupportSelection !== null) {
      session.lastSupportDsSelection = defaultSupportSelection;
      saveSupportDsState(
        workspacePath,
        projectId,
        { supportDatasetId: defaultSupportSelection },
        storage || undefined,
      );
      return { changed: true, supportDatasetId: defaultSupportSelection };
    }

    if (currentSelection !== session.lastSupportDsSelection) {
      saveSupportDsState(
        workspacePath,
        projectId,
        { supportDatasetId: currentSelection },
        storage || undefined,
      );
      session.lastSupportDsSelection = currentSelection;
    }

    return { changed: false, supportDatasetId: currentSelection };
  }

  function clearMainSelection(assembly) {
    // Only an unfinished Ctrl/Cmd selection belongs to the changing Main tracks.
    return assembly.subviewWorkspace?.activeId && assembly.subview?.summary ? {}
      : { subviewTrackDragOffsets: [], subview: buildClearedSubviewState(assembly) };
  }

  function buildAssemblyStateForSupportDatasetSelection(assembly, supportDatasetId) {
    const nextSupportDatasetClearedAssembly = {
      ...assembly,
      supportChrCtgs: [],
    };
    return {
      ...nextSupportDatasetClearedAssembly,
      supportDatasetId,
      trackSelectedCtgIds: [],
      ...clearMainSelection(assembly),
      selectedDeletedCtgRecordIds: [],
      summary: "",
    };
  }

  function buildAssemblyStateForPrimaryTrackDatasetSelection(assembly, primaryTrackDatasetId) {
    const nextTrackView = {
      ...(assembly.trackView && typeof assembly.trackView === "object" ? assembly.trackView : {}),
      ...(primaryTrackDatasetId !== null ? { primaryTrackDatasetId } : {}),
    };
    return {
      ...assembly,
      primaryTrackDatasetId,
      trackView: nextTrackView,
      chrCtgs: [],
      deletedCtgs: [],
      selectedCtgId: null,
      selectedMemberSeqId: null,
      ctgDetail: null,
      ctgDetailLoading: false,
      ctgDetailError: "",
      trackSelectedCtgIds: [],
      ...clearMainSelection(assembly),
      selectedDeletedCtgRecordIds: [],
      summary: "",
    };
  }

  async function applySupportDatasetSelection(
    host,
    store,
    rawSupportDatasetId,
    overrides = {},
  ) {
    const state = store.getState();
    const supportDatasetId = normalizeSupportDatasetId(rawSupportDatasetId);
    const currentSupportDatasetId = normalizeSupportDatasetId(
      state.assembly.supportDatasetId,
    );
    if (supportDatasetId === currentSupportDatasetId) {
      return false;
    }

    const nextAssemblyState = buildAssemblyStateForSupportDatasetSelection(
      state.assembly,
      supportDatasetId,
    );
    store.setState({
      ...state,
      assembly: nextAssemblyState,
    });
    saveSupportDsState(
      state.session?.workspacePath,
      state.session?.projectId,
      { supportDatasetId },
      overrides.storage || undefined,
    );
    session.lastSupportDsSelection = supportDatasetId;
    const rerenderView = overrides.rerenderView || rerender;
    const willLoadSupportCtgs = Boolean(
      state.session.workspacePath
      && state.session.projectId
      && state.assembly.selectedChrName
      && supportDatasetId !== null,
    );
    if (!willLoadSupportCtgs) {
      rerenderView(host, store);
    }
    await (overrides.persistProjectAssemblyViewState || persistProjectAssemblyViewState)(
      buildPersistPayloadFromAssembly(state, nextAssemblyState, supportDatasetId),
    );

    if (!willLoadSupportCtgs) {
      return true;
    }

    const supportChrCtgs = await (overrides.loadSupportChrCtgs || loadSupportChrCtgs)(
      state.session.workspacePath,
      state.session.projectId,
      state.assembly.selectedChrName,
      supportDatasetId,
    );
    const latestState = store.getState();
    if (
      normalizeSupportDatasetId(latestState.assembly.supportDatasetId) !== supportDatasetId
      || String(latestState.assembly.selectedChrName || "").trim()
        !== String(state.assembly.selectedChrName || "").trim()
    ) {
      return true;
    }

    store.setState({
      ...latestState,
      assembly: {
        ...latestState.assembly,
        supportChrCtgs,
        summary: "",
      },
    });
    rerenderView(host, store);
    return true;
  }

  async function applyPrimaryTrackDatasetSelection(
    host,
    store,
    rawPrimaryTrackDatasetId,
    overrides = {},
  ) {
    const state = store.getState();
    const primaryTrackDatasetId = normalizeSupportDatasetId(rawPrimaryTrackDatasetId);
    if (primaryTrackDatasetId === null) {
      return false;
    }
    const currentProject = getCurrentProject(state);
    const currentPrimaryTrackDatasetId = resolvePrimaryTrackDatasetId(
      state.assembly,
      currentProject,
    );
    if (primaryTrackDatasetId === currentPrimaryTrackDatasetId) {
      return false;
    }

    const nextAssemblyState = buildAssemblyStateForPrimaryTrackDatasetSelection(
      state.assembly,
      primaryTrackDatasetId,
    );
    store.setState({
      ...state,
      assembly: nextAssemblyState,
    });
    saveSupportDsState(
      state.session?.workspacePath,
      state.session?.projectId,
      { primaryTrackDatasetId },
      overrides.storage || undefined,
    );
    const rerenderView = overrides.rerenderView || rerender;
    const willLoadPrimaryCtgs = Boolean(
      state.session.workspacePath
      && state.session.projectId
      && state.assembly.selectedChrName,
    );
    if (!willLoadPrimaryCtgs) {
      rerenderView(host, store);
    }
    const supportDatasetId = normalizeSupportDatasetId(nextAssemblyState.supportDatasetId);
    await (overrides.persistProjectAssemblyViewState || persistProjectAssemblyViewState)(
      buildPersistPayloadFromAssembly(state, nextAssemblyState, supportDatasetId),
    );

    if (!willLoadPrimaryCtgs) {
      return true;
    }

    const loadPrimary = overrides.loadPrimaryChrCtgs || loadPrimaryChrCtgs || loadSupportChrCtgs;
    const loadDeleted = overrides.loadDeletedCtgsForChr || loadDeletedCtgsForChr;
    const [chrCtgs, deletedCtgs] = await Promise.all([
      loadPrimary(
        state.session.workspacePath,
        state.session.projectId,
        state.assembly.selectedChrName,
        primaryTrackDatasetId,
      ),
      typeof loadDeleted === "function"
        ? loadDeleted(
            state.session.workspacePath,
            state.session.projectId,
            state.assembly.selectedChrName,
            primaryTrackDatasetId,
          )
        : [],
    ]);
    const latestState = store.getState();
    const latestProject = getCurrentProject(latestState);
    if (
      resolvePrimaryTrackDatasetId(latestState.assembly, latestProject) !== primaryTrackDatasetId
      || String(latestState.assembly.selectedChrName || "").trim()
        !== String(state.assembly.selectedChrName || "").trim()
    ) {
      return true;
    }
    const normalizedChrCtgs = Array.isArray(chrCtgs) ? chrCtgs : [];
    const selectedCtgId = normalizeSupportDatasetId(normalizedChrCtgs[0]?.assemblyCtgId);
    store.setState({
      ...latestState,
      assembly: {
        ...latestState.assembly,
        chrCtgs: normalizedChrCtgs,
        deletedCtgs: Array.isArray(deletedCtgs) ? deletedCtgs : [],
        selectedCtgId,
        summary: "",
      },
    });
    rerenderView(host, store);
    return true;
  }

  return {
    applyPrimaryTrackDatasetSelection,
    applySupportDatasetSelection,
    syncSupportDatasetSelection,
  };
}
