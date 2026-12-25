import { resolveAlignmentBandStyle, resolveDarkAlignmentBandStyle } from "./alignment-band-style.js";

export const BAND_HOVER_STROKE_PRIMARY = "rgba(46, 86, 127, 0.88)";
export const BAND_HOVER_STROKE_COMPANION = "rgba(124, 100, 64, 0.88)";

export function resolveBandHoverStroke(tone) {
  return tone === "companion" ? BAND_HOVER_STROKE_COMPANION : BAND_HOVER_STROKE_PRIMARY;
}

// Local and Final Path each have one surface per ribbon layer. Keep the
// outline in that layer, below the contig bars and out of pointer picking.
export function paintDenseHoverProxy(surface, record, attribute) {
  const svg = surface.ownerSVGElement;
  if (!svg?.ownerDocument?.createElementNS) return;
  const layer = surface.parentNode || surface.parentElement || svg;
  let proxy = layer.querySelector?.(`[${attribute}="1"]`);
  if (!proxy) {
    proxy = svg.ownerDocument.createElementNS("http://www.w3.org/2000/svg", "polygon");
    proxy.setAttribute(attribute, "1");
    proxy.setAttribute("aria-hidden", "true");
    proxy.setAttribute("pointer-events", "none");
    proxy.setAttribute("fill", "none");
    proxy.setAttribute("stroke-width", "2");
    if (surface.insertAdjacentElement) surface.insertAdjacentElement("afterend", proxy);
    else if (layer.append) layer.append(proxy);
    else svg.append(proxy);
  }
  proxy.setAttribute("class", `subview-dense-hover-proxy${record?.tone === "companion" ? " is-companion" : ""}`);
  proxy.setAttribute("points", Array.isArray(record.points) ? record.points.map(([x, y]) => `${x},${y}`).join(" ") : "");
  proxy.setAttribute("stroke", resolveBandHoverStroke(record?.tone));
  proxy.style.display = "";
  return proxy;
}

const SPATIAL_BIN_PX = 64;
const indices = new WeakMap();

// Immutable scene arrays own their lazy index. Cap fan-out for long diagonals at deep zoom.
function spatialIndex(records, padding) {
  const cached = indices.get(records);
  if (cached && cached.padding >= padding) return cached;
  const bins = new Map();
  const bounds = new Float64Array(4 * records.length);
  let width = SPATIAL_BIN_PX;
  for (let i = 0; i < records.length; i++) {
    const record = records[i];
    let left = Infinity, right = -Infinity, top = Infinity, bottom = -Infinity;
    if (Array.isArray(record?.points)) {
      for (const [x, y] of record.points) {
        left = Math.min(left, x); right = Math.max(right, x);
        top = Math.min(top, y); bottom = Math.max(bottom, y);
      }
    } else if (record) {
      left = Math.min(record.topX, record.bottomX);
      right = Math.max(record.topX, record.bottomX);
    }
    if (Number.isFinite(right - left)) width = Math.max(width, (right - left + 2 * padding) / 128);
    bounds[4 * i] = left; bounds[4 * i + 1] = right;
    bounds[4 * i + 2] = top; bounds[4 * i + 3] = bottom;
  }
  for (let i = 0; i < records.length; i++) {
    const first = Math.floor((bounds[4 * i] - padding) / width);
    const last = Math.floor((bounds[4 * i + 1] + padding) / width);
    if (!Number.isSafeInteger(first) || !Number.isSafeInteger(last)) continue;
    for (let bin = first; bin <= last; bin++) {
      if (!bins.has(bin)) bins.set(bin, []);
      bins.get(bin).push(i);
    }
  }
  const index = { width, bins, bounds, padding };
  indices.set(records, index);
  return index;
}

export function anchorCandidatesAt(records, { x, tolerance }) {
  if (!records.length) return [];
  const { bins, width } = spatialIndex(records, tolerance);
  return bins.get(Math.floor(x / width)) || [];
}

