import { subviewSourceAssembly } from "./subview-source-tracks.js";
import { markerCheckboxes } from "./end-marker-projection.js";
import { resolveDatasetColorRole } from "./contig-colors.js";
import { renderEndMarkers } from "./end-markers.js";
import { renderToolbarGroup } from "./toolbar-groups.js";
import { renderTrackIdentity } from "./track-identity.js";
import { hiddenSupportCtgIds } from "./support-visibility-state.js";
import { renderSubviewWorkspace } from "./render-subview-workspace.js";
import { renderAssemblyLocalRestoreStatus } from "./assembly-detail-status.js";
import { sourceIntervalProjectionAttrs } from "./source-interval-projection.js";
import { renderMainAnchorFragments } from "./main-anchor-fragments.js";
import { mainAlignmentKey, mainAlignmentEndpointKey, mainActiveAnchorKeys, renderMainAlignmentAnchors } from "./main-alignment-anchors.js";
import { describeMainMemberLocalState, resolveMainMemberSourceRange, resolveMainMemberCardName } from "./main-member-local-state.js";
import { bandBoundaryAnchors } from "./contig-split-boundary.js";
import { renderManualSplitMarkers } from "./source-fragment-layout.js";
import { setTrackDragGroupOffsets } from "./source-fragment-drag.js";
import { renderViewTickControl } from "./view-navigation-ui.js";
import { resolveFullRangeVisibleSpan } from "./view-navigation-state.js";
import { renderSourceGapConnections, sourceFragmentDragAttrs } from "./source-fragment-layout.js";
import { renderNRegionMarkersForTrackCtg } from "./n-region-markers.js";
import { getGraphFontSize } from "../../../services/app-settings.js";
import {
  readHitIdentityPct, alignmentBandSvgAttrs, alignmentBandTooltipMetrics,
  sortAlignmentBands, renderAlignmentIdentityLegend,
} from "./alignment-band-style.js";
import { buildDualTrackModel, createReferenceRowPlacer, MIN_ADJACENT_GAP_PX } from "./track-layout.js";
import { splitReferenceBandHit } from "./reference-band-segments.js";
import {
  ALIGNMENT_LENGTH_OPTIONS,
  IDENTITY_PCT_OPTIONS,
  MAX_TICK_COUNT_OPTIONS,
  MIN_TICK_UNIT_KB_OPTIONS,
  SUPPORT_DS_CTG_LEN_BP_OPTIONS,
  normalizeNonNegativeInt,
  normalizePositiveInt,
  resolveTrackInnerWidthFromScale,
  resolveTickBpFromScale,
  resolveTrackPrefs,
} from "./track-prefs.js";
import {
  buildSubviewTrackDragOffsetKey,
  buildTrackDragOffsetKey,
  filterPrimaryTrackSelectionCtgIds,
  normalizeDeletedCtgRecordIds,
  normalizeSupportDatasetId,
  normalizeSupportMirroredCtgs,
  normalizeTrackDragOffsets,
  normalizeTrackRole,
  normalizeTrackSelectionCtgIds,
  normalizeSubviewTrackDragOffsets,
} from "./selection-state.js";
import {
  buildSupportSubviewCtgPool,
  buildPhasedSubviewCtgPool,
  buildPhasedSubviewCtgHits,
  getSubviewState as getSubviewStateImpl,
  getSubviewTrackSelections,
  resolveSubviewCtgOrientValue,
  normalizeSubviewTrackSelectionItem,
  normalizeSubviewTrackSource,
} from "./subview-state.js";
import {
  filterSupportCtgsBySupportDsCtgLenRules,
  getSupportDsCtgLenRulesForChr,
  hasAdvancedSupportDsCtgLenRules,
} from "./support-ds-ctg-len-rules.js";
import {
  buildMainTrackDatasetOptions,
  resolvePrimaryTrackDatasetId,
} from "./support-dataset-options.js";
import { renderAssemblyFinalPathCard as renderAssemblyFinalPathCardImpl } from "./render-final-path.js";
import {
  buildTrackCtgHoverTitle,
  resolveBoundedTrackCtgLabelPlacement,
  resolveTrackCtgDisplayName,
  resolveTrackCtgLabelLeftBoundary,
  resolveTrackCtgLabelText,
  resolveTrackCtgLabelRightBoundary,
  resolveTrackCtgOrient,
  resolveTrackCtgVisibleName,
} from "./track-label-geometry.js";
import { formatBpIntervalEnUs } from "./number-format.js";
import {
  buildEmptyTrackModelLike,
  buildCollinearityBandPoints,
  buildTrackBpX,
  buildTrackHitRect,
  buildTrackHitRectWithinCtgDisplay,
  buildTrackRect,
  buildTrackRectsWithMinGap,
  buildTrackReferenceWidth,
  buildTrackTickItems,
  isTrackTickLabelOverlap,
  renderSubviewVirtualRuler,
  resolveHitIdentityPct,
  resolveMaxTrackEndBp,
  roundTrackMetric,
  sortTrackEntriesForRender,
} from "./track-render-geometry.js";
import {
  createAssemblySubviewRenderer,
  getCachedFilteredRefSubviewCtgs,
  getSubviewSlotToken,
} from "./render-subview.js";
import { buildGrtResultPlan, resolveGrtResultContext } from "./grt-result-state.js";
import { buildGrtResultScene, renderGrtResultOverlayGroup } from "./grt-result-render.js";
import { renderGrtResultControls } from "./grt-result-controls.js";

export {
  __testBuildFilteredRefSubviewCtgs,
  __testPairRefSubviewSegmentsWithCache,
} from "./render-subview.js";
export { roundTrackMetric } from "./track-render-geometry.js";

