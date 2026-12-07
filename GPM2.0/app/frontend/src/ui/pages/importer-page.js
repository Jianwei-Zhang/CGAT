import { bindProjectLibrary, libraryLabels } from "./project-library-view.js";
import { moveProjectToPartition, revealProjectPartition } from "../../services/project-library.js";
import { releaseProjectPathOverview } from "./project-export-page.js";
import { prepareProjectOverviewSources } from "./project-overview-preparation.js";
import { archiveImportForm, localWorkspaceTimestamp, relocateWorkspaceSuggestion, projectEntryBusy } from "../../services/project-drop-controller.js";
import { readWorkspaceHistory as readSharedHistory, writeWorkspaceHistory as writeSharedHistory, updateWorkspaceHistory as updateSharedHistory, workspacePathIdentity } from "../../services/workspace-history.js";
import {
  copyProjectWorkspace,
  deleteWorkspaceDirectory,
  getProjectCopyDefaults,
  importAddDatasetPackage,
  importExtractedBundle,
  importZipBundle,
  listProjectInitializerOptions,
  requestImportCancel,
  requestProjectCopyCancel,
  validateWorkspaceIntegrity,
} from "../../services/workflow-api.js";
import { flushAssemblyProjectState } from "./assembly-page.js";
import { prepareProjectPreviewData } from "./project-preview-preparation.js";
import { defaultProjectName, projectImportName } from "../../services/project-session.js";
import { openProjectWorkspace as openWorkspace } from "../../services/project-session.js";
import { bindProjectSidebarResize } from "./project-sidebar-resize.js";
import { renderProjectsBody, projectLabels, syncProjectValidation } from "./projects-view.js";
import { renderWorkspacePage, bindWorkspacePage } from "./workspace-page.js";
import { switchProjectFromShell, closeProjectSession, buildEmptyAssemblyViewState, buildEmptyProjectExportState } from "../shell/session-switchers.js";
import { clearAssemblySessionCache } from "../shell/assembly-session-cache.js";
import { resetAssemblyPageSession } from "./assembly/page-session.js";
import { invokeCommand, pickDirectoryPath, pickZipFilePath } from "../../services/backend-api.js";
import { getMessages, t as i18nT } from "../i18n/index.js";
import { projectIcon } from "./project-icons.js";
import { normalizeImportParserWorkers } from "../../services/import-parallelism.js";
import { getAppSettings } from "../../services/app-settings.js";

const IMPORT_PROGRESS_BOTTOM_THRESHOLD_PX = 24;
const IMPORTER_STATUS_TOAST_AUTO_DISMISS_MS = 1000;
const IMPORTER_STATUS_TOAST_DISMISS = Symbol("importerStatusToastDismiss");
const DELETE_SELECTION_MODE_FAILED_HISTORY = "failed-history";
const DELETE_SELECTION_MODE_PROJECT = "project";

export function renderImporterPage(state, { detailHtml } = {}) {
  const importer = state.importer;
  const messages = getMessages(state, "importer");
  const importProgressOverlay = importer.inFlight && importer.importRunId && importer.importProgressDismissed !== true
    ? renderImportProgressOverlay(importer, messages)
    : "";
  const statusToast = renderImporterStatusToast(importer, messages);
  const recentRecords = readWorkspaceHistory();
  const workspaceContextMenu = importer.workspaceContextMenu || {};
  const deleteTargets = normalizePathList(importer.deleteTargets);
  const deleteFailedHistoryOnly = importer.deleteSelectionMode === DELETE_SELECTION_MODE_FAILED_HISTORY;
  return `
    <section class="page projects-page">
      ${renderProjectsBody(state, { records: recentRecords, messages,
        summaryHtml: detailHtml ?? (state.session?.workspacePath ? renderWorkspacePage(state) : "") })}
      ${statusToast}
      ${
        importer.deleteConfirmOpen
          ? `
            <div class="modal-overlay" data-modal-close="true">
              <article class="card modal-dialog" role="dialog" aria-modal="true" aria-label="${escapeAttr(
                deleteFailedHistoryOnly ? messages.page.deleteFailedConfirmTitle : messages.page.deleteConfirmTitle,
              )}" data-modal-dialog="true">
                <h4>${deleteFailedHistoryOnly ? messages.page.deleteFailedConfirmTitle : messages.page.deleteConfirmTitle}</h4>
                <p>${deleteFailedHistoryOnly
                  ? escapeHtml(i18nT(state, "importer.page.deleteFailedConfirmMessage", { count: deleteTargets.length }))
                  : messages.page.deleteConfirmMessage}</p>
                <div class="list">
                  ${deleteTargets
                    .map((path) => `<div class="list-item">${escapeHtml(path)}</div>`)
                    .join("")}
                </div>
                <label class="checkbox-item">
                  <input id="delete-with-files-checkbox" type="checkbox" ${importer.deleteWithFiles ? "checked" : ""} />
                  ${messages.page.deleteWithFiles}
                </label>
                <div class="inline-input">
                  <button id="confirm-delete-selected-button" class="button">${
                    deleteFailedHistoryOnly ? messages.buttons.confirmDeleteFailed : messages.buttons.confirmDelete
                  }</button>
                  <button id="cancel-delete-selected-button" class="button ghost">${messages.buttons.cancel}</button>
                </div>
              </article>
            </div>
          `
          : ""
      }

      ${renderProjectCopyDialog(state, messages)}

      ${importProgressOverlay}
      ${workspaceContextMenu.open ? renderWorkspaceHistoryContextMenu(workspaceContextMenu, messages, state) : ""}
    </section>
  `;
}

function renderProjectCopyDialog(state, messages) {
  const dialog = state.importer.copyDialog;
  if (!dialog?.open) return "";
  const phase = dialog.phase || "configure";
  const loading = dialog.loading === true;
  const progress = dialog.progress || {};
  const totalBytes = Number(progress.totalBytes || 0);
  const completedBytes = Math.min(Number(progress.completedBytes || 0), totalBytes || Number.MAX_SAFE_INTEGER);
  const percent = totalBytes > 0 ? Math.min(100, Math.round((completedBytes / totalBytes) * 100)) : 0;
  const stageLabel = projectCopyStageLabel(progress.stage, messages);
  const canCancel = phase === "copying" && progress.cancellable !== false && !dialog.cancelRequested;
  const form = `<form class="project-copy-form" data-project-copy-form>
    <label for="project-copy-name">${escapeHtml(messages.page.copyName)}</label>
    <input id="project-copy-name" value="${escapeAttr(dialog.projectName || "")}" ${loading ? "disabled" : ""} required />
    <label for="project-copy-path">${escapeHtml(messages.page.copyPath)}</label>
    <div class="inline-input">
      <input id="project-copy-path" value="${escapeAttr(dialog.targetRoot || "")}" ${loading ? "disabled" : ""} required />
      <button type="button" id="project-copy-pick-parent" class="button ghost" data-app-tooltip="${escapeAttr(messages.buttons.pickCopyParent)}" aria-label="${escapeAttr(messages.buttons.pickCopyParent)}" ${loading ? "disabled" : ""}>${projectIcon("open")}</button>
    </div>
    <p class="project-path muted">${escapeHtml(messages.page.copyHint)}</p>
    <p class="error-text" data-project-copy-error role="alert" ${dialog.error ? "" : "hidden"}>${escapeHtml(dialog.error || "")}</p>
    <footer class="project-dialog-actions">
      <button type="button" data-project-copy-close class="button ghost">${escapeHtml(messages.buttons.cancel)}</button>
      <button type="submit" id="project-copy-start" class="button project-primary" ${loading || !String(dialog.projectName || "").trim() || !String(dialog.targetRoot || "").trim() ? "disabled" : ""}>${escapeHtml(dialog.failed ? messages.buttons.retryCopy : messages.buttons.startCopy)}</button>
    </footer>
  </form>`;
  const copying = `<section class="project-copy-progress" aria-live="polite">
    <strong>${escapeHtml(stageLabel)}</strong>
    <div class="project-copy-meter" data-progress-mode="${totalBytes > 0 ? "determinate" : "indeterminate"}" role="progressbar" ${totalBytes > 0 ? `aria-valuenow="${percent}" aria-valuemin="0" aria-valuemax="100"` : ""}>
      <span style="width:${totalBytes > 0 ? percent : 36}%"></span>
    </div>
    ${totalBytes > 0 ? `<div class="project-copy-progress-meta"><span>${escapeHtml(i18nT(state, "importer.runtime.copyBytesProgress", { completed: formatCopyBytes(completedBytes), total: formatCopyBytes(totalBytes) }))}</span><strong>${percent}%</strong></div>` : ""}
    ${Number(progress.totalFiles || 0) > 0 ? `<p class="muted">${escapeHtml(i18nT(state, "importer.runtime.copyFilesProgress", { completed: Number(progress.completedFiles || 0), total: Number(progress.totalFiles || 0) }))}</p>` : ""}
    ${progress.detail ? `<p class="project-path muted">${escapeHtml(progress.detail)}</p>` : ""}
    ${dialog.cancelError ? `<p class="error-text" role="alert">${escapeHtml(dialog.cancelError)}</p>` : ""}
    <footer class="project-dialog-actions"><button type="button" id="project-copy-cancel" class="button ghost" ${canCancel ? "" : "disabled"}>${escapeHtml(dialog.cancelRequested ? messages.buttons.copyCancelling : messages.buttons.cancelCopy)}</button></footer>
  </section>`;
  const success = `<section class="project-copy-success">
    <strong>${escapeHtml(dialog.result?.projectName || dialog.projectName)}</strong>
    <p class="project-path">${escapeHtml(dialog.result?.workspaceRoot || dialog.targetRoot)}</p>
    <footer class="project-dialog-actions">
      <button type="button" data-project-copy-close class="button ghost">${escapeHtml(messages.buttons.copyDone)}</button>
      <button type="button" id="project-copy-open-result" class="button project-primary">${escapeHtml(messages.buttons.openCopiedProject)}</button>
    </footer>
  </section>`;
  return `<div class="modal-overlay project-copy-overlay">
    <article class="card modal-dialog project-copy-dialog" role="dialog" aria-modal="true" aria-labelledby="project-copy-title">
      <header class="project-dialog-head">
        <h3 id="project-copy-title">${escapeHtml(phase === "success" ? messages.page.copySuccessTitle : phase === "copying" ? messages.page.copyProgressTitle : messages.page.copyTitle)}</h3>
        ${phase === "copying" ? "" : `<button type="button" data-project-copy-close class="dialog-close-button" aria-label="${escapeAttr(messages.buttons.cancel)}">×</button>`}
      </header>
      ${loading ? `<p role="status">${escapeHtml(messages.runtime.copyLoadingDefaults)}</p>` : phase === "copying" ? copying : phase === "success" ? success : form}
    </article>
  </div>`;
}

function projectCopyStageLabel(stage, messages) {
  const labels = {
    validating: messages.runtime.copyStageValidating,
    scanning: messages.runtime.copyStageScanning,
    copying: messages.runtime.copyStageCopying,
    finalizing: messages.runtime.copyStageFinalizing,
    verifying: messages.runtime.copyStageVerifying,
    complete: messages.runtime.copyStageComplete,
  };
  return labels[stage] || messages.runtime.copyStageValidating;
}

function formatCopyBytes(value) {
  const bytes = Math.max(0, Number(value || 0));
  if (bytes < 1024) return `${Math.round(bytes)} B`;
  const units = ["KB", "MB", "GB", "TB"];
  let amount = bytes / 1024;
  let unit = units[0];
  for (let index = 1; index < units.length && amount >= 1024; index += 1) {
    amount /= 1024;
    unit = units[index];
  }
  return `${amount >= 10 ? amount.toFixed(1) : amount.toFixed(2)} ${unit}`;
}

