import { getNativeSubviewManager } from "./assembly/subview-native-windows.js";
import { installSubviewTaskPersistence, flushSubviewTasks, prepareSubviewTasks } from "./assembly/subview-task-persistence.js";
import { openTrackMembersDialog } from "./assembly/track-members-dialog.js";
import { setSupportCtgsHidden } from "./assembly/support-visibility-state.js";
import { createFinalPathAppendPreview } from "./assembly/final-path-append-preview.js";
import { bindFinalPathAppendDrag } from "./assembly/final-path-append-drag-runtime.js";
import { bindSubviewWorkspace, getSubviewWorkspaceRuntime } from "./assembly/subview-workspace-runtime.js";
import { createSubviewDragRenderController } from "./assembly/subview-drag-render-controller.js";
import { createFullRangeDragPreview } from "./assembly/full-range-drag-preview.js";
import { createMainTrackDragPreview } from "./assembly/main-track-drag-preview.js";
import { retryAssemblyCtgDetail, restoreAssemblyLocalEvidence, resumeAssemblyReadyStages } from "./assembly/assembly-ready-stages.js";
import { bindAssemblyDetailRetry, patchAssemblyDetailStatus } from "./assembly/assembly-detail-status.js";
import { refreshViewportGeometry } from "./assembly/viewport-geometry-refresh.js";
import { syncExistingAssemblyViewNavigation } from "./assembly/view-navigation-runtime.js";
import { destroyImmediateTooltips } from "./assembly/immediate-tooltip-runtime.js";
import { bindAssemblyScopePopovers, destroyAssemblyScopePopovers } from "./assembly/scope-popover-runtime.js";
import { bindMainTrackToolbarPopups, destroyMainTrackToolbarPopups } from "./assembly/main-track-toolbar-runtime.js";
import { bindMainTrackTitleLayout, destroyMainTrackTitleLayout } from "./assembly/main-track-title-layout-runtime.js";
import { paintMainSelection } from "./assembly/main-selection-paint.js";
import { bindFinalPathSelection } from "./assembly/final-path-selection-runtime.js";
import { bindFinalPathTooltips, hideFinalPathTooltips } from "./assembly/final-path-tooltip-runtime.js";
import { createAssemblyContigSplitRuntime } from "./assembly/contig-split-runtime.js";
import { patchMainAnchorFragments } from "./assembly/main-anchor-fragments.js";
import { toggleMainAlignmentAnchorState, patchMainAlignmentAnchors } from "./assembly/main-alignment-anchors.js";
import { openManualContigSplit } from "./assembly/manual-contig-split.js";
import { openAnchorContigSplit } from "./assembly/anchor-contig-split-dialog.js";
import { createDatasetColorCatalog } from "./assembly/contig-colors.js";
import { createMainMemberAnnotationRefresh } from "./assembly/main-member-local-state.js";
import { createSubviewFragmentSyncRuntime } from "./assembly/subview-fragment-sync-runtime.js";
import { projectRenderedSubviewToComposition, resolveCurrentSubviewCompositionViewport } from "./assembly/subview-composition-controller.js";
import { prepareSourceOwnedSubviewHistory } from "./assembly/subview-fragment-history.js";
import { createSubviewFragmentController, resolveLocalFragmentMenu } from "./assembly/subview-fragment-controller.js";
import { clearOtherViewSelection } from "./assembly/selection-state.js";
import { bindAlignmentTooltips } from "./assembly/alignment-tooltip-runtime.js";
import {
  buildMainTrackDatasetOptions,
  buildSupportDatasetOptions,
  resolvePrimaryTrackDatasetId,
} from "./assembly/support-dataset-options.js";
import { openContigChrAlignments, chrAlignmentCopy, resolveContigChrAlignmentModel } from "./assembly/contig-chr-alignments.js";
import { normalizeMainViewHistoryStatus } from "./assembly/main-view-history-state.js";
import { splitCopy, resolveContigUnsplitModel, resolveContigSplitModel, isCurrentContigSplitAnchor } from "./assembly/contig-split-boundary.js";
import { setTrackDragGroupOffsets, setSubviewDragGroupOffsets, moveSubviewCompositionDrag } from "./assembly/source-fragment-drag.js";
import { requestAppPrompt } from "../shell/app-dialog.js";
import {
  pickDirectoryPath,
  pickZipFilePath,
  pickSaveFilePath,
} from "../../services/backend-api.js";
import {
  appendEditAuditLog,
  addCtgToPhasedChrTrack as addCtgToPhasedChrTrackApi,
  createPhasedChrTrack as createPhasedChrTrackApi,
  deletePhasedChrTrack as deletePhasedChrTrackApi,
  exportDegapJobs,
  exportFinalPathFasta,
  exportManualRefinement,
  getCtgDetail,
  getGrtProjectView,
  getMainViewHistoryStatus,
  getContigChrAlignments,
  importAddCtgPackage,
  listChrViewCtgs,
  listDeletedCtgs,
  listManualRefinementResults,
  listNewSequences,
  listPhasedChrTracks,
  listProjectChromosomes,
  listProjectRefinementScopes,
  listReferenceTrackMembers,
  previewRefinementSelection,
  commitRefinementSelection,
  switchManualRefinementLocus,
  undoManualRefinementLocus,
  removePhasedChrTrackItem as removePhasedChrTrackItemApi,
  runCtgEditorAction,
  runMainViewBatchDelete,
  runMainViewEditorAction,
  runMainViewLayoutAction as runMainViewLayoutActionApi,
  executeMainViewHistoryAction,
  inspectMainViewDelete,
  writeFinalPathExportBinaryFile,
  writeFinalPathExportTextFile,
} from "../../services/workflow-api.js";
import {
  assemblyPageSession,
  resetAssemblyPageSession,
} from "./assembly/page-session.js";
import { bindSubviewTools } from "./assembly/subview-tools-runtime.js";
import { createSubviewAnchorManagerController } from "./assembly/subview-anchor-manager-controller.js";
import { createSubviewCompositionController } from "./assembly/subview-composition-controller.js";
import {
  createAssemblyConfirmController,
} from "./assembly/confirm-controller.js";
import {
  createDeferredRerenderCoordinator,
} from "./assembly/deferred-rerender-runtime.js";
import {
  createAssemblyDomPatchController,
} from "./assembly/dom-patch-runtime.js";
import {
  createSubviewInteractionController,
} from "./assembly/subview-interaction-controller.js";
import {
  createSubviewPairwiseController,
} from "./assembly/subview-pairwise-controller.js";
import {
  createSubviewSelectionController,
} from "./assembly/subview-selection-controller.js";
import {
  applySubviewComposition,
  getSubviewComposition,
} from "./assembly/subview-composition-state.js";
import {
  activateSubviewCompositionHistory,
  buildSubviewCompositionHistoryKey,
  commitSubviewHistoryOperation,
} from "./assembly/subview-history-state.js";
import {
  runMainViewHistoryControlAction as runMainViewHistoryControlActionImpl,
} from "./assembly/main-view-history-runtime.js";
import {
  runMainViewLayoutAction as runMainViewLayoutActionImpl,
} from "./assembly/main-view-layout-runtime.js";
import {
  compactFinalPathByDeletedPhasedTrack,
  createPhasedTrackController,
} from "./assembly/phased-track-controller.js";
import {
  createAddCtgImportController,
} from "./assembly/add-ctg-import-controller.js";
import {
  bindManualRefinementCard as bindManualRefinementCardImpl,
  openManualRefinementPanel as openManualRefinementPanelImpl,
  recordManualRefinementExportReceipt as recordManualRefinementExportReceiptImpl,
  registerManualRefinementLocus as registerManualRefinementLocusImpl,
} from "./assembly/manual-refinement-runtime.js";
import {
  createMainTrackStateController,
} from "./assembly/main-track-state-controller.js";
import {
  createSupportDatasetController,
} from "./assembly/support-dataset-controller.js";
import {
  createBatchDeleteRefreshController,
} from "./assembly/batch-delete-refresh-controller.js";
import {
  loadProjectAssemblyViewState as loadProjectAssemblyViewStateImpl,
  persistProjectAssemblyViewState as persistProjectAssemblyViewStateImpl,
} from "./assembly/project-view-state.js";
import {
  bindAssemblyPage as bindAssemblyPageImpl,
} from "./assembly/bindings.js";
import {
  bindAssemblyContextMenu as bindAssemblyContextMenuImpl,
  buildAssemblyContextMenuActions as buildAssemblyContextMenuActionsImpl,
} from "./assembly/context-menu-runtime.js";
import {
  bindSubviewTrackContigDrag as bindSubviewTrackContigDragImpl,
  bindTrackContigDrag as bindTrackContigDragImpl,
  cancelTrackContigDrag,
} from "./assembly/track-drag-runtime.js";
import {
  bindTrackBoxSelection as bindTrackBoxSelectionImpl,
} from "./assembly/track-selection-runtime.js";
import {
  bindStickyCtgLabels as bindStickyCtgLabelsImpl,
} from "./assembly/sticky-ctg-label-runtime.js";
import {
  bindBandCanvasRuntime as bindBandCanvasRuntimeImpl, readMainTrackBandRecords,
} from "./assembly/band-canvas-runtime.js";
import {
  bindSubviewRulerRuntime as bindSubviewRulerRuntimeImpl,
} from "./assembly/subview-ruler-runtime.js";
import {
  clearSubviewTrackDragPreview,
  clearTrackDragPreview,
  previewSubviewTrackContigDrag,
  previewTrackContigDrag,
} from "./assembly/track-drag-preview-runtime.js";
import {
  bindTrackSelectionHotkeys as bindTrackSelectionHotkeysImpl,
  handleTrackDeleteHotkey as handleTrackDeleteHotkeyImpl,
} from "./assembly/track-hotkeys-runtime.js";
import {
  bindDeletedMemberChipBoxSelection as bindDeletedMemberChipBoxSelectionImpl,
  collectMemberChipSelectionResult as collectMemberChipSelectionResultImpl,
} from "./assembly/member-chip-selection-runtime.js";
import {
  bindCtgActions as bindCtgActionsImpl,
} from "./assembly/ctg-actions-runtime.js";
import {
  bindSeqActions as bindSeqActionsImpl,
} from "./assembly/seq-actions-runtime.js";
import {
  applyEditorAction as applyEditorActionImpl,
  deleteSelectedSubviewTrackPairCtgs as deleteSelectedSubviewTrackPairCtgsImpl,
  deleteSelectedTrackCtgs as deleteSelectedTrackCtgsImpl,
  restoreSelectedDeletedCtgs as restoreSelectedDeletedCtgsImpl,
  runBatchDeleteTrackCtgs as runBatchDeleteTrackCtgsImpl,
  runBatchRestoreDeletedCtgs as runBatchRestoreDeletedCtgsImpl,
} from "./assembly/editor-actions-runtime.js";
import {
  handleNewSequenceRowAction as handleNewSequenceRowActionImpl,
  loadAssemblyView as loadAssemblyViewImpl,
  loadDatasetChrCtgs as loadDatasetChrCtgsImpl,
  loadDeletedCtgsForChr as loadDeletedCtgsForChrImpl,
  loadSideDataForCtg as loadSideDataForCtgImpl,
  runCtgSearch as runCtgSearchImpl,
  selectChromosome as selectChromosomeImpl,
  selectCtg as selectCtgImpl,
} from "./assembly/assembly-data-runtime.js";
import {
  addFinalPathContigRelativeToSegment as addFinalPathContigRelativeToSegmentImpl,
  addFinalPathGapRelativeToSegment as addFinalPathGapRelativeToSegmentImpl,
  appendTrackContigToFinalPath as appendTrackContigToFinalPathImpl,
  appendFinalPathRow as appendFinalPathRowImpl,
  createEmptyFinalPathRow as createEmptyFinalPathRowImpl,
  flipFinalPathSegment as flipFinalPathSegmentImpl,
  moveFinalPathRow as moveFinalPathRowImpl,
  removeFinalPathRow as removeFinalPathRowImpl,
  restoreFinalPathFromGrtBaseline as restoreFinalPathFromGrtBaselineImpl,
  runFinalPathHistoryAction as runFinalPathHistoryActionImpl,
  updateFinalPathRow as updateFinalPathRowImpl,
} from "./assembly/final-path-runtime.js";
import {
  launchFinalPathExportJob as launchFinalPathExportJobImpl,
} from "./assembly/final-path-export-runtime.js";
import {
  bindDegapCard as bindDegapCardImpl,
  openDegapSettings as openDegapSettingsImpl,
  requestDegapGapJob as requestDegapGapJobImpl,
  requestDegapTelseekerJob as requestDegapTelseekerJobImpl,
} from "./assembly/degap-runtime.js";
import {
  FINAL_PATH_ALL_KEY,
  normalizeFinalPathViewMode,
  resolveFinalPathSelectionKey,
} from "./assembly/final-path-state.js";
import { normalizeGrtProjectView } from "./assembly/grt-state.js";
import {
  getAssemblyI18n,
  tAssembly,
} from "./assembly/i18n.js";
import { mapAssemblyError } from "./assembly/error-contract.js";
import { buildDualTrackModel } from "./assembly/track-layout.js";
import {
  rebaseTrackDragOffsetsForStableCtgPositions,
} from "./assembly/track-drag-offset-rebase.js";
import {
  ALIGNMENT_LENGTH_OPTIONS,
  MAX_TICK_COUNT_OPTIONS,
  MIN_TICK_UNIT_KB_OPTIONS,
  SUPPORT_DS_CTG_LEN_BP_OPTIONS,
  resolveTrackInnerWidthFromScale,
  resolveTickBpFromScale,
} from "./assembly/track-prefs.js";
import {
  areSubviewTrackDragOffsetsEqual,
  areTrackDragOffsetsEqual,
  buildSubviewTrackDragOffsetKey,
  buildTrackDragOffsetKey,
  filterPrimaryTrackSelectionCtgIds,
  filterSubviewTrackDragOffsetsBySummary,
  normalizeDeletedCtgRecordIds,
  normalizeHiddenPrimaryCtgIdsByChr,
  normalizeSupportMirroredCtgs,
  normalizeSupportDatasetId,
  normalizeTrackDragOffsets,
  normalizeTrackSelectionCtgIds,
  normalizeSubviewTrackDragOffsets,
  swapSubviewTrackDragOffsetsForSummarySwap,
} from "./assembly/selection-state.js";
import {
  areViewportScrollStatesEqual,
  buildFinalPathTrackViewportKey,
  buildMainTrackViewportKey,
  normalizeViewportScrollState,
} from "./assembly/scroll-position-state.js";
import {
  applySubviewSelections as applySubviewSelectionsImpl,
  applySubviewTrackSelections as applySubviewTrackSelectionsImpl,
  buildSubviewSummaryFromCandidates as buildSubviewSummaryFromCandidatesImpl,
  buildSubviewSummaryFromTrackSelections as buildSubviewSummaryFromTrackSelectionsImpl,
  buildSupportSubviewCtgPool,
  buildSubviewTrackPairHiddenCtgKey as buildSubviewTrackPairHiddenCtgKeyImpl,
  buildSubviewTrackPairPoolsFromAssembly as buildSubviewTrackPairPoolsFromAssemblyImpl,
  buildSubviewTrackSelectionKey as buildSubviewTrackSelectionKeyImpl,
  filterSubviewTrackPairHiddenCtgs as filterSubviewTrackPairHiddenCtgsImpl,
  filterSubviewTrackPairSelectionCtgs as filterSubviewTrackPairSelectionCtgsImpl,
  normalizeSubviewFlippedCtgs as normalizeSubviewFlippedCtgsImpl,
  getSubviewSelections as getSubviewSelectionsImpl,
  getSubviewState as getSubviewStateImpl,
  getSubviewTrackSelections as getSubviewTrackSelectionsImpl,
  normalizeSubviewRole as normalizeSubviewRoleImpl,
  normalizeSubviewSummarySelection as normalizeSubviewSummarySelectionImpl,
  normalizeSubviewTrackPairHiddenCtgs as normalizeSubviewTrackPairHiddenCtgsImpl,
  normalizeSubviewTrackPairSelectionCtgs as normalizeSubviewTrackPairSelectionCtgsImpl,
  normalizeSubviewTrackRole as normalizeSubviewTrackRoleImpl,
  normalizeSubviewTrackSummary as normalizeSubviewTrackSummaryImpl,
  normalizeSubviewTrackSelections as normalizeSubviewTrackSelectionsImpl,
  normalizeSubviewTrackSelectionItem as normalizeSubviewTrackSelectionItemImpl,
  normalizeSubviewTrackSource as normalizeSubviewTrackSourceImpl,
  removeSubviewCandidate as removeSubviewCandidateImpl,
  removeSubviewTrackSelection as removeSubviewTrackSelectionImpl,
  resolveFilteredSubviewTrackPairSelectionsFromAssembly as resolveFilteredSubviewTrackPairSelectionsFromAssemblyImpl,
  resolveSubviewCtgOrder as resolveSubviewCtgOrderImpl,
  resolveSubviewSelectionCtg as resolveSubviewSelectionCtgImpl,
  resolveSubviewTrackRoleCtgs as resolveSubviewTrackRoleCtgsImpl,
  resolveSubviewTrackSummaryCtgs as resolveSubviewTrackSummaryCtgsImpl,
  selectSubviewCandidate as selectSubviewCandidateImpl,
  selectSubviewTrack as selectSubviewTrackImpl,
  swapSubviewSummaryOrder as swapSubviewSummaryOrderImpl,
} from "./assembly/subview-state.js";
import {
  createOffsetSubviewManualAnchor,
} from "./assembly/subview-anchor-state.js";
import {
  buildAssemblyContextMenuItems,
  resolveAssemblyCtgContextTarget,
  resolveDeletedCtgContextTarget,
  resolveSubviewTrackPairContextTarget,
  resolveTrackLabelContextTarget,
} from "./assembly/context-menu.js";
import {
  convertTrackOffsetPxToBp,
  renderAssemblyFinalPathCard as renderAssemblyFinalPathCardImpl,
  renderAssemblyMainTab as renderAssemblyMainTabImpl,
  renderAssemblyMainTrackSections as renderAssemblyMainTrackSectionsImpl,
  renderAssemblyMainMembersPanel as renderAssemblyMainMembersPanelImpl,
  renderAssemblyStatusToast as renderAssemblyStatusToastImpl,
  renderAssemblySubviewPanel as renderAssemblySubviewPanelImpl,
  resolveSubviewTrackDragOffsetBp,
  resolveTrackDragOffsetBp,
  roundTrackMetric,
} from "./assembly/render-tracks.js";
import { renderAssemblyPage as renderAssemblyPageShell } from "./assembly/render-shell.js";
import {
  createAssemblyProgressModalRenderer,
} from "./assembly/progress-modals.js";
import {
  resolveActiveTrackScrollElement,
} from "./assembly/track-viewport.js";
import {
  createAssemblyViewportController,
  createTrackViewportResizeCoordinator,
} from "./assembly/viewport-runtime.js";

