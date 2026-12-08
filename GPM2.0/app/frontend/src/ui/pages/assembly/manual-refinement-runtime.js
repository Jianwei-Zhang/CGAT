import { pickSaveFilePath } from "../../../services/backend-api.js";
import { exportManualRefinement } from "../../../services/workflow-api.js";
import {
  getLinkedServerWorkspaces,
  submitManualRefinementClusterJob,
} from "../../../services/hpc-web-client.js";
import { requestServerPathPicker } from "../../shell/server-path-picker.js";
import {
  buildDegapProjectStateForPersistence,
  normalizeDegapRuntimeState,
} from "./degap-state.js";
import {
  getCurrentChrFinalPath,
  resolveCurrentFinalPathChrName,
} from "./final-path-state.js";
import {
  DEFAULT_MANUAL_REFINEMENT_TOOL_PARAMS,
  MANUAL_REFINEMENT_GAP_TOOLS,
  MANUAL_REFINEMENT_SETTINGS_TABS,
  MANUAL_REFINEMENT_TEL_TOOLS,
  MANUAL_REFINEMENT_TEL_TOOL_LABELS,
  MANUAL_REFINEMENT_TOOL_LABELS,
  addManualRefinementGapTool,
  addManualRefinementTelTool,
  buildManualRefinementExportBaseName,
  buildManualRefinementExportRequest,
  extractFileName,
  normalizeManualRefinementState,
  normalizeManualRefinementToolParams,
  removeManualRefinementGapTool,
  removeManualRefinementTelTool,
  resolveManualRefinementGapCandidate,
  resolveManualRefinementTelCandidate,
  setManualRefinementTelMotif,
} from "./manual-refinement-state.js";

const MANUAL_REF_CARD_BOUND = Symbol("manualRefinementCardBound");
const MANUAL_REF_TOAST_TIMERS = new WeakMap();
const MANUAL_REF_FEEDBACK_TOAST_MS = 1200;
const MANUAL_REF_ERROR_TOAST_MS = 2400;

function clearManualRefinementToastTimer(store, timerApi = globalThis) {
  const existing = store && typeof store === "object" ? MANUAL_REF_TOAST_TIMERS.get(store) : null;
  if (existing?.timerId !== null && existing?.timerId !== undefined) {
    timerApi?.clearTimeout?.(existing.timerId);
  }
  if (store && typeof store === "object") {
    MANUAL_REF_TOAST_TIMERS.delete(store);
  }
}

function scheduleManualRefinementToastDismiss(host, store, nextManual, deps = {}) {
  if (!store || typeof store !== "object") {
    return;
  }
  const timerApi = deps.timerApi || globalThis;
  clearManualRefinementToastTimer(store, timerApi);
  const message = normalizeString(nextManual?.error || nextManual?.feedback);
  if (!message || nextManual?.exporting) {
    return;
  }
  const durationMs = nextManual?.error
    ? Number(deps.errorToastDurationMs ?? MANUAL_REF_ERROR_TOAST_MS)
    : Number(deps.toastDurationMs ?? MANUAL_REF_FEEDBACK_TOAST_MS);
  if (!Number.isFinite(durationMs) || durationMs <= 0 || typeof timerApi?.setTimeout !== "function") {
    return;
  }
  const token = Symbol("manualRefToast");
  const timerId = timerApi.setTimeout(() => {
    const active = MANUAL_REF_TOAST_TIMERS.get(store);
    if (active?.token !== token) {
      return;
    }
    MANUAL_REF_TOAST_TIMERS.delete(store);
    const latestState = store.getState();
    const latestDegap = normalizeDegapRuntimeState(latestState?.assembly?.degap);
    const latestManual = normalizeManualRefinementState(latestDegap.manualRefinement);
    if (!latestManual.feedback && !latestManual.error) {
      return;
    }
    const clearedManual = normalizeManualRefinementState({
      ...latestManual,
      feedback: "",
      error: "",
    });
    const clearedDegap = normalizeDegapRuntimeState({
      ...latestDegap,
      manualRefinement: clearedManual,
    });
    store.setState({
      ...latestState,
      assembly: {
        ...latestState.assembly,
        degap: clearedDegap,
        degapProjectState: buildDegapProjectStateForPersistence(clearedDegap),
      },
    });
    const routeRoot = host?.closest?.("#route-host") || host?.ownerDocument || host;
    const liveToasts = typeof routeRoot?.querySelectorAll === "function"
      ? Array.from(routeRoot.querySelectorAll("[data-final-path-toast]"))
      : [];
    if (liveToasts.length && liveToasts.every((node) => typeof node?.remove === "function")) {
      liveToasts.forEach((node) => node.remove());
      return;
    }
    deps.rerender?.(host, store);
  }, durationMs);
  timerId?.unref?.();
  MANUAL_REF_TOAST_TIMERS.set(store, { token, timerId });
}

