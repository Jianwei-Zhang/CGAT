import { dragTargets } from "./source-fragment-drag.js";
import { resolveTrackScrollLeftForViewboxShift } from "./track-viewport.js";
import { resolveSubviewStickyLabelKey } from "./sticky-ctg-label-runtime.js";
import { createSubviewBandCanvasDragPreview } from "./band-canvas-runtime.js";

const MAIN_TRACK_PREVIEW_CLASS = "is-track-drag-preview";
const SUBVIEW_TRACK_PREVIEW_CLASS = "is-subview-track-drag-preview";
const ORIGINAL_POINTS_ATTR = "data-drag-preview-original-points";
const ORIGINAL_TRANSFORM_ATTR = "data-drag-preview-original-transform";
const ORIGINAL_STYLE_TRANSFORM_ATTR = "data-drag-preview-original-style-transform";
const ORIGINAL_X1_ATTR = "data-drag-preview-original-x1";
const ORIGINAL_X2_ATTR = "data-drag-preview-original-x2";
const ORIGINAL_X_ATTR = "data-drag-preview-original-x";
const PREVIEW_GROUP_ATTR = "data-drag-preview-group";
const PREVIEW_BAND_ATTR = "data-drag-preview-band";
const PREVIEW_STICKY_LABEL_ATTR = "data-drag-preview-sticky-label";
const PREVIEW_JUNCTION_LINE_ATTR = "data-drag-preview-junction-line";
const PREVIEW_JUNCTION_LABEL_ATTR = "data-drag-preview-junction-label";
const PREVIEW_ENVELOPE_ATTR = "data-drag-preview-envelope";
const ORIGINAL_WIDTH_ATTR = "data-drag-preview-original-width";
const ORIGINAL_VIEW_BOX_ATTR = "data-drag-preview-original-view-box";
const ORIGINAL_STYLE_WIDTH_ATTR = "data-drag-preview-original-style-width";
const ORIGINAL_NAV_START_ATTR = "data-drag-preview-original-navigation-start";
const ORIGINAL_NAV_END_ATTR = "data-drag-preview-original-navigation-end";
const ORIGINAL_SUBVIEW_VIEWBOX_MIN_X_ATTR = "data-drag-preview-original-subview-viewbox-min-x";
const PREVIEW_ENVELOPE_MIN_X_ATTR = "data-drag-preview-envelope-min-x";
const PREVIEW_ENVELOPE_MAX_X_ATTR = "data-drag-preview-envelope-max-x";
const MISSING_ATTRIBUTE_VALUE = "__gpm_missing_attribute__";
const DENSE_BAND_PREVIEW_KEY = Symbol("denseSubviewBandDragPreview");

function parsePolygonPoints(pointsText) {
  return String(pointsText || "")
    .trim()
    .split(/\s+/)
    .map((token) => token.split(",").map((value) => Number(value)))
    .filter((pair) => pair.length === 2 && Number.isFinite(pair[0]) && Number.isFinite(pair[1]));
}

function stringifyPolygonPoints(points) {
  return points
    .map(([x, y]) => `${Number(x || 0).toFixed(2)},${Number(y || 0).toFixed(2)}`)
    .join(" ");
}

function shiftPolygonEdge(pointsText, edgeIndexes, offsetPx) {
  const points = parsePolygonPoints(pointsText);
  if (!points.length) {
    return String(pointsText || "");
  }
  edgeIndexes.forEach((index) => {
    if (!Array.isArray(points[index])) {
      return;
    }
    points[index][0] = Number(points[index][0] || 0) + Number(offsetPx || 0);
  });
  return stringifyPolygonPoints(points);
}

function applyGroupPreview(groupNode, offsetPx, plan = null) {
  if (plan) { plan.add("group", groupNode, { factor: offsetPx }); return; }
  if (!groupNode) {
    return;
  }
  if (!groupNode.hasAttribute?.(ORIGINAL_TRANSFORM_ATTR)) {
    const originalTransform = groupNode.getAttribute?.("transform");
    groupNode.setAttribute?.(ORIGINAL_TRANSFORM_ATTR, originalTransform === null ? "" : originalTransform);
  }
  const normalizedOffset = Number(offsetPx || 0);
  if (!Number.isFinite(normalizedOffset) || Math.abs(normalizedOffset) < 0.01) {
    const originalTransform = groupNode.getAttribute?.(ORIGINAL_TRANSFORM_ATTR) || "";
    if (originalTransform) {
      groupNode.setAttribute?.("transform", originalTransform);
    } else {
      groupNode.removeAttribute?.("transform");
    }
  } else {
    const originalTransform = groupNode.getAttribute?.(ORIGINAL_TRANSFORM_ATTR) || "";
    groupNode.setAttribute?.("transform", `translate(${normalizedOffset.toFixed(2)} 0)${originalTransform ? ` ${originalTransform}` : ""}`);
  }
  groupNode.setAttribute?.(PREVIEW_GROUP_ATTR, "1");
}