const endTypeOptions = ["normal", "gap", "telomere"];
const {
  bindTrackScrollSync,
  bindTrackViewportResize,
  disposeTrackViewportResize,
  getMeasuredTrackViewportPx,
  rememberTrackViewportAnchor,
} = createAssemblyViewportController({
  session: assemblyPageSession,
  getPersistDeps: () => projectAssemblyViewStateRuntimeDeps,
  getTimerApi: () => resolveTimerApi(),
  persistProjectAssemblyViewStateFromStore: (host, store, deps) =>
    persistProjectAssemblyViewStateFromStore(host, store, deps),
  // A viewport scale change may refresh plot geometry, never the controls,
  // member/chr panels, focused editors or the route/page that own that state.
  refreshViewportGeometry: (host, store) => refreshAssemblyViewportGeometry(host, store),
});
const renderTracksDeps = {
  escapeAttr,
  escapeHtml,
  formatBp,
  getAssemblyI18n,
  getCurrentProject,
  getDatasetNameById,
  getMeasuredTrackViewportPx: (role) => getMeasuredTrackViewportPx(role),
  getMainTrackDatasetOptions,
  getSupportDatasetOptions,
  getSubviewTrackDragPreview: (assembly) => {
    const preview = assemblyPageSession.subviewTrackDragPreview;
    return preview && preview.subview === assembly.subview
      && preview.chrName === assembly.selectedChrName ? preview.offset : null;
  },
  getMainTrackDragPreviewOffset: (state) => {
    const preview = assemblyPageSession.mainTrackDragPreview;
    return preview && preview.projectId === state.session?.projectId
      && preview.chrName === state.assembly?.selectedChrName ? preview.offset : null;
  },
};
function renderAssemblyMainTab(state) {
  return renderAssemblyMainTabImpl(state, renderTracksDeps);
}
function renderAssemblyMainTrackSections(state, options) {
  return renderAssemblyMainTrackSectionsImpl(state, renderTracksDeps, options);
}
const {
  renderAssemblyConfirmModal,
  requestAssemblyConfirm,
  requestAssemblyNotice,
  requestAssemblyPrompt,
  requestAssemblyAnchorOffsetPrompt,
  resolveAssemblyConfirmDialog,
} = createAssemblyConfirmController({
  createOffsetSubviewManualAnchor,
  escapeAttr,
  escapeHtml,
  getAssemblyI18n,
  rerender,
  rerenderDialog: rerenderAssemblyConfirmModal,
  tAssembly,
});
const {
  renderAddCtgImportProgressModal,
  renderBatchDeleteProgressModal,
  renderFinalPathExportModal,
} = createAssemblyProgressModalRenderer({
  escapeAttr,
  escapeHtml,
  getAssemblyI18n,
});
const assemblyPageShellDeps = {
  buildAssemblyStats,
  escapeHtml,
  formatAnchorStart,
  formatBp,
  getAssemblyI18n,
  getNewSequencesState,
  getSortedContigListItems,
  renderAddCtgImportProgressModal,
  renderAssemblyMainTab,
  renderAssemblyConfirmModal,
  renderBatchDeleteProgressModal,
  renderFinalPathExportModal,
  renderNewSequenceRowActions,
};
const {
  patchAssemblyStatusToast,
  patchGrtResultOverlaysDom,
  patchMainTrackLayoutForDatasetSwitch,
  patchSubviewPanelDom,
  patchPrimaryHiddenCtgDom,
  replaceRenderedAssemblySection,
} = createAssemblyDomPatchController({
  bindBandCanvasRuntime: bindBandCanvasRuntimeImpl,
  escapeHtml,
  filterPrimaryTrackSelectionCtgIds,
  getAssemblyI18n,
  normalizeTrackSelectionCtgIds,
  renderAssemblyMainTrackSections,
  renderAssemblySubviewPanel: (state, store, { layoutOnly = false } = {}) =>
    renderAssemblySubviewPanelImpl(state, { ...localRenderDeps(store), subviewLayoutOnly: layoutOnly }),
});
const {
  clearSubviewTrackPairHiddenCtgs,
  copySubviewAnchorWithOffset,
  copySubviewGrtAnchor,
  deleteSubviewAnchors,
  enrichSubviewAnchorDescriptors,
  deleteSubviewManualAnchor,
  setSubviewTrackPairCtgHidden,
  toggleSubviewAnchorEdge,
  toggleSubviewContigFlip,
} = createSubviewInteractionController({
  persistProjectAssemblyViewStateFromStore: (host, store) =>
    persistProjectAssemblyViewStateFromStore(host, store),
  requestAssemblyAnchorOffsetPrompt,
  rerenderSubviewPanel: (host, store) => rerenderSubviewPanel(host, store),
  setAssemblyActionFeedback: (host, store, feedback) =>
    setAssemblyActionFeedback(host, store, feedback),
  tAssembly,
});
const subviewAnchorManagerController = createSubviewAnchorManagerController({
  session: assemblyPageSession,
  deleteSubviewAnchors,
  copySubviewGrtAnchor,
  enrichSubviewAnchorDescriptors,
});
const {
  buildInitialSubviewPairwiseEvidence,
  buildSubviewPairwiseEvidenceKey,
  cancelSubviewPairwiseEvidence,
  loadSubviewPairwiseEvidence,
  refreshSubviewPairwiseEvidence,
  shouldLoadSubviewPairwiseEvidence,
} = createSubviewPairwiseController({
  session: assemblyPageSession,
  rerenderSubviewPanel: (host, store) => rerenderSubviewPanel(host, store),
  scheduleDeferredSubviewPanelRerender: (host, store) =>
    scheduleDeferredSubviewPanelRerender(host, store),
});
const subviewToolsContentController = createSubviewCompositionController({
  getMeasuredTrackViewportPx: (role) => getMeasuredTrackViewportPx(role),
  session: assemblyPageSession,
  listChrViewCtgs,
  persistProjectAssemblyViewStateFromStore: (host, store) =>
    persistProjectAssemblyViewStateFromStore(host, store),
  rerenderSubviewPanel: (host, store) => rerenderSubviewPanel(host, store),
  rerenderAssemblyMainTab: (host, store) => {
    const root = store.localViewRootStore || store;
    rerenderAssemblyMainTab(getSubviewWorkspaceRuntime(root)?.root || host, root);
  },
  refreshSubviewPairwiseEvidence,
  anchorController: subviewAnchorManagerController,
});
const {
  addContextCtgToComposition,
  moveContextSubviewMemberToOtherLane,
  removeContextSubviewMember,
} = subviewToolsContentController;
const commitAssemblyContigSplit = createAssemblyContigSplitRuntime({
  prepareSourceOwnedSubviewHistory,
  resolveCurrentSubviewCompositionViewport,
  projectHistorical: (state) => projectRenderedSubviewToComposition(state, renderAssemblySubviewPanelImpl(state, renderTracksDeps)),
  flushAssemblyProjectState,
  runSerializedProjectViewMutation,
  runMainViewEditorAction,
  loadAssemblyView,
  refreshSubviewPairwiseEvidence,
  setAssemblyActionFeedback,
  rerenderAssemblyMainTab,
  rerenderSubviewPanel,
  rerenderFinalPathCard,
});
const synchronizeLocalFragment = createSubviewFragmentSyncRuntime({
  inspectMainViewDelete,
  confirm: (message, context) => requestAssemblyConfirm(context.host, context.store, message, context),
  projectHistorical: (state) => projectRenderedSubviewToComposition(state, renderAssemblySubviewPanelImpl(state, renderTracksDeps)),
  flushBefore: flushAssemblyProjectState,
  serialize: runSerializedProjectViewMutation,
  runMainViewEditorAction,
  loadAssemblyView,
  persistNow: persistAssemblyProjectStateChecked,
  rerenderMain: rerenderAssemblyMainTab,
  rerenderSubviewPanel,
  rerenderFinalPathCard,
  refreshSubviewPairwiseEvidence,
});
const subviewFragmentController = createSubviewFragmentController({
  synchronizeLocalFragment,
  projectHistorical: (state) => projectRenderedSubviewToComposition(state, renderAssemblySubviewPanelImpl(state, renderTracksDeps)),
  openAnchorContigSplit,
  openManualContigSplit,
  persistProjectAssemblyViewStateFromStore: (host, store) => persistProjectAssemblyViewStateFromStore(host, store),
  rerenderSubviewPanel: (host, store) => rerenderSubviewPanel(host, store),
  refreshSubviewPairwiseEvidence,
});
const {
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
} = createSubviewSelectionController({
  buildInitialSubviewPairwiseEvidence,
  closeSubviewTools: () => assemblyPageSession.subviewTools?.close?.(),
  getCurrentProject: (state) => getCurrentProject(state),
  invalidateSubviewPairwiseEvidence: () => {
    assemblyPageSession.subviewPairwiseEvidenceRequestSeq += 1;
  },
  loadSubviewPairwiseEvidence,
  persistProjectAssemblyViewStateFromStore: (host, store) =>
    persistProjectAssemblyViewStateFromStore(host, store),
  rerenderAssemblyMainTab: (host, store) => rerenderAssemblyMainTab(host, store),
  rerenderSubviewPanel: (host, store) => rerenderSubviewPanel(host, store),
  resetSubviewTransientState: () => {
    assemblyPageSession.lastSubviewViewportKey = "";
    assemblyPageSession.lastSubviewScrollLeft = 0;
    assemblyPageSession.pendingSubviewViewportAnchorBp = null;
    subviewToolsContentController.resetScope("");
  },
});
const {
  addTrackContigToPhasedTrack,
  createPhasedChrTrack,
  deletePhasedTrack,
  inheritPrimaryTrackDragOffsetForPhasedItem,
  refreshPhasedTracksForCurrentChr,
  removePhasedTrackItem,
} = createPhasedTrackController({
  addCtgToPhasedChrTrack: addCtgToPhasedChrTrackApi,
  createPhasedChrTrack: createPhasedChrTrackApi,
  deletePhasedChrTrack: deletePhasedChrTrackApi,
  listPhasedChrTracks,
  mapAssemblyError,
  persistMainTrackViewState: (host, store) => persistAssemblyProjectStateChecked(host, store),
  persistTrackDragOffsets: (host, store) => persistTrackDragOffsets(host, store),
  removePhasedChrTrackItem: removePhasedChrTrackItemApi,
  requestAssemblyNotice,
  runSerializedProjectViewMutation,
  rerenderAssemblyMainTab: (host, store) => rerenderAssemblyMainTab(host, store),
  rerenderFinalPathCard: (host, store) => rerenderFinalPathCard(host, store),
  setAssemblyActionFeedbackInMainTab: (host, store, feedback) =>
    setAssemblyActionFeedbackInMainTab(host, store, feedback),
});
const {
  importAddCtgIntoTrack,
} = createAddCtgImportController({
  importAddCtgPackage,
  mapAssemblyError,
  pickZipFilePath,
  rerender: (host, store) => rerender(host, store),
  selectChromosome: (host, store, chrName) => selectChromosome(host, store, chrName),
});
const {
  setActiveHitsTrack,
  setSelectedPrimaryTrackCtgsHidden,
  togglePrimaryTrackCtgHidden,
  togglePrimaryTrackSelection,
  toggleSupportTrackCtgMirror,
  updateDeletedCtgSelection,
  updateTrackSelection,
} = createMainTrackStateController({
  buildDualTrackModel,
  getDatasetNameById,
  patchPrimaryHiddenCtgDom,
  patchSelection: (host, store) => paintMainSelection(host, store.getState()),
  persistProjectAssemblyViewStateFromStore: (host, store, overrides) =>
    persistProjectAssemblyViewStateFromStore(
      host,
      store,
      typeof overrides?.persistProjectAssemblyViewState === "function"
        ? overrides
        : projectAssemblyViewStateRuntimeDeps,
    ),
  runMainViewLayoutAction: (host, store, payload) =>
    runMainViewLayoutActionImpl(host, store, payload, mainViewLayoutRuntimeDeps),
  refreshFinalPathLogAfterPrimaryHiddenPatch,
  rerender: (host, store) => rerender(host, store),
  rerenderAssemblyMainTab: (host, store) => rerenderAssemblyMainTab(host, store),
});
const {
  applyPrimaryTrackDatasetSelection,
  applySupportDatasetSelection,
  syncSupportDatasetSelection,
} = createSupportDatasetController({
  buildClearedSubviewState,
  getCurrentProject,
  getMainTrackDatasetOptions,
  getSupportDatasetOptions,
  loadDeletedCtgsForChr: (workspaceRoot, projectId, chrName, datasetId) =>
    loadDeletedCtgsForChr(workspaceRoot, projectId, chrName, datasetId),
  loadPrimaryChrCtgs: async (workspaceRoot, projectId, chrName, datasetId) => {
    const result = await listChrViewCtgs({
      workspaceRoot,
      projectId,
      chrName,
      datasetId,
    });
    return Array.isArray(result?.items) ? result.items : [];
  },
  loadSupportChrCtgs: (workspaceRoot, projectId, chrName, datasetId) =>
    loadDatasetChrCtgs(workspaceRoot, projectId, chrName, datasetId),
  persistProjectAssemblyViewState: (args) =>
    projectAssemblyViewStateRuntimeDeps.persistProjectAssemblyViewState(args),
  rerender: (host, store) => rerenderAssemblyForDatasetSwitch(host, store),
  session: assemblyPageSession,
});
const {
  refreshAfterBatchDelete,
} = createBatchDeleteRefreshController({
  buildClearedSubviewState,
  getCurrentProject,
  loadDeletedCtgsForChr: (workspaceRoot, projectId, chrName, datasetId) =>
    loadDeletedCtgsForChr(workspaceRoot, projectId, chrName, datasetId),
  loadProjectAssemblyViewState: (args) => loadProjectAssemblyViewStateImpl(args),
  rerenderAssemblyMainTab: (host, store) => rerenderAssemblyMainTab(host, store),
  rerenderSubviewPanel: (host, store) => rerenderSubviewPanel(host, store),
});
export function renderAssemblyPage(state) {
  return renderAssemblyPageShell(state, assemblyPageShellDeps);
}
const ASSEMBLY_ACTION_FEEDBACK_DISMISS = Symbol("assemblyActionFeedbackDismiss");
const ACTION_FEEDBACK_AUTO_DISMISS_MS = 1000;
const ACTION_FEEDBACK_POINTER_DISMISS_MS = 500;

function getDeferredRerenderCoordinator() {
  if (!assemblyPageSession.deferredRerenderCoordinator) {
    assemblyPageSession.deferredRerenderCoordinator = createDeferredRerenderCoordinator({
      rerender,
      rerenderSubviewPanel,
    });
  }
  return assemblyPageSession.deferredRerenderCoordinator;
}

function scheduleDeferredRerender(host, store) {
  getDeferredRerenderCoordinator().schedule(host, store);
}

const windowRerenderCoordinators = new WeakMap();
function scheduleDeferredSubviewPanelRerender(host, store) {
  if (store.localViewRootStore) {
    let coordinator = windowRerenderCoordinators.get(store);
    if (!coordinator) {
      coordinator = createDeferredRerenderCoordinator({ rerender: rerenderSubviewPanel, rerenderSubviewPanel });
      windowRerenderCoordinators.set(store, coordinator);
    }
    coordinator.scheduleSubviewPanel(host, store);
    return;
  }
  getDeferredRerenderCoordinator().scheduleSubviewPanel(host, store);
}

function cancelDeferredRerender() {
  getDeferredRerenderCoordinator().cancel();
}

function getSubviewSelections(subview) {
  return getSubviewSelectionsImpl(subview);
}

function normalizeSubviewTrackSelectionItem(item) {
  return normalizeSubviewTrackSelectionItemImpl(item);
}

function buildSubviewTrackSelectionKey(selection) {
  return buildSubviewTrackSelectionKeyImpl(selection);
}

function normalizeSubviewTrackSelections(values) {
  return normalizeSubviewTrackSelectionsImpl(values);
}

function getSubviewTrackSelections(subview) {
  return getSubviewTrackSelectionsImpl(subview);
}

function applySubviewSelections(subview, selections) {
  return applySubviewSelectionsImpl(subview, selections);
}

function applySubviewTrackSelections(subview, selections) {
  return applySubviewTrackSelectionsImpl(subview, selections);
}

function normalizeSubviewRole(role) {
  return normalizeSubviewRoleImpl(role);
}

function normalizeSubviewTrackRole(role) {
  return normalizeSubviewTrackRoleImpl(role);
}

function normalizeSubviewTrackSource(source) {
  return normalizeSubviewTrackSourceImpl(source);
}

function normalizeSubviewTrackSummary(selection) {
  return normalizeSubviewTrackSummaryImpl(selection);
}

function normalizeSubviewTrackPairHiddenCtgs(values) {
  return normalizeSubviewTrackPairHiddenCtgsImpl(values);
}

function normalizeSubviewFlippedCtgs(values) {
  return normalizeSubviewFlippedCtgsImpl(values);
}

function normalizeSubviewTrackPairSelectionCtgs(values) {
  return normalizeSubviewTrackPairSelectionCtgsImpl(values);
}

function buildSubviewTrackPairHiddenCtgKey(trackRole, contigId) {
  return buildSubviewTrackPairHiddenCtgKeyImpl(trackRole, contigId);
}

function getSubviewTrackPairSelections(subview) {
  return normalizeSubviewTrackPairSelectionCtgsImpl(subview?.trackPairSelectedCtgs);
}

export function __testSelectSubviewCandidate(args) {
  return selectSubviewCandidate(args);
}

export function __testSelectSubviewTrack(args) {
  return selectSubviewTrack(args);
}

export function __testRemoveSubviewCandidate(args) {
  return removeSubviewCandidate(args);
}

export function __testRemoveSubviewTrackSelection(args) {
  return removeSubviewTrackSelection(args);
}

export function __testBuildSubviewSummaryFromTrackSelections(args) {
  return buildSubviewSummaryFromTrackSelections(args);
}

export function __testSwapSubviewSummaryOrder(args) {
  return swapSubviewSummaryOrder(args);
}

export function __testSwapSubviewTrackDragOffsetsForSummarySwap(args) {
  return swapSubviewTrackDragOffsetsForSummarySwap(args);
}

export function __testResolveTrackContigClickAction(args) {
  return resolveTrackContigClickAction(args);
}

export function __testHandleTrackSubviewCandidateSelection(host, store, args) {
  return handleTrackSubviewCandidateSelection(host, store, args);
}

export function __testHandleTrackSubviewTrackSelection(host, store, args) {
  return handleTrackSubviewTrackSelection(host, store, args);
}

export function __testEnterSubviewFromCandidates(host, store) {
  return enterSubviewFromCandidates(host, store);
}

export function __testEnterSubviewFromTrackSelections(host, store) {
  return enterSubviewFromTrackSelections(host, store);
}

