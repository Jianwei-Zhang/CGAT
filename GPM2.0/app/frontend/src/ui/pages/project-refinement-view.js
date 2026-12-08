import { renderBackboneComparison } from "./backbone-comparison-view.js";
import { projectIcon } from "./project-icons.js";
import { pickZipFilePath } from "../../services/backend-api.js";
import {
  commitRefinementSelection,
  getGrtProjectView,
  previewProjectRefinementVersion,
  previewRefinementSelection,
  getProjectAssemblyViewState,
  importManualRefinementResults,
  listManualRefinementResults,
  listProjectRefinementScopes,
  undoManualRefinementLocus,
} from "../../services/workflow-api.js";
import { clearAssemblySessionCache } from "../shell/assembly-session-cache.js";
import {
  MANUAL_REFINEMENT_GAP_TOOLS,
  MANUAL_REFINEMENT_TEL_TOOLS,
  MANUAL_REFINEMENT_TEL_TOOL_LABELS,
  MANUAL_REFINEMENT_TOOL_LABELS,
  buildManualRefinementServerCommand,
  normalizeManualRefinementState,
} from "./assembly/manual-refinement-state.js";
import { describeFinalPathRefinement } from "./assembly/final-path-presentation.js";
import {
  canonicalizeFinalPathOverallLengths,
  isFinalPathCtgSegment,
  isFinalPathGapSegment,
  normalizeFinalPathByChr,
  resolveFinalPathSegmentDisplayName,
} from "./assembly/final-path-state.js";
import { normalizeGrtProjectView } from "./assembly/grt-state.js";
import { flushAssemblyProjectState } from "./assembly-page.js";
import { reloadProjectOverviewData } from "./project-export-page.js";
import { isOverviewSectionExpanded, toggleOverviewSection } from "./project-overview-sections.js";

const AUTO_COLLAPSE_REFINEMENT_THRESHOLD = 4;

const PROJECT_REFINEMENT_BOUND = Symbol("projectRefinementBound");

const COPY = {
  zh: {
    sectionTitle: "精修",
    preview: "查看工具结果", previewHint: "这里展示该工具的原始结果，不会更改项目组装。", loadingVersion: "正在读取工具结果…",
    selectionReasons: { adopted: "项目已采用", joint_or_unmapped: "不能独立归到一个 Gap", path_changed_or_protected: "路径已变更或受保护", already_filled: "已保留先前采用结果", lower_priority: "另一个闭合工具优先", overlapping_edits: "改动区间重叠" },
    recordHeaders: ["染色体", "长度 (bp)", "片段数", "Gap 片段数"],
    importAction: "导入精修补丁",
    autoPatchImported: "已导入自动精修结果，本次按闭合与工具优先级采用 {n} 个 Gap。",
    autoPatchImportedV2: "已导入统一自动精修结果（Gap + Telomere），本次按优先级采用 {n} 个位点。",
    projectAdoptions: "项目采用过 {n} 个 Gap",
    projectAdoptionsGap: "项目采用过 {n} 个 Gap",
    projectAdoptionsTel: "项目采用过 {n} 个端粒",
    projectAdoptionsLoci: "项目采用过 {n} 个位点",
    autoPatchHydrated: "已补齐已导入工具的来源序列，现有组装未变。",
    autoPatchDuplicate: "这些自动精修结果已在项目中，未重复导入。",
    unifiedScopesTitle: "统一精修选择（Gap + Telomere）",
    gapToolsLabel: "Gap 工具",
    telToolsLabel: "端粒工具",
    hydrationMissingBanner: "当前为 Light 包（可预览结果），尚缺 {n} 个序列对象；在导入匹配的 .auto.patch.zip 前，含序列的 FASTA/AGP 导出将被阻止。",
    hydratedBadge: "已就绪",
    missingBytesBadge: "待补齐序列",
    lociToggleLabel: "位点详情",
    previewLoading: "正在计算变更预览…",
    previewSummary: "预览变更：新增 {gained} · 移除 {lost} · 切换 {switched}（涉及 {chrs}）",
    previewNoChanges: "当前选择与项目已生效状态一致。",
    previewProtected: "受保护位点：{n} 个（手动/已撤销/其他作用域不受影响）",
    previewApply: "应用选择",
    previewCancel: "取消",
    previewClearPinAndApply: "解除锁定并应用",
    commitSuccessMsg: "已应用精修选择（新增 {gained} · 移除 {lost} · 切换 {switched}，版本 r{rev}）。",
    stalePreviewMsg: "项目精修状态已被其他操作更新，已重新载入最新数据，请重新预览确认。",
    pinAction: "锁定此候选",
    undoSlotAction: "撤销位点",
    resumePriorityAction: "恢复按优先级",
    modeLabels: { priority: "优先级", pin: "已锁定", none: "已撤销", legacy_locked: "旧版锁定" },
    scopeCountsSummary: "Gap {ga}/{gad} · Tel {ta}/{tad}",
    tableColumns: ["来源 / 批次", "类型", "工具", "完成度", "涉及 Chr", ""],
    resultColumnHelp: "分子为通过校验的闭合 Gap 或延伸端粒数，分母为对应目标位点总数；下方显示当前项目已采纳的数量。",
    familyLabels: { gap: "Gap", tel: "端粒", mixed: "Gap + 端粒" },
    importingAction: "正在导入精修结果...",
    workingAction: "正在更新精修状态...",
    dismissNotice: "关闭",
    autoTitle: "自动精修",
    manualTitle: "手动精修",
    pendingTag: "待导回",
    legacyTag: "旧版候选",
    manageBatch: "管理",
    emptyNote: "暂无精修记录，可点击右上角导入精修补丁。",
    locateInFinalPath: "定位",
    copyCommand: "复制命令",
    copiedCommand: "已复制命令",
    undoLocus: "撤销",
    activeBadge: "生效中",
    undoneBadge: "已撤销",
    legacyCandidateBadge: "旧版候选 · 未应用",
    kindGap: "Gap",
    kindTelLeft: "左端粒",
    kindTelRight: "右端粒",
    kindLegacy: "旧版",
    importDuplicateMsg: "该精修结果包（{sha}）已导入过，未重复修改 Final Path。",
    importAppliedMsg: "已导回并应用 {applied} 个精修位点（涉及染色体：{chrs}），已重新载入权威装配与预览数据。",
    importLegacyOnlyMsg: "已识别旧版 degap_results.zip（{sha}），仅记录旧版候选（未创建轨道、未修改 Final Path）。",
    importNoApplyMsg: "已导回结果包（{sha}），本次应用 0 个位点，可展开对应批次查看详情。",
    undoSuccessMsg: "已撤销 {chr} 位点 {locusId} 的手动精修（版本 r{rev}）。",
    noProjectError: "请先选择有效项目后再操作。",
    equivalentPrefix: "等价",
    activeToolPrefix: "当前",
    patchLengthPrefix: "长度",
    dispositionLabels: {
      applied: "已应用",
      adopted: "已采用",
      duplicate: "重复",
      no_patch: "无补丁",
      no_candidate: "无候选",
      failed: "失败",
      skipped: "已跳过",
      stale: "基线已变更",
      conflict: "冲突",
      ambiguous: "待选择",
      undone: "已撤销",
      legacy_candidate_only: "旧版候选 · 未应用",
    },
  },
  en: {
    preview: "View tool result", previewHint: "This is the tool’s own result. Viewing it does not change the project assembly.", loadingVersion: "Loading tool result…",
    selectionReasons: { adopted: "Adopted", joint_or_unmapped: "Not independently attributable", path_changed_or_protected: "Changed or protected path", already_filled: "Kept earlier adoption", lower_priority: "Another closure had priority", overlapping_edits: "Overlapping edits" },
    recordHeaders: ["Chromosome", "Length (bp)", "Segments", "Gap segments"],
    sectionTitle: "Refinement",
    importAction: "Import refinement patch",
    autoPatchImported: "Automatic results imported; {n} gap closures adopted in this import.",
    autoPatchImportedV2: "Unified automatic results imported (Gap + Telomere); {n} locus edit(s) adopted in this import.",
    projectAdoptions: "{n} gaps adopted by project",
    projectAdoptionsGap: "{n} gaps adopted by project",
    projectAdoptionsTel: "{n} telomeres adopted by project",
    projectAdoptionsLoci: "{n} loci adopted by project",
    autoPatchHydrated: "Added missing sequences for existing tool results. The assembly is unchanged.",
    autoPatchDuplicate: "These automatic results are already in this project.",
    unifiedScopesTitle: "Unified Refinement Selection (Gap + Telomere)",
    gapToolsLabel: "Gap tools",
    telToolsLabel: "Telomere tools",
    hydrationMissingBanner: "Light package active (preview available); {n} sequence object(s) missing. Sequence-bearing FASTA/AGP export stays blocked until the matching .auto.patch.zip is imported.",
    hydratedBadge: "Hydrated",
    missingBytesBadge: "Bytes missing",
    lociToggleLabel: "Locus details",
    previewLoading: "Computing selection preview…",
    previewSummary: "Preview: +{gained} gained · -{lost} removed · {switched} switched (chrs: {chrs})",
    previewNoChanges: "Selection matches the active project state.",
    previewProtected: "Protected slots: {n} (manual / undone / other scope preserved)",
    previewApply: "Apply selection",
    previewCancel: "Cancel",
    previewClearPinAndApply: "Clear pin & apply",
    commitSuccessMsg: "Applied refinement selection (+{gained} / -{lost} / {switched} switched, rev r{rev}).",
    stalePreviewMsg: "Refinement state changed concurrently; reloaded latest scopes. Please review and apply again.",
    pinAction: "Pin",
    undoSlotAction: "Undo slot",
    resumePriorityAction: "Resume priority",
    modeLabels: { priority: "Priority", pin: "Pinned", none: "Undone", legacy_locked: "Legacy locked" },
    scopeCountsSummary: "Gap {ga}/{gad} · Tel {ta}/{tad}",
    tableColumns: ["Source / Batch", "Type", "Tool", "Resolved", "Chr", ""],
    resultColumnHelp: "Numerator: verified closed gaps or extended telomeres; denominator: target loci count. The adopted count below reflects loci active in this project.",
    familyLabels: { gap: "Gap", tel: "Tel", mixed: "Gap + Tel" },
    importingAction: "Importing refinement results...",
    workingAction: "Updating refinement state...",
    dismissNotice: "Dismiss",
    autoTitle: "Automatic",
    manualTitle: "Manual",
    pendingTag: "Pending",
    legacyTag: "Legacy",
    manageBatch: "Manage",
    emptyNote: "No refinement records yet. Click the import icon above to import refinement patches.",
    locateInFinalPath: "Locate",
    copyCommand: "Copy cmd",
    copiedCommand: "Copied",
    undoLocus: "Undo",
    activeBadge: "Active",
    undoneBadge: "Undone",
    legacyCandidateBadge: "Legacy · Not applied",
    kindGap: "Gap",
    kindTelLeft: "Left Tel",
    kindTelRight: "Right Tel",
    kindLegacy: "Legacy",
    importDuplicateMsg: "Refinement result archive ({sha}) was already imported; Final Path was not modified again.",
    importAppliedMsg: "Imported and applied {applied} locus edit(s) on {chrs}; reloaded authoritative Assembly and Preview data.",
    importLegacyOnlyMsg: "Recognized legacy degap_results.zip ({sha}); recorded legacy candidates only (no tracks created, Final Path unchanged).",
    importNoApplyMsg: "Imported result archive ({sha}) with 0 applied loci; expand the batch to inspect details.",
    undoSuccessMsg: "Undid manual refinement on {chr} locus {locusId} (rev {rev}).",
    noProjectError: "Select an active project first.",
    equivalentPrefix: "Equivalent",
    activeToolPrefix: "Active",
    patchLengthPrefix: "Length",
    dispositionLabels: {
      applied: "Applied",
      adopted: "Adopted",
      duplicate: "Duplicate",
      no_patch: "No patch",
      no_candidate: "No candidate",
      failed: "Failed",
      skipped: "Skipped",
      stale: "Stale baseline",
      conflict: "Conflict",
      ambiguous: "Needs selection",
      undone: "Undone",
      legacy_candidate_only: "Legacy · Not applied",
    },
  },
};

