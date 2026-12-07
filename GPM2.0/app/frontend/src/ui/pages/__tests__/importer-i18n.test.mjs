import { saveProjectLibrary } from "../../../services/project-library.js";
import { readWorkspaceHistory } from "../../../services/workspace-history.js";
import test from "node:test";
import assert from "node:assert/strict";

import {
  __testCreateImporterStatusToastDismissCoordinator,
  __testSyncImportProgressOverlay,
  bindImporterPage,
  mergeImportProgressStage,
  renderImporterPage,
} from "../importer-page.js";
import { loadProjectPreviewData } from "../project-preview-page.js";
import { previewStateIsApplicable } from "../project-preview-cache.js";
import { en, zh } from "../../i18n/messages/importer.js";
import { readStylesheetTree } from "../../../styles/__tests__/style-test-support.mjs";

function createStore(initialState) {
  let state = initialState;
  return {
    getState() {
      return state;
    },
    setState(nextState) {
      state = {
        ...state,
        ...nextState,
      };
    },
  };
}

function createButton() {
  const listeners = new Map();
  return {
    dataset: {},
    disabled: false,
    setAttribute(name, value) { this[name] = value; },
    removeAttribute(name) { delete this[name]; },
    addEventListener(type, handler) {
      listeners.set(type, handler);
    },
    emit(type, event = {}) {
      return listeners.get(type)?.({ currentTarget: this, target: this, ...event });
    },
    input(value) {
      this.value = value;
      return listeners.get("input")?.({ currentTarget: this, target: this });
    },
    click() {
      const handler = listeners.get("click");
      if (handler) {
        return handler({ currentTarget: this, target: this });
      }
      return undefined;
    },
    pointerdown({ button = 0, isPrimary = true } = {}) {
      const handler = listeners.get("pointerdown");
      if (handler) {
        return handler({
          currentTarget: this,
          target: this,
          button,
          isPrimary,
        });
      }
      return undefined;
    },
    contextmenu({ clientX = 0, clientY = 0 } = {}) {
      const handler = listeners.get("contextmenu");
      if (handler) {
        return handler({
          currentTarget: this,
          target: this,
          clientX,
          clientY,
          preventDefault() {},
          stopPropagation() {},
        });
      }
      return undefined;
    },
    pointerenter() {
      const handler = listeners.get("pointerenter");
      if (handler) {
        return handler({ currentTarget: this, target: this });
      }
      return undefined;
    },
    pointerleave() {
      const handler = listeners.get("pointerleave");
      if (handler) {
        return handler({ currentTarget: this, target: this });
      }
      return undefined;
    },
    change(checked) {
      this.checked = checked;
      const handler = listeners.get("change");
      if (handler) {
        return handler({ currentTarget: this, target: this });
      }
      return undefined;
    },
  };
}

function createScrollList({ scrollHeight = 1000, clientHeight = 200, scrollTop = 0 } = {}) {
  const listeners = new Map();
  return {
    scrollHeight,
    clientHeight,
    scrollTop,
    addEventListener(type, handler) {
      listeners.set(type, handler);
    },
    scroll() {
      const handler = listeners.get("scroll");
      if (handler) {
        handler({ currentTarget: this, target: this });
      }
    },
  };
}

function createDeferred() {
  let resolve;
  let reject;
  const promise = new Promise((promiseResolve, promiseReject) => {
    resolve = promiseResolve;
    reject = promiseReject;
  });
  return { promise, resolve, reject };
}

function createHost(buttons = {}) {
  const nodeMap = new Map(Object.entries(buttons));
  return {
    innerHTML: "",
    closest(selector) {
      return selector === "#route-host" ? this : null;
    },
    querySelector(selector) {
      return nodeMap.get(selector) || null;
    },
    querySelectorAll(selector) {
      const value = nodeMap.get(selector);
      if (Array.isArray(value)) {
        return value;
      }
      return value ? [value] : [];
    },
  };
}

function createImporterScrollState(overrides = {}) {
  return {
    locale: "zh",
    session: {
      workspacePath: "",
      projectName: "",
      projectId: null,
    },
    importer: {
      zipPath: "",
      workspaceRoot: "",
      extractedPath: "",
      openWorkspacePath: "",
      historyValidation: {},
      deleteConfirmOpen: false,
      deleteSelectionMode: "",
      deleteWithFiles: false,
      deleteTargets: [],
      inFlight: true,
      importRunId: "import-test",
      importCancelling: false,
      importCancelError: "",
      importProgressDismissed: false,
      importParallelism: "auto",
      status: "导入中",
      stages: ["stage-1", "stage-2"],
      summary: "正在导入",
      ...overrides,
    },
    initializer: {
      references: [],
      datasets: [],
      existingProjects: [],
    },
    activeRoute: "importer",
  };
}

test("importer add-package labels and errors are translated in Chinese and English", () => {
  assert.equal(zh.buttons.importAddPackage, "导入追加包");
  assert.equal(zh.runtime.importAddPackageSummary, "正在导入数据集追加包。");
  assert.equal(zh.runtime.incompleteAddPackageWorkspaceSummary, "请先加载已有组装。");
  assert.equal(zh.runtime.incompleteAddPackageZipSummary, "请先选择数据集追加压缩包。");
  assert.equal(zh.runtime.importAddPackageDoneStage, "数据集追加包导入完成并刷新候选项");
  assert.equal("skipPreviewPreparation" in zh.buttons, false);
  assert.equal("skipPreviewPreparation" in en.buttons, false);
  assert.equal(zh.runtime.addPackageHint, "（added {datasetName}）");
  assert.equal(zh.runtime.importFailedSummary, "导入失败：{message}");
  assert.equal(zh.runtime.importCancellingStatus, "终止请求中");
  assert.equal(zh.runtime.importProgressIndeterminate, "正在处理导入任务...");
  assert.equal(zh.runtime.importCancelRequestFailedSummary, "终止请求失败：{message}");
  assert.equal(zh.runtime.importCancelFinishedStatus, "终止请求已提交");
  assert.equal(zh.runtime.importCancelFinishedSummary, "导入流程已结束。");
  assert.equal(zh.runtime.tauriImportAddPackageStage, "调用后端 import_add_dataset_package");
  assert.equal(zh.progressStages.validate_grt_source_fastas, "校验参考基因组/数据集 FASTA 与 FAI");
  assert.equal(zh.progressStages.validate_grt_contract_start, "开始验证交付契约");
  assert.equal(zh.progressStages.validate_grt_app_required_files, "检查 App 交付包必需文件");
  assert.equal(zh.progressStages.validate_grt_app_fai, "校验来源与参考基因组的 FAI 长度");
  assert.equal(zh.progressStages.validate_grt_app_fastas, "检查 App 来源 FASTA 文件");
  assert.equal(zh.progressStages.validate_grt_app_final_path, "校验 Final Path 与最终序列摘要");
  assert.equal(zh.progressStages.normalize_workspace_layout_start, "整理组装目录");
  assert.equal(zh.progressStages.normalize_workspace_layout_entry, "整理组装目录：{detail}");
  assert.equal(zh.progressStages.resolve_bundle_root_start, "定位交付包根目录");
  assert.equal(zh.progressStages.resolve_bundle_root, "交付包根目录已定位");
  assert.equal(zh.progressStages.index_pairwise_paf_commit, "保存 pairwise 索引事务");
  assert.equal(zh.progressStages.extract_native_archive, "使用系统解压器展开交付包");
  assert.equal(zh.runtime.importPhaseProgress, "阶段 {current}/{total}");
  assert.equal(zh.runtime.importPhaseProgressEntries, "阶段 {current}/{total} · 已展开 {entries} 个条目");
  assert.equal(zh.buttons.validateHistory, "校验组装");
  assert.equal(zh.buttons.deleteFailedRecords, "删除失败");
  assert.equal(zh.page.deleteFailedConfirmTitle, "删除失败组装");
  assert.equal(zh.page.deleteWithFiles, "是否同步删除对应文件（此操作不可逆，请谨慎操作）");
  assert.equal(zh.runtime.deleteDoneFailedHistorySummary, "已从项目库删除 {count} 个校验失败组装。");

  assert.equal(en.buttons.importAddPackage, "Import Add Package");
  assert.equal(en.runtime.importAddPackageSummary, "Importing the dataset add package.");
  assert.equal(en.runtime.incompleteAddPackageWorkspaceSummary, "Open an existing assembly first.");
  assert.equal(en.runtime.incompleteAddPackageZipSummary, "Select a dataset add-package archive first.");
  assert.equal(en.runtime.importAddPackageDoneStage, "Dataset add package imported and options refreshed");
  assert.equal(en.runtime.addPackageHint, "(added {datasetName})");
  assert.equal(en.runtime.importFailedSummary, "Import failed: {message}");
  assert.equal(en.runtime.importCancellingStatus, "Cancellation requested");
  assert.equal(en.runtime.importProgressIndeterminate, "Processing the import...");
  assert.equal(en.runtime.importCancelRequestFailedSummary, "Cancellation request failed: {message}");
  assert.equal(en.runtime.importCancelFinishedStatus, "Cancellation requested");
  assert.equal(en.runtime.importCancelFinishedSummary, "The import has ended.");
  assert.equal(en.runtime.tauriImportAddPackageStage, "Invoke backend import_add_dataset_package");
  assert.equal(en.progressStages.validate_grt_source_fastas, "Validate reference/dataset FASTA and FAI");
  assert.equal(en.progressStages.validate_grt_contract_start, "Start delivery contract validation");
  assert.equal(en.progressStages.validate_grt_app_required_files, "Check required App delivery files");
  assert.equal(en.progressStages.validate_grt_app_fai, "Validate source and reference FAI lengths");
  assert.equal(en.progressStages.validate_grt_app_fastas, "Check App source FASTA files");
  assert.equal(en.progressStages.validate_grt_app_final_path, "Validate Final Path and final sequence digests");
  assert.equal(en.progressStages.normalize_workspace_layout_start, "Normalize assembly layout");
  assert.equal(en.progressStages.normalize_workspace_layout_entry, "Normalize assembly layout: {detail}");
  assert.equal(en.progressStages.resolve_bundle_root_start, "Resolve delivery bundle root");
  assert.equal(en.progressStages.resolve_bundle_root, "Delivery bundle root resolved");
  assert.equal(en.progressStages.index_pairwise_paf_start, "Prepare pairwise bulk indexing");
  assert.equal(en.progressStages.index_pairwise_paf_progress, "Pairwise indexing progress: {detail}");
  assert.equal(en.progressStages.index_pairwise_paf_indexes, "Create pairwise query indexes");
  assert.equal(en.progressStages.index_pairwise_paf_commit, "Commit pairwise index transaction");
  assert.equal(en.progressStages.extract_native_archive, "Extract delivery bundle with the system extractor");
  assert.equal(en.runtime.importPhaseProgress, "Phase {current}/{total}");
  assert.equal(en.runtime.importPhaseProgressEntries, "Phase {current}/{total} · {entries} entries extracted");
  assert.equal(en.buttons.validateHistory, "Validate");
  assert.equal(en.buttons.validateHistoryLabel, "Validate assemblies");
  assert.equal(en.buttons.deleteFailedRecords, "Delete failed");
  assert.equal(en.page.deleteFailedConfirmTitle, "Delete Failed Assemblies");
  assert.equal(en.page.deleteWithFiles, "Also delete files on disk (irreversible).");
  assert.equal(en.runtime.deleteDoneFailedHistorySummary, "Removed {count} assemblies that failed validation from the library.");
});

test("project copy action opens an editable dialog with backend defaults", async () => {
  const previousWindow = globalThis.window;
  const previousDocument = globalThis.document;
  const history = [{ path: "D:/projects/rice", projectName: "Rice", lastUsedAt: 1 }];
  const calls = [];
  const copyButton = createButton();
  copyButton.dataset.projectCopy = "D:/projects/rice";
  const host = createHost({ "[data-project-copy]": copyButton });
  const state = createImporterScrollState({
    inFlight: false,
    importRunId: null,
    status: "",
    summary: "",
  });
  state.session = { workspacePath: "D:/projects/rice", projectId: null, projectName: "Rice" };
  state.importer.workspaceContextMenu = { open: true, workspacePath: "D:/projects/rice", x: 12, y: 24 };
  const store = createStore(state);

  try {
    globalThis.document = { querySelector: () => null };
    globalThis.window = {
      localStorage: {
        getItem: () => JSON.stringify(history),
        setItem() {},
      },
      dispatchEvent() {},
      setTimeout: () => 1,
      clearTimeout() {},
      __TAURI__: {
        core: {
          async invoke(command, args) {
            calls.push({ command, args });
            return {
              targetRoot: "D:/projects/rice-copy1",
              projectName: "Rice-copy1",
              copyIndex: 1,
            };
          },
        },
      },
    };

    bindImporterPage(host, store);
    await copyButton.click();

    assert.deepEqual(calls, [{
      command: "get_project_copy_defaults",
      args: { workspaceRoot: "D:/projects/rice" },
    }]);
    assert.equal(store.getState().session.workspacePath, "D:/projects/rice");
    assert.equal(store.getState().importer.workspaceContextMenu, null);
    assert.deepEqual(store.getState().importer.copyDialog, {
      open: true,
      loading: false,
      phase: "configure",
      requestId: store.getState().importer.copyDialog.requestId,
      sourceRoot: "D:/projects/rice",
      sourceName: "Rice",
      projectName: "Rice-copy1",
      targetRoot: "D:/projects/rice-copy1",
      error: "",
    });
    const html = renderImporterPage(store.getState());
    assert.match(html, /id="project-copy-name" value="Rice-copy1"/);
    assert.match(html, /id="project-copy-path" value="D:\/projects\/rice-copy1"/);
    assert.match(html, /开始复制/);
  } finally {
    globalThis.window = previousWindow;
    globalThis.document = previousDocument;
  }
});

