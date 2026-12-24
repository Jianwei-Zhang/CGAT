import * as workflowApi from "../../../services/workflow-api.js";
import { currentAssemblyViewRequest } from "./assembly-view-request.js";
import { getFinalPathGraphPreviewState } from "./final-path-graph-drag-runtime.js";
import {
  buildFinalPathEntry,
  getCurrentChrFinalPath,
  normalizeFinalPathViewMode,
  resolveCurrentFinalPathChrName,
  resolveFinalPathSelectionKey,
} from "./final-path-state.js";
import {
  buildFinalPathReferenceQueryPlan,
  normalizeFinalPathReferenceMembers,
  resolveFinalPathReferenceEligibility,
  resolveStandaloneFinalPathReferenceHits,
  validateFinalPathReferenceResponse,
} from "./final-path-reference.js";

const storeRuntimes = new WeakMap();
const latestRuntimeByCacheScopeKey = new Map();

function normalizeString(value) {
  return String(value || "").trim();
}

function resolveRootStore(store) {
  return store?.localViewRootStore || store || null;
}

function resolveCurrentPathEntry(assembly) {
  const entry = getCurrentChrFinalPath(assembly);
  if (entry) {
    return entry;
  }
  const chrName = resolveCurrentFinalPathChrName(assembly);
  return chrName ? buildFinalPathEntry({ chrName, segments: [], updatedAt: "" }) : null;
}

export function buildFinalPathReferenceScope(state, finalPathEntry = null) {
  const assembly = state?.assembly || {};
  const eligibility = resolveFinalPathReferenceEligibility(assembly);
  const workspaceRoot = normalizeString(state?.session?.workspacePath);
  const projectId = Number(state?.session?.projectId || 0);
  const refMembersMeta = normalizeFinalPathReferenceMembers(assembly.refTrackMembers, {
    parentChrName: eligibility.parentChrName,
    chrLength: eligibility.chrLength,
  });
  const activeHaplotypeKey = resolveFinalPathSelectionKey(assembly);
  const entry = finalPathEntry || resolveCurrentPathEntry(assembly);
  const plan = buildFinalPathReferenceQueryPlan(entry?.segments || []);
  const cacheScopeKey = JSON.stringify([
    workspaceRoot,
    projectId,
    eligibility.parentChrName,
    eligibility.chrLength,
    refMembersMeta.signature,
  ]);
  const viewKey = JSON.stringify([
    cacheScopeKey,
    activeHaplotypeKey,
    plan.tupleKeys,
  ]);
  return {
    eligibility,
    workspaceRoot,
    projectId,
    refMembersMeta,
    activeHaplotypeKey,
    entry,
    plan,
    cacheScopeKey,
    viewKey,
  };
}

function getOrCreateRuntime(rootStore, generation, cacheScopeKey) {
  let runtime = storeRuntimes.get(rootStore);
  if (!runtime || runtime.generation !== generation || runtime.cacheScopeKey !== cacheScopeKey) {
    runtime = {
      rootStore,
      generation,
      cacheScopeKey,
      tupleCache: new Map(),
      inFlightByTuple: new Map(),
      errorByViewKey: new Map(),
      sourceMode: "",
      partialCoverage: false,
      referenceChrId: null,
      nextToken: 0,
      activeViewKey: "",
      deferredFlush: null,
      deferredListenerAttached: false,
    };
    storeRuntimes.set(rootStore, runtime);
  }
  latestRuntimeByCacheScopeKey.set(cacheScopeKey, runtime);
  return runtime;
}

function findMatchingRuntime(state, scope, store = null) {
  const rootStore = resolveRootStore(store);
  if (rootStore) {
    const runtime = storeRuntimes.get(rootStore);
    const generation = currentAssemblyViewRequest(rootStore) ?? null;
    if (runtime && runtime.generation === generation && runtime.cacheScopeKey === scope.cacheScopeKey) {
      return runtime;
    }
    return null;
  }
  const latest = latestRuntimeByCacheScopeKey.get(scope.cacheScopeKey);
  if (!latest) {
    return null;
  }
  const generation = latest.rootStore ? (currentAssemblyViewRequest(latest.rootStore) ?? null) : null;
  if (latest.generation !== generation) {
    return null;
  }
  return latest;
}

