import { changeSubviewWindow, getSubviewWindowStore, startSubviewWindowDraft, subviewWorkspaceScope } from "./subview-workspace-state.js";
import { collectSubviewAnchorScene, buildSubviewAnchorObjectId } from "./subview-anchor-objects.js";
import { sliceLocalMember, memberSourceInterval } from "./subview-fragment-model.js";
import { memberAnchorEndpointKey } from "./subview-fragment-model.js";
import { buildSubviewCompositionCandidates, sameMotherDataset } from "./subview-composition-candidates.js";
import {
  addSubviewCompositionMembers,
  applySubviewComposition,
  compactSubviewCompositionLayout,
  getSubviewComposition,
  moveSubviewCompositionMembers,
  normalizeSubviewComposition,
  normalizeSubviewCompositionMember,
  removeSubviewCompositionMembers,
} from "./subview-composition-state.js";
import { commitSubviewCompositionHistoryOperation } from "./subview-history-state.js";
import {
  buildSubviewTrackPairHiddenCtgKey,
  buildSubviewTrackPairPoolsFromAssembly,
  getSubviewState,
  normalizeSubviewTrackPairHiddenCtgs,
  normalizeSubviewSummarySelection,
  normalizeSubviewTrackSummary,
  resolveSubviewSelectionCtg,
  resolveSubviewTrackSummaryCtgs,
} from "./subview-state.js";
import { normalizeSupportDatasetId } from "./selection-state.js";
import { renderSubviewCompositionPanel } from "./render-subview-composition.js";
import { resolveSubviewCompositionScaleViewport } from "./subview-composition-layout.js";
import { preserveSubviewRemovalViewport } from "./subview-removal-viewport.js";

function defaultUi(scopeKey = "") {
  return {
    scopeKey,
    view: "members",
    targetLane: "top",
    query: "",
    source: "all",
    checkedKeys: [],
    focusedEntityKey: "",
    loading: false,
    error: "",
    requestKey: "",
    draggedEntityKey: "",
  };
}

function resolvePrimaryDatasetId(state) {
  const explicit = normalizeSupportDatasetId(state?.assembly?.primaryDatasetId);
  if (explicit) return explicit;
  const projectId = normalizeSupportDatasetId(state?.session?.projectId);
  const projects = Array.isArray(state?.initializer?.existingProjects)
    ? state.initializer.existingProjects
    : [];
  return normalizeSupportDatasetId(
    projects.find((project) => normalizeSupportDatasetId(project?.projectId) === projectId)
      ?.primaryDatasetId,
  );
}

function readCurrentRectPositions(host, fallbackGapBp) {
  const scroll = host?.querySelector?.(".subview-track-scroll");
  const domainSpanBp = Number(scroll?.dataset?.subviewDomainSpanBp);
  const innerWidth = Number(scroll?.dataset?.subviewInnerWidth);
  const windowStartBp = Number(scroll?.dataset?.subviewWindowStartBp);
  const bpPerPx = Number.isFinite(domainSpanBp) && domainSpanBp > 0
    && Number.isFinite(innerWidth) && innerWidth > 0
    ? domainSpanBp / innerWidth
    : Math.max(1, fallbackGapBp / 20);
  const positions = new Map();
  const displayRects = new Map();
  for (const node of host?.querySelectorAll?.(
    "[data-subview-track-slot][data-subview-contig-id][data-subview-rect-x]",
  ) || []) {
    const slot = String(node.getAttribute("data-subview-track-slot") || "").trim();
    const contigId = normalizeSupportDatasetId(node.getAttribute("data-subview-contig-id"));
    const rawX = node.getAttribute("data-subview-rect-x");
    const x = rawX == null ? NaN : Number(rawX);
    const width = Number(node.getAttribute("data-subview-rect-width"));
    if (contigId && Number.isFinite(x) && width > 0) {
      displayRects.set(`${slot}:${contigId}`, {
        startBp: (Number.isFinite(windowStartBp) ? windowStartBp : 0) + x * bpPerPx,
        lengthBp: width * bpPerPx,
      });
    }
    const rawWorldStartBp = node.getAttribute("data-subview-world-start-bp");
    const worldStartBp = rawWorldStartBp === null ? Number.NaN : Number(rawWorldStartBp);
    if (contigId && Number.isFinite(worldStartBp)) {
      positions.set(`${slot}:${contigId}`, worldStartBp);
    } else if (contigId && Number.isFinite(x)) {
      positions.set(
        `${slot}:${contigId}`,
        (Number.isFinite(windowStartBp) ? windowStartBp : 0) + x * bpPerPx,
      );
    }
  }
  return { positions, displayRects, bpPerPx };
}

