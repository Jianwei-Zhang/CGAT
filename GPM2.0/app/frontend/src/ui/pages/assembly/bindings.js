import { bindFinalPathDenseHitRuntime } from "./final-path-dense-hit-runtime.js";
import { getNativeSubviewManager } from "./subview-native-windows.js";
import { syncToolbarControlWidth } from "./toolbar-control-sizing.js";
import { bindAssemblyScopePopovers } from "./scope-popover-runtime.js";
import { bindFinalPathSelection } from "./final-path-selection-runtime.js";
import { bindFinalPathTooltips } from "./final-path-tooltip-runtime.js";
import { FLOATING_MENU_CLOSE_DELAY_MS } from "../floating-menu-runtime.js";
import { bindSupportDatasetPicker, clearPersistedTrackPickerOpen } from "./support-dataset-picker-runtime.js";
import { bindAssemblyViewNavigation } from "./view-navigation-runtime.js";
import { normalizeNonNegativeInt, normalizePositiveInt, normalizeTrackPrefInputValue, resolveTrackPrefs } from "./track-prefs.js";
import { bindTrackNumberInput as bindTrackNumberInputRuntime } from "./track-number-input-runtime.js";
import { normalizeDeletedCtgRecordIds, normalizeSupportDatasetId } from "./selection-state.js";
import {
  isSingleFullChrSupportDsCtgLenRule,
  normalizeSupportDsCtgLenRules,
  normalizeSupportDsCtgLenRulesByChr,
} from "./support-ds-ctg-len-rules.js";
import { bindFinalPathCardDrag } from "./final-path-card-drag-runtime.js";
import { bindFinalPathExport } from "./final-path-export-runtime.js";
import { bindFinalPathGraphDrag } from "./final-path-graph-drag-runtime.js";
import { resolveFinalPathReferenceEligibility } from "./final-path-reference.js";
import { ensureFinalPathReferenceEvidence } from "./final-path-reference-runtime.js";
import { normalizeFinalPathViewMode } from "./final-path-state.js";
import {
  buildFinalPathTrackViewportKey,
  normalizeViewportScrollState,
} from "./scroll-position-state.js";
import { shouldRefetchSubviewPairwiseEvidence } from "./subview-pairwise-evidence-state.js";
import { buildSubviewAnchorStateKey, createOffsetSubviewManualAnchor } from "./subview-anchor-state.js";
import {
  resolveGrtResultContext,
  setGrtResultDisplayEnabled,
  setGrtResultLayerEnabled,
} from "./grt-result-state.js";
import { assemblyPageSession } from "./page-session.js";
import { ALIGNMENT_TOOLBAR_SELECTOR, bindMainTrackToolbarPopups } from "./main-track-toolbar-runtime.js";
import { bindMainTrackTitleLayout } from "./main-track-title-layout-runtime.js";
import { placeAnchoredPanel, clearAnchoredPanelPlacement } from "./anchored-panel-placement.js";
import { bindMarkerDisplayMenus } from "./marker-display-menu-runtime.js";
import { updateSubviewCompositionViewport } from "./subview-history-state.js";
import { resolveSubviewCompositionScaleViewport } from "./subview-composition-layout.js";
import { getSubviewComposition } from "./subview-composition-state.js";

const ASSEMBLY_TRACK_COMBO_BOUND = Symbol("assemblyTrackComboBound");
const DATASET_SELECT_BOUND = Symbol("datasetSelectBound");
const MARKER_VISIBILITY_BOUND = Symbol("markerVisibilityBound");
const FINAL_PATH_REF_TOGGLE_BOUND = Symbol("finalPathRefToggleBound");
const FINAL_PATH_REF_RETRY_BOUND = Symbol("finalPathRefRetryBound");
const TRACK_LABEL_BOUND = Symbol("trackLabelBound");
const REQUIRED_BINDING_DEPS = [
  "appendFinalPathRow",
  "applySupportDatasetSelection",
  "bindBandCanvasRuntime",
  "cancelSubviewPairwiseEvidence",
  "bindAssemblyActionFeedbackDismiss",
  "bindAssemblyContextMenu",
  "bindCtgActions",
  "bindDeletedMemberChipBoxSelection",
  "bindSeqActions",
  "bindStickyCtgLabels",
  "bindSubviewBandTooltips",
  "bindSubviewTrackContigDrag",
  "bindTrackBoxSelection",
  "bindTrackContigDrag",
  "bindTrackScrollSync",
  "bindTrackSelectionHotkeys",
  "bindTrackViewportResize",
  "handleNewSequenceRowAction",
  "handleSubviewCandidateRemoval",
  "handleSubviewClear",
  "handleSubviewHistoryReset",
  "handleSubviewHistoryRestoreRollback",
  "handleSubviewHistoryRollback",
  "handleSubviewSwapTrackOrder",
  "handleSubviewTrackSelectionRemoval",
  "handleTrackSubviewCandidateSelection",
  "handleTrackSubviewTrackSelection",
  "loadAssemblyView",
  "loadNewSequencesTab",
  "markNextTrackAutoFocusSuppressed",
  "persistMainTrackViewState",
  "rememberTrackViewportAnchor",
  "normalizeTrackFocusMode",
  "rerender",
  "resolveTrackContigClickAction",
  "removeFinalPathRow",
  "runCtgSearch",
  "selectChromosome",
  "selectCtg",
  "setAssemblyActionFeedback",
  "shouldSuppressTrackContigClick",
  "syncSupportDatasetSelection",
  "togglePrimaryTrackSelection",
  "moveFinalPathRow",
  "updateFinalPathRow",
  "updateDeletedCtgSelection",
];

function assertAssemblyBindingDeps(deps) {
  const missingDeps = REQUIRED_BINDING_DEPS.filter((key) => typeof deps?.[key] !== "function");
  if (!missingDeps.length) {
    return;
  }
  throw new TypeError(`Missing assembly binding deps: ${missingDeps.join(", ")}`);
}

function captureFinalPathTrackScrollState(host, nextState) {
  const finalPathScrollEl =
    host?.querySelector?.("[data-final-path-graph-viewport]")
    || host?.querySelector?.(".assembly-final-path-svg-wrap");
  if (!finalPathScrollEl) {
    return normalizeViewportScrollState(nextState?.assembly?.finalPathTrackScrollState);
  }
  return normalizeViewportScrollState({
    viewportKey: buildFinalPathTrackViewportKey(nextState),
    scrollLeft: Number(finalPathScrollEl.scrollLeft || 0),
  });
}

function setTrackComboOpenState(comboNode, isOpen) {
  if (!comboNode) {
    return;
  }
  const input = comboNode.querySelector(".assembly-track-combo-input");
  const toggle = comboNode.querySelector("[data-track-combo-toggle]");
  const menu = comboNode.querySelector(".assembly-track-combo-menu");
  comboNode.classList.toggle("is-open", isOpen);
  input?.setAttribute("aria-expanded", isOpen ? "true" : "false");
  toggle?.setAttribute("aria-expanded", isOpen ? "true" : "false");
  if (menu) {
    menu.classList.toggle("is-hidden", !isOpen);
    if (isOpen) {
      syncTrackComboMenuPlacement(comboNode);
    } else {
      if (comboNode.classList?.contains?.("is-track-picker")) {
        clearPersistedTrackPickerOpen(
          comboNode.ownerDocument || globalThis.document,
          comboNode.dataset?.trackComboField || comboNode.getAttribute?.("data-track-combo-field") || "",
        );
      }
      if (comboNode.closest?.(ALIGNMENT_TOOLBAR_SELECTOR)) clearAnchoredPanelPlacement(menu);
      menu.style.top = "";
      menu.style.bottom = "";
      menu.style.maxHeight = "";
      menu.style.overflowY = "";
    }
  }
}

function syncTrackComboMenuPlacement(comboNode) {
  if (!comboNode || typeof comboNode.getBoundingClientRect !== "function") {
    return;
  }
  const menu = comboNode.querySelector(".assembly-track-combo-menu");
  if (!menu || typeof menu.getBoundingClientRect !== "function") {
    return;
  }
  if (comboNode.closest?.(ALIGNMENT_TOOLBAR_SELECTOR) && placeAnchoredPanel(comboNode, menu, { matchAnchorWidth: false })) return;
  const viewportHeight =
    Number(comboNode.ownerDocument?.defaultView?.innerHeight || globalThis.window?.innerHeight)
    || Number(comboNode.ownerDocument?.documentElement?.clientHeight || globalThis.document?.documentElement?.clientHeight)
    || 0;
  if (!Number.isFinite(viewportHeight) || viewportHeight <= 0) {
    return;
  }
  const comboRect = comboNode.getBoundingClientRect();
  const menuRect = menu.getBoundingClientRect();
  const offset = 2;
  const margin = 8;
  const spaceBelow = Math.max(0, viewportHeight - Number(comboRect?.bottom || 0) - offset - margin);
  const spaceAbove = Math.max(0, Number(comboRect?.top || 0) - offset - margin);
  const menuHeight = Math.max(0, Number(menuRect?.height || menu.scrollHeight || 0));
  const shouldOpenUpward = menuHeight > spaceBelow && spaceAbove > spaceBelow;
  if (shouldOpenUpward) {
    menu.style.top = "auto";
    menu.style.bottom = "calc(100% + 2px)";
    menu.style.maxHeight = `${spaceAbove}px`;
  } else {
    menu.style.top = "calc(100% + 2px)";
    menu.style.bottom = "auto";
    menu.style.maxHeight = `${spaceBelow}px`;
  }
  menu.style.overflowY = "auto";
}