function applyBandPreview(bandNode, edgeIndexes, offsetPx, plan = null, basePoints = null) {
  if (plan) { plan.add("band", bandNode, { edgeIndexes }); return; }
  if (!bandNode) {
    return;
  }
  if (!bandNode.hasAttribute?.(ORIGINAL_POINTS_ATTR)) {
    bandNode.setAttribute?.(ORIGINAL_POINTS_ATTR, bandNode.getAttribute?.("points") || "");
  }
  const originalPoints = bandNode.getAttribute?.(ORIGINAL_POINTS_ATTR) || "";
  bandNode.setAttribute?.("points", basePoints
    ? stringifyPolygonPoints(basePoints.map(([x, y], index) => [x + (edgeIndexes.includes(index) ? Number(offsetPx || 0) : 0), y]))
    : shiftPolygonEdge(originalPoints, edgeIndexes, offsetPx));
  bandNode.setAttribute?.(PREVIEW_BAND_ATTR, "1");
}

function applyStickyLabelPreview(labelNode, offsetPx, plan = null) {
  if (plan) { plan.add("sticky", labelNode, { factor: offsetPx }); return; }
  if (!labelNode) {
    return;
  }
  if (!labelNode.hasAttribute?.(ORIGINAL_STYLE_TRANSFORM_ATTR)) {
    labelNode.setAttribute?.(ORIGINAL_STYLE_TRANSFORM_ATTR, String(labelNode.style?.transform || ""));
  }
  const normalizedOffset = Number(offsetPx || 0);
  labelNode.style.transform = Number.isFinite(normalizedOffset) && Math.abs(normalizedOffset) >= 0.01
    ? `translateX(${normalizedOffset}px)`
    : "";
  labelNode.setAttribute?.(PREVIEW_STICKY_LABEL_ATTR, "1");
}

function applyJunctionLinePreview(lineNode, leftOffsetPx, rightOffsetPx, plan = null) {
  if (plan) { plan.add("line", lineNode, { leftFactor: leftOffsetPx, rightFactor: rightOffsetPx }); return; }
  if (!lineNode) {
    return;
  }
  if (!lineNode.hasAttribute?.(ORIGINAL_X1_ATTR)) {
    lineNode.setAttribute?.(ORIGINAL_X1_ATTR, lineNode.getAttribute?.("x1") || "0");
  }
  if (!lineNode.hasAttribute?.(ORIGINAL_X2_ATTR)) {
    lineNode.setAttribute?.(ORIGINAL_X2_ATTR, lineNode.getAttribute?.("x2") || "0");
  }
  const originalX1 = Number(lineNode.getAttribute?.(ORIGINAL_X1_ATTR) || 0);
  const originalX2 = Number(lineNode.getAttribute?.(ORIGINAL_X2_ATTR) || 0);
  lineNode.setAttribute?.("x1", (originalX1 + Number(leftOffsetPx || 0)).toFixed(2));
  lineNode.setAttribute?.("x2", (originalX2 + Number(rightOffsetPx || 0)).toFixed(2));
  lineNode.setAttribute?.(PREVIEW_JUNCTION_LINE_ATTR, "1");
}

function applyJunctionLabelPreview(labelNode, offsetPx, plan = null) {
  if (plan) { plan.add("text", labelNode, { factor: offsetPx }); return; }
  if (!labelNode) {
    return;
  }
  if (!labelNode.hasAttribute?.(ORIGINAL_X_ATTR)) {
    labelNode.setAttribute?.(ORIGINAL_X_ATTR, labelNode.getAttribute?.("x") || "0");
  }
  const originalX = Number(labelNode.getAttribute?.(ORIGINAL_X_ATTR) || 0);
  labelNode.setAttribute?.("x", (originalX + Number(offsetPx || 0)).toFixed(2));
  labelNode.setAttribute?.(PREVIEW_JUNCTION_LABEL_ATTR, "1");
}

function applyGrtJunctionPreview(host, groupNodes, offsetPx, plan = null) {
  const entryKeys = new Set();
  groupNodes.forEach((groupNode) => {
    const entryKey = String(groupNode.getAttribute?.("data-grt-result-entry-key") || "").trim();
    if (entryKey) {
      entryKeys.add(entryKey);
    }
  });
  if (!entryKeys.size) {
    return;
  }
  const normalizedOffset = Number(offsetPx || 0);
  const junctionNodes = host?.querySelectorAll?.("[data-grt-result-junction]") || [];
  junctionNodes.forEach((junctionNode) => {
    const leftEntryKey = String(
      junctionNode.getAttribute?.("data-grt-result-junction-left-entry-key") || "",
    ).trim();
    const rightEntryKey = String(
      junctionNode.getAttribute?.("data-grt-result-junction-right-entry-key") || "",
    ).trim();
    const leftMatched = entryKeys.has(leftEntryKey);
    const rightMatched = entryKeys.has(rightEntryKey);
    if (!leftMatched && !rightMatched) {
      return;
    }
    const leftOffset = leftMatched ? normalizedOffset : 0;
    const rightOffset = rightMatched ? normalizedOffset : 0;
    if (leftMatched && rightMatched) {
      applyGroupPreview(junctionNode, leftOffset, plan);
      return;
    }
    const lineNodes = junctionNode.querySelectorAll?.("[data-grt-result-junction-line='1']") || [];
    lineNodes.forEach((lineNode) => applyJunctionLinePreview(lineNode, leftOffset, rightOffset, plan));
    const labelOffset = (leftOffset + rightOffset) / 2;
    const labelNodes = junctionNode.querySelectorAll?.("[data-grt-result-junction-label='1']") || [];
    labelNodes.forEach((labelNode) => applyJunctionLabelPreview(labelNode, labelOffset, plan));
  });
}