test("importer bulk delete removes only current failed history records", async () => {
  const previousDocument = globalThis.document;
  const previousWindow = globalThis.window;
  const previousFetch = globalThis.fetch;
  const previousSetTimeout = globalThis.setTimeout;
  const previousClearTimeout = globalThis.clearTimeout;
  try {
    globalThis.document = {
      querySelector() {
        return null;
      },
    };
    let persistedHistory = [
      { path: "D:/ws-valid", lastUsedAt: 3 },
      { path: "D:/ws-failed-b", lastUsedAt: 2 },
      { path: "D:/ws-failed-a", lastUsedAt: 1 },
    ];
    globalThis.window = {
      __TAURI__: null,
      dispatchEvent() {},
      localStorage: {
        getItem() {
          return JSON.stringify(persistedHistory);
        },
        setItem(_key, value) {
          persistedHistory = JSON.parse(value);
        },
      },
    };
    globalThis.setTimeout = () => ({ cancelled: false });
    globalThis.clearTimeout = () => {};
    let deleteRequestCount = 0;
    globalThis.fetch = async () => {
      deleteRequestCount += 1;
      throw new Error("unexpected backend request");
    };

    const deleteFailedButton = createButton();
    const cancelDeleteButton = createButton();
    const confirmDeleteButton = createButton();
    const deleteWithFilesCheckbox = createButton();
    const host = createHost({
      "#delete-failed-history-button": deleteFailedButton,
      "#cancel-delete-selected-button": cancelDeleteButton,
      "#confirm-delete-selected-button": confirmDeleteButton,
      "#delete-with-files-checkbox": deleteWithFilesCheckbox,
    });
    const state = createImporterScrollState({
      zipPath: "D:/source-package.zip",
      openWorkspacePath: "D:/ws-failed-a",
      historyValidatedPaths: ["D:/ws-valid", "D:/ws-failed-a", "D:/ws-failed-b"],
      historyValidation: {
        "D:/ws-valid": { ok: true, message: "" },
        "D:/ws-failed-a": { ok: false, message: "missing project.sqlite" },
        "D:/ws-failed-b": { ok: false, message: "missing result.paf" },
        "D:/stale-failed": { ok: false, message: "stale result" },
      },
      deleteConfirmOpen: false,
      deleteSelectionMode: "",
      deleteWithFiles: false,
      deleteTargets: [],
      inFlight: false,
      importRunId: null,
      status: "",
      summary: "",
    });
    state.session = {
      workspacePath: "D:/ws-failed-a",
      projectName: "active-project",
      projectId: 42,
    };
    const store = createStore(state);

    const initialHtml = renderImporterPage(store.getState());
    assert.match(initialHtml, /id="validate-history-button"[^>]*><svg[\s\S]*?<\/svg><\/button><\/span>\s*<span data-library-command="delete-failed"><button id="delete-failed-history-button"[^>]*>删除失败<\/button>/);
    assert.doesNotMatch(initialHtml, /id="delete-failed-history-button"[^>]*hidden/);

    bindImporterPage(host, store);
    deleteFailedButton.click();

    assert.equal(store.getState().importer.deleteConfirmOpen, true);
    assert.equal(store.getState().importer.deleteSelectionMode, "failed-history");
    assert.deepEqual(store.getState().importer.deleteTargets, ["D:/ws-failed-b", "D:/ws-failed-a"]);

    const confirmHtml = renderImporterPage(store.getState());
    assert.match(confirmHtml, /删除失败组装/);
    assert.match(confirmHtml, /D:\/ws-failed-a/);
    assert.match(confirmHtml, /D:\/ws-failed-b/);
    assert.match(confirmHtml, /id="delete-with-files-checkbox" type="checkbox"/);
    assert.match(confirmHtml, /是否同步删除对应文件（此操作不可逆，请谨慎操作）/);
    assert.doesNotMatch(confirmHtml, /id="delete-with-files-checkbox" type="checkbox" checked/);

    cancelDeleteButton.click();
    assert.equal(store.getState().importer.deleteConfirmOpen, false);
    assert.equal(store.getState().importer.deleteSelectionMode, "");
    assert.equal(persistedHistory.length, 3);

    deleteFailedButton.click();
    store.setState({
      importer: {
        ...store.getState().importer,
        deleteTargets: [
          ...store.getState().importer.deleteTargets,
          "D:/ws-valid",
          "D:/stale-failed",
        ],
      },
    });
    await confirmDeleteButton.click();

    assert.deepEqual(persistedHistory, [
      { path: "D:/ws-valid", lastUsedAt: 3 },
    ]);
    assert.deepEqual(store.getState().importer.historyValidation, {
      "D:/ws-valid": { ok: true, message: "" },
      "D:/stale-failed": { ok: false, message: "stale result" },
    });
    assert.equal(store.getState().importer.zipPath, "D:/source-package.zip");
    assert.equal(store.getState().importer.openWorkspacePath, "D:/ws-failed-a");
    assert.deepEqual(store.getState().session, {
      workspacePath: "D:/ws-failed-a",
      projectName: "active-project",
      projectId: 42,
    });
    assert.equal(store.getState().importer.summary, "已从项目库删除 2 个校验失败组装。");
    assert.equal(store.getState().importer.deleteSelectionMode, "");
    assert.equal(deleteRequestCount, 0);
  } finally {
    globalThis.document = previousDocument;
    globalThis.window = previousWindow;
    globalThis.fetch = previousFetch;
    globalThis.setTimeout = previousSetTimeout;
    globalThis.clearTimeout = previousClearTimeout;
  }
});

test("deleting the active Windows workspace closes its project despite path spelling differences", async () => {
  const previousDocument = globalThis.document;
  const previousWindow = globalThis.window;
  const previousSetTimeout = globalThis.setTimeout;
  const previousClearTimeout = globalThis.clearTimeout;
  try {
    globalThis.document = {
      querySelector() {
        return null;
      },
    };
    let persistedHistory = [
      { path: "D:/ws-valid", lastUsedAt: 2 },
      { path: "D:/ws-failed", lastUsedAt: 1 },
    ];
    const invokeCalls = [];
    globalThis.window = {
      __TAURI__: {
        core: {
          async invoke(command, payload) {
            invokeCalls.push({ command, payload });
            return {
              workspaceRoot: payload.workspaceRoot,
              deleted: true,
            };
          },
        },
      },
      dispatchEvent() {},
      localStorage: {
        getItem() {
          return JSON.stringify(persistedHistory);
        },
        setItem(_key, value) {
          persistedHistory = JSON.parse(value);
        },
      },
    };
    globalThis.setTimeout = () => ({ cancelled: false });
    globalThis.clearTimeout = () => {};

    const deleteFailedButton = createButton();
    const deleteWithFilesCheckbox = createButton();
    const confirmDeleteButton = createButton();
    const host = createHost({
      "#delete-failed-history-button": deleteFailedButton,
      "#delete-with-files-checkbox": deleteWithFilesCheckbox,
      "#confirm-delete-selected-button": confirmDeleteButton,
    });
    const state = createImporterScrollState({
      zipPath: "D:/source-package.zip",
      openWorkspacePath: "D:/ws-failed",
      historyValidatedPaths: ["D:/ws-valid", "D:/ws-failed"],
      historyValidation: {
        "D:/ws-valid": { ok: true, message: "" },
        "D:/ws-failed": { ok: false, message: "missing project.sqlite" },
        "D:/stale-failed": { ok: false, message: "stale result" },
      },
      deleteConfirmOpen: false,
      deleteSelectionMode: "",
      deleteWithFiles: false,
      deleteTargets: [],
      inFlight: false,
      importRunId: null,
      status: "",
      summary: "",
    });
    state.session = {
      workspacePath: "d:\\WS-FAILED\\",
      projectName: "active-project",
      projectId: 42,
    };
    const store = createStore(state);

    bindImporterPage(host, store);
    deleteFailedButton.click();
    deleteWithFilesCheckbox.change(true);
    store.setState({
      importer: {
        ...store.getState().importer,
        deleteTargets: ["D:/ws-failed", "D:/ws-valid", "D:/stale-failed"],
      },
    });
    await confirmDeleteButton.click();

    assert.deepEqual(invokeCalls, [
      {
        command: "delete_workspace_directory",
        payload: { workspaceRoot: "D:/ws-failed" },
      },
    ]);
    assert.deepEqual(persistedHistory, [
      { path: "D:/ws-valid", lastUsedAt: 2 },
    ]);
    assert.deepEqual(store.getState().importer.historyValidation, {
      "D:/ws-valid": { ok: true, message: "" },
      "D:/stale-failed": { ok: false, message: "stale result" },
    });
    assert.equal(store.getState().importer.zipPath, "D:/source-package.zip");
    assert.equal(store.getState().importer.openWorkspacePath, "");
    assert.deepEqual(store.getState().session, {
      workspacePath: "",
      projectName: "",
      projectId: null,
    });
    assert.doesNotMatch(renderImporterPage(store.getState()), /class="project-current"/);
    assert.equal(store.getState().importer.summary, "已删除 1 条记录，其中目录删除 1 条。");
    assert.match(store.getState().importer.stages[0], /已删除目录：D:\/ws-failed/);
  } finally {
    globalThis.document = previousDocument;
    globalThis.window = previousWindow;
    globalThis.setTimeout = previousSetTimeout;
    globalThis.clearTimeout = previousClearTimeout;
  }
});

test("failed file deletion retains the current project and reports a persistent error", async () => {
  const previousWindow = globalThis.window;
  const previousDocument = globalThis.document;
  const previousSetTimeout = globalThis.setTimeout;
  const previousClearTimeout = globalThis.clearTimeout;
  const record = { path: "/active", lastUsedAt: 1 };
  let history = [record];
  try {
    globalThis.document = { querySelector: () => null };
    globalThis.setTimeout = () => 0;
    globalThis.clearTimeout = () => {};
    globalThis.window = {
      __TAURI__: { core: { invoke: async () => { throw new Error("Permission denied"); } } },
      dispatchEvent() {},
      localStorage: {
        getItem: () => JSON.stringify(history),
        setItem: (_key, value) => { history = JSON.parse(value); },
      },
    };
    const initial = createImporterScrollState({
      inFlight: false, importRunId: null, deleteWithFiles: true,
      deleteConfirmOpen: true, deleteTargets: ["/active"],
    });
    initial.session = { workspacePath: "/active", projectId: 1, projectName: "Active" };
    const store = createStore(initial);
    const confirm = createButton();
    bindImporterPage(createHost({ "#confirm-delete-selected-button": confirm }), store);
    await confirm.click();
    assert.deepEqual(history, [record]);
    assert.deepEqual(store.getState().session, initial.session);
    assert.match(store.getState().importer.projectError, /Permission denied/);
    assert.match(store.getState().importer.summary, /已删除 0 条记录/);
    assert.equal(store.getState().importer.inFlight, false);
  } finally {
    globalThis.window = previousWindow;
    globalThis.document = previousDocument;
    globalThis.setTimeout = previousSetTimeout;
    globalThis.clearTimeout = previousClearTimeout;
  }
});

test("deleting the active project record closes its card when disk deletion is unchecked", async () => {
  const previousWindow = globalThis.window;
  const previousDocument = globalThis.document;
  const previousSetTimeout = globalThis.setTimeout;
  const previousClearTimeout = globalThis.clearTimeout;
  let history = [{ path: "D:/active", lastUsedAt: 1 }];
  try {
    globalThis.document = { querySelector: () => null };
    globalThis.setTimeout = () => 0;
    globalThis.clearTimeout = () => {};
    globalThis.window = {
      dispatchEvent() {},
      localStorage: {
        getItem: () => JSON.stringify(history),
        setItem: (_key, value) => { history = JSON.parse(value); },
      },
    };
    const initial = createImporterScrollState({
      inFlight: false,
      importRunId: null,
      deleteConfirmOpen: true,
      deleteSelectionMode: "project",
      deleteWithFiles: false,
      deleteTargets: ["D:/active"],
      openWorkspacePath: "D:/active",
    });
    initial.session = { workspacePath: "D:/active", projectId: 1, projectName: "Active" };
    const store = createStore(initial);
    const confirm = createButton();
    bindImporterPage(createHost({ "#confirm-delete-selected-button": confirm }), store);

    await confirm.click();

    assert.deepEqual(history, []);
    assert.deepEqual(store.getState().session, {
      workspacePath: "",
      projectId: null,
      projectName: "",
    });
    assert.equal(store.getState().importer.openWorkspacePath, "");
    assert.doesNotMatch(renderImporterPage(store.getState()), /class="project-current"/);
  } finally {
    globalThis.window = previousWindow;
    globalThis.document = previousDocument;
    globalThis.setTimeout = previousSetTimeout;
    globalThis.clearTimeout = previousClearTimeout;
  }
});

test("project validation updates in place and preserves the rename draft across retries and toast dismissal", async () => {
  const previousWindow = globalThis.window;
  const firstResult = createDeferred();
  const calls = [];
  const timers = [];
  let repaired = false;
  const paths = ["D:/good", "D:/missing", "D:/unavailable"];
  try {
    globalThis.window = {
      localStorage: { getItem: () => JSON.stringify(paths.map(path => ({ path }))) },
      setTimeout(callback) { timers.push(callback); return timers.length; },
      clearTimeout() {},
      __TAURI__: { core: { invoke: async (command, { workspaceRoot }) => {
        assert.equal(command, "validate_workspace_integrity");
        calls.push(workspaceRoot);
        if (repaired) return { ok: true };
        if (workspaceRoot === "D:/good") return firstResult.promise;
        if (workspaceRoot === "D:/missing") return { ok: false, missing: ["project.sqlite"] };
        throw new Error("Path <unavailable>");
      } } },
    };
    const validate = Object.assign(createButton(), {
      textContent: "", innerHTML: "<svg>validation icon</svg>",
      setAttribute(name, value) { this[name] = value; },
    });
    const remove = Object.assign(createButton(), { hidden: true });
    const input = Object.assign(createButton(), { value: "Unsaved name" });
    const page = { toastHtml: "", insertAdjacentHTML(_position, html) { this.toastHtml = html; } };
    const errors = paths.map(path => ({ dataset: { projectValidationPath: path }, hidden: true, textContent: "" }));
    const toast = { removed: false, remove() { this.removed = true; } };
    const host = createHost({
      "#validate-history-button": validate,
      "#delete-failed-history-button": remove,
      "#selected-project-name-input": input,
      ".projects-page": page,
      "[data-project-validation-path]": errors,
      '[data-importer-status-toast="1"]': toast,
    });
    host.innerHTML = "Existing project detail and focused rename input";
    const state = createImporterScrollState({ inFlight: false, importRunId: null, status: "Previous operation", summary: "Finished" });
    state.session = { workspacePath: paths[0], projectId: 1, projectName: "Original" };
    state.initializer = { ...state.initializer, renameProjectKey: `${paths[0]}:1`, editProjectNameInput: input.value };
    const store = createStore(state);
    bindImporterPage(host, store);
    const pending = validate.click();
    await validate.click();
    remove.click();
    assert.deepEqual(calls, [paths[0]]);
    assert.equal(store.getState().importer.historyValidating, true);
    assert.equal(store.getState().importer.inFlight, false);
    assert.equal(store.getState().importer.deleteConfirmOpen, false);
    assert.equal(validate.disabled, true);
    assert.equal(validate.textContent, "");
    assert.equal(validate.innerHTML, "<svg>validation icon</svg>");
    assert.equal(remove.hidden, true);
    timers[0]();
    assert.equal(toast.removed, true);
    assert.equal(host.innerHTML, "Existing project detail and focused rename input");

    firstResult.resolve({ ok: true });
    await pending;
    assert.equal(store.getState().importer.historyValidating, false);
    assert.equal(validate.disabled, false);
    assert.equal(validate.textContent, "");
    assert.equal(validate.innerHTML, "<svg>validation icon</svg>");
    assert.equal(remove.hidden, false);
    assert.equal(remove.disabled, false);
    assert.match(page.toastHtml, /importer-status-toast.*[\s\S]*校验完成：通过 1 个，失败 2 个。/);
    assert.deepEqual(store.getState().importer.historyValidatedPaths, paths);
    assert.doesNotMatch(renderImporterPage(store.getState()), /project-validation-summary/);
    assert.ok(errors.every(node => node.hidden && node.textContent === ""));
    assert.doesNotMatch(renderImporterPage(store.getState()), /data-project-validation-path/);

    repaired = true;
    const retry = validate.click();
    assert.equal(remove.hidden, false); // Keep the prior failure action mounted but disabled during retry.
    await retry;
    assert.match(page.toastHtml, /校验完成：通过 3 个，失败 0 个。/);
    assert.equal(remove.hidden, true);
    assert.equal(remove.disabled, true);
    assert.ok(errors.every(node => node.hidden && node.textContent === ""));
    assert.equal(host.innerHTML, "Existing project detail and focused rename input");
    assert.equal(host.querySelector("#selected-project-name-input"), input);
    assert.equal(input.value, "Unsaved name");
    assert.equal(store.getState().initializer.editProjectNameInput, "Unsaved name");
    assert.equal(store.getState().session, state.session);
    assert.equal(timers.length, 3);
    timers.at(-1)();
    assert.equal(store.getState().importer.status, "");
    assert.equal(host.innerHTML, "Existing project detail and focused rename input");
  } finally {
    globalThis.window = previousWindow;
  }
});