export function resetFinalPathReferenceRuntime(store = null) {
  const rootStore = resolveRootStore(store);
  if (rootStore) {
    const existing = storeRuntimes.get(rootStore);
    if (existing && latestRuntimeByCacheScopeKey.get(existing.cacheScopeKey) === existing) {
      latestRuntimeByCacheScopeKey.delete(existing.cacheScopeKey);
    }
    storeRuntimes.delete(rootStore);
    return;
  }
  latestRuntimeByCacheScopeKey.clear();
}

export function isFinalPathReferenceUnavailableError(error) {
  if (!error) {
    return false;
  }
  const code = String(error?.code ?? error?.data?.code ?? error?.cause?.code ?? "").trim().toUpperCase();
  const message = String(error?.message ?? error?.data?.message ?? error?.cause?.message ?? error ?? "");
  if (
    code === "DEV_BRIDGE_NOT_FOUND"
    || code === "UNKNOWN_COMMAND"
    || code === "UNSUPPORTED_COMMAND"
    || code === "COMMAND_NOT_FOUND"
  ) {
    return true;
  }
  if (Number(error?.status) === 404 && /list[-_]final[-_]path[-_]reference[-_]hits/i.test(message)) {
    return true;
  }
  if (
    code === "INVALID_REQUEST"
    || code === "INVALID_PARAMS"
    || code === "NOT_FOUND"
    || code === "STATE_CONFLICT"
    || code.includes("SQLITE")
    || code.includes("CORRUPT")
  ) {
    return false;
  }
  return /unknown command|command .* not found|route not found|not implemented|unimplemented/i.test(message);
}

function isGestureActive(deps = {}) {
  if (typeof deps.isGestureActive === "function") {
    return Boolean(deps.isGestureActive());
  }
  return Boolean(getFinalPathGraphPreviewState());
}

function scheduleDeferredFlush(runtime) {
  if (runtime.deferredListenerAttached) {
    return;
  }
  const win = globalThis.window;
  if (typeof win?.addEventListener !== "function") {
    return;
  }
  runtime.deferredListenerAttached = true;
  const onGestureEnd = () => {
    win.removeEventListener("pointerup", onGestureEnd, true);
    win.removeEventListener("pointercancel", onGestureEnd, true);
    runtime.deferredListenerAttached = false;
    const pending = runtime.deferredFlush;
    runtime.deferredFlush = null;
    if (!pending) {
      return;
    }
    queueMicrotask(() => {
      if (getFinalPathGraphPreviewState()) {
        return;
      }
      const rootStore = runtime.rootStore;
      if (!rootStore) {
        return;
      }
      const currentGen = currentAssemblyViewRequest(rootStore) ?? null;
      if (runtime.generation !== currentGen) {
        return;
      }
      const liveScope = buildFinalPathReferenceScope(rootStore.getState());
      if (liveScope.cacheScopeKey !== runtime.cacheScopeKey) {
        return;
      }
      pending.rerenderFinalPathCard?.(pending.host, rootStore);
    });
  };
  win.addEventListener("pointerup", onGestureEnd, true);
  win.addEventListener("pointercancel", onGestureEnd, true);
}

