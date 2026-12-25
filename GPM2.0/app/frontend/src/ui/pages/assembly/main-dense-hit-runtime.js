import {
  alignmentBandTooltipMetrics,
  resolveAlignmentBandStyle,
  resolveDarkAlignmentBandStyle,
} from "./alignment-band-style.js";
import { formatBandPointsAttr, resolveMainBandHitKey, resolveMainBandAnchors } from "./main-alignment-anchors.js";

export const DENSE_MAIN_BAND_THRESHOLD = 400;
export const MAIN_DENSE_HIT_SURFACE_ATTR = "data-main-dense-hit-surface";

const SPATIAL_BIN_PX = 64;
const MAIN_BAND_DYNAMIC_ATTRIBUTES = [
  "data-band-track-role",
  "data-band-contig-id",
  "data-band-phased-track-id",
  "data-band-phased-track-item-id",
  "data-band-phased-haplotype-key",
  "data-main-alignment-key",
  "data-main-anchor-edge",
  "data-band-left-anchor",
  "data-band-right-anchor",
  "data-band-query-start",
  "data-band-query-end",
  "data-band-ref-start",
  "data-band-ref-end",
  "data-band-approximate",
  "data-track-band-proxy",
  "data-band-identity-pct",
  "data-band-color-tone",
  "data-subview-band-tooltip",
];

const BOUND_DOCUMENTS = new WeakSet();
const SPATIAL_INDEX_CACHE = new WeakMap();
const PRESENTED = new WeakMap();

export function resolveMainBandTooltipText(record) {
  if (!record) return "";
  if (typeof record.tooltipText === "string" && record.tooltipText) return record.tooltipText;
  const ctgLabel = record.ctgDisplayName || record.contigId || "";
  const metrics = alignmentBandTooltipMetrics({
    identityPct: record.identityPct,
    alignLength: record.hitBlockLength,
  });
  const approx = record.approximate && record.approximateLabel ? ` | ${record.approximateLabel}` : "";
  const text = `${ctgLabel}: ${Math.round(Number(record.hitStartOffset || 0))}–${Math.round(Number(record.hitEndOffset || 0))} | ${record.selectedChrName || ""}: ${record.refStartBp}–${record.refEndBp} | ${metrics}${approx}`;
  record.tooltipText = text;
  return text;
}

export function renderMainDenseHitSurfaces({ x, width, corridors = [] }) {
  const safeWidth = Number(width);
  if (!(safeWidth > 0) || !Array.isArray(corridors) || !corridors.length) return "";
  const safeX = Number(x || 0).toFixed(2);
  const widthText = safeWidth.toFixed(2);
  return corridors
    .filter((corridor) => Number(corridor?.bottom) > Number(corridor?.top))
    .map((corridor) => {
      const top = Number(corridor.top);
      const height = Number(corridor.bottom) - top;
      return `<rect class="subview-dense-hit-surface main-dense-hit-surface" ${MAIN_DENSE_HIT_SURFACE_ATTR}="1" x="${safeX}" y="${top.toFixed(2)}" width="${widthText}" height="${height.toFixed(2)}" fill="transparent" pointer-events="all" aria-hidden="true" />`;
    })
    .join("");
}

function pointInPolygon(x, y, points) {
  let inside = false;
  for (let i = 0, j = points.length - 1; i < points.length; j = i++) {
    const [xi, yi] = points[i];
    const [xj, yj] = points[j];
    if (((yi > y) !== (yj > y)) && (x < (xj - xi) * (y - yi) / (yj - yi) + xi)) inside = !inside;
  }
  return inside;
}

function distanceToSegment(x, y, x1, y1, x2, y2) {
  const dx = x2 - x1;
  const dy = y2 - y1;
  if (!dx && !dy) return Math.hypot(x - x1, y - y1);
  const t = Math.max(0, Math.min(1, ((x - x1) * dx + (y - y1) * dy) / (dx * dx + dy * dy)));
  return Math.hypot(x - (x1 + t * dx), y - (y1 + t * dy));
}