test("selecting a project preserves the library and replaces only detail after a successful open", async () => {
  const previousWindow = globalThis.window;
  const previousDocument = globalThis.document;
  const opened = createDeferred();
  const started = createDeferred();
  let history = [{ path: "D:/old", projectName: "Old", lastUsedAt: 2 }, { path: "D:/new", projectName: "New", lastUsedAt: 1 }];
  const calls = [];
  const events = [];
  const makeRow = record => {
    const button = createButton();
    button.dataset.recentPath = record.path;
    const status = { textContent: "", hidden: true };
    const error = { dataset: { projectValidationPath: record.path }, textContent: "", hidden: true };
    const nodes = {
      "[data-recent-path]": button,
      ".project-recent-name strong": { textContent: record.projectName },
      ".project-open-status": status,
      ".project-recent-time time": { textContent: "" },
    };
    return Object.assign(createButton(), {
      dataset: { workspaceHistoryRowPath: record.path }, button, error,
      classList: { toggle(_name, active) { this.active = active; } },
      querySelector: selector => nodes[selector] || null,
    });
  };
  const rows = history.map(makeRow);
  const list = {
    children: [...rows],
    insertBefore(row, target) {
      this.children.splice(this.children.indexOf(row), 1);
      this.children.splice(target ? this.children.indexOf(target) : this.children.length, 0, row);
    },
  };
  const enter = createButton();
  const nextDetail = createHost({ "#initializer-enter-assembly-button": enter });
  let detailWrites = 0;
  let detailHtml = "Old detail";
  const detail = { set outerHTML(html) { detailWrites += 1; detailHtml = html; } };
  const page = { toastHtml: "", insertAdjacentHTML(_where, html) { this.toastHtml = html; } };
  const remove = createButton();
  const validate = createButton();
  const host = createHost({
    ".projects-page": page,
    ".project-current, .project-no-selection": detail,
    ".project-current": nextDetail,
    ".project-recent-list": list,
    "[data-workspace-history-row-path]": rows,
    "[data-recent-index]": rows.map(row => row.button),
    "[data-project-validation-path]": rows.map(row => row.error),
    "#validate-history-button": validate,
    "#delete-failed-history-button": remove,
  });
  host.innerHTML = "Mounted project page";
  const initial = createImporterScrollState({ inFlight: false, importRunId: null, status: "", summary: "",
    historyValidatedPaths: ["D:/old"], historyValidation: { "D:/old": { ok: false, message: "Previous check" } },
  });
  initial.session = { workspacePath: "D:/old", projectId: 1, projectName: "Old" };
  initial.initializer.editProjectNameInput = "Unsaved draft";
  const store = createStore(initial);
  const setState = store.setState;
  store.setState = patch => {
    if (patch.session && patch.session.workspacePath !== store.getState().session.workspacePath) {
      history = history.map(record => record.path === patch.session.workspacePath
        ? { ...record, projectName: patch.session.projectName, lastUsedAt: 3 }
        : record);
    }
    setState(patch);
  };
  try {
    globalThis.document = { querySelector: () => null };
    globalThis.window = {
      localStorage: { getItem: () => JSON.stringify(history) },
      dispatchEvent: event => events.push(event.type),
      setTimeout: () => 1, clearTimeout() {},
      __TAURI__: { core: { invoke: async (command, { workspaceRoot }) => {
        assert.equal(command, "open_workspace");
        calls.push(workspaceRoot);
        if (workspaceRoot === "D:/old") throw new Error("Cannot open old project");
        started.resolve();
        return opened.promise;
      } } },
    };
    bindImporterPage(host, store);
    await rows[0].button.click();
    assert.deepEqual(calls, []);
    assert.equal(store.getState().initializer.editProjectNameInput, "Unsaved draft");

    const pending = rows[1].button.click();
    await started.promise;
    await rows[0].button.click();
    assert.deepEqual(calls, ["D:/new"]);
    assert.equal(rows[1].button["aria-busy"], "true");
    assert.equal(validate.disabled, false);
    assert.equal(detailWrites, 0);
    assert.equal(host.innerHTML, "Mounted project page");
    opened.resolve({ existingProjects: [{ projectId: 2, projectName: "New", autoPipelineDone: true }], references: [], datasets: [] });
    await pending;
    assert.equal(store.getState().session.workspacePath, "D:/new");
    assert.equal(detailWrites, 1);
    assert.match(detailHtml, /<h2>New<\/h2>/);
    assert.equal(list.children[0], rows[0]);
    assert.equal(list.children[1], rows[1]);
    assert.equal(rows[0].button["aria-current"], "false");
    assert.equal(rows[1].button["aria-current"], "true");
    assert.equal(rows[1].button.disabled, false);
    assert.equal(remove.hidden, false);
    assert.deepEqual(events, []);

    await rows[0].button.click();
    assert.equal(store.getState().session.workspacePath, "D:/new");
    assert.equal(detailWrites, 1);
    assert.equal(host.innerHTML, "Mounted project page");
    assert.match(page.toastHtml, /Cannot open old project/);
    assert.equal(remove.hidden, true);
    await enter.click();
    assert.equal(store.getState().activeRoute, "assembly");
  } finally {
    globalThis.window = previousWindow;
    globalThis.document = previousDocument;
  }
});

test("importer hides bulk delete when validation has no failed projects", () => {
  const previousWindow = globalThis.window;
  try {
    globalThis.window = {
      localStorage: {
        getItem() {
          return JSON.stringify([{ path: "D:/ws-valid", lastUsedAt: 1 }]);
        },
      },
    };
    const state = createImporterScrollState({
      historyValidation: {
        "D:/ws-valid": { ok: true, message: "" },
      },
      inFlight: false,
      importRunId: null,
      status: "",
      summary: "",
    });

    const html = renderImporterPage(state);
    assert.match(html, /id="delete-failed-history-button"[^>]*disabled[^>]*hidden/);
    assert.doesNotMatch(html, /项目库操作|一键删除失败记录/);
  } finally {
    globalThis.window = previousWindow;
  }
});

test("importer renders concise failed import feedback while keeping open-workspace option visible", () => {
  const previousWindow = globalThis.window;
  try {
    globalThis.window = {
      localStorage: {
        getItem() {
          return null;
        },
      },
    };
    const html = renderImporterPage({
      locale: "zh",
      session: {
        workspacePath: "",
        projectName: "",
        projectId: null,
      },
      importer: {
        zipPath: "D:/Desktop/bad.no_fasta.zip",
        workspaceRoot: "D:/Desktop/test2",
        extractedPath: "",
        openWorkspacePath: "",
        historyValidation: {},
        deleteConfirmOpen: false,
        deleteWithFiles: false,
        deleteTargets: [],
        inFlight: false,
        status: "导入失败",
        stages: ["validate_input", "extract_bundle"],
        summary: "导入失败：failed to resolve source_seq for locator gpm:contig_6792",
      },
      initializer: {
        references: [],
        datasets: [],
        existingProjects: [],
      },
    });

    assert.match(html, /data-importer-status-toast="1"/);
    assert.match(html, /data-importer-status-banner="1" role="alert"/);
    assert.match(html, /导入失败：failed to resolve source_seq for locator gpm:contig_6792/);
    assert.match(html, />打开</);
    assert.doesNotMatch(html, /modal-overlay import-progress-overlay/);
  } finally {
    globalThis.window = previousWindow;
  }
});

test("importer does not render loaded-project add-package actions", () => {
  const html = renderImporterPage({
    locale: "en",
    session: {
      workspacePath: "/tmp/workspace",
      projectName: "",
      projectId: null,
    },
    importer: {
      zipPath: "",
      workspaceRoot: "/tmp/workspace",
      extractedPath: "",
      openWorkspacePath: "/tmp/workspace",
      historyValidation: {},
      deleteConfirmOpen: false,
      deleteWithFiles: false,
      deleteTargets: [],
      inFlight: false,
      status: "",
      stages: [],
      summary: "",
    },
    initializer: {
      existingProjects: [
        {
          projectId: 42,
          projectName: "draft-assembly",
          createdAt: "2026-05-15T01:02:03Z",
        },
      ],
    },
  });

  assert.doesNotMatch(html, /draft-assembly/);
  assert.doesNotMatch(html, /data-import-add-package-project-id="42"/);
  assert.doesNotMatch(html, /<h4>Loaded Assemblies<\/h4>/);
});

test("importer workspace history row imports add packages without expanding the compact project card", async () => {
  const previousDocument = globalThis.document;
  const previousWindow = globalThis.window;
  const previousSetTimeout = globalThis.setTimeout;
  const previousClearTimeout = globalThis.clearTimeout;
  try {
    globalThis.document = {
      querySelector() {
        return null;
      },
    };
    globalThis.window = {
      __TAURI__: { core: {} },
      dispatchEvent() {},
      localStorage: {
        getItem() {
          return JSON.stringify([{ path: "D:/ws", lastUsedAt: 1770000000000 }]);
        },
        setItem() {},
      },
    };
    globalThis.setTimeout = (callback, delay) => ({ callback, delay, cancelled: false });
    globalThis.clearTimeout = (timer) => {
      if (timer) {
        timer.cancelled = true;
      }
    };
    let importPayload = null;
    const importDatasetNames = ["new_ds", "new_ds2"];
    let importCallIndex = 0;
    globalThis.window.__TAURI__.core.invoke = async (command, args) => {
      if (command === "pick_zip_file_path") return "D:/packages/add_new_ds.zip";
      assert.equal(command, "import_add_dataset_package");
      importPayload = { workspaceRoot: args.workspaceRoot, zipPath: args.zipPath };
      const importedDatasetName = importDatasetNames[importCallIndex] || "new_ds";
      importCallIndex += 1;
      return {
        workspaceRoot: "D:/ws",
        packageMetadata: {
          packageMode: "fast",
          sequenceLayout: "partitioned",
          preassignedChr: true,
          chrAssignmentMinCoveragePercent: 60,
          selfAlignmentScope: "chr_partition",
          crossAlignmentScope: "chr_partition",
        },
        references: [{ referenceGenomeId: 1, name: "Ref" }],
        datasets: [
          { datasetId: 11, name: "primary", label: "primary", contigCount: 1, totalLengthBp: 4 },
          { datasetId: 22, name: "old_ds", label: "old_ds", contigCount: 1, totalLengthBp: 4 },
          { datasetId: 33, name: importedDatasetName, label: importedDatasetName, contigCount: 1, totalLengthBp: 4 },
        ],
        existingProjects: [
          {
            projectId: 7,
            projectName: "Project A",
            referenceGenomeId: 1,
            primaryDatasetId: 11,
            supportDatasetIds: [22],
            createdAt: "2026-05-25T01:02:03Z",
          },
        ],
        datasetId: 33,
        datasetName: importedDatasetName,
        stages: ["validate_input", "complete"],
        message: "done",
      };
    };

    const recentButton = createButton();
    recentButton.dataset.recentPath = "D:/ws";
    const importAddPackageButton = createButton();
    importAddPackageButton.dataset.workspaceImportAddPackagePath = "D:/ws";
    const host = createHost({
      "[data-recent-index]": [recentButton],
      "[data-workspace-import-add-package-path]": importAddPackageButton,
      "[data-workspace-history-context-menu='1']": createButton(),
    });
    const store = createStore({
      activeRoute: "importer",
      locale: "en",
      session: {
        workspacePath: "D:/ws",
        projectName: "",
        projectId: null,
      },
      importer: {
        zipPath: "",
        workspaceRoot: "",
        extractedPath: "",
        openWorkspacePath: "D:/ws",
        historyValidation: {},
        deleteConfirmOpen: false,
        deleteWithFiles: false,
        deleteTargets: [],
        inFlight: false,
        status: "",
        stages: [],
        summary: "",
      },
      initializer: {
        packageMetadata: null,
        references: [],
        datasets: [
          { datasetId: 11, name: "primary", label: "primary", contigCount: 1, totalLengthBp: 4 },
          { datasetId: 22, name: "old_ds", label: "old_ds", contigCount: 1, totalLengthBp: 4 },
        ],
        existingProjects: [
          {
            projectId: 7,
            projectName: "Project A",
            referenceGenomeId: 1,
            primaryDatasetId: 11,
            supportDatasetIds: [22],
          },
        ],
      },
    });

    bindImporterPage(host, store);
    recentButton.contextmenu({ clientX: 12, clientY: 24 });
    assert.match(renderImporterPage(store.getState()), /data-workspace-history-context-menu="1"/);
    assert.match(renderImporterPage(store.getState()), /Import Add Package/);

    bindImporterPage(host, store);
    await importAddPackageButton.click();

    assert.deepEqual(importPayload, {
      workspaceRoot: "D:/ws",
      zipPath: "D:/packages/add_new_ds.zip",
    });
    assert.deepEqual(store.getState().initializer.existingProjects[0].supportDatasetIds, [22]);
    assert.equal(store.getState().initializer.datasets.some((dataset) => dataset.name === "new_ds"), true);
    assert.deepEqual(store.getState().importer.addPackageHintsByWorkspacePath["D:/ws"], ["new_ds"]);
    assert.doesNotMatch(renderImporterPage(store.getState()), /class="add-package-hint"/);

    await importAddPackageButton.click();

    assert.equal(store.getState().initializer.datasets.some((dataset) => dataset.name === "new_ds2"), true);
    assert.deepEqual(store.getState().importer.addPackageHintsByWorkspacePath["D:/ws"], ["new_ds", "new_ds2"]);
    assert.doesNotMatch(renderImporterPage(store.getState()), /class="add-package-hint"/);

    store.setState({ locale: "zh" });
    assert.doesNotMatch(renderImporterPage(store.getState()), /class="add-package-hint"/);
  } finally {
    globalThis.document = previousDocument;
    globalThis.window = previousWindow;
    globalThis.setTimeout = previousSetTimeout;
    globalThis.clearTimeout = previousClearTimeout;
  }
});

test("importer workspace history context menu stays open on pointerleave and closes on outside pointerdown or action click", async () => {
  const previousDocument = globalThis.document;
  const previousWindow = globalThis.window;
  try {
    const docListeners = new Map();
    globalThis.document = {
      querySelector() {
        return null;
      },
      addEventListener(type, fn) {
        docListeners.set(type, [...(docListeners.get(type) || []), fn]);
      },
      removeEventListener(type, fn) {
        docListeners.set(type, (docListeners.get(type) || []).filter(item => item !== fn));
      },
    };
    globalThis.window = {
      __TAURI__: null,
      prompt() {
        return "";
      },
      dispatchEvent() {},
      addEventListener() {},
      removeEventListener() {},
      localStorage: {
        getItem() {
          return JSON.stringify([{ path: "D:/ws", lastUsedAt: 1770000000000 }]);
        },
        setItem() {},
      },
    };

    const recentButton = createButton();
    recentButton.dataset.recentPath = "D:/ws";
    const historyRow = createButton();
    historyRow.dataset.workspaceHistoryRowPath = "D:/ws";
    const menu = createButton();
    menu.dataset.workspaceHistoryContextMenuPath = "D:/ws";
    menu.contains = node => node === menu;
    const importAddPackageButton = createButton();
    importAddPackageButton.dataset.workspaceImportAddPackagePath = "D:/ws";
    const host = createHost({
      "[data-recent-index]": [recentButton],
      "[data-workspace-history-row-path]": [historyRow],
      "[data-workspace-history-context-menu='1']": menu,
      "[data-workspace-import-add-package-path]": importAddPackageButton,
    });
    const store = createStore({
      activeRoute: "importer",
      locale: "en",
      session: {
        workspacePath: "D:/ws",
        projectName: "",
        projectId: null,
      },
      importer: {
        zipPath: "",
        workspaceRoot: "",
        extractedPath: "",
        openWorkspacePath: "D:/ws",
        historyValidation: {},
        deleteConfirmOpen: false,
        deleteWithFiles: false,
        deleteTargets: [],
        inFlight: false,
        status: "",
        stages: [],
        summary: "",
      },
      initializer: {
        packageMetadata: null,
        references: [],
        datasets: [],
        existingProjects: [],
      },
    });

    bindImporterPage(host, store);
    recentButton.contextmenu({ clientX: 12, clientY: 24 });
    bindImporterPage(host, store);
    historyRow.pointerleave();
    assert.equal(store.getState().importer.workspaceContextMenu.open, true);

    for (const listener of docListeners.get("pointerdown") || []) listener({ target: { closest: () => null } });
    assert.equal(store.getState().importer.workspaceContextMenu, null);

    recentButton.contextmenu({ clientX: 12, clientY: 24 });
    bindImporterPage(host, store);
    assert.equal(store.getState().importer.workspaceContextMenu.open, true);

    await importAddPackageButton.click();
    assert.equal(store.getState().importer.workspaceContextMenu, null);
  } finally {
    globalThis.document = previousDocument;
    globalThis.window = previousWindow;
  }
});

