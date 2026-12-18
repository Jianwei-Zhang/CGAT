import { getSubviewWindowStore } from "./subview-workspace-state.js";
import { loadMissingSubviewTracks } from "./subview-source-tracks.js";
import { ensureSubviewReferenceEvidence, missingSubviewReferenceEvidence } from "./reference-evidence-loading.js";
import { currentAssemblyViewRequest } from "./assembly-view-request.js";
import { memberBackingIds } from "./subview-fragment-model.js";
import {
  listChrViewCtgs as requestChrViewCtgs,
  listReferenceTrackMembers as requestReferenceTrackMembers,
  getJunctionInspection as requestJunctionInspection,
  getTrackPairwiseEvidence as requestTrackPairwiseEvidence,
} from "../../../services/workflow-api.js";
import { mapAssemblyError } from "./error-contract.js";
import {
  normalizeNonNegativeInt,
  normalizePositiveInt,
  resolveTrackPrefs,
} from "./track-prefs.js";
import { normalizeSupportDatasetId } from "./selection-state.js";
import {
  buildSubviewTrackPairPoolsFromAssembly,
  getSubviewState,
  normalizeSubviewSummarySelection,
  normalizeSubviewTrackSummary,
  resolveSubviewTrackSummaryCtgs,
} from "./subview-state.js";
import {
  buildSubviewPairwiseEvidenceKey,
  shouldLoadSubviewPairwiseEvidence,
  shouldRefetchSubviewPairwiseEvidence,
} from "./subview-pairwise-evidence-state.js";
import { normalizeSubviewCompositionMembers } from "./subview-composition-state.js";

