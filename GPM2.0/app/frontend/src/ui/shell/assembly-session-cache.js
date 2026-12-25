import { hideImmediateTooltips } from "../pages/assembly/immediate-tooltip-runtime.js";
import { getDenovoColorMode, getGraphFontSize } from "../../services/app-settings.js";
const DEFAULT_MAX_CACHE_ENTRIES = 3;

const assemblyStateCache = new Map();
const assemblyDomCache = new Map();

function normalizeWorkspacePath(value) {
  return String(value || "").trim();
}

function normalizeProjectId(value) {
  const numeric = Number(value);
  return Number.isFinite(numeric) && numeric > 0 ? Math.trunc(numeric) : null;
}

function normalizeLocale(value) {
  return String(value || "").trim() === "en" ? "en" : "zh";
}

function cloneValue(value) {
  if (typeof structuredClone === "function") {
    return structuredClone(value);
  }
  return JSON.parse(JSON.stringify(value));
}

function resolveMaxEntries(value) {
  const numeric = Number(value);
  return Number.isFinite(numeric) && numeric > 0
    ? Math.max(1, Math.trunc(numeric))
    : DEFAULT_MAX_CACHE_ENTRIES;
}

function touchEntry(map, key, value, maxEntries) {
  if (!key) {
    return false;
  }
  if (map.has(key)) {
    map.delete(key);
  }
  map.set(key, value);
  const limit = resolveMaxEntries(maxEntries);
  while (map.size > limit) {
    const oldestKey = map.keys().next().value;
    map.delete(oldestKey);
  }
  return true;
}

export function buildAssemblyCacheKey(stateOrSession) {
  const session = stateOrSession?.session || stateOrSession || {};
  const workspacePath = normalizeWorkspacePath(session.workspacePath);
  const projectId = normalizeProjectId(session.projectId);
  if (!workspacePath || !projectId) {
    return "";
  }
  return `${workspacePath}::${projectId}`;
}

export function buildAssemblyDomCacheKey(stateOrSession) {
  const baseKey = buildAssemblyCacheKey(stateOrSession);
  if (!baseKey) {
    return "";
  }
  return `${baseKey}::${normalizeLocale(stateOrSession?.locale)}`;
}

export function rememberAssemblyState(state, options = {}) {
  const key = buildAssemblyCacheKey(state);
  if (!key || !state?.assembly) {
    return false;
  }
  const {
    grtResultDisplayByChr: _grtResultDisplayByChr,
    grtResultToast: _grtResultToast,
    ...cacheableAssembly
  } = state.assembly;
  return touchEntry(
    assemblyStateCache,
    key,
    cloneValue({
      ...cacheableAssembly,
      loading: false,
      bootstrapping: false,
    }),
    options.maxEntries,
  );
}

export function restoreAssemblyState(state, fallbackAssembly = {}) {
  const key = buildAssemblyCacheKey(state);
  if (!key || !assemblyStateCache.has(key)) {
    return cloneValue(fallbackAssembly);
  }
  const cached = assemblyStateCache.get(key);
  touchEntry(assemblyStateCache, key, cached, DEFAULT_MAX_CACHE_ENTRIES);
  return cloneValue(cached);
}

export function invalidateAssemblyDomCache(state) {
  const base = buildAssemblyCacheKey(state);
  if (!base) return;
  for (const key of assemblyDomCache.keys()) {
    if (key.startsWith(`${base}::`)) assemblyDomCache.delete(key);
  }
}

function assemblyDomIdentity(state) {
  const a = state?.assembly || {};
  return [a.selectedChrName, a.supportDatasetId, a.primaryTrackDatasetId, a.loading, a.sourceEditingReloadRequired,
    a.chrCtgs, a.supportChrCtgs, a.refTrackMembers, a.phasedChrTracks, a.deletedCtgs,
    a.trackView, a.trackDragOffsets, a.selectedCtgId, a.trackSelectedCtgIds,
    a.hiddenPrimaryCtgIds, a.finalPathByChr, a.finalPathViewMode]
    .map(value => Array.isArray(value) && value.length === 0 ? null : value);
}

function captureAssemblyScroll(host) {
  const nodes = [...(host?.querySelectorAll?.(".assembly-track-scroll, .subview-window-content") || [])];
  const mainStage = host?.closest?.(".main-stage");
  if (mainStage && !nodes.includes(mainStage)) nodes.push(mainStage);
  const page = host?.ownerDocument?.scrollingElement;
  if (page && !nodes.includes(page)) nodes.push(page);
  return nodes.map(node => ({ node, left: Number(node.scrollLeft) || 0, top: Number(node.scrollTop) || 0 }));
}

export function rememberAssemblyDom(host, state, options = {}) {
  hideImmediateTooltips(host);
  const key = String(host?.dataset?.assemblyDomCacheKey || buildAssemblyDomCacheKey(state));
  const nodes = Array.from(host?.childNodes || []);
  if (!key || !nodes.length) {
    return false;
  }
  // A released drag may still be hydrating its complete hit-target SVG.
  // Never cache that partial DOM (including old aliases to these live nodes).
  if (host.querySelector?.("[data-subview-render-incomplete]")) {
    for (const [cachedKey, entry] of assemblyDomCache) {
      if (cachedKey === key || entry.nodes.some(node => nodes.includes(node))) assemblyDomCache.delete(cachedKey);
    }
    return false;
  }
  return touchEntry(assemblyDomCache, key, { nodes, graphFontSize: getGraphFontSize(),
    denovoColorMode: getDenovoColorMode(),
    identity: assemblyDomIdentity(state), scroll: captureAssemblyScroll(host) }, options.maxEntries);
}

export function restoreAssemblyDom(host, state) {
  const key = buildAssemblyDomCacheKey(state);
  const cached = key ? assemblyDomCache.get(key) : null;
  if (!host || cached?.graphFontSize !== getGraphFontSize() || cached?.denovoColorMode !== getDenovoColorMode() || !cached?.nodes?.length || typeof host.replaceChildren !== "function") {
    return false;
  }
  // Do not expose cached Chr/object DOM when an off-route mutation changed its
  // owner. A full render from current state is the authoritative fallback.
  const identity = assemblyDomIdentity(state);
  if (!cached.identity?.every((value, index) => value === identity[index])) return false;
  hideImmediateTooltips(host);
  host.replaceChildren(...cached.nodes);
  for (const { node, left, top } of cached.scroll || []) {
    node.scrollLeft = left; node.scrollTop = top;
  }
  if (host.dataset) {
    host.dataset.route = "assembly";
    host.dataset.assemblyDomCacheKey = key;
  }
  touchEntry(assemblyDomCache, key, cached, DEFAULT_MAX_CACHE_ENTRIES);
  return true;
}

export function clearAssemblySessionCache() {
  assemblyStateCache.clear();
  assemblyDomCache.clear();
}

// Locale is patched on the mounted nodes. A previously restored cache entry can
// reference those same nodes; remove its old-locale alias before retagging them.
export function retagAssemblyDomLocale(host, state) {
  const liveNodes = new Set(Array.from(host?.childNodes || []));
  for (const [key, entry] of assemblyDomCache) {
    if (entry.nodes.some(node => liveNodes.has(node))) assemblyDomCache.delete(key);
  }
  if (host?.dataset) host.dataset.assemblyDomCacheKey = buildAssemblyDomCacheKey(state);
}
