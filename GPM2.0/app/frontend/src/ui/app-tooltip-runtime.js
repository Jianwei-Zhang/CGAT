import { resolveTooltipColors } from "./tooltip-colors.js";

const owners = new WeakMap();
const DENSE_SURFACE = '[data-subview-dense-hit-surface="1"], [data-main-dense-hit-surface="1"], [data-final-path-dense-hit-surface="1"]';
const ATTRIBUTES = ["data-app-tooltip", "data-final-path-tooltip", "data-member-tooltip", "data-subview-band-tooltip"];
let nextId = 0;
const element = value => value?.nodeType === 3 ? value.parentElement : value;
const contains = (root, node) => root === node || Boolean(root?.contains?.(node));
const point = event => ({ x: Number(event.clientX || 0), y: Number(event.clientY || 0) });
const rect = node => node?.getBoundingClientRect?.();
const inside = (p, r) => Boolean(r && p.x >= r.left && p.x <= r.right && p.y >= r.top && p.y <= r.bottom);

// Opt in only name-completion targets; never infer this policy for details/icons.
function needsNameCompletion(node, text) {
  const selector = node.getAttribute("data-app-tooltip-overflow");
  if (selector == null) return true;
  const label = selector ? node.querySelector?.(selector) : node;
  if (!label) return false;
  const normalize = value => String(value ?? "").replace(/\s+/g, " ").trim();
  const visible = label.matches?.("input, textarea") ? label.value : label.textContent;
  // Presentation may already have shortened the source name before CSS layout.
  if (normalize(visible) !== normalize(text)) return true;
  return (label.clientWidth > 0 && label.scrollWidth > label.clientWidth)
    || (label.clientHeight > 0 && label.scrollHeight > label.clientHeight);
}

function payload(node) {
  for (const attribute of ATTRIBUTES) {
    const text = node?.getAttribute?.(attribute);
    if (text) {
      if (attribute === "data-app-tooltip" && !needsNameCompletion(node, text)) return "";
      return attribute === "data-subview-band-tooltip" ? text.replaceAll(" | ", "\n").replaceAll(" · ", "\n") : text;
    }
  }
  const desc = [...(node?.children || [])].find(child => String(child.tagName).toLowerCase() === "desc" && child.hasAttribute?.("data-app-tooltip-source"));
  return String(desc?.textContent || "").replaceAll(" | ", "\n");
}

export function findAppTooltipTarget(target) {
  for (let node = element(target); node?.getAttribute; node = node.parentElement) {
    if (node.matches?.(".assembly-track-role-marker")) {
      return payload(node) ? node : null;
    }
    if (
      node.matches?.(".app-tooltip, .settings-help.is-open, .assembly-track-combo-menu, .is-track-picker.is-open")
      || (node.getAttribute("aria-expanded") === "true" && node.classList?.contains?.("assembly-support-dataset-toggle"))
    ) return null;
    if (payload(node)) return node;
    // SVG labels and the painted rectangle share the same object/description.
    if (String(node.tagName || "").toLowerCase() === "g") {
      for (const shape of node.children || []) {
        if (String(shape.tagName).toLowerCase() === "rect" && payload(shape)) return shape;
      }
    }
  }
  return null;
}

export function tooltipPosition({ x, y, width, height, viewportWidth, viewportHeight }) {
  const margin = 8, offset = 14;
  const left = x + offset + width <= viewportWidth - margin ? x + offset : x - offset - width;
  const top = y + offset + height <= viewportHeight - margin ? y + offset : y - offset - height;
  return { left: Math.max(margin, Math.min(left, viewportWidth - width - margin)),
    top: Math.max(margin, Math.min(top, viewportHeight - height - margin)) };
}

