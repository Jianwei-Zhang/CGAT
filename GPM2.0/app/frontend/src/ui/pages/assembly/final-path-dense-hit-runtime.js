import { readHitIdentityPct } from "./alignment-band-style.js";
import { eventPoint, paintDenseHoverProxy, setDenseBandColors, topBandAt } from "./dense-band-geometry.js";

const SURFACE = '[data-final-path-dense-hit-surface="1"]';
const pendingScenes = new Map();
const scenes = new WeakMap();
const bound = new WeakSet();
let nextId = 0;

// Use the rounded SVG vertices, including the committed visual offset and
// reverse orientation. Never retain the full reference evidence in this cache.
export function registerFinalPathDenseScene(shapes, indices) {
  const id = String(++nextId);
  pendingScenes.set(id, shapes.map(({ band, points, tooltipText }, index) => ({
    points: points.split(" ").map(pair => pair.split(",").map(Number)),
    segmentIndex: indices[index], segmentId: band.segmentId,
    direction: band.effectiveReverse ? "reverse" : "forward",
    direct: band.kind === "direct_ref", tone: band.tone || "primary",
    identityPct: readHitIdentityPct(band), tooltipText,
  })));
  if (pendingScenes.size > 24) pendingScenes.delete(pendingScenes.keys().next().value);
  return id;
}

export function bindFinalPathDenseHitRuntime(host) {
  const surfaces = host?.querySelectorAll?.(SURFACE);
  if (!surfaces?.length) return;
  for (const surface of surfaces) {
    const id = surface.closest("[data-fp-ref-scene-id]")?.getAttribute("data-fp-ref-scene-id");
    if (!pendingScenes.has(id)) continue;
    scenes.set(surface, pendingScenes.get(id));
    pendingScenes.delete(id);
  }
  const win = surfaces[0].ownerDocument?.defaultView;
  if (!win?.addEventListener || bound.has(win)) return;
  bound.add(win);
  let active, presented, proxy;
  function clear() {
    if (!active) return;
    active.removeAttribute("data-app-tooltip");
    setDenseBandColors(active, null);
    if (proxy) {
      proxy.setAttribute("points", "");
      proxy.style.display = "none";
    }
    active = presented = proxy = null;
  }
  function update(event) {
    const surface = event.target?.closest?.(SURFACE);
    const records = scenes.get(surface);
    if (!records || event.buttons || surface.closest("[data-fp-segment-drag]")) return clear();
    const point = eventPoint(surface, event);
    const record = point && records[topBandAt(records, point)];
    if (!record) return clear();
    if (presented === record) return;
    if (active !== surface) clear();
    active = surface;
    presented = record;
    setDenseBandColors(surface, record);
    proxy = paintDenseHoverProxy(surface, record, "data-final-path-dense-hover-proxy");
    surface.setAttribute("data-app-tooltip", record.tooltipText);
  }
  // Window capture prepares the target before the document AppTooltip listener.
  win.addEventListener("pointerover", update, true);
  win.addEventListener("pointermove", update, true);
  win.addEventListener("pointerdown", clear, true);
  win.addEventListener("pointerout", event => { if (active && event.relatedTarget !== active) clear(); }, true);
  win.addEventListener("scroll", event => { if (active && event.target?.contains?.(active)) clear(); }, true);
}