function escapeSourceTagHtml(value) {
  return String(value ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

const DEFAULT_TRACK_VIEWPORT_PX = 1200;

function resolveTrackCtgOrientValue(ctg) {
  return resolveSubviewCtgOrientValue(ctg);
}

function resolveDerivedSourceLabel(ctg) {
  const source = String(ctg?.derivedSource || "").trim();
  return source || (ctg?.derivedTargetDatasetId ? "derived" : "");
}

function resolveDerivedSourceClass(sourceLabel) {
  const normalized = String(sourceLabel || "").trim().toLowerCase();
  if (normalized === "gapfiller") return " is-source-gapfiller";
  if (normalized === "telseeker") return " is-source-telseeker";
  return " is-source-derived";
}

function resolveDerivedSourceColor(sourceLabel) {
  const normalized = String(sourceLabel || "").trim().toLowerCase();
  if (normalized === "gapfiller" || normalized === "telseeker" || normalized === "derived") {
    return "";
  }
  if (!normalized) {
    return "";
  }
  let hash = 0;
  for (let index = 0; index < normalized.length; index += 1) {
    hash = (hash * 31 + normalized.charCodeAt(index)) >>> 0;
  }
  const hue = hash % 360;
  return `hsl(${hue}, 72%, 32%)`;
}

function renderDerivedSourceSvgTag(ctg) {
  const sourceLabel = resolveDerivedSourceLabel(ctg);
  if (!sourceLabel) {
    return "";
  }
  const color = resolveDerivedSourceColor(sourceLabel);
  const styleAttr = color ? ` style="fill:${escapeSourceTagHtml(color)}"` : "";
  return `<tspan class="track-ctg-source-tag${resolveDerivedSourceClass(sourceLabel)}"${styleAttr}> [${escapeSourceTagHtml(sourceLabel)}]</tspan>`;
}

function renderDerivedSourceHtmlTag(ctg) {
  const sourceLabel = resolveDerivedSourceLabel(ctg);
  if (!sourceLabel) {
    return "";
  }
  const color = resolveDerivedSourceColor(sourceLabel);
  const styleAttr = color ? ` style="color:${escapeSourceTagHtml(color)}"` : "";
  return `<span class="ctg-chip-source-tag${resolveDerivedSourceClass(sourceLabel)}"${styleAttr}>[${escapeSourceTagHtml(sourceLabel)}]</span>`;
}



function createRenderTracksRenderer(deps = {}) {
  const {
    escapeAttr,
    escapeHtml,
    formatBp,
    getAssemblyI18n,
    getCurrentProject,
    getDatasetNameById,
    getMeasuredTrackViewportPx: getMeasuredTrackViewportPxImpl,
    getMainTrackDatasetOptions = null,
    getSupportDatasetOptions,
    getMainTrackDragPreviewOffset = () => null,
    getSubviewTrackDragPreview = () => null,
  } = deps;
  if (
    typeof escapeAttr !== "function"
    || typeof escapeHtml !== "function"
    || typeof formatBp !== "function"
    || typeof getAssemblyI18n !== "function"
    || typeof getCurrentProject !== "function"
    || typeof getDatasetNameById !== "function"
    || typeof getSupportDatasetOptions !== "function"
  ) {
    throw new Error("render-tracks.js missing required render dependencies");
  }

  function getMeasuredTrackViewportPx(role = "primary") {
    const value = Number(getMeasuredTrackViewportPxImpl?.(role));
    return Number.isFinite(value) && value > 0 ? value : DEFAULT_TRACK_VIEWPORT_PX;
  }

  const {
    renderSubviewSelectionPanel,
    renderTrackBandCanvasLayer,
    resolveTrackHitDisplayReversed,
    resolveTrackRenderableHits,
  } = createAssemblySubviewRenderer({
    escapeAttr,
    escapeHtml,
    formatBpInterval,
    getSubviewTrackDragPreview,
    getMeasuredTrackViewportPx,
    renderTrackNumberInput,
    resolveSubviewTrackDragOffsetBp,
    resolveSubviewTrackDragOffsetPx,
    resolveSubviewTrackSelectionLabel,
    resolveTrackToneClass,
  });

  function getSelectedChromosome(assembly) {
    const selectedChrName = String(assembly?.selectedChrName || "").trim();
    if (!selectedChrName || !Array.isArray(assembly?.chromosomes)) {
      return null;
    }
    return (
      assembly.chromosomes.find((chromosome) => String(chromosome?.chrName || "").trim() === selectedChrName) ||
      null
    );
  }

  function resolveReferenceTrackLabel(selectedChrName) {
    if (!selectedChrName) {
      return "ref_chr1";
    }
    const lowered = String(selectedChrName).trim().toLowerCase();
    let suffix = lowered.startsWith("chr") ? lowered.slice(3) : lowered;
    suffix = suffix.replace(/^[_\-\s]+/, "");
    if (/^\d+$/.test(suffix)) {
      suffix = String(Number(suffix));
    }
    return suffix ? `ref_chr${suffix}` : "ref_chr1";
  }


  function memberSourceRangeText(ctg, i18n) {
    const range = resolveMainMemberSourceRange(ctg);
    return range ? i18n.page.memberSourceRange.replace("{start}", range.sourceStart.toLocaleString()).replace("{end}", range.sourceEnd.toLocaleString()) : "";
  }
  function memberLocalDetail(ctg, assembly, i18n) {
    const detail = describeMainMemberLocalState(ctg, assembly);
    if (!detail) return null;
    const label = i18n.page.localMemberNotes[detail.kind].replace("{count}", detail.count)
      .replace("{retained}", Number(detail.retainedBp || 0).toLocaleString()).replace("{total}", Number(detail.totalBp || 0).toLocaleString());
    const ranges = detail.ranges.map(([start, end]) => `${start.toLocaleString()}–${end.toLocaleString()}`).join(", ");
    return { kind: detail.kind, label: detail.kind === "partial" ? i18n.page.localMemberPartialShort : label,
      tooltip: `${label}\n${i18n.page.localMemberNotes.detail}${ranges ? ` ${ranges}` : ""}` };
  }
  function memberLocalAnnotation(ctg, assembly, i18n) {
    const detail = memberLocalDetail(ctg, assembly, i18n);
    return detail ? `<span class="ctg-chip-local-badge" data-main-member-local-state="${escapeAttr(detail.kind)}">${escapeHtml(detail.label)}</span>` : "";
  }
  function memberTooltip(ctg, assembly, i18n, name, extra = []) {
    const sourceLength = Number(ctg.sourceFragment?.sourceLength || ctg.sourceRange?.sourceLength || 0);
    return [name, `${i18n.page.memberContigLength}: ${formatBp(ctg.totalLength)}`,
      sourceLength > 0 ? `${i18n.page.finalPathSourceLength}: ${formatBp(sourceLength)}` : "",
      memberSourceRangeText(ctg, i18n), resolveDerivedSourceLabel(ctg),
      memberLocalDetail(ctg, assembly, i18n)?.tooltip,
      ctg.grtSourceCardKey ? `${i18n.grt.refStatus}: ${ctg.grtRefAlignmentStatus || "-"}; ${i18n.grt.anchorSource}: ${ctg.grtPlacementMode === "refinement" ? i18n.grt.refinementContextAnchor : i18n.grt.grtFinalPathAnchor}; ${ctg.grtPlacementMode || "normal"}` : "",
      ...extra].filter(Boolean).join("\n");
  }
  function memberChipBody(ctg, visibleName, i18n, { nameClass = "", tags = [], localAnnotation = "" } = {}) {
    const shortName = resolveMainMemberCardName(ctg, visibleName);
    const states = [...tags, localAnnotation].filter(Boolean);
    return `<strong class="ctg-chip-heading"><span class="ctg-chip-name ${nameClass}">${escapeHtml(shortName)}</span></strong>
      <span class="ctg-chip-details"><span class="ctg-chip-length">${formatBp(ctg.totalLength)}</span>${states.length ? `<span class="ctg-chip-tags" data-member-state-count="${states.length}">${states.join("")}${states.length > 1 ? `<span class="ctg-chip-more-states">+${states.length - 1}</span>` : ""}</span>` : ""}</span>`;
  }
  function buildDeletedCtgChips(items, selectedRecordIds = new Set(), i18n) {
    const list = Array.isArray(items) ? items : [];
    if (!list.length) {
      return "";
    }
    const selectedSet = selectedRecordIds instanceof Set
      ? selectedRecordIds
      : new Set(normalizeDeletedCtgRecordIds(Array.from(selectedRecordIds || [])));
    const chips = list
      .map((item) => {
        const deletedCtgRecordId = normalizeSupportDatasetId(item?.deletedCtgRecordId);
        if (!deletedCtgRecordId) {
          return "";
        }
        const assemblyCtgId = normalizeSupportDatasetId(item?.assemblyCtgId) || "-";
        const totalLength = normalizePositiveInt(item?.totalLength) ?? 0;
        const fullName = resolveTrackCtgDisplayName(item, assemblyCtgId);
        const visibleName = resolveTrackCtgVisibleName(item, assemblyCtgId);
        const selectedClass = selectedSet.has(deletedCtgRecordId) ? "is-multi-selected" : "";
        return `
        <button
          type="button"
          class="ctg-chip ${selectedClass}"
          data-deleted-ctg-record-id="${deletedCtgRecordId}"
          data-deleted-assembly-ctg-id="${escapeAttr(String(assemblyCtgId))}"
          data-member-tooltip="${escapeAttr(memberTooltip({ ...item, totalLength }, {}, i18n, fullName))}"
          aria-label="${escapeAttr(memberTooltip({ ...item, totalLength }, {}, i18n, fullName))}"
        >
          ${memberChipBody({ ...item, totalLength }, visibleName, i18n, { nameTitle: fullName })}
        </button>
      `;
      })
      .filter((item) => item)
      .join("");
    if (!chips) {
      return "";
    }
    return `<div class="assembly-members-panel-head chip-group-separator">
      <span class="assembly-members-panel-title-inline">
        <strong>${escapeHtml(i18n.page.deletedMembersTitle)}</strong>
        <button
          type="button"
          class="assembly-members-icon-action"
          data-restore-all-deleted-ctgs="1"
          aria-label="${escapeAttr(i18n.page.restoreAllDeletedMembers)}"
          data-app-tooltip="${escapeAttr(i18n.page.restoreAllDeletedMembers)}"
        >
          ↶
        </button>
      </span>
    </div>${chips}`;
  }

  function renderAssemblyStatusToast(assembly) {
    const parts = [];
    if (assembly?.actionStatus) {
      parts.push(`<p class="muted">${escapeHtml(assembly.actionStatus)}</p>`);
    }
    if (assembly?.actionError) {
      parts.push(`<p class="error-text">${escapeHtml(assembly.actionError)}</p>`);
    }
    if (assembly?.error) {
      parts.push(`<p class="error-text">${escapeHtml(assembly.error)}</p>`);
    }
    if (!parts.length) {
      return "";
    }
    return `
    <div class="assembly-status-toast-wrap" aria-live="polite">
      ${parts.join("")}
    </div>
  `;
  }

  function formatBpInterval(start, end) {
    return formatBpIntervalEnUs(start, end);
  }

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

  function resolveSupportDatasetLabelById(supportContext, datasetId) {
    const normalizedDatasetId = normalizeSupportDatasetId(datasetId);
    const selectedSupportDatasetId = normalizeSupportDatasetId(supportContext?.supportDatasetId);
    const selectedSupportName = String(supportContext?.supportDatasetName || "").trim();
    if (
      normalizedDatasetId !== null
      && selectedSupportDatasetId !== null
      && normalizedDatasetId === selectedSupportDatasetId
      && selectedSupportName
    ) {
      return selectedSupportName;
    }
    const optionLabel = (Array.isArray(supportContext?.supportDatasetOptions) ? supportContext.supportDatasetOptions : [])
      .find((item) => normalizeSupportDatasetId(item?.datasetId) === normalizedDatasetId)?.label || "";
    if (optionLabel) {
      return String(optionLabel);
    }
    const mirrorDatasetName = (Array.isArray(supportContext?.supportMirrorCtgs) ? supportContext.supportMirrorCtgs : [])
      .find((entry) => normalizeSupportDatasetId(entry?.datasetId) === normalizedDatasetId)?.datasetName || "";
    if (mirrorDatasetName) {
      return String(mirrorDatasetName);
    }
    if (normalizedDatasetId !== null) {
      return `ds-${normalizedDatasetId}`;
    }
    return selectedSupportName;
  }

  function resolveSubviewTrackSelectionLabel(trackSelection, supportContext, i18n, { compact = false } = {}) {
    const normalizedSelection = normalizeSubviewTrackSelectionItem(trackSelection);
    if (!normalizedSelection) {
      return "";
    }
    if (normalizedSelection.role === "ref") {
      return String(supportContext?.refTrackLabel || "ref");
    }
    if (normalizedSelection.role === "phased") {
      const track = (Array.isArray(supportContext?.phasedChrTracks) ? supportContext.phasedChrTracks : [])
        .find((item) =>
          normalizeSupportDatasetId(item?.phasedTrackId) === normalizeSupportDatasetId(normalizedSelection.phasedTrackId),
        );
      const key = String(track?.label || normalizedSelection.haplotypeKey || normalizedSelection.phasedTrackId || "phased");
      return i18n.trackControls.phasedTrackLabel.replace("{key}", key);
    }
    if (normalizedSelection.role !== "support") {
      const primaryName = String(supportContext?.primaryDatasetName || "").trim();
      return primaryName
        ? (compact ? i18n.trackControls.primaryTrackLabelCompactWithName : i18n.trackControls.primaryTrackLabelWithName).replace("{name}", primaryName)
        : (compact ? i18n.trackControls.primaryTrackLabelCompact : i18n.trackControls.primaryTrackLabel);
    }
    const supportName = resolveSupportDatasetLabelById(supportContext, normalizedSelection.datasetId);
    if (normalizedSelection.source === "mirror" || normalizedSelection.isMirror) {
      return supportName
        ? i18n.trackControls.mirrorTrackLabelWithName.replace("{name}", supportName)
        : i18n.trackControls.mirrorTrackLabel;
    }
    return supportName
      ? (compact ? i18n.trackControls.supportTrackLabelCompactWithName : i18n.trackControls.supportTrackLabelWithName).replace("{name}", supportName)
      : (compact ? i18n.trackControls.supportTrackLabelCompact : i18n.trackControls.supportTrackLabel);
  }

  function resolveTrackToneClass(role, datasetInfo = null, supportContext = null) {
    const normalizedRole = normalizeTrackRole(role);
    if (normalizedRole === "ref") {
      return " is-ref";
    }
    const colorRole = resolveDatasetColorRole({
      datasetId: datasetInfo?.datasetId,
      datasetName: datasetInfo?.datasetName,
      projectPrimaryDatasetId: supportContext?.projectPrimaryDatasetId,
      projectPrimaryDatasetName: supportContext?.projectPrimaryDatasetName,
      role: normalizedRole,
    });
    return colorRole === "companion" ? " is-companion" : "";
  }

  function getSubviewState(assembly) {
    return getSubviewStateImpl(assembly);
  }

  function renderAssemblyLoadingCurtain(assembly, i18n) {
    const loadingText = String(assembly?.summary || i18n.status?.loadingChromosomes || "Loading...");
    return `
      <div class="assembly-loading-curtain" data-assembly-loading-curtain="1" aria-busy="true" aria-live="polite">
        <div class="assembly-loading-panel">
          <div class="assembly-loading-spinner" aria-hidden="true"></div>
          <p class="assembly-loading-text">${escapeHtml(loadingText)}</p>
        </div>
      </div>
    `;
  }


  function renderAssemblyScopeControls(state, memberChips = "") {
    const assembly = state.assembly, i18n = getAssemblyI18n(state);
    const membersOpen = assembly.membersCardCollapsed === false && !assembly.loading;
    const membersTitle = i18n.page.membersCardTitle;
    const memberScopeKey = JSON.stringify([state.session?.workspacePath, state.session?.projectId, assembly.selectedChrName]);
    return { members: `<article class="assembly-members-panel assembly-members-panel-inline${membersOpen ? "" : " is-collapsed"}" data-assembly-popup="members" data-assembly-scope-key="${escapeAttr(memberScopeKey)}">
        <div class="assembly-members-panel-head"><button type="button" class="button ghost assembly-members-trigger" data-members-card-toggle="1" aria-controls="assembly-members-panel-popover" aria-expanded="${membersOpen}" ${assembly.loading ? "disabled" : ""}>
          <strong>${escapeHtml(membersTitle)}</strong><span data-popup-chevron aria-hidden="true">${membersOpen ? "▴" : "▾"}</span>
        </button></div>
        <div id="assembly-members-panel-popover" class="assembly-members-popover assembly-scope-popover" role="region" aria-labelledby="assembly-members-popover-title" ${membersOpen ? "" : "hidden"}>
          <div class="assembly-members-popover-tools"><strong id="assembly-members-popover-title">${escapeHtml(membersTitle)}</strong><button type="button" class="button ghost tiny" data-reset-members-state="1" aria-label="${escapeAttr(i18n.page.resetMembersState)}" data-app-tooltip="${escapeAttr(i18n.page.resetMembersState)}">↺ ${escapeHtml(i18n.page.resetMembersStateLabel)}</button></div>
          <div class="ctg-chip-grid assembly-member-chip-region">${memberChips}</div>
        </div>
      </article>` };
  }

  function renderMainMemberChips(assembly, i18n) {
  const selectedDeletedRecordIds = new Set(
    normalizeDeletedCtgRecordIds(assembly.selectedDeletedCtgRecordIds),
  );
  const hiddenPrimaryCtgIdSet = new Set(
    filterPrimaryTrackSelectionCtgIds(assembly.hiddenPrimaryCtgIds, assembly),
  );
  const selectedPrimaryTrackCtgIdSet = new Set(
    filterPrimaryTrackSelectionCtgIds(assembly.trackSelectedCtgIds, assembly),
  );
  const historyHighlightCtgId = normalizeSupportDatasetId(assembly.historyHighlightCtgId);
  const ctgChips = assembly.chrCtgs.length
    ? assembly.chrCtgs
        .map((ctg) => {
          const active = ctg.assemblyCtgId === assembly.selectedCtgId ? "is-active" : "";
          const selectedClass = selectedPrimaryTrackCtgIdSet.has(Number(ctg.assemblyCtgId)) ? " is-multi-selected" : "";
          const hiddenClass = hiddenPrimaryCtgIdSet.has(Number(ctg.assemblyCtgId)) ? " is-hidden-contig" : "";
          const historyHighlightClass = historyHighlightCtgId === Number(ctg.assemblyCtgId)
            ? " is-history-highlighted"
            : "";
          const hiddenTag = hiddenClass
            ? ` <span class="ctg-chip-hidden-tag">${escapeHtml(i18n.page.deletedHiddenTag)}</span>`
            : "";
          const localAnnotation = memberLocalAnnotation(ctg, assembly, i18n);
          const fullName = resolveTrackCtgDisplayName(ctg, ctg.assemblyCtgId);
          const visibleName = resolveTrackCtgVisibleName(ctg, ctg.assemblyCtgId);
          const sourceTagMarkup = renderDerivedSourceHtmlTag(ctg);
          const grtStatusMarkup = ctg.grtSourceCardKey
            ? `<span class="grt-status-badge is-${escapeAttr(ctg.grtPlacementMode || "normal")}">${escapeHtml(ctg.grtPlacementMode || "normal")}</span>`
            : "";
          const coAssignedChrNames = Array.isArray(ctg.coAssignedChrNames)
            ? ctg.coAssignedChrNames
                .map((chrName) => String(chrName || "").trim())
                .filter(Boolean)
            : [];
          const coAssignedTooltip = coAssignedChrNames.length
            ? i18n.page.coAssignedChrTooltip.replace("{chrNames}", coAssignedChrNames.join(", "))
            : "";
          const nameTitle = [fullName, coAssignedTooltip].filter(Boolean).join("\n");
          return `<button class="ctg-chip ${active}${selectedClass}${hiddenClass}${historyHighlightClass}" data-assembly-ctg-id="${ctg.assemblyCtgId}" data-track-focus-mode="start" type="button" data-member-tooltip="${escapeAttr(memberTooltip(ctg, assembly, i18n, nameTitle, hiddenClass ? [i18n.page.deletedHiddenTag] : []))}" aria-label="${escapeAttr(nameTitle).replaceAll("\n", "&#10;")}">
            ${memberChipBody(ctg, visibleName, i18n, { nameClass: coAssignedTooltip ? "is-coassigned" : "",
              tags: [sourceTagMarkup, grtStatusMarkup, hiddenTag], localAnnotation })}
          </button>`;
        })
        .join("")
    : `<div class="muted">${escapeHtml(i18n.noContigsInChr)}</div>`;
  const deletedCtgChips = buildDeletedCtgChips(assembly.deletedCtgs, selectedDeletedRecordIds, i18n);
  const combinedMemberChips = `${ctgChips}${deletedCtgChips}`;
  return combinedMemberChips;
  }

  function renderAssemblyMainMembersPanel(state) {
    return renderAssemblyScopeControls(state, renderMainMemberChips(state.assembly, getAssemblyI18n(state))).members;
  }

  function renderAssemblyMainTab(state, options = {}) {
  const assembly = state.assembly;
  const session = state.session || {};
  const i18n = getAssemblyI18n(state);
  if (assembly.loading) {
    const scopeControls = renderAssemblyScopeControls(state);
    return `
      <section class="assembly-track-content-stack is-loading">
        <section class="card assembly-main-view">
          ${renderAssemblyStatusToast(assembly)}
          <div class="assembly-track-unified assembly-track-panel assembly-track-loading-shell">
            ${renderAssemblyMainViewHeader({ scopeControls, i18n,
              inlineControls: renderMainTrackToolbar("", i18n) })}
          </div>
        </section>
        ${renderAssemblyLoadingCurtain(assembly, i18n)}
      </section>
    `;
  }
  if (assembly.error && !(Array.isArray(assembly.chromosomes) && assembly.chromosomes.length)) {
    return `
      <article class="card assembly-load-error" role="alert">
        <h4>${escapeHtml(i18n.status.assemblyLoadFailed)}</h4>
        <p class="error-text">${escapeHtml(assembly.error)}</p>
        <button type="button" class="button ghost tiny" data-assembly-load-retry="1">${escapeHtml(i18n.status.retryAssemblyLoad)}</button>
      </article>
    `;
  }
  function resolveMainTrackDatasetOptions(state, currentProject, supportDatasetOptions = []) {
    const base = typeof getMainTrackDatasetOptions === "function"
      ? getMainTrackDatasetOptions(state, currentProject)
      : buildMainTrackDatasetOptions(currentProject, state.initializer?.datasets || []);
    const merged = [];
    const seen = new Set();
    for (const item of [...(Array.isArray(base) ? base : []), ...(Array.isArray(supportDatasetOptions) ? supportDatasetOptions : [])]) {
      const datasetId = normalizeSupportDatasetId(item?.datasetId);
      if (datasetId === null || seen.has(datasetId)) {
        continue;
      }
      seen.add(datasetId);
      merged.push({
        datasetId,
        label: item?.label || getDatasetNameById(state.initializer?.datasets || [], datasetId) || `ds-${datasetId}`,
      });
    }
    return merged;
  }

  function resolveDatasetDisplayLabel(state, datasetId, options = []) {
    const normalizedId = normalizeSupportDatasetId(datasetId);
    if (normalizedId === null) {
      return "";
    }
    const matchedOption = (Array.isArray(options) ? options : []).find(
      (item) => normalizeSupportDatasetId(item?.datasetId) === normalizedId,
    );
    if (matchedOption?.label) {
      return matchedOption.label;
    }
    const matchedDataset = (Array.isArray(state.initializer?.datasets) ? state.initializer.datasets : []).find(
      (item) => Number(item?.datasetId) === normalizedId,
    );
    return matchedDataset?.displayName || getDatasetNameById(state.initializer?.datasets || [], normalizedId) || "";
  }

  const currentProject = getCurrentProject(state);
  const selectedChromosome = getSelectedChromosome(assembly);
  const supportDatasetOptions = getSupportDatasetOptions(state, currentProject);
  const mainTrackDatasetOptions = resolveMainTrackDatasetOptions(state, currentProject, supportDatasetOptions);
  const supportDatasetId = normalizeSupportDatasetId(assembly.supportDatasetId);
  const projectPrimaryDatasetId = normalizeSupportDatasetId(currentProject?.primaryDatasetId);
  const projectPrimaryDatasetName = resolveDatasetDisplayLabel(
    state,
    projectPrimaryDatasetId,
    mainTrackDatasetOptions,
  );
  const primaryTrackDatasetId = resolvePrimaryTrackDatasetId(assembly, currentProject);
  const primaryDatasetName = resolveDatasetDisplayLabel(
    state,
    primaryTrackDatasetId,
    mainTrackDatasetOptions,
  );
  const supportDatasetName = resolveDatasetDisplayLabel(
    state,
    supportDatasetId,
    mainTrackDatasetOptions,
  );
  const trackPrefs = resolveTrackPrefs(assembly.trackView);
  const subviewTrackPrefs = resolveTrackPrefs(assembly.subviewTrackView || assembly.trackView);
  // Completed windows own their selection. Main only displays an unfinished draft.
  const subview = getSubviewStateImpl(assembly.subviewWorkspace
    ? { subview: assembly.subviewWorkspace.pendingSelection } : assembly);
  const grtResultContext = resolveGrtResultContext(assembly);
  const grtResultPlan = grtResultContext.available
    ? buildGrtResultPlan(grtResultContext.baselineEntry)
    : null;
  const supportDsCtgLenBp = Math.max(0, normalizeNonNegativeInt(trackPrefs.supportDsCtgLen) ?? 0);
  const primaryDsCtgLenBp = Math.max(0, normalizeNonNegativeInt(trackPrefs.primaryDsCtgLen) ?? 0);
  const selectedChrName = String(assembly.selectedChrName || "").trim();
  const supportDsCtgLenRules = getSupportDsCtgLenRulesForChr(
    assembly.supportDsCtgLenRulesByChr,
    selectedChrName,
    { chrLength: selectedChromosome?.chrLength },
  );
  const supportTrackCtgs = supportDatasetId
    ? filterSupportCtgsBySupportDsCtgLenRules(assembly.supportChrCtgs || [], {
        rules: supportDsCtgLenRules,
        defaultSupportDsCtgLen: supportDsCtgLenBp,
        chrLength: selectedChromosome?.chrLength,
      })
    : [];
  const primaryTrackCtgs = filterSupportCtgsBySupportDsCtgLenRules(assembly.chrCtgs || [], {
    rules: [],
    defaultSupportDsCtgLen: primaryDsCtgLenBp,
    chrLength: selectedChromosome?.chrLength,
  });
  const trackModel = buildDualTrackModel({
    primaryCtgs: primaryTrackCtgs,
    companionCtgs: supportTrackCtgs,
    selectedPrimaryCtgId: assembly.selectedCtgId,
    selectedCompanionCtgId: assembly.selectedCtgId,
    prefs: trackPrefs,
    preserveInputOrder: true,
    mainView: assembly,
  });
  const supportMirroredCtgs = buildSupportMirroredCtgsForRender({
    supportMirroredCtgs: assembly.supportMirroredCtgs,
    selectedChrName,
    supportDatasetId,
    supportDatasetName,
    supportModelCtgs: trackModel.companion?.ctgs || [],
    supportDatasetOptions: mainTrackDatasetOptions,
  });
  const subviewPanel = options.includeSubview === false
    ? ""
    : renderAssemblySubviewPanel(state);
  const combinedMemberChips = ""; // Members are loaded on demand from the track-label menu.
  const historyHighlightCtgId = normalizeSupportDatasetId(assembly.historyHighlightCtgId);
  const finalPathCard = options.includeFinalPath === false
    ? ""
    : renderAssemblyFinalPathCardImpl(state, deps);
  return `
      <section class="assembly-track-content-stack">
        <section class="card assembly-main-view">
          ${renderAssemblyStatusToast(assembly)}
          ${renderAssemblyTracks({
            scopeControls: renderAssemblyScopeControls(state, combinedMemberChips),
            model: trackModel,
            mainAnchorKeys: mainActiveAnchorKeys(assembly),
            hasPrimaryData: assembly.chrCtgs.length > 0,
            hasSupportTrack: supportDatasetId !== null,
            primaryDatasetName,
            primaryTrackDatasetId,
            projectPrimaryDatasetId,
            projectPrimaryDatasetName,
            supportDatasetName,
            mainTrackDatasetOptions,
            supportDatasetOptions,
            supportDatasetId,
            hasSupportDatasetOptions: supportDatasetOptions.length > 0,
            selectedChrName: assembly.selectedChrName,
            chrLength: normalizePositiveInt(selectedChromosome?.chrLength),
            supportDsCtgLenRules,
            supportDsCtgLenRulesDialogOpen: assembly.supportDsCtgLenRulesDialogOpen === true,
            refTrackMembers: assembly.refTrackMembers,
            trackPrefs,
            subview,
            selectionCtgIds: assembly.trackSelectedCtgIds,
            hiddenPrimaryCtgIds: assembly.hiddenPrimaryCtgIds,
            dragOffsets: getMainTrackDragPreviewOffset(state)
              ? setTrackDragGroupOffsets(assembly.trackDragOffsets, getMainTrackDragPreviewOffset(state))
              : assembly.trackDragOffsets,
            supportMirroredCtgs,
            activeHitsTrackKey: assembly.activeHitsTrackKey,
            phasedAssemblyEnabled: Boolean(currentProject?.phasedAssemblyEnabled),
            phasedChrTracks: assembly.phasedChrTracks,
            grtResultContext,
            grtResultPlan,
            grtResultToast: assembly.grtResultToast,
            mainViewHistory: assembly.mainViewHistory,
            historyHighlightCtgId,
            i18n,
          })}
          ${subviewPanel}
        </section>
        ${finalPathCard}
      </section>
  `;
}

  function renderAssemblySubviewPanel(state) {
    return renderSubviewWorkspace(state, getAssemblyI18n(state).subview, renderSingleSubviewPanel);
  }

  function renderSingleSubviewPanel(state) {
    const assembly = subviewSourceAssembly(state.assembly);
    const i18n = getAssemblyI18n(state);
    const restoring = renderAssemblyLocalRestoreStatus(assembly, i18n);
    if (restoring) return restoring;
    const currentProject = getCurrentProject(state);
    const supportDatasetOptions = getSupportDatasetOptions(state, currentProject);
    const mainTrackDatasetOptions = typeof getMainTrackDatasetOptions === "function"
      ? getMainTrackDatasetOptions(state, currentProject)
      : buildMainTrackDatasetOptions(currentProject, state.initializer?.datasets || []);
    const allTrackDatasetOptions = mainTrackDatasetOptions.length
      ? mainTrackDatasetOptions
      : supportDatasetOptions;
    const supportDatasetId = normalizeSupportDatasetId(assembly.supportDatasetId);
    const primaryTrackDatasetId = resolvePrimaryTrackDatasetId(assembly, currentProject);
    const primaryDatasetName =
      allTrackDatasetOptions.find((item) => item.datasetId === primaryTrackDatasetId)?.label
      || getDatasetNameById(state.initializer?.datasets || [], primaryTrackDatasetId);
    const selectedSupportDataset =
      allTrackDatasetOptions.find((item) => item.datasetId === supportDatasetId)
      || supportDatasetOptions.find((item) => item.datasetId === supportDatasetId)
      || null;
    const selectedChromosome = getSelectedChromosome(assembly);
    const trackPrefs = resolveTrackPrefs(assembly.trackView);
    const subviewTrackPrefs = resolveTrackPrefs(assembly.subviewTrackView || assembly.trackView);
    const subview = getSubviewStateImpl(assembly);
    const supportDsCtgLenBp = Math.max(0, normalizeNonNegativeInt(trackPrefs.supportDsCtgLen) ?? 0);
    const primaryDsCtgLenBp = Math.max(0, normalizeNonNegativeInt(trackPrefs.primaryDsCtgLen) ?? 0);
    const selectedChrName = String(assembly.selectedChrName || "").trim();
    const supportDsCtgLenRules = getSupportDsCtgLenRulesForChr(
      assembly.supportDsCtgLenRulesByChr,
      selectedChrName,
      { chrLength: selectedChromosome?.chrLength },
    );
    const supportTrackCtgs = supportDatasetId
      ? filterSupportCtgsBySupportDsCtgLenRules(assembly.supportChrCtgs || [], {
          rules: supportDsCtgLenRules,
          defaultSupportDsCtgLen: supportDsCtgLenBp,
          chrLength: selectedChromosome?.chrLength,
        })
      : [];
    const primaryTrackCtgs = filterSupportCtgsBySupportDsCtgLenRules(assembly.chrCtgs || [], {
      rules: [],
      defaultSupportDsCtgLen: primaryDsCtgLenBp,
      chrLength: selectedChromosome?.chrLength,
    });
    const trackModel = buildDualTrackModel({
      primaryCtgs: primaryTrackCtgs,
      companionCtgs: supportTrackCtgs,
      selectedPrimaryCtgId: assembly.selectedCtgId,
      selectedCompanionCtgId: assembly.selectedCtgId,
      prefs: trackPrefs,
      preserveInputOrder: true,
      mainView: assembly,
    });
    const supportMirroredCtgs = buildSupportMirroredCtgsForRender({
      supportMirroredCtgs: assembly.supportMirroredCtgs,
      selectedChrName,
      supportDatasetId,
      supportDatasetName: selectedSupportDataset?.label || "",
      supportModelCtgs: trackModel.companion?.ctgs || [],
      supportDatasetOptions: allTrackDatasetOptions,
    });
    const supportSubviewCtgs = buildSupportSubviewCtgPool({
      supportChrCtgs: supportTrackCtgs,
      supportMirroredCtgs,
      selectedChrName,
      deletedCtgs: assembly.deletedCtgs,
      minSupportLengthBp: supportDsCtgLenBp,
      supportDsCtgLenRules,
    });
    const phasedSubviewCtgs = buildPhasedSubviewCtgPool({
      phasedChrTracks: assembly.phasedChrTracks || [],
      primaryCtgs: assembly.chrCtgs || [],
      deletedCtgs: assembly.deletedCtgs,
    });
    const projectPrimaryDatasetId = normalizeSupportDatasetId(currentProject?.primaryDatasetId);
    const projectPrimaryDatasetName =
      allTrackDatasetOptions.find((item) => item.datasetId === projectPrimaryDatasetId)?.label
      || getDatasetNameById(state.initializer?.datasets || [], projectPrimaryDatasetId);
    const supportContext = {
      supportDatasetId,
      supportDatasetOptions: allTrackDatasetOptions,
      supportDatasetName: selectedSupportDataset?.label || "",
      primaryDatasetId: primaryTrackDatasetId,
      primaryDatasetName,
      projectPrimaryDatasetId,
      projectPrimaryDatasetName,
      primaryCtgs: primaryTrackCtgs,
      supportCtgs: supportSubviewCtgs,
      supportMirrorCtgs: normalizeSupportMirroredCtgs(supportMirroredCtgs),
      phasedCtgs: phasedSubviewCtgs,
      phasedChrTracks: assembly.phasedChrTracks || [],
      refCtgs: getCachedFilteredRefSubviewCtgs({
        refTrackMembers: assembly.refTrackMembers || [],
        subview,
        supportContext: {
          primaryDatasetId: primaryTrackDatasetId,
          supportDatasetId,
          selectedChrName,
          refTrackLabel: i18n.workingAxis ? `${i18n.workingAxis} · ${assembly.selectedChrName}` : resolveReferenceTrackLabel(assembly.selectedChrName),
          primaryCtgs: primaryTrackCtgs,
          supportCtgs: supportSubviewCtgs,
          supportMirrorCtgs: normalizeSupportMirroredCtgs(supportMirroredCtgs),
          phasedCtgs: phasedSubviewCtgs,
        },
      }),
      refTrackLabel: i18n.workingAxis ? `${i18n.workingAxis} · ${assembly.selectedChrName}` : resolveReferenceTrackLabel(assembly.selectedChrName),
      compositionCandidates: assembly.subviewCompositionCandidates || [],
      compositionCandidatesLoaded: assembly.subviewCompositionCandidatesLoaded === true,
      compositionViewport: assembly.subviewCompositionViewport || {},
    };
    return renderSubviewSelectionPanel(assembly, supportContext, subviewTrackPrefs, i18n);
  }

function renderAssemblyTrackControls({
  trackPrefs,
  supportDsCtgLenRules = [],
  chrLength = null,
  supportDatasetOptions,
  supportDatasetId,
  i18n,
}) {
  const supportDatasetSelect = supportDatasetOptions.length
    ? renderSupportDatasetSelect({
        options: supportDatasetOptions,
        value: supportDatasetId,
        label: i18n.trackControls.supportDataset,
      })
    : "";
  const supportDsCtgLenInput = renderSupportDsCtgLenControl({
    field: "supportDsCtgLen",
    id: "assembly-track-support-ds-ctg-len",
    label: i18n.trackControls.supportDatasetLengthBp,
    openOptionLabel: i18n.trackControls.openOptionCandidates.replace("{label}", i18n.trackControls.supportDatasetLengthBp),
    value: trackPrefs.supportDsCtgLen,
    options: SUPPORT_DS_CTG_LEN_BP_OPTIONS,
    supportDsCtgLenRules,
    chrLength,
    i18n,
  });
  const alignmentInput = renderTrackNumberInput({
    field: "alignmentLength",
    id: "assembly-track-alignment-length",
    label: i18n.trackControls.alignmentLengthBp,
    openOptionLabel: i18n.trackControls.openOptionCandidates.replace("{label}", i18n.trackControls.alignmentLengthBp),
    value: trackPrefs.alignmentLength,
    options: ALIGNMENT_LENGTH_OPTIONS,
  });
  const identityInput = renderTrackNumberInput({
    field: "minIdentityPct",
    id: "assembly-track-identity-pct",
    label: i18n.trackControls.identityPct,
    openOptionLabel: i18n.trackControls.openOptionCandidates.replace("{label}", i18n.trackControls.identityPct),
    value: trackPrefs.minIdentityPct,
    options: IDENTITY_PCT_OPTIONS,
    allowZero: true,
  });
  return `
    <div class="assembly-v1-control-grid">
      <div class="assembly-v1-control-item assembly-v1-control-item-wide">
        <label data-app-tooltip="${escapeAttr(i18n.trackControls.supportDatasetHint)}">${escapeHtml(i18n.trackControls.supportDataset)}</label>
        ${
          supportDatasetOptions.length
            ? supportDatasetSelect
            : `<div class="muted assembly-v1-control-note">${escapeHtml(i18n.trackControls.noSupportDatasetConfigured)}</div>`
        }
      </div>
      <div class="assembly-v1-control-item">
        <label>${renderSupportDsCtgLenLabel(i18n)}</label>
        ${supportDsCtgLenInput}
      </div>
      ${renderViewTickControl(trackPrefs, i18n, "trackView")}
      <div class="assembly-v1-control-item">
        <label data-app-tooltip="${escapeAttr(i18n.trackControls.alignmentLengthHint)}">${escapeHtml(i18n.trackControls.alignmentLengthBp)}</label>
        ${alignmentInput}
      </div>
      <div class="assembly-v1-control-item">
        <label data-app-tooltip="${escapeAttr(i18n.trackControls.identityHint)}">${escapeHtml(i18n.trackControls.identityPct)}</label>
        ${identityInput}
      </div>
    </div>
  `;
}

function renderAssemblyTrackInlineControls({
  trackPrefs,
  supportDsCtgLenRules = [],
  chrLength = null,
  mainTrackDatasetOptions = [],
  supportDatasetOptions = [],
  supportDatasetId,
  primaryTrackDatasetId = null,
  selectedChrName,
  mainViewHistory,
  i18n,
  leadingControls = "",
  editingControls = "",
}) {
  const trackDatasetOptions = mainTrackDatasetOptions.length
    ? mainTrackDatasetOptions
    : supportDatasetOptions;
  const topDatasetLabel = i18n.trackControls.topTrackDataset || i18n.trackControls.supportDataset;
  const topDatasetHint = i18n.trackControls.topTrackDatasetHint || i18n.trackControls.supportDatasetHint;
  const bottomDatasetLabel = i18n.trackControls.bottomTrackDataset || i18n.trackControls.primaryTrackLabel;
  const bottomDatasetHint = i18n.trackControls.bottomTrackDatasetHint || topDatasetHint;
  const topLengthLabel = i18n.trackControls.topTrackLengthBp || i18n.trackControls.supportDatasetLengthBp;
  const topLengthHint = i18n.trackControls.topTrackLengthHint || i18n.trackControls.supportDatasetLengthHint;
  const bottomLengthLabel = i18n.trackControls.bottomTrackLengthBp || topLengthLabel;
  const bottomLengthHint = i18n.trackControls.bottomTrackLengthHint || topLengthHint;
  const supportDatasetSelect = trackDatasetOptions.length
    ? renderTrackDatasetSelect({
        id: "assembly-support-dataset-id",
        field: "supportDatasetId",
        options: trackDatasetOptions,
        value: supportDatasetId,
        label: topDatasetLabel,
        emptyLabel: i18n.trackControls.unselectedTrackOption || i18n.trackControls.unconfigured,
      })
    : "";
  const primaryDatasetSelect = trackDatasetOptions.length
    ? renderTrackDatasetSelect({
        id: "assembly-primary-dataset-id",
        field: "primaryTrackDatasetId",
        options: trackDatasetOptions,
        value: primaryTrackDatasetId,
        label: bottomDatasetLabel,
        emptyLabel: i18n.trackControls.unselectedTrackOption || i18n.trackControls.unconfigured,
      })
    : "";
  const supportDsCtgLenInput = renderSupportDsCtgLenControl({
    field: "supportDsCtgLen",
    id: "assembly-track-support-ds-ctg-len",
    label: topLengthLabel,
    openOptionLabel: i18n.trackControls.openOptionCandidates.replace("{label}", topLengthLabel),
    value: trackPrefs.supportDsCtgLen,
    options: SUPPORT_DS_CTG_LEN_BP_OPTIONS,
    supportDsCtgLenRules,
    chrLength,
    i18n,
  });
  const primaryDsCtgLenInput = renderTrackNumberInput({
    field: "primaryDsCtgLen",
    id: "assembly-track-primary-ds-ctg-len",
    label: bottomLengthLabel,
    openOptionLabel: i18n.trackControls.openOptionCandidates.replace("{label}", bottomLengthLabel),
    value: trackPrefs.primaryDsCtgLen,
    options: SUPPORT_DS_CTG_LEN_BP_OPTIONS,
    allowZero: true,
  });
  const alignmentInput = renderTrackNumberInput({
    field: "alignmentLength",
    id: "assembly-track-alignment-length",
    label: i18n.trackControls.alignmentLengthBp,
    openOptionLabel: i18n.trackControls.openOptionCandidates.replace("{label}", i18n.trackControls.alignmentLengthBp),
    value: trackPrefs.alignmentLength,
    options: ALIGNMENT_LENGTH_OPTIONS,
  });
  const identityInput = renderTrackNumberInput({
    field: "minIdentityPct",
    id: "assembly-track-identity-pct",
    label: i18n.trackControls.identityPct,
    openOptionLabel: i18n.trackControls.openOptionCandidates.replace("{label}", i18n.trackControls.identityPct),
    value: trackPrefs.minIdentityPct,
    options: IDENTITY_PCT_OPTIONS,
    allowZero: true,
  });
  const mainViewHistoryControls = renderMainViewHistoryControls({
    selectedChrName,
    history: mainViewHistory,
    i18n,
  });
  const displayControls = [leadingControls, `
      <span class="end-marker-controls" role="group" aria-label="${escapeAttr(i18n.trackControls.markerDisplay)}">
        ${markerCheckboxes(trackPrefs, i18n.trackControls, escapeHtml)}
      </span>`, `
      <label class="assembly-track-inline-field">
        <span data-app-tooltip="${escapeAttr(topDatasetHint)}">${escapeHtml(topDatasetLabel)}</span>
        ${
          trackDatasetOptions.length
            ? supportDatasetSelect
            : `<span class="muted">${escapeHtml(i18n.trackControls.unconfigured)}</span>`
        }
      </label>`, `
      <label class="assembly-track-inline-field">
        <span data-app-tooltip="${escapeAttr(bottomDatasetHint)}">${escapeHtml(bottomDatasetLabel)}</span>
        ${
          trackDatasetOptions.length
            ? primaryDatasetSelect
            : `<span class="muted">${escapeHtml(i18n.trackControls.unconfigured)}</span>`
        }
      </label>`];
  const filterControls = [`
      <label class="assembly-track-inline-field">
        <span class="assembly-support-ds-len-label" data-app-tooltip="${escapeAttr(topLengthHint)}">${escapeHtml(topLengthLabel)}</span>
        <div class="assembly-split-field">${supportDsCtgLenInput}${renderSupportDsCtgLenSettingsButton(i18n)}</div>
      </label>`, `
      <label class="assembly-track-inline-field">
        <span class="assembly-support-ds-len-label" data-app-tooltip="${escapeAttr(bottomLengthHint)}">${escapeHtml(bottomLengthLabel)}</span>
        ${primaryDsCtgLenInput}
      </label>`, renderViewTickControl(trackPrefs, i18n, "trackView"), `
      <label class="assembly-track-inline-field">
        <span data-app-tooltip="${escapeAttr(i18n.trackControls.alignmentLengthHint)}">${escapeHtml(i18n.trackControls.alignmentLengthBp)}</span>
        ${alignmentInput}
      </label>`, `
      <label class="assembly-track-inline-field">
        <span data-app-tooltip="${escapeAttr(i18n.trackControls.identityHint)}">${escapeHtml(i18n.trackControls.identityPct)}</span>
        ${identityInput}
      </label>`];
  return renderMainTrackToolbar(
    renderToolbarGroup("display", displayControls, i18n)
      + renderToolbarGroup("filter", filterControls, i18n)
      + renderToolbarGroup("edit", [editingControls, mainViewHistoryControls], i18n),
    i18n,
  );
}

function renderMainTrackToolbar(content, i18n) {
  return `<div class="assembly-track-inline-controls" data-main-track-inline-controls data-main-track-toolbar role="group" aria-label="${escapeAttr(i18n.page.primaryAlignmentViewControlsAria)}">${content}</div>`;
}

function renderAssemblyMainViewHeader({ scopeControls, inlineControls, i18n, sceneVisible = false }) {
  return `<div class="assembly-track-panel-head" data-main-view-header data-grt-result-card="main" data-grt-result-scene-visible="${sceneVisible ? "1" : "0"}" role="group" aria-label="${escapeAttr(i18n.page.primaryAlignmentViewSingleCardTitle)}">
    ${inlineControls}
  </div>`;
}

function replaceMainHistoryTokens(template, values = {}) {
  return Object.entries(values).reduce(
    (text, [key, value]) => String(text).replaceAll(`{${key}}`, String(value ?? "")),
    String(template || ""),
  );
}

function describeMainViewHistoryOperation(operation, i18n) {
  const kind = String(operation?.kind || "").trim().toLowerCase();
  const targetCount = Math.max(0, Math.trunc(Number(operation?.targetCount || 0)));
  const targetName = String(operation?.targetName || "").trim()
    || i18n.mainHistory.targetFallback;
  const template = i18n.mainHistory.operations?.[kind]
    || i18n.mainHistory.operationFallback;
  return replaceMainHistoryTokens(template, {
    count: targetCount,
    target: targetName,
  });
}

function renderMainViewHistoryControls({ selectedChrName, history, i18n }) {
  const chrName = String(selectedChrName || "").trim();
  if (!chrName || chrName.toLowerCase() === "unplaced") {
    return "";
  }
  const inFlight = history?.inFlight === true;
  const undoDisabled = inFlight || history?.canUndo !== true;
  const redoDisabled = inFlight || history?.canRedo !== true;
  const resetDisabled = inFlight || history?.canReset !== true;
  const undoTitle = undoDisabled
    ? i18n.mainHistory.undoUnavailable
    : replaceMainHistoryTokens(i18n.mainHistory.undoAction, {
      operation: describeMainViewHistoryOperation(history.undoOperation, i18n),
    });
  const redoTitle = redoDisabled
    ? i18n.mainHistory.redoUnavailable
    : replaceMainHistoryTokens(i18n.mainHistory.redoAction, {
      operation: describeMainViewHistoryOperation(history.redoOperation, i18n),
    });
  const resetTitle = resetDisabled
    ? i18n.mainHistory.resetUnavailable
    : replaceMainHistoryTokens(i18n.mainHistory.resetAction, {
      chrName,
      count: Math.max(0, Math.trunc(Number(history?.appliedOperationCount || 0))),
    });
  return `
    <div class="main-view-history-controls" role="group" aria-label="${escapeAttr(i18n.mainHistory.controlsAria)}">
      <button type="button" class="main-view-history-button" data-main-history-action="undo" aria-label="${escapeAttr(undoTitle)}" data-app-tooltip="${escapeAttr(undoTitle)}" ${undoDisabled ? "disabled" : ""}>
        <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M9.2 6.3 3.5 12l5.7 5.7M4 12h9.2a6.8 6.8 0 0 1 6.8 6.8" /></svg>
      </button>
      <button type="button" class="main-view-history-button" data-main-history-action="redo" aria-label="${escapeAttr(redoTitle)}" data-app-tooltip="${escapeAttr(redoTitle)}" ${redoDisabled ? "disabled" : ""}>
        <svg viewBox="0 0 24 24" aria-hidden="true"><path d="m14.8 6.3 5.7 5.7-5.7 5.7M20 12h-9.2A6.8 6.8 0 0 0 4 18.8" /></svg>
      </button>
      <span class="main-view-history-separator" aria-hidden="true"></span>
      <button type="button" class="main-view-history-button is-reset" data-main-history-action="reset" aria-label="${escapeAttr(resetTitle)}" data-app-tooltip="${escapeAttr(resetTitle)}" ${resetDisabled ? "disabled" : ""}>
        <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M4.6 8.2V3.8m0 4.4H9M5 8a8 8 0 1 1-1 6.2" /></svg>
      </button>
    </div>
  `;
}

function renderCreatePhasedTrackButton({ phasedAssemblyEnabled, phasedTrackCount = 0, i18n }) {
  if (!phasedAssemblyEnabled) {
    return "";
  }
  const disabled = Number(phasedTrackCount) >= 26 ? "disabled" : "";
  const label = i18n.trackControls.createPhasedTrack;
  return `<button type="button" class="button ghost tiny" data-create-phased-track="1" ${disabled}>${escapeHtml(label)}</button>`;
}

function renderTrackDatasetSelect({
  id = "assembly-support-dataset-id",
  field = "supportDatasetId",
  options,
  value,
  label,
  emptyLabel = "",
}) {
  const normalizedValue = normalizeSupportDatasetId(value);
  const selected = normalizedValue !== null
    ? options.find((dataset) => dataset.datasetId === normalizedValue) || null
    : null;
  const displayLabel = selected ? selected.label : (emptyLabel || options[0]?.label || "");
  const emptyOptionHtml = !selected && emptyLabel
    ? `<option value="" selected>${escapeHtml(emptyLabel)}</option>`
    : "";
  const optionsHtml = emptyOptionHtml + options.map((dataset) =>
    `<option value="${dataset.datasetId}" ${dataset === selected ? "selected" : ""}>${escapeHtml(dataset.label)}</option>`,
  ).join("");
  const menuHtml = options.map((dataset) => {
    const active = dataset === selected;
    return `<button type="button" class="assembly-track-combo-option${active ? " is-active" : ""}" data-support-dataset-option="${dataset.datasetId}" role="option" aria-selected="${active}" tabindex="-1" data-app-tooltip="${escapeAttr(dataset.label)}" data-app-tooltip-overflow>${escapeHtml(dataset.label)}</button>`;
  }).join("");
  const emptyLabelAttr = emptyLabel ? ` data-support-dataset-empty-label="${escapeAttr(emptyLabel)}"` : "";
  return `
    <div class="assembly-track-select-shell assembly-track-combo is-support" data-track-combo-field="${escapeAttr(field)}">
      <button type="button" id="${id}-toggle" class="assembly-track-fixed-select assembly-support-dataset-toggle" data-track-combo-toggle data-support-dataset-label="${escapeAttr(label)}"${emptyLabelAttr} aria-label="${escapeAttr(`${label}: ${displayLabel}`)}" aria-haspopup="listbox" aria-expanded="false" aria-controls="${id}-menu" data-app-tooltip="${escapeAttr(displayLabel)}" data-app-tooltip-overflow>${escapeHtml(displayLabel)}</button>
      <select id="${id}" class="assembly-support-dataset-value" hidden aria-hidden="true" tabindex="-1">${optionsHtml}</select>
      <span class="assembly-track-control-marker" aria-hidden="true">▾</span>
      <div id="${id}-menu" class="assembly-track-combo-menu is-hidden" role="listbox" aria-label="${escapeAttr(label)}">${menuHtml}</div>
    </div>
  `;
}

function renderSupportDatasetSelect({ options, value, label }) {
  return renderTrackDatasetSelect({
    id: "assembly-support-dataset-id",
    field: "supportDatasetId",
    options,
    value,
    label,
  });
}

function renderSupportDsCtgLenControl({
  field,
  id,
  label,
  openOptionLabel = "",
  value,
  options,
  supportDsCtgLenRules = [],
  chrLength = null,
  i18n,
}) {
  const advancedActive = hasAdvancedSupportDsCtgLenRules(supportDsCtgLenRules, { chrLength });
  const inputHtml = advancedActive
    ? `
      <div class="assembly-track-combo is-readonly-summary" data-track-combo-field="${escapeAttr(field)}">
        <input
          id="${id}"
          class="assembly-track-combo-input"
          type="text"
          value="${escapeAttr((i18n.trackControls.supportDatasetLengthAdvancedSummary || "Advanced({count})").replace("{count}", String(supportDsCtgLenRules.length)))}"
          readonly
          aria-readonly="true"
          aria-label="${escapeAttr(label)}"
          aria-description="${escapeAttr((i18n.trackControls.supportDatasetLengthAdvancedTitle || "Current chromosome uses {count} region rules").replace("{count}", String(supportDsCtgLenRules.length)))}"
        >
      </div>
    `
    : renderTrackNumberInput({
      field,
      id,
      label,
      openOptionLabel,
      value,
      options,
      allowZero: true,
    });
  return inputHtml;
}

const TOOLBAR_SETTINGS_ICON_SVG = `<svg class="toolbar-settings-icon" viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true" focusable="false"><path d="M12.22 2h-.44a2 2 0 0 0-2 2v.18a2 2 0 0 1-1 1.73l-.43.25a2 2 0 0 1-2 0l-.15-.08a2 2 0 0 0-2.73.73l-.22.38a2 2 0 0 0 .73 2.73l.15.1a2 2 0 0 1 1 1.72v.51a2 2 0 0 1-1 1.74l-.15.09a2 2 0 0 0-.73 2.73l.22.38a2 2 0 0 0 2.73.73l.15-.08a2 2 0 0 1 2 0l.43.25a2 2 0 0 1 1 1.73V20a2 2 0 0 0 2 2h.44a2 2 0 0 0 2-2v-.18a2 2 0 0 1 1-1.73l.43-.25a2 2 0 0 1 2 0l.15.08a2 2 0 0 0 2.73-.73l.22-.39a2 2 0 0 0-.73-2.73l-.15-.08a2 2 0 0 1-1-1.74v-.5a2 2 0 0 1 1-1.74l.15-.09a2 2 0 0 0 .73-2.73l-.22-.38a2 2 0 0 0-2.73-.73l-.15.08a2 2 0 0 1-2 0l-.43-.25a2 2 0 0 1-1-1.73V4a2 2 0 0 0-2-2z"></path><circle cx="12" cy="12" r="3"></circle></svg>`;

function renderSupportDsCtgLenLabel(i18n) {
  const label = i18n.trackControls.supportDatasetLengthBp;
  return `<span class="assembly-support-ds-len-label" data-app-tooltip="${escapeAttr(i18n.trackControls.supportDatasetLengthHint)}">${escapeHtml(label)}</span>`;
}

function renderSupportDsCtgLenSettingsButton(i18n) {
  const settingsLabel = i18n.trackControls.supportDatasetLengthRulesSettings || "Advanced rules";
  return `<button
        type="button"
        class="assembly-support-ds-len-settings-button"
        data-support-ds-ctg-len-settings="1"
        aria-label="${escapeAttr(settingsLabel)}"
        data-app-tooltip="${escapeAttr(settingsLabel)}"
      >${TOOLBAR_SETTINGS_ICON_SVG}</button>`;
}

function renderTrackNumberInput({ field, id, label, openOptionLabel = "", value, options, allowZero = false }) {
  const normalizedRaw = allowZero ? normalizeNonNegativeInt(value) : normalizePositiveInt(value);
  const normalized = normalizedRaw ?? (allowZero ? 0 : 1);
  const menuId = `${id}-menu`;
  const optionButtons = options
    .map((optionValue) => {
      const active = Number(optionValue) === Number(normalized) ? " is-active" : "";
      const selected = Number(optionValue) === Number(normalized) ? "true" : "false";
      return `<button type="button" class="assembly-track-combo-option${active}" data-track-combo-option data-track-combo-value="${optionValue}" role="option" aria-selected="${selected}">${escapeHtml(String(optionValue))}</button>`;
    })
    .join("");
  return `
    <div class="assembly-track-combo" data-track-combo-field="${escapeAttr(field)}">
      <input
        id="${id}"
        class="assembly-track-combo-input"
        type="text"
        inputmode="numeric"
        pattern="[0-9]*"
        value="${escapeAttr(String(normalized))}"
        autocomplete="off"
        ${field === "supportDsCtgLen" || field === "primaryDsCtgLen" ? `data-track-nonzero="${normalized > 0}"` : ""}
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

function renderAssemblyTracks(args) {
  const {
    scopeControls,
    model,
    hasPrimaryData,
    hasSupportTrack,
    primaryDatasetName,
    primaryTrackDatasetId = null,
    projectPrimaryDatasetId = null,
    projectPrimaryDatasetName = "",
    supportDatasetName,
    mainTrackDatasetOptions = [],
    supportDatasetOptions,
    supportDatasetId,
    hasSupportDatasetOptions,
    selectedChrName,
    chrLength,
    supportDsCtgLenRules = [],
    supportDsCtgLenRulesDialogOpen = false,
    refTrackMembers = [],
    trackPrefs,
    subview,
    selectionCtgIds = [],
    hiddenPrimaryCtgIds = [],
    dragOffsets = [],
    supportMirroredCtgs = [],
    activeHitsTrackKey = "primary",
    phasedAssemblyEnabled = false,
    phasedChrTracks = [],
    grtResultContext = null,
    grtResultPlan = null,
    grtResultToast = null,
    mainViewHistory = null,
    historyHighlightCtgId = null,
    i18n,
    fullRangeFitPass = 0,
  } = args;
  const graphTextScale = Math.max(1, getGraphFontSize() / 12);
  const TRACK_HEIGHT_SCALE = 2 * graphTextScale;
  const TRACK_LANE_HEIGHT = 18 * TRACK_HEIGHT_SCALE;
  const TRACK_ROW_GAP = 18 * TRACK_HEIGHT_SCALE;
  const TRACK_MIRROR_ROW_GAP = 10;
  const TRACK_BAR_HEIGHT = 14 * graphTextScale;
  const TRACK_ROW_PADDING_TOP = 10 * TRACK_HEIGHT_SCALE;
  const TRACK_ROW_EXTRA_HEIGHT = 22 * TRACK_HEIGHT_SCALE;
  const REF_ROW_HEIGHT = 34 * TRACK_HEIGHT_SCALE;
  const TRACK_TAIL_PADDING = 10 * TRACK_HEIGHT_SCALE;
  const TRACK_LABEL_OFFSET_Y = 2 * TRACK_HEIGHT_SCALE;
  const TRACK_EDGE_LABEL_PADDING = 8 * TRACK_HEIGHT_SCALE;
  const TRACK_TEXT_OFFSET_Y = 11 * graphTextScale;
  const TRACK_LABEL_ROW_HEIGHT = 18 * graphTextScale;
  const TRACK_LABEL_ALIGN_OFFSET = Math.max(
    0,
    Math.round((TRACK_LABEL_ROW_HEIGHT - TRACK_BAR_HEIGHT) / 2),
  );
  const LABEL_COLUMN_WIDTH_PX = 136;
  const blockLength = Math.max(1, normalizePositiveInt(trackPrefs?.alignmentLength) ?? 1);
  const minIdentityPct = Math.max(
    0,
    Math.min(100, normalizeNonNegativeInt(trackPrefs?.minIdentityPct) ?? 0),
  );
  const resolvedChrLength = normalizePositiveInt(chrLength);
  const hasResolvedChrLength = resolvedChrLength !== null;
  const maxPrimaryEndBp = resolveMaxTrackEndBp(model?.primary?.ctgs || []);
  const maxCompanionEndBp = resolveMaxTrackEndBp(model?.companion?.ctgs || []);
  const mirrorRows = buildSupportMirrorTrackRows(supportMirroredCtgs, i18n);
  const maxMirrorEndBp = resolveMaxTrackEndBp(
    mirrorRows.flatMap((row) => (Array.isArray(row.trackModel?.ctgs) ? row.trackModel.ctgs : [])),
  );
  const maxTrackEndBp = Math.max(maxPrimaryEndBp, maxCompanionEndBp, maxMirrorEndBp);
  // In overview the immutable floor is the reference, not the original
  // (pre-drag) contig envelope. Current display rectangles supply both edges.
  const fitReference = trackPrefs?.fullRange === true && hasResolvedChrLength;
  const visualWindowStart = fitReference ? 0 : hasResolvedChrLength
    ? Math.min(0, model.primary.windowStart)
    : model.primary.windowStart;
  const visualDomainSpanBp = fitReference ? resolvedChrLength : hasResolvedChrLength
    ? Math.max(
        1,
        resolvedChrLength - visualWindowStart,
        maxTrackEndBp - visualWindowStart + 1,
      )
    : Math.max(1, model.primary.domainSpanBp);
  const innerWidth = resolveTrackInnerWidthFromScale({
    domainSpanBp: visualDomainSpanBp,
    minTickUnitKb: trackPrefs?.minTickUnitKb,
    maxTickCount: trackPrefs?.maxTickCount,
    visibleSpanBp: trackPrefs?.visibleSpanBp,
    allowSubViewportScale: trackPrefs?.fullRange === true || trackPrefs?.allowSubViewportScale,
    tickMode: trackPrefs?.tickMode,
    tickIntervalBp: trackPrefs?.tickIntervalBp,
    baseViewportPx: getMeasuredTrackViewportPx("primary"),
    fallbackInnerWidth: model.primary.innerWidth,
  });
  const tickBp = resolveTickBpFromScale({
    baseViewportPx: getMeasuredTrackViewportPx("primary"),
    domainSpanBp: visualDomainSpanBp,
    minTickUnitKb: trackPrefs?.minTickUnitKb,
    maxTickCount: trackPrefs?.maxTickCount,
    visibleSpanBp: trackPrefs?.visibleSpanBp,
    tickMode: trackPrefs?.tickMode,
    tickIntervalBp: trackPrefs?.tickIntervalBp,
    fallbackTickBp: trackPrefs?.tickBp,
  });
  const visualWindowEnd = visualWindowStart + visualDomainSpanBp;
  const isCompanionTrackDataset = (datasetId, datasetName, fallbackRole) => resolveDatasetColorRole({
    datasetId,
    datasetName,
    projectPrimaryDatasetId,
    projectPrimaryDatasetName,
    role: fallbackRole,
  }) === "companion";
  const trackRows = [];
  if (hasSupportTrack) {
    trackRows.push({
      id: "support",
      role: "support",
      interactiveRole: "support",
      dragRole: "support",
      label: supportDatasetName
        ? i18n.trackControls.supportTrackLabelWithName.replace("{name}", supportDatasetName)
        : i18n.trackControls.supportTrackLabel,
      displayLabel: supportDatasetName
        ? i18n.trackControls.supportTrackLabelCompactWithName.replace("{name}", supportDatasetName)
        : i18n.trackControls.supportTrackLabelCompact,
      trackModel: model.companion,
      selectable: true,
      emptyMessage: i18n.trackControls.supportTrackEmpty,
      className: isCompanionTrackDataset(supportDatasetId, supportDatasetName, "support") ? "is-companion" : "",
      connectorDirection: "down",
      includeBands: true,
      datasetId: supportDatasetId,
    });
  } else if (hasSupportDatasetOptions) {
    trackRows.push({
      id: "support",
      role: "support",
      interactiveRole: "support",
      dragRole: "support",
      label: i18n.trackControls.supportTrackLabelUnselected,
      displayLabel: i18n.trackControls.supportTrackLabelCompactUnselected,
      trackModel: { ...model.companion, ctgs: [], laneCount: 1 },
      selectable: false,
      emptyMessage: i18n.trackControls.supportTrackSelectFirst,
      className: "is-companion",
      connectorDirection: "down",
      includeBands: true,
      datasetId: null,
    });
  }
  trackRows.push({
    id: "primary",
    role: "primary",
    interactiveRole: "primary",
    dragRole: "primary",
    label: primaryDatasetName
      ? i18n.trackControls.primaryTrackLabelWithName.replace("{name}", primaryDatasetName)
      : i18n.trackControls.primaryTrackLabel,
    displayLabel: primaryDatasetName
      ? i18n.trackControls.primaryTrackLabelCompactWithName.replace("{name}", primaryDatasetName)
      : i18n.trackControls.primaryTrackLabelCompact,
    trackModel: model.primary,
    selectable: true,
    emptyMessage: hasPrimaryData ? i18n.trackControls.primaryTrackEmpty : i18n.noContigsInChr,
    className: isCompanionTrackDataset(primaryTrackDatasetId, primaryDatasetName, "primary") ? "is-companion" : "",
    connectorDirection: "up",
    includeBands: String(activeHitsTrackKey) === "primary",
    datasetId: normalizeSupportDatasetId(primaryTrackDatasetId),
  });
  const phasedRows = buildPhasedTrackRows({
    phasedChrTracks,
    primaryModel: model.primary,
    activeHitsTrackKey,
    i18n,
  });
  trackRows.push(...phasedRows);
  const normalizedSupportDatasetId = normalizeSupportDatasetId(supportDatasetId);
  trackRows.push(
    ...mirrorRows.map((row) => ({
      ...row,
      className: `${isCompanionTrackDataset(row.datasetId, row.datasetName, "support") ? "is-companion " : ""}is-mirror-track`,
      alignWithSupport:
        hasSupportTrack
        && normalizedSupportDatasetId !== null
        && normalizeSupportDatasetId(row.datasetId) === normalizedSupportDatasetId,
    })),
  );
  for (const row of trackRows) {
    row.referenceLayout = row.role !== "phased" && row.trackModel.ctgs.some((ctg) => ctg.referenceAnchorBp);
  }
  const hasNavigableTrackContent = trackRows.some(
    (row) => Array.isArray(row.trackModel?.ctgs) && row.trackModel.ctgs.length > 0,
  );

  const rulerTop = 24 * TRACK_HEIGHT_SCALE;
  // Halve the ruler-to-first-track gap: 30 instead of 60 scaled pixels.
  let cursorY = rulerTop + 15 * TRACK_HEIGHT_SCALE - TRACK_ROW_PADDING_TOP;
  const rowLayouts = [];
  const refLabel = i18n.workingAxis ? `${i18n.workingAxis} · ${selectedChrName}` : resolveReferenceTrackLabel(selectedChrName);
  const refRowLayout = {
    id: "ref",
    role: "ref",
    interactiveRole: "ref",
    label: refLabel,
    selectable: true,
    barY: 0,
    labelY: 0,
    labelTop: 0,
    rowTop: 0,
    rowBottom: 0,
  };
  const appendRowLayout = (row, gapAfter = TRACK_ROW_GAP) => {
    const laneCount = Math.max(1, row.trackModel?.laneCount || 1);
    const rowHeight = laneCount * TRACK_LANE_HEIGHT + TRACK_ROW_EXTRA_HEIGHT;
    const layout = {
      ...row,
      laneCount,
      rowTop: cursorY,
      laneTop: cursorY + TRACK_ROW_PADDING_TOP,
      labelY: cursorY - TRACK_LABEL_OFFSET_Y,
      labelTop: cursorY + TRACK_ROW_PADDING_TOP - TRACK_LABEL_ALIGN_OFFSET,
      rowBottom: cursorY + rowHeight,
    };
    rowLayouts.push(layout);
    cursorY += rowHeight + Math.max(0, Number(gapAfter) || 0);
    return layout;
  };
  const supportRow = trackRows.find((row) => row.id === "support");
  const supportLayout = supportRow ? appendRowLayout(supportRow) : null;
  refRowLayout.rowTop = cursorY;
  refRowLayout.barY = cursorY + TRACK_ROW_PADDING_TOP;
  refRowLayout.labelY = cursorY - TRACK_LABEL_OFFSET_Y;
  refRowLayout.labelTop = refRowLayout.barY - TRACK_LABEL_ALIGN_OFFSET;
  refRowLayout.rowBottom = cursorY + REF_ROW_HEIGHT;
  cursorY += REF_ROW_HEIGHT + TRACK_ROW_GAP;

  const rowsAfterRef = trackRows.filter((row) => row.id !== "support");
  const hasMirrorRows = rowsAfterRef.some((row) => row.isMirror);
  const hasPhasedRows = rowsAfterRef.some((row) => row.role === "phased");
  if (!hasMirrorRows && !hasPhasedRows) {
    rowsAfterRef.forEach((row, index) => {
      const isLast = index === rowsAfterRef.length - 1;
      appendRowLayout(row, isLast ? 0 : TRACK_ROW_GAP);
    });
  } else {
    rowsAfterRef.forEach((row, index) => {
      const laneCount = Math.max(1, row.trackModel?.laneCount || 1);
      const barInsetPx = row.isMirror ? 0 : TRACK_ROW_PADDING_TOP;
      const rowHeight = laneCount * TRACK_LANE_HEIGHT + TRACK_ROW_EXTRA_HEIGHT;
      const layout = {
        ...row,
        laneCount,
        rowTop: cursorY,
        laneTop: cursorY + barInsetPx,
        labelY: cursorY - TRACK_LABEL_OFFSET_Y,
        labelTop: cursorY + barInsetPx - TRACK_LABEL_ALIGN_OFFSET,
        rowBottom: cursorY + rowHeight,
      };
      rowLayouts.push(layout);
      const lastLaneBottom = layout.laneTop + (laneCount - 1) * TRACK_LANE_HEIGHT + TRACK_BAR_HEIGHT;
      const nextRow = rowsAfterRef[index + 1] || null;
      if (!nextRow) {
        cursorY = lastLaneBottom;
        return;
      }
      const nextInset = nextRow.isMirror ? 0 : TRACK_ROW_PADDING_TOP;
      const usesCompactPhasedGap = row.role === "phased" || nextRow.role === "phased";
      const gapBetweenBars = nextRow.isMirror || row.isMirror || usesCompactPhasedGap
        ? TRACK_MIRROR_ROW_GAP
        : TRACK_ROW_GAP;
      cursorY = lastLaneBottom + gapBetweenBars - nextInset;
    });
  }
  const firstTrackLayout = supportLayout || rowLayouts.find((layout) => layout.id !== "ref") || null;
  const topTrackGapToRuler = firstTrackLayout
    ? Math.max(0, roundTrackMetric(firstTrackLayout.laneTop - rulerTop))
    : TRACK_TAIL_PADDING;
  const tailPadding = hasMirrorRows ? topTrackGapToRuler : TRACK_TAIL_PADDING;
  cursorY += tailPadding;

  const contentBottom = cursorY;
  // Fit mode scales separators with the ruler. An anchored row must be spaced
  // after projecting onto the displayed Ref segments, not before that projection.
  const minGapPx = MIN_ADJACENT_GAP_PX * (trackPrefs?.fullRange === true
    ? Math.min(1, innerWidth / getMeasuredTrackViewportPx("primary")) : 1);
  const geometry = { windowStart: visualWindowStart, domainSpanBp: visualDomainSpanBp, innerWidth };
  const trackRectsByLayoutId = new Map(rowLayouts.map((layout) => [
    layout.id,
    layout.referenceLayout
      ? layout.trackModel.ctgs.map((ctg) => buildTrackRect(ctg, geometry))
      : buildTrackRectsWithMinGap(layout.trackModel.ctgs, { ...geometry, minGapPx, preserveWidths: true }),
  ]));
  const buildBaseRectByCtgId = (layout) => {
    if (!layout) {
      return new Map();
    }
    const rects = trackRectsByLayoutId.get(layout.id) || [];
    return new Map(
      (Array.isArray(layout.trackModel?.ctgs) ? layout.trackModel.ctgs : [])
        .map((ctg, index) => {
          const ctgId = normalizeSupportDatasetId(ctg?.assemblyCtgId);
          if (ctgId === null) {
            return null;
          }
          const baseRect = rects[index] ?? buildTrackRect(ctg, {
            windowStart: visualWindowStart,
            domainSpanBp: visualDomainSpanBp,
            innerWidth,
          });
          return [ctgId, baseRect];
        })
        .filter((item) => item !== null),
    );
  };
  const primaryLayout = rowLayouts.find((layout) => layout.role === "primary") || null;
  const trackDragOffsetMap = new Map(
    normalizeTrackDragOffsets(dragOffsets).map((item) => [
      buildTrackDragOffsetKey(item.trackRole, item.assemblyCtgId, item),
      item,
    ]),
  );
  const resolveDragItem = (layoutRole, assemblyCtgId, scope) =>
    trackDragOffsetMap.get(buildTrackDragOffsetKey(layoutRole, assemblyCtgId, scope))
      || trackDragOffsetMap.get(buildTrackDragOffsetKey(layoutRole, assemblyCtgId));
  const resolveTrackCtgHorizontalOffset = (layoutRole, assemblyCtgId, scope = {}) => {
    const item = resolveDragItem(layoutRole, assemblyCtgId, scope);
    if (!item) {
      return 0;
    }
    if (isFiniteTrackMetric(item.offsetBp)) {
      return convertTrackOffsetBpToPx(item.offsetBp, {
        domainSpanBp: visualDomainSpanBp,
        innerWidth,
      });
    }
    return isFiniteTrackMetric(item.offsetPx) ? roundTrackMetric(item.offsetPx) : 0;
  };
  const applyTrackRectHorizontalOffset = (rect, offsetPx) => {
    if (!Number.isFinite(offsetPx) || Math.abs(offsetPx) < 0.01) {
      return rect;
    }
    const x = roundTrackMetric(rect.x + offsetPx);
    const centerX = roundTrackMetric((Number.isFinite(rect.centerX) ? rect.centerX : rect.x + rect.width / 2) + offsetPx);
    return {
      ...rect,
      x,
      centerX,
    };
  };
  const rawRefTrackMembers = Array.isArray(refTrackMembers)
    ? refTrackMembers
    : [];
  const resolvedRefTrackMembers = (rawRefTrackMembers.length
    ? rawRefTrackMembers
    : (() => {
        const fallbackLength = Math.max(1, resolvedChrLength ?? model.primary.domainSpanBp);
        return [{
          sourceKind: "ref_segment",
          name: `${refLabel}:1-${fallbackLength}`,
          segmentStartBp: 1,
          segmentEndBp: fallbackLength,
          anchorStart: 1,
          totalLength: fallbackLength,
          refOrient: "+",
          hits: [],
        }];
      })())
    .map((item, index) => {
      const segmentStartBp = Math.max(1, normalizePositiveInt(item?.segmentStartBp ?? item?.anchorStart) ?? 1);
      const segmentEndBp = Math.max(
        segmentStartBp,
        normalizePositiveInt(item?.segmentEndBp)
          ?? (segmentStartBp + Math.max(1, normalizePositiveInt(item?.totalLength) ?? 1) - 1),
      );
      return {
        ...item,
        assemblyCtgId: normalizeSupportDatasetId(item?.assemblyCtgId) ?? (2_100_000_000 + index + 1),
        segmentOrder: Number.isFinite(Number(item?.segmentOrder)) ? Number(item.segmentOrder) : index + 1,
        segmentStartBp,
        segmentEndBp,
        totalLength: Math.max(1, normalizePositiveInt(item?.totalLength) ?? (segmentEndBp - segmentStartBp + 1)),
        name: String(item?.name || "").trim() || `${refLabel}:${segmentStartBp}-${segmentEndBp}`,
        referenceChrName: String(item?.referenceChrName || selectedChrName || "").trim(),
        refOrient: resolveTrackCtgOrient(item),
      };
    })
    .sort((left, right) => {
      if (left.segmentStartBp !== right.segmentStartBp) {
        return left.segmentStartBp - right.segmentStartBp;
      }
      return left.segmentEndBp - right.segmentEndBp;
    });
  const refMemberLayoutCtgs = resolvedRefTrackMembers.map((member) => ({
    ...member,
    startBp: member.segmentStartBp - 1,
    lengthBp: Math.max(1, member.segmentEndBp - member.segmentStartBp + 1),
    laneIndex: 0,
  }));
  const refMemberRects = buildTrackRectsWithMinGap(refMemberLayoutCtgs, {
    windowStart: visualWindowStart,
    domainSpanBp: visualDomainSpanBp,
    innerWidth,
    minGapPx: 15,
    preserveWidths: true,
  });
  // A reference segment may have been shifted by its visual separator. Move
  // the whole card by that same amount once, never its individual hits.
  for (const layout of rowLayouts) {
    if (layout.role === "phased" || (!layout.referenceLayout && !trackDragOffsetMap.size)) continue;
    const rects = trackRectsByLayoutId.get(layout.id);
    const place = layout.referenceLayout ? createReferenceRowPlacer(minGapPx) : null;
    layout.trackModel.ctgs.forEach((ctg, index) => {
      // A reference-relative drag survives deletion of the extra card even
      // when the rest of the track has reverted to packed coordinates.
      const saved = resolveDragItem(layout.role, ctg.assemblyCtgId, layout);
      const anchor = saved ? saved.referenceAnchorBp : ctg.referenceAnchorBp;
      if (!anchor) return;
      const segment = refMemberLayoutCtgs.findIndex((member) =>
        member.segmentStartBp <= anchor && anchor <= member.segmentEndBp);
      const segmentX = refMemberRects[segment]?.x ?? 0;
      const origin = refMemberLayoutCtgs[segment]?.startBp ?? visualWindowStart;
      const anchorX = segmentX + (anchor - 1 - origin) * innerWidth / visualDomainSpanBp;
      const { width } = rects[index];
      const autoX = place ? place(anchorX, width) : anchorX;
      // User offsets are relative to the original anchor. Reserve the normal
      // slot but never add a second visual shift to a saved drag.
      const x = saved ? anchorX : autoX;
      const autoShiftBp = (x - anchorX) * visualDomainSpanBp / innerWidth;
      rects[index] = { x, width, centerX: x + width / 2, referenceAnchorBp: anchor, autoShiftBp };
    });
  }
  const primaryRectByCtgId = buildBaseRectByCtgId(primaryLayout);
  const refMemberRectByCtgId = new Map(
    refMemberLayoutCtgs.map((member, index) => [member.assemblyCtgId, refMemberRects[index]]),
  );
  const refMemberBlocks = resolvedRefTrackMembers
    .map((member, index) => {
      const rect = refMemberRectByCtgId.get(member.assemblyCtgId) || buildTrackHitRect({
        ctgStartBp: member.segmentStartBp,
        ctgEndBp: member.segmentEndBp,
        windowStart: visualWindowStart,
        domainSpanBp: visualDomainSpanBp,
        innerWidth,
      });
      const refLabelX = rect.x + 4;
      const refLabelY = refRowLayout.barY + TRACK_TEXT_OFFSET_Y;
      const labelText = `${member.name} (${member.refOrient})`;
      const nextRect = refMemberRects[index + 1];
      const labelFits = !nextRect || resolveTrackCtgLabelRightBoundary({
        x: refLabelX, labelText,
      }) + 4 <= nextRect.x + 4;
      const slotToken = getSubviewSlotToken(subview, "ref", member.assemblyCtgId);
      const slotClass = slotToken ? " is-subview-selected" : "";
      return `
        <g
          class="track-ctg-group${slotClass}"
          data-track-contig-id="${member.assemblyCtgId}"
          data-track-role="ref"
          ${sourceIntervalProjectionAttrs({ ...member, sourceKind: "ref_segment", referenceChrName: member.referenceChrName || selectedChrName }, escapeAttr, member.refOrient)}
          data-track-rect-x="${rect.x.toFixed(2)}" data-track-rect-y="${refRowLayout.barY.toFixed(2)}"
          data-track-rect-width="${rect.width.toFixed(2)}" data-track-rect-height="${TRACK_BAR_HEIGHT}"
          data-track-is-mirror="0"
          data-track-dataset-id="0"
          data-track-source-kind="${escapeAttr(String(member.sourceKind || "ref_segment"))}"
          data-track-reference-chr-name="${escapeAttr(String(member.referenceChrName || selectedChrName || ""))}"
          data-track-segment-start="${member.segmentStartBp}"
          data-track-segment-end="${member.segmentEndBp}"
          data-track-contig-name="${escapeAttr(member.name)}"
        >
          <rect
            class="track-reference-member${slotClass}"
            x="${rect.x.toFixed(2)}"
            y="${refRowLayout.barY.toFixed(2)}"
            width="${rect.width.toFixed(2)}"
            height="${TRACK_BAR_HEIGHT}"
            rx="${TRACK_HEIGHT_SCALE * 2}"
            ry="${TRACK_HEIGHT_SCALE * 2}"
            data-ref-member-name="${escapeAttr(member.name)}"
            data-ref-member-start-bp="${member.segmentStartBp}"
            data-ref-member-end-bp="${member.segmentEndBp}"
          >
            <desc data-app-tooltip-source>${escapeHtml(member.name)} | start=${member.segmentStartBp} | end=${member.segmentEndBp}</desc>
          </rect>
          <text
            class="track-ctg-label track-reference-member-label is-ref${labelFits ? "" : " is-collision-hidden"}"
            x="${refLabelX.toFixed(2)}"
            y="${refLabelY.toFixed(2)}"
            text-anchor="start"
            data-track-label-for-contig-id="${member.assemblyCtgId}"
            data-track-label-role="ref"
            data-track-label-is-mirror="0"
          >${escapeHtml(
            labelText,
          )}</text>
          ${
            slotToken
              ? `<text class="track-slot-badge" x="${(rect.x + rect.width - 8).toFixed(2)}" y="${(refRowLayout.barY + TRACK_TEXT_OFFSET_Y).toFixed(2)}">${escapeHtml(slotToken)}</text>`
              : ""
          }
        </g>
      `;
    })
    .join("");
  const resolveReferenceTrackHitRect = (refStartBp, refEndBp) => {
    const hitStartBp = Math.min(refStartBp, refEndBp);
    const hitEndBp = Math.max(refStartBp, refEndBp);
    const containingMember = resolvedRefTrackMembers.find((member) =>
      hitStartBp >= member.segmentStartBp && hitEndBp <= member.segmentEndBp,
    );
    if (containingMember) {
      const containingRect = refMemberRectByCtgId.get(containingMember.assemblyCtgId);
      if (containingRect) {
        return {
          ...buildTrackHitRectWithinCtgDisplay({
            ctgRect: containingRect,
            ctgLengthBp: containingMember.totalLength,
            ctgStartOffset: hitStartBp - containingMember.segmentStartBp + 1,
            ctgEndOffset: hitEndBp - containingMember.segmentStartBp + 1,
          }),
          leftClamp: containingRect.x,
          rightClamp: containingRect.x + containingRect.width,
        };
      }
    }
    return buildTrackHitRect({
      ctgStartBp: refStartBp,
      ctgEndBp: refEndBp,
      windowStart: visualWindowStart,
      domainSpanBp: visualDomainSpanBp,
      innerWidth,
    });
  };
  const supportRectByCtgId = buildBaseRectByCtgId(supportLayout);
  const resolveTrackCtgBaseRect = (layout, ctg, index) => {
    if (layout?.alignWithPrimary) {
      const primaryRect = primaryRectByCtgId.get(normalizeSupportDatasetId(ctg?.assemblyCtgId));
      if (primaryRect) {
        return primaryRect;
      }
    }
    if (layout?.isMirror && layout?.alignWithSupport) {
      const supportRect = supportRectByCtgId.get(normalizeSupportDatasetId(ctg?.assemblyCtgId));
      if (supportRect) {
        return supportRect;
      }
    }
    const rects = trackRectsByLayoutId.get(layout.id) || [];
    return rects[index] ?? buildTrackRect(ctg, {
      windowStart: visualWindowStart,
      domainSpanBp: visualDomainSpanBp,
      innerWidth,
    });
  };
  const resolveTrackCtgDisplayRect = (layout, ctg, index) =>
    applyTrackRectHorizontalOffset(
      resolveTrackCtgBaseRect(layout, ctg, index),
      resolveTrackCtgHorizontalOffset(layout.dragRole || layout.role, ctg.assemblyCtgId, {
        datasetId: layout.datasetId || ctg.datasetId,
        phasedTrackId: layout.phasedTrackId || ctg.phasedTrackId,
        phasedTrackItemId: ctg.phasedTrackItemId,
      }),
    );
  const maxRectRight = Math.max(
    innerWidth,
    ...refMemberRects.map((rect) => rect.x + rect.width),
    ...rowLayouts
      .flatMap((layout) => layout.trackModel.ctgs.map((ctg, index) => ({ layout, ctg, index })))
      .map(({ layout, ctg, index }) => {
        const rect = resolveTrackCtgDisplayRect(layout, ctg, index);
        return Number(rect.x) + Number(rect.width);
      })
      .filter((value) => Number.isFinite(value)),
  );
  const minRectLeft = Math.min(
    0,
    ...refMemberRects.map((rect) => rect.x),
    ...rowLayouts
      .flatMap((layout) => layout.trackModel.ctgs.map((ctg, index) => ({ layout, ctg, index })))
      .map(({ layout, ctg, index }) => {
        const rect = resolveTrackCtgDisplayRect(layout, ctg, index);
        return Number(rect.x);
      })
      .filter((value) => Number.isFinite(value)),
  );
  const labelVisibleMinX = Math.floor(Math.min(0, minRectLeft));
  const labelVisibleMaxX = Math.ceil(Math.max(innerWidth, maxRectRight));
  const maxLabelRight = rowLayouts.reduce((layoutMax, layout) => {
    return layout.trackModel.ctgs.reduce((ctgMax, ctg, index) => {
      const rect = resolveTrackCtgDisplayRect(layout, ctg, index);
      const barY = layout.laneTop + ctg.laneIndex * TRACK_LANE_HEIGHT;
      const labelText = resolveTrackCtgLabelText(ctg, ctg.assemblyCtgId);
      const placement = resolveBoundedTrackCtgLabelPlacement({
        ctgName: labelText,
        role: layout.role,
        rect,
        barY,
        barHeight: TRACK_BAR_HEIGHT,
        inlineTextOffsetY: TRACK_TEXT_OFFSET_Y,
        outsideLabelAnchor: "bar-middle",
        hideOutsideLabel: true,
        minVisibleX: labelVisibleMinX,
        maxVisibleX: labelVisibleMaxX,
      });
      if (placement.hidden) {
        return ctgMax;
      }
      const labelRight = resolveTrackCtgLabelRightBoundary({
        x: placement.x,
        labelText,
        tiltAngleDeg: placement.tiltAngleDeg,
        textAnchor: placement.textAnchor,
      });
      return Math.max(ctgMax, labelRight);
    }, layoutMax);
  }, innerWidth);
  const minLabelLeft = rowLayouts.reduce((layoutMin, layout) => {
    return layout.trackModel.ctgs.reduce((ctgMin, ctg, index) => {
      const rect = resolveTrackCtgDisplayRect(layout, ctg, index);
      const barY = layout.laneTop + ctg.laneIndex * TRACK_LANE_HEIGHT;
      const labelText = resolveTrackCtgLabelText(ctg, ctg.assemblyCtgId);
      const placement = resolveBoundedTrackCtgLabelPlacement({
        ctgName: labelText,
        role: layout.role,
        rect,
        barY,
        barHeight: TRACK_BAR_HEIGHT,
        inlineTextOffsetY: TRACK_TEXT_OFFSET_Y,
        outsideLabelAnchor: "bar-middle",
        hideOutsideLabel: true,
        minVisibleX: labelVisibleMinX,
        maxVisibleX: labelVisibleMaxX,
      });
      if (placement.hidden) {
        return ctgMin;
      }
      const labelLeft = resolveTrackCtgLabelLeftBoundary({
        x: placement.x,
        labelText,
        tiltAngleDeg: placement.tiltAngleDeg,
        textAnchor: placement.textAnchor,
      });
      return Math.min(ctgMin, labelLeft);
    }, layoutMin);
  }, 0);
  const renderMinX = Math.floor(Math.min(0, minRectLeft, minLabelLeft));
  const renderMaxX = Math.ceil(Math.max(innerWidth, maxRectRight, maxLabelRight));
  const renderInnerWidth = Math.max(innerWidth, renderMaxX - renderMinX);
  const renderViewBoxMinX = renderMinX;
  if (trackPrefs?.fullRange === true && fullRangeFitPass < 6) {
    const fittedSpan = resolveFullRangeVisibleSpan({
      contentWidth: renderInnerWidth,
      innerWidth,
      domainSpanBp: visualDomainSpanBp,
      viewportWidth: getMeasuredTrackViewportPx("primary"),
    });
    if (fittedSpan !== null && fittedSpan !== trackPrefs.visibleSpanBp) {
      return renderAssemblyTracks({
        ...args,
        trackPrefs: { ...trackPrefs, visibleSpanBp: fittedSpan, allowSubViewportScale: true },
        fullRangeFitPass: fullRangeFitPass + 1,
      });
    }
  }
  const focusCtg = model.primary.ctgs.find((ctg) => ctg.isSelected) || model.primary.ctgs[0] || null;
  const primaryRects = trackRectsByLayoutId.get("primary") || [];
  const focusCtgIndex = focusCtg
    ? model.primary.ctgs.findIndex((ctg) => Number(ctg.assemblyCtgId) === Number(focusCtg.assemblyCtgId))
    : -1;
  const focusOffsetPx = focusCtg
    ? resolveTrackCtgHorizontalOffset("primary", focusCtg.assemblyCtgId)
    : 0;
  const focusRect = focusCtgIndex >= 0 && primaryRects[focusCtgIndex]
    ? applyTrackRectHorizontalOffset(primaryRects[focusCtgIndex], focusOffsetPx)
    : null;
  const fallbackFocusRect = focusCtg
    ? buildTrackRect(focusCtg, {
        windowStart: visualWindowStart,
        domainSpanBp: visualDomainSpanBp,
        innerWidth,
      })
    : null;
  const shiftedFallbackFocusRect = fallbackFocusRect
    ? applyTrackRectHorizontalOffset(fallbackFocusRect, focusOffsetPx)
    : null;
  const focusCenterX = focusCtg
    ? (focusRect
      ? focusRect.centerX
      : shiftedFallbackFocusRect?.centerX ?? 0)
    : 0;
  const focusStartX = focusCtg
    ? (focusRect
      ? focusRect.x
      : shiftedFallbackFocusRect?.x ?? 0)
    : 0;
  const focusCenterContentX = focusCenterX - renderViewBoxMinX;
  const focusStartContentX = focusStartX - renderViewBoxMinX;
  const refTrackX = buildTrackBpX({
    bp: 0,
    windowStart: visualWindowStart,
    domainSpanBp: visualDomainSpanBp,
    innerWidth,
  });
  const refTrackWidth = buildTrackReferenceWidth(resolvedChrLength, visualDomainSpanBp, innerWidth);
  const refWindowEnd = hasResolvedChrLength
    ? resolvedChrLength
    : visualWindowEnd;
  const rulerWindowEnd = Math.max(0, Math.min(visualWindowEnd, refWindowEnd));
  const tickLines = renderSubviewVirtualRuler({
    initialViewportWidth: getMeasuredTrackViewportPx("primary"),
    windowStart: visualWindowStart, windowEnd: rulerWindowEnd, tickBp, innerWidth,
    domainSpanBp: visualDomainSpanBp, tickY1: rulerTop + TRACK_LABEL_OFFSET_Y,
    tickY2: contentBottom - 3 * TRACK_HEIGHT_SCALE,
    tickLabelY: rulerTop - TRACK_LABEL_OFFSET_Y, edgeLabelPadding: TRACK_EDGE_LABEL_PADDING,
  });

  const hiddenPrimaryCtgIdSet = new Set(normalizeTrackSelectionCtgIds(hiddenPrimaryCtgIds));
  const hiddenSupportIds = hiddenSupportCtgIds({ trackView: trackPrefs, selectedChrName, supportDatasetId });
  const isTrackCtgHidden = (layout, id) => !layout.isMirror && (
    layout.role === "primary" ? hiddenPrimaryCtgIdSet.has(Number(id))
      : layout.role === "support" && hiddenSupportIds.has(Number(id)));
  const resolveTrackCtgVerticalOffset = (layout, assemblyCtgId) => isTrackCtgHidden(layout, assemblyCtgId) ? -30 : 0;
  const grtResultEntries = rowLayouts
    .filter((layout) => layout.role === "primary" || layout.role === "support" || layout.isMirror)
    .flatMap((layout) => layout.trackModel.ctgs.map((ctg, index) => {
      if (isTrackCtgHidden(layout, ctg.assemblyCtgId)) {
        return null;
      }
      const rect = resolveTrackCtgDisplayRect(layout, ctg, index);
      return {
        key: `${layout.id}:${ctg.assemblyCtgId}:${index}`,
        ctg: { ...ctg, orient: resolveTrackCtgOrient(ctg) },
        rect,
        y: layout.laneTop + ctg.laneIndex * TRACK_LANE_HEIGHT,
        height: TRACK_BAR_HEIGHT,
        isMirror: layout.isMirror === true,
      };
    }).filter(Boolean));
  const grtResultScene = grtResultContext?.available
    ? buildGrtResultScene({
      plan: grtResultPlan,
      entries: grtResultEntries,
      maskVisibleCtgs: true,
      layers: grtResultContext.mainLayers,
      escapeHtml,
      resultName: i18n.grtResult.resultName,
      gapLabel: i18n.grtResult.gapLabel,
    })
    : { hasVisibleResult: false, overlaysByKey: new Map(), junctionMarkup: "", evidenceMarkup: "" };

  const subviewTrackSelections = getSubviewTrackSelections(subview);
  const isSubviewTrackLabelSelected = (layout, trackLabelRole) => {
    if (!trackLabelRole) {
      return false;
    }
    const labelSource = layout?.isMirror ? "mirror" : "mother";
    const labelDatasetId = normalizeSupportDatasetId(layout?.datasetId);
    return subviewTrackSelections.some((selection) => {
      if (selection?.role !== trackLabelRole) {
        return false;
      }
      if (trackLabelRole === "phased") {
        const selectionPhasedTrackId = normalizeSupportDatasetId(selection?.phasedTrackId);
        const labelPhasedTrackId = normalizeSupportDatasetId(layout?.phasedTrackId);
        return selectionPhasedTrackId !== null && selectionPhasedTrackId === labelPhasedTrackId;
      }
      if (trackLabelRole !== "support") {
        return true;
      }
      const selectionDatasetId = normalizeSupportDatasetId(selection?.datasetId);
      if (selectionDatasetId !== null && selectionDatasetId !== labelDatasetId) {
        return false;
      }
      const selectionSource = selection?.isMirror === true
        ? "mirror"
        : normalizeSubviewTrackSource(selection?.source);
      return selectionSource === labelSource;
    });
  };
  const labelRows = [supportLayout, refRowLayout, ...rowLayouts.filter((layout) => layout.id !== "support")]
    .filter((layout) => Boolean(layout))
    .map((layout) => {
      const trackLabelRole = normalizeTrackRole(layout.interactiveRole || layout.role);
      const selectableTrackLabel = trackLabelRole && layout.selectable !== false;
      const isSelectedTrackLabel = selectableTrackLabel && isSubviewTrackLabelSelected(layout, trackLabelRole);
      const roleClass =
        `${layout.id === "ref" ? " is-ref" : layout.className ? ` ${layout.className}` : ""}`
        + `${selectableTrackLabel ? " is-track-selectable" : ""}`
        + `${isSelectedTrackLabel ? " is-subview-track-selected" : ""}`;
      const labelTop = Number.isFinite(layout.labelTop) ? layout.labelTop : layout.rowTop;
      const trackLabelDatasetId = normalizeSupportDatasetId(layout.datasetId);
      const trackLabelIsMirror = layout.isMirror ? "1" : "0";
      const trackLabelSource = layout.isMirror ? "mirror" : "mother";
      const phasedTrackId = normalizeSupportDatasetId(layout.phasedTrackId);
      const phasedHaplotypeKey = String(layout.phasedHaplotypeKey || "").trim();
      const phasedTrackAttrs = trackLabelRole === "phased"
        ? ` data-track-label-phased-track-id="${phasedTrackId || 0}" data-track-label-phased-haplotype-key="${escapeAttr(phasedHaplotypeKey)}"`
        : "";
      const trackLabelAttrs = selectableTrackLabel
        ? ` data-track-label-role="${trackLabelRole}" data-track-label-selectable="1" data-track-label-source="${trackLabelSource}" data-track-label-is-mirror="${trackLabelIsMirror}" data-track-label-dataset-id="${trackLabelDatasetId || 0}"${phasedTrackAttrs}`
        : "";
      return `<div class="assembly-track-label-row${roleClass}" style="top:${labelTop}px"${trackLabelAttrs} data-app-tooltip="${escapeAttr(layout.label)}" data-app-tooltip-overflow=".assembly-track-label-name" aria-label="${escapeAttr(layout.id === "ref" ? `${layout.label} [R]` : layout.label)}">
        ${renderTrackIdentity(layout.displayLabel ?? layout.label, layout.id === "ref" ? "ref" : layout.role)}
      </div>`;
    })
    .join("");

  const collinearityBandItems = rowLayouts
    .flatMap((layout) => {
      if (!layout.includeBands) {
        return [];
      }
      if (!layout.trackModel.ctgs.length) {
        return [];
      }
      return layout.trackModel.ctgs.flatMap((ctg, ctgIndex) => {
        const isHiddenPrimaryCtg =
          isTrackCtgHidden(layout, ctg.assemblyCtgId);
        if (isHiddenPrimaryCtg) {
          return [];
        }
        const hits = resolveTrackRenderableHits(ctg);
        if (!hits.length) {
          return [];
        }
        const ctgDisplayRect = resolveTrackCtgDisplayRect(layout, ctg, ctgIndex);
        return hits.flatMap((hit) => {
          const hitBlockLength = normalizePositiveInt(hit?.blockLength ?? hit?.block_length) ?? 0;
          if (hitBlockLength < blockLength) {
            return [];
          }
          const hitIdentityPct = resolveHitIdentityPct(hit);
          if (hitIdentityPct < minIdentityPct) {
            return [];
          }
          const hitStartOffset = Number(hit?.ctgStart ?? hit?.ctg_start);
          const hitEndOffset = Number(hit?.ctgEnd ?? hit?.ctg_end);
          const refStartBp = Number(hit?.refStart ?? hit?.ref_start);
          const refEndBp = Number(hit?.refEnd ?? hit?.ref_end);
          if (
            !Number.isFinite(hitStartOffset) ||
            !Number.isFinite(hitEndOffset) ||
            !Number.isFinite(refStartBp) ||
            !Number.isFinite(refEndBp)
          ) {
            return [];
          }
          return splitReferenceBandHit(hit, resolvedRefTrackMembers, resolveTrackHitDisplayReversed(ctg, hit)).map((part) => {
            const hitStartOffset = Number(part.ctgStart ?? part.ctg_start);
            const hitEndOffset = Number(part.ctgEnd ?? part.ctg_end);
            const refStartBp = Number(part.refStart ?? part.ref_start);
            const refEndBp = Number(part.refEnd ?? part.ref_end);
            const ctgRect = buildTrackHitRectWithinCtgDisplay({
              ctgRect: ctgDisplayRect,
              ctgLengthBp: ctg.lengthBp,
              ctgStartOffset: hitStartOffset,
              ctgEndOffset: hitEndOffset,
            });
            const refRect = resolveReferenceTrackHitRect(refStartBp, refEndBp);
            const ctgVerticalOffset = resolveTrackCtgVerticalOffset(layout, ctg.assemblyCtgId);
            const ctgLaneTop = layout.laneTop + ctg.laneIndex * TRACK_LANE_HEIGHT + ctgVerticalOffset;
            const bandPoints = buildCollinearityBandPoints({
              ctgRect,
              refRect,
              // Reference fragments can extend past the nominal ruler after
              // minimum visual gaps are inserted. Keep their exact endpoints.
              refLeftClamp: refRect.leftClamp ?? refTrackX,
              refRightClamp: refRect.rightClamp ?? refTrackX + refTrackWidth,
              refTop: refRowLayout.barY,
              refBottom: refRowLayout.barY + TRACK_BAR_HEIGHT,
              ctgTop: ctgLaneTop,
              ctgBottom: ctgLaneTop + TRACK_BAR_HEIGHT,
              direction: layout.connectorDirection,
              reversed: resolveTrackHitDisplayReversed(ctg, hit),
            });
            const trackRole = layout.interactiveRole || layout.role;
            const phasedTrackId = trackRole === "phased"
              ? normalizeSupportDatasetId(layout.phasedTrackId ?? ctg.phasedTrackId)
              : null;
            const phasedTrackItemId = trackRole === "phased"
              ? normalizeSupportDatasetId(ctg.phasedTrackItemId)
              : null;
            return {
              mainEndpointKeys: Object.fromEntries(["left", "right"].map((edge) => [edge,
                mainAlignmentEndpointKey(selectedChrName, ctg, hit, edge, trackRole, layout.datasetId ?? ctg.datasetId)])),
              mainHitKey: ["primary", "support"].includes(trackRole) && !part.referenceProjectionApproximate
                && Number.isSafeInteger(Number(hit.queryStart ?? hit.query_start))
                && Number.isSafeInteger(Number(hit.queryEnd ?? hit.query_end))
                ? mainAlignmentKey(selectedChrName, ctg, hit, trackRole, layout.datasetId ?? ctg.datasetId) : "",
              identityPct: readHitIdentityPct(hit),
              tooltipText: `${ctg.name || ctg.assemblyCtgId}: ${Math.round(hitStartOffset)}–${Math.round(hitEndOffset)} | ${selectedChrName}: ${refStartBp}–${refEndBp} | ${alignmentBandTooltipMetrics({ identityPct: readHitIdentityPct(hit), alignLength: hitBlockLength })}${part.referenceProjectionApproximate ? ` | ${i18n.trackControls.approximateReferenceProjection}` : ""}`,
              refStartBp,
              refEndBp,
              queryStart: Number(hit.queryStart ?? hit.query_start),
              queryEnd: Number(hit.queryEnd ?? hit.query_end),
              approximate: Boolean(part.referenceProjectionApproximate),
              className: layout.className ? ` ${layout.className}` : "",
              tone: trackRole === "support" ? "companion" : "primary",
              trackRole,
              contigId: ctg.assemblyCtgId,
              phasedTrackId,
              phasedTrackItemId,
              phasedHaplotypeKey: trackRole === "phased"
                ? String(layout.phasedHaplotypeKey || ctg.phasedHaplotypeKey || "").trim()
                : "",
              points: bandPoints,
              anchors: bandBoundaryAnchors(bandPoints, layout.connectorDirection, resolveTrackHitDisplayReversed(ctg, hit)),
            };
          });
        });
      });
    })
    .filter(Boolean);
  const mainAnchorKeys = args.mainAnchorKeys || new Set();
  const collinearityBands = sortAlignmentBands(collinearityBandItems)
    .map((band) => {
      const phasedBandAttrs = band.trackRole === "phased"
        ? ` data-band-phased-track-id="${band.phasedTrackId || 0}" data-band-phased-track-item-id="${band.phasedTrackItemId || 0}" data-band-phased-haplotype-key="${escapeAttr(band.phasedHaplotypeKey || "")}"`
        : "";
      return `<polygon class="track-collinearity-band${band.className}" data-band-track-role="${escapeAttr(
          band.trackRole,
        )}" data-band-contig-id="${band.contigId}"${phasedBandAttrs}${band.mainHitKey ? ` data-main-alignment-key="${escapeAttr(band.mainHitKey)}"` : ""} data-band-left-anchor="${band.anchors.left}" data-band-right-anchor="${band.anchors.right}" data-band-query-start="${band.queryStart}" data-band-query-end="${band.queryEnd}" data-band-ref-start="${band.refStartBp}" data-band-ref-end="${band.refEndBp}" data-band-approximate="${band.approximate ? "1" : "0"}" data-track-band-proxy="1" data-subview-band-tooltip="${escapeAttr(band.tooltipText)}" points="${band.points}" ${alignmentBandSvgAttrs(band)}></polygon>`;
    })
    .join("");

  const mainAlignmentAnchors = collinearityBandItems.map((band) =>
    renderMainAlignmentAnchors(band, mainAnchorKeys, escapeAttr)).join("");

  const sourceGapConnections = rowLayouts.map((layout) => renderSourceGapConnections(
    layout.trackModel.ctgs.filter((ctg) => !(isTrackCtgHidden(layout, ctg.assemblyCtgId)))
      .map((ctg) => ({ ctg, dragKey: `main:${layout.id}:${ctg.assemblyCtgId}:${ctg.phasedTrackItemId || 0}`, rect: resolveTrackCtgDisplayRect(layout, ctg, layout.trackModel.ctgs.indexOf(ctg)),
        y: layout.laneTop + ctg.laneIndex * TRACK_LANE_HEIGHT, height: TRACK_BAR_HEIGHT })), escapeHtml,
  )).join("");

  const rowBlocks = rowLayouts
    .map((layout) => {
      const rowBgClass = layout.className ? ` ${layout.className}` : "";
      if (!layout.trackModel.ctgs.length) {
        return `<text class="track-row-empty-label" x="12" y="${(layout.laneTop + TRACK_TEXT_OFFSET_Y).toFixed(2)}">${escapeHtml(
            layout.emptyMessage,
          )}</text>`;
      }
      const selectedTrackCtgIds = new Set(normalizeTrackSelectionCtgIds(selectionCtgIds));
      const renderEntries = layout.trackModel.ctgs
        .map((ctg, index) => {
          const rect = resolveTrackCtgDisplayRect(layout, ctg, index);
          const ctgVerticalOffset = resolveTrackCtgVerticalOffset(layout, ctg.assemblyCtgId);
          const y = layout.laneTop + ctg.laneIndex * TRACK_LANE_HEIGHT + ctgVerticalOffset;
          const baseLabelText = resolveTrackCtgLabelText(ctg, ctg.assemblyCtgId);
          const grtPlacementMode = String(ctg?.grtPlacementMode || "").trim();
          const labelText = grtPlacementMode && grtPlacementMode !== "normal"
            ? `${baseLabelText} [${grtPlacementMode}]`
            : baseLabelText;
          const labelPlacement = resolveBoundedTrackCtgLabelPlacement({
            ctgName: labelText,
            role: layout.interactiveRole || layout.role,
            rect,
            barY: y,
            barHeight: TRACK_BAR_HEIGHT,
            inlineTextOffsetY: TRACK_TEXT_OFFSET_Y,
            outsideLabelAnchor: "bar-middle",
            hideOutsideLabel: true,
            minVisibleX: labelVisibleMinX,
            maxVisibleX: labelVisibleMaxX,
          });
          const slotToken = getSubviewSlotToken(
            subview,
            layout.interactiveRole || layout.role,
            ctg.assemblyCtgId,
          );
          const activeClass = ctg.isSelected ? " is-active" : "";
          const slotClass = slotToken ? " is-subview-selected" : "";
          const multiSelectedClass = selectedTrackCtgIds.has(Number(ctg.assemblyCtgId)) ? " is-multi-selected" : "";
          const hiddenClass = ctgVerticalOffset < 0 ? " is-hidden-contig" : "";
          const mirrorClass = layout.isMirror ? " is-mirror" : "";
          const historyHighlightClass = layout.role === "primary"
            && Number(historyHighlightCtgId) === Number(ctg.assemblyCtgId)
            ? " is-history-highlighted"
            : "";
          const groupClass = `track-ctg-group${activeClass}${slotClass}${multiSelectedClass}${hiddenClass}${mirrorClass}${rowBgClass}${historyHighlightClass}`;
          const originAttr = rect.referenceAnchorBp && layout.role !== "phased"
            ? ` data-track-reference-anchor-bp="${rect.referenceAnchorBp}"` : "";
          const shiftAttr = rect.autoShiftBp > 0 && layout.role !== "phased"
            ? ` data-track-auto-shift-bp="${rect.autoShiftBp}"` : "";
          const rectMetricsAttrs = `data-track-rect-x="${rect.x.toFixed(2)}" data-track-rect-y="${y.toFixed(2)}" data-track-rect-width="${rect.width.toFixed(2)}" data-track-rect-height="${TRACK_BAR_HEIGHT}"${originAttr}${shiftAttr}`;
          const phasedTrackId = normalizeSupportDatasetId(layout.phasedTrackId);
          const phasedTrackItemId = normalizeSupportDatasetId(ctg.phasedTrackItemId);
          const phasedHaplotypeKey = String(layout.phasedHaplotypeKey || ctg.phasedHaplotypeKey || "").trim();
          const phasedAttrs = (layout.interactiveRole || layout.role) === "phased"
            ? ` data-track-phased-track-id="${phasedTrackId || 0}" data-track-phased-track-item-id="${phasedTrackItemId || 0}" data-track-phased-haplotype-key="${escapeAttr(phasedHaplotypeKey)}"`
            : "";
          const phasedLabelAttrs = (layout.interactiveRole || layout.role) === "phased"
            ? ` data-track-label-phased-track-id="${phasedTrackId || 0}" data-track-label-phased-track-item-id="${phasedTrackItemId || 0}" data-track-label-phased-haplotype-key="${escapeAttr(phasedHaplotypeKey)}"`
            : "";
          const groupAttrs = layout.selectable
            ? `data-source-gap-drag-key="${escapeAttr(`main:${layout.id}:${ctg.assemblyCtgId}:${ctg.phasedTrackItemId || 0}`)}" ${sourceFragmentDragAttrs(ctg, escapeAttr)} ${sourceIntervalProjectionAttrs(ctg, escapeAttr, resolveTrackCtgOrient(ctg))} data-track-contig-id="${ctg.assemblyCtgId}" data-track-role="${layout.interactiveRole || layout.role}" data-track-contig-name="${escapeAttr(ctg.name)}" data-track-is-mirror="${layout.isMirror ? "1" : "0"}" data-track-dataset-id="${Number(layout.datasetId || 0)}" data-track-ref-orient="${escapeAttr(resolveTrackCtgOrient(ctg))}"${phasedAttrs} ${rectMetricsAttrs}`
            : "";
          const labelAttrs = layout.selectable
            ? ` data-track-label-for-contig-id="${ctg.assemblyCtgId}" data-track-label-role="${escapeAttr(layout.interactiveRole || layout.role)}" data-track-label-is-mirror="${layout.isMirror ? "1" : "0"}"${phasedLabelAttrs}`
            : "";
          const sourceTagMarkup = renderDerivedSourceSvgTag(ctg);
          const labelMarkup = labelPlacement.hidden
            ? ""
            : `<text class="track-ctg-label${mirrorClass}${rowBgClass}${labelPlacement.classSuffix}" x="${labelPlacement.x.toFixed(2)}" y="${labelPlacement.y.toFixed(2)}"${labelPlacement.transformAttr} text-anchor="${labelPlacement.textAnchor}"${labelAttrs}>${escapeHtml(
              labelText,
            )}${sourceTagMarkup}</text>`;
          const endMarkers = renderEndMarkers({ ctg, rect, y, barHeight: TRACK_BAR_HEIGHT,
            flipped: ctg.phasedMarkerFlip, i18n, escapeAttr, escapeHtml });
          const nRegionMarkerMarkup = renderNRegionMarkersForTrackCtg({
            escapeAttr, escapeHtml,
            ctg,
            rect,
            y,
            barHeight: TRACK_BAR_HEIGHT,
            role: layout.interactiveRole || layout.role,
            isMirror: layout.isMirror,
          });
          const fragmentRole = layout.interactiveRole || layout.role;
          const anchorFragments = fragmentRole === "primary" && activeHitsTrackKey && activeHitsTrackKey !== "primary"
            ? "" : renderMainAnchorFragments({ ctg, chrName: selectedChrName, role: fragmentRole,
              datasetId: layout.datasetId ?? ctg.datasetId, active: mainAnchorKeys, prefs: trackPrefs,
              rect, y, height: TRACK_BAR_HEIGHT, escapeHtml });
          const grtOverlayKey = `${layout.id}:${ctg.assemblyCtgId}:${index}`;
          const grtOverlayMarkup = grtResultContext?.mainEnabled
            ? grtResultScene.overlaysByKey.get(grtOverlayKey) || ""
            : "";
          return {
            ctg,
            rect,
            markup: `<g class="${groupClass}" ${groupAttrs} data-grt-result-entry-key="${escapeAttr(grtOverlayKey)}"${anchorFragments ? ' data-main-anchor-segmented="1"' : ""}>
            <rect
              class="track-ctg${activeClass}${slotClass}${multiSelectedClass}${hiddenClass}${mirrorClass}${rowBgClass}"
              data-track-focus="${ctg.isSelected ? "true" : "false"}"
              x="${rect.x.toFixed(2)}"
              y="${y.toFixed(2)}"
              width="${rect.width.toFixed(2)}"
              height="${TRACK_BAR_HEIGHT}"
              rx="${TRACK_HEIGHT_SCALE * 2}"
              ry="${TRACK_HEIGHT_SCALE * 2}"
            >
              <desc data-app-tooltip-source>${escapeHtml(ctg.name)} | Start: ${ctg.startBp} bp | Length: ${ctg.lengthBp} bp</desc>
            </rect>
            ${["primary", "support"].includes(fragmentRole) ? `<g data-main-anchor-fragments="1">${anchorFragments}</g>` : ""}
            ${renderGrtResultOverlayGroup({
              entryKey: grtOverlayKey,
              markup: grtOverlayMarkup,
              escapeAttr,
            })}
            ${nRegionMarkerMarkup}
            ${renderManualSplitMarkers(ctg, rect, y, TRACK_BAR_HEIGHT, escapeHtml)}
            ${labelMarkup}
            ${
              slotToken
                ? `<text class="track-slot-badge" x="${(rect.x + rect.width - 8).toFixed(2)}" y="${(y + TRACK_TEXT_OFFSET_Y).toFixed(2)}">${escapeHtml(slotToken)}</text>`
                : ""
            }
            ${
              endMarkers
                ? `<g class="track-annotation-markers" data-track-annotation-markers="1">${endMarkers}</g>`
                : ""
            }
          </g>`,
          };
        })
        .filter((entry) => entry && entry.markup);
      const blocks = sortTrackEntriesForRender(renderEntries)
        .map((entry) => entry.markup)
        .join("");
      return blocks;
    })
    .join("");

  const refBaseBar = resolvedRefTrackMembers.length <= 1
    ? `
    <rect
      class="track-reference-bar"
      x="${refTrackX.toFixed(2)}"
      y="${refRowLayout.barY.toFixed(2)}"
      width="${refTrackWidth.toFixed(2)}"
      height="${TRACK_BAR_HEIGHT}"
      rx="0"
      ry="0"
      data-ref-span-bp="${resolvedChrLength ?? model.primary.domainSpanBp}"
    ></rect>`
    : "";
  const refRow = `
    ${refBaseBar}
    ${refMemberBlocks}
  `;

  const createPhasedTrackButton = renderCreatePhasedTrackButton({
    phasedAssemblyEnabled,
    phasedTrackCount: phasedChrTracks.length,
    i18n,
  });
  const grtResultControls = renderGrtResultControls({
    scope: "main",
    context: grtResultContext,
    i18n,
    escapeHtml,
    escapeAttr,
  });
  const inlineControls = renderAssemblyTrackInlineControls({
    trackPrefs,
    supportDsCtgLenRules,
    chrLength,
    mainTrackDatasetOptions,
    supportDatasetOptions,
    supportDatasetId,
    primaryTrackDatasetId,
    selectedChrName,
    mainViewHistory,
    i18n,
    leadingControls: grtResultControls,
    editingControls: createPhasedTrackButton,
  });
  const grtResultToastMarkup = grtResultToast?.scope === "main"
    && grtResultToast?.chrName === selectedChrName
    ? `<div class="grt-result-toast" role="status">${escapeHtml(i18n.grtResult.noMainIntervals)}</div>`
    : "";
  const supportDsCtgLenRulesDialog = supportDsCtgLenRulesDialogOpen
    ? renderSupportDsCtgLenRulesDialog({
      rules: supportDsCtgLenRules,
      chrLength: resolvedChrLength,
      supportDsCtgLen: trackPrefs.supportDsCtgLen,
      i18n,
    })
    : "";
  return `
    <div class="assembly-track-unified assembly-track-panel" data-show-telomeres="${trackPrefs.showTelomeres ? "true" : "false"}" data-show-centromeres="${trackPrefs.showCentromeres ? "true" : "false"}">
      ${renderAssemblyMainViewHeader({ scopeControls, inlineControls, i18n,
        sceneVisible: grtResultScene.hasVisibleResult })}
      ${grtResultToastMarkup}
      <div class="assembly-track-layout">
        ${renderAlignmentIdentityLegend(i18n.trackControls, escapeAttr)}
        <div class="assembly-track-label-column" style="width:${LABEL_COLUMN_WIDTH_PX}px;height:${contentBottom}px">
          ${labelRows}
        </div>
        <div
          class="assembly-track-scroll"
          data-track-role="primary"
          data-view-navigation-content="${hasNavigableTrackContent ? "1" : "0"}"
          data-view-navigation-start-bp="${visualWindowStart + renderMinX * visualDomainSpanBp / innerWidth}"
          data-view-navigation-end-bp="${visualWindowStart + renderMaxX * visualDomainSpanBp / innerWidth}"
          data-focus-center="${focusCenterContentX}"
          data-focus-start="${focusStartContentX}"
          data-track-window-start-bp="${visualWindowStart}"
          data-track-domain-span-bp="${visualDomainSpanBp}"
          data-track-inner-width="${innerWidth}"
          data-track-viewbox-min-x="${renderViewBoxMinX}"
        >
          ${renderTrackBandCanvasLayer({
            sceneKind: "main-track",
            width: renderInnerWidth,
            height: contentBottom,
            viewBoxMinX: renderViewBoxMinX,
            bands: collinearityBandItems,
          })}
          <svg class="assembly-track-svg" data-track-band-svg-overlay="1" width="${renderInnerWidth}" height="${contentBottom}" viewBox="${renderViewBoxMinX} 0 ${renderInnerWidth} ${contentBottom}" preserveAspectRatio="xMinYMin meet">
            <line class="track-ruler-line" x1="${refTrackX.toFixed(2)}" y1="${rulerTop}" x2="${(refTrackX + refTrackWidth).toFixed(2)}" y2="${rulerTop}" />
            ${tickLines}
            ${collinearityBands}
            ${mainAlignmentAnchors}
            ${renderGrtResultOverlayGroup({
              layer: "evidence",
              markup: grtResultContext?.mainEnabled ? grtResultScene.evidenceMarkup : "",
              escapeAttr,
            })}
            ${sourceGapConnections}
            ${rowBlocks}
            ${refRow}
            ${renderGrtResultOverlayGroup({
              layer: "junction",
              markup: grtResultContext?.mainEnabled ? grtResultScene.junctionMarkup : "",
              escapeAttr,
            })}
          </svg>
        </div>
      </div>
      ${supportDsCtgLenRulesDialog}
    </div>
  `;
}