export function bindImporterPage(host, store, { preserveWorkspaceDetail = false } = {}) {
  bindProjectSidebarResize(host);
  if (!preserveWorkspaceDetail && store.getState().initializer) bindWorkspacePage(host, store);
  bindProjectEntryControls(host, store);
  bindProjectLibrary(host, store, {
    refresh: () => rerender(host, store, { preserveWorkspaceDetail: true }),
    openImport: partitionId => openProjectImportDialog(host, store, partitionId),
    openProjectMenu: (event, path) => openWorkspaceContextMenu(event, path, host, store),
  });
  if (store.getState().importer.importDialogOpen && !store.getState().importer.inFlight) {
    syncImportProjectName(host, store);
  }
  bindProjectCopyDialog(host, store);
  const zipPathInput = host.querySelector("#zip-path-input");
  const zipWorkspaceRootInput = host.querySelector("#zip-workspace-root-input");
  const extractedPathInput = host.querySelector("#extracted-path-input");
  const openWorkspacePathInput = host.querySelector("#open-workspace-path-input");
  const pickZipButton = host.querySelector("#pick-zip-button");
  const pickZipWorkspaceButton = host.querySelector("#pick-zip-workspace-button");
  const pickExtractedButton = host.querySelector("#pick-extracted-button");
  const pickOpenWorkspaceButton = host.querySelector("#pick-open-workspace-button");
  const importZipStartButton = host.querySelector("#import-zip-start-button");
  const importExtractedStartButton = host.querySelector("#import-extracted-start-button");
  const openWorkspaceButton = host.querySelector("#open-workspace-button");
  const validateHistoryButton = host.querySelector("#validate-history-button");
  const deleteFailedHistoryButton = host.querySelector("#delete-failed-history-button");
  const confirmDeleteSelectedButton = host.querySelector("#confirm-delete-selected-button");
  const cancelDeleteSelectedButton = host.querySelector("#cancel-delete-selected-button");
  const deleteWithFilesCheckbox = host.querySelector("#delete-with-files-checkbox");
  const modalOverlay = host.querySelector("[data-modal-close='true']");
  const modalDialog = host.querySelector("[data-modal-dialog='true']");
  const cancelImportButtons = host.querySelectorAll("[data-import-cancel]");
  const importParallelismSelect = host.querySelector("#import-parallelism-select");
  const importProgressList = host.querySelector("[data-import-progress-list='1']");
  const recentPickButtons = host.querySelectorAll("[data-recent-index]");
  const workspaceHistoryRows = host.querySelectorAll("[data-workspace-history-row-path]");
  const historyDeleteButtons = host.querySelectorAll("[data-delete-history-path]");
  const workspaceContextMenu = host.querySelector("[data-workspace-history-context-menu='1']");
  const importAddPackageMenuButtons = host.querySelectorAll("[data-workspace-import-add-package-path]");

  const importProgressDetails = host.querySelector("details.importer-import-progress-log");
  importProgressDetails?.addEventListener("toggle", event => {
    const open = Boolean(event.currentTarget?.open ?? event.target?.open);
    updateImporterState(store, { progressDetailsOpen: open });
    if (open && importProgressList) {
      syncImportProgressScroll(importProgressList, store.getState().importer || {});
    }
  });
  bindImportProgressScroll(importProgressList, store);
  bindImporterStatusToastDismiss(host, store);

  zipPathInput?.addEventListener("input", (event) => {
    updateImporterState(store, {
      zipPath: event.target.value.trim(),
    });
  });

  zipWorkspaceRootInput?.addEventListener("input", (event) => {
    updateImporterState(store, {
      workspaceRoot: event.target.value.trim(),
    });
    syncImportProjectName(host, store);
  });

  extractedPathInput?.addEventListener("input", (event) => {
    updateImporterState(store, {
      extractedPath: event.target.value.trim(),
    });
    syncImportProjectName(host, store);
  });

  importParallelismSelect?.addEventListener("change", (event) => {
    updateImporterState(store, {
      importParallelism: normalizeImportParserWorkers(event.target.value),
    });
  });

  openWorkspacePathInput?.addEventListener("input", (event) => {
    updateImporterState(store, {
      openWorkspacePath: event.target.value.trim(),
    });
  });

  pickZipButton?.addEventListener("click", async () => {
    const importer = store.getState().importer;
    if (importer.inFlight || importer.entryResolving) return;
    updateImporterState(store, { entryResolving: true });
    try {
      const selectedPath = await pickZipFilePath(store.getState());
      if (!selectedPath) return;
      const entry = await invokeCommand("inspect_project_entry", {
        entryPath: selectedPath, timestamp: localWorkspaceTimestamp(),
      }, store.getState());
      updateImporterState(store, archiveImportForm(entry));
    } catch (error) {
      updateImporterState(store, { projectError: String(error?.message || error) });
    } finally {
      updateImporterState(store, { entryResolving: false });
      rerender(host, store);
    }
  });

  pickZipWorkspaceButton?.addEventListener("click", async () => {
    const selectedPath = await pickDirectoryPath(store.getState());
    if (!selectedPath) {
      return;
    }
    const importer = store.getState().importer;
    const workspaceRoot = importer.requireNewWorkspace
      ? relocateWorkspaceSuggestion(selectedPath, importer.workspaceRoot) : selectedPath;
    updateImporterState(store, { workspaceRoot });
    syncImportProjectName(host, store);
    rerender(host, store);
  });

  pickExtractedButton?.addEventListener("click", async () => {
    const selectedPath = await pickDirectoryPath(store.getState());
    if (!selectedPath) {
      return;
    }
    updateImporterState(store, { extractedPath: selectedPath });
    syncImportProjectName(host, store);
    rerender(host, store);
  });

  pickOpenWorkspaceButton?.addEventListener("click", async () => {
    const selectedPath = await pickDirectoryPath(store.getState());
    if (!selectedPath) {
      return;
    }
    updateImporterState(store, { openWorkspacePath: selectedPath });
    rerender(host, store);
  });

  importZipStartButton?.addEventListener("click", async (event) => {
    event.preventDefault?.();
    await runImportZipFlow(host, store);
  });

  importExtractedStartButton?.addEventListener("click", async (event) => {
    event.preventDefault?.();
    await runImportExtractedFlow(host, store);
  });

  openWorkspaceButton?.addEventListener("click", async () => {
    await runOpenWorkspaceFlow(host, store);
  });

  validateHistoryButton?.addEventListener("click", async () => {
    await runValidateHistoryFlow(host, store);
  });

  deleteFailedHistoryButton?.addEventListener("click", () => {
    const snapshot = store.getState();
    if (snapshot.importer.inFlight || snapshot.importer.historyValidating || snapshot.initializer?.autoPipelineRunning) return;
    const failedPaths = getFailedHistoryPaths(
      readWorkspaceHistory(),
      snapshot.importer.historyValidation,
      snapshot.importer.historyValidatedPaths,
    );
    openDeleteSelectionConfirm(host, store, failedPaths, DELETE_SELECTION_MODE_FAILED_HISTORY);
  });

  confirmDeleteSelectedButton?.addEventListener("click", async () => {
    await runDeleteSelectedFlow(host, store);
  });

  cancelDeleteSelectedButton?.addEventListener("click", () => {
    updateImporterState(store, {
      deleteConfirmOpen: false,
      deleteSelectionMode: "",
      deleteWithFiles: false,
      deleteTargets: [],
    });
    rerender(host, store);
  });

  modalOverlay?.addEventListener("click", () => {
    updateImporterState(store, {
      deleteConfirmOpen: false,
      deleteSelectionMode: "",
      deleteWithFiles: false,
      deleteTargets: [],
    });
    rerender(host, store);
  });

  modalDialog?.addEventListener("click", (event) => {
    event.stopPropagation();
  });

  deleteWithFilesCheckbox?.addEventListener("change", (event) => {
    updateImporterState(store, {
      deleteWithFiles: event.target.checked,
    });
  });

  cancelImportButtons.forEach((button) => {
    button.addEventListener("pointerdown", async (event) => {
      if (event.isPrimary === false || Number(event.button) !== 0) {
        return;
      }
      await cancelCurrentImport(host, store);
    });
    button.addEventListener("click", async () => {
      await cancelCurrentImport(host, store);
    });
  });

  recentPickButtons.forEach((button) => {
    button.addEventListener("click", async () => {
      const state = store.getState();
      if (state.importer.inFlight || state.initializer?.autoPipelineRunning || state.initializer?.updating) return;
      const workspacePath = String(button.dataset.recentPath || "").trim();
      if (!workspacePath) {
        return;
      }
      if (state.session.projectId && workspacePathListIncludes([state.session.workspacePath], workspacePath)) return;
      await runOpenWorkspaceFlow(host, store, workspacePath);
    });
    button.addEventListener("contextmenu", (event) => {
      event.stopPropagation?.();
      openWorkspaceContextMenu(event, button.dataset.recentPath, host, store);
    });
  });

  workspaceHistoryRows.forEach((row) => {
    row.addEventListener("contextmenu", event => {
      openWorkspaceContextMenu(event, row.dataset.workspaceHistoryRowPath, host, store);
    });
  });

  historyDeleteButtons.forEach((button) => {
    button.addEventListener("click", () => {
      const workspacePath = String(button.dataset.deleteHistoryPath || "").trim();
      if (!workspacePath) {
        return;
      }
      openDeleteSelectionConfirm(host, store, [workspacePath]);
    });
  });

  workspaceMenuCleanups.get(host)?.();
  workspaceMenuCleanups.delete(host);
  // Measure the expanded menu so all actions remain reachable near window edges.
  const menuBounds = workspaceContextMenu?.getBoundingClientRect?.();
  if (menuBounds) {
    const menuState = store.getState().importer?.workspaceContextMenu;
    const rawLeft = menuState?.alignRight ? menuBounds.left - menuBounds.width : menuBounds.left;
    let rawTop = menuBounds.top;
    if (menuState?.anchorTop != null && rawTop + menuBounds.height > window.innerHeight - 8 && menuState.anchorTop - menuBounds.height - 4 >= 8) {
      rawTop = menuState.anchorTop - menuBounds.height - 4;
    }
    workspaceContextMenu.style.left = `${Math.max(8, Math.min(rawLeft, window.innerWidth - menuBounds.width - 8))}px`;
    workspaceContextMenu.style.top = `${Math.max(8, Math.min(rawTop, window.innerHeight - menuBounds.height - 8))}px`;
  }
  if (workspaceContextMenu) {
    const doc = workspaceContextMenu.ownerDocument || globalThis.document;
    const view = doc?.defaultView || globalThis.window;
    const scroller = host.querySelector(".project-recent-list");
    const dismissMenu = () => {
      workspaceMenuCleanups.get(host)?.();
      workspaceMenuCleanups.delete(host);
      updateImporterState(store, { workspaceContextMenu: null });
      workspaceContextMenu.remove?.();
    };
    const onOutsidePointerDown = event => {
      if (workspaceContextMenu.contains?.(event.target)) return;
      if (event.target?.closest?.("[data-library-project-menu]")) return;
      dismissMenu();
    };
    const cleanup = () => {
      doc?.removeEventListener?.("pointerdown", onOutsidePointerDown, true);
      view?.removeEventListener?.("blur", dismissMenu);
      view?.removeEventListener?.("resize", dismissMenu);
      scroller?.removeEventListener?.("scroll", dismissMenu);
    };
    doc?.addEventListener?.("pointerdown", onOutsidePointerDown, true);
    view?.addEventListener?.("blur", dismissMenu);
    view?.addEventListener?.("resize", dismissMenu);
    scroller?.addEventListener?.("scroll", dismissMenu);
    workspaceMenuCleanups.set(host, cleanup);
    workspaceContextMenu.addEventListener("focusout", event => {
      if (event.relatedTarget && !workspaceContextMenu.contains?.(event.relatedTarget)) dismissMenu();
    });
  }
  workspaceContextMenu?.addEventListener("keydown", event => {
    if (["ArrowDown", "ArrowUp", "Home", "End"].includes(event.key)) {
      event.preventDefault?.();
      const items = [...workspaceContextMenu.querySelectorAll('[role="menuitem"]:not(:disabled)')];
      const index = items.indexOf(event.target);
      const next = event.key === "Home" ? 0 : event.key === "End" ? items.length - 1
        : (index + (event.key === "ArrowUp" ? -1 : 1) + items.length) % items.length;
      items[next]?.focus();
      return;
    }
    if (event.key !== "Escape") return;
    event.preventDefault?.();
    const path = workspaceContextMenu.dataset.workspaceHistoryContextMenuPath;
    closeWorkspaceContextMenu(host, store, path);
    [...host.querySelectorAll("[data-recent-index]")].find(button => button.dataset.recentPath === path)?.focus?.();
  });
  workspaceContextMenu?.addEventListener("click", (event) => {
    event.stopPropagation?.();
  });

  importAddPackageMenuButtons.forEach((importAddPackageMenuButton) => importAddPackageMenuButton.addEventListener("click", async (event) => {
    event.stopPropagation?.();
    if (projectEntryBusy(store.getState())) return;
    const workspacePath = String(importAddPackageMenuButton.dataset.workspaceImportAddPackagePath || "").trim();
    closeWorkspaceContextMenu(host, store, workspacePath);
    await runImportAddPackageFlow(host, store, workspacePath);
  }));
}

function openProjectImportDialog(host, store, partitionId = "") {
  updateImporterState(store, {
    importDialogOpen: true,
    importPartitionId: partitionId,
    // A new import must not reuse an opened or failed workspace as its target.
    // Closing/retrying the current dialog still preserves that dialog's inputs.
    importSource: "zip",
    zipPath: "",
    extractedPath: "",
    workspaceRoot: "",
    projectNameInput: "",
    projectNameEdited: false,
    requireNewWorkspace: false,
    projectError: "",
    pendingProjectPath: "",
    importParallelism: normalizeImportParserWorkers(getAppSettings().importParallelism),
  });
  rerender(host, store);
  host.querySelector("#zip-path-input, #extracted-path-input")?.focus();
}

