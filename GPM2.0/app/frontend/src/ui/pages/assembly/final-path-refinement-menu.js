import {
  MANUAL_REFINEMENT_GAP_TOOLS,
  MANUAL_REFINEMENT_TEL_TOOLS,
  MANUAL_REFINEMENT_TEL_TOOL_LABELS,
  MANUAL_REFINEMENT_TOOL_LABELS,
} from "./manual-refinement-state.js";

function normalizeString(value) {
  return String(value ?? "").trim();
}

function sameSessionProject(state, container) {
  if (!container || typeof container !== "object") return false;
  const sessionProjectId = Number(state?.session?.projectId || 0);
  const containerProjectId = Number(container.projectId || 0);
  if (sessionProjectId > 0 && containerProjectId > 0 && sessionProjectId !== containerProjectId) {
    return false;
  }
  const sessionPath = normalizeString(state?.session?.workspacePath);
  const containerPath = normalizeString(container.workspacePath);
  if (sessionPath && containerPath && sessionPath !== containerPath) {
    return false;
  }
  return true;
}

export function resolveAssemblyRefinementScopes(state) {
  if (state?.assembly?.refinementScopes && typeof state.assembly.refinementScopes === "object") {
    return state.assembly.refinementScopes;
  }
  if (sameSessionProject(state, state?.projectExport) && state?.projectExport?.refinementScopes) {
    return state.projectExport.refinementScopes;
  }
  return null;
}

export function resolveAssemblyManualRefinementResults(state) {
  if (Array.isArray(state?.assembly?.manualRefinementResults)) {
    return state.assembly.manualRefinementResults;
  }
  if (sameSessionProject(state, state?.projectExport) && Array.isArray(state?.projectExport?.manualRefinementResults)) {
    return state.projectExport.manualRefinementResults;
  }
  return [];
}

function formatToolLabel(family, tool) {
  const key = normalizeString(tool).toLowerCase();
  if (!key) return "";
  if (family === "tel") {
    return MANUAL_REFINEMENT_TEL_TOOL_LABELS[key] || MANUAL_REFINEMENT_TOOL_LABELS[key] || tool;
  }
  return MANUAL_REFINEMENT_TOOL_LABELS[key] || tool;
}

function isCandidateFilled(family, status) {
  const normalized = normalizeString(status).toLowerCase();
  return family === "tel" ? normalized === "extended" : normalized === "closed";
}

function priorityIndex(family, tool) {
  const key = normalizeString(tool).toLowerCase();
  const order = family === "tel" ? MANUAL_REFINEMENT_TEL_TOOLS : MANUAL_REFINEMENT_GAP_TOOLS;
  const idx = order.indexOf(key);
  return idx >= 0 ? idx : order.length;
}

function sortCandidatesFilledThenPriority(family, candidates) {
  return [...(Array.isArray(candidates) ? candidates : [])].sort((left, right) => {
    const leftFilled = isCandidateFilled(family, left?.status) ? 0 : 1;
    const rightFilled = isCandidateFilled(family, right?.status) ? 0 : 1;
    if (leftFilled !== rightFilled) return leftFilled - rightFilled;
    return priorityIndex(family, left?.tool) - priorityIndex(family, right?.tool);
  });
}

function formatStatusLabel(status, family, isEn) {
  const key = normalizeString(status).toLowerCase();
  if (key === "closed") return isEn ? "Closed" : "已闭合";
  if (key === "extended") return isEn ? "Extended" : "已延伸";
  if (key === "partial") return isEn ? "Partial" : "部分填补";
  if (key === "unfilled" || key === "no_candidate") return isEn ? (family === "tel" ? "Not extended" : "Unfilled") : (family === "tel" ? "未延伸" : "未闭合");
  if (key === "rejected") return isEn ? "Rejected" : "未通过校验";
  if (key === "missing_reads" || key === "input_unavailable") return isEn ? "Missing reads" : "缺少测序数据";
  if (key === "failed") return isEn ? "Failed" : "运行失败";
  return status || (isEn ? "Unavailable" : "不可用");
}