function buildSpatialIndex(bands) {
  const cached = SPATIAL_INDEX_CACHE.get(bands);
  if (cached) return cached;
  const bins = new Map();
  // A deep zoom can make a single diagonal span millions of SVG units.
  // Bound bin fan-out even for a chromosome-wide rearrangement.
  let binWidth = SPATIAL_BIN_PX;
  for (const { points } of bands) {
    if (points?.length !== 4) continue;
    const [a, b, c, d] = points;
    binWidth = Math.max(binWidth, (Math.max(a[0], b[0], c[0], d[0]) - Math.min(a[0], b[0], c[0], d[0])) / 128);
  }
  for (let index = 0; index < bands.length; index++) {
    const band = bands[index];
    if (band?.hiddenByPrimaryCtg) continue;
    const pts = band?.points;
    if (!Array.isArray(pts) || pts.length < 4) continue;
    let minX = Infinity;
    let maxX = -Infinity;
    let minY = Infinity;
    let maxY = -Infinity;
    for (let p = 0; p < pts.length; p++) {
      const px = Number(pts[p][0]);
      const py = Number(pts[p][1]);
      if (px < minX) minX = px;
      if (px > maxX) maxX = px;
      if (py < minY) minY = py;
      if (py > maxY) maxY = py;
    }
    if (!Number.isFinite(minX) || !Number.isFinite(maxX)) continue;
    band.minX = minX;
    band.maxX = maxX;
    band.minY = minY;
    band.maxY = maxY;
    const firstBin = Math.floor((minX - 3) / binWidth);
    const lastBin = Math.floor((maxX + 3) / binWidth);
    for (let bin = firstBin; bin <= lastBin; bin++) {
      let list = bins.get(bin);
      if (!list) {
        list = [];
        bins.set(bin, list);
      }
      list.push(index);
    }
  }
  const indexObj = { bins, binWidth };
  SPATIAL_INDEX_CACHE.set(bands, indexObj);
  return indexObj;
}

function eventPoint(surface, point) {
  const svg = surface?.ownerSVGElement;
  const clientX = Number(point?.clientX);
  const clientY = Number(point?.clientY);
  const matrix = svg?.getScreenCTM?.();
  if (!svg || !matrix || !Number.isFinite(clientX) || !Number.isFinite(clientY)) return null;
  try {
    const inverse = matrix.inverse();
    const local = typeof DOMPoint === "function"
      ? new DOMPoint(clientX, clientY).matrixTransform(inverse)
      : (() => {
          const p = svg.createSVGPoint();
          p.x = clientX;
          p.y = clientY;
          return p.matrixTransform(inverse);
        })();
    const scaleX = Math.max(0.01, Math.hypot(matrix.a, matrix.b));
    return {
      x: local.x,
      y: local.y,
      strokeTolerance: 1.25 / scaleX,
      edgeTolerance: 3 / scaleX,
    };
  } catch {
    return null;
  }
}

export function resolveMainDenseHitFromBands(bands, local) {
  if (!Array.isArray(bands) || !bands.length || !local) return null;
  const { bins, binWidth } = buildSpatialIndex(bands);
  const candidates = bins.get(Math.floor(local.x / binWidth));
  if (!candidates?.length) return null;
  const tol = local.strokeTolerance;
  let fallbackHit = null;
  // Traverse top-to-bottom paint order (highest identity is at the end).
  for (let i = candidates.length - 1; i >= 0; i--) {
    const bandIndex = candidates[i];
    const band = bands[bandIndex];
    if (!band || band.hiddenByPrimaryCtg) continue;
    if (local.y < band.minY - 1 || local.y > band.maxY + 1) continue;
    if (local.x < band.minX - tol || local.x > band.maxX + tol) continue;
    const pts = band.points;
    if (pointInPolygon(local.x, local.y, pts)) {
      return { record: band, index: bandIndex, edge: resolveHoveredAnchorEdge(band, local) };
    }
    if (!fallbackHit) {
      let minSegDist = Infinity;
      for (let p = 0, q = pts.length - 1; p < pts.length; q = p++) {
        const d = distanceToSegment(local.x, local.y, pts[q][0], pts[q][1], pts[p][0], pts[p][1]);
        if (d < minSegDist) minSegDist = d;
      }
      if (minSegDist <= tol) {
        fallbackHit = { record: band, index: bandIndex, edge: resolveHoveredAnchorEdge(band, local) };
        // Since bands are ordered by paint z-order, an exact 1px stroke hit on the topmost band wins.
        if (minSegDist <= tol * 0.6) return fallbackHit;
      }
    }
  }
  return fallbackHit;
}