function applyGrtDisplayEvidencePreview(host, groupNodes, offsetPx, plan = null) {
  const entryKeys = new Set();
  groupNodes.forEach((groupNode) => {
    const entryKey = String(groupNode.getAttribute?.("data-grt-result-entry-key") || "").trim();
    if (entryKey) {
      entryKeys.add(entryKey);
    }
  });
  if (!entryKeys.size) {
    return;
  }
  const evidenceNodes = host?.querySelectorAll?.("[data-grt-display-evidence]") || [];
  evidenceNodes.forEach((evidenceNode) => {
    const sourceEntryKey = String(
      evidenceNode.getAttribute?.("data-grt-display-evidence-source-entry-key") || "",
    ).trim();
    const targetEntryKey = String(
      evidenceNode.getAttribute?.("data-grt-display-evidence-target-entry-key") || "",
    ).trim();
    const edgeIndexes = [];
    if (entryKeys.has(sourceEntryKey)) {
      edgeIndexes.push(0, 1);
    }
    if (entryKeys.has(targetEntryKey)) {
      edgeIndexes.push(2, 3);
    }
    if (edgeIndexes.length) {
      applyBandPreview(evidenceNode, edgeIndexes, offsetPx, plan);
    }
  });
}

function isLabelInsideGroup(labelNode, groupNode) {
  if (!labelNode || !groupNode || typeof groupNode.contains !== "function") {
    return false;
  }
  return groupNode.contains(labelNode);
}

function parseSvgViewBox(value) {
  const parts = String(value || "")
    .trim()
    .split(/\s+/)
    .map(Number);
  if (parts.length !== 4 || parts.some((part) => !Number.isFinite(part))) {
    return null;
  }
  return parts;
}

function formatPreviewMetric(value) {
  return String(Math.round(Number(value || 0) * 100) / 100);
}

function rememberPreviewAttribute(node, originalAttributeName, targetAttributeName) {
  if (!node || node.hasAttribute?.(originalAttributeName)) {
    return;
  }
  const currentValue = node.getAttribute?.(targetAttributeName);
  node.setAttribute?.(
    originalAttributeName,
    currentValue === null ? MISSING_ATTRIBUTE_VALUE : currentValue,
  );
}

function restorePreviewAttribute(node, originalAttributeName, targetAttributeName) {
  if (!node?.hasAttribute?.(originalAttributeName)) {
    return;
  }
  const originalValue = node.getAttribute?.(originalAttributeName);
  if (originalValue === MISSING_ATTRIBUTE_VALUE) {
    node.removeAttribute?.(targetAttributeName);
  } else {
    node.setAttribute?.(targetAttributeName, originalValue || "");
  }
  node.removeAttribute?.(originalAttributeName);
}

function restoreSubviewPreviewEnvelope(host) {
  for (const scrollNode of host?.querySelectorAll?.(".subview-track-scroll") || []) {
    const dense = scrollNode[DENSE_BAND_PREVIEW_KEY];
    dense?.preview?.restore?.();
    delete scrollNode[DENSE_BAND_PREVIEW_KEY];
  }
  const envelopeNodes = host?.querySelectorAll?.(`[${PREVIEW_ENVELOPE_ATTR}='1']`) || [];
  envelopeNodes.forEach((node) => {
    restorePreviewAttribute(node, ORIGINAL_WIDTH_ATTR, "width");
    restorePreviewAttribute(node, ORIGINAL_VIEW_BOX_ATTR, "viewBox");
    restorePreviewAttribute(node, ORIGINAL_X_ATTR, "x");
    restorePreviewAttribute(node, ORIGINAL_NAV_START_ATTR, "data-view-navigation-start-bp");
    restorePreviewAttribute(node, ORIGINAL_NAV_END_ATTR, "data-view-navigation-end-bp");
    restorePreviewAttribute(
      node,
      ORIGINAL_SUBVIEW_VIEWBOX_MIN_X_ATTR,
      "data-subview-viewbox-min-x",
    );
    if (node.hasAttribute?.(ORIGINAL_STYLE_WIDTH_ATTR)) {
      node.style.width = node.getAttribute?.(ORIGINAL_STYLE_WIDTH_ATTR) || "";
      node.removeAttribute?.(ORIGINAL_STYLE_WIDTH_ATTR);
    }
    node.removeAttribute?.(PREVIEW_ENVELOPE_MIN_X_ATTR);
    node.removeAttribute?.(PREVIEW_ENVELOPE_MAX_X_ATTR);
    node.removeAttribute?.(PREVIEW_ENVELOPE_ATTR);
  });
}

