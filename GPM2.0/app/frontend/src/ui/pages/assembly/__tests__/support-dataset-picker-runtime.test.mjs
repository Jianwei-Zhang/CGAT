import test from "node:test";
import assert from "node:assert/strict";
import { bindSupportDatasetPicker } from "../support-dataset-picker-runtime.js";
import { createAssemblyDomPatchController } from "../dom-patch-runtime.js";

function setup() {
  const doc = { activeElement: null, defaultView: { Event } };
  const node = (dataset = {}, textContent = "") => {
    const handlers = new Map();
    const classes = new Set();
    return {
      dataset, textContent, attributes: {}, ownerDocument: doc,
      classList: { contains: key => classes.has(key), toggle(key, active) { active ? classes.add(key) : classes.delete(key); } },
      setAttribute(key, value) { this.attributes[key] = value; },
      addEventListener(type, handler) { if (!handlers.has(type)) handlers.set(type, []); handlers.get(type).push(handler); },
      dispatchEvent(event) { for (const handler of handlers.get(event.type) || []) handler(event); },
      emit(type, detail = {}) {
        const event = { type, preventDefault() { this.defaultPrevented = true; }, stopPropagation() {}, ...detail };
        this.dispatchEvent(event); return event;
      },
      focus() { doc.activeElement = this; },
    };
  };
  const toggle = node({ supportDatasetLabel: "辅助数据集" });
  const options = [22, 33, 44].map(id => node({ supportDatasetOption: String(id) }, `ds-${id}`));
  const select = node(); select.value = "22";
  const combo = node();
  combo.contains = target => [select, toggle, ...options].includes(target);
  combo.querySelector = () => toggle;
  combo.querySelectorAll = () => options;
  select.closest = () => combo;
  const changes = [];
  select.addEventListener("change", event => changes.push({ value: select.value, bubbles: event.bubbles }));
  let closedOthers = 0;
  const bind = () => bindSupportDatasetPicker({
    select,
    setOpen(target, open) { target.classList.toggle("is-open", open); toggle.setAttribute("aria-expanded", String(open)); },
    closeOthers() { closedOthers++; },
  });
  bind();
  return { doc, select, toggle, options, combo, changes, bind, closedOthers: () => closedOthers };
}

test("dataset choices reuse the select change contract, update the caption, and skip unchanged selections", () => {
  const h = setup(); h.toggle.emit("click");
  assert.equal(h.combo.classList.contains("is-open"), true);
  assert.equal(h.closedOthers(), 1);
  assert.equal(h.doc.activeElement, h.options[0]);
  h.options[1].emit("click");
  assert.deepEqual(h.changes, [{ value: "33", bubbles: true }]);
  assert.equal(h.toggle.textContent, "ds-33");
  assert.equal(h.toggle.attributes["aria-label"], "辅助数据集: ds-33");
  assert.equal(h.options[1].attributes["aria-selected"], "true");
  assert.equal(h.options[0].attributes["aria-selected"], "false");
  assert.equal(h.toggle.attributes["aria-expanded"], "false");
  assert.equal(h.doc.activeElement, h.toggle);
  h.options[1].emit("click");
  assert.equal(h.changes.length, 1);
});

