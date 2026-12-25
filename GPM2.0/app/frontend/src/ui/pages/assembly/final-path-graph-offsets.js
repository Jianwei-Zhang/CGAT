import { resolveFinalPathSelectionKey } from "./final-path-state.js";
import { assemblyPageSession } from "./page-session.js";

// Graph offsets are CSS pixels, never part of the path, history or project view.
// The All selection can show several paths with identical segment IDs.
export function graphOffsetScope(state) {
  const { session, assembly } = state;
  return JSON.stringify([session?.workspacePath, session?.projectId, assembly?.selectedChrName,
    resolveFinalPathSelectionKey(assembly)]);
}

export function graphOffsetsByChr(state) {
  const scope = graphOffsetScope(state);
  const active = assemblyPageSession.finalPathGraphPreviewState;
  if (active && (active.scope !== scope || active.paths !== state.assembly?.finalPathByChr
    || state.assembly?.loading || state.assembly?.finalPathViewMode !== "graph")) {
    active.cancel();
  }
  if (assemblyPageSession.finalPathGraphOffsets?.scope !== scope) {
    assemblyPageSession.finalPathGraphOffsets = { scope, byChr: new Map() };
  }
  return assemblyPageSession.finalPathGraphOffsets.byChr;
}

export function syncGraphOffsets(state, resetChrNames = []) {
  const offsets = graphOffsetsByChr(state);
  for (const chr of resetChrNames) offsets.delete(chr);
  for (const [chr, byId] of offsets) {
    const segments = state.assembly?.finalPathByChr?.[chr]?.segments || [];
    const ids = new Set(segments.map(segment => segment.segmentId));
    for (const id of byId.keys()) if (!ids.has(id)) byId.delete(id);
    if (!byId.size) offsets.delete(chr);
  }
  return offsets;
}
