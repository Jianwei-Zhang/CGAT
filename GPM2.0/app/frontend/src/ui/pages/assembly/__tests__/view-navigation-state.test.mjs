import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import {
  buildViewNavTicks,
  clampViewRange,
  formatViewNavTickLabel,
  formatViewSpan,
  moveViewRange,
  parseViewSpan,
  readViewNavigationGeometry,
  resolveViewNavSpanPlacement,
  zoomViewRange,
} from "../view-navigation-state.js";
import { resolveTrackPrefs, resolveTrackInnerWidthFromScale, resolveTickBpFromScale, MAX_TRACK_RENDER_PX } from "../track-prefs.js";
import { renderViewNavigation, renderViewTickControl } from "../view-navigation-ui.js";
import { buildMainTrackViewportKey } from "../scroll-position-state.js";
const domain = { start: -100, end: 900, viewportWidth: 1000 };

test("range clamping respects signed local domains and keeps span at the right edge", () => {
  assert.deepEqual(clampViewRange({ start: 850, span: 200 }, domain), { start: 700, span: 200 });
  assert.deepEqual(clampViewRange({ start: -150, span: 200 }, domain), { start: -100, span: 200 });
  assert.deepEqual(clampViewRange({ start: 10, span: 1500 }, domain), { start: -100, span: 1000 });
  assert.equal(clampViewRange({ start: 0, span: 1 }, { start: 5, end: 5 }), null);
});
test("zoom preserves the cursor genomic point rather than the left edge", () => {
  const current = { start: 100, span: 400 };
  const next = zoomViewRange(current, domain, .5, .25);
  assert.deepEqual(next, { start: 150, span: 200 });
  assert.equal(next.start + next.span * .25, current.start + current.span * .25);
  assert.deepEqual(zoomViewRange(current, domain, .5), { start: 200, span: 200 });
});
test("half-window moves clamp without changing the window span", () => {
  const range = { start: 600, span: 200 };
  assert.deepEqual(moveViewRange(range, domain, range.span / 2), { start: 700, span: 200 });
  assert.deepEqual(moveViewRange({ start: 700, span: 200 }, domain, 100), { start: 700, span: 200 });
  assert.deepEqual(moveViewRange({ start: -50, span: 200 }, domain, -100), { start: -100, span: 200 });
});
test("extreme zoom has a finite render bound", () => {
  const large = { start: 0, end: 1e9, viewportWidth: 1200 };
  const range = zoomViewRange({ start: 0, span: 1e9 }, large, 1e-12);
  assert.ok(range.span >= 1e9 * 1200 / MAX_TRACK_RENDER_PX);
  assert.equal(resolveTrackInnerWidthFromScale({ domainSpanBp: 1e9, visibleSpanBp: 1, baseViewportPx: 1200 }), MAX_TRACK_RENDER_PX);
});
test("span input validates explicit genomic units and meaningful decimals", () => {
  assert.equal(parseViewSpan("2.5", "Mb"), 2_500_000);
  assert.equal(parseViewSpan(".001", "kb"), 1);
  assert.equal(parseViewSpan(" 25 ", "kb"), 25_000);
  for (const invalid of ["", "0", "-1", "Infinity", "NaN", "1e3", "0x10", "abc", "9007199254740992"]) assert.equal(parseViewSpan(invalid, "Mb"), null, invalid);
  assert.equal(parseViewSpan("2", "pixels"), null);
});