function normalizeString(value) {
  return String(value ?? "").trim();
}

function getManualRefinementState(store) {
  const degap = normalizeDegapRuntimeState(store.getState()?.assembly?.degap);
  return normalizeManualRefinementState(degap.manualRefinement);
}

function isSameProjectSession(store, { workspaceRoot, projectId }) {
  const latest = store.getState();
  return (
    normalizeString(latest?.session?.workspacePath) === normalizeString(workspaceRoot)
    && Number(latest?.session?.projectId || 0) === Number(projectId || 0)
  );
}

function formatCompactTimestamp(now = new Date()) {
  const pad = (n) => String(Math.trunc(Number(n) || 0)).padStart(2, "0");
  return [
    String(now.getFullYear()).padStart(4, "0"),
    pad(now.getMonth() + 1),
    pad(now.getDate()),
    pad(now.getHours()),
    pad(now.getMinutes()),
    pad(now.getSeconds()),
  ].join("");
}

function updateManualRefinementState(host, store, updater, deps = {}, { persist = false } = {}) {
  const state = store.getState();
  const currentDegap = normalizeDegapRuntimeState(state?.assembly?.degap);
  const currentManual = normalizeManualRefinementState(currentDegap.manualRefinement);
  const patch = typeof updater === "function" ? updater(currentManual) : updater;
  const nextManual = normalizeManualRefinementState({
    ...currentManual,
    ...(patch || {}),
  });
  const nextDegap = normalizeDegapRuntimeState({
    ...currentDegap,
    manualRefinement: nextManual,
  });
  store.setState({
    ...state,
    assembly: {
      ...state.assembly,
      degap: nextDegap,
      degapProjectState: buildDegapProjectStateForPersistence(nextDegap),
    },
  });
  const touchedToast = Boolean(
    patch
    && (Object.prototype.hasOwnProperty.call(patch, "feedback")
      || Object.prototype.hasOwnProperty.call(patch, "error")
      || Object.prototype.hasOwnProperty.call(patch, "exporting")),
  );
  if (touchedToast) {
    scheduleManualRefinementToastDismiss(host, store, nextManual, deps);
  }
  deps.rerender?.(host, store);
  if (persist && typeof deps.persistDegapProjectState === "function") {
    void deps.persistDegapProjectState(host, store);
  }
  return nextManual;
}

export function recordManualRefinementExportReceipt(host, store, receipt, deps = {}) {
  const latest = getManualRefinementState(store);
  const state = store.getState();
  const isEn = state?.locale === "en";
  if (Number(state.projectExport?.projectId || 0) === Number(state.session?.projectId || 0)
      && normalizeString(state.projectExport?.workspacePath) === normalizeString(state.session?.workspacePath)) {
    store.setState({ projectExport: { ...state.projectExport, manualRefinementExports: [receipt,
      ...(state.projectExport?.manualRefinementExports || []).filter((row) => row.batchSha256 !== receipt.batchSha256),
    ].slice(0, 20) } });
  }
  return updateManualRefinementState(host, store, {
    exporting: false,
    receiptDismissed: false,
    error: "",
    feedback: isEn
      ? `Exported ${receipt.tasksCount} refinement task(s)`
      : `已导出精修任务（${receipt.tasksCount} 项）`,
    lastExport: receipt,
    exportedBatches: [
      receipt,
      ...latest.exportedBatches.filter((item) => item.batchSha256 !== receipt.batchSha256),
    ].slice(0, 20),
  }, deps);
}