test("importer add-package hint keeps added black and dataset names bold", () => {
  const css = readStylesheetTree(
    new URL("../../../styles/components.css", import.meta.url),
    "utf8",
  );

  assert.match(
    css,
    /\.list-item-button\s+\.add-package-hint\s*\{[^}]*color:\s*var\(--theme-green-ink,\s*#2c6b2f\);[^}]*font-weight:\s*700;/,
  );
  assert.match(
    css,
    /\.list-item-button\s+\.add-package-hint\s+strong\s*\{[^}]*color:\s*var\(--theme-ink,\s*#111111\);[^}]*font-weight:\s*700;/,
  );
});

test("importer feedback renders as a fixed toast instead of an inline banner", () => {
  const css = readStylesheetTree(
    new URL("../../../styles/components.css", import.meta.url),
    "utf8",
  );

  assert.match(
    css,
    /\.importer-status-toast-wrap\s*\{[^}]*position:\s*fixed;[^}]*top:\s*72px;[^}]*right:\s*24px;/,
  );
  assert.match(
    css,
    /\.importer-status-toast\s*\{[^}]*box-shadow:\s*0 4px 16px rgba\(0, 0, 0, 0\.12\);/,
  );
  assert.doesNotMatch(css, /\.importer-status-banner\s*\{/);
});

test("importer feedback toast dismisses after one second", () => {
  const timers = [];
  const dismissed = [];
  const coordinator = __testCreateImporterStatusToastDismissCoordinator({
    setTimeoutFn(callback, delay) {
      const timer = { callback, delay, cancelled: false };
      timers.push(timer);
      return timer;
    },
    clearTimeoutFn(timer) {
      if (timer) {
        timer.cancelled = true;
      }
    },
    onDismiss() {
      dismissed.push(true);
    },
  });

  coordinator.onFeedbackChange("Incomplete parameters\u0000Fill in both paths.");
  coordinator.onFeedbackChange("Incomplete parameters\u0000Fill in both paths.");
  assert.equal(timers.length, 1);
  assert.equal(timers[0].delay, 1000);
  timers[0].callback();
  assert.deepEqual(dismissed, [true]);
});

test("a new import starts with an independent form and retains failed history", () => {
  const previousWindow = globalThis.window;
  const previousDocument = globalThis.document;
  try {
    globalThis.window = { localStorage: { getItem: () => JSON.stringify([{ path: "D:/failed" }]) } };
    globalThis.document = { querySelector: () => null };
    const start = createButton();
    const host = createHost({ "#project-import-button": start });
    const state = createImporterScrollState({
      inFlight: false, importRunId: null, importSource: "extracted",
      zipPath: "D:/old.zip", extractedPath: "D:/failed", workspaceRoot: "D:/failed",
      projectNameInput: "Failed project", projectError: "Directory is not empty",
      pendingProjectPath: "D:/failed", requireNewWorkspace: true,
      historyValidation: { "D:/failed": { ok: false, message: "Missing project.sqlite" } },
      historyValidatedPaths: ["D:/failed"],
    });
    state.session = { workspacePath: "D:/current", projectId: 1, projectName: "Current" };
    const store = createStore(state);
    bindImporterPage(host, store);
    start.click();
    const importer = store.getState().importer;
    assert.equal(importer.importDialogOpen, true);
    assert.equal(importer.importSource, "zip");
    for (const field of ["zipPath", "extractedPath", "workspaceRoot", "projectNameInput", "projectError", "pendingProjectPath"]) {
      assert.equal(importer[field], "", field);
    }
    assert.equal(importer.requireNewWorkspace, false);
    assert.equal(store.getState().session, state.session);
    assert.equal(store.getState().initializer, state.initializer);
    assert.equal(importer.historyValidation, state.importer.historyValidation);
    assert.deepEqual(importer.historyValidatedPaths, ["D:/failed"]);
    assert.match(host.innerHTML, /id="import-zip-start-button"[^>]*disabled/);
  } finally {
    globalThis.window = previousWindow;
    globalThis.document = previousDocument;
  }
});

for (const source of ["zip", "extracted"]) {
  test(`${source} import succeeds after an import failure without deleting failed history`, async () => {
    const previousWindow = globalThis.window;
    const previousDocument = globalThis.document;
    const calls = [];
    let snapshot = null;
    let store;
    const failedValidation = { "D:/failed": { ok: false, message: "Missing project.sqlite" } };
    try {
      globalThis.document = { querySelector: () => null };
      globalThis.window = {
        localStorage: { getItem: () => JSON.stringify([{ path: "D:/failed" }]) },
        dispatchEvent() {}, setTimeout: () => 1, clearTimeout() {},
        __TAURI__: { core: { invoke: async (command, args) => {
          calls.push({ command, args });
          if (command === `import_${source}`) {
            const path = source === "zip" ? args.workspaceRoot : args.extractedPath;
            if (path === "D:/failed") throw new Error("workspace root already exists and is not empty");
            assert.equal(path, "D:/new");
            return { workspaceRoot: "D:/new", message: "Imported" };
          }
          if (command === "get_project_preview_cache") return {
            available: true, trackingVersion: 3, identity: "imported-db", revision: 0,
            memoryValid: args.expectedIdentity === "imported-db" && args.sinceRevision === 0,
            valid: Boolean(snapshot), snapshot, dirtyChrNames: ["*"],
          };
          if (command === "put_project_preview_cache") {
            assert.equal(store.getState().importer.inFlight, true, "import must wait for persistence");
            assert.equal(store.getState().importer.importPreparingPreview, true);
            assert.match(store.getState().importer.stages.at(-1), /正在构建组装预览（1\/1）：New/);
            assert.notEqual(store.getState().importer.status, "导入完成");
            snapshot = args.request.payload;
            return { stored: true };
          }
          if (command === "list_project_chromosomes") return { items: [{ chrName: "Chr1", chrLength: 1000 }] };
          if (command === "get_project_overview_sources") return {projectId:args.projectId,chromosomes:[],ctgs:[],primaryCtgIds:[],phasedChrTracksByChr:{}};
          if (command === "list_chr_view_ctgs") return { items: [] };
          if (command === "get_project_assembly_view_state" || command === "get_grt_project_view") return {};
          assert.equal(command, "open_workspace");
          assert.equal(args.workspaceRoot, "D:/new");
          return { workspaceRoot: "D:/new", references: [], datasets: [],
            existingProjects: [{ projectId: 2, projectName: "New", autoPipelineDone: true }] };
        } } },
      };
      const importButton = createButton();
      const newButton = Object.assign(createButton(), { focus() {} });
      const closeButton = createButton();
      const host = createHost({
        [`#import-${source}-start-button`]: importButton,
        "#project-import-button": newButton,
        "[data-project-import-close]": closeButton,
      });
      const state = createImporterScrollState({
        inFlight: false, importRunId: null, importDialogOpen: true, importSource: source,
        zipPath: "D:/failed.zip", workspaceRoot: "D:/failed", extractedPath: "D:/failed",
        projectNameInput: "Old", historyValidation: failedValidation, historyValidatedPaths: ["D:/failed"],
      });
      store = createStore(state);
      bindImporterPage(host, store);
      await importButton.click();
      assert.equal(store.getState().importer.inFlight, false);
      assert.equal(store.getState().importer.importDialogOpen, true);
      assert.match(store.getState().importer.projectError, /already exists/);
      assert.equal(store.getState().importer.workspaceRoot, "D:/failed");
      assert.equal(store.getState().importer.extractedPath, "D:/failed");
      assert.equal(store.getState().importer.projectNameInput, "Old");
      closeButton.click();
      newButton.click();
      assert.equal(store.getState().importer.workspaceRoot, "");
      assert.equal(store.getState().importer.extractedPath, "");
      store.setState({ importer: { ...store.getState().importer, importSource: source,
        zipPath: "D:/new.zip", workspaceRoot: "D:/new", extractedPath: "D:/new" } });
      await importButton.click();
      assert.deepEqual(calls.map(call => call.command), [`import_${source}`, `import_${source}`, "open_workspace",
        "get_project_preview_cache", "list_project_chromosomes", "list_chr_view_ctgs", "get_project_assembly_view_state",
        "get_grt_project_view", "get_project_preview_cache", "put_project_preview_cache", "get_project_preview_cache",
        "get_project_overview_sources", "get_project_preview_cache"]);
      assert.equal(store.getState().projectPreview.loaded, true);
      assert.equal(previewStateIsApplicable(store.getState()), true);
      assert.equal(snapshot.cards.length, 1);
      assert.match(store.getState().importer.stages.at(-3), /^组装预览构建完成：New（[0-9.]+ 秒）$/);
      assert.match(store.getState().importer.stages.at(-2), /^总览数据准备完成：New（[0-9.]+ 秒）$/);
      assert.equal(store.getState().importer.stages.at(-1), "导入完成");
      assert.equal(store.getState().session.workspacePath, "D:/new");
      assert.equal(store.getState().session.projectId, 2);
      assert.equal(store.getState().importer.inFlight, false);
      assert.equal(store.getState().importer.importDialogOpen, false);
      assert.equal(store.getState().importer.projectError, "");
      assert.deepEqual(store.getState().importer.historyValidation, failedValidation);
      assert.deepEqual(store.getState().importer.historyValidatedPaths, ["D:/failed"]);
      const callsAfterImport = calls.length;
      store.setState({ activeRoute: "projectPreview" });
      assert.equal(await loadProjectPreviewData(host, store), true);
      assert.equal(store.getState().projectPreview.cacheSource, "memory");
      assert.deepEqual(calls.slice(callsAfterImport).map(call => call.command), ["get_project_preview_cache"]);

    } finally {
      globalThis.window = previousWindow;
      globalThis.document = previousDocument;
    }
  });
}

test("importer english missing-parameter feedback stays translated after binding", async () => {
  const previousDocument = globalThis.document;
  const previousSetTimeout = globalThis.setTimeout;
  const previousClearTimeout = globalThis.clearTimeout;
  try {
    globalThis.document = {
      querySelector() {
        return null;
      },
    };
    const timers = [];
    globalThis.setTimeout = (callback, delay) => {
      const timer = { callback, delay, cancelled: false };
      timers.push(timer);
      return timer;
    };
    globalThis.clearTimeout = (timer) => {
      if (timer) {
        timer.cancelled = true;
      }
    };
    const importZipStartButton = createButton();
    const host = createHost({
      "#import-zip-start-button": importZipStartButton,
    });
    const store = createStore({
      activeRoute: "importer",
      locale: "en",
      session: {
        workspacePath: "",
        projectName: "",
        projectId: null,
      },
      importer: {
        zipPath: "",
        workspaceRoot: "",
        extractedPath: "",
        openWorkspacePath: "",
        historyValidation: {},
        deleteConfirmOpen: false,
        deleteWithFiles: false,
        deleteTargets: [],
        inFlight: false,
        status: "",
        stages: [],
        summary: "",
      },
      initializer: {
        references: [],
        datasets: [],
        existingProjects: [],
      },
    });

    bindImporterPage(host, store);
    await importZipStartButton.click();

    const nextImporter = store.getState().importer;
    assert.equal(nextImporter.status, "Incomplete parameters");
    assert.equal(nextImporter.summary, "Fill in both the archive path and assembly directory.");
    assert.equal(timers.at(-1)?.delay, 1000);
    timers.at(-1).callback();
    assert.equal(store.getState().importer.status, "");
    assert.equal(store.getState().importer.summary, "");
  } finally {
    globalThis.document = previousDocument;
    globalThis.setTimeout = previousSetTimeout;
    globalThis.clearTimeout = previousClearTimeout;
  }
});

test("opening an existing workspace stays on the unified projects page", async () => {
  const previousDocument = globalThis.document;
  const previousWindow = globalThis.window;
  try {
    globalThis.document = {
      querySelector() {
        return null;
      },
    };
    globalThis.window = {
      __TAURI__: null,
      dispatchEvent() {},
      localStorage: {
        getItem() {
          return null;
        },
        setItem() {},
        removeItem() {},
      },
    };

    const openWorkspaceButton = createButton();
    const host = createHost({
      "#open-workspace-button": openWorkspaceButton,
    });
    const store = createStore({
      activeRoute: "importer",
      locale: "zh",
      session: {
        workspacePath: "",
        projectName: "",
        projectId: null,
      },
      importer: {
        zipPath: "",
        workspaceRoot: "",
        extractedPath: "",
        openWorkspacePath: "/tmp/ws",
        historyValidation: {},
        deleteConfirmOpen: false,
        deleteWithFiles: false,
        deleteTargets: [],
        inFlight: false,
        status: "",
        stages: [],
        summary: "",
      },
      initializer: {
        references: [],
        datasets: [],
        existingProjects: [],
        selectedReferenceId: "",
        selectedPrimaryDatasetId: "",
        selectedSupportDatasetIds: [],
        projectNameInput: "",
        createModalOpen: false,
        autoPipelineModalOpen: false,
        autoPipelineRunning: false,
        autoPipelineCanClose: true,
        autoPipelineSteps: [],
        autoPipelineRunId: null,
        autoPipelineCancelRequested: false,
        creating: false,
        updating: false,
        editProjectId: null,
        editProjectNameInput: "",
        editReferenceId: "",
        editPrimaryDatasetId: "",
        editSupportDatasetIds: [],
        editChrAssignmentMinCoveragePercentInput: "60",
        summary: "",
      },
      assembly: {
        loading: false,
        bootstrapping: false,
        summary: "",
        activeTab: "assembly",
        chromosomes: [],
        chrPickerOpen: false,
        selectedChrName: "",
        chrCtgs: [],
        refTrackMembers: [],
        deletedCtgs: [],
        selectedDeletedCtgRecordIds: [],
        selectedCtgId: null,
        ctgDetail: null,
        editCandidates: {
          moveTargetCtgs: [],
          addSeqCandidates: [],
        },
        trackView: {},
        subviewTrackView: {},
        selectedMemberSeqId: null,
        actionStatus: "",
        actionError: "",
        junctionLoading: false,
        junctionStatus: "",
        junctionError: "",
        junctionReport: null,
        supportDatasetId: null,
        supportChrCtgs: [],
        supportMirroredCtgs: [],
        finalPathByChr: {},
        finalPathViewMode: "graph",
        finalPathTrackView: {},
        trackSelectedCtgIds: [],
        hiddenPrimaryCtgIds: [],
        trackDragOffsets: [],
        subviewTrackDragOffsets: [],
        trackScrollState: {},
        subviewTrackScrollState: {},
        finalPathTrackScrollState: {},
        subview: {
          mode: "2-contig",
          selectedAContigId: null,
          selectedARole: "",
          selectedBContigId: null,
          selectedBRole: "",
          message: "",
          error: "",
          summary: null,
        },
        error: "",
      },
    });

    bindImporterPage(host, store);
    await openWorkspaceButton.click();

    assert.equal(store.getState().activeRoute, "importer");
    assert.match(host.innerHTML, /projects-page/);
  } finally {
    globalThis.document = previousDocument;
    globalThis.window = previousWindow;
  }
});

test("import progress modal truncates the active label and uses icon-only row statuses", () => {
  const previousWindow = globalThis.window;
  try {
    globalThis.window = {
      localStorage: {
        getItem() {
          return null;
        },
      },
    };
    const html = renderImporterPage({
      locale: "zh",
      importer: {
        zipPath: "",
        workspaceRoot: "",
        extractedPath: "",
        openWorkspacePath: "",
        historyValidation: {},
        deleteConfirmOpen: false,
        deleteWithFiles: false,
        deleteTargets: [],
        inFlight: true,
        importRunId: "import-test",
        importCancelling: false,
        status: "导入中",
        stages: [
          "validate_input：zip_path=a.zip",
          {
            label: "extract_entry：gpm_server/runs/chr_Chr06/result.paf",
            progressIndex: 131,
            progressTotal: 620,
          },
          {
            label: "index_pairwise_paf：my_hifiasm_vs_self (runs/chr_Chr06/my_hifiasm_vs_self/result.paf) (550/620)",
            progressIndex: 550,
            progressTotal: 620,
          },
        ],
        summary: zh.runtime.importZipSummary,
      },
    });

    assert.match(html, /class="modal-overlay import-progress-overlay importer-import-progress-overlay"/);
    assert.match(html, /role="dialog"/);
    assert.match(html, /aria-label="导入进度"/);
    assert.match(html, /aria-describedby="import-progress-dialog-summary"/);
    assert.match(html, /data-import-cancel="1"/);
    assert.match(html, /aria-label="终止导入"/);
    assert.doesNotMatch(html, /aria-labelledby="import-progress-dialog-title"/);
    assert.doesNotMatch(html, /importer-import-progress-header/);
    assert.doesNotMatch(html, /importer-import-progress-status-mark/);
    assert.doesNotMatch(html, /importer-import-progress-overview-head/);
    assert.doesNotMatch(html, />导入进度</);
    assert.doesNotMatch(html, /导入进行中/);
    assert.doesNotMatch(html, /当前阶段/);
    assert.doesNotMatch(html, /import-progress-actions/);
    assert.match(
      html,
      /<strong class="importer-import-progress-current-stage">index_pairwise_paf：my_hifiasm_vs_self<\/strong>/,
    );
    assert.doesNotMatch(html, /importer-import-progress-current-stage" title=/);
    assert.match(
      html,
      /<p id="import-progress-dialog-summary" class="importer-import-progress-summary" aria-live="polite">正在导入交付压缩包。<\/p>/,
    );
    assert.match(
      html,
      /class="importer-import-progress-step-icon is-done" role="img" aria-label="已完成"/,
    );
    assert.match(
      html,
      /class="importer-import-progress-step-icon is-running" role="img" aria-label="进行中"/,
    );
    assert.doesNotMatch(html, />已完成</);
    assert.doesNotMatch(html, />进行中</);
    assert.doesNotMatch(html, /importer-import-progress-step-status/);
    assert.doesNotMatch(html, /class="pipeline-done"/);
    assert.match(html, /class="pipeline-spinner"/);
    assert.doesNotMatch(html, /importer-import-progress-log-head/);
    assert.doesNotMatch(html, /importer-import-progress-log-count/);
    assert.match(html, /<details class="importer-import-progress-log"[^>]*><summary>详细过程<\/summary>/);
    assert.doesNotMatch(html, /已记录 \d+ 项/);
    assert.match(html, /validate_input：zip_path=a\.zip \(1\/621\)/);
    assert.match(html, /extract_entry：gpm_server\/runs\/chr_Chr06\/result\.paf \(132\/621\)/);
    assert.match(html, /index_pairwise_paf：my_hifiasm_vs_self \(runs\/chr_Chr06\/my_hifiasm_vs_self\/result\.paf\) \(551\/621\)/);
    assert.match(html, /class="import-progress-meter"/);
    assert.match(html, /data-progress-mode="step"/);
    assert.match(html, /aria-valuenow="551"/);
    assert.match(html, /551\/621/);
    assert.doesNotMatch(html, /导入摘要/);
  } finally {
    globalThis.window = previousWindow;
  }
});

test("pairwise progress replaces its live row and renders structured metrics", () => {
  const first = { stageCode: "index_pairwise_paf_progress", pairwise: { activeRun: "assembly_vs_self", activePath: "runs/chr_Chr02/assembly_vs_self/result.paf", currentBytes: 512, totalBytes: 1024, parsedRows: 100, writtenHits: 75, fileIndex: 2, fileTotal: 34, overallBytes: 4096, overallTotalBytes: 8192 } };
  const second = { ...first, pairwise: { ...first.pairwise, currentBytes: 1024, parsedRows: 200, writtenHits: 150 } };
  const stages = mergeImportProgressStage(mergeImportProgressStage(["start"], first), second);
  assert.equal(stages.length, 2);
  assert.equal(stages[1].pairwise.writtenHits, 150);
  const html = renderImporterPage({ locale: "en", importer: { ...createImporterScrollState().importer, importRunId: "pairwise-live", stages, summary: "Importing" } });
  assert.match(html, /data-pairwise-progress="1"/);
  assert.match(html, /runs\/chr_Chr02\/assembly_vs_self\/result\.paf/);
  assert.match(html, /File 2\/34/);
  assert.match(html, /Overall · 50\.0%/);
  assert.match(html, /Parsed rows 200/);
  assert.match(html, /Written hits 150/);
});

test("import progress renders only the most recent 60 log entries", () => {
  const previousWindow = globalThis.window;
  try {
    globalThis.window = {
      localStorage: {
        getItem() {
          return null;
        },
      },
    };
    const stages = Array.from(
      { length: 65 },
      (_, index) => `event-${String(index + 1).padStart(2, "0")}`,
    );
    const html = renderImporterPage({
      locale: "en",
      importer: {
        ...createImporterScrollState().importer,
        importRunId: "import-log-window-test",
        stages,
        summary: "Processing",
      },
    });

    const renderedRows = html.match(
      /class="pipeline-step-row import-progress-step importer-import-progress-step/g,
    ) || [];
    assert.equal(renderedRows.length, 60);
    for (const omittedStage of stages.slice(0, 5)) {
      assert.equal(html.includes(omittedStage), false);
    }
    assert.match(html, /event-06/);
    assert.match(html, /event-65/);
    assert.doesNotMatch(html, /Events recorded:/);
  } finally {
    globalThis.window = previousWindow;
  }
});

test("import progress uses phase metadata and labels LGZ validation instead of archive-entry completion", () => {
  const previousWindow = globalThis.window;
  try {
    globalThis.window = {
      localStorage: {
        getItem() {
          return null;
        },
      },
    };
    const html = renderImporterPage({
      locale: "zh",
      importer: {
        zipPath: "",
        workspaceRoot: "",
        extractedPath: "",
        openWorkspacePath: "",
        historyValidation: {},
        deleteConfirmOpen: false,
        deleteWithFiles: false,
        deleteTargets: [],
        inFlight: true,
        importRunId: "import-phase-test",
        importCancelling: false,
        status: "导入中",
        stages: [
          {
            stageCode: "normalize_workspace_layout",
            detail: "promoted D:\\Desktop\\example1\\gpm_server into D:\\Desktop\\example1",
            label: "normalize_workspace_layout：promoted ...",
            phaseIndex: 3,
            phaseTotal: 7,
          },
          {
            stageCode: "validate_grt_contract_start",
            detail: "starting full LGZ package validation",
            label: "validate_grt_contract_start：starting full LGZ package validation",
            phaseIndex: 4,
            phaseTotal: 7,
            progressIndex: 673,
            progressTotal: 674,
          },
          {
            stageCode: "validate_grt_source_fastas",
            detail: "validating reference and dataset FASTA/FAI",
            label: "validate_grt_source_fastas：validating reference and dataset FASTA/FAI",
            phaseIndex: 4,
            phaseTotal: 7,
            progressIndex: 674,
            progressTotal: 674,
          },
        ],
        summary: "正在导入",
      },
    });

    assert.match(html, /整理组装目录/);
    assert.match(html, /校验参考基因组\/数据集 FASTA 与 FAI/);
    assert.match(html, /阶段 4\/7/);
    assert.doesNotMatch(html, /673\/674/);
    assert.doesNotMatch(html, /validate_grt_source_fastas：/);
  } finally {
    globalThis.window = previousWindow;
  }
});

test("import progress css keeps the active label on one line and uses status icons", () => {
  const css = readStylesheetTree(
    new URL("../../../styles/components.css", import.meta.url),
    "utf8",
  );

  assert.match(
    css,
    /\.importer-import-progress-dialog \.pipeline-step-row\.import-progress-step\s*\{[^}]*grid-template-columns:\s*minmax\(0,\s*1fr\)\s+auto;[^}]*border-bottom:\s*1px\s+solid\s+var\(--theme-line,\s*#edf1f5\);/,
  );
  assert.match(
    css,
    /\.importer-import-progress-dialog \.import-progress-step\s+\.pipeline-step-label\s*\{[^}]*grid-column:\s*1\s*\/\s*2;/,
  );
  assert.match(
    css,
    /\.importer-import-progress-step-icon\s*\{[^}]*grid-column:\s*2\s*\/\s*3;[^}]*display:\s*inline-grid;/,
  );
  assert.doesNotMatch(css, /\.importer-import-progress-step-status\s*\{/);
  assert.doesNotMatch(
    css,
    /\.importer-import-progress-log-(?:head|count)\s*\{/,
  );
  assert.match(css, /\.importer-import-progress-overlay\s*\{/);
  assert.match(
    css,
    /\.importer-import-progress-dialog\s*\{[^}]*width:\s*min\(900px,[^}]*max-height:\s*min\(760px,[^}]*border-radius:\s*var\(--card-radius\);/,
  );
  assert.match(
    css,
    /\.projects-page \.importer-import-progress-dialog \.import-progress-close\s*\{[^}]*position:\s*absolute;[^}]*top:\s*12px;[^}]*right:\s*12px;/,
  );
  assert.match(
    css,
    /\.importer-import-progress-overview\s*\{[^}]*padding:\s*24px\s+32px\s+18px;[^}]*background:\s*var\(--surface-panel,\s*#ffffff\);/,
  );
  assert.match(
    css,
    /\.importer-import-progress-current-stage\s*\{[^}]*overflow:\s*hidden;[^}]*text-overflow:\s*ellipsis;[^}]*white-space:\s*nowrap;/,
  );
  assert.match(
    css,
    /\.importer-import-progress-summary\s*\{[^}]*position:\s*absolute;[^}]*width:\s*1px;[^}]*clip-path:\s*inset\(50%\);/,
  );
  assert.match(
    css,
    /\.importer-import-progress-dialog \.import-progress-list\s*\{[^}]*min-height:\s*180px;[^}]*max-height:\s*min\(46vh,\s*420px\);[^}]*border:\s*0;[^}]*background:\s*transparent;/,
  );
  assert.match(
    css,
    /@media \(max-width:\s*640px\)\s*\{[\s\S]*?\.importer-import-progress-dialog\s*\{[^}]*border-radius:\s*var\(--card-radius\);/,
  );
  assert.doesNotMatch(
    css,
    /\.importer-import-progress-(?:header|title-group|status-mark|title-block|eyebrow|section-label|overview-head)/,
  );
  assert.match(css, /prefers-reduced-motion:\s*reduce/);
  assert.match(
    css,
    /\.importer-option-card\s*\{[^}]*display:\s*flex;[^}]*flex-direction:\s*column;/,
  );
  assert.match(
    css,
    /\.importer-start-button\s*\{[^}]*min-height:\s*32px;[^}]*margin-top:\s*auto;/,
  );
});