function buildScopeMasksMap(scope) {
  const masks = {};
  for (const [k, v] of Object.entries(scope?.masks || {})) {
    masks[k] = Boolean(v);
  }
  for (const family of ["gap", "tel"]) {
    for (const item of Array.isArray(scope?.tools?.[family]) ? scope.tools[family] : []) {
      const key = `${family}:${item.tool}`;
      if (!(key in masks)) masks[key] = Boolean(item.enabled);
    }
  }
  return masks;
}

function resolveTelSideFromSlot(slot) {
  const match = normalizeString(slot).match(/:([LR])$/);
  return match ? match[1] : "";
}

function collectUnifiedLoci(scopesPayload, { chrName, segment, segmentId, segmentType, index, totalSegments }) {
  const scopes = Array.isArray(scopesPayload?.scopes) ? scopesPayload.scopes : [];
  if (!scopes.length || !chrName) return [];
  const trace = segment?.refinement && typeof segment.refinement === "object" ? segment.refinement : null;
  const traceCandidateId = normalizeString(trace?.candidateId);
  const traceGapId = normalizeString(trace?.gapId);
  const traceEditId = normalizeString(trace?.editId);
  const traceFamily = normalizeString(trace?.family).toLowerCase();
  const traceSide = normalizeString(trace?.side).toUpperCase();
  const traceOriginalGapIds = Array.isArray(trace?.originalGapIds)
    ? trace.originalGapIds.map(normalizeString).filter(Boolean)
    : [];

  const matched = [];
  const seenKeys = new Set();

  const pushLocus = (scope, locus) => {
    const dedupeKey = `${scope.scopeId}::${locus.slot}`;
    if (seenKeys.has(dedupeKey)) return;
    seenKeys.add(dedupeKey);
    const family = normalizeString(locus.family).toLowerCase() === "tel" ? "tel" : "gap";
    matched.push({
      kind: "unified",
      scopeId: normalizeString(scope.scopeId),
      scopeKind: normalizeString(scope.kind),
      slot: normalizeString(locus.slot),
      chr: chrName,
      family,
      side: family === "tel" ? resolveTelSideFromSlot(locus.slot) : "",
      mode: normalizeString(locus.mode) || "priority",
      activeCandidateId: normalizeString(locus.activeCandidateId),
      activeTool: normalizeString(locus.activeTool),
      masks: buildScopeMasksMap(scope),
      candidates: sortCandidatesFilledThenPriority(family, locus.candidates),
    });
  };

  for (const scope of scopes) {
    const loci = Array.isArray(scope?.loci) ? scope.loci : [];
    for (const locus of loci) {
      if (normalizeString(locus?.chr) !== chrName) continue;
      const cands = Array.isArray(locus.candidates) ? locus.candidates : [];
      if (!cands.length) continue;
      const slot = normalizeString(locus.slot);
      const family = normalizeString(locus.family).toLowerCase();

      // 1. Direct match by applied refinement trace on the segment.
      if (trace) {
        const matchesCandidate = Boolean(traceCandidateId) && (
          normalizeString(locus.activeCandidateId) === traceCandidateId
          || cands.some((c) => normalizeString(c?.candidateId) === traceCandidateId)
        );
        const matchesGapSlot = Boolean(traceGapId) && slot === `gap:${traceGapId}`;
        const matchesOriginalGap = traceOriginalGapIds.some((gid) => slot === `gap:${gid}`);
        const matchesTelSlot = traceFamily === "tel" && Boolean(traceSide) && slot === `tel:${chrName}:${traceSide}`;
        const matchesEditId = Boolean(traceEditId) && cands.some((c) => normalizeString(c?.proof?.edit_id) === traceEditId);
        if (matchesCandidate || matchesGapSlot || matchesOriginalGap || matchesTelSlot || matchesEditId) {
          pushLocus(scope, locus);
          continue;
        }
      }

      // 2. Endpoint match for telomere slots (allows re-applying/switching an undone or active terminal locus).
      if (family === "tel" && segmentType === "ctg") {
        const isNonTargetEnd = !normalizeString(locus.activeCandidateId)
          && cands.every((c) => c?.proof?.target === false && !isCandidateFilled("tel", c?.status) && !c?.applied);
        if (isNonTargetEnd) continue;
        const side = resolveTelSideFromSlot(slot);
        if ((side === "L" && index === 0) || (side === "R" && index === totalSegments - 1)) {
          // Only attach to an unrefined endpoint when this tel slot has no other applied segment on the endpoint
          // (or when this segment itself IS the endpoint).
          pushLocus(scope, locus);
          continue;
        }
      }

      // 3. Gap segment match (e.g. an undone or non-adopted auto gap sitting back on Final Path).
      if (family === "gap" && segmentType === "gap") {
        const matchesGap = slot === `gap:${segmentId}`
          || cands.some((c) => normalizeString(c?.proof?.gap_id) === segmentId || normalizeString(c?.proof?.target) === segmentId);
        if (matchesGap) {
          pushLocus(scope, locus);
        }
      }
    }
  }
  return matched;
}

