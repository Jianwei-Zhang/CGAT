import test from "node:test";
import assert from "node:assert/strict";

import { isTauriRuntime, isHpcWebRuntime, isNativeDesktopTauri, invokeCommand } from "../backend-api.js";
import { renderHpcJobsPage } from "../../ui/pages/hpc-jobs-page.js";
import { renderHpcProjectsPage } from "../../ui/pages/hpc-projects-page.js";
import { evaluatePreflightGate, renderPreflightGate } from "../../ui/shell/hpc-preflight-gate.js";
import { renderSettingsContent } from "../../ui/shell/app-settings-panel.js";
import { renderSchedulerSettingsPanel } from "../../ui/shell/hpc-scheduler-settings.js";
import { renderManualRefinementCard } from "../../ui/pages/assembly/manual-refinement-card.js";

test("backend-api routes RPC to gpm-web when window.__GPM_WEB_RUNTIME__ is active", async () => {
  const prevWindow = globalThis.window;
  const prevFetch = globalThis.fetch;
  const requests = [];

  try {
    globalThis.window = {
      __GPM_WEB_RUNTIME__: { mode: "hpc-web", version: "2.0.24" },
    };
    globalThis.fetch = async (url, init) => {
      requests.push({ url, init });
      return {
        ok: true,
        status: 200,
        text: async () => JSON.stringify({ workspaceRoot: "/work/demo", projects: [] }),
      };
    };

    assert.equal(isHpcWebRuntime(), true);
    assert.equal(isNativeDesktopTauri(), false);
    assert.equal(isTauriRuntime(), true);

    const res = await invokeCommand("open_workspace", { workspaceRoot: "/work/demo" });
    assert.equal(res.workspaceRoot, "/work/demo");
    assert.equal(requests.length, 1);
    assert.equal(requests[0].url, "/api/rpc/open_workspace");
    assert.equal(requests[0].init.method, "POST");
    assert.deepEqual(JSON.parse(requests[0].init.body), { workspaceRoot: "/work/demo" });
  } finally {
    globalThis.window = prevWindow;
    globalThis.fetch = prevFetch;
  }
});

test("backend-api preserves desktop Tauri mode when __TAURI__ is present", () => {
  const prevWindow = globalThis.window;
  try {
    globalThis.window = { __TAURI__: { core: { invoke: async () => ({}) } } };
    assert.equal(isHpcWebRuntime(), false);
    assert.equal(isNativeDesktopTauri(), true);
    assert.equal(isTauriRuntime(), true);
  } finally {
    globalThis.window = prevWindow;
  }
});

test("hpc-jobs-page renders detected scheduler, custom profile editor, and job logs", () => {
  const html = renderHpcJobsPage({
    locale: "zh",
    hpcJobs: {
      loaded: true,
      loading: false,
      error: "",
      environment: {
        hostname: "cli-ARM-01",
        arch: "aarch64",
        cpuCount: 64,
        isClusterEnvironment: true,
        defaultScheduler: "donau",
        detectedSchedulers: [{ kind: "donau", submitBin: "/opt/batch/cli/bin/dsub", queues: ["arm", "x86"] }],
      },
      profiles: [
        {
          id: "auto-donau",
          name: "180 Donau 默认",
          kind: "donau",
          isDefault: true,
          queue: "x86",
          cpus: 32,
          memoryGb: 128,
          walltime: "24:00:00",
          condaEnv: "cgat-server",
        },
      ],
      editingProfile: {
        id: "custom-1",
        name: "自定义校内调度器",
        kind: "custom",
        isDefault: false,
        queue: "bio",
        cpus: 16,
        memoryGb: 64,
        walltime: "12:00:00",
      },
      jobs: [
        {
          id: "probe-1",
          kind: "dry_run_probe",
          title: "调度器连通性探针",
          state: "succeeded",
          schedulerKind: "donau",
          profileName: "180 Donau 默认",
          externalJobId: "99812",
          stageSummary: "执行完成",
        },
      ],
      statusFilter: "all",
      selectedJobId: "probe-1",
      logStream: "stdout",
      logChunk: { jobId: "probe-1", stream: "stdout", content: "scheduler_profile_ok=true" },
    },
  });

  assert.match(html, /cli-ARM-01/);
  assert.match(html, /DONAU/);
  assert.match(html, /登录节点重计算保护已启用/);
  assert.match(html, /customSubmitCmd/);
  assert.match(html, /scheduler_profile_ok=true/);
  assert.match(html, /data-hpc-open-progress="probe-1"/);
  assert.match(html, /data-hpc-report-link/);
  assert.match(html, /\/api\/jobs\/probe-1\/report/);
});