test("import progress list auto-scrolls to the newest entry by default", () => {
  const progressList = createScrollList({
    scrollHeight: 1200,
    clientHeight: 320,
    scrollTop: 0,
  });
  const host = createHost({
    "[data-import-progress-list='1']": progressList,
  });
  const store = createStore(createImporterScrollState());

  bindImporterPage(host, store);

  assert.equal(progressList.scrollTop, 880);
});

test("import progress list preserves manual scroll until the user returns near bottom", () => {
  const progressList = createScrollList({
    scrollHeight: 1200,
    clientHeight: 320,
    scrollTop: 0,
  });
  const host = createHost({
    "[data-import-progress-list='1']": progressList,
  });
  const store = createStore(createImporterScrollState());

  bindImporterPage(host, store);
  progressList.scrollTop = 240;
  progressList.scroll();

  assert.equal(store.getState().importer.importProgressAutoScroll, false);
  assert.equal(store.getState().importer.importProgressScrollTop, 240);

  const rerenderedList = createScrollList({
    scrollHeight: 1400,
    clientHeight: 320,
    scrollTop: 0,
  });
  bindImporterPage(createHost({
    "[data-import-progress-list='1']": rerenderedList,
  }), store);

  assert.equal(rerenderedList.scrollTop, 240);

  rerenderedList.scrollTop = 1076;
  rerenderedList.scroll();
  assert.equal(store.getState().importer.importProgressAutoScroll, true);

  const latestList = createScrollList({
    scrollHeight: 1600,
    clientHeight: 320,
    scrollTop: 0,
  });
  bindImporterPage(createHost({
    "[data-import-progress-list='1']": latestList,
  }), store);

  assert.equal(latestList.scrollTop, 1280);
});

test("import progress uses an indeterminate meter when no reliable total exists", () => {
  const previousWindow = globalThis.window;
  try {
    globalThis.window = {
      localStorage: {
        getItem() {
          return null;
        },
      },
    };
    const html = renderImporterPage({
      locale: "en",
      importer: {
        ...createImporterScrollState().importer,
        importRunId: "import-indeterminate-test",
        stages: ["Preparing import"],
        summary: "Processing",
      },
    });

    assert.match(html, /aria-label="Import Progress"/);
    assert.doesNotMatch(html, /Current stage/);
    assert.match(html, /data-progress-mode="indeterminate"/);
    assert.match(html, /aria-valuetext="Processing the import\.\.\."/);
    assert.doesNotMatch(html, /role="progressbar"[^>]*aria-valuenow=/);
    assert.doesNotMatch(html, /Events recorded:/);
  } finally {
    globalThis.window = previousWindow;
  }
});