function renderSupportDsCtgLenRulesDialog({ rules = [], chrLength = null, supportDsCtgLen = 0, i18n }) {
  const resolvedChrLength = normalizePositiveInt(chrLength) ?? 1;
  const rows = normalizeSupportRulesForDialog(rules, {
    chrLength: resolvedChrLength,
    supportDsCtgLen,
  });
  const labels = i18n.trackControls;
  const rowHtml = rows.map((rule, index) => renderSupportDsCtgLenRulesDialogRow(rule, index, labels)).join("");
  const baseline = JSON.stringify(rows.map((rule) => ({
    startMb: formatRuleMbValue(rule.startBp <= 1 ? 0 : rule.startBp / 1_000_000),
    endMb: formatRuleMbValue(rule.endBp / 1_000_000),
    supportDsCtgLen: String(rule.supportDsCtgLen),
  })));
  return `
    <div class="modal-overlay assembly-support-ds-len-rules-overlay" data-support-ds-ctg-len-rules-overlay="1">
      <article
        class="card modal-dialog assembly-support-ds-len-rules-dialog"
        role="dialog"
        aria-modal="true"
        aria-label="${escapeAttr(labels.supportDatasetLengthRulesTitle)}"
        data-support-ds-ctg-len-rules-dialog="1"
        data-support-ds-ctg-len-rules-chr-length="${resolvedChrLength}"
        data-support-ds-ctg-len-rules-delete-label="${escapeAttr(labels.supportDatasetLengthRulesDelete)}"
        data-support-ds-ctg-len-rules-baseline="${escapeAttr(baseline)}"
        data-support-ds-ctg-len-rules-unsaved-message="${escapeAttr(labels.supportDatasetLengthRulesUnsavedClose)}"
      >
        <div class="assembly-support-ds-len-rules-head">
          <h4>${escapeHtml(labels.supportDatasetLengthRulesTitle)}</h4>
          <button
            type="button"
            class="dialog-close-button assembly-support-ds-len-rules-close"
            data-support-ds-ctg-len-rules-close="1"
            aria-label="${escapeAttr(labels.supportDatasetLengthRulesClose)}"
            data-app-tooltip="${escapeAttr(labels.supportDatasetLengthRulesClose)}"
          >×</button>
        </div>
        <div class="assembly-support-ds-len-rules-body">
          <table class="records-table assembly-support-ds-len-rules-table">
            <thead>
              <tr>
                <th>${escapeHtml(labels.supportDatasetLengthRulesStartMb)}</th>
                <th>${escapeHtml(labels.supportDatasetLengthRulesEndMb)}</th>
                <th>${escapeHtml(labels.supportDatasetLengthRulesLenBp)}</th>
                <th>${escapeHtml(labels.supportDatasetLengthRulesDelete)}</th>
              </tr>
            </thead>
            <tbody data-support-ds-ctg-len-rules-body="1">${rowHtml}</tbody>
          </table>
        </div>
        <div class="assembly-support-ds-len-rules-foot">
          <button type="button" class="button ghost" data-support-ds-ctg-len-rules-add="1">${escapeHtml(labels.supportDatasetLengthRulesAdd)}</button>
          <div class="assembly-support-ds-len-rules-actions">
            <button type="button" class="button ghost" data-support-ds-ctg-len-rules-reset="1">${escapeHtml(labels.supportDatasetLengthRulesReset)}</button>
            <button type="button" class="button primary" data-support-ds-ctg-len-rules-save="1">${escapeHtml(labels.supportDatasetLengthRulesSave)}</button>
          </div>
        </div>
      </article>
    </div>
  `;
}

