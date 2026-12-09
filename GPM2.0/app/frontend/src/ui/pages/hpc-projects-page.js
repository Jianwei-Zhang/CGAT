import {
  applySelfUpdate,
  buildProjectReportUrl,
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

const ICON_PATHS = {
  plus: '<path d="M5 12h14"/><path d="M12 5v14"/>',
  newPartition: '<path d="M12 10v6"/><path d="M9 13h6"/><path d="M20 20a2 2 0 0 0 2-2V8a2 2 0 0 0-2-2h-7.9a2 2 0 0 1-1.69-.9L9.6 3.9A2 2 0 0 0 7.93 3H4a2 2 0 0 0-2 2v13a2 2 0 0 0 2 2Z"/>',
  search: '<circle cx="11" cy="11" r="8"/><path d="m21 21-4.3-4.3"/>',
  folder: '<path d="M20 20a2 2 0 0 0 2-2V8a2 2 0 0 0-2-2h-7.9a2 2 0 0 1-1.69-.9L9.6 3.9A2 2 0 0 0 7.93 3H4a2 2 0 0 0-2 2v13a2 2 0 0 0 2 2Z"/>',
  open: '<path d="m6 14 1.5-2.9A2 2 0 0 1 9.24 10H20a2 2 0 0 1 1.94 2.5l-1.54 6a2 2 0 0 1-1.95 1.5H4a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h3.9a2 2 0 0 1 1.69.9l.81 1.2a2 2 0 0 0 1.67.9H18a2 2 0 0 1 2 2v2"/>',
  inbox: '<polyline points="22 12 16 12 14 15 10 15 8 12 2 12"/><path d="M5.45 5.11 2 12v6a2 2 0 0 0 2 2h16a2 2 0 0 0 2-2v-6l-3.45-6.89A2 2 0 0 0 16.76 4H7.24a2 2 0 0 0-1.79 1.11z"/>',
  chevron: '<path d="m9 18 6-6-6-6"/>',
  delete: '<path d="M3 6h18"/><path d="M19 6v14c0 1-1 2-2 2H7c-1 0-2-1-2-2V6"/><path d="M8 6V4c0-1 1-2 2-2h4c1 0 2 1 2 2v2"/>',
};

function projectIcon(name, className = "") {
  const body = ICON_PATHS[name] || "";
  const cls = ["project-ui-icon", className].filter(Boolean).join(" ");
  return `<svg class="${cls}" viewBox="0 0 24 24" width="15" height="15" fill="none" stroke="currentColor" stroke-width="1.85" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${body}</svg>`;
}

const GAP_TOOLS = [
  { value: "degap", label: "DEGAP" },
  { value: "tgsgapcloser", label: "TGS-GapCloser" },
  { value: "quartet", label: "quarTeT" },
  { value: "lrgapcloser", label: "LR_Gapcloser" },
];

const TEL_TOOLS = [
  { value: "degap", label: "DEGAP" },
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

function fileBasename(path) {
  const parts = String(path || "").split("/").filter(Boolean);
  return parts[parts.length - 1] || String(path || "");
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
      collapsedGroupIds: [],
      searchQuery: "",
      addModalOpen: false,
      addModalTab: "new",
      addGroupComboOpen: false,
      addGroupComboQuery: "",
      sidebarAddingGroup: false,
      addDraft: {
        name: "",
        groupId: "",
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

function validateProjectDraft(project) {
  const missing = [];
  const hasRef = Boolean((project.referenceFasta || "").trim());
  const hasBb = Boolean((project.backboneFasta || "").trim());
  const hasDs = (project.denovoAssemblies || []).length > 0;
  const hasReads = (project.hifiReads || []).length > 0 || (project.ontReads || []).length > 0;
  if (project.origin === "existing" && !hasRef && !hasBb && !hasDs && !hasReads) {
    return { ok: true, missing: [], isResumeOnly: true, hasReads: false };
  }
  if (project.mode === "A") {
    if (!hasRef) missing.push("参考基因组");
    if (!hasDs) missing.push("De novo 组装");
  } else if (project.mode === "B") {
    if (!hasBb) missing.push("染色体骨架");
    if (!hasDs) missing.push("De novo 组装");
  } else if (project.mode === "C") {
    if (!hasBb) missing.push("染色体骨架");
    if (!hasReads) missing.push("HiFi / ONT 读段");
  }
  return { ok: missing.length === 0, missing, isResumeOnly: false, hasReads };
}

function renderTopUpdateAndEnvBanners(state, isEn) {
  const managed = state.hpcJobs?.managedEnv;
  const selfUpdate = state.hpcSelfUpdate;
  const banners = [];

  if (selfUpdate?.hasUpdate) {
    banners.push(`
      <div class="hpc-compact-banner is-info" data-hpc-self-update-banner>
        <div class="hpc-compact-banner-text">
          <span class="hpc-pill hpc-pill-info">NEW</span>
          <strong>${isEn ? `CGAT ${escapeHtml(selfUpdate.latestVersion)} available` : `发现新版本 CGAT ${escapeHtml(selfUpdate.latestVersion)}`}</strong>
          <span class="hpc-muted">${escapeHtml(selfUpdate.currentVersion)} → ${escapeHtml(selfUpdate.latestVersion)}</span>
        </div>
        <button type="button" class="button primary" data-hpc-apply-self-update>${isEn ? "Update" : "在线更新"}</button>
      </div>
    `);
  }

  if (managed?.needsUpdate) {
    banners.push(`
      <div class="hpc-compact-banner is-warn" data-hpc-proj-env-banner>
        <div class="hpc-compact-banner-text">
          <span class="hpc-pill hpc-pill-warn">${isEn ? "Env" : "环境"}</span>
          <strong>${isEn ? "cgat-server environment needs update" : "cgat-server 运行环境与最新规格不一致"}</strong>
          ${managed.drift?.reasons?.[0] ? `<span class="hpc-muted">${escapeHtml(managed.drift.reasons[0])}</span>` : ""}
        </div>
        <button type="button" class="button primary" data-hpc-goto-env>${isEn ? "Update Env" : "一键更新"}</button>
      </div>
    `);
  } else if (managed && !managed.installed) {
    banners.push(`
      <div class="hpc-compact-banner is-info" data-hpc-proj-env-banner>
        <div class="hpc-compact-banner-text">
          <span class="hpc-pill hpc-pill-info">${isEn ? "Env" : "环境"}</span>
          <strong>${!managed.hasCondaManager
            ? (isEn ? "micromamba not installed" : "尚未安装 micromamba")
            : (isEn ? "cgat-server environment not installed" : "尚未安装 cgat-server 环境")}</strong>
        </div>
        <button type="button" class="button primary" data-hpc-goto-env>${isEn ? "Setup Env" : "去安装"}</button>
      </div>
    `);
  }

  return banners.length ? `<div class="hpc-banner-stack">${banners.join("")}</div>` : "";
}

function renderSidebarTree(projState, isEn) {
  const groups = projState.groups || [];
  const projects = projState.projects || [];
  const query = String(projState.searchQuery || "").trim().toLowerCase();
  const collapsed = new Set(projState.collapsedGroupIds || []);
  const activeMap = projState.activeJobByProjectId || {};
  const readyMap = projState.workspaceReadyByProjectId || {};
  const selectedId = projState.selectedProjectId;

  const filtered = projects.filter((p) => {
    if (!query) return true;
    return `${p.name} ${p.mode} ${p.runDir}`.toLowerCase().includes(query);
  });

  const renderProjectRow = (p) => {
    const active = selectedId === p.id;
    const activeJob = activeMap[p.id];
    const ready = readyMap[p.id]?.canOpenAssembly;
    return `
      <div role="treeitem" aria-level="2" aria-selected="${active}"
           class="project-recent-row hpc-tree-proj ${active ? "is-active" : ""}"
           draggable="true"
           data-hpc-proj-drag="${escapeHtml(p.id)}"
           data-hpc-proj-select="${escapeHtml(p.id)}">
        <button type="button" class="project-recent-open" data-hpc-proj-select="${escapeHtml(p.id)}" title="${escapeHtml(p.runDir)}">
          <span class="project-recent-name">
            <span class="hpc-mode-dot mode-${escapeHtml(p.mode)}">${escapeHtml(p.mode)}</span>
            <strong>${escapeHtml(p.name)}</strong>
          </span>
        </button>
        ${activeJob
          ? `<span class="hpc-tree-badge is-running" title="${isEn ? "Running" : "运行中"}"></span>`
          : ready
            ? `<span class="hpc-tree-badge is-ready" title="${isEn ? "Ready to open" : "可打开组装"}"></span>`
            : ""}
      </div>
    `;
  };

  const buckets = [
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
    <section class="project-recents hpc-home-sidebar">
      ${projects.length > 0 ? `
        <div class="project-entry-actions hpc-home-entry">
          <button type="button" class="button project-primary" data-hpc-open-add-modal>
            ${projectIcon("plus")}<span class="project-entry-label">${isEn ? "Add Project" : "添加项目"}</span>
          </button>
        </div>
      ` : ""}
      <div class="project-library-panel">
        <header class="project-recents-header">
          <h4>
            <span class="project-recents-title-label">${isEn ? "Library" : "项目库"}</span>
            <span class="project-count"><span aria-hidden="true">·</span>${projects.length}</span>
          </h4>
          <div class="project-library-toolbar project-library-actions">
            <button type="button" class="library-toolbar-button" data-hpc-add-group title="${isEn ? "New Group" : "新建分库"}" aria-label="${isEn ? "New Group" : "新建分库"}">${projectIcon("newPartition")}</button>
          </div>
        </header>
        <div class="library-search">
          ${projectIcon("search", "library-search-icon")}
          <input type="search" class="library-search-input" data-hpc-proj-search value="${escapeHtml(projState.searchQuery || "")}" placeholder="${isEn ? "Filter projects…" : "筛选项目…"}" autocomplete="off" spellcheck="false" />
        </div>
        <div class="project-recent-list">
          <div class="library-tree" role="tree">
            ${projState.sidebarAddingGroup ? `
              <div class="library-folder-row is-renaming hpc-sidebar-new-group" data-hpc-sidebar-new-group>
                <span class="library-chevron is-empty"></span>
                ${projectIcon("folder", "library-icon-closed")}
                <input type="text" class="library-inline-rename-input" data-hpc-sidebar-new-group-input placeholder="${isEn ? "New group name, Enter…" : "输入分库名称，回车创建…"}" maxlength="80" autocomplete="off" spellcheck="false" />
              </div>
            ` : ""}
            ${buckets.map((b) => {
              const isCollapsed = !query && collapsed.has(b.id);
              const hasItems = b.items.length > 0;
              const folderIcon = b.system
                ? projectIcon("inbox", "library-icon-system")
                : `${projectIcon("folder", "library-icon-closed")}${projectIcon("open", "library-icon-open")}`;
              return `
                <div role="treeitem" aria-level="1" aria-expanded="${!isCollapsed}" class="hpc-tree-group" data-hpc-group-drop="${escapeHtml(b.id)}">
                  <div class="library-folder-row${b.system ? " is-system" : ""}${!hasItems ? " is-empty" : ""}">
                    <button type="button" class="library-chevron ${hasItems ? "" : "is-empty"}" data-hpc-group-toggle="${escapeHtml(b.id)}" aria-expanded="${!isCollapsed}" ${hasItems ? "" : "disabled tabindex=\"-1\""}>${projectIcon("chevron")}</button>
                    <button type="button" class="library-folder-name" data-hpc-group-toggle="${escapeHtml(b.id)}">
                      ${folderIcon}<span>${escapeHtml(b.name)}</span>
                      ${b.items.length > 0 ? `<small class="library-folder-count">${b.items.length}</small>` : ""}
                    </button>
                    ${!b.system ? `
                      <div class="library-folder-actions">
                        <button type="button" class="library-row-action" data-hpc-del-group="${escapeHtml(b.id)}" title="${isEn ? "Delete group" : "删除分库"}">${projectIcon("delete")}</button>
                      </div>
                    ` : ""}
                  </div>
                  ${hasItems ? `<div role="group" ${isCollapsed ? "hidden" : ""}>${b.items.map(renderProjectRow).join("")}</div>` : ""}
                </div>
              `;
            }).join("")}
          </div>
        </div>
      </div>
    </section>
  `;
}

function renderSingleFileField({ field, label, required, value, isEn }) {
  return `
    <div class="hpc-raw-row">
      <div class="hpc-raw-label">
        <span>${escapeHtml(label)}</span>${required ? `<span class="hpc-req-star">*</span>` : ""}
      </div>
      <div class="hpc-raw-control">
        <input type="text" class="hpc-raw-input" data-hpc-proj-single="${escapeHtml(field)}" value="${escapeHtml(value || "")}" placeholder="${isEn ? "Select or paste path…" : "选择或粘贴路径…"}" spellcheck="false" />
        <button type="button" class="button ghost hpc-raw-btn" data-hpc-proj-pick-single="${escapeHtml(field)}">${isEn ? "Browse" : "选择"}</button>
        ${value ? `<button type="button" class="button ghost hpc-raw-btn" data-hpc-proj-clear-single="${escapeHtml(field)}" title="${isEn ? "Clear" : "清空"}">&times;</button>` : ""}
      </div>
    </div>
  `;
}

function renderMultiFileField({ field, label, required, items, isEn }) {
  const list = Array.isArray(items) ? items : [];
  return `
    <div class="hpc-raw-row">
      <div class="hpc-raw-label">
        <span>${escapeHtml(label)}</span>${required ? `<span class="hpc-req-star">*</span>` : ""}
        ${list.length > 0 ? `<span class="hpc-raw-count">${list.length}</span>` : ""}
      </div>
      <div class="hpc-raw-control hpc-raw-multi">
        ${list.length ? `
          <div class="hpc-chip-list">
            ${list.map((p, idx) => `
              <span class="hpc-file-chip" title="${escapeHtml(p)}">
                <span>${escapeHtml(fileBasename(p))}</span>
                <button type="button" class="hpc-chip-x" data-hpc-proj-rm-multi="${escapeHtml(field)}" data-idx="${idx}" aria-label="Remove">&times;</button>
              </span>
            `).join("")}
          </div>
        ` : ""}
        <div class="hpc-raw-add-bar">
          <input type="text" class="hpc-raw-input" data-hpc-proj-add-input="${escapeHtml(field)}" placeholder="${isEn ? "Paste path and press Enter, or browse…" : "粘贴路径回车，或点击右侧选择…"}" spellcheck="false" />
          <button type="button" class="button ghost hpc-raw-btn" data-hpc-proj-add-multi="${escapeHtml(field)}">${isEn ? "Add" : "添加"}</button>
          <button type="button" class="button ghost hpc-raw-btn" data-hpc-proj-pick-multi="${escapeHtml(field)}">+ ${isEn ? "Browse" : "选择"}</button>
        </div>
      </div>
    </div>
  `;
}

function renderProjectDetail(project, state, projState, isEn) {
  const groups = projState.groups || [];
  const activeJob = projState.activeJobByProjectId?.[project.id] || null;
  const readyInfo = projState.workspaceReadyByProjectId?.[project.id] || null;
  const profiles = state.hpcJobs?.profiles || [];
  const jc = project.jobConfig || {};
  const gapTools = Array.isArray(jc.gapTools) && jc.gapTools.length ? jc.gapTools : ["degap"];
  const telTools = Array.isArray(jc.telomereTools) && jc.telomereTools.length ? jc.telomereTools : ["degap"];
  const validation = validateProjectDraft(project);
  const mode = project.mode || "A";
  const staging = project.inputStagingMode || "symlink";
  const preview = projState.previewProjectId === project.id ? projState.preview : null;

  return `
    <div class="project-current hpc-home-detail">
      <header class="hpc-detail-head">
        <div class="hpc-detail-title-col">
          <div class="hpc-detail-title-row">
            <span class="hpc-mode-dot mode-${escapeHtml(mode)}">${escapeHtml(mode)}</span>
            <h2>${escapeHtml(project.name)}</h2>
            ${activeJob
              ? `<span class="hpc-pill hpc-pill-info">${activeJob.state === "running" ? (isEn ? "Running" : "运行中") : (isEn ? "Queued" : "排队中")}</span>`
              : readyInfo?.canOpenAssembly
                ? `<span class="hpc-pill hpc-pill-ok">${readyInfo.isCgatOut ? "cgat-out" : (isEn ? "Ready" : "已就绪")}</span>`
                : ""}
          </div>
          <div class="hpc-detail-path" title="${escapeHtml(project.projectDir)}">
            <code>${escapeHtml(project.runDir)}</code>
            ${readyInfo?.isCgatOut && (readyInfo.deliveryCount > 0 || readyInfo.finalFastaCount > 0)
              ? `<span class="hpc-muted">· ${readyInfo.deliveryCount} ${isEn ? "bundles" : "交付包"}${readyInfo.finalFastaCount ? ` · ${readyInfo.finalFastaCount} FASTA` : ""}</span>`
              : ""}
          </div>
        </div>
        <div class="hpc-detail-actions">
          <select class="hpc-compact-select" data-hpc-proj-group-select aria-label="${isEn ? "Group" : "分库"}">
            <option value="" ${!project.groupId ? "selected" : ""}>${isEn ? "Unassigned" : "未分组"}</option>
            ${groups.map((g) => `<option value="${escapeHtml(g.id)}" ${project.groupId === g.id ? "selected" : ""}>${escapeHtml(g.name)}</option>`).join("")}
          </select>
          ${readyInfo?.hasReportHtml ? `
            <a class="button ghost" href="${escapeHtml(buildProjectReportUrl(project.id))}" target="_blank" rel="noopener">${isEn ? "Report" : "查看报告"}</a>
          ` : ""}
          ${readyInfo?.canOpenAssembly && readyInfo.suggestedOpenPath ? `
            <button type="button" class="button project-primary" data-hpc-proj-open-assembly="${escapeHtml(readyInfo.suggestedOpenPath)}" ${projState.openingWorkspace ? "disabled" : ""}>
              ${projState.openingWorkspace ? (isEn ? "Opening…" : "打开中…") : (isEn ? "Open Assembly" : "打开组装")}
            </button>
          ` : ""}
          <button type="button" class="button ghost" data-hpc-proj-delete title="${isEn ? "Remove from library" : "从项目库移除"}">${projectIcon("delete")}</button>
        </div>
      </header>

      <section class="hpc-home-section">
        <div class="project-section-divider hpc-sec-bar">
          <h3>${isEn ? "Raw Data" : "原始数据"}</h3>
          <div class="hpc-seg-group" role="group" aria-label="Mode">
            ${["A", "B", "C"].map((m) => `
              <button type="button" class="hpc-seg-btn ${mode === m ? "is-active" : ""}" data-hpc-proj-mode="${m}">${isEn ? `Mode ${m}` : `模式 ${m}`}</button>
            `).join("")}
          </div>
          <div class="hpc-seg-group" role="group" aria-label="Staging">
            ${[
              ["symlink", isEn ? "Symlink" : "软链接"],
              ["copy", isEn ? "Copy" : "复制"],
              ["move", isEn ? "Move" : "移动"],
            ].map(([val, lbl]) => `
              <button type="button" class="hpc-seg-btn ${staging === val ? "is-active" : ""}" data-hpc-proj-staging="${val}">${lbl}</button>
            `).join("")}
          </div>
        </div>

        <div class="hpc-raw-table">
          ${mode === "A" ? renderSingleFileField({
            field: "referenceFasta",
            label: isEn ? "Reference" : "参考基因组",
            required: true,
            value: project.referenceFasta,
            isEn,
          }) : ""}

          ${mode === "B" || mode === "C" ? renderSingleFileField({
            field: "backboneFasta",
            label: isEn ? "Backbone" : "染色体骨架",
            required: true,
            value: project.backboneFasta,
            isEn,
          }) : ""}

          ${mode === "A" || mode === "B" ? renderMultiFileField({
            field: "denovoAssemblies",
            label: "De novo",
            required: true,
            items: project.denovoAssemblies,
            isEn,
          }) : ""}

          ${renderMultiFileField({
            field: "hifiReads",
            label: "HiFi Reads",
            required: mode === "C" && (project.ontReads || []).length === 0,
            items: project.hifiReads,
            isEn,
          })}

          ${renderMultiFileField({
            field: "ontReads",
            label: "ONT Reads",
            required: false,
            items: project.ontReads,
            isEn,
          })}

          ${mode === "B" || mode === "C" ? renderSingleFileField({
            field: "referenceFasta",
            label: isEn ? "Ext. Ref" : "外部参考",
            required: false,
            value: project.referenceFasta,
            isEn,
          }) : ""}
        </div>
      </section>

      <section class="hpc-home-section">
        <div class="project-section-divider hpc-sec-bar">
          <h3>${isEn ? "Job & Refinement" : "作业与精修"}</h3>
          ${activeJob ? `
            <span class="hpc-muted">#${escapeHtml(activeJob.externalJobId || activeJob.id)}</span>
          ` : ""}
        </div>

        ${activeJob ? `
          <div class="hpc-active-job-strip">
            <div class="hpc-active-job-info">
              <span class="hpc-pill hpc-pill-info">${escapeHtml(activeJob.state)}</span>
              <strong>${escapeHtml(activeJob.title)}</strong>
              <span class="hpc-muted">${escapeHtml(String(activeJob.schedulerKind || "").toUpperCase())}${activeJob.externalJobId ? ` #${escapeHtml(activeJob.externalJobId)}` : ""}</span>
            </div>
            <div class="hpc-profile-actions">
              <button type="button" class="button ghost" data-hpc-proj-open-job="${escapeHtml(activeJob.id)}">${isEn ? "Logs" : "查看日志"}</button>
              <button type="button" class="button ghost" data-hpc-proj-cancel-job="${escapeHtml(activeJob.id)}">${isEn ? "Terminate" : "终止"}</button>
            </div>
          </div>
        ` : ""}

        <div class="hpc-job-grid-5">
          <label class="hpc-compact-field">
            <span>${isEn ? "Scheduler" : "调度配置"}</span>
            <select data-hpc-jc="profileId">
              <option value="">${isEn ? "Default" : "默认"}</option>
              ${profiles.map((p) => `<option value="${escapeHtml(p.id)}" ${jc.profileId === p.id ? "selected" : ""}>${escapeHtml(p.name)}</option>`).join("")}
            </select>
          </label>
          <label class="hpc-compact-field">
            <span>${isEn ? "Queue" : "队列"}</span>
            <input type="text" data-hpc-jc="queue" value="${escapeHtml(jc.queue || "")}" placeholder="${isEn ? "Default" : "默认"}" />
          </label>
          <label class="hpc-compact-field">
            <span>CPU</span>
            <input type="number" min="1" max="512" data-hpc-jc="cpus" value="${jc.cpus ?? ""}" placeholder="${isEn ? "Default" : "默认"}" />
          </label>
          <label class="hpc-compact-field">
            <span>${isEn ? "Mem (GB)" : "内存 GB"}</span>
            <input type="number" min="0" max="4096" data-hpc-jc="memoryGb" value="${jc.memoryGb ?? ""}" placeholder="${isEn ? "Default" : "默认"}" />
          </label>
          <label class="hpc-compact-field">
            <span>${isEn ? "Walltime" : "时长"}</span>
            <input type="text" data-hpc-jc="walltime" value="${escapeHtml(jc.walltime || "")}" placeholder="72:00:00" />
          </label>
        </div>

        ${(() => {
          const effectiveProfile = profiles.find((p) => p.id === jc.profileId)
            || profiles.find((p) => p.isDefault)
            || profiles[0]
            || null;
          if (effectiveProfile?.kind !== "manual") return "";
          return `
            <div class="hpc-manual-cmd-box" data-hpc-manual-cmd-box>
              <div class="hpc-manual-cmd-head">
                <span>${isEn ? "Manual Submit Command (scheduler left empty)" : "手动提交命令（当前调度器已留空）"}</span>
                <button type="button" class="button ghost hpc-btn-xs" data-hpc-open-scheduler-config>
                  ${isEn ? "Configure Scheduler" : "配置调度器"}
                </button>
              </div>
              <input type="text" data-hpc-jc="customSubmitCmd" value="${escapeHtml(jc.customSubmitCmd || "")}" placeholder="${isEn ? "e.g. sbatch {{script}} or bsub -q normal < {{script}} (leave blank to generate script only)" : "例如：sbatch {{script}} 或 bsub -q normal < {{script}}（留空则仅生成脚本）"}" />
            </div>
          `;
        })()}

        <div class="hpc-refine-row">
          <div class="hpc-refine-group">
            <span class="hpc-refine-label">${isEn ? "Gap" : "空缺精修"}</span>
            <div class="hpc-checkbox-row">
              ${GAP_TOOLS.map((t) => `
                <label class="hpc-checkbox">
                  <input type="checkbox" data-hpc-jc-gap="${t.value}" ${gapTools.includes(t.value) ? "checked" : ""} ${!validation.hasReads && mode !== "C" ? "disabled" : ""} />
                  <span>${escapeHtml(t.label)}</span>
                </label>
              `).join("")}
            </div>
          </div>
          <div class="hpc-refine-group">
            <span class="hpc-refine-label">${isEn ? "Telomere" : "端粒精修"}</span>
            <div class="hpc-checkbox-row">
              ${TEL_TOOLS.map((t) => `
                <label class="hpc-checkbox">
                  <input type="checkbox" data-hpc-jc-tel="${t.value}" ${telTools.includes(t.value) ? "checked" : ""} ${!validation.hasReads && mode !== "C" ? "disabled" : ""} />
                  <span>${escapeHtml(t.label)}</span>
                </label>
              `).join("")}
            </div>
          </div>
          <label class="hpc-compact-field hpc-extra-field">
            <span>${isEn ? "Extra Args" : "附加参数"}</span>
            <input type="text" data-hpc-jc="extraArgs" value="${escapeHtml(jc.extraArgs || "")}" placeholder="--threads 32" />
          </label>
        </div>

        <div class="hpc-job-footer">
          <div class="hpc-job-footer-status">
            ${!validation.ok
              ? `<span class="hpc-pill hpc-pill-err">${isEn ? "Missing: " : "待补全："}${escapeHtml(validation.missing.join(" / "))}</span>`
              : ""}
          </div>
          <div class="hpc-profile-actions">
            <button type="button" class="button ghost" data-hpc-proj-preview ${!validation.ok ? "disabled" : ""}>${isEn ? "Preview Script" : "预览脚本"}</button>
            ${activeJob ? `
              <button type="button" class="button primary" data-hpc-proj-resubmit ${!validation.ok ? "disabled" : ""}>${isEn ? "Cancel & Resubmit" : "终止并重新提交"}</button>
            ` : `
              <button type="button" class="button project-primary" data-hpc-proj-submit ${!validation.ok ? "disabled" : ""}>${isEn ? "Launch Job" : "启动作业"}</button>
            `}
          </div>
        </div>

        ${preview ? `
          <details class="hpc-preview-box" open>
            <summary>${isEn ? "Submission Script" : "作业提交脚本"}</summary>
            <pre class="hpc-log-pre">${escapeHtml(preview.scriptContent || "")}</pre>
          </details>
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
  const comboOpen = Boolean(projState.addGroupComboOpen);
  const comboQuery = String(projState.addGroupComboQuery || "");
  const trimmedQ = comboQuery.trim();
  const selectedGroup = groups.find((g) => g.id === d.groupId) || null;
  const selectedLabel = selectedGroup ? selectedGroup.name : (isEn ? "Unassigned" : "未分组");
  const exactExists = Boolean(
    trimmedQ && groups.some((g) => g.name.toLowerCase() === trimmedQ.toLowerCase()),
  );
  const allOptions = [
    { id: "", name: isEn ? "Unassigned" : "未分组", system: true },
    ...groups.map((g) => ({ id: g.id, name: g.name, system: false })),
  ];
  return `
    <div class="modal-overlay" data-hpc-modal-backdrop>
      <form class="modal-dialog hpc-add-modal" data-hpc-add-form autocomplete="off">
        <header class="project-dialog-head">
          <h3>${isEn ? "Add Project" : "添加项目"}</h3>
          <button type="button" class="dialog-close-button" data-hpc-close-add-modal>&times;</button>
        </header>
        <div class="hpc-seg-group hpc-seg-full">
          <button type="button" class="hpc-seg-btn ${tab === "new" ? "is-active" : ""}" data-hpc-add-tab="new">${isEn ? "New Project" : "新建项目"}</button>
          <button type="button" class="hpc-seg-btn ${tab === "existing" ? "is-active" : ""}" data-hpc-add-tab="existing">${isEn ? "Existing Project" : "已有项目"}</button>
        </div>

        ${tab === "existing" ? `
          <div class="hpc-field">
            <label>${isEn ? "Path" : "路径"}</label>
            <div class="hpc-input-row">
              <input type="text" data-hpc-add-input="existingPath" value="${escapeHtml(d.existingPath || "")}" placeholder="${isEn ? "/path/to/project" : "选择或输入目录路径"}" required />
              <button type="button" class="button ghost" data-hpc-add-pick-existing>${isEn ? "Browse" : "选目录"}</button>
            </div>
          </div>
        ` : ""}

        <div class="hpc-field">
          <label>${isEn ? "Project Name" : "项目名称"}</label>
          <input type="text" data-hpc-add-input="name" value="${escapeHtml(d.name || "")}" placeholder="${tab === "existing" ? (isEn ? "Auto-filled after selecting path" : "留空将在选择路径后自动填入") : (isEn ? "e.g. Rice_ZS97" : "例如：Rice_ZS97")}" ${tab === "new" ? "required" : ""} />
        </div>

        <div class="hpc-field">
          <label>${isEn ? "Group" : "分库"}</label>
          <div class="hpc-group-combo${comboOpen ? " is-open" : ""}" data-hpc-group-combo>
            <button type="button" class="hpc-combo-trigger" data-hpc-combo-toggle aria-haspopup="listbox" aria-expanded="${comboOpen}">
              <span class="hpc-combo-value">
                ${projectIcon(selectedGroup ? "folder" : "inbox")}
                <span>${escapeHtml(selectedLabel)}</span>
              </span>
              <span class="hpc-combo-caret" aria-hidden="true">▾</span>
            </button>
            ${comboOpen ? `
              <div class="hpc-combo-popover" data-hpc-combo-popover>
                <div class="hpc-combo-search-wrap">
                  ${projectIcon("search", "hpc-combo-search-icon")}
                  <input type="text" class="hpc-combo-search" data-hpc-combo-search value="${escapeHtml(comboQuery)}" placeholder="${isEn ? "Search or type new group name…" : "搜索或输入新分库名…"}" maxlength="80" autocomplete="off" spellcheck="false" />
                </div>
                <div class="hpc-combo-list" role="listbox" data-hpc-combo-list>
                  ${allOptions.map((opt) => {
                    const selected = (d.groupId || "") === opt.id;
                    const visible = !trimmedQ || opt.name.toLowerCase().includes(trimmedQ.toLowerCase());
                    return `
                      <button type="button" role="option" aria-selected="${selected}"
                              class="hpc-combo-option${selected ? " is-selected" : ""}"
                              data-hpc-combo-option="${escapeHtml(opt.id)}"
                              data-hpc-combo-label="${escapeHtml(opt.name)}"
                              ${visible ? "" : "hidden"}>
                        <span class="hpc-combo-check" aria-hidden="true">${selected ? "✓" : ""}</span>
                        ${projectIcon(opt.system ? "inbox" : "folder")}
                        <span>${escapeHtml(opt.name)}</span>
                      </button>
                    `;
                  }).join("")}
                </div>
                <div class="hpc-combo-footer">
                  <button type="button" class="hpc-combo-create" data-hpc-combo-create ${exactExists ? "hidden" : ""}>
                    ${projectIcon("plus")}
                    <span data-hpc-combo-create-label>${trimmedQ
                      ? (isEn ? `Create "${escapeHtml(trimmedQ)}"` : `创建「${escapeHtml(trimmedQ)}」`)
                      : (isEn ? "Type a name above to create a group" : "输入名称新建分库")}</span>
                  </button>
                </div>
              </div>
            ` : ""}
          </div>
        </div>

        <footer class="project-dialog-actions">
          <button type="button" class="button ghost" data-hpc-close-add-modal>${isEn ? "Cancel" : "取消"}</button>
          <button type="submit" class="button project-primary">${tab === "new" ? (isEn ? "Create" : "创建") : (isEn ? "Add" : "加入")}</button>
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
    <section class="page projects-page hpc-projects-page" data-hpc-projects-root>
      ${renderTopUpdateAndEnvBanners(state, isEn)}
      ${projState.error ? `<div class="spp-error">${escapeHtml(projState.error)}</div>` : ""}
      <div class="project-browser hpc-home-browser">
        ${renderSidebarTree(projState, isEn)}
        <div class="hpc-home-main">
          ${selectedProject
            ? renderProjectDetail(selectedProject, state, projState, isEn)
            : `
              <section class="project-empty project-no-selection">
                <span class="project-empty-symbol">${projectIcon("folder")}</span>
                <h4>${isEn ? "No project selected" : "尚未添加项目"}</h4>
                <p class="muted">${isEn ? "Create a new project or add an existing project directory." : "新建项目，或添加服务器上已有的项目目录。"}</p>
                <button type="button" class="button project-primary" data-hpc-open-add-modal>${projectIcon("plus")}<span>${isEn ? "Add Project" : "添加项目"}</span></button>
              </section>
            `}
        </div>
      </div>
      ${renderAddProjectModal(projState, isEn)}
    </section>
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

  // Auto-focus inline inputs when opened
  const comboSearchEl = root.querySelector("[data-hpc-combo-search]");
  if (comboSearchEl) {
    comboSearchEl.focus();
  }
  const sidebarNewGroupInput = root.querySelector("[data-hpc-sidebar-new-group-input]");
  if (sidebarNewGroupInput) {
    sidebarNewGroupInput.focus();
    sidebarNewGroupInput.addEventListener("blur", () => {
      if (!sidebarNewGroupInput.value.trim()) {
        patchProjState(store, { sidebarAddingGroup: false });
      }
    });
  }

  const getCurrentProject = () => {
    const ps = getProjState(store.getState());
    return (ps.projects || []).find((p) => p.id === ps.selectedProjectId) || null;
  };

  const persistPatch = async (projectId, patch) => {
    patchProjState(store, { saving: true, error: "" });
    try {
      const res = await updateHpcProject(projectId, patch);
      const updated = res.project;
      const ps = getProjState(store.getState());
      patchProjState(store, {
        saving: false,
        projects: (ps.projects || []).map((p) => (p.id === updated.id ? updated : p)),
        preview: null,
      });
    } catch (err) {
      patchProjState(store, { saving: false, error: err?.message || String(err) });
    }
  };

  // Drag & drop projects onto group folders
  let draggedProjectId = "";
  root.addEventListener("dragstart", (event) => {
    const item = event.target.closest("[data-hpc-proj-drag]");
    if (!item) return;
    draggedProjectId = item.dataset.hpcProjDrag || "";
    event.dataTransfer?.setData("text/plain", draggedProjectId);
    if (event.dataTransfer) event.dataTransfer.effectAllowed = "move";
  });
  root.addEventListener("dragover", (event) => {
    const zone = event.target.closest("[data-hpc-group-drop]");
    if (!zone || !draggedProjectId) return;
    event.preventDefault();
    if (event.dataTransfer) event.dataTransfer.dropEffect = "move";
    zone.classList.add("is-drop-over");
  });
  root.addEventListener("dragleave", (event) => {
    const zone = event.target.closest("[data-hpc-group-drop]");
    if (zone && !zone.contains(event.relatedTarget)) {
      zone.classList.remove("is-drop-over");
    }
  });
  root.addEventListener("drop", async (event) => {
    const zone = event.target.closest("[data-hpc-group-drop]");
    if (!zone) return;
    event.preventDefault();
    zone.classList.remove("is-drop-over");
    const pid = draggedProjectId || event.dataTransfer?.getData("text/plain") || "";
    draggedProjectId = "";
    const targetGroupId = zone.dataset.hpcGroupDrop ?? "";
    if (!pid) return;
    await persistPatch(pid, { groupId: targetGroupId });
  });

  root.addEventListener("click", async (event) => {
    const state = store.getState();
    const isEn = state.locale === "en";
    const ps = getProjState(state);

    if (event.target.closest("[data-hpc-goto-env]")) {
      const prevJobs = state.hpcJobs || {};
      store.setState({ activeRoute: "jobs", hpcJobs: { ...prevJobs, activeTab: "env" } });
      return;
    }

    if (event.target.closest("[data-hpc-open-scheduler-config]")) {
      if (typeof globalThis.__CGAT_OPEN_SCHEDULER_SETTINGS__ === "function") {
        globalThis.__CGAT_OPEN_SCHEDULER_SETTINGS__();
      } else if (typeof globalThis.__CGAT_OPEN_SCHEDULER_CONFIG__ === "function") {
        globalThis.__CGAT_OPEN_SCHEDULER_CONFIG__();
      } else {
        const prevJobs = state.hpcJobs || {};
        store.setState({ activeRoute: "jobs", hpcJobs: { ...prevJobs, activeTab: "profiles" } });
      }
      return;
    }

    if (event.target.closest("[data-hpc-apply-self-update]")) {
      const ok = await requestAppConfirm(
        isEn ? "Download and apply latest CGAT online? Running cluster jobs stay unaffected." : "确定在线更新 CGAT 到最新版本吗？（正在运行的集群作业不受影响）",
        { locale: state.locale },
      );
      if (!ok) return;
      try {
        const res = await applySelfUpdate({ source: "auto" });
        const prevJobs = state.hpcJobs || { jobs: [] };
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

    const readLiveAddDraft = () => {
      const cur = { ...(ps.addDraft || {}) };
      root.querySelectorAll("[data-hpc-add-input]").forEach((el) => {
        const key = el.dataset.hpcAddInput;
        if (key) cur[key] = el.value;
      });
      return cur;
    };

    if (event.target.closest("[data-hpc-open-add-modal]")) {
      patchProjState(store, {
        addModalOpen: true,
        addModalTab: "new",
        addGroupComboOpen: false,
        addGroupComboQuery: "",
        addDraft: { name: "", groupId: "", existingPath: "" },
        error: "",
      });
      return;
    }

    if (event.target.closest("[data-hpc-close-add-modal]") || event.target.matches("[data-hpc-modal-backdrop]")) {
      patchProjState(store, { addModalOpen: false, addGroupComboOpen: false, addGroupComboQuery: "" });
      return;
    }

    // Close open group combobox popover if user clicks elsewhere inside the modal
    if (
      ps.addGroupComboOpen
      && !event.target.closest("[data-hpc-group-combo]")
      && !event.target.closest("button[type='submit']")
      && !event.target.closest("[data-hpc-add-tab]")
      && !event.target.closest("[data-hpc-add-pick-existing]")
    ) {
      patchProjState(store, { addDraft: readLiveAddDraft(), addGroupComboOpen: false, addGroupComboQuery: "" });
      return;
    }

    const addTab = event.target.closest("[data-hpc-add-tab]");
    if (addTab) {
      patchProjState(store, {
        addModalTab: addTab.dataset.hpcAddTab,
        addGroupComboOpen: false,
        addGroupComboQuery: "",
        addDraft: readLiveAddDraft(),
      });
      return;
    }

    if (event.target.closest("[data-hpc-combo-toggle]")) {
      patchProjState(store, {
        addDraft: readLiveAddDraft(),
        addGroupComboOpen: !ps.addGroupComboOpen,
        addGroupComboQuery: "",
      });
      return;
    }

    const comboOption = event.target.closest("[data-hpc-combo-option]");
    if (comboOption) {
      const draft = readLiveAddDraft();
      patchProjState(store, {
        addDraft: { ...draft, groupId: comboOption.dataset.hpcComboOption ?? "" },
        addGroupComboOpen: false,
        addGroupComboQuery: "",
      });
      return;
    }

    if (event.target.closest("[data-hpc-combo-create]")) {
      const searchEl = root.querySelector("[data-hpc-combo-search]");
      const newGroupName = String(searchEl?.value ?? ps.addGroupComboQuery ?? "").trim();
      if (!newGroupName) {
        searchEl?.focus();
        return;
      }
      const draft = readLiveAddDraft();
      try {
        const res = await saveHpcProjectGroup({ name: newGroupName, parentId: "" });
        const createdGroup = res?.group;
        const nextGroups = createdGroup
          ? [...(ps.groups || []).filter((g) => g.id !== createdGroup.id), createdGroup]
          : (ps.groups || []);
        patchProjState(store, {
          groups: nextGroups,
          addDraft: { ...draft, groupId: createdGroup?.id || draft.groupId || "" },
          addGroupComboOpen: false,
          addGroupComboQuery: "",
          error: "",
        });
      } catch (err) {
        patchProjState(store, { error: err?.message || String(err) });
      }
      return;
    }

    if (event.target.closest("[data-hpc-add-pick-existing]")) {
      const draft = readLiveAddDraft();
      const chosen = await requestServerPathPicker({ mode: "workspace", locale: state.locale });
      if (chosen) {
        const parts = chosen.split("/").filter(Boolean);
        let base = parts[parts.length - 1] || "";
        if (base.toLowerCase() === "cgat-out" && parts.length >= 2) base = parts[parts.length - 2];
        const existingName = String(draft.name || "").trim();
        patchProjState(store, {
          addDraft: {
            ...draft,
            existingPath: chosen,
            name: existingName ? draft.name : base,
          },
        });
      }
      return;
    }

    const toggleGroupBtn = event.target.closest("[data-hpc-group-toggle]");
    if (toggleGroupBtn) {
      const gid = toggleGroupBtn.dataset.hpcGroupToggle ?? "";
      const prevCollapsed = new Set(ps.collapsedGroupIds || []);
      if (prevCollapsed.has(gid)) prevCollapsed.delete(gid);
      else prevCollapsed.add(gid);
      patchProjState(store, { collapsedGroupIds: Array.from(prevCollapsed) });
      return;
    }

    if (event.target.closest("[data-hpc-add-group]")) {
      patchProjState(store, { sidebarAddingGroup: true });
      return;
    }

    const delGroupBtn = event.target.closest("[data-hpc-del-group]");
    if (delGroupBtn) {
      event.stopPropagation();
      const gid = delGroupBtn.dataset.hpcDelGroup;
      const ok = await requestAppConfirm(
        isEn ? "Delete this group? Projects inside move to Unassigned." : "确定删除此分库吗？内部项目会移至未分组，不删除文件。",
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

    if (event.target.closest("[data-hpc-proj-delete]")) {
      const ok = await requestAppConfirm(
        isEn ? `Remove "${project.name}" from library? Disk files remain untouched.` : `从项目库移除「${project.name}」？（不删除磁盘文件）`,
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
      if (chosen) await persistPatch(project.id, { [field]: chosen });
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
      const isReads = field === "hifiReads" || field === "ontReads";
      const chosen = await requestServerPathPicker({
        mode: "file",
        extensions: isReads ? ["fq", "fastq", "fa", "fasta", "gz", "bam"] : ["fa", "fasta", "fna", "gz"],
        locale: state.locale,
      });
      if (chosen) {
        const next = Array.from(new Set([...(project[field] || []), chosen]));
        await persistPatch(project.id, { [field]: next });
      }
      return;
    }

    const addMulti = event.target.closest("[data-hpc-proj-add-multi]");
    if (addMulti) {
      const field = addMulti.dataset.hpcProjAddMulti;
      const input = root.querySelector(`[data-hpc-proj-add-input="${field}"]`);
      const val = input?.value?.trim();
      if (val) {
        const next = Array.from(new Set([...(project[field] || []), val]));
        await persistPatch(project.id, { [field]: next });
      }
      return;
    }

    const rmMulti = event.target.closest("[data-hpc-proj-rm-multi]");
    if (rmMulti) {
      const field = rmMulti.dataset.hpcProjRmMulti;
      const idx = Number(rmMulti.dataset.idx);
      const next = (project[field] || []).filter((_, i) => i !== idx);
      await persistPatch(project.id, { [field]: next });
      return;
    }

    if (event.target.closest("[data-hpc-proj-preview]")) {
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
          isEn ? "Cancel current job and resubmit with updated settings?" : "终止当前作业并按最新配置重新提交？",
          { locale: state.locale },
        );
        if (!ok) return;
      }
      let confirmMove = false;
      if (project.inputStagingMode === "move") {
        confirmMove = await requestAppConfirm(
          isEn ? "Move (mv) will relocate source files into ~/.cgat/projects/<id>/raw_data/. Continue?" : "移动 (mv) 会将原文件移入项目 raw_data/ 目录，确定继续？",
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
        isEn ? "Terminate this project's active job?" : "确定终止该项目的当前作业吗？",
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

  root.addEventListener("keydown", async (event) => {
    const input = event.target;
    if (event.key === "Escape") {
      if (input?.matches?.("[data-hpc-combo-search]") || input?.closest?.("[data-hpc-group-combo]")) {
        event.preventDefault();
        const ps = getProjState(store.getState());
        patchProjState(store, { addGroupComboOpen: false, addGroupComboQuery: "", addDraft: { ...(ps.addDraft || {}) } });
        return;
      }
      if (input?.matches?.("[data-hpc-sidebar-new-group-input]")) {
        event.preventDefault();
        patchProjState(store, { sidebarAddingGroup: false });
        return;
      }
    }
    if (event.key !== "Enter") return;
    if (input?.matches?.("[data-hpc-sidebar-new-group-input]")) {
      event.preventDefault();
      const name = input.value.trim();
      if (!name) {
        patchProjState(store, { sidebarAddingGroup: false });
        return;
      }
      try {
        await saveHpcProjectGroup({ name, parentId: "" });
        patchProjState(store, { sidebarAddingGroup: false });
        await refreshHpcProjectsState(store);
      } catch (err) {
        patchProjState(store, { sidebarAddingGroup: false, error: err?.message || String(err) });
      }
      return;
    }
    if (input?.matches?.("[data-hpc-combo-search]")) {
      event.preventDefault();
      const q = input.value.trim();
      const ps = getProjState(store.getState());
      const groups = ps.groups || [];
      const exact = groups.find((g) => g.name.toLowerCase() === q.toLowerCase());
      if (exact) {
        patchProjState(store, {
          addDraft: { ...(ps.addDraft || {}), groupId: exact.id },
          addGroupComboOpen: false,
          addGroupComboQuery: "",
        });
      } else if (q) {
        root.querySelector("[data-hpc-combo-create]")?.click();
      }
      return;
    }
    if (!input?.matches?.("[data-hpc-proj-add-input]")) return;
    event.preventDefault();
    const project = getCurrentProject();
    if (!project) return;
    const field = input.dataset.hpcProjAddInput;
    const val = input.value.trim();
    if (!val) return;
    const next = Array.from(new Set([...(project[field] || []), val]));
    await persistPatch(project.id, { [field]: next });
  });

  root.addEventListener("input", (event) => {
    const target = event.target;
    if (target.matches("[data-hpc-proj-search]")) {
      const ps = getProjState(store.getState());
      const q = target.value;
      ps.searchQuery = q;
      const needle = q.trim().toLowerCase();
      root.querySelectorAll(".hpc-tree-proj").forEach((el) => {
        const text = `${el.textContent || ""} ${el.querySelector("[title]")?.getAttribute("title") || ""}`.toLowerCase();
        el.hidden = Boolean(needle && !text.includes(needle));
      });
      return;
    }
    if (target.matches("[data-hpc-combo-search]")) {
      const ps = getProjState(store.getState());
      const isEn = store.getState().locale === "en";
      const q = target.value;
      ps.addGroupComboQuery = q;
      const trimmed = q.trim();
      const needle = trimmed.toLowerCase();
      let exactMatch = false;
      root.querySelectorAll("[data-hpc-combo-option]").forEach((opt) => {
        const lbl = String(opt.dataset.hpcComboLabel || "");
        const lower = lbl.toLowerCase();
        opt.hidden = Boolean(needle && !lower.includes(needle));
        if (needle && lower === needle && opt.dataset.hpcComboOption) {
          exactMatch = true;
        }
      });
      const createBtn = root.querySelector("[data-hpc-combo-create]");
      const createLabel = root.querySelector("[data-hpc-combo-create-label]");
      if (createBtn) createBtn.hidden = exactMatch;
      if (createLabel) {
        createLabel.textContent = trimmed
          ? (isEn ? `Create "${trimmed}"` : `创建「${trimmed}」`)
          : (isEn ? "Type a name above to create a group" : "输入名称新建分库");
      }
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
      const key = target.dataset.hpcAddInput;
      ps.addDraft[key] = target.value;
      // If user manually pasted an existing path while project name is still empty, auto-fill name without overwriting typed text.
      if (key === "existingPath") {
        const nameEl = root.querySelector('[data-hpc-add-input="name"]');
        const curName = String(nameEl?.value ?? ps.addDraft.name ?? "").trim();
        const trimmedPath = String(target.value || "").trim();
        if (!curName && trimmedPath) {
          const parts = trimmedPath.split("/").filter(Boolean);
          let base = parts[parts.length - 1] || "";
          if (base.toLowerCase() === "cgat-out" && parts.length >= 2) base = parts[parts.length - 2];
          if (base) {
            ps.addDraft.name = base;
            if (nameEl) nameEl.value = base;
          }
        }
      }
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
        addGroupComboOpen: false,
        addGroupComboQuery: "",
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
