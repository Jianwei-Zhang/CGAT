import { placeAnchoredPanel, clearAnchoredPanelPlacement } from "../pages/assembly/anchored-panel-placement.js";
import {
  FLOATING_MENU_BRIDGE_DELAY_MS,
  bindDelayedFloatingClose,
  cancelDelayedFloatingClose,
  isPointerInTriggerMenuBridge,
  scheduleDelayedFloatingClose,
} from "../pages/floating-menu-runtime.js";

const SYNC = Symbol("shellSelectSync");
const bindings = new WeakMap();
const escape = value => String(value ?? "").replaceAll("&", "&amp;").replaceAll("<", "&lt;")
  .replaceAll(">", "&gt;").replaceAll('"', "&quot;");

export function renderShellSelect(id, label, options, { name = "", nameTooltips = true, bounded = false, keepOpenOnSelect = false } = {}) {
  const selected = options.find(option => option.selected) || options[0];
  return `<span class="shell-select" data-shell-select${bounded ? ' data-shell-select-bounded="true"' : ""}${keepOpenOnSelect ? ' data-shell-select-keep-open="true"' : ""}${nameTooltips ? "" : ' data-shell-select-tooltips="none"'}>
    <button type="button" id="${id}-toggle" class="shell-select-toggle" data-shell-select-toggle aria-label="${escape(label)}: ${escape(selected.label)}" aria-haspopup="listbox" aria-expanded="false" aria-controls="${id}-menu"><span data-shell-select-caption>${escape(selected.caption ?? selected.label)}</span><span class="shell-select-marker" aria-hidden="true">▾</span></button>
    <select id="${id}"${name ? ` name="${escape(name)}"` : ""} hidden aria-hidden="true" tabindex="-1" aria-label="${escape(label)}">${options.map(option => `<option value="${escape(option.value)}" ${option.selected ? "selected" : ""}${option.disabled ? " disabled" : ""}${option.caption != null ? ` data-caption="${escape(option.caption)}"` : ""}${option.description ? ` data-description="${escape(option.description)}"` : ""}>${escape(option.label)}</option>`).join("")}</select>
    <span id="${id}-menu" class="assembly-track-combo-menu shell-select-menu is-hidden" role="listbox" aria-label="${escape(label)}" data-shell-select-menu></span>
  </span>`;
}

export function syncShellSelect(select) { select?.[SYNC]?.(); }

