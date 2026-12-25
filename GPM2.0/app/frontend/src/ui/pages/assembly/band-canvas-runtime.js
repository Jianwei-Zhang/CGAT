import {
  resolveAlignmentBandStyle,
  resolveDarkAlignmentBandStyle,
  sortAlignmentBands,
} from "./alignment-band-style.js";
import { formatBandPointsAttr } from "./main-alignment-anchors.js";
import { bindMainDenseHitRuntime, presentMainDenseHit } from "./main-dense-hit-runtime.js";
import { bindSubviewDenseHitRuntime, readDenseBandRecords } from "./subview-dense-hit-runtime.js";
import { TRACK_BAND_CANVAS_BOUND, readTrackBandCanvasScene, resolveRegisteredSceneId, takeRegisteredScene } from "./band-canvas-scene.js";
export { readTrackBandCanvasScene, registerBandCanvasScene } from "./band-canvas-scene.js";

const preparedSceneCache = new WeakMap();
const TRACK_BAND_CANVAS_SCROLL_BOUND = Symbol("trackBandCanvasScrollBound");
const TRACK_BAND_CANVAS_READY_CLASS = "is-track-band-canvas-ready";
const MAX_CANVAS_BITMAP_DIMENSION = 32767;
const MAX_CANVAS_BITMAP_AREA = 67_108_864;
export const WINDOWED_CANVAS_MIN_SCENE_WIDTH = 3200;

function canvasDpr(node) {
  return Math.max(1, Number(node?.ownerDocument?.defaultView?.devicePixelRatio || globalThis.devicePixelRatio || 1));
}

function resolveAnimationFrameApi() {
  const request = typeof globalThis.requestAnimationFrame === "function"
    ? globalThis.requestAnimationFrame.bind(globalThis)
    : (callback) => globalThis.setTimeout(() => callback(Date.now()), 16);
  const cancel = typeof globalThis.cancelAnimationFrame === "function"
    ? globalThis.cancelAnimationFrame.bind(globalThis)
    : (handle) => globalThis.clearTimeout(handle);
  return { request, cancel };
}

export function readMainTrackBandRecords(scroll) {
  const layer = scroll?.querySelector?.("[data-track-band-canvas-layer='1'][data-track-band-canvas-scene-kind='main-track']")
    || scroll?.querySelector?.("[data-track-band-canvas-layer='1']");
  const scene = readTrackBandCanvasScene(layer);
  return Array.isArray(scene?.bands) ? scene.bands : [];
}

// Unhide still uses the authoritative rerender: initially hidden contigs have no records.
export function removeDensePrimaryBands(scroll, ids) {
  const layer = scroll.querySelector("[data-track-band-canvas-layer='1']");
  const scene = readTrackBandCanvasScene(layer);
  if (!scene?.bands) return false;
  const removed = new Set(ids.map(Number));
  const bands = scene.bands.filter(band => band.trackRole !== "primary" || !removed.has(Number(band.contigId)));
  if (bands.length === scene.bands.length) return false;
  for (const surface of scroll.querySelectorAll('[data-main-dense-hit-surface="1"]')) presentMainDenseHit(surface, null);
  scene.bands = bands; // New array invalidates the WeakMap spatial index too.
  scene.revision = (scene.revision || 0) + 1;
  return true;
}

function prepareBandSceneGeometry(scene) {
  if (!scene || typeof scene !== "object") return { orderedBands: [], minX: 0, maxX: 0 };
  const revision = Number(scene.revision || 0);
  const cached = preparedSceneCache.get(scene);
  if (cached && cached.revision === revision && cached.length === (scene.bands?.length || 0)) {
    return cached;
  }
  const sourceBands = Array.isArray(scene.bands) ? scene.bands : [];
  const orderedBands = scene.sorted === true ? sourceBands : sortAlignmentBands(sourceBands);
  const viewportLeft = Number(scene.viewBoxMinX || 0);
  let minX = viewportLeft;
  let maxX = viewportLeft + Number(scene.width || 0);
  const bounds = new Array(orderedBands.length);
  for (let i = 0; i < orderedBands.length; i++) {
    const band = orderedBands[i];
    if (band?.hiddenByPrimaryCtg) {
      bounds[i] = null;
      continue;
    }
    const pts = band?.points;
    let bMinX = Infinity;
    let bMaxX = -Infinity;
    if (Array.isArray(pts)) {
      for (let p = 0; p < pts.length; p++) {
        const x = Number(pts[p]?.[0]);
        if (!Number.isFinite(x)) continue;
        if (x < bMinX) bMinX = x;
        if (x > bMaxX) bMaxX = x;
      }
    }
    if (Number.isFinite(bMinX) && Number.isFinite(bMaxX)) {
      if (bMinX < minX) minX = bMinX;
      if (bMaxX > maxX) maxX = bMaxX;
      bounds[i] = [bMinX, bMaxX];
    } else {
      bounds[i] = null;
    }
  }
  const prepared = { orderedBands, bounds, minX, maxX, revision, length: sourceBands.length };
  preparedSceneCache.set(scene, prepared);
  return prepared;
}