export function openManualRefinementPanel(host, store, deps = {}) {
  updateManualRefinementState(host, store, { panelOpen: true, error: "" }, deps);
}

export function registerManualRefinementLocus(host, store, payload = {}, deps = {}) {
  const state = store.getState();
  const isEn = state?.locale === "en";
  const chrName = normalizeString(payload.chrName || payload.chr);
  const kind = normalizeString(payload.kind).toLowerCase();
  const segmentId = normalizeString(payload.segmentId || payload.segment_id);
  const requestedTool = normalizeString(payload.tool).toLowerCase() || "degap";
  const toggle = payload.toggle === true;
  const finalPathEntry = chrName
    ? state.assembly?.finalPathByChr?.[chrName] || getCurrentChrFinalPath(state.assembly)
    : getCurrentChrFinalPath(state.assembly);

  let candidate = null;
  if (kind === "gap") {
    candidate = resolveManualRefinementGapCandidate(finalPathEntry, segmentId, requestedTool);
  } else if (kind === "tel_left") {
    candidate = resolveManualRefinementTelCandidate(finalPathEntry, segmentId, "left", requestedTool);
  } else if (kind === "tel_right") {
    candidate = resolveManualRefinementTelCandidate(finalPathEntry, segmentId, "right", requestedTool);
  }

  if (!candidate) {
    updateManualRefinementState(host, store, {
      panelOpen: true,
      feedback: "",
      error: kind === "gap"
        ? (isEn
          ? "Gap requires contig flanks on both sides"
          : "缺口两侧需均为 Contig")
        : (isEn
          ? "Only first/last contig endpoints are eligible"
          : "仅首尾 Contig 端点可用"),
    }, deps);
    return false;
  }

  const current = getManualRefinementState(store);
  if (candidate.kind === "gap") {
    const result = addManualRefinementGapTool(current.loci, candidate, requestedTool);
    const toolLabel = MANUAL_REFINEMENT_TOOL_LABELS[result.tool] || result.tool;
    if (result.duplicate) {
      if (toggle) {
        const nextLoci = removeManualRefinementGapTool(current.loci, candidate.locusKey, result.tool);
        updateManualRefinementState(host, store, {
          panelOpen: true,
          loci: nextLoci,
          error: "",
          feedback: isEn ? `Removed ${toolLabel}` : `已取消 ${toolLabel}`,
        }, deps, { persist: true });
        return { queued: false, action: "removed" };
      }
      updateManualRefinementState(host, store, {
        panelOpen: true,
        error: "",
        feedback: isEn ? `Already queued: ${toolLabel}` : `已在队列：${toolLabel}`,
      }, deps);
      return false;
    }
    updateManualRefinementState(host, store, {
      panelOpen: true,
      loci: result.loci,
      error: "",
      feedback: isEn ? `Added ${toolLabel}` : `已添加 ${toolLabel}`,
    }, deps, { persist: true });
    return toggle ? { queued: true, action: "added" } : true;
  }

  const telCandidate = !candidate.motif && current.telMotif
    ? { ...candidate, motif: current.telMotif }
    : candidate;
  const telResult = addManualRefinementTelTool(current.loci, telCandidate, requestedTool);
  const telToolLabel = MANUAL_REFINEMENT_TEL_TOOL_LABELS[telResult.tool] || MANUAL_REFINEMENT_TOOL_LABELS[telResult.tool] || telResult.tool;
  const telLabel = candidate.kind === "tel_right"
    ? (isEn ? `right telomere (${telToolLabel})` : `右端粒 · ${telToolLabel}`)
    : (isEn ? `left telomere (${telToolLabel})` : `左端粒 · ${telToolLabel}`);
  if (telResult.duplicate) {
    if (toggle) {
      const nextLoci = removeManualRefinementTelTool(current.loci, candidate.locusKey, telResult.tool);
      updateManualRefinementState(host, store, {
        panelOpen: true,
        loci: nextLoci,
        error: "",
        feedback: isEn ? `Removed ${telLabel}` : `已取消${telLabel}`,
      }, deps, { persist: true });
      return { queued: false, action: "removed" };
    }
    updateManualRefinementState(host, store, {
      panelOpen: true,
      error: "",
      feedback: isEn ? `Already queued: ${telLabel}` : `已在队列：${telLabel}`,
    }, deps);
    return false;
  }

  updateManualRefinementState(host, store, {
    panelOpen: true,
    loci: telResult.loci,
    error: "",
    feedback: isEn ? `Added ${telLabel}` : `已添加${telLabel}`,
  }, deps, { persist: true });
  return toggle ? { queued: true, action: "added" } : true;
}