function bindProjectEntryControls(host, store) {
  const busy = () => store.getState().importer.inFlight || store.getState().importer.entryResolving || store.getState().initializer?.autoPipelineRunning || store.getState().initializer?.updating;
  host.querySelectorAll("[data-project-open-path]").forEach(button => button.addEventListener("click", async event => {
    event.stopPropagation?.();
    if (projectEntryBusy(store.getState())) return;
    const path = button.dataset.projectOpenPath;
    closeWorkspaceContextMenu(host, store, path);
    const state = store.getState();
    if (state.session.projectId && workspacePathListIncludes([state.session.workspacePath], path)) return;
    await runOpenWorkspaceFlow(host, store, path);
  }));
  host.querySelectorAll("[data-project-reveal-path]").forEach(button => button.addEventListener("click", async event => {
    event.stopPropagation?.();
    if (projectEntryBusy(store.getState())) return;
    const path = button.dataset.projectRevealPath;
    closeWorkspaceContextMenu(host, store, path);
    try {
      await invokeCommand("reveal_project_location", { workspaceRoot: path }, store.getState());
    } catch (error) {
      updateImporterState(store, { status: projectLabels(store.getState()).openLocationFailed, summary: String(error.message || error) });
      rerender(host, store);
    }
  }));
  host.querySelectorAll("[data-project-rename-path]").forEach(button => button.addEventListener("click", async event => {
    event.stopPropagation?.();
    if (projectEntryBusy(store.getState())) return;
    const path = button.dataset.projectRenamePath;
    closeWorkspaceContextMenu(host, store, path);
    const state = store.getState();
    if (!state.session.projectId || !workspacePathListIncludes([state.session.workspacePath], path)) {
      if (!await runOpenWorkspaceFlow(host, store, path)) return;
    }
    // Reuse the detail panel's inline editor, including save/cancel and IME handling.
    host.querySelector("#selected-project-rename-button")?.click();
  }));
  const openDirectory = async () => {
    if (busy()) return;
    const path = await pickDirectoryPath(store.getState());
    if (!path) return;
    await runOpenWorkspaceFlow(host, store, path);
  };
  host.querySelector("#project-import-button")?.addEventListener("click", () => {
    if (busy()) return;
    openProjectImportDialog(host, store);
  });
  host.querySelector("#project-open-button")?.addEventListener("click", () => openDirectory());
  const closeImport = () => {
    if (busy()) return;
    updateImporterState(store, { importDialogOpen: false });
    rerender(host, store);
    host.querySelector("#project-import-button")?.focus();
  };
  host.querySelector("[data-project-import-close]")?.addEventListener("click", closeImport);
  host.querySelector("[data-project-import-dismiss]")?.addEventListener("click", closeImport);
  const overlay = host.querySelector("[data-project-import-overlay]");
  let backdropPointerId = null;
  let dismissFromBackdrop = false;
  // Text-selection drags can produce a click on the dialog/backdrop's common
  // ancestor. Only dismiss when the same primary pointer starts AND ends outside.
  overlay?.addEventListener("pointerdown", event => {
    dismissFromBackdrop = false;
    backdropPointerId = event.target === event.currentTarget && event.button === 0 && event.isPrimary !== false
      ? event.pointerId : null;
  });
  overlay?.addEventListener("pointerup", event => {
    dismissFromBackdrop = backdropPointerId !== null && event.pointerId === backdropPointerId
      && event.target === event.currentTarget;
    backdropPointerId = null;
  });
  overlay?.addEventListener("pointercancel", () => {
    backdropPointerId = null;
    dismissFromBackdrop = false;
  });
  overlay?.addEventListener("click", event => {
    const dismiss = dismissFromBackdrop && event.target === event.currentTarget;
    dismissFromBackdrop = false;
    if (dismiss) closeImport();
  });
  const dialog = host.querySelector(".project-import-dialog");
  let composing = false;
  dialog?.addEventListener("compositionstart", () => { composing = true; });
  dialog?.addEventListener("compositionend", () => { composing = false; });
  dialog?.addEventListener("keydown", event => {
    // Escape belongs to the IME while selecting/cancelling a candidate.
    if (event.defaultPrevented || composing || event.isComposing || event.keyCode === 229) return;
    if (event.key === "Escape") { event.preventDefault?.(); closeImport(); }
    if (event.key === "Tab") {
      const controls = [...dialog.querySelectorAll("input,select,button")].filter(node => !node.disabled);
      const next = event.shiftKey ? controls.at(-1) : controls[0];
      if (event.target === (event.shiftKey ? controls[0] : controls.at(-1))) {
        event.preventDefault?.(); next?.focus();
      }
    }
  });
  dialog?.addEventListener("input", () => {
    const extracted = store.getState().importer.importSource === "extracted";
    const source = host.querySelector(extracted ? "#extracted-path-input" : "#zip-path-input")?.value.trim();
    const directory = extracted ? source : host.querySelector("#zip-workspace-root-input")?.value.trim();
    dialog.querySelector('[type="submit"]').disabled = !source || !directory;
    syncImportProjectName(host, store);
  });
  host.querySelectorAll('[name="project-source"]').forEach(input => input.addEventListener("change", () => {
    updateImporterState(store, { importSource: input.value, projectError: "" });
    syncImportProjectName(host, store);
    rerender(host, store);
    host.querySelector(`[name="project-source"][value="${input.value}"]`)?.focus();
  }));
  host.querySelector("#import-project-name")?.addEventListener("input", event => {
    updateImporterState(store, { projectNameInput: event.target.value, projectNameEdited: true });
  });
  host.querySelector("#project-retry-button")?.addEventListener("click", async () => {
    if (busy()) return;
    await runOpenWorkspaceFlow(host, store, store.getState().importer.pendingProjectPath);
  });
  host.querySelector("#legacy-project-select")?.addEventListener("change", async event => {
    if (busy() || !event.target.value) return;
    const projectId = Number(event.target.value);
    updateImporterState(store, { inFlight: true, projectError: "" });
    try {
      await flushAssemblyProjectState(host, store);
      switchProjectFromShell(store, projectId);
    } catch (error) {
      updateImporterState(store, { projectError: String(error.message || error) });
    } finally {
      updateImporterState(store, { inFlight: false });
      rerender(host, store);
    }
  });
  host.querySelectorAll("[data-project-delete-files]").forEach(button => button.addEventListener("click", event => {
    event.stopPropagation?.();
    if (projectEntryBusy(store.getState())) return;
    closeWorkspaceContextMenu(host, store, button.dataset.projectDeleteFiles);
    openDeleteSelectionConfirm(host, store, [button.dataset.projectDeleteFiles], DELETE_SELECTION_MODE_PROJECT);
    updateImporterState(store, { deleteWithFiles: true });
    rerender(host, store);
  }));
  host.querySelectorAll("[data-project-copy]").forEach(button => button.addEventListener("click", async event => {
    event.stopPropagation?.();
    if (projectEntryBusy(store.getState())) return;
    closeWorkspaceContextMenu(host, store, button.dataset.projectCopy);
    await openProjectCopyDialog(host, store, button.dataset.projectCopy);
  }));
}

function bindProjectCopyDialog(host, store) {
  const overlay = host.querySelector(".project-copy-overlay");
  const dialogElement = host.querySelector(".project-copy-dialog");
  const form = host.querySelector("[data-project-copy-form]");
  const nameInput = host.querySelector("#project-copy-name");
  const pathInput = host.querySelector("#project-copy-path");
  const errorText = host.querySelector("[data-project-copy-error]");
  const startButton = host.querySelector("#project-copy-start");
  const close = () => {
    if (store.getState().importer.copyDialog?.phase === "copying") return;
    updateImporterState(store, { copyDialog: null });
    rerender(host, store);
  };
  const syncForm = () => {
    const current = store.getState().importer.copyDialog;
    if (!current) return;
    const next = {
      ...current,
      projectName: String(nameInput?.value || ""),
      targetRoot: String(pathInput?.value || ""),
      failed: false,
    };
    next.error = validateProjectCopyInput(store.getState(), next);
    updateImporterState(store, { copyDialog: next });
    if (errorText) {
      errorText.textContent = next.error;
      errorText.hidden = !next.error;
    }
    if (startButton) startButton.disabled = Boolean(next.error);
  };

  nameInput?.addEventListener("input", syncForm);
  pathInput?.addEventListener("input", syncForm);
  form?.addEventListener("submit", async event => {
    event.preventDefault?.();
    syncForm();
    await runCopyProjectFlow(host, store);
  });
  host.querySelector("#project-copy-pick-parent")?.addEventListener("click", async () => {
    const selectedParent = await pickDirectoryPath(store.getState());
    if (!selectedParent) return;
    const current = store.getState().importer.copyDialog;
    if (!current || current.phase !== "configure") return;
    const leaf = projectCopyPathLeaf(current.targetRoot) || String(current.projectName || "").trim();
    const targetRoot = joinProjectCopyPath(selectedParent, leaf);
    updateImporterState(store, {
      copyDialog: {
        ...current,
        targetRoot,
        error: validateProjectCopyInput(store.getState(), { ...current, targetRoot }),
        failed: false,
      },
    });
    rerender(host, store);
    host.querySelector("#project-copy-path")?.focus();
  });
  host.querySelectorAll("[data-project-copy-close]").forEach(button => button.addEventListener("click", close));
  overlay?.addEventListener("click", event => {
    if (event.target === event.currentTarget) close();
  });
  dialogElement?.addEventListener("keydown", event => {
    if (event.key === "Escape") {
      event.preventDefault?.();
      close();
    }
  });
  host.querySelector("#project-copy-cancel")?.addEventListener("click", async () => {
    const current = store.getState().importer.copyDialog;
    if (!current?.runId || current.cancelRequested) return;
    updateImporterState(store, { copyDialog: { ...current, cancelRequested: true, cancelError: "" } });
    rerender(host, store);
    try {
      await requestProjectCopyCancel({ runId: current.runId });
    } catch (error) {
      const latest = store.getState().importer.copyDialog;
      if (!latest || latest.runId !== current.runId) return;
      updateImporterState(store, {
        copyDialog: {
          ...latest,
          cancelRequested: false,
          cancelError: i18nT(store.getState(), "importer.runtime.copyCancelFailed", {
            message: String(error.message || error),
          }),
        },
      });
      rerender(host, store);
    }
  });
  host.querySelector("#project-copy-open-result")?.addEventListener("click", async () => {
    const workspaceRoot = store.getState().importer.copyDialog?.result?.workspaceRoot;
    if (!workspaceRoot) return;
    updateImporterState(store, { copyDialog: null });
    rerender(host, store);
    await runOpenWorkspaceFlow(host, store, workspaceRoot);
  });
}

async function openProjectCopyDialog(host, store, workspaceRoot) {
  const snapshot = store.getState();
  const sourceRoot = String(workspaceRoot || "").trim();
  if (!sourceRoot || snapshot.importer.inFlight || snapshot.initializer?.autoPipelineRunning || snapshot.initializer?.updating) return;
  const sourceRecord = readWorkspaceHistory().find(record => record.path === sourceRoot);
  const sourceName = sourceRecord?.projectName || defaultProjectName(sourceRoot);
  const requestId = createImportRunId("copy-defaults");
  updateImporterState(store, {
    copyDialog: {
      open: true,
      loading: true,
      phase: "configure",
      requestId,
      sourceRoot,
      sourceName,
      projectName: `${sourceName}-copy1`,
      targetRoot: `${sourceRoot}-copy1`,
      error: "",
    },
  });
  rerender(host, store);
  try {
    const defaults = await getProjectCopyDefaults({ workspaceRoot: sourceRoot, projectName: sourceName });
    const current = store.getState().importer.copyDialog;
    if (!current?.open || current.requestId !== requestId) return;
    const defaultTargetRoot = defaults.targetRoot || defaults.workspaceRoot;
    const preferredParent = String(getAppSettings().defaultWorkspaceRoot || "").trim();
    const copyLeaf = projectCopyPathLeaf(defaultTargetRoot) || String(defaults.projectName || "").trim();
    const targetRoot = preferredParent && copyLeaf
      ? joinProjectCopyPath(preferredParent, copyLeaf)
      : defaultTargetRoot;
    updateImporterState(store, {
      copyDialog: {
        ...current,
        loading: false,
        projectName: defaults.projectName,
        targetRoot,
      },
    });
  } catch (error) {
    const current = store.getState().importer.copyDialog;
    if (!current?.open || current.requestId !== requestId) return;
    updateImporterState(store, {
      copyDialog: { ...current, loading: false, error: String(error.message || error) },
    });
  }
  rerender(host, store);
  host.querySelector("#project-copy-name")?.focus();
}

async function runCopyProjectFlow(host, store) {
  const snapshot = store.getState();
  const dialog = snapshot.importer.copyDialog;
  if (!dialog || dialog.phase !== "configure" || snapshot.importer.inFlight) return;
  const validationError = validateProjectCopyInput(snapshot, dialog);
  if (validationError) {
    updateImporterState(store, { copyDialog: { ...dialog, error: validationError } });
    rerender(host, store);
    return;
  }
  const sourceRoot = String(dialog.sourceRoot).trim();
  const projectName = String(dialog.projectName).trim();
  const targetRoot = String(dialog.targetRoot).trim();
  const runId = createImportRunId("project-copy");
  updateImporterState(store, {
    inFlight: true,
    projectError: "",
    status: i18nT(snapshot, "importer.runtime.copyInProgressStatus"),
    summary: i18nT(snapshot, "importer.runtime.copySummary", { projectName }),
    stages: [],
    copyDialog: {
      ...dialog,
      loading: false,
      phase: "copying",
      projectName,
      targetRoot,
      runId,
      error: "",
      cancelError: "",
      cancelRequested: false,
      progress: { stage: "validating", cancellable: true },
    },
  });
  rerender(host, store);

  try {
    await flushAssemblyProjectState(host, store);
    const copied = await copyProjectWorkspace({
      workspaceRoot: sourceRoot,
      targetRoot,
      projectName,
      runId,
      onProgress: progress => {
        const current = store.getState().importer.copyDialog;
        if (!current || current.runId !== runId || current.phase !== "copying") return;
        updateImporterState(store, { copyDialog: { ...current, progress } });
        rerender(host, store);
      },
    });
    appendWorkspaceHistoryRecord(copied.workspaceRoot, copied.projectName);
    const current = store.getState();
    updateImporterState(store, {
      inFlight: false,
      status: i18nT(current, "importer.runtime.copyDoneStatus"),
      summary: i18nT(current, "importer.runtime.copyDoneSummary", {
        projectName: copied.projectName,
        workspaceRoot: copied.workspaceRoot,
      }),
      stages: [i18nT(current, "importer.runtime.copyDoneStage", {
        workspaceRoot: copied.workspaceRoot,
      })],
      copyDialog: {
        ...current.importer.copyDialog,
        phase: "success",
        progress: { ...current.importer.copyDialog?.progress, stage: "complete", cancellable: false },
        result: copied,
      },
    });
    window.dispatchEvent(new Event("gpm-next:route-refresh"));
  } catch (error) {
    const current = store.getState();
    const message = String(error.message || error);
    const cancelled = message.includes("PROJECT_COPY_CANCELLED");
    updateImporterState(store, {
      inFlight: false,
      projectError: cancelled ? "" : message,
      status: i18nT(current, cancelled ? "importer.runtime.copyCancelledStatus" : "importer.runtime.copyFailedStatus"),
      summary: cancelled ? i18nT(current, "importer.runtime.copyCancelledSummary") : message,
      stages: [],
      copyDialog: {
        ...current.importer.copyDialog,
        phase: "configure",
        failed: !cancelled,
        error: cancelled ? "" : message,
        cancelRequested: false,
      },
    });
  }
  rerender(host, store);
}