test("hpc-jobs-page renders raw-data pipeline wizard and environment/VCS manager tabs", () => {
  const pipeHtml = renderHpcJobsPage({
    locale: "zh",
    hpcJobs: {
      loaded: true,
      activeTab: "pipeline",
      profiles: [{ id: "p1", name: "180-x86", kind: "donau", cpus: 32, memoryGb: 128, isDefault: true }],
      pipelineDraft: {
        projectName: "wheat_cs",
        entryMode: "denovo",
        referenceFasta: "/data/ref.fa",
        assemblies: ["/data/asm1.fa"],
        hifiReads: ["/data/hifi.fq.gz"],
        ontReads: [],
        gapTools: ["degap", "quartet"],
        telomereTools: "all",
        inputStagingMode: "symlink",
      },
      jobs: [],
    },
  });
  assert.match(pipeHtml, /参考基因组 FASTA/);
  assert.match(pipeHtml, /\/data\/asm1\.fa/);
  assert.match(pipeHtml, /\/data\/hifi\.fq\.gz/);
  assert.match(pipeHtml, /软链接 \(ln -s，原路径不动/);
  assert.match(pipeHtml, /~\/\.cgat\/raw_data/);

  const envHtml = renderHpcJobsPage({
    locale: "zh",
    hpcJobs: {
      loaded: true,
      activeTab: "environment",
      environment: { arch: "aarch64" },
      managedEnv: {
        envName: "cgat-server",
        hasCondaManager: true,
        installed: true,
        preferredManager: "mamba",
        activationCommand: "eval \"$(mamba shell hook --shell bash)\" && mamba activate 'cgat-server'",
        serverRoot: "/work/GPM2.0/server",
        envManagers: [{ name: "mamba", path: "/opt/mamba/bin/mamba", version: "mamba 1.5" }],
        vcsTools: [{ name: "git", path: "/usr/bin/git", version: "git version 2.43" }],
        gitStatus: { isGitRepo: true, branch: "feat/gpm-hpc-web", commitShort: "b9e9d472", dirty: false },
      },
      jobs: [],
    },
  });
  assert.match(envHtml, /第一步：检查环境管理工具/);
  assert.match(envHtml, /第二步：借助环境管理工具安装 \/ 同步最新 cgat-server 运行环境/);
  assert.match(envHtml, /mamba activate/);
  assert.match(envHtml, /git pull --ff-only/);
  assert.match(envHtml, /install\.sh --check/);
  assert.match(envHtml, /riceome\.hzau\.edu\.cn\/cgat\/downloads\/install-gpm-web\.sh/);
  assert.match(envHtml, /GPM_Web_2\.0\.24_linux-aarch64\.tar\.gz/);

  // Step 1 missing: no micromamba/mamba/conda -> shows install micromamba button, Step 2 gated
  const noMgrHtml = renderHpcJobsPage({
    locale: "zh",
    hpcJobs: {
      loaded: true,
      activeTab: "environment",
      environment: { arch: "x86_64" },
      managedEnv: {
        envName: "cgat-server",
        hasCondaManager: false,
        installed: false,
        preferredManager: null,
        micromambaInstallDir: "/home/u/.cgat/bin",
        envManagers: [{ name: "module (EnvModules)", path: "/usr/share/Modules" }],
        vcsTools: [],
        gitStatus: { isGitRepo: false },
      },
      jobs: [],
    },
  });
  assert.match(noMgrHtml, /data-hpc-env-action="install_micromamba"/);
  assert.match(noMgrHtml, /一键下载并安装 micromamba/);
  assert.match(noMgrHtml, /等待第一步完成/);
  assert.doesNotMatch(noMgrHtml, /data-hpc-env-action="install"/);

  // Step 1 ready (micromamba installed), Step 2 not yet installed -> unlocks Step 2 button
  const step2ReadyHtml = renderHpcJobsPage({
    locale: "zh",
    hpcJobs: {
      loaded: true,
      activeTab: "environment",
      environment: { arch: "x86_64" },
      managedEnv: {
        envName: "cgat-server",
        hasCondaManager: true,
        installed: false,
        preferredManager: "micromamba",
        envManagers: [{ name: "micromamba", path: "/home/u/.cgat/bin/micromamba", version: "2.0.2" }],
        vcsTools: [],
        gitStatus: { isGitRepo: false },
      },
      jobs: [],
    },
  });
  assert.doesNotMatch(step2ReadyHtml, /data-hpc-env-action="install_micromamba"/);
  assert.match(step2ReadyHtml, /data-hpc-env-action="install"/);
  assert.match(step2ReadyHtml, /使用 micromamba 一键安装 cgat-server 环境/);

  // Standalone Linux server (no scheduler) + Manual external tracking job box
  const standaloneHtml = renderHpcJobsPage({
    locale: "zh",
    hpcJobs: {
      loaded: true,
      activeTab: "jobs",
      environment: {
        hostname: "lab-workstation",
        arch: "x86_64",
        cpuCount: 64,
        isClusterEnvironment: false,
        suspectedLoginNode: false,
        defaultScheduler: "local",
        detectedSchedulers: [{ kind: "local", label: "本机排队执行 (Local)" }],
      },
      profiles: [{ id: "auto-local", name: "自动识别默认 (本机排队执行)", kind: "local", isDefault: true, cpus: 32, memoryGb: 0 }],
      jobs: [{
        id: "m1",
        kind: "server_pipeline",
        title: "External Job",
        state: "queued",
        schedulerKind: "manual",
        profileName: "仅生成脚本 · 外部提交追踪 (Manual)",
        externalJobId: "manual-external",
        scriptPath: "/home/u/.cgat/jobs/m1/run_job.sh",
      }],
      selectedJobId: "m1",
    },
  });
  assert.match(standaloneHtml, /独立 Linux 服务器模式/);
  assert.match(standaloneHtml, /\/home\/u\/\.cgat\/jobs\/m1\/run_job\.sh/);

  // Outdated / mismatched environment triggers pre-flight update banner on ANY tab + Step 2 update button
  const outdatedHtml = renderHpcJobsPage({
    locale: "zh",
    hpcJobs: {
      loaded: true,
      activeTab: "pipeline",
      environment: { hostname: "mn02", arch: "x86_64", cpuCount: 32, isClusterEnvironment: true, defaultScheduler: "lsf" },
      managedEnv: {
        envName: "cgat-server",
        hasCondaManager: true,
        installed: true,
        syncStatus: "outdated",
        needsUpdate: true,
        preferredManager: "micromamba",
        envManagers: [{ name: "micromamba", path: "/home/u/bin/micromamba", version: "2.0.2" }],
        drift: {
          syncStatus: "outdated",
          needsUpdate: true,
          installedSpecSha256: "deadbeef11112222",
          expectedSpecSha256: "a1b2c3d499998888",
          missingCommands: ["hifiasm"],
          reasons: ["已有环境依赖规格已过期（已装指纹 deadbeef ≠ 最新要求 a1b2c3d4），需要增量更新环境。"],
        },
      },
      jobs: [],
    },
  });
  assert.match(outdatedHtml, /data-hpc-preflight-env="needs_update"/);
  assert.match(outdatedHtml, /data-hpc-env-action="update_env"/);
  assert.match(outdatedHtml, /指纹 deadbeef → a1b2c3d4/);
  assert.match(outdatedHtml, /hifiasm/);
});

test("hpc-projects-page renders unified Add Project, plant/animal groups, Mode A/B/C raw data, single-job lock, and self-update push banner", () => {
  const html = renderHpcProjectsPage({
    locale: "zh",
    hpcSelfUpdate: {
      currentVersion: "2.0.24",
      latestVersion: "2.0.25",
      hasUpdate: true,
      source: "139-mirror",
      notes: "Bugfixes",
    },
    hpcJobs: {
      profiles: [{ id: "auto-donau", name: "Donau Default", kind: "donau", isDefault: true, cpus: 16 }],
    },
    hpcProjects: {
      loaded: true,
      groups: [
        { id: "plant", name: "植物组", parentId: "" },
        { id: "animal", name: "动物组", parentId: "" },
      ],
      projects: [
        {
          id: "rice-1",
          name: "Rice_ZS97",
          groupId: "plant",
          origin: "new",
          mode: "A",
          projectDir: "/home/u/.cgat/projects/rice-1",
          rawDataDir: "/home/u/.cgat/projects/rice-1/raw_data",
          runDir: "/home/u/.cgat/projects/rice-1/run",
          inputStagingMode: "symlink",
          referenceFasta: "/data/ref.fa",
          backboneFasta: "",
          denovoAssemblies: ["/data/asm1.fa"],
          hifiReads: ["/data/hifi.fq.gz"],
          ontReads: [],
          jobConfig: { gapTools: ["degap"], telomereTools: ["degap"] },
        },
      ],
      activeJobByProjectId: {
        "rice-1": { id: "srv-abc123", state: "running" },
      },
      latestJobByProjectId: {},
      workspaceReadyByProjectId: {},
      selectedProjectId: "rice-1",
    },
  });
  assert.match(html, /添加项目/);
  assert.match(html, /植物组/);
  assert.match(html, /动物组/);
  assert.match(html, /draggable="true"/);
  assert.match(html, /模式 A/);
  assert.match(html, /模式 B/);
  assert.match(html, /模式 C/);
  assert.match(html, /data-hpc-jc-gap="degap"/);
  assert.match(html, /data-hpc-jc-tel="degap"/);
  assert.match(html, /终止并重新提交/);
  assert.match(html, /发现新版本 CGAT 2\.0\.25/);

  // Empty library shows only ONE Add Project button (in the right pane, not sidebar)
  // and simplified Add Project modal uses single-row searchable/creatable Group Combobox.
  const emptyModalHtml = renderHpcProjectsPage({
    locale: "zh",
    hpcProjects: {
      loaded: true,
      groups: [{ id: "plant", name: "植物组", parentId: "" }],
      projects: [],
      addModalOpen: true,
      addModalTab: "existing",
      addGroupComboOpen: true,
      addGroupComboQuery: "真菌组",
      addDraft: { name: "", groupId: "", existingPath: "" },
    },
  });
  assert.equal((emptyModalHtml.match(/data-hpc-open-add-modal/g) || []).length, 1);
  assert.match(emptyModalHtml, /data-hpc-combo-toggle/);
  assert.match(emptyModalHtml, /data-hpc-combo-search/);
  assert.match(emptyModalHtml, /创建「真菌组」/);
  assert.match(emptyModalHtml, /data-hpc-add-pick-existing/);
  assert.doesNotMatch(emptyModalHtml, /data-hpc-add-pick-archive/);
  assert.doesNotMatch(emptyModalHtml, /\/ cgat-out/);
  assert.doesNotMatch(emptyModalHtml, /分析模式/);
  assert.doesNotMatch(emptyModalHtml, /入库方式/);
});

test("hpc-preflight-gate spins while checking, requires spec alignment, and shows single action button", () => {
  // 0) Checking state renders spinners on every row
  const checkingEval = evaluatePreflightGate(null, null, "2.0.24", { envChecked: false, toolChecked: false });
  assert.equal(checkingEval.checkingAny, true);
  assert.equal(checkingEval.allReady, false);
  const checkingHtml = renderPreflightGate({ dismissed: false, evaluation: checkingEval }, "zh");
  assert.match(checkingHtml, /hpc-gate-spinner/);

  // 1) All ready & spec aligned -> allReady=true, dismissed renders empty
  const readyEval = evaluatePreflightGate(
    {
      hasCondaManager: true,
      preferredManager: "micromamba",
      envManagers: [{ name: "micromamba", version: "2.10.0" }],
      installed: true,
      syncStatus: "up_to_date",
      needsUpdate: false,
      drift: {
        expectedSpecSha256: "d823f50b12345678",
        installedSpecSha256: "d823f50b12345678",
        missingCommands: [],
      },
    },
    { currentVersion: "2.0.24", latestVersion: "2.0.24", hasUpdate: false },
    "2.0.24",
  );
  assert.equal(readyEval.allReady, true);
  assert.equal(renderPreflightGate({ dismissed: true, evaluation: readyEval }, "zh"), "");

  // 2) Missing micromamba & cgat-server -> single bottom-right Install button
  const missingEval = evaluatePreflightGate(
    { hasCondaManager: false, installed: false, syncStatus: "missing", needsUpdate: false },
    { currentVersion: "2.0.24", latestVersion: "2.0.24", hasUpdate: false },
    "2.0.24",
  );
  assert.equal(missingEval.allReady, false);
  assert.equal(missingEval.actionMode, "install");
  const missingHtml = renderPreflightGate({ dismissed: false, evaluation: missingEval }, "zh");
  assert.match(missingHtml, /data-hpc-gate-action="install"/);

  // 3) Spec SHA mismatch -> flagged as outdated with single Update button
  const driftEval = evaluatePreflightGate(
    {
      hasCondaManager: true,
      preferredManager: "micromamba",
      installed: true,
      syncStatus: "outdated",
      needsUpdate: true,
      drift: {
        expectedSpecSha256: "a1b2c3d499999999",
        installedSpecSha256: "deadbeef11111111",
        missingCommands: [],
      },
    },
    { currentVersion: "2.0.24", latestVersion: "2.0.24", hasUpdate: false },
    "2.0.24",
  );
  assert.equal(driftEval.allReady, false);
  assert.equal(driftEval.actionMode, "update");
  const driftHtml = renderPreflightGate({ dismissed: false, evaluation: driftEval }, "zh");
  assert.match(driftHtml, /data-hpc-gate-action="update"/);
  assert.match(driftHtml, /deadbeef → a1b2c3d4/);

  // 4) Failure state shows error diagnostics panel + copy + GitHub Issue link
  const failHtml = renderPreflightGate(
    {
      dismissed: false,
      evaluation: missingEval,
      failureInfo: {
        step: "install_cgat_server",
        summary: "cgat-server 环境安装失败（状态：failed）",
        logText: "libmamba Could not solve for environment specs",
        runtimeVersion: "2.0.24",
        arch: "x86_64",
        hostname: "mn02",
      },
    },
    "zh",
  );
  assert.match(failHtml, /data-hpc-gate-failure-panel/);
  assert.match(failHtml, /data-hpc-gate-copy-error/);
  assert.match(failHtml, /https:\/\/github\.com\/Jianwei-Zhang\/CGAT\/issues\/new\?/);
  assert.match(failHtml, /libmamba Could not solve/);

  // 5) Row 4: detected cluster scheduler auto-passes with edit trigger
  const okEnv = {
    hasCondaManager: true,
    preferredManager: "micromamba",
    envManagers: [{ name: "micromamba", version: "2.10.0" }],
    installed: true,
    syncStatus: "up_to_date",
    needsUpdate: false,
    drift: { expectedSpecSha256: "93417bd1", installedSpecSha256: "93417bd1", missingCommands: [] },
  };
  const okTool = { currentVersion: "2.0.24", latestVersion: "2.0.24", hasUpdate: false };
  const lsfEval = evaluatePreflightGate(okEnv, okTool, "2.0.24", {
    envChecked: true,
    toolChecked: true,
    schedulerChecked: true,
    schedulerInfo: {
      configured: true,
      environment: {
        defaultScheduler: "lsf",
        detectedSchedulers: [{ kind: "lsf", queues: ["normal", "high"] }],
      },
      defaultProfile: { id: "auto-lsf", kind: "lsf", queue: "normal", cpus: 16, isDefault: true },
    },
  });
  assert.equal(lsfEval.allReady, true);
  assert.equal(lsfEval.rows.length, 4);
  const lsfHtml = renderPreflightGate({ dismissed: false, evaluation: lsfEval }, "zh");
  assert.match(lsfHtml, /已识别 IBM LSF \(bsub\) · 队列 normal/);
  assert.match(lsfHtml, /data-hpc-gate-edit-scheduler/);

  // 6) Row 4: unrecognized standalone host prompts once with Leave Empty + Configure actions
  const unconfEval = evaluatePreflightGate(okEnv, okTool, "2.0.24", {
    envChecked: true,
    toolChecked: true,
    schedulerChecked: true,
    schedulerInfo: {
      configured: false,
      environment: { defaultScheduler: "local", detectedSchedulers: [] },
      defaultProfile: { id: "auto-local", kind: "local", isDefault: true },
    },
  });
  assert.equal(unconfEval.allReady, false);
  assert.equal(unconfEval.actionMode, "configure_scheduler");
  const unconfHtml = renderPreflightGate({ dismissed: false, evaluation: unconfEval }, "zh");
  assert.match(unconfHtml, /data-hpc-gate-scheduler-skip/);
  assert.match(unconfHtml, /仅服务于后续作业提交/);

  // 7) Row 4: left empty (manual) counts as confirmed so user enters cleanly
  const manualEval = evaluatePreflightGate(okEnv, okTool, "2.0.24", {
    envChecked: true,
    toolChecked: true,
    schedulerChecked: true,
    schedulerInfo: {
      configured: true,
      environment: { defaultScheduler: "local", detectedSchedulers: [] },
      defaultProfile: { id: "manual-external", kind: "manual", isDefault: true },
    },
  });
  assert.equal(manualEval.allReady, true);
  const manualHtml = renderPreflightGate({ dismissed: false, evaluation: manualEval }, "zh");
  assert.match(manualHtml, /已留空（提交作业时需手动填写命令）/);

  // 8) Inline scheduler editor view renders all 4 modes and manual note
  const editorHtml = renderPreflightGate(
    {
      dismissed: false,
      schedulerEditorOpen: true,
      schedulerInfo: {
        environment: { defaultScheduler: "lsf", detectedSchedulers: [{ kind: "lsf", queues: ["normal", "high"] }] },
        defaultProfile: { id: "auto-lsf", kind: "lsf", queue: "normal" },
      },
      schedulerDraft: { mode: "manual", clusterKind: "lsf", queue: "normal", cpus: 16 },
    },
    "zh",
  );
  assert.match(editorHtml, /data-hpc-gate-scheduler-editor/);
  assert.match(editorHtml, /data-hpc-gate-sched-mode="cluster"/);
  assert.match(editorHtml, /data-hpc-gate-sched-mode="local"/);
  assert.match(editorHtml, /data-hpc-gate-sched-mode="custom"/);
  assert.match(editorHtml, /data-hpc-gate-sched-mode="manual"/);
  assert.match(editorHtml, /后续提交作业时需要您手动写下提交命令/);
});

test("manual-refinement-card renders direct HPC cluster submit button only in hpc-web mode", () => {
  const prevWindow = globalThis.window;
  const sampleArgs = {
    locale: "zh",
    chrName: "chr1A",
    manualRefinement: {
      panelOpen: true,
      loci: [
        {
          locusKey: "chr1A::gap::g1",
          chr: "chr1A",
          kind: "gap",
          segmentId: "g1",
          label: "Gap 1",
          tools: ["degap"],
        },
      ],
    },
  };
  const helpers = { escapeAttr: (s) => String(s ?? ""), escapeHtml: (s) => String(s ?? "") };
  try {
    globalThis.window = { __GPM_WEB_RUNTIME__: { mode: "hpc-web", version: "2.0.24" } };
    const webHtml = renderManualRefinementCard(sampleArgs, helpers);
    assert.match(webHtml, /data-manual-ref-submit-cluster="current-chr"/);
    assert.match(webHtml, /直接提交精修/);

    globalThis.window = { __TAURI__: { core: { invoke: async () => ({}) } } };
    const desktopHtml = renderManualRefinementCard(sampleArgs, helpers);
    assert.doesNotMatch(desktopHtml, /data-manual-ref-submit-cluster/);
  } finally {
    globalThis.window = prevWindow;
  }
});

test("app-settings exposes Job Scheduler tab only in hpc-web mode with cluster, local, custom, and empty modes", () => {
  // Desktop mode must NOT expose scheduler tab
  const desktopSettings = renderSettingsContent("zh", undefined, "general", { hpcWeb: false });
  assert.doesNotMatch(desktopSettings, /data-settings-tab="scheduler"/);
  assert.doesNotMatch(desktopSettings, /id="settings-panel-scheduler"/);

  // HPC Web mode exposes scheduler tab with full profile & custom controls
  const webSettings = renderSettingsContent("zh", undefined, "scheduler", {
    hpcWeb: true,
    schedulerState: {
      environment: {
        hostname: "mn02",
        arch: "x86_64",
        defaultScheduler: "lsf",
        detectedSchedulers: [{ kind: "lsf", queues: ["normal", "high"] }],
      },
      profiles: [
        { id: "auto-lsf", name: "IBM LSF · normal", kind: "lsf", queue: "normal", cpus: 16, isDefault: true },
        { id: "custom-gpu", name: "GPU 自定义", kind: "custom", isDefault: false, custom: { submitCmd: "sbatch {{script}}" } },
      ],
      selectedId: "auto-lsf",
    },
  });
  assert.match(webSettings, /data-settings-tab="scheduler"[^>]*aria-selected="true"/);
  assert.match(webSettings, /id="settings-panel-scheduler"/);
  assert.match(webSettings, /IBM LSF \(bsub\)/);
  assert.match(webSettings, /data-settings-sched-new/);
  assert.match(webSettings, /data-settings-sched-pick-queue="normal"/);
  assert.match(webSettings, /data-settings-sched-mode="custom"/);
  assert.match(webSettings, /data-settings-sched-mode="manual"/);

  // Custom & manual modes render expected inputs/notices
  const customPanel = renderSchedulerSettingsPanel("zh", {
    environment: { hostname: "srv1", arch: "x86_64", detectedSchedulers: [] },
    profiles: [],
    draft: { mode: "custom", submitCmd: "my_sub {{script}}", isNew: true, isDefault: true, cpus: 8, memoryGb: 0 },
  });
  assert.match(customPanel, /data-settings-sched-field="submitCmd"/);
  assert.match(customPanel, /my_sub \{\{script\}\}/);

  const emptyPanel = renderSchedulerSettingsPanel("zh", {
    environment: { hostname: "srv1", arch: "x86_64", detectedSchedulers: [] },
    profiles: [],
    draft: { mode: "manual", isNew: false, isDefault: true, cpus: 16, memoryGb: 0 },
  });
  assert.match(emptyPanel, /暂不配置调度系统（留空）/);
  assert.match(emptyPanel, /手动写下提交命令/);
});