// A geometric corridor, not a close timer. It lets the pointer cross the 14px
// gap and enter/select/scroll the panel without making unrelated hover sticky.
export function inTooltipCorridor(p, anchor, panelRect) {
  if (!anchor || !panelRect) return false;
  if (inside(p, panelRect)) return true;
  if (inside(anchor, panelRect)) return false;
  if (p.x < Math.min(anchor.x, panelRect.left) - 3 || p.x > Math.max(anchor.x, panelRect.right) + 3
    || p.y < Math.min(anchor.y, panelRect.top) - 3 || p.y > Math.max(anchor.y, panelRect.bottom) + 3) return false;
  const x = Math.max(panelRect.left, Math.min(anchor.x, panelRect.right));
  const y = Math.max(panelRect.top, Math.min(anchor.y, panelRect.bottom));
  const horizontal = Math.abs(x - anchor.x) >= Math.abs(y - anchor.y);
  const points = horizontal
    ? [{ x: anchor.x, y: anchor.y - 3 }, { x, y: panelRect.top }, { x, y: panelRect.bottom }, { x: anchor.x, y: anchor.y + 3 }]
    : [{ x: anchor.x - 3, y: anchor.y }, { x: panelRect.left, y }, { x: panelRect.right, y }, { x: anchor.x + 3, y: anchor.y }];
  let positive = false, negative = false;
  for (let i = 0; i < points.length; i++) {
    const a = points[i], b = points[(i + 1) % points.length];
    const cross = (b.x - a.x) * (p.y - a.y) - (b.y - a.y) * (p.x - a.x);
    if (cross > .001) positive = true;
    if (cross < -.001) negative = true;
  }
  return !(positive && negative);
}

function eventOwner(root) {
  const doc = root?.nodeType === 9 ? root : root?.ownerDocument;
  return { doc, events: doc?.addEventListener ? doc : root };
}