function validateProjectCopyInput(state, dialog) {
  const name = String(dialog.projectName || "").trim();
  const target = workspaceOperationSafetyIdentity(dialog.targetRoot);
  const source = workspaceOperationSafetyIdentity(dialog.sourceRoot);
  if (!name) return i18nT(state, "importer.runtime.copyNameRequired");
  if (!target) return i18nT(state, "importer.runtime.copyPathRequired");
  if (target === source) return i18nT(state, "importer.runtime.copyPathSame");
  if (source && target.startsWith(`${source}/`)) return i18nT(state, "importer.runtime.copyPathInsideSource");
  return "";
}

function projectCopyPathLeaf(value) {
  return String(value || "").trim().replace(/[\\/]+$/, "").split(/[\\/]/).at(-1) || "";
}

function joinProjectCopyPath(parent, leaf) {
  const root = String(parent || "").trim().replace(/[\\/]+$/, "");
  const name = String(leaf || "").trim().replace(/^[\\/]+/, "");
  const separator = root.includes("\\") && !root.includes("/") ? "\\" : "/";
  return name ? `${root}${separator}${name}` : root;
}

async function runImportZipFlow(host, store) {
  const snapshot = store.getState();
  const importer = snapshot.importer;
  if (!importer.zipPath || !importer.workspaceRoot) {
    updateImporterState(store, {
      status: i18nT(snapshot, "importer.runtime.incompleteParamsStatus"),
      summary: i18nT(snapshot, "importer.runtime.incompleteZipSummary"),
    });
    rerender(host, store);
    return;
  }

  if (importer.inFlight || importer.entryResolving || snapshot.initializer?.autoPipelineRunning || snapshot.initializer?.updating) return;
  const runId = createImportRunId("zip");
  updateImporterState(store, {
    inFlight: true,
    importRunId: runId,
    importCancelling: false,
    importPreparingPreview: false,
    importCancelError: "",
    importProgressDismissed: false,
    importProgressAutoScroll: true,
    importProgressScrollTop: 0,
    status: i18nT(snapshot, "importer.runtime.importInProgressStatus"),
    summary: i18nT(snapshot, "importer.runtime.importZipSummary"),
    stages: [
      i18nT(snapshot, "importer.runtime.zipStageValidatePath"),
      i18nT(snapshot, "importer.runtime.zipStageValidateWorkspace"),
    ],
  });
  rerender(host, store);

  let importOperationCompleted = false;
  try {
    await flushAssemblyProjectState(host, store);
    const result = await importZipBundle({
      zipPath: importer.zipPath,
      workspaceRoot: importer.workspaceRoot,
      requireNewWorkspace: importer.requireNewWorkspace === true,
      runId,
      stateOrLocale: snapshot,
      importParallelism: normalizeImportParserWorkers(importer.importParallelism),
      onStage: (stageText) => {
        if (String(store.getState().importer.importRunId || "") !== runId) {
          return;
        }
        const current = store.getState().importer;
        updateImporterState(store, {
          stages: mergeImportProgressStage(current.stages, stageText),
        });
        if (!syncImportProgressOverlay(host, store)) {
          rerender(host, store);
        }
      },
    });
    importOperationCompleted = true;
    updateImporterState(store, { pendingProjectPath: result.workspaceRoot });
    if (String(store.getState().importer.importRunId || "") !== runId) {
      return;
    }
    await enterWorkspaceAfterImport(store, {
      workspaceRoot: result.workspaceRoot,
      importerStatus: i18nT(snapshot, "importer.runtime.importDoneStatus"),
      importerSummary: result.message,
      appendStage: i18nT(snapshot, "importer.runtime.importZipDoneStage"),
    });
    window.dispatchEvent(new Event("gpm-next:route-refresh"));
  } catch (error) {
    if (String(store.getState().importer.importRunId || "") !== runId) {
      return;
    }
    updateImporterState(
      store,
      buildImportCompletionErrorPatch(
        error,
        snapshot,
        store.getState().importer,
        importOperationCompleted,
      ),
    );
  }

  rerender(host, store);
}

export async function runImportExtractedFlow(host, store) {
  const snapshot = store.getState();
  const importer = snapshot.importer;
  if (!importer.extractedPath) {
    updateImporterState(store, {
      status: i18nT(snapshot, "importer.runtime.incompleteParamsStatus"),
      summary: i18nT(snapshot, "importer.runtime.incompleteExtractedSummary"),
    });
    rerender(host, store);
    return;
  }

  if (importer.inFlight || importer.entryResolving || snapshot.initializer?.autoPipelineRunning || snapshot.initializer?.updating) return;
  const runId = createImportRunId("extracted");
  updateImporterState(store, {
    inFlight: true,
    importRunId: runId,
    importCancelling: false,
    importPreparingPreview: false,
    importCancelError: "",
    importProgressDismissed: false,
    importProgressAutoScroll: true,
    importProgressScrollTop: 0,
    status: i18nT(snapshot, "importer.runtime.importInProgressStatus"),
    summary: i18nT(snapshot, "importer.runtime.importExtractedSummary"),
    stages: [i18nT(snapshot, "importer.runtime.extractedStageValidate"), `extract_path=${importer.extractedPath}`],
  });
  rerender(host, store);

  let importOperationCompleted = false;
  try {
    await flushAssemblyProjectState(host, store);
    const result = await importExtractedBundle({
      extractedPath: importer.extractedPath,
      runId,
      stateOrLocale: snapshot,
      importParallelism: normalizeImportParserWorkers(importer.importParallelism),
      onStage: (stageText) => {
        if (String(store.getState().importer.importRunId || "") !== runId) {
          return;
        }
        const current = store.getState().importer;
        updateImporterState(store, {
          stages: mergeImportProgressStage(current.stages, stageText),
        });
        if (!syncImportProgressOverlay(host, store)) {
          rerender(host, store);
        }
      },
    });
    importOperationCompleted = true;
    updateImporterState(store, { pendingProjectPath: result.workspaceRoot });
    if (String(store.getState().importer.importRunId || "") !== runId) {
      return;
    }
    await enterWorkspaceAfterImport(store, {
      workspaceRoot: result.workspaceRoot,
      importerStatus: i18nT(snapshot, "importer.runtime.importDoneStatus"),
      importerSummary: result.message,
      appendStage: i18nT(snapshot, "importer.runtime.importExtractedDoneStage"),
    });
    window.dispatchEvent(new Event("gpm-next:route-refresh"));
  } catch (error) {
    if (String(store.getState().importer.importRunId || "") !== runId) {
      return;
    }
    updateImporterState(
      store,
      buildImportCompletionErrorPatch(
        error,
        snapshot,
        store.getState().importer,
        importOperationCompleted,
      ),
    );
  }

  rerender(host, store);
}

async function runImportAddPackageFlow(host, store, workspaceRoot) {
  const snapshot = store.getState();
  const normalizedWorkspaceRoot = String(workspaceRoot || "").trim();
  if (!normalizedWorkspaceRoot) {
    updateImporterState(store, {
      workspaceContextMenu: null,
      status: i18nT(snapshot, "importer.runtime.incompleteParamsStatus"),
      summary: i18nT(snapshot, "importer.runtime.incompleteAddPackageWorkspaceSummary"),
    });
    rerender(host, store);
    return;
  }

  const zipPath = await pickZipFilePath(snapshot);
  if (!zipPath) {
    updateImporterState(store, { workspaceContextMenu: null });
    rerender(host, store);
    return;
  }

  const runId = createImportRunId("add-package");
  updateImporterState(store, {
    workspaceContextMenu: null,
    inFlight: true,
    importRunId: runId,
    importCancelling: false,
    importPreparingPreview: false,
    importCancelError: "",
    importProgressAutoScroll: true,
    importProgressScrollTop: 0,
    workspaceRoot: normalizedWorkspaceRoot,
    openWorkspacePath: normalizedWorkspaceRoot,
    status: i18nT(snapshot, "importer.runtime.importInProgressStatus"),
    summary: i18nT(snapshot, "importer.runtime.importAddPackageSummary"),
    stages: [`workspace_root=${normalizedWorkspaceRoot}`, `add_zip_path=${zipPath}`],
  });
  rerender(host, store);

  let importOperationCompleted = false;
  try {
    const result = await importAddDatasetPackage({
      workspaceRoot: normalizedWorkspaceRoot,
      zipPath,
      runId,
      stateOrLocale: snapshot,
      onStage: (stageText) => {
        if (String(store.getState().importer.importRunId || "") !== runId) {
          return;
        }
        const current = store.getState().importer;
        updateImporterState(store, {
          stages: [...current.stages, stageText],
        });
        if (!syncImportProgressOverlay(host, store)) {
          rerender(host, store);
        }
      },
    });
    importOperationCompleted = true;
    updateImporterState(store, { pendingProjectPath: result.workspaceRoot });
    if (String(store.getState().importer.importRunId || "") !== runId) {
      return;
    }
    updateImporterState(store, { pendingProjectPath: "" });
    applyAddPackageImportedState(store, {
      workspaceRoot: result.workspaceRoot || normalizedWorkspaceRoot,
      packageMetadata: result.packageMetadata,
      references: result.references,
      datasets: result.datasets,
      existingProjects: result.existingProjects,
      datasetName: result.datasetName || "",
      importerSummary: result.message,
      appendStage: i18nT(snapshot, "importer.runtime.importAddPackageDoneStage"),
    });
    window.dispatchEvent(new Event("gpm-next:route-refresh"));
  } catch (error) {
    if (String(store.getState().importer.importRunId || "") !== runId) {
      return;
    }
    updateImporterState(
      store,
      buildImportCompletionErrorPatch(
        error,
        snapshot,
        store.getState().importer,
        importOperationCompleted,
      ),
    );
  }

  rerender(host, store);
}

export async function runOpenWorkspaceFlow(host, store, forcedWorkspacePath = "", createIfMissing = true) {
  const snapshot = store.getState();
  const importer = snapshot.importer;
  if (importer.inFlight || importer.entryResolving || snapshot.initializer?.autoPipelineRunning || snapshot.initializer?.updating) return false;
  let workspaceRoot = String(forcedWorkspacePath || importer.openWorkspacePath || "").trim();
  if (!workspaceRoot) {
    updateImporterState(store, {
      status: i18nT(snapshot, "importer.runtime.incompleteParamsStatus"),
      summary: i18nT(snapshot, "importer.runtime.incompleteOpenSummary"),
    });
    rerender(host, store);
    return;
  }

  updateImporterState(store, {
    inFlight: true,
    projectError: "",
    importRunId: null,
    importCancelling: false,
    importPreparingPreview: false,
    importCancelError: "",
    status: i18nT(snapshot, "importer.runtime.openInProgressStatus"),
    summary: i18nT(snapshot, "importer.runtime.openSummary"),
    openWorkspacePath: workspaceRoot,
    stages: [i18nT(snapshot, "importer.runtime.openStageValidateWorkspace"), `workspace_root=${workspaceRoot}`],
  });
  if (!syncProjectSelection(host, store, { openingPath: workspaceRoot })) rerender(host, store);

  try {
    await flushAssemblyProjectState(host, store);
    const options = await openWorkspace({ workspaceRoot, createIfMissing, projectName: importer.pendingProjectPath === workspaceRoot ? importer.projectNameInput : "" });
    workspaceRoot = options.workspaceRoot || workspaceRoot;
    const defaultReferenceId = options.references[0]?.referenceGenomeId || "";
    const defaultPrimaryDatasetId = options.datasets[0]?.datasetId || "";
    applyWorkspaceLoadedState(store, {
      workspaceRoot,
      packageMetadata: options.packageMetadata,
      grtRecipe: options.grtRecipe,
      packageSummary: options.packageSummary,
      references: options.references,
      datasets: options.datasets,
      existingProjects: options.existingProjects,
      defaultReferenceId,
      defaultPrimaryDatasetId,
      importerStatus: i18nT(snapshot, "importer.runtime.workspaceLoadedStatus"),
      importerSummary: i18nT(snapshot, "importer.runtime.workspaceLoadedSummary"),
      appendStage: i18nT(snapshot, "importer.runtime.workspaceLoadedStage"),
    });
    if (importer.pendingProjectPath && workspacePathListIncludes([importer.pendingProjectPath], forcedWorkspacePath || importer.openWorkspacePath)) {
      try { moveProjectToPartition(workspaceRoot, importer.importPartitionId || ""); }
      catch (error) { updateImporterState(store, { libraryError: error.message || "storage" }); }
    }
    let revealChanged = false;
    try { revealChanged = revealProjectPartition(workspaceRoot); }
    catch (error) { updateImporterState(store, { libraryError: error.message || "storage" }); }
    if (revealChanged || !syncProjectSelection(host, store, { replaceDetail: true })) rerender(host, store);
    return true;
  } catch (error) {
    updateImporterState(store, {
      projectError: String(error.message || error),
      pendingProjectPath: error.pendingProjectPath || "",
      historyValidation: { ...store.getState().importer.historyValidation, [workspaceRoot]: { ok: false, message: String(error.message || error) } },
      historyValidatedPaths: (store.getState().importer.historyValidatedPaths || []).filter(path => path !== workspaceRoot),
      inFlight: false,
      importRunId: null,
      importCancelling: false,
      importPreparingPreview: false,
      importCancelError: "",
      status: i18nT(snapshot, "importer.runtime.openFailedStatus"),
      summary: String(error.message || error),
    });
  }

  if (store.getState().importer.pendingProjectPath || !syncProjectSelection(host, store)) rerender(host, store);
  return false;
}

