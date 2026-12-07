import { startSubviewWindowDraft } from "./subview-workspace-state.js";
import { tAssembly } from "./i18n.js";
import {
  buildSubviewClearProjection,
  clearSubviewRecordsForSummary,
} from "./subview-clear-state.js";
import {
  normalizeSupportDatasetId,
  swapSubviewTrackDragOffsetsForSummarySwap,
} from "./selection-state.js";
import { resolvePrimaryTrackDatasetId } from "./support-dataset-options.js";
import { resolveTrackPrefs } from "./track-prefs.js";
import { resolveSubviewAnchorStateForSummary } from "./subview-anchor-state.js";
import {
  activateSubviewHistory,
  commitSubviewHistoryOperation,
  isSubviewHistoryRecordCompatible,
  resetSubviewHistory,
  restoreSubviewHistoryRollback,
  rollbackSubviewHistory,
} from "./subview-history-state.js";
import {
  buildSubviewSummaryFromCandidates,
  buildSubviewSummaryFromTrackSelections,
  buildSubviewTrackPairPoolsFromAssembly,
  getSubviewSelections,
  getSubviewState,
  removeSubviewCandidate,
  removeSubviewTrackSelection,
  selectSubviewCandidate,
  selectSubviewTrack,
  swapSubviewSummaryOrder,
} from "./subview-state.js";