function updateDenseEnvelopeBandPreview(scrollNode, groupNodes, offsetPx, minX, width, height) {
  if (!scrollNode?.querySelector?.('[data-subview-dense-hit-surface="1"]')) return null;
  const targets = [...new Map(groupNodes.map((node) => {
    const slot = String(node?.getAttribute?.("data-subview-track-slot") || "").trim();
    const contigId = Number(node?.getAttribute?.("data-subview-contig-id") || 0);
    const entityKey = node?.getAttribute?.("data-subview-composition-entity-key") || "";
    return [`${slot}:${contigId}:${entityKey}`, { slot, contigId, entityKey }];
  }).filter(([, target]) => target.slot && (target.contigId || target.entityKey))).values()];
  if (!targets.length) return null;
  const safeWidth = Math.max(1, Number(width) || 0), safeHeight = Math.max(1, Number(height) || 0);
  let state = scrollNode[DENSE_BAND_PREVIEW_KEY];
  if (!state || state.width !== safeWidth || state.height !== safeHeight) {
    state?.preview?.restore?.();
    const preview = createSubviewBandCanvasDragPreview(scrollNode, [], {
      width: safeWidth, height: safeHeight, denseTargets: targets,
    });
    if (!preview) {
      delete scrollNode[DENSE_BAND_PREVIEW_KEY];
      return null;
    }
    state = scrollNode[DENSE_BAND_PREVIEW_KEY] = { preview, width: safeWidth, height: safeHeight };
  }
  state.preview.draw(Number(offsetPx || 0), [Number(minX || 0), 0, safeWidth, safeHeight]);
  return state.preview;
}