export function bindShellSelects(root) {
  bindings.get(root)?.();
  const cleanups = [];
  for (const combo of root.querySelectorAll("[data-shell-select]")) {
    const select = combo.querySelector("select"), toggle = combo.querySelector("[data-shell-select-toggle]");
    const menu = combo.querySelector("[data-shell-select-menu]"), caption = combo.querySelector("[data-shell-select-caption]");
    const timerKey = Symbol("shellSelectClose");
    const bounded = combo.getAttribute("data-shell-select-bounded") === "true";
    const keepOpenOnSelect = combo.getAttribute("data-shell-select-keep-open") === "true";
    const isOpen = () => !menu.classList.contains("is-hidden");
    const place = () => {
      if (!bounded || menu.classList.contains("is-hidden")) return;
      const rect = placeAnchoredPanel(toggle, menu, { matchAnchorWidth: false });
      if (rect) menu.style.maxHeight = `${Math.min(rect.maxHeight, 420, (root.ownerDocument.defaultView?.innerHeight || 640) * .65)}px`;
    };
    const listen = (node, type, handler, options) => {
      node.addEventListener(type, handler, options); cleanups.push(() => node.removeEventListener(type, handler, options));
    };
    const close = () => {
      cancelDelayedFloatingClose(combo, timerKey);
      menu.classList.add("is-hidden"); toggle.setAttribute("aria-expanded", "false");
      if (bounded) clearAnchoredPanelPlacement(menu);
    };
    const options = () => [...menu.children];
    let signature = "";
    const sync = () => {
      const values = [...select.options], selected = values.find(option => option.selected) || values[0];
      caption.textContent = selected?.dataset?.caption ?? selected?.textContent ?? "";
      const nameTooltips = combo.getAttribute("data-shell-select-tooltips") !== "none";
      if (nameTooltips) {
        toggle.setAttribute("data-app-tooltip", select.getAttribute("data-app-tooltip") || caption.textContent);
        toggle.setAttribute("data-app-tooltip-overflow", "[data-shell-select-caption]");
      } else {
        toggle.removeAttribute("data-app-tooltip");
        toggle.removeAttribute("data-app-tooltip-overflow");
      }
      toggle.disabled = select.disabled;
      const width = select.style.getPropertyValue("--workspace-select-width");
      if (width) combo.style.setProperty("--workspace-select-width", width);
      toggle.setAttribute("aria-label", `${select.getAttribute("aria-label")}: ${caption.textContent}`);
      const wasOpen = isOpen();
      const nextSignature = JSON.stringify([nameTooltips, values.map(option => [option.value, option.textContent, option.disabled, option.dataset?.caption, option.dataset?.description])]);
      if (signature !== nextSignature) {
        if (!signature || !keepOpenOnSelect || !wasOpen) close();
        signature = nextSignature;
        menu.replaceChildren(...values.map((option, index) => {
          const button = select.ownerDocument.createElement("button");
          button.type = "button"; button.className = "assembly-track-combo-option";
          button.setAttribute("role", "option"); button.tabIndex = -1;
          button.dataset.shellOptionIndex = String(index);
          if (option.dataset?.description) {
            const name = select.ownerDocument.createElement("span"); name.className = "shell-select-option-name"; name.textContent = option.textContent;
            const detail = select.ownerDocument.createElement("span"); detail.className = "shell-select-option-description"; detail.textContent = option.dataset.description;
            button.replaceChildren(name, detail);
          } else button.textContent = option.textContent;
          if (nameTooltips) {
            button.setAttribute("data-app-tooltip", option.textContent);
            button.setAttribute("data-app-tooltip-overflow", option.dataset?.description ? ".shell-select-option-name" : "");
          }
          button.disabled = option.disabled;
          if (keepOpenOnSelect) button.setAttribute("aria-disabled", String(Boolean(option.disabled || select.disabled)));
          return button;
        }));
        if (keepOpenOnSelect && wasOpen) place();
      }
      options().forEach((button, index) => {
        const active = values[index] === selected;
        button.setAttribute("aria-selected", String(active)); button.classList.toggle("is-active", active);
        if (keepOpenOnSelect) button.setAttribute("aria-disabled", String(Boolean(values[index]?.disabled || select.disabled)));
      });
      if (select.disabled && !(keepOpenOnSelect && wasOpen)) close();
    };
    const open = (edge = "selected") => {
      sync(); if (select.disabled) return;
      root.querySelectorAll("[data-shell-select-toggle]").forEach(other => {
        if (other !== toggle) other.closest("[data-shell-select]").querySelector("[data-shell-select-menu]").classList.add("is-hidden");
        if (other !== toggle) other.setAttribute("aria-expanded", "false");
      });
      cancelDelayedFloatingClose(combo, timerKey);
      menu.classList.remove("is-hidden"); toggle.setAttribute("aria-expanded", "true");
      place();
      const available = options().filter(option => !option.disabled);
      (edge === "first" ? available[0] : edge === "last" ? available.at(-1)
        : available.find(option => option.getAttribute("aria-selected") === "true") || available[0])?.focus();
    };
    listen(toggle, "click", () => menu.classList.contains("is-hidden") ? open() : close());
    listen(menu, "click", event => {
      const option = event.target.closest("[data-shell-option-index]"); if (!option || option.disabled || (keepOpenOnSelect && select.disabled)) return;
      const value = select.options[Number(option.dataset.shellOptionIndex)]?.value;
      const changed = select.value !== value;
      select.value = value;
      if (keepOpenOnSelect) {
        cancelDelayedFloatingClose(combo, timerKey);
        sync();
      } else {
        close(); sync(); toggle.focus();
      }
      if (changed) select.dispatchEvent(new (select.ownerDocument.defaultView?.Event || Event)("change", { bubbles: true }));
    });
    listen(combo, "keydown", event => {
      if (event.key === "Escape") { event.preventDefault(); close(); toggle.focus(); return; }
      if (event.key === "Tab") { close(); toggle.focus(); return; }
      if (!["ArrowDown", "ArrowUp", "Home", "End"].includes(event.key)) return;
      event.preventDefault();
      if (menu.classList.contains("is-hidden")) { open(event.key === "Home" ? "first" : event.key === "End" ? "last" : "selected"); return; }
      const available = options().filter(option => !option.disabled);
      const index = available.indexOf(select.ownerDocument.activeElement);
      const next = event.key === "Home" ? 0 : event.key === "End" ? available.length - 1
        : (index + (event.key === "ArrowDown" ? 1 : -1) + available.length) % available.length;
      available[next]?.focus();
    });
    listen(combo, "focusout", event => {
      if (keepOpenOnSelect && select.disabled && !event.relatedTarget) return;
      if (!combo.contains(event.relatedTarget)) close();
    });
    const outside = event => { if (!combo.contains(event.target)) close(); };
    listen(root.ownerDocument, "pointerdown", outside);
    if (keepOpenOnSelect) {
      const cancelClose = () => cancelDelayedFloatingClose(combo, timerKey);
      const handleLeave = event => {
        if (!isOpen() || combo.contains?.(event?.relatedTarget)) return;
        if (isPointerInTriggerMenuBridge(toggle, menu, event)) {
          scheduleDelayedFloatingClose(combo, timerKey, close, { delayMs: FLOATING_MENU_BRIDGE_DELAY_MS });
          return;
        }
        close();
      };
      const handleDocMove = event => {
        if (!isOpen()) return;
        if (combo.contains?.(event?.target)) {
          cancelClose();
          return;
        }
        if (isPointerInTriggerMenuBridge(toggle, menu, event)) {
          if (!combo[timerKey]) {
            scheduleDelayedFloatingClose(combo, timerKey, close, { delayMs: FLOATING_MENU_BRIDGE_DELAY_MS });
          }
          return;
        }
        close();
      };
      listen(combo, "pointerenter", cancelClose);
      listen(combo, "pointerleave", handleLeave);
      listen(combo, "focusin", cancelClose);
      listen(root.ownerDocument, "pointermove", handleDocMove, true);
    } else {
      cleanups.push(bindDelayedFloatingClose(combo, close, { timerKey }));
    }
    if (bounded) {
      if (root.ownerDocument.defaultView?.addEventListener) listen(root.ownerDocument.defaultView, "resize", place);
      listen(root.ownerDocument, "scroll", place, true);
    }
    listen(select, "change", sync);
    select[SYNC] = sync; cleanups.push(() => { close(); delete select[SYNC]; }); sync();
  }
  const dispose = () => cleanups.splice(0).forEach(cleanup => cleanup());
  bindings.set(root, dispose);
  return dispose;
}