test("track arrow keeps its glyph and hint, stays open across switches/rerenders, and closes when pointer leaves", () => {
  const originalSet = globalThis.setTimeout, originalClear = globalThis.clearTimeout;
  const timers = new Map(); let id = 0;
  try {
    globalThis.setTimeout = (callback, delay) => { timers.set(++id, { callback, delay }); return id; };
    globalThis.clearTimeout = timer => timers.delete(timer);
    const docHandlers = new Map();
    const sharedDoc = {
      activeElement: null,
      defaultView: { Event },
      addEventListener(type, fn) { if (!docHandlers.has(type)) docHandlers.set(type, new Set()); docHandlers.get(type).add(fn); },
      removeEventListener(type, fn) { docHandlers.get(type)?.delete(fn); },
      emit(type, detail = {}) { for (const fn of [...(docHandlers.get(type) || [])]) fn({ type, ...detail }); },
    };
    const mount = (selectedValue) => {
      const makeNode = (dataset = {}, textContent = "") => {
        const handlers = new Map();
        const classes = new Set();
        return {
          dataset, textContent, attributes: {}, ownerDocument: sharedDoc, isConnected: true,
          classList: { contains: key => classes.has(key), toggle(key, active) { active ? classes.add(key) : classes.delete(key); } },
          setAttribute(key, value) { this.attributes[key] = value; },
          addEventListener(type, handler) { if (!handlers.has(type)) handlers.set(type, []); handlers.get(type).push(handler); },
          dispatchEvent(event) { for (const handler of handlers.get(event.type) || []) handler(event); },
          emit(type, detail = {}) {
            const event = { type, preventDefault() { this.defaultPrevented = true; }, stopPropagation() {}, ...detail };
            this.dispatchEvent(event); return event;
          },
          focus() { sharedDoc.activeElement = this; },
        };
      };
      const toggle = makeNode({ supportDatasetLabel: "辅助数据集" }, "▾");
      toggle.setAttribute("data-app-tooltip", "切换上轨数据集");
      const options = [22, 33, 44].map(optId => makeNode({ supportDatasetOption: String(optId) }, `ds-${optId}`));
      const select = makeNode(); select.value = String(selectedValue);
      const combo = makeNode({ trackComboField: "supportDatasetId" });
      combo.classList.toggle("is-track-picker", true);
      combo.contains = target => [combo, select, toggle, ...options].includes(target);
      combo.querySelector = () => toggle;
      combo.querySelectorAll = () => options;
      select.closest = () => combo;
      const changes = [];
      select.addEventListener("change", event => changes.push({ value: select.value, bubbles: event.bubbles }));
      bindSupportDatasetPicker({
        select,
        setOpen(target, open) { target.classList.toggle("is-open", open); toggle.setAttribute("aria-expanded", String(open)); },
        closeOthers() {},
      });
      return { combo, select, toggle, options, changes };
    };

    const first = mount(22);
    first.toggle.emit("click");
    assert.equal(first.toggle.attributes["aria-expanded"], "true");
    first.options[1].emit("click");
    assert.equal(first.toggle.textContent, "▾");
    assert.equal(first.toggle.attributes["data-app-tooltip"], "切换上轨数据集");
    assert.equal(first.toggle.attributes["aria-label"], "辅助数据集: ds-33");
    assert.equal(first.changes.length, 1);
    assert.equal(first.toggle.attributes["aria-expanded"], "true", "track picker stays open after selecting an option");

    // Simulate DOM replacement during async dataset load rerender.
    first.combo.isConnected = false;
    first.combo.emit("focusout", { relatedTarget: null });
    const rerendered = mount(33);
    assert.equal(rerendered.toggle.attributes["aria-expanded"], "true", "re-mounted track picker stays open for consecutive switches");
    assert.equal(sharedDoc.activeElement, rerendered.options[1]);

    // Consecutive switch on the rerendered picker keeps it open too.
    rerendered.options[2].emit("click");
    assert.deepEqual(rerendered.changes, [{ value: "44", bubbles: true }]);
    assert.equal(rerendered.toggle.attributes["aria-expanded"], "true");

    // Continuous pointer movement outside schedules once (does not reset timer) and closes after 400ms.
    const outsideTarget = {};
    sharedDoc.emit("pointermove", { target: outsideTarget });
    assert.equal(timers.size, 1);
    const firstTimerId = [...timers.keys()][0];
    sharedDoc.emit("pointermove", { target: outsideTarget });
    assert.equal([...timers.keys()][0], firstTimerId, "subsequent outside pointermove must not extend close delay");
    const closeCb = timers.get(firstTimerId).callback;
    timers.clear();
    closeCb();
    assert.equal(rerendered.toggle.attributes["aria-expanded"], "false");

    // Subsequent rerender stays closed once dismissed.
    rerendered.combo.isConnected = false;
    const afterClose = mount(44);
    assert.equal(afterClose.combo.classList.contains("is-open"), false);
  } finally { globalThis.setTimeout = originalSet; globalThis.clearTimeout = originalClear; }
});

