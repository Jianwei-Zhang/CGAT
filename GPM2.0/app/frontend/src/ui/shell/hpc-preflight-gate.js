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

const GITHUB_NEW_ISSUE_BASE = "https://github.com/Jianwei-Zhang/CGAT/issues/new";

function escapeHtml(value) {
  return String(value ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;");
}

export function buildPreflightFailureIssueUrl({ step, summary, logText, runtimeVersion, arch, hostname }) {
  const title = `[HPC Web] Startup ${step || "setup"} failed: ${String(summary || "unknown error").slice(0, 80)}`;
  const tail = String(logText || "").trim().slice(-2400);
  const body = [
    "### Summary",
    String(summary || "Preflight installation/update failed."),
    "",
    "### Environment",
    `- CGAT Web Version: ${runtimeVersion || "unknown"}`,
    `- Step: ${step || "unknown"}`,
    `- Arch / Host: ${arch || "unknown"} / ${hostname || "unknown"}`,
    "",
    "### Error Log",
    "```text",
    tail || "(no log output)",
    "```",
  ].join("\n");
  const url = `${GITHUB_NEW_ISSUE_BASE}?title=${encodeURIComponent(title)}&body=${encodeURIComponent(body)}`;
  return { title, body, url };
}

/**
 * Evaluate each preflight row independently so rows can transition from
 * spinning ("checking") -> green check ("ready") or action-needed ("missing" / "outdated")
 * as each backend probe resolves.
 */
export function evaluatePreflightGate(
  managedEnv,
  selfUpdate,
  runtimeVersion = "",
  { envChecked = managedEnv != null, toolChecked = selfUpdate != null } = {},
) {
  // Row 1: Environment manager (micromamba / mamba / conda)
  let rowManager;
  if (!envChecked) {
    rowManager = {
      id: "manager",
      labelZh: "环境管理工具 (micromamba)",
      labelEn: "Environment Manager (micromamba)",
      ok: false,
      status: "checking",
      detailZh: "检测中…",
      detailEn: "Checking…",
    };
  } else {
    const hasManager = Boolean(managedEnv?.hasCondaManager);
    const preferredMgr = managedEnv?.preferredManager || "";
    const mgrTool = (managedEnv?.envManagers || []).find((t) => t.name === preferredMgr)
      || (managedEnv?.envManagers || []).find((t) => ["micromamba", "mamba", "conda"].includes(t.name));
    const mgrVer = mgrTool?.version ? String(mgrTool.version).trim() : "";
    rowManager = {
      id: "manager",
      labelZh: "环境管理工具 (micromamba)",
      labelEn: "Environment Manager (micromamba)",
      ok: hasManager,
      status: hasManager ? "ready" : "missing",
      detailZh: hasManager ? `${preferredMgr || mgrTool?.name || "conda"}${mgrVer ? ` · ${mgrVer}` : ""}` : "未安装",
      detailEn: hasManager ? `${preferredMgr || mgrTool?.name || "conda"}${mgrVer ? ` · ${mgrVer}` : ""}` : "Not installed",
    };
  }

  // Row 2: CGAT runtime environment (exists AND aligned with latest conda-spec.txt)
  let rowEnv;
  if (!envChecked) {
    rowEnv = {
      id: "env",
      labelZh: "CGAT 运行环境 (cgat-server)",
      labelEn: "CGAT Runtime Environment (cgat-server)",
      ok: false,
      status: "checking",
      detailZh: "检测存在与版本对齐…",
      detailEn: "Checking existence & spec alignment…",
    };
  } else {
    const envInstalled = Boolean(managedEnv?.installed);
    const envNeedsUpdate = Boolean(managedEnv?.needsUpdate);
    const syncStatus = String(managedEnv?.syncStatus || (envInstalled ? "up_to_date" : "missing"));
    const drift = managedEnv?.drift || {};
    const expectedSha = drift.expectedSpecSha256 ? String(drift.expectedSpecSha256) : "";
    const installedSha = drift.installedSpecSha256 ? String(drift.installedSpecSha256) : "";
    const specAligned = !expectedSha || (installedSha && installedSha === expectedSha);
    const envOk = envInstalled
      && !envNeedsUpdate
      && syncStatus === "up_to_date"
      && specAligned
      && !(drift.missingCommands || []).length;

    const envStatus = envOk ? "ready" : (!envInstalled ? "missing" : "outdated");
    const shortExp = expectedSha.slice(0, 8);
    const shortInst = installedSha.slice(0, 8);
    let detailZh;
    let detailEn;
    if (envOk) {
      detailZh = shortInst ? `已对齐最新 (${shortInst})` : "已对齐最新";
      detailEn = shortInst ? `Aligned (${shortInst})` : "Aligned";
    } else if (!envInstalled) {
      detailZh = "未安装";
      detailEn = "Not installed";
    } else if (shortInst && shortExp && shortInst !== shortExp) {
      detailZh = `规格未对齐 (${shortInst} → ${shortExp})`;
      detailEn = `Spec drift (${shortInst} → ${shortExp})`;
    } else if ((drift.missingCommands || []).length > 0) {
      detailZh = `缺少 ${drift.missingCommands.length} 个依赖命令`;
      detailEn = `Missing ${drift.missingCommands.length} tools`;
    } else {
      detailZh = drift.reasons?.[0] || "未与最新环境对齐，需更新";
      detailEn = drift.reasons?.[0] || "Not aligned with latest spec";
    }

    rowEnv = {
      id: "env",
      labelZh: "CGAT 运行环境 (cgat-server)",
      labelEn: "CGAT Runtime Environment (cgat-server)",
      ok: envOk,
      status: envStatus,
      detailZh,
      detailEn,
    };
  }

  // Row 3: CGAT Web / CLI tool version
  let rowTool;
  if (!toolChecked) {
    rowTool = {
      id: "tool",
      labelZh: "CGAT 工具版本",
      labelEn: "CGAT Tool Version",
      ok: false,
      status: "checking",
      detailZh: "检查最新版本…",
      detailEn: "Checking latest release…",
    };
  } else {
    const curVer = selfUpdate?.currentVersion || runtimeVersion || "";
    const hasToolUpdate = Boolean(selfUpdate?.hasUpdate);
    rowTool = {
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
  }

  const rows = [rowManager, rowEnv, rowTool];
  const checkingAny = rows.some((r) => r.status === "checking");
  const needsInstall = !rowManager.ok && rowManager.status === "missing" || rowEnv.status === "missing";
  const needsUpdate = rowEnv.status === "outdated" || rowTool.status === "outdated";
  const actionMode = needsInstall && needsUpdate
    ? "install_and_update"
    : needsInstall
      ? "install"
      : needsUpdate
        ? "update"
        : "none";

  return {
    checkingAny,
    allReady: !checkingAny && rows.every((r) => r.ok),
    needsInstall,
    needsUpdate,
    actionMode,
    rows,
  };
}

export function renderPreflightGate(gateState, locale = "zh") {
  const isEn = locale === "en";
  if (gateState?.dismissed && !gateState?.restartRequired) {
    return "";
  }

  const evaluation = gateState?.evaluation || evaluatePreflightGate(null, null, "", { envChecked: false, toolChecked: false });
  const restartRequired = Boolean(gateState?.restartRequired);
  const closing = Boolean(gateState?.closing);
  const runningStep = gateState?.runningStep || "";
  const runningLabel = gateState?.runningLabel || "";
  const logText = gateState?.logText || "";
  const errorText = gateState?.error || "";
  const failureInfo = gateState?.failureInfo || null;
  const copiedFeedback = Boolean(gateState?.copiedFeedback);
  const busy = Boolean(runningStep || evaluation.checkingAny);

  const badgeFor = (row) => {
    const active =
      (runningStep === "install_micromamba" && row.id === "manager") ||
      ((runningStep === "install" || runningStep === "update_env") && row.id === "env") ||
      (runningStep === "self_update" && row.id === "tool");
    if (active) {
      const updating = runningStep === "update_env" || runningStep === "self_update";
      return {
        cls: "hpc-pill-info",
        text: updating ? (isEn ? "Updating…" : "更新中…") : (isEn ? "Installing…" : "安装中…"),
        iconHtml: `<span class="hpc-gate-spinner" aria-hidden="true"></span>`,
      };
    }
    if (row.status === "checking") {
      return {
        cls: "",
        text: isEn ? "Checking…" : "检测中…",
        iconHtml: `<span class="hpc-gate-spinner" aria-hidden="true"></span>`,
      };
    }
    if (row.ok) {
      return {
        cls: "hpc-pill-ok",
        text: row.id === "manager" ? (isEn ? "Ready" : "已就绪") : (isEn ? "Latest" : "已对齐最新"),
        iconHtml: `<span class="hpc-gate-icon is-ok" aria-hidden="true">✓</span>`,
      };
    }
    if (row.status === "missing") {
      return {
        cls: "hpc-pill-err",
        text: isEn ? "Not Installed" : "未安装",
        iconHtml: `<span class="hpc-gate-icon is-err" aria-hidden="true">!</span>`,
      };
    }
    return {
      cls: "hpc-pill-warn",
      text: isEn ? "Update Needed" : "需更新",
      iconHtml: `<span class="hpc-gate-icon is-warn" aria-hidden="true">↑</span>`,
    };
  };

  let primaryBtnHtml = "";
  if (restartRequired) {
    primaryBtnHtml = `<button type="button" class="button project-primary" data-hpc-gate-reload>${isEn ? "Refresh Page" : "刷新页面"}</button>`;
  } else if (evaluation.allReady) {
    primaryBtnHtml = `<span class="hpc-gate-ready-hint">${isEn ? "All checks passed, entering…" : "全部检查通过，正在进入…"}</span>`;
  } else if (runningStep) {
    const label = runningStep === "update_env" || runningStep === "self_update"
      ? (isEn ? "Updating…" : "更新中…")
      : (isEn ? "Installing…" : "安装中…");
    primaryBtnHtml = `<button type="button" class="button project-primary" data-hpc-gate-action disabled>${label}</button>`;
  } else if (evaluation.checkingAny) {
    primaryBtnHtml = `<button type="button" class="button ghost" disabled>${isEn ? "Checking…" : "正在检查…"}</button>`;
  } else if (evaluation.actionMode === "install") {
    primaryBtnHtml = `<button type="button" class="button project-primary" data-hpc-gate-action="install">${failureInfo ? (isEn ? "Retry Install" : "重试安装") : (isEn ? "Install" : "安装")}</button>`;
  } else if (evaluation.actionMode === "update") {
    primaryBtnHtml = `<button type="button" class="button project-primary" data-hpc-gate-action="update">${failureInfo ? (isEn ? "Retry Update" : "重试更新") : (isEn ? "Update" : "更新")}</button>`;
  } else if (evaluation.actionMode === "install_and_update") {
    primaryBtnHtml = `<button type="button" class="button project-primary" data-hpc-gate-action="install_and_update">${failureInfo ? (isEn ? "Retry" : "重试") : (isEn ? "Install & Update" : "安装并更新")}</button>`;
  }

  const issuePack = failureInfo
    ? buildPreflightFailureIssueUrl({
        step: failureInfo.step,
        summary: failureInfo.summary,
        logText: failureInfo.logText || logText,
        runtimeVersion: failureInfo.runtimeVersion,
        arch: failureInfo.arch,
        hostname: failureInfo.hostname,
      })
    : null;

  return `
    <div class="hpc-gate-overlay${closing ? " is-closing" : ""}" role="dialog" aria-modal="true" aria-labelledby="hpc-gate-title" data-hpc-preflight-gate>
      <div class="hpc-gate-dialog">
        <header class="hpc-gate-header">
          <h3 id="hpc-gate-title">${isEn ? "CGAT Preflight Check" : "CGAT 启动环境检查"}</h3>
          <p class="hpc-gate-subtitle">${isEn
            ? "Entering automatically once all checks turn green."
            : "全部检查通过且与最新版本对齐后将自动进入页面。"}</p>
        </header>

        <div class="hpc-gate-list" role="list">
          ${evaluation.rows.map((row) => {
            const b = badgeFor(row);
            return `
              <div class="hpc-gate-row" role="listitem" data-hpc-gate-row="${escapeHtml(row.id)}" data-status="${escapeHtml(row.status)}">
                ${b.iconHtml}
                <span class="hpc-gate-name">${escapeHtml(isEn ? row.labelEn : row.labelZh)}</span>
                <span class="hpc-gate-detail" title="${escapeHtml(isEn ? row.detailEn : row.detailZh)}">${escapeHtml(isEn ? row.detailEn : row.detailZh)}</span>
                <span class="hpc-pill ${b.cls}">${escapeHtml(b.text)}</span>
              </div>
            `;
          }).join("")}
        </div>

        ${failureInfo ? `
          <section class="hpc-gate-failure-panel" role="alert" data-hpc-gate-failure-panel>
            <div class="hpc-gate-failure-head">
              <strong>${isEn ? "Setup Failed" : "安装 / 更新失败"}</strong>
              <span class="hpc-pill hpc-pill-err">${escapeHtml(failureInfo.step || "error")}</span>
            </div>
            <p class="hpc-gate-failure-summary">${escapeHtml(failureInfo.summary || errorText)}</p>
            <pre class="hpc-log-pre hpc-gate-fail-pre">${escapeHtml(String(failureInfo.logText || logText || errorText).slice(-3000))}</pre>
            <div class="hpc-gate-failure-help">
              <span>${isEn
                ? "You can copy this error report and submit it to GitHub Issues — we will address it promptly."
                : "您可以复制下方报错信息并提交到 GitHub Issue，我们会尽快排查处理。"}</span>
              <div class="hpc-gate-failure-actions">
                <button type="button" class="button ghost" data-hpc-gate-copy-error>
                  ${copiedFeedback ? (isEn ? "✓ Copied" : "✓ 已复制") : (isEn ? "Copy Error" : "复制报错")}
                </button>
                <a class="button primary" href="${escapeHtml(issuePack.url)}" target="_blank" rel="noopener" data-hpc-gate-github-issue>
                  ${isEn ? "Submit GitHub Issue ↗" : "提交 GitHub Issue ↗"}
                </a>
              </div>
            </div>
          </section>
        ` : (errorText ? `<div class="spp-error hpc-gate-error">${escapeHtml(errorText)}</div>` : "")}

        ${restartRequired ? `
          <div class="hpc-gate-notice">
            ${isEn
              ? "CGAT binary updated on disk. Please restart `cgat` on the server, then click Refresh."
              : "新版 CGAT 已写入磁盘，请在服务器重启 `cgat` 进程后点击「刷新页面」。"}
          </div>
        ` : ""}

        ${(!failureInfo && (runningLabel || logText)) ? `
          <div class="hpc-gate-log-box">
            <div class="hpc-gate-log-head">
              <span>${escapeHtml(runningLabel || (isEn ? "Output" : "执行日志"))}</span>
              ${runningStep ? `<span class="hpc-pill hpc-pill-info">${isEn ? "Running" : "执行中"}</span>` : ""}
            </div>
            <pre class="hpc-log-pre hpc-gate-log-pre" data-hpc-gate-log>${escapeHtml(logText || (isEn ? "Waiting for output…" : "正在等待日志输出…"))}</pre>
          </div>
        ` : ""}

        <footer class="hpc-gate-footer">
          <button type="button" class="button ghost" data-hpc-gate-recheck ${busy || closing ? "disabled" : ""}>
            ${isEn ? "Re-check" : "重新检测"}
          </button>
          <div class="hpc-gate-actions">
            ${primaryBtnHtml}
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
    envChecked: false,
    toolChecked: false,
    managedEnv: null,
    selfUpdate: null,
    evaluation: evaluatePreflightGate(null, null, "", { envChecked: false, toolChecked: false }),
    runningStep: "",
    runningLabel: "",
    runningJobId: "",
    logText: "",
    error: "",
    failureInfo: null,
    copiedFeedback: false,
    restartRequired: false,
    closing: false,
    dismissed: false,
  };

  const setFailure = (step, summary, logTextOverride = "") => {
    const env = store.getState().hpcJobs?.environment || store.getState().hpcCapabilities?.environment || {};
    const runtimeVersion = globalThis.window?.__GPM_WEB_RUNTIME__?.version || "";
    state.error = summary;
    state.failureInfo = {
      step,
      summary,
      logText: logTextOverride || state.logText || summary,
      runtimeVersion,
      arch: env.arch || "",
      hostname: env.hostname || "",
    };
    state.copiedFeedback = false;
  };

  let activeRunToken = 0;
  let closeTimer = null;

  const render = () => {
    const locale = store.getState().locale || "zh";
    container.innerHTML = renderPreflightGate(state, locale);
    const logPre = container.querySelector("[data-hpc-gate-log]");
    if (logPre) {
      logPre.scrollTop = logPre.scrollHeight;
    }
  };

  const recompute = () => {
    const runtimeVersion = globalThis.window?.__GPM_WEB_RUNTIME__?.version || "";
    state.evaluation = evaluatePreflightGate(state.managedEnv, state.selfUpdate, runtimeVersion, {
      envChecked: state.envChecked,
      toolChecked: state.toolChecked,
    });
    if (state.managedEnv) {
      const prevJobs = store.getState().hpcJobs || {};
      store.setState({ hpcJobs: { ...prevJobs, managedEnv: state.managedEnv } });
    }
    if (state.selfUpdate) {
      store.setState({ hpcSelfUpdate: state.selfUpdate });
    }
    if (state.evaluation.allReady && !state.restartRequired && !state.runningStep) {
      if (!state.dismissed && !state.closing) {
        clearTimeout(closeTimer);
        // Brief pause so user clearly sees all 3 rows turn from spinner to green ✓ before auto-closing
        closeTimer = setTimeout(() => {
          state.closing = true;
          render();
          closeTimer = setTimeout(() => {
            state.dismissed = true;
            state.closing = false;
            render();
          }, 220);
        }, 420);
      }
    } else {
      clearTimeout(closeTimer);
      state.closing = false;
      if (!state.evaluation.allReady || state.restartRequired) {
        state.dismissed = false;
      }
    }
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
      const res = await getHpcJob(jobId).catch(() => null);
      const job = res?.job || res;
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
    clearTimeout(closeTimer);
    state.closing = false;
    state.dismissed = false;
    state.envChecked = false;
    state.toolChecked = false;
    state.error = "";
    state.failureInfo = null;
    recompute();
    render();

    const envPromise = fetchManagedEnvStatus()
      .then((managedEnv) => {
        state.managedEnv = managedEnv;
        state.envChecked = true;
        recompute();
        render();
      })
      .catch((err) => {
        state.envChecked = true;
        setFailure("check_env", err?.message || String(err));
        recompute();
        render();
      });

    const toolPromise = fetchSelfUpdateStatus(forceUpdateCheck)
      .then((selfUpdate) => {
        state.selfUpdate = selfUpdate;
        state.toolChecked = true;
        recompute();
        render();
      })
      .catch(() => {
        state.selfUpdate = null;
        state.toolChecked = true;
        recompute();
        render();
      });

    await Promise.all([envPromise, toolPromise]);

    // Auto-attach if an env install/update job is already running on the server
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
          setFailure(state.runningStep || "env_install", `任务执行未成功（${finalJob?.state || "unknown"}），请查看下方报错日志。`);
        }
        state.managedEnv = await fetchManagedEnvStatus().catch(() => state.managedEnv);
        state.selfUpdate = await fetchSelfUpdateStatus(false).catch(() => state.selfUpdate);
        recompute();
        render();
      }
    }
  };

  const runRemediation = async () => {
    const runToken = ++activeRunToken;
    state.error = "";
    state.failureInfo = null;
    state.logText = "";
    try {
      // 1) Install micromamba if missing
      if (!state.managedEnv?.hasCondaManager) {
        state.runningStep = "install_micromamba";
        state.runningLabel = "正在安装环境管理工具 (micromamba)…";
        render();
        const res = await runManagedEnvAction({ action: "install_micromamba", runOnLocal: true });
        state.runningJobId = res.job.id;
        const job = await waitForJob(res.job.id, runToken);
        if (runToken !== activeRunToken) return;
        if (job?.state !== "succeeded") {
          setFailure("install_micromamba", `micromamba 安装失败（状态：${job?.state || "unknown"}）`);
          state.runningStep = "";
          render();
          return;
        }
        state.managedEnv = await fetchManagedEnvStatus();
        recompute();
        render();
      }

      // 2) Install or update cgat-server environment to align with latest spec
      const envRow = state.evaluation.rows.find((r) => r.id === "env");
      if (state.managedEnv?.hasCondaManager && envRow && !envRow.ok) {
        const isUpdate = envRow.status === "outdated";
        state.runningStep = isUpdate ? "update_env" : "install";
        state.runningLabel = isUpdate
          ? "正在将 cgat-server 环境更新至最新规格…"
          : "正在安装 CGAT 运行环境 (cgat-server)…";
        state.logText = "";
        render();
        const res = await runManagedEnvAction({
          action: isUpdate ? "update_env" : "install",
          manager: "auto",
          runOnLocal: true,
        });
        state.runningJobId = res.job.id;
        const job = await waitForJob(res.job.id, runToken);
        if (runToken !== activeRunToken) return;
        if (job?.state !== "succeeded") {
          setFailure(
            isUpdate ? "update_env" : "install_cgat_server",
            `cgat-server 环境${isUpdate ? "更新" : "安装"}失败（状态：${job?.state || "unknown"}）`,
          );
          state.runningStep = "";
          render();
          return;
        }
        state.managedEnv = await fetchManagedEnvStatus();
        recompute();
        render();
      }

      // 3) Online self-update CGAT tool if newer version exists
      if (state.selfUpdate?.hasUpdate) {
        state.runningStep = "self_update";
        state.runningLabel = `正在更新 CGAT 至 v${state.selfUpdate.latestVersion}…`;
        state.logText = "";
        render();
        const res = await applySelfUpdate({ source: "auto" });
        state.runningJobId = res.job.id;
        const job = await waitForJob(res.job.id, runToken);
        if (runToken !== activeRunToken) return;
        if (job?.state !== "succeeded") {
          setFailure("self_update", `CGAT 在线更新失败（状态：${job?.state || "unknown"}）`);
          state.runningStep = "";
          render();
          return;
        }
        state.restartRequired = true;
      }

      state.runningStep = "";
      state.runningLabel = "";
      state.runningJobId = "";
      state.managedEnv = await fetchManagedEnvStatus().catch(() => state.managedEnv);
      state.selfUpdate = await fetchSelfUpdateStatus(false).catch(() => state.selfUpdate);
      recompute();
    } catch (err) {
      setFailure(state.runningStep || "setup", err?.message || String(err));
      state.runningStep = "";
    }
    render();
  };

  container.addEventListener("click", (event) => {
    if (event.target.closest("[data-hpc-gate-copy-error]") && state.failureInfo) {
      const pack = buildPreflightFailureIssueUrl({
        ...state.failureInfo,
        logText: state.failureInfo.logText || state.logText,
      });
      const text = `${pack.title}\n\n${pack.body}`;
      const done = () => {
        state.copiedFeedback = true;
        render();
        setTimeout(() => {
          state.copiedFeedback = false;
          render();
        }, 2000);
      };
      if (globalThis.navigator?.clipboard?.writeText) {
        void globalThis.navigator.clipboard.writeText(text).then(done).catch(() => {});
      } else {
        try {
          const ta = doc.createElement("textarea");
          ta.value = text;
          doc.body.append(ta);
          ta.select();
          doc.execCommand?.("copy");
          ta.remove();
          done();
        } catch {}
      }
      return;
    }
    if (event.target.closest("[data-hpc-gate-recheck]")) {
      void checkAll(true);
      return;
    }
    if (event.target.closest("[data-hpc-gate-action]")) {
      void runRemediation();
      return;
    }
    if (event.target.closest("[data-hpc-gate-reload]")) {
      globalThis.location?.reload?.();
    }
  });

  // If backend pushes a new version notification later, re-show the gate cleanly
  let lastLocale = store.getState().locale;
  let lastPush = store.getState().hpcSelfUpdate;
  store.subscribe((nextState) => {
    if (nextState.locale !== lastLocale) {
      lastLocale = nextState.locale;
      render();
    }
    if (
      nextState.hpcSelfUpdate &&
      nextState.hpcSelfUpdate !== lastPush &&
      state.envChecked &&
      state.toolChecked &&
      !state.runningStep
    ) {
      lastPush = nextState.hpcSelfUpdate;
      state.selfUpdate = nextState.hpcSelfUpdate;
      recompute();
      render();
    }
  });

  void checkAll(false);
  return { checkAll };
}