function closeTrackComboMenus(host, keepNode = null) {
  host.querySelectorAll?.("[data-track-combo-field]")?.forEach((comboNode) => {
    if (keepNode && comboNode === keepNode) {
      return;
    }
    setTrackComboOpenState(comboNode, false);
  });
}

function resolveLiveFinalPathBindingRoot(host) {
  if (host?.isConnected !== false) {
    return host;
  }
  const doc = host?.ownerDocument || globalThis.document;
  return doc?.querySelector?.("#route-host") || host;
}

function keepFinalPathNodeBottomVisible(node) {
  const windowObject = globalThis.window;
  if (!node || typeof node.getBoundingClientRect !== "function" || typeof windowObject?.scrollBy !== "function") {
    return;
  }
  const viewportHeight =
    Number(windowObject.innerHeight)
    || Number(globalThis.document?.documentElement?.clientHeight)
    || 0;
  if (!Number.isFinite(viewportHeight) || viewportHeight <= 0) {
    return;
  }
  const rect = node.getBoundingClientRect();
  if (!Number.isFinite(rect?.bottom)) {
    return;
  }
  const margin = 16;
  const deltaY = rect.bottom - (viewportHeight - margin);
  if (!Number.isFinite(deltaY) || deltaY <= 0) {
    return;
  }
  windowObject.scrollBy({
    left: 0,
    top: deltaY,
    behavior: "auto",
  });
}

function scrollFinalPathTableToBottom(host) {
  const root = resolveLiveFinalPathBindingRoot(host);
  const listNode = root?.querySelector?.("[data-final-path-card-list]");
  if (listNode) {
    const nextScrollTop = Number(listNode.scrollHeight || 0);
    if (Number.isFinite(nextScrollTop) && nextScrollTop >= 0) {
      listNode.scrollTop = nextScrollTop;
    }
  }
  const addButtonNode = root?.querySelector?.("[data-final-path-add-row]");
  if (addButtonNode) {
    keepFinalPathNodeBottomVisible(addButtonNode);
    return;
  }
  keepFinalPathNodeBottomVisible(
    root?.matches?.(".final-path-card") ? root : root?.querySelector?.(".final-path-card"),
  );
}

function resolveFinalPathTargetChrName(node) {
  return String(
    node?.dataset?.finalPathTargetChrName
    || node?.closest?.("[data-final-path-target-chr-name]")?.dataset?.finalPathTargetChrName
    || "",
  ).trim();
}

function withFinalPathTarget(payload, node) {
  const targetChrName = resolveFinalPathTargetChrName(node);
  return targetChrName ? { ...payload, targetChrName } : payload;
}

function captureScrollableRegionState(host, selector) {
  const region = host.querySelector?.(selector);
  if (!region) {
    return () => {};
  }
  const scrollTop = Number(region.scrollTop || 0);
  const scrollLeft = Number(region.scrollLeft || 0);
  return () => {
    const nextRegion = host.querySelector?.(selector);
    if (!nextRegion) {
      return;
    }
    nextRegion.scrollTop = scrollTop;
    nextRegion.scrollLeft = scrollLeft;
  };
}

function syncTrackComboSelection(comboNode, selectedValue) {
  syncToolbarControlWidth(comboNode);
  if (!comboNode) {
    return;
  }
  comboNode.querySelectorAll("[data-track-combo-option]").forEach((optionNode) => {
    const active = Number(optionNode.dataset.trackComboValue || 0) === Number(selectedValue);
    optionNode.classList.toggle("is-active", active);
    optionNode.setAttribute("aria-selected", active ? "true" : "false");
  });
}

function resolveTrackPrefValue(trackPrefs, field) {
  if (field === "supportDsCtgLen") {
    return trackPrefs.supportDsCtgLen;
  }
  if (field === "primaryDsCtgLen") {
    return trackPrefs.primaryDsCtgLen;
  }
  if (field === "minTickUnitKb") {
    return trackPrefs.minTickUnitKb;
  }
  if (field === "maxTickCount") {
    return trackPrefs.maxTickCount;
  }
  if (field === "minIdentityPct") {
    return trackPrefs.minIdentityPct;
  }
  return trackPrefs.alignmentLength;
}

function getCurrentChrLength(assembly) {
  const selectedChrName = String(assembly?.selectedChrName || "").trim();
  const chromosome = (Array.isArray(assembly?.chromosomes) ? assembly.chromosomes : [])
    .find((item) => String(item?.chrName || "").trim() === selectedChrName);
  return normalizePositiveInt(chromosome?.chrLength ?? chromosome?.lengthBp) ?? 1;
}

function collectSupportDsCtgLenRuleRows(dialog) {
  const chrLength = normalizePositiveInt(dialog?.dataset?.supportDsCtgLenRulesChrLength) ?? 1;
  const rows = Array.from(dialog?.querySelectorAll?.("[data-support-ds-ctg-len-rules-row]") || []);
  return normalizeSupportDsCtgLenRules(rows.map((row) => {
    const startMb = Number(row.querySelector("[data-support-ds-rule-field='startMb']")?.value ?? 0);
    const endMb = Number(row.querySelector("[data-support-ds-rule-field='endMb']")?.value ?? 0);
    return {
      startBp: startMb <= 0 ? 1 : Math.round(startMb * 1_000_000),
      endBp: Math.max(1, Math.round(endMb * 1_000_000)),
      supportDsCtgLen: row.querySelector("[data-support-ds-rule-field='supportDsCtgLen']")?.value,
    };
  }), { chrLength });
}

function collectSupportDsCtgLenRuleDraftRows(dialog) {
  const rows = Array.from(dialog?.querySelectorAll?.("[data-support-ds-ctg-len-rules-row]") || []);
  return rows.map((row) => ({
    startMb: String(row.querySelector("[data-support-ds-rule-field='startMb']")?.value ?? ""),
    endMb: String(row.querySelector("[data-support-ds-rule-field='endMb']")?.value ?? ""),
    supportDsCtgLen: String(row.querySelector("[data-support-ds-rule-field='supportDsCtgLen']")?.value ?? ""),
  }));
}

function hasDirtySupportDsCtgLenRuleDraft(dialog) {
  const baseline = String(dialog?.dataset?.supportDsCtgLenRulesBaseline || "[]");
  return JSON.stringify(collectSupportDsCtgLenRuleDraftRows(dialog)) !== baseline;
}

function formatRuleMbValue(value) {
  const normalized = Number(value);
  if (!Number.isFinite(normalized)) {
    return "0";
  }
  return normalized.toFixed(6).replace(/\.?0+$/, "");
}

function appendSupportDsCtgLenRuleRow(dialog) {
  const body = dialog?.querySelector?.("[data-support-ds-ctg-len-rules-body]");
  if (!body) {
    return;
  }
  const chrLength = normalizePositiveInt(dialog.dataset.supportDsCtgLenRulesChrLength) ?? 1;
  const deleteLabel = String(dialog.dataset.supportDsCtgLenRulesDeleteLabel || "Delete");
  const existing = collectSupportDsCtgLenRuleRows(dialog);
  const lastEnd = existing.length ? Math.max(...existing.map((rule) => rule.endBp)) : 0;
  const startBp = Math.min(chrLength, lastEnd + 1);
  const endBp = chrLength;
  const row = dialog.ownerDocument.createElement("tr");
  row.dataset.supportDsCtgLenRulesRow = "1";
  row.innerHTML = `
    <td><input type="number" step="0.001" min="0" value="${formatRuleMbValue(startBp <= 1 ? 0 : startBp / 1_000_000)}" data-support-ds-rule-field="startMb"></td>
    <td><input type="number" step="0.001" min="0" value="${formatRuleMbValue(endBp / 1_000_000)}" data-support-ds-rule-field="endMb"></td>
    <td><input type="text" inputmode="numeric" pattern="[0-9]*" value="0" data-support-ds-rule-field="supportDsCtgLen"></td>
    <td><button type="button" class="button ghost tiny" data-support-ds-ctg-len-rules-delete="1">${deleteLabel}</button></td>
  `;
  body.appendChild(row);
}

function bindTrackComboDismiss(host) {
  if (typeof host?.addEventListener !== "function") {
    return;
  }
  if (host[ASSEMBLY_TRACK_COMBO_BOUND]) {
    return;
  }
  host.addEventListener(
    "pointerdown",
    (event) => {
      const insideCombo = event.target?.closest?.("[data-track-combo-field]");
      if (insideCombo) {
        return;
      }
      closeTrackComboMenus(host);
    },
    true,
  );
  host[ASSEMBLY_TRACK_COMBO_BOUND] = true;
}

function getCreateEmptyFinalPathRow(deps) {
  if (typeof deps?.createEmptyFinalPathRow === "function") {
    return deps.createEmptyFinalPathRow;
  }
  return async () => null;
}