test("import progress cancellation starts on pointerdown and closes the dialog immediately", async () => {
  const previousDocument = globalThis.document;
  const previousWindow = globalThis.window;
  const previousSetTimeout = globalThis.setTimeout;
  const previousClearTimeout = globalThis.clearTimeout;
  try {
    globalThis.document = {
      querySelector() {
        return null;
      },
    };
    const importDeferred = createDeferred();
    const cancelDeferred = createDeferred();
    const calls = [];
    globalThis.window = {
      __TAURI__: {
        core: {
          invoke(command, args) {
            calls.push({ command, args });
            if (command === "import_zip") {
              return importDeferred.promise;
            }
            if (command === "request_import_cancel") {
              return cancelDeferred.promise;
            }
            if (command === "initialize_project") return Promise.resolve({ projectId: 1, projectName: "empty", existingProjects: [{ projectId: 1, projectName: "empty", phasedAssemblyEnabled: true }] });
            if (command === "get_project_preview_cache") return Promise.resolve({
              available: true, trackingVersion: 3, identity: "preview-db", revision: 0,
              memoryValid: false, valid: false, snapshot: null, dirtyChrNames: ["*"],
            });
            if (command === "list_project_chromosomes") return Promise.resolve({ items: [] });
            if (command === "get_project_overview_sources") return Promise.resolve({projectId:args.projectId,chromosomes:[],ctgs:[],primaryCtgIds:[],phasedChrTracksByChr:{}});
            if (command === "list_chr_view_ctgs") return Promise.resolve({ items: [] });
            if (command === "get_project_assembly_view_state" || command === "get_grt_project_view") return Promise.resolve({});
            if (command === "put_project_preview_cache") return Promise.resolve({ stored: true });
            throw new Error(`unexpected command: ${command}`);
          },
        },
      },
      dispatchEvent() {},
      localStorage: {
        getItem() {
          return null;
        },
        setItem() {},
        removeItem() {},
      },
    };
    globalThis.setTimeout = () => ({ cancelled: false });
    globalThis.clearTimeout = () => {};

    const importZipStartButton = createButton();
    const cancelButton = createButton();
    const host = createHost({
      "#import-zip-start-button": importZipStartButton,
      "[data-import-cancel]": cancelButton,
      "[data-import-progress-list='1']": createScrollList(),
    });
    const store = createStore(createImporterScrollState({
      zipPath: "bundle.zip",
      workspaceRoot: "D:/empty",
      inFlight: false,
      importRunId: null,
      status: "",
      stages: [],
      summary: "",
    }));

    bindImporterPage(host, store);
    const importRun = importZipStartButton.click();
    const runId = store.getState().importer.importRunId;
    assert.equal(store.getState().importer.inFlight, true);

    const cancelRun = cancelButton.pointerdown();
    assert.equal(store.getState().importer.inFlight, true);
    assert.equal(store.getState().importer.importRunId, runId);
    assert.equal(store.getState().importer.importCancelling, true);
    assert.equal(store.getState().importer.importProgressDismissed, true);
    assert.doesNotMatch(host.innerHTML, /importer-import-progress-overlay/);

    const duplicateCancelRun = cancelButton.click();
    await duplicateCancelRun;
    assert.equal(
      calls.filter(({ command }) => command === "request_import_cancel").length,
      1,
    );

    cancelDeferred.resolve({ runId, cancelRequested: true });
    await cancelRun;
    assert.equal(store.getState().importer.importCancelling, true);
    assert.equal(store.getState().importer.importProgressDismissed, true);
    assert.doesNotMatch(host.innerHTML, /importer-import-progress-overlay/);

    importDeferred.reject(new Error("import cancelled by backend"));
    await importRun;
    assert.equal(store.getState().importer.inFlight, false);
    assert.equal(store.getState().importer.importRunId, null);
    assert.equal(store.getState().importer.importCancelling, false);
    assert.equal(store.getState().importer.importDialogOpen, false);
    assert.equal(store.getState().importer.status, zh.runtime.importCancelFinishedStatus);
    assert.equal(store.getState().importer.summary, zh.runtime.importCancelFinishedSummary);
    assert.doesNotMatch(store.getState().importer.summary, /import cancelled by backend/);
  } finally {
    globalThis.document = previousDocument;
    globalThis.window = previousWindow;
    globalThis.setTimeout = previousSetTimeout;
    globalThis.clearTimeout = previousClearTimeout;
  }
});

test("normal import success wins over a pending cancellation response", async () => {
  const previousDocument = globalThis.document;
  const previousWindow = globalThis.window;
  const previousSetTimeout = globalThis.setTimeout;
  const previousClearTimeout = globalThis.clearTimeout;
  try {
    globalThis.document = {
      querySelector() {
        return null;
      },
    };
    const importDeferred = createDeferred();
    const cancelDeferred = createDeferred();
    globalThis.window = {
      __TAURI__: {
        core: {
          invoke(command, args) {
            if (command === "import_zip") {
              return importDeferred.promise;
            }
            if (command === "request_import_cancel") {
              return cancelDeferred.promise;
            }
            if (command === "list_project_initializer_options" || command === "open_workspace") {
              return Promise.resolve({
                packageMetadata: {},
                grtRecipe: null,
                references: [{ referenceGenomeId: 1 }],
                datasets: [{ datasetId: 2 }],
                existingProjects: [],
              });
            }
            if (command === "initialize_project") return Promise.resolve({ projectId: 1, projectName: "empty", existingProjects: [{ projectId: 1, projectName: "empty", phasedAssemblyEnabled: true }] });
            if (command === "get_project_preview_cache") return Promise.resolve({
              available: true, trackingVersion: 3, identity: "preview-db", revision: 0,
              memoryValid: args.expectedIdentity === "preview-db" && args.sinceRevision === 0,
              valid: false, snapshot: null, dirtyChrNames: ["*"],
            });
            if (command === "list_project_chromosomes") return Promise.resolve({ items: [] });
            if (command === "get_project_overview_sources") return Promise.resolve({projectId:args.projectId,chromosomes:[],ctgs:[],primaryCtgIds:[],phasedChrTracksByChr:{}});
            if (command === "list_chr_view_ctgs") return Promise.resolve({ items: [] });
            if (command === "get_project_assembly_view_state" || command === "get_grt_project_view") return Promise.resolve({});
            if (command === "put_project_preview_cache") return Promise.resolve({ stored: true });
            throw new Error(`unexpected command: ${command}`);
          },
        },
      },
      dispatchEvent() {},
      localStorage: {
        getItem() {
          return null;
        },
        setItem() {},
        removeItem() {},
      },
    };
    globalThis.setTimeout = () => ({ cancelled: false });
    globalThis.clearTimeout = () => {};

    const importZipStartButton = createButton();
    const cancelButton = createButton();
    const host = createHost({
      "#import-zip-start-button": importZipStartButton,
      "[data-import-cancel]": cancelButton,
      "[data-import-progress-list='1']": createScrollList(),
    });
    const store = createStore(createImporterScrollState({
      zipPath: "bundle.zip",
      workspaceRoot: "D:/empty",
      inFlight: false,
      importRunId: null,
      status: "",
      stages: [],
      summary: "",
    }));

    bindImporterPage(host, store);
    const importRun = importZipStartButton.click();
    const runId = store.getState().importer.importRunId;
    const cancelRun = cancelButton.click();
    importDeferred.resolve({
      workspaceRoot: "D:/empty",
      message: "Import finished normally",
    });
    await importRun;

    assert.equal(store.getState().activeRoute, "importer");
    assert.equal(store.getState().importer.importRunId, null);
    assert.equal(store.getState().importer.importCancelling, false);
    assert.equal(store.getState().importer.status, zh.runtime.importDoneStatus);
    assert.equal(store.getState().importer.summary, "Import finished normally");

    cancelDeferred.reject(new Error(`late cancellation for ${runId}`));
    await cancelRun;
    assert.equal(store.getState().importer.status, zh.runtime.importDoneStatus);
    assert.equal(store.getState().importer.summary, "Import finished normally");
  } finally {
    globalThis.document = previousDocument;
    globalThis.window = previousWindow;
    globalThis.setTimeout = previousSetTimeout;
    globalThis.clearTimeout = previousClearTimeout;
  }
});

test("import cancellation request failures restore the running dialog", async () => {
  const previousDocument = globalThis.document;
  const previousWindow = globalThis.window;
  const previousSetTimeout = globalThis.setTimeout;
  const previousClearTimeout = globalThis.clearTimeout;
  try {
    globalThis.document = {
      querySelector() {
        return null;
      },
    };
    const importDeferred = createDeferred();
    const cancelDeferred = createDeferred();
    globalThis.window = {
      __TAURI__: {
        core: {
          invoke(command) {
            if (command === "import_zip") {
              return importDeferred.promise;
            }
            if (command === "request_import_cancel") {
              return cancelDeferred.promise;
            }
            throw new Error(`unexpected command: ${command}`);
          },
        },
      },
      dispatchEvent() {},
      localStorage: {
        getItem() {
          return null;
        },
        setItem() {},
        removeItem() {},
      },
    };
    globalThis.setTimeout = () => ({ cancelled: false });
    globalThis.clearTimeout = () => {};

    const importZipStartButton = createButton();
    const cancelButton = createButton();
    const host = createHost({
      "#import-zip-start-button": importZipStartButton,
      "[data-import-cancel]": cancelButton,
      "[data-import-progress-list='1']": createScrollList(),
    });
    const store = createStore(createImporterScrollState({
      zipPath: "bundle.zip",
      workspaceRoot: "D:/empty",
      inFlight: false,
      importRunId: null,
      status: "",
      stages: [],
      summary: "",
    }));

    bindImporterPage(host, store);
    const importRun = importZipStartButton.click();
    const runId = store.getState().importer.importRunId;
    const cancelRun = cancelButton.click();
    cancelDeferred.reject(new Error("cancel service unavailable"));
    await cancelRun;

    const currentImporter = store.getState().importer;
    assert.equal(currentImporter.inFlight, true);
    assert.equal(currentImporter.importRunId, runId);
    assert.equal(currentImporter.importCancelling, false);
    assert.equal(currentImporter.importProgressDismissed, false);
    assert.equal(currentImporter.summary, zh.runtime.importZipSummary);
    assert.equal(
      currentImporter.importCancelError,
      "终止请求失败：cancel service unavailable",
    );
    assert.doesNotMatch(host.innerHTML, /disabled aria-disabled="true"/);

    importDeferred.reject(new Error("stop test"));
    await importRun;
  } finally {
    globalThis.document = previousDocument;
    globalThis.window = previousWindow;
    globalThis.setTimeout = previousSetTimeout;
    globalThis.clearTimeout = previousClearTimeout;
  }
});

for (const [name, activePath, clickedPath, shouldOpen] of [
  ["literal POSIX backslash", "/data/a\\b", "/data/a/b", true],
  ["case-sensitive POSIX paths", "/data/Project", "/data/project", true],
  ["equivalent Windows separators", "D:\\Work\\Project\\", "D:/Work/Project", false],
  ["Windows case aliases resolve natively", "D:/Work/Project", "D:/work/project", true],
  ["equivalent trailing separator", "/data/Project/", "/data/Project", false],
  ["same literal POSIX backslash", "/data/a\\b", "/data/a\\b", false],
]) {
  test(`project-page record click uses shared workspace identity: ${name}`, async () => {
    const previousWindow = globalThis.window;
    const previousDocument = globalThis.document;
    const calls = [];
    const button = createButton();
    button.dataset.recentPath = clickedPath;
    const host = createHost({ "[data-recent-index]": [button] });
    // Observe the real click/open handler without replacing page DOM in this fixture.
    host.closest = () => null;
    const state = createImporterScrollState({ inFlight: false, importRunId: null });
    state.session = { workspacePath: activePath, projectId: 7, projectName: "Current" };
    const store = createStore(state);
    try {
      globalThis.document = { querySelector: () => null };
      globalThis.window = {
        localStorage: { getItem: () => JSON.stringify([{ path: activePath }, { path: clickedPath }]) },
        dispatchEvent() {}, setTimeout: () => 1, clearTimeout() {},
        __TAURI__: { core: { invoke: async (command, args) => {
          calls.push({ command, args });
          assert.equal(command, "open_workspace");
          throw new Error("test stopped after native workspace open");
        } } },
      };
      bindImporterPage(host, store);
      await button.click();
      assert.equal(calls.length, shouldOpen ? 1 : 0);
      if (shouldOpen) {
        assert.equal(calls[0].args.workspaceRoot, clickedPath);
        assert.match(store.getState().importer.summary, /test stopped after native workspace open/);
      }
      assert.equal(store.getState().session.workspacePath, activePath);
      assert.equal(store.getState().session.projectId, 7);
    } finally {
      globalThis.window = previousWindow;
      globalThis.document = previousDocument;
    }
  });
}

test("import progress meter reports streaming extraction entries while it stays phase based", () => {
  const previousWindow = globalThis.window;
  try {
    globalThis.window = {
      localStorage: {
        getItem() {
          return null;
        },
      },
    };
    const html = renderImporterPage({
      locale: "zh",
      importer: {
        zipPath: "",
        workspaceRoot: "",
        extractedPath: "",
        openWorkspacePath: "",
        historyValidation: {},
        deleteConfirmOpen: false,
        deleteWithFiles: false,
        deleteTargets: [],
        inFlight: true,
        importRunId: "import-tar",
        importCancelling: false,
        status: "导入中",
        stages: [
          {
            stageCode: "extract_native_archive",
            detail: "extractor=C:\\Windows\\System32\\tar.exe",
            phaseIndex: 2,
            phaseTotal: 7,
          },
          { stageCode: "extract_entry", detail: "gpm_server/data/a.fa", phaseIndex: 2, phaseTotal: 7 },
          { stageCode: "extract_entry", detail: "gpm_server/data/b.fa", phaseIndex: 2, phaseTotal: 7 },
          { stageCode: "extract_entry", detail: "gpm_server/data/c.fa", phaseIndex: 2, phaseTotal: 7 },
        ],
        summary: zh.runtime.importZipSummary,
      },
    });

    assert.match(html, /data-progress-mode="phase"/);
    assert.match(html, /data-progress-live="1"/);
    assert.match(html, /阶段 2\/7 · 已展开 3 个条目/);
    assert.match(html, /解压文件：gpm_server\/data\/c\.fa/);
  } finally {
    globalThis.window = previousWindow;
  }
});

// Picking an archive must use the same native inspection and destination as a drop.
async function withArchivePicker(invoke, run) {
  const previousWindow = globalThis.window;
  const previousDocument = globalThis.document;
  try {
    globalThis.document = { querySelector: () => null };
    globalThis.window = { __TAURI__: { core: { invoke } } };
    const picker = createButton();
    const parentPicker = createButton();
    const importButton = createButton();
    const store = createStore(createImporterScrollState({
      inFlight: false, importRunId: null, importDialogOpen: true,
      zipPath: "D:/old.zip", workspaceRoot: "D:/old-project", projectError: "old error",
      projectNameInput: "Old name", pendingProjectPath: "D:/old-project",
    }));
    const host = createHost({
      "#pick-zip-button": picker, "#pick-zip-workspace-button": parentPicker,
      "#import-zip-start-button": importButton,
    });
    bindImporterPage(host, store);
    await run({ picker, parentPicker, importButton, store, host });
  } finally {
    globalThis.window = previousWindow;
    globalThis.document = previousDocument;
  }
}

for (const suffix of [".zip", ".tar.gz", ".tgz"]) {
  test(`archive picker ${suffix} fills the backend's sibling timestamp directory without importing`, async () => {
    const selected = `D:/Delivery folder/sample.v2${suffix}`;
    const suggested = "D:/Delivery folder/sample.v2_20261018_103000_01";
    const calls = [];
    await withArchivePicker(async (command, args) => {
      calls.push({ command, args });
      if (command === "pick_zip_file_path") return selected;
      assert.equal(command, "inspect_project_entry");
      assert.equal(args.entryPath, selected);
      assert.match(args.timestamp, /^\d{8}_\d{6}$/);
      return { kind: "archive", path: selected, suggestedWorkspace: suggested };
    }, async ({ picker, store, host }) => {
      const session = store.getState().session;
      await picker.click();
      const importer = store.getState().importer;
      assert.equal(importer.zipPath, selected);
      assert.equal(importer.workspaceRoot, suggested);
      assert.equal(importer.requireNewWorkspace, true);
      assert.equal(importer.importSource, "zip");
      assert.equal(importer.importDialogOpen, true);
      assert.equal(importer.entryResolving, false);
      for (const key of ["projectError", "pendingProjectPath"]) assert.equal(importer[key], "");
      assert.equal(importer.projectNameInput, "sample.v2_20261018_103000_01");
      assert.equal(importer.projectNameEdited, false);
      assert.match(host.innerHTML, /id="import-project-name" value="sample.v2_20261018_103000_01"/);
      assert.equal(store.getState().session, session);
      assert.deepEqual(calls.map(call => call.command), ["pick_zip_file_path", "inspect_project_entry"]);
      assert.match(host.innerHTML, /id="zip-workspace-root-input"[^>]*value="D:\/Delivery folder\/sample.v2_20261018_103000_01"/);
      assert.doesNotMatch(host.innerHTML, /id="import-zip-start-button"[^>]*disabled/);
    });
  });
}

