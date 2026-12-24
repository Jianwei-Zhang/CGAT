import { renderProjectPreviewCard } from "../project-preview-page.js";
import { projectPreviewDisplayCards, layoutProjectPreviewCard } from "../project-preview-layout.js";
import { getMessages } from "../../i18n/index.js";
import { previewMutationStamp, beginPreviewContentOperation, finishPreviewContentOperation } from "../../../services/preview-content-events.js";
import { currentProjectExportJob } from "../../../services/project-export-jobs.js";
import test from "node:test";
import assert from "node:assert/strict";

import { buildProjectPreviewModel, previewProjectKey } from "../project-preview-state.js";
import { buildProjectPreviewSvgSnapshot } from "../project-preview-image-export.js";
import { PREVIEW_MODEL_VERSION, previewLocalSignatures, previewOverrideSignature } from "../project-preview-cache.js";
import { FLOATING_MENU_CLOSE_DELAY_MS } from "../floating-menu-runtime.js";
import { __test, bindProjectExportPage, renderProjectExportPage, renderProjectPathOverview, bindProjectPathOverview, releaseProjectPathOverview } from "../project-export-page.js";
import { readStylesheetTree } from "../../../styles/__tests__/style-test-support.mjs";

const componentsCss = readStylesheetTree(new URL("../../../styles/components.css", import.meta.url));

function overviewSources({ items = [], ...counts } = {}, ctgs = [], primaryCtgIds = [], phasedChrTracksByChr = {}) {
  return { ...counts, chromosomes: items, ctgs, primaryCtgIds, phasedChrTracksByChr };
}

function loadedPreviewState(state) {
  const finalPathByChr = __test.getProjectExportFinalPathByChr(state);
  const chromosomes = [...new Set([
    ...(state.projectExport?.chromosomes?.length ? state.projectExport.chromosomes : state.assembly?.chromosomes || []).map(chr => chr.chrName),
    ...Object.keys(finalPathByChr),
  ])].filter(name => !Object.values(state.projectExport?.phasedChrTracksByChr || {}).flat().some(track => track.label === name))
    .map(chrName => ({ chrName }));
  const cards = buildProjectPreviewModel({ chromosomes, finalPathByChr, phasedChrTracksByChr: state.projectExport?.phasedChrTracksByChr,
    datasets: state.initializer?.datasets, project: state.initializer?.existingProjects?.[0] });
  const mutationStamp = previewMutationStamp({ workspaceRoot: state.session.workspacePath, projectId: state.session.projectId });
  return { ...state,
    projectPreview: { key: previewProjectKey(state), loaded: true, cards, modelVersion: PREVIEW_MODEL_VERSION,
      savedPathSignatures: {}, localSignature: previewOverrideSignature(previewLocalSignatures(state), {}), mutationStamp },
    projectExport: { ...state.projectExport, loaded: true, workspacePath: state.session.workspacePath, mutationStamp },
  };
}
function renderLoadedPathOverview(state) {
  const value = loadedPreviewState(state);
  // Render viewport-mounted bodies directly for markup assertions.
  return projectPreviewDisplayCards(value.projectPreview.cards).map(card => renderProjectPreviewCard(card, getMessages(value, "projectPreview"), true, false)).join("");
}

function createState(overrides = {}) {
  const value = {
    locale: "zh",
    session: {
      workspacePath: "/tmp/ws",
      projectId: 7,
      projectName: "p1",
    },
    initializer: {
      datasets: [{ datasetId: 1, name: "hifiasm", fastaAvailable: true }],
      existingProjects: [
        {
          projectId: 7,
          projectName: "p1",
          primaryDatasetId: 1,
          supportDatasetIds: [],
        },
      ],
    },
    assembly: {
      finalPathTrackView: {},
    },
    projectExport: {
      loaded: true,
      workspacePath: "/tmp/ws",
      loading: false,
      projectId: 7,
      chromosomes: [{ chrName: "Chr01" }],
      unplacedCtgCount: 0,
      unplacedBp: 0,
      primaryCtgsByChr: {
        Chr01: [
          {
            assemblyCtgId: 1,
            name: "ptg1",
            datasetName: "hifiasm",
            originId: "ptg1",
            totalLength: 1000,
          },
        ],
      },
      finalPathByChr: {
        Chr01: {
          mode: "segments",
          chrName: "Chr01",
          segments: [
            {
              segmentId: "seg-1",
              type: "ctg",
              sourceKind: "assembly_ctg",
              assemblyCtgId: 1,
              datasetName: "hifiasm",
              ctgName: "ptg1",
              overallLen: 1000,
              start: 1,
              end: 1000,
            },
          ],
        },
      },
      job: null,
    },
    ...overrides,
  };  if (value.projectExport) value.projectExport = {
    loaded: true, workspacePath: value.session.workspacePath,
    mutationStamp: previewMutationStamp({ workspaceRoot: value.session.workspacePath, projectId: value.session.projectId }),
    ...value.projectExport,
  };
  return value;
}

test("project export page renders assignment bars before placed statistics with a final-path style export menu", () => {
  const html = renderProjectExportPage(createState());

  assert.doesNotMatch(html, /<h[1-6][^>]*>概览</);
  assert.doesNotMatch(html, /project-export-identity/);
  assert.match(html, /<h3>装配统计<\/h3>/);
  assert.doesNotMatch(html, /data-preview-download|data-project-export-action="png"/);
  assert.doesNotMatch(html, /project-preview-heading|project-preview-subtitle|project-preview-legend/);
  assert.doesNotMatch(html, /card project-export-card/);
  assert.doesNotMatch(html, /data-project-export-refresh/);
  assert.match(html, /class="button ghost tiny final-path-export-toggle"[\s\S]*data-project-export-toggle="true"\s+aria-label="导出"[^>]*><svg[\s\S]*?<\/svg><span>导出<\/span><\/button>/);
  assert.match(html, /class="final-path-export-menu is-hidden" data-project-export-menu/);
  assert.match(html, /data-preview-format="png"/);
  assert.match(html, /data-project-export-action="tsv"/);
  assert.doesNotMatch(html, /data-project-export-action="log"/);
  assert.match(html, /data-project-export-action="fasta"/);
  assert.match(html, /data-project-export-action="all"/);
  assert.doesNotMatch(html, /导出图|导出表|导出日志|导出序列|一键导出|导出全部精修任务/);
  assert.doesNotMatch(html, /final path chr/i);
  assert.doesNotMatch(html, /project-export-summary-line/);
  assert.ok(html.indexOf(">主数据集分配统计<") < html.indexOf(">已放置统计<"));
  assert.match(html, />已放置统计</);
  assert.match(html, /已使用主组装 Contig 数量/);
  assert.match(html, /final-path-log-ratio-segment is-appended/);
  assert.match(html, /1\/1/);
  assert.match(html, /主数据集分配统计/);
  assert.match(html, />数目</);
  assert.match(html, />长度</);
  assert.equal((html.match(/class="project-export-assignment-bar"/g) || []).length, 2);
  assert.match(html, /project-export-assignment-segment is-placed/);
  assert.match(html, /project-export-assignment-segment is-unassigned/);
  assert.match(html, />已放置</);
  assert.match(html, /未分配/);
  assert.doesNotMatch(html, /project-export-assignment-value-part is-/);
  assert.match(html, /实际追加/);
  assert.match(html, /主图已隐藏/);
  assert.match(html, /<div class="project-export-used-metrics">[\s\S]*class="project-export-used-row"[\s\S]*class="project-export-used-row"/);
  assert.doesNotMatch(html, /class="project-export-final-path-list"/);
  assert.match(html, /data-overview-preview[\s\S]*project-preview-page/);
  const pathHtml = renderLoadedPathOverview(createState());
  assert.doesNotMatch(pathHtml, /project-export-final-path-list/);
  assert.match(pathHtml, /data-preview-chr="Chr01"/);
  assert.match(pathHtml, /data-preview-expanded="false"/);
  assert.equal((pathHtml.match(/data-final-path-name="Chr01"/g) || []).length, 1);
  assert.match(pathHtml, /data-final-path-kind="ctg"/);
  assert.match(pathHtml, /data-preview-open/);
  assert.ok(pathHtml.indexOf("project-preview-paths") < pathHtml.indexOf("project-preview-details"));
  assert.doesNotMatch(pathHtml, /project-preview-axis|来源组合|Source composition/);
});