export function __testHandleSubviewSwapTrackOrder(host, store) {
  return handleSubviewSwapTrackOrder(host, store);
}

function selectSubviewCandidate(args) {
  return selectSubviewCandidateImpl(args);
}

function selectSubviewTrack(args) {
  return selectSubviewTrackImpl(args);
}

function removeSubviewCandidate(args) {
  return removeSubviewCandidateImpl(args);
}

function removeSubviewTrackSelection(args) {
  return removeSubviewTrackSelectionImpl(args);
}

function swapSubviewSummaryOrder(args) {
  return swapSubviewSummaryOrderImpl(args);
}

function buildSubviewSummaryFromCandidates(args) {
  return buildSubviewSummaryFromCandidatesImpl(args);
}

function buildSubviewSummaryFromTrackSelections(args) {
  return buildSubviewSummaryFromTrackSelectionsImpl(args);
}

function resolveSubviewCtgOrder(ctg) {
  return resolveSubviewCtgOrderImpl(ctg);
}

function normalizeSubviewSummarySelection(selection) {
  return normalizeSubviewSummarySelectionImpl(selection);
}

function resolveSubviewSelectionCtg(selection, supportContext) {
  return resolveSubviewSelectionCtgImpl(selection, supportContext);
}

function resolveSubviewTrackSummaryCtgs(trackSelection, supportContext) {
  return resolveSubviewTrackSummaryCtgsImpl(trackSelection, supportContext);
}

function resolveSubviewTrackRoleCtgs(trackRole, supportContext) {
  return resolveSubviewTrackRoleCtgsImpl(trackRole, supportContext);
}

function filterSubviewTrackPairHiddenCtgs(values, pools) {
  return filterSubviewTrackPairHiddenCtgsImpl(values, pools);
}

function filterSubviewTrackPairSelectionCtgs(values, pools) {
  return filterSubviewTrackPairSelectionCtgsImpl(values, pools);
}

function buildSubviewTrackPairPoolsFromAssembly(assembly) {
  return buildSubviewTrackPairPoolsFromAssemblyImpl(assembly);
}

function resolveFilteredSubviewTrackPairSelectionsFromAssembly(assembly) {
  return resolveFilteredSubviewTrackPairSelectionsFromAssemblyImpl(assembly);
}

function normalizeTrackFocusMode(rawMode) {
  return String(rawMode || "").trim().toLowerCase() === "start" ? "start" : "center";
}

export function bindAssemblyPage(host, store, options = {}) {
  bindFinalPathAppendDrag(host, store, {
    labels: state => getAssemblyI18n(state).finalPathDrag,
    append: appendTrackContigToFinalPath,
    cancelHorizontal: cancelTrackContigDrag,
    dragPoint: (getNativeSubviewManager(store) || host.ownerDocument?.defaultView?.__GPM_NATIVE_LOCAL_VIEWS__)
      ? () => getNativeSubviewManager(store)?.dragPoint() : null,
    dropLocal: async (_root, sourceStore, { target, context, localContext, sourceWindowId, workspaceGeneration }) => {
      const rootStore = sourceStore.localViewRootStore || sourceStore;
      if (rootStore.getState().assembly?.subviewWorkspace?.generation !== workspaceGeneration
        || !target.window.isConnected || target.window.hidden || target.window.inert) return false;
      const dropPlacement = Number.isFinite(Number(target?.dropXbp))
        ? { dropXbp: Number(target.dropXbp) }
        : {};
      if (sourceWindowId) {
        if (sourceWindowId !== target.id || localContext?.slot === target.lane) return false;
        return subviewFragmentController.moveLocalFragmentToOtherLane(
          target.window,
          sourceStore,
          localContext,
          dropPlacement,
        );
      }
      return addContextCtgToComposition(target.window, rootStore, context, target.lane, {
        targetWindowId: target.id, workspaceGeneration, targetHost: target.window, draggedOnly: true,
        ...dropPlacement,
      });
    },
    preview: (doc, state, context, target, labels) => createFinalPathAppendPreview(doc, state, context, target,
      projected => renderAssemblyFinalPathCardImpl(projected, renderTracksDeps), labels),
    onError: (host, store, error) => setAssemblyActionFeedback(host, store, {
      actionError: mapAssemblyError({ error, stateOrLocale: store.getState() }).userMessage,
    }),
  });
  bindAssemblyDetailRetry(host,
    () => retryAssemblyCtgDetail(host, store, assemblyDataRuntimeDeps),
    () => {
      const state = store.getState();
      if (state.activeRoute !== "assembly" || state.assembly.loading || !state.assembly.subview?.summary
        || (state.assembly.subviewRestoring && state.assembly.subviewRestoringSummary === state.assembly.subview.summary)) return;
      store.setState({ assembly: { ...state.assembly, subviewRestoring: true, subviewRestoringSummary: state.assembly.subview?.summary, subviewRestoreError: "" } });
      rerenderSubviewPanel(host, store);
      return restoreAssemblyLocalEvidence(host, store, assemblyDataRuntimeDeps, { afterPaint: true });
    });
  const workspace = !store.localViewRootStore && host.querySelector?.("[data-subview-workspace]");
  const marker = workspace?.ownerDocument?.createComment?.("local-view-workspace");
  if (marker) workspace.replaceWith(marker);
  // The binder consumes the request before a warm chromosome switch waits for
  // pending edits. Don't spend its scroll request on the previous chromosome.
  const requestedChr = store.getState().assembly?.previewRequestedChrName;
  let result;
  try { result = bindAssemblyPageImpl(
    host,
    store,
    createAssemblyPageBindingDeps({ ...options, store }),
    { scope: options.scope, deferViewportSync: options.deferViewportSync },
  ); } finally { if (marker) marker.replaceWith(workspace); }
  if (!options.scope) {
    if (!requestedChr || requestedChr === store.getState().assembly?.selectedChrName) {
      scrollAssemblyToBottomIfRequested(host, store);
    }
    queueMicrotask(() => { void resumeAssemblyReadyStages(host, store, assemblyDataRuntimeDeps); });
  }
  if (!store.localViewRootStore) {
    bindSubviewWorkspace(resolveCurrentRouteHost(host) || host, store, {
      render: state => renderAssemblySubviewPanelImpl(state, renderTracksDeps),
      getLabels: state => getAssemblyI18n(state).subview,
      retryPersistence: () => flushSubviewTasks(store),
      bindWindow: (node, scoped) => bindAssemblyPage(node, scoped, { scope: "subview", rerender: rerenderSubviewPanel }),
      syncTools: syncAssemblySubviewTools,
      closeTools: () => assemblyPageSession.subviewTools?.close?.(),
      disposeWindow(id) {
        for (const [key, binding] of assemblyPageSession.trackNumberInputBindings) {
          if (!key.startsWith(`${id}:`)) continue;
          binding.destroy();
          assemblyPageSession.trackNumberInputBindings.delete(key);
        }
        if (assemblyPageSession.subviewTools?.store?.localViewWindowId === id) {
          assemblyPageSession.subviewTools.destroy();
          assemblyPageSession.subviewTools = null;
        }
      },
      refresh: rerenderSubviewPanel,
      refreshEvidence: (node, scoped) => refreshSubviewPairwiseEvidence(node, scoped, { rerenderLoading: false }),
      restoreEvidence(node, scoped) {
        const state = scoped.getState();
        const summary = state.assembly.subview?.summary;
        if (!summary || scoped.isLocalViewAlive?.() === false) return;
        if (summary.mode === "composition" && !summary.members?.length) return;
        scoped.setState({ assembly: { ...state.assembly, subviewRestoring: true,
          subviewRestoringSummary: summary, subviewRestoreError: "" } });
        rerenderSubviewPanel(node, scoped);
        return restoreAssemblyLocalEvidence(node, scoped, assemblyDataRuntimeDeps, { afterPaint: true });
      },
    });
    installSubviewTaskPersistence(store);
  }
  return result;
}

// Cached DOM is already bound, but its temporary paint may predate a project
// switch. Reconcile it before exposing the restored page, without rebinding
// business handlers or reviving the cached hover panel.
export function disposeAssemblyTransientInteractions(host) {
  disposeTrackViewportResize(host);
  destroyImmediateTooltips(host);
  destroyAssemblyScopePopovers(host);
  destroyMainTrackTitleLayout(host);
  destroyMainTrackToolbarPopups(host);
}

export function syncAssemblyTransientInteractions(host, store) {
  getSubviewWorkspaceRuntime(store)?.resume();
  queueMicrotask(() => { void resumeAssemblyReadyStages(host, store, assemblyDataRuntimeDeps); });
  syncExistingAssemblyViewNavigation(host);
  bindAssemblyScopePopovers(host, store);
  bindMainTrackTitleLayout(host);
  bindMainTrackToolbarPopups(host);
  bindFinalPathSelection(host, store);
  bindFinalPathTooltips(host);
  hideFinalPathTooltips(host);
}

export function syncAssemblySubviewTools(host, store) {
  return bindSubviewTools(resolveCurrentRouteHost(host) || host, store, {
    session: assemblyPageSession,
    getLabels: (state) => getAssemblyI18n(state).subview.tools,
    escapeHtml,
    escapeAttr,
    ...subviewToolsContentController,
  });
}

function scrollAssemblyToBottomIfRequested(host, store) {
  const state = store.getState();
  if (!state.assembly?.projectExportScrollToBottom || state.assembly.loading) {
    return;
  }
  store.setState({
    ...state,
    assembly: {
      ...state.assembly,
      projectExportScrollToBottom: false,
    },
  });
  const routeHost = resolveCurrentRouteHost(host) || host;
  const doc = routeHost?.ownerDocument || globalThis.document;
  const scrollTarget = routeHost?.querySelector?.(".final-path-card")
    || routeHost?.querySelector?.("[data-final-path-graph-viewport]")
    || routeHost;
  const scrollContainers = [
    routeHost?.closest?.(".main-stage"),
    routeHost?.closest?.(".stage-panel"),
    doc?.scrollingElement,
    doc?.documentElement,
    doc?.body,
  ].filter(Boolean);
  const applyScroll = () => {
    const current = store.getState();
    if (current.activeRoute !== "assembly" || current.assembly?.selectedChrName !== state.assembly.selectedChrName
      || current.session?.projectId !== state.session?.projectId || current.session?.workspacePath !== state.session?.workspacePath) return;
    scrollTarget?.scrollIntoView?.({ block: "end" });
    scrollContainers.forEach((node) => {
      node.scrollTop = node.scrollHeight;
    });
  };
  const requestFrame = globalThis.requestAnimationFrame || ((callback) => globalThis.setTimeout(callback, 0));
  requestFrame(() => requestFrame(applyScroll));
}

const localViewportControllers = new WeakMap();
function viewportControllerFor(store) {
  if (!store?.localViewRootStore) return null;
  let controller = localViewportControllers.get(store);
  if (!controller) {
    controller = createAssemblyViewportController({
      session: { ...assemblyPageSession, measuredTrackViewportPxByRole: { ...assemblyPageSession.measuredTrackViewportPxByRole },
        lastSubviewViewportKey: "", lastSubviewScrollLeft: 0, pendingSubviewViewportAnchorBp: null,
        pendingAssemblyScrollStatePersistTimer: null },
      getPersistDeps: () => projectAssemblyViewStateRuntimeDeps,
      getTimerApi: () => resolveTimerApi(),
      getWindow: () => getNativeSubviewManager(store)?.node(store.localViewWindowId)?.ownerDocument?.defaultView || globalThis.window,
      persistProjectAssemblyViewStateFromStore: (host, scoped, deps) => persistProjectAssemblyViewStateFromStore(host, scoped, deps),
      refreshViewportGeometry: (host, scoped) => rerenderSubviewPanel(host, scoped),
    });
    localViewportControllers.set(store, controller);
  }
  return controller;
}

function localRenderDeps(store) {
  const viewport = viewportControllerFor(store);
  return viewport ? { ...renderTracksDeps, getMeasuredTrackViewportPx: viewport.getMeasuredTrackViewportPx } : renderTracksDeps;
}

function createAssemblyPageBindingDeps(options = {}) {
  const rerenderImpl = typeof options.rerender === "function" ? options.rerender : rerender;
  const rerenderAssemblyMainTabImpl = typeof options.rerenderAssemblyMainTab === "function"
    ? options.rerenderAssemblyMainTab
    : rerenderAssemblyMainTab;
  return {
    appendFinalPathRow,
    createEmptyFinalPathRow,
    applyPrimaryTrackDatasetSelection,
    applySupportDatasetSelection,
    cancelSubviewPairwiseEvidence,
    bindAssemblyActionFeedbackDismiss: (host, store) => bindAssemblyActionFeedbackDismiss(
      host,
      store,
      { rerender: rerenderImpl },
    ),
    toggleMainAlignmentAnchor,
    toggleSubviewAnchorEdge,
    bindAssemblyContextMenu: (host, store) => bindAssemblyContextMenuImpl(host, store, contextMenuRuntimeDeps),
    bindCtgActions: (host, store) => bindCtgActionsImpl(host, store, {
      ...ctgActionsRuntimeDeps,
      confirm: (message, options) => requestAssemblyConfirm(host, store, message, options),
    }),
    bindDeletedMemberChipBoxSelection: (host, store) => bindDeletedMemberChipBoxSelectionImpl(
      host,
      store,
      memberChipSelectionRuntimeDeps,
    ),
    exportFinalPathArtifacts: (payload) => launchFinalPathExportJobImpl({
      ...payload,
      deps: {
        ...payload?.deps,
        getMeasuredTrackViewportPx: (role) => getMeasuredTrackViewportPx(role),
        rerender,
        mapAssemblyError,
        pickDirectoryPath,
        pickSaveFilePath,
        exportDegapJobs,
        exportFinalPathFasta,
        exportManualRefinement,
        flushAssemblyProjectState,
        onManualRefinementExported: (h, s, receipt) =>
          recordManualRefinementExportReceiptImpl(h, s, receipt, manualRefinementRuntimeDeps),
        writeFinalPathExportBinaryFile,
        writeFinalPathExportTextFile,
      },
    }),
    bindDegapCard: (host, store) => bindDegapCardImpl(host, store, degapRuntimeDeps),
    bindManualRefinementCard: (host, store) => bindManualRefinementCardImpl(host, store, manualRefinementRuntimeDeps),
    bindBandCanvasRuntime: (host) => bindBandCanvasRuntimeImpl(host),
    bindSubviewRulerRuntime: (host) => bindSubviewRulerRuntimeImpl(host),
    bindSeqActions: (host, store) => bindSeqActionsImpl(host, store, seqActionsRuntimeDeps),
    bindStickyCtgLabels: (host) => bindStickyCtgLabelsImpl(host),
    bindSubviewBandTooltips,
    bindSubviewTrackContigDrag: (host, store) => bindSubviewTrackContigDragImpl(host, store, trackDragRuntimeDeps),
    bindTrackBoxSelection: (host, store) => bindTrackBoxSelectionImpl(host, store, trackSelectionRuntimeDeps),
    bindTrackContigDrag: (host, store) => bindTrackContigDragImpl(host, store, trackDragRuntimeDeps),
    bindTrackScrollSync: (host, store, settings) =>
      (viewportControllerFor(store)?.bindTrackScrollSync || bindTrackScrollSync)(host, store, { ...settings, ...(!store.localViewRootStore ? { preserveMissing: true } : {}) }),
    bindTrackSelectionHotkeys: (host, store) => bindTrackSelectionHotkeysImpl(host, store, trackHotkeyBindingDeps),
    bindTrackViewportResize: (host, store) =>
      (viewportControllerFor(store)?.bindTrackViewportResize || bindTrackViewportResize)(host, store),
    createPhasedChrTrack,
    handleNewSequenceRowAction,
    handleSubviewCandidateRemoval,
    handleSubviewClear,
    handleSubviewHistoryReset,
    handleSubviewHistoryRestoreRollback,
    handleSubviewHistoryRollback,
    handleSubviewSwapTrackOrder,
    runMainViewHistoryControlAction: (host, store, action) =>
      runMainViewHistoryControlActionImpl(host, store, action, mainViewHistoryRuntimeDeps),
    runFinalPathHistoryAction,
    handleSubviewTrackSelectionRemoval,
    handleTrackSubviewCandidateSelection,
    handleTrackSubviewTrackSelection,
    loadAssemblyView,
    loadNewSequencesTab,
    normalizeTrackFocusMode,
    markNextTrackAutoFocusSuppressed: () => {
      assemblyPageSession.suppressNextTrackAutoFocus = true;
    },
    persistMainTrackViewState,
    persistProjectAssemblyViewStateFromStore: (host, store) =>
      persistProjectAssemblyViewStateFromStore(host, store),
    requestAssemblyConfirm,
    requestAssemblyAnchorOffsetPrompt,
    rerenderAssemblyMainTab: rerenderAssemblyMainTabImpl,
    rerenderFinalPathCard,
    rerenderSubviewPanel,
    patchGrtResultOverlays: (host, store, scope) => patchGrtResultOverlaysDom(host, store, scope),
    refreshSubviewPairwiseEvidence,
    rememberTrackViewportAnchor: (host, key) =>
      (options.store && viewportControllerFor(options.store)?.rememberTrackViewportAnchor || rememberTrackViewportAnchor)(host, key),
    rerender: rerenderImpl,
    resolveAssemblyConfirmDialog,
    resolveTrackContigClickAction,
    removeFinalPathRow,
    restoreFinalPathFromGrtBaseline,
    restoreSelectedDeletedCtgs: editorActionRuntimeAdapters.restoreSelectedDeletedCtgs,
    runCtgSearch,
    selectChromosome,
    selectCtg,
    setAssemblyActionFeedback,
    setActivePhasedFinalPathTrack,
    shouldSuppressTrackContigClick,
    syncSupportDatasetSelection,
    togglePrimaryTrackSelection,
    moveFinalPathRow,
    updateFinalPathRow,
    updateDeletedCtgSelection,
  };
}