function renderSupportDsCtgLenRulesDialogRow(rule, index, labels) {
  return `
    <tr data-support-ds-ctg-len-rules-row="1">
      <td><input type="number" step="0.001" min="0" value="${escapeAttr(formatRuleMbValue(rule.startBp <= 1 ? 0 : rule.startBp / 1_000_000))}" data-support-ds-rule-field="startMb" aria-label="${escapeAttr(labels.supportDatasetLengthRulesStartMb)}"></td>
      <td><input type="number" step="0.001" min="0" value="${escapeAttr(formatRuleMbValue(rule.endBp / 1_000_000))}" data-support-ds-rule-field="endMb" aria-label="${escapeAttr(labels.supportDatasetLengthRulesEndMb)}"></td>
      <td><input type="text" inputmode="numeric" pattern="[0-9]*" value="${escapeAttr(String(rule.supportDsCtgLen))}" data-support-ds-rule-field="supportDsCtgLen" aria-label="${escapeAttr(labels.supportDatasetLengthRulesLenBp)}"></td>
      <td><button type="button" class="button ghost tiny" data-support-ds-ctg-len-rules-delete="1" aria-label="${escapeAttr(labels.supportDatasetLengthRulesDelete)} ${index + 1}">${escapeHtml(labels.supportDatasetLengthRulesDelete)}</button></td>
    </tr>
  `;
}

