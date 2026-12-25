import { readFileSync } from "node:fs";
import test from "node:test";
import assert from "node:assert/strict";
import { bindShellSelects, syncShellSelect, renderShellSelect } from "../shell-select-runtime.js";

function fixture({ nameTooltips = true, bounded = false, keepOpenOnSelect = false } = {}) {
  const doc = { activeElement: null, defaultView: { Event }, handlers: new Map() };
  function element() {
    const classes = new Set(), handlers = new Map();
    return { ownerDocument: doc, attrs: {}, dataset: {}, style: { getPropertyValue: () => "", setProperty() {} }, children: [],
      classList: { add: key => classes.add(key), remove: key => classes.delete(key), contains: key => classes.has(key),
        toggle(key, on) { on ? classes.add(key) : classes.delete(key); } },
      setAttribute(key, value) { this.attrs[key] = value; }, getAttribute(key) { return this.attrs[key]; },
      removeAttribute(key) { delete this.attrs[key]; },
      addEventListener(type, handler) { const list = handlers.get(type) || new Set(); list.add(handler); handlers.set(type, list); },
      removeEventListener(type, handler) { handlers.get(type)?.delete(handler); },
      emit(type, extra = {}) { const event = { type, target: this, preventDefault() {}, ...extra }; for (const handler of [...handlers.get(type) || []]) handler(event); },
      dispatchEvent(event) { for (const handler of [...handlers.get(event.type) || []]) handler(event); },
      replaceChildren(...children) { this.children = children; },
      focus() { doc.activeElement = this; },
      closest(selector) { return selector === "[data-shell-option-index]" ? this : null; },
      handlers,
    };
  }
  Object.assign(doc, element()); doc.createElement = element;
  const select = element(), menu = element(), toggle = element(), caption = element(), combo = element(), root = element();
  if (bounded) combo.setAttribute("data-shell-select-bounded", "true");
  if (keepOpenOnSelect) combo.setAttribute("data-shell-select-keep-open", "true");
  if (!nameTooltips) combo.setAttribute("data-shell-select-tooltips", "none");
  select.options = [{ value: "a", textContent: "Project A", selected: true }, { value: "b", textContent: "Project <B>", selected: false }];
  Object.defineProperty(select, "value", {
    get() { return this.options.find(option => option.selected)?.value || ""; },
    set(value) { this.options.forEach(option => { option.selected = option.value === value; }); },
  });
  select.setAttribute("aria-label", "Project");
  combo.querySelector = selector => ({ select, "[data-shell-select-toggle]": toggle,
    "[data-shell-select-menu]": menu, "[data-shell-select-caption]": caption })[selector];
  combo.contains = target => [select, menu, toggle, caption, ...menu.children].includes(target);
  root.querySelectorAll = selector => selector === "[data-shell-select]" ? [combo] : [toggle];
  toggle.closest = () => combo;
  bindShellSelects(root);
  return { root, combo, select, menu, toggle, caption, doc, element };
}

test("shell selects render visible custom controls and hidden selects without duplicating switch contracts", () => {
  const html = renderShellSelect("switch", "Project", [{ value: 'a"', label: "<Project>", selected: true }]);
  assert.match(html, /id="switch" hidden aria-hidden="true" tabindex="-1"/);
  assert.match(html, /aria-haspopup="listbox"/); assert.match(html, /class="assembly-track-combo-menu shell-select-menu is-hidden"/);
  assert.match(html, /&lt;Project&gt;/); assert.doesNotMatch(html, /<Project>/);
});

test("shell selection emits the original change once, updates values/captions and syncs async project options", () => {
  const h = fixture(); let changes = 0;
  h.select.addEventListener("change", () => { changes++; });
  h.toggle.emit("click"); assert.equal(h.menu.classList.contains("is-hidden"), false);
  assert.equal(h.doc.activeElement, h.menu.children[0]);
  h.menu.emit("click", { target: h.menu.children[1] });
  assert.equal(changes, 1); assert.equal(h.select.value, "b");
  assert.equal(h.caption.textContent, "Project <B>"); assert.equal(h.doc.activeElement, h.toggle);
  h.toggle.emit("click"); h.menu.emit("click", { target: h.menu.children[1] }); assert.equal(changes, 1);
  h.select.options = [{ value: "c", textContent: "New workspace", selected: true }];
  syncShellSelect(h.select); assert.equal(h.menu.children.length, 1); assert.equal(h.caption.textContent, "New workspace");
  h.select.disabled = true; syncShellSelect(h.select); h.toggle.emit("click");
  assert.equal(h.toggle.disabled, true); assert.equal(h.menu.classList.contains("is-hidden"), true);
});