test("dataset keyboard navigation and Escape never change the value before selection", () => {
  const h = setup(); h.toggle.emit("keydown", { key: "ArrowDown" });
  h.options[0].emit("keydown", { key: "ArrowDown" });
  assert.equal(h.doc.activeElement, h.options[1]);
  h.options[1].emit("keydown", { key: "End" });
  assert.equal(h.doc.activeElement, h.options[2]);
  h.options[2].emit("keydown", { key: "Escape" });
  assert.equal(h.doc.activeElement, h.toggle);
  assert.equal(h.toggle.attributes["aria-expanded"], "false");
  assert.deepEqual(h.changes, []);
});

test("Tab and focus leaving the picker dismiss the menu without trapping focus", () => {
  const h = setup(); h.toggle.emit("click");
  const tab = h.options[0].emit("keydown", { key: "Tab" });
  assert.notEqual(tab.defaultPrevented, true);
  assert.equal(h.toggle.attributes["aria-expanded"], "false");
  h.toggle.emit("click");
  h.combo.emit("focusout", { relatedTarget: h.options[1] });
  assert.equal(h.toggle.attributes["aria-expanded"], "true");
  h.combo.emit("focusout", { relatedTarget: {} });
  assert.equal(h.toggle.attributes["aria-expanded"], "false");
});

test("repeated binding is inert and external select changes synchronize the visible picker", () => {
  const h = setup(); h.bind(); h.toggle.emit("click");
  assert.equal(h.closedOthers(), 1);
  assert.equal(h.toggle.attributes["aria-expanded"], "true");
  h.select.value = "44"; h.select.emit("change");
  assert.equal(h.toggle.textContent, "ds-44");
  assert.equal(h.options[2].attributes["aria-selected"], "true");
});


test("support dataset popup shares 400ms dismissal and cancels a stale timer on reopening", () => {
  const originalSet = globalThis.setTimeout, originalClear = globalThis.clearTimeout;
  const timers = new Map(); let id = 0;
  try {
    globalThis.setTimeout = (callback, delay) => { timers.set(++id, { callback, delay }); return id; };
    globalThis.clearTimeout = timer => timers.delete(timer);
    const h = setup(); h.toggle.emit("click");
    h.combo.emit("pointerleave", { relatedTarget: h.options[0] }); assert.equal(timers.size, 0);
    h.combo.emit("pointerleave", { relatedTarget: null });
    assert.equal([...timers.values()][0].delay, 400);
    h.combo.emit("pointerenter"); assert.equal(timers.size, 0);
    h.combo.emit("pointerleave", { relatedTarget: null });
    h.toggle.emit("click"); h.toggle.emit("click"); assert.equal(timers.size, 0);
    h.combo.emit("pointerleave", { relatedTarget: null });
    const callback = [...timers.values()][0].callback; timers.clear(); callback();
    assert.equal(h.toggle.attributes["aria-expanded"], "false");
  } finally { globalThis.setTimeout = originalSet; globalThis.clearTimeout = originalClear; }
});