function normalizeSupportRulesForDialog(rules, { chrLength, supportDsCtgLen }) {
  const normalized = getSupportDsCtgLenRulesForChr({ current: rules }, "current", { chrLength });
  if (normalized.length) {
    return normalized;
  }
  return [{
    startBp: 1,
    endBp: normalizePositiveInt(chrLength) ?? 1,
    supportDsCtgLen: normalizeNonNegativeInt(supportDsCtgLen) ?? 0,
  }];
}

function formatRuleMbValue(value) {
  const normalized = Number(value);
  if (!Number.isFinite(normalized)) {
    return "0";
  }
  return normalized.toFixed(6).replace(/\.?0+$/, "");
}


  return {
    renderAssemblyMainTab,
    renderAssemblyMainMembersPanel,
    renderAssemblyStatusToast,
    renderAssemblySubviewPanel,
  };
}

export function renderAssemblyFinalPathCard(state, deps = {}) {
  return renderAssemblyFinalPathCardImpl(state, deps);
}

export function renderAssemblyMainTab(state, deps = {}) {
  return createRenderTracksRenderer(deps).renderAssemblyMainTab(state);
}

export function renderAssemblyMainTrackSections(state, deps = {}) {
  return createRenderTracksRenderer(deps).renderAssemblyMainTab(state, {
    includeFinalPath: false,
    includeSubview: false,
  });
}

