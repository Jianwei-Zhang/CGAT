import {
  applySelfUpdate,
  buildJobReportUrl,
  cancelHpcJob,
  deleteSchedulerProfile,
  detectSchedulers,
  fetchHpcJobProgress,
  fetchManagedEnvStatus,
  fetchSelfUpdateStatus,
  importManualRefinementFromJob,
  inspectServerWorkspace,
  linkServerWorkspace,
  listHpcJobs,
  listSchedulerProfiles,
  pollHpcJobs,
  previewRawPipeline,
  readHpcJobLog,
  redetectSchedulers,
  runManagedEnvAction,
  runSchedulerDryRun,
  saveSchedulerProfile,
  submitHpcProjectJob,
  submitRawPipeline,
} from "../../services/hpc-web-client.js";
import { importExtractedBundle, importZipBundle } from "../../services/workflow-api.js";
import { openProjectWorkspace } from "../../services/project-session.js";
import { requestAppConfirm, requestAppNotice } from "../shell/app-dialog.js";
import { requestServerPathPicker } from "../shell/server-path-picker.js";

const SCHEDULER_KINDS = [
  { value: "donau", label: "Huawei Donau (dsub/djob)" },
  { value: "slurm", label: "Slurm (sbatch/squeue)" },
  { value: "lsf", label: "IBM LSF (bsub/bjobs)" },
  { value: "pbs", label: "PBS Pro / Torque (qsub/qstat)" },
  { value: "sge", label: "Sun/Univa Grid Engine (qsub/qstat)" },
  { value: "local", label: "本机排队执行 (Local · 独立服务器)" },
  { value: "manual", label: "仅生成脚本 · 外部提交追踪 (Manual)" },
  { value: "custom", label: "自定义调度器 (Custom · 只需 1 行提交命令)" },
];

const GAP_TOOL_OPTIONS = [
  { value: "degap", label: "DEGAP 2.0 (默认)" },
  { value: "tgsgapcloser", label: "TGS-GapCloser" },
  { value: "quartet", label: "quarTeT" },
  { value: "lrgapcloser", label: "LR_Gapcloser" },
];

const TEL_TOOL_OPTIONS = [
  { value: "degap", label: "DEGAP TelSeeker (默认)" },
  { value: "teloclip", label: "Teloclip" },
  { value: "telocomp", label: "Telocomp" },
];

