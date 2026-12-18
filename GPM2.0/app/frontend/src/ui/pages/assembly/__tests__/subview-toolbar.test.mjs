import { test, assert, createState, renderAssemblyPage } from "./tabs-semantics-harness.mjs";
import { readFileSync } from "node:fs";
import { createIdentityRenderState } from "./identity-render-fixture.mjs";

const localMarkup = (state) => {
  const html = renderAssemblyPage(state);
  return html.slice(html.indexOf('<article class="subview-selection-panel"'),
    html.indexOf('<article class="card final-path-card"'));
};
const ruleBody = (css, selector) => {
  const start = css.indexOf(`\n${selector} {`);
  assert.ok(start >= 0, `missing CSS rule: ${selector}`);
  return css.slice(css.indexOf("{", start) + 1, css.indexOf("}", start));
};
const sharedCss = readFileSync(new URL("../../../../styles/assembly.css", import.meta.url), "utf8");
const headerSelector = ".assembly-track-panel-head[data-main-view-header],\n.subview-panel-head";
const toolbarSelector = ".assembly-track-inline-controls[data-main-track-toolbar],\n.assembly-track-inline-controls[data-subview-toolbar],\n.subview-window .assembly-track-inline-controls[data-subview-toolbar]";
const groupCss = readFileSync(new URL("../../../../styles/assembly-toolbar.css", import.meta.url), "utf8");
const css = readFileSync(new URL("../../../../styles/subview.css", import.meta.url), "utf8");

for (const mode of ["2-contig", "track-pair", "composition"]) {
  for (const locale of ["zh", "en"]) {
    test(`${mode} ${locale} places exactly one set of controls in the shared toolbar`, () => {
      const state = createIdentityRenderState(mode);
      state.locale = locale;
      if (mode === "2-contig") Object.assign(state.assembly.subview, {
        selectedAContigId: 30, selectedARole: "support", selectedBContigId: 2, selectedBRole: "primary",
      });
      if (mode === "track-pair") state.assembly.subview.selectedTrackSelections = [
        { role: "support", source: "mother", datasetId: 22 }, { role: "primary" },
      ];
      const html = localMarkup(state);
      const sceneStart = html.indexOf('<article class="assembly-track-panel subview-alignment-card"');
      assert.ok(sceneStart > 0);
      const toolbar = html.slice(0, sceneStart);
      const scene = html.slice(sceneStart);
      for (const field of ["subview-track-alignment-length", "subview-track-identity-pct"]) {
        assert.equal(html.match(new RegExp(`id="${field}"`, "g"))?.length, 1);
        assert.ok(toolbar.includes(`id="${field}"`));
        assert.ok(!scene.includes(`id="${field}"`));
      }
      assert.match(toolbar, /class="subview-panel-head">\s*<h4 class="assembly-view-title">[^<]+<\/h4>\s*<div class="subview-header-tools">[\s\S]*?<\/div>\s*<div class="subview-panel-title-row assembly-track-inline-controls subview-track-inline-controls" data-subview-toolbar/);
      assert.equal(toolbar.match(/data-subview-toolbar/g)?.length, 1);
      assert.match(toolbar, /data-subview-tools-toggle="1"/);
      assert.match(toolbar, /class="subview-candidate-row"/);
      assert.match(toolbar, /data-subview-action="history-rollback"/);
      assert.match(toolbar, /data-subview-action="history-reset"/);
      assert.doesNotMatch(scene, /assembly-track-panel-head|subview-track-inline-controls| vs /);
      assert.match(scene, /subview-track-layout/);
      assert.doesNotMatch(html, /subview-empty-guide/);
      assert.match(toolbar, /<button type="button" class="button ghost tiny subview-panel-help"[^>]*data-app-tooltip="[^"]+"[^>]*>\?<\/button>/);
      assert.ok(toolbar.includes(`aria-label="${locale === "zh" ? "局部视图操作说明" : "Local View instructions"}"`));
      assert.doesNotMatch(toolbar, /<details class="subview-panel-help"|subview-panel-guide/);
      const help = toolbar.match(/<button[^>]*class="button ghost tiny subview-panel-help"[^>]*>/)?.[0];
      assert.doesNotMatch(help, /aria-expanded|aria-controls|data-subview-action/);
      if (mode === "composition") assert.match(toolbar, /data-subview-action="clear-composition"/);
      else assert.equal(toolbar.match(/class="subview-candidate-remove"/g)?.length, 2);
    });
  }
}