function resolveHoveredAnchorEdge(band, local) {
  const hitKey = resolveMainBandHitKey(band);
  if (!hitKey) return "";
  const [a, b, c, d] = band.points;
  const ad = distanceToSegment(local.x, local.y, ...a, ...d);
  const bc = distanceToSegment(local.x, local.y, ...b, ...c);
  const swapped = band.direction !== "down" && band.reversed;
  const leftDist = swapped ? bc : ad;
  const rightDist = swapped ? ad : bc;
  if (leftDist <= local.edgeTolerance && leftDist <= rightDist) return "left";
  if (rightDist <= local.edgeTolerance) return "right";
  return "";
}

function clearDynamicMainHit(surface) {
  if (!surface || !PRESENTED.delete(surface)) return;
  for (const attr of MAIN_BAND_DYNAMIC_ATTRIBUTES) {
    surface.removeAttribute(attr);
  }
  surface.style?.removeProperty?.("--alignment-band-fill");
  surface.style?.removeProperty?.("--alignment-band-stroke");
  surface.style?.removeProperty?.("--alignment-band-dark-fill");
  surface.style?.removeProperty?.("--alignment-band-dark-stroke");
  const proxy = surface.ownerSVGElement?.querySelector?.('[data-main-dense-hover-proxy="1"]');
  if (proxy) {
    proxy.setAttribute("points", "");
    proxy.style.display = "none";
  }
}

function paintMainBandHoverProxy(surface, record) {
  const svg = surface?.ownerSVGElement;
  if (!svg?.ownerDocument?.createElementNS) return;
  let proxy = svg.querySelector('[data-main-dense-hover-proxy="1"]');
  if (!proxy) {
    proxy = svg.ownerDocument.createElementNS("http://www.w3.org/2000/svg", "polygon");
    proxy.setAttribute("class", "subview-dense-hover-proxy");
    proxy.setAttribute("data-main-dense-hover-proxy", "1");
    proxy.setAttribute("aria-hidden", "true");
    proxy.setAttribute("pointer-events", "none");
    // Keep hover outline directly after the last dense hit surface so contig bars stay above it.
    const surfaces = svg.querySelectorAll(`[${MAIN_DENSE_HIT_SURFACE_ATTR}="1"]`);
    const anchorNode = surfaces[surfaces.length - 1] || null;
    if (anchorNode?.insertAdjacentElement) {
      anchorNode.insertAdjacentElement("afterend", proxy);
    } else {
      svg.append(proxy);
    }
  }
  const strokeColor = record?.tone === "companion"
    ? "rgba(124, 100, 64, 0.88)"
    : "rgba(46, 86, 127, 0.88)";
  proxy.setAttribute("class", `subview-dense-hover-proxy${record?.tone === "companion" ? " is-companion" : ""}`);
  proxy.setAttribute("points", formatBandPointsAttr(record?.points));
  proxy.setAttribute("fill", "none");
  proxy.setAttribute("stroke", strokeColor);
  proxy.setAttribute("stroke-width", "2");
  proxy.style.display = "";
}