export function createSubviewPairwiseController({
  session,
  rerenderSubviewPanel,
  scheduleDeferredSubviewPanelRerender,
  getJunctionInspection = requestJunctionInspection,
  getTrackPairwiseEvidence = requestTrackPairwiseEvidence,
  listReferenceTrackMembers = requestReferenceTrackMembers,
  listChrViewCtgs = requestChrViewCtgs,
}) {
  const pendingRequests = new WeakMap();

  function issueSubviewPairwiseEvidenceRequestKey(summary, scope = {}) {
    const key = String(scope?.key || buildSubviewPairwiseEvidenceKey(summary, scope));
    if (!key) {
      return "";
    }
    session.subviewPairwiseEvidenceRequestSeq += 1;
    return `${key}|req:${session.subviewPairwiseEvidenceRequestSeq}`;
  }

  function resolveSubviewPairwiseEvidenceScope(state, summary) {
    if (!shouldLoadSubviewPairwiseEvidence(summary)) {
      return null;
    }
    const mode = String(summary?.mode || "").trim();
    if (mode === "composition") {
      const members = normalizeSubviewCompositionMembers(summary?.members);
      const topAssemblyCtgIds = members
        .filter((member) => member.lane === "top" && member.source?.role !== "ref")
        .flatMap(memberBackingIds).filter(Boolean);
      const bottomAssemblyCtgIds = members
        .filter((member) => member.lane === "bottom" && member.source?.role !== "ref")
        .flatMap(memberBackingIds).filter(Boolean);
      return {
        mode: "composition",
        topAssemblyCtgIds: [...new Set(topAssemblyCtgIds)],
        bottomAssemblyCtgIds: [...new Set(bottomAssemblyCtgIds)],
        key: buildSubviewPairwiseEvidenceKey(summary, { topAssemblyCtgIds, bottomAssemblyCtgIds }),
      };
    }
    if (mode === "track-pair") {
      const topTrack = normalizeSubviewTrackSummary(summary?.topTrack);
      const bottomTrack = normalizeSubviewTrackSummary(summary?.bottomTrack);
      const pools = buildSubviewTrackPairPoolsFromAssembly(state.assembly);
      const topAssemblyCtgIds = resolveSubviewTrackSummaryCtgs(topTrack, pools)
        .map((ctg) => normalizeSupportDatasetId(ctg?.assemblyCtgId))
        .filter((value) => value);
      const bottomAssemblyCtgIds = resolveSubviewTrackSummaryCtgs(bottomTrack, pools)
        .map((ctg) => normalizeSupportDatasetId(ctg?.assemblyCtgId))
        .filter((value) => value);
      return {
        mode: "track-pair",
        topAssemblyCtgIds,
        bottomAssemblyCtgIds,
        key: buildSubviewPairwiseEvidenceKey(summary, {
          topAssemblyCtgIds,
          bottomAssemblyCtgIds,
        }),
      };
    }
    return {
      mode: "2-contig",
      key: buildSubviewPairwiseEvidenceKey(summary),
    };
  }

  function buildInitialSubviewPairwiseEvidence(
    summary,
    trackPrefs = {},
    previousEvidence = null,
    state = null,
  ) {
    if (!shouldLoadSubviewPairwiseEvidence(summary)) {
      return null;
    }
    const prefs = resolveTrackPrefs(trackPrefs || {});
    const scope = resolveSubviewPairwiseEvidenceScope(state || { assembly: {} }, summary) || {};
    const key = String(scope?.key || buildSubviewPairwiseEvidenceKey(summary, scope));
    const previousForKey =
      previousEvidence && String(previousEvidence?.key || "") === key
        ? previousEvidence
        : null;
    const requestedMinAlignmentLength = Math.max(
      1,
      normalizePositiveInt(prefs.alignmentLength) ?? 1,
    );
    const requestedMinIdentityPct = Math.max(
      0,
      normalizeNonNegativeInt(prefs.minIdentityPct) ?? 0,
    );
    const loadedMinAlignmentLength = Math.max(
      1,
      normalizePositiveInt(
        previousForKey?.loadedMinAlignmentLength ?? previousForKey?.minAlignmentLength,
      ) ?? requestedMinAlignmentLength,
    );
    const loadedMinIdentityPct = Math.max(
      0,
      normalizeNonNegativeInt(
        previousForKey?.loadedMinIdentityPct ?? previousForKey?.minIdentityPct,
      ) ?? requestedMinIdentityPct,
    );
    const shouldRefetch = shouldRefetchSubviewPairwiseEvidence({
      summary,
      trackPrefs: prefs,
      evidence: previousForKey,
      scope,
    });
    return {
      key,
      requestKey: shouldRefetch
        ? issueSubviewPairwiseEvidenceRequestKey(summary, scope)
        : String(previousForKey?.requestKey || ""),
      requestedMinAlignmentLength,
      requestedMinIdentityPct,
      loadedMinAlignmentLength,
      loadedMinIdentityPct,
      minAlignmentLength: requestedMinAlignmentLength,
      minIdentityPct: requestedMinIdentityPct,
      status: shouldRefetch ? "loading" : String(previousForKey?.status || "loaded"),
      hits: Array.isArray(previousForKey?.hits) ? previousForKey.hits : [],
      evidenceSource: String(previousForKey?.evidenceSource || ""),
      evidenceHitCount: Number(previousForKey?.evidenceHitCount || 0),
      coverage: Array.isArray(previousForKey?.coverage) ? previousForKey.coverage : [],
      error: shouldRefetch ? "" : String(previousForKey?.error || ""),
    };
  }

  function resolveSubviewPairwiseEvidenceParams(state, summary) {
    const scope = resolveSubviewPairwiseEvidenceScope(state, summary);
    if (!scope?.key) {
      return null;
    }
    const workspaceRoot = String(state.session?.workspacePath || "").trim();
    const projectId = Number(state.session?.projectId || 0);
    if (!workspaceRoot || !projectId) {
      return null;
    }
    const evidence = state.assembly?.subview?.pairwiseEvidence || null;
    const prefs = resolveTrackPrefs(
      state.assembly?.subviewTrackView || state.assembly?.trackView || {},
    );
    const baseParams = {
      mode: scope.mode,
      key: scope.key,
      requestKey: String(evidence?.requestKey || ""),
      workspaceRoot,
      projectId,
      minAlignmentLength: Math.max(
        1,
        normalizePositiveInt(evidence?.requestedMinAlignmentLength ?? prefs.alignmentLength) ?? 1,
      ),
      minIdentityPct: Math.max(
        0,
        normalizeNonNegativeInt(
          evidence?.requestedMinIdentityPct ?? prefs.minIdentityPct,
        ) ?? 0,
      ),
    };
    if (scope.mode === "track-pair" || scope.mode === "composition") {
      if (!scope.topAssemblyCtgIds?.length || !scope.bottomAssemblyCtgIds?.length) {
        return null;
      }
      return {
        ...baseParams,
        topAssemblyCtgIds: scope.topAssemblyCtgIds,
        bottomAssemblyCtgIds: scope.bottomAssemblyCtgIds,
      };
    }
    const top = normalizeSubviewSummarySelection(summary?.top);
    const bottom = normalizeSubviewSummarySelection(summary?.bottom);
    if (!top?.contigId || !bottom?.contigId) {
      return null;
    }
    return {
      ...baseParams,
      leftAssemblyCtgId: top.contigId,
      rightAssemblyCtgId: bottom.contigId,
    };
  }

  function resolveCurrentSubviewPairwiseEvidenceKey(state) {
    const summary = state.assembly?.subview?.summary || null;
    const scope = resolveSubviewPairwiseEvidenceScope(state, summary);
    return String(scope?.key || buildSubviewPairwiseEvidenceKey(summary) || "");
  }

  function isCurrentRequest(state, params) {
    return (
      resolveCurrentSubviewPairwiseEvidenceKey(state) === params.key
      && String(state.assembly?.subview?.pairwiseEvidence?.key || "") === params.key
      && String(state.assembly?.subview?.pairwiseEvidence?.requestKey || "") === params.requestKey
    );
  }

  async function loadSubviewPairwiseEvidence(host, store, summary, { rerenderAfter = true } = {}) {
    store = getSubviewWindowStore(store);
    const startState = store.getState();
    const viewRequest = currentAssemblyViewRequest(store);
    const params = resolveSubviewPairwiseEvidenceParams(startState, summary);
    if (!params) {
      return;
    }
    const request = { key: params.requestKey, viewRequest, startState };
    pendingRequests.set(store, request);
    try {
      const report = params.mode === "track-pair" || params.mode === "composition"
        ? await getTrackPairwiseEvidence(params)
        : await getJunctionInspection(params);
      const currentState = store.getState();
      if (store.isLocalViewAlive?.() === false || !isCurrentRequest(currentState, params)
        || currentAssemblyViewRequest(store) !== viewRequest
        || currentState.session?.workspacePath !== startState.session?.workspacePath
        || currentState.session?.projectId !== startState.session?.projectId
        || currentState.activeRoute !== startState.activeRoute) {
        return;
      }
      store.setState({
        assembly: {
          ...currentState.assembly,
          subview: {
            ...getSubviewState(currentState.assembly),
            pairwiseEvidence: {
              key: params.key,
              requestKey: params.requestKey,
              requestedMinAlignmentLength: params.minAlignmentLength,
              requestedMinIdentityPct: params.minIdentityPct,
              loadedMinAlignmentLength: params.minAlignmentLength,
              loadedMinIdentityPct: params.minIdentityPct,
              minAlignmentLength: params.minAlignmentLength,
              minIdentityPct: params.minIdentityPct,
              status: "loaded",
              hits: Array.isArray(report?.hits) ? report.hits : [],
              evidenceSource: String(report?.evidenceSource || ""),
              evidenceHitCount: Number(report?.evidenceHitCount || 0),
              coverage: Array.isArray(report?.coverage) ? report.coverage : [],
              error: "",
            },
          },
        },
      });
      if (rerenderAfter) scheduleDeferredSubviewPanelRerender(host, store);
    } catch (error) {
      const currentState = store.getState();
      if (store.isLocalViewAlive?.() === false || !isCurrentRequest(currentState, params)
        || currentAssemblyViewRequest(store) !== viewRequest
        || currentState.session?.workspacePath !== startState.session?.workspacePath
        || currentState.session?.projectId !== startState.session?.projectId
        || currentState.activeRoute !== startState.activeRoute) {
        return;
      }
      const currentEvidence = currentState.assembly?.subview?.pairwiseEvidence || null;
      store.setState({
        assembly: {
          ...currentState.assembly,
          subview: {
            ...getSubviewState(currentState.assembly),
            pairwiseEvidence: {
              key: params.key,
              requestKey: params.requestKey,
              requestedMinAlignmentLength: params.minAlignmentLength,
              requestedMinIdentityPct: params.minIdentityPct,
              loadedMinAlignmentLength: Math.max(
                1,
                normalizePositiveInt(
                  currentEvidence?.loadedMinAlignmentLength
                    ?? currentEvidence?.minAlignmentLength
                    ?? params.minAlignmentLength,
                ) ?? params.minAlignmentLength,
              ),
              loadedMinIdentityPct: Math.max(
                0,
                normalizeNonNegativeInt(
                  currentEvidence?.loadedMinIdentityPct
                    ?? currentEvidence?.minIdentityPct
                    ?? params.minIdentityPct,
                ) ?? params.minIdentityPct,
              ),
              minAlignmentLength: params.minAlignmentLength,
              minIdentityPct: params.minIdentityPct,
              status: "error",
              hits: Array.isArray(currentEvidence?.hits) ? currentEvidence.hits : [],
              evidenceSource: String(currentEvidence?.evidenceSource || ""),
              evidenceHitCount: Number(currentEvidence?.evidenceHitCount || 0),
              coverage: Array.isArray(currentEvidence?.coverage) ? currentEvidence.coverage : [],
              error: mapAssemblyError({ error, stateOrLocale: currentState }),
            },
          },
        },
      });
      if (rerenderAfter) scheduleDeferredSubviewPanelRerender(host, store);
    } finally {
      if (pendingRequests.get(store) === request) pendingRequests.delete(store);
    }
  }

  async function refreshSubviewPairwiseEvidence(host, store, { rerenderLoading = true, rerenderLoaded = true } = {}) {
    store = getSubviewWindowStore(store);
    const tracks = loadMissingSubviewTracks(store, listChrViewCtgs);
    if (tracks) {
      try {
        if (!await tracks) return false;
      } catch (error) {
        const state = store.getState();
        if (state.assembly.subviewRestoring) throw error; // restoreAssemblyLocalEvidence owns retry UI
        store.setState({ assembly: { ...state.assembly, subviewRestoringSummary: state.assembly.subview.summary,
          subviewRestoreError: mapAssemblyError({ error, stateOrLocale: state }).userMessage } });
        rerenderSubviewPanel(host, store);
        return false;
      }
      if (rerenderLoaded) rerenderSubviewPanel(host, store);
    }
    if (missingSubviewReferenceEvidence(store.getState().assembly).length) {
      const ready = await ensureSubviewReferenceEvidence(host,store,{
        load:listReferenceTrackMembers,
        render:(host,store)=>{ if (rerenderLoaded) rerenderSubviewPanel(host,store); },
        mapError:(error,state)=>mapAssemblyError({error,stateOrLocale:state}).userMessage,
      });
      if (!ready) return false;
    }
    const state = store.getState();
    const summary = state.assembly?.subview?.summary || null;
    const previousEvidence = state.assembly?.subview?.pairwiseEvidence;
    const pending = pendingRequests.get(store);
    const inFlight = pending && pending.key === previousEvidence?.requestKey
      && pending.viewRequest === currentAssemblyViewRequest(store)
      && pending.startState.activeRoute === state.activeRoute
      && pending.startState.session?.workspacePath === state.session?.workspacePath
      && pending.startState.session?.projectId === state.session?.projectId;
    // A response discarded while off-route leaves status=loading behind. Only
    // a live request may keep that state; otherwise issue a fresh fenced query.
    const reusableEvidence = previousEvidence?.status === "loading" && !inFlight
      ? { ...previousEvidence, status: "idle", requestKey: "" } : previousEvidence;
    const pairwiseEvidence = buildInitialSubviewPairwiseEvidence(
      summary,
      state.assembly?.subviewTrackView || state.assembly?.trackView,
      reusableEvidence,
      state,
    );
    if (!pairwiseEvidence) {
      if (state.assembly?.subview?.pairwiseEvidence) {
        store.setState({
          assembly: {
            ...state.assembly,
            subview: { ...getSubviewState(state.assembly), pairwiseEvidence: null },
          },
        });
        if (rerenderLoading) rerenderSubviewPanel(host, store);
      }
      return false;
    }
    const currentEvidence = state.assembly?.subview?.pairwiseEvidence || null;
    const shouldFetch = String(pairwiseEvidence.requestKey || "")
      !== String(currentEvidence?.requestKey || "");
    const shouldUpdateState = JSON.stringify(pairwiseEvidence)
      !== JSON.stringify(currentEvidence || null);
    if (!shouldUpdateState && !shouldFetch) {
      return false;
    }
    store.setState({
      assembly: {
        ...state.assembly,
        subview: {
          ...getSubviewState(state.assembly),
          pairwiseEvidence,
        },
      },
    });
    if (shouldUpdateState && rerenderLoading) {
      rerenderSubviewPanel(host, store);
    }
    if (shouldFetch) {
      await loadSubviewPairwiseEvidence(host, store, summary, { rerenderAfter: rerenderLoaded });
      return true;
    }
    return shouldUpdateState;
  }

  function cancelSubviewPairwiseEvidence(host, store, options = {}) {
    const rerender = typeof options?.rerender === "function"
      ? options.rerender
      : rerenderSubviewPanel;
    const rerenderAfter = options?.rerenderAfter !== false;
    const state = store.getState();
    const currentSubview = getSubviewState(state.assembly);
    const evidence = currentSubview?.pairwiseEvidence || null;
    if (!evidence || String(evidence?.status || "") !== "loading") {
      return false;
    }
    const nextAlignmentLength = Math.max(
      1,
      normalizePositiveInt(
        evidence?.loadedMinAlignmentLength
          ?? evidence?.minAlignmentLength
          ?? state.assembly?.subviewTrackView?.alignmentLength,
      ) ?? 1,
    );
    const nextIdentityPct = Math.max(
      0,
      normalizeNonNegativeInt(
        evidence?.loadedMinIdentityPct
          ?? evidence?.minIdentityPct
          ?? state.assembly?.subviewTrackView?.minIdentityPct,
      ) ?? 0,
    );
    const hasCachedHits = Array.isArray(evidence?.hits) && evidence.hits.length > 0;
    store.setState({
      assembly: {
        ...state.assembly,
        subviewTrackView: {
          ...resolveTrackPrefs(state.assembly?.subviewTrackView || state.assembly?.trackView || {}),
          alignmentLength: nextAlignmentLength,
          minIdentityPct: nextIdentityPct,
        },
        subview: {
          ...currentSubview,
          pairwiseEvidence: {
            ...evidence,
            requestKey: "",
            requestedMinAlignmentLength: nextAlignmentLength,
            requestedMinIdentityPct: nextIdentityPct,
            loadedMinAlignmentLength: nextAlignmentLength,
            loadedMinIdentityPct: nextIdentityPct,
            minAlignmentLength: nextAlignmentLength,
            minIdentityPct: nextIdentityPct,
            status: hasCachedHits ? "loaded" : "cancelled",
            error: "",
          },
        },
      },
    });
    if (rerenderAfter) {
      rerender(host, store);
    }
    return true;
  }

  return {
    buildInitialSubviewPairwiseEvidence,
    buildSubviewPairwiseEvidenceKey,
    cancelSubviewPairwiseEvidence,
    loadSubviewPairwiseEvidence,
    refreshSubviewPairwiseEvidence,
    shouldLoadSubviewPairwiseEvidence,
  };
}