test("window display uses compact automatic units and promotes rounded unit boundaries", () => {
  for (const [bp, value, unit] of [
    [1, "1", "bp"],
    [999, "999", "bp"],
    [1000, "1", "kb"],
    [2500, "2.5", "kb"],
    [123456, "123.46", "kb"],
    [999994, "999.99", "kb"],
    [999999, "1", "Mb"],
    [1_000_000, "1", "Mb"],
    [64_054_887, "64.05", "Mb"],
    [999_999_999, "1", "Gb"],
    [123_456_789_012, "123.46", "Gb"],
    [1e12, "1", "Tb"],
    [1e15, "1", "Pb"],
    [Number.MAX_SAFE_INTEGER, "9.01", "Pb"],
  ]) {
    const formatted = formatViewSpan(bp);
    assert.deepEqual(formatted, { value, unit }, String(bp));
    assert.match(formatted.value, /^\d{1,3}(?:\.\d{1,2})?$/);
  }
});
test("viewport geometry includes viewbox origin and native scroll position", () => {
  const geometry = readViewNavigationGeometry({ scrollWidth: 3000, scrollLeft: 400 }, { windowStartBp: 100, viewboxMinX: -100, innerWidth: 2000, domainSpanBp: 4000, viewportWidth: 1000 });
  assert.deepEqual(geometry.domain, { start: -100, end: 5900, viewportWidth: 1000 });
  assert.deepEqual(geometry.range, { start: 700, span: 2000 });
  assert.equal(readViewNavigationGeometry(null, null), null);
  assert.equal(readViewNavigationGeometry({ dataset: { viewNavigationContent: "0" }, scrollWidth: 3000, scrollLeft: 400 }, { windowStartBp: 100, viewboxMinX: -100, innerWidth: 2000, domainSpanBp: 4000, viewportWidth: 1000 }), null);
});
test("legacy scale migrates once and ticks cannot change the new span", () => {
  const legacy = resolveTrackPrefs({ minTickUnitKb: 500, maxTickCount: 15 });
  assert.equal(legacy.visibleSpanBp, 7_500_000);
  const manual = resolveTrackPrefs({ ...legacy, tickMode: "manual", tickIntervalBp: 250_000, minTickUnitKb: 1 });
  assert.equal(manual.visibleSpanBp, legacy.visibleSpanBp);
  const auto = resolveTrackPrefs({ ...manual, tickMode: "auto" });
  assert.equal(auto.visibleSpanBp, legacy.visibleSpanBp);
  const options = { domainSpanBp: 30_000_000, baseViewportPx: 1000 };
  assert.equal(resolveTrackInnerWidthFromScale({ ...legacy, ...options }), resolveTrackInnerWidthFromScale({ ...manual, ...options }));
  assert.equal(manual.tickMode, "auto");
  assert.equal(resolveTickBpFromScale({ ...manual, ...options }), 1_000_000);
  assert.equal(resolveTickBpFromScale({ ...auto, ...options }), 1_000_000);
});
test("short content fits the viewport regardless of requested legacy/new span", () => {
  assert.equal(resolveTrackInnerWidthFromScale({ domainSpanBp: 1200, visibleSpanBp: 1e8, baseViewportPx: 600 }), 600);
});
test("ruler-only preferences do not invalidate main viewport scroll identity", () => {
  const state = { session: { projectId: 1 }, assembly: { selectedChrName: "Chr1", trackView: resolveTrackPrefs({ visibleSpanBp: 1e6 }) } };
  const next = structuredClone(state); next.assembly.trackView.tickIntervalBp = 10; next.assembly.trackView.tickMode = "manual";
  assert.equal(buildMainTrackViewportKey(next), buildMainTrackViewportKey(state));
});
test("localized navigation places the read-only span label and ticks inside the overview axis before Full range", () => {
  const zh = renderViewNavigation("primary", "zh"), en = renderViewNavigation("subview", "en");
  for (const action of ["left", "right", "fit"]) assert.match(zh, new RegExp(`data-view-nav-action="${action}"`));
  assert.match(zh, /左移半屏/); assert.match(en, /Move right half a window/);
  assert.ok(zh.indexOf('data-view-nav-action="left"') < zh.indexOf("data-view-nav-axis"));
  assert.ok(zh.indexOf('data-view-nav-action="right"') < zh.indexOf("data-view-nav-axis"));
  assert.ok(zh.indexOf("data-view-nav-axis") < zh.indexOf("data-view-nav-ticks"));
  assert.ok(zh.indexOf("data-view-nav-ticks") < zh.indexOf("data-view-nav-window"));
  assert.ok(zh.indexOf("data-view-nav-window") < zh.indexOf("data-view-nav-span"));
  assert.ok(zh.indexOf("data-view-nav-span") < zh.indexOf('data-view-nav-action="fit"'));
  assert.doesNotMatch(zh, /toggle-mode|role="switch"|aria-checked|view-nav-mode/);
  assert.match(zh, /aria-description="[^"\n]*Ctrl \/ ⌘/);
  assert.doesNotMatch(zh, /data-view-nav-action="(?:mouse|hand)"|aria-pressed/);
  assert.doesNotMatch(zh, /窗口：/); assert.doesNotMatch(en, /Window:/);
  assert.match(zh, />全览<\/button>/); assert.match(en, /Full range/);
  assert.match(en, /data-view-nav-grip aria-hidden="true" hidden/);
  assert.match(en, /<span class="view-nav-window-label" data-view-nav-span/); assert.match(en, /role="slider"/);
  assert.doesNotMatch(zh, /<input|<select|data-view-nav-unit|data-view-nav-action="(?:minus|plus)"|跨度|适应全部/);
  assert.doesNotMatch(zh, /Space|最小刻度|最多可展示数/);
});