function sourceFromSelection(selection, ctg) {
  const role = String(selection?.role || "support").trim();
  return {
    role,
    datasetId: normalizeSupportDatasetId(ctg?.datasetId ?? selection?.datasetId),
    datasetName: String(ctg?.datasetName || "").trim(),
    sourceType: role === "phased"
      ? "phased"
      : role === "ref"
        ? "ref_segment"
        : selection?.source === "mirror" || selection?.isMirror ? "mirror" : "mother",
    phasedTrackId: normalizeSupportDatasetId(ctg?.phasedTrackId ?? selection?.phasedTrackId),
    phasedItemId: normalizeSupportDatasetId(ctg?.phasedTrackItemId ?? selection?.phasedTrackItemId),
    hap: String(ctg?.phasedHaplotypeKey || selection?.haplotypeKey
      || selection?.phasedHaplotypeKey || "").trim(),
    mirrored: selection?.source === "mirror" || selection?.isMirror === true,
  };
}

function memberFromCtg(
  ctg,
  selection,
  lane,
  index,
  positions,
  displayRects,
  flippedKeys,
  cursorByLane,
  layoutGapBp,
) {
  const contigId = normalizeSupportDatasetId(ctg?.assemblyCtgId);
  if (!contigId) return null;
  const lengthBp = Math.max(1, Number(ctg?.lengthBp ?? ctg?.totalLength ?? 1));
  const savedPosition = positions.get(`${lane}:${contigId}`);
  const xBp = Number.isFinite(savedPosition) ? savedPosition : cursorByLane[lane];
  const displayRect = displayRects?.get(`${lane}:${contigId}`);
  cursorByLane[lane] = Math.max(cursorByLane[lane], xBp + lengthBp + layoutGapBp);
  return normalizeSubviewCompositionMember({
    assemblyCtgId: contigId,
    originSourceSeqId: ctg?.originSourceSeqId,
    backingOrientation: ctg?.subviewBackingOrientation,
    sourceFragment: ctg?.sourceFragment,
    source: sourceFromSelection(selection, ctg),
    reference: selection?.role === "ref" ? {
      chrName: ctg?.referenceChrName || ctg?.chrName,
      startBp: ctg?.segmentStartBp ?? ctg?.startBp,
      endBp: ctg?.segmentEndBp ?? ctg?.endBp,
    } : null,
    label: ctg?.name,
    lengthBp,
    baseOrientation: ctg?.orient ?? ctg?.refOrient,
    lane,
    xBp,
    // Display gaps may shorten or shift bars without changing source coordinates.
    ...(displayRect ? { displayOffsetBp: displayRect.startBp - xBp,
      displayScale: displayRect.lengthBp / lengthBp } : {}),
    flipped: flippedKeys.has(`${lane}:${contigId}`),
    order: index,
  }, index);
}