function collectManualLoci(manualResults, { chrName, segment, segmentId }) {
  if (!Array.isArray(manualResults) || !manualResults.length || !chrName) return [];
  const trace = segment?.refinement && typeof segment.refinement === "object" ? segment.refinement : null;
  const traceLocusId = normalizeString(trace?.locusId ?? segment?.locusId ?? segment?.locus_id);

  // Merge candidates across imported batches for the same locusId.
  const byLocusId = new Map();
  for (const batch of manualResults) {
    const batchResultSha = normalizeString(batch?.resultSha256 ?? batch?.result_sha256);
    for (const locus of Array.isArray(batch?.loci) ? batch.loci : []) {
      if (normalizeString(locus?.chr) !== chrName) continue;
      const locusId = normalizeString(locus?.locusId ?? locus?.locus_id);
      if (!locusId) continue;
      const kind = normalizeString(locus?.kind).toLowerCase();
      if (kind === "legacy") continue;
      const family = kind === "gap" ? "gap" : "tel";
      const target = normalizeString(locus?.target);
      if (traceLocusId !== locusId && target !== segmentId) continue;
      const existing = byLocusId.get(locusId) || {
        kind: "manual",
        locusId,
        chr: chrName,
        family,
        locusKind: kind,
        side: kind === "tel_left" ? "L" : kind === "tel_right" ? "R" : "",
        target,
        activeTool: "",
        activeResultSha256: "",
        adoptionState: "",
        adoptionRevision: 0,
        candidates: [],
      };
      const rev = Number(locus?.adoptionRevision ?? locus?.adoption_revision ?? 0);
      if (rev >= existing.adoptionRevision) {
        existing.adoptionRevision = rev;
        existing.adoptionState = normalizeString(locus?.adoptionState ?? locus?.adoption_state);
        existing.activeTool = normalizeString(locus?.activeTool ?? locus?.active_tool);
        existing.activeResultSha256 = normalizeString(locus?.activeResultSha256 ?? locus?.active_result_sha256);
      }
      for (const cand of Array.isArray(locus?.candidates) ? locus.candidates : []) {
        const tool = normalizeString(cand?.tool).toLowerCase();
        if (!tool) continue;
        const resultSha256 = normalizeString(cand?.resultSha256 ?? cand?.result_sha256) || batchResultSha;
        const dup = existing.candidates.find((item) => item.tool === tool && item.resultSha256 === resultSha256);
        if (!dup) {
          existing.candidates.push({
            tool,
            status: normalizeString(cand?.status).toLowerCase(),
            resultSha256,
            switchable: cand?.switchable === true,
            patchLength: Number(cand?.patch?.length ?? cand?.patchLength ?? 0) || null,
          });
        }
      }
      byLocusId.set(locusId, existing);
    }
  }

  return [...byLocusId.values()]
    .filter((entry) => entry.candidates.length > 0)
    .map((entry) => ({
      ...entry,
      candidates: sortCandidatesFilledThenPriority(entry.family, entry.candidates),
    }));
}

