import { normalizeSupportDatasetId } from "./selection-state.js";
import { currentAssemblyViewRequest } from "./assembly-view-request.js";

// A two-contig or track comparison names Main slots. Bind those slots once,
// not each time Main is repainted. Composition members already own their IDs.
export function mainTrackDatasets(assembly) {
  return {
    primary: normalizeSupportDatasetId(assembly.primaryTrackDatasetId ?? assembly.trackView?.primaryTrackDatasetId
      ?? assembly.primaryDatasetId),
    support: normalizeSupportDatasetId(assembly.supportDatasetId),
  };
}

function requiredDatasets(item) {
  const summary = item?.snapshot?.subview?.summary;
  if (!summary || summary.mode === "composition") return [];
  const roles = [summary.top, summary.bottom, summary.topTrack, summary.bottomTrack].map(entry => entry?.role);
  return [roles.some(role => role === "primary" || role === "phased") && item.sourceDatasets?.primary,
    roles.includes("support") && item.sourceDatasets?.support].filter(Boolean);
}

function mainRows(assembly, id) {
  const ids = mainTrackDatasets(assembly);
  if (id === ids.primary && assembly.chrCtgs?.length) return assembly.chrCtgs;
  if (id === ids.support) return assembly.supportChrCtgs;
  return id === ids.primary ? assembly.chrCtgs : undefined;
}

// Keep only references to displaced rows still needed by this Chr's windows.
// Never serialize them, copy evidence arrays or substitute another dataset.
export function retainSubviewTracks(previous, assembly, windows) {
  const tracks = {};
  for (const id of new Set(windows.flatMap(requiredDatasets))) {
    if (mainRows(assembly, id)) continue;
    const rows = mainRows(previous, id) ?? previous.subviewWorkspace?.retainedTracks?.[id];
    if (rows) tracks[id] = rows;
  }
  return tracks;
}

function owner(assembly) {
  const workspace = assembly?.subviewWorkspace;
  const id = assembly?.subviewWindowRendering || workspace?.activeId;
  return id && workspace?.windows.find(item => item.id === id);
}

// Project only for Local rendering and evidence lookup, never into Main state.
export function subviewSourceAssembly(assembly, item = owner(assembly)) {
  if (!item?.sourceDatasets || item.snapshot?.subview?.summary?.mode === "composition") return assembly;
  const { primary, support } = item.sourceDatasets;
  const current = mainTrackDatasets(assembly);
  const rows = id => mainRows(assembly, id) ?? assembly.subviewWorkspace?.retainedTracks?.[id] ?? [];
  if ((!primary || primary === current.primary) && (!support || support === current.support)) return assembly;
  return { ...assembly,
    ...(primary && primary !== current.primary ? { primaryTrackDatasetId: primary, chrCtgs: rows(primary) } : {}),
    ...(support && support !== current.support ? { supportDatasetId: support, supportChrCtgs: rows(support) } : {}),
  };
}

// Cold activation (including a Chr round trip) may have no cached source rows.
export function loadMissingSubviewTracks(store, load) {
  const initial = store.getState(), item = owner(initial.assembly);
  const workspace = initial.assembly.subviewWorkspace;
  const missing = requiredDatasets(item).filter(id => !mainRows(initial.assembly, id) && !workspace.retainedTracks?.[id]);
  if (!missing.length) return null;
  const root = store.localViewRootStore || store;
  const view = currentAssemblyViewRequest(store);
  const current = () => currentAssemblyViewRequest(store) === view && store.isLocalViewAlive?.() !== false
    && root.getState().assembly.subviewWorkspace?.generation === workspace.generation
    && owner(store.getState().assembly)?.snapshot.subview?.summary === item.snapshot.subview.summary;
  return Promise.all([...new Set(missing)].map(async datasetId => {
    const { items } = await load({ workspaceRoot: initial.session.workspacePath, projectId: initial.session.projectId,
      chrName: initial.assembly.selectedChrName, datasetId });
    return [datasetId, items];
  })).then(entries => {
    if (!current()) return false;
    const { assembly } = root.getState(), live = assembly.subviewWorkspace;
    const retainedTracks = { ...live.retainedTracks };
    for (const [id, rows] of entries) if (!mainRows(assembly, id)) retainedTracks[id] ??= rows;
    root.setState({ assembly: { ...assembly, subviewWorkspace: { ...live, retainedTracks } } });
    return true;
  }, error => {
    if (!current()) return false;
    throw error;
  });
}