async function exportCurrentChrRefinementTasks(host, store, deps = {}, options = {}) {
  // Freeze project identity, scope, and queued loci BEFORE opening the file picker
  // so switching project/chromosome mid-dialog can never send the export elsewhere.
  const initialState = store.getState();
  const isEn = initialState?.locale === "en";
  const frozenWorkspaceRoot = normalizeString(initialState?.session?.workspacePath);
  const frozenProjectId = Number(initialState?.session?.projectId || 0);
  const frozenProjectName = normalizeString(initialState?.session?.projectName || frozenProjectId || "project");
  const frozenScope = "current-chr";
  const frozenChrName = normalizeString(options?.chrName || resolveCurrentFinalPathChrName(initialState?.assembly));
  const frozenManual = getManualRefinementState(store);

  if (!frozenWorkspaceRoot || !frozenProjectId) {
    updateManualRefinementState(host, store, {
      error: isEn ? "Open a project before exporting refinement tasks." : "请先打开有效项目再导出精修任务。",
      feedback: "",
    }, deps);
    return false;
  }

  const built = buildManualRefinementExportRequest(frozenManual, {
    scope: frozenScope,
    chrName: frozenChrName,
    locale: initialState?.locale,
  });
  if (!built.ok) {
    updateManualRefinementState(host, store, { error: built.error, feedback: "" }, deps);
    return false;
  }

  const timestamp = typeof deps.getExportTimestamp === "function"
    ? String(deps.getExportTimestamp() || "")
    : formatCompactTimestamp();
  const baseName = buildManualRefinementExportBaseName({
    projectName: frozenProjectName,
    chrName: frozenChrName,
    scope: frozenScope,
  });
  const defaultZipName = timestamp ? `${baseName}_${timestamp}.zip` : `${baseName}.zip`;

  const pickSave = deps.pickSaveFilePath || pickSaveFilePath;
  const outputPath = await pickSave({
    defaultPath: defaultZipName,
    filters: [{ name: "ZIP", extensions: ["zip"] }],
  }, initialState);
  if (!outputPath) {
    return false;
  }

  if (!isSameProjectSession(store, { workspaceRoot: frozenWorkspaceRoot, projectId: frozenProjectId })) {
    return false;
  }

  updateManualRefinementState(host, store, {
    exporting: true,
    error: "",
    feedback: isEn ? "Saving current Final Path and exporting refinement tasks (.zip)..." : "正在保存当前 Final Path 并导出精修任务包（.zip）...",
  }, deps);

  try {
    if (typeof deps.flushAssemblyProjectState === "function") {
      await deps.flushAssemblyProjectState(host, store);
    }
    if (!isSameProjectSession(store, { workspaceRoot: frozenWorkspaceRoot, projectId: frozenProjectId })) {
      return false;
    }
    const exportFn = deps.exportManualRefinement || exportManualRefinement;
    const summary = await exportFn({
      workspaceRoot: frozenWorkspaceRoot,
      projectId: frozenProjectId,
      outputPath,
      request: built.request,
      stateOrLocale: initialState,
    });
    const batchSha256 = normalizeString(summary?.batch_sha256 || summary?.batchSha256);
    const receipt = {
      batchSha256: batchSha256 || "exported",
      exportedAt: new Date().toISOString(),
      outputPath,
      outputFileName: extractFileName(outputPath) || "refinement_tasks.zip",
      scope: frozenScope,
      chrName: frozenChrName,
      lociCount: Number(summary?.loci ?? built.request.loci.length),
      tasksCount: Number(summary?.tasks ?? built.request.loci.reduce((n, locus) => n + locus.tools.length, 0)),
      readsMode: frozenManual.readsMode,
      loci: built.loci,
      status: "exported_awaiting_server",
    };
    if (isSameProjectSession(store, { workspaceRoot: frozenWorkspaceRoot, projectId: frozenProjectId })) {
      recordManualRefinementExportReceipt(host, store, receipt, deps);
    }
    return true;
  } catch (error) {
    if (isSameProjectSession(store, { workspaceRoot: frozenWorkspaceRoot, projectId: frozenProjectId })) {
      updateManualRefinementState(host, store, {
        exporting: false,
        feedback: "",
        error: String(error?.message || error || (isEn ? "Failed to export refinement tasks." : "导出精修任务失败。")),
      }, deps);
    }
    return false;
  }
}

