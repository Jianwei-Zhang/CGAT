import test from "node:test";
import assert from "node:assert/strict";
import {
  MIN_TICK_UNIT_KB_OPTIONS,
  normalizeNonNegativeInt,
  normalizePositiveInt,
  normalizeTrackPrefInputValue,
  resolveTrackPrefs,
  resolveTickBpFromScale,
} from "../track-prefs.js";
import { rememberChromosomeView, restoreChromosomeView } from "../chromosome-view-state.js";

test("manual track inputs accept only safe decimal integers within the field range", () => {
  for (const field of ["minTickUnitKb", "maxTickCount", "alignmentLength", "supportDsCtgLen", "primaryDsCtgLen", "minIdentityPct"]) {
    for (const invalid of ["", " ", " 1", "1 ", "-1", "+1", "1.5", "1e2", "0x10", "12bp", "１２", "9007199254740992"]) {
      assert.equal(normalizeTrackPrefInputValue(field, invalid), null, `${field}: ${invalid}`);
    }
    assert.equal(normalizeTrackPrefInputValue(field, "0012"), 12);
    assert.equal(normalizeTrackPrefInputValue(field, "0"), ["supportDsCtgLen", "primaryDsCtgLen", "minIdentityPct"].includes(field) ? 0 : null);
  }
  assert.equal(normalizeTrackPrefInputValue("minIdentityPct", "100"), 100);
  assert.equal(normalizeTrackPrefInputValue("minIdentityPct", "101"), null);
  assert.equal(normalizeTrackPrefInputValue("alignmentLength", String(Number.MAX_SAFE_INTEGER)), Number.MAX_SAFE_INTEGER);
});

test("resolveTrackPrefs returns v1 discrete defaults", () => {
  assert.deepEqual(resolveTrackPrefs({}), {
    visibleSpanBp: 100_000_000,
    tickMode: "auto",
    tickIntervalBp: 10_000_000,
    showTelomeres: true,
    showCentromeres: true,
    supportDsCtgLen: 0,
    supportDsCtgLenBp: 0,
    primaryDsCtgLen: 0,
    primaryDsCtgLenBp: 0,
    minTickUnitKb: 10000,
    minTickKb: 10000,
    maxTickCount: 10,
    viewSpanKb: 500,
    pixelUnit: 10000,
    tickLength: 10000,
    tickBp: 10000,
    alignmentLength: 10000,
    block_length: 10000,
    minIdentityPct: 0,
  });
});

test("min tick unit options include the fixed 100000 kb scale", () => {
  assert.ok(MIN_TICK_UNIT_KB_OPTIONS.includes(100000));
});

test("resolveTrackPrefs snaps legacy pixelUnit to the nearest v1 option", () => {
  assert.equal(resolveTrackPrefs({ pixelUnit: 7499 }).viewSpanKb, 5000);
  assert.equal(resolveTrackPrefs({ pixelUnit: 2600 }).viewSpanKb, 500);
});

test("resolveTrackPrefs keeps positive integers for new v1 track fields", () => {
  assert.deepEqual(
    resolveTrackPrefs({
      viewSpanKb: 1234,
      tickLength: 75000,
      alignmentLength: 6500,
    }),
    {
      supportDsCtgLen: 0,
      supportDsCtgLenBp: 0,
      primaryDsCtgLen: 0,
      primaryDsCtgLenBp: 0,
      minTickUnitKb: 10000,
      minTickKb: 10000,
      maxTickCount: 10,
      viewSpanKb: 500,
      pixelUnit: 10000,
      tickLength: 100000,
      tickBp: 100000,
      alignmentLength: 6500,
      block_length: 6500,
      visibleSpanBp: 100_000_000,
    tickMode: "auto",
    tickIntervalBp: 10_000_000,
    showTelomeres: true,
      showCentromeres: true,
      minIdentityPct: 0,
    },
  );
});

test("normalizePositiveInt clamps finite positive decimals to at least 1", () => {
  assert.equal(normalizePositiveInt(0.5), 1);
});

test("normalizeNonNegativeInt accepts zero and non-negative decimals", () => {
  assert.equal(normalizeNonNegativeInt(0), 0);
  assert.equal(normalizeNonNegativeInt(12.8), 12);
  assert.equal(normalizeNonNegativeInt(-1), null);
});

test("resolveTrackPrefs keeps free positive integer input for tick scale controls", () => {
  const prefs = resolveTrackPrefs({
    minTickUnitKb: 740,
    maxTickCount: 18,
  });
  assert.equal(prefs.minTickUnitKb, 740);
  assert.equal(prefs.maxTickCount, 18);
});

test("resolveTrackPrefs falls back to defaults for invalid and non-positive values", () => {
  assert.deepEqual(
    resolveTrackPrefs({
      minTickUnitKb: 0,
      maxTickCount: Number.NaN,
      viewSpanKb: 0,
      pixelUnit: Number.NaN,
      tickLength: -3,
      alignmentLength: Number.NaN,
    }),
    {
      supportDsCtgLen: 0,
      supportDsCtgLenBp: 0,
      primaryDsCtgLen: 0,
      primaryDsCtgLenBp: 0,
      minTickUnitKb: 10000,
      minTickKb: 10000,
      maxTickCount: 10,
      viewSpanKb: 500,
      pixelUnit: 10000,
      tickLength: 10000,
      tickBp: 10000,
      alignmentLength: 10000,
      block_length: 10000,
      visibleSpanBp: 100_000_000,
    tickMode: "auto",
    tickIntervalBp: 10_000_000,
    showTelomeres: true,
      showCentromeres: true,
      minIdentityPct: 0,
    },
  );
});

