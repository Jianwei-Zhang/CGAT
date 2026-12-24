import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { renderViewNavigation } from "../view-navigation-ui.js";

const assemblyCss = readFileSync(new URL("../../../../styles/assembly.css", import.meta.url), "utf8");
const subviewCss = readFileSync(new URL("../../../../styles/subview.css", import.meta.url), "utf8");
const ruleBody = (css, selector) => {
  const start = css.indexOf(`${selector} {`);
  assert.ok(start >= 0, `missing CSS rule: ${selector}`);
  return css.slice(css.indexOf("{", start) + 1, css.indexOf("}", start));
};

for (const role of ["primary", "subview"]) {
  for (const locale of ["zh", "en"]) {
    test(`${role} ${locale} navigation renders axis ticks and window span label inside the overview axis before fit`, () => {
      const html = renderViewNavigation(role, locale);
      assert.match(html, /data-view-nav-action="fit"/);
      assert.ok(html.indexOf("data-view-nav-ticks") < html.indexOf("data-view-nav-span"));
      assert.ok(html.indexOf("data-view-nav-span") < html.indexOf('data-view-nav-action="fit"'));
      assert.doesNotMatch(html, /窗口：|Window:/);
      assert.match(html, /class="view-nav-window-label" data-view-nav-span[^>]*>—<\/span>/);
    });
  }
}

test("overview axis shows genomic ticks and positions the window span label inside or outside without shifting controls", () => {
  const label = ruleBody(assemblyCss, ".view-nav-window-label");
  assert.match(label, /position:\s*absolute/);
  assert.match(label, /pointer-events:\s*none/);
  assert.match(label, /white-space:\s*nowrap/);
  assert.match(label, /font-variant-numeric:\s*tabular-nums/);
  const ticks = ruleBody(assemblyCss, ".view-nav-ticks");
  assert.match(ticks, /position:\s*absolute/);
  assert.match(ticks, /pointer-events:\s*none/);
  assert.match(ruleBody(assemblyCss, ".view-nav-axis"), /overflow:\s*hidden/);
  assert.match(ruleBody(assemblyCss, ".assembly-view-navigation"), /flex-wrap:\s*wrap/);
  assert.match(ruleBody(assemblyCss, ".view-nav-range"), /flex:\s*1 1 240px/);
  assert.match(assemblyCss, /@media \(max-width: 520px\)\s*\{[^}]*\}\s*\.view-nav-range\s*\{[^}]*flex-basis:\s*100%/);
});

test("shared view card removes nested panel frames but keeps a local-view divider", () => {
  const panels = ruleBody(assemblyCss,
    ".assembly-main-view > .assembly-track-unified,\n.assembly-main-view > .subview-selection-panel > .subview-alignment-card");
  assert.match(panels, /border:\s*0/);
  assert.match(panels, /padding:\s*0/);
  const local = ruleBody(assemblyCss, ".assembly-main-view > .subview-selection-panel");
  assert.match(local, /border-top:\s*1px solid/);
  assert.match(local, /padding-top:\s*10px/);
  assert.match(ruleBody(subviewCss, ".subview-selection-panel"), /display:\s*grid/);
  assert.match(ruleBody(assemblyCss, ".assembly-view-card"), /border:\s*1px solid/);
});