// Keep the project library mounted while opening a project; replace only the detail after success.
function syncProjectSelection(host, store, { openingPath = "", replaceDetail = false } = {}) {
  const state = store.getState();
  if (state.activeRoute !== "importer") return false;
  const routeHost = host.closest("#route-host") || host;
  const detail = routeHost.querySelector(".project-current, .project-no-selection");
  const list = routeHost.querySelector(".project-recent-list");
  const rows = [...routeHost.querySelectorAll("[data-workspace-history-row-path]")];
  const records = readWorkspaceHistory();
  const rowByPath = new Map(rows.map(row => [row.dataset.workspaceHistoryRowPath, row]));
  if (!detail || !list || rows.length !== records.length || records.some(record => !rowByPath.has(record.path))) return false;
  records.forEach((record, index) => {
    const row = rowByPath.get(record.path);
    const active = workspacePathListIncludes([state.session.workspacePath], record.path);
    const opening = record.path === openingPath;
    row.classList.toggle("is-active", active);
    row.setAttribute("aria-selected", String(active));
    const button = row.querySelector("[data-recent-path]");
    button.disabled = opening;
    button.setAttribute("aria-current", String(active));
    button.setAttribute("aria-busy", String(opening));
    button.dataset.recentIndex = String(index);
    const name = row.querySelector(".project-recent-name strong");
    const projectName = (active && state.session.projectName) || record.projectName || defaultProjectName(record.path);
    if (name.textContent !== projectName) name.textContent = projectName;
  });
  if (!state.importer.pendingProjectPath) routeHost.querySelector(".project-pending")?.remove();
  if (replaceDetail) {
    detail.outerHTML = renderWorkspacePage(state);
    const nextDetail = routeHost.querySelector(".project-current");
    bindWorkspacePage(nextDetail, store);
    bindProjectEntryControls(nextDetail, store);
  }
  // Project opening has its own click guard. Keep library-level validation controls visually stable.
  if (!openingPath) syncProjectValidation(routeHost, state, records);
  syncImporterStatusToast(routeHost, store);
  syncSessionHeader(store);
  return true;
}

async function runValidateHistoryFlow(host, store) {
  const snapshot = store.getState();
  if (snapshot.importer.inFlight || snapshot.importer.historyValidating || snapshot.initializer?.autoPipelineRunning) return;
  const historyRecords = readWorkspaceHistory();
  const workspacePaths = historyRecords.map((item) => item.path);
  if (workspacePaths.length === 0) return;

  updateImporterState(store, { historyValidating: true });
  syncProjectValidation(host, store.getState(), historyRecords);

  const historyValidation = {};
  for (const workspaceRoot of workspacePaths) {
    try {
      const result = await validateWorkspaceIntegrity({ workspaceRoot });
      if (result.ok) {
        historyValidation[workspaceRoot] = {
          ok: true,
          message: "",
        };
      } else {
        const missing = Array.isArray(result.missing) ? result.missing.join(", ") : i18nT(store.getState(), "importer.runtime.unknownMissing");
        historyValidation[workspaceRoot] = {
          ok: false,
          message: missing,
        };
      }
    } catch (error) {
      const message = String(error.message || error);
      historyValidation[workspaceRoot] = {
        ok: false,
        message,
      };
    }
  }

  const currentRecords = readWorkspaceHistory();
  const previousValidation = store.getState().importer.historyValidation || {};
  updateImporterState(store, {
    historyValidating: false,
    historyValidatedPaths: currentRecords.filter(record => historyValidation[record.path]).map(record => record.path),
    historyValidation: Object.fromEntries(currentRecords
      .filter(record => historyValidation[record.path] || previousValidation[record.path])
      .map(record => [record.path, historyValidation[record.path] || previousValidation[record.path]])),
  });
  syncProjectValidation(host, store.getState(), currentRecords);
  const results = currentRecords.map(record => historyValidation[record.path]).filter(Boolean);
  const failCount = results.filter(result => result.ok === false).length;
  updateImporterState(store, {
    status: i18nT(store.getState(), failCount ? "importer.runtime.validateDoneStatus" : "importer.runtime.validateOkStatus"),
    summary: i18nT(store.getState(), "importer.runtime.validateDoneSummary", { okCount: results.length - failCount, failCount }),
  });
  syncImporterStatusToast(host, store);
}

function openDeleteSelectionConfirm(host, store, deleteTargets, deleteSelectionMode = "") {
  const selectedPaths = normalizePathList(deleteTargets);
  if (selectedPaths.length === 0) {
    updateImporterState(store, {
      status: i18nT(store.getState(), "importer.runtime.notSelectedStatus"),
      summary: i18nT(store.getState(), "importer.runtime.notSelectedSummary"),
    });
    rerender(host, store);
    return;
  }
  updateImporterState(store, {
    deleteConfirmOpen: true,
    deleteSelectionMode,
    deleteWithFiles: false,
    deleteTargets: selectedPaths,
    status: i18nT(store.getState(), "importer.runtime.deleteConfirmStatus"),
    summary: i18nT(store.getState(), "importer.runtime.deleteConfirmSummary", {
      count: selectedPaths.length,
    }),
  });
  rerender(host, store);
}

async function runDeleteSelectedFlow(host, store) {
  const snapshot = store.getState();
  const importer = snapshot.importer;
  const deleteFailedHistoryOnly = importer.deleteSelectionMode === DELETE_SELECTION_MODE_FAILED_HISTORY;
  const deleteProjectRecord = importer.deleteSelectionMode === DELETE_SELECTION_MODE_PROJECT;
  const requestedPaths = normalizePathList(importer.deleteTargets);
  const failedHistoryPaths = deleteFailedHistoryOnly
    ? new Set(getFailedHistoryPaths(readWorkspaceHistory(), importer.historyValidation, importer.historyValidatedPaths))
    : null;
  const selectedPaths = failedHistoryPaths
    ? requestedPaths.filter((path) => failedHistoryPaths.has(path))
    : requestedPaths;
  if (importer.inFlight) return;
  const deleteWithFiles = importer.deleteWithFiles === true;
  if (selectedPaths.length === 0) {
    updateImporterState(store, {
      deleteConfirmOpen: false,
      deleteSelectionMode: "",
      deleteWithFiles: false,
      deleteTargets: [],
      status: i18nT(snapshot, "importer.runtime.notSelectedStatus"),
      summary: i18nT(snapshot, "importer.runtime.notSelectedSummary"),
    });
    rerender(host, store);
    return;
  }

  updateImporterState(store, {
    inFlight: true,
    status: i18nT(snapshot, "importer.runtime.deleteInProgressStatus"),
    summary: deleteWithFiles
      ? i18nT(snapshot, "importer.runtime.deleteWithFilesSummary")
      : i18nT(snapshot, deleteFailedHistoryOnly
        ? "importer.runtime.deleteFailedHistorySummary"
        : "importer.runtime.deleteHistorySummary"),
    stages: [],
  });
  rerender(host, store);

  const stages = [];
  let deletedDirCount = 0;
  const removedPaths = [];
  const failures = [];
  if (deleteWithFiles) {
    for (const workspaceRoot of selectedPaths) {
      try {
        const result = await deleteWorkspaceDirectory({ workspaceRoot });
        if (!result.deleted && result.reason !== "not_found") {
          throw new Error(result.reason || projectLabels(store.getState()).deleteFailed);
        }
        removedPaths.push(workspaceRoot);
        if (result.deleted) {
          deletedDirCount += 1;
          stages.push(i18nT(store.getState(), "importer.runtime.deleteDirRemovedStage", {
            workspaceRoot,
          }));
        } else {
          stages.push(i18nT(store.getState(), "importer.runtime.deleteDirMissingStage", {
            workspaceRoot,
          }));
        }
      } catch (error) {
        failures.push(`${workspaceRoot}: ${String(error.message || error)}`);
        stages.push(i18nT(store.getState(), "importer.runtime.deleteDirFailedStage", {
          workspaceRoot,
          message: String(error.message || error),
        }));
      }
    }
  }

  const completedPaths = deleteWithFiles ? removedPaths : selectedPaths;
  removeWorkspaceHistoryPaths(completedPaths);

  const nextSession = { ...store.getState().session };
  const closedWorkspacePaths = deleteProjectRecord ? completedPaths : removedPaths;
  if (workspacePathListIncludes(closedWorkspacePaths, nextSession.workspacePath, workspaceOperationSafetyIdentity)) {
    closeProjectSession(store);
    nextSession.workspacePath = "";
    nextSession.projectId = null;
    nextSession.projectName = "";
  }

  const currentImporter = store.getState().importer;
  const nextValidation = { ...(currentImporter.historyValidation || {}) };
  for (const path of selectedPaths) {
    if (completedPaths.includes(path)) delete nextValidation[path];
  }
  store.setState({
    session: nextSession,
    importer: {
      ...currentImporter,
      inFlight: false,
      deleteConfirmOpen: false,
      deleteSelectionMode: "",
      deleteWithFiles: false,
      deleteTargets: [],
      historyValidation: nextValidation,
      openWorkspacePath: workspacePathListIncludes(closedWorkspacePaths, currentImporter.openWorkspacePath, workspaceOperationSafetyIdentity)
        ? ""
        : currentImporter.openWorkspacePath,
      projectError: failures.join("\n"),
      status: failures.length ? projectLabels(store.getState()).deleteFailed : i18nT(store.getState(), "importer.runtime.deleteDoneStatus"),
      summary: deleteWithFiles
        ? i18nT(store.getState(), "importer.runtime.deleteDoneWithFilesSummary", {
          count: completedPaths.length,
          deletedDirCount,
        })
        : i18nT(store.getState(), deleteFailedHistoryOnly
          ? "importer.runtime.deleteDoneFailedHistorySummary"
          : "importer.runtime.deleteDoneHistorySummary", {
          count: selectedPaths.length,
        }),
      stages,
    },
    activeRoute: "importer",
  });
  window.dispatchEvent(new Event("gpm-next:route-refresh"));
  rerender(host, store);
}

async function enterWorkspaceAfterImport(store, payload) {
  const { workspaceRoot, importerStatus, importerSummary, appendStage } = payload;
  const runId = store.getState().importer.importRunId;
  await flushAssemblyProjectState(globalThis.document?.querySelector("#route-host"), store);
  updateImporterState(store, { stages: [...store.getState().importer.stages, projectLabels(store.getState()).pending] });
  const options = await openWorkspace({ workspaceRoot, projectName: store.getState().importer.projectNameInput });
  if (store.getState().importer.importRunId !== runId) return;
  try {
    appendWorkspaceHistoryRecord(options.workspaceRoot || workspaceRoot, options.existingProjects?.[0]?.projectName);
    moveProjectToPartition(options.workspaceRoot || workspaceRoot, store.getState().importer.importPartitionId || "");
    revealProjectPartition(options.workspaceRoot || workspaceRoot);
  } catch (error) {
    updateImporterState(store, { libraryError: error.message || "storage" });
  }
  const projects = options.existingProjects || [];
  let projectPreview = null;
  const previewStages = [];
  const preparationWarnings = [];
  updateImporterState(store, { importPreparingPreview: true });
  try {
    for (const [index, project] of projects.entries()) {
      const shouldContinue = () => store.getState().importer.importRunId === runId;
      if (!shouldContinue()) break;
      const stage = i18nT(store.getState(), "importer.runtime.preparePreviewStage", {
        current: index + 1, total: projects.length, projectName: project.projectName || project.projectId,
      });
      const previewStageIndex = store.getState().importer.stages.length;
      updateImporterState(store, { summary: stage, stages: [...store.getState().importer.stages, stage] });
      globalThis.window?.dispatchEvent?.(new Event("gpm-next:route-refresh"));
      const previewStarted = globalThis.performance?.now?.() ?? Date.now();
      const prepared = await prepareProjectPreviewData(store, {
        workspaceRoot: options.workspaceRoot || workspaceRoot, project, datasets: options.datasets,
      }, {}, { shouldContinue });
      if (prepared && shouldContinue()) {
        const stages = [...store.getState().importer.stages];
        stages[previewStageIndex] = i18nT(store.getState(), "importer.runtime.preparePreviewDone", {
          projectName: project.projectName || project.projectId,
          seconds: (((globalThis.performance?.now?.() ?? Date.now())-previewStarted)/1000).toFixed(2),
        });
        updateImporterState(store, { stages });
      }
      if (projects.length === 1) projectPreview = prepared;
      if (!prepared && shouldContinue()) {
        previewStages.push(i18nT(store.getState(), "importer.runtime.preparePreviewFailed", {
          projectName: project.projectName || project.projectId,
        }));
      }
      if (!shouldContinue()) break;
      const overviewIndex=store.getState().importer.stages.length;
      const overviewStage=i18nT(store.getState(),"importer.runtime.prepareOverviewStage",{
        current:index+1,total:projects.length,projectName:project.projectName||project.projectId,
      });
      updateImporterState(store,{summary:overviewStage,stages:[...store.getState().importer.stages,overviewStage]});
      globalThis.window?.dispatchEvent?.(new Event("gpm-next:route-refresh"));
      const overview=await prepareProjectOverviewSources(store,{
        workspaceRoot:options.workspaceRoot||workspaceRoot,projectId:project.projectId,
      },{},{shouldContinue,expectedPreview:prepared});
      if (!shouldContinue()) break;
      const stages=[...store.getState().importer.stages];
      stages[overviewIndex]=i18nT(store.getState(),overview.ready
        ? "importer.runtime.prepareOverviewDone" : "importer.runtime.prepareOverviewFailed",{
          projectName:project.projectName||project.projectId,seconds:(overview.elapsedMs/1000).toFixed(2),
        });
      updateImporterState(store,{stages});
      if(!overview.ready)preparationWarnings.push(stages[overviewIndex]);
    }
  } finally {
    if (store.getState().importer.importRunId === runId) updateImporterState(store, { importPreparingPreview: false });
  }
  if (store.getState().importer.importRunId !== runId) return;
  const defaultReferenceId = options.references[0]?.referenceGenomeId || "";
  const defaultPrimaryDatasetId = options.datasets[0]?.datasetId || "";
  applyWorkspaceLoadedState(store, {
    workspaceRoot: options.workspaceRoot || workspaceRoot,
    packageMetadata: options.packageMetadata,
    grtRecipe: options.grtRecipe,
    packageSummary: options.packageSummary,
    references: options.references,
    datasets: options.datasets,
    existingProjects: options.existingProjects,
    defaultReferenceId,
    defaultPrimaryDatasetId,
    importerStatus,
    importerSummary,
    appendStage,
    projectPreview,
    previewStages,
    preparationWarnings,
  });
}