export function presentMainDenseHit(surface, hit) {
  if (!surface) return;
  if (!hit?.record) {
    clearDynamicMainHit(surface);
    return;
  }
  const record = hit.record;
  const previous = PRESENTED.get(surface);
  if (previous?.record === record && previous.edge === hit.edge) return;
  PRESENTED.set(surface, hit);
  const anchors = resolveMainBandAnchors(record);
  const mainHitKey = resolveMainBandHitKey(record);
  const tooltipText = resolveMainBandTooltipText(record);
  const light = resolveAlignmentBandStyle(record.tone, record.identityPct);
  const dark = resolveDarkAlignmentBandStyle(record.tone, record.identityPct);
  for (const attr of MAIN_BAND_DYNAMIC_ATTRIBUTES) surface.removeAttribute(attr);
  const entries = [
    ["data-band-track-role", record.trackRole || "primary"],
    ["data-band-contig-id", record.contigId ?? ""],
    ["data-band-left-anchor", anchors.left],
    ["data-band-right-anchor", anchors.right],
    ["data-band-query-start", record.queryStart ?? ""],
    ["data-band-query-end", record.queryEnd ?? ""],
    ["data-band-ref-start", record.refStartBp ?? ""],
    ["data-band-ref-end", record.refEndBp ?? ""],
    ["data-band-approximate", record.approximate ? "1" : "0"],
    ["data-track-band-proxy", "1"],
    ["data-band-identity-pct", record.identityPct ?? ""],
    ["data-band-color-tone", record.tone || "primary"],
    ["data-subview-band-tooltip", tooltipText],
  ];
  if (record.trackRole === "phased") {
    entries.push(
      ["data-band-phased-track-id", record.phasedTrackId || 0],
      ["data-band-phased-track-item-id", record.phasedTrackItemId || 0],
      ["data-band-phased-haplotype-key", record.phasedHaplotypeKey || ""],
    );
  }
  if (mainHitKey) {
    entries.push(["data-main-alignment-key", mainHitKey]);
    if (hit.edge === "left" || hit.edge === "right") {
      entries.push(["data-main-anchor-edge", hit.edge]);
    }
  }
  for (const [name, value] of entries) {
    surface.setAttribute(name, String(value ?? ""));
  }
  surface.style?.setProperty?.("--alignment-band-fill", light.fill);
  surface.style?.setProperty?.("--alignment-band-stroke", light.stroke);
  surface.style?.setProperty?.("--alignment-band-dark-fill", dark.fill);
  surface.style?.setProperty?.("--alignment-band-dark-stroke", dark.stroke);
  paintMainBandHoverProxy(surface, record);
}

export function bindMainDenseHitRuntime(host, readBandsForScroll) {
  const hasSelf = host?.matches?.(`[${MAIN_DENSE_HIT_SURFACE_ATTR}="1"]`);
  const surfaces = hasSelf
    ? [host]
    : [...(host?.querySelectorAll?.(`[${MAIN_DENSE_HIT_SURFACE_ATTR}="1"]`) || [])];
  if (!surfaces.length) return;
  const document = surfaces[0].ownerDocument;
  if (!document || BOUND_DOCUMENTS.has(document)) return;
  const win = document?.defaultView;
  if (!win?.addEventListener) return;
  BOUND_DOCUMENTS.add(document);
  let activeSurface = null;
  const resolveForSurface = (surface, event) => {
    const scroll = surface?.closest?.(".assembly-track-scroll[data-track-role='primary']");
    const local = eventPoint(surface, event);
    if (!scroll || !local) return null;
    const bands = readBandsForScroll(scroll);
    return resolveMainDenseHitFromBands(bands, local);
  };
  const update = (event, allowPressed = false) => {
    const next = event.target?.closest?.(`[${MAIN_DENSE_HIT_SURFACE_ATTR}="1"]`) || null;
    if (!next) {
      if (activeSurface) {
        clearDynamicMainHit(activeSurface);
        activeSurface = null;
      }
      return;
    }
    if (activeSurface && activeSurface !== next) {
      clearDynamicMainHit(activeSurface);
    }
    activeSurface = next;
    if (
      (!allowPressed && Number(event.buttons || 0) !== 0)
      || next.closest?.(".is-track-drag-preview, .is-view-panning")
    ) {
      clearDynamicMainHit(next);
      return;
    }
    presentMainDenseHit(next, resolveForSurface(next, event));
  };
  win.addEventListener("pointerover", update, true);
  win.addEventListener("pointermove", update, true);
  win.addEventListener("pointerdown", (event) => update(event, true), true);
  win.addEventListener("contextmenu", (event) => update(event, true), true);
  win.addEventListener("scroll", (event) => {
    if (activeSurface && event.target?.contains?.(activeSurface)) {
      clearDynamicMainHit(activeSurface);
      activeSurface = null;
    }
  }, true);
  win.addEventListener("pointerout", (event) => {
    if (
      activeSurface
      && !activeSurface.contains?.(event.relatedTarget)
      && !event.relatedTarget?.closest?.(`[${MAIN_DENSE_HIT_SURFACE_ATTR}="1"]`)
    ) {
      clearDynamicMainHit(activeSurface);
      activeSurface = null;
    }
  }, true);
}