export function projectCurrentSubviewToComposition(state, host, renderedMetrics = null) {
  const currentSubview = getSubviewState(state?.assembly || {});
  const existing = getSubviewComposition(currentSubview);
  if (existing) {
    if (existing.activeAnchors.every((anchor) => anchor.descriptor)) return existing;
    // Older/saved evidence anchors may only carry a hit key. Fragment edits
    // change rendered hit keys, so capture the current source-owned endpoints
    // before replacing members. Composition endpoints already use base space;
    // never mirror them a second time, or overwrite a stored descriptor.
    const scene = renderedMetrics?.anchorScene || collectSubviewAnchorScene(host);
    const byObject = new Map(scene.filter((entry) => entry.descriptor).map((entry) => [entry.objectId, entry.descriptor]));
    return normalizeSubviewComposition({ ...existing, activeAnchors: existing.activeAnchors.map((anchor) => {
      if (anchor.descriptor) return anchor;
      const descriptor = byObject.get(buildSubviewAnchorObjectId("evidence", anchor.hitKey, anchor.edge));
      return descriptor ? { ...anchor, descriptor } : anchor;
    }) });
  }
  const summary = currentSubview.summary;
  if (!summary) return normalizeSubviewComposition({
    activeAnchors: currentSubview.activeAnchors,
    manualAnchors: currentSubview.manualAnchors,
  });
  const pools = buildSubviewTrackPairPoolsFromAssembly(state?.assembly || {});
  const { positions, displayRects, bpPerPx } = renderedMetrics || readCurrentRectPositions(host, 20_000);
  const layoutGapBp = Math.max(0, 20 * bpPerPx);
  const flippedKeys = new Set((currentSubview.flippedCtgs || [])
    .map((entry) => `${entry.slot}:${entry.contigId}`));
  const hiddenTrackPairKeys = new Set(
    normalizeSubviewTrackPairHiddenCtgs(currentSubview.trackPairHiddenCtgs).map((entry) =>
      buildSubviewTrackPairHiddenCtgKey(entry.trackRole, entry.contigId),
    ),
  );
  const cursorByLane = { top: 0, bottom: 0 };
  const entries = [];
  if (String(summary.mode || "") === "track-pair") {
    for (const [lane, track] of [["top", summary.topTrack], ["bottom", summary.bottomTrack]]) {
      const selection = normalizeSubviewTrackSummary(track);
      resolveSubviewTrackSummaryCtgs(selection, pools)
        .filter((ctg) => !hiddenTrackPairKeys.has(
          buildSubviewTrackPairHiddenCtgKey(selection?.role, ctg?.assemblyCtgId),
        ))
        .forEach((ctg) => entries.push({ lane, selection, ctg }));
    }
  } else {
    for (const [lane, selected] of [["top", summary.top], ["bottom", summary.bottom]]) {
      const selection = normalizeSubviewSummarySelection(selected);
      const ctg = resolveSubviewSelectionCtg(selection, pools);
      if (selection && ctg) entries.push({ lane, selection, ctg });
    }
  }
  const composition = normalizeSubviewComposition({
    members: entries.map((entry, index) => memberFromCtg(
      entry.ctg,
      entry.selection,
      entry.lane,
      index,
      positions,
      displayRects,
      flippedKeys,
      cursorByLane,
      layoutGapBp,
    )).filter(Boolean),
    layoutGapBp,
    activeAnchors: currentSubview.activeAnchors,
    manualAnchors: currentSubview.manualAnchors,
  });
  const scene = renderedMetrics?.anchorScene || collectSubviewAnchorScene(host);
  const byObject = new Map(scene.map((entry) => [entry.objectId, entry]));
  const endpoint = (value, assemblySpace = false, lane = "") => {
    if (!value) return null;
    const role = value.sourceRole || String(value.endpointKey || "").match(/role:([^:]+)/)?.[1];
    const matches = composition.members.filter((member) => member.assemblyCtgId === value.contigId
      && (!role || member.source.role === role) && (!lane || member.lane === lane));
    if (matches.length !== 1) return value;
    const member = matches[0];
    return { ...value, endpointKey: memberAnchorEndpointKey(member), lengthBp: member.lengthBp,
      baseOrientation: member.baseOrientation,
      cutBp: !assemblySpace && member.flipped ? member.lengthBp - value.cutBp + 1 : value.cutBp };
  };
  return normalizeSubviewComposition({ ...composition,
    activeAnchors: composition.activeAnchors.map((anchor) => {
      const descriptor = byObject.get(buildSubviewAnchorObjectId("evidence", anchor.hitKey, anchor.edge))?.descriptor || anchor.descriptor;
      return descriptor ? { ...anchor, descriptor: { top: endpoint(descriptor.top, false, "top"), bottom: endpoint(descriptor.bottom, false, "bottom") } } : anchor;
    }),
    manualAnchors: composition.manualAnchors.map((anchor) => ({ ...anchor, coordinateSpace: "assembly",
      endpointA: endpoint(anchor.endpointA, anchor.coordinateSpace === "assembly"),
      endpointB: endpoint(anchor.endpointB, anchor.coordinateSpace === "assembly"),
    })),
  });
}

export function resolveCurrentSubviewCompositionViewport(state, host) {
  const saved = state?.assembly?.subviewCompositionViewport;
  const currentSubview = getSubviewState(state?.assembly || {});
  if (String(currentSubview?.summary?.mode || "") === "composition"
    && Number(saved?.bpPerPx) > 0) {
    return {
      bpPerPx: Number(saved.bpPerPx),
      leftBp: Number.isFinite(Number(saved.leftBp)) ? Number(saved.leftBp) : 0,
      topPx: Number.isFinite(Number(saved.topPx)) ? Number(saved.topPx) : 0,
    };
  }
  const scroll = host?.querySelector?.(".subview-track-scroll");
  const { bpPerPx } = readCurrentRectPositions(host, 20_000);
  const viewBoxMinX = Number(scroll?.dataset?.subviewViewboxMinX || 0);
  return {
    bpPerPx,
    leftBp: Number(scroll?.dataset?.subviewWindowStartBp || 0) + (Math.max(0, Number(scroll?.scrollLeft || 0))
      + (Number.isFinite(viewBoxMinX) ? viewBoxMinX : 0)) * bpPerPx,
    topPx: 0,
  };
}

function focusCompositionMember(host, entityKey) {
  for (const node of host?.querySelectorAll?.("[data-subview-composition-entity-key]") || []) {
    node.classList.toggle("is-composition-focused",
      node.getAttribute("data-subview-composition-entity-key") === entityKey);
  }
}

function locateCompositionMember(host, entityKey) {
  const node = Array.from(host?.querySelectorAll?.("[data-subview-composition-entity-key]") || [])
    .find((entry) => entry.getAttribute("data-subview-composition-entity-key") === entityKey);
  const scroll = host?.querySelector?.(".subview-track-scroll");
  if (!node || !scroll) return false;
  const x = Number(node.getAttribute("data-subview-rect-x"));
  const width = Number(node.getAttribute("data-subview-rect-width"));
  const minX = Number(scroll.dataset?.subviewViewboxMinX || 0);
  if (!Number.isFinite(x) || !Number.isFinite(width)) return false;
  const left = Math.max(0, x + width / 2 - minX - Number(scroll.clientWidth || 0) / 2);
  scroll.scrollTo?.({ left, behavior: "smooth" });
  if (typeof scroll.scrollTo !== "function") scroll.scrollLeft = left;
  return true;
}