function createEditorActionRuntimeAdapters(editorRuntimeDeps, impls = {}) {
  const {
    applyEditorAction = applyEditorActionImpl,
    deleteSelectedSubviewTrackPairCtgs = deleteSelectedSubviewTrackPairCtgsImpl,
    deleteSelectedTrackCtgs = deleteSelectedTrackCtgsImpl,
    restoreSelectedDeletedCtgs = restoreSelectedDeletedCtgsImpl,
    runBatchDeleteTrackCtgs = runBatchDeleteTrackCtgsImpl,
    runBatchRestoreDeletedCtgs = runBatchRestoreDeletedCtgsImpl,
  } = impls;

  const batchRefreshRuntimeDeps = {
    ...editorRuntimeDeps,
    loadAssemblyView:
      editorRuntimeDeps.loadAssemblyViewForLocalAssemblyRefresh || editorRuntimeDeps.loadAssemblyView,
    localRefresh: true,
    rerender: editorRuntimeDeps.rerenderAssemblyMainTab || editorRuntimeDeps.rerender,
  };
  const batchDeleteRuntimeDeps = {
    ...batchRefreshRuntimeDeps,
    runBatchDeleteTrackCtgs: (host, store, selectedIds, options = {}) => runBatchDeleteTrackCtgs(
      host,
      store,
      selectedIds,
      batchRefreshRuntimeDeps,
      options,
    ),
  };
  const batchRestoreRuntimeDeps = {
    ...batchRefreshRuntimeDeps,
    runBatchRestoreDeletedCtgs: (host, store, selectedRecordIds, options = {}) => runBatchRestoreDeletedCtgs(
      host,
      store,
      selectedRecordIds,
      batchRefreshRuntimeDeps,
      options,
    ),
  };

  return {
    applyEditorAction: (host, store, payload) => applyEditorAction(host, store, payload, editorRuntimeDeps),
    deleteSelectedSubviewTrackPairCtgs: (host, store, selectedEntries) => deleteSelectedSubviewTrackPairCtgs(
      host,
      store,
      selectedEntries,
      editorRuntimeDeps,
      {
        confirm: (message) => editorRuntimeDeps.confirm(message, { host, store }),
      },
    ),
    deleteSelectedTrackCtgs: (host, store, selectedIds, options = {}) => deleteSelectedTrackCtgs(
      host,
      store,
      selectedIds,
      batchDeleteRuntimeDeps,
      {
        confirm: (message) => batchDeleteRuntimeDeps.confirm(message, { host, store }),
        ...options,
      },
    ),
    restoreSelectedDeletedCtgs: (host, store, selectedRecordIds, options = {}) => restoreSelectedDeletedCtgs(
      host,
      store,
      selectedRecordIds,
      batchRestoreRuntimeDeps,
      options,
    ),
    runBatchDeleteTrackCtgs: batchDeleteRuntimeDeps.runBatchDeleteTrackCtgs,
    runBatchRestoreDeletedCtgs: batchRestoreRuntimeDeps.runBatchRestoreDeletedCtgs,
  };
}

const assemblyDataLoaderDeps = {
  getCtgDetail,
  listChrViewCtgs,
  listDeletedCtgs,
  normalizeSupportDatasetId,
};

function patchMemberSelection(host, store, options = {}) {
  const root = host?.closest?.("#route-host") || host;
  paintMainSelection(root, store.getState(), options);
  patchAssemblyDetailStatus(root, store.getState());
  const details = store.getState().assembly;
  for (const selector of ["#flip-seq-button", "#hide-show-seq-button", "#set-end-type-button"]) {
    const button = root.querySelector?.(selector);
    if (button) button.disabled = Boolean(details.ctgDetailLoading || details.ctgDetailError || !details.ctgDetail);
  }
  if (options.focus) bindTrackScrollSync(root, store, { scope: "main" });
  const doc = root.ownerDocument;
  if (doc?.createElement) {
    const template = doc.createElement("template");
    template.innerHTML = `<section class="assembly-main-view">${renderAssemblyStatusToastImpl(store.getState(), renderTracksDeps)}</section>`;
    patchAssemblyStatusToast(root, template.content);
  }
}

const assemblyDataRuntimeDeps = {
  prepareLocalViewTasks: prepareSubviewTasks,
  waitForProjectViewMutations: () => assemblyPageSession.projectViewMutationCoordinator.whenIdle(),
  activateSubviewCompositionHistory,
  refreshSubviewPairwiseEvidence,
  applyEditorAction: (host, store, payload) => editorActionRuntimeAdapters.applyEditorAction(host, store, payload),
  buildClearedSubviewState,
  buildSubviewCompositionHistoryKey,
  buildSubviewTrackPairHiddenCtgKey,
  buildSubviewTrackPairPoolsFromAssembly,
  filterPrimaryTrackSelectionCtgIds,
  filterSubviewTrackDragOffsetsBySummary,
  filterSubviewTrackPairHiddenCtgs,
  filterSubviewTrackPairSelectionCtgs,
  getCurrentProject,
  getGrtProjectView,
  getMainViewHistoryStatus,
  getProjectAssemblyViewState: (args) => loadProjectAssemblyViewStateImpl(args),
  getMainTrackDatasetOptions,
  getSupportDatasetOptions,
  listChrViewCtgs,
  listManualRefinementResults,
  listPhasedChrTracks,
  listProjectChromosomes,
  listProjectRefinementScopes,
  listReferenceTrackMembers,
  loadDatasetChrCtgs,
  loadDeletedCtgsForChr,
  loadSideDataForCtg,
  patchSelection: patchMemberSelection,
  patchSubview: rerenderSubviewPanel,
  mapAssemblyError,
  normalizeDeletedCtgRecordIds,
  normalizeGrtProjectView,
  normalizeSupportDatasetId,
  normalizeSupportMirroredCtgs,
  normalizeTrackFocusMode,
  normalizeTrackSelectionCtgIds,
  rerender,
  selectCtg: (host, store, assemblyCtgId) => selectCtgImpl(
    host,
    store,
    assemblyCtgId,
    {},
    assemblyDataRuntimeDeps,
  ),
  setAssemblyActionFeedback,
  setPendingTrackAutoFocusMode: (mode) => {
    assemblyPageSession.pendingTrackAutoFocusMode = mode;
  },
};

const projectAssemblyViewStateRuntimeDeps = {
  persistProjectAssemblyViewState: (args) => persistProjectAssemblyViewStateImpl(args),
};

const mainViewLayoutRuntimeDeps = {
  loadProjectAssemblyViewState: (args) => loadProjectAssemblyViewStateImpl(args),
  mapAssemblyError,
  rerender: rerenderAssemblyMainTab,
  runMainViewLayoutAction: runMainViewLayoutActionApi,
  runSerializedProjectViewMutation: (store, task) =>
    runSerializedProjectViewMutation(store, task),
};

const editorActionsRuntimeDeps = {
  appendAuditLog,
  buildActionAuditDetail,
  loadAssemblyView,
  loadAssemblyViewForLocalAssemblyRefresh,
  mapAssemblyError,
  persistProjectAssemblyViewStateFromStore: (host, store) =>
    persistProjectAssemblyViewStateFromStore(host, store),
  rebaseTrackDragOffsetsAfterRestore,
  refreshPhasedTracksForCurrentChr,
  refreshAfterBatchDelete,
  rerender,
  rerenderAssemblyMainTab,
  rerenderBatchDeleteProgress,
  runAction: runCtgEditorAction,
  runMainAction: runMainViewEditorAction,
  runBatchDelete: runMainViewBatchDelete,
  inspectMainViewDelete,
  confirm: (message, context = {}) => requestAssemblyConfirm(context.host, context.store, message, context),
};

const editorActionRuntimeAdapters = createEditorActionRuntimeAdapters(editorActionsRuntimeDeps);

const mainViewHistoryRuntimeDeps = {
  executeMainViewHistoryAction,
  loadAssemblyView,
  mapAssemblyError,
  runSerializedProjectViewMutation: (store, task) =>
    runSerializedProjectViewMutation(store, task),
  rerender: rerenderAssemblyMainTab,
  rerenderSubviewPanel,
  rerenderFinalPathCard,
  refreshSubviewPairwiseEvidence,
  setPendingTrackAutoFocusMode: (mode) => {
    assemblyPageSession.pendingTrackAutoFocusMode = mode;
  },
  confirm: (message, context = {}) => requestAssemblyConfirm(context.host, context.store, message, context),
  scheduleHighlightClear: (host, store, assemblyCtgId) => {
    globalThis.setTimeout(() => {
      const state = store.getState();
      if (Number(state.assembly?.historyHighlightCtgId) !== Number(assemblyCtgId)) {
        return;
      }
      store.setState({
        assembly: {
          ...state.assembly,
          historyHighlightCtgId: null,
        },
      });
      rerenderAssemblyMainTab(host, store);
    }, 1400);
  },
};

const degapRuntimeDeps = {
  rerender,
  importDegapResults: (host, store) => importAddCtgIntoTrack(host, store, { degapResults: true }),
  confirm: (message, context = {}) => requestAssemblyConfirm(context.host, context.store, message, context),
  mapAssemblyError,
  persistDegapProjectState: (host, store) =>
    persistProjectAssemblyViewStateFromStore(host, store, projectAssemblyViewStateRuntimeDeps),
};

const manualRefinementRuntimeDeps = {
  rerender: rerenderFinalPathCard,
  pickSaveFilePath,
  exportManualRefinement,
  flushAssemblyProjectState,
  persistDegapProjectState: (host, store) =>
    persistProjectAssemblyViewStateFromStore(host, store, projectAssemblyViewStateRuntimeDeps),
};

async function setTrackMembersHidden(host, store, scope, ids, hidden) {
  if (scope.trackRole === "primary") return setSelectedPrimaryTrackCtgsHidden(host, store, ids, hidden);
  const state = store.getState();
  const assembly = setSupportCtgsHidden(state.assembly, scope.datasetId, ids, hidden);
  if (assembly === state.assembly) return;
  store.setState({ assembly });
  rerenderAssemblyMainTab(host, store);
  await persistProjectAssemblyViewStateFromStore(host, store);
}

function deleteTrackMembers(host, store, ids, scope = {}) {
  return editorActionRuntimeAdapters.deleteSelectedTrackCtgs(host, store, ids, {
    ...scope, ...(scope.trackRole === "support" ? { reloadView: loadAssemblyView } : {}),
  });
}

function openAssemblyTrackMembers(host, store, context) {
  return openTrackMembersDialog(host, store, context, {
    listDeletedCtgs,
    delete: deleteTrackMembers,
    restore: (host, store, ids) => editorActionRuntimeAdapters.restoreSelectedDeletedCtgs(host, store, ids, { reloadView: loadAssemblyView }),
    setHidden: setTrackMembersHidden,
    locate: (host, store, id) => selectCtg(host, store, id, { focusMode: "center" }),
    focusFilter: host => host.querySelector("#assembly-track-support-ds-ctg-len")?.focus(),
  });
}

async function applyFinalPathRefinementSelection(host, store, payload = {}) {
  const initialState = store.getState();
  const workspaceRoot = String(initialState?.session?.workspacePath || "").trim();
  const projectId = Number(initialState?.session?.projectId || 0);
  const isEn = initialState?.locale === "en";
  if (!workspaceRoot || !Number.isSafeInteger(projectId) || projectId <= 0) {
    return false;
  }

  return runSerializedProjectViewMutation(store, async () => {
    try {
      await flushAssemblyProjectState(host, store);
      const before = store.getState();
      if (
        String(before?.session?.workspacePath || "").trim() !== workspaceRoot
        || Number(before?.session?.projectId || 0) !== projectId
      ) {
        return false;
      }

      if (payload.kind === "unified") {
        const override = {
          slot: payload.slot,
          action: payload.action,
          ...(payload.candidateId ? { candidateId: payload.candidateId } : {}),
        };
        const request = {
          scopeId: payload.scopeId,
          masks: payload.masks && typeof payload.masks === "object" ? payload.masks : {},
          overrides: [override],
        };
        const preview = await previewRefinementSelection({
          workspaceRoot,
          projectId,
          request,
          stateOrLocale: before?.locale,
        });
        if (!preview?.canCommit) {
          const conflictMsg = (Array.isArray(preview?.conflicts) ? preview.conflicts : [])
            .map((item) => String(item?.message || "").trim())
            .find(Boolean);
          setAssemblyActionFeedback(
            host,
            store,
            conflictMsg || (isEn ? "Cannot apply refinement version on this locus." : "当前位点无法应用所选精修版本。"),
            { isError: true },
          );
          return false;
        }
        await commitRefinementSelection({
          workspaceRoot,
          projectId,
          request: {
            previewToken: preview.previewToken,
            expectedRevision: Number(preview.expectedRevision ?? 0),
            scopeId: preview.scopeId || payload.scopeId,
            masks: request.masks,
            overrides: request.overrides,
          },
          stateOrLocale: before?.locale,
        });
      } else if (payload.kind === "manual") {
        if (payload.action === "undo") {
          await undoManualRefinementLocus({
            workspaceRoot,
            projectId,
            locusId: payload.locusId,
            expectedRevision: Number(payload.expectedRevision || 0),
            stateOrLocale: before?.locale,
          });
        } else {
          await switchManualRefinementLocus({
            workspaceRoot,
            projectId,
            locusId: payload.locusId,
            expectedRevision: Number(payload.expectedRevision || 0),
            resultSha256: payload.resultSha256,
            tool: payload.tool,
            stateOrLocale: before?.locale,
          });
        }
      } else {
        return false;
      }

      await loadAssemblyView(host, store, { keepCurrentChr: true, keepCurrentCtg: true });
      const after = store.getState();
      if (
        after.projectExport
        && Number(after.projectExport.projectId || 0) === projectId
        && String(after.projectExport.workspacePath || "").trim() === workspaceRoot
      ) {
        store.setState({
          projectExport: {
            ...after.projectExport,
            ...(after.assembly?.refinementScopes ? { refinementScopes: after.assembly.refinementScopes } : {}),
            ...(Array.isArray(after.assembly?.manualRefinementResults)
              ? { manualRefinementResults: after.assembly.manualRefinementResults }
              : {}),
            ...(after.assembly?.grtProjectView ? { grtProjectView: after.assembly.grtProjectView } : {}),
          },
        });
      }

      const message = payload.action === "undo"
        ? (isEn ? "Refinement undone." : "已撤销此位点精修。")
        : payload.action === "resume_priority"
          ? (isEn ? "Restored automatic priority selection." : "已恢复自动优先选择。")
          : (isEn
            ? `Switched refinement version to ${payload.toolLabel || payload.tool || "selected"}.`
            : `已切换精修版本为 ${payload.toolLabel || payload.tool || "所选版本"}。`);
      setAssemblyActionFeedback(host, store, message);
      return true;
    } catch (error) {
      setAssemblyActionFeedback(
        host,
        store,
        mapAssemblyError(error, store.getState()?.locale),
        { isError: true },
      );
      return false;
    }
  });
}

const contextMenuRuntimeDeps = {
  openTrackMembers: openAssemblyTrackMembers,
  setSupportTrackCtgsHidden: setTrackMembersHidden,
  synchronizeLocalFragment,
  resolveLocalFragmentMenu,
  flipLocalFragment: subviewFragmentController.flipLocalFragment,
  undoContigSplit: undoAssemblyContigSplit,
  splitContigAtAnchor: splitAssemblyContigAtAnchor,
  toggleMainAlignmentAnchor: toggleMainAlignmentAnchor,
  openManualContigSplit: openAssemblyManualContigSplit,
  openLocalContigSplit: subviewFragmentController.openLocalContigSplit,
  openContigChrAlignments: openAssemblyContigChrAlignments,
  addContextCtgToComposition,
  moveContextSubviewMemberToOtherLane: subviewFragmentController.moveLocalFragmentToOtherLane,
  removeContextSubviewMember: subviewFragmentController.deleteLocalFragment,
  addFinalPathContigRelativeToSegment,
  addFinalPathGapRelativeToSegment,
  applyEditorAction: editorActionRuntimeAdapters.applyEditorAction,
  buildRenameCtgActionArgs,
  canEditTrackCtg,
  clearSubviewTrackPairHiddenCtgs,
  deleteFinalPathSegment,
  deleteSelectedSubviewTrackPairCtgs: editorActionRuntimeAdapters.deleteSelectedSubviewTrackPairCtgs,
  deleteSelectedTrackCtgs: deleteTrackMembers,
  runBatchDeleteTrackCtgs: editorActionRuntimeAdapters.runBatchDeleteTrackCtgs,
  enterSubviewFromCandidates,
  enterSubviewFromTrackSelections,
  escapeAttr,
  escapeHtml,
  flipFinalPathSegment,
  openDegapSettings: (host, store) => openDegapSettingsImpl(host, store, degapRuntimeDeps),
  requestDegapGapJob: (host, store, payload) =>
    requestDegapGapJobImpl(host, store, payload, degapRuntimeDeps),
  requestDegapTelseekerJob: (host, store, payload) =>
    requestDegapTelseekerJobImpl(host, store, payload, degapRuntimeDeps),
  registerManualRefinementLocus: (host, store, payload) =>
    registerManualRefinementLocusImpl(host, store, payload, manualRefinementRuntimeDeps),
  applyFinalPathRefinementSelection,
  openManualRefinementPanel: (host, store) =>
    openManualRefinementPanelImpl(host, store, manualRefinementRuntimeDeps),
  addTrackContigToPhasedTrack,
  deletePhasedTrack,
  importAddCtgIntoTrack,
  openAssemblyContextMenuAt: () => {},
  promptForRenameCtg,
  promptForDeleteShorterThanLength,
  confirm: (message, context = {}) => requestAssemblyConfirm(context.host, context.store, message, context),
  setAssemblyActionFeedback,
  restoreSelectedDeletedCtgs: editorActionRuntimeAdapters.restoreSelectedDeletedCtgs,
  rerender,
  appendTrackContigToFinalPath,
  removePhasedTrackItem,
  setSelectedPrimaryTrackCtgsHidden,
  setActiveHitsTrack,
  setSubviewTrackPairCtgHidden,
  togglePrimaryTrackCtgHidden,
  toggleSubviewContigFlip,
  toggleSubviewAnchorEdge,
  copySubviewAnchorWithOffset,
  deleteSubviewManualAnchor,
  toggleSupportTrackCtgMirror,
  updateDeletedCtgSelection,
  updateTrackSelection,
};

const trackDragRuntimeDeps = {
  createMainTrackDragPreview,
  createFullRangeDragPreview: (scroll, payload, { subview, prefs }) => createFullRangeDragPreview(scroll, payload, { subview, prefs }),
  onTrackDragPreviewError: (host, store, error) => setAssemblyActionFeedback(host, store, {
    actionError: mapAssemblyError({ error, stateOrLocale: store.getState() }).userMessage,
  }),
  applySubviewTrackDragOffset,
  clearSubviewTrackDragPreview,
  clearTrackDragPreview,
  commitTrackDragOffset,
  convertTrackOffsetPxToBp,
  persistSubviewTrackDragOffsets,
  previewSubviewTrackContigDrag,
  previewTrackContigDrag,
  previewFullRangeSubviewContigDrag: (host, store, offset) => {
    const state = store.getState();
    assemblyPageSession.subviewTrackDragPreview = {
      subview: state.assembly.subview,
      chrName: state.assembly.selectedChrName,
      offset,
    };
    rerenderSubviewPanel(host, store);
  },
  clearFullRangeSubviewDragPreview: (host, store, { cancelled = false } = {}) => {
    assemblyPageSession.subviewTrackDragPreview = null;
    if (cancelled) rerenderSubviewPanel(host, store);
  },
  previewFullRangeTrackContigDrag: (host, store, offset) => {
    const state = store.getState();
    assemblyPageSession.mainTrackDragPreview = {
      projectId: state.session?.projectId,
      chrName: state.assembly?.selectedChrName,
      offset,
    };
    assemblyPageSession.suppressNextTrackAutoFocus = true;
    rerenderAssemblyMainTab(host, store, { trackOnly: true });
  },
  clearFullRangeTrackDragPreview: (host, store, { cancelled = false, released = false } = {}) => {
    // Async cleanup from an earlier release must not erase a newer preview.
    if (released && assemblyPageSession.mainTrackDragPreview) return;
    assemblyPageSession.mainTrackDragPreview = null;
    if (cancelled) rerenderAssemblyMainTab(host, store, { trackOnly: true });
  },
  resolveActiveTrackScrollElement,
  resolveSubviewTrackDragOffsetBp,
  resolveTrackDragOffsetBp,
  roundTrackMetric,
  setTrackContigDragActive: (value) => {
    assemblyPageSession.trackContigDragActive = Boolean(value);
  },
  setSuppressTrackContigClickUntil: (value) => {
    assemblyPageSession.suppressTrackContigClickUntil = value;
  },
};