function canAllocateCanvasBitmap(width, height, dpr) {
  const bitmapWidth = Math.max(1, Math.round(Math.max(1, Number(width) || 0) * dpr));
  const bitmapHeight = Math.max(1, Math.round(Math.max(1, Number(height) || 0) * dpr));
  if (!Number.isFinite(bitmapWidth) || !Number.isFinite(bitmapHeight)) {
    return false;
  }
  if (bitmapWidth > MAX_CANVAS_BITMAP_DIMENSION || bitmapHeight > MAX_CANVAS_BITMAP_DIMENSION) {
    return false;
  }
  return bitmapWidth * bitmapHeight <= MAX_CANVAS_BITMAP_AREA;
}

function disableCanvas(canvas) {
  if (!canvas) {
    return;
  }
  canvas.width = 1;
  canvas.height = 1;
  if (canvas.style) { canvas.style.width = "0px"; canvas.style.height = "0px"; }
}

function configureCanvas(canvas, width, height, dpr = canvasDpr(canvas)) {
  const safeWidth = Math.max(1, Math.round(Number(width) || 0));
  const safeHeight = Math.max(1, Math.round(Number(height) || 0));
  if (!canAllocateCanvasBitmap(safeWidth, safeHeight, dpr)) {
    disableCanvas(canvas);
    return null;
  }
  canvas.width = Math.max(1, Math.round(safeWidth * dpr));
  canvas.height = Math.max(1, Math.round(safeHeight * dpr));
  if (canvas.style) { canvas.style.width = `${safeWidth}px`; canvas.style.height = `${safeHeight}px`; }
  const context = canvas.getContext("2d");
  if (!context) {
    return null;
  }
  context.setTransform(dpr, 0, 0, dpr, 0, 0);
  context.clearRect(0, 0, safeWidth, safeHeight);
  context.lineWidth = 1;
  context.lineJoin = "round";
  return {
    context,
    width: safeWidth,
    height: safeHeight,
  };
}

function drawPolygon(context, points, offsetX, styles) {
  if (!Array.isArray(points) || points.length < 3) {
    return;
  }
  context.beginPath();
  points.forEach(([x, y], index) => {
    const px = Number(x || 0) - offsetX;
    const py = Number(y || 0);
    if (index === 0) {
      context.moveTo(px, py);
    } else {
      context.lineTo(px, py);
    }
  });
  context.closePath();
  context.fillStyle = styles.fill;
  context.strokeStyle = styles.stroke;
  context.fill();
  context.stroke();
}

export function paintBandCanvasScene(canvas, scene, {
  theme = "light",
  dpr = canvasDpr(canvas),
  windowLeft = null,
  windowWidth = null,
  rasterScaleX = 1,
} = {}) {
  if (!canvas || !scene) return false;
  const viewportLeft = Number(scene.viewBoxMinX || 0);
  const prepared = prepareBandSceneGeometry(scene);
  let offsetX = viewportLeft;
  let paintWidth = Number(scene.width);
  const useWindow = Number.isFinite(windowLeft) && Number.isFinite(windowWidth) && windowWidth > 0;
  if (useWindow) {
    offsetX = Math.floor(windowLeft);
    paintWidth = Math.max(1, Math.ceil(windowWidth));
  } else {
    // Keep a bounded gutter in the already-painted backing bitmap. Minimum-pixel
    // bands can protrude past a full-range viewport even when their bp endpoints
    // fit; clipping them here would force another complete raster on pointerdown.
    const paddedLeft = Math.floor(prepared.minX) - 2;
    const paddedWidth = Math.ceil(prepared.maxX) + 2 - paddedLeft;
    if (
      paddedWidth <= Math.max(paintWidth * 1.25, paintWidth + 16)
      && canAllocateCanvasBitmap(paddedWidth, scene.height, dpr)
    ) {
      offsetX = paddedLeft;
      paintWidth = paddedWidth;
    }
  }
  const configured = configureCanvas(canvas, paintWidth * rasterScaleX, scene.height, dpr);
  if (!configured) return false;
  const { context, height } = configured;
  const width = rasterScaleX === 1 ? configured.width : paintWidth;
  if (rasterScaleX !== 1) context.setTransform(dpr * configured.width / width, 0, 0, dpr, 0, 0);

  if (scene?.clipRect) {
    context.save();
    context.beginPath();
    context.rect(
      Number(scene.clipRect.x || 0) - offsetX,
      Number(scene.clipRect.y || 0),
      Number(scene.clipRect.width || width),
      Number(scene.clipRect.height || height),
    );
    context.clip();
  }

  const dark = theme === "dark";
  const resolveBandStyle = dark ? resolveDarkAlignmentBandStyle : resolveAlignmentBandStyle;
  const cullLeft = offsetX - 2;
  const cullRight = offsetX + width + 2;
  const { orderedBands, bounds } = prepared;
  let lastIdentity, lastTone, styles;
  for (let i = 0; i < orderedBands.length; i++) {
    const band = orderedBands[i];
    if (!band || band.hiddenByPrimaryCtg) continue;
    const extent = bounds[i];
    if (useWindow && extent && (extent[1] < cullLeft || extent[0] > cullRight)) continue;
    if (!styles || lastIdentity !== band.identityPct || lastTone !== band.tone) {
      styles = resolveBandStyle(band.tone, band.identityPct);
      lastIdentity = band.identityPct;
      lastTone = band.tone;
    }
    drawPolygon(context, band.points, offsetX, styles);
  }

  if (scene?.clipRect) {
    context.restore();
  }
  return { canvas, left: offsetX, top: 0, width, height, windowed: useWindow };
}