export function resolveFinalPathSegmentRefinementLoci({
  state,
  finalPathEntry,
  chrName,
  segmentId,
  segmentType,
}) {
  const segments = Array.isArray(finalPathEntry?.segments) ? finalPathEntry.segments : [];
  const index = segments.findIndex((seg) => normalizeString(seg?.segmentId) === segmentId);
  if (index < 0) return [];
  const segment = segments[index];
  const resolvedChr = normalizeString(chrName || finalPathEntry?.chrName);
  const resolvedType = normalizeString(segmentType || segment?.type).toLowerCase();
  const scopesPayload = resolveAssemblyRefinementScopes(state);
  const manualResults = resolveAssemblyManualRefinementResults(state);

  const unified = collectUnifiedLoci(scopesPayload, {
    chrName: resolvedChr,
    segment,
    segmentId,
    segmentType: resolvedType,
    index,
    totalSegments: segments.length,
  });
  const manual = collectManualLoci(manualResults, {
    chrName: resolvedChr,
    segment,
    segmentId,
  });

  // Avoid duplicate entries if a manual scope is represented in both structures for the same segment.
  if (unified.length && manual.length) {
    const unifiedManualIds = new Set(
      unified
        .filter((u) => u.scopeId.startsWith("manual:"))
        .map((u) => u.slot),
    );
    const dedupedManual = manual.filter((m) => !unifiedManualIds.has(`${m.family}:${m.locusId}`));
    return [...unified, ...dedupedManual];
  }
  return [...unified, ...manual];
}

function formatCandidateSuffix(locus, cand, isEn) {
  const filled = isCandidateFilled(locus.family, cand.status);
  if (!filled) {
    return ` (${formatStatusLabel(cand.status, locus.family, isEn)})`;
  }
  const parts = [];
  const proof = cand?.proof && typeof cand.proof === "object" ? cand.proof : {};
  const deltaBp = proof.accepted_delta_bp ?? proof.patch?.length ?? cand.patchLength ?? null;
  if (Number.isFinite(Number(deltaBp)) && Number(deltaBp) > 0) {
    parts.push(`+${Number(deltaBp).toLocaleString("en-US")} bp`);
  }
  const repeats = proof.after?.repeat_count ?? proof.tel_evidence?.repeat_count ?? null;
  if (Number.isFinite(Number(repeats)) && Number(repeats) > 0) {
    parts.push(`${Number(repeats)}x`);
  }
  if (cand.hydrated === false) {
    parts.push(isEn ? "patch missing" : "缺少序列");
  }
  return parts.length ? ` (${parts.join(" · ")})` : "";
}

function formatLocusSubmenuLabel(locus, hasBothTelSides, isEn) {
  const activeLabel = locus.activeTool ? formatToolLabel(locus.family, locus.activeTool) : "";
  const isUndone = locus.kind === "unified"
    ? locus.mode === "none" || !locus.activeCandidateId
    : locus.adoptionState !== "active" || !locus.activeTool;
  let base;
  if (hasBothTelSides && locus.family === "tel") {
    base = locus.side === "L"
      ? (isEn ? "Left Telomere Version" : "左端粒精修版本")
      : (isEn ? "Right Telomere Version" : "右端粒精修版本");
  } else {
    base = isEn ? "Refinement Version" : "精修版本";
  }
  if (activeLabel && !isUndone) {
    return `${base} (${activeLabel})`;
  }
  return `${base} (${isEn ? "Not applied" : "未生效"})`;
}