function applyWorkspaceLoadedState(store, payload) {
  const {
    workspaceRoot,
    packageMetadata,
    grtRecipe,
    packageSummary,
    references,
    datasets,
    existingProjects,
    defaultReferenceId,
    defaultPrimaryDatasetId,
    importerStatus,
    importerSummary,
    appendStage,
    projectPreview = null,
    previewStages = [],
    preparationWarnings = [],
  } = payload;
  const current = store.getState();
  const selectedProject = existingProjects.length === 1 ? existingProjects[0] : null;
  resetAssemblyPageSession();
  clearAssemblySessionCache();
  store.setState({
    projectPreview,
    session: {
      ...current.session,
      workspacePath: workspaceRoot,
      projectName: selectedProject?.projectName || "",
      projectId: selectedProject?.projectId || null,
    },
    importer: {
      ...current.importer,
      inFlight: false,
      importRunId: null,
      importCancelling: false,
      importPreparingPreview: false,
      importCancelError: "",
      workspaceRoot,
      openWorkspacePath: workspaceRoot,
      historyValidation: Object.fromEntries(Object.entries(current.importer.historyValidation || {}).filter(([path]) => path !== workspaceRoot)),
      historyValidatedPaths: (current.importer.historyValidatedPaths || []).filter(path => path !== workspaceRoot),
      importDialogOpen: false,
      pendingProjectPath: "",
      projectError: "",
      projectNameInput: "",
      deleteConfirmOpen: false,
      deleteSelectionMode: "",
      deleteWithFiles: false,
      deleteTargets: [],
      status: importerStatus,
      summary: [importerSummary, ...previewStages, ...preparationWarnings].filter(Boolean).join("\n"),
      stages: [...current.importer.stages, ...previewStages, ...(appendStage ? [appendStage] : [])],
    },
    initializer: {
      ...current.initializer,
      optionsLoaded: true,
      optionsError: "",
      packageMetadata: packageMetadata || current.initializer.packageMetadata,
      grtRecipe: grtRecipe || null,
      packageSummary: packageSummary || null,
      references,
      datasets,
      existingProjects,
      selectedReferenceId: defaultReferenceId,
      selectedPrimaryDatasetId: defaultPrimaryDatasetId,
      selectedSupportDatasetIds: [],
      projectNameInput: "",
      chrAssignmentMinCoveragePercentInput: String(
        packageMetadata?.chrAssignmentMinCoveragePercent ?? 60,
      ),
      phasedAssemblyEnabledInput: false,
      createModalOpen: false,
      autoPipelineModalOpen: false,
      autoPipelineRunning: false,
      autoPipelineCanClose: true,
      autoPipelineSteps: [],
      autoPipelineRunId: null,
      autoPipelineCancelRequested: false,
      updating: false,
      editProjectId: null,
      editProjectNameInput: "",
      editReferenceId: "",
      editPrimaryDatasetId: "",
      editSupportDatasetIds: [],
      editChrAssignmentMinCoveragePercentInput: String(
        packageMetadata?.chrAssignmentMinCoveragePercent ?? 60,
      ),
      editPhasedAssemblyEnabledInput: false,
      summary: i18nT(current, "importer.runtime.optionsLoadedSummary"),
    },
    assembly: { ...current.assembly, ...buildEmptyAssemblyViewState(current) },
    projectExport: buildEmptyProjectExportState(),
    activeRoute: "importer",
  });
}

function applyAddPackageImportedState(store, payload) {
  const {
    workspaceRoot,
    packageMetadata,
    references,
    datasets,
    existingProjects,
    datasetName,
    importerSummary,
    appendStage,
  } = payload;
  const current = store.getState();
  const sameWorkspace = String(current.session?.workspacePath || "") === String(workspaceRoot || "");
  store.setState({
    session: {
      ...current.session,
      workspacePath: workspaceRoot,
      projectId: sameWorkspace ? current.session.projectId : null,
      projectName: sameWorkspace ? current.session.projectName : "",
    },
    importer: {
      ...current.importer,
      inFlight: false,
      importRunId: null,
      importCancelling: false,
      importPreparingPreview: false,
      importCancelError: "",
      workspaceRoot,
      openWorkspacePath: workspaceRoot,
      status: i18nT(current, "importer.runtime.importDoneStatus"),
      summary: importerSummary,
      stages: appendStage ? [...current.importer.stages, appendStage] : [...current.importer.stages],
      addPackageHintsByWorkspacePath: buildNextAddPackageHints(
        current.importer.addPackageHintsByWorkspacePath,
        workspaceRoot,
        datasetName || "dataset",
      ),
    },
    initializer: {
      ...current.initializer,
      optionsLoaded: true,
      optionsError: "",
      packageMetadata: packageMetadata || current.initializer.packageMetadata,
      references: Array.isArray(references) ? references : current.initializer.references,
      datasets: Array.isArray(datasets) ? datasets : current.initializer.datasets,
      existingProjects: Array.isArray(existingProjects)
        ? existingProjects
        : current.initializer.existingProjects,
      summary: i18nT(current, "importer.runtime.optionsLoadedSummary"),
    },
    activeRoute: current.activeRoute,
  });
}

export function mergeImportProgressStage(stages, incoming) {
  const current = Array.isArray(stages) ? stages : [];
  if (!incoming || typeof incoming !== "object" || incoming.stageCode !== "index_pairwise_paf_progress") {
    return [...current, incoming];
  }
  const index = current.findLastIndex(stage => stage && typeof stage === "object"
    && stage.stageCode === "index_pairwise_paf_progress");
  if (index < 0) return [...current, incoming];
  const next = [...current];
  next[index] = incoming;
  return next;
}

function syncImportProjectName(host, store) {
  const importer = store.getState().importer;
  const directory = importer.importSource === "extracted" ? importer.extractedPath : importer.workspaceRoot;
  const projectNameInput = projectImportName(importer, directory);
  updateImporterState(store, {
    projectNameInput,
    projectNameEdited: importer.projectNameEdited ?? Boolean(importer.projectNameInput),
  });
  const input = host.querySelector("#import-project-name");
  if (input && input.value !== projectNameInput) input.value = projectNameInput;
}

function updateImporterState(store, patch) {
  store.setState({
    importer: {
      ...store.getState().importer,
      ...patch,
    },
  });
}

function buildNextAddPackageHints(hintsByWorkspacePath, workspaceRoot, datasetName) {
  const hints = hintsByWorkspacePath && typeof hintsByWorkspacePath === "object"
    ? hintsByWorkspacePath
    : {};
  const nextName = String(datasetName || "dataset").trim() || "dataset";
  const previousNames = normalizeAddPackageHintNames(hints[workspaceRoot]);
  const nextNames = previousNames.includes(nextName)
    ? previousNames
    : [...previousNames, nextName];
  return {
    ...hints,
    [workspaceRoot]: nextNames,
  };
}

function normalizeAddPackageHintNames(value) {
  const rawNames = Array.isArray(value) ? value : [value];
  return rawNames
    .map((name) => String(name || "").trim())
    .filter(Boolean);
}

const workspaceMenuCleanups = new WeakMap();

function closeWorkspaceContextMenu(host, store, workspacePath = "") {
  const current = store.getState();
  const contextMenu = current.importer?.workspaceContextMenu || {};
  if (!contextMenu.open || (workspacePath && String(contextMenu.workspacePath || "") !== String(workspacePath))) {
    return;
  }
  workspaceMenuCleanups.get(host)?.();
  workspaceMenuCleanups.delete(host);
  updateImporterState(store, { workspaceContextMenu: null });
  const existing = host?.querySelector?.("[data-workspace-history-context-menu='1']");
  if (existing?.remove) existing.remove();
  else rerender(host, store, { preserveWorkspaceDetail: true });
}

function openWorkspaceContextMenu(event, path, host, store) {
  event.preventDefault?.();
  const workspacePath = String(path || "").trim();
  if (!workspacePath || projectEntryBusy(store.getState())) return;
  workspaceMenuCleanups.get(host)?.();
  workspaceMenuCleanups.delete(host);
  updateImporterState(store, { libraryMenu: null, workspaceContextMenu: {
    open: true, workspacePath,
    x: Number.isFinite(Number(event.clientX)) ? Number(event.clientX) : 0,
    y: Number.isFinite(Number(event.clientY)) ? Number(event.clientY) : 0,
    alignRight: Boolean(event.alignRight),
    anchorTop: Number.isFinite(Number(event.anchorTop)) ? Number(event.anchorTop) : undefined,
  } });
  rerender(host, store, { preserveWorkspaceDetail: true });
  host.querySelector("[data-workspace-history-context-menu='1']")?.querySelector?.('[role="menuitem"]:not(:disabled)')?.focus?.({ preventScroll: true });
}

function renderWorkspaceHistoryContextMenu(contextMenu, messages, state) {
  const left = Number.isFinite(Number(contextMenu.x)) ? Number(contextMenu.x) : 0;
  const top = Number.isFinite(Number(contextMenu.y)) ? Number(contextMenu.y) : 0;
  const path = escapeAttr(String(contextMenu.workspacePath || "").trim());
  const labels = projectLabels(state);
  const disabled = projectEntryBusy(state) ? "disabled" : "";
  const item = (attribute, icon, label, danger = false) => `<button type="button" role="menuitem" class="context-menu-item${danger ? " is-danger" : ""}" ${attribute}="${path}" ${disabled}>${projectIcon(icon)}<span>${escapeHtml(label)}</span></button>`;
  return `
    <div class="context-menu workspace-history-context-menu" role="menu" aria-label="${escapeAttr(labels.recent)}" data-workspace-history-context-menu="1" data-workspace-history-context-menu-path="${path}" style="left: ${left}px; top: ${top}px;">
      ${item("data-project-open-path", "open", labels.open)}
      ${item("data-project-reveal-path", "externalLink", labels.openLocation)}
      <div class="workspace-history-context-menu-separator" role="separator"></div>
      ${item("data-project-rename-path", "rename", labels.rename)}
      ${item("data-project-move-path", "arrow", libraryLabels(state).move)}
      ${item("data-workspace-import-add-package-path", "addPackage", messages.buttons.importAddPackage)}
      ${item("data-project-copy", "copy", messages.buttons.copyProject)}
      <div class="workspace-history-context-menu-separator" role="separator"></div>
      ${item("data-project-delete-files", "delete", labels.delete, true)}
    </div>
  `;
}

function buildImportProgressContent(importer, messages) {
  const allStages = Array.isArray(importer.stages) ? importer.stages : [];
  const progressMeta = buildImportProgressMeta(allStages);
  const streamingEntries = isStreamingEntryStage(allStages[allStages.length - 1])
    ? allStages.filter((stage) => isStreamingEntryStage(stage)).length
    : 0;
  const recentOffset = Math.max(0, allStages.length - 60);
  const recentStages = allStages.slice(recentOffset);
  const isCancelling = importer.importCancelling === true;
  const summary = isCancelling
    ? messages.runtime.importCancellingSummary
    : String(importer.summary || messages.runtime.importProgressIndeterminate);
  const currentStage = stripImportCurrentStageSuffix(recentStages.length
    ? getImportStageLabel(recentStages[recentStages.length - 1], messages)
    : messages.runtime.notStarted);
  const activePairwise = [...recentStages].reverse().find(stage => stage?.pairwise)?.pairwise || null;
  const cancelLabel = isCancelling
    ? messages.buttons.cancelImportPending
    : messages.buttons.cancelImport;
  const cancelIcon = isCancelling
    ? `<span class="pipeline-spinner importer-import-progress-cancel-spinner" aria-hidden="true"></span>`
    : `<svg viewBox="0 0 20 20" width="16" height="16" focusable="false" aria-hidden="true">
        <path d="M5 5l10 10M15 5L5 15" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" />
      </svg>`;
  const stageItemsHtml = recentStages.length
    ? recentStages
        .map((stage, index) => {
          const absoluteIndex = recentOffset + index;
          const isLatest = index === recentStages.length - 1;
          const status = isLatest
            ? isCancelling ? "cancelling" : "running"
            : "done";
          const statusLabelForRow = status === "cancelling"
            ? messages.runtime.importProgressCancellingStatus
            : status === "running"
              ? messages.runtime.importProgressRunningStatus
              : messages.runtime.importProgressDoneStatus;
          const currentAttribute = isLatest ? ' aria-current="step"' : "";
          return `<li class="pipeline-step-row import-progress-step importer-import-progress-step ${escapeAttr(status)}" data-import-progress-step-status="${escapeAttr(status)}"${currentAttribute}>
            <span class="pipeline-step-label">${escapeHtml(formatImportProgressStage(stage, absoluteIndex, progressMeta, messages))}</span>
            ${renderImportProgressStatusIcon(status, statusLabelForRow)}
          </li>`;
        })
        .join("")
    : `<li class="pipeline-step-row import-progress-step importer-import-progress-step ${isCancelling ? "cancelling" : "running"}" data-import-progress-step-status="${isCancelling ? "cancelling" : "running"}" aria-current="step">
        <span class="pipeline-step-label">${escapeHtml(messages.runtime.notStarted)}</span>
        ${renderImportProgressStatusIcon(
          isCancelling ? "cancelling" : "running",
          isCancelling
            ? messages.runtime.importProgressCancellingStatus
            : messages.runtime.importProgressRunningStatus,
        )}
      </li>`;
  const overviewHtml = `
          <strong class="importer-import-progress-current-stage">${escapeHtml(currentStage)}</strong>
          ${activePairwise ? renderPairwiseImportProgress(activePairwise, messages) : ""}
          ${renderImportProgressMeter(progressMeta, messages, streamingEntries)}
          <p id="import-progress-dialog-summary" class="importer-import-progress-summary" aria-live="polite">${escapeHtml(summary)}</p>
          ${importer.importCancelError
            ? `<p class="importer-import-progress-error" role="alert">${escapeHtml(String(importer.importCancelError))}</p>`
            : ""}`;
  return { overviewHtml, stageItemsHtml, cancelLabel, cancelIcon, isCancelling };
}

