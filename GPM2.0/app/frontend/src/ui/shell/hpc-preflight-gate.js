import {
  applySelfUpdate,
  fetchManagedEnvStatus,
  fetchSelfUpdateStatus,
  getHpcJob,
  listHpcJobs,
  pollHpcJobs,
  readHpcJobLog,
  runManagedEnvAction,
} from "../../services/hpc-web-client.js";

function escapeHtml(value) {
  return String(value ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;");
}

export function evaluatePreflightGate(managedEnv, selfUpdate, runtimeVersion = "") {
  const hasManager = Boolean(managedEnv?.hasCondaManager);
  const preferredMgr = managedEnv?.preferredManager || "";
  const mgrTool = (managedEnv?.envManagers || []).find((t) => t.name === preferredMgr)
    || (managedEnv?.envManagers || []).find((t) => ["micromamba", "mamba", "conda"].includes(t.name));
  const mgrVer = mgrTool?.version ? String(mgrTool.version).trim() : "";

  const rowManager = {
    id: "manager",
    labelZh: "环境管理工具 (micromamba)",
    labelEn: "Environment Manager (micromamba)",
    ok: hasManager,
    status: hasManager ? "ready" : "missing",
    detailZh: hasManager ? `${preferredMgr || mgrTool?.name || "conda"}${mgrVer ? ` · ${mgrVer}` : ""}` : "未安装",
    detailEn: hasManager ? `${preferredMgr || mgrTool?.name || "conda"}${mgrVer ? ` · ${mgrVer}` : ""}` : "Not installed",
  };

  const envInstalled = Boolean(managedEnv?.installed);
  const envNeedsUpdate = Boolean(managedEnv?.needsUpdate);
  const syncStatus = String(managedEnv?.syncStatus || (envInstalled ? "up_to_date" : "missing"));
  const missingCmds = managedEnv?.drift?.missingCommands || [];
  const envOk = envInstalled
    && !envNeedsUpdate
    && (syncStatus === "up_to_date" || (syncStatus === "unmanaged" && missingCmds.length === 0));
  const envStatus = envOk ? "ready" : (!envInstalled ? "missing" : "outdated");
  const shortSha = managedEnv?.drift?.installedSpecSha256
    ? String(managedEnv.drift.installedSpecSha256).slice(0, 8)
    : "";
  const envDetailZh = envOk
    ? (shortSha ? `最新 (${shortSha})` : "已就绪")
    : !envInstalled
      ? "未安装"
      : (managedEnv?.drift?.reasons?.[0] || "与最新规格不一致，需更新");
  const envDetailEn = envOk
    ? (shortSha ? `Up to date (${shortSha})` : "Ready")
    : !envInstalled
      ? "Not installed"
      : (managedEnv?.drift?.reasons?.[0] || "Update required");

  const rowEnv = {
    id: "env",
    labelZh: "CGAT 运行环境 (cgat-server)",
    labelEn: "CGAT Runtime Environment (cgat-server)",
    ok: envOk,
    status: envStatus,
    detailZh: envDetailZh,
    detailEn: envDetailEn,
  };

  const curVer = selfUpdate?.currentVersion || runtimeVersion || "";
  const hasToolUpdate = Boolean(selfUpdate?.hasUpdate);
  const rowTool = {
    id: "tool",
    labelZh: "CGAT 工具版本",
    labelEn: "CGAT Tool Version",
    ok: !hasToolUpdate,
    status: hasToolUpdate ? "outdated" : "ready",
    detailZh: hasToolUpdate
      ? `v${curVer} → v${selfUpdate.latestVersion}`
      : (curVer ? `最新 v${curVer}` : "最新"),
    detailEn: hasToolUpdate
      ? `v${curVer} → v${selfUpdate.latestVersion}`
      : (curVer ? `Latest v${curVer}` : "Latest"),
  };

  const rows = [rowManager, rowEnv, rowTool];
  return {
    allReady: rows.every((r) => r.ok),
    needsInstall: !rowManager.ok || rowEnv.status === "missing",
    needsUpdate: rowEnv.status === "outdated" || !rowTool.ok,
    rows,
  };
}

export function renderPreflightGate(gateState, locale = "zh") {
  const isEn = locale === "en";
  const checking = Boolean(gateState?.checking);
  const evaluation = gateState?.evaluation || null;
  const restartRequired = Boolean(gateState?.restartRequired);

  if (!checking && evaluation?.allReady && !restartRequired) {
    return "";
  }

  const runningStep = gateState?.runningStep || "";
  const runningLabel = gateState?.runningLabel || "";
  const logText = gateState?.logText || "";
  const errorText = gateState?.error || "";
  const busy = Boolean(runningStep || checking);
  const rows = evaluation?.rows || [
    { id: "manager", labelZh: "环境管理工具 (micromamba)", labelEn: "Environment Manager (micromamba)", ok: false, status: "checking", detailZh: "检测中…", detailEn: "Checking…" },
    { id: "env", labelZh: "CGAT 运行环境 (cgat-server)", labelEn: "CGAT Runtime Environment (cgat-server)", ok: false, status: "checking", detailZh: "检测中…", detailEn: "Checking…" },
    { id: "tool", labelZh: "CGAT 工具版本", labelEn: "CGAT Tool Version", ok: false, status: "checking", detailZh: "检测中…", detailEn: "Checking…" },
  ];

  const pillFor = (row) => {
    const active =
      (runningStep === "install_micromamba" && row.id === "manager") ||
      ((runningStep === "install" || runningStep === "update_env") && row.id === "env") ||
      (runningStep === "self_update" && row.id === "tool");
    if (active) {
      return {
        cls: "hpc-pill-info",
        text: runningStep === "update_env" || runningStep === "self_update"
          ? (isEn ? "Updating…" : "更新中…")
          : (isEn ? "Installing…" : "安装中…"),
        icon: "●",
        iconCls: "is-running",
      };
    }
    if (row.status === "checking") {
      return { cls: "", text: isEn ? "Checking…" : "检测中…", icon: "○", iconCls: "is-pending" };
    }
    if (row.ok) {
      return {
        cls: "hpc-pill-ok",
        text: row.id === "manager" ? (isEn ? "Ready" : "已就绪") : (isEn ? "Latest" : "最新"),
        icon: "✓",
        iconCls: "is-ok",
      };
    }
    if (row.status === "missing") {
      return { cls: "hpc-pill-err", text: isEn ? "Not Installed" : "未安装", icon: "!", iconCls: "is-err" };
    }
    return { cls: "hpc-pill-warn", text: isEn ? "Update Needed" : "需更新", icon: "↑", iconCls: "is-warn" };
  };

  const canInstall = !busy && Boolean(evaluation?.needsInstall);
  const canUpdate = !busy && Boolean(evaluation?.needsUpdate);

  return `
    <div class="hpc-gate-overlay" role="dialog" aria-modal="true" aria-labelledby="hpc-gate-title" data-hpc-preflight-gate>
      <div class="hpc-gate-dialog">
        <header class="hpc-gate-header">
          <h3 id="hpc-gate-title">${isEn ? "CGAT Startup Environment Check" : "CGAT 环境与版本检查"}</h3>
          <p class="hpc-gate-subtitle">${isEn
            ? "All tools and environments must be installed and up to date before entering."
            : "环境工具、运行环境与工具版本全部就绪且为最新后，将自动进入页面。"}</p>
        </header>

        <div class="hpc-gate-list" role="list">
          ${rows.map((row) => {
            const p = pillFor(row);
            return `
              <div class="hpc-gate-row" role="listitem" data-hpc-gate-row="${escapeHtml(row.id)}" data-status="${escapeHtml(row.status)}">
                <span class="hpc-gate-icon ${p.iconCls}" aria-hidden="true">${p.icon}</span>
                <span class="hpc-gate-name">${escapeHtml(isEn ? row.labelEn : row.labelZh)}</span>
                <span class="hpc-gate-detail">${escapeHtml(isEn ? row.detailEn : row.detailZh)}</span>
                <span class="hpc-pill ${p.cls}">${escapeHtml(p.text)}</span>
              </div>
            `;
          }).join("")}
        </div>

        ${errorText ? `<div class="spp-error hpc-gate-error">${escapeHtml(errorText)}</div>` : ""}

        ${restartRequired ? `
          <div class="hpc-gate-notice">
            ${isEn
              ? "CGAT binary has been updated on disk. Please restart the `cgat` command on the server and refresh this page."
              : "CGAT 新版本已下载并完成原子替换，请在服务器重启 `cgat` 进程后刷新本页面。"}
          </div>
        ` : ""}

        ${(runningLabel || logText) ? `
          <div class="hpc-gate-log-box">
            <div class="hpc-gate-log-head">
              <span>${escapeHtml(runningLabel || (isEn ? "Execution Output" : "执行日志"))}</span>
              ${runningStep ? `<span class="hpc-pill hpc-pill-info">${isEn ? "Running" : "执行中"}</span>` : ""}
            </div>
            <pre class="hpc-log-pre hpc-gate-log-pre" data-hpc-gate-log>${escapeHtml(logText || (isEn ? "Waiting for output…" : "正在等待日志输出…"))}</pre>
          </div>
        ` : ""}

        <footer class="hpc-gate-footer">
          <button type="button" class="button ghost" data-hpc-gate-recheck ${busy ? "disabled" : ""}>
            ${isEn ? "Re-check" : "重新检测"}
          </button>
          <div class="hpc-gate-actions">
            ${restartRequired ? `
              <button type="button" class="button project-primary" data-hpc-gate-reload>${isEn ? "Refresh Page" : "刷新页面"}</button>
            ` : `
              <button type="button" class="button ${canUpdate ? "project-primary" : "ghost"}" data-hpc-gate-update ${canUpdate ? "" : "disabled"}>
                ${isEn ? "Update" : "更新"}
              </button>
              <button type="button" class="button ${canInstall ? "project-primary" : "ghost"}" data-hpc-gate-install ${canInstall ? "" : "disabled"}>
                ${isEn ? "Install" : "安装"}
              </button>
            `}
          </div>
        </footer>
      </div>
    </div>
  `;
}

export function mountHpcPreflightGate(store) {
  const doc = globalThis.document;
  if (!doc?.body) return null;

  let container = doc.getElementById("hpc-preflight-gate-root");
  if (!container) {
    container = doc.createElement("div");
    container.id = "hpc-preflight-gate-root";
    doc.body.append(container);
  }

  const state = {
    checking: true,
    managedEnv: null,
    selfUpdate: null,
    evaluation: null,
    runningStep: "",
    runningLabel: "",
    runningJobId: "",
    logText: "",
    error: "",
    restartRequired: false,
  };

  let activeRunToken = 0;

  const render = () => {
    const locale = store.getState().locale || "zh";
    container.innerHTML = renderPreflightGate(state, locale);
    const logPre = container.querySelector("[data-hpc-gate-log]");
    if (logPre) {
      logPre.scrollTop = logPre.scrollHeight;
    }
  };

  const syncStoreAndEvaluate = (managedEnv, selfUpdate) => {
    state.managedEnv = managedEnv;
    state.selfUpdate = selfUpdate;
    const runtimeVersion = globalThis.window?.__GPM_WEB_RUNTIME__?.version || "";
    state.evaluation = evaluatePreflightGate(managedEnv, selfUpdate, runtimeVersion);
    const prevJobs = store.getState().hpcJobs || {};
    store.setState({
      hpcJobs: { ...prevJobs, managedEnv },
      hpcSelfUpdate: selfUpdate,
    });
  };

  const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

  const readCombinedLogs = async (jobId) => {
    const [outChunk, errChunk] = await Promise.all([
      readHpcJobLog(jobId, "stdout", 49152).catch(() => null),
      readHpcJobLog(jobId, "stderr", 16384).catch(() => null),
    ]);
    const stdout = String(outChunk?.content || "").trimEnd();
    const stderr = String(errChunk?.content || "").trimEnd();
    if (stdout && stderr) return `${stdout}\n\n[stderr]\n${stderr}`;
    return stdout || stderr;
  };

  const waitForJob = async (jobId, runToken) => {
    while (runToken === activeRunToken) {
      await pollHpcJobs().catch(() => null);
      const job = await getHpcJob(jobId).catch(() => null);
      const logs = await readCombinedLogs(jobId);
      if (logs) state.logText = logs;
      render();
      if (job && ["succeeded", "failed", "cancelled"].includes(job.state)) {
        return job;
      }
      await sleep(1500);
    }
    return null;
  };

  const checkAll = async (forceUpdateCheck = false) => {
    state.checking = true;
    state.error = "";
    render();
    try {
      const [managedEnv, selfUpdate] = await Promise.all([
        fetchManagedEnvStatus(),
        fetchSelfUpdateStatus(forceUpdateCheck).catch(() => null),
      ]);
      syncStoreAndEvaluate(managedEnv, selfUpdate);
      state.checking = false;

      // If an environment install/update job is already running on the server (e.g. after page reload),
      // attach to it automatically so the user sees live progress instead of starting a duplicate.
      if (!state.evaluation.allReady && !state.runningStep) {
        const recent = await listHpcJobs(20).catch(() => ({ jobs: [] }));
        const inFlight = (recent?.jobs || []).find(
          (j) =>
            !["succeeded", "failed", "cancelled"].includes(j.state) &&
            ["env_install", "server_update"].includes(j.kind),
        );
        if (inFlight) {
          const runToken = ++activeRunToken;
          state.runningStep = inFlight.metadata?.envAction || (inFlight.kind === "server_update" ? "self_update" : "install");
          state.runningLabel = inFlight.title || "正在执行环境任务…";
          state.runningJobId = inFlight.id;
          render();
          const finalJob = await waitForJob(inFlight.id, runToken);
          state.runningStep = "";
          state.runningJobId = "";
          if (finalJob?.state !== "succeeded") {
            state.error = `任务执行未成功（${finalJob?.state || "unknown"}），请查看上方日志。`;
          }
          const [m2, u2] = await Promise.all([
            fetchManagedEnvStatus().catch(() => state.managedEnv),
            fetchSelfUpdateStatus(false).catch(() => state.selfUpdate),
          ]);
          syncStoreAndEvaluate(m2, u2);
        }
      }
    } catch (err) {
      state.checking = false;
      state.error = err?.message || String(err);
    }
    render();
  };

  const runInstallSequence = async () => {
    const runToken = ++activeRunToken;
    state.error = "";
    state.logText = "";
    try {
      // Step 1: install micromamba if missing
      if (!state.managedEnv?.hasCondaManager) {
        state.runningStep = "install_micromamba";
        state.runningLabel = "正在安装环境管理工具 (micromamba)…";
        render();
        const res = await runManagedEnvAction({ action: "install_micromamba", runOnLocal: true });
        state.runningJobId = res.job.id;
        const job = await waitForJob(res.job.id, runToken);
        if (runToken !== activeRunToken) return;
        if (job?.state !== "succeeded") {
          state.error = `micromamba 安装失败（状态：${job?.state || "unknown"}），请查看日志后重试。`;
          state.runningStep = "";
          render();
          return;
        }
        const m1 = await fetchManagedEnvStatus();
        syncStoreAndEvaluate(m1, state.selfUpdate);
      }

      // Step 2: install cgat-server environment if missing
      if (state.managedEnv?.hasCondaManager && !state.managedEnv?.installed) {
        state.runningStep = "install";
        state.runningLabel = "正在安装 CGAT 运行环境 (cgat-server)…";
        state.logText = "";
        render();
        const res = await runManagedEnvAction({
          action: "install",
          manager: "auto",
          runOnLocal: true,
        });
        state.runningJobId = res.job.id;
        const job = await waitForJob(res.job.id, runToken);
        if (runToken !== activeRunToken) return;
        if (job?.state !== "succeeded") {
          state.error = `cgat-server 环境安装失败（状态：${job?.state || "unknown"}），请查看日志后重试。`;
          state.runningStep = "";
          render();
          return;
        }
      }

      state.runningStep = "";
      state.runningLabel = "";
      state.runningJobId = "";
      const [mFinal, uFinal] = await Promise.all([
        fetchManagedEnvStatus(),
        fetchSelfUpdateStatus(false).catch(() => state.selfUpdate),
      ]);
      syncStoreAndEvaluate(mFinal, uFinal);
    } catch (err) {
      state.runningStep = "";
      state.error = err?.message || String(err);
    }
    render();
  };

  const runUpdateSequence = async () => {
    const runToken = ++activeRunToken;
    state.error = "";
    state.logText = "";
    try {
      // 1) Update cgat-server environment if outdated/incomplete
      if (state.managedEnv?.installed && state.managedEnv?.needsUpdate) {
        state.runningStep = "update_env";
        state.runningLabel = "正在更新 cgat-server 运行环境…";
        render();
        const res = await runManagedEnvAction({
          action: "update_env",
          manager: "auto",
          runOnLocal: true,
        });
        state.runningJobId = res.job.id;
        const job = await waitForJob(res.job.id, runToken);
        if (runToken !== activeRunToken) return;
        if (job?.state !== "succeeded") {
          state.error = `cgat-server 环境更新失败（状态：${job?.state || "unknown"}），请查看日志后重试。`;
          state.runningStep = "";
          render();
          return;
        }
        const m1 = await fetchManagedEnvStatus();
        syncStoreAndEvaluate(m1, state.selfUpdate);
      }

      // 2) Update CGAT Web tool if new version available
      if (state.selfUpdate?.hasUpdate) {
        state.runningStep = "self_update";
        state.runningLabel = `正在在线更新 CGAT 到 v${state.selfUpdate.latestVersion}…`;
        state.logText = "";
        render();
        const res = await applySelfUpdate({ source: "auto" });
        state.runningJobId = res.job.id;
        const job = await waitForJob(res.job.id, runToken);
        if (runToken !== activeRunToken) return;
        if (job?.state !== "succeeded") {
          state.error = `CGAT 在线更新失败（状态：${job?.state || "unknown"}），请查看日志后重试。`;
          state.runningStep = "";
          render();
          return;
        }
        state.restartRequired = true;
      }

      state.runningStep = "";
      state.runningLabel = "";
      state.runningJobId = "";
      const [mFinal, uFinal] = await Promise.all([
        fetchManagedEnvStatus().catch(() => state.managedEnv),
        fetchSelfUpdateStatus(true).catch(() => state.selfUpdate),
      ]);
      syncStoreAndEvaluate(mFinal, uFinal);
    } catch (err) {
      state.runningStep = "";
      state.error = err?.message || String(err);
    }
    render();
  };

  container.addEventListener("click", (event) => {
    if (event.target.closest("[data-hpc-gate-recheck]")) {
      void checkAll(true);
      return;
    }
    if (event.target.closest("[data-hpc-gate-install]")) {
      void runInstallSequence();
      return;
    }
    if (event.target.closest("[data-hpc-gate-update]")) {
      void runUpdateSequence();
      return;
    }
    if (event.target.closest("[data-hpc-gate-reload]")) {
      globalThis.location?.reload?.();
    }
  });

  // Re-evaluate if backend pushes a self-update notification later
  let lastLocale = store.getState().locale;
  let lastPush = store.getState().hpcSelfUpdate;
  store.subscribe((nextState) => {
    if (nextState.locale !== lastLocale) {
      lastLocale = nextState.locale;
      render();
    }
    if (nextState.hpcSelfUpdate && nextState.hpcSelfUpdate !== lastPush && !state.checking && !state.runningStep) {
      lastPush = nextState.hpcSelfUpdate;
      if (state.managedEnv) {
        const runtimeVersion = globalThis.window?.__GPM_WEB_RUNTIME__?.version || "";
        state.selfUpdate = nextState.hpcSelfUpdate;
        state.evaluation = evaluatePreflightGate(state.managedEnv, state.selfUpdate, runtimeVersion);
        render();
      }
    }
  });

  void checkAll(false);
  return { checkAll };
}