export function buildFinalPathRefinementMenuItems({
  host,
  store,
  state,
  finalPathEntry,
  chrName,
  segmentId,
  segmentType,
  actions = {},
}) {
  if (typeof actions.applyFinalPathRefinementSelection !== "function") {
    return [];
  }
  const loci = resolveFinalPathSegmentRefinementLoci({
    state,
    finalPathEntry,
    chrName,
    segmentId,
    segmentType,
  });
  if (!loci.length) return [];

  const isEn = state?.locale === "en";
  const hasBothTelSides = loci.some((l) => l.family === "tel" && l.side === "L")
    && loci.some((l) => l.family === "tel" && l.side === "R");

  return loci.map((locus) => {
    const children = [];
    for (const cand of locus.candidates) {
      const toolLabel = formatToolLabel(locus.family, cand.tool);
      const filled = isCandidateFilled(locus.family, cand.status);
      const suffix = formatCandidateSuffix(locus, cand, isEn);

      if (locus.kind === "unified") {
        const isActive = Boolean(locus.activeCandidateId) && locus.activeCandidateId === cand.candidateId;
        const missingBytes = cand.hydrated === false;
        const disabled = !filled || missingBytes || isActive;
        const title = isActive
          ? (isEn ? "Currently active version" : "当前生效版本")
          : missingBytes
            ? (isEn
              ? "Patch bytes unavailable in Light package; import the full refinement bundle on Home first"
              : "Light 预览包缺少序列，请先在首页导入完整精修补丁包")
            : (!filled ? formatStatusLabel(cand.status, locus.family, isEn) : "");
        children.push({
          label: `${isActive ? "✓ " : ""}${toolLabel}${suffix}`,
          disabled,
          title,
          run: async () => {
            const nextMasks = { ...locus.masks, [`${locus.family}:${cand.tool}`]: true };
            await actions.applyFinalPathRefinementSelection(host, store, {
              kind: "unified",
              scopeId: locus.scopeId,
              slot: locus.slot,
              chr: locus.chr,
              family: locus.family,
              action: "pin",
              candidateId: cand.candidateId,
              toolLabel,
              masks: nextMasks,
            });
          },
        });
      } else {
        const isActive = locus.adoptionState === "active"
          && locus.activeTool.toLowerCase() === cand.tool.toLowerCase()
          && (!locus.activeResultSha256 || locus.activeResultSha256 === cand.resultSha256);
        const canSelect = filled && (cand.switchable || locus.adoptionState !== "active") && Boolean(cand.resultSha256);
        const disabled = isActive || !canSelect;
        const title = isActive
          ? (isEn ? "Currently active version" : "当前生效版本")
          : (!filled ? formatStatusLabel(cand.status, locus.family, isEn) : "");
        children.push({
          label: `${isActive ? "✓ " : ""}${toolLabel}${suffix}`,
          disabled,
          title,
          run: async () => {
            await actions.applyFinalPathRefinementSelection(host, store, {
              kind: "manual",
              locusId: locus.locusId,
              chr: locus.chr,
              family: locus.family,
              action: "switch",
              resultSha256: cand.resultSha256,
              tool: cand.tool,
              toolLabel,
              expectedRevision: locus.adoptionRevision,
            });
          },
        });
      }
    }

    if (locus.kind === "unified") {
      const hasHydratedFilled = locus.candidates.some(
        (c) => isCandidateFilled(locus.family, c.status) && c.hydrated !== false,
      );
      if ((locus.mode === "pin" || locus.mode === "none") && hasHydratedFilled) {
        children.push({
          label: isEn ? "Auto-select (filled first, then priority)" : "恢复自动选择（先填上再按优先级）",
          run: async () => {
            const nextMasks = { ...locus.masks };
            for (const cand of locus.candidates) {
              if (isCandidateFilled(locus.family, cand.status) && cand.hydrated !== false) {
                nextMasks[`${locus.family}:${cand.tool}`] = true;
              }
            }
            await actions.applyFinalPathRefinementSelection(host, store, {
              kind: "unified",
              scopeId: locus.scopeId,
              slot: locus.slot,
              chr: locus.chr,
              family: locus.family,
              action: "resume_priority",
              masks: nextMasks,
            });
          },
        });
      }
      if (locus.activeCandidateId) {
        children.push({
          label: isEn ? "Undo this refinement" : "撤销此精修",
          run: async () => {
            await actions.applyFinalPathRefinementSelection(host, store, {
              kind: "unified",
              scopeId: locus.scopeId,
              slot: locus.slot,
              chr: locus.chr,
              family: locus.family,
              action: "undo",
              masks: { ...locus.masks },
            });
          },
        });
      }
    } else if (locus.adoptionState === "active" && locus.activeTool) {
      children.push({
        label: isEn ? "Undo this refinement" : "撤销此精修",
        run: async () => {
          await actions.applyFinalPathRefinementSelection(host, store, {
            kind: "manual",
            locusId: locus.locusId,
            chr: locus.chr,
            family: locus.family,
            action: "undo",
            expectedRevision: locus.adoptionRevision,
          });
        },
      });
    }

    return {
      label: formatLocusSubmenuLabel(locus, hasBothTelSides, isEn),
      children,
    };
  });
}