function resolveContextCompositionMember(composition, memberContext) {
  const members = Array.isArray(composition?.members) ? composition.members : [];
  const entityKey = String(
    memberContext?.entityKey || memberContext?.compositionEntityKey || "",
  ).trim();
  if (entityKey) {
    return members.find((entry) => entry.entityKey === entityKey) || null;
  }
  const assemblyCtgId = normalizeSupportDatasetId(memberContext?.assemblyCtgId);
  if (!assemblyCtgId) return null;
  const lane = String(memberContext?.slot || memberContext?.lane || "").trim().toLowerCase();
  const role = String(memberContext?.trackRole || memberContext?.role || "").trim();
  const datasetId = normalizeSupportDatasetId(memberContext?.datasetId);
  const phasedTrackId = normalizeSupportDatasetId(memberContext?.phasedTrackId);
  const phasedItemId = normalizeSupportDatasetId(
    memberContext?.phasedTrackItemId ?? memberContext?.phasedItemId,
  );
  const candidates = members.filter((entry) => entry.assemblyCtgId === assemblyCtgId);
  return candidates.find((entry) => {
    if (lane && entry.lane !== lane) return false;
    if (role && entry.source?.role !== role) return false;
    if (datasetId && entry.source?.datasetId !== datasetId) return false;
    if (phasedTrackId && entry.source?.phasedTrackId !== phasedTrackId) return false;
    if (phasedItemId && entry.source?.phasedItemId !== phasedItemId) return false;
    return true;
  }) || (candidates.length === 1 ? candidates[0] : null);
}

// Reuse the source-owned member model for Main anchor slices. A visible slice
// must not turn into an entire source contig merely because it crosses a window.
export function projectMainDraggedMember(candidate, context) {
  const member = ["+", "-"].includes(context.refOrient)
    ? { ...candidate, backingOrientation: candidate.backingOrientation || candidate.baseOrientation,
      baseOrientation: context.refOrient, flipped: false } : candidate;
  if (context.start == null && context.end == null) return member;
  const start = Number(context.start), end = Number(context.end);
  const range = memberSourceInterval(member);
  if (context.coordinateSpace !== "source" || !Number.isSafeInteger(start) || !Number.isSafeInteger(end)
    || start < range.sourceStart || end > range.sourceEnd || end < start) return null;
  return start === range.sourceStart && end === range.sourceEnd ? member : sliceLocalMember(member, start, end);
}