export function bindAppTooltips(root = globalThis.document) {
  const { doc, events } = eventOwner(root);
  if (!events?.addEventListener || !doc?.createElement) return null;
  if (owners.has(events)) { owners.get(events).refresh(); return owners.get(events); }
  const win = doc.defaultView || globalThis.window;
  const panel = doc.createElement("div");
  panel.className = "app-tooltip is-hidden";
  panel.id = `app-tooltip-${++nextId}`;
  panel.setAttribute("role", "tooltip"); panel.setAttribute("aria-hidden", "true");
  let active = null, suppressed = null, bridge = null, dragging = false;
  const cleanups = [];
  const listen = (owner, type, callback, capture = true) => {
    owner?.addEventListener?.(type, callback, capture);
    cleanups.push(() => owner?.removeEventListener?.(type, callback, capture));
  };
  const removeDescription = node => {
    const value = String(node?.getAttribute?.("aria-describedby") || "").split(/\s+/).filter(id => id && id !== panel.id).join(" ");
    if (value) node.setAttribute("aria-describedby", value); else node?.removeAttribute?.("aria-describedby");
  };
  const hide = ({ suppress = false } = {}) => {
    if (!suppress) suppressed = null;
    else if (active) suppressed = active.node;
    removeDescription(active?.node);
    active = null; bridge = null;
    panel.classList.add("is-hidden"); panel.setAttribute("aria-hidden", "true");
  };
  const viewport = () => ({ width: Number(win?.innerWidth || doc.documentElement?.clientWidth || 0),
    height: Number(win?.innerHeight || doc.documentElement?.clientHeight || 0) });
  const mount = node => {
    const dialog = node.closest?.("dialog[open]");
    const surface = dialog || doc.body || root;
    if (panel.parentElement !== surface) surface.append(panel);
    return surface;
  };
  const writeText = (node, text) => {
    const measures = [...text.matchAll(/\b\d[\d,]*(?:\.\d+)?[ \t]*bp\b/g)];
    if (!measures.length) { node.textContent = text; return; }
    node.textContent = "";
    let end = 0;
    for (const match of measures) {
      if (match.index > end) node.append(doc.createTextNode(text.slice(end, match.index)));
      const measure = doc.createElement("span");
      measure.className = "app-tooltip-measure"; measure.textContent = match[0];
      node.append(measure); end = match.index + match[0].length;
    }
    if (end < text.length) node.append(doc.createTextNode(text.slice(end)));
  };
  const render = text => {
    panel.style.width = ""; // A new payload must not inherit the previous fitted width.
    const lines = text.split("\n");
    if (lines.length < 2) { writeText(panel, text); return; }
    const title = doc.createElement("strong"), body = doc.createElement("span");
    title.className = "app-tooltip-heading"; writeText(title, lines.shift());
    body.className = "app-tooltip-body"; writeText(body, "\n" + lines.join("\n"));
    panel.replaceChildren(title, body);
  };
  const fitWidth = () => {
    if (!doc.createRange || !win?.getComputedStyle) return;
    const range = doc.createRange();
    range.selectNodeContents(panel);
    const bounds = rect(panel);
    let right = 0;
    for (const fragment of range.getClientRects()) {
      if (fragment.width > 0 && fragment.height > 0) right = Math.max(right, fragment.right - bounds.left);
    }
    if (!right) return;
    const style = win.getComputedStyle(panel);
    const borderLeft = parseFloat(style.borderLeftWidth) || 0;
    const borderRight = parseFloat(style.borderRightWidth) || 0;
    const scrollbar = Math.max(0, panel.offsetWidth - panel.clientWidth - borderLeft - borderRight);
    // max-content capped by max-width can leave a large blank tail after a word
    // wraps. Keep the rendered lines, padding and scrollbar, not the unused cap.
    // offsetWidth can round DOWN the natural width (399.406px -> 399px),
    // causing a whole heading to wrap again. Preserve fractional geometry and
    // round the cap up too; CSS max-width still enforces the viewport limit.
    const cap = Math.ceil(bounds.width ?? panel.offsetWidth);
    const width = Math.min(cap, Math.ceil(right + (parseFloat(style.paddingRight) || 0) + borderRight + scrollbar) + 1);
    panel.style.width = `${width}px`;
  };
  const place = (anchor, keyboard = false) => {
    const view = viewport();
    const above = keyboard ? anchor.top - 14 : anchor.y - 22;
    const below = keyboard ? view.height - anchor.bottom - 14 : view.height - anchor.y - 22;
    panel.style.maxHeight = `${Math.max(1, Math.min(view.height - 16, Math.max(above, below)))}px`;
    fitWidth();
    const width = panel.offsetWidth, height = panel.offsetHeight;
    // Keyboard has no meaningful pointer coordinates; anchor below the control.
    const position = keyboard
      ? { left: Math.max(8, Math.min(anchor.left, view.width - width - 8)),
          top: Math.max(8, anchor.bottom + 6 + height <= view.height - 8 ? anchor.bottom + 6 : anchor.top - height - 6) }
      : tooltipPosition({ ...anchor, width, height, viewportWidth: view.width, viewportHeight: view.height });
    panel.style.left = `${position.left}px`; panel.style.top = `${position.top}px`;
  };
  const paint = node => Object.assign(panel.style, resolveTooltipColors(node, {
    dark: doc.documentElement?.getAttribute?.("data-theme") === "dark",
    getStyle: win?.getComputedStyle?.bind(win),
  }));
  const show = (node, event, keyboard = false) => {
    if (!node || node.isConnected === false || dragging || Number(event.buttons || 0) !== 0) return;
    if (node === suppressed || node.closest?.(".settings-help.is-open")) return;
    const text = payload(node); if (!text) return;
    if (active?.node === node) return; // Stable placement, including child/label traversal.
    hide(); suppressed = null;
    const surface = mount(node);
    render(text); paint(node);
    panel.classList.remove("is-hidden"); panel.setAttribute("aria-hidden", "false");
    const existing = String(node.getAttribute("aria-describedby") || "").split(/\s+/).filter(Boolean);
    node.setAttribute("aria-describedby", [...new Set([...existing, panel.id])].join(" "));
    const anchor = keyboard ? rect(node) || { left: 8, top: 8, bottom: 8 } : point(event);
    active = { node, text, keyboard, anchor, surface };
    bridge = keyboard ? null : anchor;
    place(anchor, keyboard);
  };
  const refresh = () => {
    if (suppressed?.isConnected === false) suppressed = null;
    if (!active) return;
    if (active.node.isConnected === false || !contains(active.surface, active.node)
      || active.surface.matches?.("dialog:not([open])") || active.node.closest?.(".settings-help.is-open")) return hide();
    const text = payload(active.node);
    if (!text) return hide();
    if (text !== active.text) { active.text = text; render(text); place(active.anchor, active.keyboard); }
    paint(active.node);
  };
  const pointer = event => {
    if (contains(panel, event.target)) return;
    if (Number(event.buttons || 0) !== 0) { dragging = true; hide({ suppress: true }); return; }
    // Navigation captures release at the route (sometimes outside the window).
    // A band may also reuse one SVG surface for every hit in the corridor.
    dragging = false;
    if (event.type === "pointermove" && suppressed && (
      suppressed.matches?.(DENSE_SURFACE) || suppressed.hasAttribute?.("data-subview-band-tooltip")
      || suppressed.closest?.("[data-final-path-graph-svg]")
    )) suppressed = null;
    const denseSurface = event.target?.closest?.(DENSE_SURFACE);
    if (denseSurface && !payload(denseSurface)) {
      if (active) hide();
      return;
    }
    const node = findAppTooltipTarget(event.target);
    if (node) {
      if (active?.node === node) {
        const text = payload(node);
        if (text && text !== active.text) { hide(); show(node, event); return; }
        bridge = point(event); return;
      }
      if (node !== suppressed) show(node, event);
      return;
    }
    suppressed = null;
    if (active && !inTooltipCorridor(point(event), bridge, rect(panel))) hide();
  };
  listen(events, "pointerover", pointer);
  listen(events, "pointermove", pointer);
  listen(events, "pointerout", event => {
    if (contains(panel, event.relatedTarget) || contains(active?.node, event.relatedTarget)) return;
    if (contains(panel, event.target) && contains(panel, event.relatedTarget)) return;
    if (suppressed && contains(suppressed, event.target)) suppressed = null;
    if (!active) return;
    if (event.relatedTarget == null) return hide();
    const next = findAppTooltipTarget(event.relatedTarget);
    if (next === active.node) return;
    if (next && next !== active.node) { hide(); return; }
    if (!inTooltipCorridor(point(event), bridge, rect(panel))) hide();
  });
  listen(events, "pointerdown", event => {
    if (!contains(panel, event.target)) { dragging = Number(event.buttons || 0) !== 0; hide({ suppress: true }); }
  });
  listen(events, "pointerup", event => {
    dragging = false;
    if (!contains(panel, event.target)) { hide({ suppress: true }); suppressed = findAppTooltipTarget(event.target); }
  });
  listen(events, "pointercancel", () => { dragging = false; hide({ suppress: true }); });
  for (const type of ["click", "contextmenu", "dragstart"]) listen(events, type, event => {
    if (!contains(panel, event.target)) hide({ suppress: true });
  });
  listen(events, "focusin", event => show(findAppTooltipTarget(event.target), event, true));
  listen(events, "focusout", event => {
    if (contains(suppressed, event.target) && !contains(suppressed, event.relatedTarget)) suppressed = null;
    if (active?.keyboard && !contains(active.node, event.relatedTarget) && !contains(panel, event.relatedTarget)) hide();
  });
  listen(events, "keydown", event => { if (event.key === "Escape") hide({ suppress: true }); });
  listen(events, "scroll", event => { if (!contains(panel, event.target)) hide({ suppress: true }); });
  listen(events, "visibilitychange", () => { if (doc.hidden) hide({ suppress: true }); });
  // A newly opened native modal is a separate top-layer owner, never a z-index contest.
  listen(events, "close", event => { if (active?.surface === event.target) hide(); });
  for (const type of ["blur", "resize", "gpm-next:route-refresh"]) listen(win, type, () => { dragging = false; hide({ suppress: true }); }, false);
  const generatedLabels = new WeakMap();
  const describe = scope => {
    const descriptions = [...(scope?.querySelectorAll?.("desc[data-app-tooltip-source]") || [])];
    if (scope?.matches?.("desc[data-app-tooltip-source]")) descriptions.push(scope);
    for (const desc of descriptions) {
      const node = desc.parentElement, existing = node?.getAttribute("aria-label");
      if (node && (!existing || existing === generatedLabels.get(node))) {
        node.setAttribute("aria-label", desc.textContent); generatedLabels.set(node, desc.textContent);
      }
    }
  };
  describe(doc);
  const Observer = win?.MutationObserver;
  const observer = Observer ? new Observer(records => {
    let changed = false;
    for (const record of records) {
      if (contains(panel, record.target)) continue;
      changed = true;
      for (const added of record.addedNodes || []) describe(added);
      if (record.type === "characterData") describe(record.target.parentElement);
      if (record.attributeName === "data-theme") hide();
      if (record.attributeName === "open" && record.target.open && active && !contains(record.target, active.node)) hide();
    }
    if (changed) refresh();
  }) : null;
  observer?.observe(doc.documentElement, { subtree: true, childList: true, characterData: true, attributes: true,
    attributeFilter: [...ATTRIBUTES, "data-app-tooltip-overflow", "data-theme", "open", "class", "style"] });
  const owner = { panel, hide, refresh, destroy() {
    hide(); observer?.disconnect(); for (const cleanup of cleanups) cleanup(); panel.remove?.(); owners.delete(events);
  } };
  owners.set(events, owner);
  return owner;
}

export function hideAppTooltips(root = globalThis.document) {
  const { events } = eventOwner(root); owners.get(events)?.hide();
}