export function readFinalPathReferenceView(state, options = {}) {
  const { store = null, finalPathEntry = null } = options;
  const scope = buildFinalPathReferenceScope(state, finalPathEntry);
  const { eligibility, refMembersMeta, plan } = scope;
  if (!eligibility.available) {
    return {
      available: false,
      enabled: false,
      showReference: eligibility.showReference,
      parentChrName: eligibility.parentChrName,
      targetChrName: eligibility.targetChrName,
      chrLength: 0,
      referenceChrId: null,
      refMembers: [],
      hasExplicitRefMembers: false,
      status: "disabled",
      sourceMode: "",
      partialCoverage: false,
      errorMessage: "",
      itemsByTupleKey: new Map(),
    };
  }
  if (!eligibility.enabled) {
    return {
      available: true,
      enabled: false,
      showReference: false,
      parentChrName: eligibility.parentChrName,
      targetChrName: eligibility.targetChrName,
      chrLength: eligibility.chrLength,
      referenceChrId: eligibility.referenceChrId,
      refMembers: refMembersMeta.members,
      hasExplicitRefMembers: refMembersMeta.hasExplicitMembers,
      status: "off",
      sourceMode: "",
      partialCoverage: false,
      errorMessage: "",
      itemsByTupleKey: new Map(),
    };
  }

  const runtime = findMatchingRuntime(state, scope, store);
  const itemsByTupleKey = new Map();
  let missingCount = 0;
  let inFlightCount = 0;
  for (const tupleKey of plan.tupleKeys) {
    if (runtime?.tupleCache?.has(tupleKey)) {
      itemsByTupleKey.set(tupleKey, runtime.tupleCache.get(tupleKey));
    } else {
      missingCount += 1;
      if (runtime?.inFlightByTuple?.has(tupleKey)) {
        inFlightCount += 1;
      }
    }
  }

  const errorMessage = runtime?.errorByViewKey?.get(scope.viewKey) || "";
  let status = "ready";
  if (plan.tupleKeys.length === 0) {
    status = "ready";
  } else if (missingCount === 0) {
    status = "ready";
  } else if (errorMessage && inFlightCount === 0) {
    status = "error";
  } else {
    status = "loading";
  }

  return {
    available: true,
    enabled: true,
    showReference: true,
    parentChrName: eligibility.parentChrName,
    targetChrName: eligibility.targetChrName,
    chrLength: eligibility.chrLength,
    referenceChrId: runtime?.referenceChrId ?? eligibility.referenceChrId,
    refMembers: refMembersMeta.members,
    hasExplicitRefMembers: refMembersMeta.hasExplicitMembers,
    status,
    sourceMode: runtime?.sourceMode || "",
    partialCoverage: Boolean(runtime?.partialCoverage),
    errorMessage,
    itemsByTupleKey,
  };
}

function isGraphMountedInHost(host) {
  if (!host) {
    return false;
  }
  if (typeof host.querySelector === "function" && host.querySelector("[data-final-path-graph-svg]")) {
    return true;
  }
  if (typeof host.matches === "function" && host.matches(".final-path-card")) {
    return String(host.dataset?.finalPathViewMode || "graph") === "graph";
  }
  return false;
}

async function fetchMissingTuples({
  missingSources,
  scope,
  state,
  listHitsFn,
}) {
  const canCallBackend = typeof listHitsFn === "function"
    && Boolean(scope.workspaceRoot)
    && Number.isSafeInteger(scope.projectId)
    && scope.projectId > 0;

  if (!canCallBackend) {
    const fallback = resolveStandaloneFinalPathReferenceHits({
      sources: missingSources,
      assembly: state.assembly,
      parentChrName: scope.eligibility.parentChrName,
      chrLength: scope.eligibility.chrLength,
      refMembers: scope.refMembersMeta.members,
      hasExplicitRefMembers: scope.refMembersMeta.hasExplicitMembers,
    });
    return {
      sourceMode: "fallback",
      partialCoverage: fallback.partialCoverage,
      referenceChrId: scope.eligibility.referenceChrId,
      itemsByTupleKey: fallback.itemsByTupleKey,
    };
  }

  try {
    const rawResponse = await listHitsFn({
      workspaceRoot: scope.workspaceRoot,
      projectId: scope.projectId,
      chrName: scope.eligibility.parentChrName,
      sources: missingSources,
    });
    const validated = validateFinalPathReferenceResponse(rawResponse, {
      projectId: scope.projectId,
      chrName: scope.eligibility.parentChrName,
      sources: missingSources,
    });
    return {
      sourceMode: "backend",
      partialCoverage: false,
      referenceChrId: validated.referenceChrId,
      itemsByTupleKey: validated.itemsByTupleKey,
    };
  } catch (error) {
    if (isFinalPathReferenceUnavailableError(error)) {
      const fallback = resolveStandaloneFinalPathReferenceHits({
        sources: missingSources,
        assembly: state.assembly,
        parentChrName: scope.eligibility.parentChrName,
        chrLength: scope.eligibility.chrLength,
        refMembers: scope.refMembersMeta.members,
        hasExplicitRefMembers: scope.refMembersMeta.hasExplicitMembers,
      });
      return {
        sourceMode: "fallback",
        partialCoverage: fallback.partialCoverage,
        referenceChrId: scope.eligibility.referenceChrId,
        itemsByTupleKey: fallback.itemsByTupleKey,
      };
    }
    throw error;
  }
}