export function createSubviewCompositionController({
  session,
  getMeasuredTrackViewportPx,
  listChrViewCtgs,
  persistProjectAssemblyViewStateFromStore,
  rerenderSubviewPanel,
  rerenderAssemblyMainTab = () => {},
  refreshSubviewPairwiseEvidence,
  anchorController,
}) {
  function ui(scopeKey) {
    const current = session.subviewCompositionToolsState || defaultUi(scopeKey);
    if (current.scopeKey !== scopeKey) session.subviewCompositionToolsState = defaultUi(scopeKey);
    return session.subviewCompositionToolsState;
  }

  function updateUi(patch, sync) {
    session.subviewCompositionToolsState = { ...session.subviewCompositionToolsState, ...patch };
    sync?.();
  }

  function renderContent(context) {
    if (context.tab === "anchors") return anchorController.renderContent(context);
    const currentUi = ui(context.scopeKey);
    return renderSubviewCompositionPanel({
      composition: projectCurrentSubviewToComposition(context.state, context.host),
      candidates: context.state?.assembly?.subviewCompositionCandidates || [],
      candidatesLoaded: context.state?.assembly?.subviewCompositionCandidatesLoaded === true,
      ui: currentUi,
      labels: context.labels.compositionManager,
    }, context);
  }

  function resetScope(scopeKey) {
    anchorController.resetScope(scopeKey);
    session.subviewCompositionToolsState = defaultUi(scopeKey);
  }

  async function loadCandidates(host, store, sync) {
    const state = store.getState();
    const scopeKey = [state.session?.workspacePath, state.session?.projectId,
      state.assembly?.selectedChrName].join("|");
    const currentUi = session.subviewCompositionToolsState || defaultUi();
    const assembly = state.assembly || {};
    if (!scopeKey.replaceAll("|", "") || currentUi.loading
      || (currentUi.requestKey === scopeKey
        && (assembly.subviewCompositionCandidatesLoaded || currentUi.error))) return;
    updateUi({ loading: true, error: "", requestKey: scopeKey }, sync);
    try {
      const result = await listChrViewCtgs({
        workspaceRoot: state.session.workspacePath,
        projectId: state.session.projectId,
        chrName: state.assembly.selectedChrName,
        datasetId: null,
      });
      const latest = store.getState();
      const latestKey = [latest.session?.workspacePath, latest.session?.projectId,
        latest.assembly?.selectedChrName].join("|");
      if (latestKey !== scopeKey) return;
      const pools = buildSubviewTrackPairPoolsFromAssembly(latest.assembly);
      const candidates = buildSubviewCompositionCandidates({
        allChrCtgs: result?.items,
        supportMirroredCtgs: pools.supportMirrorCtgs,
        phasedCtgs: pools.phasedCtgs,
        refCtgs: pools.refCtgs,
        primaryDatasetId: resolvePrimaryDatasetId(latest),
        selectedChrName: latest.assembly.selectedChrName,
        deletedCtgs: latest.assembly.deletedCtgs,
      });
      store.setState({
        assembly: {
          ...latest.assembly,
          subviewCompositionCandidates: candidates,
          subviewCompositionCandidatesLoaded: true,
        },
      });
      updateUi({ loading: false, error: "" }, sync);
    } catch (error) {
      const latest = store.getState();
      store.setState({
        assembly: {
          ...latest.assembly,
          subviewCompositionCandidatesLoaded: false,
        },
      });
      updateUi({
        loading: false,
        error: String(error?.message || error || ""),
      }, sync);
    }
  }

  async function commit(host, store, composition, operation, sync) {
    const state = store.getState();
    const currentSubview = getSubviewState(state.assembly);
    const hasActiveSubview = currentSubview.summary?.mode === "composition"
      ? Boolean(getSubviewComposition(currentSubview)?.members.length)
      : Boolean(currentSubview.summary);
    // A reopened composition starts fitted; edits to an open view keep its zoom.
    let assembly = hasActiveSubview ? state.assembly : {
      ...state.assembly,
      subviewTrackView: { ...state.assembly?.subviewTrackView, fullRange: true, allowSubViewportScale: true },
    };
    const removing = hasActiveSubview && operation?.kind === "remove-members";
    const previousComposition = removing ? projectCurrentSubviewToComposition(state, host) : null;
    const viewport = hasActiveSubview && host?.querySelector?.(".subview-track-scroll")
      ? resolveCurrentSubviewCompositionViewport(state, host)
      : removing && Number(state.assembly?.subviewCompositionViewport?.bpPerPx) > 0
        ? state.assembly.subviewCompositionViewport
        : resolveSubviewCompositionScaleViewport(previousComposition || composition, {
          trackPrefs: assembly.subviewTrackView,
          viewportWidthPx: getMeasuredTrackViewportPx?.("subview"),
        });
    if (removing) {
      assembly = preserveSubviewRemovalViewport(assembly, host, {
        viewport,
        viewportWidthPx: getMeasuredTrackViewportPx?.("subview"),
      });
    }
    const nextSubview = applySubviewComposition(currentSubview, composition);
    const result = commitSubviewCompositionHistoryOperation(assembly, {
      nextSubview,
      operation,
      viewport,
      stateOrLocale: state,
    });
    if (!result.changed) return false;
    store.setState({ assembly: result.assembly });
    if ((store.getState().assembly.subviewWorkspace?.windows.length || 0)
      > (state.assembly.subviewWorkspace?.windows.length || 0)) rerenderAssemblyMainTab(host, store);
    rerenderSubviewPanel(host, store);
    sync?.();
    refreshSubviewPairwiseEvidence(host, store);
    await persistProjectAssemblyViewStateFromStore(host, store);
    return true;
  }

  function focus(host, entityKey, sync) {
    updateUi({ focusedEntityKey: entityKey }, sync);
    focusCompositionMember(host, entityKey);
  }

  function onAction(event, context) {
    const host = event.target?.closest?.("#route-host") || context.host;
    const addLane = event.target.closest?.("[data-subview-composition-add]")?.dataset.subviewCompositionAdd;
    if (addLane) {
      updateUi({ view: "picker", targetLane: addLane, query: "", source: "all", checkedKeys: [] }, context.sync);
      void loadCandidates(host, context.store, context.sync);
      return;
    }
    if (event.target.closest?.("[data-subview-composition-back]")) {
      updateUi({ view: "members", checkedKeys: [] }, context.sync);
      return;
    }
    if (event.target.closest?.("[data-subview-composition-retry]")) {
      updateUi({ error: "", requestKey: "" }, context.sync);
      void loadCandidates(host, context.store, context.sync);
      return;
    }
    const candidateInput = event.target.closest?.("[data-subview-composition-candidate]");
    if (candidateInput) {
      const key = candidateInput.dataset.subviewCompositionCandidate;
      const checked = new Set(ui(context.scopeKey).checkedKeys);
      if (candidateInput.checked) checked.add(key); else checked.delete(key);
      updateUi({ checkedKeys: [...checked] }, context.sync);
      return;
    }
    if (event.target.closest?.("[data-subview-composition-confirm-add]")) {
      const state = context.store.getState();
      const currentUi = ui(context.scopeKey);
      const selected = (state.assembly.subviewCompositionCandidates || [])
        .filter((candidate) => currentUi.checkedKeys.includes(candidate.candidateKey));
      const result = addSubviewCompositionMembers(
        projectCurrentSubviewToComposition(state, host),
        selected,
        currentUi.targetLane,
      );
      void commit(host, context.store, result.composition, {
        kind: "add-members",
        count: result.addedCount + result.movedCount,
      }, context.sync).then((changed) => {
        if (changed) updateUi({ view: "members", checkedKeys: [] }, context.sync);
      });
      return;
    }
    const removeKey = event.target.closest?.("[data-subview-composition-remove]")
      ?.dataset.subviewCompositionRemove;
    if (removeKey) {
      const result = removeSubviewCompositionMembers(
        projectCurrentSubviewToComposition(context.store.getState(), host),
        [removeKey],
      );
      void commit(host, context.store, result.composition,
        { kind: "remove-members", count: result.removedCount }, context.sync);
      return;
    }
    const moveButton = event.target.closest?.("[data-subview-composition-move]");
    if (moveButton) {
      const result = moveSubviewCompositionMembers(
        projectCurrentSubviewToComposition(context.store.getState(), host),
        [moveButton.dataset.subviewCompositionMove],
        moveButton.dataset.subviewCompositionTargetLane,
      );
      void commit(host, context.store, result.composition,
        { kind: "move-members", count: result.movedCount }, context.sync);
      return;
    }
    if (event.target.closest?.("[data-subview-composition-compact]")) {
      const result = compactSubviewCompositionLayout(
        projectCurrentSubviewToComposition(context.store.getState(), host),
      );
      void commit(host, context.store, result.composition,
        { kind: "compact-layout" }, context.sync);
      return;
    }
    const focusKey = event.target.closest?.("[data-subview-composition-focus]")
      ?.dataset.subviewCompositionFocus;
    if (focusKey) {
      focus(host, focusKey, context.sync);
      return;
    }
    anchorController.onAction(event, context);
  }

  function onInput(event, context) {
    if (event.target.matches?.("[data-subview-composition-search]")) {
      updateUi({ query: event.target.value }, context.sync);
      return;
    }
    if (event.target.matches?.("[data-subview-composition-source]")) {
      updateUi({ source: event.target.value }, context.sync);
      return;
    }
    anchorController.onInput(event, context);
  }

  function onPointerOver(event, context) {
    anchorController.onPointerOver?.(event, context);
  }

  function onPointerOut(event, context) {
    anchorController.onPointerOut?.(event, context);
  }

  function onDoubleClick(event, context) {
    const key = event.target.closest?.("[data-subview-composition-member]")
      ?.dataset.subviewCompositionMember;
    if (key && !event.target.closest("button")) {
      locateCompositionMember(event.target.closest?.("#route-host") || context.host, key);
      return;
    }
    anchorController.onDoubleClick(event, context);
  }

  function onContentKeyDown(event, context) {
    const key = event.target.closest?.("[data-subview-composition-member]")
      ?.dataset.subviewCompositionMember;
    if (key && event.key === "Enter") {
      event.preventDefault();
      locateCompositionMember(event.target.closest?.("#route-host") || context.host, key);
      return;
    }
    anchorController.onContentKeyDown(event, context);
  }

  function onDragStart(event, context) {
    const key = event.target.closest?.("[data-subview-composition-member]")
      ?.dataset.subviewCompositionMember;
    if (!key) return;
    event.dataTransfer?.setData("text/plain", key);
    if (event.dataTransfer) event.dataTransfer.effectAllowed = "move";
    updateUi({ draggedEntityKey: key }, context.sync);
  }

  function onDragOver(event) {
    if (!event.target.closest?.("[data-subview-composition-drop-lane]")) return;
    event.preventDefault();
    if (event.dataTransfer) event.dataTransfer.dropEffect = "move";
  }

  function onDrop(event, context) {
    const lane = event.target.closest?.("[data-subview-composition-drop-lane]")
      ?.dataset.subviewCompositionDropLane;
    const key = session.subviewCompositionToolsState?.draggedEntityKey
      || event.dataTransfer?.getData("text/plain");
    if (!lane || !key) return;
    event.preventDefault();
    const host = event.target.closest?.("#route-host") || context.host;
    const result = moveSubviewCompositionMembers(
      projectCurrentSubviewToComposition(context.store.getState(), host),
      [key],
      lane,
    );
    updateUi({ draggedEntityKey: "" }, context.sync);
    void commit(host, context.store, result.composition,
      { kind: "move-members", count: result.movedCount }, context.sync);
  }

  function onDragEnd(_event, context) {
    updateUi({ draggedEntityKey: "" }, context.sync);
  }

  function afterRender(context) {
    anchorController.afterRender(context);
    focusCompositionMember(context.host, session.subviewCompositionToolsState?.focusedEntityKey || "");
    if (context.tab === "composition") void loadCandidates(context.host, context.store, context.sync);
  }

  async function addContextCtgToComposition(host, store, ctgContext, lane, options = {}) {
    const rootStore = store.localViewRootStore || store;
    const initial = rootStore.getState();
    const scope = subviewWorkspaceScope(initial);
    const explicitTarget = Object.hasOwn(options, "targetWindowId");
    const generation = options.workspaceGeneration ?? initial.assembly.subviewWorkspace?.generation;
    const current = () => subviewWorkspaceScope(rootStore.getState()) === scope
      && rootStore.getState().assembly.subviewWorkspace?.generation === generation
      && rootStore.getState().assembly.supportDatasetId === initial.assembly.supportDatasetId
      && rootStore.getState().assembly.primaryTrackDatasetId === initial.assembly.primaryTrackDatasetId
      && store.isLocalViewAlive?.() !== false;
    if (explicitTarget && options.targetWindowId) {
      if (!initial.assembly.subviewWorkspace?.windows.some(item => item.id === options.targetWindowId)) return false;
      store = getSubviewWindowStore(rootStore, options.targetWindowId);
      // Geometry must come from the chosen window, never the first graph in Main.
      const route = host?.closest?.("#route-host") || host;
      host = options.targetHost?.dataset?.localViewWindow === options.targetWindowId
        ? options.targetHost
        : route?.querySelector?.(`[data-local-view-window="${options.targetWindowId}"]`) || null;
    } else if (explicitTarget) store = rootStore;
    if (!current()) return false;
    const state = store.getState();
    if (!(state.assembly?.subviewCompositionCandidates || []).length) {
      updateUi({ error: "", requestKey: "" });
      await loadCandidates(host, store);
    }
    if (!current()) return false;
    let latest = store.getState();
    const assemblyCtgId = normalizeSupportDatasetId(ctgContext?.assemblyCtgId);
    const role = String(ctgContext?.trackRole || "").trim();
    const sourceTrack = { role, datasetId: ctgContext?.datasetId, isMirror: ctgContext?.isMirror };
    const candidates = latest.assembly?.subviewCompositionCandidates || [];
    const selectedIds = (Array.isArray(initial.assembly?.trackSelectedCtgIds)
      ? initial.assembly.trackSelectedCtgIds : [])
      .map(normalizeSupportDatasetId)
      .filter(Boolean);
    const targetIds = !options.draggedOnly && role === "primary" && selectedIds.includes(assemblyCtgId)
      ? Array.from(new Set(selectedIds))
      : [assemblyCtgId].filter(Boolean);
    let selectedCandidates = targetIds.map(targetId => candidates.find(entry => {
      if (entry.assemblyCtgId !== targetId) return false;
      const source = entry.source || {};
      if (ctgContext.datasetId && Number(source.datasetId) !== Number(ctgContext.datasetId)) return false;
      if (role && source.role !== role && !sameMotherDataset(source, sourceTrack)) return false;
      if (ctgContext.phasedTrackId && Number(source.phasedTrackId) !== Number(ctgContext.phasedTrackId)) return false;
      if (ctgContext.phasedTrackItemId && Number(source.phasedItemId) !== Number(ctgContext.phasedTrackItemId)) return false;
      if (ctgContext.phasedHaplotypeKey && source.hap !== ctgContext.phasedHaplotypeKey) return false;
      if (role === "support" && (source.mirrored === true) !== (ctgContext.isMirror === true)) return false;
      return true;
    })).filter(Boolean);
    if (!selectedCandidates.length) return false;
    if (options.draggedOnly) {
      selectedCandidates = selectedCandidates.map(candidate => projectMainDraggedMember(candidate, ctgContext)).filter(Boolean);
      if (!selectedCandidates.length) return false;
    }
    if (explicitTarget && !options.targetWindowId) {
      const draft = startSubviewWindowDraft(latest.assembly);
      // Starting from Main is explicit: never project the previously active comparison.
      latest = { ...latest, assembly: { ...draft, subview: null } };
      host = null;
    }
    const result = addSubviewCompositionMembers(
      projectCurrentSubviewToComposition(latest, host),
      selectedCandidates,
      lane,
      Number.isFinite(Number(options?.dropXbp)) ? { dropXbp: Number(options.dropXbp) } : {},
    );
    if (!result.addedCount && !result.movedCount) return false;
    if (explicitTarget && !options.targetWindowId) store.setState({ assembly: latest.assembly });
    const committed = commit(host, store, result.composition, {
      kind: "add-members",
      count: result.addedCount + result.movedCount,
    });
    // commit publishes synchronously before persistence; scope the eventual activation.
    if (explicitTarget && options.targetWindowId && current()) {
      changeSubviewWindow(rootStore, options.targetWindowId, "activate");
      rerenderSubviewPanel(host, rootStore);
    }
    return committed;
  }

  async function moveContextSubviewMemberToOtherLane(host, store, memberContext) {
    const state = store.getState();
    const composition = projectCurrentSubviewToComposition(state, host);
    const member = resolveContextCompositionMember(composition, memberContext);
    if (!member) return false;
    const result = moveSubviewCompositionMembers(
      composition,
      [member.entityKey],
      member.lane === "top" ? "bottom" : "top",
    );
    if (!result.changed) return false;
    return commit(host, store, result.composition, {
      kind: "move-members",
      count: result.movedCount,
    });
  }

  async function removeContextSubviewMember(host, store, memberContext) {
    const state = store.getState();
    const composition = projectCurrentSubviewToComposition(state, host);
    const member = resolveContextCompositionMember(composition, memberContext);
    if (!member) return false;
    const result = removeSubviewCompositionMembers(composition, [member.entityKey]);
    if (!result.changed) return false;
    return commit(host, store, result.composition, {
      kind: "remove-members",
      count: result.removedCount,
    });
  }

  return {
    addContextCtgToComposition,
    moveContextSubviewMemberToOtherLane,
    removeContextSubviewMember,
    renderContent,
    resetScope,
    onAction,
    onInput,
    onPointerOver,
    onPointerOut,
    onDoubleClick,
    onContentKeyDown,
    onDragStart,
    onDragOver,
    onDrop,
    onDragEnd,
    afterRender,
  };
}

