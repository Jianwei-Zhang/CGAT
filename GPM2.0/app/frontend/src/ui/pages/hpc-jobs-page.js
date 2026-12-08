import {
  cancelHpcJob,
  deleteSchedulerProfile,
  detectSchedulers,
  inspectServerWorkspace,
  linkServerWorkspace,
  listHpcJobs,
  listSchedulerProfiles,
  pollHpcJobs,
  readHpcJobLog,
  redetectSchedulers,
  runSchedulerDryRun,
  saveSchedulerProfile,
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
  { value: "local", label: "本机进程 (Local)" },
  { value: "custom", label: "自定义调度器 (Custom)" },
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
    server_pipeline: isEn ? "Server Pipeline" : "原始数据全流程",
    server_resume: isEn ? "Server Resume" : "工作区续跑",
    manual_refinement: isEn ? "Manual Refinement" : "手动精修",
    workspace_import: isEn ? "Workspace Import" : "计算节点建库",
  };
  return map[kind] || kind;
}

function defaultCustomConfig() {
  return {
    submitCmd: "bash -lc 'echo JOB_ID=custom-1 && bash {{script}}'",
    statusCmd: "bash -lc 'echo COMPLETED'",
    cancelCmd: "bash -lc 'echo cancelled {{job_id}}'",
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

function getHpcState(state) {
  return state.hpcJobs || {
    loaded: false,
    loading: false,
    error: "",
    environment: null,
    profilesPath: "",
    profiles: [],
    editingProfile: null,
    jobs: [],
    statusFilter: "all",
    selectedJobId: "",
    logStream: "stdout",
    logChunk: null,
    directOpenBusy: false,
    directOpenMessage: "",
  };
}

export function renderHpcJobsPage(state) {
  const isEn = state.locale === "en";
  const hpc = getHpcState(state);
  const env = hpc.environment;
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
    <div class="hpc-jobs-page" data-hpc-jobs-root>
      <section class="hpc-env-banner">
        <div>
          <h2 class="hpc-env-title">${isEn ? "HPC Job Execution & Scheduler Center" : "作业执行面板与调度器管理"}</h2>
          <div class="hpc-env-meta">
            ${env ? `
              <span class="hpc-pill hpc-pill-info">${escapeHtml(env.hostname)} · ${escapeHtml(env.arch)} · ${env.cpuCount} CPUs</span>
              <span class="hpc-pill hpc-pill-ok">${isEn ? "Detected:" : "自动识别："} ${escapeHtml(env.defaultScheduler.toUpperCase())}</span>
              ${env.isClusterEnvironment
                ? `<span class="hpc-pill hpc-pill-warn">${isEn ? "Login-node guard ON" : "登录节点重计算保护已启用"}</span>`
                : `<span class="hpc-pill">${isEn ? "Workstation / Local Mode" : "单机工作站模式"}</span>`}
              ${(env.detectedSchedulers || []).map((s) => `<span class="hpc-pill" title="${escapeHtml(s.submitBin || "")}">${escapeHtml(s.kind.toUpperCase())}${s.queues?.length ? ` (${s.queues.length} queues)` : ""}</span>`).join("")}
            ` : `<span class="hpc-pill">${isEn ? "Detecting HPC environment..." : "正在探测当前集群调度环境..."}</span>`}
          </div>
        </div>
        <div class="hpc-profile-actions">
          <button type="button" class="button primary" data-hpc-direct-open ${hpc.directOpenBusy ? "disabled" : ""}>
            ${hpc.directOpenBusy
              ? (isEn ? "Opening Server Workspace..." : "正在直开服务器工作区...")
              : (isEn ? "Direct Open Server Workspace" : "直开服务器工作区（免下 Full 包）")}
          </button>
          <button type="button" class="button ghost" data-hpc-redetect>${isEn ? "Re-detect Scheduler" : "重新探测调度器"}</button>
          <button type="button" class="button ghost" data-hpc-poll>${isEn ? "Refresh Jobs" : "刷新作业状态"}</button>
        </div>
      </section>

      ${hpc.directOpenMessage ? `<div class="hpc-direct-open-bar">${escapeHtml(hpc.directOpenMessage)}</div>` : ""}
      ${hpc.error ? `<div class="spp-error">${escapeHtml(hpc.error)}</div>` : ""}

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
                  ${p.condaEnv ? `<span>conda: ${escapeHtml(p.condaEnv)}</span>` : ""}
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
                  <button type="button" class="hpc-job-row ${selectedJob?.id === job.id ? "is-selected" : ""}" data-hpc-select-job="${escapeHtml(job.id)}">
                    <div class="hpc-profile-top">
                      <strong>${escapeHtml(job.title)}</strong>
                      ${stateBadge(job.state, isEn)}
                    </div>
                    <div class="hpc-env-meta">
                      <span>${escapeHtml(kindLabel(job.kind, isEn))}</span>
                      <span>${escapeHtml(job.schedulerKind.toUpperCase())}${job.externalJobId ? ` #${escapeHtml(job.externalJobId)}` : ""}</span>
                    </div>
                    <div class="hpc-env-meta">
                      <span>${escapeHtml(job.stageSummary || job.rawStatus || "")}</span>
                    </div>
                  </button>
                `).join("")
                : `<div class="spp-empty">${isEn ? "No jobs yet. Run a Dry-Run Probe to verify your cluster scheduler." : "暂无作业记录。可先点击左侧「连通性探针测试」验证当前调度器配置。"}</div>`}
            </div>

            <div class="hpc-job-detail">
              ${selectedJob ? renderJobDetail(selectedJob, hpc, isEn) : `<div class="spp-empty">${isEn ? "Select a job to inspect script and logs." : "点击左侧作业查看提交脚本与实时日志。"}</div>`}
            </div>
          </div>
        </section>
      </div>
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
        <label>${isEn ? "Memory (GB)" : "内存 (GB)"}</label>
        <input type="number" min="1" max="4096" name="memoryGb" value="${Number(p.memoryGb || 64)}" />
      </div>
      <div class="hpc-field">
        <label>${isEn ? "Walltime" : "最大运行时间"}</label>
        <input name="walltime" value="${escapeHtml(p.walltime || "24:00:00")}" placeholder="24:00:00" />
      </div>
      <div class="hpc-field">
        <label>${isEn ? "Account / Project" : "计费组 / 项目号"}</label>
        <input name="account" value="${escapeHtml(p.account || "")}" placeholder="optional" />
      </div>
      <div class="hpc-field">
        <label>${isEn ? "Conda Environment" : "Conda 环境名"}</label>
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
            <label>${isEn ? "Custom Submit Command ({{script}}, {{queue}}, {{cpus}}, {{memory_gb}}, {{walltime}})" : "自定义提交命令（支持 {{script}} {{queue}} {{cpus}} {{memory_gb}}）"}</label>
            <input name="customSubmitCmd" value="${escapeHtml(custom.submitCmd)}" required />
          </div>
          <div class="hpc-field is-full">
            <label>${isEn ? "Custom Status Command ({{job_id}})" : "自定义查询状态命令（支持 {{job_id}}）"}</label>
            <input name="customStatusCmd" value="${escapeHtml(custom.statusCmd)}" required />
          </div>
          <div class="hpc-field is-full">
            <label>${isEn ? "Custom Cancel Command ({{job_id}})" : "自定义取消命令（支持 {{job_id}}）"}</label>
            <input name="customCancelCmd" value="${escapeHtml(custom.cancelCmd)}" required />
          </div>
          <div class="hpc-field is-full">
            <label>${isEn ? "Job ID Extraction Regex (group 1)" : "作业号提取正则（第 1 捕获组）"}</label>
            <input name="customJobIdRegex" value="${escapeHtml(custom.jobIdRegex)}" />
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
  const logText = hpc.logChunk?.jobId === job.id && hpc.logChunk?.stream === hpc.logStream
    ? (hpc.logChunk.content || (isEn ? "(empty log)" : "（日志为空）"))
    : (isEn ? "Loading log..." : "正在读取日志...");

  return `
    <div class="hpc-profile-top">
      <div>
        <strong>${escapeHtml(job.title)}</strong>
        <div class="hpc-env-meta">
          <span>ID: ${escapeHtml(job.id)}</span>
          ${job.externalJobId ? `<span>${escapeHtml(job.schedulerKind.toUpperCase())}: #${escapeHtml(job.externalJobId)}</span>` : ""}
          <span>Profile: ${escapeHtml(job.profileName)}</span>
        </div>
      </div>
      <div class="hpc-profile-actions">
        ${stateBadge(job.state, isEn)}
        ${!isTerminal ? `<button type="button" class="button ghost" data-hpc-cancel-job="${escapeHtml(job.id)}">${isEn ? "Cancel Job" : "取消作业"}</button>` : ""}
      </div>
    </div>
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

export async function refreshHpcJobsState(store, { poll = false } = {}) {
  patchHpcState(store, { loading: true, error: "" });
  try {
    const [detectRes, profilesRes, jobsRes] = await Promise.all([
      detectSchedulers(),
      listSchedulerProfiles(),
      poll ? pollHpcJobs() : listHpcJobs(100),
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
      profilesPath: profilesRes.profilesPath || detectRes.profilesPath || "",
      profiles: profilesRes.items || [],
      jobs,
      selectedJobId,
    });
    if (selectedJobId) {
      await loadSelectedJobLog(store, selectedJobId, getHpcState(store.getState()).logStream || "stdout");
    }
  } catch (err) {
    patchHpcState(store, { loading: false, error: err?.message || String(err) });
  }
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

async function handleDirectOpenServerWorkspace(store) {
  const state = store.getState();
  const isEn = state.locale === "en";
  const chosen = await requestServerPathPicker({
    mode: "workspace",
    title: isEn ? "Select Server Workspace or Bundle" : "选择 180 / 服务器上的工作区或交付目录",
    locale: state.locale,
  });
  if (!chosen) return;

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
    const isEn = state.locale === "en";

    if (event.target.closest("[data-hpc-direct-open]")) {
      void handleDirectOpenServerWorkspace(store);
      return;
    }

    if (event.target.closest("[data-hpc-redetect]")) {
      try {
        const res = await redetectSchedulers();
        patchHpcState(store, { environment: res.environment, error: "" });
      } catch (err) {
        patchHpcState(store, { error: err?.message || String(err) });
      }
      return;
    }

    if (event.target.closest("[data-hpc-poll]")) {
      void refreshHpcJobsState(store, { poll: true });
      return;
    }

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

    const selectJobBtn = event.target.closest("[data-hpc-select-job]");
    if (selectJobBtn) {
      const jobId = selectJobBtn.dataset.hpcSelectJob;
      patchHpcState(store, { selectedJobId: jobId });
      void loadSelectedJobLog(store, jobId, current.logStream || "stdout");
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

  const kindSelect = root.querySelector("[data-hpc-kind-select]");
  kindSelect?.addEventListener("change", () => {
    const current = getHpcState(store.getState());
    if (!current.editingProfile) return;
    const nextKind = kindSelect.value;
    patchHpcState(store, {
      editingProfile: {
        ...current.editingProfile,
        kind: nextKind,
        custom: nextKind === "custom" ? (current.editingProfile.custom || defaultCustomConfig()) : null,
      },
    });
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
      memoryGb: Number(fd.get("memoryGb") || 64),
      walltime: String(fd.get("walltime") || "24:00:00").trim(),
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
            jobIdRegex: String(fd.get("customJobIdRegex") || "([A-Za-z0-9_.-]+)").trim(),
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