const trackSelectionRuntimeDeps = {
  updateSubviewTrackPairSelection,
  updateTrackSelection,
};

const memberChipSelectionRuntimeDeps = {
  updateDeletedCtgSelection,
  updateTrackSelection,
};

const trackHotkeyActionDeps = {
  deleteSelectedSubviewTrackPairCtgs: editorActionRuntimeAdapters.deleteSelectedSubviewTrackPairCtgs,
  deleteSelectedTrackCtgs: editorActionRuntimeAdapters.deleteSelectedTrackCtgs,
};

const trackHotkeyBindingDeps = {
  handleTrackDeleteHotkey: (host, store, event, overrides = {}) => handleTrackDeleteHotkeyImpl(
    host,
    store,
    event,
    { ...trackHotkeyActionDeps, ...overrides },
  ),
};

const ctgActionsRuntimeDeps = {
  applyEditorAction: editorActionRuntimeAdapters.applyEditorAction,
  deleteSelectedTrackCtgs: editorActionRuntimeAdapters.deleteSelectedTrackCtgs,
};

const seqActionsRuntimeDeps = {
  applyEditorAction: editorActionRuntimeAdapters.applyEditorAction,
  pickSelectedMember,
};

async function handleNewSequenceRowAction(host, store, payload) {
  return handleNewSequenceRowActionImpl(host, store, payload, assemblyDataRuntimeDeps);
}

async function loadAssemblyView(host, store, options) {
  return loadAssemblyViewImpl(host, store, options, assemblyDataRuntimeDeps);
}

async function loadAssemblyViewForLocalAssemblyRefresh(host, store, options) {
  return loadAssemblyViewImpl(host, store, options, {
    ...assemblyDataRuntimeDeps,
    rerender: rerenderAssemblyMainTab,
  });
}

function setActivePhasedFinalPathTrack(host, store, { trackKey = "" }) {
  const state = store.getState();
  const selectedChrName = String(state.assembly?.selectedChrName || "").trim();
  const normalizedTrackKey = String(trackKey || "").trim();
  const tracks = Array.isArray(state.assembly?.phasedChrTracks) ? state.assembly.phasedChrTracks : [];
  const isAll = normalizedTrackKey === "__all__";
  const hasTrack = isAll || tracks.some((track) =>
    String(track?.haplotypeKey || "").trim() === normalizedTrackKey,
  );
  if (!selectedChrName || !normalizedTrackKey || !hasTrack) {
    return;
  }
  store.setState({
    assembly: {
      ...state.assembly,
      activeFinalPathKey: normalizedTrackKey,
      activeFinalPathKeyByChr: {
        ...(state.assembly?.activeFinalPathKeyByChr || {}),
        [selectedChrName]: normalizedTrackKey,
      },
    },
  });
  rerenderFinalPathCard(host, store);
}

function resolveAppendToPathFocusPatch(assembly, activePhasedTrackKey) {
  const selectedChrName = String(assembly?.selectedChrName || "").trim();
  const normalizedTrackKey = String(activePhasedTrackKey || "").trim();
  if (!selectedChrName || !normalizedTrackKey) {
    return {};
  }
  const currentFinalPathKey = resolveFinalPathSelectionKey(assembly);
  if (currentFinalPathKey === FINAL_PATH_ALL_KEY || currentFinalPathKey === normalizedTrackKey) {
    return {};
  }
  return {
    activeFinalPathKey: normalizedTrackKey,
    activeFinalPathKeyByChr: {
      ...(assembly?.activeFinalPathKeyByChr || {}),
      [selectedChrName]: normalizedTrackKey,
    },
  };
}

export async function selectAssemblyChromosome(host, store, chrName) {
  return selectChromosome(host, store, chrName);
}

async function selectChromosome(host, store, chrName) {
  return selectChromosomeImpl(host, store, chrName, assemblyDataRuntimeDeps);
}

async function selectCtg(host, store, assemblyCtgId, options = {}) {
  return selectCtgImpl(host, store, assemblyCtgId, options, assemblyDataRuntimeDeps);
}

async function runCtgSearch(host, store, rawKeyword) {
  return runCtgSearchImpl(host, store, rawKeyword, {
    mapAssemblyError,
    rerender,
    selectCtg: (targetHost, targetStore, assemblyCtgId) => selectCtgImpl(
      targetHost,
      targetStore,
      assemblyCtgId,
      {},
      assemblyDataRuntimeDeps,
    ),
  });
}

async function loadSideDataForCtg(workspaceRoot, projectId, assemblyCtgId) {
  return loadSideDataForCtgImpl(workspaceRoot, projectId, assemblyCtgId, assemblyDataLoaderDeps);
}

function getCurrentProject(state) {
  const currentProjectId = Number(state?.session?.projectId || 0);
  if (!currentProjectId || !Array.isArray(state.initializer?.existingProjects)) {
    return null;
  }
  return (
    state.initializer.existingProjects.find(
      (project) => Number(project.projectId) === currentProjectId,
    ) || null
  );
}

function getSupportDatasetOptions(state, currentProject = getCurrentProject(state)) {
  return buildSupportDatasetOptions(currentProject, state.initializer?.datasets || []);
}

function getMainTrackDatasetOptions(state, currentProject = getCurrentProject(state)) {
  return buildMainTrackDatasetOptions(currentProject, state.initializer?.datasets || []);
}

function getDatasetNameById(datasets, datasetId) {
  const normalizedDatasetId = normalizeSupportDatasetId(datasetId);
  if (!normalizedDatasetId) {
    return "";
  }
  const matched = Array.isArray(datasets)
    ? datasets.find((dataset) => Number(dataset.datasetId) === normalizedDatasetId)
    : null;
  return String(matched?.name || matched?.label || `ds-${normalizedDatasetId}`);
}

async function loadDatasetChrCtgs(workspaceRoot, projectId, chrName, datasetId) {
  return loadDatasetChrCtgsImpl(workspaceRoot, projectId, chrName, datasetId, assemblyDataLoaderDeps);
}

async function loadDeletedCtgsForChr(workspaceRoot, projectId, chrName, datasetId = null) {
  return loadDeletedCtgsForChrImpl(
    workspaceRoot,
    projectId,
    chrName,
    datasetId,
    assemblyDataLoaderDeps,
  );
}

function rerenderGrtResultConsumers(host, store) {
  rerenderAssemblyMainTab(host, store);
  rerenderSubviewPanel(host, store);
}

function createFinalPathMutationRuntimeDeps(overrides = {}) {
  return {
    persistProjectAssemblyViewState:
      projectAssemblyViewStateRuntimeDeps.persistProjectAssemblyViewState,
    rerender: rerenderFinalPathCard,
    rerenderGrtResultConsumers,
    ...overrides,
  };
}

async function appendTrackContigToFinalPath(host, store, ctgContext, options = {}) {
  const activePhasedTrackKey = String(options.activePhasedTrackKey || "").trim();
  if (activePhasedTrackKey) {
    const state = store.getState();
    const selectedChrName = String(state.assembly?.selectedChrName || "").trim();
    if (selectedChrName) {
      store.setState({
        assembly: {
          ...state.assembly,
          activePhasedTrackKey,
          activePhasedTrackKeyByChr: {
            ...(state.assembly?.activePhasedTrackKeyByChr || {}),
            [selectedChrName]: activePhasedTrackKey,
          },
          ...resolveAppendToPathFocusPatch(state.assembly, activePhasedTrackKey),
        },
      });
    }
  }
  const sourceChrName = store.getState().assembly?.selectedChrName;
  return runSerializedProjectViewMutation(store, async isCurrent => {
    if (!isCurrent() || store.isLocalViewAlive?.() === false
      || store.getState().assembly?.selectedChrName !== sourceChrName) return null;
    return appendTrackContigToFinalPathImpl(host, store, ctgContext, createFinalPathMutationRuntimeDeps(), options);
  });
}

async function appendFinalPathRow(host, store, payload = {}) {
  return appendFinalPathRowImpl(host, store, payload, createFinalPathMutationRuntimeDeps());
}

async function restoreFinalPathFromGrtBaseline(host, store, payload = {}) {
  return restoreFinalPathFromGrtBaselineImpl(host, store, payload, createFinalPathMutationRuntimeDeps({
    confirm: (message, options) => requestAssemblyConfirm(host, store, message, options),
  }));
}

async function addFinalPathGapRelativeToSegment(host, store, payload) {
  return addFinalPathGapRelativeToSegmentImpl(
    host,
    store,
    payload,
    createFinalPathMutationRuntimeDeps(),
  );
}

async function addFinalPathContigRelativeToSegment(host, store, payload) {
  return addFinalPathContigRelativeToSegmentImpl(
    host,
    store,
    payload,
    createFinalPathMutationRuntimeDeps(),
  );
}

async function createEmptyFinalPathRow(host, store, payload) {
  return createEmptyFinalPathRowImpl(host, store, payload, createFinalPathMutationRuntimeDeps());
}

async function flipFinalPathSegment(host, store, payload) {
  return flipFinalPathSegmentImpl(host, store, payload, createFinalPathMutationRuntimeDeps());
}

async function updateFinalPathRow(host, store, payload) {
  return updateFinalPathRowImpl(host, store, payload, createFinalPathMutationRuntimeDeps());
}

async function deleteFinalPathSegment(host, store, payload) {
  return removeFinalPathRowImpl(host, store, payload, createFinalPathMutationRuntimeDeps());
}

async function removeFinalPathRow(host, store, payload) {
  return removeFinalPathRowImpl(host, store, payload, createFinalPathMutationRuntimeDeps());
}

async function moveFinalPathRow(host, store, payload) {
  return moveFinalPathRowImpl(host, store, payload, createFinalPathMutationRuntimeDeps());
}

async function runFinalPathHistoryAction(host, store, payload = {}) {
  const sourceChrName = store.getState().assembly?.selectedChrName;
  return runSerializedProjectViewMutation(store, async (isCurrent) => {
    if (!isCurrent() || store.isLocalViewAlive?.() === false
      || store.getState().assembly?.selectedChrName !== sourceChrName) return null;
    return runFinalPathHistoryActionImpl(host, store, payload, createFinalPathMutationRuntimeDeps());
  });
}

function bindSubviewBandTooltips(host) {
  bindAlignmentTooltips(host);
}

function rerender(host, store) {
  if (store.localViewRootStore) { rerenderSubviewPanel(host, store); return; }
  cancelDeferredRerender();
  const state = store.getState();
  if (state.activeRoute && state.activeRoute !== "assembly") {
    return;
  }
  const routeHost = resolveCurrentRouteHost(host);
  if (!routeHost) {
    return;
  }
  routeHost.innerHTML = renderAssemblyPage(state);
  bindAssemblyPage(routeHost, store);
}

function refreshAssemblyViewportGeometry(host, store) {
  return refreshViewportGeometry(host, store, {
    resolveRouteHost: resolveCurrentRouteHost,
    renderPage: renderAssemblyPage,
    bindGraph: (node, currentStore, scope) => bindAssemblyPage(node, currentStore, {
      scope, deferViewportSync: true, rerender: scope === "final-path" ? rerenderFinalPathCard : rerenderAssemblyMainTab,
    }),
    syncViewport: (root, currentStore) => bindTrackScrollSync(root, currentStore, { preserveMissing: true }),
    syncInteractions: syncAssemblyTransientInteractions,
  });
}

function rerenderAssemblyConfirmModal(host, store) {
  if (store.getState().activeRoute && store.getState().activeRoute !== "assembly") return;
  if (store.isLocalViewAlive?.() === false) return;
  // resolveCurrentRouteHost intentionally prefers the Local window for graph
  // edits. A page modal must instead escape that window and its clipping/stack.
  const doc = host?.ownerDocument || getSubviewWorkspaceRuntime(store)?.root?.ownerDocument || globalThis.document;
  const routeHost = host?.matches?.("#route-host") ? host
    : host?.closest?.("#route-host") || doc?.querySelector?.("#route-host") || resolveCurrentRouteHost(host);
  if (!routeHost) {
    return;
  }
  const currentOverlay = routeHost.querySelector?.("[data-assembly-confirm-overlay='true']") || null;
  const nextHtml = renderAssemblyConfirmModal(store.getState());
  if (!nextHtml) {
    currentOverlay?.remove?.();
    return;
  }
  if (!doc?.createElement) {
    rerender(host, store);
    return;
  }
  const template = doc.createElement("template");
  template.innerHTML = nextHtml;
  const nextOverlay = template.content.firstElementChild;
  if (!nextOverlay) {
    return;
  }
  if (currentOverlay) {
    currentOverlay.replaceWith(nextOverlay);
  } else {
    (routeHost.querySelector?.(".page") || routeHost).appendChild(nextOverlay);
  }
  bindAssemblyPage(nextOverlay, store, { scope: "main" });
}

const refreshMainMembersForSubview = createMainMemberAnnotationRefresh({
  rerenderMembers: (host, store) => rerenderAssemblyMainTab(host, store, { membersOnly: true }),
});
function rerenderAssemblyMainTab(host, store, { preserveTrackGeometry = false, membersOnly = false, layoutOnly = false } = {}) {
  if (store.localViewRootStore) {
    const root = getSubviewWorkspaceRuntime(store)?.root;
    return rerenderAssemblyMainTab(root || host, store.localViewRootStore, { preserveTrackGeometry, membersOnly, layoutOnly });
  }
  cancelDeferredRerender();
  const routeHost = resolveCurrentRouteHost(host);
  if (!routeHost) {
    if (!preserveTrackGeometry && !membersOnly) rerender(host, store);
    return;
  }
  const doc = routeHost.ownerDocument || globalThis.document;
  if (!doc?.createElement) {
    if (!preserveTrackGeometry && !membersOnly) rerender(host, store);
    return;
  }
  const template = doc.createElement("template");
  const replaceLayout = layoutOnly && !preserveTrackGeometry && Boolean(routeHost.querySelector?.(".assembly-track-unified .assembly-track-layout"));
  template.innerHTML = membersOnly
    ? renderAssemblyMainMembersPanelImpl(store.getState(), renderTracksDeps)
    : renderAssemblyMainTrackSections(store.getState(), { layoutOnly: replaceLayout });
  const nextContent = template.content;
  const selectors = membersOnly ? [".assembly-members-panel"] : preserveTrackGeometry
    ? [".main-view-history-controls"]
    : replaceLayout
      ? [".assembly-track-unified .assembly-track-layout"]
      : [".assembly-track-unified"];
  const replacedNodes = selectors.map((selector) =>
    replaceRenderedAssemblySection(routeHost, nextContent, selector),
  ).filter(Boolean);
  if (!replacedNodes.length) {
    if (!preserveTrackGeometry && !membersOnly) rerender(host, store);
    return;
  }
  if (!membersOnly && !layoutOnly) patchAssemblyStatusToast(routeHost, nextContent);
  replacedNodes.forEach((node) => {
    bindAssemblyPage(node, store, {
      scope: "main",
      rerender: rerenderAssemblyMainTab,
      rerenderAssemblyMainTab,
    });
  });
  return true;
}

function rerenderAssemblyForDatasetSwitch(host, store) {
  if (store.localViewRootStore) {
    const root = getSubviewWorkspaceRuntime(store)?.root;
    return rerenderAssemblyForDatasetSwitch(root || host, store.localViewRootStore);
  }
  cancelDeferredRerender();
  const routeHost = resolveCurrentRouteHost(host);
  if (!routeHost) {
    rerender(host, store);
    return;
  }
  const doc = routeHost.ownerDocument || globalThis.document;
  if (!doc?.createElement) {
    rerender(host, store);
    return;
  }
  const template = doc.createElement("template");
  template.innerHTML = renderAssemblyMainTrackSections(store.getState());
  const nextContent = template.content;
  const patchedLayout = patchMainTrackLayoutForDatasetSwitch(routeHost, nextContent);
  if (!patchedLayout) {
    return rerenderAssemblyMainTab(host, store);
  }
  patchAssemblyStatusToast(routeHost, nextContent);
  if (routeHost.querySelector?.(".assembly-members-panel")) {
    const membersTemplate = doc.createElement("template");
    membersTemplate.innerHTML = renderAssemblyMainMembersPanelImpl(store.getState(), renderTracksDeps);
    const replacedMembers = replaceRenderedAssemblySection(
      routeHost,
      membersTemplate.content,
      ".assembly-members-panel",
    );
    if (replacedMembers) {
      bindAssemblyPage(replacedMembers, store, {
        scope: "main",
        rerender: rerenderAssemblyMainTab,
        rerenderAssemblyMainTab,
      });
    }
  }
  // Only a changed viewport key consumes the one-shot suppression. A primary-only
  // switch keeps its key and must not suppress the next chromosome focus.
  if (buildMainTrackViewportKey(store.getState()) !== assemblyPageSession.lastTrackViewportKey) {
    assemblyPageSession.suppressNextTrackAutoFocus = true;
  }
  bindAssemblyPage(patchedLayout, store, {
    scope: "main",
    rerender: rerenderAssemblyForDatasetSwitch,
    rerenderAssemblyMainTab,
  });
  return true;
}