function applySubviewPreviewEnvelope(groupNodes, offsetPx, { pointerClientX = null } = {}) {
  const normalizedOffset = Number(offsetPx || 0);
  if (!Number.isFinite(normalizedOffset)) {
    return undefined;
  }
  const groupsByScroll = new Map();
  groupNodes.forEach((groupNode) => {
    const scrollNode = groupNode.closest?.(
      ".assembly-track-scroll[data-track-role='subview']",
    );
    if (!scrollNode) {
      return;
    }
    const groups = groupsByScroll.get(scrollNode) || [];
    groups.push(groupNode);
    groupsByScroll.set(scrollNode, groups);
  });
  let previewState, denseCommitPreview = null;
  groupsByScroll.forEach((groups, scrollNode) => {
    const canvasLayer = Array.from(
      scrollNode.querySelectorAll?.(
        "[data-track-band-canvas-scene-kind='subview-ctg']",
      ) || [],
    )[0] || Array.from(
      scrollNode.querySelectorAll?.(
        "[data-track-band-canvas-scene-kind='subview-track-pair']",
      ) || [],
    )[0] || scrollNode.querySelector?.("[data-track-band-canvas-scene-kind='subview-composition']") || null;
    const svgNode = Array.from(
      scrollNode.querySelectorAll?.(".subview-track-svg") || [],
    )[0] || null;
    const clipRectNodes = Array.from(
      scrollNode.querySelectorAll?.("[data-subview-band-clip-rect='1']") || [],
    );
    if (!svgNode) {
      return;
    }
    rememberPreviewAttribute(svgNode, ORIGINAL_WIDTH_ATTR, "width");
    rememberPreviewAttribute(svgNode, ORIGINAL_VIEW_BOX_ATTR, "viewBox");
    rememberPreviewAttribute(
      scrollNode,
      ORIGINAL_SUBVIEW_VIEWBOX_MIN_X_ATTR,
      "data-subview-viewbox-min-x",
    );
    if (canvasLayer && !canvasLayer.hasAttribute?.(ORIGINAL_STYLE_WIDTH_ATTR)) {
      canvasLayer.setAttribute?.(ORIGINAL_STYLE_WIDTH_ATTR, String(canvasLayer.style?.width || ""));
    }
    const originalViewBox = parseSvgViewBox(
      svgNode.getAttribute?.(ORIGINAL_VIEW_BOX_ATTR)
      || svgNode.getAttribute?.("viewBox"),
    );
    if (!originalViewBox) {
      return;
    }
    const [baseMinX, baseMinY, baseWidth, baseHeight] = originalViewBox;
    const baseMaxX = baseMinX + baseWidth;
    const storedEnvelopeMinXAttr = scrollNode.getAttribute?.(PREVIEW_ENVELOPE_MIN_X_ATTR);
    const storedEnvelopeMaxXAttr = scrollNode.getAttribute?.(PREVIEW_ENVELOPE_MAX_X_ATTR);
    const storedEnvelopeMinX = storedEnvelopeMinXAttr === null
      ? Number.NaN
      : Number(storedEnvelopeMinXAttr);
    const storedEnvelopeMaxX = storedEnvelopeMaxXAttr === null
      ? Number.NaN
      : Number(storedEnvelopeMaxXAttr);
    const previousMinX = Number.isFinite(storedEnvelopeMinX)
      ? storedEnvelopeMinX
      : baseMinX;
    const previousMaxX = Number.isFinite(storedEnvelopeMaxX)
      ? storedEnvelopeMaxX
      : baseMaxX;
    const previewBounds = groups
      .map((groupNode) => {
        const x = Number(groupNode.getAttribute?.("data-subview-rect-x"));
        const width = Number(groupNode.getAttribute?.("data-subview-rect-width"));
        if (!Number.isFinite(x) || !Number.isFinite(width) || width < 0) {
          return null;
        }
        return {
          left: x + normalizedOffset,
          right: x + width + normalizedOffset,
        };
      })
      .filter(Boolean);
    if (!previewBounds.length) {
      return;
    }
    const previewLeft = Math.min(...previewBounds.map((bounds) => bounds.left));
    const previewRight = Math.max(...previewBounds.map((bounds) => bounds.right));
    const nextMinX = Math.floor(Math.min(previousMinX, baseMinX, previewLeft));
    const nextMaxX = Math.ceil(Math.max(previousMaxX, baseMaxX, previewRight));
    const nextWidth = Math.max(baseWidth, nextMaxX - nextMinX);
    const formattedWidth = formatPreviewMetric(nextWidth);
    const formattedMinX = formatPreviewMetric(nextMinX);
    svgNode.setAttribute?.("width", formattedWidth);
    svgNode.setAttribute?.(
      "viewBox",
      `${formattedMinX} ${formatPreviewMetric(baseMinY)} ${formattedWidth} ${formatPreviewMetric(baseHeight)}`,
    );
    if (canvasLayer) {
      canvasLayer.style.width = `${formattedWidth}px`;
    }
    clipRectNodes.forEach((clipRectNode) => {
      rememberPreviewAttribute(clipRectNode, ORIGINAL_X_ATTR, "x");
      rememberPreviewAttribute(clipRectNode, ORIGINAL_WIDTH_ATTR, "width");
      clipRectNode.setAttribute?.("x", formattedMinX);
      clipRectNode.setAttribute?.("width", formattedWidth);
      clipRectNode.setAttribute?.(PREVIEW_ENVELOPE_ATTR, "1");
    });
    const domainSpan = Number(scrollNode.dataset?.subviewDomainSpanBp);
    const innerWidth = Number(scrollNode.dataset?.subviewInnerWidth);
    const windowStart = Number(scrollNode.dataset?.subviewWindowStartBp || 0);
    if (domainSpan > 0 && innerWidth > 0 && Number.isFinite(windowStart)) {
      rememberPreviewAttribute(scrollNode, ORIGINAL_NAV_START_ATTR, "data-view-navigation-start-bp");
      rememberPreviewAttribute(scrollNode, ORIGINAL_NAV_END_ATTR, "data-view-navigation-end-bp");
      scrollNode.setAttribute?.("data-view-navigation-start-bp", String(windowStart + nextMinX * domainSpan / innerWidth));
      scrollNode.setAttribute?.("data-view-navigation-end-bp", String(windowStart + nextMaxX * domainSpan / innerWidth));
    }
    scrollNode.setAttribute?.("data-subview-viewbox-min-x", formattedMinX);
    scrollNode.setAttribute?.(PREVIEW_ENVELOPE_MIN_X_ATTR, formattedMinX);
    scrollNode.setAttribute?.(PREVIEW_ENVELOPE_MAX_X_ATTR, formatPreviewMetric(nextMaxX));
    svgNode.setAttribute?.(PREVIEW_ENVELOPE_ATTR, "1");
    canvasLayer?.setAttribute?.(PREVIEW_ENVELOPE_ATTR, "1");
    scrollNode.setAttribute?.(PREVIEW_ENVELOPE_ATTR, "1");
    const nextDenseCommitPreview = updateDenseEnvelopeBandPreview(
      scrollNode, groups, normalizedOffset, nextMinX, nextWidth, baseHeight,
    );
    if (nextDenseCommitPreview) denseCommitPreview = nextDenseCommitPreview;

    const viewportWidth = Math.max(0, Number(scrollNode.clientWidth || 0));
    const currentScrollLeft = Math.max(0, Number(scrollNode.scrollLeft || 0));
    let nextScrollLeft = resolveTrackScrollLeftForViewboxShift(
      currentScrollLeft,
      previousMinX,
      nextMinX,
    );
    if (
      viewportWidth > 0
      && pointerClientX !== null
      && pointerClientX !== ""
      && Number.isFinite(Number(pointerClientX))
    ) {
      const viewportRect = scrollNode.getBoundingClientRect?.();
      const viewportLeft = Number(viewportRect?.left);
      const viewportRight = Number(viewportRect?.right);
      const pointerX = Number(pointerClientX);
      if (Number.isFinite(viewportLeft) && Number.isFinite(viewportRight)) {
        if (pointerX < viewportLeft) {
          nextScrollLeft -= viewportLeft - pointerX;
        } else if (pointerX > viewportRight) {
          nextScrollLeft += pointerX - viewportRight;
        }
      }
    }
    const maxScrollLeft = Math.max(0, nextWidth - viewportWidth);
    nextScrollLeft = Math.max(0, Math.min(maxScrollLeft, Math.round(nextScrollLeft)));
    scrollNode.scrollLeft = nextScrollLeft;
    previewState = {
      scrollLeft: nextScrollLeft,
      viewboxMinX: nextMinX,
      viewportLeftX: nextMinX + nextScrollLeft,
      ...(denseCommitPreview ? { denseCommitPreview } : {}),
    };
  });
  return previewState;
}