function resolveCanvasWindowForScroll(scene, trackScroll, dpr) {
  // Detached templates and hidden tabs have no measured width. Seed a bounded
  // window and recheck on mount/resize rather than allocating the entire chromosome.
  const provisional = trackScroll?.clientWidth === 0 || trackScroll?.isConnected === false;
  const viewportWidth = trackScroll?.clientWidth === 0 ? 1200 : Number(trackScroll?.clientWidth || 0);
  const sceneWidth = Number(scene?.width || 0);
  if (!(viewportWidth > 0) || !(sceneWidth > 0)) return null;
  const exceedsFastFullCanvas = sceneWidth > Math.max(viewportWidth * 2.5, WINDOWED_CANVAS_MIN_SCENE_WIDTH)
    || !canAllocateCanvasBitmap(sceneWidth, scene?.height, dpr);
  if (!exceedsFastFullCanvas) return null;
  const viewBoxMinX = Number(scene?.viewBoxMinX || 0);
  const scrollLeft = Math.max(0, Number(trackScroll?.scrollLeft || 0));
  const overscan = Math.min(1200, Math.max(480, Math.round(viewportWidth * 0.75)));
  const minBound = viewBoxMinX - 16;
  const maxBound = viewBoxMinX + sceneWidth + 16;
  const left = Math.max(minBound, Math.floor(viewBoxMinX + scrollLeft - overscan));
  const right = Math.min(maxBound, Math.ceil(viewBoxMinX + scrollLeft + viewportWidth + overscan));
  const width = Math.max(1, right - left);
  if (canAllocateCanvasBitmap(width, scene?.height, dpr)) return { left, width, provisional };
  return canAllocateCanvasBitmap(viewportWidth, scene.height, dpr)
    ? { left: viewBoxMinX + scrollLeft, width: viewportWidth, provisional } : null;
}

export function syncBandCanvasViewport(scroll) {
  scroll?.[TRACK_BAND_CANVAS_SCROLL_BOUND]?.onScroll();
}

function ensureWindowedCanvasScrollSync(trackScroll, layer) {
  if (!trackScroll?.addEventListener) return;
  let entry = trackScroll[TRACK_BAND_CANVAS_SCROLL_BOUND];
  if (!entry) {
    const layers = new Set();
    const onScroll = () => {
      if (!trackScroll.clientWidth || trackScroll.isConnected === false) return;
      for (const activeLayer of [...layers]) {
        if (activeLayer.isConnected === false) {
          layers.delete(activeLayer);
          continue;
        }
        const state = activeLayer[TRACK_BAND_CANVAS_BOUND];
        const painted = state?.paintedBounds;
        const scene = state?.paintedScene;
        if (!scene || (painted && !painted.windowed)) continue;
        const viewBoxMinX = Number(scene.viewBoxMinX || 0);
        const scrollLeft = Math.max(0, Number(trackScroll.scrollLeft || 0));
        const viewportWidth = Math.max(1, Number(trackScroll.clientWidth || 0));
        const visibleLeft = viewBoxMinX + scrollLeft;
        const visibleRight = visibleLeft + viewportWidth;
        const guard = !painted || painted.width <= viewportWidth ? 0 : Math.min(240, Math.floor(viewportWidth * 0.2));
        const minBound = viewBoxMinX;
        const maxBound = viewBoxMinX + Number(scene.width || 0);
        const coveredLeft = painted && !painted.provisional && (painted.left <= minBound || visibleLeft >= painted.left + guard);
        const coveredRight = painted && !painted.provisional && (painted.left + painted.width >= maxBound || visibleRight <= painted.left + painted.width - guard);
        if (coveredLeft && coveredRight) continue;
        let nextDrew;
        try { nextDrew = drawTrackBandCanvasLayer(activeLayer, scene, trackScroll); } catch { /* restore SVG below */ }
        if (!nextDrew) {
          trackScroll.classList?.remove?.(TRACK_BAND_CANVAS_READY_CLASS);
          if (painted) syncDenseFallback(trackScroll, scene, state.theme, false);
          state.paintedBounds = null;
        } else {
          if (!painted) {
            syncDenseFallback(trackScroll, scene, state.theme, true);
            trackScroll.classList?.add?.(TRACK_BAND_CANVAS_READY_CLASS);
          }
          activeLayer[TRACK_BAND_CANVAS_BOUND] = {
            ...state,
            paintedBounds: nextDrew, paintedCanvas: nextDrew.canvas,
          };
        }
      }
    };
    trackScroll.addEventListener("scroll", onScroll, { passive: true });
    const Observer = trackScroll.ownerDocument?.defaultView?.ResizeObserver || globalThis.ResizeObserver;
    const observer = Observer ? new Observer(onScroll) : null;
    observer?.observe(trackScroll);
    entry = { layers, onScroll, observer };
    trackScroll[TRACK_BAND_CANVAS_SCROLL_BOUND] = entry;
  }
  entry.layers.add(layer);
}

