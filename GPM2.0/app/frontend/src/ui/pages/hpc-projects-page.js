import {
  applySelfUpdate,
  buildJobReportUrl,
  cancelHpcJob,
  createHpcProject,
  deleteHpcProject,
  deleteHpcProjectGroup,
  fetchHpcProjects,
  fetchSelfUpdateStatus,
  previewHpcProjectJob,
  saveHpcProjectGroup,
  submitHpcProjectJob,
  updateHpcProject,
} from "../../services/hpc-web-client.js";
import { requestAppConfirm } from "../shell/app-dialog.js";
import { requestServerPathPicker } from "../shell/server-path-picker.js";
import { openServerWorkspacePath, refreshHpcJobsState } from "./hpc-jobs-page.js";

const GAP_TOOLS = [
  { value: "degap", label: "DEGAP 2.0 (默认)" },
  { value: "tgsgapcloser", label: "TGS-GapCloser" },
  { value: "quartet", label: "quarTeT" },
  { value: "lrgapcloser", label: "LR_Gapcloser" },
];

const TEL_TOOLS = [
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

function getProjState(state) {
  return (
    state.hpcProjects || {
      loaded: false,
      loading: false,
      error: "",
      groups: [],
      projects: [],
      activeJobByProjectId: {},
      latestJobByProjectId: {},
      workspaceReadyByProjectId: {},
      selectedProjectId: "",
      searchQuery: "",
      addModalOpen: false,
      addModalTab: "new", // "new" | "existing"
      addDraft: {
        name: "",
        groupId: "",
        mode: "A",
        inputStagingMode: "symlink",
        existingPath: "",
      },
      preview: null,
      previewProjectId: "",
      saving: false,
      openingWorkspace: false,
    }
  );
}

function patchProjState(store, patch) {
  const prev = getProjState(store.getState());
  store.setState({ hpcProjects: { ...prev, ...patch } });
}

export async function refreshHpcProjectsState(store) {
  patchProjState(store, { loading: true, error: "" });
  try {
    const snap = await fetchHpcProjects();
    const prev = getProjState(store.getState());
    const projects = snap.projects || [];
    const selectedProjectId = projects.some((p) => p.id === prev.selectedProjectId)
      ? prev.selectedProjectId
      : (projects[0]?.id || "");
    patchProjState(store, {
      loaded: true,
      loading: false,
      groups: snap.groups || [],
      projects,
      activeJobByProjectId: snap.activeJobByProjectId || {},
      latestJobByProjectId: snap.latestJobByProjectId || {},
      workspaceReadyByProjectId: snap.workspaceReadyByProjectId || {},
      selectedProjectId,
      error: "",
    });
  } catch (err) {
    patchProjState(store, { loading: false, error: err?.message || String(err) });
  }
}

function modeDescription(mode, isEn) {
  if (mode === "B") {
    return isEn
      ? "Mode B (User Backbone + Donor LGZ): 1 required chromosome backbone + ≥1 De novo donor assemblies + optional HiFi/ONT reads."
      : "模式 B（自备骨架 + 供体组装）：1 个必填骨架 FASTA + 至少 1 个 De novo 供体组装 + 可选 HiFi / ONT 读段（及可选外部比较参考）。";
  }
  if (mode === "C") {
    return isEn
      ? "Mode C (Direct Backbone Read Refinement): 1 required chromosome backbone + HiFi/ONT reads (skips Q0 & LGZ)."
      : "模式 C（骨架直通读段精修，跳过 LGZ）：1 个必填骨架 FASTA + HiFi / ONT 读段（至少提供 1 个读段，不传 De novo）。";
  }
  return isEn
    ? "Mode A (Reference-Guided De Novo LGZ): 1 required Reference FASTA + ≥1 De novo assemblies + optional HiFi/ONT reads."
    : "模式 A（参考引导从头构建）：1 个必填参考基因组 FASTA + 至少 1 个 De novo 组装 + 可选 HiFi / ONT 读段。";
}

function validateProjectDraft(project) {
  const missing = [];
  const hasRef = Boolean((project.referenceFasta || "").trim());
  const hasBb = Boolean((project.backboneFasta || "").trim());
  const hasDs = (project.denovoAssemblies || []).length > 0;
  const hasReads = (project.hifiReads || []).length > 0 || (project.ontReads || []).length > 0;
  const isExistingUntouched = project.origin === "existing" && !hasRef && !hasBb && !hasDs && !hasReads;
  if (isExistingUntouched) return { ok: true, missing: [], hasReads };
  if (project.mode === "A") {
    if (!hasRef) missing.push("参考基因组 Reference（1 个，不能为空）");
    if (!hasDs) missing.push("De novo 组装（至少 1 个）");
  } else if (project.mode === "B") {
    if (!hasBb) missing.push("自备骨架 Backbone（1 个，不能为空）");
    if (!hasDs) missing.push("De novo / 供体组装（至少 1 个）");
  } else if (project.mode === "C") {
    if (!hasBb) missing.push("自备骨架 Backbone（1 个，不能为空）");
    if (!hasReads) missing.push("HiFi 或 ONT 读段（至少 1 个）");
  }
  return { ok: missing.length === 0, missing, hasReads };
}

function renderTopUpdateAndEnvBanners(state, isEn) {
  const selfUpdate = state.hpcSelfUpdate || null;
  const managed = state.hpcJobs?.managedEnv || null;
  const banners = [];

  if (selfUpdate?.hasUpdate && selfUpdate.latestVersion) {
    banners.push(`
      <div class="hpc-preflight-banner is-info" data-hpc-self-update-banner>
        <div class="hpc-preflight-body">
          <div class="hpc-preflight-title">
            <strong>${isEn ? `New CGAT Web Version Available: v${escapeHtml(selfUpdate.latestVersion)}` : `收到更新推送：发现新版 CGAT v${escapeHtml(selfUpdate.latestVersion)}（当前 v${escapeHtml(selfUpdate.currentVersion)}）`}</strong>
            <span class="hpc-pill hpc-pill-info">${escapeHtml(selfUpdate.source)}</span>
          </div>
          ${selfUpdate.notes ? `<div class="hpc-preflight-reasons"><span>${escapeHtml(selfUpdate.notes.slice(0, 180))}</span></div>` : ""}
        </div>
        <div class="hpc-profile-actions">
          <button type="button" class="button primary" data-hpc-apply-self-update>${isEn ? "Update Online Now" : "一键在线更新 CGAT"}</button>
        </div>
      </div>
    `);
  }

  if (managed?.needsUpdate) {
    banners.push(`
      <div class="hpc-preflight-banner is-warn" data-hpc-proj-env-banner>
        <div class="hpc-preflight-body">
          <div class="hpc-preflight-title">
            <strong>${isEn ? "cgat-server Environment Outdated / Incomplete" : "前置提醒：已有 cgat-server 运行环境与最新要求不一致"}</strong>
            <span class="hpc-pill hpc-pill-warn">${isEn ? "Update Needed" : "建议更新"}</span>
          </div>
          <div class="hpc-preflight-reasons">
            ${(managed.drift?.reasons || []).map((r) => `<span>• ${escapeHtml(r)}</span>`).join("")}
          </div>
        </div>
        <div class="hpc-profile-actions">
          <button type="button" class="button primary" data-hpc-goto-env>${isEn ? "Update in Env Panel" : "前往环境面板一键更新"}</button>
        </div>
      </div>
    `);
  } else if (managed && !managed.installed) {
    banners.push(`
      <div class="hpc-preflight-banner is-info" data-hpc-proj-env-banner>
        <div class="hpc-preflight-body">
          <div class="hpc-preflight-title">
            <strong>${!managed.hasCondaManager
              ? (isEn ? "Step 1 Needed: Install micromamba in Environment Panel" : "前置提醒：尚未检测到 micromamba/mamba/conda，请先在环境面板点一下安装")
              : (isEn ? "Step 2 Needed: Install cgat-server environment" : "前置提醒：尚未安装 cgat-server 运行环境，可先在环境面板一键安装")}</strong>
          </div>
        </div>
        <div class="hpc-profile-actions">
          <button type="button" class="button primary" data-hpc-goto-env>${isEn ? "Open Env Setup" : "去环境面板一键安装"}</button>
        </div>
      </div>
    `);
  }

  return banners.join("");
}

function renderSidebarTree(projState, isEn) {
  const groups = projState.groups || [];
  const projects = projState.projects || [];
  const query = String(projState.searchQuery || "").trim().toLowerCase();
  const activeMap = projState.activeJobByProjectId || {};
  const readyMap = projState.workspaceReadyByProjectId || {};
  const selectedId = projState.selectedProjectId;

  const filtered = projects.filter((p) => {
    if (!query) return true;
    return `${p.name} ${p.mode} ${p.runDir}`.toLowerCase().includes(query);
  });

  const renderProjectItem = (p) => {
    const activeJob = activeMap[p.id];
    const ready = readyMap[p.id]?.canOpenAssembly;
    return `
      <div class="hpc-lib-proj ${selectedId === p.id ? "is-selected" : ""}"
           draggable="true"
           data-hpc-proj-drag="${escapeHtml(p.id)}"
           data-hpc-proj-select="${escapeHtml(p.id)}">
        <div class="hpc-lib-proj-main">
          <span class="hpc-mode-tag mode-${escapeHtml(p.mode)}">${escapeHtml(p.mode)}</span>
          <strong title="${escapeHtml(p.name)}">${escapeHtml(p.name)}</strong>
        </div>
        <div class="hpc-lib-proj-badges">
          ${activeJob ? `<span class="hpc-pill hpc-pill-info">${activeJob.state === "running" ? (isEn ? "Running" : "运行中") : (isEn ? "Queued" : "排队")}</span>` : ""}
          ${ready && !activeJob ? `<span class="hpc-pill hpc-pill-ok">${isEn ? "Ready" : "可组装"}</span>` : ""}
        </div>
      </div>
    `;
  };

  const groupBuckets = [
    ...groups.map((g) => ({
      id: g.id,
      name: g.name,
      system: false,
      items: filtered.filter((p) => p.groupId === g.id),
    })),
    {
      id: "",
      name: isEn ? "Unassigned" : "未分组",
      system: true,
      items: filtered.filter((p) => !p.groupId || !groups.some((g) => g.id === p.groupId)),
    },
  ];

  return `
    <aside class="hpc-proj-sidebar">
      <div class="hpc-proj-sidebar-top">
        <button type="button" class="button primary hpc-add-proj-btn" data-hpc-open-add-modal>
          + ${isEn ? "Add Project" : "添加项目"}
        </button>
        <button type="button" class="button ghost" data-hpc-add-group title="${isEn ? "New Group" : "新建分库（如植物组/动物组）"}">
          + ${isEn ? "Group" : "分库"}
        </button>
      </div>
      <input type="search" class="hpc-proj-search" data-hpc-proj-search value="${escapeHtml(projState.searchQuery || "")}" placeholder="${isEn ? "Search projects..." : "搜索项目或模式..."}" />
      <div class="hpc-proj-hint-small">${isEn ? "Tip: drag any project into a group below." : "提示：可直接拖动项目到下方植物组/动物组等分库中。"}</div>
      <div class="hpc-lib-groups">
        ${groupBuckets.map((bucket) => `
          <div class="hpc-lib-group" data-hpc-drop-group="${escapeHtml(bucket.id)}">
            <div class="hpc-lib-group-head">
              <span>📁 <strong>${escapeHtml(bucket.name)}</strong> <small>(${bucket.items.length})</small></span>
              ${!bucket.system ? `
                <button type="button" class="hpc-icon-mini" data-hpc-del-group="${escapeHtml(bucket.id)}" title="${isEn ? "Delete group" : "删除分库（不删项目文件）"}">&times;</button>
              ` : ""}
            </div>
            <div class="hpc-lib-group-body">
              ${bucket.items.length
                ? bucket.items.map(renderProjectItem).join("")
                : `<div class="hpc-lib-empty">${isEn ? "Drag project here" : "拖放项目到此分库"}</div>`}
            </div>
          </div>
        `).join("")}
      </div>
    </aside>
  `;
}

function renderProjectDetail(project, state, projState, isEn) {
  const groups = projState.groups || [];
  const profiles = state.hpcJobs?.profiles || [];
  const activeJob = projState.activeJobByProjectId?.[project.id] || null;
  const latestJob = projState.latestJobByProjectId?.[project.id] || null;
  const readyInfo = projState.workspaceReadyByProjectId?.[project.id] || null;
  const check = validateProjectDraft(project);
  const jc = project.jobConfig || { gapTools: ["degap"], telomereTools: ["degap"] };
  const selectedProfileId = jc.profileId || profiles.find((p) => p.isDefault)?.id || profiles[0]?.id || "";
  const selectedProfile = profiles.find((p) => p.id === selectedProfileId) || null;
  const hasReads = check.hasReads;

  const renderMultiFileField = (field, label, requiredNote, items, isReads) => `
    <div class="hpc-field is-full">
      <label>${escapeHtml(label)} ${requiredNote}</label>
      <div class="hpc-path-list">
        ${items.length
          ? items.map((p, idx) => `
            <div class="hpc-path-chip">
              <span title="${escapeHtml(p)}">${escapeHtml(p)}</span>
              <button type="button" class="button ghost" data-hpc-proj-remove-file="${field}" data-hpc-idx="${idx}">&times;</button>
            </div>
          `).join("")
          : `<span class="hpc-muted">${isEn ? "Empty" : "暂未添加"}</span>`}
        <div class="hpc-input-row">
          <input type="text" data-hpc-proj-manual="${field}" placeholder="${isEn ? "Paste cluster path or pick..." : "可直接粘贴集群路径，或点击右侧选择服务器文件"}" />
          <button type="button" class="button ghost" data-hpc-proj-add-manual="${field}">${isEn ? "Add" : "添加路径"}</button>
          <button type="button" class="button ghost" data-hpc-proj-pick-multi="${field}" data-hpc-is-reads="${isReads ? "1" : "0"}">+ ${isEn ? "Browse" : "选择服务器文件"}</button>
        </div>
      </div>
    </div>
  `;

  const renderSingleFileField = (field, label, requiredNote, value) => `
    <div class="hpc-field is-full">
      <label>${escapeHtml(label)} ${requiredNote}</label>
      <div class="hpc-input-row">
        <input type="text" data-hpc-proj-single="${field}" value="${escapeHtml(value || "")}" placeholder="/path/to/file.fa" />
        <button type="button" class="button ghost" data-hpc-proj-pick-single="${field}">${isEn ? "Browse Server" : "选择服务器文件"}</button>
        ${value ? `<button type="button" class="button ghost" data-hpc-proj-clear-single="${field}">&times;</button>` : ""}
      </div>
    </div>
  `;

  const preview = projState.previewProjectId === project.id ? projState.preview : null;

  return `
    <div class="hpc-proj-detail">
      <section class="hpc-card">
        <div class="hpc-profile-top">
          <div>
            <div class="hpc-step-title">
              <span class="hpc-mode-tag mode-${escapeHtml(project.mode)}">模式 ${escapeHtml(project.mode)}</span>
              <h3 style="margin:0">${escapeHtml(project.name)}</h3>
              <span class="hpc-pill">${project.origin === "existing" ? (isEn ? "Existing Workspace" : "已有项目入库") : (isEn ? "Managed Project" : "新建独立项目")}</span>
            </div>
            <div class="hpc-env-meta" style="margin-top:6px">
              <span>${isEn ? "Project Dir:" : "项目独立路径："} <code>${escapeHtml(project.projectDir)}</code></span>
              <span>${isEn ? "Run Dir:" : "运行工作区："} <code>${escapeHtml(project.runDir)}</code></span>
            </div>
          </div>
          <div class="hpc-profile-actions">
            <select data-hpc-proj-group-select title="${isEn ? "Assign Group" : "切换所属分库"}">
              <option value="" ${!project.groupId ? "selected" : ""}>${isEn ? "Unassigned" : "未分组"}</option>
              ${groups.map((g) => `<option value="${escapeHtml(g.id)}" ${project.groupId === g.id ? "selected" : ""}>📁 ${escapeHtml(g.name)}</option>`).join("")}
            </select>
            ${readyInfo?.canOpenAssembly ? `
              <button type="button" class="button primary" data-hpc-proj-open-assembly="${escapeHtml(readyInfo.suggestedOpenPath || project.runDir)}" ${projState.openingWorkspace ? "disabled" : ""}>
                ${projState.openingWorkspace ? (isEn ? "Opening..." : "正在打开组装...") : (isEn ? "Open Assembly" : "打开组装工作台")}
              </button>
            ` : ""}
            ${latestJob && ["succeeded", "failed", "cancelled"].includes(latestJob.state) ? `
              <a class="button ghost hpc-mini-link" href="${escapeHtml(buildJobReportUrl(latestJob.id))}" target="_blank" rel="noopener">${isEn ? "Full Process Report" : "全过程报告"}</a>
            ` : ""}
            <button type="button" class="button ghost" data-hpc-proj-delete="${escapeHtml(project.id)}">${isEn ? "Remove" : "移除项目"}</button>
          </div>
        </div>
      </section>

      <!-- Block 1: Raw Data -->
      <section class="hpc-card">
        <div class="hpc-card-header">
          <h3>${isEn ? "1. Raw Data (Mode A / B / C & 3 Ingestion Modes)" : "第一块：原始数据（模式 A / B / C · 3 种入库方式 · 4 类数据）"}</h3>
          <div class="hpc-tabs">
            ${[
              ["A", isEn ? "Mode A (Ref + De novo)" : "模式 A（参考 + De novo）"],
              ["B", isEn ? "Mode B (Backbone + De novo)" : "模式 B（骨架 + De novo）"],
              ["C", isEn ? "Mode C (Backbone + Reads)" : "模式 C（骨架 + Reads）"],
            ].map(([m, lbl]) => `
              <button type="button" class="button ${project.mode === m ? "primary" : "ghost"}" data-hpc-proj-mode="${m}">${lbl}</button>
            `).join("")}
          </div>
        </div>
        <p class="hpc-muted">${escapeHtml(modeDescription(project.mode, isEn))}</p>

        <div class="hpc-field">
          <label>${isEn ? "Raw Data Ingestion Mode (into project's ~/.cgat/projects/<id>/raw_data)" : "原始数据入库方式（写入本项目独立目录 raw_data/）"}</label>
          <div class="hpc-tabs">
            ${[
              ["symlink", isEn ? "Symlink (ln -s, default)" : "1. 软链接 (ln -s，原路径不动 · 默认)"],
              ["copy", isEn ? "Copy (cp)" : "2. 复制 (cp，独立副本)"],
              ["move", isEn ? "Move (mv)" : "3. 移动 (mv，移入项目目录)"],
            ].map(([val, lbl]) => `
              <button type="button" class="button ${project.inputStagingMode === val ? "primary" : "ghost"}" data-hpc-proj-staging="${val}">${lbl}</button>
            `).join("")}
          </div>
        </div>

        <div class="hpc-form-grid">
          ${project.mode === "A"
            ? renderSingleFileField(
                "referenceFasta",
                isEn ? "Reference Genome FASTA (1 file)" : "① 参考基因组 Reference FASTA（1 个）",
                `<span class="hpc-pill hpc-pill-err">${isEn ? "Required" : "必填 · 不能为空"}</span>`,
                project.referenceFasta,
              )
            : renderSingleFileField(
                "backboneFasta",
                isEn ? "Chromosome Backbone FASTA (1 file)" : "① 自备染色体骨架 Backbone FASTA（1 个）",
                `<span class="hpc-pill hpc-pill-err">${isEn ? "Required" : "必填 · 不能为空"}</span>`,
                project.backboneFasta,
              )}

          ${project.mode !== "C"
            ? renderMultiFileField(
                "denovoAssemblies",
                isEn ? "De novo / Donor Assemblies (≥1 files)" : "② De novo 组装 FASTA（多个，至少 1 个）",
                `<span class="hpc-pill hpc-pill-err">${isEn ? "Required ≥1" : "必填 · 至少 1 个"}</span>`,
                project.denovoAssemblies || [],
                false,
              )
            : ""}

          ${renderMultiFileField(
            "hifiReads",
            isEn ? "HiFi Reads (multiple)" : "③ HiFi Reads（多个）",
            project.mode === "C"
              ? `<span class="hpc-pill hpc-pill-warn">${isEn ? "HiFi or ONT required" : "模式 C：HiFi / ONT 至少填 1 个"}</span>`
              : `<span class="hpc-pill">${isEn ? "Optional" : "可为空"}</span>`,
            project.hifiReads || [],
            true,
          )}

          ${renderMultiFileField(
            "ontReads",
            isEn ? "ONT Reads (multiple)" : "④ ONT Reads（多个）",
            project.mode === "C"
              ? `<span class="hpc-pill hpc-pill-warn">${isEn ? "HiFi or ONT required" : "模式 C：HiFi / ONT 至少填 1 个"}</span>`
              : `<span class="hpc-pill">${isEn ? "Optional" : "可为空"}</span>`,
            project.ontReads || [],
            true,
          )}

          ${project.mode !== "A"
            ? renderSingleFileField(
                "referenceFasta",
                isEn ? "External Comparison Reference FASTA" : "（可选）外部比较参考基因组 Reference FASTA",
                `<span class="hpc-pill">${isEn ? "Optional" : "可为空"}</span>`,
                project.referenceFasta,
              )
            : ""}
        </div>

        ${!check.ok ? `
          <div class="hpc-preflight-banner is-warn">
            <div class="hpc-preflight-body">
              <strong>${isEn ? "Missing required inputs for Mode " + project.mode : `模式 ${project.mode} 尚缺必填数据：`}</strong>
              <span>${escapeHtml(check.missing.join("；"))}</span>
            </div>
          </div>
        ` : `<div class="hpc-pill hpc-pill-ok">${isEn ? "Raw data inputs valid for Mode " + project.mode : `✓ 模式 ${project.mode} 原始数据校验通过`}</div>`}
      </section>

      <!-- Block 2: Launch Job & Refinement / Scheduler Params (Single Active Job per Project) -->
      <section class="hpc-card">
        <div class="hpc-card-header">
          <h3>${isEn ? "2. Refinement Tools, Submission Params & Job Launch (1 Active Job / Project)" : "第二块：精修工具、作业提交参数与启动（每项目限 1 个运行中作业）"}</h3>
          ${activeJob
            ? `<span class="hpc-pill hpc-pill-info">${isEn ? "Active Job:" : "当前活跃作业："} ${escapeHtml(activeJob.id)} (${escapeHtml(activeJob.state)})</span>`
            : `<span class="hpc-pill hpc-pill-ok">${isEn ? "Ready to Launch" : "空闲 · 可启动作业"}</span>`}
        </div>

        <div class="hpc-form-grid">
          <div class="hpc-field">
            <label>${isEn ? "Scheduler Profile" : "作业调度配置 (Profile)"}</label>
            <select data-hpc-jc="profileId">
              ${profiles.map((p) => `<option value="${escapeHtml(p.id)}" ${p.id === selectedProfileId ? "selected" : ""}>${escapeHtml(p.name)} [${escapeHtml(p.kind.toUpperCase())}]</option>`).join("")}
            </select>
          </div>
          <div class="hpc-field">
            <label>${isEn ? "Queue Override (blank = profile default)" : "队列覆写（留空沿用 Profile 默认）"}</label>
            <input type="text" data-hpc-jc="queue" value="${escapeHtml(jc.queue || "")}" placeholder="${escapeHtml(selectedProfile?.queue || "normal / x86 / arm")}" />
          </div>
          <div class="hpc-field">
            <label>${isEn ? "CPUs / Threads" : "CPU 核数 / 线程 (-t)"}</label>
            <input type="number" min="1" max="512" data-hpc-jc="cpus" value="${escapeHtml(jc.cpus ?? selectedProfile?.cpus ?? 16)}" />
          </div>
          <div class="hpc-field">
            <label>${isEn ? "Memory GB (0 = auto)" : "内存 GB（0=自动/不限）"}</label>
            <input type="number" min="0" max="4096" data-hpc-jc="memoryGb" value="${escapeHtml(jc.memoryGb ?? selectedProfile?.memoryGb ?? 0)}" />
          </div>
          <div class="hpc-field">
            <label>${isEn ? "Walltime (optional)" : "运行时长（可留空）"}</label>
            <input type="text" data-hpc-jc="walltime" value="${escapeHtml(jc.walltime ?? selectedProfile?.walltime ?? "")}" placeholder="24:00:00" />
          </div>
          <div class="hpc-field">
            <label>${isEn ? "Extra run.sh Args" : "额外 run.sh 参数（选填）"}</label>
            <input type="text" data-hpc-jc="extraArgs" value="${escapeHtml(jc.extraArgs || "")}" placeholder="e.g. --max-fill 1000000" />
          </div>

          <div class="hpc-field is-full">
            <label>${isEn ? "Gap Refinement Tools (-gt, default: degap)" : "Gap 填补精修工具（默认选 degap 1 个）"} ${!hasReads && project.mode !== "C" ? `<span class="hpc-muted">（当前无 Reads，启动时将自动跳过读段精修）</span>` : ""}</label>
            <div class="hpc-checkbox-row">
              ${GAP_TOOLS.map((t) => `
                <label class="hpc-check-chip">
                  <input type="checkbox" data-hpc-jc-gap="${t.value}" ${(jc.gapTools || ["degap"]).includes(t.value) ? "checked" : ""} />
                  ${escapeHtml(t.label)}
                </label>
              `).join("")}
            </div>
          </div>

          <div class="hpc-field is-full">
            <label>${isEn ? "Telomere Refinement Tools (-tt, default: degap)" : "端粒延伸精修工具（默认选 degap 1 个）"} ${!hasReads && project.mode !== "C" ? `<span class="hpc-muted">（当前无 Reads，启动时将自动跳过读段精修）</span>` : ""}</label>
            <div class="hpc-checkbox-row">
              ${TEL_TOOLS.map((t) => `
                <label class="hpc-check-chip">
                  <input type="checkbox" data-hpc-jc-tel="${t.value}" ${(jc.telomereTools || ["degap"]).includes(t.value) ? "checked" : ""} />
                  ${escapeHtml(t.label)}
                </label>
              `).join("")}
            </div>
          </div>
        </div>

        <div class="hpc-profile-actions">
          <button type="button" class="button ghost" data-hpc-proj-preview="${escapeHtml(project.id)}" ${!check.ok ? "disabled" : ""}>
            ${isEn ? "Preview Script" : "预览提交脚本"}
          </button>
          ${!activeJob ? `
            <button type="button" class="button primary" data-hpc-proj-submit="${escapeHtml(project.id)}" ${!check.ok ? "disabled" : ""}>
              ${isEn ? "Launch Project Job" : "启动项目作业"}
            </button>
          ` : `
            <button type="button" class="button primary" data-hpc-proj-open-job="${escapeHtml(activeJob.id)}">
              ${isEn ? "Inspect Active Job in Job Panel" : "去作业面板查看进度与日志"}
            </button>
            <button type="button" class="button ghost" data-hpc-proj-cancel-job="${escapeHtml(activeJob.id)}">
              ${isEn ? "Cancel Active Job" : "终止当前作业"}
            </button>
            <button type="button" class="button ghost" data-hpc-proj-resubmit="${escapeHtml(project.id)}" ${!check.ok ? "disabled" : ""}>
              ${isEn ? "Cancel & Resubmit with Updated Params" : "终止并用新配置重新提交"}
            </button>
          `}
        </div>

        ${preview ? `
          <div class="hpc-field" style="margin-top:8px">
            <label>${isEn ? "Generated Job Script Preview" : "生成的作业脚本预览"}</label>
            <pre class="hpc-log-pre">${escapeHtml(preview.scriptContent)}</pre>
          </div>
        ` : ""}
      </section>
    </div>
  `;
}

function renderAddProjectModal(projState, isEn) {
  if (!projState.addModalOpen) return "";
  const tab = projState.addModalTab || "new";
  const d = projState.addDraft || {};
  const groups = projState.groups || [];
  return `
    <div class="modal-overlay" data-hpc-modal-backdrop>
      <form class="modal-dialog hpc-add-modal" data-hpc-add-form>
        <header class="project-dialog-head">
          <h3>${isEn ? "Add Project" : "添加项目"}</h3>
          <button type="button" class="dialog-close-button" data-hpc-close-add-modal>&times;</button>
        </header>
        <div class="hpc-tabs">
          <button type="button" class="button ${tab === "new" ? "primary" : "ghost"}" data-hpc-add-tab="new">${isEn ? "New Project (Mode A/B/C)" : "新建项目（~/.cgat 独立目录）"}</button>
          <button type="button" class="button ${tab === "existing" ? "primary" : "ghost"}" data-hpc-add-tab="existing">${isEn ? "Add Existing Server Project" : "添加已有项目（集群已有目录）"}</button>
        </div>

        ${tab === "existing" ? `
          <div class="hpc-field">
            <label>${isEn ? "Existing Project / Server Workspace Path" : "集群上已有项目目录路径"}</label>
            <div class="hpc-input-row">
              <input type="text" data-hpc-add-input="existingPath" value="${escapeHtml(d.existingPath || "")}" placeholder="/path/to/existing_project" required />
              <button type="button" class="button ghost" data-hpc-add-pick-existing>${isEn ? "Browse" : "选择目录"}</button>
            </div>
          </div>
        ` : ""}

        <div class="hpc-field">
          <label>${isEn ? "Project Name" : "项目名称"}</label>
          <input type="text" data-hpc-add-input="name" value="${escapeHtml(d.name || "")}" placeholder="${tab === "existing" ? "留空默认取目录名" : "例如：Rice_ZS97"}" ${tab === "new" ? "required" : ""} />
        </div>

        <div class="hpc-field">
          <label>${isEn ? "Project Group (Library)" : "归属分库（可随时拖拽调整）"}</label>
          <select data-hpc-add-input="groupId">
            <option value="" ${!d.groupId ? "selected" : ""}>${isEn ? "Unassigned" : "未分组"}</option>
            ${groups.map((g) => `<option value="${escapeHtml(g.id)}" ${d.groupId === g.id ? "selected" : ""}>📁 ${escapeHtml(g.name)}</option>`).join("")}
          </select>
        </div>

        ${tab === "new" ? `
          <div class="hpc-field">
            <label>${isEn ? "CGAT Project Mode" : "项目分析模式（对应 CGAT A / B / C 三模式）"}</label>
            <select data-hpc-add-input="mode">
              <option value="A" ${(d.mode || "A") === "A" ? "selected" : ""}>模式 A：参考基因组 + De novo 组装 + 可选 Reads</option>
              <option value="B" ${d.mode === "B" ? "selected" : ""}>模式 B：自备染色体骨架 + De novo 组装 + 可选 Reads</option>
              <option value="C" ${d.mode === "C" ? "selected" : ""}>模式 C：自备染色体骨架 + Reads（跳过 LGZ 直接精修）</option>
            </select>
          </div>
          <div class="hpc-field">
            <label>${isEn ? "Default Raw Data Ingestion Mode" : "默认原始数据入库方式"}</label>
            <select data-hpc-add-input="inputStagingMode">
              <option value="symlink" ${(d.inputStagingMode || "symlink") === "symlink" ? "selected" : ""}>软链接 (ln -s，原路径不动 · 推荐)</option>
              <option value="copy" ${d.inputStagingMode === "copy" ? "selected" : ""}>复制 (cp，复制到 ~/.cgat/projects/)</option>
              <option value="move" ${d.inputStagingMode === "move" ? "selected" : ""}>移动 (mv，移入 ~/.cgat/projects/)</option>
            </select>
          </div>
        ` : ""}

        <footer class="project-dialog-actions">
          <button type="button" class="button ghost" data-hpc-close-add-modal>${isEn ? "Cancel" : "取消"}</button>
          <button type="submit" class="button primary">${tab === "new" ? (isEn ? "Create Project" : "创建并入库") : (isEn ? "Add to Library" : "加入项目库")}</button>
        </footer>
      </form>
    </div>
  `;
}

export function renderHpcProjectsPage(state) {
  const isEn = state.locale === "en";
  const projState = getProjState(state);
  const selectedProject = (projState.projects || []).find((p) => p.id === projState.selectedProjectId) || null;

  return `
    <div class="hpc-projects-page" data-hpc-projects-root>
      ${renderTopUpdateAndEnvBanners(state, isEn)}
      ${projState.error ? `<div class="spp-error">${escapeHtml(projState.error)}</div>` : ""}
      <div class="hpc-proj-shell">
        ${renderSidebarTree(projState, isEn)}
        <main class="hpc-proj-main">
          ${selectedProject
            ? renderProjectDetail(selectedProject, state, projState, isEn)
            : `
              <section class="hpc-card hpc-proj-empty-card">
                <h3>${isEn ? "CGAT Project Library" : "CGAT 项目库（~/.cgat）"}</h3>
                <p class="hpc-muted">${isEn ? "No project selected. Click '+ Add Project' on the left to create a new Mode A/B/C project or add an existing cluster workspace." : "点击左上角「+ 添加项目」即可新建模式 A / B / C 项目，或将集群已有项目加入植物组 / 动物组等分库。"}</p>
                <div class="hpc-profile-actions">
                  <button type="button" class="button primary" data-hpc-open-add-modal>+ ${isEn ? "Add Project" : "添加项目"}</button>
                </div>
              </section>
            `}
        </main>
      </div>
      ${renderAddProjectModal(projState, isEn)}
    </div>
  `;
}

export function bindHpcProjectsPage(host, store) {
  const root = host.querySelector("[data-hpc-projects-root]");
  if (!root) return;

  const projState = getProjState(store.getState());
  if (!projState.loaded && !projState.loading) {
    void refreshHpcProjectsState(store);
  }
  if (!store.getState().hpcJobs?.loaded && !store.getState().hpcJobs?.loading) {
    void refreshHpcJobsState(store);
  }

  const getCurrentProject = () => {
    const ps = getProjState(store.getState());
    return (ps.projects || []).find((p) => p.id === ps.selectedProjectId) || null;
  };

  const persistPatch = async (projectId, patch) => {
    try {
      const res = await updateHpcProject(projectId, patch);
      const updated = res.project;
      const ps = getProjState(store.getState());
      patchProjState(store, {
        projects: (ps.projects || []).map((p) => (p.id === updated.id ? updated : p)),
        error: "",
      });
      return updated;
    } catch (err) {
      patchProjState(store, { error: err?.message || String(err) });
      return null;
    }
  };

  // Drag & Drop project into group (植物组 / 动物组 / 未分组)
  root.addEventListener("dragstart", (event) => {
    const item = event.target.closest("[data-hpc-proj-drag]");
    if (!item || !event.dataTransfer) return;
    event.dataTransfer.setData("text/plain", item.dataset.hpcProjDrag);
    event.dataTransfer.effectAllowed = "move";
  });
  root.addEventListener("dragover", (event) => {
    const groupBox = event.target.closest("[data-hpc-drop-group]");
    if (!groupBox) return;
    event.preventDefault();
    groupBox.classList.add("is-drop-target");
  });
  root.addEventListener("dragleave", (event) => {
    const groupBox = event.target.closest("[data-hpc-drop-group]");
    if (groupBox) groupBox.classList.remove("is-drop-target");
  });
  root.addEventListener("drop", async (event) => {
    const groupBox = event.target.closest("[data-hpc-drop-group]");
    if (!groupBox) return;
    event.preventDefault();
    groupBox.classList.remove("is-drop-target");
    const projectId = event.dataTransfer?.getData("text/plain");
    const targetGroupId = groupBox.dataset.hpcDropGroup ?? "";
    if (projectId) {
      await persistPatch(projectId, { groupId: targetGroupId });
    }
  });

  root.addEventListener("click", async (event) => {
    const state = store.getState();
    const isEn = state.locale === "en";
    const ps = getProjState(state);

    if (event.target.closest("[data-hpc-goto-env]")) {
      const prevJobs = state.hpcJobs || {};
      store.setState({ activeRoute: "jobs", hpcJobs: { ...prevJobs, activeTab: "environment" } });
      return;
    }

    if (event.target.closest("[data-hpc-apply-self-update]")) {
      try {
        const res = await applySelfUpdate({ source: "auto" });
        const prevJobs = state.hpcJobs || {};
        store.setState({
          activeRoute: "jobs",
          hpcJobs: {
            ...prevJobs,
            activeTab: "jobs",
            jobs: [res.job, ...(prevJobs.jobs || []).filter((j) => j.id !== res.job.id)],
            selectedJobId: res.job.id,
          },
        });
      } catch (err) {
        patchProjState(store, { error: err?.message || String(err) });
      }
      return;
    }

    if (event.target.closest("[data-hpc-open-add-modal]")) {
      patchProjState(store, {
        addModalOpen: true,
        addModalTab: "new",
        addDraft: { name: "", groupId: "", mode: "A", inputStagingMode: "symlink", existingPath: "" },
        error: "",
      });
      return;
    }

    if (event.target.closest("[data-hpc-close-add-modal]") || event.target.matches("[data-hpc-modal-backdrop]")) {
      patchProjState(store, { addModalOpen: false });
      return;
    }

    const addTab = event.target.closest("[data-hpc-add-tab]");
    if (addTab) {
      patchProjState(store, { addModalTab: addTab.dataset.hpcAddTab });
      return;
    }

    if (event.target.closest("[data-hpc-add-pick-existing]")) {
      const chosen = await requestServerPathPicker({ mode: "workspace", locale: state.locale });
      if (chosen) {
        const base = chosen.split("/").filter(Boolean).pop() || "";
        patchProjState(store, {
          addDraft: { ...(ps.addDraft || {}), existingPath: chosen, name: ps.addDraft?.name || base },
        });
      }
      return;
    }

    if (event.target.closest("[data-hpc-add-group]")) {
      const name = globalThis.prompt?.(isEn ? "New project group name (e.g. Plant, Animal):" : "输入新分库名称（如：植物组、动物组、真菌组）：");
      if (name && name.trim()) {
        try {
          await saveHpcProjectGroup({ name: name.trim(), parentId: "" });
          await refreshHpcProjectsState(store);
        } catch (err) {
          patchProjState(store, { error: err?.message || String(err) });
        }
      }
      return;
    }

    const delGroupBtn = event.target.closest("[data-hpc-del-group]");
    if (delGroupBtn) {
      event.stopPropagation();
      const gid = delGroupBtn.dataset.hpcDelGroup;
      const ok = await requestAppConfirm(
        isEn ? "Delete this group? Projects inside will move to Unassigned (no files deleted)." : "确定删除此分库吗？分库内的项目会移回「未分组」，不会删除任何项目文件。",
        { locale: state.locale },
      );
      if (ok) {
        await deleteHpcProjectGroup(gid);
        await refreshHpcProjectsState(store);
      }
      return;
    }

    const selectProj = event.target.closest("[data-hpc-proj-select]");
    if (selectProj) {
      patchProjState(store, { selectedProjectId: selectProj.dataset.hpcProjSelect, preview: null, error: "" });
      return;
    }

    const project = getCurrentProject();
    if (!project) return;

    const openAsmBtn = event.target.closest("[data-hpc-proj-open-assembly]");
    if (openAsmBtn) {
      patchProjState(store, { openingWorkspace: true });
      try {
        await openServerWorkspacePath(store, openAsmBtn.dataset.hpcProjOpenAssembly);
      } finally {
        patchProjState(store, { openingWorkspace: false });
      }
      return;
    }

    const delProjBtn = event.target.closest("[data-hpc-proj-delete]");
    if (delProjBtn) {
      const ok = await requestAppConfirm(
        isEn ? `Remove project "${project.name}" from library? (Disk files remain untouched.)` : `确定从项目库移除「${project.name}」吗？（不会删除磁盘上的原始数据和工作区文件）`,
        { locale: state.locale },
      );
      if (ok) {
        await deleteHpcProject(project.id, false);
        await refreshHpcProjectsState(store);
      }
      return;
    }

    const modeBtn = event.target.closest("[data-hpc-proj-mode]");
    if (modeBtn) {
      await persistPatch(project.id, { mode: modeBtn.dataset.hpcProjMode });
      return;
    }

    const stageBtn = event.target.closest("[data-hpc-proj-staging]");
    if (stageBtn) {
      await persistPatch(project.id, { inputStagingMode: stageBtn.dataset.hpcProjStaging });
      return;
    }

    const pickSingle = event.target.closest("[data-hpc-proj-pick-single]");
    if (pickSingle) {
      const field = pickSingle.dataset.hpcProjPickSingle;
      const chosen = await requestServerPathPicker({
        mode: "file",
        extensions: ["fa", "fasta", "fna", "gz"],
        locale: state.locale,
      });
      if (chosen) {
        await persistPatch(project.id, { [field]: chosen });
      }
      return;
    }

    const clearSingle = event.target.closest("[data-hpc-proj-clear-single]");
    if (clearSingle) {
      await persistPatch(project.id, { [clearSingle.dataset.hpcProjClearSingle]: "" });
      return;
    }

    const pickMulti = event.target.closest("[data-hpc-proj-pick-multi]");
    if (pickMulti) {
      const field = pickMulti.dataset.hpcProjPickMulti;
      const isReads = pickMulti.dataset.hpcIsReads === "1";
      const chosen = await requestServerPathPicker({
        mode: "file",
        extensions: isReads ? ["fq", "fastq", "fa", "fasta", "gz"] : ["fa", "fasta", "fna", "gz"],
        locale: state.locale,
      });
      if (chosen) {
        const next = Array.from(new Set([...(project[field] || []), chosen]));
        await persistPatch(project.id, { [field]: next });
      }
      return;
    }

    const addManual = event.target.closest("[data-hpc-proj-add-manual]");
    if (addManual) {
      const field = addManual.dataset.hpcProjAddManual;
      const input = root.querySelector(`[data-hpc-proj-manual="${field}"]`);
      const val = String(input?.value || "").trim();
      if (val) {
        const next = Array.from(new Set([...(project[field] || []), val]));
        await persistPatch(project.id, { [field]: next });
      }
      return;
    }

    const rmFile = event.target.closest("[data-hpc-proj-remove-file]");
    if (rmFile) {
      const field = rmFile.dataset.hpcProjRemoveFile;
      const idx = Number(rmFile.dataset.hpcIdx);
      const next = (project[field] || []).filter((_, i) => i !== idx);
      await persistPatch(project.id, { [field]: next });
      return;
    }

    const previewBtn = event.target.closest("[data-hpc-proj-preview]");
    if (previewBtn) {
      try {
        const preview = await previewHpcProjectJob(project.id, {
          jobConfig: project.jobConfig,
          confirmMove: project.inputStagingMode === "move",
        });
        patchProjState(store, { preview, previewProjectId: project.id, error: "" });
      } catch (err) {
        patchProjState(store, { error: err?.message || String(err) });
      }
      return;
    }

    const submitBtn = event.target.closest("[data-hpc-proj-submit]");
    const resubmitBtn = event.target.closest("[data-hpc-proj-resubmit]");
    if (submitBtn || resubmitBtn) {
      const cancelExistingAndResubmit = Boolean(resubmitBtn);
      if (cancelExistingAndResubmit) {
        const ok = await requestAppConfirm(
          isEn
            ? "Cancel the currently running/queued job for this project and resubmit with the updated configuration?"
            : "确定终止该项目当前运行/排队中的作业，并使用上方最新配置重新提交吗？",
          { locale: state.locale },
        );
        if (!ok) return;
      }
      let confirmMove = false;
      if (project.inputStagingMode === "move") {
        confirmMove = await requestAppConfirm(
          isEn
            ? "MOVE (mv) mode will move original files into ~/.cgat/projects/<id>/raw_data/. Continue?"
            : "当前选择了移动 (mv) 入库模式，作业启动时会把原文件移入项目独立 raw_data/ 目录。确定提交吗？",
          { locale: state.locale },
        );
        if (!confirmMove) return;
      }
      try {
        const res = await submitHpcProjectJob(project.id, {
          jobConfig: project.jobConfig,
          confirmMove,
          cancelExistingAndResubmit,
        });
        const job = res.job;
        const prevJobs = store.getState().hpcJobs || { jobs: [] };
        store.setState({
          activeRoute: "jobs",
          hpcJobs: {
            ...prevJobs,
            activeTab: "jobs",
            jobs: [job, ...(prevJobs.jobs || []).filter((j) => j.id !== job.id)],
            selectedJobId: job.id,
          },
        });
        void refreshHpcProjectsState(store);
      } catch (err) {
        patchProjState(store, { error: err?.message || String(err) });
      }
      return;
    }

    const openJobBtn = event.target.closest("[data-hpc-proj-open-job]");
    if (openJobBtn) {
      const jobId = openJobBtn.dataset.hpcProjOpenJob;
      const prevJobs = store.getState().hpcJobs || {};
      store.setState({
        activeRoute: "jobs",
        hpcJobs: { ...prevJobs, activeTab: "jobs", selectedJobId: jobId },
      });
      return;
    }

    const cancelJobBtn = event.target.closest("[data-hpc-proj-cancel-job]");
    if (cancelJobBtn) {
      const jobId = cancelJobBtn.dataset.hpcProjCancelJob;
      const ok = await requestAppConfirm(
        isEn ? "Terminate this project's active job?" : "确定终止该项目的当前运行/排队作业吗？",
        { locale: state.locale },
      );
      if (ok) {
        try {
          await cancelHpcJob(jobId);
          await Promise.all([refreshHpcProjectsState(store), refreshHpcJobsState(store)]);
        } catch (err) {
          patchProjState(store, { error: err?.message || String(err) });
        }
      }
    }
  });

  root.addEventListener("input", (event) => {
    const target = event.target;
    if (target.matches("[data-hpc-proj-search]")) {
      const ps = getProjState(store.getState());
      const q = target.value;
      ps.searchQuery = q;
      const needle = q.trim().toLowerCase();
      root.querySelectorAll("[data-hpc-proj-select]").forEach((el) => {
        const text = (el.textContent || "").toLowerCase();
        el.hidden = Boolean(needle && !text.includes(needle));
      });
      return;
    }
    if (target.matches("[data-hpc-add-input]")) {
      const ps = getProjState(store.getState());
      if (!ps.addDraft) ps.addDraft = {};
      ps.addDraft[target.dataset.hpcAddInput] = target.value;
    }
  });

  root.addEventListener("change", async (event) => {
    const target = event.target;
    const project = getCurrentProject();
    if (target.matches("[data-hpc-add-input]")) {
      const ps = getProjState(store.getState());
      if (!ps.addDraft) ps.addDraft = {};
      ps.addDraft[target.dataset.hpcAddInput] = target.value;
      return;
    }
    if (!project) return;

    if (target.matches("[data-hpc-proj-group-select]")) {
      await persistPatch(project.id, { groupId: target.value });
      return;
    }
    if (target.matches("[data-hpc-proj-single]")) {
      await persistPatch(project.id, { [target.dataset.hpcProjSingle]: target.value.trim() });
      return;
    }
    if (target.matches("[data-hpc-jc]")) {
      const key = target.dataset.hpcJc;
      const jc = { ...(project.jobConfig || {}) };
      if (key === "cpus") jc.cpus = target.value ? Number(target.value) : null;
      else if (key === "memoryGb") jc.memoryGb = target.value === "" ? null : Number(target.value);
      else jc[key] = target.value;
      await persistPatch(project.id, { jobConfig: jc });
      return;
    }
    if (target.matches("[data-hpc-jc-gap]")) {
      const val = target.dataset.hpcJcGap;
      const prevTools = project.jobConfig?.gapTools || ["degap"];
      const next = target.checked
        ? Array.from(new Set([...prevTools, val]))
        : prevTools.filter((x) => x !== val);
      await persistPatch(project.id, { jobConfig: { ...(project.jobConfig || {}), gapTools: next } });
      return;
    }
    if (target.matches("[data-hpc-jc-tel]")) {
      const val = target.dataset.hpcJcTel;
      const prevTools = project.jobConfig?.telomereTools || ["degap"];
      const next = target.checked
        ? Array.from(new Set([...prevTools, val]))
        : prevTools.filter((x) => x !== val);
      await persistPatch(project.id, { jobConfig: { ...(project.jobConfig || {}), telomereTools: next } });
    }
  });

  const addForm = root.querySelector("[data-hpc-add-form]");
  addForm?.addEventListener("submit", async (event) => {
    event.preventDefault();
    const ps = getProjState(store.getState());
    const d = { ...(ps.addDraft || {}) };
    addForm.querySelectorAll("[data-hpc-add-input]").forEach((el) => {
      const key = el.dataset.hpcAddInput;
      if (key) d[key] = el.value;
    });
    const origin = ps.addModalTab === "existing" ? "existing" : "new";
    try {
      const res = await createHpcProject({
        name: d.name || "",
        groupId: d.groupId || "",
        origin,
        mode: d.mode || "A",
        existingPath: d.existingPath || "",
        inputStagingMode: d.inputStagingMode || "symlink",
      });
      patchProjState(store, {
        addModalOpen: false,
        selectedProjectId: res.project.id,
        error: "",
      });
      await refreshHpcProjectsState(store);
    } catch (err) {
      patchProjState(store, { error: err?.message || String(err) });
    }
  });
}

export async function refreshSelfUpdateInStore(store, force = false) {
  try {
    const status = await fetchSelfUpdateStatus(force);
    store.setState({ hpcSelfUpdate: status });
    return status;
  } catch {
    return null;
  }
}
