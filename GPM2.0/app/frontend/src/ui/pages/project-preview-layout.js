import { markerBarRect } from "./assembly/end-marker-projection.js";
import { layoutProjectPreviewPath } from "./assembly/final-path-visual-layout.js";

// Display-only wrappers: the cached scientific model and its local domains stay
// untouched. Include every card, even when folded or outside the viewport.
const sharedCards = new WeakMap();
const displayCardCache = new WeakMap();
export function projectPreviewDisplayCards(cards = []) {
  if (sharedCards.has(cards)) return sharedCards.get(cards);
  // Common bp/pixel scale, but no project-wide leading blank borrowed from
  // another chromosome's negative overhang. The largest complete local span
  // includes every Reference/source/path, even offscreen or folded cards.
  const span = cards.reduce((span, card) => Math.max(span, card.domain.end - card.domain.start), 1);
  const result = cards.map(card => {
    const domain = { start: card.domain.start, end: card.domain.start + span };
    const previous = displayCardCache.get(card);
    if (previous?.domain.start === domain.start && previous.domain.end === domain.end) return previous;
    const display = { ...card, domain };
    displayCardCache.set(card, display);
    return display;
  });
  sharedCards.set(cards, result);
  return result;
}

// Presentation only: Final Path owns the visual positions (including its short
// segment floor). Source metadata and biological coordinates remain untouched.
export function layoutProjectPreviewCard(card, viewportWidth) {
  const width = Math.max(0, Number(viewportWidth) || 0);
  const scale = width / Math.max(1, card.domain.end - card.domain.start);
  const paths = new Map(card.paths.map(path => [path.name,
    layoutProjectPreviewPath(path.parts, width, card.domain)]));
  for (const path of card.paths) path.parts.forEach((part, i) => {
    if (!part.marks?.length) return;
    const bar = paths.get(path.name)[i];
    bar.marks = part.marks.map(m => ({ kind: m.kind, ...markerBarRect(m, part.length, bar) }));
  });
  const contextPath = card.paths.find(path => path.parts.length);
  const contextLayouts = contextPath && paths.get(contextPath.name);
  const project = position => {
    if (!contextPath) return (position - card.domain.start) * scale;
    const index = contextPath.parts.findIndex(part => position <= part.start + part.length);
    if (index < 0) {
      const last = contextPath.parts.at(-1), layout = contextLayouts.at(-1);
      return layout.x + layout.width + (position - last.start - last.length) * scale;
    }
    const part = contextPath.parts[index], layout = contextLayouts[index];
    if (position < part.start) return layout.x + (position - part.start) * scale;
    return layout.x + (position - part.start) / part.length * layout.width;
  };
  const clip = (start, end) => {
    const x = Math.min(width, Math.max(0, start));
    return { x, width: Math.max(0, Math.min(width, end) - x) };
  };
  const adopted = (patch, reference = false) => {
    const part = patch.part, layout = paths.get(part.pathName)?.[part.index];
    if (!layout || !(part.length > 0)) return null;
    const source = part.source;
    const offset = reference ? 0 : source?.orient === "-"
      ? source.end - (patch.coveredEnd ?? source.end)
      : (patch.coveredStart ?? source?.start ?? 0) - (source?.start ?? 0);
    const x = layout.x + offset / part.length * layout.width;
    return { ...clip(x, x + (patch.end - patch.start) / part.length * layout.width), patch };
  };
  const body = (start, length, patches, reference = false) => {
    const highlights = patches.map(patch => adopted(patch, reference)).filter(Boolean);
    if (!highlights.length) return { ...clip(project(start), project(start + length)), highlights };
    // Preserve unused source tails, but never extrapolate an 8px tiny donor's
    // enlarged scale over its entire chromosome-length body. Each adopted use
    // gets its own exact path mapping, including repeated and reversed uses.
    const before = Math.max(0, Math.min(...patches.map(patch => patch.start)));
    const after = Math.max(0, length - Math.max(...patches.map(patch => patch.end)));
    return { ...clip(Math.min(...highlights.map(part => part.x)) - before * scale,
      Math.max(...highlights.map(part => part.x + part.width)) + after * scale), highlights };
  };
  const reference = card.reference || { start: 0, reverse: false };
  const refPatches = card.refHighlights.map(patch => ({ ...patch,
    start: reference.reverse ? card.refLength - patch.end : patch.start,
    end: reference.reverse ? card.refLength - patch.start : patch.end }));
  const refBar = body(reference.start, card.refLength, refPatches, true);
  if (card.hasReference && reference.marks?.length && card.refLength > 0) {
    const refStart = Math.max(card.domain.start, reference.start);
    const refEnd = Math.min(card.domain.end, reference.start + card.refLength);
    if (refEnd > refStart && refBar.width > 0) {
      const visibleStartLocal = refStart - reference.start;
      const visibleEndLocal = refEnd - reference.start;
      const visibleSpan = Math.max(1, visibleEndLocal - visibleStartLocal);
      const visibleMarks = reference.marks.filter(m => m.end > visibleStartLocal && m.start < visibleEndLocal);
      if (visibleMarks.length) {
        const anchors = [[visibleStartLocal, refBar.x], [visibleEndLocal, refBar.x + refBar.width],
          ...refBar.highlights
            .filter(h => h.patch.end > visibleStartLocal && h.patch.start < visibleEndLocal)
            .flatMap(h => [
              [Math.max(visibleStartLocal, h.patch.start), h.x],
              [Math.min(visibleEndLocal, h.patch.end), h.x + h.width],
            ])].sort((a, b) => a[0] - b[0]);
        const monotone = anchors.every((p, i) => !i || anchors[i - 1][1] <= p[1]);
        const position = bp => {
          const j = anchors.findIndex(([n]) => n >= bp);
          if (!monotone || j < 0) return refBar.x + (bp - visibleStartLocal) / visibleSpan * refBar.width;
          if (!j || bp === anchors[j][0]) return anchors[j][1];
          const [a, x] = anchors[j - 1], [b, y] = anchors[j];
          return b === a ? x : x + (bp - a) / (b - a) * (y - x);
        };
        refBar.marks = visibleMarks.map(m => {
          const start = Math.max(visibleStartLocal, m.start);
          const end = Math.min(visibleEndLocal, m.end);
          return {
            kind: m.kind,
            ...markerBarRect({
              start: position(start) - refBar.x,
              end: position(end) - refBar.x,
            }, refBar.width || 1, refBar),
          };
        });
      }
    }
  }
  return { paths,
    reference: refBar,
    tracks: card.tracks.map(track => track.positioned.map(item => {
      const bar = body(item.start, item.length, item.highlights);
      if (item.marks?.length) {
        // Within an adopted interval, use its enlarged (minimum-pixel) layout;
        // interpolate unused tails instead of stretching the enlarged scale.
        const anchors = [[0, bar.x], [item.length, bar.x + bar.width], ...bar.highlights.flatMap(h =>
          [[h.patch.start, h.x], [h.patch.end, h.x + h.width]])].sort((a,b) => a[0]-b[0]);
        const monotone = anchors.every((p,i) => !i || anchors[i-1][1] <= p[1]);
        const position = bp => {
          const j = anchors.findIndex(([n]) => n >= bp);
          if (!monotone || j < 0) return bar.x + bp/item.length*bar.width;
          if (!j || bp === anchors[j][0]) return anchors[j][1];
          const [a,x] = anchors[j-1], [b,y] = anchors[j];
          return x + (bp-a)/(b-a)*(y-x);
        };
        bar.marks = item.marks.map(m => ({ kind: m.kind, ...markerBarRect({start:position(m.start)-bar.x,
          end:position(m.end)-bar.x}, bar.width || 1, bar) }));
      }
      return bar;
    })) };
}