function rerenderFinalPathCard(host, store) {
  if (store.localViewRootStore) {
    return rerenderFinalPathCard(getSubviewWorkspaceRuntime(store)?.root || host, store.localViewRootStore);
  }
  cancelDeferredRerender();
  const routeHost = resolveCurrentRouteHost(host);
  if (!routeHost) {
    rerender(host, store);
    return;
  }
  const currentCard = routeHost.querySelector?.(".final-path-card") || null;
  const doc = routeHost.ownerDocument || host?.ownerDocument || globalThis.document;
  if (!currentCard || !doc?.createElement) {
    rerender(host, store);
    return;
  }
  const currentScrollEl = currentCard.querySelector?.("[data-final-path-graph-viewport]")
    || currentCard.querySelector?.(".assembly-final-path-svg-wrap")
    || null;
  const currentScrollLeft = Number(currentScrollEl?.scrollLeft || 0);
  const currentState = store.getState();
  if (currentScrollEl && Number.isFinite(currentScrollLeft)) {
    const nextScrollState = normalizeViewportScrollState({
      viewportKey: buildFinalPathTrackViewportKey(currentState),
      scrollLeft: currentScrollLeft,
    });
    if (!areViewportScrollStatesEqual(currentState.assembly?.finalPathTrackScrollState, nextScrollState)) {
      store.setState({
        ...currentState,
        assembly: {
          ...currentState.assembly,
          finalPathTrackScrollState: nextScrollState,
        },
      });
    }
  }
  const template = doc.createElement("template");
  template.innerHTML = renderAssemblyFinalPathCardImpl(store.getState(), renderTracksDeps);
  const nextCard = template.content.firstElementChild;
  if (!nextCard || !nextCard.matches?.(".final-path-card")) {
    rerender(host, store);
    return;
  }
  currentCard.replaceWith(nextCard);

  const toastTemplate = doc.createElement("template");
  toastTemplate.innerHTML = `<section class="assembly-main-view">${renderAssemblyStatusToastImpl(store.getState(), renderTracksDeps)}</section>`;
  patchAssemblyStatusToast(routeHost, toastTemplate.content);
  bindAssemblyPage(nextCard, store, {
    scope: "final-path",
    rerender: rerenderFinalPathCard,
  });
  return nextCard;
}

function isConnectedToDocument(node, doc) {
  if (!node) {
    return false;
  }
  if (typeof node.isConnected === "boolean") {
    return node.isConnected;
  }
  if (typeof doc?.contains === "function") {
    return doc.contains(node);
  }
  return true;
}

function resolveCurrentRouteHost(host) {
  const windowHost = host?.matches?.("[data-local-view-window]") ? host : host?.closest?.("[data-local-view-window]");
  if (windowHost?.isConnected !== false && windowHost) return windowHost;
  const doc = host?.ownerDocument || globalThis.document;
  const directRouteHost = host?.matches?.("#route-host")
    ? host
    : host?.closest?.("#route-host");
  if (isConnectedToDocument(directRouteHost, doc)) {
    return directRouteHost;
  }
  return doc?.querySelector?.("#route-host") || directRouteHost || host || null;
}

const BATCH_DELETE_PROGRESS_OVERLAY_SELECTOR = "[data-batch-delete-progress-overlay='true']";

function collectBatchDeleteProgressOverlays(routeHost, doc) {
  const roots = [routeHost, doc, globalThis.document].filter(Boolean);
  const overlays = [];
  const seen = new Set();
  for (const root of roots) {
    if (typeof root.querySelectorAll === "function") {
      for (const overlay of root.querySelectorAll(BATCH_DELETE_PROGRESS_OVERLAY_SELECTOR)) {
        if (overlay && !seen.has(overlay)) {
          seen.add(overlay);
          overlays.push(overlay);
        }
      }
      continue;
    }
    const overlay = root.querySelector?.(BATCH_DELETE_PROGRESS_OVERLAY_SELECTOR);
    if (overlay && !seen.has(overlay)) {
      seen.add(overlay);
      overlays.push(overlay);
    }
  }
  return overlays;
}

function removeBatchDeleteProgressOverlays(routeHost, doc) {
  collectBatchDeleteProgressOverlays(routeHost, doc).forEach((overlay) => {
    overlay.remove?.();
  });
}

function rerenderBatchDeleteProgress(host, store) {
  const routeHost = resolveCurrentRouteHost(host);
  if (!routeHost) {
    return;
  }
  const doc = routeHost.ownerDocument || host?.ownerDocument || globalThis.document;
  if (!doc?.createElement) {
    return;
  }
  const currentOverlays = collectBatchDeleteProgressOverlays(routeHost, doc);
  const currentOverlay = currentOverlays[0] || null;
  const nextHtml = renderBatchDeleteProgressModal(store.getState());
  if (!nextHtml) {
    removeBatchDeleteProgressOverlays(routeHost, doc);
    return;
  }
  currentOverlays.slice(1).forEach((overlay) => {
    overlay.remove?.();
  });
  const template = doc.createElement("template");
  template.innerHTML = nextHtml;
  const nextOverlay = template.content.firstElementChild;
  if (!nextOverlay) {
    removeBatchDeleteProgressOverlays(routeHost, doc);
    return;
  }
  if (currentOverlay) {
    currentOverlay.replaceWith(nextOverlay);
    return;
  }
  (routeHost.querySelector?.(".page") || routeHost).appendChild(nextOverlay);
}

function refreshFinalPathLogAfterPrimaryHiddenPatch(host, store) {
  const state = store.getState();
  if (normalizeFinalPathViewMode(state.assembly?.finalPathViewMode) !== "table") {
    return false;
  }
  rerenderAssemblyMainTab(host, store);
  return true;
}

const subviewDragRenderControllers = new WeakMap();
function subviewDragControllerFor(store) {
  let controller = subviewDragRenderControllers.get(store);
  if (!controller) {
    controller = createAssemblySubviewDragController();
    subviewDragRenderControllers.set(store, controller);
  }
  return controller;
}

function createAssemblySubviewDragController() {
  return createSubviewDragRenderController({
  getWidths: (store) => Object.fromEntries(["primary", "subview", "finalPath"].map(role => [role,
    (viewportControllerFor(store)?.getMeasuredTrackViewportPx || getMeasuredTrackViewportPx)(role)])),
  onBind(host, store, card) {
    // Initial viewport normalization may request another render. Keep that
    // render in the background loop; later user events use the usual path.
    let binding = true, retry = false;
    try {
      bindAssemblyPage(card, store, { scope: "subview", rerender(...args) {
        if (binding) retry = true;
        else rerenderSubviewPanel(...args);
      } });
    } finally { binding = false; }
    return !retry;
  },
  async onMounted(host, store, card) {
    if (store.localViewWindowId) getSubviewWorkspaceRuntime(store)?.markRendered(store.localViewWindowId);
    // Only the Main member cards changed; never rebuild its alignment graph.
    await new Promise(resolve => setTimeout(resolve, 0));
    if (card.isConnected !== false && host.querySelector(".assembly-members-panel")) refreshMainMembersForSubview(host, store);
  },
  onFallback: (host, store) => rerenderSubviewPanel(host, store),
  });
}

function renderCommittedSubviewDrag(host, store, preview) {
  const routeHost = store.localViewRootStore
    ? getSubviewWorkspaceRuntime(store)?.windowNode(store.localViewWindowId)
    : resolveCurrentRouteHost(host);
  const pending = routeHost && subviewDragControllerFor(store).start(routeHost, store, preview);
  if (pending) return pending;
  rerenderSubviewPanel(host, store);
}

function rerenderSubviewPanel(host, store, { layoutOnly = false } = {}) {
  subviewDragRenderControllers.get(store)?.cancel();
  const workspace = getSubviewWorkspaceRuntime(store);
  if (!store.localViewRootStore && workspace && store.getState().assembly?.subviewWorkspace) {
    workspace.render();
    return;
  }
  const routeHost = store.localViewRootStore ? workspace?.windowNode(store.localViewWindowId) : resolveCurrentRouteHost(host);
  if (store.localViewRootStore && !store.getState().assembly?.subview?.summary) { workspace?.render(); return; }
  if (store.localViewRootStore && (!routeHost || routeHost.hidden)) return;
  if (!routeHost) {
    rerender(host, store);
    return;
  }
  if (typeof routeHost.querySelector !== "function") {
    rerender(host, store);
    return;
  }
  if (layoutOnly) {
    const layout = patchSubviewPanelDom(routeHost, store, { layoutOnly: true })?.[0];
    if (layout) {
      bindAssemblyPage(layout, store, { scope: "subview", rerender: rerenderSubviewPanel });
      if (store.localViewWindowId) workspace?.markRendered(store.localViewWindowId);
      return;
    }
  }
  const replacedNodes = patchSubviewPanelDom(routeHost, store);
  if (!replacedNodes?.length) {
    const currentPanel = routeHost.querySelector("[data-subview-panel='1']");
    if (!currentPanel) { rerender(host, store); return; }
    currentPanel.outerHTML = renderAssemblySubviewPanelImpl(store.getState(), localRenderDeps(store));
    const nextPanel = routeHost.querySelector("[data-subview-panel='1']");
    if (!nextPanel) { rerender(host, store); return; }
    bindAssemblyPage(nextPanel, store, { scope: "subview", rerender: rerenderSubviewPanel });
  } else {
    const livePanel = routeHost.querySelector("[data-subview-panel='1']");
    if (livePanel) bindAssemblyPage(livePanel, store, {
      scope: "subview", rerender: rerenderSubviewPanel,
    });
  }
  routeHost.querySelector("[data-subview-panel='1']")?.removeAttribute?.("data-subview-render-incomplete");
  if (routeHost.querySelector(".assembly-members-panel")) refreshMainMembersForSubview(routeHost, store);
  workspace?.syncChrome();
  if (store.localViewWindowId) workspace?.markRendered(store.localViewWindowId);
}

export async function __testLoadNewSequencesTabData(
  { workspaceRoot, projectId, limit = 200 },
  loader = listNewSequences,
) {
  const result = await loader({ workspaceRoot, projectId, limit });
  return {
    loading: false,
    error: "",
    items: Array.isArray(result?.items) ? result.items : [],
    loadedProjectId: Number(projectId) || null,
    loadedWorkspacePath: String(workspaceRoot || "").trim(),
  };
}

export function __testShouldReuseNewSequencesCache(currentState, { workspacePath, projectId }) {
  return shouldReuseNewSequencesCache(currentState, { workspacePath, projectId });
}

export function __testResolveCurrentRouteHost(host) {
  return resolveCurrentRouteHost(host);
}

async function loadNewSequencesTab(host, store) {
  const state = store.getState();
  if (!state.session.workspacePath || !state.session.projectId) {
    return;
  }
  const currentState = getNewSequencesState(state.assembly);
  if (shouldReuseNewSequencesCache(currentState, {
    workspacePath: state.session.workspacePath,
    projectId: state.session.projectId,
  })) {
    return;
  }

  store.setState({
    assembly: {
      ...state.assembly,
      newSequences: {
        ...currentState,
        loading: true,
        error: "",
      },
    },
  });
  rerender(host, store);

  try {
    const nextState = await __testLoadNewSequencesTabData({
      workspaceRoot: state.session.workspacePath,
      projectId: state.session.projectId,
    });
    store.setState({
      assembly: {
        ...store.getState().assembly,
        newSequences: nextState,
      },
    });
  } catch (error) {
    const mappedError = mapAssemblyError({ error });
    store.setState({
      assembly: {
        ...store.getState().assembly,
        newSequences: {
          loading: false,
          error: mappedError.userMessage,
          items: [],
          loadedProjectId: Number(state.session.projectId) || null,
          loadedWorkspacePath: String(state.session.workspacePath || "").trim(),
        },
      },
    });
  }
  rerender(host, store);
}

function renderActionFeedback(assembly) {
  const parts = [];
  if (assembly.actionStatus) {
    parts.push(`<p class="muted">${escapeHtml(assembly.actionStatus)}</p>`);
  }
  if (assembly.actionError) {
    parts.push(`<p class="error-text">${escapeHtml(assembly.actionError)}</p>`);
  }
  return parts.join("");
}

function renderNewSequenceRowActions(item, state = { locale: "zh" }) {
  const i18n = getAssemblyI18n(state);
  const assemblySeqId = Number(item?.assemblySeqId || 0);
  if (!assemblySeqId) {
    return `<span class="muted">${escapeHtml(i18n.runtime.noActionsAvailable)}</span>`;
  }
  const seqName = escapeAttr(item?.seqName || "");
  return `
    <div class="inline-input assembly-new-seq-actions">
      <button
        type="button"
        class="button ghost tiny"
        data-new-seq-action="locate-seq"
        data-assembly-seq-id="${assemblySeqId}"
        data-seq-name="${seqName}"
      >
        ${escapeHtml(i18n.runtime.locateCurrentSequence)}
      </button>
    </div>
  `;
}

function isTrackRectOverlap(leftRect, rightRect) {
  return !(
    leftRect.right < rightRect.left ||
    leftRect.left > rightRect.right ||
    leftRect.bottom < rightRect.top ||
    leftRect.top > rightRect.bottom
  );
}

function updateSubviewTrackPairSelection(host, store, selectedEntries) {
  const state = store.getState();
  const currentSubview = getSubviewState(state.assembly);
  if (!currentSubview.summary) return;
  const normalized = resolveFilteredSubviewTrackPairSelectionsFromAssembly({
    ...state.assembly,
    subview: { ...currentSubview, trackPairSelectedCtgs: selectedEntries },
  });
  const current = resolveFilteredSubviewTrackPairSelectionsFromAssembly(state.assembly);
  const nextAssembly = normalized.length ? clearOtherViewSelection(state.assembly, "subview") : state.assembly;
  if (
    nextAssembly === state.assembly && current.length === normalized.length
    && current.every(
      (entry, index) =>
        entry.trackRole === normalized[index]?.trackRole
        && entry.contigId === normalized[index]?.contigId
        && entry.compositionEntityKey === normalized[index]?.compositionEntityKey
        && entry.slot === normalized[index]?.slot,
    )
  ) {
    return;
  }
  store.setState({
    assembly: {
      ...nextAssembly,
      subview: {
        ...currentSubview,
        trackPairSelectedCtgs: normalized,
      },
    },
  });
  rerender(host, store);
}

function shouldSuppressTrackContigClick() {
  return Date.now() <= assemblyPageSession.suppressTrackContigClickUntil;
}

function commitTrackDragOffset(host, store, nextOffset) {
  const state = store.getState();
  const normalizedCurrent = normalizeTrackDragOffsets(state.assembly?.trackDragOffsets);
  const normalizedNext = setTrackDragGroupOffsets(normalizedCurrent, nextOffset);
  if (areTrackDragOffsetsEqual(normalizedCurrent, normalizedNext)) {
    return Promise.resolve(false);
  }
  assemblyPageSession.suppressNextTrackAutoFocus = true;
  return runMainViewLayoutActionImpl(
    host,
    store,
    { action: "drag-ctg", args: nextOffset },
    mainViewLayoutRuntimeDeps,
  );
}

async function rebaseTrackDragOffsetsAfterRestore(
  host,
  store,
  previousAssembly,
  deps = projectAssemblyViewStateRuntimeDeps,
) {
  const state = store.getState();
  const currentOffsets = normalizeTrackDragOffsets(state.assembly?.trackDragOffsets);
  const nextOffsets = rebaseTrackDragOffsetsForStableCtgPositions({
    trackRole: "primary",
    previousCtgs: previousAssembly?.chrCtgs,
    nextCtgs: state.assembly?.chrCtgs,
    trackDragOffsets: currentOffsets,
  });
  if (areTrackDragOffsetsEqual(currentOffsets, nextOffsets)) {
    return;
  }
  store.setState({
    ...state,
    assembly: {
      ...state.assembly,
      trackDragOffsets: nextOffsets,
    },
  });
  await persistProjectAssemblyViewStateFromStore(host, store, deps);
}

function applySubviewTrackDragOffset(host, store, nextOffset, { preview = null } = {}) {
  const state = store.getState();
  if (String(state.assembly?.subview?.summary?.mode || "") === "composition"
    && String(nextOffset?.compositionEntityKey || "").trim()) {
    const composition = getSubviewComposition(state.assembly.subview);
    const member = composition?.members.find(
      (entry) => entry.entityKey === String(nextOffset.compositionEntityKey),
    );
    if (!member) return;
    const dragDeltaBp = Number(nextOffset.dragDeltaBp);
    if (!Number.isFinite(dragDeltaBp)) return;
    const positioned = moveSubviewCompositionDrag(composition, nextOffset);
    if (!positioned.changed) return;
    const nextSubview = applySubviewComposition(state.assembly.subview, positioned.composition);
    const committedComposition = commitSubviewHistoryOperation(state.assembly, {
      nextSubview,
      operation: { kind: "drag-contig", count: nextOffset.targets?.length || 1 },
      stateOrLocale: state,
    });
    if (!committedComposition.changed) return;
    store.setState({ assembly: committedComposition.assembly });
    return renderCommittedSubviewDrag(host, store, preview);
  }
  const normalizedCurrent = normalizeSubviewTrackDragOffsets(state.assembly.subviewTrackDragOffsets);
  const normalizedNext = setSubviewDragGroupOffsets(normalizedCurrent, nextOffset);
  if (areSubviewTrackDragOffsetsEqual(normalizedCurrent, normalizedNext)) {
    return;
  }
  const committed = commitSubviewHistoryOperation(state.assembly, {
    nextSubview: state.assembly.subview,
    nextSubviewTrackDragOffsets: normalizedNext,
    operation: { kind: "drag-contig", count: nextOffset.targets?.length || 1 },
    stateOrLocale: state,
  });
  if (!committed.changed) {
    return;
  }
  store.setState({ assembly: committed.assembly });
  return renderCommittedSubviewDrag(host, store, preview);
}

async function persistProjectAssemblyViewStateFromStore(
  host,
  store,
  deps = projectAssemblyViewStateRuntimeDeps,
) {
  const requestedIdentity = captureProjectViewIdentity(store.getState());
  if (!requestedIdentity || store.isLocalViewAlive?.() === false) {
    return;
  }
  return assemblyPageSession.projectViewMutationCoordinator.enqueue(async (isCurrent) => {
    if (!isCurrent() || store.isLocalViewAlive?.() === false || !matchesProjectViewIdentity(store.getState(), requestedIdentity)) {
      return;
    }
    return persistProjectAssemblyViewStateFromStoreNow(host, store, deps, requestedIdentity);
  });
}

function captureProjectViewIdentity(state) {
  const workspaceRoot = String(state?.session?.workspacePath || "").trim();
  const projectId = Number(state?.session?.projectId || 0);
  if (!workspaceRoot || !Number.isFinite(projectId) || projectId <= 0) {
    return null;
  }
  return { workspaceRoot, projectId: Math.trunc(projectId) };
}

function matchesProjectViewIdentity(state, identity) {
  const current = captureProjectViewIdentity(state);
  return Boolean(
    current
    && identity
    && current.workspaceRoot === identity.workspaceRoot
    && current.projectId === identity.projectId,
  );
}

function runSerializedProjectViewMutation(store, task) {
  const requestedIdentity = captureProjectViewIdentity(store?.getState?.());
  if (!requestedIdentity || typeof task !== "function") {
    return Promise.resolve(false);
  }
  return assemblyPageSession.projectViewMutationCoordinator.enqueue((isCoordinatorCurrent) => {
    const isCurrent = () =>
      isCoordinatorCurrent() && matchesProjectViewIdentity(store.getState(), requestedIdentity);
    if (!isCurrent()) {
      return false;
    }
    return task(isCurrent);
  });
}

