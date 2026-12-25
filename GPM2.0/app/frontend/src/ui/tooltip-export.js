// Apply only to a detached export clone. Live objects use app-owned tooltips.
export function restoreSvgTooltipTitles(clone) {
  const transient = "[data-final-path-dense-hit-surface], [data-subview-dense-hit-surface], [data-main-dense-hit-surface], "
    + "[data-final-path-dense-hover-proxy], [data-subview-dense-hover-proxy], [data-main-dense-hover-proxy]";
  for (const node of clone.querySelectorAll(transient)) node.remove();
  for (const group of clone.querySelectorAll("[data-fp-ref-scene-id]")) group.removeAttribute("data-fp-ref-scene-id");
  const restored = new Set();
  const restore = (node, text) => {
    if (!node || !text || restored.has(node) || node.querySelector?.(":scope > title")) return;
    const title = node.ownerDocument.createElementNS("http://www.w3.org/2000/svg", "title");
    title.textContent = text; node.append(title); restored.add(node);
  };
  for (const attribute of ["data-final-path-tooltip", "data-app-tooltip", "data-member-tooltip", "data-subview-band-tooltip"]) {
    for (const node of clone.querySelectorAll(`[${attribute}]`)) {
      if (node.matches?.(".subview-anchor-hit-zone")) continue;
      restore(node, node.getAttribute(attribute));
    }
  }
  for (const desc of clone.querySelectorAll("desc[data-app-tooltip-source]")) restore(desc.parentElement, desc.textContent);
  return clone;
}
