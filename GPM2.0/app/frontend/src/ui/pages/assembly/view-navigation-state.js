import { MAX_TRACK_RENDER_PX } from "./track-prefs.js";

export function clampViewRange({ start, span }, domain) {
  const min = Number(domain?.start), max = Number(domain?.end);
  if (!Number.isFinite(min) || !Number.isFinite(max) || max <= min) return null;
  const minimum = Math.min(max - min, Math.max(1, (max - min) * Math.max(1, Number(domain.viewportWidth) || 1200) / MAX_TRACK_RENDER_PX));
  const width = Math.max(minimum, Math.min(max - min, Number(span) || max - min));
  const left = Math.max(min, Math.min(max - width, Number.isFinite(Number(start)) ? Number(start) : min));
  return { start: left, span: width };
}

export function zoomViewRange(range, domain, factor, anchorFraction = 0.5) {
  const current = clampViewRange(range, domain);
  if (!current || !Number.isFinite(factor) || factor <= 0) return current;
  const fraction = Math.max(0, Math.min(1, anchorFraction));
  const next = clampViewRange({ start: current.start, span: current.span * factor }, domain);
  return clampViewRange({ start: current.start + current.span * fraction - next.span * fraction, span: next.span }, domain);
}

export function moveViewRange(range, domain, deltaBp) {
  return clampViewRange({ start: range.start + deltaBp, span: range.span }, domain);
}

export function parseViewSpan(value, unit = "Mb") {
  const text = String(value ?? "").trim();
  if (!/^(?:\d+(?:\.\d*)?|\.\d+)$/.test(text)) return null;
  const multiplier = unit === "kb" ? 1000 : unit === "Mb" ? 1_000_000 : null;
  const bp = Math.round(Number(text) * multiplier);
  return multiplier && Number.isSafeInteger(bp) && bp > 0 ? bp : null;
}

const VIEW_SPAN_UNITS = ["bp", "kb", "Mb", "Gb", "Tb", "Pb"];

export function formatViewSpan(bp) {
  let unitIndex = 0;
  while (unitIndex < VIEW_SPAN_UNITS.length - 1 && bp >= 1000 ** (unitIndex + 1)) unitIndex++;
  let value = Number((Number(bp) / 1000 ** unitIndex).toFixed(unitIndex === 0 ? 0 : 2));
  // Rounding near a unit boundary must not leave a wider "1000" label.
  if (value >= 1000 && unitIndex < VIEW_SPAN_UNITS.length - 1) {
    value = Number((value / 1000).toFixed(2));
    unitIndex++;
  }
  return { unit: VIEW_SPAN_UNITS[unitIndex], value: String(value) };
}

export function formatViewNavTickLabel(bp) {
  const numeric = Number(bp);
  if (!Number.isFinite(numeric)) return "0";
  const rounded = Math.round(numeric);
  if (rounded === 0) return "0";
  const sign = rounded < 0 ? "-" : "";
  const abs = Math.abs(rounded);
  const formatScaled = (divisor, suffix) => {
    const scaled = Number((abs / divisor).toFixed(1));
    return `${sign}${scaled.toLocaleString("en-US", { minimumFractionDigits: 0, maximumFractionDigits: 1 })}${suffix}`;
  };
  if (abs >= 1_000_000_000) return formatScaled(1_000_000_000, "G");
  if (abs >= 1_000_000) return formatScaled(1_000_000, "M");
  if (abs >= 1_000) return formatScaled(1_000, "k");
  return `${sign}${abs.toLocaleString("en-US")}`;
}

function niceTickStep(span, targetCount) {
  const raw = span / Math.max(1, targetCount);
  const exponent = Math.floor(Math.log10(Math.max(1e-9, raw)));
  const magnitude = 10 ** exponent;
  const fraction = raw / magnitude;
  const nice = fraction <= 1 ? 1 : fraction <= 2 ? 2 : fraction <= 5 ? 5 : 10;
  return Math.max(1, nice * magnitude);
}

export function estimateViewNavTextWidth(text, charPx = 6.2) {
  return Math.ceil(String(text || "").length * charPx);
}

