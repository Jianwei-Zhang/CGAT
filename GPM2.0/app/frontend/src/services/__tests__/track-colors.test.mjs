import test from "node:test";
import assert from "node:assert/strict";
import {
  DEFAULT_DENOVO_COLOR_MODE,
  DEFAULT_TRACK_BASE_COLORS,
  DEFAULT_TRACK_COLOR_OVERRIDES,
  DENOVO_DATASET_BASE_COLORS,
  DENOVO_DATASET_CSS_VARS,
  DENOVO_DATASET_SLOT_COUNT,
  TRACK_COLOR_KEYS,
  TRACK_COLOR_PRESETS,
  applyTrackColorVariables,
  buildTrackColorCssVariables,
  deriveAlignmentBandBaseRgb,
  deriveContigRoleColors,
  deriveDenovoDatasetSlotColors,
  detectTrackColorPreset,
  hasCustomTrackColors,
  hexToRgb,
  normalizeDenovoColorMode,
  normalizeHexColor,
  normalizeTrackColors,
  resolveDenovoDatasetBaseColor,
  rgbToHsl,
} from "../track-colors.js";
import { DEFAULT_APP_SETTINGS, setAppSettings, subscribeAppTheme } from "../app-settings.js";
import { getContigPalette } from "../../ui/pages/assembly/contig-colors.js";
import { resolveAlignmentBandStyle, resolveDarkAlignmentBandStyle } from "../../ui/pages/assembly/alignment-band-style.js";

test("normalizeTrackColors validates hex strings and collapses defaults to null", () => {
  assert.deepEqual(normalizeTrackColors(null), DEFAULT_TRACK_COLOR_OVERRIDES);
  assert.deepEqual(normalizeTrackColors({
    primary: "#D2DFEF",
    companion: "  #E69F00 ",
    ref: "invalid",
    selection: "#fff",
    grt: "#009E73",
  }), {
    primary: null,
    companion: "#e69f00",
    ref: null,
    selection: null,
    grt: "#009e73",
  });
  assert.equal(normalizeHexColor("#AbCdEf"), "#abcdef");
  assert.equal(normalizeHexColor("rgb(0,0,0)"), null);
});

test("preset detection matches built-in palettes and reports custom when modified", () => {
  assert.equal(detectTrackColorPreset(DEFAULT_TRACK_COLOR_OVERRIDES), "default");
  assert.equal(hasCustomTrackColors(DEFAULT_TRACK_COLOR_OVERRIDES), false);
  for (const preset of TRACK_COLOR_PRESETS) {
    assert.equal(detectTrackColorPreset(preset.colors), preset.id);
  }
  assert.equal(detectTrackColorPreset({ primary: "#123456" }), "custom");
  assert.equal(hasCustomTrackColors({ primary: "#123456" }), true);
});