for (const locale of ["zh", "en"]) {
  test(`empty ${locale} view keeps only guidance and its blank window entry`, () => {
    const state = createState(); state.locale = locale;
    const html = localMarkup(state);
    assert.match(html, /subview-empty-guide/);
    assert.match(html, /class="subview-new-blank" data-local-view-action="new-blank"/);
    assert.doesNotMatch(html, /data-subview-toolbar|subview-panel-title-row|assembly-view-title/);
    assert.doesNotMatch(html, /subview-track-inline-controls|subview-track-alignment-length/);
  });
}

for (const evidence of [
  { status: "loading" },
  { status: "error", error: "Pairwise evidence failed" },
  { status: "loaded", hits: [] },
  { status: "loaded", coverage: [{ status: "missing" }] },
]) {
  test(`composition preserves ${evidence.status} evidence feedback outside the control row`, () => {
    const state = createIdentityRenderState("composition");
    state.assembly.subview.pairwiseEvidence = evidence;
    const html = localMarkup(state);
    const status = html.match(/<div class="subview-evidence-status" role="status">[\s\S]*?<\/div>/)?.[0];
    assert.ok(status);
    assert.doesNotMatch(status, /subview-track-inline-controls|subview-track-alignment-length/);
    assert.ok(html.indexOf('id="subview-track-alignment-length"') < html.indexOf(status));
  });
}

