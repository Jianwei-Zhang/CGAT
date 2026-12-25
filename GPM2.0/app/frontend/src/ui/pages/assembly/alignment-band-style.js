import { formatIntegerEnUs } from "./number-format.js";

// One absolute scale for Canvas, SVG, drag previews and serialized SVGs.
// Missing evidence is not a measured zero; MAPQ is never a fallback.
// Constant fill alpha reveals overlaps; identity remains encoded by the fixed
// neutral light-gray ramp and opaque outline. Overlap density is not an identity measurement.
const BAND_FILL_ALPHA = 0.62;
const translucent = (color) => color.replace("rgb(", "rgba(").replace(")", `, ${BAND_FILL_ALPHA})`);
const MIN_COLOR_STRENGTH = 0.18;
const MAX_COLOR_STRENGTH = 0.68;
const DARK_MIN_COLOR_STRENGTH = 0.3;
const DARK_MAX_COLOR_STRENGTH = 0.8;
const NEUTRAL_BAND_BASE_RGB = [148, 156, 166];
const DARK_NEUTRAL_BAND_BASE_RGB = [152, 164, 178];
export function readHitIdentityPct(hit) {
  const numeric = (value) => value === null || value === undefined || String(value).trim() === ""
    ? null : Number.isFinite(Number(value)) ? Number(value) : null;
  const explicit = numeric(hit?.identityPct ?? hit?.identity_pct);
  if (explicit !== null) return Math.max(0, Math.min(100, explicit));
  const matches = numeric(hit?.matchLength ?? hit?.match_length ?? hit?.matches);
  const length = numeric(hit?.blockLength ?? hit?.block_length ?? hit?.alignLength ?? hit?.align_length);
  return matches !== null && matches >= 0 && length !== null && length > 0
    ? Math.max(0, Math.min(100, matches * 100 / length)) : null;
}

function resolveBandBaseRgb(_tone, { dark = false } = {}) {
  return dark ? DARK_NEUTRAL_BAND_BASE_RGB : NEUTRAL_BAND_BASE_RGB;
}

export function resolveAlignmentBandStyle(tone, identityPct) {
  const identity = readHitIdentityPct({ identityPct });
  if (identity === null) return { fill: translucent("rgb(222, 224, 227)"), stroke: "rgb(194, 198, 204)" };
  const base = resolveBandBaseRgb(tone, { dark: false });
  const strength = MIN_COLOR_STRENGTH + (MAX_COLOR_STRENGTH - MIN_COLOR_STRENGTH)
    * Math.max(0, Math.min(1, (identity - 80) / 20));
  const blend = (amount) => `rgb(${base.map((channel) => Math.round(255 + (channel - 255) * amount)).join(", ")})`;
  return { fill: translucent(blend(strength)), stroke: blend(Math.min(1, strength + 0.1)) };
}

export function resolveDarkAlignmentBandStyle(tone, identityPct) {
  const identity = readHitIdentityPct({ identityPct });
  // Unknown identity is a neutral slate wash, never a fabricated strength.
  if (identity === null) return { fill: translucent("rgb(38, 50, 66)"), stroke: "rgb(56, 72, 92)" };
  const canvas = [23, 33, 46];
  const base = resolveBandBaseRgb(tone, { dark: true });
  const strength = DARK_MIN_COLOR_STRENGTH
    + (DARK_MAX_COLOR_STRENGTH - DARK_MIN_COLOR_STRENGTH)
    * Math.max(0, Math.min(1, (identity - 80) / 20));
  const blend = (amount) => `rgb(${base
    .map((channel, index) => Math.round(canvas[index] + (channel - canvas[index]) * amount))
    .join(", ")})`;
  return { fill: translucent(blend(strength)), stroke: blend(Math.min(1, strength + 0.12)) };
}

export function sortAlignmentBands(bands) {
  // Sort render records only, never source hits: hit keys and anchors stay stable.
  return [...bands].sort((left, right) =>
    (readHitIdentityPct(left) ?? -1) - (readHitIdentityPct(right) ?? -1));
}

export function alignmentBandProxyStyleAttrs(band, tone = band?.tone) {
  const identity = readHitIdentityPct(band);
  const resolvedTone = String(tone || "primary");
  const { fill, stroke } = resolveAlignmentBandStyle(resolvedTone, identity);
  const dark = resolveDarkAlignmentBandStyle(resolvedTone, identity);
  return `data-track-band-proxy="1" data-band-identity-pct="${identity ?? ""}" data-band-color-tone="${resolvedTone}" style="--alignment-band-fill:${fill};--alignment-band-stroke:${stroke};--alignment-band-dark-fill:${dark.fill};--alignment-band-dark-stroke:${dark.stroke}"`;
}

export function alignmentBandSvgAttrs(band, tone = band?.tone) {
  const identity = readHitIdentityPct(band);
  const resolvedTone = String(tone || "primary");
  const { fill, stroke } = resolveAlignmentBandStyle(resolvedTone, identity);
  const dark = resolveDarkAlignmentBandStyle(resolvedTone, identity);
  // Attributes survive standalone SVG export; variables let Canvas proxies
  // become transparent and drag previews restore exactly the same colors.
  return `data-band-identity-pct="${identity ?? ""}" data-band-color-tone="${resolvedTone}" fill="${fill}" stroke="${stroke}" style="--alignment-band-fill:${fill};--alignment-band-stroke:${stroke};--alignment-band-dark-fill:${dark.fill};--alignment-band-dark-stroke:${dark.stroke}"`;
}

export function alignmentBandTooltipMetrics(hit) {
  const identity = readHitIdentityPct(hit);
  const length = Number(hit?.alignLength ?? hit?.blockLength);
  return `Identity: ${identity === null ? "Unknown" : `${identity.toFixed(2)}%`} | Alignment length: ${Number.isFinite(length) && length > 0 ? `${formatIntegerEnUs(Math.round(length))} bp` : "Unknown"}`;
}

export function renderAlignmentIdentityLegend(labels, escapeAttr) {
  // Single neutral light-gray gradient bar matching the unified collinearity band scale.
  const bar = `<i style="background:linear-gradient(to right, var(--alignment-legend-neutral-low, rgba(236, 237, 239, 0.62)), var(--alignment-legend-neutral-high, rgba(182, 188, 194, 0.62)))"></i>`;
  const hint = labels?.identityLegendHint || "Fixed, softened 80–100% Identity color scale; ≤80% uses the low endpoint. Transparent fills reveal overlaps; overlapping color is not higher Identity. Hover for the exact value.";
  return `<div class="alignment-identity-legend" data-app-tooltip="${escapeAttr(hint)}" aria-label="${escapeAttr(hint)}">
    <span>Identity</span><span>≤80%</span><span class="alignment-identity-scale" aria-hidden="true">
      ${bar}
    </span><span>100%</span>
  </div>`;
}