test("resolveTrackPrefs keeps identity percent within 0..100 and ignores legacy MAPQ", () => {
  assert.equal(resolveTrackPrefs({ minIdentityPct: 0 }).minIdentityPct, 0);
  assert.equal(resolveTrackPrefs({ minIdentityPct: 95 }).minIdentityPct, 95);
  assert.equal(resolveTrackPrefs({ minIdentityPct: 97 }).minIdentityPct, 97);
  assert.equal(resolveTrackPrefs({ minIdentityPct: 101 }).minIdentityPct, 100);
  assert.equal(resolveTrackPrefs({ minIdentityPct: -5 }).minIdentityPct, 0);
  assert.equal(resolveTrackPrefs({ mapq: 77 }).minIdentityPct, 0);
});

test("resolveTrackPrefs keeps free non-negative support ds ctg length input with default 0", () => {
  assert.equal(resolveTrackPrefs({ supportDsCtgLen: 0 }).supportDsCtgLen, 0);
  assert.equal(resolveTrackPrefs({ supportDsCtgLen: 12345 }).supportDsCtgLen, 12345);
  assert.equal(resolveTrackPrefs({ supportDsCtgLen: -1 }).supportDsCtgLen, 0);
  assert.equal(resolveTrackPrefs({ primaryDsCtgLen: 0 }).primaryDsCtgLen, 0);
  assert.equal(resolveTrackPrefs({ primaryDsCtgLen: 23456 }).primaryDsCtgLen, 23456);
  assert.equal(resolveTrackPrefs({ primaryDsCtgLen: -1 }).primaryDsCtgLen, 0);
  assert.equal(resolveTrackPrefs({ primaryTrackDatasetId: 33 }).primaryTrackDatasetId, 33);
  assert.equal(Object.hasOwn(resolveTrackPrefs({}), "primaryTrackDatasetId"), false);
});

test("resolveTrackPrefs overrides persisted manual tick mode without changing viewport or filters", () => {
  const prefs = resolveTrackPrefs({
    tickMode: "manual",
    tickIntervalBp: 250_000,
    visibleSpanBp: 7_500_000,
    alignmentLength: 6500,
    minIdentityPct: 90,
  });
  assert.equal(prefs.tickMode, "auto");
  assert.equal(prefs.visibleSpanBp, 7_500_000);
  assert.equal(prefs.alignmentLength, 6500);
  assert.equal(prefs.minIdentityPct, 90);
  assert.equal(resolveTrackPrefs(prefs).tickMode, "auto");
});

test("automatic spacing follows viewing range and viewport width rather than saved manual interval", () => {
  const prefs = resolveTrackPrefs({ tickMode: "manual", tickIntervalBp: 1 });
  const scale = { ...prefs, domainSpanBp: 100_000_000, visibleSpanBp: 1_000_000, baseViewportPx: 1200 };
  assert.equal(resolveTickBpFromScale(scale), 100_000);
  assert.equal(resolveTickBpFromScale({ ...scale, visibleSpanBp: 10_000_000 }), 1_000_000);
  assert.equal(resolveTickBpFromScale({ ...scale, baseViewportPx: 600 }), 200_000);
});

test("resolveTrackPrefs and chromosome view strip legacy showReference overrides so Ref stays always on", () => {
  assert.equal(Object.hasOwn(resolveTrackPrefs({}), "showReference"), false);
  assert.equal(Object.hasOwn(resolveTrackPrefs({ showReference: true }), "showReference"), false);
  assert.equal(Object.hasOwn(resolveTrackPrefs({ showReference: false }), "showReference"), false);

  let state = {
    session: { workspacePath: "/ws", projectId: 7 },
    assembly: { selectedChrName: "Chr01", loading: false, trackView: { alignmentLength: 10000, showReference: false } },
  };
  const store = {
    getState: () => state,
    setState: (patch) => { state = { ...state, ...patch }; },
  };
  rememberChromosomeView(store, state);

  state = {
    ...state,
    assembly: { ...state.assembly, selectedChrName: "Chr02", trackView: { alignmentLength: 10000, showReference: false } },
  };
  rememberChromosomeView(store, state);
  const restoredChr1 = restoreChromosomeView(store, "Chr01", state);
  assert.equal(Object.hasOwn(restoredChr1.trackView, "showReference"), false);
});

test("restoring a chromosome keeps the live Final Path filters, not the older snapshot", () => {
  const store = {};
  const session = { workspacePath: "/ws", projectId: 7 };
  rememberChromosomeView(store, { session, assembly: {
    selectedChrName: "Chr01", trackView: { alignmentLength: 20000 },
    finalPathTrackView: { alignmentLength: 10000, minIdentityPct: 0 },
  } });
  const assembly = {
    selectedChrName: "Chr02", trackView: { alignmentLength: 30000 },
    finalPathTrackView: { alignmentLength: 15001, minIdentityPct: 94 },
  };
  const restored = { ...assembly, ...restoreChromosomeView(store, "Chr01", { session, assembly }) };
  assert.equal(restored.trackView.alignmentLength, 20000);
  assert.deepEqual(restored.finalPathTrackView, { alignmentLength: 15001, minIdentityPct: 94 });
});