test("archive picker cancellation preserves both existing paths", async () => {
  await withArchivePicker(async command => {
    assert.equal(command, "pick_zip_file_path");
    return null;
  }, async ({ picker, store }) => {
    const before = store.getState().importer;
    await picker.click();
    assert.deepEqual(store.getState().importer, { ...before, entryResolving: false });
  });
});

test("archive picker errors keep the previous path pair and release the resolving guard", async () => {
  await withArchivePicker(async command => {
    if (command === "pick_zip_file_path") return "D:/bad.zip";
    assert.equal(command, "inspect_project_entry");
    throw new Error("invalid ZIP delivery archive");
  }, async ({ picker, store, host }) => {
    await picker.click();
    const importer = store.getState().importer;
    assert.equal(importer.zipPath, "D:/old.zip");
    assert.equal(importer.workspaceRoot, "D:/old-project");
    assert.equal(importer.entryResolving, false);
    assert.match(importer.projectError, /invalid ZIP delivery archive/);
    assert.match(host.innerHTML, /role="alert">invalid ZIP delivery archive/);
  });
});

test("archive picker prevents duplicate selection and import while inspection is pending", async () => {
  const pending = createDeferred();
  const inspecting = createDeferred();
  const calls = [];
  await withArchivePicker(async command => {
    calls.push(command);
    if (command === "pick_zip_file_path") return "D:/sample.zip";
    assert.equal(command, "inspect_project_entry");
    inspecting.resolve();
    return pending.promise;
  }, async ({ picker, importButton, store }) => {
    const first = picker.click();
    await inspecting.promise;
    await picker.click();
    await importButton.click();
    assert.equal(store.getState().importer.entryResolving, true);
    assert.deepEqual(calls, ["pick_zip_file_path", "inspect_project_entry"]);
    pending.resolve({ kind: "archive", path: "D:/sample.zip", suggestedWorkspace: "D:/sample_20261018_103000" });
    await first;
    assert.equal(store.getState().importer.entryResolving, false);
  });
});

test("picked archive keeps its generated leaf when choosing a parent and refreshes it on reselection", async () => {
  let selected = "D:/first.zip";
  await withArchivePicker(async command => {
    if (command === "pick_zip_file_path") return selected;
    if (command === "pick_directory_path") return "E:/Custom parent";
    assert.equal(command, "inspect_project_entry");
    return { kind: "archive", path: selected, suggestedWorkspace: selected.replace(".zip", "_20261018_103000") };
  }, async ({ picker, parentPicker, store }) => {
    await picker.click();
    await parentPicker.click();
    assert.equal(store.getState().importer.workspaceRoot, "E:/Custom parent/first_20261018_103000");
    assert.equal(store.getState().importer.requireNewWorkspace, true);
    selected = "D:/second.zip";
    await picker.click();
    assert.equal(store.getState().importer.workspaceRoot, "D:/second_20261018_103000");
    assert.equal(store.getState().importer.zipPath, selected);
  });
});

for (const source of ["zip", "extracted"]) {
  test(`${source} import name is prefilled and editable without replacing the form`, () => {
    const previousWindow = globalThis.window;
    const previousDocument = globalThis.document;
    try {
      globalThis.window = {};
      globalThis.document = { querySelector: () => null };
      const name = createButton();
      const directory = createButton();
      const store = createStore(createImporterScrollState({
        inFlight: false, importRunId: null, importDialogOpen: true, importSource: source,
        workspaceRoot: "D:/sample_20261018_103000", extractedPath: "D:/sample/gpm_server",
        projectNameInput: "", projectNameEdited: false,
      }));
      const host = createHost({
        "#import-project-name": name,
        [source === "zip" ? "#zip-workspace-root-input" : "#extracted-path-input"]: directory,
      });
      bindImporterPage(host, store);
      const initial = source === "zip" ? "sample_20261018_103000" : "sample";
      assert.equal(name.value, initial);
      assert.equal(store.getState().importer.projectNameInput, initial);
      assert.match(renderImporterPage(store.getState()), new RegExp(`id="import-project-name" value="${initial}"`));
      const originalHtml = host.innerHTML;
      directory.input("D:/next-project");
      assert.equal(name.value, "next-project");
      assert.equal(store.getState().importer.projectNameInput, "next-project");
      assert.equal(host.innerHTML, originalHtml);
      name.input("next-project-edited");
      assert.equal(store.getState().importer.projectNameEdited, true);
      directory.input("D:/another-directory");
      assert.equal(name.value, "next-project-edited");
      assert.equal(store.getState().importer.projectNameInput, "next-project-edited");
      assert.match(renderImporterPage(store.getState()), /id="import-project-name" value="next-project-edited"/);
      name.input("");
      bindImporterPage(host, store);
      assert.equal(name.value, "");
      assert.equal(store.getState().importer.projectNameInput, "");
      assert.match(renderImporterPage(store.getState()), /id="import-project-name" value=""/);
    } finally {
      globalThis.window = previousWindow;
      globalThis.document = previousDocument;
    }
  });
}


function withEditableImportDialog(source, run) {
  const previousWindow = globalThis.window;
  const previousDocument = globalThis.document;
  try {
    globalThis.window = {};
    globalThis.document = { querySelector: () => null };
    const name = createButton();
    const overlay = createButton();
    const dialog = createButton();
    const cancel = createButton();
    const submit = createButton();
    dialog.querySelector = () => submit;
    dialog.querySelectorAll = () => [name, cancel, submit];
    const directory = createButton();
    directory.value = "D:/sample";
    const archive = createButton();
    archive.value = "D:/sample.zip";
    const store = createStore(createImporterScrollState({
      inFlight: false, importRunId: null, importDialogOpen: true, importSource: source,
      zipPath: "D:/sample.zip", workspaceRoot: directory.value, extractedPath: directory.value,
      projectNameInput: "sample", projectNameEdited: false,
    }));
    const host = createHost({
      "#import-project-name": name,
      "#zip-path-input": archive,
      "#zip-workspace-root-input": directory,
      "#extracted-path-input": directory,
      ".project-import-dialog": dialog,
      "[data-project-import-overlay]": overlay,
      "[data-project-import-close]": cancel,
    });
    host.innerHTML = renderImporterPage(store.getState());
    bindImporterPage(host, store);
    const originalHtml = host.innerHTML;
    const edit = value => {
      name.input(value);
      dialog.emit("input", { target: name });
    };
    const assertStillEditing = () => {
      assert.equal(store.getState().importer.importDialogOpen, true);
      assert.equal(store.getState().importer.inFlight, false);
      assert.equal(store.getState().importer.projectNameInput, name.value);
      assert.equal(host.innerHTML, originalHtml, "editing must not replace the form");
    };
    const pointer = (type, target, extra = {}) => overlay.emit(type, {
      target, pointerId: 1, button: 0, isPrimary: true, ...extra,
    });
    run({ name, overlay, dialog, cancel, store, host, edit, assertStillEditing, pointer });
  } finally {
    globalThis.window = previousWindow;
    globalThis.document = previousDocument;
  }
}

for (const source of ["zip", "extracted"]) {
  test(`${source} import stays open when selecting a project name ends on the backdrop`, () => {
    withEditableImportDialog(source, ({ name, overlay, edit, assertStillEditing, pointer }) => {
      for (const value of ["sample-edited", "项目名称", ""]) {
        edit(value);
        pointer("pointerdown", name);
        pointer("pointerup", overlay);
        // A drag crossing the dialog boundary can click their common ancestor.
        overlay.emit("click");
        assertStillEditing();
      }
    });
  });

  test(`${source} import ignores incomplete, reversed and cancelled backdrop gestures`, () => {
    withEditableImportDialog(source, ({ name, overlay, edit, assertStillEditing, pointer }) => {
      edit("keep this draft");
      overlay.emit("click");
      assertStillEditing();
      pointer("pointerdown", overlay);
      pointer("pointerup", name);
      overlay.emit("click");
      assertStillEditing();
      pointer("pointerdown", overlay);
      pointer("pointercancel", overlay);
      overlay.emit("click");
      assertStillEditing();
      pointer("pointerdown", overlay, { button: 2 });
      pointer("pointerup", overlay, { button: 2 });
      overlay.emit("click");
      assertStillEditing();
      pointer("pointerdown", overlay, { isPrimary: false });
      pointer("pointerup", overlay, { isPrimary: false });
      overlay.emit("click");
      assertStillEditing();
      pointer("pointerdown", overlay);
      pointer("pointerup", overlay, { pointerId: 2 });
      overlay.emit("click");
      assertStillEditing();
    });
  });

  test(`${source} import still closes on an intentional backdrop click and retains the draft`, () => {
    withEditableImportDialog(source, ({ overlay, edit, store, host, pointer }) => {
      edit("edited before closing");
      pointer("pointerdown", overlay);
      pointer("pointerup", overlay);
      overlay.emit("click");
      assert.equal(store.getState().importer.importDialogOpen, false);
      assert.equal(store.getState().importer.projectNameInput, "edited before closing");
      assert.doesNotMatch(host.innerHTML, /class="modal-dialog project-import-dialog"/);
    });
  });

  for (const imeState of [{ isComposing: true }, { keyCode: 229 }, { defaultPrevented: true }]) {
    test(`${source} import ignores handled/IME Escape ${JSON.stringify(imeState)}`, () => {
      withEditableImportDialog(source, ({ name, dialog, edit, assertStillEditing }) => {
        edit("中文项目");
        dialog.emit("keydown", { target: name, key: "Escape", ...imeState,
          preventDefault() { assert.fail("do not consume the input method's Escape"); } });
        assertStillEditing();
      });
    });
  }

  test(`${source} import tracks composition and still supports ordinary Escape afterwards`, () => {
    withEditableImportDialog(source, ({ name, dialog, store, edit, assertStillEditing }) => {
      dialog.emit("compositionstart", { target: name });
      edit("中文草稿");
      dialog.emit("keydown", { target: name, key: "Escape",
        preventDefault() { assert.fail("composition must keep its Escape"); } });
      assertStillEditing();
      dialog.emit("compositionend", { target: name });
      let prevented = false;
      dialog.emit("keydown", { target: name, key: "Escape", preventDefault() { prevented = true; } });
      assert.equal(prevented, true);
      assert.equal(store.getState().importer.importDialogOpen, false);
      assert.equal(store.getState().importer.projectNameInput, "中文草稿");
    });
  });

  test(`${source} import cancel button still closes after editing the name`, () => {
    withEditableImportDialog(source, ({ cancel, store, edit }) => {
      edit("a preserved draft");
      cancel.click();
      assert.equal(store.getState().importer.importDialogOpen, false);
      assert.equal(store.getState().importer.projectNameInput, "a preserved draft");
    });
  });
}


test("project library menu groups all project actions with deletion last in both locales", () => {
  const previousWindow = globalThis.window;
  try {
    globalThis.window = { localStorage: { getItem: () => "[]" } };
    for (const locale of ["zh", "en"]) {
      const state = createImporterScrollState({ inFlight: false, importRunId: null,
        workspaceContextMenu: { open: true, workspacePath: 'D:/项目 & "rice"', x: 12, y: 24 } });
      state.locale = locale;
      const html = renderImporterPage(state).split('role="menu"')[1];
      const actions = [...html.matchAll(/(data-project-(?:open-path|reveal-path|rename-path|move-path|copy|delete-files)|data-workspace-import-add-package-path)=/g)].map(match => match[1]);
      assert.deepEqual(actions, ["data-project-open-path", "data-project-reveal-path", "data-project-rename-path", "data-project-move-path",
        "data-workspace-import-add-package-path", "data-project-copy", "data-project-delete-files"]);
      assert.equal((html.match(/role="separator"/g) || []).length, 2);
      assert.equal((html.match(/role="menuitem"/g) || []).length, 7);
      assert.match(html, /D:\/项目 &amp; &quot;rice&quot;/);
      assert.match(html, locale === "zh" ? /打开组装文件所在位置/ : /Open Assembly File Location/);
      assert.match(html, /context-menu-item is-danger[^>]*data-project-delete-files/);
      for (const importer of [{ inFlight: true }, { entryResolving: true }, { copyDialog: { open: true } }]) {
        const busy = renderImporterPage({ ...state, importer: { ...state.importer, ...importer } }).split('role="menu"')[1];
        assert.equal((busy.match(/role="menuitem"[^>]*disabled/g) || []).length, 7);
      }
    }
  } finally { globalThis.window = previousWindow; }
});

function projectMenuHarness(buttons, invoke) {
  const previousWindow = globalThis.window;
  const previousDocument = globalThis.document;
  const path = "D:/projects/项目 & rice";
  globalThis.document = { querySelector: () => null };
  globalThis.window = { dispatchEvent() {}, localStorage: { getItem: () => "[]", setItem() {} },
    __TAURI__: { core: { invoke } } };
  const state = createImporterScrollState({ inFlight: false, importRunId: null, status: "", summary: "",
    workspaceContextMenu: { open: true, workspacePath: path, x: 12, y: 24 } });
  const store = createStore(state);
  const host = createHost(buttons);
  return { path, store, host, restore() { globalThis.window = previousWindow; globalThis.document = previousDocument; } };
}

test("project location opens the clicked directory without opening or switching a project and reports errors", async () => {
  const button = createButton();
  const calls = [];
  let fail = false;
  const h = projectMenuHarness({ "[data-project-reveal-path]": button }, async (command, args) => {
    calls.push({ command, args });
    if (fail) throw new Error("Directory no longer exists");
  });
  try {
    button.dataset.projectRevealPath = h.path;
    bindImporterPage(h.host, h.store);
    await button.click();
    assert.deepEqual(calls, [{ command: "reveal_project_location", args: { workspaceRoot: h.path } }]);
    assert.equal(h.store.getState().importer.workspaceContextMenu, null);
    assert.equal(h.store.getState().session.workspacePath, "");
    fail = true;
    await button.click();
    assert.equal(h.store.getState().importer.status, "无法打开组装文件所在位置");
    assert.equal(h.store.getState().importer.summary, "Directory no longer exists");
    h.store.setState({ importer: { ...h.store.getState().importer, entryResolving: true } });
    await button.click();
    assert.equal(calls.length, 2);
  } finally { h.restore(); }
});

for (const action of ["open", "rename"]) {
  test(`project menu ${action} uses the clicked workspace and the existing project flow`, async () => {
    const button = createButton();
    const renameButton = createButton();
    const calls = [];
    const h = projectMenuHarness({ [`[data-project-${action}-path]`]: button,
      "#selected-project-rename-button": renameButton }, async (command, args) => {
      calls.push({ command, args });
      return { workspaceRoot: args.workspaceRoot, existingProjects: [{ projectId: 7, projectName: "Rice", autoPipelineDone: true }],
        references: [], datasets: [] };
    });
    try {
      button.dataset[action === "open" ? "projectOpenPath" : "projectRenamePath"] = h.path;
      bindImporterPage(h.host, h.store);
      await button.click();
      assert.deepEqual(calls, [{ command: "open_workspace", args: { workspaceRoot: h.path } }]);
      assert.equal(h.store.getState().session.workspacePath, h.path);
      assert.equal(h.store.getState().importer.workspaceContextMenu, null);
      if (action === "rename") assert.equal(h.store.getState().initializer.renameProjectKey, `${h.path}:7`);
      await button.click();
      assert.equal(calls.length, 1, "the active project is not reopened");
    } finally { h.restore(); }
  });
}