export function ensureFinalPathReferenceEvidence(host, store, deps = {}, options = {}) {
  const rootStore = resolveRootStore(store);
  if (!rootStore || typeof rootStore.getState !== "function") {
    return null;
  }
  const state = rootStore.getState();
  const assembly = state?.assembly || {};
  if (assembly.loading) {
    return null;
  }
  if (assembly.activeTab && assembly.activeTab !== "assembly") {
    return null;
  }
  if (normalizeFinalPathViewMode(assembly.finalPathViewMode) !== "graph") {
    return null;
  }
  if (!options.ignoreMountCheck && !isGraphMountedInHost(host)) {
    return null;
  }
  if (isGestureActive(deps) && !options.forceRetry) {
    return null;
  }

  const scope = buildFinalPathReferenceScope(state);
  if (!scope.eligibility.enabled || scope.plan.sources.length === 0) {
    return null;
  }

  const generation = currentAssemblyViewRequest(rootStore) ?? null;
  const runtime = getOrCreateRuntime(rootStore, generation, scope.cacheScopeKey);
  runtime.activeViewKey = scope.viewKey;

  const forceRetry = options.forceRetry === true;
  if (forceRetry) {
    runtime.errorByViewKey.delete(scope.viewKey);
  } else if (runtime.errorByViewKey.has(scope.viewKey)) {
    return null;
  }

  const missingSources = [];
  const missingKeys = [];
  for (let i = 0; i < scope.plan.sources.length; i += 1) {
    const key = scope.plan.tupleKeys[i];
    if (runtime.tupleCache.has(key) || runtime.inFlightByTuple.has(key)) {
      continue;
    }
    missingKeys.push(key);
    missingSources.push(scope.plan.sources[i]);
  }

  if (missingSources.length === 0) {
    return null;
  }

  const rerenderFinalPathCard = typeof deps.rerenderFinalPathCard === "function"
    ? deps.rerenderFinalPathCard
    : () => {};
  const listHitsFn = Object.prototype.hasOwnProperty.call(deps, "listFinalPathReferenceHits")
    ? deps.listFinalPathReferenceHits
    : workflowApi.listFinalPathReferenceHits;

  const requestToken = ++runtime.nextToken;
  const requestedViewKey = scope.viewKey;
  const requestedHaplotypeKey = scope.activeHaplotypeKey;

  if (forceRetry) {
    // Immediately clear error banner back to loading before awaiting network.
    for (const key of missingKeys) {
      runtime.inFlightByTuple.set(key, true);
    }
    rerenderFinalPathCard(host, rootStore);
  }

  const promise = (async () => {
    try {
      const fetched = await fetchMissingTuples({
        missingSources,
        scope,
        state,
        listHitsFn,
      });

      const currentGen = currentAssemblyViewRequest(rootStore) ?? null;
      const liveRuntime = storeRuntimes.get(rootStore);
      if (liveRuntime !== runtime || runtime.generation !== currentGen) {
        return { stale: true };
      }
      const liveState = rootStore.getState();
      const liveScope = buildFinalPathReferenceScope(liveState);
      if (liveScope.cacheScopeKey !== runtime.cacheScopeKey) {
        return { stale: true };
      }

      for (const [tupleKey, item] of fetched.itemsByTupleKey.entries()) {
        runtime.tupleCache.set(tupleKey, item);
      }
      runtime.sourceMode = fetched.sourceMode;
      runtime.partialCoverage = Boolean(fetched.partialCoverage);
      if (fetched.referenceChrId) {
        runtime.referenceChrId = fetched.referenceChrId;
      }
      runtime.errorByViewKey.delete(requestedViewKey);

      const isCurrentView = liveScope.activeHaplotypeKey === requestedHaplotypeKey
        && liveScope.viewKey === runtime.activeViewKey
        && requestToken <= runtime.nextToken
        && normalizeFinalPathViewMode(liveState.assembly?.finalPathViewMode) === "graph"
        && liveScope.eligibility.enabled;

      if (!isCurrentView) {
        return { stale: true };
      }
      if (isGestureActive(deps)) {
        runtime.deferredFlush = { host, rerenderFinalPathCard, viewKey: liveScope.viewKey };
        scheduleDeferredFlush(runtime);
        return { deferred: true };
      }
      rerenderFinalPathCard(host, rootStore);
      return { ok: true, sourceMode: fetched.sourceMode };
    } catch (error) {
      const currentGen = currentAssemblyViewRequest(rootStore) ?? null;
      const liveRuntime = storeRuntimes.get(rootStore);
      if (liveRuntime !== runtime || runtime.generation !== currentGen) {
        return { stale: true };
      }
      const liveState = rootStore.getState();
      const liveScope = buildFinalPathReferenceScope(liveState);
      if (liveScope.cacheScopeKey !== runtime.cacheScopeKey) {
        return { stale: true };
      }
      runtime.errorByViewKey.set(
        requestedViewKey,
        String(error?.message || error || "Failed to load reference synteny evidence"),
      );
      const isCurrentView = liveScope.activeHaplotypeKey === requestedHaplotypeKey
        && liveScope.viewKey === requestedViewKey
        && normalizeFinalPathViewMode(liveState.assembly?.finalPathViewMode) === "graph"
        && liveScope.eligibility.enabled;
      if (!isCurrentView) {
        return { stale: true };
      }
      if (isGestureActive(deps)) {
        runtime.deferredFlush = { host, rerenderFinalPathCard, viewKey: liveScope.viewKey };
        scheduleDeferredFlush(runtime);
        return { deferred: true, error: true };
      }
      rerenderFinalPathCard(host, rootStore);
      return { ok: false, error };
    } finally {
      for (const key of missingKeys) {
        if (runtime.inFlightByTuple.get(key) === promise || runtime.inFlightByTuple.get(key) === true) {
          runtime.inFlightByTuple.delete(key);
        }
      }
    }
  })();

  for (const key of missingKeys) {
    runtime.inFlightByTuple.set(key, promise);
  }
  return promise;
}