test("overview axis ticks format genomic units cleanly and suppress overlapping interior labels", () => {
  assert.equal(formatViewNavTickLabel(0), "0");
  assert.equal(formatViewNavTickLabel(500), "500");
  assert.equal(formatViewNavTickLabel(12_500), "12.5k");
  assert.equal(formatViewNavTickLabel(45_000_000), "45M");
  assert.equal(formatViewNavTickLabel(-2_500_000), "-2.5M");

  const ticks = buildViewNavTicks({ start: 0, end: 45_000_000 }, 500);
  assert.ok(ticks.length >= 4);
  assert.equal(ticks[0].anchor, "start");
  assert.equal(ticks[0].label, "0");
  assert.equal(ticks[ticks.length - 1].anchor, "end");
  assert.equal(ticks[ticks.length - 1].label, "45M");
  assert.ok(ticks.some((tick) => tick.anchor === "middle" && tick.showLabel));
  assert.deepEqual(buildViewNavTicks({ start: 0, end: 0 }, 500), []);
});

test("window span placement prefers inside bar, falls back to right, and flips to left near right edge", () => {
  const inside = resolveViewNavSpanPlacement({
    axisWidth: 500, windowLeftPx: 100, windowWidthPx: 200, labelWidthPx: 54, compact: false,
  });
  assert.equal(inside.placement, "inside");
  assert.equal(inside.leftPx, 200);
  assert.equal(inside.rightPx, null);

  const outsideRight = resolveViewNavSpanPlacement({
    axisWidth: 500, windowLeftPx: 100, windowWidthPx: 20, labelWidthPx: 54, compact: true,
  });
  assert.equal(outsideRight.placement, "outside-right");
  assert.equal(outsideRight.leftPx, 125);
  assert.equal(outsideRight.rightPx, null);

  const outsideLeftAtRightEdge = resolveViewNavSpanPlacement({
    axisWidth: 500, windowLeftPx: 480, windowWidthPx: 20, labelWidthPx: 54, compact: true,
  });
  assert.equal(outsideLeftAtRightEdge.placement, "outside-left");
  assert.equal(outsideLeftAtRightEdge.leftPx, null);
  assert.equal(outsideLeftAtRightEdge.rightPx, 25);

  const outsideLeftNearRightEdge = resolveViewNavSpanPlacement({
    axisWidth: 500, windowLeftPx: 445, windowWidthPx: 20, labelWidthPx: 54, compact: true,
  });
  assert.equal(outsideLeftNearRightEdge.placement, "outside-left");
  assert.equal(outsideLeftNearRightEdge.leftPx, null);
  assert.equal(outsideLeftNearRightEdge.rightPx, 60);
});
test("tick settings stay hidden in all assembly views and locales, including legacy manual preferences", () => {
  for (const viewKey of ["trackView", "subviewTrackView", "finalPathTrackView"]) {
    for (const locale of ["zh", "en"]) {
      for (const prefs of [{}, { tickMode: "manual", tickIntervalBp: 250_000 }]) {
        assert.equal(renderViewTickControl(prefs, locale, viewKey), "");
      }
    }
  }
});

for (const role of ["primary", "subview"]) {
  for (const locale of ["zh", "en"]) {
    test(`${role} ${locale} navigation has no interaction switch and explains modified box selection`, () => {
      const html = renderViewNavigation(role, locale);
      assert.doesNotMatch(html, /toggle-mode|role="switch"|aria-checked|view-nav-mode/);
      assert.match(html, /aria-description="[^"\n]*Ctrl \/ ⌘/);
      assert.doesNotMatch(html, /手形模式|鼠标模式|hand mode|mouse mode/i);
    });
  }
}

test("gesture cursor belongs to the stable capture host and overrides descendant cursors", () => {
  const css = readFileSync(new URL("../../../../styles/assembly.css", import.meta.url), "utf8");
  assert.match(css, /\[data-view-navigation-gesture="pan"\],\s*\[data-view-navigation-gesture="window"\]\s*\{\s*cursor: grabbing !important;/);
  assert.match(css, /\[data-view-navigation-gesture="left"\],\s*\[data-view-navigation-gesture="right"\]\s*\{\s*cursor: ew-resize !important;/);
  assert.match(css, /\[data-view-navigation-gesture\] \*\s*\{\s*cursor: inherit !important;/);
});

test("plot cursors are unified without applying a hand cursor to the entire card", () => {
  const css = readFileSync(new URL("../../../../styles/assembly.css", import.meta.url), "utf8");
  assert.match(css, /\.assembly-track-scroll:is\(\[data-track-role="primary"\], \[data-track-role="subview"\]\) \{ cursor: grab; touch-action: none; \}/);
  assert.match(css, /\.assembly-track-scroll\.is-track-box-selecting[\s\S]*?cursor: crosshair;/);
  assert.doesNotMatch(css, /view-interaction-mode|view-nav-mode/);
  assert.doesNotMatch(css, /\.assembly-view-card[^{}]*\{[^{}]*cursor:/);
});