// Sparse SVG already contains the full paint. Dense mode normally has no
// polygons, so materialize a non-interactive fallback only on Canvas failure.
function syncDenseFallback(scroll, scene, theme, painted) {
  const svg = scroll?.querySelector?.("svg.assembly-track-svg");
  const first = svg?.querySelector?.('[data-main-dense-hit-surface="1"]')
    || svg?.querySelector?.('[data-subview-dense-hit-surface="1"]');
  if (!first) return;
  svg.querySelector('[data-main-band-fallback]')?.remove();
  if (painted) return;
  const group = svg.ownerDocument.createElementNS("http://www.w3.org/2000/svg", "g");
  group.setAttribute("data-main-band-fallback", "1");
  group.setAttribute("pointer-events", "none");
  const style = theme === "dark" ? resolveDarkAlignmentBandStyle : resolveAlignmentBandStyle;
  for (const band of scene.bands) {
    const polygon = svg.ownerDocument.createElementNS("http://www.w3.org/2000/svg", "polygon");
    const { fill, stroke } = style(band.tone, band.identityPct);
    polygon.setAttribute("points", formatBandPointsAttr(band.points));
    polygon.setAttribute("fill", fill);
    polygon.setAttribute("stroke", stroke);
    group.append(polygon);
  }
  svg.insertBefore(group, first);
}

function drawTrackBandCanvasLayer(layer, scene, trackScroll = null) {
  const canvas = layer?.querySelector?.("[data-track-band-canvas='1']");
  const theme = layer?.ownerDocument?.documentElement?.dataset?.theme
    ?? globalThis.document?.documentElement?.dataset?.theme ?? "light";
  const dpr = canvasDpr(layer);
  const windowSpec = resolveCanvasWindowForScroll(scene, trackScroll, dpr);
  if (windowSpec) ensureWindowedCanvasScrollSync(trackScroll, layer);
  const painted = paintBandCanvasScene(canvas, scene, {
    theme,
    dpr,
    ...(windowSpec ? { windowLeft: windowSpec.left, windowWidth: windowSpec.width } : {}),
  });
  if (painted) {
    painted.provisional = Boolean(windowSpec?.provisional);
    layer.style.overflow = "hidden";
    if (canvas.style) {
      canvas.style.width = `${painted.width}px`;
      canvas.style.height = `${painted.height}px`;
      // Position the small bitmap in layout space, without a huge compositor translation.
      const offset = painted.left - Number(scene.viewBoxMinX || 0);
      canvas.style.position = painted.windowed ? "absolute" : "";
      canvas.style.left = painted.windowed ? `${offset}px` : "";
      canvas.style.top = painted.windowed ? "0" : "";
      canvas.style.transform = painted.windowed ? "" : `translateX(${offset}px)`;
    }
  }
  return painted;
}

// When zooming out past the overscan, a transform alone would reveal empty
// bands. Expand coverage at screen resolution, leaving the committed bitmap
// intact for cancellation. Small changes reuse the same projected window.
export function createBandZoomPreview(scroll) {
  const layer = scroll.querySelector?.("[data-track-band-canvas-layer='1']");
  const state = layer?.[TRACK_BAND_CANVAS_BOUND];
  if (!state?.paintedBounds?.windowed) return null;
  const { paintedCanvas, paintedScene: scene, theme, dpr } = state;
  const origin = Number(scene.viewBoxMinX || 0);
  let bounds = state.paintedBounds, canvas;
  const visibility = paintedCanvas.style.visibility;
  return {
    update(scale, shift) {
      const left = origin + (scroll.scrollLeft - shift) / scale;
      const span = scroll.clientWidth / scale;
      if (bounds.left <= left && bounds.left + bounds.width >= left + span) return;
      const start = Math.floor(left - span / 2);
      canvas ??= layer.ownerDocument.createElement("canvas");
      const painted = paintBandCanvasScene(canvas, scene, {
        theme, dpr, windowLeft: start, windowWidth: Math.ceil(span * 2), rasterScaleX: Math.min(1, scale),
      });
      if (!painted) return;
      bounds = painted;
      Object.assign(canvas.style, { position: "absolute", top: "0", left: `${start - origin}px`, width: `${bounds.width}px` });
      if (!canvas.parentElement) layer.append(canvas);
      paintedCanvas.style.visibility = "hidden";
    },
    restore() {
      canvas?.remove();
      paintedCanvas.style.visibility = visibility;
    },
  };
}