for (const [locale, names] of Object.entries({
  en: ["Layout", "Sequence", "Path Details", "Pseudomolecule Preview", "All Assembly Outputs", "Refinement Tasks"],
  zh: ["组装结构", "组装序列", "路径明细", "假分子预览图", "全部组装结果", "精修任务"],
})) test(`Home export groups named outputs, a side menu, batch and refinement (${locale})`, () => {
  const html = renderProjectExportPage(createState({ locale })).split("data-project-export-menu>")[1].split("</header>")[0];
  const keys = ["agp", "fasta", "tsv", "preview", "all", "refinement-all"];
  assert.deepEqual([...html.matchAll(/data-project-export-action="([^"]+)"|data-context-submenu-trigger|role="separator"/g)]
    .map(m => m[1] || (m[0] === "data-context-submenu-trigger" ? "preview" : "|")), [...keys.slice(0, 4), "|", "all", "|", "refinement-all"]);
  assert.deepEqual([...html.matchAll(/<span>([^<]+)<\/span>/g)].map(m => m[1]), names);
  assert.deepEqual([...html.matchAll(/class="project-export-extension">([^<]+)/g)].map(m => m[1]), [".agp + .components.fa", ".fasta", ".tsv", ".zip"]);
  assert.match(html, /data-context-submenu-trigger aria-haspopup="menu" aria-expanded="false"/);
  assert.match(html, /class="context-menu-submenu" data-context-submenu role="menu"/);
  assert.deepEqual([...html.matchAll(/data-preview-format="([^"]+)"/g)].map(m => m[1]), ["svg", "png", "pdf"]);
  assert.doesNotMatch(html, /<details|<summary/);
  const plan = __test.planProjectExportSteps({ kind: "all", baseName: "test", targetPath: "/out" });
  for (const [index, name] of [names[3], names[2], names[1], names[0]].entries()) {
    const job = { open: true, status: "running", steps: plan, currentStep: plan[index].kind, kind: "all" };
    const progress = renderProjectExportPage(createState({ locale, projectExport: { ...createState().projectExport, job } }));
    assert.ok(progress.includes(` · ${name}</p>`));
  }
});

test("Export opens on AGP and resets the image submenu when leaving the export root", async () => {
  const originalSetTimeout = globalThis.setTimeout;
  const originalClearTimeout = globalThis.clearTimeout;
  const timers = new Map();
  let nextTimerId = 1;
  globalThis.setTimeout = (callback, delayMs) => {
    assert.equal(delayMs, FLOATING_MENU_CLOSE_DELAY_MS);
    const timerId = nextTimerId;
    nextTimerId += 1;
    timers.set(timerId, callback);
    return timerId;
  };
  globalThis.clearTimeout = (timerId) => {
    timers.delete(timerId);
  };
  try {
    let agpFocused = false;
    const listenersForNode = () => ({ handlers: {},
      addEventListener(k, fn) { (this.handlers[k] ||= new Set()).add(fn); },
      removeEventListener(k, fn) { this.handlers[k]?.delete(fn); },
      fire(k, attrs = {}) { for (const fn of this.handlers[k] || []) fn({ stopPropagation() {}, preventDefault() {}, ...attrs }); },
    });
    const classList = () => { const names = new Set(); return { add: k => names.add(k), remove: k => names.delete(k),
      contains: k => names.has(k), toggle: (k, on) => on ? names.add(k) : names.delete(k) }; };
    let focus;
    const trigger = { ...listenersForNode(), setAttribute(k, v) { this[k] = v; }, focus() { focus = this; } };
    const choices = ["svg", "png", "pdf"].map(format => ({ format, focus() { focus = this; } }));
    const panel = { style: {}, classList: classList(), ownerDocument: { defaultView: { innerWidth: 700, innerHeight: 600 } },
      getBoundingClientRect: () => ({ width: 100, height: 100 }), querySelectorAll: () => choices, querySelector: () => choices[0] };
    const formats = { ...listenersForNode(), classList: classList(), contains: node => node === trigger || choices.includes(node),
      getBoundingClientRect: () => ({ left: 510, right: 675, top: 555 }),
      querySelector: selector => selector === "[data-context-submenu]" ? panel : trigger };

    const menuNode = {
      hidden: true,
      querySelector: selector => selector === '[data-project-export-action="agp"]:not(:disabled)'
        ? { focus() { agpFocused = true; } } : null,
      querySelectorAll: selector => selector === "[data-context-submenu-group]" ? [formats] : [],
      classList: {
        contains(name) {
          return name === "is-hidden" ? menuNode.hidden : false;
        },
        toggle(name, force) {
          if (name === "is-hidden") {
            menuNode.hidden = Boolean(force);
          }
        },
      },
    };
    const toggleNode = {
      setAttribute(name, value) {
        this[name] = value;
      },
    };
    const exportRoot = {
      contains(node) {
        return node === menuNode || node === toggleNode;
      },
      querySelector(selector) {
        if (selector === "[data-project-export-menu]") {
          return menuNode;
        }
        if (selector === "[data-project-export-toggle]") {
          return toggleNode;
        }
        return null;
      },
    };
    const exportTarget = {
      closest(selector) {
        if (selector === "[data-project-export]") {
          return exportRoot;
        }
        return null;
      },
    };
    const listeners = new Map();
    const host = {
      addEventListener(type, handler) {
        listeners.set(type, [...(listeners.get(type) || []), handler]);
      },
      querySelectorAll() {
        return [];
      },
    };
    let state = createState();
    const store = {
      getState() {
        return state;
      },
      setState(nextState) {
        state = nextState;
      },
    };

    bindProjectExportPage(host, store);
    toggleNode.closest = selector => selector === "[data-project-export]" ? exportRoot : null;
    for (const handler of listeners.get("click")) await handler({ target: {
      closest: selector => selector === "[data-project-export-toggle]" ? toggleNode : null,
    } });
    assert.equal(agpFocused, true);
    assert.equal(toggleNode["aria-expanded"], "true");
    formats.fire("pointerenter");
    assert.equal(trigger["aria-expanded"], "true");
    assert.equal(panel.classList.contains("opens-left"), true);
    assert.equal(panel.style.top, "-63px");
    formats.fire("pointerleave", { relatedTarget: choices[0] });
    assert.equal(formats.classList.contains("is-open"), true);
    formats.fire("keydown", { key: "Escape", target: choices[0] });
    assert.equal(trigger["aria-expanded"], "false"); assert.equal(focus, trigger);
    assert.equal(menuNode.hidden, false);
    trigger.fire("click", { detail: 0 });
    assert.equal(focus, choices[0]);
    formats.fire("keydown", { key: "ArrowDown", target: choices[0] });
    assert.equal(focus, choices[1]);

    listeners.get("pointerout").forEach((handler) => handler({
      target: exportTarget,
      relatedTarget: null,
    }));
    assert.equal(menuNode.hidden, false);
    assert.equal(timers.size, 1);
    const [[closeTimerId, closeTimer]] = timers.entries();
    timers.delete(closeTimerId);
    closeTimer();
    assert.equal(menuNode.hidden, true);
    assert.equal(formats.classList.contains("is-open"), false);
    assert.equal(trigger["aria-expanded"], "false");
    assert.equal(trigger.handlers.click.size, 0);
    assert.equal(toggleNode["aria-expanded"], "false");

    menuNode.hidden = false;
    listeners.get("pointerout").forEach((handler) => handler({
      target: exportTarget,
      relatedTarget: null,
    }));
    assert.equal(timers.size, 1);
    listeners.get("pointerover").forEach((handler) => handler({
      target: exportTarget,
    }));
    assert.equal(timers.size, 0);
    assert.equal(menuNode.hidden, false);
  } finally {
    globalThis.setTimeout = originalSetTimeout;
    globalThis.clearTimeout = originalClearTimeout;
  }
});

test("project export page ignores cached export data from a different current project", () => {
  const baseState = createState();
  const html = renderProjectExportPage(createState({
    session: {
      workspacePath: "/tmp/ws",
      projectId: 8,
      projectName: "p1",
    },
    initializer: {
      ...baseState.initializer,
      existingProjects: [
        {
          projectId: 8,
          projectName: "p1",
          primaryDatasetId: 1,
          supportDatasetIds: [],
        },
      ],
    },
    projectExport: {
      ...baseState.projectExport,
      projectId: 7,
      finalPathByChr: {
        ChrOld: {
          chrName: "ChrOld",
          segments: [
            {
              segmentId: "old-seg",
              type: "ctg",
              assemblyCtgId: 99,
              datasetName: "hifiasm",
              ctgName: "old_project_ctg",
              overallLen: 500,
              start: 1,
              end: 500,
            },
          ],
        },
      },
    },
    assembly: {
      finalPathTrackView: {},
      finalPathByChr: {},
    },
  }));

  assert.doesNotMatch(html, /ChrOld/);
  assert.doesNotMatch(html, /old_project_ctg/);
});

test("loadProjectExportData clears previous project results before loading current project", async () => {
  const baseState = createState();
  let state = createState({
    session: {
      workspacePath: "/tmp/ws",
      projectId: 8,
      projectName: "p1",
    },
    initializer: {
      ...baseState.initializer,
      existingProjects: [
        {
          projectId: 8,
          projectName: "p1",
          primaryDatasetId: 1,
          supportDatasetIds: [],
        },
      ],
    },
    projectExport: {
      ...baseState.projectExport,
      projectId: 7,
      finalPathByChr: {
        ChrOld: {
          chrName: "ChrOld",
          segments: [{ segmentId: "old-seg", type: "gap", gapSizeBp: 100 }],
        },
      },
      chromosomes: [{ chrName: "ChrOld" }],
      primaryCtgsByChr: {
        ChrOld: [{ assemblyCtgId: 99, name: "old_project_ctg", totalLength: 500 }],
      },
    },
    assembly: {
      finalPathTrackView: {},
      finalPathByChr: {},
    },
  });
  let resolveChromosomes;
  const chromosomePromise = new Promise((resolve) => {
    resolveChromosomes = resolve;
  });
  const store = {
    getState() {
      return state;
    },
    setState(nextState) {
      state = nextState;
    },
  };
  const host = {
    innerHTML: "",
    addEventListener() {},
    querySelectorAll() {
      return [];
    },
  };

  const loading = __test.loadProjectExportData(host, store, {
    getProjectOverviewSources: async () => chromosomePromise,
    getProjectAssemblyViewState: async () => ({
      finalPathByChr: {},
      hiddenPrimaryCtgIds: [],
      hiddenPrimaryCtgIdsByChr: {},
    }),
  });

  assert.equal(state.projectExport.loading, true);
  assert.equal(state.projectExport.projectId, 8);
  assert.equal(state.projectExport.workspacePath, "/tmp/ws");
  assert.deepEqual(state.projectExport.finalPathByChr, {});
  assert.deepEqual(state.projectExport.chromosomes, []);
  assert.deepEqual(state.projectExport.primaryCtgsByChr, {});

  resolveChromosomes(overviewSources({ items: [], unplacedCtgCount: 0, unplacedBp: 0 }));
  assert.equal(await loading, true);
});

test("project export load failure settles with an error and explicit refresh", async () => {
  let state = createState({
    activeRoute: "projectExport",
    projectExport: {},
  });
  const store = {
    getState() {
      return state;
    },
    setState(nextState) {
      state = nextState;
    },
  };
  const host = {
    innerHTML: "",
    addEventListener() {},
    querySelectorAll() {
      return [];
    },
  };

  const loaded = await __test.loadProjectExportData(host, store, {
    getProjectOverviewSources: async () => {
      throw new Error("workspace missing project.sqlite");
    },
  });

  assert.equal(loaded, false);
  assert.equal(state.projectExport.loading, false);
  assert.equal(state.projectExport.loaded, false);
  assert.equal(state.projectExport.error, "workspace missing project.sqlite");
  assert.doesNotMatch(host.innerHTML, /正在加载项目导出数据/);
  assert.match(host.innerHTML, /概览数据加载失败/);
  assert.match(host.innerHTML, /data-project-export-refresh="1"[^>]*>刷新<\/button>/);
});

test("late project export work cannot redraw a different active route", () => {
  const host = { innerHTML: "assembly stays mounted" };
  const state = createState({ activeRoute: "assembly" });
  const store = {
    getState() {
      return state;
    },
  };

  __test.rerender(host, store);

  assert.equal(host.innerHTML, "assembly stays mounted");
});

test("project export loading canonicalizes persisted LGZ overallLen from the project view", async () => {
  let state = createState({
    projectExport: {
      ...createState().projectExport,
      finalPathByChr: {},
    },
    assembly: {
      finalPathByChr: {},
      grtProjectView: {},
    },
  });
  const store = {
    getState() {
      return state;
    },
    setState(nextState) {
      state = nextState;
    },
  };
  const host = {
    innerHTML: "",
    addEventListener() {},
    querySelectorAll() {
      return [];
    },
  };

  const loaded = await __test.loadProjectExportData(host, store, {
    getProjectOverviewSources: async () => overviewSources({
      items: [{ chrName: "Chr01" }], unplacedCtgCount: 0, unplacedBp: 0,
    }),
    getProjectAssemblyViewState: async () => ({
      finalPathByChr: {
        Chr01: {
          mode: "segments",
          chrName: "Chr01",
          segments: [{
            segmentId: "patch-1",
            type: "ctg",
            datasetName: "hifiasm",
            ctgName: "ptg000002l",
            originId: "ptg000002l",
            overallLen: 28_911_543,
            start: 28_911_543,
            end: 28_911_536,
            source: {
              dataset: "hifiasm",
              contig: "ptg000002l",
              start: 28_911_536,
              end: 28_911_543,
              orientation: "-",
            },
            serverBaseline: true,
          }],
        },
      },
      hiddenPrimaryCtgIds: [],
      hiddenPrimaryCtgIdsByChr: {},
    }),
    getGrtProjectView: async () => ({
      final_path_by_chr: {
        Chr01: {
          chr: "Chr01",
          q4_length: 8,
          q4_sha256: "q4-sha",
          segments: [{
            segment_id: "patch-1",
            kind: "patch",
            length: 8,
            source_length: 43_726_252,
            source: {
              dataset: "hifiasm",
              contig: "ptg000002l",
              start: 28_911_536,
              end: 28_911_543,
              orientation: "-",
            },
          }],
        },
      },
    }),
  });

  assert.equal(loaded, true);
  assert.equal(
    state.projectExport.finalPathByChr.Chr01.segments[0].overallLen,
    43_726_252,
  );
  assert.deepEqual(
    [
      state.projectExport.finalPathByChr.Chr01.segments[0].start,
      state.projectExport.finalPathByChr.Chr01.segments[0].end,
    ],
    [28_911_543, 28_911_536],
  );
});

test("loadProjectExportData ignores late responses after switching projects", async () => {
  let state = createState({
    session: {
      workspacePath: "/tmp/ws",
      projectId: 7,
      projectName: "p-old",
    },
    initializer: {
      ...createState().initializer,
      existingProjects: [
        {
          projectId: 7,
          projectName: "p-old",
          primaryDatasetId: 1,
          supportDatasetIds: [],
        },
        {
          projectId: 8,
          projectName: "p-new",
          primaryDatasetId: 1,
          supportDatasetIds: [],
        },
      ],
    },
    projectExport: {},
  });
  let resolveChromosomes;
  const chromosomePromise = new Promise((resolve) => {
    resolveChromosomes = resolve;
  });
  const store = {
    getState() {
      return state;
    },
    setState(nextState) {
      state = nextState;
    },
  };
  const host = {
    innerHTML: "",
    addEventListener() {},
    querySelectorAll() {
      return [];
    },
  };

  const loading = __test.loadProjectExportData(host, store, {
    getProjectOverviewSources: async () => chromosomePromise,
    getProjectAssemblyViewState: async () => ({
      finalPathByChr: {
        ChrOld: {
          chrName: "ChrOld",
          segments: [{ segmentId: "old-seg", type: "gap", gapSizeBp: 100 }],
        },
      },
      hiddenPrimaryCtgIds: [],
      hiddenPrimaryCtgIdsByChr: {},
    }),
  });
  state = {
    ...state,
    session: {
      ...state.session,
      projectId: 8,
      projectName: "p-new",
    },
    projectExport: {
      loading: false,
      loaded: false,
      error: "",
      projectId: null,
      finalPathByChr: {},
      chromosomes: [],
      primaryCtgsByChr: {},
    },
  };

  resolveChromosomes(overviewSources({ items: [{ chrName: "ChrOld" }], unplacedCtgCount: 0, unplacedBp: 0 }));

  assert.equal(await loading, false);
  assert.equal(state.session.projectId, 8);
  assert.deepEqual(state.projectExport.finalPathByChr, {});
  assert.deepEqual(state.projectExport.chromosomes, []);
  assert.deepEqual(state.projectExport.primaryCtgsByChr, {});
});

test("project export page renders export progress as a final-path style modal", () => {
  const html = renderProjectExportPage(createState({
    projectExport: {
      ...createState().projectExport,
      job: {
        open: true,
        kind: "all",
        projectName: "p1",
        status: "running",
        currentStep: "png",
        completedOutputs: [],
        error: "",
        steps: [
          { kind: "png", label: "图(.png)", outputPath: "/exports/p1_project_path_20260430205930.png" },
          { kind: "tsv", label: "表(.tsv)", outputPath: "/exports/p1_project_path_20260430205930.tsv" },
          { kind: "fasta", label: "序列(.fasta)", outputPath: "/exports/p1_project_path_20260430205930.fasta" },
        ],
      },
    },
  }));

  assert.match(html, /data-project-export-modal="true"/);
  assert.match(html, /data-project-export-overlay="true"/);
  const modal = html.split('data-project-export-overlay="true"')[1].split("</article>")[0];
  assert.match(modal, /正在导出…/);
  assert.match(modal, /第 1 \/ 3 步 · 假分子预览图/);
  assert.match(modal, /取消导出/);
  assert.doesNotMatch(modal, /路径明细|图\(\.png\)|project_path/);
  assert.match(html, /data-project-export-close="true"/);
  assert.doesNotMatch(html, /project-export-job/);
});

test("Home receipts use the active language and only confirmed paths, grouped by directory", () => {
  const job = { open: true, kind: "all", status: "success", currentStep: "png",
    steps: [{ kind: "png", label: "图(.png)", outputPath: "/never/planned.png" }],
    completedOutputs: [String.raw`D:\out\a.agp`, String.raw`D:\out\a.agp`, String.raw`D:\out\b.tsv`, "/<dir>/a.agp"],
  };
  const render = (locale, overrides = {}) => renderProjectExportPage(createState({ locale,
    projectExport: { ...createState().projectExport, job: { ...job, ...overrides } },
  })).split('data-project-export-overlay="true"')[1].split("</article>")[0];
  const en = render("en");
  assert.match(en, /Exported 3 files/);
  assert.equal(en.split(String.raw`D:\out`).length - 1, 1);
  assert.match(en, /Saved to: <bdi>\/&lt;dir&gt;<\/bdi>/);
  assert.equal(en.split("<li>a.agp</li>").length - 1, 2);
  assert.doesNotMatch(en, /planned|图|\.png|Export complete|Exporting/);
  assert.match(render("zh"), /已导出 3 个文件/);

  const single = render("en", { completedOutputs: ["/Chr<01>.agp"] });
  assert.match(single, /Export complete/);
  assert.match(single, /<li>Chr&lt;01&gt;\.agp<\/li>/);
  assert.match(single, /Saved to: <bdi>\/<\/bdi>/);
  assert.match(render("en", { completedOutputs: [String.raw`D:\a.agp`] }), /<bdi>D:\\<\/bdi>/);
  assert.match(render("en", { completedOutputs: [String.raw`/export/a\b.agp`] }), /<li>a\\b\.agp<\/li>/);
  assert.match(render("en", { completedOutputs: [] }), /No files exported/);
  for (const [status, title] of [["error", "Export failed"], ["canceled", "Export canceled"]]) {
    const result = render("en", { status, completedOutputs: ["/out/kept.tsv"], error: status === "error" ? "<write failed>" : "" });
    assert.ok(result.includes(title));
    assert.match(result, /1 file kept/);
    assert.match(result, /<li>kept.tsv<\/li>/);
    assert.doesNotMatch(result, /planned|Export complete|Cancel export/);
    if (status === "error") assert.match(result, /&lt;write failed&gt;/);
  }
  assert.doesNotMatch(render("en", { status: "running" }), /Step 1 of|planned|Saved to|<li>/);
  assert.match(render("en", { status: "running", cancelRequested: true }), /Canceling…/);
});

test("project export page hides log action and stats when any final path contains ref", () => {
  const state = createState({
    projectExport: {
      ...createState().projectExport,
      finalPathByChr: {
        Chr01: {
          mode: "segments",
          chrName: "Chr01",
          segments: [
            {
              segmentId: "seg-1",
              type: "ctg",
              sourceKind: "ref_segment",
              referenceChrName: "Chr01",
              memberStartBp: 1,
              memberEndBp: 1000,
              originId: "Chr01",
              overallLen: 1000,
              start: 1,
              end: 1000,
            },
          ],
        },
      },
    },
  });
  const html = renderProjectExportPage(state);

  assert.match(html, /data-preview-format="png"/);
  assert.match(html, /data-project-export-action="tsv"/);
  assert.match(html, /data-project-export-action="fasta"/);
  assert.match(html, /data-project-export-action="all"/);
  assert.doesNotMatch(html, /data-project-export-action="log"/);
  assert.doesNotMatch(html, /project-export-summary-line/);
  assert.match(html, /无法显示装配统计/);
  assert.doesNotMatch(html, /已使用主组装 Contig 数量/);
});

test("project export assignment values show placed over total instead of placed over unplaced", () => {
  const baseState = createState();
  const html = renderProjectExportPage(createState({
    projectExport: {
      ...baseState.projectExport,
      unplacedCtgCount: 3,
      unplacedBp: 250,
    },
  }));

  assert.match(
    html,
    /<div class="project-export-assignment-row">[\s\S]*?>数目<[\s\S]*data-app-tooltip="已放置: 1">1<\/span>[\s\S]*data-app-tooltip="已放置 \+ 未分配: 4">4<\/span>/,
  );
  assert.match(
    html,
    /<div class="project-export-assignment-row">[\s\S]*?>长度<[\s\S]*data-app-tooltip="已放置: 1,000 bp">1,000<\/span>[\s\S]*data-app-tooltip="已放置 \+ 未分配: 1,250 bp">1,250<\/span>/,
  );
  assert.doesNotMatch(html, /title="未分配: 3">3<\/span>/);
  assert.doesNotMatch(html, /title="未分配: 250 bp">250<\/span>/);
});

test("project export page counts current main-track hidden primary contigs", () => {
  const baseState = createState();
  const html = renderProjectExportPage(createState({
    assembly: {
      ...baseState.assembly,
      selectedChrName: "Chr01",
      hiddenPrimaryCtgIds: [2],
    },
    projectExport: {
      ...baseState.projectExport,
      primaryCtgsByChr: {
        Chr01: [
          {
            assemblyCtgId: 1,
            name: "ptg1",
            datasetName: "hifiasm",
            totalLength: 1000,
          },
          {
            assemblyCtgId: 2,
            name: "ptg2",
            datasetName: "hifiasm",
            totalLength: 2000,
          },
        ],
      },
    },
  }));

  assert.match(html, /role="img" aria-label="实际追加: 1\/2; 主图已隐藏: 1\/2"/);
  assert.match(html, /data-app-tooltip="主图已隐藏: 2,000\/3,000 bp"/);
  assert.match(html, /已使用主组装 Contig 数量[\s\S]*<strong>2\/2<\/strong>/);
  assert.match(html, /已使用主组装 Contig 长度[\s\S]*<strong>3,000\/3,000<\/strong>/);
});

test("project export stat rows share parent grids so bar ends align within each panel", () => {
  assert.match(
    componentsCss,
    /\.project-export-used-metrics,\s*\.project-export-assignment\s*\{[\s\S]*grid-template-columns:\s*max-content minmax\(0,\s*1fr\) max-content;/,
  );
  assert.match(
    componentsCss,
    /\.project-export-used-row\s*\{\s*display:\s*contents;/,
  );
  assert.match(
    componentsCss,
    /\.project-export-assignment-row\s*\{\s*display:\s*contents;/,
  );
});

test("project export stat values are left aligned after the bars", () => {
  assert.match(
    componentsCss,
    /\.project-export-used-row strong\s*\{[\s\S]*text-align:\s*left;/,
  );
  assert.match(
    componentsCss,
    /\.project-export-assignment-value\s*\{[\s\S]*justify-content:\s*flex-start;[\s\S]*text-align:\s*left;/,
  );
});

test("project export stat bar segments highlight hovered slices with their own color", () => {
  assert.match(
    componentsCss,
    /\.final-path-log-ratio-segment:hover,\s*\.project-export-assignment-segment:hover\s*\{[\s\S]*box-shadow:\s*inset 0 0 0 2px var\(--stat-segment-highlight/,
  );
  assert.match(
    componentsCss,
    /\.final-path-log-ratio-segment\.is-appended\s*\{[\s\S]*--stat-segment-highlight:\s*#14532d;/,
  );
  assert.match(
    componentsCss,
    /\.final-path-log-ratio-segment\.is-log-hidden\s*\{[\s\S]*--stat-segment-highlight:\s*#b45309;/,
  );
  assert.match(
    componentsCss,
    /\.project-export-assignment-segment\.is-placed\s*\{[\s\S]*--stat-segment-highlight:\s*#14532d;/,
  );
  assert.match(
    componentsCss,
    /\.project-export-assignment-segment\.is-unassigned\s*\{[\s\S]*--stat-segment-highlight:\s*#6b7280;/,
  );
});

test("project export detail table is unwrapped, hides ctg, and supports header filters plus length sort", () => {
  const baseState = createState();
  const state = createState({
    projectExport: {
      ...baseState.projectExport,
      chromosomes: [{ chrName: "Chr01" }, { chrName: "Chr02" }],
      primaryCtgsByChr: {
        Chr01: [
          {
            assemblyCtgId: 1,
            name: "ptg1",
            datasetName: "hifiasm",
            totalLength: 1000,
          },
        ],
        Chr02: [
          {
            assemblyCtgId: 2,
            name: "ptg2",
            datasetName: "hifiasm",
            totalLength: 1000,
          },
        ],
      },
      finalPathByChr: {
        Chr01: {
          mode: "segments",
          chrName: "Chr01",
          segments: [
            {
              segmentId: "seg-1",
              type: "ctg",
              sourceKind: "assembly_ctg",
              assemblyCtgId: 1,
              datasetName: "hifiasm",
              ctgName: "ptg1",
              originId: "ptg1",
              overallLen: 1000,
              start: 1,
              end: 1000,
            },
            {
              segmentId: "seg-2",
              type: "ctg",
              sourceKind: "assembly_ctg",
              assemblyCtgId: 10,
              datasetName: "flye",
              ctgName: "contig_10",
              originId: "origin_flye",
              overallLen: 300,
              start: 1,
              end: 300,
            },
          ],
        },
        Chr02: {
          mode: "segments",
          chrName: "Chr02",
          segments: [
            {
              segmentId: "seg-3",
              type: "ctg",
              sourceKind: "assembly_ctg",
              assemblyCtgId: 1,
              datasetName: "hifiasm",
              ctgName: "ptg1",
              originId: "ptg1",
              overallLen: 1000,
              start: 1,
              end: 1000,
            },
            {
              segmentId: "seg-4",
              type: "ctg",
              sourceKind: "assembly_ctg",
              assemblyCtgId: 20,
              datasetName: "canu",
              ctgName: "contig_20",
              originId: "origin_canu",
              overallLen: 700,
              start: 1,
              end: 700,
            },
          ],
        },
      },
    },
  });
  const html = renderProjectExportPage(state);

  assert.match(html, /class="project-export-detail-section"/);
  assert.doesNotMatch(html, />明细</);
  assert.doesNotMatch(html, /<th>ctg<\/th>/);
  assert.doesNotMatch(html, /<select data-project-export-detail-filter=/);
  assert.match(html, /辅助组装 Contig 使用情况/);
  assert.match(html, /重复主组装 Contig 使用情况/);
  assert.match(html, /class="project-export-detail-filter/);
  assert.match(html, /data-project-export-detail-filter-menu="type"/);
  assert.match(html, /data-project-export-detail-filter="type"/);
  assert.match(html, /data-project-export-detail-filter="chr"/);
  assert.match(html, /data-project-export-detail-filter="dataset"/);
  assert.match(html, /data-project-export-detail-filter-state="all"[\s\S]*value=""\s+checked/);
  assert.match(html, /data-project-export-detail-sort="length_bp"/);

  const filteredHtml = renderProjectExportPage(createState({
    projectExport: {
      ...state.projectExport,
      detailTableFilters: { dataset: "canu" },
    },
  }));
  assert.match(filteredHtml, /data-project-export-detail-filter-state="mixed"/);
  assert.match(filteredHtml, /value="canu"\s+checked/);
  assert.match(filteredHtml, /origin_canu/);
  assert.doesNotMatch(filteredHtml, /origin_flye/);

  const noneHtml = renderProjectExportPage(createState({
    projectExport: {
      ...state.projectExport,
      detailTableFilters: { dataset: ["__project_export_filter_none__"] },
    },
  }));
  assert.match(noneHtml, />暂无记录<\/td>/);
  assert.match(noneHtml, /data-project-export-detail-filter-state="none"/);

  const sortedHtml = renderProjectExportPage(createState({
    projectExport: {
      ...state.projectExport,
      detailTableSort: { key: "length_bp", direction: "desc" },
    },
  }));
  assert.ok(sortedHtml.indexOf("1,000") < sortedHtml.indexOf("700"));
  assert.ok(sortedHtml.indexOf("700") < sortedHtml.indexOf("300"));
});

test("project export final path rows sort numeric chromosomes naturally and skip empty paths", () => {
  const state = createState({
    projectExport: {
      ...createState().projectExport,
      chromosomes: [{ chrName: "Chr02" }, { chrName: "Chr01" }, { chrName: "Chr03" }],
      finalPathByChr: {
        Chr01: {
          chrName: "Chr01",
          segments: [
            {
              segmentId: "seg-1",
              type: "ctg",
              sourceKind: "assembly_ctg",
              assemblyCtgId: 1,
              ctgName: "ptg1",
              overallLen: 100,
              start: 1,
              end: 100,
            },
          ],
        },
        Chr02: {
          chrName: "Chr02",
          segments: [
            {
              segmentId: "seg-2",
              type: "ctg",
              sourceKind: "assembly_ctg",
              assemblyCtgId: 2,
              ctgName: "ptg2",
              overallLen: 200,
              start: 1,
              end: 200,
            },
          ],
        },
        Chr03: {
          chrName: "Chr03",
          segments: [],
        },
      },
    },
  });

  const entries = __test.getFinalPathPreviewEntries(state);

  assert.deepEqual(entries.map((entry) => entry.chrName), ["Chr01", "Chr02"]);
  assert.deepEqual(entries.map((entry) => entry.lengthBp), [100, 200]);
});

test("project export final path rows use natural order before project export chromosomes load", () => {
  const baseState = createState();
  const makePath = (chrName) => ({
    chrName,
    segments: [{
      segmentId: `gap-${chrName}`,
      type: "gap",
      gapSizeBp: 100,
    }],
  });
  const state = createState({
    assembly: {
      finalPathTrackView: {},
      chromosomes: [
        { chrName: "Chr1" },
        { chrName: "Chr10" },
        { chrName: "Chr2" },
        { chrName: "Chr3" },
      ],
      finalPathByChr: {
        Chr1: makePath("Chr1"),
        Chr10: makePath("Chr10"),
        Chr2: makePath("Chr2"),
        Chr3: makePath("Chr3"),
      },
    },
    projectExport: {
      ...baseState.projectExport,
      chromosomes: [],
      finalPathByChr: {},
    },
  });

  const entries = __test.getFinalPathPreviewEntries(state);
  const expectedNames = ["Chr1", "Chr2", "Chr3", "Chr10"];
  assert.deepEqual(entries.map((entry) => entry.chrName), expectedNames);

  const htmlNames = [...renderLoadedPathOverview(state).matchAll(/data-preview-chr="([^"]+)"/g)]
    .map(([, chrName]) => chrName);
  assert.deepEqual(htmlNames, expectedNames);

  const tsvNames = __test.buildProjectFinalPathTsvText(entries)
    .trimEnd()
    .split("\n")
    .slice(1)
    .map((row) => row.split("\t")[0]);
  assert.deepEqual(tsvNames, expectedNames);

  const { svgMarkup } = buildProjectPreviewSvgSnapshot(loadedPreviewState(state));
  expectedNames.slice(0, -1).forEach((chrName, index) => {
    assert.ok(svgMarkup.indexOf(`>${chrName}</text>`) < svgMarkup.indexOf(`>${expectedNames[index + 1]}</text>`));
  });
});

test("project export final path rows preserve nonnumeric chromosome source slots", () => {
  const names = ["Chr10", "ChrX", "Chr2", "ChrM", "Chr1"];
  const finalPathByChr = Object.fromEntries(names.map((chrName) => [chrName, {
    chrName,
    segments: [{ segmentId: `gap-${chrName}`, type: "gap", gapSizeBp: 100 }],
  }]));
  const entries = __test.getFinalPathPreviewEntries(createState({
    projectExport: {
      ...createState().projectExport,
      chromosomes: names.map((chrName) => ({ chrName })),
      finalPathByChr,
    },
  }));

  assert.deepEqual(entries.map((entry) => entry.chrName), ["Chr1", "ChrX", "Chr2", "ChrM", "Chr10"]);
});

test("project export final path rows merge the latest assembly final paths", () => {
  const entries = __test.getFinalPathPreviewEntries(createState({
    assembly: {
      finalPathTrackView: {},
      finalPathByChr: {
        Chr02: {
          chrName: "Chr02",
          segments: [
            {
              segmentId: "seg-2",
              type: "ctg",
              sourceKind: "assembly_ctg",
              assemblyCtgId: 2,
              ctgName: "ptg2",
              overallLen: 200,
              start: 1,
              end: 200,
            },
          ],
        },
      },
    },
  }));

  assert.deepEqual(entries.map((entry) => entry.chrName), ["Chr01", "Chr02"]);
});

test("project export final path rows expand phased chromosomes and omit the parent path", () => {
  const segment = (segmentId, assemblyCtgId, lengthBp) => ({
    segmentId,
    type: "ctg",
    sourceKind: "assembly_ctg",
    assemblyCtgId,
    datasetName: "hifiasm",
    ctgName: `ptg${assemblyCtgId}`,
    originId: `ptg${assemblyCtgId}`,
    overallLen: lengthBp,
    start: 1,
    end: lengthBp,
  });
  const state = createState({
    initializer: {
      datasets: [{ datasetId: 1, name: "hifiasm", fastaAvailable: true }],
      existingProjects: [
        {
          projectId: 7,
          projectName: "p1",
          primaryDatasetId: 1,
          supportDatasetIds: [],
          phasedAssemblyEnabled: true,
        },
      ],
    },
    projectExport: {
      ...createState().projectExport,
      chromosomes: [{ chrName: "Chr01" }, { chrName: "Chr02" }],
      phasedChrTracksByChr: {
        Chr01: [
          { phasedTrackId: 101, haplotypeKey: "A", label: "Chr01A", displayOrder: 1 },
          { phasedTrackId: 102, haplotypeKey: "B", label: "Chr01B", displayOrder: 2 },
        ],
      },
      finalPathByChr: {
        Chr01: {
          mode: "segments",
          chrName: "Chr01",
          segments: [segment("parent", 1, 100)],
        },
        Chr01A: {
          mode: "segments",
          chrName: "Chr01A",
          segments: [segment("hap-a", 1, 100)],
        },
        Chr01B: {
          mode: "segments",
          chrName: "Chr01B",
          segments: [segment("hap-b", 1, 200)],
        },
        Chr02: {
          mode: "segments",
          chrName: "Chr02",
          segments: [segment("chr02", 2, 300)],
        },
      },
    },
  });
  const entries = __test.getFinalPathPreviewEntries(state);
  const model = __test.buildProjectExportDataModel(state);

  assert.deepEqual(
    entries.map((entry) => [entry.chrName, entry.parentChrName, entry.phasedTrackKey]),
    [
      ["Chr01A", "Chr01", "A"],
      ["Chr01B", "Chr01", "B"],
      ["Chr02", "Chr02", ""],
    ],
  );
  assert.deepEqual(entries.map((entry) => entry.lengthBp), [100, 200, 300]);
  assert.equal(model.statsDisabledByRef, false);
  assert.equal(model.finalPathChrCount, 3);
  assert.match(
    renderLoadedPathOverview(state),
    /data-preview-chr="Chr01"[\s\S]*data-preview-path="Chr01A"[\s\S]*data-preview-path="Chr01B"/,
  );
});

test("project export loading fetches phased tracks for every parent chromosome", async () => {
  let state = createState({
    initializer: {
      datasets: [{ datasetId: 1, name: "hifiasm", fastaAvailable: true }],
      existingProjects: [
        {
          projectId: 7,
          projectName: "p1",
          primaryDatasetId: 1,
          supportDatasetIds: [],
          phasedAssemblyEnabled: true,
        },
      ],
    },
    projectExport: {},
  });
  const store = {
    getState() {
      return state;
    },
    setState(nextState) {
      state = nextState;
    },
  };
  const host = {
    innerHTML: "",
    addEventListener() {},
    querySelectorAll() {
      return [];
    },
  };

  const loaded = await __test.loadProjectExportData(host, store, {
    getProjectOverviewSources: async () => overviewSources({
      items: [{ chrName: "Chr01" }, { chrName: "Chr02" }], unplacedCtgCount: 0, unplacedBp: 0,
    }, [
      { assemblyCtgId: 1, assignedChrName: "Chr01", name: "Chr01_ptg", totalLength: 100 },
      { assemblyCtgId: 2, assignedChrName: "Chr02", name: "Chr02_ptg", totalLength: 100 },
    ], [1, 2], { Chr01: [
      { phasedTrackId: 101, haplotypeKey: "A", label: "Chr01A", displayOrder: 1 },
      { phasedTrackId: 102, haplotypeKey: "B", label: "Chr01B", displayOrder: 2 },
    ] }),
    getProjectAssemblyViewState: async () => ({
      finalPathByChr: {
        Chr01: {
          chrName: "Chr01",
          segments: [{ segmentId: "parent", type: "gap", gapSizeBp: 100 }],
        },
        Chr01A: {
          chrName: "Chr01A",
          segments: [{ segmentId: "hap-a", type: "gap", gapSizeBp: 100 }],
        },
      },
      hiddenPrimaryCtgIds: [],
      hiddenPrimaryCtgIdsByChr: {},
    }),
  });

  assert.equal(loaded, true);
  assert.deepEqual(state.projectExport.phasedChrTracksByChr.Chr01.map((track) => track.label), ["Chr01A", "Chr01B"]);
  assert.deepEqual(__test.getFinalPathPreviewEntries(state).map((entry) => entry.chrName), ["Chr01A"]);
});

test("project export TSV contains all final path chromosomes in one file", async () => {
  const baseState = createState();
  let state = createState({
    projectExport: {
      ...baseState.projectExport,
      chromosomes: [{ chrName: "Chr01" }, { chrName: "Chr02" }],
      finalPathByChr: {
        ...baseState.projectExport.finalPathByChr,
        Chr02: {
          chrName: "Chr02",
          segments: [
            {
              segmentId: "seg-2",
              type: "ctg",
              sourceKind: "assembly_ctg",
              assemblyCtgId: 2,
              datasetName: "hifiasm",
              ctgName: "ptg2",
              originId: "ptg2",
              overallLen: 200,
              start: 1,
              end: 200,
            },
          ],
        },
      },
    },
  });
  const host = {
    innerHTML: "",
    addEventListener() {},
    querySelectorAll() {
      return [];
    },
  };
  const store = {
    getState() {
      return state;
    },
    setState(nextState) {
      state = nextState;
    },
  };
  const saveOptions = [];
  const writes = [];

  const result = await __test.runProjectExport(host, store, "tsv", {
    getExportTimestamp: () => "20260430205930",
    pickSaveFilePath: async (options) => {
      saveOptions.push(options);
      return "/exports/p1_project_path.tsv";
    },
    writeFinalPathExportTextFile: async (payload) => {
      writes.push(payload);
    },
  });

  assert.equal(result, true);
  assert.equal(saveOptions[0].defaultPath, "p1_project_path_20260430205930.tsv");
  assert.equal(writes.length, 1);
  assert.equal(writes[0].outputPath, "/exports/p1_project_path_20260430205930.tsv");
  assert.match(writes[0].text, /^Chr\t#\tCtg\tOrigin ID/m);
  assert.match(writes[0].text, /Chr01\t1\thifiasm:ptg1/);
  assert.match(writes[0].text, /Chr02\t1\thifiasm:ptg2/);
  assert.doesNotMatch(writes[0].text, /p1_Chr01_path/);
});

test("project export TSV fills missing origin id from loaded ctg data without guessing names", async () => {
  let state = createState({
    projectExport: {
      ...createState().projectExport,
      ctgsByChr: {
        Chr01: [
          {
            assemblyCtgId: 1,
            name: "degap_gf_chr2_gap4@Chr2",
            datasetName: "degap",
            originId: "gf_chr2_gap4",
            totalLength: 144525333,
          },
        ],
      },
      finalPathByChr: {
        Chr01: {
          mode: "segments",
          chrName: "Chr01",
          segments: [
            {
              segmentId: "seg-1",
              type: "ctg",
              sourceKind: "assembly_ctg",
              assemblyCtgId: 1,
              datasetName: "degap",
              ctgName: "degap_gf_chr2_gap4@Chr2",
              overallLen: 144525333,
              start: 1,
              end: 100,
            },
          ],
        },
      },
    },
  });
  const host = {
    innerHTML: "",
    addEventListener() {},
    querySelectorAll() {
      return [];
    },
  };
  const store = {
    getState() {
      return state;
    },
    setState(nextState) {
      state = nextState;
    },
  };
  const writes = [];

  const result = await __test.runProjectExport(host, store, "tsv", {
    getExportTimestamp: () => "20260430205930",
    pickSaveFilePath: async () => "/exports/p1_project_path.tsv",
    writeFinalPathExportTextFile: async (payload) => {
      writes.push(payload);
    },
  });

  assert.equal(result, true);
  assert.match(writes[0].text, /Chr01\t1\tdegap:gf_chr2_gap4@Chr2\tgf_chr2_gap4\t144525333\t\+\t1\t100\t1\t100/);
});

test("project export TSV fails instead of guessing missing origin id from ctg name", async () => {
  let state = createState({
    projectExport: {
      ...createState().projectExport,
      primaryCtgsByChr: { Chr01: [] },
      ctgsByChr: { Chr01: [] },
      finalPathByChr: {
        Chr01: {
          mode: "segments",
          chrName: "Chr01",
          segments: [
            {
              segmentId: "seg-1",
              type: "ctg",
              sourceKind: "assembly_ctg",
              assemblyCtgId: 99,
              datasetName: "degap",
              ctgName: "degap_gf_chr2_gap4@Chr2",
              overallLen: 144525333,
              start: 1,
              end: 100,
            },
          ],
        },
      },
    },
  });
  const host = {
    innerHTML: "",
    addEventListener() {},
    querySelectorAll() {
      return [];
    },
  };
  const store = {
    getState() {
      return state;
    },
    setState(nextState) {
      state = nextState;
    },
  };
  const writes = [];

  const result = await __test.runProjectExport(host, store, "tsv", {
    getExportTimestamp: () => "20260430205930",
    pickSaveFilePath: async () => "/exports/p1_project_path.tsv",
    writeFinalPathExportTextFile: async (payload) => {
      writes.push(payload);
    },
  });

  assert.equal(result, false);
  assert.equal(writes.length, 0);
  assert.equal(store.getState().projectExport.job.status, "error");
  assert.match(store.getState().projectExport.job.error, /Missing Origin ID/);
  assert.doesNotMatch(store.getState().projectExport.job.error, /gf_chr2_gap4/);
});

test("AGP remains available while the preview loads; All rejects a preview replaced in the directory picker", async () => {
  const h = exportHarness(loadedPreviewState(createState()));
  const state = h.store.getState();
  const menu = renderProjectExportPage({ ...state, projectPreview: { ...state.projectPreview, loading: true } });
  assert.match(menu, /data-project-export-action="agp">/);
  assert.match(menu, /data-preview-format="svg" data-preview-required disabled/);
  assert.match(menu, /data-project-export-action="all" data-preview-required disabled/);
  const result = await __test.runProjectExport(h.host, h.store, "all", {
    pickDirectoryPath: async () => {
      h.store.setState({ projectPreview: { ...state.projectPreview, cards: [...state.projectPreview.cards] } });
      return "/exports";
    },
    renderProjectPreviewPng: () => assert.fail("stale preview"),
  });
  assert.equal(result, false);
  assert.equal(h.store.getState().projectExport.job, null);
});

test("project export all writes one merged artifact per export type", async () => {
  const baseState = createState();
  let state = createState({
    projectExport: {
      ...baseState.projectExport,
      chromosomes: [{ chrName: "Chr01" }, { chrName: "Chr02" }],
      finalPathByChr: {
        ...baseState.projectExport.finalPathByChr,
        Chr02: {
          chrName: "Chr02",
          segments: [
            {
              segmentId: "seg-2",
              type: "ctg",
              sourceKind: "assembly_ctg",
              assemblyCtgId: 2,
              datasetName: "hifiasm",
              ctgName: "ptg2",
              originId: "ptg2",
              overallLen: 200,
              start: 1,
              end: 200,
            },
          ],
        },
      },
    },
  });
  const host = {
    innerHTML: "",
    addEventListener() {},
    querySelectorAll() {
      return [];
    },
  };
  const store = {
    getState() {
      return state;
    },
    setState(nextState) {
      state = nextState;
    },
  };
  const textWrites = [];
  const binaryWrites = [];
  const fastaExports = [];
  const agpExports = [];

  state = loadedPreviewState(state);
  const result = await __test.runProjectExport(host, store, "all", {
    getExportTimestamp: () => "20260430205930",
    pickDirectoryPath: async () => "/exports",
    renderProjectPreviewPng: async snapshot => {
      assert.equal(snapshot.cardBounds.length, 2);
      assert.match(snapshot.svgMarkup, />Final Path</);
      return "png-bytes";
    },
    writeFinalPathExportTextFile: async (payload) => {
      textWrites.push(payload);
    },
    writeFinalPathExportBinaryFile: async (payload) => {
      binaryWrites.push(payload);
    },
    exportProjectFinalPathAgp: async (payload) => { agpExports.push(payload); return { outputPaths: [payload.outputPath, payload.outputPath.replace(/\.agp$/, ".components.fa")] }; },
    exportProjectFinalPathFasta: async (payload) => {
      fastaExports.push(payload);
    },
  });

  assert.equal(result, true);
  assert.deepEqual(agpExports.map(item => item.outputPath), ["/exports/p1_project_path_20260430205930.agp"]);
  assert.equal(agpExports[0].includeComponents, true);
  assert.ok(store.getState().projectExport.job.completedOutputs.includes("/exports/p1_project_path_20260430205930.components.fa"));
  assert.deepEqual(agpExports[0].finalPathByChr, fastaExports[0].finalPathByChr);
  assert.deepEqual(binaryWrites.map((item) => item.outputPath), ["/exports/p1_project_path_20260430205930.png"]);
  assert.deepEqual(textWrites.map((item) => item.outputPath), [
    "/exports/p1_project_path_20260430205930.tsv",
  ]);
  assert.deepEqual(fastaExports.map((item) => item.outputPath), ["/exports/p1_project_path_20260430205930.fasta"]);
  assert.deepEqual(Object.keys(fastaExports[0].finalPathByChr), ["Chr01", "Chr02"]);
  assert.match(textWrites[0].text, /Chr01\t1\thifiasm:ptg1/);
  assert.match(textWrites[0].text, /Chr02\t1\thifiasm:ptg2/);
});

test("project export rejects stale log action without prompting", async () => {
  let state = createState();
  let prompted = false;
  const host = {
    innerHTML: "",
    addEventListener() {},
    querySelectorAll() {
      return [];
    },
  };
  const store = {
    getState() {
      return state;
    },
    setState(nextState) {
      state = nextState;
    },
  };

  const result = await __test.runProjectExport(host, store, "log", {
    pickSaveFilePath: async () => {
      prompted = true;
      return "/exports/should-not-run.log";
    },
    writeFinalPathExportTextFile: async () => {
      prompted = true;
    },
  });

  assert.equal(result, false);
  assert.equal(prompted, false);
});

test("project export all sends phased haplotypes to fasta and omits phased parent chr", async () => {
  const baseState = createState();
  let state = createState({
    initializer: {
      ...baseState.initializer,
      existingProjects: [
        {
          projectId: 7,
          projectName: "p1",
          primaryDatasetId: 1,
          supportDatasetIds: [],
          phasedAssemblyEnabled: true,
        },
      ],
    },
    projectExport: {
      ...baseState.projectExport,
      chromosomes: [{ chrName: "Chr01" }],
      phasedChrTracksByChr: {
        Chr01: [
          { phasedTrackId: 101, haplotypeKey: "A", label: "Chr01A", displayOrder: 1 },
          { phasedTrackId: 102, haplotypeKey: "B", label: "Chr01B", displayOrder: 2 },
        ],
      },
      finalPathByChr: {
        Chr01: {
          chrName: "Chr01",
          segments: [{ segmentId: "parent", type: "gap", gapSizeBp: 100 }],
        },
        Chr01A: {
          chrName: "Chr01A",
          segments: [{ segmentId: "hap-a", type: "gap", gapSizeBp: 100 }],
        },
        Chr01B: {
          chrName: "Chr01B",
          segments: [{ segmentId: "hap-b", type: "gap", gapSizeBp: 200 }],
        },
      },
    },
  });
  const host = {
    innerHTML: "",
    addEventListener() {},
    querySelectorAll() {
      return [];
    },
  };
  const store = {
    getState() {
      return state;
    },
    setState(nextState) {
      state = nextState;
    },
  };
  const fastaExports = [];

  const result = await __test.runProjectExport(host, store, "fasta", {
    getExportTimestamp: () => "20260430205930",
    pickSaveFilePath: async () => "/exports/p1_project_path.fasta",
    exportProjectFinalPathFasta: async (payload) => {
      fastaExports.push(payload);
    },
  });

  assert.equal(result, true);
  assert.deepEqual(Object.keys(fastaExports[0].finalPathByChr), ["Chr01A", "Chr01B"]);
});

test("project export final path preview uses the longest chr as the shared scale", () => {
  const html = renderLoadedPathOverview(createState({
    projectExport: {
      ...createState().projectExport,
      chromosomes: [{ chrName: "Chr02" }, { chrName: "Chr01" }],
      finalPathByChr: {
        Chr02: {
          chrName: "Chr02",
          segments: [
            {
              segmentId: "seg-2",
              type: "ctg",
              sourceKind: "assembly_ctg",
              assemblyCtgId: 2,
              ctgName: "ptg2",
              overallLen: 200,
              start: 1,
              end: 200,
            },
          ],
        },
        Chr01: {
          chrName: "Chr01",
          segments: [
            {
              segmentId: "seg-1",
              type: "ctg",
              sourceKind: "assembly_ctg",
              assemblyCtgId: 1,
              ctgName: "ptg1",
              overallLen: 100,
              start: 1,
              end: 100,
            },
          ],
        },
      },
    },
  }));
  const chr02Width = Number(html.match(/data-preview-chr="Chr02"[\s\S]*?data-final-path-kind="ctg"[\s\S]*?width:([0-9.]+)%;/)?.[1] || 0);
  const chr01Width = Number(html.match(/data-preview-chr="Chr01"[\s\S]*?data-final-path-kind="ctg"[\s\S]*?width:([0-9.]+)%;/)?.[1] || 0);

  assert.ok(chr02Width > 0);
  assert.ok(chr01Width > 0);
  assert.ok(Math.abs(chr02Width - 100) < 0.001);
  assert.ok(Math.abs((chr01Width / chr02Width) - 0.5) < 0.02);
  assert.match(html, /Final Path 200 bp/);
  assert.match(html, /Final Path 100 bp/);
});

test("project export final path preview clamps edge gap markers inside the track", () => {
  const html = renderLoadedPathOverview(createState({
    projectExport: {
      ...createState().projectExport,
      finalPathByChr: {
        Chr01: {
          chrName: "Chr01",
          segments: [
            {
              segmentId: "gap-start",
              type: "gap",
              gapSizeBp: 100,
            },
            {
              segmentId: "seg-1",
              type: "ctg",
              sourceKind: "assembly_ctg",
              assemblyCtgId: 1,
              ctgName: "ptg1",
              overallLen: 1000,
              start: 1,
              end: 1000,
            },
          ],
        },
      },
    },
  }));

  assert.match(html, /data-final-path-kind="gap"/);
  assert.match(html, /data-final-path-kind="ctg"/);
  const layouts = layoutProjectPreviewCard(loadedPreviewState(createState()).projectPreview.cards[0], 500).paths.values().next().value;
  assert.ok(layouts.every(part => part.x >= 0 && part.x + part.width <= 500));
  assert.doesNotMatch(html, /project-export-final-path-preview-gap-label|>GAP<\/span>/);
});

test("project export final path row jump switches to assembly chr and requests bottom scroll", () => {
  let state = createState({
    activeRoute: "projectExport",
    assembly: {
      finalPathTrackView: {},
      chromosomes: [{ chrName: "Chr01" }],
      selectedChrName: "Chr01",
      loading: false,
    },
  });
  const store = {
    getState() {
      return state;
    },
    setState(nextState) {
      state = nextState;
    },
  };

  assert.equal(__test.jumpToAssemblyChr(store, "Chr02"), true);
  assert.equal(state.activeRoute, "assembly");
  assert.equal(state.assembly.selectedChrName, "Chr01");
  assert.equal(state.assembly.previewRequestedChrName, "Chr02");
  assert.equal(state.assembly.activeTab, "assembly");
  assert.equal(state.assembly.projectExportScrollToBottom, true);
  assert.deepEqual(state.assembly.chromosomes, [{ chrName: "Chr01" }]);
});

test("project export final path row jump switches phased rows to the parent chr and active haplotype", () => {
  let state = createState({
    activeRoute: "projectExport",
    assembly: {
      finalPathTrackView: {},
      chromosomes: [{ chrName: "Chr01" }],
      selectedChrName: "Chr01",
      loading: false,
      activePhasedTrackKeyByChr: { Chr01: "A" },
      activeFinalPathKey: "A",
      activeFinalPathKeyByChr: { Chr01: "A" },
      projectExportScrollToBottom: false,
    },
    initializer: {
      existingProjects: [
        {
          projectId: 7,
          projectName: "p1",
          primaryDatasetId: 1,
          supportDatasetIds: [],
          phasedAssemblyEnabled: true,
        },
      ],
    },
    projectExport: {
      projectId: 7,
      phasedChrTracksByChr: {
        Chr01: [
          { phasedTrackId: 101, haplotypeKey: "A", label: "Chr01A", displayOrder: 1 },
          { phasedTrackId: 102, haplotypeKey: "B", label: "Chr01B", displayOrder: 2 },
        ],
      },
    },
  });
  const store = {
    getState() {
      return state;
    },
    setState(nextState) {
      state = nextState;
    },
  };

  assert.equal(
    __test.jumpToAssemblyChr(store, {
      selectedChrName: "Chr01B",
    }),
    true,
  );
  assert.equal(state.activeRoute, "assembly");
  assert.equal(state.assembly.selectedChrName, "Chr01");
  assert.equal(state.assembly.activePhasedTrackKey, "B");
  assert.equal(state.assembly.activePhasedTrackKeyByChr.Chr01, "B");
  assert.equal(state.assembly.activeFinalPathKey, "B");
  assert.equal(state.assembly.activeFinalPathKeyByChr.Chr01, "B");
  assert.equal(state.assembly.projectExportScrollToBottom, true);
});

test("project export final path row jump keeps clicked phased chr target instead of reusing previous final path", () => {
  let state = createState({
    activeRoute: "projectExport",
    assembly: {
      finalPathTrackView: {},
      chromosomes: [{ chrName: "Chr01" }],
      selectedChrName: "Chr01",
      loading: false,
      activePhasedTrackKeyByChr: { Chr01: "A" },
      activeFinalPathKey: "A",
      activeFinalPathKeyByChr: { Chr01: "A" },
    },
    initializer: {
      existingProjects: [
        {
          projectId: 7,
          projectName: "p1",
          primaryDatasetId: 1,
          supportDatasetIds: [],
          phasedAssemblyEnabled: true,
        },
      ],
    },
    projectExport: {
      ...createState().projectExport,
      phasedChrTracksByChr: {
        Chr01: [
          { phasedTrackId: 101, haplotypeKey: "A", label: "Chr01A", displayOrder: 1 },
        ],
        Chr02: [
          { phasedTrackId: 201, haplotypeKey: "A", label: "Chr02A", displayOrder: 1 },
          { phasedTrackId: 202, haplotypeKey: "B", label: "Chr02B", displayOrder: 2 },
        ],
      },
    },
  });
  const store = {
    getState() {
      return state;
    },
    setState(nextState) {
      state = nextState;
    },
  };

  assert.equal(
    __test.jumpToAssemblyChr(store, {
      parentChrName: "Chr02",
      chrName: "Chr02B",
      activePhasedTrackKey: "B",
    }),
    true,
  );
  assert.equal(state.activeRoute, "assembly");
  assert.equal(state.assembly.selectedChrName, "Chr01");
  assert.equal(state.assembly.previewRequestedChrName, "Chr02");
  assert.equal(state.assembly.activePhasedTrackKey, "B");
  assert.equal(state.assembly.activePhasedTrackKeyByChr.Chr02, "B");
  assert.equal(state.assembly.activeFinalPathKey, "B");
  assert.equal(state.assembly.activeFinalPathKeyByChr.Chr02, "B");
  assert.equal(state.assembly.activeFinalPathKeyByChr.Chr01, "A");
  assert.equal(state.assembly.projectExportScrollToBottom, true);
});

test("project export final path preview css is clickable and hides graph label spacer", () => {
  assert.match(
    componentsCss,
    /\.project-export-detail-section\s*\{[\s\S]*border:\s*1px solid var\(--theme-line,\s*#cdd6e0\);/,
  );
  assert.match(
    componentsCss,
    /\.project-export-detail-table td\s*\{[\s\S]*background:\s*var\(--surface-panel,\s*#fff\);/,
  );
  assert.match(
    componentsCss,
    /\.project-export-detail-filter-menu\s*\{[\s\S]*position:\s*absolute;/,
  );
  assert.match(
    componentsCss,
    /\.project-export-detail-filter\[open\] > summary::before\s*\{[\s\S]*border-bottom:\s*5px solid var\(--theme-strong-line,\s*#333\);/,
  );
  assert.match(
    componentsCss,
    /\.project-export-final-path-row:hover::after,\s*\.project-export-final-path-row:focus-visible::after\s*\{[^}]*border-color:\s*var\(--theme-line,\s*#7c9bbc\);/,
  );
  assert.match(
    componentsCss,
    /\.project-export-final-path-row-graph\s*\{[\s\S]*display:\s*flex;/,
  );
  assert.match(
    componentsCss,
    /\.project-export-final-path-preview-track\s*\{[^}]*min-height:\s*40px;/,
  );
  assert.match(
    componentsCss,
    /\.project-export-final-path-preview-length\s*\{[\s\S]*flex:\s*0 0 120px;/,
  );
  assert.match(
    componentsCss,
    /\.project-export-final-path-preview-ctg\s*\{[\s\S]*font-size:\s*var\(--font-graph-small\);/,
  );
  assert.match(
    componentsCss,
    /\.project-export-final-path-preview-ctg\s*\{[\s\S]*height:\s*16px;[\s\S]*line-height:\s*14px;/,
  );
  assert.match(
    componentsCss,
    /\.project-export-final-path-preview-ctg\.is-after-gap span\s*\{[\s\S]*padding-left:\s*10px;/,
  );
  assert.match(
    componentsCss,
    /\.project-export-final-path-preview-ctg\.is-label-hidden span\s*\{[\s\S]*visibility:\s*hidden;/,
  );
  assert.match(
    componentsCss,
    /\.project-export-final-path-preview-gap\s*\{[\s\S]*z-index:\s*3;/,
  );
});

test("project export preview fills the card height without a nested frame", () => {
  const rowRule = componentsCss.match(/\.project-export-final-path-row\s*\{([^}]*)\}/)?.[1] || "";
  const graphRule = componentsCss.match(/\.project-export-final-path-row-graph\s*\{([^}]*)\}/)?.[1] || "";
  const trackRule = componentsCss.match(/\.project-export-final-path-preview-track\s*\{([^}]*)\}/)?.[1] || "";

  assert.match(rowRule, /padding:\s*0 10px;/);
  assert.match(rowRule, /border:\s*1px solid var\(--border-subtle, #dbe3ec\);/);
  assert.match(graphRule, /align-self:\s*stretch;/);
  assert.match(graphRule, /align-items:\s*center;/);
  assert.match(trackRule, /align-self:\s*stretch;/);
  assert.match(trackRule, /min-height:\s*40px;/);
  assert.match(trackRule, /height:\s*auto;/);
  assert.match(trackRule, /border:\s*0;/);
  assert.match(trackRule, /border-radius:\s*0;/);
  assert.match(trackRule, /background:\s*var\(--surface-panel,\s*#fff\);/);

  for (const selector of ["ctg", "gap"]) {
    const rule = componentsCss.match(new RegExp(`\\.project-export-final-path-preview-${selector}\\s*\\{([^}]*)\\}`))?.[1] || "";
    assert.match(rule, /top:\s*calc\(50% - 8px\);/);
    assert.match(rule, /height:\s*16px;/);
  }
});

test("project export hover and focus ring stays above the preview without intercepting input", () => {
  const rowRule = componentsCss.match(/\.project-export-final-path-row\s*\{([^}]*)\}/)?.[1] || "";
  const ringRule = componentsCss.match(/\.project-export-final-path-row::after\s*\{([^}]*)\}/)?.[1] || "";
  const activeRowRule = componentsCss.match(/\.project-export-final-path-row:hover,\s*\.project-export-final-path-row:focus-visible\s*\{([^}]*)\}/)?.[1] || "";
  const activeRingRule = componentsCss.match(/\.project-export-final-path-row:hover::after,\s*\.project-export-final-path-row:focus-visible::after\s*\{([^}]*)\}/)?.[1] || "";

  assert.match(rowRule, /position:\s*relative;/);
  assert.match(rowRule, /isolation:\s*isolate;/);
  assert.match(ringRule, /content:\s*"";/);
  assert.match(ringRule, /position:\s*absolute;/);
  assert.match(ringRule, /inset:\s*-1px;/);
  assert.match(ringRule, /border:\s*2px solid transparent;/);
  assert.match(ringRule, /border-radius:\s*inherit;/);
  assert.match(ringRule, /pointer-events:\s*none;/);
  assert.doesNotMatch(activeRowRule, /box-shadow:/);
  assert.match(activeRingRule, /border-color:\s*var\(--theme-line,\s*#7c9bbc\);/);

  const ringZIndex = Number(ringRule.match(/z-index:\s*(\d+);/)?.[1] || 0);
  for (const selector of ["ctg", "gap"]) {
    const rule = componentsCss.match(new RegExp(`\\.project-export-final-path-preview-${selector}\\s*\\{([^}]*)\\}`))?.[1] || "";
    const contentZIndex = Number(rule.match(/z-index:\s*(\d+);/)?.[1] || 0);
    assert.ok(ringZIndex > contentZIndex, `${selector} must stay below the interaction ring`);
  }
});

test("project export final path preview hides labels that cannot fit fully", () => {
  function createCtgNode(labelWidth, visibleWidth) {
    const classes = new Set();
    return {
      classes,
      classList: {
        add(value) {
          classes.add(value);
        },
        remove(value) {
          classes.delete(value);
        },
      },
      querySelector(selector) {
        return selector === "span"
          ? { scrollWidth: labelWidth, clientWidth: visibleWidth }
          : null;
      },
    };
  }
  const clippedNode = createCtgNode(80, 40);
  const fittingNode = createCtgNode(40, 80);

  __test.syncProjectExportPreviewLabels({
    querySelectorAll(selector) {
      return selector === ".project-export-final-path-preview-ctg" ? [clippedNode, fittingNode] : [];
    },
  });

  assert.equal(clippedNode.classes.has("is-label-hidden"), true);
  assert.equal(fittingNode.classes.has("is-label-hidden"), false);
});

test("project export detail filter syncs mixed all-checkbox state", () => {
  const allInput = {
    dataset: { projectExportDetailFilterState: "mixed" },
    indeterminate: false,
  };

  __test.syncProjectExportDetailFilterControls({
    querySelectorAll() {
      return [allInput];
    },
  });

  assert.equal(allInput.indeterminate, true);
});


test("detail card defaults collapsed and remembers expansion while preserving its data", async () => {
  let state = createState();
  state.projectExport.finalPathByChr.Chr01.segments.push({
    segmentId: "support-1", type: "ctg", assemblyCtgId: 2, datasetName: "assembly",
    ctgName: "contig_40", originId: "contig_40", overallLen: 1000, start: 1, end: 500,
  });
  state.projectExport.detailTableFilters = { chr: ["Chr01"] };
  state.projectExport.detailTableSort = { key: "length_bp", direction: "desc" };
  const before = structuredClone(state.projectExport);
  const listeners = new Map();
  let focused = 0;
  const button = { focus() { focused += 1; } };
  const host = {
    innerHTML: renderProjectExportPage(state),
    addEventListener(type, handler) { listeners.set(type, [...(listeners.get(type) || []), handler]); },
    querySelectorAll() { return []; },
    querySelector() { return button; },
  };
  const store = { getState: () => state, setState(next) { state = next; } };
  bindProjectExportPage(host, store);
  assert.match(host.innerHTML, /id="project-export-detail-title">组装明细/);
  assert.match(host.innerHTML, /aria-expanded="false"[\s\S]*?展开/);
  assert.match(host.innerHTML, /id="project-export-detail-body"[^>]* hidden/);
  const click = async () => {
    for (const handler of listeners.get("click")) await handler({ target: { closest(selector) {
      return selector === "[data-project-export-detail-toggle]" ? button : null;
    } } });
  };
  await click();
  assert.equal(state.projectExport.detailTableCollapsed, false);
  assert.doesNotMatch(host.innerHTML, /id="project-export-detail-body"[^>]* hidden/);
  assert.match(host.innerHTML, /aria-expanded="true"[\s\S]*?收起/);
  assert.doesNotMatch(renderProjectExportPage(state), /id="project-export-detail-body"[^>]* hidden/);
  await click();
  assert.equal(state.projectExport.detailTableCollapsed, true);
  assert.match(host.innerHTML, /id="project-export-detail-body"[^>]* hidden/);
  assert.equal(focused, 2);
  assert.deepEqual(state.projectExport.detailTableFilters, before.detailTableFilters);
  assert.deepEqual(state.projectExport.detailTableSort, before.detailTableSort);
  assert.deepEqual(state.projectExport.finalPathByChr, before.finalPathByChr);
});


test("project export preview tags both gaps and contigs for shared minimum-pixel layout", () => {
  const value = createState();
  value.projectExport.finalPathByChr = { Chr01: { mode: "segments", chrName: "Chr01", segments: [
    { type: "ctg", assemblyCtgId: 1, datasetName: "primary", ctgName: "long", overallLen: 1000000, start: 1, end: 1000000 },
    { type: "gap", gapSizeBp: 1 },
    { type: "ctg", assemblyCtgId: 2, datasetName: "primary", ctgName: "tiny", overallLen: 1, start: 1, end: 1 },
  ] } };
  const output = renderLoadedPathOverview(value);
  assert.match(output, /data-final-path-strip="1"/);
  assert.match(output, /data-final-path-kind="gap" data-final-path-length="1"/);
  assert.match(output, /data-final-path-kind="ctg" data-final-path-length="1"/);
  assert.doesNotMatch(output, /data-final-path-gap-label|>GAP<\/span>/);
});


function exportDeferred() { let resolve, reject; const promise = new Promise((r, j) => { resolve = r; reject = j; }); return { promise, resolve, reject }; }
function exportHarness(initial = createState()) {
  let state = { ...initial, activeRoute: "projectExport" }, paints = 0;
  const listeners = new Set();
  const host = { addEventListener() {}, querySelectorAll: () => [], querySelector: () => null,
    get innerHTML() { return ""; }, set innerHTML(_html) { paints++; } };
  const store = { getState: () => state, setState: patch => { state = { ...state, ...patch }; listeners.forEach(fn => fn()); },
    subscribe: fn => { listeners.add(fn); return () => listeners.delete(fn); } };
  return { host, store, get paints() { return paints; }, get subscriptions() { return listeners.size; } };
}
const exportDataDeps = paths => ({ getProjectOverviewSources: async () => overviewSources(),
  getProjectAssemblyViewState: async () => ({ finalPathByChr: paths }), getGrtProjectView: async () => ({}) });

test("background export completes its original snapshot without overwriting another project's job, and restores its result on return", async () => {
  const h = exportHarness(), a = h.store.getState(), started = exportDeferred(), writing = exportDeferred(), writes = [];
  const running = __test.runProjectExport(h.host, h.store, "tsv", {
    getExportTimestamp: () => "20261028030000", resolveProjectExportTarget: async () => "/exports/A.tsv",
    writeFinalPathExportTextFile: async payload => { writes.push(payload); started.resolve(); await writing.promise; },
  });
  await started.promise;
  const bJob = { projectName: "B", status: "running", marker: "must remain B" };
  h.store.setState({ session: { workspacePath: "/b", projectId: 8, projectName: "B" },
    projectExport: { projectId: 8, workspacePath: "/b", loaded: true, job: bJob } });
  const bData = h.store.getState().projectExport, paints = h.paints;
  writing.resolve(); assert.equal(await running, true);
  assert.equal(h.store.getState().projectExport, bData); assert.equal(h.store.getState().projectExport.job, bJob);
  assert.equal(h.paints, paints, "A completion cannot repaint B");
  assert.equal(writes.length, 1); assert.match(writes[0].text, /Chr01/);
  h.store.setState({ ...a, projectExport: { projectId: null, loaded: false, loading: false } });
  assert.equal(currentProjectExportJob(h.store).status, "success");
  const loading = __test.loadProjectExportData(h.host, h.store, exportDataDeps(a.projectExport.finalPathByChr));
  assert.equal(h.store.getState().projectExport.job.status, "success");
  assert.equal(await loading, true);
  assert.deepEqual(h.store.getState().projectExport.job.completedOutputs, ["/exports/A_20261028030000.tsv"]);
});

test("one running export per project prevents duplicate pickers/writers without blocking other project ownership", async () => {
  const h = exportHarness(), started = exportDeferred(), writing = exportDeferred(); let picks = 0, writes = 0;
  const deps = { resolveProjectExportTarget: async () => { picks++; return "/exports/snapshot.tsv"; },
    writeFinalPathExportTextFile: async () => { writes++; started.resolve(); await writing.promise; } };
  const first = __test.runProjectExport(h.host, h.store, "tsv", deps); await started.promise;
  assert.equal(await __test.runProjectExport(h.host, h.store, "tsv", deps), false);
  assert.equal(picks, 1); assert.equal(writes, 1); writing.resolve(); assert.equal(await first, true);
});

test("project data generations reject obsolete success/failure after A-B-A, without mixing local paths or repainting", async () => {
  for (const fail of [false, true]) {
    const h = exportHarness(), original = h.store.getState(), firstList = exportDeferred();
    const first = __test.loadProjectExportData(h.host, h.store, { ...exportDataDeps({ Old: { chrName: "Old", segments: [] } }),
      getProjectOverviewSources: () => firstList.promise });
    h.store.setState({ session: { workspacePath: "/b", projectId: 8 } });
    h.store.setState({ ...original, projectExport: { projectId: null, loaded: false } });
    const second = __test.loadProjectExportData(h.host, h.store, exportDataDeps({ Fresh: { chrName: "Fresh", mode: "segments", segments: [] } }));
    assert.equal(await second, true); const current = h.store.getState(), paints = h.paints;
    if (fail) firstList.reject(Error("obsolete failure")); else firstList.resolve(overviewSources());
    assert.equal(await first, false); assert.equal(h.store.getState(), current); assert.equal(h.paints, paints);
    assert.equal(current.projectExport.error, ""); assert.equal(current.projectExport.finalPathByChr.Old, undefined);
    assert.ok(current.projectExport.finalPathByChr.Fresh);
  }
});

function mutateProjectData(store, command = "bootstrap_project_assembly") {
  const state = store.getState(), args = { workspaceRoot: state.session.workspacePath, projectId: state.session.projectId };
  const operation = beginPreviewContentOperation(command, args);
  finishPreviewContentOperation(operation, command, {}, true);
}
const freshOverviewPaths = () => ({ Fresh: { chrName: "Fresh", mode: "segments", segments: [
  { segmentId: "fresh", type: "ctg", assemblyCtgId: 2, datasetName: "hifiasm", ctgName: "fresh_ctg", originId: "fresh_origin", overallLen: 1000, start: 1, end: 500 },
] } });

test("Project preload invalidates after bootstrap/content mutation and reloads rather than retaining a pre-bootstrap empty path", async () => {
  const h = exportHarness();
  h.store.setState({ activeRoute: "importer", projectExport: { ...h.store.getState().projectExport, chromosomes: [], finalPathByChr: {} } });
  assert.match(renderProjectPathOverview(h.store.getState()), /data-overview-preview/);
  const job = { status: "running", marker: "keep existing snapshot job" };
  h.store.setState({ projectExport: { ...h.store.getState().projectExport, job } });
  mutateProjectData(h.store);
  let reads = 0;
  const root = { addEventListener() {}, querySelectorAll: () => [], querySelector: selector => selector === "[data-project-path-overview]"
    ? { dataset: { projectPathOverview: JSON.stringify(["/tmp/ws", 7]) } } : null };
  bindProjectPathOverview(root, h.store, { ...exportDataDeps(freshOverviewPaths()), getProjectOverviewSources: async () => { reads++; return overviewSources(); } });
  for (let i = 0; i < 30 && h.store.getState().projectExport.loading; i++) await new Promise(resolve => setImmediate(resolve));
  const data = h.store.getState().projectExport;
  assert.equal(reads, 1); assert.equal(data.loaded, true); assert.equal(data.job, job);
  assert.equal(data.mutationStamp, previewMutationStamp({ workspaceRoot: "/tmp/ws", projectId: 7 }));
  assert.match(renderLoadedPathOverview(h.store.getState()), /data-preview-chr="Fresh"/);
  assert.equal(h.subscriptions, 1);
  for (let i = 0; i < 5; i++) h.store.setState({ projectExport: { ...h.store.getState().projectExport, job: { ...job, currentStep: String(i) } } });
  assert.equal(reads, 1, "job progress cannot reload content with an unchanged mutation stamp");
  mutateProjectData(h.store, "auto_assign_chr");
  h.store.setState({ assembly: { ...h.store.getState().assembly, summary: "mutation finished while Project stays open" } });
  for (let i = 0; i < 30 && h.store.getState().projectExport.loading; i++) await new Promise(resolve => setImmediate(resolve));
  assert.equal(reads, 2, "a completed mutation updates the mounted path surface without requiring route reentry");
  releaseProjectPathOverview(root); assert.equal(h.subscriptions, 0);
  mutateProjectData(h.store); h.store.setState({ assembly: { ...h.store.getState().assembly } });
  assert.equal(reads, 2, "unmounted surfaces have no retained data subscription");
});

test("data responses spanning a content mutation are discarded and retried before any loaded publication", async () => {
  const h = exportHarness(), first = exportDeferred(), published = [];
  const originalSet = h.store.setState; h.store.setState = patch => {
    originalSet(patch); if (patch.projectExport?.loaded) published.push(Object.keys(patch.projectExport.finalPathByChr));
  };
  let reads = 0, views = 0;
  const loading = __test.loadProjectExportData(h.host, h.store, { ...exportDataDeps({}),
    getProjectOverviewSources: async () => { reads++; return reads === 1 ? first.promise : overviewSources(); },
    getProjectAssemblyViewState: async () => ({ finalPathByChr: ++views === 1 ? { Old: { chrName: "Old", segments: [] } } : freshOverviewPaths() }),
  });
  mutateProjectData(h.store, "auto_assign_chr"); first.resolve(overviewSources());
  assert.equal(await loading, true); assert.equal(reads, 2);
  assert.deepEqual(published, [["Fresh"]]);
  assert.equal(h.store.getState().projectExport.finalPathByChr.Old, undefined);
});

test("continuous content mutation settles with a bounded retry/error and can be explicitly refreshed", async () => {
  const h = exportHarness(); let reads = 0;
  assert.equal(await __test.loadProjectExportData(h.host, h.store, { ...exportDataDeps(freshOverviewPaths()),
    getProjectOverviewSources: async () => { reads++; mutateProjectData(h.store, "auto_orient_contigs"); return overviewSources(); },
  }), false);
  assert.equal(reads, 3); assert.equal(h.store.getState().projectExport.loading, false);
  assert.match(h.store.getState().projectExport.error, /组装内容发生变化/);
  assert.equal(await __test.loadProjectExportData(h.host, h.store, exportDataDeps(freshOverviewPaths())), true);
  assert.equal(h.store.getState().projectExport.error, "");
});

test("export entry requires the same content freshness as the composite surface, not just matching project identity", async () => {
  const h = exportHarness(); mutateProjectData(h.store, "run_ctg_editor_action");
  let reads = 0; const outputs = [];
  const result = await __test.runProjectExport(h.host, h.store, "tsv", { ...exportDataDeps(freshOverviewPaths()),
    getProjectOverviewSources: async () => { reads++; return overviewSources(); },
    resolveProjectExportTarget: async () => "/output/fresh.tsv",
    writeFinalPathExportTextFile: async payload => outputs.push(payload.text),
  });
  assert.equal(result, true, h.store.getState().projectExport.job?.error); assert.equal(reads, 1);
  assert.match(outputs[0], /fresh_ctg/); assert.doesNotMatch(outputs[0], /ptg1/);
});

test("Overview progress patches only the summary and neither renders nor replaces its independent Preview owner", () => {
  let value = createState(), previewReadsForbidden = false, previewsBound = 0, replaced = 0, parsed = "";
  const scoped = new Proxy(value, { get(target, key) { if (previewReadsForbidden && key === "projectPreview") assert.fail("summary patches must not render/read Preview models"); return target[key]; } });
  const preview = { addEventListener() {} }, nextSummary = {}, summary = { querySelectorAll: () => [], replaceWith(next) { assert.equal(next, nextSummary); replaced++; } };
  const page = { dataset: { overviewProject: JSON.stringify(["/tmp/ws", 7]) }, querySelector: selector => selector === "[data-overview-summary]" ? summary : null };
  const host = { addEventListener() {}, querySelectorAll: () => [],
    querySelector: selector => selector === "[data-overview-project]" ? page : selector === "[data-overview-summary]" ? summary : selector === "[data-overview-preview]" ? preview : null,
    set innerHTML(_html) { assert.fail("progress must not replace the composite route"); },
    ownerDocument: { createElement: () => ({ content: { querySelector: () => nextSummary }, set innerHTML(html) { parsed = html; } }) } };
  const store = { getState: () => scoped, setState() { assert.fail("already-fresh bind/paint should not mutate data"); } };
  bindProjectExportPage(host, store, { bindProjectPreviewPage() { previewsBound++; } });
  previewReadsForbidden = true;
  __test.rerender(host, store);
  assert.equal(replaced, 1); assert.equal(previewsBound, 1); assert.equal(host.querySelector("[data-overview-preview]"), preview);
  assert.match(parsed, /data-overview-summary/); assert.doesNotMatch(parsed, /data-overview-preview|project-preview-page/);
});


test("Export image submenu dispatches the chosen format without navigating or repainting", async () => {
  const value = createState();
  value.projectPreview = { loaded: true, modelVersion: PREVIEW_MODEL_VERSION, key: previewProjectKey(value),
    mutationStamp: previewMutationStamp({ workspaceRoot: value.session.workspacePath, projectId: value.session.projectId }),
    localSignature: previewOverrideSignature({}, {}), savedPathSignatures: {},
    cards: buildProjectPreviewModel({ chromosomes: [{ chrName: "Chr01", chrLength: 1000 }],
      ctgs: [{ assemblyCtgId: 1, name: "ptg1", datasetName: "hifiasm", totalLength: 1000, assignedChrName: "Chr01", anchorStart: 0 }],
      finalPathByChr: { Chr01: { segments: [{ type: "ctg", assemblyCtgId: 1, datasetName: "hifiasm", start: 1, end: 1000 }] } } }) };
  const h = exportHarness(value), listeners = new Map(), writes = [];
  const button = { disabled: true, dataset: { previewFormat: "png" }, closest: selector => selector === "[data-preview-format]" ? button : null };
  h.host.addEventListener = (name, fn) => listeners.set(name, [...(listeners.get(name) || []), fn]);
  h.host.querySelectorAll = selector => selector === "[data-preview-required]" ? [button] : [];
  bindProjectExportPage(h.host, h.store, { preview: {
    pickSaveFilePath: async options => {
      assert.deepEqual(options.filters, [{ name: "PNG", extensions: ["png"] }]); return "D:/all-chromosomes";
    },
    renderProjectPreviewPng: async snapshot => { assert.match(snapshot.svgMarkup, />Chr01</); return "PNG"; },
    writeFinalPathExportBinaryFile: async args => writes.push(args),
  } });
  assert.equal(button.disabled, false);
  for (const listener of listeners.get("click") || []) await listener({ target: button });
  assert.equal(writes.length, 1); assert.equal(writes[0].outputPath, "D:/all-chromosomes.png");
  assert.equal(h.store.getState().activeRoute, "projectExport"); assert.equal(h.paints, 0);
});

for (const locale of ["zh", "en"]) test(`Project integrates statistics and preview without duplicate nameplates (${locale})`, () => {
  const html = renderProjectExportPage(createState({ locale }));
  assert.doesNotMatch(html, /project-export-identity|project-export-head|project-export-summary-line|project-preview-heading/);
  assert.match(html, locale === "zh" ? /<h3>装配统计<\/h3>/ : /<h3>Assembly statistics<\/h3>/);
  assert.match(html, /project-preview-toolbar[\s\S]*data-project-export-toggle[\s\S]*data-overview-preview/);
  assert.doesNotMatch(html, /data-preview-download|data-project-export-action="png"/);
});

test("Project statistics has a compact two-measure surface and stacks on narrow layouts", () => {
  assert.match(componentsCss, /\.project-assembly-statistics \.project-export-grid[^}]*gap: 0/);
  assert.match(componentsCss, /@media \(max-width: 900px\)[\s\S]*\.project-assembly-statistics \.project-export-grid[^}]*grid-template-columns: minmax\(0, 1fr\)/);
  assert.match(componentsCss, /\.project-preview-toolbar \.project-export-actions[^}]*margin-left: auto/);
  assert.match(componentsCss, /\[data-project-export-toggle\]:focus-visible[^}]*outline: 2px solid/);
});

test("overview loads one shared summary and never asks for per-chromosome Assembly evidence", async () => {
  const h = exportHarness();
  const calls = [];
  const oldEvidence = () => assert.fail("Overview must not request full Assembly evidence");
  const sources = overviewSources({ items: Array.from({ length: 10 }, (_, i) => ({ chrName: `Chr${i + 1}` })) }, [
    { assemblyCtgId: 41, assignedChrName: "Chr1", datasetId: 2, derivedTargetDatasetId: 1, name: "derived", totalLength: 100 },
  ], [41]);
  assert.equal(await __test.loadProjectExportData(h.host, h.store, {
    getProjectOverviewSources: async args => { calls.push(["sources", args]); return sources; },
    getProjectAssemblyViewState: async args => { calls.push(["view", args]); return { finalPathByChr: {} }; },
    getGrtProjectView: async args => { calls.push(["baseline", args]); return {}; },
    listProjectChromosomes: oldEvidence, listChrViewCtgs: oldEvidence, listPhasedChrTracks: oldEvidence,
  }), true);
  assert.deepEqual(calls.map(([name]) => name), ["sources", "view", "baseline"]);
  assert.equal(h.store.getState().projectExport.ctgsByChr.Chr1[0], sources.ctgs[0]);
  assert.equal(h.store.getState().projectExport.primaryCtgsByChr.Chr1[0], sources.ctgs[0]);
});

test("invalid summary responses settle with an error rather than exposing empty overview data", async () => {
  const h = exportHarness();
  assert.equal(await __test.loadProjectExportData(h.host, h.store, {
    getProjectOverviewSources: async () => ({ items: [] }),
  }), false);
  assert.equal(h.store.getState().projectExport.loaded, false);
  assert.equal(h.store.getState().projectExport.loading, false);
  assert.match(h.store.getState().projectExport.error, /Invalid project overview source payload/);
});

test("Project details stay hidden as a whole even with saved expansion, without losing filters, data or exports", () => {
  const state = createState();
  state.projectExport.finalPathByChr.Chr01.segments.push({
    type: "ctg", assemblyCtgId: 2, datasetName: "aux", ctgName: "support", originId: "support", start: 1, end: 500, overallLen: 500,
  });
  state.projectExport.detailTableCollapsed = false;
  state.projectExport.detailTableFilters = { chr: ["Chr01"] };
  const before = JSON.stringify(state), html = renderProjectExportPage(state);
  assert.match(html, /class="project-assembly-statistics" hidden/);
  assert.match(html, /class="project-export-detail-section" hidden aria-labelledby="project-export-detail-title"/);
  for (const action of ["agp", "tsv", "fasta", "all"]) assert.ok(html.includes(`data-project-export-action="${action}"`));
  assert.doesNotMatch(html, /data-project-export-action="log"/);
  assert.equal(JSON.stringify(state), before);
});

test("project export all sends phased haplotypes to agp and omits phased parent chr", async () => {
  const baseState = createState();
  let state = createState({
    initializer: {
      ...baseState.initializer,
      existingProjects: [
        {
          projectId: 7,
          projectName: "p1",
          primaryDatasetId: 1,
          supportDatasetIds: [],
          phasedAssemblyEnabled: true,
        },
      ],
    },
    projectExport: {
      ...baseState.projectExport,
      chromosomes: [{ chrName: "Chr01" }],
      phasedChrTracksByChr: {
        Chr01: [
          { phasedTrackId: 101, haplotypeKey: "A", label: "Chr01A", displayOrder: 1 },
          { phasedTrackId: 102, haplotypeKey: "B", label: "Chr01B", displayOrder: 2 },
        ],
      },
      finalPathByChr: {
        Chr01: {
          chrName: "Chr01",
          segments: [{ segmentId: "parent", type: "gap", gapSizeBp: 100 }],
        },
        Chr01A: {
          chrName: "Chr01A",
          segments: [{ segmentId: "hap-a", type: "gap", gapSizeBp: 100 }],
        },
        Chr01B: {
          chrName: "Chr01B",
          segments: [{ segmentId: "hap-b", type: "gap", gapSizeBp: 200 }],
        },
      },
    },
  });
  const host = {
    innerHTML: "",
    addEventListener() {},
    querySelectorAll() {
      return [];
    },
  };
  const store = {
    getState() {
      return state;
    },
    setState(nextState) {
      state = nextState;
    },
  };
  const agpExports = [];

  const result = await __test.runProjectExport(host, store, "agp", {
    getExportTimestamp: () => "20260430205930",
    pickSaveFilePath: async () => "/exports/p1_project_path.agp",
    exportProjectFinalPathAgp: async (payload) => {
      agpExports.push(payload); return { outputPaths: [payload.outputPath, payload.outputPath.replace(/\.agp$/, ".components.fa")] };
    },
  });

  assert.equal(result, true);
  assert.deepEqual(Object.keys(agpExports[0].finalPathByChr), ["Chr01A", "Chr01B"]);
});


test("project AGP menu and all-export plan remain available without FASTA", async () => {
  const state = createState();
  state.initializer.datasets.forEach(d => { d.fastaAvailable = false; });
  const html = renderProjectExportPage(state);
  assert.match(html, /组装结构（仅 AGP）/);
  assert.doesNotMatch(html, /\.components\.fa/);
  const steps = __test.planProjectExportSteps({ kind: "all", baseName: "project", targetPath: "/out", canExportFasta: false });
  assert.ok(steps.some(step => step.kind === "agp" && step.outputPath === "/out/project.agp"));
  assert.ok(!steps.some(step => step.kind === "fasta"));
  let options;
  await __test.resolveProjectExportTarget({ state: {}, kind: "agp", baseName: "project", deps: {
    pickSaveFilePath: async value => { options = value; return "/out/project.agp"; },
  } });
  assert.deepEqual(options, { defaultPath: "project.agp", filters: [{ name: "AGP", extensions: ["agp"] }] });
});


test("Home export button uses a text-fitting horizontal layout like Import and Open", () => {
  for (const selector of [
    ".projects-page .project-header-actions .final-path-export-toggle",
    ".project-preview-toolbar .final-path-export-toggle",
  ]) {
    const rule = componentsCss.slice(componentsCss.indexOf(`${selector} {`)).split("}")[0];
    assert.match(rule, /display: inline-flex;/);
    assert.match(rule, /align-items: center;/);
    assert.match(rule, /gap: 8px;/);
    assert.match(rule, /width: auto;/);
    assert.match(rule, /white-space: nowrap;/);
  }
});


test("Light user-backbone Overview separates axes and uses intake order even for numeric chromosome names", () => {
  const state = createState(); state.locale = "en";
  const pe = state.projectExport, order = ["Chr10", "Chr02"], original = pe.finalPathByChr.Chr01;
  pe.finalPathByChr = Object.fromEntries([...order].reverse().map(chrName => [chrName, {...original, chrName}]));
  pe.chromosomes = [...order].reverse().map(chrName => ({chrName}));
  pe.grtProjectView = {recipe:{schemaVersion:"6"}, backbone:{entry:{backbone_mode:"user_supplied",entry_mode:"C",reference_mode:"external",comparison:{label:"external comparison"},target_order:order},comparison:{target_records:[],views:[]},fasta_available:false}};
  const html = renderProjectExportPage(state);
  assert.match(html,/Input backbone \(LGZ repair not run\)/); assert.match(html,/External comparison reference/);
  assert.match(html,/data-project-export-action="agp"/); assert.doesNotMatch(html,/data-project-export-action="fasta"|\.components\.fa/);
  assert.deepEqual(__test.getFinalPathPreviewEntries(state).map(row=>row.chrName),order);
});

test("loadProjectExportData merges untouched GRT baseline chromosomes beneath partial saved finalPathByChr and preserves explicit empty edits", async () => {
  let state = {
    locale: "zh",
    activeRoute: "project",
    session: { workspacePath: "/tmp/ws", projectId: 7, projectName: "p1" },
    initializer: {
      datasets: [
        { datasetId: 11, name: "DS1", label: "DS1" },
        { datasetId: 22, name: "DS2", label: "DS2" },
      ],
      existingProjects: [{ projectId: 7, name: "p1", primaryDatasetId: 11, supportDatasetIds: [22] }],
    },
    assembly: {
      selectedChrName: "",
      finalPathByChr: {},
      grtProjectView: {},
      hiddenPrimaryCtgIds: [],
      hiddenPrimaryCtgIdsByChr: {},
    },
    projectExport: {
      loading: false,
      loaded: false,
      error: "",
      projectId: 7,
      workspacePath: "/tmp/ws",
      chromosomes: [],
      finalPathByChr: {},
      grtProjectView: {},
    },
  };
  const store = {
    getState: () => state,
    setState: (next) => { state = next; },
  };
  const host = {
    innerHTML: "",
    addEventListener() {},
    querySelectorAll() { return []; },
  };

  const loaded = await __test.loadProjectExportData(host, store, {
    getProjectOverviewSources: async () => overviewSources({
      items: [{ chrName: "A01" }, { chrName: "A02" }, { chrName: "C07" }],
      unplacedCtgCount: 0,
      unplacedBp: 0,
    }),
    getProjectAssemblyViewState: async () => ({
      finalPathByChr: {
        A01: { mode: "segments", chrName: "A01", segments: [] },
        C07: {
          mode: "segments",
          chrName: "C07",
          segments: [{
            segmentId: "c07-refined",
            type: "ctg",
            assemblyCtgId: 88,
            datasetName: "DS1",
            ctgName: "tig_c07_ext",
            originId: "tig_c07_ext",
            overallLen: 6000,
            start: 1,
            end: 6000,
          }],
        },
      },
      hiddenPrimaryCtgIds: [],
      hiddenPrimaryCtgIdsByChr: {},
    }),
    getGrtProjectView: async () => ({
      final_path_by_chr: {
        A01: {
          chr: "A01",
          q4_length: 3000,
          q4_sha256: "sha-a01",
          segments: [{
            segment_id: "a01-base",
            kind: "source",
            length: 3000,
            source_length: 3000,
            source: { dataset: "DS1", contig: "tig_a01", start: 1, end: 3000, orientation: "+" },
          }],
        },
        A02: {
          chr: "A02",
          q4_length: 4000,
          q4_sha256: "sha-a02",
          segments: [{
            segment_id: "a02-base",
            kind: "source",
            length: 4000,
            source_length: 4000,
            source: { dataset: "DS2", contig: "tig_a02", start: 1, end: 4000, orientation: "+" },
          }],
        },
        C07: {
          chr: "C07",
          q4_length: 5000,
          q4_sha256: "sha-c07",
          segments: [{
            segment_id: "c07-base",
            kind: "source",
            length: 5000,
            source_length: 5000,
            source: { dataset: "DS1", contig: "tig_c07", start: 1, end: 5000, orientation: "+" },
          }],
        },
      },
    }),
  });

  assert.equal(loaded, true);
  assert.deepEqual(Object.keys(state.projectExport.finalPathByChr).sort(), ["A01", "A02", "C07"]);
  assert.deepEqual(state.projectExport.finalPathByChr.A01.segments, []);
  assert.equal(state.projectExport.finalPathByChr.A02.segments[0].segmentId, "a02-base");
  assert.equal(state.projectExport.finalPathByChr.C07.segments[0].segmentId, "c07-refined");
});