test("patchMainTrackLayoutForDatasetSwitch updates track rows and scroll in place without detaching live pickers", () => {
  function el(tag, attrs = {}, text = "") {
    const attributes = new Map(Object.entries(attrs));
    const node = {
      tagName: tag.toUpperCase(),
      children: [],
      parentElement: null,
      textContent: text,
      scrollLeft: 0,
      value: attrs.value ?? "",
      get dataset() {
        const out = {};
        for (const [k, v] of attributes.entries()) {
          if (k.startsWith("data-")) {
            out[k.slice(5).replace(/-([a-z])/g, (_, ch) => ch.toUpperCase())] = v;
          }
        }
        return out;
      },
      classList: {
        contains: (name) => String(attributes.get("class") || "").split(/\s+/).includes(name),
        toggle(name, force) {
          const list = new Set(String(attributes.get("class") || "").split(/\s+/).filter(Boolean));
          const active = force === undefined ? !list.has(name) : Boolean(force);
          if (active) list.add(name); else list.delete(name);
          attributes.set("class", [...list].join(" "));
        },
      },
      getAttribute: (name) => (attributes.has(name) ? attributes.get(name) : null),
      setAttribute: (name, value) => { attributes.set(name, String(value)); },
      removeAttribute: (name) => { attributes.delete(name); },
      append(...items) {
        for (const item of items) {
          item.parentElement = this;
          this.children.push(item);
        }
      },
      insertBefore(item, ref) {
        if (item.parentElement) item.remove();
        item.parentElement = this;
        const idx = ref ? this.children.indexOf(ref) : -1;
        if (idx >= 0) this.children.splice(idx, 0, item);
        else this.children.push(item);
      },
      replaceChildren(...items) {
        this.children.forEach((child) => { child.parentElement = null; });
        this.children = [];
        this.append(...items);
      },
      remove() {
        const parent = this.parentElement;
        if (!parent) return;
        const idx = parent.children.indexOf(this);
        if (idx >= 0) parent.children.splice(idx, 1);
        this.parentElement = null;
      },
      replaceWith(next) {
        const parent = this.parentElement;
        if (!parent) return;
        const idx = parent.children.indexOf(this);
        if (idx < 0) return;
        if (next.parentElement) next.remove();
        next.parentElement = parent;
        parent.children[idx] = next;
        this.parentElement = null;
      },
      matches(selector) {
        if (selector === ".assembly-track-layout:not(.subview-track-layout)") {
          return this.classList.contains("assembly-track-layout") && !this.classList.contains("subview-track-layout");
        }
        if (selector === ".is-track-picker[data-track-combo-field]") {
          return this.classList.contains("is-track-picker") && attributes.has("data-track-combo-field");
        }
        if (selector === "select" || selector === "option") return this.tagName === selector.toUpperCase();
        if (selector.startsWith(".")) return this.classList.contains(selector.slice(1));
        if (selector.startsWith("[") && selector.endsWith("]")) return attributes.has(selector.slice(1, -1));
        return false;
      },
      querySelectorAll(selector) {
        const results = [];
        const walk = (root) => {
          for (const child of root.children) {
            if (child.matches(selector)) results.push(child);
            walk(child);
          }
        };
        walk(this);
        return results;
      },
      querySelector(selector) { return this.querySelectorAll(selector)[0] || null; },
    };
    return node;
  }

  function buildTrackTree({ supportName, supportId, primaryName, primaryId, refTop, primaryTop, includeMirror = false, scrollId = "s1", openSupport = false }) {
    const host = el("div", { id: "route-host" });
    const unified = el("div", { class: "assembly-track-unified", "data-show-telomeres": "true", "data-show-centromeres": "true" });
    const layout = el("div", { class: "assembly-track-layout" });
    const labels = el("div", { class: "assembly-track-label-column", "data-main-track-labels": "", style: `height:${primaryTop + 60}px` });
    const makePickerRow = (field, name, selectedId, marker, top, isOpen = false) => {
      const row = el("div", {
        class: "assembly-track-label-row has-dataset-picker",
        style: `top:${top}px`,
        "data-app-tooltip": name,
        "data-app-tooltip-overflow": ".assembly-track-label-name",
        "aria-label": name,
      });
      const nameSpan = el("span", { class: "assembly-track-label-name is-track-selectable" }, name);
      const picker = el("div", {
        class: `assembly-track-combo is-track-picker${isOpen ? " is-open" : ""}`,
        "data-track-combo-field": field,
      });
      const toggle = el("button", {
        class: "assembly-support-dataset-toggle",
        "data-track-combo-toggle": "",
        "aria-label": `${field}: ${name}`,
        "aria-expanded": String(isOpen),
        "data-app-tooltip": `Switch ${field}`,
      }, "▾");
      const select = el("select", { value: String(selectedId) });
      for (const optId of [22, 33, 44]) {
        select.append(el("option", { value: String(optId) }, `ds-${optId}`));
      }
      select.value = String(selectedId);
      const menu = el("div", { class: `assembly-track-combo-menu${isOpen ? "" : " is-hidden"}` });
      for (const optId of [22, 33, 44]) {
        const active = optId === selectedId;
        menu.append(el("button", {
          class: `assembly-track-combo-option${active ? " is-active" : ""}`,
          "data-support-dataset-option": String(optId),
          "aria-selected": String(active),
        }, `ds-${optId}`));
      }
      picker.append(toggle, select, menu);
      const roleTip = marker === "[P]" ? "Primary" : "Auxiliary";
      const markerSpan = el("span", { class: "assembly-track-role-marker", "data-app-tooltip": roleTip, "aria-label": roleTip }, marker);
      row.append(nameSpan, picker, markerSpan);
      return { row, picker, toggle, select, menu, markerSpan };
    };
    const support = makePickerRow("supportDatasetId", supportName, supportId, "[A]", 28, openSupport);
    const refRow = el("div", { class: "assembly-track-label-row is-ref", style: `top:${refTop}px` });
    refRow.append(el("span", { class: "assembly-track-label-name" }, "ref_chr01"), el("span", { class: "assembly-track-role-marker" }, "[R]"));
    const primary = makePickerRow("primaryTrackDatasetId", primaryName, primaryId, "[P]", primaryTop, false);
    labels.append(support.row, refRow, primary.row);
    if (includeMirror) {
      const mirrorRow = el("div", { class: "assembly-track-label-row is-mirror-track", style: `top:${primaryTop + 40}px` });
      mirrorRow.append(el("span", { class: "assembly-track-label-name" }, "mirror_ds"));
      labels.append(mirrorRow);
    }
    const scroll = el("div", { class: "assembly-track-scroll", "data-scroll-id": scrollId });
    layout.append(labels, scroll);
    unified.append(layout);
    host.append(unified);
    return { host, unified, layout, labels, support, primary, scroll };
  }

  const live = buildTrackTree({ supportName: "DS2", supportId: 22, primaryName: "DS1", primaryId: 33, refTop: 80, primaryTop: 140, scrollId: "before", openSupport: true });
  live.scroll.scrollLeft = 420;
  const next = buildTrackTree({ supportName: "DS4", supportId: 44, primaryName: "DS1", primaryId: 33, refTop: 92, primaryTop: 164, includeMirror: true, scrollId: "after", openSupport: false });

  const { patchMainTrackLayoutForDatasetSwitch } = createAssemblyDomPatchController({
    bindBandCanvasRuntime() {},
    escapeHtml: (s) => s,
    filterPrimaryTrackSelectionCtgIds: () => [],
    getAssemblyI18n: () => ({}),
    normalizeTrackSelectionCtgIds: () => [],
    renderAssemblyMainTrackSections: () => "",
  });

  const patched = patchMainTrackLayoutForDatasetSwitch(live.host, next.host);
  assert.equal(patched, live.layout, "must keep the live .assembly-track-layout node");
  assert.equal(live.labels.children[0], live.support.row, "must keep the live support row without detaching");
  assert.equal(live.labels.children[0].querySelector(".is-track-picker[data-track-combo-field]"), live.support.picker, "must keep exact live picker instance");
  assert.equal(live.support.picker.classList.contains("is-open"), true, "open picker state must remain undisturbed");
  assert.equal(live.support.toggle.getAttribute("aria-expanded"), "true");
  assert.equal(live.support.toggle.getAttribute("aria-label"), "supportDatasetId: DS4");
  assert.equal(live.support.select.value, "44");
  assert.equal(live.support.menu.children[2].classList.contains("is-active"), true);
  assert.equal(live.support.menu.children[0].classList.contains("is-active"), false);
  assert.equal(live.labels.children[0].querySelector(".assembly-track-label-name").textContent, "DS4");
  assert.equal(live.support.markerSpan.getAttribute("data-app-tooltip"), "Auxiliary");
  assert.equal(live.support.markerSpan.getAttribute("aria-label"), "Auxiliary");
  assert.equal(live.primary.markerSpan.getAttribute("data-app-tooltip"), "Primary");
  assert.equal(live.labels.children[1].getAttribute("style"), "top:92px");
  assert.equal(live.labels.children[2], live.primary.row, "must keep the live primary row without detaching");
  assert.equal(live.primary.row.getAttribute("style"), "top:164px");
  assert.equal(live.labels.children.length, 4, "must insert new mirror row in order");
  const liveScrollAfter = live.layout.querySelector(".assembly-track-scroll");
  assert.equal(liveScrollAfter.getAttribute("data-scroll-id"), "after");
  assert.equal(liveScrollAfter.scrollLeft, 420, "must preserve horizontal scroll position");
});