function renderImportProgressOverlay(importer, messages) {
  const { overviewHtml, stageItemsHtml, cancelLabel, cancelIcon, isCancelling } =
    buildImportProgressContent(importer, messages);
  return `
    <div class="modal-overlay import-progress-overlay importer-import-progress-overlay">
      <article
        class="card modal-dialog import-progress-dialog importer-import-progress-dialog"
        role="dialog"
        aria-modal="true"
        aria-label="${escapeAttr(messages.page.importProgressTitle)}"
        aria-describedby="import-progress-dialog-summary"
      >
        ${importer.importPreparingPreview ? "" : `<button
          type="button"
          class="button ghost import-progress-close importer-import-progress-close"
          data-import-cancel="1"
          aria-label="${escapeAttr(cancelLabel)}"
          data-app-tooltip="${escapeAttr(cancelLabel)}"
          ${isCancelling ? 'disabled aria-disabled="true"' : ""}
        >
          ${cancelIcon}
        </button>`}
        <section class="importer-import-progress-overview">${overviewHtml}
        </section>
        <details class="importer-import-progress-log" ${importer.progressDetailsOpen ? "open" : ""}><summary>${escapeHtml(messages.page.importProgressDetailsTitle)}</summary>
          <ul class="status-list import-progress-list importer-import-progress-list" data-import-progress-list="1">${stageItemsHtml}</ul>
        </details>
      </article>
    </div>
  `;
}

// Keep <details>, <summary>, scroll state, and cancel button mounted while high-frequency
// extraction/import stages stream in, so clicks on "Activity log" are never dropped mid-rerender.
function syncImportProgressOverlay(host, store) {
  const state = store.getState();
  if (state.activeRoute !== "importer") {
    syncSessionHeader(store);
    return true;
  }
  const importer = state.importer || {};
  if (!importer.inFlight || !importer.importRunId || importer.importProgressDismissed === true) {
    return false;
  }
  const routeHost = host.closest?.("#route-host") || host;
  const overlay = routeHost?.querySelector?.(".importer-import-progress-overlay");
  const overview = overlay?.querySelector?.(".importer-import-progress-overview");
  const list = overlay?.querySelector?.("[data-import-progress-list='1']");
  if (!overlay || !overview || !list) {
    return false;
  }
  const messages = getMessages(state, "importer");
  const { overviewHtml, stageItemsHtml } = buildImportProgressContent(importer, messages);
  overview.innerHTML = overviewHtml;
  list.innerHTML = stageItemsHtml;
  const details = overlay.querySelector?.("details.importer-import-progress-log");
  if (details?.open || importer.progressDetailsOpen) {
    syncImportProgressScroll(list, importer);
  }
  return true;
}

function renderImportProgressStatusIcon(status, label) {
  const stateClass = status === "done"
    ? "is-done"
    : status === "cancelling"
      ? "is-cancelling"
      : "is-running";
  const icon = status === "done"
    ? `<svg viewBox="0 0 16 16" width="14" height="14" focusable="false" aria-hidden="true">
        <path d="M3 8.25 6.25 11.5 13 4.75" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" />
      </svg>`
    : `<span class="pipeline-spinner" aria-hidden="true"></span>`;
  return `<span class="importer-import-progress-step-icon ${stateClass}" role="img" aria-label="${escapeAttr(label)}">${icon}</span>`;
}

function renderImporterStatusToast(importer, messages) {
  if (importer.inFlight) {
    return "";
  }
  const status = String(importer.status || "").trim();
  const summary = String(importer.summary || "").trim();
  if ((!status && !summary) || [messages.runtime.notStarted, messages.runtime.workspaceLoadedStatus, messages.runtime.sessionRestoredStatus].includes(status)) {
    return "";
  }
  const isError = status === messages.runtime.importFailedStatus || status === messages.runtime.openFailedStatus;
  return `
    <div class="importer-status-toast-wrap" data-importer-status-toast="1" aria-live="polite">
      <div class="importer-status-toast ${isError ? "error" : ""}" data-importer-status-banner="1" ${isError ? 'role="alert"' : ""}>
        ${status ? `<strong>${escapeHtml(status)}</strong>` : ""}
        ${summary ? `<span>${escapeHtml(summary)}</span>` : ""}
      </div>
    </div>
  `;
}

function bindImporterStatusToastDismiss(host, store) {
  const binding = ensureImporterStatusToastDismissBinding(host);
  binding.store = store;
  const signature = getImporterStatusToastSignature(store.getState().importer);
  binding.coordinator.onFeedbackChange(signature);
}

function syncImporterStatusToast(host, store) {
  const state = store.getState();
  if (state.activeRoute !== "importer") return;
  const page = host.querySelector(".projects-page");
  host.querySelector('[data-importer-status-toast="1"]')?.remove();
  if (page) page.insertAdjacentHTML("beforeend", renderImporterStatusToast(state.importer, getMessages(state, "importer")));
  const binding = ensureImporterStatusToastDismissBinding(host);
  binding.coordinator.onFeedbackChange("");
  bindImporterStatusToastDismiss(host, store);
}

function ensureImporterStatusToastDismissBinding(host) {
  if (host[IMPORTER_STATUS_TOAST_DISMISS]) {
    return host[IMPORTER_STATUS_TOAST_DISMISS];
  }
  const timerApi = resolveImporterTimerApi();
  const binding = {
    store: null,
    coordinator: null,
  };
  binding.coordinator = createImporterStatusToastDismissCoordinator({
    setTimeoutFn: timerApi.setTimeout.bind(timerApi),
    clearTimeoutFn: timerApi.clearTimeout.bind(timerApi),
    autoDismissMs: IMPORTER_STATUS_TOAST_AUTO_DISMISS_MS,
    onDismiss: () => {
      if (!binding.store) {
        return;
      }
      clearImporterStatusToast(host, binding.store);
    },
  });
  host[IMPORTER_STATUS_TOAST_DISMISS] = binding;
  return binding;
}

function getImporterStatusToastSignature(importer) {
  if (importer?.inFlight) {
    return "";
  }
  const status = String(importer?.status || "").trim();
  const summary = String(importer?.summary || "").trim();
  if (!status && !summary) {
    return "";
  }
  return `${status}\u0000${summary}`;
}

function clearImporterStatusToast(host, store) {
  const currentImporter = store.getState().importer;
  if (!currentImporter.status && !currentImporter.summary) {
    return;
  }
  updateImporterState(store, {
    status: "",
    summary: "",
  });
  host.querySelector('[data-importer-status-toast="1"]')?.remove();
}

function resolveImporterTimerApi() {
  if (
    typeof window !== "undefined" &&
    typeof window.setTimeout === "function" &&
    typeof window.clearTimeout === "function"
  ) {
    return window;
  }
  return globalThis;
}

function createImporterStatusToastDismissCoordinator({
  setTimeoutFn,
  clearTimeoutFn,
  autoDismissMs = IMPORTER_STATUS_TOAST_AUTO_DISMISS_MS,
  onDismiss,
} = {}) {
  const timerApi = resolveImporterTimerApi();
  const scheduleTimeout =
    typeof setTimeoutFn === "function" ? setTimeoutFn : timerApi.setTimeout.bind(timerApi);
  const cancelTimeout =
    typeof clearTimeoutFn === "function" ? clearTimeoutFn : timerApi.clearTimeout.bind(timerApi);
  let currentSignature = "";
  let autoDismissTimer = null;

  const clearAutoDismissTimer = () => {
    if (autoDismissTimer === null) {
      return;
    }
    cancelTimeout(autoDismissTimer);
    autoDismissTimer = null;
  };

  const dismiss = () => {
    currentSignature = "";
    clearAutoDismissTimer();
    onDismiss?.();
  };

  return {
    onFeedbackChange(signature) {
      const normalizedSignature = String(signature || "");
      if (!normalizedSignature) {
        currentSignature = "";
        clearAutoDismissTimer();
        return;
      }
      if (normalizedSignature === currentSignature) {
        return;
      }
      currentSignature = normalizedSignature;
      clearAutoDismissTimer();
      autoDismissTimer = scheduleTimeout(() => {
        autoDismissTimer = null;
        dismiss();
      }, autoDismissMs);
    },
    dispose() {
      currentSignature = "";
      clearAutoDismissTimer();
    },
  };
}

function formatImporterMessage(template, replacements = {}) {
  let message = String(template || "");
  for (const [key, value] of Object.entries(replacements)) {
    message = message.replaceAll(`{${key}}`, String(value ?? ""));
  }
  return message;
}

function getImportErrorFirstLine(error) {
  const raw = String(error?.message || error || "").trim();
  return raw.split(/\r?\n/).map((line) => line.trim()).find(Boolean) || "-";
}

function formatImportFailureSummary(error, stateOrLocale) {
  return i18nT(stateOrLocale, "importer.runtime.importFailedSummary", {
    message: getImportErrorFirstLine(error),
  });
}

function formatImportEndedAfterCancelSummary(stateOrLocale) {
  return i18nT(stateOrLocale, "importer.runtime.importCancelFinishedSummary");
}

function formatImportCancelRequestError(error, stateOrLocale) {
  return i18nT(stateOrLocale, "importer.runtime.importCancelRequestFailedSummary", {
    message: getImportErrorFirstLine(error),
  });
}

function buildImportCompletionErrorPatch(
  error,
  stateOrLocale,
  importer,
  importOperationCompleted,
) {
  const cancellationWasRequested = !importOperationCompleted && importer?.importCancelling === true;
  return {
    projectError: cancellationWasRequested ? "" : String(error?.message || error),
    importDialogOpen: cancellationWasRequested ? false : !importOperationCompleted,
    pendingProjectPath: importOperationCompleted ? importer.pendingProjectPath : "",
    inFlight: false,
    importRunId: null,
    importCancelling: false,
    importPreparingPreview: false,
    importCancelError: "",
    importProgressDismissed: false,
    status: cancellationWasRequested
      ? i18nT(stateOrLocale, "importer.runtime.importCancelFinishedStatus")
      : i18nT(stateOrLocale, "importer.runtime.importFailedStatus"),
    summary: cancellationWasRequested
      ? formatImportEndedAfterCancelSummary(stateOrLocale)
      : formatImportFailureSummary(error, stateOrLocale),
  };
}

function buildImportProgressMeta(stages) {
  let latestPhaseIndex = 0;
  let latestPhaseTotal = 0;
  for (const stage of stages) {
    const phaseIndex = getStagePhaseIndex(stage);
    const phaseTotal = getStagePhaseTotal(stage);
    if (phaseIndex > latestPhaseIndex) {
      latestPhaseIndex = phaseIndex;
    }
    if (phaseTotal > latestPhaseTotal) {
      latestPhaseTotal = phaseTotal;
    }
  }
  if (latestPhaseTotal > 0) {
    return {
      mode: "phase",
      current: Math.min(latestPhaseIndex, latestPhaseTotal),
      total: latestPhaseTotal,
    };
  }

  const progressOffset = findFirstProgressStageIndex(stages);
  const offset = progressOffset >= 0 ? progressOffset : 0;
  let latestProgressIndex = 0;
  let latestProgressTotal = 0;
  for (const stage of stages) {
    const progressIndex = getStageProgressIndex(stage);
    const progressTotal = getStageProgressTotal(stage);
    if (progressIndex > latestProgressIndex) {
      latestProgressIndex = progressIndex;
    }
    if (progressTotal > latestProgressTotal) {
      latestProgressTotal = progressTotal;
    }
  }
  if (latestProgressTotal > 0) {
    const current = latestProgressIndex > 0
      ? offset + latestProgressIndex
      : stages.length;
    const total = Math.max(stages.length, offset + latestProgressTotal);
    return {
      mode: "step",
      offset,
      current: Math.min(current, total),
      total,
    };
  }

  return {
    mode: "indeterminate",
    offset,
    current: latestProgressIndex > 0 ? offset + latestProgressIndex : stages.length,
    total: 0,
  };
}

function findFirstProgressStageIndex(stages) {
  return stages.findIndex((stage) => getStageProgressIndex(stage) > 0);
}

function formatImportProgressStage(stage, absoluteIndex, progressMeta, messages) {
  const label = stripImportProgressSuffix(getImportStageLabel(stage, messages));
  if (progressMeta.mode === "phase") {
    return label;
  }
  const progressIndex = getStageProgressIndex(stage);
  const displayIndex = progressIndex > 0
    ? progressMeta.offset + progressIndex
    : absoluteIndex + 1;
  if (progressMeta.total <= 0) {
    return label;
  }
  return `${label} (${displayIndex}/${progressMeta.total})`;
}

function getImportStageLabel(stage, messages) {
  if (stage && typeof stage === "object") {
    if (stage.pairwise) return formatPairwiseImportProgressLabel(stage.pairwise, messages);
    const stageCode = String(stage.stageCode || "").trim();
    const template = messages?.progressStages?.[stageCode];
    if (template) {
      return String(template).replaceAll("{detail}", String(stage.detail || ""));
    }
    return String(stage.label || stage.text || "");
  }
  return String(stage || "");
}

function formatPairwiseImportProgressLabel(progress, messages) {
  const filePercent = progress.totalBytes > 0 ? Math.min(100, progress.currentBytes * 100 / progress.totalBytes) : 0;
  const overallPercent = progress.overallTotalBytes > 0 ? Math.min(100, progress.overallBytes * 100 / progress.overallTotalBytes) : 0;
  return `${progress.activeRun || "pairwise"} · ${messages.runtime.pairwiseFile} ${progress.fileIndex}/${progress.fileTotal} ${filePercent.toFixed(1)}% · ${messages.runtime.pairwiseOverall} ${overallPercent.toFixed(1)}% · ${messages.runtime.pairwiseRows} ${formatCount(progress.parsedRows)} · ${messages.runtime.pairwiseHits} ${formatCount(progress.writtenHits)}`;
}

