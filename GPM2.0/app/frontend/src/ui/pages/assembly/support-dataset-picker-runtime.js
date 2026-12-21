import { bindDelayedFloatingClose, cancelDelayedFloatingClose } from "../floating-menu-runtime.js";
import { hideAppTooltips } from "../../app-tooltip-runtime.js";
const BOUND = Symbol("supportDatasetPickerBound");

// Keep the existing select/change data contract; only the visible popup is custom.
export function bindSupportDatasetPicker({ select, setOpen, closeOthers }) {
  const combo = select?.closest?.("[data-track-combo-field]");
  const toggle = combo?.querySelector("[data-track-combo-toggle]");
  const options = [...(combo?.querySelectorAll("[data-support-dataset-option]") || [])];
  if (!toggle || !options.length || combo[BOUND]) return;
  combo[BOUND] = true;
  const closeTimer = Symbol("supportDatasetCloseTimer");
  const isOpen = () => combo.classList.contains("is-open");
  const activeIndex = () => {
    const matched = options.findIndex(option => option.dataset.supportDatasetOption === select.value);
    return matched >= 0 ? matched : 0;
  };
  const sync = () => {
    const matchedIndex = options.findIndex(option => option.dataset.supportDatasetOption === select.value);
    const selected = matchedIndex >= 0 ? options[matchedIndex] : null;
    const displayText = selected
      ? selected.textContent
      : (toggle.dataset.supportDatasetEmptyLabel || toggle.textContent || "");
    if (!combo.classList.contains("is-track-picker")) {
      toggle.textContent = displayText;
      toggle.setAttribute("data-app-tooltip", displayText);
      toggle.setAttribute("data-app-tooltip-overflow", "");
    }
    toggle.setAttribute("aria-label", `${toggle.dataset.supportDatasetLabel}: ${displayText}`);
    options.forEach(option => {
      const active = option === selected;
      option.classList.toggle("is-active", active);
      option.setAttribute("aria-selected", String(active));
    });
  };
  const close = (restoreFocus = false) => {
    cancelDelayedFloatingClose(combo, closeTimer);
    setOpen(combo, false);
    if (restoreFocus) toggle.focus();
  };
  const open = (index = activeIndex()) => {
    cancelDelayedFloatingClose(combo, closeTimer);
    hideAppTooltips(combo);
    closeOthers(combo);
    setOpen(combo, true);
    options[index].focus();
  };
  toggle.addEventListener("click", event => {
    event.preventDefault();
    if (isOpen()) close();
    else open();
  });
  toggle.addEventListener("keydown", event => {
    if (["ArrowDown", "ArrowUp", "Home", "End"].includes(event.key)) {
      event.preventDefault();
      open(event.key === "Home" ? 0 : event.key === "End" ? options.length - 1 : activeIndex());
    } else if (event.key === "Escape") {
      event.preventDefault(); close();
    }
    // Enter/Space use the button's normal click behavior.
  });
  options.forEach((option, index) => {
    option.addEventListener("click", event => {
      event.preventDefault();
      const value = option.dataset.supportDatasetOption;
      const changed = select.value !== value;
      select.value = value;
      sync();
      close(true);
      if (changed) {
        const EventClass = select.ownerDocument?.defaultView?.Event || globalThis.Event;
        select.dispatchEvent(new EventClass("change", { bubbles: true }));
      }
    });
    option.addEventListener("keydown", event => {
      if (["ArrowDown", "ArrowUp", "Home", "End"].includes(event.key)) {
        event.preventDefault();
        const next = event.key === "Home" ? 0 : event.key === "End" ? options.length - 1
          : (index + (event.key === "ArrowDown" ? 1 : -1) + options.length) % options.length;
        options[next].focus();
      } else if (event.key === "Escape") {
        event.preventDefault(); event.stopPropagation(); close(true);
      } else if (event.key === "Tab") {
        // Resume normal tab order at the trigger rather than inside a hidden list.
        close(true);
      }
    });
  });
  bindDelayedFloatingClose(combo, () => close(), { timerKey: closeTimer });
  combo.addEventListener("focusout", event => {
    if (!combo.contains(event.relatedTarget)) close();
  });
  select.addEventListener("change", sync);
  sync();
}