// A Worker-prepared bitmap is adopted only for the exact scene/theme/DPR.
// All SVG hit targets remain authoritative and are hydrated separately.
export function adoptBandCanvasRaster(layer, raster) {
  const canvas = layer?.querySelector?.("[data-track-band-canvas='1']");
  const sceneText = String(layer?.querySelector?.("[data-track-band-canvas-scene]")?.textContent || "");
  const theme = layer?.ownerDocument?.documentElement?.dataset?.theme
    ?? globalThis.document?.documentElement?.dataset?.theme ?? "light";
  const dpr = canvasDpr(layer);
  if (!canvas || !raster?.bitmap || raster.sceneText !== sceneText || raster.theme !== theme || raster.dpr !== dpr) return false;
  if (!canAllocateCanvasBitmap(raster.width, raster.height, dpr)
    || raster.bitmap.width !== Math.round(raster.width * dpr)
    || raster.bitmap.height !== Math.round(raster.height * dpr)) return false;
  canvas.width = raster.bitmap.width; canvas.height = raster.bitmap.height;
  canvas.style.width = `${raster.width}px`; canvas.style.height = `${raster.height}px`;
  const context = canvas.getContext("2d");
  if (!context) return false;
  context.drawImage(raster.bitmap, 0, 0);
  canvas.style.transform = `translateX(${raster.left - Number(raster.scene.viewBoxMinX || 0)}px)`;
  layer.style.overflow = "hidden";
  layer[TRACK_BAND_CANVAS_BOUND] = { sceneText, theme, dpr, frameHandle: undefined,
    paintedScene: raster.scene, paintedCanvas: canvas,
    paintedBounds: { canvas, left: raster.left, top: 0, width: raster.width, height: raster.height } };
  layer.closest?.(".assembly-track-scroll")?.classList.add(TRACK_BAND_CANVAS_READY_CLASS);
  return true;
}

export function bindBandCanvasRuntime(host, { synchronous = false } = {}) {
  bindSubviewDenseHitRuntime(host);
  bindMainDenseHitRuntime(host, readMainTrackBandRecords);
  const { request, cancel } = resolveAnimationFrameApi();
  const matchedSelf = host?.matches?.("[data-track-band-canvas-layer='1']") ? [host] : [];
  const layers = matchedSelf.length
    ? matchedSelf
    : (host?.querySelectorAll?.("[data-track-band-canvas-layer='1']") || []);
  layers.forEach((layer) => {
    if (!layer) {
      return;
    }
    const sceneNode = layer.querySelector?.("[data-track-band-canvas-scene]");
    const registeredId = resolveRegisteredSceneId(sceneNode);
    // Transfer ownership to the mounted layer; do not retain old datasets in the registry.
    const registered = registeredId && takeRegisteredScene(layer, registeredId);
    const sceneText = registeredId
      ? `registered:${registeredId}:${Number(registered?.revision || 0)}`
      : String(sceneNode?.textContent || "");
    const activeTheme = layer?.ownerDocument?.documentElement?.dataset?.theme
      ?? globalThis.document?.documentElement?.dataset?.theme ?? "light";
    const dpr = canvasDpr(layer);
    const previous = layer[TRACK_BAND_CANVAS_BOUND] || null;
    if (previous?.sceneText === sceneText && (previous?.theme || "light") === activeTheme
      && previous.dpr === dpr && !(synchronous && previous.frameHandle !== undefined)) {
      if (previous.paintedBounds?.windowed) syncBandCanvasViewport(layer.closest?.(".assembly-track-scroll") || layer.parentElement);
      return;
    }
    if (previous?.frameHandle !== undefined) {
      cancel(previous.frameHandle);
    }
    const scene = registered || readTrackBandCanvasScene(layer);
    const trackScroll = layer.closest?.(".assembly-track-scroll") || layer.parentElement || null;
    trackScroll?.classList?.remove?.(TRACK_BAND_CANVAS_READY_CLASS);
    const draw = () => {
      let drew = false;
      try { drew = drawTrackBandCanvasLayer(layer, scene, trackScroll); } catch { /* Keep the complete SVG fallback. */ }
      if (registered || (scene && trackScroll?.dataset?.subviewBandRendering === "dense")) syncDenseFallback(trackScroll, scene, activeTheme, drew);
      if (drew) {
        trackScroll?.classList?.add?.(TRACK_BAND_CANVAS_READY_CLASS);
      } else {
        trackScroll?.classList?.remove?.(TRACK_BAND_CANVAS_READY_CLASS);
      }
      const nextState = layer[TRACK_BAND_CANVAS_BOUND];
      if (nextState) {
        layer[TRACK_BAND_CANVAS_BOUND] = {
          ...nextState,
          frameHandle: undefined,
          paintedBounds: drew || null,
          paintedScene: scene,
          paintedCanvas: drew ? layer.querySelector("[data-track-band-canvas='1']") : null,
        };
      }
    };
    layer[TRACK_BAND_CANVAS_BOUND] = { sceneText, registeredId, theme: activeTheme, dpr, paintedScene: registeredId ? scene : null };
    if (synchronous) draw();
    else {
      const pending = layer[TRACK_BAND_CANVAS_BOUND];
      const frameHandle = request(draw);
      if (layer[TRACK_BAND_CANVAS_BOUND] === pending) pending.frameHandle = frameHandle;
    }
  });
}