export function renderAssemblySubviewPanel(state, deps = {}) {
  return createRenderTracksRenderer(deps).renderAssemblySubviewPanel(state);
}

export function renderAssemblyStatusToast(state, deps = {}) {
  return createRenderTracksRenderer(deps).renderAssemblyStatusToast(state?.assembly);
}

function isFiniteTrackMetric(value) {
  return Number.isFinite(Number(value));
}

function resolveTrackBpPerPixel({ domainSpanBp, innerWidth } = {}) {
  const domain = Number(domainSpanBp);
  const width = Number(innerWidth);
  if (!Number.isFinite(domain) || !Number.isFinite(width) || domain <= 0 || width <= 0) {
    return 0;
  }
  return domain / width;
}

export function convertTrackOffsetPxToBp(offsetPx, scaleContext) {
  const offset = Number(offsetPx);
  const bpPerPixel = resolveTrackBpPerPixel(scaleContext);
  if (!Number.isFinite(offset) || bpPerPixel <= 0) {
    return 0;
  }
  return roundTrackMetric(offset * bpPerPixel);
}

function convertTrackOffsetBpToPx(offsetBp, scaleContext) {
  const offset = Number(offsetBp);
  const bpPerPixel = resolveTrackBpPerPixel(scaleContext);
  if (!Number.isFinite(offset) || bpPerPixel <= 0) {
    return 0;
  }
  return roundTrackMetric(offset / bpPerPixel);
}

