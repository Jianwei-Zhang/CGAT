import {
  deleteSchedulerProfile,
  detectSchedulers,
  listSchedulerProfiles,
  redetectSchedulers,
  saveSchedulerProfile,
} from "../../services/hpc-web-client.js";

const CLUSTER_KINDS = ["lsf", "donau", "slurm", "pbs", "sge"];

const KIND_LABELS = {
  lsf: { zh: "IBM LSF (bsub)", en: "IBM LSF (bsub)" },
  donau: { zh: "Huawei Donau (dsub)", en: "Huawei Donau (dsub)" },
  slurm: { zh: "Slurm (sbatch)", en: "Slurm (sbatch)" },
  pbs: { zh: "PBS Pro / Torque (qsub)", en: "PBS Pro / Torque (qsub)" },
  sge: { zh: "Grid Engine (qsub)", en: "Grid Engine (qsub)" },
  local: { zh: "本机直接运行 (Local)", en: "Local Execution" },
  custom: { zh: "自定义命令", en: "Custom Command" },
  manual: { zh: "暂不配置（留空）", en: "Empty (Manual)" },
};

function isClusterKind(kind) {
  return CLUSTER_KINDS.includes(String(kind || "").toLowerCase());
}

function kindLabel(kind, isEn = false) {
  const item = KIND_LABELS[String(kind || "").toLowerCase()];
  if (!item) return String(kind || "Unknown");
  return isEn ? item.en : item.zh;
}