// Consecutive runs preserve global paint order even when moving and stationary
// bands interleave. Only parallel endpoint rows with rigid per-edge movement can
// share an affine bitmap; anything else retains the complete redraw fallback.
export function compileBandDragBitmapRuns(bands, maxRuns = 16) {
  const runs = [];
  for (const band of bands) {
    const [a, b, c, d] = band.points;
    const [ma, mb, mc, md] = band.moving;
    if (a[1] !== b[1] || c[1] !== d[1] || a[1] === c[1] || ma !== mb || mc !== md) return null;
    const slope = (mc - ma) / (c[1] - a[1]);
    const intercept = ma - slope * a[1];
    let run = runs.at(-1);
    if (!run || run.slope !== slope || run.intercept !== intercept) {
      if (runs.length >= maxRuns) return null;
      run = { slope, intercept, bands: [], minX: Infinity, maxX: -Infinity, minY: Infinity, maxY: -Infinity };
      runs.push(run);
    }
    run.bands.push(band);
    for (const [x, y] of band.points) {
      run.minX = Math.min(run.minX, x); run.maxX = Math.max(run.maxX, x);
      run.minY = Math.min(run.minY, y); run.maxY = Math.max(run.maxY, y);
    }
  }
  return runs;
}

// Reuse only a fully painted same-theme scene covering every original vertex
// and the exact ordered records. Release still renders the authoritative scene.
function readReusableBandBitmap(scroll, bands) {
  const layer = scroll.querySelector?.("[data-track-band-canvas-layer='1']");
  const bound = layer?.[TRACK_BAND_CANVAS_BOUND];
  const scene = bound?.paintedScene, canvas = bound?.paintedCanvas;
  const theme = scroll.ownerDocument?.documentElement?.dataset?.theme || "light";
  if (!scene || !canvas || bound.frameHandle !== undefined || bound.theme !== theme
    || bound.dpr !== canvasDpr(scroll)
    || (bound.registeredId ? readTrackBandCanvasScene(layer) !== scene
      : bound.sceneText !== String(layer.querySelector?.("[data-track-band-canvas-scene]")?.textContent || ""))
    || canvas !== layer.querySelector?.("[data-track-band-canvas='1']")
    || scene.bands?.length !== bands.length) return null;
  const { left, width, height } = bound.paintedBounds || {};
  if (!(width > 0 && height > 0) || canvas.width !== Math.round(width * bound.dpr)
    || canvas.height !== Math.round(height * bound.dpr)) return null;
  const clip = scene.clipRect;
  for (let i = 0; i < bands.length; i++) {
    const band = bands[i], original = scene.bands[i];
    if (band.hitKey !== String(original.hitKey || "") || band.identityPct !== original.identityPct
      || band.tone !== original.tone || original.points?.length !== 4) return null;
    for (let j = 0; j < 4; j++) {
      const [x,y] = band.points[j];
      if (Math.abs(original.points[j][0]-x) > 0.000001 || Math.abs(original.points[j][1]-y) > 0.000001
        || x < left || x > left+width || y < 0 || y > height
        || (clip && (x < clip.x || x > clip.x+clip.width || y < clip.y || y > clip.y+clip.height))) return null;
    }
  }
  return { canvas, left, top: 0, width, height };
}