function renderPairwiseImportProgress(progress, messages) {
  const filePercent = progress.totalBytes > 0 ? Math.min(100, progress.currentBytes * 100 / progress.totalBytes) : 0;
  const overallPercent = progress.overallTotalBytes > 0 ? Math.min(100, progress.overallBytes * 100 / progress.overallTotalBytes) : 0;
  return `<div class="importer-pairwise-progress" data-pairwise-progress="1">
    <div class="importer-pairwise-progress-path">${escapeHtml(progress.activePath || progress.activeRun || "pairwise")}</div>
    <div class="importer-pairwise-progress-metrics">
      <span>${escapeHtml(messages.runtime.pairwiseFile)} ${progress.fileIndex}/${progress.fileTotal} · ${filePercent.toFixed(1)}%</span>
      <span>${escapeHtml(messages.runtime.pairwiseOverall)} · ${overallPercent.toFixed(1)}%</span>
      <span>${escapeHtml(messages.runtime.pairwiseBytes)} ${escapeHtml(formatBytes(progress.currentBytes))}</span>
      <span>${escapeHtml(messages.runtime.pairwiseRows)} ${escapeHtml(formatCount(progress.parsedRows))}</span>
      <span>${escapeHtml(messages.runtime.pairwiseHits)} ${escapeHtml(formatCount(progress.writtenHits))}</span>
    </div>
  </div>`;
}

function formatCount(value) {
  return Math.max(0, Number(value) || 0).toLocaleString("en-US");
}

function formatBytes(value) {
  const bytes = Math.max(0, Number(value) || 0);
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 ** 2) return `${(bytes / 1024).toFixed(1)} KiB`;
  if (bytes < 1024 ** 3) return `${(bytes / 1024 ** 2).toFixed(1)} MiB`;
  return `${(bytes / 1024 ** 3).toFixed(2)} GiB`;
}

function getStageProgressIndex(stage) {
  if (!stage || typeof stage !== "object") {
    return 0;
  }
  const value = Number(stage.progressIndex);
  return Number.isFinite(value) && value > 0 ? value : 0;
}

function getStageProgressTotal(stage) {
  if (!stage || typeof stage !== "object") {
    return 0;
  }
  const value = Number(stage.progressTotal);
  return Number.isFinite(value) && value > 0 ? value : 0;
}

function getStagePhaseIndex(stage) {
  if (!stage || typeof stage !== "object") {
    return 0;
  }
  const value = Number(stage.phaseIndex);
  return Number.isFinite(value) && value > 0 ? value : 0;
}

function getStagePhaseTotal(stage) {
  if (!stage || typeof stage !== "object") {
    return 0;
  }
  const value = Number(stage.phaseTotal);
  return Number.isFinite(value) && value > 0 ? value : 0;
}

function isStreamingEntryStage(stage) {
  if (stage && typeof stage === "object") {
    return String(stage.stageCode || "").trim() === "extract_entry";
  }
  const text = String(stage || "");
  const separator = text.indexOf("：");
  const code = separator >= 0 ? text.slice(0, separator) : text;
  return code.trim() === "extract_entry";
}

function stripImportProgressSuffix(value) {
  return String(value || "").replace(/\s*(?:\(\d+\/\d+\)|（\d+\/\d+）)\s*$/, "");
}

function stripImportCurrentStageSuffix(value) {
  return stripImportProgressSuffix(value)
    .replace(/\s*(?:\([^()]*\)|（[^（）]*）)\s*$/, "")
    .trimEnd();
}

function renderImportProgressMeter(progressMeta, messages, streamingEntries = 0) {
  const isDeterminate = progressMeta.mode !== "indeterminate" && progressMeta.total > 0;
  const mode = isDeterminate ? progressMeta.mode : "indeterminate";
  const entryCount = Math.max(0, Number(streamingEntries) || 0);
  const meterText = mode === "phase"
    ? entryCount > 0
      ? formatImporterMessage(messages.runtime.importPhaseProgressEntries, {
        current: progressMeta.current,
        total: progressMeta.total,
        entries: formatCount(entryCount),
      })
      : formatImporterMessage(messages.runtime.importPhaseProgress, {
        current: progressMeta.current,
        total: progressMeta.total,
      })
    : mode === "step"
      ? formatImporterMessage(messages.runtime.importStepProgress, {
        current: progressMeta.current,
        total: progressMeta.total,
      })
      : messages.runtime.importProgressIndeterminate;
  const percent = isDeterminate
    ? Math.max(0, Math.min(100, (progressMeta.current / progressMeta.total) * 100))
    : 0;
  const ariaValues = isDeterminate
    ? ` aria-valuemin="0" aria-valuemax="${escapeAttr(progressMeta.total)}" aria-valuenow="${escapeAttr(progressMeta.current)}"`
    : "";
  const fillStyle = isDeterminate
    ? ` style="width: ${escapeAttr(percent.toFixed(1))}%;"`
    : "";
  const liveAttribute = mode === "phase" && entryCount > 0 ? ' data-progress-live="1"' : "";
  return `<div
    class="import-progress-meter"
    data-progress-mode="${escapeAttr(mode)}"${liveAttribute}
    role="progressbar"
    aria-label="${escapeAttr(meterText)}"
    aria-valuetext="${escapeAttr(meterText)}"${ariaValues}
  >
    <div class="import-progress-meter-track">
      <div class="import-progress-meter-fill"${fillStyle}></div>
    </div>
    <span class="import-progress-meter-text">${escapeHtml(meterText)}</span>
  </div>`;
}

function bindImportProgressScroll(progressList, store) {
  if (!progressList) {
    return;
  }
  const importer = store.getState().importer || {};
  const runId = String(importer.importRunId || "");
  syncImportProgressScroll(progressList, importer);
  progressList.addEventListener("scroll", (event) => {
    const latestImporter = store.getState().importer || {};
    if (!latestImporter.inFlight || String(latestImporter.importRunId || "") !== runId) {
      return;
    }
    const target = event.currentTarget || progressList;
    updateImporterState(store, {
      importProgressAutoScroll: isImportProgressNearBottom(target),
      importProgressScrollTop: Number(target.scrollTop || 0),
    });
  });
}

function syncImportProgressScroll(progressList, importer) {
  if (!importer?.inFlight || !importer?.importRunId) {
    return;
  }
  if (importer.importProgressAutoScroll === false) {
    progressList.scrollTop = clampImportProgressScrollTop(
      Number(importer.importProgressScrollTop || 0),
      progressList,
    );
    return;
  }
  progressList.scrollTop = getImportProgressBottomScrollTop(progressList);
}

function isImportProgressNearBottom(progressList) {
  return getImportProgressBottomScrollTop(progressList) - Number(progressList.scrollTop || 0)
    <= IMPORT_PROGRESS_BOTTOM_THRESHOLD_PX;
}

function getImportProgressBottomScrollTop(progressList) {
  return Math.max(
    0,
    Number(progressList.scrollHeight || 0) - Number(progressList.clientHeight || 0),
  );
}

function clampImportProgressScrollTop(scrollTop, progressList) {
  const bottom = getImportProgressBottomScrollTop(progressList);
  if (!Number.isFinite(scrollTop) || scrollTop <= 0) {
    return 0;
  }
  return Math.min(scrollTop, bottom);
}

async function cancelCurrentImport(host, store) {
  const snapshot = store.getState();
  const importer = snapshot.importer || {};
  const runId = String(importer.importRunId || "").trim();
  if (!runId || !importer.inFlight || importer.importCancelling || importer.importPreparingPreview) {
    return;
  }
  updateImporterState(store, {
    importCancelling: true,
    importCancelError: "",
    importProgressDismissed: true,
    summary: i18nT(snapshot, "importer.runtime.importCancellingSummary"),
  });
  rerender(host, store);

  try {
    const result = await requestImportCancel({ runId, stateOrLocale: snapshot });
    const currentImporter = store.getState().importer || {};
    if (
      String(currentImporter.importRunId || "") !== runId
      || !currentImporter.inFlight
    ) {
      return;
    }
    if (result === false || result?.cancelRequested === false) {
      throw new Error(i18nT(snapshot, "importer.runtime.importCancelRequestNotAccepted"));
    }
    const currentStages = Array.isArray(currentImporter.stages)
      ? currentImporter.stages
      : [];
    updateImporterState(store, {
      stages: [
        ...currentStages,
        i18nT(snapshot, "importer.runtime.importCancelRequestedStage"),
      ],
    });
    rerender(host, store);
  } catch (error) {
    const currentImporter = store.getState().importer || {};
    if (
      String(currentImporter.importRunId || "") !== runId
      || !currentImporter.inFlight
    ) {
      return;
    }
    updateImporterState(store, {
      importCancelling: false,
      importCancelError: formatImportCancelRequestError(error, snapshot),
      importProgressDismissed: false,
      summary: importer.summary,
    });
    rerender(host, store);
  }
}

function createImportRunId(prefix) {
  const randomPart = Math.random().toString(36).slice(2, 10);
  return `${prefix}-${Date.now()}-${randomPart}`;
}

function readWorkspaceHistory() { return readSharedHistory(); }

function writeWorkspaceHistory(records) { writeSharedHistory(records); }

function appendWorkspaceHistoryRecord(workspacePath, projectName) {
  writeWorkspaceHistory(updateSharedHistory(readWorkspaceHistory(), workspacePath, projectName));
}

function removeWorkspaceHistoryPaths(paths) {
  const dropSet = new Set(normalizePathList(paths));
  if (dropSet.size === 0) {
    return;
  }
  const nextRecords = readWorkspaceHistory().filter((item) => !dropSet.has(item.path));
  writeWorkspaceHistory(nextRecords);
}

function getFailedHistoryPaths(historyRecords, validationMap, validatedPaths = []) {
  const validated = new Set(validatedPaths);
  const validation = validationMap && typeof validationMap === "object" ? validationMap : {};
  return historyRecords
    .map((item) => item.path)
    .filter((path) => validated.has(path) && validation[path]?.ok === false);
}

function normalizePathList(paths) {
  if (!Array.isArray(paths)) {
    return [];
  }
  const deduped = new Set();
  for (const path of paths) {
    const normalized = String(path || "").trim();
    if (normalized) {
      deduped.add(normalized);
    }
  }
  return Array.from(deduped);
}

function workspacePathListIncludes(paths, candidatePath, pathIdentity = workspacePathIdentity) {
  const candidateIdentity = pathIdentity(candidatePath);
  return Boolean(candidateIdentity) && paths.some(
    (path) => pathIdentity(path) === candidateIdentity,
  );
}

// Retain legacy Windows copy/delete safety checks, never use this coarse
// comparison for project entry or history identity. Native code resolves aliases.
function workspaceOperationSafetyIdentity(value) {
  const normalized = workspacePathIdentity(value);
  return /^(?:[a-z]:\/|\/\/)/i.test(normalized) ? normalized.toLowerCase() : normalized;
}

function rerender(host, store, { preserveWorkspaceDetail = false } = {}) {
  if (store.getState().activeRoute !== "importer") {
    syncSessionHeader(store);
    return;
  }
  const routeHost = host.closest("#route-host");
  if (!routeHost) {
    return;
  }
  const liveProgressDetails = routeHost.querySelector("details.importer-import-progress-log");
  if (
    liveProgressDetails
    && typeof liveProgressDetails.open === "boolean"
    && Boolean(store.getState().importer?.progressDetailsOpen) !== liveProgressDetails.open
  ) {
    updateImporterState(store, { progressDetailsOpen: liveProgressDetails.open });
  }
  const detail = preserveWorkspaceDetail ? routeHost.querySelector(".project-current") : null;
  const scrollTop = routeHost.querySelector(".project-recent-list")?.scrollTop || 0;
  if (detail) {
    // Keep the actual detail DOM and its bindings/preview alive while editing library metadata.
    // Rebinding happens before reinsertion, so existing detail handlers are never duplicated.
    const markup = renderImporterPage(store.getState(), { detailHtml: '<section data-library-detail-placeholder></section>' });
    detail.remove();
    routeHost.innerHTML = markup;
    bindImporterPage(routeHost, store, { preserveWorkspaceDetail: true });
    routeHost.querySelector("[data-library-detail-placeholder]").replaceWith(detail);
  } else {
    releaseProjectPathOverview(routeHost);
    routeHost.innerHTML = renderImporterPage(store.getState());
    bindImporterPage(routeHost, store);
  }
  if (scrollTop > 0) {
    const list = routeHost.querySelector(".project-recent-list");
    if (list) list.scrollTop = scrollTop;
  }
  syncSessionHeader(store);
}

function escapeHtml(value) {
  return String(value)
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;");
}

function escapeAttr(value) {
  return escapeHtml(value).replaceAll('"', "&quot;");
}

function syncSessionHeader(store) {
  if (!globalThis.document) return;
  const state = store.getState();
  const workspace = document.querySelector("#session-workspace");
  const title = document.querySelector("#session-title");
  const shellMessages = getMessages(state, "shell");
  if (workspace) {
    workspace.textContent = state.session.workspacePath || shellMessages.notOpened;
  }
  if (title) {
    title.textContent = state.session.projectName
      ? `${shellMessages.currentProjectPrefix}${state.session.projectName}`
      : shellMessages.noProjectSelected;
  }
}

export function __testCreateImporterStatusToastDismissCoordinator(options = {}) {
  return createImporterStatusToastDismissCoordinator(options);
}

export function __testSyncImportProgressOverlay(host, store) {
  return syncImportProgressOverlay(host, store);
}