function escapeHtml(value) {
  return String(value ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;");
}

export function buildSchedulerSettingsDraft(profile, environment, { isNew = false } = {}) {
  const detectedClusters = (environment?.detectedSchedulers || []).filter((d) => isClusterKind(d.kind));
  const detectedPrimary = detectedClusters[0] || null;
  if (isNew || !profile) {
    const mode = isNew ? "custom" : (detectedPrimary ? "cluster" : "local");
    const clusterKind = detectedPrimary?.kind || "lsf";
    return {
      id: "",
      isNew: true,
      isDefault: !profile,
      mode,
      clusterKind,
      name: "",
      queue: detectedPrimary?.queues?.[0] || "",
      cpus: 16,
      memoryGb: clusterKind === "lsf" ? 0 : 64,
      walltime: clusterKind === "lsf" ? "" : "24:00:00",
      account: "",
      condaEnv: "cgat-server",
      extraDirectivesText: "",
      submitCmd: "sbatch {{script}}",
      statusCmd: "",
      cancelCmd: "",
      jobIdRegex: "([A-Za-z0-9_.-]+)",
    };
  }
  const kind = String(profile.kind || "local").toLowerCase();
  const mode = isClusterKind(kind)
    ? "cluster"
    : kind === "custom"
      ? "custom"
      : kind === "manual"
        ? "manual"
        : "local";
  const clusterKind = isClusterKind(kind) ? kind : (detectedPrimary?.kind || "lsf");
  return {
    id: profile.id || "",
    isNew: false,
    isDefault: Boolean(profile.isDefault),
    mode,
    clusterKind,
    name: profile.name || "",
    queue: profile.queue || "",
    cpus: profile.cpus ?? 16,
    memoryGb: profile.memoryGb ?? 0,
    walltime: profile.walltime || "",
    account: profile.account || "",
    condaEnv: profile.condaEnv || "cgat-server",
    extraDirectivesText: Array.isArray(profile.extraDirectives) ? profile.extraDirectives.join("\n") : "",
    submitCmd: profile.custom?.submitCmd || "sbatch {{script}}",
    statusCmd: profile.custom?.statusCmd || "",
    cancelCmd: profile.custom?.cancelCmd || "",
    jobIdRegex: profile.custom?.jobIdRegex || "([A-Za-z0-9_.-]+)",
  };
}

export function renderSchedulerSettingsPanel(locale, schedulerState = {}) {
  const isEn = locale === "en";
  const loading = Boolean(schedulerState.loading);
  const saving = Boolean(schedulerState.saving);
  const redetecting = Boolean(schedulerState.redetecting);
  const error = schedulerState.error || "";
  const env = schedulerState.environment || null;
  const profiles = schedulerState.profiles || [];
  const selectedId = schedulerState.selectedId ?? (profiles.find((p) => p.isDefault)?.id || profiles[0]?.id || "");
  const draft = schedulerState.draft || buildSchedulerSettingsDraft(
    profiles.find((p) => p.id === selectedId) || profiles[0] || null,
    env,
    { isNew: selectedId === "__new__" },
  );

  const detectedClusters = (env?.detectedSchedulers || []).filter((d) => isClusterKind(d.kind));
  const selectedDetected = detectedClusters.find((d) => String(d.kind).toLowerCase() === draft.clusterKind) || null;
  const detectedQueues = selectedDetected?.queues || [];

  const detectedText = !env
    ? (loading ? (isEn ? "Detecting host scheduler…" : "正在识别当前主机调度系统…") : (isEn ? "Not probed yet" : "尚未探测"))
    : detectedClusters.length > 0
      ? detectedClusters
          .map((d) => `${kindLabel(d.kind, isEn)}${d.queues?.length ? ` (${d.queues.slice(0, 5).join(", ")})` : ""}`)
          .join(" / ")
      : (isEn
        ? "No cluster scheduler (Slurm / LSF / Donau / PBS / SGE) detected."
        : "未检测到常见集群调度器（Slurm / LSF / Donau / PBS / SGE）。");

  const hostBadge = env?.hostname ? `${env.hostname}${env.arch ? ` · ${env.arch}` : ""}` : "";

  const modes = [
    { id: "cluster", zh: "集群调度器", en: "Cluster" },
    { id: "local", zh: "本机直接运行", en: "Local" },
    { id: "custom", zh: "自定义命令", en: "Custom" },
    { id: "manual", zh: "暂不配置（留空）", en: "Leave Empty" },
  ];

  const canDelete = !draft.isNew && Boolean(draft.id) && profiles.length > 1;

  return `
    <header class="settings-panel-header">
      <h3 id="settings-scheduler-title">${isEn ? "Job Scheduler" : "作业调度"}</h3>
      <p class="settings-panel-desc">${isEn
        ? "Align auto-detected cluster schedulers, define custom submission commands, or leave empty to enter commands manually per job."
        : "对齐自动识别的集群调度器、配置自定义提交命令或管理多套调度方案；也可留空，在后续提交作业时手写命令。"}</p>
    </header>

    <div class="settings-group">
      <div class="settings-sched-group-head">
        <h4 class="settings-group-title">${isEn ? "Host Detection" : "当前节点识别"}</h4>
        <button type="button" class="button ghost tiny" data-settings-sched-redetect ${redetecting || loading || saving ? "disabled" : ""}>
          ${redetecting ? (isEn ? "Detecting…" : "识别中…") : (isEn ? "Re-detect" : "重新识别")}
        </button>
      </div>
      <div class="settings-sched-detect-box">
        <span class="settings-sched-detect-main">${escapeHtml(detectedText)}</span>
        ${hostBadge ? `<span class="settings-sched-host-tag">${escapeHtml(hostBadge)}</span>` : ""}
      </div>
    </div>

    <div class="settings-group">
      <div class="settings-sched-group-head">
        <h4 class="settings-group-title">${isEn ? "Saved Profiles" : "调度方案"}</h4>
        <button type="button" class="button ghost tiny" data-settings-sched-new ${saving ? "disabled" : ""}>
          + ${isEn ? "New Custom Profile" : "新建自定义方案"}
        </button>
      </div>

      ${loading && profiles.length === 0 ? `
        <p class="settings-group-desc">${isEn ? "Loading scheduler profiles…" : "正在加载调度方案…"}</p>
      ` : `
        <div class="settings-sched-profile-bar" role="listbox" aria-label="${isEn ? "Scheduler Profiles" : "调度方案列表"}">
          ${profiles.map((p) => {
            const active = !draft.isNew && p.id === draft.id;
            return `
              <button type="button" class="settings-sched-pill${active ? " is-active" : ""}" data-settings-sched-select="${escapeHtml(p.id)}" aria-selected="${active}">
                <span class="settings-sched-pill-name">${escapeHtml(p.name || kindLabel(p.kind, isEn))}</span>
                ${p.isDefault ? `<span class="settings-sched-default-tag">${isEn ? "Default" : "默认"}</span>` : ""}
              </button>
            `;
          }).join("")}
          ${draft.isNew ? `
            <span class="settings-sched-pill is-active is-new">
              <span class="settings-sched-pill-name">${isEn ? "New Profile" : "新建方案（未保存）"}</span>
            </span>
          ` : ""}
        </div>

        <div class="settings-sched-editor" data-settings-sched-editor>
          <div class="settings-sched-meta-row">
            <label class="settings-sched-field">
              <span>${isEn ? "Profile Name (optional)" : "方案名称（留空自动命名）"}</span>
              <input type="text" class="settings-text-input" data-settings-sched-field="name" value="${escapeHtml(draft.name || "")}" placeholder="${isEn ? "e.g. LSF Normal / GPU Queue / Custom" : "例如：LSF 默认队列 / 大内存队列 / 自定义"}" />
            </label>
            <label class="settings-sched-check">
              <input type="checkbox" data-settings-sched-field="isDefault" ${draft.isDefault ? "checked" : ""} />
              <span>${isEn ? "Set as default scheduler" : "设为默认调度方案"}</span>
            </label>
          </div>

          <div class="settings-segmented settings-sched-modes" role="radiogroup" aria-label="${isEn ? "Scheduler Mode" : "调度模式"}">
            ${modes.map((m) => `
              <button type="button" class="settings-seg-btn${draft.mode === m.id ? " is-active" : ""}" data-settings-sched-mode="${m.id}" role="radio" aria-checked="${draft.mode === m.id}">
                ${isEn ? m.en : m.zh}
              </button>
            `).join("")}
          </div>

          ${draft.mode === "cluster" ? `
            <div class="settings-sched-grid-2">
              <label class="settings-sched-field">
                <span>${isEn ? "Scheduler Type" : "调度器类型"}</span>
                <select class="settings-text-input" data-settings-sched-field="clusterKind">
                  ${CLUSTER_KINDS.map((k) => {
                    const found = detectedClusters.some((d) => String(d.kind).toLowerCase() === k);
                    return `<option value="${k}" ${draft.clusterKind === k ? "selected" : ""}>${escapeHtml(kindLabel(k, isEn))}${found ? (isEn ? " · Detected" : " · 已识别") : ""}</option>`;
                  }).join("")}
                </select>
              </label>
              <label class="settings-sched-field">
                <span>${isEn ? "Default Queue / Partition" : "默认队列 / 分区"}</span>
                <input type="text" class="settings-text-input" data-settings-sched-field="queue" value="${escapeHtml(draft.queue || "")}" placeholder="${isEn ? "e.g. normal, arm, gpu" : "例如 normal、arm、gpu"}" />
              </label>
            </div>
            ${detectedQueues.length > 0 ? `
              <div class="hpc-gate-queue-chips">
                <span class="hpc-gate-chips-label">${isEn ? "Detected queues:" : "探测到的队列："}</span>
                ${detectedQueues.slice(0, 12).map((q) => `
                  <button type="button" class="hpc-gate-chip${draft.queue === q ? " is-selected" : ""}" data-settings-sched-pick-queue="${escapeHtml(q)}">${escapeHtml(q)}</button>
                `).join("")}
              </div>
            ` : ""}
            <div class="settings-sched-grid-3">
              <label class="settings-sched-field">
                <span>${isEn ? "Default CPUs" : "默认核数 (CPU)"}</span>
                <input type="number" class="settings-text-input" min="1" max="512" data-settings-sched-field="cpus" value="${escapeHtml(draft.cpus ?? 16)}" />
              </label>
              <label class="settings-sched-field">
                <span>${isEn ? "Memory (GB, 0=omit)" : "默认内存 (GB，0 不指定)"}</span>
                <input type="number" class="settings-text-input" min="0" max="4096" data-settings-sched-field="memoryGb" value="${escapeHtml(draft.memoryGb ?? 0)}" />
              </label>
              <label class="settings-sched-field">
                <span>${isEn ? "Walltime (optional)" : "默认时长 (可留空)"}</span>
                <input type="text" class="settings-text-input" data-settings-sched-field="walltime" value="${escapeHtml(draft.walltime || "")}" placeholder="24:00:00" />
              </label>
            </div>
            <label class="settings-sched-field">
              <span>${isEn ? "Extra Directives (one per line, optional)" : "额外调度指令（每行一条，可选）"}</span>
              <textarea class="settings-text-input settings-sched-textarea" rows="2" data-settings-sched-field="extraDirectivesText" placeholder="${isEn ? "#SBATCH --gres=gpu:1" : "例如 #BSUB -R \"span[hosts=1]\""}">${escapeHtml(draft.extraDirectivesText || "")}</textarea>
            </label>
          ` : ""}

          ${draft.mode === "local" ? `
            <div class="hpc-gate-info-note">
              ${isEn
                ? "Runs jobs directly on this server without a job scheduler. Recommended for standalone workstations or dedicated servers."
                : "直接在当前服务器执行作业，无需作业调度系统；适合独立服务器或工作站。"}
            </div>
            <div class="settings-sched-grid-2">
              <label class="settings-sched-field">
                <span>${isEn ? "Default CPUs" : "默认核数 (CPU)"}</span>
                <input type="number" class="settings-text-input" min="1" max="512" data-settings-sched-field="cpus" value="${escapeHtml(draft.cpus ?? 8)}" />
              </label>
              <label class="settings-sched-field">
                <span>${isEn ? "Memory Limit (GB, 0=unlimited)" : "内存上限 (GB，0 不限)"}</span>
                <input type="number" class="settings-text-input" min="0" max="4096" data-settings-sched-field="memoryGb" value="${escapeHtml(draft.memoryGb ?? 0)}" />
              </label>
            </div>
          ` : ""}

          ${draft.mode === "custom" ? `
            <label class="settings-sched-field">
              <span>${isEn ? "Submit Command Template (required)" : "自定义提交命令模板（必填）"}</span>
              <input type="text" class="settings-text-input settings-sched-mono" data-settings-sched-field="submitCmd" value="${escapeHtml(draft.submitCmd || "")}" placeholder="bsub -q {{queue}} -n {{cpus}} < {{script}}" />
              <small class="hpc-field-hint">${isEn
                ? "Placeholders: {{script}}, {{queue}}, {{cpus}}, {{memory_gb}}, {{stdout}}, {{stderr}}"
                : "支持占位符：{{script}}（脚本路径）、{{queue}}、{{cpus}}、{{memory_gb}}、{{stdout}}、{{stderr}}"}</small>
            </label>
            <div class="settings-sched-grid-2">
              <label class="settings-sched-field">
                <span>${isEn ? "Status Command (optional)" : "查状态命令（可选，留空自动追踪）"}</span>
                <input type="text" class="settings-text-input settings-sched-mono" data-settings-sched-field="statusCmd" value="${escapeHtml(draft.statusCmd || "")}" placeholder="squeue -j {{job_id}} -h -o %T" />
              </label>
              <label class="settings-sched-field">
                <span>${isEn ? "Cancel Command (optional)" : "取消命令（可选）"}</span>
                <input type="text" class="settings-text-input settings-sched-mono" data-settings-sched-field="cancelCmd" value="${escapeHtml(draft.cancelCmd || "")}" placeholder="scancel {{job_id}}" />
              </label>
            </div>
            <div class="settings-sched-grid-3">
              <label class="settings-sched-field">
                <span>${isEn ? "Default Queue" : "默认队列"}</span>
                <input type="text" class="settings-text-input" data-settings-sched-field="queue" value="${escapeHtml(draft.queue || "")}" placeholder="normal" />
              </label>
              <label class="settings-sched-field">
                <span>${isEn ? "Default CPUs" : "默认核数"}</span>
                <input type="number" class="settings-text-input" min="1" max="512" data-settings-sched-field="cpus" value="${escapeHtml(draft.cpus ?? 16)}" />
              </label>
              <label class="settings-sched-field">
                <span>${isEn ? "Memory (GB)" : "内存 (GB)"}</span>
                <input type="number" class="settings-text-input" min="0" max="4096" data-settings-sched-field="memoryGb" value="${escapeHtml(draft.memoryGb ?? 0)}" />
              </label>
            </div>
          ` : ""}

          ${draft.mode === "manual" ? `
            <div class="hpc-gate-info-note is-warn">
              <strong>${isEn ? "Unconfigured (Manual Command Mode)" : "暂不配置调度系统（留空）"}</strong>
              <p>${isEn
                ? "Scheduler settings are only used when submitting jobs. When left empty, submitting a job later will show a manual submit command input (or generate a ready-to-run script)."
                : "此项仅服务于作业提交。置空后不影响浏览或整理项目；后续提交作业时，项目页会自动提供提交命令输入框，由您手动写下提交命令。"}</p>
            </div>
          ` : ""}

          ${error ? `<div class="spp-error">${escapeHtml(error)}</div>` : ""}

          <div class="settings-sched-actions">
            <div>
              ${canDelete ? `
                <button type="button" class="button ghost tiny" data-settings-sched-delete ${saving ? "disabled" : ""}>
                  ${isEn ? "Delete Profile" : "删除此方案"}
                </button>
              ` : ""}
            </div>
            <div class="settings-sched-actions-right">
              <button type="button" class="button primary" data-settings-sched-save ${saving ? "disabled" : ""}>
                ${saving ? (isEn ? "Saving…" : "保存中…") : (draft.mode === "manual" ? (isEn ? "Save as Empty" : "保存为留空") : (isEn ? "Save Scheduler Profile" : "保存调度配置"))}
              </button>
            </div>
          </div>
        </div>
      `}
    </div>
  `;
}

export function bindSchedulerSettingsPanel(dialog, {
  getLocale = () => "zh",
  onStatus = () => {},
  onProfilesChanged = () => {},
} = {}) {
  const state = {
    loading: true,
    saving: false,
    redetecting: false,
    error: "",
    environment: null,
    profiles: [],
    selectedId: "",
    draft: null,
  };

  let disposed = false;

  const section = () => dialog.querySelector("[data-settings-scheduler]");

  const renderPanel = () => {
    const host = section();
    if (!host || disposed) return;
    host.innerHTML = renderSchedulerSettingsPanel(getLocale(), state);
  };

  const readLiveDraft = () => {
    const cur = { ...(state.draft || buildSchedulerSettingsDraft(null, state.environment)) };
    const host = section();
    if (!host) return cur;
    host.querySelectorAll("[data-settings-sched-field]").forEach((el) => {
      const key = el.dataset.settingsSchedField;
      if (!key) return;
      if (el.type === "checkbox") {
        cur[key] = Boolean(el.checked);
      } else if (key === "cpus" || key === "memoryGb") {
        cur[key] = Number(el.value || 0);
      } else {
        cur[key] = el.value;
      }
    });
    return cur;
  };

  const loadAll = async () => {
    state.loading = true;
    state.error = "";
    renderPanel();
    try {
      const [detectRes, profRes] = await Promise.all([
        detectSchedulers(),
        listSchedulerProfiles(),
      ]);
      if (disposed) return;
      state.environment = detectRes?.environment || null;
      state.profiles = profRes?.items || [];
      const defaultProf = state.profiles.find((p) => p.isDefault) || state.profiles[0] || null;
      state.selectedId = defaultProf?.id || "";
      state.draft = buildSchedulerSettingsDraft(defaultProf, state.environment);
      state.loading = false;
      onProfilesChanged({ environment: state.environment, profiles: state.profiles });
    } catch (err) {
      if (disposed) return;
      state.loading = false;
      state.error = err?.message || String(err);
    }
    renderPanel();
  };

  const onChange = (event) => {
    const target = event.target;
    if (!section()?.contains(target)) return;
    if (target.matches?.("[data-settings-sched-field='clusterKind']")) {
      const draft = readLiveDraft();
      const detectedClusters = (state.environment?.detectedSchedulers || []).filter((d) => isClusterKind(d.kind));
      const matched = detectedClusters.find((d) => String(d.kind).toLowerCase() === draft.clusterKind);
      if (matched?.queues?.length && !matched.queues.includes(draft.queue)) {
        draft.queue = matched.queues[0];
      }
      state.draft = draft;
      renderPanel();
    }
  };

  const onClick = async (event) => {
    const host = section();
    if (!host || !host.contains(event.target)) return;
    const isEn = getLocale() === "en";

    if (event.target.closest("[data-settings-sched-redetect]")) {
      state.redetecting = true;
      state.error = "";
      renderPanel();
      try {
        const res = await redetectSchedulers();
        if (disposed) return;
        state.environment = res?.environment || state.environment;
        const draft = readLiveDraft();
        const detectedClusters = (state.environment?.detectedSchedulers || []).filter((d) => isClusterKind(d.kind));
        if (detectedClusters.length > 0 && draft.mode === "cluster") {
          draft.clusterKind = String(detectedClusters[0].kind).toLowerCase();
          if (detectedClusters[0].queues?.length && !draft.queue) {
            draft.queue = detectedClusters[0].queues[0];
          }
        }
        state.draft = draft;
        onProfilesChanged({ environment: state.environment, profiles: state.profiles });
        onStatus(isEn ? "Host scheduler re-detected" : "已重新识别作业调度系统");
      } catch (err) {
        state.error = err?.message || String(err);
      } finally {
        state.redetecting = false;
        renderPanel();
      }
      return;
    }

    const selectBtn = event.target.closest("[data-settings-sched-select]");
    if (selectBtn) {
      const pid = selectBtn.dataset.settingsSchedSelect;
      const found = state.profiles.find((p) => p.id === pid);
      if (found) {
        state.selectedId = found.id;
        state.draft = buildSchedulerSettingsDraft(found, state.environment);
        state.error = "";
        renderPanel();
      }
      return;
    }

    if (event.target.closest("[data-settings-sched-new]")) {
      state.selectedId = "__new__";
      state.draft = buildSchedulerSettingsDraft(null, state.environment, { isNew: true });
      state.error = "";
      renderPanel();
      return;
    }

    const modeBtn = event.target.closest("[data-settings-sched-mode]");
    if (modeBtn) {
      const draft = readLiveDraft();
      draft.mode = modeBtn.dataset.settingsSchedMode;
      state.draft = draft;
      state.error = "";
      renderPanel();
      return;
    }

    const queueChip = event.target.closest("[data-settings-sched-pick-queue]");
    if (queueChip) {
      const draft = readLiveDraft();
      draft.queue = queueChip.dataset.settingsSchedPickQueue || "";
      state.draft = draft;
      renderPanel();
      return;
    }

    if (event.target.closest("[data-settings-sched-delete]")) {
      const targetId = state.draft?.id;
      if (!targetId || state.profiles.length <= 1) return;
      state.saving = true;
      state.error = "";
      renderPanel();
      try {
        const res = await deleteSchedulerProfile(targetId);
        if (disposed) return;
        state.profiles = res?.items || state.profiles.filter((p) => p.id !== targetId);
        const next = state.profiles.find((p) => p.isDefault) || state.profiles[0] || null;
        state.selectedId = next?.id || "";
        state.draft = buildSchedulerSettingsDraft(next, state.environment);
        onProfilesChanged({ environment: state.environment, profiles: state.profiles });
        onStatus(isEn ? "Scheduler profile deleted" : "已删除调度方案");
      } catch (err) {
        state.error = err?.message || String(err);
      } finally {
        state.saving = false;
        renderPanel();
      }
      return;
    }

    if (event.target.closest("[data-settings-sched-save]")) {
      const draft = readLiveDraft();
      state.draft = draft;
      const mode = draft.mode || "local";
      const existing = state.profiles.find((p) => p.id === draft.id) || null;

      let kind = "local";
      let autoName = isEn ? "Local Execution" : "本机直接运行 (Local)";
      let queue = "";
      let cpus = Math.max(1, Number(draft.cpus) || 8);
      let memoryGb = Math.max(0, Number(draft.memoryGb) || 0);
      let walltime = "";
      let extraDirectives = [];
      let custom = null;

      if (mode === "cluster") {
        kind = isClusterKind(draft.clusterKind) ? draft.clusterKind : "lsf";
        queue = String(draft.queue || "").trim();
        walltime = String(draft.walltime || "").trim();
        extraDirectives = String(draft.extraDirectivesText || "")
          .split(/\r?\n/)
          .map((s) => s.trim())
          .filter(Boolean);
        autoName = `${kindLabel(kind, isEn)}${queue ? ` · ${queue}` : ""}`;
      } else if (mode === "custom") {
        const submitCmd = String(draft.submitCmd || "").trim();
        if (!submitCmd) {
          state.error = isEn ? "Submit command template is required." : "自定义模式请填写提交命令模板（含 {{script}}）。";
          renderPanel();
          return;
        }
        kind = "custom";
        queue = String(draft.queue || "").trim();
        autoName = isEn ? "Custom Scheduler" : "自定义调度方案";
        custom = {
          submitCmd,
          statusCmd: String(draft.statusCmd || "").trim(),
          cancelCmd: String(draft.cancelCmd || "").trim(),
          jobIdRegex: String(draft.jobIdRegex || "([A-Za-z0-9_.-]+)").trim(),
        };
      } else if (mode === "manual") {
        kind = "manual";
        cpus = Math.max(1, Number(draft.cpus) || 16);
        memoryGb = 0;
        autoName = isEn ? "Unconfigured (Manual Command)" : "暂不配置（手动填写提交命令）";
      }

      const payload = {
        id: draft.isNew ? "" : (draft.id || ""),
        name: String(draft.name || "").trim() || autoName,
        kind,
        isDefault: Boolean(draft.isDefault),
        queue,
        cpus,
        memoryGb,
        walltime,
        account: String(draft.account || existing?.account || "").trim(),
        archHint: state.environment?.arch || existing?.archHint || "",
        condaEnv: String(draft.condaEnv || existing?.condaEnv || "cgat-server").trim(),
        setupCommands: existing?.setupCommands || [],
        extraDirectives,
        custom,
        allowLocalOnCluster: mode === "local" && Boolean(state.environment?.isClusterEnvironment),
      };

      state.saving = true;
      state.error = "";
      renderPanel();
      try {
        const res = await saveSchedulerProfile(payload);
        if (disposed) return;
        state.profiles = res?.items || state.profiles;
        const saved = res?.profile || state.profiles.find((p) => p.isDefault) || state.profiles[0] || null;
        state.selectedId = saved?.id || "";
        state.draft = buildSchedulerSettingsDraft(saved, state.environment);
        onProfilesChanged({ environment: state.environment, profiles: state.profiles });
        onStatus(isEn ? "Scheduler settings saved" : "作业调度配置已保存");
      } catch (err) {
        state.error = err?.message || String(err);
      } finally {
        state.saving = false;
        renderPanel();
      }
    }
  };

  dialog.addEventListener("change", onChange);
  dialog.addEventListener("click", onClick);
  void loadAll();

  return {
    refresh: renderPanel,
    dispose: () => {
      disposed = true;
      dialog.removeEventListener("change", onChange);
      dialog.removeEventListener("click", onClick);
    },
  };
}