test("deriveContigRoleColors generates readable light and dark triplets from any base hex", () => {
  for (const hex of ["#56b4e9", "#1d4ed8", "#facc15", "#111827", "#cbd5e1"]) {
    const light = deriveContigRoleColors(hex, { dark: false });
    assert.equal(light.fill, hex);
    assert.match(light.stroke, /^#[0-9a-f]{6}$/);
    assert.match(light.text, /^#[0-9a-f]{6}$/);
    assert.notEqual(light.fill, light.text);

    const dark = deriveContigRoleColors(hex, { dark: true });
    assert.match(dark.fill, /^#[0-9a-f]{6}$/);
    assert.match(dark.stroke, /^#[0-9a-f]{6}$/);
    assert.match(dark.text, /^#[0-9a-f]{6}$/);
    assert.notEqual(dark.fill, dark.text);
  }
});

test("applyTrackColorVariables sets custom CSS tokens and removes cleared defaults", () => {
  const props = new Map();
  const root = {
    style: {
      setProperty: (k, v) => props.set(k, v),
      removeProperty: (k) => props.delete(k),
    },
  };
  const okabe = TRACK_COLOR_PRESETS.find((item) => item.id === "okabe");
  applyTrackColorVariables(root, okabe.colors, { dark: false });
  assert.equal(props.get("--ctg-primary-fill"), "#56b4e9");
  assert.equal(props.get("--final-path-selection-stroke"), "#cc79a7");
  assert.ok(props.get("--alignment-legend-primary-high")?.startsWith("rgba("));
  assert.ok(props.get("--grt-result-fill")?.startsWith("rgba("));

  // Clearing back to default removes all role overrides so base.css/theme.css govern,
  // while keeping all per-dataset slot CSS variables (--ctg-ds-0..9-*) emitted and in sync.
  applyTrackColorVariables(root, DEFAULT_TRACK_COLOR_OVERRIDES, { dark: false });
  assert.equal(props.size, DENOVO_DATASET_CSS_VARS.length);
  for (const name of DENOVO_DATASET_CSS_VARS) {
    assert.match(props.get(name), /^#[0-9a-f]{6}$/, name);
  }
  assert.equal(props.get("--ctg-primary-fill"), undefined);
  assert.equal(props.get("--ctg-ds-0-fill"), DEFAULT_TRACK_BASE_COLORS.primary);

  const vars = buildTrackColorCssVariables(DEFAULT_TRACK_COLOR_OVERRIDES, { dark: true });
  for (const [name, value] of Object.entries(vars)) {
    if (name.startsWith("--ctg-ds-")) {
      assert.match(value, /^#[0-9a-f]{6}$/, name);
    } else {
      assert.equal(value, null, name);
    }
  }
});

test("denovoColorMode normalization, >10 dataset wraparound, and slot 0 primary sync", () => {
  assert.equal(DEFAULT_DENOVO_COLOR_MODE, "role");
  assert.equal(normalizeDenovoColorMode(undefined), "role");
  assert.equal(normalizeDenovoColorMode("invalid"), "role");
  assert.equal(normalizeDenovoColorMode("perDataset"), "perDataset");
  assert.equal(DENOVO_DATASET_SLOT_COUNT, 10);
  assert.equal(DENOVO_DATASET_BASE_COLORS.length, 10);

  // Slot 0 tracks custom primary override; default matches classic primary fill/stroke/text.
  assert.equal(resolveDenovoDatasetBaseColor(0, DEFAULT_TRACK_COLOR_OVERRIDES), DEFAULT_TRACK_BASE_COLORS.primary);
  assert.equal(resolveDenovoDatasetBaseColor(0, { primary: "#56b4e9" }), "#56b4e9");
  const customVars = buildTrackColorCssVariables({ primary: "#56b4e9" }, { dark: false });
  assert.equal(customVars["--ctg-ds-0-fill"], "#56b4e9");
  assert.equal(customVars["--ctg-ds-0-stroke"], customVars["--ctg-primary-stroke"]);
  assert.equal(customVars["--ctg-ds-0-text"], customVars["--ctg-primary-text"]);

  // Wraparound for slots >= 10 cycles auxiliary slots deterministically without colliding with Slot 0.
  const primaryHex = resolveDenovoDatasetBaseColor(0);
  const seenWrap = new Set();
  for (let slot = 10; slot < 24; slot += 1) {
    const hex = resolveDenovoDatasetBaseColor(slot);
    assert.match(hex, /^#[0-9a-f]{6}$/);
    assert.notEqual(hex, primaryHex);
    assert.equal(hex, resolveDenovoDatasetBaseColor(slot), "deterministic");
    seenWrap.add(hex);
    const light = deriveDenovoDatasetSlotColors(slot, { dark: false });
    const dark = deriveDenovoDatasetSlotColors(slot, { dark: true });
    assert.match(light.fill, /^#[0-9a-f]{6}$/);
    assert.match(light.stroke, /^#[0-9a-f]{6}$/);
    assert.match(light.text, /^#[0-9a-f]{6}$/);
    assert.match(dark.fill, /^#[0-9a-f]{6}$/);
    assert.match(dark.stroke, /^#[0-9a-f]{6}$/);
    assert.match(dark.text, /^#[0-9a-f]{6}$/);
    assert.notEqual(light.fill, dark.fill);
  }
  assert.ok(seenWrap.size >= 9, "wrapped auxiliary slots remain visually distinct");

  // All 10 built-in CVD-safe dataset slots pass WCAG AA (>= 4.5:1) text contrast in both light and dark themes,
  // maintain calm moderate saturation (C* <= 25, HSL S <= 0.52), and stay clearly separated from CVD-safe
  // borderless Tel (#b84323 / #fb923c) and Cen (#0b62a4 / #38bdf8) markers (which themselves stay clearly distinct under CVD).
  const toLinear = (v) => {
    const c = v / 255;
    return c <= 0.03928 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4;
  };
  const fromLinear = (c) => {
    const clamped = Math.max(0, Math.min(1, c));
    return (clamped <= 0.0031308 ? 12.92 * clamped : 1.055 * (clamped ** (1 / 2.4)) - 0.055) * 255;
  };
  const luminance = (hex) => {
    const [r, g, b] = hexToRgb(hex).map(toLinear);
    return 0.2126 * r + 0.7152 * g + 0.0722 * b;
  };
  const ratio = (a, b) => {
    const la = luminance(a);
    const lb = luminance(b);
    return (Math.max(la, lb) + 0.05) / (Math.min(la, lb) + 0.05);
  };
  const cvdMatrices = {
    normal: [[1, 0, 0], [0, 1, 0], [0, 0, 1]],
    deut: [[0.367322, 0.860646, -0.227968], [0.280085, 0.672501, 0.047413], [-0.011820, 0.042940, 0.968881]],
    prot: [[0.152286, 1.052583, -0.204868], [0.114503, 0.786281, 0.099216], [-0.003882, -0.048116, 1.051998]],
    trit: [[1.255528, -0.076749, -0.178779], [-0.078411, 0.930809, 0.147602], [0.004733, 0.691367, 0.303900]],
  };
  const lab = (hex, mode = "normal") => {
    const [lr, lg, lb] = hexToRgb(hex).map(toLinear);
    const m = cvdMatrices[mode];
    const [r, g, b] = [
      toLinear(fromLinear(m[0][0] * lr + m[0][1] * lg + m[0][2] * lb)),
      toLinear(fromLinear(m[1][0] * lr + m[1][1] * lg + m[1][2] * lb)),
      toLinear(fromLinear(m[2][0] * lr + m[2][1] * lg + m[2][2] * lb)),
    ];
    const f = (t) => (t > 0.008856 ? t ** (1 / 3) : 7.787 * t + 16 / 116);
    const x = f((0.4124564 * r + 0.3575761 * g + 0.1804375 * b) / 0.95047);
    const y = f((0.2126729 * r + 0.7151522 * g + 0.0721750 * b) / 1.00000);
    const z = f((0.0193339 * r + 0.1191920 * g + 0.9503041 * b) / 1.08883);
    return [116 * y - 16, 500 * (x - y), 200 * (y - z)];
  };
  const deltaE = (hexA, hexB, mode = "normal") => {
    const a = lab(hexA, mode);
    const b = lab(hexB, mode);
    return Math.hypot(a[0] - b[0], a[1] - b[1], a[2] - b[2]);
  };
  for (const mode of ["normal", "deut", "prot", "trit"]) {
    assert.ok(deltaE("#0b62a4", "#b84323", mode) >= 70, `light Cen vs Tel distinct under ${mode}`);
    assert.ok(deltaE("#38bdf8", "#fb923c", mode) >= 90, `dark Cen vs Tel distinct under ${mode}`);
  }
  for (let slot = 0; slot < DENOVO_DATASET_SLOT_COUNT; slot += 1) {
    const light = deriveDenovoDatasetSlotColors(slot, { dark: false });
    const dark = deriveDenovoDatasetSlotColors(slot, { dark: true });
    assert.ok(ratio(light.fill, light.text) >= 4.5, `slot ${slot} light contrast >= 4.5`);
    assert.ok(ratio(dark.fill, dark.text) >= 4.5, `slot ${slot} dark contrast >= 4.5`);
    const [, sat] = rgbToHsl(...hexToRgb(light.fill));
    const [, labA, labB] = lab(light.fill);
    const chroma = Math.hypot(labA, labB);
    assert.ok(sat <= 0.52, `slot ${slot} HSL saturation ${sat.toFixed(2)} stays calm (<= 0.52)`);
    assert.ok(chroma <= 25, `slot ${slot} CIELAB chroma ${chroma.toFixed(1)} stays calm (<= 25)`);
    if (slot > 0) assert.ok(chroma >= 12, `slot ${slot} CIELAB chroma ${chroma.toFixed(1)} stays distinct (>= 12)`);
    for (const mode of ["normal", "deut", "prot"]) {
      assert.ok(deltaE(light.fill, "#b84323", mode) >= 38, `slot ${slot} light fill clear of Tel (${mode})`);
      assert.ok(deltaE(light.fill, "#0b62a4", mode) >= 38, `slot ${slot} light fill clear of Cen (${mode})`);
      assert.ok(deltaE(dark.fill, "#fb923c", mode) >= 34, `slot ${slot} dark fill clear of Tel (${mode})`);
      assert.ok(deltaE(dark.fill, "#38bdf8", mode) >= 35, `slot ${slot} dark fill clear of Cen (${mode})`);
    }
  }
});

test("custom track colors update publication exports, alignment bands, and notify theme subscribers", () => {
  const originalDocument = globalThis.document;
  const props = new Map();
  const root = {
    dataset: { theme: "dark" },
    style: {
      setProperty: (k, v) => props.set(k, v),
      removeProperty: (k) => props.delete(k),
    },
  };
  let notifications = 0;
  const unsubscribe = subscribeAppTheme(() => { notifications += 1; });
  try {
    globalThis.document = { documentElement: root };
    const defaultBand = resolveAlignmentBandStyle("primary", 95);
    const defaultDarkBand = resolveDarkAlignmentBandStyle("primary", 95);

    setAppSettings({
      ...DEFAULT_APP_SETTINGS,
      theme: "dark",
      trackColors: { ...DEFAULT_TRACK_COLOR_OVERRIDES, primary: "#22c55e", companion: "#f97316" },
    }, { persist: false });

    assert.ok(notifications >= 1);
    // White-canvas export palette reflects custom colors even while UI is in dark mode.
    const exportPalette = getContigPalette();
    assert.equal(exportPalette.primary.fill, "#22c55e");
    assert.equal(exportPalette.companion.fill, "#f97316");
    assert.equal(exportPalette.ref.fill, DEFAULT_TRACK_BASE_COLORS.ref);

    // Collinearity bands stay neutral light gray regardless of dataset track colors.
    assert.deepEqual(resolveAlignmentBandStyle("primary", 95), defaultBand);
    assert.deepEqual(resolveDarkAlignmentBandStyle("primary", 95), defaultDarkBand);
    assert.ok(Array.isArray(deriveAlignmentBandBaseRgb("#22c55e", { dark: false })));
    assert.equal(TRACK_COLOR_KEYS.length, 5);
  } finally {
    unsubscribe();
    setAppSettings(DEFAULT_APP_SETTINGS, { persist: false });
    globalThis.document = originalDocument;
  }
});