export async function submitCurrentChrRefinementToCluster(host, store, deps = {}, { chrName = "" } = {}) {
  const initialState = store.getState();
  const isEn = initialState.locale === "en";
  const frozenWorkspaceRoot = normalizeString(initialState.session?.workspacePath);
  const frozenProjectId = Number(initialState.session?.projectId);
  const frozenChrName = normalizeString(chrName || initialState.assembly?.selectedChrName);
  const frozenScope = "current-chr";
  const frozenManual = getManualRefinementState(initialState);
  const frozenLoci = selectManualRefinementLociByScope(frozenManual.loci, frozenScope, frozenChrName);

  if (!frozenWorkspaceRoot || !Number.isFinite(frozenProjectId)) {
    updateManualRefinementState(host, store, {
      error: isEn ? "Open a project before submitting manual refinement." : "请先打开项目再提交手动精修。",
      feedback: "",
    }, deps);
    return false;
  }
  const built = buildManualRefinementRequest({
    manualState: frozenManual,
    loci: frozenLoci,
    isEn,
    telomereMotifs: initialState.assembly?.grtView?.telomereMotifs || [],
  });
  if (!built.ok) {
    updateManualRefinementState(host, store, { error: built.error, feedback: "" }, deps);
    return false;
  }

  let serverWorkspaceRoot = "";
  try {
    const linkRes = await getLinkedServerWorkspaces(frozenWorkspaceRoot);
    serverWorkspaceRoot = normalizeString(linkRes?.link?.serverWorkspaceRoot);
  } catch {
    serverWorkspaceRoot = "";
  }
  if (!serverWorkspaceRoot) {
    serverWorkspaceRoot = await requestServerPathPicker({
      mode: "workspace",
      title: isEn
        ? "Select the matching CGAT Server workspace on the cluster"
        : "首次提交请指定当前项目对应的服务器 CGAT Server 工作区目录",
      locale: initialState.locale,
    });
    if (!serverWorkspaceRoot) {
      return false;
    }
  }

  updateManualRefinementState(host, store, {
    exporting: true,
    error: "",
    feedback: isEn
      ? "Saving Final Path and submitting manual refinement job to HPC scheduler..."
      : "正在保存当前 Final Path 并直接提交手动精修作业至集群调度器...",
  }, deps);

  try {
    if (typeof deps.flushAssemblyProjectState === "function") {
      await deps.flushAssemblyProjectState(host, store);
    }
    if (!isSameProjectSession(store, { workspaceRoot: frozenWorkspaceRoot, projectId: frozenProjectId })) {
      return false;
    }
    const submitFn = deps.submitManualRefinementClusterJob || submitManualRefinementClusterJob;
    const res = await submitFn({
      workspaceRoot: frozenWorkspaceRoot,
      projectId: frozenProjectId,
      request: built.request,
      serverWorkspaceRoot,
    });
    const job = res?.job;
    if (job?.id) {
      const prevHpc = store.getState()?.hpcJobs || { jobs: [] };
      const nextJobs = [job, ...(prevHpc.jobs || []).filter((j) => j.id !== job.id)];
      store.setState({ hpcJobs: { ...prevHpc, jobs: nextJobs } });
    }
    const jobLabel = job?.externalJobId ? `#${job.externalJobId}` : (job?.id || "");
    updateManualRefinementState(host, store, {
      exporting: false,
      error: "",
      feedback: isEn
        ? `Submitted to Job Panel (${jobLabel}). Results will auto-verify and import upon completion.`
        : `已提交至作业执行面板（${jobLabel}），计算完成后将自动 SHA-256 校验并回流结果！`,
    }, deps);
    return true;
  } catch (error) {
    if (isSameProjectSession(store, { workspaceRoot: frozenWorkspaceRoot, projectId: frozenProjectId })) {
      updateManualRefinementState(host, store, {
        exporting: false,
        feedback: "",
        error: String(error?.message || error || (isEn ? "Failed to submit manual refinement job." : "提交集群精修作业失败。")),
      }, deps);
    }
    return false;
  }
}