function buildSupportMirroredCtgsForRender({
  supportMirroredCtgs,
  selectedChrName,
  supportDatasetId,
  supportDatasetName,
  supportModelCtgs,
  supportDatasetOptions,
}) {
  const currentDatasetId = normalizeSupportDatasetId(supportDatasetId);
  const currentDatasetName = String(supportDatasetName || "");
  const selectedChr = String(selectedChrName || "").trim();
  const liveSupportById = new Map(
    (Array.isArray(supportModelCtgs) ? supportModelCtgs : []).map((ctg) => [
      normalizeSupportDatasetId(ctg?.assemblyCtgId),
      ctg,
    ]),
  );
  return normalizeSupportMirroredCtgs(supportMirroredCtgs)
    .filter((entry) => !selectedChr || !entry.chrName || entry.chrName === selectedChr)
    .map((entry) => {
      const optionLabel = (Array.isArray(supportDatasetOptions) ? supportDatasetOptions : []).find(
        (item) => normalizeSupportDatasetId(item?.datasetId) === entry.datasetId,
      )?.label || "";
      const fallbackDatasetName = currentDatasetId === entry.datasetId ? currentDatasetName : optionLabel;
      const liveCtg = currentDatasetId === entry.datasetId
        ? liveSupportById.get(entry.assemblyCtgId) || null
        : null;
      if (!liveCtg) {
        return {
          ...entry,
          datasetName: entry.datasetName || fallbackDatasetName || `ds-${entry.datasetId}`,
          hits: Array.isArray(entry?.hits) ? entry.hits.map((hit) => ({ ...hit })) : [],
        };
      }
      const liveLength = Math.max(
        1,
        normalizePositiveInt(liveCtg?.lengthBp ?? liveCtg?.totalLength ?? entry.lengthBp) ?? entry.lengthBp,
      );
      const liveStart = Math.max(0, normalizeNonNegativeInt(liveCtg?.startBp ?? entry.startBp) ?? entry.startBp);
      return {
        ...entry,
        datasetName: entry.datasetName || fallbackDatasetName || `ds-${entry.datasetId}`,
        name: String(liveCtg?.name || entry.name || `Ctg${entry.assemblyCtgId}`),
        originSourceSeqId: liveCtg.originSourceSeqId,
        sourceFragment: liveCtg.sourceFragment,
        telomereMarks: liveCtg.telomereMarks,
        centromereMarks: liveCtg.centromereMarks,
        totalLength: Math.max(
          1,
          normalizePositiveInt(liveCtg?.totalLength ?? liveCtg?.lengthBp ?? entry.totalLength) ?? entry.totalLength,
        ),
        anchorStart: normalizeNonNegativeInt(liveCtg?.anchorStart ?? entry.anchorStart),
        referenceAnchorBp: liveCtg.referenceAnchorBp,
        lengthBp: liveLength,
        startBp: liveStart,
        endBp: Math.max(
          1,
          normalizePositiveInt(liveCtg?.endBp) ?? (liveStart + liveLength - 1),
        ),
        laneIndex: Math.max(0, normalizeNonNegativeInt(liveCtg?.laneIndex ?? entry.laneIndex) ?? entry.laneIndex),
        orient: resolveTrackCtgOrientValue(liveCtg),
        hits: Array.isArray(liveCtg?.hits)
          ? liveCtg.hits.map((hit) => ({ ...hit }))
        : (Array.isArray(entry?.hits) ? entry.hits.map((hit) => ({ ...hit })) : []),
      };
  });
}