// Main, Local and Final Path all paint low to high. A near miss on an outline
// must not mask an exact fill underneath; an actual stroke remains pickable.
export function topBandAt(records, { x, y, strokeTolerance = 1.25 }) {
  if (!records.length) return -1;
  const { bins, width, bounds } = spatialIndex(records, Math.max(3, strokeTolerance));
  const candidates = bins.get(Math.floor(x / width));
  let fallback = -1;
  for (let i = (candidates?.length || 0) - 1; i >= 0; i--) {
    const index = candidates[i], offset = index * 4;
    if (x < bounds[offset] - strokeTolerance || x > bounds[offset + 1] + strokeTolerance
      || y < bounds[offset + 2] - 1 || y > bounds[offset + 3] + 1) continue;
    const record = records[index], points = record?.points;
    if (record?.hiddenByPrimaryCtg || !points || points.length < 3) continue;
    if (pointInPolygon(x, y, points)) return index;
    if (fallback !== -1) continue;
    let distance = Infinity;
    for (let j = 0, k = points.length - 1; j < points.length; k = j++) {
      distance = Math.min(distance, distanceToSegment(x, y, ...points[k], ...points[j]));
    }
    if (distance <= strokeTolerance * 0.6) return index;
    if (distance <= strokeTolerance) fallback = index;
  }
  return fallback;
}

export function setDenseBandColors(surface, record) {
  if (!record) {
    for (const name of ["data-track-band-proxy", "data-band-identity-pct", "data-band-color-tone"]) surface.removeAttribute(name);
    for (const name of ["fill", "stroke", "dark-fill", "dark-stroke"]) surface.style?.removeProperty?.(`--alignment-band-${name}`);
    return;
  }
  const light = resolveAlignmentBandStyle(record.tone, record.identityPct);
  const dark = resolveDarkAlignmentBandStyle(record.tone, record.identityPct);
  surface.setAttribute("data-track-band-proxy", "1");
  surface.setAttribute("data-band-identity-pct", record.identityPct ?? "");
  surface.setAttribute("data-band-color-tone", record.tone || "primary");
  surface.style?.setProperty?.("--alignment-band-fill", record.direct ? "rgba(180, 188, 198, 0.45)" : light.fill);
  surface.style?.setProperty?.("--alignment-band-stroke", light.stroke);
  surface.style?.setProperty?.("--alignment-band-dark-fill", record.direct ? "rgba(100, 116, 139, 0.36)" : dark.fill);
  surface.style?.setProperty?.("--alignment-band-dark-stroke", dark.stroke);
}

function pointInPolygon(x, y, points) {
  let inside = false;
  for (let i = 0, j = points.length - 1; i < points.length; j = i++) {
    const [xi, yi] = points[i], [xj, yj] = points[j];
    if (((yi > y) !== (yj > y)) && (x < (xj - xi) * (y - yi) / (yj - yi) + xi)) inside = !inside;
  }
  return inside;
}

export function distanceToSegment(x, y, x1, y1, x2, y2) {
  const dx = x2 - x1, dy = y2 - y1;
  if (!dx && !dy) return Math.hypot(x - x1, y - y1);
  const t = Math.max(0, Math.min(1, ((x - x1) * dx + (y - y1) * dy) / (dx * dx + dy * dy)));
  return Math.hypot(x - (x1 + t * dx), y - (y1 + t * dy));
}

export function eventPoint(surface, point) {
  const svg = surface?.ownerSVGElement;
  const clientX = Number(point?.clientX), clientY = Number(point?.clientY);
  const matrix = svg?.getScreenCTM?.();
  if (!svg || !matrix || !Number.isFinite(clientX) || !Number.isFinite(clientY)) return null;
  try {
    const inverse = matrix.inverse();
    const local = typeof DOMPoint === "function"
      ? new DOMPoint(clientX, clientY).matrixTransform(inverse)
      : (() => { const p = svg.createSVGPoint(); p.x = clientX; p.y = clientY; return p.matrixTransform(inverse); })();
    const scaleX = Math.max(0.01, Math.hypot(matrix.a, matrix.b) || 1);
    const scaleY = Math.max(0.01, Math.hypot(matrix.c, matrix.d) || scaleX);
    return { x: local.x, y: local.y, tolerance: 4 / Math.min(scaleX, scaleY),
      strokeTolerance: 1.25 / scaleX, edgeTolerance: 3 / scaleX };
  } catch {
    return null;
  }
}
