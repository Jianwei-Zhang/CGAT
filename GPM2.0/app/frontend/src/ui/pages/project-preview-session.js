// Session-only presentation state. Never write this into project files or
// localStorage; changing datasets/models must not change scientific metadata.
const sessions = new Map();
export function projectPreviewSession(key) {
  if (!sessions.has(key)) sessions.set(key, { expanded: new Set(), showTelomeres: true, showCentromeres: true, scrollTop: 0, scrollLeft: 0 });
  return sessions.get(key);
}
export function toggleProjectPreviewChromosome(key, chrName) {
  const session = projectPreviewSession(key);
  if (session.expanded.has(chrName)) session.expanded.delete(chrName);
  else session.expanded.add(chrName);
  return session.expanded.has(chrName);
}
export function setProjectPreviewExpandedAll(key, chrNames, expanded) {
  const session = projectPreviewSession(key);
  if (expanded) {
    for (const chrName of chrNames || []) session.expanded.add(chrName);
  } else {
    for (const chrName of chrNames || []) session.expanded.delete(chrName);
  }
  return session.expanded.size;
}