async function persistProjectAssemblyViewStateFromStoreNow(
  host,
  store,
  deps,
  requestedIdentity,
) {
  const state = store.getState();
  if (!matchesProjectViewIdentity(state, requestedIdentity)) {
    return;
  }
  try {
    const normalizedFinalPathByChr =
      state.assembly.finalPathByChr &&
      typeof state.assembly.finalPathByChr === "object" &&
      !Array.isArray(state.assembly.finalPathByChr)
        ? state.assembly.finalPathByChr
        : {};
    const selectedChrName = String(state.assembly.selectedChrName || "").trim();
    const hiddenPrimaryCtgIds = Array.isArray(state.assembly.hiddenPrimaryCtgIds)
      ? state.assembly.hiddenPrimaryCtgIds
      : [];
    const hiddenPrimaryCtgIdsByChr = {
      ...normalizeHiddenPrimaryCtgIdsByChr(state.assembly.hiddenPrimaryCtgIdsByChr),
    };
    if (selectedChrName) {
      if (hiddenPrimaryCtgIds.length) {
        hiddenPrimaryCtgIdsByChr[selectedChrName] = hiddenPrimaryCtgIds;
      } else {
        delete hiddenPrimaryCtgIdsByChr[selectedChrName];
      }
    }
    const finalPathByChrWithHidden = (() => {
      if (!selectedChrName || !normalizedFinalPathByChr[selectedChrName]) {
        return normalizedFinalPathByChr;
      }
      const nextEntry = {
        ...normalizedFinalPathByChr[selectedChrName],
      };
      if (hiddenPrimaryCtgIds.length) {
        nextEntry.hiddenPrimaryCtgIds = hiddenPrimaryCtgIds;
      } else {
        delete nextEntry.hiddenPrimaryCtgIds;
      }
      return {
        ...normalizedFinalPathByChr,
        [selectedChrName]: nextEntry,
      };
    })();
    const persistedPrimaryTrackDatasetId = resolvePrimaryTrackDatasetId(
      state.assembly,
      getCurrentProject(state),
    );
    const trackViewToPersist = persistedPrimaryTrackDatasetId !== null
      && state.assembly.primaryTrackDatasetId !== null
      && state.assembly.primaryTrackDatasetId !== undefined
      ? {
          ...(state.assembly.trackView || {}),
          primaryTrackDatasetId: persistedPrimaryTrackDatasetId,
        }
      : state.assembly.trackView;
    await deps.persistProjectAssemblyViewState({
      workspaceRoot: requestedIdentity.workspaceRoot,
      projectId: requestedIdentity.projectId,
      supportDatasetId: normalizeSupportDatasetId(state.assembly.supportDatasetId),
      trackView: trackViewToPersist,
      supportDsCtgLenRulesByChr:
        state.assembly.supportDsCtgLenRulesByChr
        && typeof state.assembly.supportDsCtgLenRulesByChr === "object"
        && !Array.isArray(state.assembly.supportDsCtgLenRulesByChr)
          ? state.assembly.supportDsCtgLenRulesByChr
          : {},
      supportMirroredCtgs: Array.isArray(state.assembly.supportMirroredCtgs)
        ? state.assembly.supportMirroredCtgs
        : [],
      hiddenPrimaryCtgIds,
      hiddenPrimaryCtgIdsByChr,
      trackDragOffsets: Array.isArray(state.assembly.trackDragOffsets)
        ? state.assembly.trackDragOffsets
        : [],
      subviewTrackDragOffsets: Array.isArray(state.assembly.subviewTrackDragOffsets)
        ? state.assembly.subviewTrackDragOffsets
        : [],
      subviewAnchorStateByKey:
        state.assembly.subviewAnchorStateByKey
        && typeof state.assembly.subviewAnchorStateByKey === "object"
        && !Array.isArray(state.assembly.subviewAnchorStateByKey)
          ? state.assembly.subviewAnchorStateByKey
          : {},
      subviewHistoryByKey:
        state.assembly.subviewHistoryByKey
        && typeof state.assembly.subviewHistoryByKey === "object"
        && !Array.isArray(state.assembly.subviewHistoryByKey)
          ? state.assembly.subviewHistoryByKey
          : {},
      trackScrollState: normalizeViewportScrollState(state.assembly.trackScrollState),
      subviewTrackScrollState: normalizeViewportScrollState(state.assembly.subviewTrackScrollState),
      finalPathTrackScrollState: normalizeViewportScrollState(state.assembly.finalPathTrackScrollState),
      membersCardCollapsed: state.assembly.membersCardCollapsed === false ? false : true,
      finalPathViewMode: normalizeFinalPathViewMode(state.assembly.finalPathViewMode),
      finalPathByChr: finalPathByChrWithHidden,
      degapProjectState:
        state.assembly.degapProjectState &&
        typeof state.assembly.degapProjectState === "object" &&
        !Array.isArray(state.assembly.degapProjectState)
          ? state.assembly.degapProjectState
          : {},
    });
  } catch (error) {
    if (!matchesProjectViewIdentity(store.getState(), requestedIdentity)) {
      return;
    }
    const mappedError = mapAssemblyError({ error, stateOrLocale: store.getState() });
    store.setState({
      assembly: {
        ...store.getState().assembly,
        actionStatus: "",
        actionError: mappedError.userMessage,
      },
    });
    rerender(host, store);
  }
}

export async function flushAssemblyProjectState(host, store) {
  await assemblyPageSession.projectViewMutationCoordinator.whenIdle();
  await persistAssemblyProjectStateChecked(host, store);
  await flushSubviewTasks(store);
}

async function persistAssemblyProjectStateChecked(host, store) {
  const state = store.getState();
  if (!state.session?.projectId || !state.assembly?.selectedChrName || state.assembly.loading) return;
  const requestedIdentity = captureProjectViewIdentity(state);
  if (!requestedIdentity) return;
  let failure;
  await persistProjectAssemblyViewStateFromStoreNow(host, store, {
    ...projectAssemblyViewStateRuntimeDeps,
    async persistProjectAssemblyViewState(args) {
      try {
        return await projectAssemblyViewStateRuntimeDeps.persistProjectAssemblyViewState(args);
      } catch (error) {
        failure = error;
        throw error;
      }
    },
  }, requestedIdentity);
  if (failure) throw failure;
}

async function persistTrackDragOffsets(host, store, deps = projectAssemblyViewStateRuntimeDeps) {
  return persistProjectAssemblyViewStateFromStore(host, store, deps);
}

async function persistSubviewTrackDragOffsets(host, store, deps = projectAssemblyViewStateRuntimeDeps) {
  return persistProjectAssemblyViewStateFromStore(host, store, deps);
}

async function persistMainTrackViewState(host, store, deps = projectAssemblyViewStateRuntimeDeps) {
  return persistProjectAssemblyViewStateFromStore(host, store, deps);
}

export function __testBindAssemblyContextMenu(host, store) {
  bindAssemblyContextMenuImpl(host, store, contextMenuRuntimeDeps);
}

export function __testBuildAssemblyContextMenuItems(args) {
  const input = args || {};
  return buildAssemblyContextMenuItems({
    ...input,
    actions: buildAssemblyContextMenuActionsImpl(contextMenuRuntimeDeps, input.actions || {}),
  });
}

export function __testResolveAssemblyCtgContextTarget(target) {
  return resolveAssemblyCtgContextTarget(target);
}

export function __testSyncSupportDatasetSelection(store, storage = null) {
  return syncSupportDatasetSelection(store, storage);
}

export async function __testToggleSupportTrackCtgMirror(host, store, payload, options = {}) {
  return toggleSupportTrackCtgMirror(
    host,
    store,
    payload,
    {
      runMainViewLayoutAction: options.runMainViewLayoutAction,
    },
  );
}

export async function __testHandleTrackDeleteHotkey(host, store, event, options = {}) {
  return handleTrackDeleteHotkeyImpl(
    host,
    store,
    event,
    {
      ...trackHotkeyActionDeps,
      deleteSelectedTrackCtgs: options.deleteFn || trackHotkeyActionDeps.deleteSelectedTrackCtgs,
      deleteSelectedSubviewTrackPairCtgs: options.subviewDeleteFn || trackHotkeyActionDeps.deleteSelectedSubviewTrackPairCtgs,
    },
  );
}

export async function __testRunBatchDeleteTrackCtgs(host, store, selectedIds, options = {}) {
  return editorActionRuntimeAdapters.runBatchDeleteTrackCtgs(host, store, selectedIds, options);
}

export async function __testRunBatchRestoreDeletedCtgs(host, store, selectedRecordIds, options = {}) {
  return editorActionRuntimeAdapters.runBatchRestoreDeletedCtgs(host, store, selectedRecordIds, options);
}

export async function __testRestoreSelectedDeletedCtgs(host, store, selectedRecordIds, options = {}) {
  return editorActionRuntimeAdapters.restoreSelectedDeletedCtgs(host, store, selectedRecordIds, options);
}

export function __testCollectMemberChipSelectionResult(regionEl, selectionRect) {
  return collectMemberChipSelectionResultImpl(regionEl, selectionRect);
}

export function __testCreateEditorActionRuntimeAdapters(editorRuntimeDeps, impls = {}) {
  return createEditorActionRuntimeAdapters(editorRuntimeDeps, impls);
}

export function __testResolveAppendToPathFocusPatch(assembly, activePhasedTrackKey) {
  return resolveAppendToPathFocusPatch(assembly, activePhasedTrackKey);
}

export function __testRerenderAssemblyMainTab(host, store, options) {
  return rerenderAssemblyMainTab(host, store, options);
}

export function __testRerenderAssemblyPage(host, store) {
  return rerender(host, store);
}

export function __testRenderAssemblyMainTrackSections(state, options) {
  return renderAssemblyMainTrackSections(state, options);
}

export function __testRenderAssemblyFinalPathCard(state) {
  return renderAssemblyFinalPathCardImpl(state, renderTracksDeps);
}

export function __testRenderAssemblyMainMembersPanel(state) {
  return renderAssemblyMainMembersPanelImpl(state, renderTracksDeps);
}

export function __testRenderAssemblySubviewPanel(state) {
  return renderAssemblySubviewPanelImpl(state, renderTracksDeps);
}

export function __testApplySubviewTrackDragOffset(host, store, offset, options) {
  return applySubviewTrackDragOffset(host, store, offset, options);
}

export function __testRerenderSubviewPanel(host, store, options) {
  return rerenderSubviewPanel(host, store, options);
}

export function __testRerenderBatchDeleteProgress(host, store) {
  return rerenderBatchDeleteProgress(host, store);
}

export function __testCompactFinalPathByDeletedPhasedTrack(finalPathByChr, options) {
  return compactFinalPathByDeletedPhasedTrack(finalPathByChr, options);
}

export function __testSetSelectedPrimaryTrackCtgsHidden(
  host,
  store,
  selectedIds,
  shouldHide,
  options = {},
) {
  return setSelectedPrimaryTrackCtgsHidden(host, store, selectedIds, shouldHide, {
    patchPrimaryHiddenCtgDom: options.patchPrimaryHiddenCtgDom || patchPrimaryHiddenCtgDom,
    refreshFinalPathLogAfterPrimaryHiddenPatch:
      options.refreshFinalPathLogAfterPrimaryHiddenPatch || refreshFinalPathLogAfterPrimaryHiddenPatch,
    persistProjectAssemblyViewState:
      options.persistProjectAssemblyViewState || (async (payload) => payload),
  });
}

export function __testTogglePrimaryTrackCtgHidden(
  host,
  store,
  assemblyCtgId,
  shouldHide,
  options = {},
) {
  return togglePrimaryTrackCtgHidden(host, store, assemblyCtgId, shouldHide, {
    patchPrimaryHiddenCtgDom: options.patchPrimaryHiddenCtgDom || patchPrimaryHiddenCtgDom,
    refreshFinalPathLogAfterPrimaryHiddenPatch:
      options.refreshFinalPathLogAfterPrimaryHiddenPatch || refreshFinalPathLogAfterPrimaryHiddenPatch,
    persistProjectAssemblyViewState:
      options.persistProjectAssemblyViewState || (async (payload) => payload),
  });
}

export function __testBuildSubviewSummaryFromCandidates(args) {
  return buildSubviewSummaryFromCandidates(args);
}

function resolveTrackContigClickAction({
  trackRole,
  contigId,
  phasedTrackId = null,
  phasedTrackItemId = null,
  phasedHaplotypeKey = "",
  ctrlKey = false,
  metaKey = false,
}) {
  const normalizedContigId = normalizeSupportDatasetId(contigId);
  const normalizedTrackRole = String(trackRole || "").trim();
  const normalizedPhasedTrackId = normalizeSupportDatasetId(phasedTrackId);
  const normalizedPhasedTrackItemId = normalizeSupportDatasetId(phasedTrackItemId);
  const normalizedPhasedHaplotypeKey = String(phasedHaplotypeKey || "").trim();
  if (
    normalizedContigId === null ||
    (
      normalizedTrackRole !== "primary"
      && normalizedTrackRole !== "support"
      && normalizedTrackRole !== "ref"
      && normalizedTrackRole !== "phased"
    )
  ) {
    return { type: "noop" };
  }
  if (ctrlKey || metaKey) {
    const action = {
      type: "select-subview-candidate",
      trackRole: normalizedTrackRole,
      contigId: normalizedContigId,
    };
    if (normalizedTrackRole === "phased") {
      if (normalizedPhasedTrackId !== null) {
        action.phasedTrackId = normalizedPhasedTrackId;
      }
      if (normalizedPhasedTrackItemId !== null) {
        action.phasedTrackItemId = normalizedPhasedTrackItemId;
      }
      if (normalizedPhasedHaplotypeKey) {
        action.phasedHaplotypeKey = normalizedPhasedHaplotypeKey;
      }
    }
    return action;
  }
  return { type: "noop" };
}

function promptForRenameCtg(host, store, assemblyCtgId) {
  const state = store.getState();
  const currentCtg = (state.assembly.chrCtgs || []).find(
    (ctg) => Number(ctg.assemblyCtgId) === Number(assemblyCtgId),
  );
  const defaultName = String(currentCtg?.name || "").trim();
  return requestAppPrompt(tAssembly(state, "prompts.renameContig", { assemblyCtgId }), defaultName, { locale: state.locale });
}

function promptForDeleteShorterThanLength(host, store, defaultValue = 100000) {
  const state = store.getState();
  return requestAssemblyPrompt(
    host,
    store,
    tAssembly(state, "prompts.deleteShorterThanLength"),
    String(defaultValue),
  );
}

function buildRenameCtgActionArgs(assemblyCtgId, rawName) {
  const normalizedAssemblyCtgId = normalizeSupportDatasetId(assemblyCtgId);
  const newName = String(rawName || "").trim();
  if (normalizedAssemblyCtgId === null || !newName) {
    return null;
  }
  return {
    assemblyCtgId: normalizedAssemblyCtgId,
    newName,
  };
}

export async function __testApplySupportDatasetSelection(store, rawSupportDatasetId, options = {}) {
  return applySupportDatasetSelection(null, store, rawSupportDatasetId, {
    loadSupportChrCtgs: options.loadSupportChrCtgs,
    persistProjectAssemblyViewState: options.persistProjectAssemblyViewState || (async () => ({})),
    rerenderView: options.rerenderView || (() => {}),
  });
}

export function __testBindTrackScrollSync(host, store, deps = {}) {
  return bindTrackScrollSync(host, store, deps);
}

export function __testResetMeasuredTrackViewportWidths(nextWidths = null) {
  return resetAssemblyPageSession(nextWidths);
}

function pickSelectedMember(assembly) {
  if (assembly.ctgDetailLoading || assembly.ctgDetailError) return null;
  const members = assembly.ctgDetail?.members || [];
  if (!members.length) {
    return null;
  }
  return (
    members.find((member) => member.assemblySeqId === assembly.selectedMemberSeqId) || members[0]
  );
}

function findMemberBySeqId(assembly, assemblySeqId) {
  const members = assembly?.ctgDetail?.members || [];
  const normalizedSeqId = normalizeSupportDatasetId(assemblySeqId);
  if (!normalizedSeqId) {
    return null;
  }
  return members.find((member) => Number(member.assemblySeqId) === normalizedSeqId) || null;
}

function getSubviewState(assembly) {
  return getSubviewStateImpl(assembly);
}

function buildClearedSubviewState(assembly) {
  return {
    ...getSubviewStateImpl(assembly),
    selectedAContigId: null,
    selectedARole: "",
    selectedBContigId: null,
    selectedBRole: "",
    selectedTrackSelections: [],
    selectedTrackARole: "",
    selectedTrackBRole: "",
    selectedTrackBSource: "",
    selectedTrackBDatasetId: null,
    selectedTrackBIsMirror: false,
    trackPairHiddenCtgs: [],
    trackPairSelectedCtgs: [],
    message: "",
    error: "",
    summary: null,
  };
}

function normalizeSubviewMode() {
  return "2-contig";
}

function buildPrimaryCtgIdSet(assembly) {
  return new Set(
    (Array.isArray(assembly?.chrCtgs) ? assembly.chrCtgs : [])
      .map((ctg) => normalizeSupportDatasetId(ctg?.assemblyCtgId))
      .filter((ctgId) => ctgId !== null),
  );
}

function buildPhasedCtgIdSet(assembly) {
  return new Set(
    (Array.isArray(assembly?.phasedChrTracks) ? assembly.phasedChrTracks : [])
      .flatMap((track) => (Array.isArray(track?.items) ? track.items : []))
      .map((item) => normalizeSupportDatasetId(item?.assemblyCtgId))
      .filter((ctgId) => ctgId !== null),
  );
}

function canEditTrackCtg(ctgContext, assembly) {
  const ctgId = normalizeSupportDatasetId(ctgContext?.assemblyCtgId);
  if (!ctgId) {
    return false;
  }
  const trackRole = String(ctgContext?.trackRole || "").trim();
  if (trackRole === "primary" || trackRole === "") {
    return buildPrimaryCtgIdSet(assembly).has(ctgId);
  }
  if (trackRole === "support") {
    return (Array.isArray(assembly?.supportChrCtgs) ? assembly.supportChrCtgs : []).some(
      (ctg) => normalizeSupportDatasetId(ctg?.assemblyCtgId) === ctgId,
    );
  }
  if (trackRole === "phased") {
    return buildPhasedCtgIdSet(assembly).has(ctgId);
  }
  return false;
}

function buildActionAuditDetail(action, args, changed) {
  const argText = JSON.stringify(args || {});
  if (changed === null) {
    return `${action} args=${argText}`;
  }
  return `${action} changed=${changed ? "true" : "false"} args=${argText}`;
}

function appendAuditLog(store, { category, action, detail }) {
  const snapshot = store.getState();
  if (snapshot.session.workspacePath && snapshot.session.projectId) {
    void appendEditAuditLog({
      workspaceRoot: snapshot.session.workspacePath,
      projectId: snapshot.session.projectId,
      category,
      action,
      detail,
    });
  }
}