test("project menu rename never edits the current project when opening the clicked project fails", async () => {
  const button = createButton();
  const renameButton = createButton();
  const h = projectMenuHarness({ "[data-project-rename-path]": button, "#selected-project-rename-button": renameButton }, async () => {
    throw new Error("Missing project");
  });
  try {
    h.store.setState({ session: { workspacePath: "D:/current", projectId: 1, projectName: "Current" },
      initializer: { ...h.store.getState().initializer, existingProjects: [{ projectId: 1, projectName: "Current" }] } });
    button.dataset.projectRenamePath = h.path;
    bindImporterPage(h.host, h.store);
    await button.click();
    assert.equal(h.store.getState().initializer.renameProjectKey, undefined);
    assert.equal(h.store.getState().session.workspacePath, "D:/current");
    assert.equal(h.store.getState().importer.projectError, "Missing project");
  } finally { h.restore(); }
});

test("project menu deletion closes the menu and still requires the existing file deletion confirmation", async () => {
  const button = createButton();
  const h = projectMenuHarness({ "[data-project-delete-files]": button }, () => assert.fail("no backend call before confirmation"));
  try {
    button.dataset.projectDeleteFiles = h.path;
    bindImporterPage(h.host, h.store);
    await button.click();
    assert.equal(h.store.getState().importer.workspaceContextMenu, null);
    assert.equal(h.store.getState().importer.deleteConfirmOpen, true);
    assert.equal(h.store.getState().importer.deleteWithFiles, true);
    assert.equal(h.store.getState().importer.deleteSelectionMode, "project");
    assert.deepEqual(h.store.getState().importer.deleteTargets, [h.path]);
  } finally { h.restore(); }
});

test("project menu opens on the entire row, clamps to the viewport and supports keyboard dismissal", () => {
  const row = createButton();
  const menu = createButton();
  const h = projectMenuHarness({ "[data-workspace-history-row-path]": row, "[data-workspace-history-context-menu='1']": menu });
  try {
    row.dataset.workspaceHistoryRowPath = h.path;
    menu.dataset.workspaceHistoryContextMenuPath = h.path;
    menu.style = {};
    let focused = -1;
    const items = Array.from({ length: 6 }, (_, index) => ({ focus() { focused = index; } }));
    menu.querySelector = () => items[0];
    menu.querySelectorAll = () => items;
    menu.getBoundingClientRect = () => ({ left: 790, top: 590, width: 224, height: 240 });
    globalThis.window.innerWidth = 800;
    globalThis.window.innerHeight = 600;
    bindImporterPage(h.host, h.store);
    row.contextmenu({ clientX: 790, clientY: 590 });
    assert.equal(h.store.getState().importer.workspaceContextMenu.workspacePath, h.path);
    assert.deepEqual(menu.style, { left: "568px", top: "352px" });
    assert.equal(focused, 0);
    for (const [key, target, expected] of [["ArrowDown", items[0], 1], ["ArrowUp", items[0], 5], ["End", items[0], 5], ["Home", items[5], 0]]) {
      menu.emit("keydown", { key, target, preventDefault() {} });
      assert.equal(focused, expected);
    }
    menu.emit("keydown", { key: "Escape", preventDefault() {} });
    assert.equal(h.store.getState().importer.workspaceContextMenu, null);
    h.store.setState({ importer: { ...h.store.getState().importer, inFlight: true } });
    row.contextmenu();
    assert.equal(h.store.getState().importer.workspaceContextMenu, null);
  } finally { h.restore(); }
});



test("import preview preparation is fixed, has no skip or cancel control, and ignores cancellation attempts", async () => {
  const previousWindow = globalThis.window, previousDocument = globalThis.document;
  const previousSetTimeout = globalThis.setTimeout, previousClearTimeout = globalThis.clearTimeout;
  const sourceRead = createDeferred(), started = createDeferred();
  const calls = [], saved = new Map();
  try {
    globalThis.document = { querySelector: () => null };
    globalThis.setTimeout = () => 1; globalThis.clearTimeout = () => {};
    globalThis.window = {
      localStorage: { getItem: () => null }, dispatchEvent() {},
      __TAURI__: { core: { invoke: async (command, args) => {
        calls.push({ command, args });
        if (command === "import_zip") return { workspaceRoot: "D:/preview-fixed", message: "Imported" };
        if (command === "open_workspace") return { workspaceRoot: args.workspaceRoot, references: [], datasets: [],
          existingProjects: [{ projectId: 1, projectName: "P1" }] };
        if (command === "get_project_preview_cache") return { available: true, trackingVersion: 3,
          identity: "preview-db", revision: 0, memoryValid: args.expectedIdentity === "preview-db" && args.sinceRevision === 0,
          valid: false, snapshot: null, dirtyChrNames: ["*"] };
        if (command === "list_project_chromosomes") {
          started.resolve();
          await sourceRead.promise;
          return { items: [{ chrName: "Chr1", chrLength: 1000 }] };
        }
        if (command === "get_project_overview_sources") return {projectId:args.projectId,chromosomes:[],ctgs:[],primaryCtgIds:[],phasedChrTracksByChr:{}};
        if (command === "list_chr_view_ctgs") return { items: [] };
        if (command === "get_project_assembly_view_state" || command === "get_grt_project_view") return {};
        if (command === "put_project_preview_cache") {
          saved.set(args.request.projectId, args.request.payload); return { stored: true };
        }
        throw new Error(`Unexpected command: ${command}`);
      } } },
    };
    const startButton = createButton(), cancelButton = createButton();
    const host = createHost({ "#import-zip-start-button": startButton, "[data-import-cancel]": cancelButton });
    const store = createStore(createImporterScrollState({ inFlight: false, importRunId: null,
      zipPath: "D:/bundle.zip", workspaceRoot: "D:/preview-fixed" }));
    bindImporterPage(host, store);
    const importing = startButton.click();
    await started.promise;
    const preparing = store.getState().importer;
    assert.equal(preparing.inFlight, true);
    assert.equal(preparing.importPreparingPreview, true);
    const progressHtml = renderImporterPage(store.getState());
    assert.doesNotMatch(progressHtml, /data-import-cancel/);
    assert.doesNotMatch(progressHtml, /跳过预览准备|Skip preview preparation/);
    await cancelButton.pointerdown();
    assert.equal(store.getState().importer.importCancelling, false);
    assert.equal(store.getState().importer.importProgressDismissed, false);
    assert.equal(store.getState().importer.importPreparingPreview, true);
    assert.equal(calls.some(call => call.command === "request_import_cancel"), false);
    sourceRead.resolve();
    await importing;
    assert.equal(saved.size, 1);
    assert.equal(store.getState().projectPreview.loaded, true);
    assert.equal(store.getState().session.workspacePath, "D:/preview-fixed");
    assert.equal(store.getState().importer.inFlight, false);
    assert.equal(calls.some(call => call.command === "request_import_cancel"), false);
  } finally {
    sourceRead.resolve();
    globalThis.window = previousWindow; globalThis.document = previousDocument;
    globalThis.setTimeout = previousSetTimeout; globalThis.clearTimeout = previousClearTimeout;
  }
});

for (const behavior of ["read failure", "multiple projects", "overview failure"]) {
  test(`import preview preparation: ${behavior} does not turn a successful import into a failure`, async () => {
    const previousWindow = globalThis.window, previousDocument = globalThis.document;
    const previousSetTimeout = globalThis.setTimeout, previousClearTimeout = globalThis.clearTimeout;
    const calls = [], saved = new Map();
    try {
      globalThis.document = { querySelector: () => null };
      globalThis.setTimeout = () => 1; globalThis.clearTimeout = () => {};
      const projects = (behavior === "multiple projects" ? [1, 2] : [1]).map(projectId => ({ projectId, projectName: `P${projectId}` }));
      const storage = new Map();
      globalThis.window = {
        localStorage: { getItem: key => storage.get(key) ?? null, setItem: (key, value) => storage.set(key, value) }, dispatchEvent() {},
        __TAURI__: { core: { invoke: async (command, args) => {
          calls.push({ command, args });
          if (command === "import_zip") return { workspaceRoot: `D:/preview-${behavior}`, message: "Imported" };
          if (command === "open_workspace") return { workspaceRoot: args.workspaceRoot, references: [], datasets: [], existingProjects: projects };
          if (command === "get_project_preview_cache") return { available: true, trackingVersion: 3,
            identity: "preview-db", revision: 0, memoryValid: args.expectedIdentity === "preview-db" && args.sinceRevision === 0,
            valid: false, snapshot: null, dirtyChrNames: ["*"] };
          if (command === "list_project_chromosomes") {
            if (behavior === "read failure") throw new Error("temporary preview read failure");
            return { items: [{ chrName: "Chr1", chrLength: 1000 }] };
          }
          if (command === "get_project_overview_sources") {
            if(behavior === "overview failure")throw new Error("temporary overview read failure");
            return {projectId:args.projectId,chromosomes:[],ctgs:[],primaryCtgIds:[],phasedChrTracksByChr:{}};
          }
          if (command === "list_chr_view_ctgs") return { items: [] };
          if (command === "get_project_assembly_view_state" || command === "get_grt_project_view") return {};
          if (command === "put_project_preview_cache") {
            saved.set(args.request.projectId, args.request.payload); return { stored: true };
          }
          throw new Error(`Unexpected command: ${command}`);
        } } },
      };
      saveProjectLibrary({ version: 1, partitions: [{ id: "rice", name: "水稻", parentId: "" }], collapsed: [] });
      const importPartitionId = behavior === "read failure" ? "" : "rice";
      const startButton = createButton();
      const host = createHost({ "#import-zip-start-button": startButton });
      const store = createStore(createImporterScrollState({ inFlight: false, importRunId: null,
        zipPath: "D:/bundle.zip", importPartitionId, workspaceRoot: `D:/preview-${behavior}` }));
      bindImporterPage(host, store);
      await startButton.click();
      assert.equal(store.getState().session.workspacePath, `D:/preview-${behavior}`);
      assert.equal(store.getState().importer.inFlight, false);
      assert.equal(store.getState().importer.importPreparingPreview, false);
      assert.equal(store.getState().importer.projectError, "");
      assert.equal(readWorkspaceHistory().find(record => record.path === `D:/preview-${behavior}`).partitionId, importPartitionId);
      assert.equal(store.getState().importer.libraryError || "", "");
      assert.equal(calls.some(call => call.command === "request_import_cancel"), false);
      assert.equal(saved.size, behavior === "multiple projects" ? 2 : behavior === "read failure" ? 0 : 1);
      assert.equal(store.getState().importer.stages.at(-1), "导入完成");
      if (behavior === "read failure") assert.match(store.getState().importer.summary, /组装已导入，进入预览时将重试/);
      if(behavior === "overview failure"){
        assert.match(store.getState().importer.summary,/组装已导入，打开总览时将重试/);
        assert.equal(store.getState().importer.stages.filter(stage=>stage.includes("总览数据准备未完成")).length,1);
      }
      if (behavior === "multiple projects") {
        const stages=store.getState().importer.stages;
        assert.match(stages.at(-5), /^组装预览构建完成：P1（[0-9.]+ 秒）$/);
        assert.match(stages.at(-4), /^总览数据准备完成：P1（[0-9.]+ 秒）$/);
        assert.match(stages.at(-3), /^组装预览构建完成：P2（[0-9.]+ 秒）$/);
        assert.match(stages.at(-2), /^总览数据准备完成：P2（[0-9.]+ 秒）$/);
        assert.equal(store.getState().projectPreview, null, "multiple projects must not select an arbitrary model");
      }
    } finally {
      globalThis.window = previousWindow; globalThis.document = previousDocument;
      globalThis.setTimeout = previousSetTimeout; globalThis.clearTimeout = previousClearTimeout;
    }
  });
}


test("backend import completion is not labeled as whole-workflow completion", () => {
  for (const messages of [zh, en]) {
    assert.notEqual(messages.progressStages.complete, messages.runtime.importZipDoneStage);
    assert.equal(messages.runtime.importZipDoneStage, messages.runtime.importDoneStatus);
    assert.equal(messages.runtime.importExtractedDoneStage, messages.runtime.importDoneStatus);
  }
  assert.equal(zh.progressStages.complete, "组装数据已导入");
  assert.equal(en.progressStages.complete, "Assembly data imported");
});


test("library context menus retain the existing detail DOM, draft state and sidebar scroll", () => {
  const row = createButton();
  let removed = 0, restored = null;
  const detail = { draft: "unsaved project detail", remove() { removed++; } };
  const list = { scrollTop: 120 };
  const placeholder = { replaceWith(node) { restored = node; } };
  const h = projectMenuHarness({ "[data-workspace-history-row-path]": row,
    ".project-current": detail, ".project-recent-list": list,
    "[data-library-detail-placeholder]": placeholder });
  try {
    row.dataset.workspaceHistoryRowPath = h.path;
    bindImporterPage(h.host, h.store);
    row.contextmenu({ clientX: 30, clientY: 40 });
    assert.equal(removed, 1);
    assert.equal(restored, detail);
    assert.equal(restored.draft, "unsaved project detail");
    assert.equal(list.scrollTop, 120);
    assert.match(h.host.innerHTML, /data-library-detail-placeholder/);
  } finally { h.restore(); }
});

test("import progress details expand cleanly and stay mounted during in-place stage updates", () => {
  const detailsListeners = new Map();
  const details = {
    open: false,
    addEventListener(type, fn) { detailsListeners.set(type, fn); },
    toggle(open) {
      this.open = open;
      detailsListeners.get("toggle")?.({ currentTarget: this, target: this });
    },
  };
  const overview = { innerHTML: "" };
  const progressList = createScrollList({ scrollHeight: 900, clientHeight: 200, scrollTop: 0 });
  progressList.innerHTML = "";
  const overlay = {
    querySelector(selector) {
      if (selector === ".importer-import-progress-overview") return overview;
      if (selector === "[data-import-progress-list='1']") return progressList;
      if (selector === "details.importer-import-progress-log") return details;
      return null;
    },
  };
  let routeInnerHtmlReplaced = false;
  const host = createHost({
    ".importer-import-progress-overlay": overlay,
    "[data-import-progress-list='1']": progressList,
    "details.importer-import-progress-log": details,
  });
  Object.defineProperty(host, "innerHTML", {
    get() { return ""; },
    set() { routeInnerHtmlReplaced = true; },
  });
  host.closest = () => host;

  const store = createStore({
    activeRoute: "importer",
    locale: "zh",
    session: {},
    importer: {
      inFlight: true,
      importRunId: "zip-live-1",
      importCancelling: false,
      importProgressDismissed: false,
      importProgressAutoScroll: true,
      importProgressScrollTop: 0,
      progressDetailsOpen: false,
      summary: "正在导入",
      stages: [
        "校验压缩包路径",
        "解压文件：02_ZS11/runs/chr_A10/result_1.paf",
      ],
    },
  });

  bindImporterPage(host, store);
  // Expanding <details> records state and syncs scroll immediately.
  details.toggle(true);
  assert.equal(store.getState().importer.progressDetailsOpen, true);
  assert.equal(progressList.scrollTop, 700);

  // Streaming a new extracted file patches overview and list in place without rebuilding the page DOM.
  store.setState({
    importer: {
      ...store.getState().importer,
      stages: [
        ...store.getState().importer.stages,
        "解压文件：02_ZS11/runs/chr_A10/result_2.paf",
      ],
    },
  });
  progressList.scrollHeight = 1100;
  const patched = __testSyncImportProgressOverlay(host, store);
  assert.equal(patched, true);
  assert.equal(routeInnerHtmlReplaced, false);
  assert.equal(details.open, true);
  assert.match(overview.innerHTML, /result_2\.paf/);
  assert.match(progressList.innerHTML, /result_2\.paf/);
  assert.equal(progressList.scrollTop, 900);
});