function clearPreviewNodes(host, previewClassName) {
  host?.classList?.remove?.(previewClassName);
  restoreSubviewPreviewEnvelope(host);
  const previewGroups = host?.querySelectorAll?.(`[${PREVIEW_GROUP_ATTR}='1']`) || [];
  previewGroups.forEach((groupNode) => {
    const originalTransform = groupNode.getAttribute?.(ORIGINAL_TRANSFORM_ATTR) || "";
    if (originalTransform) {
      groupNode.setAttribute?.("transform", originalTransform);
    } else {
      groupNode.removeAttribute?.("transform");
    }
    groupNode.removeAttribute?.(PREVIEW_GROUP_ATTR);
    groupNode.removeAttribute?.(ORIGINAL_TRANSFORM_ATTR);
  });
  const previewBands = host?.querySelectorAll?.(`[${PREVIEW_BAND_ATTR}='1']`) || [];
  previewBands.forEach((bandNode) => {
    const originalPoints = bandNode.getAttribute?.(ORIGINAL_POINTS_ATTR) || "";
    bandNode.setAttribute?.("points", originalPoints);
    bandNode.removeAttribute?.(PREVIEW_BAND_ATTR);
    bandNode.removeAttribute?.(ORIGINAL_POINTS_ATTR);
  });
  const previewStickyLabels = host?.querySelectorAll?.(`[${PREVIEW_STICKY_LABEL_ATTR}='1']`) || [];
  previewStickyLabels.forEach((labelNode) => {
    labelNode.style.transform = labelNode.getAttribute?.(ORIGINAL_STYLE_TRANSFORM_ATTR) || "";
    labelNode.removeAttribute?.(PREVIEW_STICKY_LABEL_ATTR);
    labelNode.removeAttribute?.(ORIGINAL_STYLE_TRANSFORM_ATTR);
  });
  const previewJunctionLines = host?.querySelectorAll?.(`[${PREVIEW_JUNCTION_LINE_ATTR}='1']`) || [];
  previewJunctionLines.forEach((lineNode) => {
    lineNode.setAttribute?.("x1", lineNode.getAttribute?.(ORIGINAL_X1_ATTR) || "0");
    lineNode.setAttribute?.("x2", lineNode.getAttribute?.(ORIGINAL_X2_ATTR) || "0");
    lineNode.removeAttribute?.(PREVIEW_JUNCTION_LINE_ATTR);
    lineNode.removeAttribute?.(ORIGINAL_X1_ATTR);
    lineNode.removeAttribute?.(ORIGINAL_X2_ATTR);
  });
  const previewJunctionLabels = host?.querySelectorAll?.(`[${PREVIEW_JUNCTION_LABEL_ATTR}='1']`) || [];
  previewJunctionLabels.forEach((labelNode) => {
    labelNode.setAttribute?.("x", labelNode.getAttribute?.(ORIGINAL_X_ATTR) || "0");
    labelNode.removeAttribute?.(PREVIEW_JUNCTION_LABEL_ATTR);
    labelNode.removeAttribute?.(ORIGINAL_X_ATTR);
  });
}

function buildTrackPreviewSelector({ trackRole, assemblyCtgId, phasedTrackId = null, phasedTrackItemId = null }) {
  let selector = `[data-track-contig-id="${assemblyCtgId}"][data-track-role="${trackRole}"]`;
  if (String(trackRole || "").trim() === "phased") {
    if (phasedTrackItemId) {
      selector += `[data-track-phased-track-item-id="${phasedTrackItemId}"]`;
    } else if (phasedTrackId) {
      selector += `[data-track-phased-track-id="${phasedTrackId}"]`;
    }
  }
  return selector;
}

function buildTrackBandPreviewSelector({ trackRole, assemblyCtgId, phasedTrackId = null, phasedTrackItemId = null }) {
  let selector = `[data-band-track-role="${trackRole}"][data-band-contig-id="${assemblyCtgId}"]`;
  if (String(trackRole || "").trim() === "phased") {
    if (phasedTrackItemId) {
      selector += `[data-band-phased-track-item-id="${phasedTrackItemId}"]`;
    } else if (phasedTrackId) {
      selector += `[data-band-phased-track-id="${phasedTrackId}"]`;
    }
  }
  return selector;
}

function buildTrackStickyLabelPreviewSelector({ trackRole, assemblyCtgId, isMirror = false, phasedTrackId = null, phasedTrackItemId = null }) {
  const mirrorFlag = isMirror ? "1" : "0";
  let key = `track:${trackRole}:${assemblyCtgId}:${mirrorFlag}`;
  if (String(trackRole || "").trim() === "phased") {
    if (phasedTrackItemId) {
      key += `:item:${phasedTrackItemId}`;
    } else if (phasedTrackId) {
      key += `:track:${phasedTrackId}`;
    }
  }
  return `[data-sticky-label-key="${key}"]`;
}