test("shell lists preserve keyboard navigation, Escape, Tab and outside dismissal across rebinding", () => {
  const h = fixture(); bindShellSelects(h.root);
  assert.equal(h.toggle.handlers.get("click").size, 1);
  h.combo.emit("keydown", { key: "ArrowDown" }); assert.equal(h.doc.activeElement, h.menu.children[0]);
  h.combo.emit("keydown", { key: "End" }); assert.equal(h.doc.activeElement, h.menu.children[1]);
  h.combo.emit("keydown", { key: "Home" }); assert.equal(h.doc.activeElement, h.menu.children[0]);
  h.combo.emit("keydown", { key: "Escape" }); assert.equal(h.menu.classList.contains("is-hidden"), true);
  assert.equal(h.doc.activeElement, h.toggle);
  h.toggle.emit("click"); h.combo.emit("keydown", { key: "Tab" }); assert.equal(h.menu.classList.contains("is-hidden"), true);
  h.toggle.emit("click"); h.doc.emit("pointerdown", { target: {} }); assert.equal(h.menu.classList.contains("is-hidden"), true);
});

test("shell popups use the shared 400ms grace period and cancel stale timers on reopening", () => {
  const originalSet = globalThis.setTimeout, originalClear = globalThis.clearTimeout;
  const timers = new Map(); let id = 0;
  try {
    globalThis.setTimeout = (callback, delay) => { timers.set(++id, { callback, delay }); return id; };
    globalThis.clearTimeout = key => timers.delete(key);
    const h = fixture(); h.toggle.emit("click");
    h.combo.emit("pointerleave", { relatedTarget: h.menu.children[0] }); assert.equal(timers.size, 0);
    h.combo.emit("pointerleave", { relatedTarget: null }); assert.equal([...timers.values()][0].delay, 400);
    h.combo.emit("pointerenter"); assert.equal(timers.size, 0);
    h.combo.emit("pointerleave", { relatedTarget: null }); h.toggle.emit("click"); h.toggle.emit("click"); assert.equal(timers.size, 0);
    h.combo.emit("pointerleave", { relatedTarget: null });
    const callback = [...timers.values()][0].callback; timers.clear(); callback();
    assert.equal(h.menu.classList.contains("is-hidden"), true);
    // Language rebuild disposes document listeners rather than duplicating them.
    assert.equal(h.doc.handlers.get("pointerdown").size, 1);
    bindShellSelects(h.root); assert.equal(h.doc.handlers.get("pointerdown").size, 1);
  } finally { globalThis.setTimeout = originalSet; globalThis.clearTimeout = originalClear; }
});