function createBandDragBitmapPreview(document, scroll, bands, nodes, { width, height, clipY, clipHeight }) {
  const runs = compileBandDragBitmapRuns(bands);
  if (!runs?.length) return null;
  const layer = document.createElement("div");
  if (!layer?.appendChild) return null;
  const dpr = canvasDpr(scroll);
  const reusable = runs.length === 1 ? readReusableBandBitmap(scroll, bands) : null;
  let area = 0;
  for (const run of runs) {
    run.left = Math.floor(run.minX) - 2; run.top = Math.floor(run.minY) - 2;
    run.width = Math.ceil(run.maxX) + 2 - run.left;
    run.height = Math.ceil(run.maxY) + 2 - run.top;
    if (reusable) Object.assign(run, { left: reusable.left, top: reusable.top, width: reusable.width, height: reusable.height });
    area += Math.ceil(run.width * dpr) * Math.ceil(run.height * dpr);
    if (!canAllocateCanvasBitmap(run.width, run.height, dpr) || area > MAX_CANVAS_BITMAP_AREA) return null;
  }
  layer.className = "track-band-canvas-layer subview-band-drag-canvas";
  layer.setAttribute("aria-hidden", "true");
  layer.setAttribute("data-subview-band-drag-canvas", "1");
  layer.setAttribute("data-subview-band-drag-mode", "bitmap-transform");
  Object.assign(layer.style, { width: `${width}px`, height: `${height}px`, overflow: "hidden", pointerEvents: "none" });
  for (const run of runs) {
    const canvas = document.createElement("canvas");
    const configured = configureCanvas(canvas, run.width, run.height);
    if (!configured) return null;
    const { context } = configured;
    if (reusable) {
      context.drawImage(reusable.canvas, 0, 0, run.width, run.height);
      layer.setAttribute("data-subview-band-drag-reused", "1");
    } else {
      context.translate(0, -run.top);
      for (const band of run.bands) drawPolygon(context, band.points, run.left, band.styles);
    }
    Object.assign(canvas.style, { position: "absolute", left: "0", top: "0", transformOrigin: "0 0", willChange: "transform" });
    layer.appendChild(canvas);
    run.canvas = canvas;
  }
  let attached = false, restored = false;
  return {
    nodes: new Set(nodes),
    prepareCommit() {},
    draw(deltaPx, [minX, minY, spanX, spanY], left = 0) {
      if (restored) return false;
      layer.style.left = `${left}px`;
      const sx = width / spanX, sy = height / spanY;
      for (const run of runs) {
        // x' = sx * (x + delta * (slope*y + intercept) - minX).
        // Raster origins are included before projection, never accumulated.
        const shear = sx * deltaPx * run.slope;
        const tx = sx * (run.left + deltaPx * (run.slope * run.top + run.intercept) - minX);
        const ty = sy * (run.top - minY);
        run.canvas.style.transform = `matrix(${sx},0,${shear},${sy},${tx},${ty})`;
      }
      if (clipY !== null) {
        const top = Math.max(0, (clipY - minY) * sy);
        const bottom = Math.max(0, height - (clipY + clipHeight - minY) * sy);
        layer.style.clipPath = `inset(${top}px 0 ${bottom}px 0)`;
      }
      if (!attached) {
        scroll.appendChild(layer);
        scroll.classList.add("is-subview-band-canvas-drag-preview");
        attached = true;
      }
      return true;
    },
    restore() {
      if (restored) return;
      restored = true;
      layer.remove();
      scroll.classList.remove("is-subview-band-canvas-drag-preview");
    },
  };
}