export async function resolveFinalPathReferenceEvidenceForExport({
  state,
  finalPathEntry = null,
  store = null,
  deps = {},
} = {}) {
  const scope = buildFinalPathReferenceScope(state, finalPathEntry);
  if (!scope.eligibility.available) {
    return readFinalPathReferenceView(state, { store, finalPathEntry });
  }
  if (!scope.eligibility.enabled) {
    return readFinalPathReferenceView(state, { store, finalPathEntry });
  }

  const rootStore = resolveRootStore(store);
  const existing = readFinalPathReferenceView(state, { store: rootStore, finalPathEntry });
  if (scope.plan.sources.length === 0) {
    return existing;
  }

  const missingSources = [];
  const missingKeys = [];
  for (let i = 0; i < scope.plan.sources.length; i += 1) {
    const key = scope.plan.tupleKeys[i];
    if (!existing.itemsByTupleKey.has(key)) {
      missingKeys.push(key);
      missingSources.push(scope.plan.sources[i]);
    }
  }
  if (missingSources.length === 0) {
    return existing;
  }

  const listHitsFn = Object.prototype.hasOwnProperty.call(deps, "listFinalPathReferenceHits")
    ? deps.listFinalPathReferenceHits
    : workflowApi.listFinalPathReferenceHits;

  try {
    const fetched = await fetchMissingTuples({
      missingSources,
      scope,
      state,
      listHitsFn,
    });
    const combined = new Map(existing.itemsByTupleKey);
    for (const [tupleKey, item] of fetched.itemsByTupleKey.entries()) {
      combined.set(tupleKey, item);
    }
    if (rootStore) {
      const generation = currentAssemblyViewRequest(rootStore) ?? null;
      const runtime = getOrCreateRuntime(rootStore, generation, scope.cacheScopeKey);
      for (const [tupleKey, item] of fetched.itemsByTupleKey.entries()) {
        runtime.tupleCache.set(tupleKey, item);
      }
      runtime.sourceMode = fetched.sourceMode;
      runtime.partialCoverage = Boolean(fetched.partialCoverage);
      if (fetched.referenceChrId) {
        runtime.referenceChrId = fetched.referenceChrId;
      }
    }
    return {
      ...existing,
      status: "ready",
      sourceMode: fetched.sourceMode,
      partialCoverage: Boolean(fetched.partialCoverage),
      referenceChrId: fetched.referenceChrId ?? existing.referenceChrId,
      errorMessage: "",
      itemsByTupleKey: combined,
    };
  } catch (error) {
    return {
      ...existing,
      status: "error",
      errorMessage: String(error?.message || error || "Failed to load reference synteny evidence"),
    };
  }
}
