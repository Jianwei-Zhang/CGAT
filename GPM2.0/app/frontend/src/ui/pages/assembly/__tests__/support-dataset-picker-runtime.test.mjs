import test from "node:test";
import assert from "node:assert/strict";
import { bindSupportDatasetPicker } from "../support-dataset-picker-runtime.js";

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
