import {
  applySelfUpdate,
  detectSchedulers,
  fetchManagedEnvStatus,
  fetchSelfUpdateStatus,
  getHpcJob,
  listHpcJobs,
  listSchedulerProfiles,
  pollHpcJobs,
  readHpcJobLog,
  redetectSchedulers,
  runManagedEnvAction,
  saveSchedulerProfile,
} from "../../services/hpc-web-client.js";

const GITHUB_NEW_ISSUE_BASE = "https://github.com/Jianwei-Zhang/CGAT/issues/new";

const CLUSTER_KINDS = ["lsf", "donau", "slurm", "pbs", "sge"];

const SCHEDULER_LABELS = {
  donau: { zh: "Huawei Donau (dsub)", en: "Huawei Donau (dsub)" },
  slurm: { zh: "Slurm (sbatch)", en: "Slurm (sbatch)" },
  lsf: { zh: "IBM LSF (bsub)", en: "IBM LSF (bsub)" },
  pbs: { zh: "PBS Pro / Torque (qsub)", en: "PBS Pro / Torque (qsub)" },
  sge: { zh: "Grid Engine (qsub)", en: "Grid Engine (qsub)" },
  local: { zh: "本机直接运行 (Local)", en: "Local Execution" },
  custom: { zh: "自定义调度命令", en: "Custom Command" },
  manual: { zh: "暂不配置（留空）", en: "Unconfigured (Manual)" },
};

function isClusterKind(kind) {
  return CLUSTER_KINDS.includes(String(kind || "").toLowerCase());
}

function schedulerKindLabel(kind, isEn = false) {
  const entry = SCHEDULER_LABELS[String(kind || "").toLowerCase()];
  if (!entry) return String(kind || "Unknown");
  return isEn ? entry.en : entry.zh;
}

