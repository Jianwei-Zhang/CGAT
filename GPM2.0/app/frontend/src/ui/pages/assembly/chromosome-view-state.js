// Runtime-only navigation memory. Authoritative chromosome objects are always
// reloaded; this stores selection and viewing preferences, never database rows.
const sessions = new WeakMap();
const fields = ["trackView", "trackScrollState", "finalPathTrackScrollState", "selectedCtgId",
  "selectedMemberSeqId", "trackSelectedCtgIds", "selectedDeletedCtgRecordIds"];
const projectKey = state => JSON.stringify([state.session?.workspacePath, state.session?.projectId]);
const scopeKey = (state, chrName) => JSON.stringify([
  chrName,
  state.assembly?.supportDatasetId ?? null,
  state.assembly?.primaryTrackDatasetId ?? state.assembly?.trackView?.primaryTrackDatasetId ?? null,
]);
function session(store, state) {
  const root = store.localViewRootStore || store;
  let cached = sessions.get(root);
  const key = projectKey(state);
  if (!cached || cached.key !== key) sessions.set(root, cached = { key, chromosomes: new Map() });
  return cached;
}
export function rememberChromosomeView(store, state = store.getState()) {
  const a = state.assembly;
  if (!a?.selectedChrName || a.loading) return;
  const snapshot = Object.fromEntries(fields.filter(key => a[key] !== undefined).map(key => [key, a[key]]));
  session(store, state).chromosomes.set(scopeKey(state, a.selectedChrName), snapshot);
}
export function restoreChromosomeView(store, chrName, state = store.getState()) {
  const snapshot = session(store, state).chromosomes.get(scopeKey(state, chrName));
  if (!snapshot) return null;
  if (!snapshot.trackView) return snapshot;
  // Project-level sticky track selections/filter lengths and hidden auxiliary
  // objects must never be reverted by an older chromosome snapshot.
  const {
    hiddenSupportCtgs: _hidden,
    supportDsCtgLen: _supportLen,
    supportDsCtgLenBp: _supportLenBp,
    primaryDsCtgLen: _primaryLen,
    primaryDsCtgLenBp: _primaryLenBp,
    primaryTrackDatasetId: _primaryDatasetId,
    showReference: _showReference,
    ...prefs
  } = snapshot.trackView;
  const liveTrackView = state.assembly?.trackView || {};
  const stickyPatch = {};
  if (liveTrackView.showReference === false) {
    stickyPatch.showReference = false;
  }
  if (liveTrackView.hiddenSupportCtgs) {
    stickyPatch.hiddenSupportCtgs = liveTrackView.hiddenSupportCtgs;
  }
  if (liveTrackView.supportDsCtgLen !== undefined) {
    stickyPatch.supportDsCtgLen = liveTrackView.supportDsCtgLen;
    stickyPatch.supportDsCtgLenBp = liveTrackView.supportDsCtgLen;
  } else if (liveTrackView.supportDsCtgLenBp !== undefined) {
    stickyPatch.supportDsCtgLen = liveTrackView.supportDsCtgLenBp;
    stickyPatch.supportDsCtgLenBp = liveTrackView.supportDsCtgLenBp;
  }
  if (liveTrackView.primaryDsCtgLen !== undefined) {
    stickyPatch.primaryDsCtgLen = liveTrackView.primaryDsCtgLen;
    stickyPatch.primaryDsCtgLenBp = liveTrackView.primaryDsCtgLen;
  } else if (liveTrackView.primaryDsCtgLenBp !== undefined) {
    stickyPatch.primaryDsCtgLen = liveTrackView.primaryDsCtgLenBp;
    stickyPatch.primaryDsCtgLenBp = liveTrackView.primaryDsCtgLenBp;
  }
  if (liveTrackView.primaryTrackDatasetId !== undefined) {
    stickyPatch.primaryTrackDatasetId = liveTrackView.primaryTrackDatasetId;
  }
  return { ...snapshot, trackView: { ...prefs, ...stickyPatch } };
}
