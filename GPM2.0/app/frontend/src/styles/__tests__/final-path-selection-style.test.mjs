import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";

const readCss = name => readFileSync(new URL(`../${name}.css`, import.meta.url), "utf8");
const assemblyCss = readCss("assembly");
const rule = selector => {
  const body = [...assemblyCss.replace(/\/\*[\s\S]*?\*\//g, "").matchAll(/([^{}]+)\{([^{}]*)\}/g)]
    .find(([, selectors]) => selectors.split(",").some(value => value.trim() === selector))?.[2];
  assert.ok(body, selector);
  return body;
};

test("Final Path correlation has dedicated high-contrast warm tokens in both themes", () => {
  const light = readCss("base").match(/:root\s*\{([^}]+)\}/)[1];
  const darkRoots = [...readCss("theme").matchAll(/:root\[data-theme="dark"\]\s*\{([^}]+)\}/g)]
    .map(match => match[1]).join("\n");
  assert.match(light, /--final-path-selection-stroke:\s*#ea580c;/);
  assert.match(light, /--final-path-selection-fill:\s*rgba\(249, 115, 22, 0\.28\);/);
  assert.match(darkRoots, /--final-path-selection-stroke:\s*#fde047;/);
  assert.match(darkRoots, /--final-path-selection-fill:\s*rgba\(250, 204, 21, 0\.30\);/);
});

test("selected Final Path bars keep their source fill and use a prominent non-scaling warm outline", () => {
  const selected = rule('[data-final-path-selected="1"] > .track-ctg');
  assert.match(selected, /stroke:\s*var\(--final-path-selection-stroke\);/);
  assert.match(selected, /stroke-width:\s*2\.5;/);
  assert.match(selected, /vector-effect:\s*non-scaling-stroke;/);
  assert.doesNotMatch(selected, /^\s*(?:fill|filter|opacity|stroke-opacity|width|height|transform):/m);
  const row = rule('.final-path-sort-row[data-final-path-selected="1"]');
  assert.match(row, /outline:\s*2px solid var\(--final-path-selection-stroke\);/);
  assert.match(row, /outline-offset:\s*-2px;/);
  assert.match(row, /background:\s*var\(--final-path-selection-fill\);/);
});

test("Main and Local source overlays highlight clearly with warm translucent fill and stroke without capturing input", () => {
  const overlay = rule(".final-path-source-highlight");
  assert.match(overlay, /fill:\s*var\(--final-path-selection-fill\);/);
  assert.match(overlay, /stroke:\s*var\(--final-path-selection-stroke\);/);
  assert.match(overlay, /stroke-width:\s*2\.5;/);
  assert.match(overlay, /vector-effect:\s*non-scaling-stroke;/);
  assert.match(overlay, /pointer-events:\s*none;/);
  assert.doesNotMatch(overlay, /(?:filter|box-shadow):/);
});

test("precomputed GRT result path highlights use high-visibility emerald fill and non-scaling strokes in both themes", () => {
  const light = readCss("base").match(/:root\s*\{([^}]+)\}/)[1];
  const darkRoots = [...readCss("theme").matchAll(/:root\[data-theme="dark"\]\s*\{([^}]+)\}/g)]
    .map(match => match[1]).join("\n");
  assert.match(light, /--grt-result-fill:\s*rgba\(16, 185, 129, 0\.44\);/);
  assert.match(light, /--grt-result-stroke:\s*#047857;/);
  assert.match(darkRoots, /--grt-result-fill:\s*rgba\(52, 211, 153, 0\.40\);/);
  assert.match(darkRoots, /--grt-result-stroke:\s*#34d399;/);
  const interval = rule(".grt-result-interval");
  assert.match(interval, /stroke-width:\s*2;/);
  assert.match(interval, /vector-effect:\s*non-scaling-stroke;/);
  const junction = rule(".grt-result-junction");
  assert.match(junction, /stroke-width:\s*3;/);
  assert.match(junction, /vector-effect:\s*non-scaling-stroke;/);
});


test("generic track hover never overrides the Final Path graph correlation stroke", () => {
  const generic = [...assemblyCss.replace(/\/\*[\s\S]*?\*\//g, "").matchAll(/([^{}]+)\{([^{}]*)\}/g)]
    .filter(([, selector]) => selector.includes(".assembly-track-svg") && selector.includes(":hover")
      && (selector.includes(".track-ctg") || selector.includes(".track-reference-member")));
  assert.equal(generic.length, 3);
  for (const [, selector] of generic) {
    assert.match(selector, /:not\(\.assembly-final-path-svg\)/, "the independent Final Path painter must own graph hover");
    assert.match(selector, /:not\(\.subview-track-svg\)/, "preserve Local View's independent hover painter");
  }
  const selected = rule('[data-final-path-selected="1"] > .track-ctg');
  assert.match(selected, /stroke:\s*var\(--final-path-selection-stroke\);/);
  assert.match(selected, /stroke-width:\s*2\.5;/);
  assert.doesNotMatch(selected, /!important/);
});