// Gesture-local paint records: retain every rendered band and its draw order,
// but never rewrite thousands of SVG proxy points on every pointer frame.
export function createSubviewBandCanvasDragPreview(scroll, actions, { width, height, denseTargets = null, mainDenseTargets = null } = {}) {
  const document = scroll?.ownerDocument;
  const svg = scroll?.querySelector?.("svg.assembly-track-svg");
  const nodes = svg?.querySelectorAll?.("polygon.track-collinearity-band[data-track-band-proxy='1']") || [];
  if (!document?.createElement || !scroll?.appendChild) return null;
  const byNode = new Map((Array.isArray(actions) ? actions : []).filter((action) => action.kind === "band")
    .map((action) => [action.node, action]));
  const dark = document.documentElement?.dataset?.theme === "dark";
  const resolveStyle = dark ? resolveDarkAlignmentBandStyle : resolveAlignmentBandStyle;
  let bands = [];
  if (nodes.length) {
    for (const node of nodes) {
      const action = byNode.get(node);
      const points = action?.basePoints || String(node.getAttribute("points") || "").trim().split(/\s+/)
        .map((point) => point.split(",").map(Number));
      if (points.length !== 4 || points.some((point) => point.length !== 2 || !point.every(Number.isFinite))) return null;
      const identityText = node.getAttribute("data-band-identity-pct");
      const identityPct = identityText === null || identityText === "" ? null : Number(identityText);
      const tone = node.classList.contains("is-companion") ? "companion" : "primary";
      bands.push({ points, identityPct, tone, hitKey: String(node.getAttribute("data-subview-hit-key") || ""), styles: resolveStyle(tone, identityPct),
        moving: points.map((_, index) => action?.edgeIndexes.includes(index) ? 1 : 0) });
    }
  } else if (Array.isArray(mainDenseTargets) && mainDenseTargets.length) {
    const targets = mainDenseTargets.map((target) => ({
      trackRole: String(target?.trackRole || "").trim(),
      contigId: Number(target?.assemblyCtgId ?? target?.contigId ?? 0),
      phasedTrackId: target?.phasedTrackId, phasedTrackItemId: target?.phasedTrackItemId,
    })).filter((target) => target.trackRole && target.contigId);
    if (!targets.length) return null;
    for (const record of readMainTrackBandRecords(scroll)) {
      if (!record || record.hiddenByPrimaryCtg) continue;
      const points = Array.isArray(record.points) ? record.points : null;
      if (!points || points.length !== 4 || points.some((point) => !Array.isArray(point)
        || point.length !== 2 || !point.every(Number.isFinite))) return null;
      const moving = [0, 0, 0, 0];
      for (const target of targets) {
        if (target.phasedTrackItemId && Number(target.phasedTrackItemId) !== record.phasedTrackItemId) continue;
        if (target.phasedTrackId && Number(target.phasedTrackId) !== record.phasedTrackId) continue;
        if (target.trackRole === record.trackRole && Number(record.contigId) === target.contigId) {
          if (record.direction === "down") moving[0] = moving[1] = 1;
          else moving[2] = moving[3] = 1;
        }
      }
      const tone = String(record.tone || "primary") === "companion" ? "companion" : "primary";
      const identityPct = record.identityPct === null || record.identityPct === undefined || record.identityPct === ""
        ? null : Number(record.identityPct);
      bands.push({ points, identityPct, tone, hitKey: "", styles: resolveStyle(tone, identityPct), moving });
    }
    if (!bands.some((band) => band.moving.some(Boolean))) return null;
  } else if (Array.isArray(denseTargets) && denseTargets.length) {
    const targets = denseTargets.map((target) => ({
      slot: String(target?.slot || "").trim(),
      contigId: Number(target?.contigId || 0),
      entityKey: target.entityKey || target.compositionEntityKey,
    })).filter((target) => target.slot && (target.contigId || target.entityKey));
    if (!targets.length) return null;
    const layer = scroll.querySelector?.("[data-track-band-canvas-layer='1']");
    const records = layer?.[TRACK_BAND_CANVAS_BOUND]?.paintedScene?.bands;
    for (const record of Array.isArray(records) ? records : readDenseBandRecords(scroll)) {
      const points = Array.isArray(record?.points) ? record.points : null;
      if (!points || points.length !== 4 || points.some((point) => !Array.isArray(point)
        || point.length !== 2 || !point.every(Number.isFinite))) return null;
      const moving = [0, 0, 0, 0];
      for (const target of targets) {
        const matches = target.entityKey ? record[`${target.slot}EntityKey`] === target.entityKey
          : Number(record[`${target.slot}ContigId`]) === target.contigId;
        if (matches && target.slot === "top") moving[0] = moving[1] = 1;
        if (matches && target.slot === "bottom") moving[2] = moving[3] = 1;
      }
      const tone = String(record?.tone || "primary") === "companion" ? "companion" : "primary";
      const identityPct = record?.identityPct === null || record?.identityPct === undefined || record?.identityPct === ""
        ? null : Number(record.identityPct);
      bands.push({ points, identityPct, tone, hitKey: String(record?.hitKey || ""), styles: resolveStyle(tone, identityPct), moving });
    }
    if (!bands.some((band) => band.moving.some(Boolean))) return null;
  } else return null;
  const orderedBands = nodes.length ? sortAlignmentBands(bands) : bands;
  const clip = svg.querySelector("[data-subview-band-clip-rect='1']");
  const clipY = clip ? Number(clip.getAttribute("y")) : null;
  const clipHeight = clip ? Number(clip.getAttribute("height")) : 0;
  try {
    const bitmap = createBandDragBitmapPreview(document, scroll, orderedBands, nodes, { width, height, clipY, clipHeight });
    if (bitmap) return bitmap;
  } catch {
    // Allocation/context failures must keep the exact complete redraw path.
  }
  let canvas, configured;
  try {
    canvas = document.createElement("canvas");
    configured = configureCanvas(canvas, width, height);
  } catch {
    return null;
  }
  if (!configured) return null;
  canvas.className = "track-band-canvas-layer subview-band-drag-canvas";
  canvas.setAttribute("aria-hidden", "true");
  canvas.setAttribute("data-subview-band-drag-canvas", "1");
  canvas.setAttribute("data-subview-band-drag-mode", "redraw");
  const { context } = configured;
  let restored = false;
  let attached = false;
  return {
    nodes: new Set(nodes),
    prepareCommit() {},
    draw(deltaPx, viewBox, left = 0) {
      if (restored) return false;
      canvas.style.left = `${left}px`;
      const [minX, minY, spanX, spanY] = viewBox;
      const scaleX = width / spanX, scaleY = height / spanY;
      context.clearRect(0, 0, configured.width, configured.height);
      if (clip) {
        context.save();
        context.beginPath();
        context.rect(0, (clipY - minY) * scaleY, width, clipHeight * scaleY);
        context.clip();
      }
      for (const band of orderedBands) {
        if (mainDenseTargets && (band.points.every(([x], i) => x + band.moving[i] * deltaPx < minX - 2)
          || band.points.every(([x], i) => x + band.moving[i] * deltaPx > minX + spanX + 2))) continue;
        context.beginPath();
        for (let index = 0; index < band.points.length; index++) {
          const [x, y] = band.points[index];
          const px = (x + band.moving[index] * deltaPx - minX) * scaleX;
          const py = (y - minY) * scaleY;
          if (index === 0) context.moveTo(px, py);
          else context.lineTo(px, py);
        }
        context.closePath();
        context.fillStyle = band.styles.fill;
        context.strokeStyle = band.styles.stroke;
        context.fill();
        context.stroke();
      }
      if (clip) context.restore();
      // Switch paint surfaces only after the first complete successful draw.
      if (!attached) {
        scroll.appendChild(canvas);
        scroll.classList.add("is-subview-band-canvas-drag-preview");
        attached = true;
      }
      return true;
    },
    restore() {
      if (restored) return;
      restored = true;
      canvas.remove();
      scroll.classList.remove("is-subview-band-canvas-drag-preview");
    },
  };
}