export function createSubviewSelectionController({
  buildInitialSubviewPairwiseEvidence,
  closeSubviewTools = () => {},
  getCurrentProject,
  invalidateSubviewPairwiseEvidence = () => {},
  loadSubviewPairwiseEvidence,
  persistProjectAssemblyViewStateFromStore = async () => {},
  rerenderAssemblyMainTab,
  rerenderSubviewPanel,
  resetSubviewTransientState = () => {},
}) {
  function rerenderSubviewSelectionRegions(host, store) {
    rerenderAssemblyMainTab(host, store);
    rerenderSubviewPanel(host, store);
  }

  function inheritSubviewTrackViewFromMainTrack(assembly) {
    const mainTrackPrefs = resolveTrackPrefs(assembly?.trackView);
    const { mapq: _legacyMapq, ...previousSubviewTrackView } = assembly?.subviewTrackView || {};
    return {
      ...previousSubviewTrackView,
      // Every fresh entry fits current content rather than reusing the old zoom.
      fullRange: true,
      allowSubViewportScale: true,
      supportDsCtgLen: mainTrackPrefs.supportDsCtgLen,
      primaryDsCtgLen: mainTrackPrefs.primaryDsCtgLen,
      minTickUnitKb: mainTrackPrefs.minTickUnitKb,
      minTickKb: mainTrackPrefs.minTickUnitKb,
      maxTickCount: mainTrackPrefs.maxTickCount,
      alignmentLength: mainTrackPrefs.alignmentLength,
      block_length: mainTrackPrefs.alignmentLength,
      minIdentityPct: mainTrackPrefs.minIdentityPct,
    };
  }

  function startPairwiseLoadIfNeeded(host, store, pairwiseEvidence, summary) {
    if (pairwiseEvidence && String(pairwiseEvidence.status || "") === "loading") {
      loadSubviewPairwiseEvidence(host, store, summary);
    }
  }

  function clearSubviewActiveHistory(subview) {
    const nextSubview = { ...(subview || {}) };
    delete nextSubview.historyKey;
    delete nextSubview.pairwiseEvidence;
    return nextSubview;
  }

  function activateEnteredSubviewHistory(
    state,
    sourceAssembly,
    subview,
    subviewTrackDragOffsets = [],
  ) {
    const enteredSubview = clearSubviewActiveHistory(subview);
    const assembly = {
      ...sourceAssembly,
      subview: enteredSubview,
      subviewTrackDragOffsets,
      subviewCompositionViewport: {},
    };
    return activateSubviewHistory(
      assembly,
      {
        stateOrLocale: state,
        validateRecord: (record) => isSubviewHistoryRecordCompatible(record, {
          summary: enteredSubview.summary,
        }),
      },
    );
  }

  function persistActivatedSubviewHistoryIfNeeded(host, store, activation) {
    if (!activation?.created && !activation?.invalidated) {
      return;
    }
    void persistProjectAssemblyViewStateFromStore(host, store);
  }

  function prepareSubviewQuickEntry(state, mode) {
    const currentSubview = getSubviewState(state.assembly);
    const shouldReset = currentSubview.mode !== mode || Boolean(currentSubview.summary);
    if (!shouldReset) {
      return { assembly: state.assembly, cleared: false };
    }
    const draft = startSubviewWindowDraft(state.assembly);
    const cleared = draft !== state.assembly
      ? { assembly: draft, changed: false }
      : buildSubviewClearProjection(state.assembly);
    invalidateSubviewPairwiseEvidence();
    resetSubviewTransientState();
    return {
      assembly: {
        ...cleared.assembly,
        subview: getSubviewState({ subview: { mode } }),
      },
      cleared: cleared.changed,
    };
  }

  function handleTrackSubviewCandidateSelection(host, store, {
    trackRole,
    contigId,
    phasedTrackId = null,
    phasedTrackItemId = null,
    phasedHaplotypeKey = "",
  }) {
    const state = store.getState();
    const entry = prepareSubviewQuickEntry(state, "2-contig");
    const currentProject = getCurrentProject(state);
    const pools = buildSubviewTrackPairPoolsFromAssembly(entry.assembly);
    const nextSubview = clearSubviewActiveHistory(selectSubviewCandidate({
      mode: "2-contig",
      primaryDatasetId: resolvePrimaryTrackDatasetId(entry.assembly, currentProject),
      supportDatasetId: normalizeSupportDatasetId(entry.assembly.supportDatasetId),
      primaryCtgs: pools.primaryCtgs,
      supportCtgs: pools.supportCtgs,
      refCtgs: pools.refCtgs,
      subview: entry.assembly.subview,
      trackRole,
      contigId,
      phasedTrackId,
      phasedTrackItemId,
      phasedHaplotypeKey,
      stateOrLocale: state,
    }));

    store.setState({
      assembly: {
        ...entry.assembly,
        subview: nextSubview,
        subviewTrackDragOffsets: [],
        subviewCompositionViewport: {},
      },
    });
    if (getSubviewSelections(nextSubview).length === 2) {
      enterSubviewFromCandidates(host, store);
      return;
    }
    rerenderSubviewSelectionRegions(host, store);
    if (entry.cleared) {
      void persistProjectAssemblyViewStateFromStore(host, store);
    }
  }

  function handleTrackSubviewTrackSelection(host, store, {
    trackRole,
    source = "mother",
    datasetId = null,
    isMirror = false,
    phasedTrackId = null,
    haplotypeKey = "",
  }) {
    const state = store.getState();
    const entry = prepareSubviewQuickEntry(state, "track-pair");
    const nextSubview = clearSubviewActiveHistory(selectSubviewTrack({
      subview: entry.assembly.subview,
      trackRole,
      source,
      datasetId,
      isMirror,
      phasedTrackId,
      haplotypeKey,
      stateOrLocale: state,
    }));
    const hasEnteredTrackSubview = Boolean(nextSubview.summary);
    const nextSubviewTrackView = hasEnteredTrackSubview
      ? inheritSubviewTrackViewFromMainTrack(entry.assembly)
      : entry.assembly.subviewTrackView;
    const enteredSubview = hasEnteredTrackSubview
      ? {
          ...nextSubview,
          activeAnchors: [],
          manualAnchors: [],
          flippedCtgs: [],
        }
      : nextSubview;
    const freshAssembly = hasEnteredTrackSubview
      ? clearSubviewRecordsForSummary(entry.assembly, nextSubview.summary)
      : entry.assembly;
    const activation = hasEnteredTrackSubview
      ? activateEnteredSubviewHistory(state, freshAssembly, enteredSubview)
      : null;
    const activatedSubview = activation?.assembly?.subview || enteredSubview;
    const pairwiseEvidence = hasEnteredTrackSubview
      ? buildInitialSubviewPairwiseEvidence(
          activatedSubview.summary,
          nextSubviewTrackView,
          undefined,
          state,
        )
      : null;
    store.setState({
      assembly: hasEnteredTrackSubview
        ? {
            ...activation.assembly,
            subviewTrackView: nextSubviewTrackView,
            subview: {
              ...activatedSubview,
              pairwiseEvidence,
              ...(activation.invalidated
                ? { message: tAssembly(state, "subview.historyInvalidCleared") }
                : {}),
            },
          }
        : {
            ...entry.assembly,
            subviewTrackView: nextSubviewTrackView,
            subview: enteredSubview,
            subviewTrackDragOffsets: [],
            subviewCompositionViewport: {},
          },
    });
    rerenderSubviewSelectionRegions(host, store);
    persistActivatedSubviewHistoryIfNeeded(host, store, activation);
    if (!activation && entry.cleared) {
      void persistProjectAssemblyViewStateFromStore(host, store);
    }
    startPairwiseLoadIfNeeded(host, store, pairwiseEvidence, activatedSubview.summary);
  }

  function handleSubviewCandidateRemoval(host, store, {
    trackRole,
    contigId,
    phasedTrackId = null,
    phasedTrackItemId = null,
    phasedHaplotypeKey = "",
  }) {
    const state = store.getState();
    const nextSubview = clearSubviewActiveHistory(removeSubviewCandidate({
      subview: state.assembly.subview,
      trackRole,
      contigId,
      phasedTrackId,
      phasedTrackItemId,
      phasedHaplotypeKey,
      stateOrLocale: state,
    }));
    store.setState({
      assembly: {
        ...state.assembly,
        subview: nextSubview,
        subviewTrackDragOffsets: [],
        subviewCompositionViewport: {},
      },
    });
    rerenderSubviewSelectionRegions(host, store);
  }

  function handleSubviewTrackSelectionRemoval(
    host,
    store,
    { trackRole, source, datasetId, isMirror },
  ) {
    const state = store.getState();
    const nextSubview = clearSubviewActiveHistory(removeSubviewTrackSelection({
      subview: state.assembly.subview,
      trackRole,
      source,
      datasetId,
      isMirror,
      stateOrLocale: state,
    }));
    store.setState({
      assembly: {
        ...state.assembly,
        subview: nextSubview,
        subviewTrackDragOffsets: [],
        subviewCompositionViewport: {},
      },
    });
    rerenderSubviewSelectionRegions(host, store);
  }

  function handleSubviewClear(host, store) {
    const state = store.getState();
    const cleared = buildSubviewClearProjection(state.assembly);
    if (!cleared.changed) {
      return false;
    }
    invalidateSubviewPairwiseEvidence();
    resetSubviewTransientState();
    store.setState({ assembly: cleared.assembly });
    rerenderSubviewSelectionRegions(host, store);
    closeSubviewTools();
    void persistProjectAssemblyViewStateFromStore(host, store);
    return true;
  }

  function handleSubviewSwapTrackOrder(host, store) {
    const state = store.getState();
    const nextSubview = swapSubviewSummaryOrder({
      subview: state.assembly.subview,
      stateOrLocale: state,
    });
    if (!nextSubview.summary) {
      return;
    }
    const pairwiseEvidence = buildInitialSubviewPairwiseEvidence(
      nextSubview.summary,
      state.assembly.subviewTrackView || state.assembly.trackView,
      state.assembly.subview?.pairwiseEvidence,
      state,
    );
    const persistedAnchorState = resolveSubviewAnchorStateForSummary(
      state.assembly.subviewAnchorStateByKey,
      nextSubview.summary,
      state.assembly.selectedChrName,
    );
    const committed = commitSubviewHistoryOperation(state.assembly, {
      nextSubview: {
        ...nextSubview,
        activeAnchors: persistedAnchorState.activeAnchors,
        manualAnchors: persistedAnchorState.manualAnchors,
        pairwiseEvidence,
      },
      nextSubviewTrackDragOffsets: swapSubviewTrackDragOffsetsForSummarySwap(
        state.assembly.subviewTrackDragOffsets,
      ),
      operation: { kind: "swap-track-order" },
      stateOrLocale: state,
    });
    if (!committed.changed) {
      return;
    }
    store.setState({ assembly: committed.assembly });
    rerenderSubviewPanel(host, store);
    void persistProjectAssemblyViewStateFromStore(host, store);
    startPairwiseLoadIfNeeded(host, store, pairwiseEvidence, nextSubview.summary);
  }

  function enterSubviewFromCandidates(host, store) {
    const state = store.getState();
    const currentProject = getCurrentProject(state);
    const pools = buildSubviewTrackPairPoolsFromAssembly(state.assembly);
    const result = buildSubviewSummaryFromCandidates({
      subview: state.assembly.subview,
      primaryCtgs: pools.primaryCtgs,
      supportCtgs: pools.supportCtgs,
      refCtgs: pools.refCtgs,
      phasedCtgs: pools.phasedCtgs,
      datasets: state.initializer?.datasets || [],
      primaryDatasetId: resolvePrimaryTrackDatasetId(state.assembly, currentProject),
      supportDatasetId: normalizeSupportDatasetId(state.assembly.supportDatasetId),
      stateOrLocale: state,
    });
    const currentSubview = getSubviewState(state.assembly);
    if (!result.ok) {
      store.setState({
        assembly: {
          ...state.assembly,
          subview: clearSubviewActiveHistory({
            ...currentSubview,
            activeAnchors: [],
            manualAnchors: [],
            flippedCtgs: [],
            error: result.error,
            summary: null,
          }),
          subviewTrackDragOffsets: [],
          subviewCompositionViewport: {},
        },
      });
      rerenderSubviewSelectionRegions(host, store);
      return;
    }
    const nextSubviewTrackView = inheritSubviewTrackViewFromMainTrack(state.assembly);
    const enteredSubview = {
      ...currentSubview,
      activeAnchors: [],
      manualAnchors: [],
      flippedCtgs: [],
      selectedTrackSelections: [],
      selectedTrackARole: "",
      selectedTrackBRole: "",
      selectedTrackBSource: "",
      selectedTrackBDatasetId: null,
      selectedTrackBIsMirror: false,
      trackPairHiddenCtgs: [],
      trackPairLayoutGapBp: null,
      trackPairLayoutViewport: null,
      trackPairSelectedCtgs: [],
      summary: result.value,
      error: "",
      message: tAssembly(state, "subview.entered"),
    };
    const freshAssembly = clearSubviewRecordsForSummary(state.assembly, result.value);
    const activation = activateEnteredSubviewHistory(state, freshAssembly, enteredSubview);
    const activatedSubview = activation.assembly.subview;
    const pairwiseEvidence = buildInitialSubviewPairwiseEvidence(
      activatedSubview.summary,
      nextSubviewTrackView,
      undefined,
      state,
    );
    store.setState({
      assembly: {
        ...activation.assembly,
        subviewTrackView: nextSubviewTrackView,
        subview: {
          ...activatedSubview,
          pairwiseEvidence,
          ...(activation.invalidated
            ? { message: tAssembly(state, "subview.historyInvalidCleared") }
            : {}),
        },
      },
    });
    rerenderSubviewSelectionRegions(host, store);
    persistActivatedSubviewHistoryIfNeeded(host, store, activation);
    startPairwiseLoadIfNeeded(host, store, pairwiseEvidence, activatedSubview.summary);
  }

  function enterSubviewFromTrackSelections(host, store) {
    const state = store.getState();
    const result = buildSubviewSummaryFromTrackSelections({
      subview: state.assembly.subview,
      stateOrLocale: state,
    });
    const currentSubview = getSubviewState(state.assembly);
    if (!result.ok) {
      store.setState({
        assembly: {
          ...state.assembly,
          subview: clearSubviewActiveHistory({
            ...currentSubview,
            activeAnchors: [],
            flippedCtgs: [],
            error: result.error,
            summary: null,
          }),
          subviewTrackDragOffsets: [],
          subviewCompositionViewport: {},
        },
      });
      rerenderSubviewSelectionRegions(host, store);
      return;
    }
    const nextSubviewTrackView = inheritSubviewTrackViewFromMainTrack(state.assembly);
    const enteredSubview = {
      ...currentSubview,
      activeAnchors: [],
      manualAnchors: [],
      flippedCtgs: [],
      selectedAContigId: null,
      selectedARole: "",
      selectedBContigId: null,
      selectedBRole: "",
      summary: result.value,
      trackPairHiddenCtgs: [],
      trackPairLayoutGapBp: null,
      trackPairLayoutViewport: null,
      trackPairSelectedCtgs: [],
      error: "",
      message: tAssembly(state, "subview.enteredTrackMode"),
    };
    const freshAssembly = clearSubviewRecordsForSummary(state.assembly, result.value);
    const activation = activateEnteredSubviewHistory(state, freshAssembly, enteredSubview);
    const activatedSubview = activation.assembly.subview;
    const pairwiseEvidence = buildInitialSubviewPairwiseEvidence(
      activatedSubview.summary,
      nextSubviewTrackView,
      undefined,
      state,
    );
    store.setState({
      assembly: {
        ...activation.assembly,
        subviewTrackView: nextSubviewTrackView,
        subview: {
          ...activatedSubview,
          pairwiseEvidence,
          ...(activation.invalidated
            ? { message: tAssembly(state, "subview.historyInvalidCleared") }
            : {}),
        },
      },
    });
    rerenderSubviewSelectionRegions(host, store);
    persistActivatedSubviewHistoryIfNeeded(host, store, activation);
    startPairwiseLoadIfNeeded(host, store, pairwiseEvidence, activatedSubview.summary);
  }

  function applySubviewHistoryTransition(host, store, transition) {
    const state = store.getState();
    const result = transition(state.assembly, { stateOrLocale: state });
    if (!result.changed) {
      if (result.invalidated) {
        store.setState({
          assembly: {
            ...result.assembly,
            subview: {
              ...result.assembly.subview,
              message: tAssembly(state, "subview.historyInvalidCleared"),
            },
          },
        });
        rerenderSubviewPanel(host, store);
        void persistProjectAssemblyViewStateFromStore(host, store);
      }
      return;
    }
    const pairwiseEvidence = buildInitialSubviewPairwiseEvidence(
      result.assembly.subview.summary,
      result.assembly.subviewTrackView || result.assembly.trackView,
      state.assembly.subview?.pairwiseEvidence,
      state,
    );
    store.setState({
      assembly: {
        ...result.assembly,
        subview: {
          ...result.assembly.subview,
          pairwiseEvidence,
        },
      },
    });
    rerenderSubviewPanel(host, store);
    void persistProjectAssemblyViewStateFromStore(host, store);
    startPairwiseLoadIfNeeded(host, store, pairwiseEvidence, result.assembly.subview.summary);
  }

  function handleSubviewHistoryRollback(host, store) {
    applySubviewHistoryTransition(host, store, rollbackSubviewHistory);
  }

  function handleSubviewHistoryRestoreRollback(host, store) {
    applySubviewHistoryTransition(host, store, restoreSubviewHistoryRollback);
  }

  function handleSubviewHistoryReset(host, store) {
    applySubviewHistoryTransition(host, store, resetSubviewHistory);
  }

  return {
    enterSubviewFromCandidates,
    enterSubviewFromTrackSelections,
    handleSubviewCandidateRemoval,
    handleSubviewClear,
    handleSubviewHistoryReset,
    handleSubviewHistoryRestoreRollback,
    handleSubviewHistoryRollback,
    handleSubviewSwapTrackOrder,
    handleSubviewTrackSelectionRemoval,
    handleTrackSubviewCandidateSelection,
    handleTrackSubviewTrackSelection,
  };
}