// Folded previews omit source-only negative-coordinate space, but use the
// exact expanded layout/width. Translate the origin; never refit the path.
export function projectPreviewPathOrigin(card, width, expanded = true) {
  return expanded ? 0 : Math.max(0, -card.domain.start) / Math.max(1, card.domain.end - card.domain.start) * width;
}

const place = (node, layout, origin = 0) => {
  if (!node || !layout) return;
  node.style.left = `${layout.x - origin}px`;
  node.style.width = `${layout.width}px`;
  node.style.minWidth = "0";
};
// Batch each phase across mounted cards: read widths, write geometry, read
// label extents, then write visibility. No per-contig read/write layout loop.
export function syncProjectPreviewCards(entries) {
  const measured = entries.map(([node, card]) => {
    const plot = [...(node.querySelectorAll?.(".project-preview-final-plot, .project-preview-plot") || [])]
      .find(el => (el?.clientWidth || 0) > 0)
      || node.querySelector?.(".project-preview-final-plot")
      || node.querySelector?.(".project-preview-final-plot, .project-preview-plot");
    return { node, card, width: plot?.clientWidth || 0 };
  }).filter(item => item.width > 0);
  const labels = [];
  for (const { node, card, width } of measured) {
    const geometry = layoutProjectPreviewCard(card, width);
    const origin = projectPreviewPathOrigin(card, width, node.dataset?.previewExpanded !== "false");
    const apply = (source, layout) => {
      place(source, layout);
      if (layout?.marks) [...(source?.querySelectorAll("[data-preview-mark]") || [])].forEach((m,i) => place(m,layout.marks[i],layout.x));
      // Context labels were always hidden by CSS. Their complete names stay
      // in the source tooltip/model, so neither labels nor child queries are
      // needed for the overwhelmingly common unused source body.
      if (source?.classList?.contains("is-context")) return;
      [...(source?.querySelectorAll(".project-preview-used") || [])].forEach((patch, index) =>
        place(patch, layout.highlights[index], layout.x));
      const label = source?.querySelector("[data-preview-source-fit-label]");
      if (label) labels.push(label);
    };
    apply(node.querySelector(".project-preview-reference"), geometry.reference);
    [...node.querySelectorAll(".project-preview-source-plots")].forEach((track, trackIndex) => {
      [...track.querySelectorAll(".project-preview-contig")].forEach((source, index) =>
        apply(source, geometry.tracks[trackIndex][index]));
    });
    for (const plot of node.querySelectorAll(".project-preview-final-plot")) {
      const layouts = geometry.paths.get(plot.dataset.finalPathName);
      [...plot.querySelectorAll("[data-final-path-segment]")].forEach((part, index) => {
        const layout = layouts?.[index];
        place(part, layout, origin);
        if (layout?.marks) [...part.querySelectorAll("[data-preview-mark]")].forEach((m,i) => place(m,layout.marks[i],layout.x));
        const label = part.querySelector("[data-final-path-fit-label]");
        if (label) labels.push(label);
      });
    }
  }
  const visibility = labels.map(label => Number(label.scrollWidth || 0) > Number(label.clientWidth || 0) ? "hidden" : "");
  labels.forEach((label, index) => { label.style.visibility = visibility[index]; });
}

// Retained for callers/tests that measure one card in isolation.
export function syncProjectPreviewSources(node, card) {
  syncProjectPreviewCards([[node, card]]);
}
