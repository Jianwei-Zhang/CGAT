import {
  FLOATING_MENU_BRIDGE_DELAY_MS,
  bindDelayedFloatingClose,
  cancelDelayedFloatingClose,
  isPointerInTriggerMenuBridge,
  scheduleDelayedFloatingClose,
} from "../floating-menu-runtime.js";
import { hideAppTooltips } from "../../app-tooltip-runtime.js";
const BOUND = Symbol("supportDatasetPickerBound");
const PERSISTED_OPEN_PICKER = new WeakMap();

function ownerKeyFor(combo) {
  return combo?.ownerDocument || globalThis.document || combo;
}

export function clearPersistedTrackPickerOpen(owner, field = null) {
  if (!owner) return;
  const entry = PERSISTED_OPEN_PICKER.get(owner);
  if (!entry) return;
  if (!field || entry.field === field) {
    entry.cleanup?.();
    PERSISTED_OPEN_PICKER.delete(owner);
  }
}

// Keep the existing select/change data contract; only the visible popup is custom.
export function bindSupportDatasetPicker({ select, setOpen, closeOthers }) {
  const combo = select?.closest?.("[data-track-combo-field]");
  const toggle = combo?.querySelector("[data-track-combo-toggle]");
  const menu = combo?.querySelector?.(".assembly-track-combo-menu") || null;
  const options = [...(combo?.querySelectorAll("[data-support-dataset-option]") || [])];
  if (!toggle || !options.length || combo[BOUND]) return;
  combo[BOUND] = true;
  const isTrackPicker = () => combo.classList.contains("is-track-picker");
  const field = String(combo.dataset?.trackComboField || combo.getAttribute?.("data-track-combo-field") || "");
  const owner = ownerKeyFor(combo);
  const closeTimer = Symbol("supportDatasetCloseTimer");
  let detachDocPointer = null;
  const isOpen = () => combo.classList.contains("is-open");
  const activeIndex = () => {
    const matched = options.findIndex(option => option.dataset.supportDatasetOption === select.value);
    return matched >= 0 ? matched : 0;
  };
  const detachOutsideWatch = () => {
    detachDocPointer?.();
    detachDocPointer = null;
  };
  const cleanupLocal = () => {
    detachOutsideWatch();
    cancelDelayedFloatingClose(combo, closeTimer);
  };
  const rememberOpen = () => {
    if (!isTrackPicker() || !field) return;
    const prev = PERSISTED_OPEN_PICKER.get(owner);
    if (prev && prev.cleanup !== cleanupLocal) prev.cleanup?.();
    PERSISTED_OPEN_PICKER.set(owner, { field, cleanup: cleanupLocal });
  };
  const attachOutsideWatch = () => {
    detachOutsideWatch();
    const doc = combo.ownerDocument;
    if (!isTrackPicker() || typeof doc?.addEventListener !== "function") return;
    const onPointerMove = event => {
      if (combo.isConnected === false || !isOpen()) {
        detachOutsideWatch();
        return;
      }
      if (combo.contains?.(event?.target)) {
        cancelDelayedFloatingClose(combo, closeTimer);
      } else if (isPointerInTriggerMenuBridge(toggle, menu, event)) {
        if (!combo[closeTimer]) {
          scheduleDelayedFloatingClose(combo, closeTimer, () => {
            if (combo.isConnected !== false) close();
          }, { delayMs: FLOATING_MENU_BRIDGE_DELAY_MS });
        }
      } else {
        close();
      }
    };
    doc.addEventListener("pointermove", onPointerMove, true);
    detachDocPointer = () => doc.removeEventListener?.("pointermove", onPointerMove, true);
  };
  const sync = () => {
    const matchedIndex = options.findIndex(option => option.dataset.supportDatasetOption === select.value);
    const selected = matchedIndex >= 0 ? options[matchedIndex] : null;
    const displayText = selected
      ? selected.textContent
      : (toggle.dataset.supportDatasetEmptyLabel || toggle.textContent || "");
    if (!isTrackPicker()) {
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
    cleanupLocal();
    if (combo.isConnected === false) return;
    if (isTrackPicker() && field) clearPersistedTrackPickerOpen(owner, field);
    setOpen(combo, false);
    if (restoreFocus) toggle.focus();
  };
  const open = (index = activeIndex(), { preventScroll = false } = {}) => {
    cancelDelayedFloatingClose(combo, closeTimer);
    hideAppTooltips(combo);
    closeOthers(combo);
    rememberOpen();
    setOpen(combo, true);
    attachOutsideWatch();
    options[index]?.focus?.(preventScroll ? { preventScroll: true } : undefined);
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
      if (isTrackPicker()) {
        cancelDelayedFloatingClose(combo, closeTimer);
        rememberOpen();
      } else {
        close(true);
      }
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
  if (isTrackPicker()) {
    const cancelTrackClose = () => cancelDelayedFloatingClose(combo, closeTimer);
    combo.addEventListener("pointerenter", cancelTrackClose);
    combo.addEventListener("focusin", cancelTrackClose);
    combo.addEventListener("pointerleave", event => {
      if (combo.isConnected === false || !isOpen() || combo.contains?.(event?.relatedTarget)) return;
      if (isPointerInTriggerMenuBridge(toggle, menu, event)) {
        scheduleDelayedFloatingClose(combo, closeTimer, () => {
          if (combo.isConnected !== false) close();
        }, { delayMs: FLOATING_MENU_BRIDGE_DELAY_MS });
        return;
      }
      close();
    });
  } else {
    bindDelayedFloatingClose(combo, () => {
      if (combo.isConnected !== false) close();
    }, { timerKey: closeTimer });
  }
  combo.addEventListener("focusout", event => {
    if (combo.isConnected === false) return;
    if (!combo.contains(event.relatedTarget)) close();
  });
  select.addEventListener("change", sync);
  sync();
  if (isTrackPicker() && field && PERSISTED_OPEN_PICKER.get(owner)?.field === field) {
    open(activeIndex(), { preventScroll: true });
  }
}
