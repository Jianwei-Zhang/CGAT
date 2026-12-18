// Drop geometry belongs to the rendered destination, not to Main's viewport.
export function resolveSubviewContigDropTarget(node, y, x) {
  const window = node?.closest?.("[data-local-view-window]");
  if (!window || window.hidden || window.inert || window.closest?.("[hidden]")) return null;
  // A blank composition has no coordinate system yet. Its first member starts
  // at the origin of the chosen lane, not at an offset from the Main viewport.
  const empty = node.closest?.("[data-subview-empty-lane]");
  const emptyLane = empty?.dataset?.subviewEmptyLane;
  if (emptyLane === "top" || emptyLane === "bottom") {
    return { kind: "local", surface: empty, window, id: window.dataset.localViewWindow,
      lane: emptyLane, rect: empty.getBoundingClientRect() };
  }
  const surface = node.closest?.(".subview-track-scroll");
  const svg = surface?.querySelector?.("svg[data-subview-drop-top-y]");
  if (!svg) return null;
  const rect = svg.getBoundingClientRect();
  const top = Number(svg.dataset.subviewDropTopY), bottom = Number(svg.dataset.subviewDropBottomY);
  const height = Number(svg.viewBox?.baseVal?.height || svg.getAttribute("height"));
  if (!(rect.height > 0 && height > 0 && bottom > top)) return null;
  const worldY = (y - rect.top) * height / rect.height;
  // Reject rulers and empty card margins, but retain both empty lane targets.
  if (worldY < top - 28 || worldY > bottom + 42) return null;
  const middle = (top + bottom) / 2;
  const lane = worldY < middle ? "top" : "bottom";
  const bounds = surface.getBoundingClientRect();
  const start = lane === "top" ? top - 24 : middle;
  const end = lane === "top" ? middle : bottom + 38;
  const result = {
    kind: "local",
    surface,
    window,
    id: window.dataset.localViewWindow,
    lane,
    rect: {
      left: bounds.left,
      width: bounds.width,
      top: Math.max(bounds.top, rect.top + start * rect.height / height),
      bottom: Math.min(bounds.bottom, rect.top + end * rect.height / height),
    },
  };
  if (Number.isFinite(x)) {
    const clampedX = Math.max(bounds.left, Math.min(bounds.left + bounds.width, x));
    result.indicatorClientX = clampedX;
    const domainSpanBp = Number(surface.dataset?.subviewDomainSpanBp);
    const innerWidth = Number(surface.dataset?.subviewInnerWidth);
    const viewBoxMinX = Number(surface.dataset?.subviewViewboxMinX || 0);
    const windowStartBp = Number(surface.dataset?.subviewWindowStartBp || 0);
    const svgViewBoxWidth = Number(svg.viewBox?.baseVal?.width || svg.getAttribute?.("width") || innerWidth);
    const svgRectWidth = Number(rect.width);
    const svgRectLeft = Number(rect.left);
    if (
      Number.isFinite(domainSpanBp) && domainSpanBp > 0
      && Number.isFinite(innerWidth) && innerWidth > 0
      && Number.isFinite(svgViewBoxWidth) && svgViewBoxWidth > 0
    ) {
      const bpPerPx = domainSpanBp / innerWidth;
      const svgLocalX = Number.isFinite(svgRectWidth) && svgRectWidth > 0 && Number.isFinite(svgRectLeft)
        ? (x - svgRectLeft) * (svgViewBoxWidth / svgRectWidth)
        : (x - bounds.left) + Number(surface.scrollLeft || 0);
      const worldX = (Number.isFinite(viewBoxMinX) ? viewBoxMinX : 0) + svgLocalX;
      result.bpPerPx = bpPerPx;
      result.dropXbp = (Number.isFinite(windowStartBp) ? windowStartBp : 0) + worldX * bpPerPx;
    }
  }
  return result;
}