export function bindAssemblyPage(host, store, deps, options = {}) {
  assertAssemblyBindingDeps(deps);
  const mainLayout = options.scope === "main" && host.matches?.(".assembly-track-layout");
  const localLayout = options.scope === "subview" && host.matches?.(".subview-track-layout");
  if (!mainLayout && !localLayout) bindMainTrackTitleLayout(host);
  bindMainTrackToolbarPopups(host);
  const requestedScope = String(options?.scope || "all").trim().toLowerCase();
  const bindingScope = ["main", "subview", "final-path"].includes(requestedScope)
    ? requestedScope
    : "all";
  const isFullPageBinding = bindingScope === "all";
  const {
    appendFinalPathRow,
    applyPrimaryTrackDatasetSelection = async () => false,
    applySupportDatasetSelection,
    cancelSubviewPairwiseEvidence,
    bindAssemblyActionFeedbackDismiss,
    bindAssemblyContextMenu,
    bindCtgActions,
    bindDeletedMemberChipBoxSelection,
    bindSeqActions,
    bindStickyCtgLabels,
    bindBandCanvasRuntime,
    bindSubviewBandTooltips,
    bindSubviewRulerRuntime = () => {},
    bindSubviewTrackContigDrag,
    bindTrackBoxSelection,
    bindTrackContigDrag,
    bindTrackScrollSync,
    bindTrackSelectionHotkeys,
    bindTrackViewportResize,
    createPhasedChrTrack = async () => {},
    handleNewSequenceRowAction,
    handleSubviewCandidateRemoval,
    handleSubviewClear,
    handleSubviewHistoryReset,
    handleSubviewHistoryRestoreRollback,
    handleSubviewHistoryRollback,
    handleSubviewSwapTrackOrder,
    runMainViewHistoryControlAction = async () => false,
    runFinalPathHistoryAction = async () => null,
    handleSubviewTrackSelectionRemoval,
    handleTrackSubviewCandidateSelection,
    handleTrackSubviewTrackSelection,
    loadAssemblyView,
    loadNewSequencesTab,
    markNextTrackAutoFocusSuppressed,
    patchGrtResultOverlays = null,
    persistMainTrackViewState,
    persistProjectAssemblyViewStateFromStore = async () => {},
    refreshSubviewPairwiseEvidence = () => {},
    rememberTrackViewportAnchor,
    requestAssemblyConfirm = async () => true,
    normalizeTrackFocusMode,
    rerender,
    rerenderAssemblyMainTab = rerender,
    rerenderFinalPathCard = rerender,
    rerenderSubviewPanel = rerender,
    resolveTrackContigClickAction,
    removeFinalPathRow,
    restoreFinalPathFromGrtBaseline = async () => {},
    resolveAssemblyConfirmDialog = () => {},
    restoreSelectedDeletedCtgs = async () => {},
    runCtgSearch,
    selectChromosome,
    selectCtg,
    setAssemblyActionFeedback,
    setActivePhasedFinalPathTrack = () => {},
    shouldSuppressTrackContigClick,
    syncSupportDatasetSelection,
    togglePrimaryTrackSelection,
    moveFinalPathRow,
    updateFinalPathRow,
    updateDeletedCtgSelection,
  } = deps;

  bindTrackComboDismiss(host);
  bindAssemblyActionFeedbackDismiss(host, store);
  const initialState = store.getState();
  // Initial load resolves saved support selection and the complete project view.
  // Auto-selecting before hydration would persist empty offsets/history defaults.
  if (isFullPageBinding && initialState.assembly.chromosomes.length > 0 && !initialState.assembly.loading) {
    const supportDatasetSync = syncSupportDatasetSelection(store);
    if (supportDatasetSync.changed) {
      void applySupportDatasetSelection(host, store, supportDatasetSync.supportDatasetId);
      return;
    }
  }

  const queryHost = typeof host.querySelector === "function"
    ? host.querySelector.bind(host)
    : () => null;
  const queryHostAll = typeof host.querySelectorAll === "function"
    ? host.querySelectorAll.bind(host)
    : () => [];
  const markerPanels = ".assembly-track-unified, [data-subview-panel], .assembly-final-path-svg";
  const rootStore = store.localViewRootStore || store;
  const paintVisibility = (root, field, checked) => {
    for (const view of root?.querySelectorAll?.(markerPanels) || []) view.dataset[field] = String(checked);
    if (root?.matches?.(markerPanels)) root.dataset[field] = String(checked);
    for (const control of root?.querySelectorAll?.(`[data-track-marker-visibility="${field}"]`) || []) {
      control.checked = checked;
      control.closest?.(".end-marker-pill")?.classList?.toggle("is-active", checked);
    }
  };
  // A background Local renderer can finish after a click in another window.
  // Bind the freshly mounted nodes to live project prefs, never to stale markup.
  for (const field of ["showTelomeres", "showCentromeres"]) {
    paintVisibility(host, field, rootStore.getState().assembly.trackView?.[field] !== false);
  }
  queryHostAll("[data-track-marker-visibility]").forEach((input) => {
    const onChange = () => {
      const field = input.dataset.trackMarkerVisibility;
      if (field !== "showTelomeres" && field !== "showCentromeres") return;
      const current = rootStore.getState();
      const nextPrefs = { ...resolveTrackPrefs(current.assembly.trackView), ...current.assembly.trackView, [field]: input.checked };
      rootStore.setState({ assembly: { ...current.assembly, trackView: nextPrefs } });
      // The parent and native Local Views have separate documents but one owner.
      const roots = new Set([host.ownerDocument || host, globalThis.document]);
      const manager = getNativeSubviewManager(rootStore);
      for (const item of current.assembly.subviewWorkspace?.windows || []) roots.add(manager?.node(item.id));
      for (const root of roots) paintVisibility(root, field, input.checked);
      void persistMainTrackViewState(host, rootStore);
    };
    if (!input[MARKER_VISIBILITY_BOUND]) {
      input.addEventListener("change", () => input[MARKER_VISIBILITY_BOUND]());
    }
    input[MARKER_VISIBILITY_BOUND] = onChange;
  });
  queryHostAll("[data-final-path-reference-toggle='1']").forEach((button) => {
    const onClick = (event) => {
      event.preventDefault();
      const current = rootStore.getState();
      const currentTrackView = current.assembly?.trackView || {};
      const nextShowReference = currentTrackView.showReference === false;
      const nextPrefs = resolveTrackPrefs({
        ...currentTrackView,
        showReference: nextShowReference,
      });
      rootStore.setState({
        ...current,
        assembly: {
          ...current.assembly,
          trackView: nextPrefs,
        },
      });
      rerenderFinalPathCard(host, rootStore);
      void persistMainTrackViewState(host, rootStore);
    };
    if (!button[FINAL_PATH_REF_TOGGLE_BOUND]) {
      button.addEventListener("click", (event) => button[FINAL_PATH_REF_TOGGLE_BOUND](event));
    }
    button[FINAL_PATH_REF_TOGGLE_BOUND] = onClick;
  });
  queryHostAll("[data-final-path-reference-retry='1']").forEach((button) => {
    const onClick = (event) => {
      event.preventDefault();
      const ensureRefEvidence = deps.ensureFinalPathReferenceEvidence || ensureFinalPathReferenceEvidence;
      void ensureRefEvidence(
        host,
        rootStore,
        {
          rerenderFinalPathCard,
          ...(Object.prototype.hasOwnProperty.call(deps, "listFinalPathReferenceHits")
            ? { listFinalPathReferenceHits: deps.listFinalPathReferenceHits }
            : {}),
        },
        { forceRetry: true },
      );
    };
    if (!button[FINAL_PATH_REF_RETRY_BOUND]) {
      button.addEventListener("click", (event) => button[FINAL_PATH_REF_RETRY_BOUND](event));
    }
    button[FINAL_PATH_REF_RETRY_BOUND] = onClick;
  });
  bindMarkerDisplayMenus(host);
  const searchButton = queryHost("#assembly-search-button");
  const searchInput = queryHost("#assembly-search-seq-input");
  const loadRetryButton = queryHost("[data-assembly-load-retry='1']");
  const tabButtons = queryHostAll(".tab[data-tab]");
  const printViewButton = queryHost("#assembly-print-view-button");
  const exportChrCtgPmoButton = queryHost("#assembly-export-chr-ctg-pmolecule-button");
  const exportAgpButton = queryHost("#assembly-export-agp-button");
  const chrPickerToggleButton = host.ownerDocument?.querySelector?.("#assembly-chromosome-select-toggle");
  const quickActionButtons = queryHostAll("[data-assembly-quick-action]");
  const chrPickerButtons = queryHostAll(".chr-picker-option[data-chr-name]");
  const ctgButtons = queryHostAll("[data-assembly-ctg-id]");
  const deletedCtgButtons = queryHostAll("[data-deleted-ctg-record-id]");
  const trackCtgTargets = queryHostAll("[data-track-contig-id][data-track-role]");
  const trackLabelTargets = queryHostAll("[data-track-label-role][data-track-label-selectable='1']");
  const subviewRemoveTargets = queryHostAll("[data-subview-remove-type][data-subview-remove-role]");
  const subviewActionTargets = queryHostAll("[data-subview-action]");
  const mainHistoryActionTargets = queryHostAll("[data-main-history-action]");
  const newSequenceActionButtons = queryHostAll(
    "[data-new-seq-action][data-assembly-seq-id]",
  );
  const memberSelect = queryHost("#member-select");
  const supportDatasetSelect = queryHost("#assembly-support-dataset-id");
  const primaryDatasetSelect = queryHost("#assembly-primary-dataset-id");
  const trackMinTickUnitKbInput = queryHost("#assembly-track-min-tick-unit-kb");
  const trackSupportDsCtgLenInput = queryHost("#assembly-track-support-ds-ctg-len");
  const trackPrimaryDsCtgLenInput = queryHost("#assembly-track-primary-ds-ctg-len");
  const trackMaxTickCountInput = queryHost("#assembly-track-max-tick-count");
  const trackAlignmentLengthInput = queryHost("#assembly-track-alignment-length");
  const trackIdentityInput = queryHost("#assembly-track-identity-pct");
  const createPhasedTrackButton = queryHost("[data-create-phased-track='1']");
  const subviewTrackMinTickUnitKbInput = queryHost("#subview-track-min-tick-unit-kb");
  const subviewTrackMaxTickCountInput = queryHost("#subview-track-max-tick-count");
  const subviewTrackAlignmentLengthInput = queryHost(`#${store.localViewWindowId ? `${store.localViewWindowId}-` : ""}subview-track-alignment-length`);
  const subviewTrackIdentityInput = queryHost(`#${store.localViewWindowId ? `${store.localViewWindowId}-` : ""}subview-track-identity-pct`);
  const finalPathTrackMinTickUnitKbInput = queryHost("#final-path-track-min-tick-unit-kb");
  const finalPathTrackMaxTickCountInput = queryHost("#final-path-track-max-tick-count");
  const restoreAllDeletedCtgsButton = queryHost("[data-restore-all-deleted-ctgs='1']");
  const resetMembersStateButton = queryHost("[data-reset-members-state='1']");
  const assemblyConfirmButtons = queryHostAll("[data-assembly-confirm-action][data-assembly-confirm-id]");
  const assemblyConfirmInputs = queryHostAll("[data-assembly-confirm-input]");
  const assemblyAnchorOffsetDirectionInputs = queryHostAll("[data-assembly-anchor-offset-direction]");
  const assemblyAnchorOffsetErrors = queryHostAll("[data-assembly-anchor-offset-error]");
  const addCtgImportCloseButton = queryHost("[data-add-ctg-import-close='1']");
  const finalPathViewModeButtons = queryHostAll("button[data-final-path-view-mode]");
  const phasedFinalPathButtons = queryHostAll("button[data-phased-final-path-key]");
  const phasedFinalPathMenus = queryHostAll("[data-phased-final-path-menu='true']");
  const finalPathAddButtons = queryHostAll("[data-final-path-add-row]");
  const finalPathRemoveButtons = queryHostAll("[data-final-path-remove-row]");
  const finalPathCellInputs = queryHostAll("[data-final-path-cell][data-final-path-segment-id]");
  const finalPathEmptyCellInputs = queryHostAll("[data-final-path-empty-cell]");
  const finalPathRestoreGrtBaselineButtons = queryHostAll("[data-final-path-restore-grt-baseline]");
  const finalPathHistoryActionButtons = queryHostAll("[data-final-path-history-action]");
  const grtResultToggles = queryHostAll("[data-grt-result-toggle]");
  const grtResultLayerToggles = queryHostAll("[data-grt-result-layer]");
  const subviewPairwiseCancelButtons = queryHostAll("[data-subview-pairwise-cancel='1']");

  finalPathRestoreGrtBaselineButtons.forEach((button) => {
    button.addEventListener("click", async (event) => {
      event.preventDefault();
      if (button.disabled) {
        return;
      }
      await restoreFinalPathFromGrtBaseline(host, store, {
        targetChrName: button.dataset.finalPathRestoreGrtBaseline,
      });
    });
  });
  finalPathHistoryActionButtons.forEach((button) => {
    button.addEventListener("click", async (event) => {
      event.preventDefault();
      if (button.disabled) {
        return;
      }
      const action = String(button.dataset.finalPathHistoryAction || "").trim();
      const rawChrNames = String(
        button.closest?.("[data-final-path-history-chr-names]")?.dataset?.finalPathHistoryChrNames || "",
      ).trim();
      const chrNames = rawChrNames
        ? rawChrNames.split(",").map((item) => item.trim()).filter(Boolean)
        : [];
      await runFinalPathHistoryAction(host, store, {
        action,
        ...(chrNames.length ? { chrNames } : {}),
      });
    });
  });

  // The LGZ switch only changes overlay layers. Patch them in place so the plot
  // keeps its scroll/zoom instead of being rebuilt from scratch.
  const patchGrtResultControlScope = (target, scope) => {
    if (
      typeof patchGrtResultOverlays === "function"
      && patchGrtResultOverlays(target, store, scope) === true
    ) {
      return;
    }
    rerender(target, store);
  };

  grtResultToggles.forEach((toggle) => {
    toggle.addEventListener("change", () => {
      const timerApi = deps.timerApi || globalThis;
      const state = store.getState();
      const context = resolveGrtResultContext(state.assembly);
      const scope = String(toggle.dataset.grtResultToggle || "").trim();
      if (!context.available || !["main", "subview"].includes(scope)) {
        return;
      }
      const enabled = toggle.checked === true;
      if (assemblyPageSession.grtResultToastTimer !== null) {
        timerApi.clearTimeout?.(assemblyPageSession.grtResultToastTimer);
        assemblyPageSession.grtResultToastTimer = null;
      }
      store.setState({
        assembly: {
          ...state.assembly,
          grtResultDisplayByChr: setGrtResultDisplayEnabled(
            state.assembly.grtResultDisplayByChr,
            context.chrName,
            scope,
            enabled,
          ),
          grtResultToast: null,
        },
      });
      patchGrtResultControlScope(host, scope);
      if (!enabled) {
        return;
      }
      const selectedLayers = scope === "main" ? context.mainLayers : context.subviewLayers;
      if (!selectedLayers?.resultPath && !selectedLayers?.alignmentEvidence) {
        return;
      }
      const resultCard = host.querySelector?.(`[data-grt-result-card="${scope}"]`);
      const resultRoot = scope === "subview"
        ? resultCard?.closest?.("[data-subview-panel]") || resultCard
        : resultCard;
      if (
        resultRoot?.dataset?.grtResultSceneVisible === "1"
        || resultRoot?.querySelector?.('[data-grt-result-scene-visible="1"]')
      ) {
        return;
      }
      const token = `${scope}:${context.chrName}:${Date.now()}`;
      store.setState({
        assembly: {
          ...store.getState().assembly,
          grtResultToast: { scope, chrName: context.chrName, token },
        },
      });
      patchGrtResultControlScope(host, scope);
      assemblyPageSession.grtResultToastTimer = timerApi.setTimeout?.(() => {
        const current = store.getState();
        if (current.assembly?.grtResultToast?.token !== token) {
          return;
        }
        store.setState({
          assembly: { ...current.assembly, grtResultToast: null },
        });
        assemblyPageSession.grtResultToastTimer = null;
        patchGrtResultControlScope(host, scope);
      }, 3000) ?? null;
    });
  });

  grtResultLayerToggles.forEach((toggle) => {
    toggle.addEventListener("change", () => {
      const state = store.getState();
      const context = resolveGrtResultContext(state.assembly);
      const scope = String(toggle.dataset.grtResultLayerScope || "").trim();
      const layerKey = String(toggle.dataset.grtResultLayer || "").trim();
      if (
        !context.available
        || !["main", "subview"].includes(scope)
        || !["resultPath", "alignmentEvidence"].includes(layerKey)
      ) {
        return;
      }
      store.setState({
        assembly: {
          ...state.assembly,
          grtResultDisplayByChr: setGrtResultLayerEnabled(
            state.assembly.grtResultDisplayByChr,
            context.chrName,
            scope,
            layerKey,
            toggle.checked === true,
          ),
          grtResultToast: null,
        },
      });
      patchGrtResultControlScope(host, scope);
    });
  });

  const openSupportDsCtgLenRulesDialog = () => {
    const state = store.getState();
    store.setState({
      ...state,
      assembly: {
        ...state.assembly,
        supportDsCtgLenRulesDialogOpen: true,
      },
    });
    rerenderAssemblyMainTab(host, store);
  };
  queryHostAll("[data-support-ds-ctg-len-settings]").forEach((button) => {
    button.addEventListener("click", (event) => {
      event.preventDefault();
      openSupportDsCtgLenRulesDialog();
    });
  });
  if (trackSupportDsCtgLenInput?.readOnly) {
    trackSupportDsCtgLenInput.addEventListener("click", openSupportDsCtgLenRulesDialog);
  }
  const rulesDialog = queryHost("[data-support-ds-ctg-len-rules-dialog]");
  const closeSupportDsCtgLenRulesDialog = () => {
    const state = store.getState();
    store.setState({
      ...state,
      assembly: {
        ...state.assembly,
        supportDsCtgLenRulesDialogOpen: false,
      },
    });
    rerenderAssemblyMainTab(host, store);
  };
  rulesDialog?.querySelector("[data-support-ds-ctg-len-rules-close]")?.addEventListener("click", async (event) => {
    event.preventDefault();
    if (hasDirtySupportDsCtgLenRuleDraft(rulesDialog)) {
      const message = String(
        rulesDialog.dataset.supportDsCtgLenRulesUnsavedMessage
          || "Close without saving changes?",
      );
      const confirmed = await requestAssemblyConfirm(host, store, message, { confirmationKey: "discard-support-filter-draft" });
      if (!confirmed) {
        return;
      }
    }
    closeSupportDsCtgLenRulesDialog();
  });
  rulesDialog?.querySelector("[data-support-ds-ctg-len-rules-add]")?.addEventListener("click", (event) => {
    event.preventDefault();
    appendSupportDsCtgLenRuleRow(rulesDialog);
  });
  rulesDialog?.addEventListener("click", (event) => {
    const deleteButton = event.target?.closest?.("[data-support-ds-ctg-len-rules-delete]");
    if (!deleteButton) {
      return;
    }
    event.preventDefault();
    deleteButton.closest("[data-support-ds-ctg-len-rules-row]")?.remove();
  });
  rulesDialog?.querySelector("[data-support-ds-ctg-len-rules-reset]")?.addEventListener("click", async (event) => {
    event.preventDefault();
    const state = store.getState();
    const selectedChrName = String(state.assembly?.selectedChrName || "").trim();
    const nextRulesByChr = {
      ...normalizeSupportDsCtgLenRulesByChr(state.assembly?.supportDsCtgLenRulesByChr),
    };
    if (selectedChrName) {
      delete nextRulesByChr[selectedChrName];
    }
    store.setState({
      ...state,
      assembly: {
        ...state.assembly,
        supportDsCtgLenRulesByChr: nextRulesByChr,
        supportDsCtgLenRulesDialogOpen: true,
        trackSelectedCtgIds: [],
      },
    });
    rerenderAssemblyMainTab(host, store);
    await persistMainTrackViewState(host, store);
  });
  rulesDialog?.querySelector("[data-support-ds-ctg-len-rules-save]")?.addEventListener("click", async (event) => {
    event.preventDefault();
    const state = store.getState();
    const selectedChrName = String(state.assembly?.selectedChrName || "").trim();
    if (!selectedChrName) {
      return;
    }
    const chrLength = getCurrentChrLength(state.assembly);
    const rules = collectSupportDsCtgLenRuleRows(rulesDialog);
    const nextRulesByChr = {
      ...normalizeSupportDsCtgLenRulesByChr(state.assembly?.supportDsCtgLenRulesByChr),
    };
    let nextTrackView = state.assembly.trackView;
    if (isSingleFullChrSupportDsCtgLenRule(rules, { chrLength })) {
      delete nextRulesByChr[selectedChrName];
      nextTrackView = resolveTrackPrefs({
        ...state.assembly.trackView,
        supportDsCtgLen: rules[0]?.supportDsCtgLen ?? state.assembly.trackView?.supportDsCtgLen,
      });
    } else if (rules.length) {
      nextRulesByChr[selectedChrName] = rules;
    } else {
      delete nextRulesByChr[selectedChrName];
    }
    store.setState({
      ...state,
      assembly: {
        ...state.assembly,
        trackView: nextTrackView,
        supportDsCtgLenRulesByChr: nextRulesByChr,
        supportDsCtgLenRulesDialogOpen: true,
        trackSelectedCtgIds: [],
      },
    });
    rerenderAssemblyMainTab(host, store);
    await persistMainTrackViewState(host, store);
  });

  searchButton?.addEventListener("click", async () => {
    await runCtgSearch(host, store, searchInput?.value || "");
  });
  loadRetryButton?.addEventListener("click", async (event) => {
    event.preventDefault();
    await loadAssemblyView(host, store, {
      keepCurrentChr: false,
      keepCurrentCtg: false,
    });
  });
  const resolveAnchorOffsetDraft = (id) => {
    const input = Array.from(assemblyConfirmInputs).find(
      (node) => node.dataset.assemblyConfirmInput === id,
    );
    const directionInput = Array.from(assemblyAnchorOffsetDirectionInputs).find(
      (node) => node.dataset.assemblyAnchorOffsetDirection === id && node.checked,
    );
    return {
      direction: directionInput?.value || "",
      offsetBp: input?.value ?? "",
    };
  };
  const syncAnchorOffsetValidation = (id) => {
    const state = store.getState();
    const dialog = state.assembly?.confirmDialog;
    if (
      String(dialog?.mode || "").trim() !== "anchor-offset"
      || String(dialog?.id || "") !== String(id || "")
    ) {
      return null;
    }
    const draft = resolveAnchorOffsetDraft(id);
    const result = createOffsetSubviewManualAnchor(dialog.anchorOffsetSourceEdge, draft);
    const confirmButton = Array.from(assemblyConfirmButtons).find(
      (node) => node.dataset.assemblyConfirmId === id
        && node.dataset.assemblyConfirmAction === "confirm",
    );
    if (confirmButton) {
      confirmButton.disabled = !result.ok;
    }
    const errorNode = Array.from(assemblyAnchorOffsetErrors).find(
      (node) => node.dataset.assemblyAnchorOffsetError === id,
    );
    if (errorNode) {
      const hasDraft = Boolean(String(draft.direction || "").trim() || String(draft.offsetBp || "").trim());
      const errorKey = result.reason === "out-of-range"
        ? "runtime.subviewAnchorOffsetOutOfRange"
        : result.reason === "invalid-anchor"
          ? "runtime.subviewAnchorOffsetInvalidAnchor"
          : "runtime.subviewAnchorOffsetInvalid";
      const errorText = hasDraft && !result.ok ? tAssembly(state, errorKey) : "";
      errorNode.textContent = errorText;
      errorNode.classList?.toggle?.("is-hidden", !errorText);
    }
    return { draft, result };
  };
  Array.from(assemblyConfirmInputs).forEach((input) => {
    input.addEventListener?.("input", () => {
      syncAnchorOffsetValidation(input.dataset.assemblyConfirmInput);
    });
  });
  Array.from(assemblyAnchorOffsetDirectionInputs).forEach((input) => {
    input.addEventListener?.("change", () => {
      syncAnchorOffsetValidation(input.dataset.assemblyAnchorOffsetDirection);
    });
  });
  assemblyConfirmButtons.forEach((button) => {
    button.addEventListener("click", (event) => {
      event.preventDefault();
      const dialogMode = String(store.getState().assembly?.confirmDialog?.mode || "").trim();
      const isAnchorOffsetConfirm = dialogMode === "anchor-offset"
        && button.dataset.assemblyConfirmAction === "confirm";
      const validation = isAnchorOffsetConfirm
        ? syncAnchorOffsetValidation(button.dataset.assemblyConfirmId)
        : null;
      if (validation && !validation.result.ok) {
        return;
      }
      const draft = resolveAnchorOffsetDraft(button.dataset.assemblyConfirmId);
      const input = Array.from(assemblyConfirmInputs).find(
        (node) => node.dataset.assemblyConfirmInput === button.dataset.assemblyConfirmId,
      );
      const value = draft.direction ? draft : input?.value ?? "";
      resolveAssemblyConfirmDialog(host, store, {
        id: button.dataset.assemblyConfirmId,
        confirmed: button.dataset.assemblyConfirmAction === "confirm",
        value,
        ...(dialogMode === "confirm" ? { skipConfirmation: Boolean(Array.from(host.querySelectorAll("[data-assembly-confirm-skip]")).find(
          (node) => node.dataset.assemblyConfirmSkip === button.dataset.assemblyConfirmId)?.checked) } : {}),
      });
    });
  });
  addCtgImportCloseButton?.addEventListener("click", (event) => {
    event.preventDefault();
    const state = store.getState();
    store.setState({
      ...state,
      assembly: {
        ...state.assembly,
        addCtgImportProgress: null,
      },
    });
    rerender(host, store);
  });
  searchInput?.addEventListener("keydown", async (event) => {
    if (event.key !== "Enter") {
      return;
    }
    event.preventDefault();
    await runCtgSearch(host, store, searchInput?.value || "");
  });
  printViewButton?.addEventListener("click", () => {
    if (typeof window.print === "function") {
      window.print();
      setAssemblyActionFeedback(host, store, {
        actionError: "",
        actionStatus: tAssembly(store.getState(), "runtime.printDialogOpened"),
      });
      return;
    }
    setAssemblyActionFeedback(host, store, {
      actionError: tAssembly(store.getState(), "runtime.printUnsupported"),
      actionStatus: tAssembly(store.getState(), "runtime.printFailed"),
    });
  });
  exportChrCtgPmoButton?.addEventListener("click", () => {
    setAssemblyActionFeedback(host, store, {
      actionError: tAssembly(store.getState(), "runtime.exportChrCtgPmoUnavailable"),
      actionStatus: "",
    });
  });
  exportAgpButton?.addEventListener("click", () => {
    setAssemblyActionFeedback(host, store, {
      actionError: tAssembly(store.getState(), "runtime.exportAgpUnavailable"),
      actionStatus: "",
    });
  });
  createPhasedTrackButton?.addEventListener("click", async (event) => {
    event.preventDefault();
    if (createPhasedTrackButton.disabled) {
      return;
    }
    await createPhasedChrTrack(host, store);
  });
  quickActionButtons.forEach((button) => {
    button.addEventListener("click", async () => {
      const quickAction = String(button.dataset.assemblyQuickAction || "").trim();
      if (quickAction === "focus-search") {
        searchInput?.focus();
        searchInput?.select?.();
        return;
      }
      if (quickAction === "toggle-chr-picker") {
        if (!chrPickerToggleButton || chrPickerToggleButton.disabled) {
          return;
        }
        chrPickerToggleButton.click();
      }
    });
  });

  tabButtons.forEach((button) => {
    button.addEventListener("click", async () => {
      const nextTab = button.dataset.tab || "assembly";
      if (nextTab !== "assembly") {
        cancelSubviewPairwiseEvidence(host, store, { rerenderAfter: false });
      }
      store.setState({
        assembly: {
          ...store.getState().assembly,
          activeTab: nextTab,
        },
      });
      rerender(host, store);
      if (nextTab === "check-new-sequences") {
        await loadNewSequencesTab(host, store);
      }
    });
  });
  finalPathViewModeButtons.forEach((button) => {
    button.addEventListener("click", async (event) => {
      event.preventDefault();
      const nextViewMode = normalizeFinalPathViewMode(button.dataset.finalPathViewMode);
      const state = store.getState();
      if (String(state.assembly?.finalPathViewMode || "graph").trim() === nextViewMode) {
        return;
      }
      store.setState({
        ...state,
        assembly: {
          ...state.assembly,
          finalPathViewMode: nextViewMode,
        },
      });
      rerenderFinalPathCard(host, store);
      await persistMainTrackViewState(host, store);
    });
  });
  phasedFinalPathButtons.forEach((button) => {
    button.addEventListener("click", (event) => {
      event.preventDefault();
      const trackKey = String(button.dataset.phasedFinalPathKey || "").trim();
      if (!trackKey) {
        return;
      }
      setActivePhasedFinalPathTrack(host, store, {
        trackKey,
        chrName: String(button.dataset.phasedFinalPathChrName || "").trim(),
      });
      const menu = button.closest?.("[data-phased-final-path-menu='true']");
      menu?.querySelector?.("[data-phased-final-path-options='true']")?.classList?.add?.("is-hidden");
      menu?.querySelector?.("[data-phased-final-path-toggle='true']")?.setAttribute?.("aria-expanded", "false");
    });
  });
  phasedFinalPathMenus.forEach((menu) => {
    const toggle = menu.querySelector?.("[data-phased-final-path-toggle='true']");
    const options = menu.querySelector?.("[data-phased-final-path-options='true']");
    let closeTimer = null;
    const close = () => {
      options?.classList?.add?.("is-hidden");
      toggle?.setAttribute?.("aria-expanded", "false");
    };
    const cancelClose = () => {
      if (closeTimer !== null) {
        clearTimeout(closeTimer);
        closeTimer = null;
      }
    };
    toggle?.addEventListener("click", (event) => {
      event.preventDefault();
      cancelClose();
      const isHidden = options?.classList?.contains?.("is-hidden") !== false;
      options?.classList?.toggle?.("is-hidden", !isHidden);
      toggle.setAttribute("aria-expanded", isHidden ? "true" : "false");
    });
    menu.addEventListener?.("pointerenter", cancelClose);
    menu.addEventListener?.("pointerleave", () => {
      cancelClose();
      closeTimer = setTimeout(close, FLOATING_MENU_CLOSE_DELAY_MS);
    });
  });
  bindAssemblyScopePopovers(host, store, { persistMembers: persistMainTrackViewState });
  restoreAllDeletedCtgsButton?.addEventListener("click", async (event) => {
    event.preventDefault();
    const state = store.getState();
    const selectedRecordIds = normalizeDeletedCtgRecordIds(
      (Array.isArray(state.assembly?.deletedCtgs) ? state.assembly.deletedCtgs : [])
        .map((ctg) => ctg?.deletedCtgRecordId),
    );
    if (!selectedRecordIds.length) {
      return;
    }
    await restoreSelectedDeletedCtgs(host, store, selectedRecordIds);
  });
  resetMembersStateButton?.addEventListener("click", async (event) => {
    event.preventDefault();
    const state = store.getState();
    const selectedRecordIds = normalizeDeletedCtgRecordIds(
      (Array.isArray(state.assembly?.deletedCtgs) ? state.assembly.deletedCtgs : [])
        .map((ctg) => ctg?.deletedCtgRecordId),
    );
    const hiddenPrimaryCtgIds = normalizeDeletedCtgRecordIds(state.assembly?.hiddenPrimaryCtgIds);
    if (!selectedRecordIds.length && !hiddenPrimaryCtgIds.length) {
      return;
    }
    if (hiddenPrimaryCtgIds.length) {
      store.setState({
        ...state,
        assembly: {
          ...state.assembly,
          hiddenPrimaryCtgIds: [],
          hiddenPrimaryCtgIdsByChr: {
            ...(state.assembly.hiddenPrimaryCtgIdsByChr || {}),
            [String(state.assembly.selectedChrName || "").trim()]: [],
          },
          actionError: "",
        },
      });
      rerenderAssemblyMainTab(host, store);
      await persistMainTrackViewState(host, store);
    }
    if (selectedRecordIds.length) {
      await restoreSelectedDeletedCtgs(host, store, selectedRecordIds);
    }
  });
  finalPathAddButtons.forEach((button) => {
    button.addEventListener("click", async (event) => {
      event.preventDefault();
      await appendFinalPathRow(host, store, withFinalPathTarget({}, button));
      scrollFinalPathTableToBottom(host);
    });
  });
  finalPathRemoveButtons.forEach((button) => {
    button.addEventListener("click", async (event) => {
      event.preventDefault();
      const segmentId = String(button.dataset.finalPathRemoveRow || "").trim();
      if (!segmentId) {
        return;
      }
      await removeFinalPathRow(host, store, withFinalPathTarget({
        segmentId,
      }, button));
    });
  });
  finalPathCellInputs.forEach((input) => {
    const commit = async () => {
      const field = String(input.dataset.finalPathCell || "").trim().toLowerCase();
      const segmentId = String(input.dataset.finalPathSegmentId || "").trim();
      if (!field || !segmentId) {
        return;
      }
      await updateFinalPathRow(host, store, withFinalPathTarget({
        segmentId,
        field,
        value: input.value,
      }, input));
    };
    input.addEventListener("change", () => {
      void commit();
    });
    input.addEventListener("keydown", (event) => {
      if (event.key !== "Enter") {
        return;
      }
      event.preventDefault();
      void commit();
    });
  });
  finalPathEmptyCellInputs.forEach((input) => {
    const commit = async () => {
      const field = String(input.dataset.finalPathEmptyCell || "").trim().toLowerCase();
      if (!field) {
        return;
      }
      await getCreateEmptyFinalPathRow(deps)(host, store, withFinalPathTarget({
        field,
        value: input.value,
      }, input));
    };
    input.addEventListener("change", () => {
      void commit();
    });
    input.addEventListener("keydown", (event) => {
      if (event.key !== "Enter") {
        return;
      }
      event.preventDefault();
      void commit();
    });
  });
  bindFinalPathCardDrag(host, store, {
    moveFinalPathRow,
    removeFinalPathRow,
  });
  (deps.bindFinalPathGraphDrag || bindFinalPathGraphDrag)(host, store, {
    removeFinalPathRow,
    rerender: rerenderFinalPathCard,
  });
  bindFinalPathDenseHitRuntime(host);
  bindFinalPathTooltips(host);
  bindFinalPathSelection(host, store);
  (deps.bindFinalPathExport || bindFinalPathExport)(host, store, deps);
  deps.bindDegapCard?.(host, store);
  deps.bindManualRefinementCard?.(host, store);
  if (isFullPageBinding || bindingScope === "final-path") {
    const ensureRefEvidence = deps.ensureFinalPathReferenceEvidence || ensureFinalPathReferenceEvidence;
    void ensureRefEvidence(host, rootStore, {
      rerenderFinalPathCard,
      ...(Object.prototype.hasOwnProperty.call(deps, "listFinalPathReferenceHits")
        ? { listFinalPathReferenceHits: deps.listFinalPathReferenceHits }
        : {}),
    });
  }

  if (isFullPageBinding && initialState.assembly.activeTab === "check-new-sequences") {
    void loadNewSequencesTab(host, store);
  }

  chrPickerButtons.forEach((button) => {
    button.addEventListener("click", async () => {
      const chrName = button.dataset.chrName || "";
      await selectChromosome(host, store, chrName);
    });
  });

  ctgButtons.forEach((button) => {
    button.addEventListener("click", async (event) => {
      const assemblyCtgId = Number(button.dataset.assemblyCtgId || 0);
      if (!assemblyCtgId) {
        return;
      }
      const isMemberChip = Boolean(button.closest?.(".assembly-member-chip-region"));
      if (isMemberChip && (event.ctrlKey || event.metaKey)) {
        event.preventDefault();
        togglePrimaryTrackSelection(host, store, assemblyCtgId);
        return;
      }
      updateDeletedCtgSelection(host, store, []);
      await selectCtg(host, store, assemblyCtgId, {
        focusMode: normalizeTrackFocusMode(button.dataset.trackFocusMode),
        quiet: isMemberChip,
      });
    });
  });
  deletedCtgButtons.forEach((button) => {
    button.addEventListener("click", (event) => {
      const deletedCtgRecordId = normalizeSupportDatasetId(button.dataset.deletedCtgRecordId);
      if (!deletedCtgRecordId) {
        return;
      }
      const restoreMemberChipScroll = captureScrollableRegionState(host, ".assembly-member-chip-region");
      const state = store.getState();
      const current = normalizeDeletedCtgRecordIds(state.assembly.selectedDeletedCtgRecordIds);
      let next = [deletedCtgRecordId];
      if (event.ctrlKey || event.metaKey) {
        const nextSet = new Set(current);
        if (nextSet.has(deletedCtgRecordId)) {
          nextSet.delete(deletedCtgRecordId);
        } else {
          nextSet.add(deletedCtgRecordId);
        }
        next = Array.from(nextSet.values());
      }
      updateDeletedCtgSelection(host, store, next);
      restoreMemberChipScroll();
    });
  });
  trackCtgTargets.forEach((target) => {
    target.addEventListener("click", (event) => {
      if (shouldSuppressTrackContigClick() || !(event.ctrlKey || event.metaKey)) {
        return;
      }
      const action = resolveTrackContigClickAction({
        trackRole: target.dataset.trackRole,
        contigId: target.dataset.trackContigId,
        phasedTrackId: target.dataset.trackPhasedTrackId,
        phasedTrackItemId: target.dataset.trackPhasedTrackItemId,
        phasedHaplotypeKey: target.dataset.trackPhasedHaplotypeKey,
        ctrlKey: event.ctrlKey,
        metaKey: event.metaKey,
      });
      if (action.type === "select-subview-candidate") {
        event.preventDefault();
        flushPendingMainTrackInputs();
        handleTrackSubviewCandidateSelection(host, store, {
          trackRole: action.trackRole,
          contigId: action.contigId,
          phasedTrackId: action.phasedTrackId,
          phasedTrackItemId: action.phasedTrackItemId,
          phasedHaplotypeKey: action.phasedHaplotypeKey,
        });
        return;
      }
    });
  });
  trackLabelTargets.forEach((target) => {
    if (target[TRACK_LABEL_BOUND]) {
      return;
    }
    target[TRACK_LABEL_BOUND] = true;
    target.addEventListener("click", (event) => {
      event.preventDefault();
      const trackRole = target.dataset.trackLabelRole;
      if (!trackRole) {
        return;
      }
      flushPendingMainTrackInputs();
      handleTrackSubviewTrackSelection(host, store, {
        trackRole,
        source: target.dataset.trackLabelSource || "mother",
        datasetId: target.dataset.trackLabelDatasetId || null,
        isMirror: target.dataset.trackLabelIsMirror === "1",
        phasedTrackId: target.dataset.trackLabelPhasedTrackId || null,
        haplotypeKey: target.dataset.trackLabelPhasedHaplotypeKey || "",
      });
    });
  });
  subviewRemoveTargets.forEach((target) => {
    target.addEventListener("click", (event) => {
      event.preventDefault();
      const removeType = String(target.dataset.subviewRemoveType || "").trim();
      if (removeType === "candidate") {
        handleSubviewCandidateRemoval(host, store, {
          trackRole: target.dataset.subviewRemoveRole,
          contigId: target.dataset.subviewRemoveContigId,
          phasedTrackId: target.dataset.subviewRemovePhasedTrackId,
          phasedTrackItemId: target.dataset.subviewRemovePhasedTrackItemId,
          phasedHaplotypeKey: target.dataset.subviewRemovePhasedHaplotypeKey,
        });
        return;
      }
      if (removeType === "track") {
        handleSubviewTrackSelectionRemoval(host, store, {
          trackRole: target.dataset.subviewRemoveRole,
          source: target.dataset.subviewRemoveSource,
          datasetId: target.dataset.subviewRemoveDatasetId,
          isMirror: target.dataset.subviewRemoveIsMirror === "1",
        });
      }
    });
  });
  subviewActionTargets.forEach((target) => {
    target.addEventListener("click", (event) => {
      event.preventDefault();
      const action = String(target.dataset.subviewAction || "").trim();
      if (action === "clear-composition") {
        handleSubviewClear(host, store);
        return;
      }
      if (action === "swap-track-order") {
        handleSubviewSwapTrackOrder(host, store);
        return;
      }
      if (action === "history-rollback") {
        handleSubviewHistoryRollback(host, store);
        return;
      }
      if (action === "history-restore-rollback") {
        handleSubviewHistoryRestoreRollback(host, store);
        return;
      }
      if (action === "history-reset") {
        handleSubviewHistoryReset(host, store);
      }
    });
  });
  mainHistoryActionTargets.forEach((target) => {
    target.addEventListener("click", async (event) => {
      event.preventDefault();
      if (target.disabled) {
        return;
      }
      await runMainViewHistoryControlAction(
        host,
        store,
        String(target.dataset.mainHistoryAction || "").trim(),
      );
    });
  });
  subviewPairwiseCancelButtons.forEach((button) => {
    button.addEventListener("click", (event) => {
      event.preventDefault();
      cancelSubviewPairwiseEvidence(host, store);
    });
  });
  newSequenceActionButtons.forEach((button) => {
    button.addEventListener("click", async () => {
      const action = String(button.dataset.newSeqAction || "").trim();
      const assemblySeqId = Number(button.dataset.assemblySeqId || 0);
      if (!action || !assemblySeqId) {
        return;
      }
      await handleNewSequenceRowAction(host, store, {
        action,
        assemblySeqId,
        seqName: button.dataset.seqName || "",
      });
    });
  });

  memberSelect?.addEventListener("change", () => {
    const seqId = Number(memberSelect.value || 0) || null;
    store.setState({
      assembly: {
        ...store.getState().assembly,
        selectedMemberSeqId: seqId,
      },
    });
    rerender(host, store);
  });

  const commitTrackInput = (field, inputElement, viewKey = "trackView") => {
    if (!inputElement) {
      return;
    }
    if (inputElement.readOnly) {
      return;
    }
    const state = store.getState();
    const current = state.assembly;
    const currentTrackView = current?.[viewKey] || {};
    const prefs = resolveTrackPrefs(currentTrackView);
    const normalizedInput = normalizeTrackPrefInputValue(field, inputElement.value);
    const previousValue = resolveTrackPrefValue(prefs, field);
    if (normalizedInput === null) {
      inputElement.value = String(previousValue);
      return;
    }
    const nextPrefs = resolveTrackPrefs({
      ...currentTrackView,
      [field]: normalizedInput,
    });
    const nextValue = resolveTrackPrefValue(nextPrefs, field);
    inputElement.value = String(nextValue);
    if (nextValue === previousValue) {
      return;
    }
    const compositionScaleChanged = viewKey === "subviewTrackView"
      && String(current?.subview?.summary?.mode || "").trim() === "composition"
      && (field === "minTickUnitKb" || field === "maxTickCount");
    if (viewKey === "trackView" || viewKey === "subviewTrackView") {
      if (!compositionScaleChanged) rememberTrackViewportAnchor(host, viewKey);
      markNextTrackAutoFocusSuppressed();
    }
    let nextAssembly = {
      ...current,
      [viewKey]: nextPrefs,
      finalPathTrackScrollState:
        viewKey === "finalPathTrackView"
          ? captureFinalPathTrackScrollState(host, {
            ...state,
            assembly: {
              ...current,
              [viewKey]: nextPrefs,
            },
          })
          : current.finalPathTrackScrollState,
      trackSelectedCtgIds:
        viewKey === "trackView" && (field === "supportDsCtgLen" || field === "primaryDsCtgLen")
          ? []
          : current.trackSelectedCtgIds,
    };
    if (compositionScaleChanged) {
      const viewport = current.subviewCompositionViewport || {};
      const currentScale = Math.max(1e-6, Number(viewport.bpPerPx) || 1_000);
      const viewportWidth = Math.max(1,
        Number(host?.querySelector?.(".subview-track-scroll")?.clientWidth || 1200));
      const centerBp = Number(viewport.leftBp || 0) + viewportWidth * currentScale / 2;
      nextAssembly = updateSubviewCompositionViewport(nextAssembly,
        resolveSubviewCompositionScaleViewport(getSubviewComposition(current.subview), {
          trackPrefs: nextPrefs,
          viewportWidthPx: viewportWidth,
          centerBp,
          topPx: viewport.topPx,
        }));
    }
    store.setState({
      ...state,
      assembly: nextAssembly,
    });
    if (viewKey === "finalPathTrackView") {
      rerenderFinalPathCard(host, store);
    } else if (viewKey === "subviewTrackView") {
      rerenderSubviewPanel(host, store);
    } else {
      rerenderAssemblyMainTab(host, store);
      if (
        (field === "alignmentLength" || field === "minIdentityPct")
        && rerenderFinalPathCard !== rerenderAssemblyMainTab
        && normalizeFinalPathViewMode(nextAssembly.finalPathViewMode) === "graph"
        && resolveFinalPathReferenceEligibility(nextAssembly).enabled
      ) {
        rerenderFinalPathCard(host, store);
      }
    }
    if (viewKey === "trackView") {
      void persistMainTrackViewState(host, store);
    }
    if (compositionScaleChanged) {
      void persistProjectAssemblyViewStateFromStore(host, store);
    }
    if (
      viewKey === "subviewTrackView"
      && (field === "alignmentLength" || field === "minIdentityPct")
      && shouldRefetchSubviewPairwiseEvidence({
        summary: current?.subview?.summary,
        trackPrefs: nextPrefs,
        evidence: current?.subview?.pairwiseEvidence,
      })
    ) {
      refreshSubviewPairwiseEvidence(host, store);
    }
  };

  const commitTrackComboInput = (field, inputElement, viewKey = "trackView") => {
    if (!inputElement) {
      return;
    }
    commitTrackInput(field, inputElement, viewKey);
    syncTrackComboSelection(inputElement.closest("[data-track-combo-field]"), inputElement.value);
  };

  const flushPendingMainTrackInputs = () => {
    commitTrackComboInput("supportDsCtgLen", trackSupportDsCtgLenInput, "trackView");
    commitTrackComboInput("primaryDsCtgLen", trackPrimaryDsCtgLenInput, "trackView");
    commitTrackComboInput("minTickUnitKb", trackMinTickUnitKbInput, "trackView");
    commitTrackComboInput("maxTickCount", trackMaxTickCountInput, "trackView");
    commitTrackComboInput("alignmentLength", trackAlignmentLengthInput, "trackView");
    commitTrackComboInput("minIdentityPct", trackIdentityInput, "trackView");
  };

  const bindTrackNumberInput = (field, inputElement, viewKey = "trackView") => {
    if (!inputElement) return;
    const registry = assemblyPageSession.trackNumberInputBindings;
    const getScope = () => {
      const state = store.getState();
      return JSON.stringify([
        state.session?.workspacePath, state.session?.projectId, state.assembly.selectedChrName,
        viewKey === "subviewTrackView"
          ? [state.assembly.subview?.summary?.mode, buildSubviewAnchorStateKey(
            state.assembly.subview?.summary, state.assembly.selectedChrName,
          )] : null,
      ]);
    };
    const scope = getScope();
    bindTrackNumberInputRuntime({
      input: inputElement, field, key: `${store.localViewWindowId || "main"}:${viewKey}:${field}`, registry,
      isCurrentScope: () => registry === assemblyPageSession.trackNumberInputBindings && scope === getScope(),
      readValue: () => resolveTrackPrefValue(resolveTrackPrefs(store.getState().assembly[viewKey]), field),
      commitValue(value, target) {
        target.value = String(value);
        commitTrackComboInput(field, target, viewKey);
      },
      setMenuOpen: (open, target) => setTrackComboOpenState(target.closest("[data-track-combo-field]"), open),
      closeOtherMenus: target => closeTrackComboMenus(
        target.closest("#route-host") || host, target.closest("[data-track-combo-field]"),
      ),
      isMenuOpen: target => target.closest("[data-track-combo-field]")?.classList.contains("is-open"),
    });
  };

  bindTrackNumberInput("supportDsCtgLen", trackSupportDsCtgLenInput, "trackView");
  bindTrackNumberInput("primaryDsCtgLen", trackPrimaryDsCtgLenInput, "trackView");
  bindTrackNumberInput("minTickUnitKb", trackMinTickUnitKbInput, "trackView");
  bindTrackNumberInput("maxTickCount", trackMaxTickCountInput, "trackView");
  bindTrackNumberInput("alignmentLength", trackAlignmentLengthInput, "trackView");
  bindTrackNumberInput("minIdentityPct", trackIdentityInput, "trackView");
  bindTrackNumberInput("minTickUnitKb", subviewTrackMinTickUnitKbInput, "subviewTrackView");
  bindTrackNumberInput("maxTickCount", subviewTrackMaxTickCountInput, "subviewTrackView");
  bindTrackNumberInput("alignmentLength", subviewTrackAlignmentLengthInput, "subviewTrackView");
  bindTrackNumberInput("minIdentityPct", subviewTrackIdentityInput, "subviewTrackView");
  bindTrackNumberInput("minTickUnitKb", finalPathTrackMinTickUnitKbInput, "finalPathTrackView");
  bindTrackNumberInput("maxTickCount", finalPathTrackMaxTickCountInput, "finalPathTrackView");
  bindSupportDatasetPicker({
    select: supportDatasetSelect,
    setOpen: setTrackComboOpenState,
    closeOthers: combo => closeTrackComboMenus(host, combo),
  });
  if (supportDatasetSelect && !supportDatasetSelect[DATASET_SELECT_BOUND]) {
    supportDatasetSelect[DATASET_SELECT_BOUND] = true;
    supportDatasetSelect.addEventListener("change", async () => {
      await applySupportDatasetSelection(host, store, supportDatasetSelect.value);
    });
  }
  bindSupportDatasetPicker({
    select: primaryDatasetSelect,
    setOpen: setTrackComboOpenState,
    closeOthers: combo => closeTrackComboMenus(host, combo),
  });
  if (primaryDatasetSelect && !primaryDatasetSelect[DATASET_SELECT_BOUND]) {
    primaryDatasetSelect[DATASET_SELECT_BOUND] = true;
    primaryDatasetSelect.addEventListener("change", async () => {
      await applyPrimaryTrackDatasetSelection(host, store, primaryDatasetSelect.value);
    });
  }
  queryHostAll(".is-track-picker.is-open").forEach((combo) => {
    syncTrackComboMenuPlacement(combo);
  });

  bindCtgActions(host, store);
  bindSeqActions(host, store);
  // The context menu lives outside the replaceable plot. Reuse the route's
  // delegated owner rather than binding a menu-less handler on every layout.
  const menuHost = localLayout ? host.closest?.("[data-local-view-window]") || host.closest?.("#route-host")
    : mainLayout ? host.closest?.("#route-host") : host;
  bindAssemblyContextMenu(menuHost || host, store);
  bindDeletedMemberChipBoxSelection(host, store);
  bindBandCanvasRuntime(host);
  bindSubviewBandTooltips(host);
  if (isFullPageBinding) {
    bindTrackViewportResize(host, store);
  }
  bindTrackContigDrag(host, store);
  bindSubviewTrackContigDrag(host, store);
  bindTrackBoxSelection(host, store);
  if (isFullPageBinding || (store.localViewRootStore && host.matches?.(".subview-window.is-native"))) {
    bindTrackSelectionHotkeys(host, store);
  }

  if (!options.deferViewportSync) {
    const viewportChanged = bindTrackScrollSync(host, store, { scope: bindingScope });
    if (viewportChanged) {
      rerender(host, store);
      return;
    }
    bindAssemblyViewNavigation(host, store, {
      rerenderAssemblyMainTab, rerenderSubviewPanel, rerenderFinalPathCard,
      persistMainTrackViewState, persistProjectAssemblyViewStateFromStore,
      rememberTrackViewportAnchor, markNextTrackAutoFocusSuppressed,
      toggleMainAlignmentAnchor: deps.toggleMainAlignmentAnchor,
      toggleSubviewAnchorEdge: deps.toggleSubviewAnchorEdge,
    });
  }
  bindSubviewRulerRuntime(host);
  bindStickyCtgLabels(host);

  const state = store.getState();
  const previewChrName = String(state.assembly?.previewRequestedChrName || "").trim();
  if (isFullPageBinding && previewChrName && state.session?.workspacePath && state.session?.projectId) {
    // Consume the target once. A scoped rebind must never repeat navigation,
    // and a cold entry must keep the requested chromosome during bootstrap.
    store.setState({ assembly: { ...state.assembly, previewRequestedChrName: "" } });
    if (!state.assembly.chromosomes.length || state.assembly.loading || state.assembly.error) {
      store.setState({ assembly: { ...store.getState().assembly, selectedChrName: previewChrName } });
      void loadAssemblyView(host, store, { keepCurrentChr: true, keepCurrentCtg: false });
    } else if (state.assembly.selectedChrName !== previewChrName) {
      void selectChromosome(host, store, previewChrName);
    }
    return;
  }
  if (
    isFullPageBinding
    &&
    state.session?.workspacePath &&
    state.session?.projectId &&
    state.assembly.chromosomes.length === 0 &&
    !state.assembly.loading &&
    !state.assembly.error
  ) {
    void loadAssemblyView(host, store, {
      keepCurrentChr: Boolean(state.assembly?.projectExportScrollToBottom),
      keepCurrentCtg: false,
    });
  }
}
import { tAssembly } from "./i18n.js";