function bindAssemblyActionFeedbackDismiss(host, store, options = {}) {
  // Local section replacements share one timer owner with the route host.
  const root = store.localViewRootStore ? getSubviewWorkspaceRuntime(store)?.root : resolveCurrentRouteHost(host);
  const binding = ensureAssemblyActionFeedbackDismissBinding(root || host, options);
  binding.store = store.localViewRootStore || store;
  const signature = getAssemblyActionFeedbackSignature(store.getState().assembly);
  binding.coordinator.onFeedbackChange(signature);
}

function ensureAssemblyActionFeedbackDismissBinding(host, options = {}) {
  if (host[ASSEMBLY_ACTION_FEEDBACK_DISMISS]) {
    if (typeof options.rerender === "function") {
      host[ASSEMBLY_ACTION_FEEDBACK_DISMISS].rerender = options.rerender;
    }
    return host[ASSEMBLY_ACTION_FEEDBACK_DISMISS];
  }
  const timerApi = resolveTimerApi();
  const binding = {
    store: null,
    coordinator: null,
    rerender: typeof options.rerender === "function" ? options.rerender : rerender,
  };
  binding.coordinator = createActionFeedbackDismissCoordinator({
    setTimeoutFn: timerApi.setTimeout.bind(timerApi),
    clearTimeoutFn: timerApi.clearTimeout.bind(timerApi),
    autoDismissMs: ACTION_FEEDBACK_AUTO_DISMISS_MS,
    pointerDismissMs: ACTION_FEEDBACK_POINTER_DISMISS_MS,
    onDismiss: (signature) => {
      if (!binding.store) {
        return;
      }
      clearAssemblyActionFeedback(host, binding.store, binding.rerender, signature);
    },
  });
  if (typeof host?.addEventListener !== "function") {
    host[ASSEMBLY_ACTION_FEEDBACK_DISMISS] = binding;
    return binding;
  }
  host.addEventListener(
    "pointermove",
    () => {
      if (!binding.store) {
        return;
      }
      const signature = getAssemblyActionFeedbackSignature(binding.store.getState().assembly);
      if (!signature) {
        return;
      }
      binding.coordinator.onPointerMove(signature);
    },
    true,
  );
  host[ASSEMBLY_ACTION_FEEDBACK_DISMISS] = binding;
  return binding;
}

function resolveTimerApi() {
  if (
    typeof window !== "undefined" &&
    typeof window.setTimeout === "function" &&
    typeof window.clearTimeout === "function"
  ) {
    return window;
  }
  return globalThis;
}

function clearAssemblyActionFeedback(host, store, rerenderImpl = rerender, expectedSignature = "") {
  const currentAssembly = store.getState().assembly;
  if (expectedSignature && getAssemblyActionFeedbackSignature(currentAssembly) !== expectedSignature) {
    return;
  }
  if (!currentAssembly.actionStatus && !currentAssembly.actionError) {
    return;
  }
  store.setState({
    assembly: {
      ...currentAssembly,
      actionStatus: "",
      actionError: "",
    },
  });
  const toast = resolveCurrentRouteHost(host)?.querySelector?.(".assembly-status-toast-wrap");
  if (toast?.remove) {
    // Dismissing feedback must not replace a graph with an in-flight preview.
    toast.remove();
  }
  // No mounted toast means there is nothing to repaint. A second timer must
  // not redraw the source view after an Add to Final Path shortcut.
}

function createActionFeedbackDismissCoordinator({
  setTimeoutFn,
  clearTimeoutFn,
  autoDismissMs = ACTION_FEEDBACK_AUTO_DISMISS_MS,
  pointerDismissMs = ACTION_FEEDBACK_POINTER_DISMISS_MS,
  onDismiss,
} = {}) {
  const timerApi = resolveTimerApi();
  const scheduleTimeout =
    typeof setTimeoutFn === "function" ? setTimeoutFn : timerApi.setTimeout.bind(timerApi);
  const cancelTimeout =
    typeof clearTimeoutFn === "function" ? clearTimeoutFn : timerApi.clearTimeout.bind(timerApi);

  let currentSignature = "";
  let autoDismissTimer = null;
  let pointerDismissTimer = null;

  const clearAutoDismissTimer = () => {
    if (autoDismissTimer === null) {
      return;
    }
    cancelTimeout(autoDismissTimer);
    autoDismissTimer = null;
  };
  const clearPointerDismissTimer = () => {
    if (pointerDismissTimer === null) {
      return;
    }
    cancelTimeout(pointerDismissTimer);
    pointerDismissTimer = null;
  };
  const clearTimers = () => {
    clearAutoDismissTimer();
    clearPointerDismissTimer();
  };
  const dismiss = () => {
    const dismissedSignature = currentSignature;
    currentSignature = "";
    clearTimers();
    onDismiss?.(dismissedSignature);
  };

  return {
    onFeedbackChange(signature) {
      const normalizedSignature = String(signature || "");
      if (!normalizedSignature) {
        currentSignature = "";
        clearTimers();
        return;
      }
      if (normalizedSignature === currentSignature) {
        return;
      }
      currentSignature = normalizedSignature;
      clearTimers();
      autoDismissTimer = scheduleTimeout(() => {
        autoDismissTimer = null;
        dismiss();
      }, autoDismissMs);
    },
    onPointerMove(signature) {
      const normalizedSignature = String(signature || "");
      if (!normalizedSignature) {
        return;
      }
      currentSignature = normalizedSignature;
      clearPointerDismissTimer();
      pointerDismissTimer = scheduleTimeout(() => {
        pointerDismissTimer = null;
        dismiss();
      }, pointerDismissMs);
    },
    dispose() {
      currentSignature = "";
      clearTimers();
    },
  };
}

// Compatibility coordinator for standalone callers; production tooltips are
// document-owned. No dwell timer remains, including for legacy band callers.
function createSubviewBandTooltipCoordinator({ onShow, onMove, onHide } = {}) {
  let active = null;
  const hide = () => { if (active) { active = null; onHide?.(); } };
  return {
    enter(context) { hide(); if (context?.token) { active = context.token; onShow?.(context); } },
    move(context) { if (active === context?.token) onMove?.(context); },
    leave(token) { if (active === token) hide(); },
    hide, dispose: hide,
  };
}

function getAssemblyActionFeedbackSignature(assembly) {
  const actionStatus = String(assembly?.actionStatus || "").trim();
  const actionError = String(assembly?.actionError || "").trim();
  if (!actionStatus && !actionError) {
    return "";
  }
  return `${actionStatus}\u0000${actionError}`;
}

function setAssemblyActionFeedback(host, store, { actionStatus = "", actionError = "" }) {
  store.setState({
    assembly: {
      ...store.getState().assembly,
      actionError,
      actionStatus,
    },
  });
  rerender(host, store);
}

function setAssemblyActionFeedbackInMainTab(host, store, { actionStatus = "", actionError = "" }) {
  store.setState({
    assembly: {
      ...store.getState().assembly,
      actionError,
      actionStatus,
    },
  });
  rerenderAssemblyMainTab(host, store);
}

export function __testCreateActionFeedbackDismissCoordinator(options) {
  return createActionFeedbackDismissCoordinator(options);
}

export function __testClearAssemblyActionFeedback(host, store, rerenderImpl, signature) {
  return clearAssemblyActionFeedback(host, store, rerenderImpl, signature);
}

export function __testCreateTrackViewportResizeCoordinator(options) {
  return createTrackViewportResizeCoordinator(options);
}

export function __testCreateSubviewBandTooltipCoordinator(options) {
  return createSubviewBandTooltipCoordinator(options);
}

export function __testCreatePhasedChrTrack(host, store) {
  return createPhasedChrTrack(host, store);
}

export function __testRemovePhasedTrackItem(host, store, payload) {
  return removePhasedTrackItem(host, store, payload);
}

export function __testInheritPrimaryTrackDragOffsetForPhasedItem(store, payload) {
  return inheritPrimaryTrackDragOffsetForPhasedItem(store, payload);
}

export function __testCancelSubviewPairwiseEvidence(host, store, options = {}) {
  return cancelSubviewPairwiseEvidence(host, store, options);
}

export function __testToggleSubviewContigFlip(host, store, payload, options = {}) {
  return toggleSubviewContigFlip(host, store, payload, options);
}

export function __testGetAssemblyActionFeedbackSignature(assembly) {
  return getAssemblyActionFeedbackSignature(assembly);
}

function displayNullable(value) {
  if (value === null || value === undefined) {
    return "NULL";
  }
  return String(value);
}

function getSortedContigListItems(items) {
  return [...(Array.isArray(items) ? items : [])].sort((left, right) => {
    const leftStart = normalizeSortableAnchor(left.anchorStart);
    const rightStart = normalizeSortableAnchor(right.anchorStart);
    if (leftStart !== rightStart) {
      return leftStart - rightStart;
    }
    return Number(left.assemblyCtgId || 0) - Number(right.assemblyCtgId || 0);
  });
}

function buildAssemblyStats(assembly, i18n) {
  const placedCtgCount = (assembly.chromosomes || []).reduce(
    (sum, chr) => sum + Number(chr.ctgCount || 0),
    0,
  );
  const placedBp = (assembly.chromosomes || []).reduce(
    (sum, chr) => sum + Number(chr.placedBp || 0),
    0,
  );
  const selectedCtg = assembly.chrCtgs?.find(ctg => ctg.assemblyCtgId === assembly.selectedCtgId)?.name || assembly.ctgDetail?.name || "-";
  return [
    { label: i18n.statsLabels.referenceGenomeId, value: displayNullable(assembly.referenceGenomeId || "-") },
    { label: i18n.statsLabels.chrCount, value: String((assembly.chromosomes || []).length) },
    { label: i18n.statsLabels.placedCtgCount, value: String(placedCtgCount) },
    { label: i18n.statsLabels.unplacedCtgCount, value: String(Number(assembly.unplacedCtgCount || 0)) },
    { label: i18n.statsLabels.placedBp, value: formatBp(placedBp) },
    { label: i18n.statsLabels.unplacedBp, value: formatBp(assembly.unplacedBp || 0) },
    { label: i18n.statsLabels.currentChr, value: String(assembly.selectedChrName || "-") },
    { label: i18n.statsLabels.currentCtg, value: String(selectedCtg) },
  ];
}

function getNewSequencesState(assembly) {
  return {
    loading: Boolean(assembly.newSequences?.loading),
    error: String(assembly.newSequences?.error || ""),
    items: Array.isArray(assembly.newSequences?.items) ? assembly.newSequences.items : [],
    loadedProjectId: assembly.newSequences?.loadedProjectId ?? null,
    loadedWorkspacePath: String(assembly.newSequences?.loadedWorkspacePath || "").trim(),
  };
}

function shouldReuseNewSequencesCache(currentState, { workspacePath, projectId }) {
  return (
    !currentState.error &&
    currentState.items.length > 0 &&
    Number(currentState.loadedProjectId) === Number(projectId) &&
    String(currentState.loadedWorkspacePath || "").trim() === String(workspacePath || "").trim()
  );
}

function normalizeSortableAnchor(value) {
  const parsed = Number(value);
  return Number.isFinite(parsed) && parsed >= 0 ? parsed : Number.MAX_SAFE_INTEGER;
}

function formatAnchorStart(value) {
  const parsed = Number(value);
  return Number.isFinite(parsed) && parsed >= 0 ? `${parsed.toLocaleString("en-US")} bp` : "-";
}

function formatBp(value) {
  const number = Number(value || 0);
  return `${number.toLocaleString("en-US")} bp`;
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

async function undoAssemblyContigSplit(host, store, options) {
  const state = store.getState();
  if (state.assembly?.mainViewHistory?.inFlight || state.assembly?.loading) return false;
  const labels = splitCopy[state.locale === "en" ? "en" : "zh"];
  const current = resolveContigUnsplitModel(state.assembly, options.assemblyCtgId)?.[options.side];
  if (!current || Object.keys(current).some((key) => current[key] !== options[key])) {
    setAssemblyActionFeedback(host, store, { actionError: labels.stale }); return false;
  }
  return commitAssemblyContigSplit(host, store, "undo-contig-split", options, labels.undoDone);
}

function resolveAssemblyContigDatasetSlot(state, target = {}) {
  const currentProject = getCurrentProject(state);
  const assembly = state?.assembly || {};
  const catalog = createDatasetColorCatalog({
    primaryDatasetId: currentProject?.primaryDatasetId,
    supportDatasetIds: currentProject?.supportDatasetIds || [],
    datasets: state?.initializer?.datasets || [],
    primaryCtgs: assembly.chrCtgs || [],
    supportCtgs: assembly.supportChrCtgs || [],
    supportMirroredCtgs: assembly.supportMirroredCtgs || [],
  });
  return catalog.resolve(target, {
    datasetId: target.datasetId,
    datasetName: target.datasetName,
    role: target.role,
  });
}

async function openAssemblyManualContigSplit(host, store, { assemblyCtgId }) {
  const state = store.getState();
  if (state.assembly?.mainViewHistory?.inFlight || state.assembly?.loading || state.assembly?.sourceEditingReloadRequired) return false;
  const model = resolveContigSplitModel(state.assembly, assemblyCtgId);
  if (!model) return false;
  const resolvedColor = resolveAssemblyContigDatasetSlot(state, { assemblyCtgId, role: "primary" });
  const isCurrent = () => {
    const latest = store.getState(), live = resolveContigSplitModel(latest.assembly, assemblyCtgId);
    return latest.session.workspacePath === state.session.workspacePath && latest.session.projectId === state.session.projectId
      && latest.assembly.selectedChrName === model.chrName && live?.sourceStart === model.sourceStart
      && live?.sourceEnd === model.sourceEnd && live?.orient === model.orient
      && !latest.assembly?.loading && !latest.assembly?.sourceEditingReloadRequired && !latest.assembly?.mainViewHistory?.inFlight;
  };
  return openManualContigSplit(host, { ...model, colorRole: resolvedColor.role, datasetSlot: resolvedColor.slot }, { locale: state.locale, isCurrent,
    commit: async (args) => {
      if (!isCurrent()) throw new Error(splitCopy[state.locale === "en" ? "en" : "zh"].stale);
      const result = await commitAssemblyContigSplit(host, store, "split-manual-contig", args);
      if (!result) throw new Error(store.getState().assembly.actionError || splitCopy[state.locale === "en" ? "en" : "zh"].stale);
      return result;
    },
  });
}

async function toggleMainAlignmentAnchor(host, store, context) {
  const state = store.getState();
  if (state.assembly?.mainViewHistory?.inFlight || state.assembly?.loading || state.assembly?.sourceEditingReloadRequired) return false;
  const assembly = toggleMainAlignmentAnchorState(state.assembly, context);
  if (!assembly) return false;
  store.setState({ assembly });
  patchMainAlignmentAnchors(host, assembly, { readDenseBands: readMainTrackBandRecords });
  patchMainAnchorFragments(host, assembly, escapeHtml);
  persistProjectAssemblyViewStateFromStore(host, store);
  return true;
}

async function splitAssemblyContigAtAnchor(host, store, anchor) {
  const state = store.getState();
  if (state.assembly?.mainViewHistory?.inFlight || state.assembly?.loading || state.assembly?.sourceEditingReloadRequired) return false;
  if (!isCurrentContigSplitAnchor(state.assembly, anchor)) {
    setAssemblyActionFeedback(host, store, { actionError: splitCopy[state.locale === "en" ? "en" : "zh"].stale });
    return false;
  }
  return commitAssemblyContigSplit(host, store, "edit-local-fragment", { action: "split", cuts: [anchor.cutAfter],
    sourceStart: anchor.sourceStart, sourceEnd: anchor.sourceEnd,
    targets: [{ assemblyCtgId: anchor.assemblyCtgId, sourceStart: anchor.sourceStart, sourceEnd: anchor.sourceEnd, orient: anchor.orient }] });
}

async function openAssemblyContigChrAlignments(host,store,context) {
  const {assemblyCtgId}=context;
  const state=store.getState();
  if(state.assembly?.mainViewHistory?.inFlight || state.assembly?.loading) return false;
  const model=resolveContigChrAlignmentModel(state.assembly,context);if(!model)return false;
  const sourceId=model.sourceSeqId;
  const labels=chrAlignmentCopy[state.locale==="en"?"en":"zh"];
  const payload={workspaceRoot:state.session.workspacePath,projectId:state.session.projectId,
    args:{assemblyCtgId,minAlignmentLength:model.minAlignmentLength,minIdentityPct:model.minIdentityPct}};
  const isCurrent=()=>{
    const latest=store.getState(),live=resolveContigChrAlignmentModel(latest.assembly,context);
    const liveId=live?.sourceSeqId;
    return latest.session.workspacePath===payload.workspaceRoot && latest.session.projectId===payload.projectId
      && latest.assembly.selectedChrName===model.chrName && live?.sourceStart===model.sourceStart
      && live?.sourceEnd===model.sourceEnd && live?.orient===model.orient && liveId===sourceId
      && live?.sourceChrName===model.sourceChrName;
  };
  const resolvedColor = resolveAssemblyContigDatasetSlot(state, {
    assemblyCtgId,
    datasetId: model.datasetId,
    datasetName: model.datasetName,
    role: model.colorRole,
  });
  return openContigChrAlignments(host,{locale:state.locale,sourceRole:model.colorRole,datasetSlot:resolvedColor.slot,isCurrent,
    load:async()=>{
      const result=await getContigChrAlignments(payload),source=result.source;
      if(!isCurrent() || (source.assignedChrName || "unplaced")!==model.sourceChrName || source.sourceStart!==model.sourceStart
        || source.sourceEnd!==model.sourceEnd || source.orient!==model.orient
        || sourceId && Number(source.sourceSeqId)!==Number(sourceId)) throw new Error(labels.stale);
      return result;
    },
    add:async (args,{showExisting}={})=>{
      if(!isCurrent())throw new Error(labels.stale);
      const result=await commitAssemblyContigSplit(host,store,"add-contig-to-chr",{...args,
        minAlignmentLength:model.minAlignmentLength,minIdentityPct:model.minIdentityPct},showExisting?labels.shown:labels.done);
      if(!result)throw new Error(store.getState().assembly.actionError || labels.failed);
      return result;
    },
    locate:async item=>{
      if(!isCurrent())throw new Error(labels.stale);
      await flushAssemblyProjectState(host,store);
      if(!isCurrent())throw new Error(labels.stale);
      await selectChromosome(host,store,item.chrName);
      const latest=store.getState();
      if(latest.session.workspacePath!==payload.workspaceRoot || latest.session.projectId!==payload.projectId
        || latest.assembly.selectedChrName!==item.chrName || ![...(latest.assembly.chrCtgs || []),...(latest.assembly.supportChrCtgs || [])].some(c=>Number(c.assemblyCtgId)===Number(item.existingCtgId))) throw new Error(labels.stale);
      await selectCtg(host,store,item.existingCtgId,{focusMode:"center"});
    },
  });
}