async function copyTextToClipboard(text) {
  if (globalThis.navigator?.clipboard?.writeText) {
    await globalThis.navigator.clipboard.writeText(text);
    return true;
  }
  return false;
}

export function bindManualRefinementCard(host, store, deps = {}) {
  if (typeof host?.addEventListener !== "function" || host[MANUAL_REF_CARD_BOUND]) {
    return;
  }
  host.addEventListener("click", (event) => {
    const toggle = event.target?.closest?.("[data-manual-ref-toggle]");
    if (toggle) {
      const current = getManualRefinementState(store);
      updateManualRefinementState(host, store, { panelOpen: !current.panelOpen }, deps);
      return;
    }

    const scopeBtn = event.target?.closest?.("[data-manual-ref-scope]");
    if (scopeBtn) {
      const nextScope = scopeBtn.dataset.manualRefScope === "all" ? "all" : "current-chr";
      updateManualRefinementState(host, store, { viewScope: nextScope, panelOpen: true }, deps);
      return;
    }

    const settingsOpenBtn = event.target?.closest?.("[data-manual-ref-settings-open]");
    if (settingsOpenBtn) {
      updateManualRefinementState(host, store, { settingsOpen: true, error: "" }, deps);
      return;
    }

    const settingsCloseBtn = event.target?.closest?.("[data-manual-ref-settings-close]");
    if (settingsCloseBtn) {
      updateManualRefinementState(host, store, { settingsOpen: false }, deps);
      return;
    }

    if (event.target?.matches?.("[data-manual-ref-settings-modal]")) {
      updateManualRefinementState(host, store, { settingsOpen: false }, deps);
      return;
    }

    const settingsTabBtn = event.target?.closest?.("[data-manual-ref-settings-tab]");
    if (settingsTabBtn) {
      const tab = normalizeString(settingsTabBtn.dataset.manualRefSettingsTab);
      if (MANUAL_REFINEMENT_SETTINGS_TABS.includes(tab)) {
        updateManualRefinementState(host, store, { settingsTab: tab }, deps);
      }
      return;
    }

    const resetTabBtn = event.target?.closest?.("[data-manual-ref-settings-reset-tab]");
    if (resetTabBtn) {
      updateManualRefinementState(host, store, (current) => {
        if (current.settingsTab === "reads") {
          return { readsMode: "inherit", hifiReadsInput: "", ontReadsInput: "", error: "" };
        }
        const tool = current.settingsTab;
        if (!MANUAL_REFINEMENT_GAP_TOOLS.includes(tool)) {
          return {};
        }
        return {
          toolParams: {
            ...current.toolParams,
            [tool]: { ...DEFAULT_MANUAL_REFINEMENT_TOOL_PARAMS[tool] },
          },
          error: "",
        };
      }, deps, { persist: true });
      return;
    }

    const resetAllBtn = event.target?.closest?.("[data-manual-ref-settings-reset-all]");
    if (resetAllBtn) {
      updateManualRefinementState(host, store, {
        toolParams: normalizeManualRefinementToolParams({}),
        readsMode: "inherit",
        hifiReadsInput: "",
        ontReadsInput: "",
        error: "",
      }, deps, { persist: true });
      return;
    }

    const removeToolBtn = event.target?.closest?.("[data-manual-ref-remove-tool]");
    if (removeToolBtn) {
      const key = normalizeString(removeToolBtn.dataset.manualRefLocusKey);
      const tool = normalizeString(removeToolBtn.dataset.manualRefTool);
      updateManualRefinementState(host, store, (current) => {
        const target = current.loci.find((item) => item.locusKey === key);
        const nextLoci = target?.kind === "gap"
          ? removeManualRefinementGapTool(current.loci, key, tool)
          : removeManualRefinementTelTool(current.loci, key, tool);
        return { loci: nextLoci, error: "", feedback: "" };
      }, deps, { persist: true });
      return;
    }

    const removeBtn = event.target?.closest?.("[data-manual-ref-remove]");
    if (removeBtn) {
      const key = normalizeString(removeBtn.dataset.manualRefRemove);
      updateManualRefinementState(host, store, (current) => ({
        loci: current.loci.filter((item) => item.locusKey !== key),
        error: "",
        feedback: "",
      }), deps, { persist: true });
      return;
    }

    const dismissReceiptBtn = event.target?.closest?.("[data-manual-ref-dismiss-receipt]");
    if (dismissReceiptBtn) {
      updateManualRefinementState(host, store, { receiptDismissed: true }, deps);
      return;
    }

    const clearReadsBtn = event.target?.closest?.("[data-manual-ref-clear-reads]");
    if (clearReadsBtn) {
      const field = normalizeString(clearReadsBtn.dataset.manualRefClearReads);
      updateManualRefinementState(host, store, () => ({
        ...(field === "ont" ? { ontReadsInput: "" } : { hifiReadsInput: "" }),
        readsMode: "override",
        error: "",
      }), deps, { persist: true });
      return;
    }

    const clearAll = event.target?.closest?.("[data-manual-ref-clear-all]");
    if (clearAll) {
      const targetChr = normalizeString(clearAll.dataset?.manualRefChr);
      updateManualRefinementState(host, store, (current) => ({
        loci: targetChr ? current.loci.filter((item) => item.chr !== targetChr) : [],
        error: "",
        feedback: "",
      }), deps, { persist: true });
      return;
    }

    const copyBtn = event.target?.closest?.("[data-manual-ref-copy-cmd]");
    if (copyBtn) {
      const command = normalizeString(copyBtn.dataset.manualRefCopyCmd);
      if (!command) return;
      const isEn = store.getState()?.locale === "en";
      void copyTextToClipboard(command).then((copied) => {
        updateManualRefinementState(host, store, {
          error: "",
          feedback: copied
            ? (isEn ? "Command copied" : "已复制命令")
            : (isEn ? "Copy manually" : "请手动复制命令"),
        }, deps);
      }).catch(() => {
        updateManualRefinementState(host, store, {
          error: "",
          feedback: isEn ? "Copy manually" : "请手动复制命令",
        }, deps);
      });
      return;
    }

    const submitClusterBtn = event.target?.closest?.('[data-manual-ref-submit-cluster="current-chr"]');
    if (submitClusterBtn) {
      const targetChr = normalizeString(submitClusterBtn.dataset?.manualRefChr);
      void submitCurrentChrRefinementToCluster(host, store, deps, { chrName: targetChr });
      return;
    }

    const exportBtn = event.target?.closest?.('[data-manual-ref-export="current-chr"]');
    if (exportBtn) {
      const targetChr = normalizeString(exportBtn.dataset?.manualRefChr);
      void exportCurrentChrRefinementTasks(host, store, deps, { chrName: targetChr });
    }
  });

  host.addEventListener("change", (event) => {
    const unlimitedToggle = event.target?.closest?.("[data-manual-ref-param-unlimited]");
    if (unlimitedToggle) {
      const tool = normalizeString(unlimitedToggle.dataset.manualRefParamTool);
      const field = normalizeString(unlimitedToggle.dataset.manualRefParamUnlimited);
      if (tool === "degap" && (field === "max_extension_rounds" || field === "max_extension_bp")) {
        updateManualRefinementState(host, store, (current) => ({
          toolParams: {
            ...current.toolParams,
            degap: {
              ...current.toolParams.degap,
              [field]: unlimitedToggle.checked
                ? "unlimited"
                : DEFAULT_MANUAL_REFINEMENT_TOOL_PARAMS.degap[field],
            },
          },
          error: "",
        }), deps, { persist: true });
      }
      return;
    }

    const paramInput = event.target?.closest?.("[data-manual-ref-param-field]");
    if (paramInput) {
      const tool = normalizeString(paramInput.dataset.manualRefParamTool);
      const field = normalizeString(paramInput.dataset.manualRefParamField);
      if (!MANUAL_REFINEMENT_GAP_TOOLS.includes(tool) || !field) {
        return;
      }
      const nextValue = paramInput.type === "checkbox" ? Boolean(paramInput.checked) : paramInput.value;
      updateManualRefinementState(host, store, (current) => ({
        toolParams: {
          ...current.toolParams,
          [tool]: {
            ...current.toolParams[tool],
            [field]: nextValue,
          },
        },
        error: "",
      }), deps, { persist: true });
      return;
    }

    const toolSelect = event.target?.closest?.("[data-manual-ref-tool-select]");
    if (toolSelect) {
      const key = normalizeString(toolSelect.dataset.manualRefLocusKey);
      const tool = normalizeString(toolSelect.value).toLowerCase();
      updateManualRefinementState(host, store, (current) => {
        const nextLoci = [];
        for (const item of current.loci) {
          if (item.locusKey !== key) {
            nextLoci.push(item);
            continue;
          }
          const allowed = item.kind === "gap" ? MANUAL_REFINEMENT_GAP_TOOLS : MANUAL_REFINEMENT_TEL_TOOLS;
          if (!allowed.includes(tool)) {
            nextLoci.push(item);
            continue;
          }
          const tools = toolSelect.checked
            ? [...item.tools.filter((id) => id !== tool), tool]
            : item.tools.filter((id) => id !== tool);
          // Removing all tools from a locus removes the locus cleanly rather than silently re-enabling DEGAP.
          if (tools.length > 0) {
            nextLoci.push({ ...item, tools });
          }
        }
        return { loci: nextLoci, error: "" };
      }, deps, { persist: true });
      return;
    }

    const readsModeInput = event.target?.closest?.("[data-manual-ref-reads-mode]");
    if (readsModeInput) {
      const mode = readsModeInput.value === "override" ? "override" : "inherit";
      updateManualRefinementState(host, store, {
        readsMode: mode,
        error: "",
      }, deps, { persist: true });
      return;
    }

    const motifInput = event.target?.closest?.("[data-manual-ref-motif-input]");
    if (motifInput) {
      const key = normalizeString(motifInput.dataset?.manualRefLocusKey);
      const motif = normalizeString(motifInput.value).toUpperCase();
      updateManualRefinementState(host, store, (current) => ({
        ...(key ? {} : { telMotif: motif }),
        loci: key
          ? current.loci.map((item) => (item.locusKey === key ? { ...item, motif } : item))
          : setManualRefinementTelMotif(current.loci, motif),
        error: "",
      }), deps, { persist: true });
      return;
    }

    const readsField = event.target?.closest?.("[data-manual-ref-reads-field]");
    if (readsField) {
      const field = normalizeString(readsField.dataset.manualRefReadsField);
      const value = normalizeString(readsField.value);
      updateManualRefinementState(host, store, {
        readsMode: "override",
        ...(field === "ont" ? { ontReadsInput: value } : { hifiReadsInput: value }),
        error: "",
      }, deps, { persist: true });
    }
  });

  host.addEventListener("keydown", (event) => {
    if (event.key !== "Escape") {
      return;
    }
    const current = getManualRefinementState(store);
    if (current.settingsOpen) {
      updateManualRefinementState(host, store, { settingsOpen: false }, deps);
    }
  });

  host[MANUAL_REF_CARD_BOUND] = true;
}