export function buildViewNavTicks(domain, axisWidth) {
  const start = Number(domain?.start), end = Number(domain?.end);
  const width = Number(axisWidth);
  if (!Number.isFinite(start) || !Number.isFinite(end) || !(end > start) || !Number.isFinite(width) || !(width > 0)) {
    return [];
  }
  const span = end - start;
  const targetIntervals = Math.max(2, Math.floor(width / 72));
  const step = niceTickStep(span, targetIntervals);
  const rawValues = [start];
  const firstInterior = Math.ceil(start / step) * step;
  const maxInterior = 64;
  const stride = Math.max(1, Math.ceil((end - firstInterior) / step / maxInterior));
  for (let value = firstInterior; value < end; value += step * stride) {
    if (value > start + span * 1e-6 && value < end - span * 1e-6) rawValues.push(value);
  }
  rawValues.push(end);

  const ticks = rawValues.map((bp, index) => {
    const isFirst = index === 0;
    const isLast = index === rawValues.length - 1;
    const fraction = Math.max(0, Math.min(1, (bp - start) / span));
    const label = formatViewNavTickLabel(bp);
    const labelW = estimateViewNavTextWidth(label, 6.2);
    const x = fraction * width;
    const anchor = isFirst ? "start" : isLast ? "end" : "middle";
    const left = anchor === "start" ? 3 : anchor === "end" ? width - 3 - labelW : x - labelW / 2;
    const right = left + labelW;
    return { bp, pct: fraction * 100, label, anchor, showLabel: true, left, right };
  });

  const gap = 8;
  const endTick = ticks[ticks.length - 1];
  let lastShown = ticks[0];
  if (ticks.length > 1 && lastShown.right + gap > endTick.left) {
    endTick.showLabel = false;
  }
  for (let index = 1; index < ticks.length - 1; index++) {
    const tick = ticks[index];
    const collidesLeft = lastShown && tick.left < lastShown.right + gap;
    const collidesRight = endTick.showLabel && tick.right + gap > endTick.left;
    if (collidesLeft || collidesRight) tick.showLabel = false;
    else lastShown = tick;
  }
  return ticks.map(({ bp, pct, label, anchor, showLabel }) => ({ bp, pct, label, anchor, showLabel }));
}

export function resolveViewNavSpanPlacement({
  axisWidth,
  windowLeftPx,
  windowWidthPx,
  labelWidthPx,
  compact = false,
}) {
  const width = Math.max(0, Number(axisWidth) || 0);
  const winLeft = Math.max(0, Number(windowLeftPx) || 0);
  const winWidth = Math.max(0, Number(windowWidthPx) || 0);
  const labelWidth = Math.max(0, Number(labelWidthPx) || 0);
  const insidePad = compact ? 8 : 16;

  if (width <= 0 || winWidth >= labelWidth + insidePad) {
    return {
      placement: "inside",
      leftPx: width > 0 ? winLeft + winWidth / 2 : null,
      rightPx: null,
    };
  }

  const gap = 5;
  const edgePad = 2;
  const winRight = winLeft + winWidth;
  const rightSpace = width - winRight;
  const leftSpace = winLeft;

  if (rightSpace >= labelWidth + gap + edgePad) {
    return {
      placement: "outside-right",
      leftPx: winRight + gap,
      rightPx: null,
    };
  }
  if (leftSpace >= labelWidth + gap + edgePad || leftSpace > rightSpace) {
    const rawRight = width - winLeft + gap;
    const maxRight = Math.max(edgePad, width - labelWidth - edgePad);
    return {
      placement: "outside-left",
      leftPx: null,
      rightPx: Math.max(edgePad, Math.min(maxRight, rawRight)),
    };
  }
  const maxLeft = Math.max(edgePad, width - labelWidth - edgePad);
  return {
    placement: "outside-right",
    leftPx: Math.max(edgePad, Math.min(maxLeft, winRight + gap)),
    rightPx: null,
  };
}

export function readViewNavigationGeometry(scrollEl, metrics) {
  if (!metrics || !scrollEl || scrollEl.dataset?.viewNavigationContent === "0") return null;
  const bpPerPx = metrics.domainSpanBp / metrics.innerWidth;
  const min = metrics.windowStartBp + metrics.viewboxMinX * bpPerPx;
  const width = Math.max(metrics.viewportWidth, Number(scrollEl.scrollWidth) || metrics.innerWidth);
  // A fitted SVG may be narrower than its viewport. scrollWidth then includes
  // empty viewport padding, which must not become a historical content bound.
  const contentStart = Number(scrollEl.dataset?.viewNavigationStartBp);
  const contentEnd = Number(scrollEl.dataset?.viewNavigationEndBp);
  const hasContentBounds = Number.isFinite(contentStart) && Number.isFinite(contentEnd) && contentEnd > contentStart;
  const domain = {
    start: hasContentBounds ? contentStart : min,
    end: hasContentBounds ? contentEnd : min + width * bpPerPx,
    viewportWidth: metrics.viewportWidth,
  };
  const range = clampViewRange({ start: min + (Number(scrollEl.scrollLeft) || 0) * bpPerPx, span: metrics.viewportWidth * bpPerPx }, domain);
  return range ? { domain, range, bpPerPx } : null;
}

// Refit from current marks plus reference/ruler bounds, never from scrollWidth
// or a remembered maximum. The same calculation handles either side.
export function resolveFullRangeVisibleSpan({ contentWidth, innerWidth, domainSpanBp, viewportWidth }) {
  if (![contentWidth, innerWidth, domainSpanBp, viewportWidth].every((value) => Number.isFinite(value) && value > 0)) return null;
  if (contentWidth <= viewportWidth && viewportWidth - contentWidth <= 1) return null;
  return Math.max(1, Math.ceil(contentWidth * domainSpanBp / innerWidth));
}