test("both headers keep titles reachable while fields flow across logical group boundaries", () => {
  assert.match(ruleBody(sharedCss, headerSelector), /flex-wrap:\s*nowrap[\s\S]*align-items:\s*flex-start/);
  assert.match(ruleBody(css, ".subview-panel-title-row > .subview-candidate-row"), /flex:\s*0 1 240px[\s\S]*min-width:\s*0/);
  assert.match(ruleBody(css, ".subview-candidate-row"), /min-width:\s*0[\s\S]*flex-wrap:\s*nowrap/);
  assert.match(ruleBody(css, ".subview-candidate-badge"), /flex:\s*0 1 auto[\s\S]*min-width:\s*0/);
  assert.match(ruleBody(css, ".subview-candidate-name"), /text-overflow:\s*ellipsis/);
  assert.match(ruleBody(css, ".subview-candidate-remove"), /flex:\s*0 0 26px/);
  assert.match(ruleBody(groupCss, toolbarSelector), /display:\s*flex[\s\S]*flex-wrap:\s*wrap[\s\S]*flex:\s*1 1 0[\s\S]*min-width:\s*0[\s\S]*container-type:\s*inline-size[\s\S]*overflow:\s*visible/);
  assert.match(ruleBody(css, ".subview-track-inline-controls .assembly-track-inline-field"), /flex:\s*0 0 auto/);
  assert.doesNotMatch(css, /@media \(max-width: 700px\)|\.subview-track-inline-controls\s*\{/);
  assert.doesNotMatch(css, /@media \(max-width: 520px\)/);
  assert.doesNotMatch(css, /width: calc\(50% - 6px\)/);
});

test("help is a compact tooltip-only control with keyboard focus styling", () => {
  assert.match(ruleBody(css, ".subview-panel-help"), /width:\s*26px/);
  assert.match(ruleBody(css, ".subview-panel-help"), /height:\s*26px/);
  assert.match(ruleBody(css, ".subview-panel-help:focus-visible"), /outline:\s*2px solid/);
  assert.doesNotMatch(css, /\.subview-panel-guide|\.subview-panel-help > summary/);
});

test("empty guidance shrinks inline without forcing another toolbar row", () => {
  const hint = ruleBody(css, ".subview-empty-guide");
  assert.match(ruleBody(css, ".subview-panel-title-row > .subview-empty-guide"), /flex:\s*1 1 0/);
  assert.match(hint, /flex:\s*1 1 0/);
  assert.match(hint, /min-width:\s*0/);
  assert.match(hint, /white-space:\s*nowrap/);
  assert.match(hint, /text-overflow:\s*ellipsis/);
});

test("Local View title, Tools and inline guide use the same first-row height and vertical center", () => {
  const title = ruleBody(css, ".subview-panel-head > .assembly-view-title");
  assert.match(title, /display:\s*flex[\s\S]*align-items:\s*center[\s\S]*min-height:\s*2\.1429rem/);
  assert.match(ruleBody(css, ".subview-panel-title-row > .subview-empty-guide"), /line-height:\s*2\.1429rem/);
  assert.match(groupCss, /--toolbar-group-size: 32px;/);
  assert.match(groupCss, /--toolbar-control-size: 26px;/);
  assert.match(groupCss, /display: inline-flex;[\s\S]*align-items: center;[\s\S]*padding: 3px 6px;/);
  assert.match(groupCss, /height: var\(--toolbar-control-size\);/);
  assert.match(groupCss, /\.subview-header-tools \.button,[\s\S]*height: 26px; min-height: 26px;/);
});


test("window taskbar stays below floating windows and has a compact single-row footprint", () => {
  const taskbar = ruleBody(css, ".subview-taskbar");
  assert.match(taskbar, /z-index:\s*0/);
  assert.match(taskbar, /gap:\s*4px/); assert.match(taskbar, /padding:\s*2px 0/);
  assert.match(taskbar, /overflow-x:\s*auto/);
  assert.match(ruleBody(css, ".subview-task"), /height:\s*26px/);
  assert.match(ruleBody(css, ".subview-task"), /max-width:\s*220px/);
  assert.match(ruleBody(css, ".subview-window:not(.is-floating)"), /z-index:\s*0/);
  assert.match(ruleBody(css, ".subview-window.is-floating"), /z-index:\s*var\(--local-z, 1\)/);
});

test("merged window chrome gives controls a compact row without scrolling the whole toolbar", () => {
  assert.match(ruleBody(css, ".subview-window .subview-panel-head.subview-window-header"), /min-height:\s*34px/);
  assert.match(ruleBody(css, ".subview-window [data-subview-toolbar]"), /overflow:\s*visible/);
  assert.match(ruleBody(css, ".subview-window [data-subview-toolbar] > *"), /height:\s*26px/);
  assert.match(ruleBody(css, ".subview-window-actions"), /flex:\s*0 0 auto/);
  assert.match(ruleBody(css, ".subview-window-heading strong"), /text-overflow:\s*ellipsis/);
  assert.match(ruleBody(css, ".subview-window .subview-selection-panel"), /gap:\s*0/);
});


test("window title consumes only its content and leaves the rest for parameter/history peers", () => {
  assert.match(ruleBody(css, ".subview-window-heading"), /flex:\s*0 1 auto/);
  assert.doesNotMatch(ruleBody(css, ".subview-window-heading"), /flex:[^;]*clamp/);
  assert.match(ruleBody(css, ".subview-window [data-subview-toolbar]"), /justify-content:\s*flex-start/);
  assert.match(ruleBody(css, ".subview-window.is-floating [data-local-view-drag]"), /cursor:\s*move/);
  assert.match(ruleBody(css, ".subview-window-resize"), /display:\s*none/);
  assert.match(ruleBody(css, ".subview-window.is-floating > .subview-window-resize"), /display:\s*block/);
});


test("Local window content uses one outer frame without nested card borders or gutters", () => {
  const selector = ".subview-window .subview-alignment-card,\n.subview-window .subview-alignment-card > .assembly-view-card";
  assert.match(ruleBody(css, selector), /margin:\s*0[\s\S]*padding:\s*0[\s\S]*border:\s*0[\s\S]*border-radius:\s*0/);
  assert.match(ruleBody(css, selector), /box-shadow:\s*none/);
});