test("shell popups share support-dataset option tokens rather than OS light/dark native styles", () => {
  const css = readFileSync(new URL("../../../styles/shell.css", import.meta.url), "utf8");
  const assembly = readFileSync(new URL("../../../styles/assembly.css", import.meta.url), "utf8");
  assert.match(css, /\.shell-select-toggle\s*\{[^}]*background:\s*var\(--surface-panel, #fff\)/);
  assert.match(css, /\.shell-select-menu[^}]*max-height:/);
  assert.match(assembly, /\.assembly-track-combo-menu\s*\{[^}]*background:\s*var\(--surface-panel, #fff\)/);
  assert.match(assembly, /\.assembly-track-combo-option\s*\{[^}]*color:\s*var\(--theme-ink/);
});

test("shell picker supports named settings fields and explicit idempotent disposal", () => {
  const html = renderShellSelect("settings-theme", "Theme", [{ value: "dark", label: "Dark", selected: true }], { name: "theme" });
  assert.match(html, /<select id="settings-theme" name="theme" hidden/);
  const h = fixture();
  const dispose = bindShellSelects(h.root);
  h.toggle.emit("click");
  dispose(); dispose();
  assert.equal(h.doc.handlers.get("pointerdown").size, 0);
  assert.equal(h.toggle.handlers.get("click").size, 0);
  assert.equal(h.menu.classList.contains("is-hidden"), true);
});


test("language controls opt out of repeated hints while preserving selection, labels and focus", () => {
  const html = renderShellSelect("language", "Language", [
    { value: "zh", label: "中文", selected: true }, { value: "en", label: "English" },
  ], { nameTooltips: false });
  assert.match(html, /data-shell-select-tooltips="none"/);
  assert.doesNotMatch(html, /data-app-tooltip/);
  const h = fixture({ nameTooltips: false }); let changes = 0;
  h.select.addEventListener("change", () => changes++);
  assert.equal(h.toggle.getAttribute("data-app-tooltip"), undefined);
  for (const option of h.menu.children) assert.equal(option.getAttribute("data-app-tooltip"), undefined);
  h.toggle.emit("click");
  h.menu.emit("click", { target: h.menu.children[1] });
  assert.equal(changes, 1);
  assert.equal(h.select.value, "b");
  assert.equal(h.doc.activeElement, h.toggle);
  assert.equal(h.toggle.getAttribute("aria-label"), "Project: Project <B>");
  assert.equal(h.toggle.getAttribute("data-app-tooltip"), undefined);
  assert.equal(h.toggle.getAttribute("data-app-tooltip-overflow"), undefined);
});

test("project pickers opt in to measured name completion on captions and options after resync", () => {
  const h = fixture();
  assert.equal(h.toggle.getAttribute("data-app-tooltip"), "Project A");
  assert.equal(h.toggle.getAttribute("data-app-tooltip-overflow"), "[data-shell-select-caption]");
  for (const option of h.menu.children) assert.equal(option.getAttribute("data-app-tooltip-overflow"), "");
  h.select.options = [{ value: "new", textContent: "New long project", selected: true }];
  syncShellSelect(h.select);
  assert.equal(h.toggle.getAttribute("data-app-tooltip"), "New long project");
  assert.equal(h.menu.children[0].getAttribute("data-app-tooltip-overflow"), "");
});


test("rich shell choices separate compact captions from full paths and chromosome metadata", () => {
  const h = fixture();
  h.select.options = [{ value: "rice", textContent: "Plants / Rice", selected: true, dataset: { caption: "Rice", description: "4 Contigs · 2.50 Mb" } },
    { value: "", textContent: "No projects", disabled: true }];
  h.select.setAttribute("data-app-tooltip", "Plants / Rice");
  syncShellSelect(h.select);
  assert.equal(h.caption.textContent, "Rice");
  assert.equal(h.toggle.attrs["data-app-tooltip"], "Plants / Rice");
  assert.deepEqual(h.menu.children[0].children.map(node => node.textContent), ["Plants / Rice", "4 Contigs · 2.50 Mb"]);
  assert.equal(h.menu.children[0].attrs["data-app-tooltip-overflow"], ".shell-select-option-name");
  assert.equal(h.menu.children[1].disabled, true);
  h.toggle.emit("click"); h.menu.emit("click", { target: h.menu.children[1] });
  assert.equal(h.select.value, "rice");
  h.select.options[0].dataset.description = "5 Contigs · 3.00 Mb";
  syncShellSelect(h.select);
  assert.equal(h.menu.children[0].children[1].textContent, "5 Contigs · 3.00 Mb");
  const markup = renderShellSelect("rich", "Chr", [{ value: "a", label: '<chr"1>', caption: "Chr1", selected: true, description: '<detail"x>' },
    { value: "", label: "Empty", disabled: true }], { bounded: true });
  assert.match(markup, /data-shell-select-bounded="true"/);
  assert.match(markup, /data-caption="Chr1"/);
  assert.match(markup, /data-description="&lt;detail&quot;x&gt;"/);
  assert.match(markup, /<option value=""[^>]*disabled/);
});

test("bounded shell menus stay in a narrow viewport, track scroll and clear fixed placement on close", () => {
  const h = fixture({ bounded: true });
  Object.assign(h.doc.defaultView, { innerWidth: 320, innerHeight: 480 });
  let top = 40;
  h.toggle.getBoundingClientRect = () => ({ left: 280, right: 310, top, bottom: top + 32 });
  h.menu.getBoundingClientRect = () => ({ width: parseFloat(h.menu.style.width) || 400, height: 700 });
  h.menu.scrollHeight = 700;
  h.toggle.emit("click");
  assert.equal(h.menu.style.position, "fixed");
  assert.equal(h.menu.style.left, "8px"); assert.equal(h.menu.style.width, "304px");
  assert.ok(parseFloat(h.menu.style.maxHeight) <= 312);
  top = 80; h.doc.emit("scroll"); assert.equal(h.menu.style.top, "116px");
  h.combo.emit("keydown", { key: "Escape" });
  assert.equal(h.menu.style.position, ""); assert.equal(h.menu.style.width, "");
});


test("assembly popup CSS sizes all three scopes by content, with only the trigger as a width floor", () => {
  const css = readFileSync(new URL("../../../styles/shell.css", import.meta.url), "utf8");
  const rules = [...css.replace(/\/\*[^]*?\*\//g, "").matchAll(/([^{}]+)\{([^{}]*)\}/g)];
  const popupRules = rules.filter(([, selectors]) => selectors.includes("assembly-navigation") && selectors.includes(".shell-select-menu"));
  const sizing = popupRules.find(([, selectors]) => selectors.trim() === ".assembly-navigation .shell-select-menu");
  assert.ok(sizing);
  assert.match(sizing[2], /box-sizing: border-box/);
  assert.match(sizing[2], /width: max-content/);
  assert.match(sizing[2], /min-width: 100%/);
  assert.match(sizing[2], /max-width: min\(520px, calc\(100vw - 32px\)\)/);
  assert.match(sizing[2], /overflow-y: auto/);
  for (const [, , declarations] of popupRules) {
    assert.doesNotMatch(declarations, /min-width:.*(?:260|340)px/);
  }
  assert.equal(popupRules.filter(([, , declarations]) => /min-width:/.test(declarations)).length, 1,
    "project and chromosome popups must not reintroduce oversized minimum widths");
});

for (const [scope, contentWidth] of [["partition", 130], ["project", 290], ["chr", 175]]) {
  test(`${scope} bounded popup preserves compact content width and remeasures after closing`, () => {
    const h = fixture({ bounded: true });
    Object.assign(h.doc.defaultView, { innerWidth: 1200, innerHeight: 800 });
    h.toggle.getBoundingClientRect = () => ({ left: 800, right: 880, top: 40, bottom: 72 });
    let naturalWidth = contentWidth;
    h.menu.getBoundingClientRect = () => ({ width: parseFloat(h.menu.style.width) || naturalWidth, height: 180 });
    h.menu.scrollHeight = 180;
    h.toggle.emit("click");
    assert.equal(h.menu.style.width, `${contentWidth}px`, "positioning must not inflate a compact CSS measurement");
    assert.equal(h.menu.style.left, "800px");
    h.combo.emit("keydown", { key: "Escape" });
    naturalWidth = 400;
    h.toggle.emit("click");
    assert.equal(h.menu.style.width, "400px", "new/translated longer options can expand the popup");
    h.combo.emit("keydown", { key: "Escape" });
    naturalWidth = contentWidth;
    h.toggle.emit("click");
    assert.equal(h.menu.style.width, `${contentWidth}px`, "shorter content must not retain the previous width");
  });
}

test("keepOpenOnSelect shell popups stay open on selection and transient busy reload, closing on pointer leave", () => {
  const originalSet = globalThis.setTimeout, originalClear = globalThis.clearTimeout;
  const timers = new Map(); let id = 0;
  try {
    globalThis.setTimeout = (callback, delay) => { timers.set(++id, { callback, delay }); return id; };
    globalThis.clearTimeout = key => timers.delete(key);
    const h = fixture({ keepOpenOnSelect: true });
    let changes = 0;
    h.select.addEventListener("change", () => { changes++; });

    h.toggle.emit("click");
    assert.equal(h.menu.classList.contains("is-hidden"), false);

    // Selecting an option emits change and keeps the menu open without flashing focus back to toggle
    h.menu.emit("click", { target: h.menu.children[1] });
    assert.equal(changes, 1);
    assert.equal(h.select.value, "b");
    assert.equal(h.menu.classList.contains("is-hidden"), false);
    assert.equal(h.toggle.getAttribute("aria-expanded"), "true");

    // Transient busy disabled state during async switch must not close the open dropdown
    h.select.disabled = true;
    syncShellSelect(h.select);
    assert.equal(h.menu.classList.contains("is-hidden"), false);
    h.combo.emit("focusout", { relatedTarget: null });
    assert.equal(h.menu.classList.contains("is-hidden"), false);

    // Busy finishes: options become interactive again while popup remains open
    h.select.disabled = false;
    syncShellSelect(h.select);
    assert.equal(h.menu.classList.contains("is-hidden"), false);

    // Crossing the narrow gap between toggle and menu stays open briefly instead of dismissing mid-travel
    h.toggle.getBoundingClientRect = () => ({ left: 100, right: 180, top: 10, bottom: 34, width: 80, height: 24 });
    h.menu.getBoundingClientRect = () => ({ left: 100, right: 260, top: 38, bottom: 200, width: 160, height: 162 });
    h.combo.emit("pointerleave", { relatedTarget: null, clientX: 140, clientY: 36 });
    assert.equal(h.menu.classList.contains("is-hidden"), false);
    assert.equal(timers.size, 1);
    assert.equal([...timers.values()][0].delay, 120);
    h.combo.emit("pointerenter");
    assert.equal(timers.size, 0);

    // Leaving outside the trigger/menu corridor closes immediately without waiting 400ms
    h.combo.emit("pointerleave", { relatedTarget: null, clientX: 400, clientY: 300 });
    assert.equal(timers.size, 0);
    assert.equal(h.menu.classList.contains("is-hidden"), true);
  } finally {
    globalThis.setTimeout = originalSet;
    globalThis.clearTimeout = originalClear;
  }
});