function buildPhasedTrackItemHits(sourceCtg, totalLength, itemOrient) {
  return buildPhasedSubviewCtgHits({ sourceCtg, totalLength, itemOrient });
}

function buildPhasedTrackRows({ phasedChrTracks = [], primaryModel, activeHitsTrackKey = "primary", i18n }) {
  const primaryCtgs = Array.isArray(primaryModel?.ctgs) ? primaryModel.ctgs : [];
  const primaryById = new Map(
    primaryCtgs
      .map((ctg) => [normalizeSupportDatasetId(ctg?.assemblyCtgId), ctg])
      .filter(([ctgId]) => ctgId !== null),
  );
  return (Array.isArray(phasedChrTracks) ? phasedChrTracks : [])
    .map((track) => {
      const haplotypeKey = String(track?.haplotypeKey || "").trim();
      const label = String(track?.label || "").trim();
      if (!haplotypeKey) {
        return null;
      }
      const ctgs = (Array.isArray(track?.items) ? track.items : [])
        .map((item, index) => {
          const assemblyCtgId = normalizeSupportDatasetId(item?.assemblyCtgId);
          const sourceCtg = primaryById.get(assemblyCtgId) || item?.sourceCtg || null;
          if (!sourceCtg || assemblyCtgId === null) {
            return null;
          }
          const totalLength = Math.max(
            1,
            normalizePositiveInt(sourceCtg.totalLength ?? sourceCtg.lengthBp) ?? 1,
          );
          const startBp = Math.max(
            0,
            normalizeNonNegativeInt(sourceCtg.startBp ?? sourceCtg.anchorStart) ?? 0,
          );
          const rawItemOrient = String(item?.orient || "").trim();
          const itemOrient = rawItemOrient === "-" || rawItemOrient === "+"
            ? rawItemOrient
            : resolveTrackCtgOrientValue(sourceCtg);
          return {
            ...sourceCtg,
            assemblyCtgId,
            phasedMarkerFlip: itemOrient !== resolveTrackCtgOrientValue(sourceCtg),
            orient: itemOrient,
            refOrient: itemOrient,
            ref_orient: itemOrient,
            phasedTrackId: Number(track?.phasedTrackId || 0),
            phasedTrackItemId: Number(item?.itemId || item?.phasedTrackItemId || 0),
            phasedHaplotypeKey: haplotypeKey,
            phasedInstanceKey: `${track?.phasedTrackId || haplotypeKey}:${item?.itemId || index}`,
            startBp,
            lengthBp: totalLength,
            totalLength,
            endBp: Math.max(1, startBp + totalLength - 1),
            laneIndex: 0,
            hits: buildPhasedTrackItemHits(sourceCtg, totalLength, itemOrient),
            isSelected: false,
          };
        })
        .filter(Boolean);
      const trackLabel = i18n.trackControls.phasedTrackLabel.replace(
        "{key}",
        label || haplotypeKey,
      );
      return {
        id: `phased-${haplotypeKey}`,
        role: "phased",
        interactiveRole: "phased",
        dragRole: "phased",
        label: trackLabel,
        trackModel: {
          ...(primaryModel || buildEmptyTrackModelLike()),
          ctgs,
          laneCount: 1,
        },
        selectable: true,
        emptyMessage: i18n.trackControls.phasedTrackEmpty,
        className: "is-phased-track",
        connectorDirection: "up",
        includeBands: String(activeHitsTrackKey) === haplotypeKey,
        datasetId: null,
        alignWithPrimary: true,
        phasedTrackId: Number(track?.phasedTrackId || 0),
        phasedHaplotypeKey: haplotypeKey,
      };
    })
    .filter(Boolean);
}

function buildSupportMirrorTrackRows(supportMirroredCtgs, i18n) {
  const grouped = new Map();
  normalizeSupportMirroredCtgs(supportMirroredCtgs).forEach((entry) => {
    const bucket = grouped.get(entry.datasetId) || [];
    bucket.push(entry);
    grouped.set(entry.datasetId, bucket);
  });
  return Array.from(grouped.entries())
    .map(([datasetId, ctgs]) => {
      const normalizedCtgs = ctgs
        .slice()
        .sort((left, right) => {
          if (left.startBp !== right.startBp) {
            return left.startBp - right.startBp;
          }
          if (left.lengthBp !== right.lengthBp) {
            return right.lengthBp - left.lengthBp;
          }
          return left.assemblyCtgId - right.assemblyCtgId;
        })
        .map((ctg) => ({
          ...ctg,
          // Saved mirrors can still carry an automatically assigned overlap lane.
          laneIndex: ctg.referenceAnchorBp ? 0 : Math.max(0, normalizeNonNegativeInt(ctg.laneIndex) ?? 0),
          lengthBp: Math.max(1, normalizePositiveInt(ctg.lengthBp ?? ctg.totalLength) ?? 1),
          startBp: Math.max(0, normalizeNonNegativeInt(ctg.startBp) ?? 0),
          endBp: Math.max(
            1,
            normalizePositiveInt(ctg.endBp)
              ?? (Math.max(0, normalizeNonNegativeInt(ctg.startBp) ?? 0)
                + Math.max(1, normalizePositiveInt(ctg.lengthBp ?? ctg.totalLength) ?? 1)
                - 1),
          ),
          hits: Array.isArray(ctg?.hits) ? ctg.hits.map((hit) => ({ ...hit })) : [],
          isSelected: false,
        }));
      const laneCount = normalizedCtgs.length
        ? Math.max(...normalizedCtgs.map((ctg) => Math.max(0, Number(ctg.laneIndex || 0)))) + 1
        : 1;
      const datasetName = String(
        ctgs.find((item) => String(item.datasetName || "").trim())?.datasetName
          || `ds-${datasetId}`,
      );
      return {
        id: `support-mirror-${datasetId}`,
        role: "support",
        interactiveRole: "support",
        dragRole: "support",
        label: i18n.trackControls.mirrorTrackLabelWithName.replace("{name}", datasetName),
        trackModel: {
          ...buildEmptyTrackModelLike(),
          ctgs: normalizedCtgs,
          laneCount,
        },
        selectable: true,
        emptyMessage: i18n.trackControls.mirrorTrackEmpty,
        className: "is-companion is-mirror-track",
        connectorDirection: "down",
        includeBands: false,
        datasetId,
        datasetName,
        isMirror: true,
      };
    });
}

function resolveTrackDragOffsetPx(offsets, trackRole, assemblyCtgId, scaleContext = {}) {
  const targetKey = buildTrackDragOffsetKey(trackRole, assemblyCtgId, scaleContext);
  const legacyKey = buildTrackDragOffsetKey(trackRole, assemblyCtgId);
  const item = normalizeTrackDragOffsets(offsets).find(
    (entry) => {
      const entryKey = buildTrackDragOffsetKey(entry.trackRole, entry.assemblyCtgId, entry);
      return entryKey === targetKey || entryKey === legacyKey;
    },
  );
  if (!item) {
    return 0;
  }
  if (Number.isFinite(Number(item.offsetBp))) {
    return convertTrackOffsetBpToPx(item.offsetBp, scaleContext);
  }
  return Number.isFinite(Number(item.offsetPx)) ? Math.round(Number(item.offsetPx) * 100) / 100 : 0;
}

export function resolveTrackDragOffsetBp(offsets, trackRole, assemblyCtgId, scaleContext = {}) {
  const targetKey = buildTrackDragOffsetKey(trackRole, assemblyCtgId, scaleContext);
  const legacyKey = buildTrackDragOffsetKey(trackRole, assemblyCtgId);
  const item = normalizeTrackDragOffsets(offsets).find(
    (entry) => {
      const entryKey = buildTrackDragOffsetKey(entry.trackRole, entry.assemblyCtgId, entry);
      return entryKey === targetKey || entryKey === legacyKey;
    },
  );
  if (!item) {
    return 0;
  }
  if (Number.isFinite(Number(item.offsetBp))) {
    return Math.round(Number(item.offsetBp) * 100) / 100;
  }
  if (Number.isFinite(Number(item.offsetPx))) {
    return convertTrackOffsetPxToBp(item.offsetPx, scaleContext);
  }
  return 0;
}

function resolveSubviewTrackDragOffsetPx(offsets, slot, contigId, scaleContext = {}) {
  const targetKey = buildSubviewTrackDragOffsetKey(slot, contigId);
  const item = normalizeSubviewTrackDragOffsets(offsets).find(
    (entry) => buildSubviewTrackDragOffsetKey(entry.slot, entry.contigId) === targetKey,
  );
  if (!item) {
    return 0;
  }
  if (Number.isFinite(Number(item.offsetBp))) {
    return convertTrackOffsetBpToPx(item.offsetBp, scaleContext);
  }
  return Number.isFinite(Number(item.offsetPx)) ? Math.round(Number(item.offsetPx) * 100) / 100 : 0;
}

export function resolveSubviewTrackDragOffsetBp(offsets, slot, contigId, scaleContext = {}) {
  const targetKey = buildSubviewTrackDragOffsetKey(slot, contigId);
  const item = normalizeSubviewTrackDragOffsets(offsets).find(
    (entry) => buildSubviewTrackDragOffsetKey(entry.slot, entry.contigId) === targetKey,
  );
  if (!item) {
    return 0;
  }
  if (Number.isFinite(Number(item.offsetBp))) {
    return Math.round(Number(item.offsetBp) * 100) / 100;
  }
  if (Number.isFinite(Number(item.offsetPx))) {
    return convertTrackOffsetPxToBp(item.offsetPx, scaleContext);
  }
  return 0;
}

export function renderAssemblyMainMembersPanel(state, deps = {}) {
  return createRenderTracksRenderer(deps).renderAssemblyMainMembersPanel(state);
}