function escapeHtml(value) {
  return String(value ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;");
}

function escapeAttr(value) {
  return escapeHtml(value).replaceAll('"', "&quot;");
}

function fmt(template, vars = {}) {
  return String(template || "").replace(/\{(\w+)\}/g, (_, key) => String(vars[key] ?? ""));
}

function normalizeString(value) {
  return String(value ?? "").trim();
}

function buildProjectSessionKey(sessionOrIdentity) {
  const session = sessionOrIdentity?.session || sessionOrIdentity || {};
  const workspaceRoot = normalizeString(session.workspaceRoot ?? session.workspacePath);
  const projectId = Number(session.projectId || 0);
  if (!workspaceRoot || !Number.isFinite(projectId) || projectId <= 0) {
    return "";
  }
  return `${workspaceRoot}::${Math.trunc(projectId)}`;
}

function isSameProjectSession(state, { workspaceRoot, projectId }) {
  return (
    normalizeString(state?.session?.workspacePath) === normalizeString(workspaceRoot)
    && Number(state?.session?.projectId || 0) === Number(projectId || 0)
  );
}

function readScopedRefinementUi(state) {
  const currentKey = buildProjectSessionKey(state);
  const raw = state?.initializer?.projectRefinementUi;
  if (!raw || typeof raw !== "object" || !currentKey || raw.projectKey !== currentKey) {
    return {};
  }
  return raw;
}

function normalizeNonNegativeIntOrNull(value) {
  if (value === null || value === undefined || value === "") {
    return null;
  }
  const numeric = Number(value);
  return Number.isFinite(numeric) && numeric >= 0 ? Math.trunc(numeric) : null;
}

function resolveScopedProjectExport(state) {
  const projectId = Number(state?.session?.projectId || 0);
  const workspacePath = normalizeString(state?.session?.workspacePath);
  const pe = state?.projectExport;
  if (!pe || Number(pe.projectId || 0) !== projectId) {
    return null;
  }
  if (pe.workspacePath && workspacePath && normalizeString(pe.workspacePath) !== workspacePath) {
    return null;
  }
  return pe;
}

function resolveGrtProjectView(state) {
  const scoped = resolveScopedProjectExport(state);
  if (scoped?.grtProjectView?.recipe?.schemaVersion || Object.keys(scoped?.grtProjectView?.baselineFinalPathByChr || {}).length) {
    return scoped.grtProjectView;
  }
  return state?.assembly?.grtProjectView || { recipe: {}, baselineFinalPathByChr: {}, sourceCards: [] };
}

function resolveDegapProjectState(state) {
  const scoped = resolveScopedProjectExport(state);
  if (scoped?.degapProjectState && typeof scoped.degapProjectState === "object") {
    return scoped.degapProjectState;
  }
  return state?.assembly?.degapProjectState || state?.assembly?.degap || {};
}

function resolveFinalPathByChr(state) {
  const scoped = resolveScopedProjectExport(state);
  const baseline = normalizeFinalPathByChr(resolveGrtProjectView(state)?.baselineFinalPathByChr || {});
  return {
    ...baseline,
    ...(scoped?.finalPathByChr || {}),
    ...(state?.assembly?.finalPathByChr || {}),
  };
}

function resolveImportedResults(state) {
  const scoped = resolveScopedProjectExport(state);
  if (Array.isArray(scoped?.manualRefinementResults)) {
    return scoped.manualRefinementResults;
  }
  return [];
}

function resolveRefinementScopes(state) {
  const scoped = resolveScopedProjectExport(state);
  if (scoped?.refinementScopes && typeof scoped.refinementScopes === "object") {
    return scoped.refinementScopes;
  }
  return null;
}

function formatToolLabel(tool, kindOrFamily = "gap") {
  const normalized = normalizeString(tool).toLowerCase();
  if (normalized === "telseeker") {
    return MANUAL_REFINEMENT_TEL_TOOL_LABELS.degap;
  }
  const family = normalizeString(kindOrFamily).toLowerCase();
  if (family === "tel" || family === "tel_left" || family === "tel_right") {
    return MANUAL_REFINEMENT_TEL_TOOL_LABELS[normalized] || MANUAL_REFINEMENT_TOOL_LABELS[normalized] || normalizeString(tool);
  }
  return MANUAL_REFINEMENT_TOOL_LABELS[normalized] || normalizeString(tool);
}

function formatTools(tools, kindOrFamily = "gap") {
  return (Array.isArray(tools) ? tools : [])
    .map((tool) => formatToolLabel(tool, kindOrFamily))
    .filter(Boolean)
    .join(", ");
}

function formatTargetSummary(target) {
  if (!target) return "";
  if (typeof target === "string") return target;
  if (typeof target === "object") {
    const segId = normalizeString(target.segmentId || target.segment_id);
    const left = normalizeString(target.leftCtg || target.left_ctg);
    const right = normalizeString(target.rightCtg || target.right_ctg);
    const endpoint = normalizeString(target.endpointCtg || target.endpoint_ctg || target.ctgName || target.ctg_name);
    if (left && right) return `${left} — ${right}`;
    if (endpoint) return endpoint;
    if (segId) return segId;
  }
  return "";
}

function normalizeImportedCandidate(candidate) {
  if (!candidate || typeof candidate !== "object") {
    return null;
  }
  const tool = normalizeString(candidate.tool || candidate.name).toLowerCase();
  const status = normalizeString(candidate.status).toLowerCase();
  if (!tool) {
    return null;
  }
  const patchLengthBp = normalizeNonNegativeIntOrNull(
    candidate.patch?.length
    ?? candidate.patch?.lengthBp
    ?? candidate.patch?.length_bp
    ?? candidate.patchLengthBp
    ?? candidate.patch_length_bp
    ?? candidate.lengthBp
    ?? candidate.length_bp,
  );
  return {
    tool,
    status,
    isLegacyCandidate: status === "legacy_candidate_only",
    switchable: (status === "closed" || status === "extended") && status !== "legacy_candidate_only",
    patchLengthBp,
    ctgName: normalizeString(candidate.ctgName || candidate.ctg_name),
    sha256: normalizeString(candidate.sha256 || candidate.patch?.sha256),
    reason: normalizeString(candidate.reason || candidate.message),
  };
}

function normalizeImportedLocus(locus) {
  if (!locus || typeof locus !== "object") {
    return null;
  }
  const locusId = normalizeString(locus.locusId || locus.locus_id);
  const chr = normalizeString(locus.chr);
  const kind = normalizeString(locus.kind).toLowerCase();
  const disposition = normalizeString(locus.disposition).toLowerCase();
  const isLegacy = kind === "legacy" || disposition === "legacy_candidate_only";
  const adoptionState = isLegacy
    ? ""
    : normalizeString(locus.adoptionState || locus.adoption_state).toLowerCase();
  const rawRev = locus.adoptionRevision ?? locus.adoption_revision;
  const adoptionRevision = Number.isFinite(Number(rawRev)) && rawRev !== null && rawRev !== ""
    ? Math.trunc(Number(rawRev))
    : null;
  const activeResultSha256 = isLegacy
    ? ""
    : normalizeString(locus.activeResultSha256 || locus.active_result_sha256);
  const activeTool = isLegacy
    ? ""
    : normalizeString(locus.activeTool || locus.active_tool).toLowerCase();
  const appliedTool = isLegacy
    ? ""
    : normalizeString(locus.appliedTool || locus.applied_tool).toLowerCase();
  const locateSegmentId = isLegacy
    ? ""
    : normalizeString(
      locus.locateSegmentId
      ?? locus.locate_segment_id
      ?? locus.target?.segmentId
      ?? locus.target?.segment_id,
    );
  const patchLengthBp = normalizeNonNegativeIntOrNull(
    locus.activePatchLengthBp
    ?? locus.active_patch_length_bp
    ?? locus.patch?.length
    ?? locus.patch?.lengthBp
    ?? locus.patch?.length_bp
    ?? locus.patchLengthBp
    ?? locus.patch_length_bp,
  );
  const equivalentTools = Array.isArray(locus.equivalentTools || locus.equivalent_tools)
    ? (locus.equivalentTools || locus.equivalent_tools).map((item) => normalizeString(item).toLowerCase()).filter(Boolean)
    : [];
  const candidates = (Array.isArray(locus.candidates) ? locus.candidates : [])
    .map(normalizeImportedCandidate)
    .filter(Boolean);
  return {
    locusId,
    chr,
    kind,
    isLegacy,
    locateSegmentId,
    patchLengthBp,
    targetLabel: formatTargetSummary(locus.target),
    disposition,
    appliedTool,
    equivalentTools,
    adoptionState: adoptionState === "active" || adoptionState === "undone" ? adoptionState : "",
    adoptionRevision,
    activeResultSha256,
    activeTool,
    candidates,
  };
}

function normalizeImportedResult(result) {
  if (!result || typeof result !== "object") {
    return null;
  }
  const resultSha256 = normalizeString(result.resultSha256 || result.result_sha256);
  const batchSha256 = normalizeString(result.batchSha256 || result.batch_sha256);
  const loci = (Array.isArray(result.loci) ? result.loci : [])
    .map(normalizeImportedLocus)
    .filter(Boolean);
  const changedChromosomes = Array.isArray(result.changedChromosomes || result.changed_chromosomes)
    ? (result.changedChromosomes || result.changed_chromosomes).map(normalizeString).filter(Boolean)
    : [];
  const isLegacyOnly = loci.length > 0 && loci.every((locus) => locus.isLegacy);
  return {
    resultSha256,
    batchSha256,
    applied: Math.max(0, Number(result.applied || 0) || 0),
    duplicate: Boolean(result.duplicate),
    isLegacyOnly,
    changedChromosomes,
    loci,
  };
}

export function buildProjectRefinementModel(state) {
  const grtView = resolveGrtProjectView(state);
  const recipe = grtView?.recipe || state?.initializer?.grtRecipe || {};
  const schemaVersion = normalizeString(recipe.schemaVersion || recipe.schema_version);
  const isRefinementSchema = ["5", "7"].includes(schemaVersion);
  const baselineByChr = grtView?.baselineFinalPathByChr || {};
  const currentByChr = resolveFinalPathByChr(state);

  const autoSegments = [];
  const manualAppliedSegments = [];
  const autoChrSet = new Set();
  const autoGapSet = new Set();
  const baselineOriginalGapKeys = new Set();

  const inspectMap = (map, sourceOrigin) => {
    Object.entries(map || {}).forEach(([chrKey, entry]) => {
      const chrName = normalizeString(entry?.chrName || chrKey);
      const segments = Array.isArray(entry?.segments) ? entry.segments : [];
      segments.forEach((segment, segIndex) => {
        if (sourceOrigin === "baseline" && isFinalPathGapSegment(segment)) {
          const gapIds = Array.isArray(segment?.refinement?.originalGapIds)
            ? segment.refinement.originalGapIds.map(normalizeString).filter(Boolean)
            : [];
          if (gapIds.length) {
            gapIds.forEach((id) => baselineOriginalGapKeys.add(`${chrName}:${id}`));
          } else {
            baselineOriginalGapKeys.add(`${chrName}:gap:${normalizeString(segment?.segmentId) || segIndex}`);
          }
          return;
        }
        if (!isFinalPathCtgSegment(segment)) {
          return;
        }
        const info = describeFinalPathRefinement(segment, state?.locale);
        if (!info) {
          return;
        }
        const item = {
          chrName,
          segmentId: normalizeString(segment.segmentId),
          displayName: resolveFinalPathSegmentDisplayName(segment),
          mode: info.mode,
          tool: info.tool,
          version: info.version,
          editId: info.editId,
          batchSha256: info.batchSha256,
          originalGapIds: info.originalGapIds,
        };
        if (info.mode === "manual") {
          manualAppliedSegments.push(item);
        } else if (sourceOrigin === "baseline") {
          autoSegments.push(item);
          if (chrName) autoChrSet.add(chrName);
          if (info.originalGapIds.length) {
            info.originalGapIds.forEach((id) => {
              autoGapSet.add(`${chrName}:${id}`);
              baselineOriginalGapKeys.add(`${chrName}:${id}`);
            });
          } else {
            baselineOriginalGapKeys.add(`${chrName}:edit:${item.segmentId || segIndex}`);
          }
        }
      });
    });
  };

  const hasBaseline = Object.keys(baselineByChr || {}).length > 0;
  if (hasBaseline) {
    inspectMap(baselineByChr, "baseline");
    inspectMap(currentByChr, "current");
  } else {
    inspectMap(currentByChr, "baseline");
  }

  const refinementSourceCards = (Array.isArray(grtView?.sourceCards) ? grtView.sourceCards : [])
    .filter((card) => normalizeString(card?.placementMode).toLowerCase() === "refinement");

  const degapProjectState = resolveDegapProjectState(state);
  const frontendManualState = degapProjectState?.manualRefinement;
  const exportReceipts = resolveScopedProjectExport(state)?.manualRefinementExports;
  const manualState = normalizeManualRefinementState({
    ...frontendManualState,
    exportedBatches: [
      ...(Array.isArray(frontendManualState?.exportedBatches) ? frontendManualState.exportedBatches : []),
      ...(Array.isArray(exportReceipts) ? exportReceipts : []),
    ].sort((left, right) => {
      const time = (row) => Number(row?.exportedAtMs) || Date.parse(row?.exportedAt || "") || 0;
      return time(right) - time(left);
    }),
  });
  const importedResults = resolveImportedResults(state).map(normalizeImportedResult).filter(Boolean);
  const importedBatchShas = new Set(importedResults.map((item) => item.batchSha256).filter(Boolean));
  const awaitingExportedBatches = manualState.exportedBatches.filter(
    (batch) => !batch.batchSha256 || !importedBatchShas.has(batch.batchSha256),
  );

  const activeLocusIds = new Set();
  importedResults.forEach((batch) => {
    batch.loci.forEach((locus) => {
      if (!locus.isLegacy && locus.adoptionState === "active" && locus.locusId) {
        activeLocusIds.add(locus.locusId);
      }
    });
  });
  const activeManualCount = activeLocusIds.size || manualAppliedSegments.length;
  const hasNonLegacyImportedResults = importedResults.some((batch) => !batch.isLegacyOnly);
  const hasOnlyLegacyImportedResults = importedResults.length > 0 && !hasNonLegacyImportedResults && manualAppliedSegments.length === 0;

  const effects = Array.isArray(grtView?.autoRefinementEffects) ? grtView.autoRefinementEffects : [];
  let autoStatus = "unrefined";
  if (autoSegments.length || refinementSourceCards.length || effects.some((row) => (row.accepted_edits ?? row.acceptedEdits) > 0)) {
    autoStatus = "accepted";
  } else if (isRefinementSchema || effects.length) {
    autoStatus = effects.length ? "zero_accepted" : "not_recorded";
  }

  let manualStatus = "idle";
  if (hasNonLegacyImportedResults || manualAppliedSegments.length > 0) {
    manualStatus = "imported";
  } else if (awaitingExportedBatches.length > 0) {
    manualStatus = "exported";
  } else if (manualState.loci.length > 0) {
    manualStatus = "draft";
  } else if (hasOnlyLegacyImportedResults) {
    manualStatus = "legacy_only";
  }

  return {
    auto: {
      status: autoStatus,
      schemaVersion,
      effects,
      chromosomeCount: autoChrSet.size,
      chromosomes: [...autoChrSet],
      baselineTotalGapCount: baselineOriginalGapKeys.size,
      acceptedSegmentCount: autoSegments.length,
      affectedGapCount: autoGapSet.size,
      sourceCardCount: refinementSourceCards.length,
      segments: autoSegments,
    },
    manual: {
      status: manualStatus,
      draftLoci: manualState.loci,
      exportedBatches: awaitingExportedBatches,
      importedResults,
      importedSegments: manualAppliedSegments,
      activeManualCount,
    },
  };
}

function kindLabel(kind, copy) {
  if (kind === "tel_left") return copy.kindTelLeft;
  if (kind === "tel_right") return copy.kindTelRight;
  if (kind === "legacy") return copy.kindLegacy;
  return copy.kindGap;
}

function dispositionLabel(disposition, copy) {
  return copy.dispositionLabels?.[disposition] || disposition || "";
}

function setRefinementUi(store, patch, identity = null) {
  const state = store.getState();
  const projectKey = identity
    ? buildProjectSessionKey(identity)
    : buildProjectSessionKey(state);
  const existing = state.initializer?.projectRefinementUi;
  const base = existing && existing.projectKey === projectKey ? existing : {};
  store.setState({
    initializer: {
      ...state.initializer,
      projectRefinementUi: {
        ...base,
        ...patch,
        projectKey,
      },
    },
  });
}

async function reloadAuthoritativeProjectStateAfterRefinement(host, store, { workspaceRoot, projectId }, deps = {}) {
  clearAssemblySessionCache();
  const getViewState = deps.getProjectAssemblyViewState || getProjectAssemblyViewState;
  const getGrtView = deps.getGrtProjectView || getGrtProjectView;
  const listResults = deps.listManualRefinementResults || listManualRefinementResults;
  const listScopes = deps.listProjectRefinementScopes || listProjectRefinementScopes;
  const args = { workspaceRoot, projectId };
  const [viewState, rawGrtView, results, scopes] = await Promise.all([
    getViewState(args),
    getGrtView(args).catch(() => ({})),
    listResults(args).catch(() => []),
    (typeof deps.listProjectRefinementScopes === "function" || Boolean(globalThis.window?.__TAURI__?.core?.invoke))
      ? Promise.resolve(listScopes(args)).catch(() => null)
      : Promise.resolve(null),
  ]);
  if (!isSameProjectSession(store.getState(), { workspaceRoot, projectId })) {
    return false;
  }
  const authoritativeGrtView = normalizeGrtProjectView(rawGrtView);
  const baselineFinalPathByChr = normalizeFinalPathByChr(
    authoritativeGrtView?.baselineFinalPathByChr || {},
  );
  const savedFinalPathByChr = normalizeFinalPathByChr(viewState?.finalPathByChr || {});
  const authoritativeFinalPathByChr = canonicalizeFinalPathOverallLengths(
    {
      ...baselineFinalPathByChr,
      ...savedFinalPathByChr,
    },
    baselineFinalPathByChr,
  );
  const currentState = store.getState();
  // Replace in-memory assembly Final Path with authoritative DB state and clear
  // active chromosome view so stale drafts can never overwrite DB on reload.
  store.setState({
    assembly: {
      ...currentState.assembly,
      selectedChrName: "",
      chromosomes: [],
      chrCtgs: [],
      supportChrCtgs: [],
      finalPathByChr: authoritativeFinalPathByChr,
      degapProjectState: viewState?.degapProjectState || {},
      grtProjectView: authoritativeGrtView,
    },
    projectPreview: {
      ...(currentState.projectPreview || {}),
      loaded: false,
    },
    projectExport: {
      ...(currentState.projectExport || {}),
      loaded: false,
      projectId,
      workspacePath: workspaceRoot,
      finalPathByChr: authoritativeFinalPathByChr,
      degapProjectState: viewState?.degapProjectState || {},
      grtProjectView: authoritativeGrtView,
      manualRefinementResults: Array.isArray(results) ? results : [],
      refinementScopes: scopes && typeof scopes === "object" ? scopes : currentState.projectExport?.refinementScopes || null,
    },
  });
  await (deps.reloadProjectOverviewData || reloadProjectOverviewData)(host, store);
  return true;
}

export async function runImportManualRefinementResults(host, store, rerender, deps = {}) {
  const initialState = store.getState();
  const copy = COPY[initialState?.locale === "en" ? "en" : "zh"];
  const workspaceRoot = normalizeString(initialState?.session?.workspacePath);
  const projectId = Number(initialState?.session?.projectId || 0);
  if (!workspaceRoot || !projectId) {
    setRefinementUi(store, { error: copy.noProjectError, notice: "" });
    rerender?.(host, store);
    return false;
  }

  // Freeze project identity before opening the OS file picker.
  const pickZip = deps.pickZipFilePath || pickZipFilePath;
  const zipPath = normalizeString(await pickZip(initialState));
  if (!zipPath) {
    return false;
  }
  if (!isSameProjectSession(store.getState(), { workspaceRoot, projectId })) {
    return false;
  }

  setRefinementUi(store, { inFlight: true, busyLabel: copy.importingAction, error: "", notice: "" }, { workspaceRoot, projectId });
  rerender?.(host, store);

  try {
    await (deps.flushAssemblyProjectState || flushAssemblyProjectState)(host, store);
    if (!isSameProjectSession(store.getState(), { workspaceRoot, projectId })) {
      return false;
    }
    const importFn = deps.importManualRefinementResults || importManualRefinementResults;
    const rawResult = await importFn({
      workspaceRoot,
      projectId,
      zipPath,
      stateOrLocale: initialState,
    });
    const result = normalizeImportedResult(rawResult);
    if (!isSameProjectSession(store.getState(), { workspaceRoot, projectId })) {
      return false;
    }
    await reloadAuthoritativeProjectStateAfterRefinement(host, store, { workspaceRoot, projectId }, deps);
    if (!isSameProjectSession(store.getState(), { workspaceRoot, projectId })) {
      return false;
    }
    const shortSha = (result?.resultSha256 || "").slice(0, 12) || "-";
    let notice = "";
    if (rawResult?.kind === "automatic") {
      notice = rawResult.duplicate ? copy.autoPatchDuplicate
        : rawResult.sequenceObjectsAdded > 0 && !rawResult.applied && !rawResult.addedTools?.length ? copy.autoPatchHydrated
          : fmt(rawResult.schemaVersion === 2 ? copy.autoPatchImportedV2 : copy.autoPatchImported, { n: rawResult.applied ?? 0 });
    } else if (result?.isLegacyOnly) {
      notice = fmt(copy.importLegacyOnlyMsg, { sha: shortSha });
    } else if (result?.duplicate) {
      notice = fmt(copy.importDuplicateMsg, { sha: shortSha });
    } else if ((result?.applied || 0) > 0) {
      notice = fmt(copy.importAppliedMsg, {
        applied: result.applied,
        chrs: result.changedChromosomes.join(", ") || "-",
      });
    } else {
      notice = fmt(copy.importNoApplyMsg, { sha: shortSha });
    }
    setRefinementUi(store, { inFlight: false, busyLabel: "", error: "", notice }, { workspaceRoot, projectId });
    rerender?.(host, store);
    return true;
  } catch (error) {
    if (isSameProjectSession(store.getState(), { workspaceRoot, projectId })) {
      setRefinementUi(store, {
        inFlight: false,
        busyLabel: "",
        notice: "",
        error: String(error?.message || error || "Failed to import refinement results."),
      }, { workspaceRoot, projectId });
      rerender?.(host, store);
    }
    return false;
  }
}

export async function runUndoManualRefinementLocus(host, store, payload, rerender, deps = {}) {
  const initialState = store.getState();
  const copy = COPY[initialState?.locale === "en" ? "en" : "zh"];
  const workspaceRoot = normalizeString(initialState?.session?.workspacePath);
  const projectId = Number(initialState?.session?.projectId || 0);
  const locusId = normalizeString(payload?.locusId);
  const expectedRevision = Number(payload?.expectedRevision);
  if (!workspaceRoot || !projectId || !locusId || !Number.isFinite(expectedRevision)) {
    return false;
  }

  setRefinementUi(store, { inFlight: true, busyLabel: copy.workingAction, error: "", notice: "" }, { workspaceRoot, projectId });
  rerender?.(host, store);
  try {
    await (deps.flushAssemblyProjectState || flushAssemblyProjectState)(host, store);
    if (!isSameProjectSession(store.getState(), { workspaceRoot, projectId })) {
      return false;
    }
    const undoFn = deps.undoManualRefinementLocus || undoManualRefinementLocus;
    const response = await undoFn({
      workspaceRoot,
      projectId,
      locusId,
      expectedRevision: Math.trunc(expectedRevision),
      stateOrLocale: initialState,
    });
    if (!isSameProjectSession(store.getState(), { workspaceRoot, projectId })) {
      return false;
    }
    await reloadAuthoritativeProjectStateAfterRefinement(host, store, { workspaceRoot, projectId }, deps);
    if (!isSameProjectSession(store.getState(), { workspaceRoot, projectId })) {
      return false;
    }
    setRefinementUi(store, {
      inFlight: false,
      busyLabel: "",
      error: "",
      notice: fmt(copy.undoSuccessMsg, {
        chr: normalizeString(response?.chr || payload?.chr),
        locusId: normalizeString(response?.locusId || locusId),
        rev: response?.adoptionRevision ?? "",
      }),
    }, { workspaceRoot, projectId });
    rerender?.(host, store);
    return true;
  } catch (error) {
    if (isSameProjectSession(store.getState(), { workspaceRoot, projectId })) {
      setRefinementUi(store, {
        inFlight: false,
        busyLabel: "",
        notice: "",
        error: String(error?.message || error || "Failed to undo manual refinement locus."),
      }, { workspaceRoot, projectId });
      rerender?.(host, store);
    }
    return false;
  }
}

function formatPatchLengthBadge(lengthBp, copy) {
  if (lengthBp === null || lengthBp === undefined) {
    return "";
  }
  const formatted = `${Math.trunc(Number(lengthBp)).toLocaleString("en-US")} bp`;
  return `<span class="muted">${escapeHtml(`${copy.patchLengthPrefix}: ${formatted}`)}</span>`;
}

function renderImportedLocusRow(locus, copy, busy) {
  if (locus.isLegacy) {
    const legacyDetails = locus.candidates
      .map((candidate) => {
        const parts = [
          formatToolLabel(candidate.tool, locus.kind),
          candidate.ctgName || "",
          candidate.sha256 ? candidate.sha256.slice(0, 12) : "",
        ].filter(Boolean);
        return parts.join(" · ");
      })
      .filter(Boolean);
    return `<li class="project-refinement-item" data-project-refinement-legacy-locus="1">
      <div class="project-refinement-item-main">
        ${locus.chr ? `<span class="project-refinement-chr">${escapeHtml(locus.chr)}</span>` : ""}
        <span class="project-refinement-badge is-neutral">${escapeHtml(copy.legacyCandidateBadge)}</span>
        ${locus.targetLabel ? `<span class="muted">${escapeHtml(locus.targetLabel)}</span>` : ""}
        ${legacyDetails.map((detail) => `<code class="project-refinement-tag">${escapeHtml(detail)}</code>`).join("")}
      </div>
    </li>`;
  }

  const isActive = locus.adoptionState === "active";
  const isUndone = locus.adoptionState === "undone";
  const activeTool = locus.activeTool || locus.appliedTool;
  const activeCandidate = locus.candidates.find((candidate) => candidate.tool === activeTool) || null;
  const displayPatchLength = locus.patchLengthBp ?? activeCandidate?.patchLengthBp ?? null;
  const undoButton = isActive && locus.locusId && locus.adoptionRevision !== null
    ? `<button
        type="button"
        class="button ghost project-refinement-locate"
        data-project-refinement-undo
        data-locus-id="${escapeAttr(locus.locusId)}"
        data-locus-chr="${escapeAttr(locus.chr)}"
        data-expected-revision="${escapeAttr(locus.adoptionRevision)}"
        ${busy ? "disabled" : ""}
      >${escapeHtml(copy.undoLocus)}</button>`
    : "";

  const stateBadge = isActive
    ? `<span class="project-refinement-badge is-ok">${escapeHtml(copy.activeBadge)}</span>`
    : isUndone
      ? `<span class="project-refinement-badge is-neutral">${escapeHtml(copy.undoneBadge)}</span>`
      : locus.disposition
        ? `<span class="project-refinement-badge is-neutral">${escapeHtml(dispositionLabel(locus.disposition, copy))}</span>`
        : "";

  return `<li class="project-refinement-item">
    <div class="project-refinement-item-main">
      <span class="project-refinement-chr">${escapeHtml(locus.chr)}</span>
      <span>${escapeHtml(kindLabel(locus.kind, copy))}</span>
      ${locus.targetLabel ? `<span class="muted">${escapeHtml(locus.targetLabel)}</span>` : ""}
      ${stateBadge}
      ${activeTool ? `<span class="project-refinement-tag">${escapeHtml(`${copy.activeToolPrefix}: ${formatToolLabel(activeTool, locus.kind)}`)}</span>` : ""}
      ${formatPatchLengthBadge(displayPatchLength, copy)}
      ${locus.equivalentTools.length ? `<span class="muted">${escapeHtml(`${copy.equivalentPrefix}: ${formatTools(locus.equivalentTools, locus.kind)}`)}</span>` : ""}
    </div>
    <div class="project-refinement-item-actions">
      ${undoButton}
      ${locus.chr ? `<button type="button" class="button ghost project-refinement-locate" data-project-refinement-locate-chr="${escapeAttr(locus.chr)}"${locus.locateSegmentId ? ` data-project-refinement-locate-segment-id="${escapeAttr(locus.locateSegmentId)}"` : ""}>${escapeHtml(copy.locateInFinalPath)}</button>` : ""}
    </div>
  </li>`;
}

const MAX_INLINE_REFINEMENT_CHRS = 4;

function sortChromosomesNaturally(chromosomes) {
  const unique = [...new Set((Array.isArray(chromosomes) ? chromosomes : []).map(normalizeString).filter(Boolean))];
  return unique.sort((left, right) => left.localeCompare(right, undefined, { numeric: true, sensitivity: "base" }));
}

function renderChromosomesCell(chromosomes) {
  const sorted = sortChromosomesNaturally(chromosomes);
  if (!sorted.length) {
    return `<span class="muted">—</span>`;
  }
  const fullText = sorted.join(", ");
  if (sorted.length <= MAX_INLINE_REFINEMENT_CHRS) {
    return `<span class="project-refinement-chr-list">${escapeHtml(fullText)}</span>`;
  }
  const compactText = `${sorted[0]}, ${sorted[1]}, ..., ${sorted[sorted.length - 1]}`;
  return `<span class="project-refinement-chr-list is-truncated" data-app-tooltip="${escapeAttr(fullText)}">${escapeHtml(compactText)}</span>`;
}

const GAP_ONLY_AUTO_TOOLS = new Set(["tgsgapcloser", "quartet", "lrgapcloser", "gapfiller"]);
const TEL_ONLY_AUTO_TOOLS = new Set(["teloclip", "telocomp", "telseeker"]);

function resolveAutoEffectAdoptionScope(effect, { refinementScopes = null, packageSummary = null } = {}) {
  const explicitFamily = normalizeString(
    effect?.family
    ?? effect?.kind
    ?? effect?.scope
    ?? effect?.locusFamily
    ?? effect?.locus_family
    ?? effect?.targetKind
    ?? effect?.target_kind,
  ).toLowerCase();
  if (explicitFamily === "gap" || explicitFamily === "gaps") return "gap";
  if (explicitFamily === "tel" || explicitFamily === "telomere" || explicitFamily === "telomeres"
    || explicitFamily === "tel_left" || explicitFamily === "tel_right") {
    return "tel";
  }
  if (explicitFamily === "mixed" || explicitFamily === "unified" || explicitFamily === "both"
    || explicitFamily === "all" || explicitFamily === "loci" || explicitFamily === "gap_tel"
    || explicitFamily === "gap+tel") {
    return "mixed";
  }

  if (normalizeNonNegativeIntOrNull(effect?.project_adopted_loci ?? effect?.projectAdoptedLoci) !== null) {
    return "mixed";
  }
  if (normalizeNonNegativeIntOrNull(effect?.project_adopted_telomeres ?? effect?.projectAdoptedTelomeres) !== null
    && normalizeNonNegativeIntOrNull(effect?.project_adopted_gaps ?? effect?.projectAdoptedGaps) === null) {
    return "tel";
  }

  const toolKey = normalizeString(effect?.tool).toLowerCase();
  if (GAP_ONLY_AUTO_TOOLS.has(toolKey)) return "gap";
  if (TEL_ONLY_AUTO_TOOLS.has(toolKey)) return "tel";

  const autoScope = (Array.isArray(refinementScopes?.scopes) ? refinementScopes.scopes : [])
    .find((scope) => scope?.kind === "auto" || scope?.scopeId === "auto") || null;
  if (autoScope) {
    const hasToolInGap = (Array.isArray(autoScope.tools?.gap) && autoScope.tools.gap.some((item) => normalizeString(item?.tool).toLowerCase() === toolKey))
      || (Array.isArray(autoScope.loci) && autoScope.loci.some((locus) => locus?.family === "gap"
        && Array.isArray(locus.candidates)
        && locus.candidates.some((cand) => normalizeString(cand?.tool).toLowerCase() === toolKey)));
    const hasToolInTel = (Array.isArray(autoScope.tools?.tel) && autoScope.tools.tel.some((item) => normalizeString(item?.tool).toLowerCase() === toolKey))
      || (Array.isArray(autoScope.loci) && autoScope.loci.some((locus) => locus?.family === "tel"
        && Array.isArray(locus.candidates)
        && locus.candidates.some((cand) => normalizeString(cand?.tool).toLowerCase() === toolKey)));
    if (hasToolInGap && hasToolInTel) return "mixed";
    if (hasToolInTel) return "tel";
    if (hasToolInGap) return "gap";
  }

  const refSummary = packageSummary?.refinement;
  if (refSummary && typeof refSummary === "object") {
    const hasGap = Boolean(refSummary.hasGapAuto);
    const hasTel = Boolean(refSummary.hasTelAuto);
    if (hasGap && hasTel) return "mixed";
    if (hasTel && !hasGap) return "tel";
    if (hasGap && !hasTel) return "gap";
  }

  return "gap";
}

function formatProjectAdoptionLabel(row, copy) {
  const template = row?.adoptionScope === "tel"
    ? copy.projectAdoptionsTel
    : row?.adoptionScope === "mixed"
      ? copy.projectAdoptionsLoci
      : copy.projectAdoptionsGap;
  return fmt(template, { n: row.adopted });
}

function buildRefinementOverviewGroups({ auto, manual }, copy, context = {}) {
  const groups = [];
  const autoChrByTool = new Map();
  for (const segment of auto.segments) {
    const toolKey = normalizeString(segment.tool).toLowerCase() || "unknown";
    if (!autoChrByTool.has(toolKey)) autoChrByTool.set(toolKey, new Set());
    if (segment.chrName) autoChrByTool.get(toolKey).add(segment.chrName);
  }
  const baselineTotalGaps = Math.max(0, Number(auto.baselineTotalGapCount || 0));

  const autoRows = [];
  const reportedFamilyTools = new Set();
  const markReported = (scopeKind, toolKey) => {
    if (!toolKey) return;
    if (scopeKind === "mixed") {
      reportedFamilyTools.add(`gap:${toolKey}`);
      reportedFamilyTools.add(`tel:${toolKey}`);
    } else {
      reportedFamilyTools.add(`${scopeKind || "gap"}:${toolKey}`);
    }
    reportedFamilyTools.add(`any:${toolKey}`);
  };
  for (const effect of auto.effects) {
    const toolKey = normalizeString(effect.tool).toLowerCase();
    const filled = normalizeNonNegativeIntOrNull(effect.closed);
    const id = effect.version_id ?? effect.versionId;
    const version = /^[a-f0-9]{64}$/.test(id || "") ? { id, tool: effect.tool } : null;
    const adopted = normalizeNonNegativeIntOrNull(
      effect.project_adopted_loci
      ?? effect.projectAdoptedLoci
      ?? effect.project_adopted_telomeres
      ?? effect.projectAdoptedTelomeres
      ?? effect.project_adopted_gaps
      ?? effect.projectAdoptedGaps,
    );
    const adoptionScope = resolveAutoEffectAdoptionScope(effect, context);
    markReported(adoptionScope, toolKey);
    const explicitTotal = normalizeNonNegativeIntOrNull(effect.original_gaps ?? effect.originalGaps);
    const summedTotal = [effect.closed, effect.partial, effect.unfilled, effect.rejected]
      .every((v) => normalizeNonNegativeIntOrNull(v) !== null)
      ? Number(effect.closed) + Number(effect.partial) + Number(effect.unfilled) + Number(effect.rejected)
      : null;
    const total = explicitTotal ?? summedTotal ?? (baselineTotalGaps > 0 ? baselineTotalGaps : null);
    const chrSet = autoChrByTool.get(toolKey);
    const effectChrs = Array.isArray(effect.chromosomes)
      ? effect.chromosomes.map(normalizeString).filter(Boolean)
      : [];
    const chromosomes = effectChrs.length
      ? effectChrs
      : version ? [] : (chrSet && chrSet.size > 0
        ? [...chrSet]
        : (auto.effects.length === 1 && Array.isArray(auto.chromosomes) && auto.chromosomes.length
          ? auto.chromosomes
          : []));
    autoRows.push({
      family: adoptionScope === "tel" ? "tel" : adoptionScope === "mixed" ? "mixed" : "gap",
      tool: formatToolLabel(effect.tool, adoptionScope === "tel" ? "tel" : "gap") + (version && auto.effects.filter((e) => e.tool === effect.tool).length > 1 ? ` · ${id.slice(0, 8)}` : ""),
      version, adopted, adoptionScope,
      filled,
      total,
      chromosomes,
    });
  }
  for (const toolKey of autoChrByTool.keys()) {
    if (reportedFamilyTools.has(`any:${toolKey}`)) continue;
    // Older packages record edited segments, not verified closures.
    const filled = null;
    const total = baselineTotalGaps || null;
    const inferredFamily = TEL_ONLY_AUTO_TOOLS.has(toolKey) ? "tel" : "gap";
    markReported(inferredFamily, toolKey);
    autoRows.push({
      family: inferredFamily,
      tool: toolKey === "unknown" ? "—" : formatToolLabel(toolKey, inferredFamily),
      filled,
      total,
      chromosomes: [...(autoChrByTool.get(toolKey) || [])],
    });
  }

  // Synthesize statistical rows from unified v2 auto refinement scopes for any
  // declared tools not already represented in legacy autoRefinementEffects.
  const scopeList = Array.isArray(context?.refinementScopes?.scopes)
    ? context.refinementScopes.scopes
    : [];
  const autoScope = scopeList.find((scope) => scope?.kind === "auto" || scope?.scopeId === "auto") || null;
  if (autoScope) {
    const scopeLoci = Array.isArray(autoScope.loci) ? autoScope.loci : [];
    const appendScopeTools = (family, order) => {
      const declared = Array.isArray(autoScope.tools?.[family]) ? autoScope.tools[family] : [];
      const toolSet = new Set(declared.map((item) => normalizeString(item?.tool).toLowerCase()).filter(Boolean));
      for (const locus of scopeLoci) {
        if (locus?.family !== family) continue;
        for (const cand of Array.isArray(locus.candidates) ? locus.candidates : []) {
          const toolKey = normalizeString(cand?.tool).toLowerCase();
          if (toolKey) toolSet.add(toolKey);
        }
      }
      const ordered = order.filter((t) => toolSet.has(t));
      for (const t of toolSet) {
        if (!ordered.includes(t)) ordered.push(t);
      }
      for (const toolKey of ordered) {
        if (reportedFamilyTools.has(`${family}:${toolKey}`)) continue;
        let total = 0;
        let filled = 0;
        let adopted = 0;
        const chrSet = new Set();
        for (const locus of scopeLoci) {
          if (locus?.family !== family) continue;
          const matching = (Array.isArray(locus.candidates) ? locus.candidates : [])
            .filter((cand) => normalizeString(cand?.tool).toLowerCase() === toolKey);
          if (!matching.length) continue;
          const succeeded = matching.some((cand) => (
            family === "gap" ? cand?.status === "closed" : cand?.status === "extended"
          ));
          const isApplied = matching.some((cand) => cand?.applied === true);
          // Server telomere candidate_rows emits rows for all chromosome ends, including
          // ends that already have telomeres (proof.target === false). Exclude non-target
          // ends from the denominator so counts reflect only missing-telomere targets.
          if (family === "tel" && !succeeded && !isApplied && matching.every((cand) => cand?.proof?.target === false)) {
            continue;
          }
          total += 1;
          if (succeeded) {
            filled += 1;
            if (locus.chr) chrSet.add(locus.chr);
          }
          if (isApplied) {
            adopted += 1;
            if (locus.chr) chrSet.add(locus.chr);
          }
        }
        autoRows.push({
          family,
          tool: formatScopeToolLabel(family, toolKey),
          version: null,
          adopted,
          adoptionScope: family,
          filled,
          total,
          chromosomes: [...chrSet],
        });
      }
    };
    appendScopeTools("gap", MANUAL_REFINEMENT_GAP_TOOLS);
    appendScopeTools("tel", MANUAL_REFINEMENT_TEL_TOOLS);
  }

  const familyOrder = { gap: 0, tel: 1, mixed: 2 };
  const sortRowsByFamily = (rows) => rows.sort((a, b) => (familyOrder[a.family] ?? 9) - (familyOrder[b.family] ?? 9));

  if (autoRows.length) {
    sortRowsByFamily(autoRows);
    const genShort = normalizeString(autoScope?.activeGeneration).slice(0, 8);
    groups.push({
      key: "auto",
      kind: "auto",
      headerTitle: copy.autoTitle,
      batchShort: genShort ? `#${genShort}` : "",
      tag: "",
      rows: autoRows,
    });
  }

  for (const batch of manual.importedResults) {
    const batchKey = `imported:${batch.batchSha256 || batch.resultSha256}`;
    const shortId = (batch.batchSha256 || batch.resultSha256 || "").slice(0, 6);
    const toolStats = new Map();
    const ensureTool = (family, toolKey) => {
      const statKey = `${family}:${toolKey}`;
      if (!toolStats.has(statKey)) {
        toolStats.set(statKey, { family, toolKey, total: 0, filled: 0, filledChrs: new Set(), allChrs: new Set() });
      }
      return toolStats.get(statKey);
    };
    for (const locus of batch.loci) {
      const family = locus.kind === "gap" ? "gap" : "tel";
      if (locus.isLegacy) {
        const legacyTools = locus.candidates.length ? locus.candidates.map((c) => c.tool) : ["degap"];
        for (const toolKey of new Set(legacyTools)) {
          const stat = ensureTool(family, toolKey);
          stat.total += 1;
          if (locus.chr) stat.allChrs.add(locus.chr);
        }
        continue;
      }
      for (const candidate of locus.candidates) {
        const stat = ensureTool(family, candidate.tool);
        stat.total += 1;
        if (locus.chr) stat.allChrs.add(locus.chr);
        if (locus.kind === "gap" ? candidate.status === "closed" : candidate.status === "extended") {
          stat.filled += 1;
          if (locus.chr) stat.filledChrs.add(locus.chr);
        }
      }
    }
    const manualRows = [];
    for (const stat of toolStats.values()) {
      manualRows.push({
        family: stat.family,
        tool: formatToolLabel(stat.toolKey, stat.family) || "—",
        filled: batch.isLegacyOnly ? null : stat.filled,
        total: stat.total,
        chromosomes: batch.isLegacyOnly
          ? [...stat.allChrs]
          : (stat.filled > 0 ? [...stat.filledChrs] : []),
      });
    }
    if (!manualRows.length) {
      manualRows.push({
        family: "gap",
        tool: "—",
        filled: null,
        total: null,
        chromosomes: [...batch.changedChromosomes],
      });
    }
    sortRowsByFamily(manualRows);
    groups.push({
      key: batchKey,
      kind: "manual-imported",
      headerTitle: copy.manualTitle,
      batchShort: shortId ? `#${shortId}` : "",
      tag: batch.isLegacyOnly ? copy.legacyTag : "",
      batch,
      rows: manualRows,
    });
  }

  for (const batch of manual.exportedBatches) {
    const batchKey = `pending:${batch.batchSha256}`;
    const shortId = (batch.batchSha256 || "").slice(0, 6);
    const toolStats = new Map();
    for (const locus of batch.loci) {
      const family = locus.kind === "gap" ? "gap" : "tel";
      for (const toolKey of locus.tools || []) {
        const statKey = `${family}:${toolKey}`;
        if (!toolStats.has(statKey)) {
          toolStats.set(statKey, { family, toolKey, total: 0, chrs: new Set() });
        }
        const stat = toolStats.get(statKey);
        stat.total += 1;
        if (locus.chr) stat.chrs.add(locus.chr);
      }
    }
    const pendingRows = [];
    for (const stat of toolStats.values()) {
      pendingRows.push({
        family: stat.family,
        tool: formatToolLabel(stat.toolKey, stat.family) || "—",
        filled: null,
        total: stat.total,
        chromosomes: [...stat.chrs],
      });
    }
    if (!pendingRows.length) {
      pendingRows.push({
        family: "gap",
        tool: "—",
        filled: null,
        total: batch.lociCount || null,
        chromosomes: [],
      });
    }
    sortRowsByFamily(pendingRows);
    groups.push({
      key: batchKey,
      kind: "manual-pending",
      headerTitle: copy.manualTitle,
      batchShort: shortId ? `#${shortId}` : "",
      tag: copy.pendingTag,
      batch,
      command: buildManualRefinementServerCommand(batch.outputPath || batch.outputFileName),
      rows: pendingRows,
    });
  }

  return groups;
}

function renderRatioCell({ filled, total }) {
  const hasFilled = filled !== null && filled !== undefined;
  const hasTotal = total !== null && total !== undefined;
  if (!hasFilled && !hasTotal) {
    return `<span class="muted">—</span>`;
  }
  const text = `${hasFilled ? filled : "—"} / ${hasTotal ? total : "—"}`;
  const pct = hasFilled && hasTotal && total > 0 ? Math.min(100, Math.round((filled / total) * 100)) : 0;
  return `<div class="project-refinement-ratio">
    <span class="project-refinement-ratio-text">${escapeHtml(text)}</span>
    ${hasFilled && hasTotal && total > 0
      ? `<span class="project-refinement-bar" aria-hidden="true"><span class="project-refinement-bar-fill" style="width:${pct}%"></span></span>`
      : ""}
  </div>`;
}

function toolPreviewButton({ tool: label, version }, ui, copy) {
  const open = version && ui.previewId === version.id && ui.previewTool === version.tool;
  const button = version ? `<button type="button" class="button ghost project-refinement-locate" data-preview-version="${escapeAttr(version.id)}" data-version-tool="${escapeAttr(version.tool)}" aria-expanded="${Boolean(open)}" aria-label="${escapeAttr(`${copy.preview}: ${label}`)}">${escapeHtml(copy.preview)}</button>` : "";
  return button;
}

function toolPreviewDetails(version, ui, copy, locale, colSpan = 6) {
  if (!version || ui.previewId !== version.id || ui.previewTool !== version.tool) return "";
  const data = ui.previewData;
  const counts = new Intl.NumberFormat(locale === "en" ? "en-US" : "zh-CN");
  const decisions = Object.entries(data?.decisions || {}).map(([key, n]) => `${copy.selectionReasons[key] || key}: ${counts.format(n)}`).join(" · ");
  const details = ui.previewError ? `<span role="alert">${escapeHtml(ui.previewError)}</span>`
    : !data ? `<span role="status">${escapeHtml(copy.loadingVersion)}</span>`
    : `<p class="muted">${escapeHtml(copy.previewHint)} <code>${escapeHtml(version.id.slice(0, 12))}</code></p>${decisions ? `<p>${escapeHtml(decisions)}</p>` : ""}<table><thead><tr>${copy.recordHeaders.map((h) => `<th scope="col">${escapeHtml(h)}</th>`).join("")}</tr></thead><tbody>${data.chromosomes.map((c) => `<tr><th scope="row">${escapeHtml(c.chr)}</th>${[c.bp,c.segments,c.gapSegments].map((n) => `<td>${escapeHtml(counts.format(n))}</td>`).join("")}</tr>`).join("")}</tbody></table>`;
  return `<tr class="project-refinement-detail-row"><td colspan="${colSpan}">${details}${renderBackboneComparison(data?.backbone, locale, escapeAttr)}</td></tr>`;
}

let previewRequest = 0;
async function toggleVersionPreview(host, store, button, rerender, deps) {
  const state = store.getState();
  const identity = { workspaceRoot: state.session?.workspacePath, projectId: Number(state.session?.projectId) };
  if (!buildProjectSessionKey(identity)) return;
  const versionId = button.dataset.previewVersion, tool = button.dataset.versionTool;
  const ui = readScopedRefinementUi(state), request = ++previewRequest;
  const close = ui.previewId === versionId && ui.previewTool === tool;
  setRefinementUi(store, { previewId: close ? null : versionId, previewTool: tool, previewRequest: request, previewData: null, previewError: "" }, identity);
  rerender?.(host, store);
  if (close) return;
  const current = () => isSameProjectSession(store.getState(), identity) && readScopedRefinementUi(store.getState()).previewRequest === request;
  try {
    const data = await (deps.previewProjectRefinementVersion || previewProjectRefinementVersion)({ ...identity, versionId, tool, stateOrLocale: state.locale });
    if (!current()) return;
    if (data?.versionId !== versionId || data.tool !== tool || !Array.isArray(data.chromosomes)) throw new Error(state.locale === "en" ? "Version identity mismatch" : "版本身份不匹配");
    setRefinementUi(store, { previewData: data }, identity);
  } catch (error) {
    if (!current()) return;
    setRefinementUi(store, { previewError: String(error?.message || error) }, identity);
  }
  rerender?.(host, store);
}

function summarizeRefinementGroups(groups, copy, locale) {
  const isEn = locale === "en";
  if (!groups.length) return isEn ? "No records" : "暂无记录";
  const parts = [];
  const autoGroup = groups.find(group => group.kind === "auto");
  if (autoGroup) {
    if (autoGroup.rows.length === 1) {
      const row = autoGroup.rows[0];
      const ratio = row.filled != null && row.total != null ? `${row.filled}/${row.total}` : row.total != null ? `—/${row.total}` : "";
      const chrCount = row.chromosomes?.length || 0;
      const chrText = chrCount ? (isEn ? `${chrCount} ${chrCount === 1 ? "chr" : "chrs"}` : `${chrCount} 条染色体`) : "";
      parts.push([row.tool, ratio, chrText].filter(Boolean).join(" "));
    } else {
      const tools = autoGroup.rows.map(row => row.tool).filter(Boolean);
      const best = autoGroup.rows.reduce((acc, row) => {
        if (row.filled != null) acc.filled = Math.max(acc.filled, row.filled);
        if (row.total != null) acc.total = Math.max(acc.total, row.total);
        return acc;
      }, { filled: -1, total: -1 });
      const ratio = best.filled >= 0 && best.total >= 0 ? ` ${best.filled}/${best.total}` : "";
      parts.push(`${copy.autoTitle}${ratio} (${tools.join(", ")})`);
    }
  }
  const importedCount = groups.filter(group => group.kind === "manual-imported").length;
  const pendingCount = groups.filter(group => group.kind === "manual-pending").length;
  if (importedCount > 0) {
    parts.push(isEn
      ? `${copy.manualTitle} ${importedCount} ${importedCount === 1 ? "batch" : "batches"}`
      : `${copy.manualTitle} ${importedCount} 批次`);
  }
  if (pendingCount > 0) {
    parts.push(isEn ? `${pendingCount} pending` : `${pendingCount} 待导回`);
  }
  return parts.join(" · ");
}

let selectionPreviewSeq = 0;

function formatScopeToolLabel(family, tool) {
  const key = normalizeString(tool).toLowerCase();
  if (family === "tel") {
    return MANUAL_REFINEMENT_TEL_TOOL_LABELS[key] || MANUAL_REFINEMENT_TOOL_LABELS[key] || tool;
  }
  return MANUAL_REFINEMENT_TOOL_LABELS[key] || tool;
}

function buildEffectiveScopeMasks(scope, ui) {
  const base = {};
  for (const [k, v] of Object.entries(scope?.masks || {})) {
    base[k] = Boolean(v);
  }
  const gapTools = Array.isArray(scope?.tools?.gap) ? scope.tools.gap : [];
  const telTools = Array.isArray(scope?.tools?.tel) ? scope.tools.tel : [];
  for (const item of gapTools) {
    const key = `gap:${item.tool}`;
    if (!(key in base)) base[key] = Boolean(item.enabled);
  }
  for (const item of telTools) {
    const key = `tel:${item.tool}`;
    if (!(key in base)) base[key] = Boolean(item.enabled);
  }
  if (ui?.selectionScopeId === scope?.scopeId && ui?.selectionMasks && typeof ui.selectionMasks === "object") {
    return { ...base, ...ui.selectionMasks };
  }
  return base;
}

export async function runPreviewRefinementSelection(host, store, payload, rerender, deps = {}) {
  const initialState = store.getState();
  const identity = {
    workspaceRoot: normalizeString(initialState?.session?.workspacePath),
    projectId: Number(initialState?.session?.projectId || 0),
  };
  if (!buildProjectSessionKey(identity)) return null;
  const scopeId = normalizeString(payload?.scopeId);
  if (!scopeId) return null;
  const masks = payload?.masks && typeof payload.masks === "object" ? { ...payload.masks } : {};
  const overrides = Array.isArray(payload?.overrides) ? payload.overrides : [];
  const generation = payload?.generation || null;
  const seq = ++selectionPreviewSeq;

  setRefinementUi(store, {
    selectionScopeId: scopeId,
    selectionGeneration: generation,
    selectionMasks: masks,
    selectionOverrides: overrides,
    selectionPreviewSeq: seq,
    selectionPreviewLoading: true,
    selectionPreview: null,
    selectionError: "",
  }, identity);
  rerender?.(host, store);

  const isCurrent = () => (
    isSameProjectSession(store.getState(), identity)
    && readScopedRefinementUi(store.getState()).selectionPreviewSeq === seq
  );
  try {
    const previewFn = deps.previewRefinementSelection || previewRefinementSelection;
    const preview = await previewFn({
      ...identity,
      request: {
        scopeId,
        ...(generation ? { generation } : {}),
        masks,
        overrides,
      },
      stateOrLocale: initialState?.locale,
    });
    if (!isCurrent()) return null;
    setRefinementUi(store, {
      selectionPreviewLoading: false,
      selectionPreview: preview,
      selectionError: "",
    }, identity);
    rerender?.(host, store);
    return preview;
  } catch (error) {
    if (!isCurrent()) return null;
    setRefinementUi(store, {
      selectionPreviewLoading: false,
      selectionPreview: null,
      selectionError: String(error?.message || error || "Failed to preview refinement selection."),
    }, identity);
    rerender?.(host, store);
    return null;
  }
}

export async function runCommitRefinementSelection(host, store, payload, rerender, deps = {}) {
  const initialState = store.getState();
  const copy = COPY[initialState?.locale === "en" ? "en" : "zh"];
  const identity = {
    workspaceRoot: normalizeString(initialState?.session?.workspacePath),
    projectId: Number(initialState?.session?.projectId || 0),
  };
  if (!buildProjectSessionKey(identity)) return false;
  const ui = readScopedRefinementUi(initialState);
  const preview = payload?.preview || ui.selectionPreview;
  const scopeId = normalizeString(payload?.scopeId || ui.selectionScopeId || preview?.scopeId);
  if (!preview?.previewToken || !scopeId) return false;
  const masks = payload?.masks || ui.selectionMasks || {};
  const overrides = Array.isArray(payload?.overrides)
    ? payload.overrides
    : (Array.isArray(ui.selectionOverrides) ? ui.selectionOverrides : []);
  const generation = payload?.generation ?? ui.selectionGeneration ?? null;

  setRefinementUi(store, {
    inFlight: true,
    busyLabel: copy.workingAction,
    error: "",
    notice: "",
    selectionError: "",
  }, identity);
  rerender?.(host, store);

  try {
    await (deps.flushAssemblyProjectState || flushAssemblyProjectState)(host, store);
    if (!isSameProjectSession(store.getState(), identity)) return false;
    const commitFn = deps.commitRefinementSelection || commitRefinementSelection;
    const committed = await commitFn({
      ...identity,
      request: {
        previewToken: preview.previewToken,
        expectedRevision: Number(preview.expectedRevision ?? 0),
        scopeId,
        ...(generation ? { generation } : {}),
        masks,
        overrides,
      },
      stateOrLocale: initialState?.locale,
    });
    if (!isSameProjectSession(store.getState(), identity)) return false;
    await reloadAuthoritativeProjectStateAfterRefinement(host, store, identity, deps);
    if (!isSameProjectSession(store.getState(), identity)) return false;
    setRefinementUi(store, {
      inFlight: false,
      busyLabel: "",
      selectionScopeId: "",
      selectionGeneration: null,
      selectionMasks: null,
      selectionOverrides: [],
      selectionPreview: null,
      selectionPreviewLoading: false,
      selectionError: "",
      error: "",
      notice: fmt(copy.commitSuccessMsg, {
        gained: committed?.gained ?? 0,
        lost: committed?.lost ?? 0,
        switched: committed?.switched ?? 0,
        rev: committed?.revision ?? "",
      }),
    }, identity);
    rerender?.(host, store);
    return true;
  } catch (error) {
    if (!isSameProjectSession(store.getState(), identity)) return false;
    const msg = String(error?.message || error || "Failed to commit refinement selection.");
    const isStale = msg.includes("CONFLICT_STALE_PREVIEW");
    if (isStale) {
      await reloadAuthoritativeProjectStateAfterRefinement(host, store, identity, deps).catch(() => {});
    }
    setRefinementUi(store, {
      inFlight: false,
      busyLabel: "",
      selectionPreview: isStale ? null : ui.selectionPreview,
      selectionError: isStale ? copy.stalePreviewMsg : msg,
      error: isStale ? copy.stalePreviewMsg : msg,
    }, identity);
    rerender?.(host, store);
    return false;
  }
}

function renderScopeToolGroup(scope, family, toolsOrder, label, effectiveMasks, busy, copy) {
  const declared = Array.isArray(scope?.tools?.[family]) ? scope.tools[family] : [];
  if (!declared.length) return "";
  const declaredByTool = new Map(declared.map((item) => [item.tool, item]));
  const orderedTools = toolsOrder.filter((t) => declaredByTool.has(t));
  for (const item of declared) {
    if (!orderedTools.includes(item.tool)) orderedTools.push(item.tool);
  }
  const boxes = orderedTools.map((tool) => {
    const key = `${family}:${tool}`;
    const checked = Boolean(effectiveMasks[key]);
    return `<label class="project-refinement-tool-check${checked ? " is-checked" : ""}">
      <input
        type="checkbox"
        data-ref-scope-tool-checkbox
        data-scope-id="${escapeAttr(scope.scopeId)}"
        data-tool-key="${escapeAttr(key)}"
        ${checked ? "checked" : ""}
        ${busy ? "disabled" : ""}
      />
      <span>${escapeHtml(formatScopeToolLabel(family, tool))}</span>
    </label>`;
  }).join("");
  return `<div class="project-refinement-tool-group" data-ref-tool-group="${escapeAttr(family)}">
    <span class="project-refinement-tool-group-label">${escapeHtml(label)}</span>
    <div class="project-refinement-tool-checks">${boxes}</div>
  </div>`;
}

function renderScopeLociList(scope, busy, copy) {
  const loci = Array.isArray(scope?.loci) ? scope.loci : [];
  if (!loci.length) return "";
  const items = loci.map((locus) => {
    const modeLabel = copy.modeLabels?.[locus.mode] || locus.mode || "";
    const activeToolLabel = locus.activeTool ? formatScopeToolLabel(locus.family, locus.activeTool) : "—";
    const candidates = (Array.isArray(locus.candidates) ? locus.candidates : []).map((cand) => {
      const toolLabel = formatScopeToolLabel(locus.family, cand.tool);
      const proof = cand.proof || {};
      const deltaBp = proof.accepted_delta_bp ?? proof.patch?.length ?? null;
      const repeats = proof.after?.repeat_count ?? proof.tel_evidence?.repeat_count ?? null;
      const tier = proof.support_tier ?? proof.tel_evidence?.support_tier ?? "";
      const metaParts = [
        cand.status,
        deltaBp != null ? `+${deltaBp} bp` : "",
        repeats != null ? `${repeats}x` : "",
        tier,
      ].filter(Boolean);
      const hydrationBadge = cand.hydrated === false
        ? `<span class="project-refinement-badge is-warn">${escapeHtml(copy.missingBytesBadge)}</span>`
        : `<span class="project-refinement-badge is-ok">${escapeHtml(copy.hydratedBadge)}</span>`;
      const canPin = (cand.status === "closed" || cand.status === "extended") && (!cand.applied || locus.mode !== "pin");
      const pinBtn = canPin
        ? `<button type="button" class="button ghost project-refinement-locate" data-ref-locus-pin data-scope-id="${escapeAttr(scope.scopeId)}" data-slot="${escapeAttr(locus.slot)}" data-candidate-id="${escapeAttr(cand.candidateId)}" ${busy ? "disabled" : ""}>${escapeHtml(copy.pinAction)}</button>`
        : "";
      return `<div class="project-refinement-cand-row${cand.applied ? " is-active" : ""}" data-ref-cand-tool="${escapeAttr(cand.tool)}">
        <span class="project-refinement-tag">${escapeHtml(toolLabel)}</span>
        <span class="muted">${escapeHtml(metaParts.join(" · "))}</span>
        ${hydrationBadge}
        ${pinBtn}
      </div>`;
    }).join("");
    const slotControls = [
      locus.activeCandidateId
        ? `<button type="button" class="button ghost project-refinement-locate" data-ref-locus-undo data-scope-id="${escapeAttr(scope.scopeId)}" data-slot="${escapeAttr(locus.slot)}" ${busy ? "disabled" : ""}>${escapeHtml(copy.undoSlotAction)}</button>`
        : "",
      locus.mode === "pin" || locus.mode === "none"
        ? `<button type="button" class="button ghost project-refinement-locate" data-ref-locus-resume data-scope-id="${escapeAttr(scope.scopeId)}" data-slot="${escapeAttr(locus.slot)}" ${busy ? "disabled" : ""}>${escapeHtml(copy.resumePriorityAction)}</button>`
        : "",
    ].filter(Boolean).join("");
    return `<li class="project-refinement-item" data-ref-slot="${escapeAttr(locus.slot)}">
      <div class="project-refinement-item-main">
        <span class="project-refinement-chr">${escapeHtml(locus.chr)}</span>
        <span>${escapeHtml(locus.slot)}</span>
        <span class="project-refinement-badge is-neutral">${escapeHtml(modeLabel)}</span>
        <span class="project-refinement-tag">${escapeHtml(`${copy.activeToolPrefix}: ${activeToolLabel}`)}</span>
        ${slotControls}
      </div>
      <div class="project-refinement-cands">${candidates}</div>
    </li>`;
  }).join("");
  return `<ul class="project-refinement-sublist" data-ref-scope-loci-list="${escapeAttr(scope.scopeId)}">${items}</ul>`;
}

function renderScopePreviewBanner(scope, ui, busy, copy) {
  if (ui.selectionScopeId !== scope.scopeId) return "";
  if (ui.selectionPreviewLoading) {
    return `<div class="project-refinement-notice" role="status" data-ref-selection-preview><p>${escapeHtml(copy.previewLoading)}</p></div>`;
  }
  if (ui.selectionError) {
    return `<div class="project-refinement-notice is-error" role="alert" data-ref-selection-preview><p>${escapeHtml(ui.selectionError)}</p></div>`;
  }
  const preview = ui.selectionPreview;
  if (!preview) return "";
  const gained = preview.gained?.length || 0;
  const lost = preview.lost?.length || 0;
  const switched = preview.switched?.length || 0;
  const chrs = (preview.changedChromosomes || []).join(", ") || "—";
  const conflicts = Array.isArray(preview.conflicts) ? preview.conflicts : [];
  const pinConflicts = conflicts.filter((c) => c.kind === "pinned_tool_disabled" && c.blocking);
  const protectedCount = preview.protected?.length || 0;
  return `<div class="project-refinement-notice${conflicts.some((c) => c.blocking) ? " is-error" : ""}" role="status" data-ref-selection-preview>
    <div>
      <p>${escapeHtml(gained + lost + switched > 0
        ? fmt(copy.previewSummary, { gained, lost, switched, chrs })
        : copy.previewNoChanges)}</p>
      ${protectedCount > 0 ? `<p class="muted">${escapeHtml(fmt(copy.previewProtected, { n: protectedCount }))}</p>` : ""}
      ${conflicts.map((c) => `<p role="alert">${escapeHtml(c.message)}</p>`).join("")}
    </div>
    <div class="project-refinement-item-actions">
      ${pinConflicts.length
        ? `<button type="button" class="button primary project-refinement-locate" data-ref-selection-clear-pin data-scope-id="${escapeAttr(scope.scopeId)}" ${busy ? "disabled" : ""}>${escapeHtml(copy.previewClearPinAndApply)}</button>`
        : ""}
      ${preview.canCommit
        ? `<button type="button" class="button primary project-refinement-locate" data-ref-selection-commit data-scope-id="${escapeAttr(scope.scopeId)}" ${busy ? "disabled" : ""}>${escapeHtml(copy.previewApply)}</button>`
        : ""}
      <button type="button" class="button ghost project-refinement-locate" data-ref-selection-cancel ${busy ? "disabled" : ""}>${escapeHtml(copy.previewCancel)}</button>
    </div>
  </div>`;
}

function renderRefinementHydrationBanner(refinementScopes, copy) {
  if (refinementScopes?.hydration?.patchBytesAvailable !== false) return "";
  const missingObjs = Array.isArray(refinementScopes?.hydration?.missingSequenceObjects)
    ? refinementScopes.hydration.missingSequenceObjects
    : [];
  return `<div class="project-refinement-notice is-warn" role="status" data-ref-hydration-banner>
    <p>${escapeHtml(fmt(copy.hydrationMissingBanner, { n: missingObjs.length }))}</p>
  </div>`;
}

export function renderProjectRefinementCard(state) {
  const copy = COPY[state?.locale === "en" ? "en" : "zh"];
  const model = buildProjectRefinementModel(state);
  const refinementScopes = resolveRefinementScopes(state);
  const ui = readScopedRefinementUi(state);
  const inFlightForCurrentProject = Boolean(ui.inFlight);
  const busy = Boolean(state?.importer?.inFlight || state?.initializer?.autoPipelineRunning || inFlightForCurrentProject);

  const groups = buildRefinementOverviewGroups(model, copy, {
    refinementScopes,
    packageSummary: state?.initializer?.packageSummary || null,
  });
  const rowCount = groups.reduce((sum, group) => sum + group.rows.length, 0);
  const formattedRowCount = rowCount.toLocaleString(state?.locale === "en" ? "en-US" : "zh-CN");
  const importLabel = inFlightForCurrentProject ? (ui.busyLabel || copy.importingAction) : copy.importAction;
  const defaultExpanded = rowCount > 0 && rowCount <= AUTO_COLLAPSE_REFINEMENT_THRESHOLD;
  const expanded = isOverviewSectionExpanded(state, "refinement", {
    defaultExpanded,
    forceExpanded: Boolean(ui.error || ui.notice || ui.copyFeedback || ui.previewId),
  });
  const summary = !expanded ? summarizeRefinementGroups(groups, copy, state?.locale) : "";
  const hydrationBanner = renderRefinementHydrationBanner(refinementScopes, copy);

  const feedbackBanner = ui.error
    ? `<div class="project-refinement-notice is-error" role="alert" data-project-refinement-notice>
        <p>${escapeHtml(ui.error)}</p>
        <button type="button" class="button ghost project-refinement-locate" data-project-refinement-dismiss-notice>${escapeHtml(copy.dismissNotice)}</button>
      </div>`
    : ui.notice
      ? `<div class="project-refinement-notice" role="status" data-project-refinement-notice>
          <p>${escapeHtml(ui.notice)}</p>
          <button type="button" class="button ghost project-refinement-locate" data-project-refinement-dismiss-notice>${escapeHtml(copy.dismissNotice)}</button>
        </div>`
      : "";

  const copyFeedbackMarkup = ui.copyFeedback
    ? `<p class="muted project-refinement-copy-status" role="status">${escapeHtml(ui.copyFeedback)}</p>`
    : "";

  const hasActionColumn = groups.some((group) => (
    (group.kind === "manual-pending" && Boolean(group.command))
    || (group.kind === "auto" && group.rows.some((row) => Boolean(row.version)))
  ));
  const colCount = hasActionColumn ? 6 : 5;
  const visibleColumns = hasActionColumn ? copy.tableColumns : copy.tableColumns.slice(0, 5);

  const renderFamilyBadge = (family) => {
    const normalized = family === "tel" || family === "mixed" ? family : "gap";
    const label = copy.familyLabels?.[normalized] || normalized;
    return `<span class="project-refinement-kind-badge is-kind-${escapeAttr(normalized)}" data-refinement-kind="${escapeAttr(normalized)}">${escapeHtml(label)}</span>`;
  };

  const theadCells = visibleColumns.map((col, colIndex) => {
    if (colIndex === 3 && copy.resultColumnHelp) {
      return `<th scope="col"><span class="project-refinement-th-label"><span>${escapeHtml(col)}</span><span class="project-refinement-col-help" tabindex="0" role="img" aria-label="${escapeAttr(copy.resultColumnHelp)}" data-app-tooltip="${escapeAttr(copy.resultColumnHelp)}">?</span></span></th>`;
    }
    return `<th scope="col">${escapeHtml(col)}</th>`;
  }).join("");

  const tbodyMarkup = groups.map((group, groupIndex) => {
    const rowSpan = group.rows.length;
    const isLastGroup = groupIndex === groups.length - 1;
    const spanEndClass = isLastGroup ? " is-last-row-span" : "";
    const groupHeaderCell = `<td class="project-refinement-group-cell${spanEndClass}" rowspan="${rowSpan}">
      <div class="project-refinement-group-label">
        <span class="project-refinement-group-title">${escapeHtml(group.headerTitle)}</span>
        ${group.batchShort ? `<code class="project-refinement-batch-id">${escapeHtml(group.batchShort)}</code>` : ""}
        ${group.tag ? `<span class="project-refinement-badge ${group.kind === "manual-pending" ? "is-warn" : "is-neutral"}">${escapeHtml(group.tag)}</span>` : ""}
      </div>
    </td>`;
    const actionCell = hasActionColumn
      ? (group.kind === "manual-pending" && group.command
        ? `<td class="project-refinement-action-cell${spanEndClass}" rowspan="${rowSpan}">
            <button
              type="button"
              class="button ghost project-refinement-locate"
              data-project-refinement-copy="${escapeAttr(group.command)}"
              data-app-tooltip="${escapeAttr(group.command)}"
            >${escapeHtml(copy.copyCommand)}</button>
          </td>`
        : `<td class="project-refinement-action-cell${spanEndClass}" rowspan="${rowSpan}"></td>`)
      : "";

    // Compute contiguous family runs (e.g. Gap rows then Tel rows) within the same batch
    // so mixed Gap + Tel batches visually group their type cell cleanly.
    const familyRunSpans = new Map();
    let runStart = 0;
    while (runStart < group.rows.length) {
      const fam = group.rows[runStart].family || "gap";
      let runEnd = runStart + 1;
      while (runEnd < group.rows.length && (group.rows[runEnd].family || "gap") === fam) {
        runEnd += 1;
      }
      familyRunSpans.set(runStart, { family: fam, span: runEnd - runStart, endsAtBottom: runEnd === group.rows.length });
      runStart = runEnd;
    }

    const toolRowsHtml = group.rows.map((row, idx) => {
      const familyRun = familyRunSpans.get(idx);
      const isFamilyStart = Boolean(familyRun) && idx > 0;
      const familySpanEndClass = familyRun && isLastGroup && familyRun.endsAtBottom ? " is-last-row-span" : "";
      const familyCell = familyRun
        ? `<td class="project-refinement-kind-cell${familySpanEndClass}" rowspan="${familyRun.span}">${renderFamilyBadge(familyRun.family)}</td>`
        : "";
      const ratioContent = `<div class="project-refinement-ratio-stack">${renderRatioCell(row)}${row.adopted != null ? `<small class="project-refinement-adopted">${escapeHtml(formatProjectAdoptionLabel(row, copy))}</small>` : ""}</div>`;
      const rowActionCell = hasActionColumn
        ? (group.kind === "auto"
          ? `<td class="project-refinement-action-cell">${toolPreviewButton(row, ui, copy)}</td>`
          : (idx === 0 ? actionCell : ""))
        : "";
      return `<tr class="project-refinement-row${idx === 0 ? " is-group-start" : ""}${isFamilyStart ? " is-family-start" : ""}">
      ${idx === 0 ? groupHeaderCell : ""}
      ${familyCell}
      <th scope="row" class="project-refinement-tool-cell">${escapeHtml(row.tool)}</th>
      <td class="project-refinement-ratio-cell numeric">${ratioContent}</td>
      <td class="project-refinement-chr-cell">${renderChromosomesCell(row.chromosomes)}</td>
      ${rowActionCell}
    </tr>`;
    }).join("");

    return `${toolRowsHtml}${group.rows.map((row) => toolPreviewDetails(row.version, ui, copy, state?.locale, colCount)).join("")}`;
  }).join("");

  return `<section id="project-refinement" class="project-refinement project-collapsible-section" data-section-expanded="${expanded}" aria-labelledby="project-refinement-title" aria-busy="${inFlightForCurrentProject}">
    <header class="project-section-divider project-refinement-divider project-section-collapsible">
      <h3 id="project-refinement-title"><button type="button" class="project-section-toggle" data-overview-section-toggle="refinement" data-overview-section-default="${defaultExpanded}" aria-expanded="${expanded}" aria-controls="project-refinement-body"><span class="project-section-chevron" aria-hidden="true">${expanded ? "▾" : "▸"}</span><span>${escapeHtml(copy.sectionTitle)}</span></button></h3>
      <span class="project-section-count"><span aria-hidden="true">·</span>${escapeHtml(formattedRowCount)}</span>
      ${summary ? `<span class="project-section-summary" data-app-tooltip="${escapeAttr(summary)}" data-app-tooltip-overflow>${escapeHtml(summary)}</span>` : ""}
      <button
        type="button"
        class="button project-icon-button project-refinement-import-btn"
        aria-label="${escapeAttr(importLabel)}" data-app-tooltip="${escapeAttr(importLabel)}"
        data-project-refinement-import
        ${busy ? "disabled" : ""}
      >${projectIcon("import")}</button>
    </header>
    <div id="project-refinement-body" class="project-section-body"${expanded ? "" : " hidden"}>
      ${feedbackBanner}
      ${copyFeedbackMarkup}
      ${hydrationBanner}
      ${groups.length
        ? `<div class="project-refinement-table-scroll" tabindex="0" role="region" aria-label="${escapeAttr(copy.sectionTitle)}"><table class="project-refinement-table${hasActionColumn ? " has-action-column" : ""}" aria-labelledby="project-refinement-title">
            <colgroup>
              <col class="project-refinement-col-source" />
              <col class="project-refinement-col-kind" />
              <col class="project-refinement-col-tool" />
              <col class="project-refinement-col-result" />
              <col class="project-refinement-col-chr" />
              ${hasActionColumn ? '<col class="project-refinement-col-action" />' : ""}
            </colgroup>
            <thead><tr>${theadCells}</tr></thead>
            <tbody>${tbodyMarkup}</tbody>
          </table></div>`
        : (!hydrationBanner ? `<p class="muted project-refinement-note">${escapeHtml(copy.emptyNote)}</p>` : "")}
    </div>
  </section>`;
}

export function bindProjectRefinementCard(host, store, rerender, deps = {}) {
  if (typeof host?.addEventListener !== "function" || host[PROJECT_REFINEMENT_BOUND]) {
    return;
  }
  host.addEventListener("click", (event) => {
    const toggleSectionBtn = event.target?.closest?.('[data-overview-section-toggle="refinement"]');
    const collapsibleHeader = !toggleSectionBtn
      && !event.target?.closest?.("button, a, input, select, textarea")
      ? event.target?.closest?.("#project-refinement > .project-section-collapsible")
      : null;
    const toggleTarget = toggleSectionBtn
      || collapsibleHeader?.querySelector?.('[data-overview-section-toggle="refinement"]');
    if (toggleTarget) {
      const defaultExpanded = toggleTarget.dataset?.overviewSectionDefault !== "false";
      const fromKeyboard = event?.detail === 0;
      toggleOverviewSection(store.getState(), "refinement", { defaultExpanded });
      rerender?.(host, store);
      if (fromKeyboard) {
        host.querySelector?.('[data-overview-section-toggle="refinement"]')?.focus?.();
      }
      return;
    }
    const preview = event.target?.closest?.("[data-preview-version]");
    if (preview) { void toggleVersionPreview(host, store, preview, rerender, deps); return; }
    const toggleBatchBtn = event.target?.closest?.("[data-project-refinement-toggle-batch]");
    if (toggleBatchBtn) {
      const key = normalizeString(toggleBatchBtn.dataset.projectRefinementToggleBatch);
      const currentKey = normalizeString(readScopedRefinementUi(store.getState()).expandedBatchKey);
      setRefinementUi(store, { expandedBatchKey: currentKey === key ? "" : key });
      rerender?.(host, store);
      return;
    }

    const importBtn = event.target?.closest?.("[data-project-refinement-import]");
    if (importBtn) {
      void runImportManualRefinementResults(host, store, rerender, deps);
      return;
    }

    const undoBtn = event.target?.closest?.("[data-project-refinement-undo]");
    if (undoBtn) {
      void runUndoManualRefinementLocus(
        host,
        store,
        {
          locusId: undoBtn.dataset.locusId,
          chr: undoBtn.dataset.locusChr,
          expectedRevision: undoBtn.dataset.expectedRevision,
        },
        rerender,
        deps,
      );
      return;
    }

    const dismissBtn = event.target?.closest?.("[data-project-refinement-dismiss-notice]");
    if (dismissBtn) {
      setRefinementUi(store, { notice: "", error: "" });
      rerender?.(host, store);
      return;
    }

    const copyBtn = event.target?.closest?.("[data-project-refinement-copy]");
    if (copyBtn) {
      const cmd = normalizeString(copyBtn.dataset.projectRefinementCopy);
      if (!cmd) return;
      const copy = COPY[store.getState()?.locale === "en" ? "en" : "zh"];
      void globalThis.navigator?.clipboard?.writeText?.(cmd).then(() => {
        setRefinementUi(store, { copyFeedback: `${copy.copiedCommand}: ${cmd}` });
        rerender?.(host, store);
      }).catch(() => {});
      return;
    }

    const toggleScopeLociBtn = event.target?.closest?.("[data-ref-scope-toggle-loci]");
    if (toggleScopeLociBtn) {
      const sid = normalizeString(toggleScopeLociBtn.dataset.refScopeToggleLoci);
      const current = normalizeString(readScopedRefinementUi(store.getState()).expandedScopeLociId);
      setRefinementUi(store, { expandedScopeLociId: current === sid ? "" : sid });
      rerender?.(host, store);
      return;
    }

    const commitSelBtn = event.target?.closest?.("[data-ref-selection-commit]");
    if (commitSelBtn) {
      void runCommitRefinementSelection(host, store, { scopeId: commitSelBtn.dataset.scopeId }, rerender, deps);
      return;
    }

    const clearPinBtn = event.target?.closest?.("[data-ref-selection-clear-pin]");
    if (clearPinBtn) {
      const state = store.getState();
      const ui = readScopedRefinementUi(state);
      const conflicts = Array.isArray(ui.selectionPreview?.conflicts) ? ui.selectionPreview.conflicts : [];
      const clearOverrides = [
        ...(Array.isArray(ui.selectionOverrides) ? ui.selectionOverrides : []),
        ...conflicts
          .filter((c) => c.kind === "pinned_tool_disabled" && c.slot)
          .map((c) => ({ slot: c.slot, action: "clear_pin" })),
      ];
      void runPreviewRefinementSelection(host, store, {
        scopeId: clearPinBtn.dataset.scopeId || ui.selectionScopeId,
        generation: ui.selectionGeneration,
        masks: ui.selectionMasks || {},
        overrides: clearOverrides,
      }, rerender, deps).then((preview) => {
        if (preview?.canCommit) {
          return runCommitRefinementSelection(host, store, {
            scopeId: preview.scopeId,
            preview,
            masks: ui.selectionMasks || {},
            overrides: clearOverrides,
          }, rerender, deps);
        }
        return false;
      });
      return;
    }

    const cancelSelBtn = event.target?.closest?.("[data-ref-selection-cancel]");
    if (cancelSelBtn) {
      setRefinementUi(store, {
        selectionScopeId: "",
        selectionGeneration: null,
        selectionMasks: null,
        selectionOverrides: [],
        selectionPreview: null,
        selectionPreviewLoading: false,
        selectionError: "",
      });
      rerender?.(host, store);
      return;
    }

    const pinLocusBtn = event.target?.closest?.("[data-ref-locus-pin]");
    if (pinLocusBtn) {
      const state = store.getState();
      const scopeId = normalizeString(pinLocusBtn.dataset.scopeId);
      const slot = normalizeString(pinLocusBtn.dataset.slot);
      const candidateId = normalizeString(pinLocusBtn.dataset.candidateId);
      const scope = resolveRefinementScopes(state)?.scopes?.find((s) => s.scopeId === scopeId);
      const masks = buildEffectiveScopeMasks(scope, readScopedRefinementUi(state));
      void runPreviewRefinementSelection(host, store, {
        scopeId,
        masks,
        overrides: [{ slot, action: "pin", candidateId }],
      }, rerender, deps);
      return;
    }

    const undoSlotBtn = event.target?.closest?.("[data-ref-locus-undo]");
    if (undoSlotBtn) {
      const state = store.getState();
      const scopeId = normalizeString(undoSlotBtn.dataset.scopeId);
      const slot = normalizeString(undoSlotBtn.dataset.slot);
      const scope = resolveRefinementScopes(state)?.scopes?.find((s) => s.scopeId === scopeId);
      const masks = buildEffectiveScopeMasks(scope, readScopedRefinementUi(state));
      void runPreviewRefinementSelection(host, store, {
        scopeId,
        masks,
        overrides: [{ slot, action: "undo" }],
      }, rerender, deps);
      return;
    }

    const resumeSlotBtn = event.target?.closest?.("[data-ref-locus-resume]");
    if (resumeSlotBtn) {
      const state = store.getState();
      const scopeId = normalizeString(resumeSlotBtn.dataset.scopeId);
      const slot = normalizeString(resumeSlotBtn.dataset.slot);
      const scope = resolveRefinementScopes(state)?.scopes?.find((s) => s.scopeId === scopeId);
      const masks = buildEffectiveScopeMasks(scope, readScopedRefinementUi(state));
      void runPreviewRefinementSelection(host, store, {
        scopeId,
        masks,
        overrides: [{ slot, action: "resume_priority" }],
      }, rerender, deps);
      return;
    }

    const locateBtn = event.target?.closest?.("[data-project-refinement-locate-chr]");
    if (locateBtn) {
      const chrName = normalizeString(locateBtn.dataset.projectRefinementLocateChr);
      const locateSegmentId = normalizeString(locateBtn.dataset.projectRefinementLocateSegmentId);
      if (!chrName) return;
      const state = store.getState();
      store.setState({
        activeRoute: "assembly",
        assembly: {
          ...state.assembly,
          activeTab: "assembly",
          previewRequestedChrName: chrName,
          ...(locateSegmentId ? { previewRequestedFinalPathSegmentId: locateSegmentId } : {}),
          projectExportScrollToBottom: true,
        },
      });
      globalThis.window?.dispatchEvent?.(new Event("gpm-next:route-refresh"));
    }
  });
  host.addEventListener("change", (event) => {
    const checkbox = event.target?.closest?.("[data-ref-scope-tool-checkbox]");
    if (!checkbox) return;
    const state = store.getState();
    const scopeId = normalizeString(checkbox.dataset.scopeId);
    const toolKey = normalizeString(checkbox.dataset.toolKey);
    if (!scopeId || !toolKey) return;
    const ui = readScopedRefinementUi(state);
    const scope = resolveRefinementScopes(state)?.scopes?.find((s) => s.scopeId === scopeId);
    const masks = buildEffectiveScopeMasks(scope, ui);
    masks[toolKey] = Boolean(checkbox.checked);
    void runPreviewRefinementSelection(host, store, {
      scopeId,
      generation: ui.selectionScopeId === scopeId ? ui.selectionGeneration : null,
      masks,
      overrides: ui.selectionScopeId === scopeId && Array.isArray(ui.selectionOverrides) ? ui.selectionOverrides : [],
    }, rerender, deps);
  });
  host[PROJECT_REFINEMENT_BOUND] = true;
}