// Read only our numeric SVG layout contract; this is not a general HTML parser.
// History migration reuses the real renderer without mounting or mutating DOM.
export function projectRenderedSubviewToComposition(state, markup) {
  const attr = (tag, key) => tag.match(new RegExp(`${key}="([^" ]*)"`))?.[1];
  const scrollTag = String(markup).match(/<[^>]*data-subview-domain-span-bp="[^>]*>/)?.[0] || "";
  const span = Number(attr(scrollTag, "data-subview-domain-span-bp"));
  const width = Number(attr(scrollTag, "data-subview-inner-width"));
  const bpPerPx = span > 0 && width > 0 ? span / width : 1_000;
  const positions = new Map();
  const displayRects = new Map();
  const windowStartBp = Number(attr(scrollTag, "data-subview-window-start-bp")) || 0;
  for (const match of String(markup).matchAll(/<[^>]*data-subview-contig-id="[^>]*>/g)) {
    const tag = match[0], id = Number(attr(tag, "data-subview-contig-id"));
    const slot = attr(tag, "data-subview-track-slot");
    const raw = attr(tag, "data-subview-world-start-bp"), position = raw == null ? NaN : Number(raw);
    if (id > 0 && ["top", "bottom"].includes(slot)) {
      if (Number.isFinite(position)) positions.set(`${slot}:${id}`, position);
      const rawX = attr(tag, "data-subview-rect-x"), x = rawX == null ? NaN : Number(rawX);
      const rectWidth = Number(attr(tag, "data-subview-rect-width"));
      if (Number.isFinite(x) && rectWidth > 0) {
        displayRects.set(`${slot}:${id}`, { startBp: windowStartBp + x * bpPerPx,
          lengthBp: rectWidth * bpPerPx });
        if (!Number.isFinite(position)) positions.set(`${slot}:${id}`, windowStartBp + x * bpPerPx);
      }
    }
  }
  const decode = (text) => String(text).replace(/&(amp|quot|lt|gt|#39);/g, (_, key) => ({ amp: "&", quot: '"', lt: "<", gt: ">", "#39": "'" })[key]);
  const readNode = (tag) => ({ getAttribute: (name) => {
    const raw = tag.match(new RegExp(`${name}="([^"\\n]*)"`))?.[1];
    return raw == null ? null : decode(raw);
  } });
  const anchorNodes = [], metadataStack = [];
  for (const match of String(markup).matchAll(/<g\b[^>]*>|<\/g>|<[^>]*data-subview-anchor-object-id="[^>]*>/g)) {
    const tag = match[0];
    if (tag === "</g>") { metadataStack.pop(); continue; }
    const node = readNode(tag);
    if (/^<g\b/.test(tag)) {
      metadataStack.push(node.getAttribute("data-subview-anchor-metadata") === "1"
        ? node : metadataStack.at(-1) || null);
    } else if (node.getAttribute("data-subview-anchor-kind")) {
      const metadata = metadataStack.at(-1);
      node.closest = () => metadata;
      anchorNodes.push(node);
    }
  }
  const anchorScene = collectSubviewAnchorScene({ querySelectorAll: () => anchorNodes });
  return projectCurrentSubviewToComposition(state, null, { positions, displayRects, bpPerPx, anchorScene });
}