function applySourceGapPreview(host, groupNodes, offsetPx, plan = null) {
  const keys = new Set(groupNodes.map((node) => node.getAttribute?.("data-source-gap-drag-key")).filter(Boolean));
  if (!keys.size) return;
  for (const line of host.querySelectorAll?.("[data-source-gap-left-key]") || []) {
    const left = keys.has(line.getAttribute?.("data-source-gap-left-key"));
    const right = keys.has(line.getAttribute?.("data-source-gap-right-key"));
    if (left || right) applyJunctionLinePreview(line, left ? offsetPx : 0, right ? offsetPx : 0, plan);
  }
}

export function previewTrackContigDrag(host, payload, plan = null) {
  if (!host) return;
  const { offsetPx } = payload;
  if (!plan) host.classList?.add?.(MAIN_TRACK_PREVIEW_CLASS);
  const allGroups = new Set();
  for (const target of dragTargets(payload)) {
    const { trackRole, assemblyCtgId, phasedTrackId = null, phasedTrackItemId = null } = target;
    const groupNodes = host.querySelectorAll?.(buildTrackPreviewSelector(target)) || [];
    groupNodes.forEach((groupNode) => {
      allGroups.add(groupNode);
      applyGroupPreview(groupNode, offsetPx, plan);
      const stickyLabelNodes = host.querySelectorAll?.(
        buildTrackStickyLabelPreviewSelector({
          trackRole, assemblyCtgId,
          isMirror: groupNode.getAttribute?.("data-track-is-mirror") === "1",
          phasedTrackId, phasedTrackItemId,
        }),
      ) || [];
      stickyLabelNodes.forEach((labelNode) => applyStickyLabelPreview(labelNode, offsetPx, plan));
    });
    const edgeIndexes = String(trackRole || "").trim() === "support" ? [0, 1] : [2, 3];
    const bandNodes = host.querySelectorAll?.(buildTrackBandPreviewSelector(target)) || [];
    bandNodes.forEach((bandNode) => {
      if (bandNode.hasAttribute?.("data-main-dense-hit-surface")) return;
      applyBandPreview(bandNode, bandNode.getAttribute?.("data-main-anchor-edge") ? [0] : edgeIndexes, offsetPx, plan);
    });
  }
  const groups = [...allGroups];
  applySourceGapPreview(host, groups, offsetPx, plan);
  applyGrtJunctionPreview(host, groups, offsetPx, plan);
  applyGrtDisplayEvidencePreview(host, groups, offsetPx, plan);
}

export function clearTrackDragPreview(host) {
  clearPreviewNodes(host, MAIN_TRACK_PREVIEW_CLASS);
}

export function previewSubviewTrackContigDrag(host, payload, plan = null) {
  if (!host) return;
  const { offsetPx, pointerClientX = null } = payload;
  if (!plan) host.classList?.add?.(SUBVIEW_TRACK_PREVIEW_CLASS);
  const allGroups = new Set();
  const bandEdges = new Map();
  const anchorOffsets = new Map();
  for (const { slot, contigId, compositionEntityKey } of dragTargets(payload)) {
    const groupNodes = [...(host.querySelectorAll?.(
      `[data-subview-track-slot="${slot}"][data-subview-contig-id="${contigId}"]`,
    ) || [])].filter((node) => !compositionEntityKey
      || node.getAttribute?.("data-subview-composition-entity-key") === compositionEntityKey);
    groupNodes.forEach((groupNode) => {
      allGroups.add(groupNode);
      applyGroupPreview(groupNode, offsetPx, plan);
      const trackRole = String(groupNode.getAttribute?.("data-subview-track-role") || "").trim();
      if (!trackRole) return;
      const stickyLabelNodes = host.querySelectorAll?.(
        `[data-sticky-label-key="${resolveSubviewStickyLabelKey(groupNode)}"]`,
      ) || [];
      stickyLabelNodes.forEach((labelNode) => applyStickyLabelPreview(labelNode, offsetPx, plan));
      const labelNodes = host.querySelectorAll?.(
        `[data-subview-label-slot="${slot}"][data-subview-label-role="${trackRole}"][data-subview-label-contig-id="${contigId}"]`,
      ) || [];
      labelNodes.forEach((labelNode) => {
        if (!compositionEntityKey && !isLabelInsideGroup(labelNode, groupNode)) applyStickyLabelPreview(labelNode, offsetPx, plan);
      });
    });
    const anchorSelector = plan?.fullRange
      ? '[data-subview-anchor-preview="1"]:not(.subview-anchor-hit-zone):not(.subview-anchor-line[stroke="transparent"])'
      : '[data-subview-anchor-preview="1"]';
    for (const anchor of host.querySelectorAll?.(anchorSelector) || []) {
      if (Number(anchor.getAttribute?.(`data-subview-anchor-${slot}-contig-id`)) !== Number(contigId)) continue;
      if (compositionEntityKey && anchor.getAttribute?.(`data-subview-anchor-${slot}-entity-key`) !== compositionEntityKey) continue;
      const offsets = anchorOffsets.get(anchor) || { top: 0, bottom: 0 };
      offsets[slot] = offsetPx; anchorOffsets.set(anchor, offsets);
    }
    const edgeIndexes = String(slot || "").trim() === "top" ? [0, 1] : [2, 3];
    const bandSelector = String(slot || "").trim() === "top"
      ? `[data-subview-top-contig-id="${contigId}"]`
      : `[data-subview-bottom-contig-id="${contigId}"]`;
    for (const band of host.querySelectorAll?.(bandSelector) || []) {
      const entityAttr = slot === "top" ? "data-subview-top-entity-key" : "data-subview-bottom-entity-key";
      if (compositionEntityKey && band.getAttribute?.(entityAttr) !== compositionEntityKey) continue;
      const edges = bandEdges.get(band) || new Set();
      edgeIndexes.forEach((index) => edges.add(index));
      bandEdges.set(band, edges);
    }
  }
  // A band can touch two moving fragments; update both ends from its original
  // points in one pass rather than overwriting the first endpoint's preview.
  for (const [band, edges] of bandEdges) applyBandPreview(band, [...edges], offsetPx, plan);
  for (const [anchor, offsets] of anchorOffsets) applyJunctionLinePreview(anchor, offsets.top, offsets.bottom, plan);
  const groups = [...allGroups];
  applySourceGapPreview(host, groups, offsetPx, plan);
  applyGrtJunctionPreview(host, groups, offsetPx, plan);
  applyGrtDisplayEvidencePreview(host, groups, offsetPx, plan);
  return plan ? null : applySubviewPreviewEnvelope(groups, offsetPx, { pointerClientX });
}