function escapeHtml(value) {
  return String(value ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;");
}

function stateBadge(state, isEn) {
  const map = {
    queued: ["hpc-pill-warn", isEn ? "Queued" : "排队中"],
    running: ["hpc-pill-info", isEn ? "Running" : "运行中"],
    succeeded: ["hpc-pill-ok", isEn ? "Succeeded" : "已完成"],
    failed: ["hpc-pill-err", isEn ? "Failed" : "失败"],
    cancelled: ["", isEn ? "Cancelled" : "已取消"],
    unknown: ["", isEn ? "Unknown" : "未知"],
  };
  const [cls, label] = map[state] || map.unknown;
  return `<span class="hpc-pill ${cls}">${escapeHtml(label)}</span>`;
}

function kindLabel(kind, isEn) {
  const map = {
    dry_run_probe: isEn ? "Dry-Run Probe" : "连通性探针",
    env_check: isEn ? "Env Check" : "环境体检",
    env_install: isEn ? "Env Install" : "环境安装/修复",
    server_update: isEn ? "Version Update" : "版本更新",
    server_pipeline: isEn ? "Raw Data Pipeline" : "原始数据全流程",
    server_resume: isEn ? "Workspace Resume" : "工作区续跑",
    manual_refinement: isEn ? "Manual Refinement" : "手动精修",
    workspace_import: isEn ? "Workspace Import" : "计算节点建库",
  };
  return map[kind] || kind;
}

function defaultCustomConfig() {
  return {
    submitCmd: "my_submit {{script}}",
    statusCmd: "",
    cancelCmd: "",
    jobIdRegex: "([A-Za-z0-9_.-]+)",
    queuedPattern: "(?i)\\b(PEND|PENDING|QUEUED|PD|QW|Q|WAIT)\\b",
    runningPattern: "(?i)\\b(RUN|RUNNING|R|STARTED|EXECUTING)\\b",
    succeededPattern: "(?i)\\b(DONE|COMPLETED|SUCCEEDED|CD|FINISHED|EXIT_0)\\b",
    failedPattern: "(?i)\\b(FAIL|FAILED|EXIT|ERR|ERROR|TIMEOUT|OOM|NODE_FAIL)\\b",
    cancelledPattern: "(?i)\\b(CANCEL|CANCELLED|CANCELED|CA|KILLED)\\b",
  };
}

function createEmptyProfile(defaultKind = "donau") {
  return {
    id: "",
    name: "",
    kind: defaultKind,
    isDefault: false,
    queue: "",
    cpus: 16,
    memoryGb: 64,
    walltime: "24:00:00",
    account: "",
    archHint: "",
    condaEnv: "cgat-server",
    setupCommands: [],
    extraDirectives: [],
    custom: defaultKind === "custom" ? defaultCustomConfig() : null,
    allowLocalOnCluster: false,
  };
}

function defaultPipelineDraft() {
  return {
    projectName: "",
    entryMode: "denovo",
    referenceFasta: "",
    backboneFasta: "",
    assemblies: [],
    hifiReads: [],
    ontReads: [],
    cenFasta: "",
    outputDir: "",
    gapTools: ["degap"],
    telomereTools: "all",
    threads: "",
    extraArgs: "",
    profileId: "",
    inputStagingMode: "symlink",
    rawDataDir: "",
    confirmMove: false,
    preview: null,
    scriptOverride: "",
  };
}

function estimateCompactProgress(job, progressSnapshot) {
  if (progressSnapshot && progressSnapshot.jobId === job.id) {
    return progressSnapshot;
  }
  const map = {
    queued: { percent: 10, indeterminate: true, currentStage: job.stageSummary || "排队等待节点", completedSteps: 1, totalSteps: 4 },
    running: { percent: 50, indeterminate: true, currentStage: job.stageSummary || "正在执行", completedSteps: 2, totalSteps: 4 },
    succeeded: { percent: 100, indeterminate: false, currentStage: job.stageSummary || "执行完成", completedSteps: 4, totalSteps: 4 },
    failed: { percent: 100, indeterminate: false, currentStage: job.stageSummary || "执行失败", completedSteps: 2, totalSteps: 4 },
    cancelled: { percent: 100, indeterminate: false, currentStage: "已取消", completedSteps: 1, totalSteps: 4 },
  };
  return map[job.state] || { percent: 20, indeterminate: true, currentStage: job.stageSummary || job.state, completedSteps: 0, totalSteps: 4 };
}

function formatDuration(sec) {
  if (typeof sec !== "number" || !Number.isFinite(sec)) return "-";
  if (sec < 60) return `${Math.round(sec)}s`;
  const m = Math.floor(sec / 60);
  const s = Math.round(sec % 60);
  if (m < 60) return `${m}m ${s}s`;
  const h = Math.floor(m / 60);
  return `${h}h ${m % 60}m`;
}

function renderCompactProgressBar(job, snapshot, isEn) {
  const p = estimateCompactProgress(job, snapshot);
  const barTone = job.state === "succeeded"
    ? "is-ok"
    : job.state === "failed"
      ? "is-err"
      : job.state === "queued"
        ? "is-warn"
        : "is-running";
  return `
    <div
      class="hpc-progress-trigger"
      role="button"
      tabindex="0"
      data-hpc-open-progress="${escapeHtml(job.id)}"
      title="${isEn ? "Click to open detailed progress & stages panel" : "点击进度条打开详细进度面板"}"
    >
      <div class="hpc-progress-meta">
        <span class="hpc-progress-stage">${escapeHtml(p.currentStage)}</span>
        <span class="hpc-progress-pct">${p.percent}% · ${p.completedSteps}/${p.totalSteps} ${isEn ? "· Details" : "· 点击看详情"}</span>
      </div>
      <div class="hpc-progress-track">
        <div class="hpc-progress-fill ${barTone} ${p.indeterminate ? "is-indeterminate" : ""}" style="width:${Math.max(4, Math.min(100, p.percent))}%"></div>
      </div>
    </div>
  `;
}

function getHpcState(state) {
  return state.hpcJobs || {
    loaded: false,
    loading: false,
    error: "",
    activeTab: "jobs", // "jobs" | "pipeline" | "environment"
    environment: null,
    managedEnv: null,
    envManagerChoice: "auto",
    profilesPath: "",
    profiles: [],
    editingProfile: null,
    pipelineDraft: defaultPipelineDraft(),
    jobs: [],
    statusFilter: "all",
    selectedJobId: "",
    logStream: "stdout",
    logChunk: null,
    directOpenBusy: false,
    directOpenMessage: "",
  };
}

function renderPreFlightEnvBanner(hpc, isEn) {
  const m = hpc.managedEnv;
  if (!m) return "";
  const jobs = hpc.jobs || [];
  const latestEnvJob = jobs.find(
    (j) =>
      j.kind === "env_install"
      && ["install_micromamba", "install", "update_env"].includes(j.metadata?.envAction),
  ) || null;
  const envJobRunning = Boolean(
    latestEnvJob && !["succeeded", "failed", "cancelled"].includes(latestEnvJob.state),
  );

  const drift = m.drift || {};
  const syncStatus = m.syncStatus || drift.syncStatus || (m.installed ? "up_to_date" : "missing");
  const needsUpdate = Boolean(m.needsUpdate ?? drift.needsUpdate);
  const reasons = drift.reasons || [];
  const missingCmds = drift.missingCommands || [];
  const hasCondaManager = typeof m.hasCondaManager === "boolean"
    ? m.hasCondaManager
    : (m.envManagers || []).some((t) => ["micromamba", "mamba", "conda"].includes(t.name));

  if (needsUpdate) {
    const shortOld = drift.installedSpecSha256 ? drift.installedSpecSha256.slice(0, 8) : (isEn ? "none" : "缺失");
    const shortNew = drift.expectedSpecSha256 ? drift.expectedSpecSha256.slice(0, 8) : "";
    return `
      <section class="hpc-preflight-banner is-warn" data-hpc-preflight-env="needs_update">
        <div class="hpc-preflight-body">
          <div class="hpc-preflight-title">
            <strong>${isEn ? "Environment Update Recommended (Spec / Tools Mismatch)" : "前置检测：已有 cgat-server 环境与最新要求不一致，建议更新"}</strong>
            <span class="hpc-pill hpc-pill-warn">${syncStatus === "outdated" ? (isEn ? "Outdated Spec" : "依赖规格过期") : (isEn ? "Incomplete Tools" : "缺少核心工具")}</span>
            ${shortNew ? `<span class="hpc-pill">${isEn ? `Spec ${shortOld} → ${shortNew}` : `指纹 ${shortOld} → ${shortNew}`}</span>` : ""}
          </div>
          <div class="hpc-preflight-reasons">
            ${reasons.length
              ? reasons.map((r) => `<span>• ${escapeHtml(r)}</span>`).join("")
              : `<span>• ${isEn ? "Installed environment does not match the latest conda-spec." : "已安装环境与当前版本依赖规格不一致。"}</span>`}
            ${missingCmds.length ? `<span>• ${isEn ? "Missing:" : "缺失命令："} <code>${escapeHtml(missingCmds.join(", "))}</code></span>` : ""}
          </div>
          ${envJobRunning && latestEnvJob ? renderCompactProgressBar(latestEnvJob, hpc.progressByJobId?.[latestEnvJob.id], isEn) : ""}
        </div>
        <div class="hpc-profile-actions">
          <button type="button" class="button primary" data-hpc-env-action="update_env" ${envJobRunning ? "disabled" : ""}>
            ${envJobRunning
              ? (isEn ? "Updating Environment..." : "正在更新环境...")
              : (isEn ? "One-Click Update Environment" : "一键更新环境至最新")}
          </button>
          <button type="button" class="button ghost" data-hpc-tab="environment">${isEn ? "Env Details" : "查看详情"}</button>
        </div>
      </section>
    `;
  }

  if (syncStatus === "unmanaged") {
    return `
      <section class="hpc-preflight-banner is-warn" data-hpc-preflight-env="unmanaged">
        <div class="hpc-preflight-body">
          <div class="hpc-preflight-title">
            <strong>${isEn ? "Existing 'cgat-server' environment is not CGAT-managed" : "前置检测：检测到同名 cgat-server 环境但非 CGAT 托管"}</strong>
          </div>
          <div class="hpc-preflight-reasons">
            <span>${escapeHtml(reasons[0] || (isEn ? "Refusing to auto-overwrite unmanaged environment." : "为保护个人环境，不会自动改写非 CGAT 创建的环境。"))}</span>
          </div>
        </div>
        <div class="hpc-profile-actions">
          <button type="button" class="button ghost" data-hpc-tab="environment">${isEn ? "Env Details" : "查看详情"}</button>
        </div>
      </section>
    `;
  }

  if (!m.installed) {
    return `
      <section class="hpc-preflight-banner is-info" data-hpc-preflight-env="missing">
        <div class="hpc-preflight-body">
          <div class="hpc-preflight-title">
            <strong>${!hasCondaManager
              ? (isEn ? "Pre-flight: Step 1 — Install micromamba first" : "前置检测：尚未检测到环境管理工具（micromamba / mamba / conda）")
              : (isEn ? `Pre-flight: Step 2 — Install cgat-server via ${m.preferredManager || "micromamba"}` : `前置检测：已检测到 ${escapeHtml(m.preferredManager || "micromamba")}，尚未安装 cgat-server 运行环境`)}</strong>
          </div>
          ${envJobRunning && latestEnvJob ? renderCompactProgressBar(latestEnvJob, hpc.progressByJobId?.[latestEnvJob.id], isEn) : ""}
        </div>
        <div class="hpc-profile-actions">
          ${!hasCondaManager
            ? `<button type="button" class="button primary" data-hpc-env-action="install_micromamba" ${envJobRunning ? "disabled" : ""}>${envJobRunning ? (isEn ? "Installing micromamba..." : "正在安装 micromamba...") : (isEn ? "Step 1: Install micromamba" : "第一步：一键安装 micromamba")}</button>`
            : `<button type="button" class="button primary" data-hpc-env-action="install" ${envJobRunning ? "disabled" : ""}>${envJobRunning ? (isEn ? "Installing cgat-server..." : "正在安装环境...") : (isEn ? "Step 2: Install cgat-server" : "第二步：一键安装 cgat-server 环境")}</button>`}
          <button type="button" class="button ghost" data-hpc-tab="environment">${isEn ? "Open Env Wizard" : "打开安装向导"}</button>
        </div>
      </section>
    `;
  }

  return "";
}

export function renderHpcJobsPage(state) {
  const isEn = state.locale === "en";
  const hpc = getHpcState(state);
  const env = hpc.environment;
  const managed = hpc.managedEnv;
  const activeTab = hpc.activeTab || "jobs";
  const jobs = hpc.jobs || [];
  const activeCount = jobs.filter((j) => !["succeeded", "failed", "cancelled"].includes(j.state)).length;

  return `
    <div class="hpc-jobs-page" data-hpc-jobs-root>
      <section class="hpc-env-banner">
        <div>
          <h2 class="hpc-env-title">${isEn ? "HPC Pipeline, Environment & Job Execution Center" : "HPC 全流程、环境管理与作业执行面板"}</h2>
          <div class="hpc-env-meta">
            ${env ? `
              <span class="hpc-pill hpc-pill-info">${escapeHtml(env.hostname)} · ${escapeHtml(env.arch)} · ${env.cpuCount} CPUs</span>
              <span class="hpc-pill hpc-pill-ok">${isEn ? "Scheduler:" : "调度器："} ${escapeHtml(String(env.defaultScheduler || "local").toUpperCase())}</span>
              ${env.isClusterEnvironment
                ? `<span class="hpc-pill hpc-pill-warn">${isEn ? "Login-node guard ON" : "登录节点重计算保护已启用"}</span>`
                : `<span class="hpc-pill">${isEn ? "Workstation Mode" : "单机工作站模式"}</span>`}
            ` : `<span class="hpc-pill">${isEn ? "Detecting HPC environment..." : "正在探测当前集群调度环境..."}</span>`}
            ${managed ? (
              managed.needsUpdate
                ? `<span class="hpc-pill hpc-pill-warn">${isEn ? "Env Outdated — Update Available" : "环境版本不一致 · 可一键更新"}</span>`
                : managed.installed
                  ? `<span class="hpc-pill hpc-pill-ok" title="${escapeHtml(managed.activationCommand || "")}">${isEn ? "Env Up-to-Date:" : "环境已是最新："} ${escapeHtml(managed.envName)} (${escapeHtml(managed.preferredManager || "PATH")})</span>`
                  : `<span class="hpc-pill hpc-pill-warn">${isEn ? "cgat-server env not found" : "未检测到 cgat-server 环境（可点此一键安装）"}</span>`
            ) : ""}
            ${managed?.gitStatus?.isGitRepo ? `<span class="hpc-pill">git: ${escapeHtml(managed.gitStatus.branch || "HEAD")}@${escapeHtml(managed.gitStatus.commitShort || "")}</span>` : ""}
            ${state.hpcCapabilities?.cgatHome ? `<span class="hpc-pill" title="${escapeHtml(state.hpcCapabilities.cgatHome)}">CGAT Home: ~/.cgat</span>` : ""}
          </div>
        </div>
        <div class="hpc-profile-actions">
          <button type="button" class="button primary" data-hpc-tab="pipeline">+ ${isEn ? "New from Raw Data" : "从原始数据新建项目"}</button>
          <button type="button" class="button ghost" data-hpc-direct-open ${hpc.directOpenBusy ? "disabled" : ""}>
            ${hpc.directOpenBusy
              ? (isEn ? "Opening..." : "正在直开工作区...")
              : (isEn ? "Direct Open Server Workspace" : "直开已有工作区（免下 Full 包）")}
          </button>
          <button type="button" class="button ghost" data-hpc-redetect>${isEn ? "Re-detect All" : "重新探测环境与调度器"}</button>
          <button type="button" class="button ghost" data-hpc-poll>${isEn ? "Refresh Jobs" : "刷新作业"}</button>
        </div>
      </section>

      ${state.hpcSelfUpdate?.hasUpdate && state.hpcSelfUpdate?.latestVersion ? `
        <section class="hpc-preflight-banner is-info" data-hpc-self-update-banner>
          <div class="hpc-preflight-body">
            <div class="hpc-preflight-title">
              <strong>${isEn ? `New CGAT Web Release: v${escapeHtml(state.hpcSelfUpdate.latestVersion)}` : `收到版本推送更新：CGAT v${escapeHtml(state.hpcSelfUpdate.latestVersion)}（当前 v${escapeHtml(state.hpcSelfUpdate.currentVersion)}）`}</strong>
              <span class="hpc-pill hpc-pill-info">${escapeHtml(state.hpcSelfUpdate.source)}</span>
            </div>
            ${state.hpcSelfUpdate.notes ? `<div class="hpc-preflight-reasons"><span>${escapeHtml(state.hpcSelfUpdate.notes.slice(0, 180))}</span></div>` : ""}
          </div>
          <div class="hpc-profile-actions">
            <button type="button" class="button primary" data-hpc-apply-self-update>${isEn ? "Update Online Now" : "一键在线更新 CGAT"}</button>
          </div>
        </section>
      ` : ""}
      ${renderPreFlightEnvBanner(hpc, isEn)}

      <div class="hpc-subnav">
        <button type="button" class="button ${activeTab === "pipeline" ? "primary" : "ghost"}" data-hpc-tab="pipeline">
          ${isEn ? "1. Start from Raw Data (De novo / Ref / Reads)" : "1. 从原始数据开始（De novo + Ref + Reads）"}
        </button>
        <button type="button" class="button ${activeTab === "jobs" ? "primary" : "ghost"}" data-hpc-tab="jobs">
          ${isEn ? `2. Job Queue & Schedulers (${activeCount} active)` : `2. 作业队列与调度器配置（${activeCount} 活跃）`}
        </button>
        <button type="button" class="button ${activeTab === "environment" ? "primary" : "ghost"}" data-hpc-tab="environment">
          ${isEn ? "3. Environment Install & Version Updates" : "3. 环境安装与版本更新"}
        </button>
      </div>

      ${env && !env.isClusterEnvironment ? `
        <div class="${env.suspectedLoginNode ? "hpc-pill hpc-pill-warn" : "hpc-direct-open-bar"}">
          ${env.suspectedLoginNode
            ? (isEn
              ? "No built-in cluster scheduler detected, but this host resembles a shared login node. If this is your own standalone server, Local mode runs detached with a built-in serial queue; if it is an unknown-scheduler cluster, select 'Manual (Generate Script & Track)' or add a 1-line Custom submit command."
              : "提示：未检测到常见集群调度器（Donau/Slurm/LSF/PBS/SGE），且当前主机疑似共享登录节点。若是个人/实验室独立服务器，可直接本机排队执行（断线不中断）；若是冷门调度器集群，请选「仅生成脚本 · 外部提交追踪」或在调度器配置中仅填 1 行提交命令。")
            : (isEn
              ? "Standalone Linux Server Mode: Local execution uses detached process groups (survives SSH disconnect) with a built-in serial queue for heavy jobs."
              : "独立 Linux 服务器模式（无作业调度器）：默认本机后台独立进程组执行（关闭 SSH 不中断任务），并内置重计算任务串行排队以防内存溢出。")}
        </div>
      ` : ""}
      ${hpc.directOpenMessage ? `<div class="hpc-direct-open-bar">${escapeHtml(hpc.directOpenMessage)}</div>` : ""}
      ${hpc.error ? `<div class="spp-error">${escapeHtml(hpc.error)}</div>` : ""}

      ${activeTab === "pipeline"
        ? renderRawPipelineTab(hpc, isEn)
        : activeTab === "environment"
          ? renderEnvironmentTab(hpc, isEn)
          : renderJobsAndSchedulersTab(hpc, isEn)}
    </div>
  `;
}

function renderRawPipelineTab(hpc, isEn) {
  const draft = hpc.pipelineDraft || defaultPipelineDraft();
  const profiles = hpc.profiles || [];
  const mode = draft.entryMode || "denovo";
  const selectedProfileId = draft.profileId || profiles.find((p) => p.isDefault)?.id || profiles[0]?.id || "";

  const renderPathList = (field, items, addLabel) => `
    <div class="hpc-path-list">
      ${items.length
        ? items.map((p, idx) => `
          <div class="hpc-path-chip">
            <span title="${escapeHtml(p)}">${escapeHtml(p)}</span>
            <button type="button" class="button ghost" data-hpc-pipe-remove="${field}" data-hpc-idx="${idx}">&times;</button>
          </div>
        `).join("")
        : `<span class="hpc-muted">${isEn ? "None selected" : "尚未选择文件"}</span>`}
      <div class="hpc-input-row">
        <input type="text" data-hpc-pipe-manual="${field}" placeholder="${isEn ? "Paste cluster path (~/... or /path/...) and click Add" : "直接粘贴集群路径（支持 ~/... 或绝对路径）"}" />
        <button type="button" class="button ghost" data-hpc-pipe-add-manual="${field}">${isEn ? "Add Path" : "添加路径"}</button>
        <button type="button" class="button ghost" data-hpc-pipe-add="${field}">+ ${escapeHtml(addLabel)}</button>
      </div>
    </div>
  `;

  return `
    <div class="hpc-grid">
      <section class="hpc-card">
        <div class="hpc-card-header">
          <h3>${isEn ? "Raw Data Project Setup" : "从原始数据创建并提交分析项目"}</h3>
          <div class="hpc-tabs">
            ${[
              ["denovo", isEn ? "De novo + Ref" : "De novo 组装 + 参考"],
              ["backbone", isEn ? "Backbone Refine" : "已有骨架精修"],
              ["resume", isEn ? "Resume Workspace" : "已有工作区续跑"],
            ].map(([val, lbl]) => `
              <button type="button" class="button ${mode === val ? "primary" : "ghost"}" data-hpc-pipe-mode="${val}">${lbl}</button>
            `).join("")}
          </div>
        </div>

        <div class="hpc-form-grid">
          <div class="hpc-field">
            <label>${isEn ? "Project Name" : "项目名称"}</label>
            <input data-hpc-pipe-input="projectName" value="${escapeHtml(draft.projectName)}" placeholder="e.g. wheat_cs_v2" />
          </div>
          <div class="hpc-field">
            <label>${isEn ? "Output Server Workspace (--out)" : "输出工作区目录 (--out，可留空自动生成)"}</label>
            <div class="hpc-input-row">
              <input data-hpc-pipe-input="outputDir" value="${escapeHtml(draft.outputDir)}" placeholder="/work/cgat_projects/..." />
              <button type="button" class="button ghost" data-hpc-pipe-pick="outputDir">${isEn ? "Browse" : "浏览"}</button>
            </div>
          </div>

          ${mode === "denovo" ? `
            <div class="hpc-field is-full">
              <label>${isEn ? "Reference Genome FASTA (--ref)" : "参考基因组 FASTA (--ref) *"}</label>
              <div class="hpc-input-row">
                <input data-hpc-pipe-input="referenceFasta" value="${escapeHtml(draft.referenceFasta)}" placeholder="/data/reference.fa" />
                <button type="button" class="button ghost" data-hpc-pipe-pick="referenceFasta">${isEn ? "Select File" : "选服务器文件"}</button>
              </div>
            </div>
          ` : ""}

          ${mode === "backbone" ? `
            <div class="hpc-field is-full">
              <label>${isEn ? "Initial Backbone FASTA (--backbone)" : "初始染色体骨架 FASTA (--backbone) *"}</label>
              <div class="hpc-input-row">
                <input data-hpc-pipe-input="backboneFasta" value="${escapeHtml(draft.backboneFasta)}" placeholder="/data/chromosomes.fa" />
                <button type="button" class="button ghost" data-hpc-pipe-pick="backboneFasta">${isEn ? "Select File" : "选服务器文件"}</button>
              </div>
            </div>
          ` : ""}

          ${mode !== "resume" ? `
            <div class="hpc-field is-full">
              <label>${mode === "denovo" ? (isEn ? "De novo Assemblies (--ds, multi-select)" : "De novo 组装 FASTA (--ds，可添加多套组装) *") : (isEn ? "Optional Donor Assemblies (--ds)" : "可选供体组装 FASTA (--ds)")}</label>
              ${renderPathList("assemblies", draft.assemblies || [], isEn ? "Add Assembly FASTA" : "添加组装 FASTA")}
            </div>
          ` : ""}

          <div class="hpc-field is-full">
            <label>${isEn ? "HiFi Reads (--hifi, optional)" : "HiFi 原始测序读段 (--hifi，可多选)"}</label>
            ${renderPathList("hifiReads", draft.hifiReads || [], isEn ? "Add HiFi Reads" : "添加 HiFi 读段")}
          </div>

          <div class="hpc-field is-full">
            <label>${isEn ? "ONT Reads (--ont, optional)" : "ONT 原始测序读段 (--ont，可多选)"}</label>
            ${renderPathList("ontReads", draft.ontReads || [], isEn ? "Add ONT Reads" : "添加 ONT 读段")}
          </div>

          <div class="hpc-field is-full">
            <label>${isEn ? "Centromere Reference (--cen, optional)" : "着丝粒序列参考 (--cen，可选)"}</label>
            <div class="hpc-input-row">
              <input data-hpc-pipe-input="cenFasta" value="${escapeHtml(draft.cenFasta)}" placeholder="/data/centromere.fa" />
              <button type="button" class="button ghost" data-hpc-pipe-pick="cenFasta">${isEn ? "Select File" : "选文件"}</button>
            </div>
          </div>

          <div class="hpc-field">
            <label>${isEn ? "Raw Data Ingestion Mode (3 modes into ~/.cgat/raw_data/)" : "原始文件入库方式（默认入库至 ~/.cgat/raw_data/）"}</label>
            <select data-hpc-pipe-input="inputStagingMode">
              <option value="symlink" ${(draft.inputStagingMode || "symlink") === "symlink" ? "selected" : ""}>${isEn ? "Symlink (ln -s — original path untouched, zero copy)" : "软链接 (ln -s，原路径不动、零额外磁盘占用，推荐)"}</option>
              <option value="copy" ${draft.inputStagingMode === "copy" ? "selected" : ""}>${isEn ? "Copy into ~/.cgat/raw_data/ (cp on compute node)" : "复制 (cp，计算节点拷贝至原始数据库留档)"}</option>
              <option value="move" ${draft.inputStagingMode === "move" ? "selected" : ""}>${isEn ? "Move into ~/.cgat/raw_data/ (mv — relocates original files)" : "移动 (mv，移入原始数据库，需二次确认)"}</option>
            </select>
          </div>

          <div class="hpc-field">
            <label>${isEn ? "Raw Data Library Dir (default ~/.cgat/raw_data/<project>)" : "原始数据库落库目录（默认 ~/.cgat/raw_data/<项目名>）"}</label>
            <div class="hpc-input-row">
              <input data-hpc-pipe-input="rawDataDir" value="${escapeHtml(draft.rawDataDir || "")}" placeholder="~/.cgat/raw_data/..." />
              <button type="button" class="button ghost" data-hpc-pipe-pick="rawDataDir">${isEn ? "Browse" : "浏览"}</button>
            </div>
          </div>

          ${draft.inputStagingMode === "move" ? `
            <div class="hpc-field is-full">
              <label class="hpc-pill hpc-pill-warn">
                <input type="checkbox" data-hpc-pipe-confirm-move ${draft.confirmMove ? "checked" : ""} />
                ${isEn
                  ? "I confirm moving (mv) the original cluster files into ~/.cgat/raw_data/ (recorded in staging_manifest.tsv)"
                  : "我已确认：作业启动时会把上述原始文件移动 (mv) 至 ~/.cgat/raw_data/（并写入 staging_manifest.tsv 溯源）"}
              </label>
            </div>
          ` : ""}

          <div class="hpc-field is-full">
            <label>${isEn ? "Gap-Filling Tools (--gapfill-tools)" : "自动补洞工具 (--gapfill-tools)"}</label>
            <div class="hpc-checkbox-row">
              ${GAP_TOOL_OPTIONS.map((t) => `
                <label class="hpc-check-chip">
                  <input type="checkbox" data-hpc-pipe-gaptool="${t.value}" ${(draft.gapTools || []).includes(t.value) ? "checked" : ""} />
                  ${escapeHtml(t.label)}
                </label>
              `).join("")}
            </div>
          </div>

          <div class="hpc-field">
            <label>${isEn ? "Telomere Tools (--telomere-tools)" : "端粒工具 (--telomere-tools)"}</label>
            <select data-hpc-pipe-input="telomereTools">
              <option value="all" ${draft.telomereTools === "all" ? "selected" : ""}>all（全部锁定工具）</option>
              <option value="none" ${draft.telomereTools === "none" ? "selected" : ""}>none（关闭端粒精修）</option>
              <option value="" ${draft.telomereTools === "" ? "selected" : ""}>默认（沿用工作区/Server 默认）</option>
            </select>
          </div>

          <div class="hpc-field">
            <label>${isEn ? "Scheduler Profile" : "执行调度器配置 (Profile)"}</label>
            <select data-hpc-pipe-input="profileId">
              ${profiles.map((p) => `<option value="${escapeHtml(p.id)}" ${selectedProfileId === p.id ? "selected" : ""}>${escapeHtml(p.name)} (${escapeHtml(p.kind.toUpperCase())}, ${p.cpus}C/${p.memoryGb}G)</option>`).join("")}
            </select>
          </div>

          <div class="hpc-field">
            <label>${isEn ? "Threads override (blank = profile CPUs)" : "线程数（留空默认同 Profile CPU）"}</label>
            <input type="number" min="1" max="512" data-hpc-pipe-input="threads" value="${escapeHtml(draft.threads)}" placeholder="auto" />
          </div>

          <div class="hpc-field">
            <label>${isEn ? "Extra CLI Flags (optional)" : "附加命令行参数（可选）"}</label>
            <input data-hpc-pipe-input="extraArgs" value="${escapeHtml(draft.extraArgs)}" placeholder="e.g. --minimap-preset asm20" />
          </div>
        </div>

        <div class="hpc-profile-actions">
          <button type="button" class="button ghost" data-hpc-pipe-preview>${isEn ? "Preview Script" : "生成并预览调度脚本"}</button>
          <button type="button" class="button primary" data-hpc-pipe-submit>${isEn ? "Submit Pipeline Job" : "提交计算任务至作业面板"}</button>
        </div>
      </section>

      <section class="hpc-card">
        <div class="hpc-card-header">
          <h3>${isEn ? "Generated Script & Pre-flight Activation Preview" : "脚本预览（含环境前置激活与调度指令头，提交前可微调）"}</h3>
        </div>
        ${draft.preview ? `
          ${(draft.preview.warnings || []).map((w) => `<div class="hpc-pill hpc-pill-warn">${escapeHtml(w)}</div>`).join("")}
          <div class="hpc-field">
            <label>${isEn ? "Target Server Workspace" : "目标工作区目录"}</label>
            <code>${escapeHtml(draft.preview.outputDir)}</code>
          </div>
          <div class="hpc-field">
            <label>${isEn ? "Editable Submission Script (optional override)" : "将提交的完整作业脚本（可直接微调）"}</label>
            <textarea class="hpc-script-editor" rows="20" data-hpc-pipe-script>${escapeHtml(draft.scriptOverride || draft.preview.scriptContent)}</textarea>
          </div>
        ` : `<div class="spp-empty">${isEn ? "Fill inputs on the left and click 'Preview Script' to inspect the exact scheduler script & environment activation hook before submission." : "在左侧选择 De novo 组装、参考基因组和 Reads，点击「生成并预览调度脚本」即可检查完整的调度头、环境自动激活钩子和 run.sh 参数。"}</div>`}
      </section>
    </div>
  `;
}

function renderEnvironmentTab(hpc, isEn) {
  const m = hpc.managedEnv;
  const managerChoice = hpc.envManagerChoice || "auto";
  const jobs = hpc.jobs || [];

  const condaManagers = (m?.envManagers || []).filter((t) =>
    ["micromamba", "mamba", "conda"].includes(t.name),
  );
  const hasCondaManager = typeof m?.hasCondaManager === "boolean"
    ? m.hasCondaManager
    : condaManagers.length > 0;
  const envInstalled = Boolean(m?.installed);
  const activeManagerLabel = managerChoice !== "auto"
    ? managerChoice
    : (m?.preferredManager || condaManagers[0]?.name || "micromamba");

  const latestMicromambaJob = jobs.find(
    (j) => j.kind === "env_install" && j.metadata?.envAction === "install_micromamba",
  ) || null;
  const latestEnvInstallJob = jobs.find(
    (j) => j.kind === "env_install" && ["install", "update_env"].includes(j.metadata?.envAction),
  ) || null;
  const drift = m?.drift || {};
  const syncStatus = m?.syncStatus || drift.syncStatus || (envInstalled ? "up_to_date" : "missing");
  const needsUpdate = Boolean(m?.needsUpdate ?? drift.needsUpdate);
  const driftReasons = drift.reasons || [];
  const missingCommands = drift.missingCommands || [];
  const latestEnvCheckJob = jobs.find(
    (j) => j.kind === "env_check",
  ) || null;
  const micromambaRunning = Boolean(
    latestMicromambaJob && !["succeeded", "failed", "cancelled"].includes(latestMicromambaJob.state),
  );
  const envInstallRunning = Boolean(
    latestEnvInstallJob && !["succeeded", "failed", "cancelled"].includes(latestEnvInstallJob.state),
  );

  return `
    <div class="hpc-grid">
      <section class="hpc-card">
        <div class="hpc-card-header">
          <h3>${isEn ? "Two-Step Environment Setup" : "两步式环境安装引导（面板内直接点选完成）"}</h3>
          <button type="button" class="button ghost" data-hpc-refresh-env>${isEn ? "Re-check" : "重新检测"}</button>
        </div>

        ${m ? `
          <div class="hpc-step-list">
            <div class="hpc-step-card ${hasCondaManager ? "is-done" : "is-active"}" data-hpc-env-step="1">
              <div class="hpc-step-head">
                <div class="hpc-step-title">
                  <span class="hpc-step-badge ${hasCondaManager ? "is-done" : ""}">${hasCondaManager ? "✓" : "1"}</span>
                  <strong>${isEn ? "Step 1: Environment Manager (micromamba / mamba / conda)" : "第一步：检查环境管理工具（micromamba / mamba / conda）"}</strong>
                </div>
                <span class="hpc-pill ${hasCondaManager ? "hpc-pill-ok" : "hpc-pill-warn"}">
                  ${hasCondaManager
                    ? (isEn ? "Ready" : "已就绪")
                    : (micromambaRunning ? (isEn ? "Installing..." : "正在安装...") : (isEn ? "Not Found" : "未检测到"))}
                </span>
              </div>

              ${hasCondaManager ? `
                <div class="hpc-tool-list">
                  ${condaManagers.map((t) => `<span class="hpc-pill hpc-pill-info" title="${escapeHtml(t.path)}">${escapeHtml(t.name)}${t.version ? ` · ${escapeHtml(t.version)}` : ""}</span>`).join("")}
                </div>
                <p class="hpc-muted">
                  ${isEn
                    ? `Detected ${escapeHtml(m.preferredManager || condaManagers[0]?.name || "")}. You can proceed directly to Step 2 below.`
                    : `已检测到可用管理工具（优先：${escapeHtml(m.preferredManager || condaManagers[0]?.name || "")}），可直接进入第二步安装环境。`}
                </p>
              ` : `
                <p class="hpc-muted">
                  ${isEn
                    ? `No micromamba / mamba / conda found on this account. Click once to download & install standalone micromamba into ${escapeHtml(m.micromambaInstallDir || "~/.cgat/bin")} (supports x86_64 & aarch64 automatically).`
                    : `当前集群账号下未检测到 micromamba / mamba / conda。点击下方按钮将自动识别架构并下载安装独立版 micromamba 到 <code>${escapeHtml(m.micromambaInstallDir || "~/.cgat/bin")}</code>，完成后自动解锁第二步。`}
                </p>
                <div class="hpc-profile-actions">
                  <button type="button" class="button primary" data-hpc-env-action="install_micromamba" ${micromambaRunning ? "disabled" : ""}>
                    ${micromambaRunning
                      ? (isEn ? "Downloading & Installing micromamba..." : "正在下载并安装 micromamba...")
                      : (isEn ? "One-Click Install micromamba" : "一键下载并安装 micromamba")}
                  </button>
                </div>
              `}

              ${latestMicromambaJob ? `
                <div class="hpc-step-job">
                  ${renderCompactProgressBar(latestMicromambaJob, hpc.progressByJobId?.[latestMicromambaJob.id], isEn)}
                </div>
              ` : ""}
            </div>

            <div class="hpc-step-card ${!hasCondaManager ? "is-locked" : (envInstalled && !needsUpdate ? "is-done" : "is-active")}" data-hpc-env-step="2">
              <div class="hpc-step-head">
                <div class="hpc-step-title">
                  <span class="hpc-step-badge ${envInstalled && !needsUpdate ? "is-done" : ""}">${envInstalled && !needsUpdate ? "✓" : "2"}</span>
                  <strong>${isEn ? "Step 2: Install / Sync CGAT Runtime Environment (cgat-server)" : "第二步：借助环境管理工具安装 / 同步最新 cgat-server 运行环境"}</strong>
                </div>
                <span class="hpc-pill ${!hasCondaManager ? "" : (needsUpdate ? "hpc-pill-warn" : (envInstalled ? "hpc-pill-ok" : "hpc-pill-info"))}">
                  ${!hasCondaManager
                    ? (isEn ? "Waiting for Step 1" : "等待第一步完成")
                    : (envInstallRunning
                      ? (isEn ? "Updating / Installing..." : "正在安装 / 更新...")
                      : needsUpdate
                        ? (syncStatus === "outdated" ? (isEn ? "Outdated · Update Needed" : "版本不一致 · 建议更新") : (isEn ? "Incomplete · Repair Needed" : "缺少工具 · 建议更新"))
                        : envInstalled
                          ? (isEn ? "Up-to-Date" : "已与最新规格一致")
                          : (isEn ? "Ready to Install" : "可一键安装"))}
                </span>
              </div>

              ${!hasCondaManager ? `
                <p class="hpc-muted">
                  ${isEn
                    ? "Complete Step 1 (install micromamba) first. Once finished, this step will unlock automatically."
                    : "请先点击上方第一步安装 micromamba，完成后此处将自动解锁并出现「一键安装 cgat-server 环境」按钮。"}
                </p>
              ` : `
                ${needsUpdate ? `
                  <div class="hpc-drift-box">
                    <div class="hpc-env-meta">
                      ${drift.installedSpecSha256 ? `<span class="hpc-pill">已装指纹: ${escapeHtml(drift.installedSpecSha256.slice(0, 8))}</span>` : ""}
                      ${drift.expectedSpecSha256 ? `<span class="hpc-pill hpc-pill-info">最新规格: ${escapeHtml(drift.expectedSpecSha256.slice(0, 8))}</span>` : ""}
                      ${drift.verifiedAtUtc ? `<span class="hpc-pill">上次校验: ${escapeHtml(drift.verifiedAtUtc)}</span>` : ""}
                    </div>
                    ${driftReasons.map((r) => `<div class="hpc-muted">• ${escapeHtml(r)}</div>`).join("")}
                    ${missingCommands.length ? `<div class="hpc-muted">• 缺失命令：<code>${escapeHtml(missingCommands.join(", "))}</code></div>` : ""}
                  </div>
                ` : ""}
                ${condaManagers.length > 1 ? `
                  <div class="hpc-field">
                    <label>${isEn ? "Environment Manager to Use" : "使用的环境管理工具"}</label>
                    <select data-hpc-env-manager>
                      <option value="auto" ${managerChoice === "auto" ? "selected" : ""}>auto（自动优先 ${escapeHtml(m.preferredManager || "micromamba")}）</option>
                      ${condaManagers.map((t) => `<option value="${escapeHtml(t.name)}" ${managerChoice === t.name ? "selected" : ""}>${escapeHtml(t.name)}${t.version ? ` (${escapeHtml(t.version)})` : ""}</option>`).join("")}
                    </select>
                  </div>
                ` : ""}

                <div class="hpc-profile-actions">
                  ${needsUpdate ? `
                    <button type="button" class="button primary" data-hpc-env-action="update_env" ${envInstallRunning ? "disabled" : ""}>
                      ${envInstallRunning
                        ? (isEn ? "Updating cgat-server..." : "正在增量更新 cgat-server 环境...")
                        : (isEn ? `Update cgat-server to Latest (${activeManagerLabel})` : `一键增量更新 cgat-server 至最新（${activeManagerLabel}）`)}
                    </button>
                  ` : `
                    <button type="button" class="button ${envInstalled ? "ghost" : "primary"}" data-hpc-env-action="install" ${envInstallRunning ? "disabled" : ""}>
                      ${envInstallRunning
                        ? (isEn ? "Installing cgat-server..." : "正在安装 cgat-server 环境...")
                        : (envInstalled
                          ? (isEn ? `Reinstall / Repair cgat-server (${activeManagerLabel})` : `修复 / 重装 cgat-server 环境（${activeManagerLabel}）`)
                          : (isEn ? `Install cgat-server via ${activeManagerLabel}` : `使用 ${activeManagerLabel} 一键安装 cgat-server 环境`))}
                    </button>
                  `}
                  ${envInstalled ? `
                    <button type="button" class="button ghost" data-hpc-env-action="check">${isEn ? "Run Health Check (--check)" : "环境体检 (install.sh --check)"}</button>
                  ` : ""}
                </div>

                ${envInstalled && m.envPrefix ? `
                  <div class="hpc-env-meta">
                    <span>${isEn ? "Env Path:" : "环境目录："} <code>${escapeHtml(m.envPrefix)}</code></span>
                  </div>
                ` : ""}

                <div class="hpc-field">
                  <label>${isEn ? "Pre-flight Activation Command (auto-injected into jobs)" : "前置自动激活命令（提交作业时自动注入，无需手工 activate）"}</label>
                  <pre class="hpc-log-pre">${escapeHtml(m.activationCommand || (isEn ? "(Will be resolved automatically after installation)" : "（安装完成后自动生成激活命令）"))}</pre>
                </div>

                ${latestEnvInstallJob ? `
                  <div class="hpc-step-job">
                    ${renderCompactProgressBar(latestEnvInstallJob, hpc.progressByJobId?.[latestEnvInstallJob.id], isEn)}
                  </div>
                ` : ""}
                ${latestEnvCheckJob && latestEnvCheckJob.id !== latestEnvInstallJob?.id ? `
                  <div class="hpc-step-job">
                    ${renderCompactProgressBar(latestEnvCheckJob, hpc.progressByJobId?.[latestEnvCheckJob.id], isEn)}
                  </div>
                ` : ""}
              `}
            </div>
          </div>
        ` : `<div class="spp-empty">${isEn ? "Checking micromamba / mamba / conda and cgat-server environment..." : "正在检测 micromamba / mamba / conda 及 cgat-server 环境..."}</div>`}
      </section>

      <section class="hpc-card">
        <div class="hpc-card-header">
          <h3>${isEn ? "Version Control & Updates" : "版本控制工具探测与随时更新"}</h3>
          ${m?.serverVersion ? `<span class="hpc-pill">Server v${escapeHtml(m.serverVersion)}</span>` : ""}
        </div>

        <p class="hpc-muted">
          ${isEn
            ? "All installs & updates run as tracked jobs with live progress and logs, and are automatically blocked while analysis or refinement jobs are active."
            : "所有安装、体检和更新操作均带实时进度与日志；当存在运行中的分析或精修作业时，会自动阻止更新以保护正在执行的任务。"}
        </p>

        ${m ? `
          <div class="hpc-field">
            <label>${isEn ? "Detected Version Control, Module & Container Tools" : "检测到的版本控制 / Module / 容器工具"}</label>
            <div class="hpc-tool-list">
              ${(m.envManagers || []).filter((t) => !["micromamba", "mamba", "conda"].includes(t.name)).map((t) => `<span class="hpc-pill hpc-pill-info" title="${escapeHtml(t.path)}">${escapeHtml(t.name)}${t.version ? ` · ${escapeHtml(t.version)}` : ""}</span>`).join("")}
              ${(m.vcsTools || []).map((t) => `<span class="hpc-pill" title="${escapeHtml(t.path)}">${escapeHtml(t.name)}${t.version ? ` · ${escapeHtml(t.version)}` : ""}</span>`).join("")}
              ${(m.containerTools || []).map((t) => `<span class="hpc-pill" title="${escapeHtml(t.path)}">${escapeHtml(t.name)}</span>`).join("")}
            </div>
          </div>

          ${m.gitStatus?.isGitRepo ? `
            <div class="hpc-field">
              <label>${isEn ? "Git Repository Status" : "当前 Server Git 仓库状态"}</label>
              <div class="hpc-env-meta">
                <span class="hpc-pill">${isEn ? "Branch:" : "分支："} ${escapeHtml(m.gitStatus.branch || "HEAD")}</span>
                <span class="hpc-pill">Commit: ${escapeHtml(m.gitStatus.commitShort || "")}</span>
                <span class="hpc-pill ${m.gitStatus.dirty ? "hpc-pill-warn" : "hpc-pill-ok"}">${m.gitStatus.dirty ? (isEn ? "Uncommitted changes" : "有未提交修改") : (isEn ? "Clean" : "工作区干净")}</span>
              </div>
            </div>
          ` : ""}
        ` : ""}

        <div class="hpc-profile-actions">
          <button type="button" class="button ghost" data-hpc-check-self-update>${isEn ? "Check CGAT Online Update" : "检查 CGAT 在线新版本"}</button>
          <button type="button" class="button primary" data-hpc-apply-self-update>${isEn ? "Online Update CGAT (139 Mirror -> GitHub)" : "在线一键更新 CGAT（优先 139 镜像源）"}</button>
          <button type="button" class="button ghost" data-hpc-env-action="update">${isEn ? "Update Server Release (update.sh)" : "更新 Server 发行版 (update.sh)"}</button>
          ${m?.gitStatus?.isGitRepo ? `
            <button type="button" class="button ghost" data-hpc-env-action="git_pull" ${m.gitStatus.dirty ? "disabled" : ""}>
              ${isEn ? "Git Fast-Forward Update (git pull)" : "Git 同步最新版本 (git pull --ff-only)"}
            </button>
          ` : ""}
        </div>

        <div class="hpc-field">
          <label>${isEn ? "Server Root Path" : "当前绑定的 CGAT Server 路径"}</label>
          <code>${escapeHtml(m?.serverRoot || (isEn ? "(Not configured — start gpm-web with --server-root)" : "（未配置，启动 gpm-web 时请传 --server-root /path/to/GPM2.0/server）"))}</code>
        </div>

        <div class="hpc-field">
          <label>${isEn ? "One-Line Install / Upgrade (139 Mirror -> GitHub -> Offline Release Archive)" : "一行命令安装 / 升级 gpm-web（优先 139 镜像源 → GitHub Releases → 离线 Release 包）"}</label>
          <pre class="hpc-log-pre"># 1) 优先 139 镜像源，失败自动回退 GitHub Releases：
curl -fsSL https://riceome.hzau.edu.cn/cgat/downloads/install-gpm-web.sh | bash

# 2) 指定仅走 GitHub 源：
curl -fsSL https://raw.githubusercontent.com/Jianwei-Zhang/CGAT/master/GPM2.0/scripts/install-gpm-web.sh | bash -s -- --source github

# 3) 从 Release 手动下载压缩包后离线安装：
bash install-gpm-web.sh --archive /path/to/GPM_Web_2.0.24_linux-${escapeHtml(hpc.environment?.arch || "x86_64")}.tar.gz</pre>
        </div>
      </section>
    </div>
  `;
}

function renderJobsAndSchedulersTab(hpc, isEn) {
  const profiles = hpc.profiles || [];
  const editing = hpc.editingProfile;
  const jobs = hpc.jobs || [];
  const filteredJobs = jobs.filter((job) => {
    if (hpc.statusFilter === "active") return !["succeeded", "failed", "cancelled"].includes(job.state);
    if (hpc.statusFilter === "succeeded") return job.state === "succeeded";
    if (hpc.statusFilter === "failed") return job.state === "failed" || job.state === "cancelled";
    return true;
  });
  const selectedJob = jobs.find((j) => j.id === hpc.selectedJobId) || filteredJobs[0] || null;
  const activeCount = jobs.filter((j) => !["succeeded", "failed", "cancelled"].includes(j.state)).length;

  return `
    <div class="hpc-grid">
      <section class="hpc-card">
        <div class="hpc-card-header">
          <h3>${isEn ? "Scheduler Profiles (Auto + Custom)" : "调度器配置（自动识别 + 自定义）"}</h3>
          <button type="button" class="button primary" data-hpc-new-profile>+ ${isEn ? "New Profile" : "新建配置"}</button>
        </div>
        <div class="hpc-profile-list">
          ${profiles.map((p) => `
            <div class="hpc-profile-item ${editing?.id === p.id ? "is-selected" : ""}">
              <div class="hpc-profile-top">
                <strong>${escapeHtml(p.name)}</strong>
                <div>
                  ${p.isDefault ? `<span class="hpc-pill hpc-pill-ok">${isEn ? "Default" : "默认"}</span>` : ""}
                  <span class="hpc-pill">${escapeHtml(p.kind.toUpperCase())}</span>
                </div>
              </div>
              <div class="hpc-env-meta">
                <span>${p.cpus} CPU / ${p.memoryGb} GB</span>
                ${p.queue ? `<span>${isEn ? "Queue" : "队列"}: ${escapeHtml(p.queue)}</span>` : ""}
                ${p.walltime ? `<span>${escapeHtml(p.walltime)}</span>` : ""}
                ${p.condaEnv ? `<span>env: ${escapeHtml(p.condaEnv)}</span>` : ""}
              </div>
              <div class="hpc-profile-actions">
                <button type="button" class="button ghost" data-hpc-dry-run="${escapeHtml(p.id)}">${isEn ? "Dry-Run Probe" : "连通性探针测试"}</button>
                <button type="button" class="button ghost" data-hpc-edit-profile="${escapeHtml(p.id)}">${isEn ? "Customize" : "编辑/自定义"}</button>
                <button type="button" class="button ghost" data-hpc-delete-profile="${escapeHtml(p.id)}">${isEn ? "Delete" : "删除"}</button>
              </div>
            </div>
          `).join("")}
        </div>

        ${editing ? renderProfileEditor(editing, isEn) : ""}
      </section>

      <section class="hpc-card">
        <div class="hpc-card-header">
          <h3>${isEn ? `Execution Queue (${activeCount} active / ${jobs.length} total)` : `作业执行队列（${activeCount} 活跃 / 共 ${jobs.length} 条）`}</h3>
          <div class="hpc-tabs">
            ${[
              ["all", isEn ? "All" : "全部"],
              ["active", isEn ? "Active" : "运行/排队"],
              ["succeeded", isEn ? "Succeeded" : "已完成"],
              ["failed", isEn ? "Failed" : "失败/取消"],
            ].map(([val, lbl]) => `
              <button type="button" class="button ${hpc.statusFilter === val ? "primary" : "ghost"}" data-hpc-filter="${val}">${lbl}</button>
            `).join("")}
          </div>
        </div>

        <div class="hpc-jobs-split">
          <div class="hpc-job-list">
            ${filteredJobs.length
              ? filteredJobs.map((job) => `
                <div class="hpc-job-row ${selectedJob?.id === job.id ? "is-selected" : ""}" data-hpc-select-job="${escapeHtml(job.id)}">
                  <div class="hpc-profile-top">
                    <strong>${escapeHtml(job.title)}</strong>
                    ${stateBadge(job.state, isEn)}
                  </div>
                  <div class="hpc-env-meta">
                    ${job.metadata?.projectName ? `<span class="hpc-pill hpc-pill-info" title="${escapeHtml(job.metadata.projectId || "")}">📁 ${escapeHtml(job.metadata.projectName)}${job.metadata?.projectMode ? ` · 模式 ${escapeHtml(job.metadata.projectMode)}` : ""}</span>` : ""}
                    <span>${escapeHtml(kindLabel(job.kind, isEn))}</span>
                    <span>${escapeHtml(job.schedulerKind.toUpperCase())}${job.externalJobId ? ` #${escapeHtml(job.externalJobId)}` : ""}</span>
                  </div>
                  ${renderCompactProgressBar(job, hpc.progressByJobId?.[job.id], isEn)}
                  ${job.state === "succeeded" ? `
                    <div class="hpc-profile-actions">
                      <a class="button ghost hpc-mini-link" href="${escapeHtml(buildJobReportUrl(job.id))}" target="_blank" rel="noopener" data-hpc-report-link>${isEn ? "Full Process Report" : "全过程报告"}</a>
                    </div>
                  ` : ""}
                </div>
              `).join("")
              : `<div class="spp-empty">${isEn ? "No jobs yet. Start a Raw Data Pipeline, check your environment, or run a Dry-Run Probe." : "暂无作业记录。可在顶部「从原始数据开始」建项目，或先运行环境体检/连通性探针。"}</div>`}
          </div>

          <div class="hpc-job-detail">
            ${selectedJob ? renderJobDetail(selectedJob, hpc, isEn) : `<div class="spp-empty">${isEn ? "Select a job to inspect script and logs." : "点击左侧作业查看提交脚本与实时日志。"}</div>`}
          </div>
        </div>
      </section>
    </div>
  `;
}

function renderProfileEditor(p, isEn) {
  const custom = p.custom || defaultCustomConfig();
  return `
    <form class="hpc-form-grid" data-hpc-profile-form>
      <input type="hidden" name="id" value="${escapeHtml(p.id || "")}" />
      <div class="hpc-field is-full">
        <label>${isEn ? "Profile Name" : "配置名称"}</label>
        <input name="name" value="${escapeHtml(p.name || "")}" placeholder="e.g. 180-donau-x86-large" required />
      </div>
      <div class="hpc-field">
        <label>${isEn ? "Scheduler System" : "作业调度系统"}</label>
        <select name="kind" data-hpc-kind-select>
          ${SCHEDULER_KINDS.map((k) => `<option value="${k.value}" ${p.kind === k.value ? "selected" : ""}>${escapeHtml(k.label)}</option>`).join("")}
        </select>
      </div>
      <div class="hpc-field">
        <label>${isEn ? "Queue / Partition" : "队列 / 分区 (Queue)"}</label>
        <input name="queue" value="${escapeHtml(p.queue || "")}" placeholder="e.g. normal / x86 / arm" />
      </div>
      <div class="hpc-field">
        <label>${isEn ? "CPUs" : "CPU 核数"}</label>
        <input type="number" min="1" max="512" name="cpus" value="${Number(p.cpus || 16)}" />
      </div>
      <div class="hpc-field">
        <label>${isEn ? "Memory (GB, 0 = auto/unrestricted)" : "内存 (GB，0 表示不限/自动)"}</label>
        <input type="number" min="0" max="4096" name="memoryGb" value="${Number(p.memoryGb ?? 0)}" />
      </div>
      <div class="hpc-field">
        <label>${isEn ? "Walltime (optional)" : "最大运行时间（可留空）"}</label>
        <input name="walltime" value="${escapeHtml(p.walltime ?? "")}" placeholder="24:00:00" />
      </div>
      <div class="hpc-field">
        <label>${isEn ? "Account / Project" : "计费组 / 项目号"}</label>
        <input name="account" value="${escapeHtml(p.account || "")}" placeholder="optional" />
      </div>
      <div class="hpc-field">
        <label>${isEn ? "Managed Env Name" : "前置激活环境名 (mamba/conda)"}</label>
        <input name="condaEnv" value="${escapeHtml(p.condaEnv || "")}" placeholder="cgat-server" />
      </div>
      <div class="hpc-field">
        <label>${isEn ? "Node Architecture Hint" : "目标架构备注"}</label>
        <input name="archHint" value="${escapeHtml(p.archHint || "")}" placeholder="x86_64 / aarch64" />
      </div>
      <div class="hpc-field is-full">
        <label>${isEn ? "Setup Commands (one per line, e.g. module load)" : "环境初始化命令（每行一条，如 module load）"}</label>
        <textarea name="setupCommands" rows="2">${escapeHtml((p.setupCommands || []).join("\n"))}</textarea>
      </div>
      <div class="hpc-field is-full">
        <label>${isEn ? "Extra Scheduler Directives (one per line, e.g. #DSUB / #SBATCH / #BSUB)" : "自定义调度指令头（每行一条，如 #DSUB / #SBATCH / #BSUB）"}</label>
        <textarea name="extraDirectives" rows="2" placeholder="#DSUB -A my_group">${escapeHtml((p.extraDirectives || []).join("\n"))}</textarea>
      </div>
      ${p.kind === "custom" ? `
        <div class="hpc-custom-box">
          <div class="hpc-field is-full">
            <label>${isEn ? "Custom Submit Command (required; supports {{script}}, {{queue}}, {{cpus}}, {{memory_gb}})" : "自定义提交命令（必填，如 jhsub {{script}}；留空下方各项将自动用哨兵追踪）"}</label>
            <input name="customSubmitCmd" value="${escapeHtml(custom.submitCmd)}" placeholder="e.g. jhsub {{script}}" required />
          </div>
          <div class="hpc-field is-full">
            <label>${isEn ? "Custom Status Command (optional — leave empty to auto-track via sentinel)" : "自定义查询状态命令（选填 — 留空时自动通过脚本哨兵追踪运行与完成状态）"}</label>
            <input name="customStatusCmd" value="${escapeHtml(custom.statusCmd || "")}" placeholder="${isEn ? "optional" : "选填，留空自动哨兵追踪"}" />
          </div>
          <div class="hpc-field is-full">
            <label>${isEn ? "Custom Cancel Command (optional)" : "自定义取消命令（选填）"}</label>
            <input name="customCancelCmd" value="${escapeHtml(custom.cancelCmd || "")}" placeholder="${isEn ? "optional" : "选填"}" />
          </div>
          <div class="hpc-field is-full">
            <label>${isEn ? "Job ID Extraction Regex (optional)" : "作业号提取正则（选填）"}</label>
            <input name="customJobIdRegex" value="${escapeHtml(custom.jobIdRegex || "")}" />
          </div>
        </div>
      ` : ""}
      <div class="hpc-field is-full">
        <label><input type="checkbox" name="isDefault" ${p.isDefault ? "checked" : ""} /> ${isEn ? "Set as default profile" : "设为默认调度配置"}</label>
      </div>
      <div class="hpc-field is-full">
        <div class="hpc-profile-actions">
          <button type="submit" class="button primary">${isEn ? "Save Profile" : "保存配置"}</button>
          <button type="button" class="button ghost" data-hpc-cancel-edit>${isEn ? "Cancel" : "取消"}</button>
        </div>
      </div>
    </form>
  `;
}

function renderJobDetail(job, hpc, isEn) {
  const isTerminal = ["succeeded", "failed", "cancelled"].includes(job.state);
  const canOpenWorkspace = Boolean(job.serverWorkspaceRoot) && job.state === "succeeded" && job.kind !== "manual_refinement";
  const autoImportStatus = job.metadata?.autoImportStatus || "";
  const canRetryManualImport = job.kind === "manual_refinement"
    && (job.state === "succeeded" || (job.state === "failed" && job.exitCode === 1))
    && autoImportStatus !== "imported";
  const projectId = job.metadata?.projectId || "";
  const projectName = job.metadata?.projectName || "";
  const projectMode = job.metadata?.projectMode || "";
  const jobCfg = job.metadata?.jobConfig || { gapTools: ["degap"], telomereTools: ["degap"] };
  const profiles = hpc.profiles || [];
  const selectedProfileId = jobCfg.profileId || job.profileId || profiles.find((p) => p.isDefault)?.id || profiles[0]?.id || "";
  const progress = hpc.progressByJobId?.[job.id] || null;
  const reports = progress?.reports || [{
    id: "default",
    title: isEn ? "Full Process Report (HTML)" : "全过程报告 (HTML)",
    url: buildJobReportUrl(job.id),
  }];
  const logText = hpc.logChunk?.jobId === job.id && hpc.logChunk?.stream === hpc.logStream
    ? (hpc.logChunk.content || (isEn ? "(empty log)" : "（日志为空）"))
    : (isEn ? "Loading log..." : "正在读取日志...");

  return `
    <div class="hpc-profile-top">
      <div>
        <strong>${escapeHtml(job.title)}</strong>
        <div class="hpc-env-meta">
          ${projectId ? `<button type="button" class="hpc-pill hpc-pill-info hpc-clickable-pill" data-hpc-jump-project="${escapeHtml(projectId)}">📁 ${isEn ? "Project:" : "所属项目："} ${escapeHtml(projectName || projectId)}${projectMode ? `（模式 ${escapeHtml(projectMode)}）` : ""} ↗</button>` : ""}
          <span>ID: ${escapeHtml(job.id)}</span>
          ${job.externalJobId ? `<span>${escapeHtml(job.schedulerKind.toUpperCase())}: #${escapeHtml(job.externalJobId)}</span>` : ""}
          <span>Profile: ${escapeHtml(job.profileName)}</span>
        </div>
      </div>
      <div class="hpc-profile-actions">
        ${stateBadge(job.state, isEn)}
        ${autoImportStatus === "imported" ? `<span class="hpc-pill hpc-pill-ok">${isEn ? "Auto-Imported" : "已自动回流项目"}</span>` : ""}
        ${isTerminal ? `<a class="button primary hpc-mini-link" href="${escapeHtml(reports[0].url)}" target="_blank" rel="noopener" data-hpc-report-link>${isEn ? "Full Process Report" : "查看全过程报告"}</a>` : ""}
        ${canRetryManualImport ? `<button type="button" class="button primary" data-hpc-import-mref-job="${escapeHtml(job.id)}">${isEn ? "Verify & Import Results" : "校验并回流结果"}</button>` : ""}
        ${canOpenWorkspace ? `<button type="button" class="button primary" data-hpc-open-job-ws="${escapeHtml(job.serverWorkspaceRoot)}">${isEn ? "Open as GPM Project" : "直接打开为 GPM 项目"}</button>` : ""}
        ${!isTerminal ? `<button type="button" class="button ghost" data-hpc-cancel-job="${escapeHtml(job.id)}">${isEn ? "Terminate Job" : "终止作业"}</button>` : ""}
      </div>
    </div>
    ${renderCompactProgressBar(job, progress, isEn)}
    ${projectId ? `
      <details class="hpc-reconfig-box" data-hpc-job-reconfig>
        <summary>${isEn ? "Modify Submission Params & Refinement Tools / Resubmit for this Project" : "修改该项目的作业提交参数与精修工具（支持终止后重新提交）"}</summary>
        <form class="hpc-form-grid" data-hpc-job-resubmit-form="${escapeHtml(projectId)}" data-hpc-job-active="${!isTerminal ? "1" : "0"}">
          <div class="hpc-field">
            <label>${isEn ? "Scheduler Profile" : "调度配置 (Profile)"}</label>
            <select name="profileId">
              ${profiles.map((p) => `<option value="${escapeHtml(p.id)}" ${p.id === selectedProfileId ? "selected" : ""}>${escapeHtml(p.name)} [${escapeHtml(p.kind.toUpperCase())}]</option>`).join("")}
            </select>
          </div>
          <div class="hpc-field">
            <label>${isEn ? "Queue Override" : "队列（留空用默认）"}</label>
            <input name="queue" value="${escapeHtml(jobCfg.queue || "")}" placeholder="normal / x86 / arm" />
          </div>
          <div class="hpc-field">
            <label>${isEn ? "CPUs / Threads" : "CPU 核数 (-t)"}</label>
            <input type="number" min="1" max="512" name="cpus" value="${escapeHtml(jobCfg.cpus ?? "")}" placeholder="16" />
          </div>
          <div class="hpc-field">
            <label>${isEn ? "Memory GB (0=auto)" : "内存 GB (0=自动)"}</label>
            <input type="number" min="0" max="4096" name="memoryGb" value="${escapeHtml(jobCfg.memoryGb ?? "")}" placeholder="0" />
          </div>
          <div class="hpc-field">
            <label>${isEn ? "Walltime" : "运行时长"}</label>
            <input name="walltime" value="${escapeHtml(jobCfg.walltime ?? "")}" placeholder="24:00:00" />
          </div>
          <div class="hpc-field">
            <label>${isEn ? "Extra Args" : "额外参数"}</label>
            <input name="extraArgs" value="${escapeHtml(jobCfg.extraArgs || "")}" />
          </div>
          <div class="hpc-field is-full">
            <label>${isEn ? "Gap Refinement Tools" : "Gap 填补精修工具（默认 degap）"}</label>
            <div class="hpc-checkbox-row">
              ${GAP_TOOL_OPTIONS.map((t) => `<label class="hpc-check-chip"><input type="checkbox" name="gapTools" value="${t.value}" ${(jobCfg.gapTools || ["degap"]).includes(t.value) ? "checked" : ""} />${escapeHtml(t.label)}</label>`).join("")}
            </div>
          </div>
          <div class="hpc-field is-full">
            <label>${isEn ? "Telomere Refinement Tools" : "端粒延伸精修工具（默认 degap）"}</label>
            <div class="hpc-checkbox-row">
              ${TEL_TOOL_OPTIONS.map((t) => `<label class="hpc-check-chip"><input type="checkbox" name="telomereTools" value="${t.value}" ${(jobCfg.telomereTools || ["degap"]).includes(t.value) ? "checked" : ""} />${escapeHtml(t.label)}</label>`).join("")}
            </div>
          </div>
          <div class="hpc-field is-full">
            <div class="hpc-profile-actions">
              <button type="submit" class="button primary">
                ${!isTerminal
                  ? (isEn ? "Terminate Current & Resubmit with New Config" : "终止当前作业并用新配置重新提交")
                  : (isEn ? "Save New Config & Resubmit Project" : "保存新配置并重新提交作业")}
              </button>
            </div>
          </div>
        </form>
      </details>
    ` : ""}
    ${reports.length > 1 ? `
      <div class="hpc-tabs">
        ${reports.map((r) => `<a class="button ghost hpc-mini-link" href="${escapeHtml(r.url)}" target="_blank" rel="noopener">${escapeHtml(r.title)}</a>`).join("")}
      </div>
    ` : ""}
    ${job.schedulerKind === "manual" && job.state === "queued" ? `
      <div class="hpc-direct-open-bar">
        <span>
          ${isEn
            ? "Script ready for external submission. Run it with your cluster's submit command — progress, logs & reports will track automatically:"
            : "脚本已就绪，请用您集群的任意命令提交下方脚本（开始执行后，面板会自动追踪进度条、日志与全过程报告）："}
          <code>${escapeHtml(job.scriptPath)}</code>
        </span>
      </div>
    ` : ""}
    ${job.serverWorkspaceRoot ? `<div class="hpc-env-meta"><span>${isEn ? "Workspace:" : "工作区："} <code>${escapeHtml(job.serverWorkspaceRoot)}</code></span></div>` : ""}
    ${job.errorMessage ? `<div class="spp-error">${escapeHtml(job.errorMessage)}</div>` : ""}
    <div class="hpc-tabs">
      ${[
        ["stdout", "Stdout"],
        ["stderr", "Stderr"],
        ["script", isEn ? "Submitted Script" : "提交脚本"],
      ].map(([s, lbl]) => `
        <button type="button" class="button ${hpc.logStream === s ? "primary" : "ghost"}" data-hpc-log-stream="${s}">${lbl}</button>
      `).join("")}
      <button type="button" class="button ghost" data-hpc-reload-log>${isEn ? "Reload Log" : "刷新日志"}</button>
    </div>
    <pre class="hpc-log-pre">${escapeHtml(logText)}</pre>
  `;
}

function patchHpcState(store, patch) {
  const prev = getHpcState(store.getState());
  store.setState({ hpcJobs: { ...prev, ...patch } });
}

function patchPipelineDraft(store, patch) {
  const prev = getHpcState(store.getState());
  const draft = { ...(prev.pipelineDraft || defaultPipelineDraft()), ...patch };
  store.setState({ hpcJobs: { ...prev, pipelineDraft: draft } });
}

export async function refreshHpcJobsState(store, { poll = false } = {}) {
  patchHpcState(store, { loading: true, error: "" });
  try {
    const [detectRes, profilesRes, jobsRes, managedEnv] = await Promise.all([
      detectSchedulers(),
      listSchedulerProfiles(),
      poll ? pollHpcJobs() : listHpcJobs(100),
      fetchManagedEnvStatus().catch(() => null),
    ]);
    const jobs = jobsRes.items || [];
    const current = getHpcState(store.getState());
    const selectedJobId = jobs.some((j) => j.id === current.selectedJobId)
      ? current.selectedJobId
      : (jobs[0]?.id || "");
    patchHpcState(store, {
      loaded: true,
      loading: false,
      environment: detectRes.environment || null,
      managedEnv,
      profilesPath: profilesRes.profilesPath || detectRes.profilesPath || "",
      profiles: profilesRes.items || [],
      jobs,
      selectedJobId,
    });
    if (selectedJobId) {
      await Promise.all([
        loadSelectedJobLog(store, selectedJobId, getHpcState(store.getState()).logStream || "stdout"),
        loadJobProgress(store, selectedJobId),
      ]);
    }
  } catch (err) {
    patchHpcState(store, { loading: false, error: err?.message || String(err) });
  }
}

async function loadJobProgress(store, jobId) {
  try {
    const snapshot = await fetchHpcJobProgress(jobId);
    const prev = getHpcState(store.getState());
    patchHpcState(store, {
      progressByJobId: { ...(prev.progressByJobId || {}), [jobId]: snapshot },
    });
    return snapshot;
  } catch {
    return null;
  }
}

async function openJobProgressModal(store, jobId) {
  const doc = globalThis.document;
  if (!doc?.body) return;
  const state = store.getState();
  const isEn = state.locale === "en";
  const job = (getHpcState(state).jobs || []).find((j) => j.id === jobId);
  if (!job) return;

  const dialog = doc.createElement("dialog");
  dialog.className = "app-dialog hpc-progress-dialog";
  doc.body.append(dialog);

  const renderModalContent = (snapshot) => {
    const p = estimateCompactProgress(job, snapshot);
    const steps = snapshot?.steps || [];
    const lines = snapshot?.recentLines || [];
    const reports = snapshot?.reports || [];
    dialog.innerHTML = `
      <div class="spp-shell">
        <div class="spp-header">
          <div>
            <h3 class="spp-title">${escapeHtml(job.title)}</h3>
            <p class="spp-subtitle">
              ID: ${escapeHtml(job.id)} · ${escapeHtml(job.schedulerKind.toUpperCase())}${job.externalJobId ? ` #${escapeHtml(job.externalJobId)}` : ""} ·
              ${isEn ? "Elapsed:" : "已耗时："} ${escapeHtml(formatDuration(snapshot?.elapsedSeconds))}
            </p>
          </div>
          <div class="hpc-profile-actions">
            <button type="button" class="button ghost" data-prog-refresh>${isEn ? "Refresh" : "刷新进度"}</button>
            <button type="button" class="button ghost" data-prog-close>&times;</button>
          </div>
        </div>
        <div class="hpc-progress-modal-body">
          ${renderCompactProgressBar(job, snapshot, isEn)}
          <div class="hpc-card">
            <div class="hpc-card-header"><h3>${isEn ? `Stage Breakdown (${p.completedSteps}/${p.totalSteps})` : `阶段执行明细（${p.completedSteps}/${p.totalSteps}）`}</h3></div>
            <table class="hpc-stage-table">
              <thead>
                <tr>
                  <th>${isEn ? "Stage" : "阶段"}</th>
                  <th>${isEn ? "Status" : "状态"}</th>
                  <th>${isEn ? "Mode" : "执行方式"}</th>
                  <th>${isEn ? "Duration" : "耗时"}</th>
                  <th>${isEn ? "Detail" : "说明"}</th>
                </tr>
              </thead>
              <tbody>
                ${steps.length ? steps.map((s) => `
                  <tr>
                    <td><strong>${escapeHtml(s.name)}</strong></td>
                    <td><span class="hpc-pill ${s.status === "succeeded" || s.status === "cached" ? "hpc-pill-ok" : s.status === "running" ? "hpc-pill-info" : s.status === "failed" ? "hpc-pill-err" : ""}">${escapeHtml(s.status)}</span></td>
                    <td>${escapeHtml(s.execution || "-")}</td>
                    <td>${escapeHtml(formatDuration(s.durationSeconds))}</td>
                    <td>${escapeHtml(s.detail || "-")}</td>
                  </tr>
                `).join("") : `<tr><td colspan="5">${isEn ? "Loading stages..." : "正在读取阶段信息..."}</td></tr>`}
              </tbody>
            </table>
          </div>
          <div class="hpc-card">
            <div class="hpc-card-header"><h3>${isEn ? "Recent Progress Log" : "最新实时进度日志"}</h3></div>
            <pre class="hpc-log-pre">${escapeHtml(lines.length ? lines.join("\n") : (isEn ? "(No progress lines yet)" : "（暂无进度日志输出）"))}</pre>
          </div>
        </div>
        <div class="spp-footer">
          <div class="hpc-tabs">
            ${reports.map((r, i) => `<a class="button ${i === 0 ? "primary" : "ghost"} hpc-mini-link" href="${escapeHtml(r.url)}" target="_blank" rel="noopener">${escapeHtml(r.title)}</a>`).join("")}
          </div>
          <button type="button" class="button ghost" data-prog-close>${isEn ? "Close" : "关闭"}</button>
        </div>
      </div>
    `;
  };

  renderModalContent(getHpcState(state).progressByJobId?.[jobId] || null);
  dialog.addEventListener("click", async (e) => {
    if (e.target.closest("[data-prog-close]")) {
      if (dialog.open) dialog.close();
      dialog.remove();
      return;
    }
    if (e.target.closest("[data-prog-refresh]")) {
      const fresh = await loadJobProgress(store, jobId);
      renderModalContent(fresh);
    }
  });
  dialog.addEventListener("cancel", () => dialog.remove());
  if (typeof dialog.showModal === "function") dialog.showModal();
  else dialog.setAttribute("open", "");
  const fresh = await loadJobProgress(store, jobId);
  if (dialog.isConnected) renderModalContent(fresh);
}

async function loadSelectedJobLog(store, jobId, stream = "stdout") {
  try {
    const chunk = await readHpcJobLog(jobId, stream, 65536);
    patchHpcState(store, { logStream: stream, logChunk: chunk });
  } catch (err) {
    patchHpcState(store, {
      logStream: stream,
      logChunk: { jobId, stream, content: `[Failed to read log] ${err?.message || err}` },
    });
  }
}

export async function openServerWorkspacePath(store, chosen) {
  const state = store.getState();
  const isEn = state.locale === "en";
  patchHpcState(store, {
    directOpenBusy: true,
    directOpenMessage: isEn ? `Inspecting ${chosen}...` : `正在检查 ${chosen}...`,
    error: "",
  });

  try {
    const inspected = await inspectServerWorkspace(chosen);
    let workspaceToOpen = "";
    if (inspected.kind === "gpm_workspace") {
      workspaceToOpen = inspected.path;
    } else if (inspected.extractedBundleCandidates?.length) {
      const bundleDir = inspected.extractedBundleCandidates[0];
      patchHpcState(store, {
        directOpenMessage: isEn ? `Importing extracted server bundle ${bundleDir}...` : `正在服务端直接导入解压交付目录（免下载）：${bundleDir}...`,
      });
      const res = await importExtractedBundle({ extractedPath: bundleDir, stateOrLocale: state.locale });
      workspaceToOpen = res.workspaceRoot || bundleDir;
      await linkServerWorkspace({
        workspaceRoot: workspaceToOpen,
        serverWorkspaceRoot: inspected.path,
        sourceKind: "extracted",
      }).catch(() => {});
    } else if (inspected.suggestedOpenPath && /\.(zip|tar\.gz|tgz)$/i.test(inspected.suggestedOpenPath)) {
      const zipPath = inspected.suggestedOpenPath;
      const defaultRoot = state.hpcCapabilities?.workspaceRoot || "";
      const baseName = inspected.path.split("/").filter(Boolean).pop() || "server_project";
      const targetWs = defaultRoot ? `${defaultRoot.replace(/\/+$/, "")}/${baseName}` : `${inspected.path}/.gpm_workspace`;
      patchHpcState(store, {
        directOpenMessage: isEn ? `Importing server archive in place: ${zipPath}...` : `正在服务端原地导入交付包（无需下载）：${zipPath}...`,
      });
      const res = await importZipBundle({ zipPath, workspaceRoot: targetWs, stateOrLocale: state.locale });
      workspaceToOpen = res.workspaceRoot || targetWs;
      await linkServerWorkspace({
        workspaceRoot: workspaceToOpen,
        serverWorkspaceRoot: inspected.path,
        sourceKind: "server_archive",
      }).catch(() => {});
    } else {
      throw new Error(
        isEn
          ? `No GPM database, extracted bundle, or delivery archive found in ${chosen}.`
          : `目录 ${chosen} 下未找到 gpm.db、未压缩交付目录或 07_delivery 交付包。`,
      );
    }

    await openProjectWorkspace(store, workspaceToOpen, { activateFirstProject: true });
    patchHpcState(store, { directOpenBusy: false, directOpenMessage: "" });
    store.setState({ activeRoute: "importer" });
  } catch (err) {
    patchHpcState(store, {
      directOpenBusy: false,
      directOpenMessage: "",
      error: err?.message || String(err),
    });
  }
}

async function handleDirectOpenServerWorkspace(store) {
  const state = store.getState();
  const isEn = state.locale === "en";
  const chosen = await requestServerPathPicker({
    mode: "workspace",
    title: isEn ? "Select Server Workspace or Bundle" : "选择 180 / 服务器上的工作区或交付目录",
    locale: state.locale,
  });
  if (!chosen) return;
  await openServerWorkspacePath(store, chosen);
}

function buildPipelinePayload(draft) {
  return {
    projectName: draft.projectName || "",
    entryMode: draft.entryMode || "denovo",
    referenceFasta: draft.referenceFasta || "",
    backboneFasta: draft.backboneFasta || "",
    assemblies: draft.assemblies || [],
    hifiReads: draft.hifiReads || [],
    ontReads: draft.ontReads || [],
    cenFasta: draft.cenFasta || "",
    outputDir: draft.outputDir || "",
    gapTools: draft.gapTools || [],
    telomereTools: draft.telomereTools || "",
    threads: draft.threads ? Number(draft.threads) : null,
    extraArgs: draft.extraArgs || "",
    profileId: draft.profileId || "",
    inputStagingMode: draft.inputStagingMode || "symlink",
    rawDataDir: draft.rawDataDir || "",
    confirmMove: Boolean(draft.confirmMove),
    scriptOverride: draft.scriptOverride ? draft.scriptOverride : null,
  };
}

export function bindHpcJobsPage(host, store) {
  const root = host.querySelector("[data-hpc-jobs-root]");
  if (!root) return;

  const hpc = getHpcState(store.getState());
  if (!hpc.loaded && !hpc.loading) {
    void refreshHpcJobsState(store);
  }

  root.addEventListener("click", async (event) => {
    const state = store.getState();
    const current = getHpcState(state);
    const draft = current.pipelineDraft || defaultPipelineDraft();
    const isEn = state.locale === "en";

    const jumpProjBtn = event.target.closest("[data-hpc-jump-project]");
    if (jumpProjBtn) {
      const pid = jumpProjBtn.dataset.hpcJumpProject;
      const prevProj = state.hpcProjects || {};
      store.setState({
        activeRoute: "importer",
        hpcProjects: { ...prevProj, selectedProjectId: pid },
      });
      return;
    }

    if (event.target.closest("[data-hpc-check-self-update]")) {
      try {
        const status = await fetchSelfUpdateStatus(true);
        store.setState({ hpcSelfUpdate: status });
        await requestAppNotice(
          status.hasUpdate
            ? (isEn ? `New version v${status.latestVersion} available (${status.source})!` : `检测到新版 CGAT v${status.latestVersion}（来源：${status.source}），可点击「一键在线更新 CGAT」。`)
            : (status.error || (isEn ? `Already on latest version (v${status.currentVersion}).` : `当前已是最新版本（v${status.currentVersion}）。`)),
          { locale: state.locale },
        );
      } catch (err) {
        patchHpcState(store, { error: err?.message || String(err) });
      }
      return;
    }

    if (event.target.closest("[data-hpc-apply-self-update]")) {
      const ok = await requestAppConfirm(
        isEn
          ? "Download and atomically update CGAT / gpm-web now? Running cluster jobs will not be interrupted."
          : "确定立即在线下载并原子更新 CGAT / gpm-web 吗？（正在集群或后台运行的计算作业不受影响）",
        { locale: state.locale },
      );
      if (!ok) return;
      try {
        const res = await applySelfUpdate({ source: "auto" });
        const job = res.job;
        const nextJobs = [job, ...(current.jobs || []).filter((j) => j.id !== job.id)];
        patchHpcState(store, {
          activeTab: "jobs",
          jobs: nextJobs,
          selectedJobId: job.id,
          error: "",
        });
        void loadSelectedJobLog(store, job.id, "stdout");
      } catch (err) {
        patchHpcState(store, { error: err?.message || String(err) });
      }
      return;
    }

    const tabBtn = event.target.closest("[data-hpc-tab]");
    if (tabBtn) {
      patchHpcState(store, { activeTab: tabBtn.dataset.hpcTab, error: "" });
      return;
    }

    if (event.target.closest("[data-hpc-direct-open]")) {
      void handleDirectOpenServerWorkspace(store);
      return;
    }

    const openJobWsBtn = event.target.closest("[data-hpc-open-job-ws]");
    if (openJobWsBtn) {
      void openServerWorkspacePath(store, openJobWsBtn.dataset.hpcOpenJobWs);
      return;
    }

    const importMrefBtn = event.target.closest("[data-hpc-import-mref-job]");
    if (importMrefBtn) {
      const jobId = importMrefBtn.dataset.hpcImportMrefJob;
      try {
        const res = await importManualRefinementFromJob(jobId);
        const updated = res.job;
        patchHpcState(store, {
          jobs: (current.jobs || []).map((j) => (j.id === updated.id ? updated : j)),
          error: "",
        });
        window.dispatchEvent(new Event("gpm-next:route-refresh"));
      } catch (err) {
        patchHpcState(store, { error: err?.message || String(err) });
      }
      return;
    }

    if (event.target.closest("[data-hpc-redetect]") || event.target.closest("[data-hpc-refresh-env]")) {
      try {
        const [res, managedEnv] = await Promise.all([
          redetectSchedulers(),
          fetchManagedEnvStatus().catch(() => null),
        ]);
        patchHpcState(store, { environment: res.environment, managedEnv, error: "" });
      } catch (err) {
        patchHpcState(store, { error: err?.message || String(err) });
      }
      return;
    }

    if (event.target.closest("[data-hpc-poll]")) {
      void refreshHpcJobsState(store, { poll: true });
      return;
    }

    // Environment actions (install_micromamba / check / install / update / git_pull)
    const envActionBtn = event.target.closest("[data-hpc-env-action]");
    if (envActionBtn) {
      const action = envActionBtn.dataset.hpcEnvAction;
      if (action === "update" || action === "git_pull") {
        const ok = await requestAppConfirm(
          isEn
            ? `Run '${action}' on the managed CGAT Server environment now?`
            : `确定现在执行版本更新操作「${action}」吗？（将作为受管作业执行并实时展示日志）`,
          { locale: state.locale },
        );
        if (!ok) return;
      }
      try {
        const res = await runManagedEnvAction({
          action,
          manager: current.envManagerChoice || "auto",
          runOnLocal: true,
        });
        const job = res.job;
        const nextJobs = [job, ...(current.jobs || []).filter((j) => j.id !== job.id)];
        const stayOnCurrentTab = action === "install_micromamba" || action === "install" || action === "update_env" || action === "check";
        patchHpcState(store, {
          activeTab: stayOnCurrentTab ? (current.activeTab || "environment") : "jobs",
          jobs: nextJobs,
          selectedJobId: job.id,
          error: "",
        });
        void loadSelectedJobLog(store, job.id, "stdout");
        void loadJobProgress(store, job.id);
      } catch (err) {
        patchHpcState(store, { error: err?.message || String(err) });
      }
      return;
    }

    // Raw Data Pipeline wizard controls
    const pipeModeBtn = event.target.closest("[data-hpc-pipe-mode]");
    if (pipeModeBtn) {
      patchPipelineDraft(store, { entryMode: pipeModeBtn.dataset.hpcPipeMode, preview: null, scriptOverride: "" });
      return;
    }

    const pipePickBtn = event.target.closest("[data-hpc-pipe-pick]");
    if (pipePickBtn) {
      const field = pipePickBtn.dataset.hpcPipePick;
      const isDir = field === "outputDir" || field === "rawDataDir";
      const chosen = await requestServerPathPicker({
        mode: isDir ? "directory" : "file",
        extensions: isDir ? [] : ["fa", "fasta", "fna", "gz"],
        locale: state.locale,
      });
      if (chosen) {
        patchPipelineDraft(store, { [field]: chosen, preview: null, scriptOverride: "" });
      }
      return;
    }

    const pipeAddManualBtn = event.target.closest("[data-hpc-pipe-add-manual]");
    if (pipeAddManualBtn) {
      const field = pipeAddManualBtn.dataset.hpcPipeAddManual;
      const input = root.querySelector(`[data-hpc-pipe-manual="${field}"]`);
      const raw = String(input?.value || "").trim();
      if (raw) {
        const list = Array.from(new Set([...(draft[field] || []), raw]));
        patchPipelineDraft(store, { [field]: list, preview: null, scriptOverride: "" });
      }
      return;
    }

    const pipeAddBtn = event.target.closest("[data-hpc-pipe-add]");
    if (pipeAddBtn) {
      const field = pipeAddBtn.dataset.hpcPipeAdd;
      const isReads = field === "hifiReads" || field === "ontReads";
      const chosen = await requestServerPathPicker({
        mode: "file",
        extensions: isReads ? ["fq", "fastq", "fa", "fasta", "gz"] : ["fa", "fasta", "fna", "gz"],
        locale: state.locale,
      });
      if (chosen) {
        const list = Array.from(new Set([...(draft[field] || []), chosen]));
        patchPipelineDraft(store, { [field]: list, preview: null, scriptOverride: "" });
      }
      return;
    }

    const pipeRemoveBtn = event.target.closest("[data-hpc-pipe-remove]");
    if (pipeRemoveBtn) {
      const field = pipeRemoveBtn.dataset.hpcPipeRemove;
      const idx = Number(pipeRemoveBtn.dataset.hpcIdx);
      const list = (draft[field] || []).filter((_, i) => i !== idx);
      patchPipelineDraft(store, { [field]: list, preview: null, scriptOverride: "" });
      return;
    }

    if (event.target.closest("[data-hpc-pipe-preview]")) {
      try {
        const preview = await previewRawPipeline(buildPipelinePayload(draft));
        patchHpcState(store, { error: "" });
        patchPipelineDraft(store, { preview, scriptOverride: preview.scriptContent });
      } catch (err) {
        patchHpcState(store, { error: err?.message || String(err) });
      }
      return;
    }

    if (event.target.closest("[data-hpc-pipe-submit]")) {
      const targetProfile = (current.profiles || []).find((p) => p.id === (draft.profileId || ""))
        || (current.profiles || []).find((p) => p.isDefault)
        || (current.profiles || [])[0];
      if (
        targetProfile?.kind === "local"
        && current.environment
        && !current.environment.isClusterEnvironment
        && current.environment.suspectedLoginNode
      ) {
        const okLocal = await requestAppConfirm(
          isEn
            ? "No cluster scheduler was detected, and this host resembles a shared login node. Confirm running this heavy job locally (detached with serial queue)? If this is an unknown-scheduler cluster, cancel and switch to 'Manual (Generate Script & Track)'."
            : "未检测到常见集群调度器，且当前主机疑似共享登录节点。确定在本机直接后台运行该重计算任务吗？（若为未知调度器集群，建议点取消并改选「仅生成脚本 · 外部提交追踪」）",
          { locale: state.locale },
        );
        if (!okLocal) return;
      }
      if (draft.inputStagingMode === "move") {
        const confirmed = await requestAppConfirm(
          isEn
            ? "You selected MOVE (mv) mode. Original cluster files will be moved into 00_raw_inputs/. Continue?"
            : "你选择了移动 (mv) 原始数据模式，作业执行时会把集群上的原始文件移入工作区 00_raw_inputs/。确定提交吗？",
          { locale: state.locale },
        );
        if (!confirmed) return;
      }
      try {
        const res = await submitRawPipeline(buildPipelinePayload(draft));
        const job = res.job;
        const nextJobs = [job, ...(current.jobs || []).filter((j) => j.id !== job.id)];
        patchHpcState(store, {
          activeTab: "jobs",
          jobs: nextJobs,
          selectedJobId: job.id,
          error: "",
        });
        void loadSelectedJobLog(store, job.id, "stdout");
      } catch (err) {
        patchHpcState(store, { error: err?.message || String(err) });
      }
      return;
    }

    // Scheduler profiles & job list actions
    if (event.target.closest("[data-hpc-new-profile]")) {
      const defKind = current.environment?.defaultScheduler || "donau";
      patchHpcState(store, { editingProfile: createEmptyProfile(defKind) });
      return;
    }

    const editBtn = event.target.closest("[data-hpc-edit-profile]");
    if (editBtn) {
      const id = editBtn.dataset.hpcEditProfile;
      const found = (current.profiles || []).find((p) => p.id === id);
      if (found) {
        patchHpcState(store, { editingProfile: JSON.parse(JSON.stringify(found)) });
      }
      return;
    }

    if (event.target.closest("[data-hpc-cancel-edit]")) {
      patchHpcState(store, { editingProfile: null });
      return;
    }

    const delBtn = event.target.closest("[data-hpc-delete-profile]");
    if (delBtn) {
      const id = delBtn.dataset.hpcDeleteProfile;
      const ok = await requestAppConfirm(
        isEn ? "Delete this scheduler profile?" : "确定删除该调度器配置吗？",
        { locale: state.locale },
      );
      if (!ok) return;
      try {
        const res = await deleteSchedulerProfile(id);
        patchHpcState(store, {
          profiles: res.items || [],
          editingProfile: current.editingProfile?.id === id ? null : current.editingProfile,
        });
      } catch (err) {
        patchHpcState(store, { error: err?.message || String(err) });
      }
      return;
    }

    const dryRunBtn = event.target.closest("[data-hpc-dry-run]");
    if (dryRunBtn) {
      const id = dryRunBtn.dataset.hpcDryRun;
      try {
        const res = await runSchedulerDryRun(id);
        const job = res.job;
        const nextJobs = [job, ...(current.jobs || []).filter((j) => j.id !== job.id)];
        patchHpcState(store, { jobs: nextJobs, selectedJobId: job.id, error: "" });
        void loadSelectedJobLog(store, job.id, "stdout");
      } catch (err) {
        await requestAppNotice(err?.message || String(err), { locale: state.locale });
      }
      return;
    }

    const filterBtn = event.target.closest("[data-hpc-filter]");
    if (filterBtn) {
      patchHpcState(store, { statusFilter: filterBtn.dataset.hpcFilter });
      return;
    }

    if (event.target.closest("[data-hpc-report-link]")) {
      return;
    }

    const openProgressBtn = event.target.closest("[data-hpc-open-progress]");
    if (openProgressBtn) {
      event.stopPropagation();
      void openJobProgressModal(store, openProgressBtn.dataset.hpcOpenProgress);
      return;
    }

    const selectJobBtn = event.target.closest("[data-hpc-select-job]");
    if (selectJobBtn) {
      const jobId = selectJobBtn.dataset.hpcSelectJob;
      patchHpcState(store, { selectedJobId: jobId });
      void loadSelectedJobLog(store, jobId, current.logStream || "stdout");
      void loadJobProgress(store, jobId);
      return;
    }

    const streamBtn = event.target.closest("[data-hpc-log-stream]");
    if (streamBtn && current.selectedJobId) {
      void loadSelectedJobLog(store, current.selectedJobId, streamBtn.dataset.hpcLogStream);
      return;
    }

    if (event.target.closest("[data-hpc-reload-log]") && current.selectedJobId) {
      void loadSelectedJobLog(store, current.selectedJobId, current.logStream || "stdout");
      return;
    }

    const cancelJobBtn = event.target.closest("[data-hpc-cancel-job]");
    if (cancelJobBtn) {
      const jobId = cancelJobBtn.dataset.hpcCancelJob;
      const ok = await requestAppConfirm(
        isEn ? "Cancel this cluster job?" : "确定向调度器发送取消指令以终止该作业？",
        { locale: state.locale },
      );
      if (!ok) return;
      try {
        const res = await cancelHpcJob(jobId);
        const updated = res.job;
        patchHpcState(store, {
          jobs: (current.jobs || []).map((j) => (j.id === updated.id ? updated : j)),
        });
      } catch (err) {
        patchHpcState(store, { error: err?.message || String(err) });
      }
    }
  });

  // Live form state sync without losing cursor on text fields
  root.addEventListener("change", (event) => {
    const target = event.target;
    if (target.matches("[data-hpc-env-manager]")) {
      patchHpcState(store, { envManagerChoice: target.value });
      return;
    }
    if (target.matches("[data-hpc-pipe-confirm-move]")) {
      patchPipelineDraft(store, { confirmMove: target.checked, preview: null, scriptOverride: "" });
      return;
    }
    if (target.matches("[data-hpc-pipe-gaptool]")) {
      const current = getHpcState(store.getState());
      const draft = current.pipelineDraft || defaultPipelineDraft();
      const val = target.dataset.hpcPipeGaptool;
      const next = target.checked
        ? Array.from(new Set([...(draft.gapTools || []), val]))
        : (draft.gapTools || []).filter((x) => x !== val);
      patchPipelineDraft(store, { gapTools: next, preview: null, scriptOverride: "" });
      return;
    }
    if (target.matches("[data-hpc-pipe-input]")) {
      const key = target.dataset.hpcPipeInput;
      patchPipelineDraft(store, { [key]: target.value });
      return;
    }
    if (target.matches("[data-hpc-pipe-script]")) {
      patchPipelineDraft(store, { scriptOverride: target.value });
      return;
    }
    if (target.matches("[data-hpc-kind-select]")) {
      const current = getHpcState(store.getState());
      if (!current.editingProfile) return;
      const nextKind = target.value;
      patchHpcState(store, {
        editingProfile: {
          ...current.editingProfile,
          kind: nextKind,
          custom: nextKind === "custom" ? (current.editingProfile.custom || defaultCustomConfig()) : null,
        },
      });
    }
  });

  root.addEventListener("submit", async (event) => {
    const resubmitForm = event.target.closest("[data-hpc-job-resubmit-form]");
    if (!resubmitForm) return;
    event.preventDefault();
    const state = store.getState();
    const current = getHpcState(state);
    const isEn = state.locale === "en";
    const projectId = resubmitForm.dataset.hpcJobResubmitForm;
    const isActive = resubmitForm.dataset.hpcJobActive === "1";
    if (isActive) {
      const ok = await requestAppConfirm(
        isEn
          ? "Terminate the current active job and resubmit this project with the updated configuration?"
          : "确定先终止当前正在运行/排队的作业，并用修改后的参数重新提交该项目吗？",
        { locale: state.locale },
      );
      if (!ok) return;
    }
    const fd = new FormData(resubmitForm);
    const cpusRaw = String(fd.get("cpus") || "").trim();
    const memRaw = String(fd.get("memoryGb") || "").trim();
    const wallRaw = String(fd.get("walltime") || "").trim();
    const jobConfig = {
      profileId: String(fd.get("profileId") || "").trim(),
      queue: String(fd.get("queue") || "").trim(),
      cpus: cpusRaw ? Number(cpusRaw) : null,
      memoryGb: memRaw !== "" ? Number(memRaw) : null,
      walltime: wallRaw || null,
      gapTools: fd.getAll("gapTools").map(String),
      telomereTools: fd.getAll("telomereTools").map(String),
      extraArgs: String(fd.get("extraArgs") || "").trim(),
    };
    try {
      const res = await submitHpcProjectJob(projectId, {
        jobConfig,
        cancelExistingAndResubmit: isActive,
      });
      const job = res.job;
      const nextJobs = [job, ...(current.jobs || []).filter((j) => j.id !== job.id)];
      patchHpcState(store, { jobs: nextJobs, selectedJobId: job.id, error: "" });
      void loadSelectedJobLog(store, job.id, "stdout");
      void loadJobProgress(store, job.id);
    } catch (err) {
      patchHpcState(store, { error: err?.message || String(err) });
    }
  });

  const form = root.querySelector("[data-hpc-profile-form]");
  form?.addEventListener("submit", async (event) => {
    event.preventDefault();
    const fd = new FormData(form);
    const kind = String(fd.get("kind") || "donau");
    const splitLines = (name) =>
      String(fd.get(name) || "")
        .split("\n")
        .map((s) => s.trim())
        .filter(Boolean);
    const payload = {
      id: String(fd.get("id") || "").trim(),
      name: String(fd.get("name") || "").trim(),
      kind,
      isDefault: fd.get("isDefault") === "on",
      queue: String(fd.get("queue") || "").trim(),
      cpus: Number(fd.get("cpus") || 16),
      memoryGb: fd.get("memoryGb") === "" ? 0 : Number(fd.get("memoryGb") ?? 0),
      walltime: String(fd.get("walltime") ?? "").trim(),
      account: String(fd.get("account") || "").trim(),
      archHint: String(fd.get("archHint") || "").trim(),
      condaEnv: String(fd.get("condaEnv") || "").trim(),
      setupCommands: splitLines("setupCommands"),
      extraDirectives: splitLines("extraDirectives"),
      custom: kind === "custom"
        ? {
            ...defaultCustomConfig(),
            submitCmd: String(fd.get("customSubmitCmd") || "").trim(),
            statusCmd: String(fd.get("customStatusCmd") || "").trim(),
            cancelCmd: String(fd.get("customCancelCmd") || "").trim(),
            jobIdRegex: String(fd.get("customJobIdRegex") || "").trim(),
          }
        : null,
      allowLocalOnCluster: false,
    };
    try {
      const res = await saveSchedulerProfile(payload);
      patchHpcState(store, {
        profiles: res.items || [],
        editingProfile: null,
        error: "",
      });
    } catch (err) {
      patchHpcState(store, { error: err?.message || String(err) });
    }
  });
}