function escapeHtml(value) {
  return String(value ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;");
}

function buildEditorDraftFromProfile(profile, environment) {
  const detectedClusters = (environment?.detectedSchedulers || []).filter((d) => isClusterKind(d.kind));
  const detectedPrimary = detectedClusters[0] || null;
  const kind = String(profile?.kind || environment?.defaultScheduler || "local").toLowerCase();
  const mode = isClusterKind(kind)
    ? "cluster"
    : kind === "custom"
      ? "custom"
      : kind === "manual"
        ? "manual"
        : "local";
  const clusterKind = isClusterKind(kind) ? kind : (detectedPrimary?.kind || "lsf");
  const fallbackQueue = detectedClusters.find((d) => d.kind === clusterKind)?.queues?.[0] || "";
  return {
    id: profile?.id || "",
    mode,
    clusterKind,
    name: profile?.name || "",
    queue: profile?.queue ?? fallbackQueue,
    cpus: profile?.cpus ?? (mode === "local" ? Math.min(Math.max(Math.floor((environment?.cpuCount || 8) / 2), 1), 32) : 16),
    memoryGb: profile?.memoryGb ?? (clusterKind === "lsf" || mode === "local" || mode === "manual" ? 0 : 64),
    walltime: profile?.walltime ?? (clusterKind === "lsf" || mode === "local" || mode === "manual" ? "" : "24:00:00"),
    account: profile?.account || "",
    condaEnv: profile?.condaEnv || "cgat-server",
    extraDirectivesText: Array.isArray(profile?.extraDirectives) ? profile.extraDirectives.join("\n") : "",
    submitCmd: profile?.custom?.submitCmd || "sbatch {{script}}",
    statusCmd: profile?.custom?.statusCmd || "",
    cancelCmd: profile?.custom?.cancelCmd || "",
    jobIdRegex: profile?.custom?.jobIdRegex || "([A-Za-z0-9_.-]+)",
  };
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
 * spinning ("checking") -> green check ("ready") or action-needed ("missing" / "outdated" / "needs_config")
 * as each backend probe resolves.
 */
export function evaluatePreflightGate(
  managedEnv,
  selfUpdate,
  runtimeVersion = "",
  {
    envChecked = managedEnv != null,
    toolChecked = selfUpdate != null,
    schedulerChecked = true,
    schedulerInfo = null,
  } = {},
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

  // Row 4: Job Scheduler Detection / Alignment (included whenever scheduler probing is active or supplied)
  let rowScheduler = null;
  if (!schedulerChecked) {
    rowScheduler = {
      id: "scheduler",
      labelZh: "作业调度系统",
      labelEn: "Job Scheduler",
      ok: false,
      status: "checking",
      detailZh: "识别作业调度系统…",
      detailEn: "Detecting job scheduler…",
      editable: false,
    };
  } else if (schedulerInfo) {
    const env = schedulerInfo.environment || {};
    const profiles = schedulerInfo.profiles || [];
    const defaultProfile = schedulerInfo.defaultProfile
      || profiles.find((p) => p.isDefault)
      || profiles[0]
      || null;
    const kind = String(defaultProfile?.kind || env.defaultScheduler || "local").toLowerCase();
    const detectedClusters = (env.detectedSchedulers || []).filter((d) => isClusterKind(d.kind));
    const configured = Boolean(schedulerInfo.configured || isClusterKind(kind));

    if (!configured) {
      rowScheduler = {
        id: "scheduler",
        labelZh: "作业调度系统",
        labelEn: "Job Scheduler",
        ok: false,
        status: "needs_config",
        detailZh: "未识别到集群调度器（仅用于作业提交，可留空）",
        detailEn: "No cluster scheduler detected (jobs only; optional)",
        editable: true,
      };
    } else if (kind === "manual") {
      rowScheduler = {
        id: "scheduler",
        labelZh: "作业调度系统",
        labelEn: "Job Scheduler",
        ok: true,
        status: "skipped",
        detailZh: "已留空（提交作业时需手动填写命令）",
        detailEn: "Left empty (enter submit command manually for jobs)",
        editable: true,
      };
    } else if (kind === "local") {
      rowScheduler = {
        id: "scheduler",
        labelZh: "作业调度系统",
        labelEn: "Job Scheduler",
        ok: true,
        status: "ready",
        detailZh: "本机直接运行（无调度系统）",
        detailEn: "Local execution (no scheduler)",
        editable: true,
      };
    } else if (kind === "custom") {
      const cmdPreview = String(defaultProfile?.custom?.submitCmd || "").trim().slice(0, 32);
      rowScheduler = {
        id: "scheduler",
        labelZh: "作业调度系统",
        labelEn: "Job Scheduler",
        ok: true,
        status: "ready",
        detailZh: cmdPreview ? `自定义 · ${cmdPreview}` : "自定义调度命令",
        detailEn: cmdPreview ? `Custom · ${cmdPreview}` : "Custom command",
        editable: true,
      };
    } else {
      const detectedMatch = detectedClusters.some((d) => String(d.kind).toLowerCase() === kind);
      const q = String(defaultProfile?.queue || "").trim();
      rowScheduler = {
        id: "scheduler",
        labelZh: "作业调度系统",
        labelEn: "Job Scheduler",
        ok: true,
        status: "ready",
        detailZh: `${detectedMatch ? "已识别" : "已配置"} ${schedulerKindLabel(kind, false)}${q ? ` · 队列 ${q}` : ""}`,
        detailEn: `${detectedMatch ? "Detected" : "Configured"} ${schedulerKindLabel(kind, true)}${q ? ` · queue ${q}` : ""}`,
        editable: true,
        detectedMatch,
      };
    }
  }

  const rows = rowScheduler ? [rowManager, rowEnv, rowTool, rowScheduler] : [rowManager, rowEnv, rowTool];
  const checkingAny = rows.some((r) => r.status === "checking");
  const needsInstall = (!rowManager.ok && rowManager.status === "missing") || rowEnv.status === "missing";
  const needsUpdate = rowEnv.status === "outdated" || rowTool.status === "outdated";
  const needsSchedulerConfirm = Boolean(rowScheduler && !rowScheduler.ok && rowScheduler.status === "needs_config");
  const actionMode = needsInstall && needsUpdate
    ? "install_and_update"
    : needsInstall
      ? "install"
      : needsUpdate
        ? "update"
        : needsSchedulerConfirm
          ? "configure_scheduler"
          : "none";

  return {
    checkingAny,
    allReady: !checkingAny && rows.every((r) => r.ok),
    needsInstall,
    needsUpdate,
    needsSchedulerConfirm,
    actionMode,
    rows,
  };
}

function renderSchedulerEditorView(gateState, isEn) {
  const draft = gateState.schedulerDraft || buildEditorDraftFromProfile(
    gateState.schedulerInfo?.defaultProfile,
    gateState.schedulerInfo?.environment,
  );
  const env = gateState.schedulerInfo?.environment || {};
  const detectedClusters = (env.detectedSchedulers || []).filter((d) => isClusterKind(d.kind));
  const selectedDetected = detectedClusters.find((d) => String(d.kind).toLowerCase() === draft.clusterKind) || null;
  const detectedQueues = selectedDetected?.queues || [];
  const saving = Boolean(gateState.schedulerSaving);
  const redetecting = Boolean(gateState.schedulerRedetecting);
  const openedManually = Boolean(gateState.openedManually);

  const detectedSummary = detectedClusters.length > 0
    ? detectedClusters
        .map((d) => `${schedulerKindLabel(d.kind, isEn)}${d.queues?.length ? ` (${d.queues.slice(0, 4).join(", ")})` : ""}`)
        .join(" / ")
    : (isEn
      ? "No cluster scheduler (Slurm / LSF / Donau / PBS / SGE) detected on this host."
      : "当前主机未检测到常见集群调度器（Slurm / LSF / Donau / PBS / SGE）。");

  const modes = [
    { id: "cluster", zh: "集群调度器", en: "Cluster" },
    { id: "local", zh: "本机直接运行", en: "Local" },
    { id: "custom", zh: "自定义命令", en: "Custom" },
    { id: "manual", zh: "暂不配置（留空）", en: "Leave Empty" },
  ];

  return `
    <div class="hpc-gate-dialog hpc-gate-scheduler-dialog" data-hpc-gate-scheduler-editor>
      <header class="hpc-gate-header hpc-gate-sched-head">
        <div>
          <h3 id="hpc-gate-title">${isEn ? "Job Scheduler Setup" : "作业调度系统配置"}</h3>
          <p class="hpc-gate-subtitle">${isEn
            ? "Used only when submitting compute jobs. You can edit, customize, or leave it empty."
            : "仅服务于后续作业提交；可对齐识别结果、自定义命令，或留空待提交时手写。"}</p>
        </div>
        <button type="button" class="button ghost hpc-btn-xs" data-hpc-gate-redetect-scheduler ${redetecting || saving ? "disabled" : ""}>
          ${redetecting ? (isEn ? "Detecting…" : "识别中…") : (isEn ? "Re-detect" : "重新识别")}
        </button>
      </header>

      <div class="hpc-gate-detect-strip">
        <span class="hpc-gate-detect-label">${isEn ? "Detected:" : "自动识别："}</span>
        <span class="hpc-gate-detect-value">${escapeHtml(detectedSummary)}</span>
      </div>

      <div class="hpc-segmented hpc-gate-mode-tabs" role="tablist">
        ${modes.map((m) => `
          <button type="button" class="hpc-seg-btn${draft.mode === m.id ? " is-active" : ""}" data-hpc-gate-sched-mode="${m.id}">
            ${isEn ? m.en : m.zh}
          </button>
        `).join("")}
      </div>

      <div class="hpc-gate-sched-body">
        ${draft.mode === "cluster" ? `
          <div class="hpc-gate-sched-grid-2">
            <label class="hpc-field">
              <span>${isEn ? "Scheduler Type" : "调度器类型"}</span>
              <select data-hpc-gate-sched-field="clusterKind">
                ${CLUSTER_KINDS.map((k) => {
                  const found = detectedClusters.some((d) => String(d.kind).toLowerCase() === k);
                  return `<option value="${k}" ${draft.clusterKind === k ? "selected" : ""}>${escapeHtml(schedulerKindLabel(k, isEn))}${found ? (isEn ? " · Detected" : " · 已识别") : ""}</option>`;
                }).join("")}
              </select>
            </label>
            <label class="hpc-field">
              <span>${isEn ? "Default Queue / Partition" : "默认队列 / 分区"}</span>
              <input type="text" data-hpc-gate-sched-field="queue" value="${escapeHtml(draft.queue || "")}" placeholder="${isEn ? "e.g. normal, arm, gpu" : "例如 normal、arm、gpu"}" />
            </label>
          </div>
          ${detectedQueues.length > 0 ? `
            <div class="hpc-gate-queue-chips">
              <span class="hpc-gate-chips-label">${isEn ? "Detected queues:" : "可选队列："}</span>
              ${detectedQueues.slice(0, 12).map((q) => `
                <button type="button" class="hpc-gate-chip${draft.queue === q ? " is-selected" : ""}" data-hpc-gate-pick-queue="${escapeHtml(q)}">${escapeHtml(q)}</button>
              `).join("")}
            </div>
          ` : ""}
          <div class="hpc-gate-sched-grid-3">
            <label class="hpc-field">
              <span>${isEn ? "Default CPUs" : "默认核数 (CPU)"}</span>
              <input type="number" min="1" max="512" data-hpc-gate-sched-field="cpus" value="${escapeHtml(draft.cpus ?? 16)}" />
            </label>
            <label class="hpc-field">
              <span>${isEn ? "Memory (GB, 0=omit)" : "默认内存 (GB，0 不指定)"}</span>
              <input type="number" min="0" max="4096" data-hpc-gate-sched-field="memoryGb" value="${escapeHtml(draft.memoryGb ?? 0)}" />
            </label>
            <label class="hpc-field">
              <span>${isEn ? "Walltime (optional)" : "默认时长 (可留空)"}</span>
              <input type="text" data-hpc-gate-sched-field="walltime" value="${escapeHtml(draft.walltime || "")}" placeholder="24:00:00" />
            </label>
          </div>
          <label class="hpc-field">
            <span>${isEn ? "Extra Directives (one per line, optional)" : "额外调度指令（每行一条，可选）"}</span>
            <textarea rows="2" data-hpc-gate-sched-field="extraDirectivesText" placeholder="${isEn ? "#SBATCH --gres=gpu:1" : "例如 #BSUB -R \"span[hosts=1]\""}">${escapeHtml(draft.extraDirectivesText || "")}</textarea>
          </label>
        ` : ""}

        ${draft.mode === "local" ? `
          <div class="hpc-gate-info-note">
            ${isEn
              ? "Runs jobs directly on this Linux server without a cluster scheduler. Suitable for standalone workstations or dedicated servers."
              : "直接在当前服务器运行作业，不依赖集群调度系统；适合独立服务器或单机工作站。"}
          </div>
          <div class="hpc-gate-sched-grid-2">
            <label class="hpc-field">
              <span>${isEn ? "Default CPUs" : "默认核数 (CPU)"}</span>
              <input type="number" min="1" max="512" data-hpc-gate-sched-field="cpus" value="${escapeHtml(draft.cpus ?? 8)}" />
            </label>
            <label class="hpc-field">
              <span>${isEn ? "Memory Limit (GB, 0=unlimited)" : "内存上限 (GB，0 不限)"}</span>
              <input type="number" min="0" max="4096" data-hpc-gate-sched-field="memoryGb" value="${escapeHtml(draft.memoryGb ?? 0)}" />
            </label>
          </div>
        ` : ""}

        ${draft.mode === "custom" ? `
          <label class="hpc-field">
            <span>${isEn ? "Submit Command Template (required)" : "自定义提交命令模板（必填）"}</span>
            <input type="text" data-hpc-gate-sched-field="submitCmd" value="${escapeHtml(draft.submitCmd || "")}" placeholder="bsub -q {{queue}} -n {{cpus}} < {{script}}" />
            <small class="hpc-field-hint">${isEn
              ? "Placeholders: {{script}}, {{queue}}, {{cpus}}, {{memory_gb}}, {{stdout}}, {{stderr}}"
              : "可用占位符：{{script}}（脚本路径）、{{queue}}、{{cpus}}、{{memory_gb}}、{{stdout}}、{{stderr}}"}</small>
          </label>
          <div class="hpc-gate-sched-grid-2">
            <label class="hpc-field">
              <span>${isEn ? "Status Command (optional)" : "查状态命令（可选，留空自动追踪）"}</span>
              <input type="text" data-hpc-gate-sched-field="statusCmd" value="${escapeHtml(draft.statusCmd || "")}" placeholder="squeue -j {{job_id}} -h -o %T" />
            </label>
            <label class="hpc-field">
              <span>${isEn ? "Cancel Command (optional)" : "取消作业命令（可选）"}</span>
              <input type="text" data-hpc-gate-sched-field="cancelCmd" value="${escapeHtml(draft.cancelCmd || "")}" placeholder="scancel {{job_id}}" />
            </label>
          </div>
          <div class="hpc-gate-sched-grid-3">
            <label class="hpc-field">
              <span>${isEn ? "Default Queue" : "默认队列"}</span>
              <input type="text" data-hpc-gate-sched-field="queue" value="${escapeHtml(draft.queue || "")}" placeholder="normal" />
            </label>
            <label class="hpc-field">
              <span>${isEn ? "Default CPUs" : "默认核数"}</span>
              <input type="number" min="1" max="512" data-hpc-gate-sched-field="cpus" value="${escapeHtml(draft.cpus ?? 16)}" />
            </label>
            <label class="hpc-field">
              <span>${isEn ? "Memory (GB)" : "内存 (GB)"}</span>
              <input type="number" min="0" max="4096" data-hpc-gate-sched-field="memoryGb" value="${escapeHtml(draft.memoryGb ?? 0)}" />
            </label>
          </div>
        ` : ""}

        ${draft.mode === "manual" ? `
          <div class="hpc-gate-info-note is-warn">
            <strong>${isEn ? "Leave Scheduler Empty (Manual Submission)" : "暂不配置调度系统（留空）"}</strong>
            <p>${isEn
              ? "Job scheduler settings are only used for job submission. Leaving this empty will not block browsing or editing projects; when submitting a job later, you can type your own submit command directly (or use the generated script)."
              : "作业调度配置仅服务于作业提交，不影响进入页面查看、整理项目或组装工作台操作。留空后，后续提交作业时需要您手动写下提交命令（也可随时返回此处重新配置）。"}</p>
          </div>
        ` : ""}
      </div>

      ${gateState.error ? `<div class="spp-error hpc-gate-error">${escapeHtml(gateState.error)}</div>` : ""}

      <footer class="hpc-gate-footer">
        <button type="button" class="button ghost" data-hpc-gate-sched-cancel ${saving ? "disabled" : ""}>
          ${openedManually ? (isEn ? "Cancel" : "取消") : (isEn ? "← Back" : "← 返回检查")}
        </button>
        <div class="hpc-gate-actions">
          <button type="button" class="button project-primary" data-hpc-gate-sched-save ${saving ? "disabled" : ""}>
            ${saving ? (isEn ? "Saving…" : "保存中…") : (draft.mode === "manual" ? (isEn ? "Save as Empty" : "确认留空") : (isEn ? "Save & Align" : "保存并对齐"))}
          </button>
        </div>
      </footer>
    </div>
  `;
}

export function renderPreflightGate(gateState, locale = "zh") {
  const isEn = locale === "en";
  if (gateState?.dismissed && !gateState?.restartRequired) {
    return "";
  }

  const closing = Boolean(gateState?.closing);
  if (gateState?.schedulerEditorOpen) {
    return `
      <div class="hpc-gate-overlay${closing ? " is-closing" : ""}" role="dialog" aria-modal="true" aria-labelledby="hpc-gate-title" data-hpc-preflight-gate>
        ${renderSchedulerEditorView(gateState, isEn)}
      </div>
    `;
  }

  const evaluation = gateState?.evaluation || evaluatePreflightGate(null, null, "", {
    envChecked: false,
    toolChecked: false,
    schedulerChecked: false,
  });
  const restartRequired = Boolean(gateState?.restartRequired);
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
    if (row.id === "scheduler") {
      if (row.status === "skipped") {
        return {
          cls: "",
          text: isEn ? "Empty" : "已留空",
          iconHtml: `<span class="hpc-gate-icon is-ok" aria-hidden="true">✓</span>`,
        };
      }
      if (row.status === "needs_config") {
        return {
          cls: "hpc-pill-warn",
          text: isEn ? "Unrecognized" : "未识别",
          iconHtml: `<span class="hpc-gate-icon is-warn" aria-hidden="true">!</span>`,
        };
      }
      return {
        cls: "hpc-pill-ok",
        text: row.detectedMatch ? (isEn ? "Detected" : "已识别") : (isEn ? "Configured" : "已配置"),
        iconHtml: `<span class="hpc-gate-icon is-ok" aria-hidden="true">✓</span>`,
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
  } else if (evaluation.actionMode === "configure_scheduler") {
    primaryBtnHtml = `
      <button type="button" class="button ghost" data-hpc-gate-scheduler-skip>${isEn ? "Leave Empty & Enter" : "暂不配置，进入"}</button>
      <button type="button" class="button project-primary" data-hpc-gate-edit-scheduler>${isEn ? "Configure Scheduler" : "配置调度器"}</button>
    `;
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
                <span class="hpc-gate-row-end">
                  ${row.editable && !runningStep ? `
                    <button type="button" class="button ghost hpc-btn-xs" data-hpc-gate-edit-scheduler>
                      ${row.status === "needs_config" ? (isEn ? "Configure" : "配置") : (isEn ? "Edit" : "编辑")}
                    </button>
                  ` : ""}
                  <span class="hpc-pill ${b.cls}">${escapeHtml(b.text)}</span>
                </span>
              </div>
            `;
          }).join("")}
        </div>

        ${evaluation.needsSchedulerConfirm && !runningStep && !failureInfo ? `
          <div class="hpc-gate-info-note">
            ${isEn
              ? "Scheduler configuration is only used for submitting jobs. You can configure local/custom execution now, or leave it empty and enter commands manually when submitting jobs later."
              : "提示：作业调度系统仅服务于后续作业提交。如无法识别，可直接点「暂不配置，进入」留空，后续提交作业时再手动填写提交命令。"}
          </div>
        ` : ""}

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
    schedulerChecked: false,
    managedEnv: null,
    selfUpdate: null,
    schedulerInfo: null,
    schedulerEditorOpen: false,
    schedulerDraft: null,
    schedulerSaving: false,
    schedulerRedetecting: false,
    openedManually: false,
    evaluation: evaluatePreflightGate(null, null, "", {
      envChecked: false,
      toolChecked: false,
      schedulerChecked: false,
    }),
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
    const env = state.schedulerInfo?.environment || store.getState().hpcJobs?.environment || store.getState().hpcCapabilities?.environment || {};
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

  const syncSchedulerToStore = () => {
    if (!state.schedulerInfo) return;
    const prevJobs = store.getState().hpcJobs || {};
    store.setState({
      hpcJobs: {
        ...prevJobs,
        environment: state.schedulerInfo.environment || prevJobs.environment,
        profiles: state.schedulerInfo.profiles || prevJobs.profiles,
      },
    });
  };

  const recompute = () => {
    const runtimeVersion = globalThis.window?.__GPM_WEB_RUNTIME__?.version || "";
    state.evaluation = evaluatePreflightGate(state.managedEnv, state.selfUpdate, runtimeVersion, {
      envChecked: state.envChecked,
      toolChecked: state.toolChecked,
      schedulerChecked: state.schedulerChecked,
      schedulerInfo: state.schedulerInfo,
    });
    if (state.managedEnv) {
      const prevJobs = store.getState().hpcJobs || {};
      store.setState({ hpcJobs: { ...prevJobs, managedEnv: state.managedEnv } });
    }
    if (state.selfUpdate) {
      store.setState({ hpcSelfUpdate: state.selfUpdate });
    }
    syncSchedulerToStore();

    if (
      state.evaluation.allReady
      && !state.restartRequired
      && !state.runningStep
      && !state.schedulerEditorOpen
      && !state.openedManually
    ) {
      if (!state.dismissed && !state.closing) {
        clearTimeout(closeTimer);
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
      if (!state.evaluation.allReady || state.restartRequired || state.schedulerEditorOpen) {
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

  const fetchSchedulerSnapshot = async () => {
    const [detectRes, profRes] = await Promise.all([
      detectSchedulers(),
      listSchedulerProfiles().catch(() => ({ items: [] })),
    ]);
    const profiles = profRes?.items || [];
    const defaultProfile = detectRes?.defaultProfile
      || profRes?.defaultProfile
      || profiles.find((p) => p.isDefault)
      || profiles[0]
      || null;
    const configured = Boolean(
      detectRes?.schedulerConfigured ?? profRes?.schedulerConfigured ?? false,
    );
    return {
      environment: detectRes?.environment || null,
      profiles,
      defaultProfile,
      configured,
    };
  };

  const checkAll = async (forceUpdateCheck = false) => {
    clearTimeout(closeTimer);
    state.closing = false;
    state.dismissed = false;
    state.openedManually = false;
    state.schedulerEditorOpen = false;
    state.envChecked = false;
    state.toolChecked = false;
    state.schedulerChecked = false;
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

    const schedulerPromise = fetchSchedulerSnapshot()
      .then((info) => {
        state.schedulerInfo = info;
        state.schedulerChecked = true;
        recompute();
        render();
      })
      .catch(() => {
        state.schedulerInfo = {
          environment: null,
          profiles: [],
          defaultProfile: null,
          configured: true,
        };
        state.schedulerChecked = true;
        recompute();
        render();
      });

    await Promise.all([envPromise, toolPromise, schedulerPromise]);

    // Auto-attach if an env install/update job is already running on the server
    if (!state.evaluation.allReady && !state.runningStep && !state.schedulerEditorOpen) {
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

  const openSchedulerEditor = async ({ manual = false } = {}) => {
    clearTimeout(closeTimer);
    state.closing = false;
    state.dismissed = false;
    state.error = "";
    if (manual) {
      state.openedManually = true;
    }
    if (!state.schedulerInfo || manual) {
      try {
        state.schedulerInfo = await fetchSchedulerSnapshot();
        state.schedulerChecked = true;
      } catch {
        // Keep existing snapshot if available
      }
    }
    state.schedulerDraft = buildEditorDraftFromProfile(
      state.schedulerInfo?.defaultProfile,
      state.schedulerInfo?.environment,
    );
    state.schedulerEditorOpen = true;
    render();
  };

  const readLiveSchedulerDraft = () => {
    const cur = { ...(state.schedulerDraft || {}) };
    container.querySelectorAll("[data-hpc-gate-sched-field]").forEach((el) => {
      const key = el.dataset.hpcGateSchedField;
      if (!key) return;
      if (key === "cpus" || key === "memoryGb") {
        cur[key] = Number(el.value || 0);
      } else {
        cur[key] = el.value;
      }
    });
    return cur;
  };

  const persistSchedulerChoice = async (draft) => {
    const isEn = store.getState().locale === "en";
    const env = state.schedulerInfo?.environment || {};
    const existing = state.schedulerInfo?.defaultProfile || null;
    const mode = draft.mode || "local";

    let kind = "local";
    let name = isEn ? "Local Execution" : "本机直接运行 (Local)";
    let custom = null;
    let queue = "";
    let cpus = Math.max(1, Number(draft.cpus) || 8);
    let memoryGb = Math.max(0, Number(draft.memoryGb) || 0);
    let walltime = "";
    let extraDirectives = [];

    if (mode === "cluster") {
      kind = isClusterKind(draft.clusterKind) ? draft.clusterKind : "lsf";
      name = `${schedulerKindLabel(kind, isEn)}${draft.queue ? ` · ${draft.queue.trim()}` : ""}`;
      queue = String(draft.queue || "").trim();
      walltime = String(draft.walltime || "").trim();
      extraDirectives = String(draft.extraDirectivesText || "")
        .split(/\r?\n/)
        .map((s) => s.trim())
        .filter(Boolean);
    } else if (mode === "custom") {
      const submitCmd = String(draft.submitCmd || "").trim();
      if (!submitCmd) {
        state.error = isEn ? "Submit command template is required for custom mode." : "自定义模式请填写提交命令模板（含 {{script}}）。";
        render();
        return false;
      }
      kind = "custom";
      name = isEn ? "Custom Scheduler" : "自定义调度器";
      queue = String(draft.queue || "").trim();
      custom = {
        submitCmd,
        statusCmd: String(draft.statusCmd || "").trim(),
        cancelCmd: String(draft.cancelCmd || "").trim(),
        jobIdRegex: String(draft.jobIdRegex || "([A-Za-z0-9_.-]+)").trim(),
      };
    } else if (mode === "manual") {
      kind = "manual";
      name = isEn ? "Unconfigured (Manual Command)" : "暂不配置（手动填写提交命令）";
      cpus = Math.max(1, Number(draft.cpus) || 16);
      memoryGb = 0;
    }

    const payload = {
      id: existing?.id || `default-${kind}`,
      name,
      kind,
      isDefault: true,
      queue,
      cpus,
      memoryGb,
      walltime,
      account: String(draft.account || existing?.account || "").trim(),
      archHint: env.arch || existing?.archHint || "",
      condaEnv: String(draft.condaEnv || existing?.condaEnv || "cgat-server").trim(),
      setupCommands: existing?.setupCommands || [],
      extraDirectives,
      custom,
      allowLocalOnCluster: mode === "local" && Boolean(env.isClusterEnvironment),
    };

    state.schedulerSaving = true;
    state.error = "";
    render();
    try {
      const res = await saveSchedulerProfile(payload);
      state.schedulerInfo = {
        environment: state.schedulerInfo?.environment || null,
        profiles: res?.items || state.schedulerInfo?.profiles || [],
        defaultProfile: res?.defaultProfile || res?.profile || payload,
        configured: Boolean(res?.schedulerConfigured ?? true),
      };
      state.schedulerSaving = false;
      state.schedulerEditorOpen = false;
      if (state.openedManually) {
        state.openedManually = false;
        state.dismissed = true;
        syncSchedulerToStore();
      } else {
        recompute();
      }
      render();
      return true;
    } catch (err) {
      state.schedulerSaving = false;
      state.error = err?.message || String(err);
      render();
      return false;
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

  container.addEventListener("change", (event) => {
    const target = event.target;
    if (target?.matches?.("[data-hpc-gate-sched-field='clusterKind']")) {
      const draft = readLiveSchedulerDraft();
      const detectedClusters = (state.schedulerInfo?.environment?.detectedSchedulers || []).filter((d) => isClusterKind(d.kind));
      const matched = detectedClusters.find((d) => String(d.kind).toLowerCase() === draft.clusterKind);
      if (matched?.queues?.length && !matched.queues.includes(draft.queue)) {
        draft.queue = matched.queues[0];
      }
      state.schedulerDraft = draft;
      render();
    }
  });

  container.addEventListener("click", async (event) => {
    if (event.target.closest("[data-hpc-gate-edit-scheduler]")) {
      void openSchedulerEditor({ manual: false });
      return;
    }
    if (event.target.closest("[data-hpc-gate-scheduler-skip]")) {
      await persistSchedulerChoice({ mode: "manual", cpus: 16 });
      return;
    }
    const modeBtn = event.target.closest("[data-hpc-gate-sched-mode]");
    if (modeBtn) {
      const draft = readLiveSchedulerDraft();
      draft.mode = modeBtn.dataset.hpcGateSchedMode;
      state.schedulerDraft = draft;
      state.error = "";
      render();
      return;
    }
    const queueChip = event.target.closest("[data-hpc-gate-pick-queue]");
    if (queueChip) {
      const draft = readLiveSchedulerDraft();
      draft.queue = queueChip.dataset.hpcGatePickQueue || "";
      state.schedulerDraft = draft;
      render();
      return;
    }
    if (event.target.closest("[data-hpc-gate-redetect-scheduler]")) {
      state.schedulerRedetecting = true;
      state.error = "";
      render();
      try {
        const res = await redetectSchedulers();
        state.schedulerInfo = {
          ...(state.schedulerInfo || {}),
          environment: res?.environment || state.schedulerInfo?.environment || null,
          defaultProfile: res?.defaultProfile || state.schedulerInfo?.defaultProfile || null,
          configured: Boolean(res?.schedulerConfigured ?? state.schedulerInfo?.configured ?? false),
        };
        const detectedClusters = (state.schedulerInfo.environment?.detectedSchedulers || []).filter((d) => isClusterKind(d.kind));
        const draft = readLiveSchedulerDraft();
        if (detectedClusters.length > 0) {
          draft.mode = "cluster";
          draft.clusterKind = String(detectedClusters[0].kind).toLowerCase();
          if (detectedClusters[0].queues?.length) {
            draft.queue = detectedClusters[0].queues[0];
          }
        }
        state.schedulerDraft = draft;
      } catch (err) {
        state.error = err?.message || String(err);
      } finally {
        state.schedulerRedetecting = false;
        render();
      }
      return;
    }
    if (event.target.closest("[data-hpc-gate-sched-cancel]")) {
      state.schedulerEditorOpen = false;
      state.error = "";
      if (state.openedManually) {
        state.openedManually = false;
        state.dismissed = true;
      } else {
        recompute();
      }
      render();
      return;
    }
    if (event.target.closest("[data-hpc-gate-sched-save]")) {
      const draft = readLiveSchedulerDraft();
      state.schedulerDraft = draft;
      await persistSchedulerChoice(draft);
      return;
    }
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

  // Expose quick re-open handle so project / job views can open the same scheduler editor anytime
  globalThis.__CGAT_OPEN_SCHEDULER_CONFIG__ = () => void openSchedulerEditor({ manual: true });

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
  return { checkAll, openSchedulerEditor };
}