export function clearSubviewTrackDragPreview(host) {
  clearPreviewNodes(host, SUBVIEW_TRACK_PREVIEW_CLASS);
}

export function __testShiftPolygonEdge(pointsText, edgeIndexes, offsetPx) {
  return shiftPolygonEdge(pointsText, edgeIndexes, offsetPx);
}


// Compile only DOM ownership/endpoint relationships, not scientific evidence or
// persisted positions. A plan belongs to one gesture and one rendered graph.
export function compileTrackDragPreview(host, payload, { subview = false, fullRange = false } = {}) {
  const byNode = new Map();
  const actions = [];
  let cachedSkipBandNodes = null, cachedHideInactiveAnchors = false, filteredActions = null;
  const plan = {
    actions,
    fullRange,
    add(kind, node, details) {
      if (!node) return;
      const previous = byNode.get(node);
      if (previous?.kind === "band" && kind === "band") {
        previous.edgeIndexes = [...new Set([...previous.edgeIndexes, ...details.edgeIndexes])];
        return;
      }
      const action = { kind, node, ...details };
      action.hiddenDuringDrag = (kind === "line" || kind === "band") && (
        node.classList?.contains("subview-anchor-hit-zone")
        || (node.classList?.contains("subview-anchor-line") && node.getAttribute?.("stroke") === "transparent")
      );
      if (kind === "band") action.basePoints = parsePolygonPoints(node.getAttribute?.("points"));
      byNode.set(node, action);
      actions.push(action);
    },
    apply(offsetPx, { skipBandNodes = null, fullRange = false, hideInactiveAnchors = fullRange } = {}) {
      const previewClass = subview ? SUBVIEW_TRACK_PREVIEW_CLASS : MAIN_TRACK_PREVIEW_CLASS;
      if (!host.classList?.contains?.(previewClass)) host.classList?.add?.(previewClass);
      if (!filteredActions || cachedSkipBandNodes !== skipBandNodes || cachedHideInactiveAnchors !== hideInactiveAnchors) {
        cachedSkipBandNodes = skipBandNodes;
        cachedHideInactiveAnchors = hideInactiveAnchors;
        filteredActions = actions.filter(action => !(hideInactiveAnchors && action.hiddenDuringDrag)
          && !(action.kind === "band" && skipBandNodes?.has(action.node)));
      }
      for (const action of filteredActions) {
        const { kind, node, factor = 1 } = action;
        if (kind === "group") applyGroupPreview(node, offsetPx * factor);
        else if (kind === "sticky") applyStickyLabelPreview(node, offsetPx * factor);
        else if (kind === "band") applyBandPreview(node, action.edgeIndexes, offsetPx, null, action.basePoints);
        else if (kind === "line") applyJunctionLinePreview(node, offsetPx * action.leftFactor, offsetPx * action.rightFactor);
        else if (kind === "text") applyJunctionLabelPreview(node, offsetPx * factor);
      }
    },
    clear() { clearPreviewNodes(host, subview ? SUBVIEW_TRACK_PREVIEW_CLASS : MAIN_TRACK_PREVIEW_CLASS); },
  };
  const preview = subview ? previewSubviewTrackContigDrag : previewTrackContigDrag;
  preview(host, { ...payload, offsetPx: 1 }, plan);
  return plan;
}
