import test from "node:test";
import assert from "node:assert/strict";

import { renderFinalPathCard, renderFinalPathGraph } from "../final-path-card.js";
import { buildViewportScopedSvgMarkup } from "../final-path-export-runtime.js";
import { buildFinalPathReferenceLocatorTupleKey } from "../final-path-reference.js";
import { renderDegapJobCard, renderDegapRuntime } from "../degap-card.js";
import { readStylesheetTree } from "../../../../styles/__tests__/style-test-support.mjs";

function createDeps() {
  return {
    escapeHtml(value) {
      return String(value)
        .replaceAll("&", "&amp;")
        .replaceAll("<", "&lt;")
        .replaceAll(">", "&gt;");
    },
    escapeAttr(value) {
      return String(value)
        .replaceAll("&", "&amp;")
        .replaceAll('"', "&quot;")
        .replaceAll("<", "&lt;")
        .replaceAll(">", "&gt;");
    },
  };
}

function createI18n() {
  return {
    page: {
      finalPathGraph: "图",
      finalPathTable: "表",
      finalPathDegap: "DEGAP",
      finalPathDegapControls: "DEGAP 图控件",
      finalPathIndexCol: "#",
      finalPathCtgCol: "Ctg",
      finalPathOriginIdCol: "Origin ID",
      finalPathOverallLenCol: "overall_len",
      finalPathOrientCol: "orient",
      finalPathCtgStartCol: "Contig 起点",
      finalPathCtgEndCol: "Ctg_end",
      finalPathChrStartCol: "路径起点",
      finalPathChrEndCol: "Chr_end",
      finalPathTableSummaryTitle: "统计与构成",
      finalPathTableSummaryPrimary: "主组装",
      finalPathLogPrimaryCount: "已使用主组装 Contig 数量",
      finalPathLogPrimaryLength: "已使用主组装 Contig 长度",
      finalPathLogAppended: "实际追加",
      finalPathLogHidden: "主图已隐藏",
      finalPathLogSupportTitle: "辅助组装 Contig 使用情况",
      finalPathLogOtherChrTitle: "重复主组装 Contig 使用情况",
      finalPathRestoreGrtBaseline: "↺ 预计算路径",
      finalPathRestoreGrtBaselineHint: "恢复为 Linking Inter-assembly Units for Genome Zipping 算法生成的预计算路径",
      finalPathRestoreGrtBaselineCurrent: "当前已是 Linking Inter-assembly Units for Genome Zipping 算法生成的预计算路径",
    },
    trackControls: {
      minTickUnitKb: "最小刻度单位(kb)",
      maxTickCount: "最多可展示数",
      openOptionCandidates: "打开{label}候选值",
    },
    degap: {
      settingsTitle: "DEGAP 设置",
      close: "关闭",
      settingsSummary: "配置服务器端 DEGAP GapFiller 路径；请填写 HiFi 或 ONT 读段路径。",
      requiredPaths: "必填路径",
      degapPath: "DEGAP 路径",
      hifiReadsPath: "HiFi 读段路径",
      ontReadsPath: "ONT 读段路径",
      gpmServerPath: "gpm_server 路径",
      mainOut: "Main DEGAP --out",
      jobOut: "Job --out",
      readsHelp: "READS path 为服务器端原始测序数据；HiFi 或 ONT 至少填写一个。",
      recommendedParameters: "推荐参数",
      otherGapfillerDefaults: "其他 GapFiller 默认参数",
      addLeftJob: "添加左端任务",
      addRightJob: "添加右端任务",
      addAllJob: "添加全部任务",
      jobsTitle: "任务",
      expandJobsCard: "展开 DEGAP 任务卡片",
      collapseJobsCard: "收起 DEGAP 任务卡片",
      noJobs: "暂无 DEGAP 任务",
      removeJobAria: "删除任务",
      reset: "重置",
      save: "保存",
    },
  };
}

test("renderFinalPathCard migrates the legacy DEGAP view to Graph and embeds DEGAP jobs below the graph", () => {
  const deps = createDeps();
  const entry = createEntry();
  const degap = {
    panelOpen: true,
    settingsPanelDismissed: false,
    jobs: [{
      jobId: "Ctg9_vs_Ctg10_Left-job",
      label: "Ctg9_vs_Ctg10 Left-job",
      chrName: "Chr01",
      outPath: "/server/degap_out/Ctg9_vs_Ctg10_Left-job",
      left: { assemblyCtgId: 9, start: 1, end: 1200 },
      right: { assemblyCtgId: 10, start: 1, end: 900 },
    }],
  };
  const graphAddon = renderDegapJobCard(
    {
      chrName: "Chr01",
      degap,
    },
    {
      ...deps,
      i18n: createI18n(),
    },
  );
  const html = renderFinalPathCard(
    {
      projectName: "Demo",
      chrName: "Chr01",
      finalPathEntry: entry,
      viewMode: "degap",
      trackViewportPx: 900,
      primaryDatasetName: "hifiasm",
      trackView: {
        minTickUnitKb: 500,
        maxTickCount: 15,
      },
      graphAddonByChr: { Chr01: graphAddon },
      degapRuntimeBody: renderDegapRuntime(
        { degap },
        { ...deps, i18n: createI18n() },
      ),
    },
    {
      ...deps,
      i18n: createI18n(),
    },
  );

  assert.match(html, /data-final-path-view-mode="graph"[\s\S]*data-final-path-view-mode="table"/);
  assert.doesNotMatch(html, /data-final-path-view-mode="(?:degap|log)"/);
  assert.doesNotMatch(html, /data-final-path-export-action="log"/);
  assert.match(html, /<article class="card final-path-card" data-final-path-view-mode="graph"/);
  assert.match(html, /data-degap-runtime/);
  assert.match(html, /data-degap-settings-modal/);
  assert.match(html, /data-final-path-graph-viewport[\s\S]*data-degap-job-card/);
  assert.match(html, /data-degap-settings-open/);
  assert.doesNotMatch(html, /配置服务器端 DEGAP GapFiller 路径；请填写 HiFi 或 ONT 读段路径。/);
  assert.doesNotMatch(html, /请填写 DEGAP 路径。/);
  assert.match(html, /<input type="text" data-degap-setting-field="hifiReads" value="" placeholder="\/server\/reads\/hifi.fastq.gz">/);
  assert.match(html, /<input type="text" data-degap-setting-field="ontReads" value="" placeholder="\/server\/reads\/ont.fastq.gz">/);
  assert.doesNotMatch(html, /<textarea[^>]+data-degap-setting-field="(?:hifiReads|ontReads)"/);
  assert.match(html, /<p class="helper-hint degap-form-help">READS path 为服务器端原始测序数据；HiFi 或 ONT 至少填写一个。<\/p>/);
  assert.doesNotMatch(html, /data-final-path-export|refine-jobs/);
  assert.doesNotMatch(html, /data-view-tick-control|data-view-tick-interval|刻度间隔/);
  assert.doesNotMatch(html, /data-track-combo-field="(?:minTickUnitKb|maxTickCount)"/);
  assert.doesNotMatch(html, /data-view-navigation|data-view-nav-span/);
  assert.doesNotMatch(html, /data-degap-scale-(?:combo-)?field/);
  assert.doesNotMatch(html, /degap-graph-toolbar/);
  assert.doesNotMatch(html, /DEGAP-gapfiller-config/);
  assert.doesNotMatch(html, /DEGAP job added/);
});

test("Final Path keeps the short title and mode toggle together, then groups markers, filters and edits", () => {
  const props = {
    projectName: " Demo ", chrName: " Chr01 ", finalPathEntry: createEntry(),
    grtBaselineRestore: { available: true, targetChrName: "Chr01" },
  };
  const deps = { ...createDeps(), i18n: createI18n() };
  for (const viewMode of ["graph", "table"]) {
    const html = renderFinalPathCard({ ...props, viewMode }, deps);
    const head = html.split('<div class="final-path-card-body">')[0];
    assert.match(head, /<strong class="final-path-card-title" data-app-tooltip="Demo_Chr01 Final Path" aria-label="Demo_Chr01 Final Path">Chr01 Final Path<\/strong>\s*<div class="final-path-card-toggle"/);
    assert.doesNotMatch(head, /data-final-path-export/);
    const graphControls = [
      'data-toolbar-group="display"', 'data-track-marker-visibility="showCentromeres"',
      'data-track-marker-visibility="showTelomeres"', 'data-toolbar-group="filter"',
      'id="final-path-track-alignment-length"', 'id="final-path-track-identity-pct"',
    ];
    if (viewMode === "table") {
      for (const field of graphControls) assert.ok(!head.includes(field), field);
    } else {
      assert.match(head, /id="final-path-track-alignment-length"[^>]*value="10000"[^>]*data-track-nonzero="true"/);
      assert.match(head, /id="final-path-track-identity-pct"[^>]*value="0"[^>]*data-track-nonzero="false"/);
    }
    let position = head.indexOf('class="final-path-card-toggle"');
    for (const field of [
      'data-final-path-view-mode="graph"', 'data-final-path-view-mode="table"', 'data-final-path-toolbar',
      ...(viewMode === "graph" ? graphControls : []), 'data-toolbar-group="edit"',
      'data-final-path-history-action="undo"', 'data-final-path-history-action="redo"',
      'data-final-path-history-action="reset"', 'data-final-path-restore-grt-baseline="Chr01"',
    ]) {
      position = head.indexOf(field, position + 1);
      assert.notEqual(position, -1, `missing or out of order: ${field}`);
    }
  }
});

test("DEGAP reads help uses reusable helper hint styling", () => {
  const baseCss = readStylesheetTree(new URL("../../../../styles/base.css", import.meta.url));
  const componentsCss = readStylesheetTree(new URL("../../../../styles/components.css", import.meta.url));

  assert.match(baseCss, /--helper-hint-bg:\s*#fff7ed;/);
  assert.match(baseCss, /--helper-hint-border:\s*#f59e0b;/);
  assert.match(baseCss, /--helper-hint-text:\s*#92400e;/);
  assert.match(
    componentsCss,
    /\.helper-hint\s*\{[^}]*border-left:\s*3px solid var\(--helper-hint-border\);[^}]*background:\s*var\(--helper-hint-bg\);[^}]*color:\s*var\(--helper-hint-text\);/,
  );
  assert.match(
    componentsCss,
    /\.degap-form-help\s*\{[^}]*grid-column:\s*1 \/ -1;/,
  );
});

test("renderDegapJobCard renders compact expanded job settings and icon controls", () => {
  const deps = createDeps();
  const jobId = "Ctg9_vs_Ctg10_Left-job";
  const html = renderDegapJobCard(
    {
      chrName: "Chr01",
      degap: {
        settingsPanelDismissed: true,
        expandedJobId: jobId,
        jobs: [{
          jobId,
          label: "Ctg9_vs_Ctg10 Left-job",
          chrName: "Chr01",
          outPath: "/server/degap_out/Ctg9_vs_Ctg10_Left-job",
          left: { assemblyCtgId: 9, start: 1, end: 1200 },
          right: { assemblyCtgId: 10, start: 1, end: 900 },
          settings: {
            degapPath: "/opt/DEGAP/bin/DEGAP.py",
            hifiReads: ["/reads/hifi-1.fq.gz", "/reads/hifi-2.fq.gz"],
            ontReads: ["/reads/ont.fq.gz"],
            gpmServerPath: "/srv/gpm_server",
            outRoot: "/srv/degap",
          },
        }],
      },
    },
    {
      ...deps,
      i18n: createI18n(),
    },
  );

  assert.match(html, /data-degap-jobs-panel/);
  assert.match(html, /class="degap-settings-button"[\s\S]*data-degap-settings-open/);
  assert.doesNotMatch(html, /class="button ghost tiny degap-settings-button"/);
  assert.match(html, /class="degap-job-remove"[\s\S]*data-degap-job-remove/);
  assert.match(html, /class="degap-job-expand"[\s\S]*aria-expanded="true"[\s\S]*▴/);
  assert.doesNotMatch(html, /class="degap-settings-fields is-job"/);
  assert.match(html, /class="degap-settings-fields"/);
  assert.match(html, /<input type="text" data-degap-job-field="hifiReads" value="\/reads\/hifi-1.fq.gz; \/reads\/hifi-2.fq.gz" placeholder="\/server\/reads\/hifi.fastq.gz">/);
  assert.match(html, /<input type="text" data-degap-job-field="ontReads" value="\/reads\/ont.fq.gz" placeholder="\/server\/reads\/ont.fastq.gz">/);
  assert.doesNotMatch(html, /<textarea[^>]+data-degap-job-field="(?:hifiReads|ontReads)"/);
  assert.match(html, />kmer_filter<\/span>/);
  assert.match(html, />MaximumExtensionRound<\/span>/);
  assert.match(html, />thread<\/span>/);
  assert.match(html, />filterDepthOnt<\/span>/);
  assert.doesNotMatch(html, />--kmer_filter<\/span>/);
  assert.doesNotMatch(html, />-t \/ --thread<\/span>/);
  assert.doesNotMatch(html, />--filterDepthOnt<\/span>/);
  assert.match(html, /class="degap-job-editor-foot"[\s\S]*data-degap-job-reset[\s\S]*data-degap-job-save/);
});

test("renderDegapJobCard styles DEGAP job type badges", () => {
  const deps = createDeps();
  const html = renderDegapJobCard(
    {
      chrName: "Chr01",
      degap: {
        settingsPanelDismissed: true,
        jobs: [
          {
            jobId: "gapfiller-job",
            jobType: "gapfiller",
            label: "gapfiller job",
            chrName: "Chr01",
            outPath: "/server/degap_out/gapfiller-job",
            left: { assemblyCtgId: 9, start: 1, end: 1200 },
            right: { assemblyCtgId: 10, start: 1, end: 900 },
          },
          {
            jobId: "telseeker-job",
            jobType: "telseeker_ctg",
            label: "telseeker job",
            chrName: "Chr01",
            outPath: "/server/degap_out/telseeker-job",
            endpointCtg: "hifiasm_Ctg9",
            endpointEnd: "L",
            endpoint: { assemblyCtgId: 9, start: 1, end: 1200 },
          },
        ],
      },
    },
    {
      ...deps,
      i18n: createI18n(),
    },
  );

  assert.match(html, /<span class="degap-job-type-badge is-gapfiller">gapfiller<\/span>/);
  assert.match(html, /<span class="degap-job-type-badge is-telseeker">telseeker<\/span>/);
  assert.doesNotMatch(html, /telseeker-ctg/);
});

test("renderDegapRuntime renders DEGAP messages as a card toast without an empty jobs card", () => {
  const deps = createDeps();
  const html = renderDegapRuntime(
    {
      degap: {
        settingsPanelDismissed: true,
        error: "已有该任务 Ctg9_vs_Ctg10 Left-job",
        jobs: [],
      },
    },
    {
      ...deps,
      i18n: createI18n(),
    },
  );

  assert.match(html, /class="degap-toast is-danger"[\s\S]*data-degap-toast[\s\S]*已有该任务 Ctg9_vs_Ctg10 Left-job/);
  assert.doesNotMatch(html, /degap-feedback/);
  assert.doesNotMatch(html, /data-degap-jobs-panel/);
});

test("renderDegapJobCard hides zero jobs and preserves collapsed state per chromosome", () => {
  const deps = { ...createDeps(), i18n: createI18n() };
  assert.equal(renderDegapJobCard({ chrName: "Chr01", degap: { jobs: [] } }, deps), "");

  const html = renderDegapJobCard({
    chrName: "Chr01",
    degap: {
      collapsedJobCardChrNames: ["Chr01"],
      jobs: [{
        jobId: "Ctg9_vs_Ctg10_Left-job",
        label: "Ctg9_vs_Ctg10 Left-job",
        chrName: "Chr01",
        left: { assemblyCtgId: 9, start: 1, end: 1200 },
        right: { assemblyCtgId: 10, start: 1, end: 900 },
      }],
    },
  }, deps);

  assert.match(html, /degap-job-card is-collapsed/);
  assert.match(html, /data-degap-job-card-chr-name="Chr01"/);
  assert.match(html, /aria-expanded="false"/);
  assert.match(html, /任务 \(1\)/);
  assert.doesNotMatch(html, /data-degap-job-card-body/);
});

function extractFinalPathSegmentHtml(html, segmentId) {
  const pattern = new RegExp(`data-final-path-segment-id="${segmentId}"[\\s\\S]*?</g>`);
  return html.match(pattern)?.[0] || "";
}

function createEntry() {
  return {
    mode: "segments",
    chrName: "Chr01",
    segments: [
      {
        segmentId: "seg-1",
        type: "ctg",
        assemblyCtgId: 9,
        datasetName: "hifiasm",
        ctgName: "Ctg9",
        originId: "utig4-001122l",
        overallLen: 1200,
        start: 1,
        end: 1200,
      },
      {
        segmentId: "seg-2",
        type: "gap",
        gapSizeBp: 100,
      },
      {
        segmentId: "seg-3",
        type: "ctg",
        assemblyCtgId: 10,
        datasetName: "flye",
        ctgName: "Ctg10",
        originId: "contig_98",
        overallLen: 800,
        start: 700,
        end: 200,
      },
    ],
    totalLength: 1701,
    updatedAt: "",
  };
}

test("renderFinalPathCard exposes LGZ baseline restore only for the current single path", () => {
  const deps = createDeps();
  const i18n = createI18n();
  const base = {
    projectName: "Demo",
    chrName: "Chr01",
    finalPathEntry: createEntry(),
    viewMode: "graph",
    trackViewportPx: 900,
    primaryDatasetName: "hifiasm",
    trackView: { minTickUnitKb: 500, maxTickCount: 15 },
    graphAddonByChr: {},
    degapRuntimeBody: "",
  };

  const availableHtml = renderFinalPathCard(
    { ...base, grtBaselineRestore: { available: true, targetChrName: "Chr01", current: false } },
    { ...deps, i18n },
  );
  assert.match(availableHtml, /data-final-path-restore-grt-baseline="Chr01"/);
  assert.match(availableHtml, /↺ 预计算路径/);
  assert.match(availableHtml, /data-app-tooltip="恢复为 Linking Inter-assembly Units for Genome Zipping 算法生成的预计算路径"/);

  const currentHtml = renderFinalPathCard(
    { ...base, grtBaselineRestore: { available: true, targetChrName: "Chr01", current: true } },
    { ...deps, i18n },
  );
  assert.match(currentHtml, /data-final-path-restore-grt-baseline="Chr01"[^>]*disabled/);
  assert.match(currentHtml, /data-app-tooltip="当前已是 Linking Inter-assembly Units for Genome Zipping 算法生成的预计算路径"/);

  const allHtml = renderFinalPathCard(
    {
      ...base,
      finalPathEntries: [
        { chrName: "Chr01", finalPathEntry: createEntry() },
        { chrName: "Chr02", finalPathEntry: { ...createEntry(), chrName: "Chr02" } },
      ],
      grtBaselineRestore: { available: true, targetChrName: "Chr01", current: false },
    },
    { ...deps, i18n },
  );
  assert.doesNotMatch(allHtml, /data-final-path-restore-grt-baseline=|data-toolbar-group="filter"|final-path-track-alignment-length/);
});

function createRefEntry() {
  return {
    mode: "segments",
    chrName: "Chr01",
    segments: [
      {
        segmentId: "seg-ref",
        type: "ctg",
        sourceKind: "ref_segment",
        referenceChrId: 1,
        referenceChrName: "Chr01",
        ctgName: "ref_Chr01:5201-5600",
        originId: "Chr01:5201-5600",
        overallLen: 400,
        start: 5201,
        end: 5600,
      },
      {
        segmentId: "seg-ds",
        type: "ctg",
        assemblyCtgId: 9,
        datasetName: "hifiasm",
        ctgName: "Ctg9",
        originId: "utig4-001122l",
        overallLen: 1200,
        start: 1,
        end: 1200,
      },
    ],
    totalLength: 1600,
    updatedAt: "",
  };
}

test("renderFinalPathCard respects the requested graph mode when current chr has no final path", () => {
  const html = renderFinalPathCard(
    {
      projectName: "projA",
      chrName: "Chr01",
      finalPathEntry: null,
      viewMode: "graph",
      trackViewportPx: 800,
    },
    {
      ...createDeps(),
      i18n: createI18n(),
    },
  );

  assert.match(html, /projA_Chr01 Final Path/);
  assert.match(html, /data-final-path-view-mode="graph"/);
  assert.match(html, /assembly-final-path-svg/);
  assert.doesNotMatch(html, /data-final-path-export/);
  assert.doesNotMatch(html, /data-final-path-view-mode="log"/);
  assert.doesNotMatch(html, /data-final-path-export-action="log"/);
});

test("renderFinalPathCard integrates phased haplotype switching as an upper-left dropdown", () => {
  const html = renderFinalPathCard(
    {
      projectName: "projA",
      chrName: "Chr01B",
      finalPathEntry: createEntry(),
      viewMode: "graph",
      phasedFinalPathOptions: [
        { key: "A", chrName: "Chr01A", active: false },
        { key: "B", chrName: "Chr01B", active: true },
        { key: "C", chrName: "Chr01C", active: false },
      ],
    },
    {
      ...createDeps(),
      i18n: createI18n(),
    },
  );

  assert.match(html, /class="final-path-phased-selector"/);
  assert.match(html, /data-phased-final-path-menu="true"/);
  assert.match(html, /data-phased-final-path-current-key="B"/);
  assert.match(html, /data-phased-final-path-key="A"/);
  assert.match(html, /data-phased-final-path-key="C"/);
  assert.ok(
    html.indexOf("projA_Chr01B Final Path") < html.indexOf("data-phased-final-path-menu"),
    "expected selector to be placed beside the final path title",
  );
  assert.match(html, /data-phased-final-path-menu[\s\S]*class="final-path-card-toggle"[\s\S]*data-final-path-toolbar/);
  assert.doesNotMatch(html, /role="tablist" aria-label="Haplotype path"/);
});

test("reference-free Final Path graphs keep Display and Edit but omit alignment controls", () => {
  const html = renderFinalPathCard({
    projectName: "Demo", chrName: "Chr01", finalPathEntry: createEntry(), viewMode: "graph",
    referenceView: { available: false },
  }, { ...createDeps(), i18n: createI18n() });
  assert.match(html, /data-toolbar-group="display"[\s\S]*data-toolbar-group="edit"/);
  assert.doesNotMatch(html, /data-toolbar-group="filter"|data-track-combo-field|data-final-path-export/);
});

test("renderFinalPathCard shows an editable draft row in table mode when current chr has no final path", () => {
  const html = renderFinalPathCard(
    {
      projectName: "projA",
      chrName: "Chr01",
      finalPathEntry: null,
      viewMode: "table",
      trackViewportPx: 800,
    },
    {
      ...createDeps(),
      i18n: createI18n(),
    },
  );

  assert.match(html, /data-final-path-view-mode="table"/);
  assert.match(html, /class="final-path-card-table-body"/);
  assert.match(html, /data-final-path-empty-row="true"/);
  assert.doesNotMatch(html, /data-final-path-export/);
  assert.match(html, /<input type="text" data-final-path-empty-cell="ctg" value="" autocomplete="off" \/>/);
  assert.match(html, /<input type="text" data-final-path-empty-cell="overall-len" value="" disabled \/>/);
  assert.doesNotMatch(html, /data-final-path-segment-id=/);
});

test("renderFinalPathCard graph mode renders ctg + gap segments", () => {
  const html = renderFinalPathCard(
    {
      projectName: "projA",
      chrName: "Chr01",
      finalPathEntry: createEntry(),
      viewMode: "graph",
      trackViewportPx: 800,
    },
    {
      ...createDeps(),
      i18n: createI18n(),
    },
  );
  assert.match(html, /projA_Chr01 Final Path/);
  assert.match(html, /data-final-path-view-mode="graph"/);
  assert.match(html, /hifiasm:Ctg9/);
  assert.match(html, /class="assembly-track-svg assembly-final-path-svg"/);
  assert.match(html, /data-final-path-segment-id="seg-1"/);
  assert.match(html, /data-final-path-segment-id="seg-2"/);
  assert.match(html, /data-final-path-segment-type="ctg"/);
  assert.match(html, /data-final-path-segment-type="gap"/);
  assert.match(html, /final-path-gap-marker/);
  assert.match(html, />GAP</);
  assert.match(
    html,
    /data-final-path-segment-id="seg-1"[\s\S]*?<text class="track-ctg-label[^"]*"[^>]*>hifiasm:Ctg9 \(\+\)<\/text>/,
  );
  assert.match(
    html,
    /data-final-path-segment-id="seg-3"[\s\S]*?<text class="track-ctg-label[^"]*"[^>]*>flye:Ctg10 \(-\)<\/text>/,
  );
  assert.match(
    html,
    /data-final-path-segment-id="seg-1"[\s\S]*?<title>hifiasm:Ctg9\nAdopted length: 1,200 bp\nSource contig length: 1,200 bp\nSource interval: 1–1,200 bp\nOrientation: \+<\/title>/,
  );
  assert.match(html, /data-final-path-segment-id="seg-1"[^>]*data-final-path-slot-left="[^"]+"/);
  assert.match(html, /data-final-path-segment-id="seg-1"[^>]*data-final-path-slot-right="[^"]+"/);
  assert.match(html, /data-final-path-segment-id="seg-1"[^>]*data-final-path-slot-mid="[^"]+"/);
  assert.match(html, /data-final-path-segment-id="seg-2"[^>]*data-final-path-slot-mid="[^"]+"/);
});

test("renderFinalPathCard removes log tab and embeds collapsed summary with shared-primary row badge in table mode", () => {
  const html = renderFinalPathCard(
    {
      projectName: "projA",
      chrName: "Chr01",
      finalPathEntry: createEntry(),
      viewMode: "table",
      trackViewportPx: 800,
      primaryDatasetName: "hifiasm",
      finalPathLogModel: {
        primaryDatasetName: "hifiasm",
        primaryCount: {
          used: 2,
          total: 3,
          appended: 1,
          hidden: 1,
          appendedRows: [
            {
              datasetName: "hifiasm",
              ctgName: "Ctg9",
              originId: "utig4-001122l",
              finalPathStart: 1,
              finalPathEnd: 1200,
              lengthBp: 1200,
            },
          ],
          hiddenRows: [
            {
              datasetName: "hifiasm",
              ctgName: "Ctg12",
              originId: "utig4-001212l",
              lengthBp: 900,
              counted: true,
            },
          ],
        },
        primaryLength: {
          usedBp: 2100,
          totalBp: 5000,
          appendedBp: 1200,
          hiddenBp: 900,
          appendedRows: [
            {
              datasetName: "hifiasm",
              ctgName: "Ctg9",
              originId: "utig4-001122l",
              finalPathStart: 1,
              finalPathEnd: 1200,
              lengthBp: 1200,
            },
          ],
          hiddenRows: [
            {
              datasetName: "hifiasm",
              ctgName: "Ctg12",
              originId: "utig4-001212l",
              lengthBp: 900,
              counted: true,
            },
          ],
        },
        supportRows: [
          {
            datasetName: "flye",
            ctgName: "Ctg10",
            originId: "contig_98",
            finalPathStart: 1301,
            finalPathEnd: 1801,
            lengthBp: 501,
          },
        ],
        otherChrPrimaryRows: [
          {
            segmentId: "seg-1",
            assemblyCtgId: 9,
            datasetName: "hifiasm",
            ctgName: "Ctg9",
            originId: "utig4-001122l",
            finalPathStart: 1,
            finalPathEnd: 1200,
            lengthBp: 1200,
            usedByChrNames: ["Chr02"],
          },
        ],
      },
    },
    {
      ...createDeps(),
      i18n: createI18n(),
    },
  );

  assert.doesNotMatch(html, /data-final-path-view-mode="log"/);
  assert.doesNotMatch(html, /data-final-path-export-action="log"/);
  assert.doesNotMatch(html, />日志<\/button>/);
  assert.match(html, /<details class="final-path-table-summary">/);
  assert.doesNotMatch(html, /<details class="final-path-table-summary" open/);
  assert.match(html, /<span class="final-path-table-summary-label">统计与构成<\/span>/);
  assert.match(html, /<span class="final-path-table-summary-pill">主组装 <strong>2\/3<\/strong><\/span>/);
  assert.match(html, /<span class="final-path-table-summary-pill is-shared">主轨重复 <strong>1<\/strong><\/span>/);
  assert.match(html, /final-path-log-stat/);
  assert.match(html, /final-path-log-ratio-segment is-appended/);
  assert.match(html, /final-path-log-ratio-segment is-log-hidden/);
  assert.match(html, /final-path-log-swatch is-log-hidden/);
  assert.match(html, /role="img" aria-label="实际追加: 1\/3; 主图已隐藏: 1\/3"/);
  assert.match(html, /data-app-tooltip="实际追加: 1,200\/5,000 bp"/);
  assert.match(html, /data-app-tooltip="主图已隐藏: 900\/5,000 bp"/);
  assert.match(html, /<span class="final-path-log-stat-label">已使用主组装 Contig 数量<\/span>\s*<span class="final-path-log-ratio-bar"[\s\S]*?<\/span>\s*<strong class="final-path-log-stat-value">2\/3<\/strong>/);
  assert.match(html, /已使用主组装 Contig 数量/);
  assert.match(html, /2\/3/);
  assert.match(html, /已使用主组装 Contig 长度/);
  assert.match(html, /2,100\/5,000/);
  assert.match(html, /实际追加/);
  assert.match(html, /主图已隐藏/);
  assert.doesNotMatch(html, /final-path-log-detail-table/);
  assert.doesNotMatch(html, /辅助组装 Contig 使用情况/);
  assert.match(html, /class="final-path-shared-tag"[^>]*data-app-tooltip="重复主组装 Contig（亦用于 Chr02）">主轨重复<\/span>/);
});

test("renderFinalPathCard table summary uses compact contribution strip with info tooltip and stays absent in graph mode", () => {
  const logModel = {
    chrName: "Chr01",
    primaryDatasetName: "hifiasm",
    primaryCount: { used: 1, total: 2, appended: 1, hidden: 0, appendedRows: [], hiddenRows: [] },
    primaryLength: { usedBp: 1200, totalBp: 3000, appendedBp: 1200, hiddenBp: 0, appendedRows: [], hiddenRows: [] },
    supportRows: [
      {
        datasetName: "DS2",
        ctgName: "ptg000010l",
        originId: "ptg000010l",
        finalPathStart: 1,
        finalPathEnd: 5000,
        lengthBp: 5000,
      },
    ],
    otherChrPrimaryRows: [],
    contribution: {
      hasBaseline: true,
      lgzRetainedBp: 48_109_146,
      autoRefinementBp: 0,
      autoTaskCount: 0,
      manualRefinementBp: 0,
      manualTaskCount: 0,
      refinementTotalBp: 0,
      refinementTaskCount: 0,
      otherUnattributedBp: 0,
      unresolvedGapCount: 0,
      zeroBpManualTaskConfirmed: false,
      zeroBpManualTaskCount: 0,
    },
  };
  const tableHtml = renderFinalPathCard(
    {
      projectName: "projA",
      chrName: "Chr01",
      finalPathEntry: createEntry(),
      viewMode: "table",
      trackViewportPx: 800,
      primaryDatasetName: "hifiasm",
      finalPathLogModel: logModel,
    },
    {
      ...createDeps(),
      i18n: createI18n(),
    },
  );

  assert.match(tableHtml, /<details class="final-path-table-summary">/);
  assert.match(tableHtml, /<span class="final-path-table-summary-pill">LGZ <strong>48\.1 Mb<\/strong><\/span>/);
  assert.match(tableHtml, /<span class="final-path-log-contrib-chip-label">精修贡献<\/span>\s*<strong class="final-path-log-contrib-chip-value">0 bp<\/strong>/);
  assert.match(tableHtml, /class="final-path-log-contrib-strip"/);
  assert.match(tableHtml, /class="final-path-log-info-btn"[^>]*data-app-tooltip="仅统计当前 Final Path 中有实际序列保留或贡献的任务/);
  assert.doesNotMatch(tableHtml, /<p class="muted final-path-log-note">/);
  assert.match(tableHtml, /48,109,146 bp/);
  assert.doesNotMatch(tableHtml, /<span class="final-path-log-contrib-chip-label">其他 \/ 未归因<\/span>/);
  assert.doesNotMatch(tableHtml, /final-path-shared-tag/);

  const graphHtml = renderFinalPathCard(
    {
      projectName: "projA",
      chrName: "Chr01",
      finalPathEntry: createEntry(),
      viewMode: "graph",
      trackViewportPx: 800,
      primaryDatasetName: "hifiasm",
      finalPathLogModel: logModel,
    },
    {
      ...createDeps(),
      i18n: createI18n(),
    },
  );
  assert.doesNotMatch(graphHtml, /final-path-table-summary/);
});

test("renderFinalPathCard falls back legacy log viewMode to graph even when final path has segments", () => {
  const html = renderFinalPathCard(
    {
      projectName: "projA",
      chrName: "Chr01",
      finalPathEntry: createEntry(),
      viewMode: "log",
      finalPathLogModel: {
        primaryDatasetName: "hifiasm",
        primaryCount: {
          used: 1,
          total: 2,
          appended: 1,
          hidden: 0,
          appendedRows: [],
          hiddenRows: [],
        },
        primaryLength: {
          usedBp: 1200,
          totalBp: 3000,
          appendedBp: 1200,
          hiddenBp: 0,
          appendedRows: [],
          hiddenRows: [],
        },
        supportRows: [],
        otherChrPrimaryRows: [],
      },
    },
    {
      ...createDeps(),
      i18n: createI18n(),
    },
  );

  assert.match(html, /<article class="card final-path-card" data-final-path-view-mode="graph"/);
  assert.doesNotMatch(html, /data-final-path-view-mode="log"/);
  assert.doesNotMatch(html, /data-final-path-export-action="log"/);
  assert.doesNotMatch(html, /final-path-table-summary/);
});

test("renderFinalPathCard falls back to graph and hides log controls when log mode is requested for an empty path", () => {
  const html = renderFinalPathCard(
    {
      projectName: "projA",
      chrName: "Chr01",
      finalPathEntry: null,
      viewMode: "log",
      trackViewportPx: 800,
    },
    {
      ...createDeps(),
      i18n: createI18n(),
    },
  );

  assert.match(html, /data-final-path-view-mode="graph"/);
  assert.doesNotMatch(html, /data-final-path-view-mode="log"/);
  assert.doesNotMatch(html, /data-final-path-export-action="log"/);
});

test("renderFinalPathCard hides log controls when final path contains ref segments", () => {
  const html = renderFinalPathCard(
    {
      projectName: "projA",
      chrName: "Chr01",
      finalPathEntry: {
        mode: "segments",
        chrName: "Chr01",
        segments: [
          {
            segmentId: "ref-1",
            type: "ctg",
            sourceKind: "ref_segment",
            ctgName: "ref_Chr01:1-100",
            start: 1,
            end: 100,
          },
        ],
      },
      viewMode: "log",
      trackViewportPx: 800,
    },
    {
      ...createDeps(),
      i18n: createI18n(),
    },
  );

  assert.match(html, /data-final-path-view-mode="graph"/);
  assert.doesNotMatch(html, /data-final-path-view-mode="log"/);
  assert.doesNotMatch(html, />日志<\/button>/);
  assert.doesNotMatch(html, /data-final-path-export-action="log"/);
});

test("renderFinalPathCard strips chr suffix from visible ctg names while keeping hover titles full", () => {
  const finalPathEntry = {
    mode: "segments",
    chrName: "Chr22",
    segments: [
      {
        segmentId: "seg-1",
        type: "ctg",
        assemblyCtgId: 9,
        datasetName: "hifiasm",
        ctgName: "ptg000009l@Chr22",
        originId: "ptg000009l",
        overallLen: 1200,
        start: 1,
        end: 1200,
      },
    ],
    totalLength: 1200,
  };
  const graphHtml = renderFinalPathCard(
    {
      projectName: "projA",
      chrName: "Chr22",
      finalPathEntry,
      viewMode: "graph",
      trackViewportPx: 800,
    },
    {
      ...createDeps(),
      i18n: createI18n(),
    },
  );
  const tableHtml = renderFinalPathCard(
    {
      projectName: "projA",
      chrName: "Chr22",
      finalPathEntry,
      viewMode: "table",
      trackViewportPx: 800,
    },
    {
      ...createDeps(),
      i18n: createI18n(),
    },
  );

  assert.match(
    graphHtml,
    /data-final-path-segment-id="seg-1"[\s\S]*?<text class="track-ctg-label[^"]*"[^>]*>hifiasm:ptg000009l \(\+\)<\/text>/,
  );
  assert.match(
    graphHtml,
    /data-final-path-segment-id="seg-1"[\s\S]*?<title>hifiasm:ptg000009l@Chr22\nAdopted length: 1,200 bp\nSource contig length: 1,200 bp\nSource interval: 1–1,200 bp\nOrientation: \+<\/title>/,
  );
  assert.doesNotMatch(graphHtml, />hifiasm:ptg000009l@Chr22 \(\+\)<\/text>/);
  assert.match(
    tableHtml,
    /data-final-path-cell="ctg"[\s\S]*value="hifiasm:ptg000009l"[\s\S]*data-app-tooltip="hifiasm:ptg000009l@Chr22"/,
  );
});

test("graph offsets shift bars, labels and Tel/Cen markers without changing path order or coordinates", () => {
  const entry = createEntry();
  const original = structuredClone(entry);
  const options = {
    projectName: "projA", chrName: "Chr01", finalPathEntry: entry, viewMode: "graph", trackViewportPx: 800,
    ctgColorContext: { sourceCtgs: [{ assemblyCtgId: 9, previewMarks: [
      { kind: "tel", startBp: 1, endBp: 20, ctgStart: 1, ctgEnd: 20 },
      { kind: "cen", startBp: 440, endBp: 510, ctgStart: 440, ctgEnd: 510 },
    ] }] },
  };
  const deps = { ...createDeps(), i18n: createI18n() };
  const before = renderFinalPathCard(options, deps);
  const graphOffsetsByChr = new Map([["Chr01", new Map([["seg-1", 500], ["seg-2", 77], ["seg-3", -1000]])]]);
  const after = renderFinalPathCard({ ...options, graphOffsetsByChr }, deps);
  assert.deepEqual(entry, original);
  assert.deepEqual([...after.matchAll(/data-final-path-segment-id="([^"]+)"/g)].map(m => m[1]), ["seg-1", "seg-2", "seg-3"]);
  for (const [pattern, dx] of [
    [/class="track-ctg"[^>]*\sx="([\d.]+)"/, 500],
    [/class="track-ctg-label"[^>]*\sx="([\d.]+)"/, 500],
    [/data-path-mark="tel" x="([\d.]+)"/, 500],
    [/data-path-mark="cen" x="([\d.]+)"/, 500],
    [/class="final-path-gap-marker"[^>]*\sx="([\d.]+)"/, 77],
  ]) {
    assert.ok(Math.abs(Number(after.match(pattern)?.[1]) - Number(before.match(pattern)?.[1]) - dx) < 0.01, String(pattern));
  }
  assert.match(after, /data-final-path-segment-id="seg-3"[^>]*data-final-path-slot-left="0.00"/);
  const right = Number(after.match(/data-final-path-slot-right="([\d.]+)"/)[1]);
  const width = Number(after.match(/data-final-path-graph-svg[^>]*width="(\d+)"/)[1]);
  assert.ok(right > 800 && width >= right);
  assert.ok(after.includes(`viewBox="0 0 ${width} `));
  assert.equal(renderFinalPathCard({ ...options, viewMode: "table", graphOffsetsByChr }, deps),
    renderFinalPathCard({ ...options, viewMode: "table" }, deps));
});

test("renderFinalPathCard table mode renders a readonly Origin ID column after Ctg", () => {
  const html = renderFinalPathCard(
    {
      projectName: "projA",
      chrName: "Chr01",
      finalPathEntry: createEntry(),
      viewMode: "table",
      trackViewportPx: 800,
    },
    {
      ...createDeps(),
      i18n: createI18n(),
    },
  );

  assert.match(html, /data-final-path-view-mode="table"/);
  assert.match(
    html,
    /<div>Ctg<\/div>\s*<div>Origin ID<\/div>\s*<div>overall_len<\/div>\s*<div>orient<\/div>\s*<div>Contig 起点<\/div>\s*<div>Ctg_end<\/div>\s*<div>路径起点<\/div>\s*<div>Chr_end<\/div>/,
  );
  assert.match(
    html,
    /data-final-path-cell="ctg"[\s\S]*value="hifiasm:Ctg9"[\s\S]*data-final-path-cell="origin-id"[\s\S]*value="utig4-001122l"[\s\S]*disabled/,
  );
  assert.match(
    html,
    /data-final-path-segment-id="seg-2"[\s\S]*data-final-path-cell="origin-id"[\s\S]*value=""[\s\S]*disabled/,
  );
});

test("renderFinalPathCard graph mode keeps a tiny gap marker from overlapping the following ctg start", () => {
  const html = renderFinalPathCard(
    {
      projectName: "projA",
      chrName: "Chr01",
      finalPathEntry: {
        mode: "segments",
        chrName: "Chr01",
        segments: [
          {
            segmentId: "seg-1",
            type: "ctg",
            assemblyCtgId: 1914,
            datasetName: "canu2",
            ctgName: "Ctg1914",
            overallLen: 43725274,
            start: 1,
            end: 43725274,
          },
          {
            segmentId: "seg-gap",
            type: "gap",
            gapSizeBp: 100,
          },
          {
            segmentId: "seg-2",
            type: "ctg",
            assemblyCtgId: 2,
            datasetName: "hifiasm",
            ctgName: "Ctg2",
            overallLen: 43726252,
            start: 1,
            end: 43726252,
          },
        ],
        totalLength: 87451626,
      },
      viewMode: "graph",
      trackViewportPx: 800,
    },
    {
      ...createDeps(),
      i18n: createI18n(),
    },
  );

  const gapMatch = html.match(
    /data-final-path-segment-id="seg-gap"[\s\S]*?<rect[\s\S]*?class="final-path-gap-marker"[\s\S]*?x="([^"]+)"[\s\S]*?width="([^"]+)"/,
  );
  const nextCtgMatch = html.match(
    /data-final-path-segment-id="seg-2"[\s\S]*?<rect[\s\S]*?class="track-ctg"[\s\S]*?x="([^"]+)"/,
  );

  assert.ok(gapMatch);
  assert.ok(nextCtgMatch);

  const gapRight = Number(gapMatch[1]) + Number(gapMatch[2]);
  const nextCtgX = Number(nextCtgMatch[1]);
  assert.ok(nextCtgX >= gapRight, `expected next ctg x ${nextCtgX} to be >= gap right ${gapRight}`);
});

test("renderFinalPathCard graph mode shrinks all ctg bars proportionally when a tiny GAP becomes visible", () => {
  const renderWidths = (segments, totalLength) => {
    const html = renderFinalPathCard(
      {
        projectName: "projA",
        chrName: "Chr01",
        finalPathEntry: {
          mode: "segments",
          chrName: "Chr01",
          segments,
          totalLength,
        },
        viewMode: "graph",
        trackViewportPx: 800,
      },
      {
        ...createDeps(),
        i18n: createI18n(),
      },
    );
    return {
      first: Number(html.match(/data-final-path-segment-id="seg-1"[\s\S]*?<rect[^>]*class="track-ctg"[^>]*width="([^"]+)"/)?.[1]),
      second: Number(html.match(/data-final-path-segment-id="seg-2"[\s\S]*?<rect[^>]*class="track-ctg"[^>]*width="([^"]+)"/)?.[1]),
      third: Number(html.match(/data-final-path-segment-id="seg-3"[\s\S]*?<rect[^>]*class="track-ctg"[^>]*width="([^"]+)"/)?.[1]),
      gap: Number(html.match(/data-final-path-segment-id="seg-gap"[\s\S]*?<rect[^>]*class="final-path-gap-marker"[^>]*width="([^"]+)"/)?.[1] || 0),
    };
  };

  const withoutGap = renderWidths(
    [
      {
        segmentId: "seg-1",
        type: "ctg",
        assemblyCtgId: 1,
        datasetName: "hifiasm",
        ctgName: "Ctg1",
        overallLen: 10_000_000,
        start: 1,
        end: 10_000_000,
      },
      {
        segmentId: "seg-2",
        type: "ctg",
        assemblyCtgId: 2,
        datasetName: "hifiasm",
        ctgName: "Ctg2",
        overallLen: 10_000_000,
        start: 1,
        end: 10_000_000,
      },
      {
        segmentId: "seg-3",
        type: "ctg",
        assemblyCtgId: 3,
        datasetName: "hifiasm",
        ctgName: "Ctg3",
        overallLen: 10_000_000,
        start: 1,
        end: 10_000_000,
      },
    ],
    30_000_000,
  );

  const withGap = renderWidths(
    [
      {
        segmentId: "seg-1",
        type: "ctg",
        assemblyCtgId: 1,
        datasetName: "hifiasm",
        ctgName: "Ctg1",
        overallLen: 10_000_000,
        start: 1,
        end: 10_000_000,
      },
      {
        segmentId: "seg-gap",
        type: "gap",
        gapSizeBp: 100,
      },
      {
        segmentId: "seg-2",
        type: "ctg",
        assemblyCtgId: 2,
        datasetName: "hifiasm",
        ctgName: "Ctg2",
        overallLen: 10_000_000,
        start: 1,
        end: 10_000_000,
      },
      {
        segmentId: "seg-3",
        type: "ctg",
        assemblyCtgId: 3,
        datasetName: "hifiasm",
        ctgName: "Ctg3",
        overallLen: 10_000_000,
        start: 1,
        end: 10_000_000,
      },
    ],
    30_000_100,
  );

  assert.ok(withGap.gap >= 8, `expected visible GAP width >= 8, got ${withGap.gap}`);
  assert.ok(withGap.first < withoutGap.first - 1, `expected first ctg to shrink globally: ${withGap.first} vs ${withoutGap.first}`);
  assert.ok(withGap.second < withoutGap.second - 1, `expected second ctg to shrink globally: ${withGap.second} vs ${withoutGap.second}`);
  assert.ok(withGap.third < withoutGap.third - 1, `expected third ctg to shrink globally: ${withGap.third} vs ${withoutGap.third}`);
  assert.ok(
    Math.abs((withoutGap.first - withGap.first) - (withoutGap.third - withGap.third)) < 0.2,
    `expected non-adjacent ctg shrink to match global scaling, got first delta ${withoutGap.first - withGap.first} and third delta ${withoutGap.third - withGap.third}`,
  );
});

test("renderFinalPathCard graph mode hides overflowing ctg labels and keeps tooltip titles", () => {
  const html = renderFinalPathCard(
    {
      projectName: "projA",
      chrName: "Chr01",
      finalPathEntry: {
        mode: "segments",
        chrName: "Chr01",
        segments: [
          {
            segmentId: "seg-1",
            type: "ctg",
            assemblyCtgId: 2,
            datasetName: "hifiasm",
            ctgName: "LongLongLongLongLongLongLongLongLongLongCtg2",
            overallLen: 100,
            start: 1,
            end: 100,
          },
          {
            segmentId: "seg-2",
            type: "ctg",
            assemblyCtgId: 3,
            datasetName: "hifiasm",
            ctgName: "Ctg3",
            overallLen: 10_000_000,
            start: 1,
            end: 10_000_000,
          },
        ],
      },
      viewMode: "graph",
      trackViewportPx: 800,
    },
    {
      ...createDeps(),
      i18n: createI18n(),
    },
  );

  const segmentHtml = extractFinalPathSegmentHtml(html, "seg-1");
  assert.match(
    segmentHtml,
    /<title>hifiasm:LongLongLongLongLongLongLongLongLongLongCtg2\nAdopted length: 100 bp\nSource contig length: 100 bp\nSource interval: 1–100 bp\nOrientation: \+<\/title>/,
  );
  assert.doesNotMatch(
    segmentHtml,
    /<text class="track-ctg-label/,
    "expected the overflowing label to be hidden and rely on the title tooltip",
  );

  assert.match(
    html,
    /class="assembly-track-svg assembly-final-path-svg"[\s\S]*height="154"[\s\S]*viewBox="0 0 [^"]+ 154"/,
  );
});

test("renderFinalPathCard graph mode hides adjacent overflowing ctg labels", () => {
  const html = renderFinalPathCard(
    {
      projectName: "projA",
      chrName: "Chr01",
      finalPathEntry: {
        mode: "segments",
        chrName: "Chr01",
        segments: [
          {
            segmentId: "seg-1",
            type: "ctg",
            assemblyCtgId: 1914,
            datasetName: "canu2",
            ctgName: "Ctg1914",
            overallLen: 36_000_000,
            start: 1,
            end: 36_000_000,
          },
          {
            segmentId: "seg-2",
            type: "ctg",
            assemblyCtgId: 1948,
            datasetName: "hifiasm",
            ctgName: "VeryLongVeryLongVeryLongVeryLongCtg1948",
            overallLen: 150_000,
            start: 1,
            end: 150_000,
          },
          {
            segmentId: "seg-3",
            type: "ctg",
            assemblyCtgId: 1949,
            datasetName: "hifiasm",
            ctgName: "VeryLongVeryLongVeryLongVeryLongCtg1949",
            overallLen: 150_000,
            start: 1,
            end: 150_000,
          },
        ],
        totalLength: 36_300_000,
      },
      viewMode: "graph",
      trackViewportPx: 800,
    },
    {
      ...createDeps(),
      i18n: createI18n(),
    },
  );

  const firstSegmentHtml = extractFinalPathSegmentHtml(html, "seg-2");
  const secondSegmentHtml = extractFinalPathSegmentHtml(html, "seg-3");
  assert.match(
    firstSegmentHtml,
    /<title>hifiasm:VeryLongVeryLongVeryLongVeryLongCtg1948\nAdopted length: 150,000 bp\nSource contig length: 150,000 bp\nSource interval: 1–150,000 bp\nOrientation: \+<\/title>/,
  );
  assert.match(
    secondSegmentHtml,
    /<title>hifiasm:VeryLongVeryLongVeryLongVeryLongCtg1949\nAdopted length: 150,000 bp\nSource contig length: 150,000 bp\nSource interval: 1–150,000 bp\nOrientation: \+<\/title>/,
  );
  assert.doesNotMatch(firstSegmentHtml, /<text class="track-ctg-label/);
  assert.doesNotMatch(secondSegmentHtml, /<text class="track-ctg-label/);
  assert.doesNotMatch(html, /is-outside is-tilt-(?:up|down)/);
});

test("renderFinalPathCard max-scale graph keeps svg width equal to the viewport even with a right-edge overflow label", () => {
  const html = renderFinalPathCard(
    {
      projectName: "projA",
      chrName: "Chr01",
      finalPathEntry: {
        mode: "segments",
        chrName: "Chr01",
        segments: [
          {
            segmentId: "seg-1",
            type: "ctg",
            assemblyCtgId: 10,
            datasetName: "hifiasm",
            ctgName: "Ctg10",
            overallLen: 30_000,
            start: 1,
            end: 30_000,
          },
          {
            segmentId: "seg-2",
            type: "ctg",
            assemblyCtgId: 11,
            datasetName: "hifiasm",
            ctgName: "right-edge-overflow-label-very-very-long-contig-name",
            overallLen: 120,
            start: 1,
            end: 120,
          },
        ],
        totalLength: 30_120,
      },
      viewMode: "graph",
      trackViewportPx: 800,
    },
    {
      ...createDeps(),
      i18n: createI18n(),
    },
  );

  const svgWidthMatch = html.match(/class="assembly-track-svg assembly-final-path-svg"[\s\S]*?width="([^"]+)"/);
  assert.ok(svgWidthMatch, "expected final path svg width");
  const svgWidth = Number(svgWidthMatch[1]);

  assert.equal(
    svgWidth,
    800,
    `expected max-scale final path svg width ${svgWidth} to match the viewport width 800`,
  );
});

test("renderFinalPathCard graph mode clamps edge gap markers inside the viewport", () => {
  const html = renderFinalPathCard(
    {
      projectName: "projA",
      chrName: "Chr01",
      finalPathEntry: {
        mode: "segments",
        chrName: "Chr01",
        segments: [
          {
            segmentId: "seg-gap-left",
            type: "gap",
            gapSizeBp: 100,
          },
          {
            segmentId: "seg-1",
            type: "ctg",
            assemblyCtgId: 1914,
            datasetName: "canu2",
            ctgName: "Ctg1914",
            overallLen: 43725274,
            start: 1,
            end: 43725274,
          },
          {
            segmentId: "seg-gap-right",
            type: "gap",
            gapSizeBp: 100,
          },
        ],
        totalLength: 43725374,
      },
      viewMode: "graph",
      trackViewportPx: 800,
    },
    {
      ...createDeps(),
      i18n: createI18n(),
    },
  );

  const leftGapMatch = html.match(
    /data-final-path-segment-id="seg-gap-left"[\s\S]*?<rect[\s\S]*?class="final-path-gap-marker"[\s\S]*?x="([^"]+)"[\s\S]*?width="([^"]+)"/,
  );
  const rightGapMatch = html.match(
    /data-final-path-segment-id="seg-gap-right"[\s\S]*?<rect[\s\S]*?class="final-path-gap-marker"[\s\S]*?x="([^"]+)"[\s\S]*?width="([^"]+)"/,
  );
  const leftGapBlockMatch = html.match(
    /<g[\s\S]*?data-final-path-segment-id="seg-gap-left"[\s\S]*?class="final-path-gap-segment"[\s\S]*?<\/g>/,
  );
  const rightGapBlockMatch = html.match(
    /<g[\s\S]*?data-final-path-segment-id="seg-gap-right"[\s\S]*?class="final-path-gap-segment"[\s\S]*?<\/g>/,
  );

  assert.ok(leftGapMatch);
  assert.ok(rightGapMatch);
  assert.ok(leftGapBlockMatch);
  assert.ok(rightGapBlockMatch);

  const leftGapX = Number(leftGapMatch[1]);
  const rightGapX = Number(rightGapMatch[1]);
  const rightGapWidth = Number(rightGapMatch[2]);
  const innerWidth = 800;

  assert.ok(leftGapX >= 0, `expected left gap x ${leftGapX} to stay within the viewport`);
  assert.ok(
    rightGapX + rightGapWidth <= innerWidth,
    `expected right gap right edge ${rightGapX + rightGapWidth} to stay within viewport width ${innerWidth}`,
  );
  assert.doesNotMatch(leftGapBlockMatch[0], /final-path-gap-label/);
  assert.match(rightGapBlockMatch[0], /<text class="final-path-gap-label" x="([^"]+)"[\s\S]*?text-anchor="end">GAP<\/text>/);
});

test("renderFinalPathCard graph mode lays adjacent gap markers sequentially without overlap", () => {
  const html = renderFinalPathCard(
    {
      projectName: "projA",
      chrName: "Chr01",
      finalPathEntry: {
        mode: "segments",
        chrName: "Chr01",
        segments: [
          {
            segmentId: "seg-1",
            type: "ctg",
            assemblyCtgId: 1914,
            datasetName: "canu2",
            ctgName: "Ctg1914",
            overallLen: 14814047,
            start: 1,
            end: 14814047,
          },
          {
            segmentId: "seg-gap-1",
            type: "gap",
            gapSizeBp: 100,
          },
          {
            segmentId: "seg-gap-2",
            type: "gap",
            gapSizeBp: 100,
          },
        ],
        totalLength: 14814247,
      },
      viewMode: "graph",
      trackViewportPx: 800,
    },
    {
      ...createDeps(),
      i18n: createI18n(),
    },
  );

  const firstGapMatch = html.match(
    /data-final-path-segment-id="seg-gap-1"[\s\S]*?<rect[\s\S]*?class="final-path-gap-marker"[\s\S]*?x="([^"]+)"[\s\S]*?width="([^"]+)"/,
  );
  const secondGapMatch = html.match(
    /data-final-path-segment-id="seg-gap-2"[\s\S]*?<rect[\s\S]*?class="final-path-gap-marker"[\s\S]*?x="([^"]+)"[\s\S]*?width="([^"]+)"/,
  );

  assert.ok(firstGapMatch);
  assert.ok(secondGapMatch);

  const firstGapX = Number(firstGapMatch[1]);
  const firstGapWidth = Number(firstGapMatch[2]);
  const secondGapX = Number(secondGapMatch[1]);

  assert.ok(
    Math.abs(secondGapX - (firstGapX + firstGapWidth)) < 0.01,
    `expected adjacent gaps to be packed sequentially, got first gap right ${firstGapX + firstGapWidth} and second gap x ${secondGapX}`,
  );
});

test("renderFinalPathCard graph mode renders one left-anchored GAP label for an adjacent gap run", () => {
  const html = renderFinalPathCard(
    {
      projectName: "projA",
      chrName: "Chr01",
      finalPathEntry: {
        mode: "segments",
        chrName: "Chr01",
        segments: [
          {
            segmentId: "seg-1",
            type: "ctg",
            assemblyCtgId: 1,
            datasetName: "hifiasm",
            ctgName: "Ctg1",
            overallLen: 1000,
            start: 1,
            end: 1000,
          },
          {
            segmentId: "seg-gap-1",
            type: "gap",
            gapSizeBp: 100,
          },
          {
            segmentId: "seg-gap-2",
            type: "gap",
            gapSizeBp: 100,
          },
          {
            segmentId: "seg-2",
            type: "ctg",
            assemblyCtgId: 2,
            datasetName: "flye",
            ctgName: "Ctg2",
            overallLen: 1000,
            start: 1,
            end: 1000,
          },
        ],
        totalLength: 2200,
      },
      viewMode: "graph",
      trackViewportPx: 800,
    },
    {
      ...createDeps(),
      i18n: createI18n(),
    },
  );

  const gapLabelMatches = Array.from(html.matchAll(/<text class="final-path-gap-label" x="([^"]+)"[\s\S]*?text-anchor="([^"]+)"[\s\S]*?>GAP<\/text>/g));
  const firstGapMatch = html.match(
    /data-final-path-segment-id="seg-gap-1"[\s\S]*?<rect[\s\S]*?class="final-path-gap-marker"[\s\S]*?x="([^"]+)"[\s\S]*?width="([^"]+)"/,
  );
  const secondGapMatch = html.match(
    /data-final-path-segment-id="seg-gap-2"[\s\S]*?<rect[\s\S]*?class="final-path-gap-marker"[\s\S]*?x="([^"]+)"[\s\S]*?width="([^"]+)"/,
  );

  assert.equal(gapLabelMatches.length, 1, "expected one GAP label for an adjacent gap run");
  assert.ok(firstGapMatch);
  assert.ok(secondGapMatch);

  const firstGapX = Number(firstGapMatch[1]);
  const labelAnchor = gapLabelMatches[0][2];
  const labelX = Number(gapLabelMatches[0][1]);

  assert.equal(labelAnchor, "start");
  assert.ok(
    Math.abs(labelX - firstGapX) < 0.01,
    `expected GAP label x ${labelX} to match adjacent gap run left edge ${firstGapX}`,
  );
});

test("renderFinalPathCard graph mode keeps a GAP label when the adjacent ctg label is hidden", () => {
  const html = renderFinalPathCard(
    {
      projectName: "projA",
      chrName: "Chr05",
      finalPathEntry: {
        mode: "segments",
        chrName: "Chr05",
        segments: [
          {
            segmentId: "seg-1",
            type: "ctg",
            assemblyCtgId: 2,
            datasetName: "hifiasm",
            ctgName: "Ctg2",
            overallLen: 30_000_000,
            start: 1,
            end: 30_000_000,
          },
          {
            segmentId: "seg-gap",
            type: "gap",
            gapSizeBp: 100,
          },
          {
            segmentId: "seg-2",
            type: "ctg",
            assemblyCtgId: 3,
            datasetName: "hifiasm",
            ctgName: "Ctg3",
            overallLen: 405_280,
            start: 1,
            end: 405_280,
          },
        ],
        totalLength: 30_405_380,
      },
      viewMode: "graph",
      trackViewportPx: 800,
    },
    {
      ...createDeps(),
      i18n: createI18n(),
    },
  );

  const gapSegmentHtml = extractFinalPathSegmentHtml(html, "seg-gap");
  const ctgSegmentHtml = extractFinalPathSegmentHtml(html, "seg-2");
  assert.match(gapSegmentHtml, /class="final-path-gap-marker"/);
  assert.match(gapSegmentHtml, /<text class="final-path-gap-label"[\s\S]*?>GAP<\/text>/);
  assert.match(
    ctgSegmentHtml,
    /<title>hifiasm:Ctg3\nAdopted length: 405,280 bp\nSource contig length: 405,280 bp\nSource interval: 1–405,280 bp\nOrientation: \+<\/title>/,
  );
  assert.doesNotMatch(ctgSegmentHtml, /<text class="track-ctg-label/);
});

test("renderFinalPathCard graph mode applies companion color class for non-primary dataset segments", () => {
  const html = renderFinalPathCard(
    {
      projectName: "projA",
      chrName: "Chr01",
      primaryDatasetName: "hifiasm",
      finalPathEntry: {
        mode: "segments",
        chrName: "Chr01",
        segments: [
          {
            segmentId: "seg-1",
            type: "ctg",
            assemblyCtgId: 9,
            datasetName: "hifiasm",
            ctgName: "Ctg9",
            overallLen: 1200,
            start: 1,
            end: 1200,
          },
          {
            segmentId: "seg-2",
            type: "ctg",
            assemblyCtgId: 30,
            datasetName: "flye",
            ctgName: "Ctg30",
            overallLen: 600,
            start: 1,
            end: 600,
          },
        ],
        totalLength: 1800,
      },
      viewMode: "graph",
      trackViewportPx: 800,
    },
    {
      ...createDeps(),
      i18n: createI18n(),
    },
  );
  assert.match(html, /data-final-path-segment-id="seg-1"[\s\S]*class="track-ctg"/);
  assert.match(html, /data-final-path-segment-id="seg-2"[\s\S]*class="track-ctg is-companion"/);
});

test("renderFinalPathCard graph mode keeps ref segments on the ref gray palette", () => {
  const html = renderFinalPathCard(
    {
      projectName: "projA",
      chrName: "Chr01",
      finalPathEntry: createRefEntry(),
      viewMode: "graph",
      trackViewportPx: 800,
    },
    {
      ...createDeps(),
      i18n: createI18n(),
    },
  );

  assert.match(html, /data-final-path-segment-id="seg-ref"[\s\S]*class="track-ctg is-ref"/);
  assert.match(
    html,
    /data-final-path-segment-id="seg-ref"[\s\S]*?<text class="track-ctg-label is-ref[^"]*"[^>]*>ref_Chr01:5201-5600 \(\+\)<\/text>/,
  );
  assert.match(html, /data-final-path-segment-id="seg-ds"[\s\S]*class="track-ctg"/);
});

test("renderFinalPathCard table mode renders editable card rows and actions", () => {
  const html = renderFinalPathCard(
    {
      projectName: "projA",
      chrName: "Chr01",
      finalPathEntry: createEntry(),
      viewMode: "table",
    },
    {
      ...createDeps(),
      i18n: createI18n(),
    },
  );
  assert.match(html, /class="final-path-card-table-body"/);
  assert.match(html, /class="final-path-card-list-head"/);
  assert.match(html, /class="final-path-card-list-head"[\s\S]*?>orient</);
  assert.match(html, /class="final-path-card-list-head"[\s\S]*?>Contig 起点</);
  assert.match(html, /class="final-path-card-list-head"[\s\S]*?>Ctg_end</);
  assert.match(html, /class="final-path-card-list-head"[\s\S]*?>路径起点</);
  assert.match(html, /class="final-path-card-list-head"[\s\S]*?>Chr_end</);
  assert.match(html, /data-final-path-card-list/);
  assert.match(html, /data-final-path-row-id="seg-1"/);
  assert.match(html, /data-final-path-row-id="seg-2"/);
  assert.match(html, /data-final-path-row-id="seg-3"/);
  assert.match(html, /class="final-path-sort-row(?:[^"]*)"/);
  assert.match(html, /data-final-path-card-body="seg-1"/);
  assert.match(html, /data-final-path-row-drag-id="seg-1"/);
  assert.match(
    html,
    /data-final-path-row-id="seg-1"[\s\S]*data-final-path-card-body="seg-1"[\s\S]*data-final-path-row-drag-id="seg-1"[\s\S]*data-final-path-cell="ctg"/,
  );
  assert.match(html, /data-final-path-cell="ctg"/);
  assert.match(html, /data-final-path-cell="overall-len"/);
  assert.match(html, /data-final-path-cell="orient"/);
  assert.match(html, /data-final-path-cell="start"/);
  assert.match(html, /data-final-path-cell="end"/);
  assert.match(html, /data-final-path-derived-cell="chr-start"/);
  assert.match(html, /data-final-path-derived-cell="chr-end"/);
  assert.match(html, /value="hifiasm:Ctg9"/);
  assert.match(html, /value="Gap"/);
  assert.match(
    html,
    /data-final-path-row-id="seg-1"[\s\S]*data-final-path-cell="overall-len"[\s\S]*value="1200"[\s\S]*disabled/,
  );
  assert.match(
    html,
    /data-final-path-row-id="seg-1"[\s\S]*<select[^>]*data-final-path-cell="orient"[^>]*>[\s\S]*<option value="\+" selected>\+<\/option>[\s\S]*<option value="-"[^>]*>-<\/option>[\s\S]*<\/select>/,
  );
  assert.match(
    html,
    /data-final-path-row-id="seg-3"[\s\S]*<select[^>]*data-final-path-cell="orient"[^>]*>[\s\S]*<option value="\+"[^>]*>\+<\/option>[\s\S]*<option value="-" selected>-<\/option>[\s\S]*<\/select>/,
  );
  assert.match(
    html,
    /data-final-path-row-id="seg-2"[\s\S]*data-final-path-cell="overall-len"[\s\S]*value=""[\s\S]*disabled/,
  );
  assert.match(
    html,
    /data-final-path-row-id="seg-2"[\s\S]*<select[^>]*data-final-path-cell="orient"[^>]*disabled[^>]*>[\s\S]*<option value="" selected><\/option>[\s\S]*<\/select>/,
  );
  assert.match(
    html,
    /data-final-path-row-id="seg-2"[\s\S]*data-final-path-cell="start"[\s\S]*value="1"[\s\S]*disabled/,
  );
  assert.match(
    html,
    /data-final-path-row-id="seg-2"[\s\S]*data-final-path-cell="end"[\s\S]*value="100"[\s\S]*disabled/,
  );
  assert.match(
    html,
    /data-final-path-row-id="seg-1"[\s\S]*data-final-path-derived-cell="chr-start"[\s\S]*value="1"[\s\S]*disabled/,
  );
  assert.match(
    html,
    /data-final-path-row-id="seg-1"[\s\S]*data-final-path-derived-cell="chr-end"[\s\S]*value="1200"[\s\S]*disabled/,
  );
  assert.match(
    html,
    /data-final-path-row-id="seg-2"[\s\S]*data-final-path-derived-cell="chr-start"[\s\S]*value="1201"[\s\S]*disabled/,
  );
  assert.match(
    html,
    /data-final-path-row-id="seg-2"[\s\S]*data-final-path-derived-cell="chr-end"[\s\S]*value="1300"[\s\S]*disabled/,
  );
  assert.match(
    html,
    /data-final-path-row-id="seg-3"[\s\S]*data-final-path-derived-cell="chr-start"[\s\S]*value="1301"[\s\S]*disabled/,
  );
  assert.match(
    html,
    /data-final-path-row-id="seg-3"[\s\S]*data-final-path-derived-cell="chr-end"[\s\S]*value="1801"[\s\S]*disabled/,
  );
  assert.match(html, /data-final-path-remove-row="seg-1"/);
  assert.match(html, /data-final-path-add-row/);
  assert.match(
    html,
    /data-final-path-card-body="seg-1"[\s\S]*data-final-path-row-drag-id="seg-1"[\s\S]*data-final-path-cell="ctg"[\s\S]*value="hifiasm:Ctg9"/,
  );
  assert.match(
    html,
    /data-final-path-card-body="seg-1"[\s\S]*data-final-path-cell="end"[\s\S]*data-final-path-remove-row="seg-1"/,
  );
  assert.doesNotMatch(html, />删</);
  assert.doesNotMatch(html, /<table\b/i);
  assert.doesNotMatch(html, /placeholder="-"/);
});


test("graph keeps tiny ctg and gap segments visible without changing source coordinates", () => {
  const segments = [
    { segmentId: "large", type: "ctg", assemblyCtgId: 1, datasetName: "pre", ctgName: "large", overallLen: 30000000, start: 1, end: 30000000 },
    { segmentId: "tiny", type: "ctg", assemblyCtgId: 2, datasetName: "pre", ctgName: "tiny", overallLen: 1000, start: 101, end: 101 },
    { segmentId: "gap", type: "gap", gapSizeBp: 100 },
    { segmentId: "tiny-right", type: "ctg", assemblyCtgId: 3, datasetName: "pre", ctgName: "tiny-right", overallLen: 1000, start: 501, end: 502 },
  ];
  const before = structuredClone(segments);
  const html = renderFinalPathCard({
    projectName: "proj", chrName: "chr06", viewMode: "graph", trackViewportPx: 800,
    finalPathEntry: { mode: "segments", chrName: "chr06", segments, totalLength: 30000103 },
  }, { ...createDeps(), i18n: createI18n() });
  let right = 0;
  for (const id of ["large", "tiny", "gap", "tiny-right"]) {
    const match = html.match(new RegExp(`data-final-path-segment-id="${id}"[\\s\\S]*?<rect[\\s\\S]*?x="([^\"]+)"[\\s\\S]*?width="([^\"]+)"`));
    assert.ok(match, `missing segment ${id}`);
    const x = Number(match[1]);
    const width = Number(match[2]);
    assert.ok(width >= 8, `${id} should have at least 8 pixels, got ${width}`);
    assert.ok(Math.abs(x - right) <= 0.02, `segments must remain adjacent: ${id}`);
    right = x + width;
  }
  assert.ok(Math.abs(right - 800) <= 0.02);
  assert.deepEqual(segments, before);
});


test("fitted Final Path ignores legacy manual spacing and automatically avoids overlapping labels", () => {
  const options = {
    ...createDeps(), trackViewportPx: 120,
    finalPathEntry: { segments: [{ type: "gap", segmentId: "gap1", gapSizeBp: 10_000_000 }] },
  };
  const html = renderFinalPathGraph({
    ...options, trackControls: { tickMode: "manual", tickIntervalBp: 1 },
  });
  assert.equal(html, renderFinalPathGraph(options));
  const guides = html.match(/class="track-tick-guide is-major"/g) || [];
  const labels = html.match(/class="track-tick-label"/g) || [];
  assert.ok(guides.length >= 2 && guides.length <= 3);
  assert.ok(labels.length <= 2);
  assert.match(html, /10,000,000 bp/);
});


test("single-path graph identifies its label column instead of leaving a blank block", () => {
  const output = renderFinalPathGraph({ segments: [], ...createDeps(), i18n: createI18n() });
  assert.match(output, /assembly-final-path-label-spacer[\s\S]*?<strong>Final Path<\/strong>/);
});

test("dual-track Final Path renders Ref [R] bar, synteny ribbons, true-to-scale budget, and ON/OFF toggle without breaking DOM contracts", () => {
  const seg1 = {
    segmentId: "seg-1",
    type: "ctg",
    assemblyCtgId: 11,
    datasetName: "DS1",
    ctgName: "ctg1",
    overallLen: 50000,
    start: 1,
    end: 25000,
    source: { dataset: "DS1", contig: "ctg1" },
  };
  const seg2 = {
    segmentId: "seg-2",
    type: "ctg",
    assemblyCtgId: 12,
    datasetName: "DS1",
    ctgName: "ctg2",
    overallLen: 50000,
    start: 25000,
    end: 1,
    source: { dataset: "DS1", contig: "ctg2" },
  };
  const entry = {
    mode: "segments",
    chrName: "Chr01",
    totalLength: 50000,
    segments: [seg1, seg2],
  };
  const key1 = buildFinalPathReferenceLocatorTupleKey({ datasetName: "DS1", contigName: "ctg1", low: 1, high: 25000 });
  const key2 = buildFinalPathReferenceLocatorTupleKey({ datasetName: "DS1", contigName: "ctg2", low: 1, high: 25000 });
  const itemsByTupleKey = new Map([
    [key1, {
      status: "resolved",
      hits: [{
        hitId: 1, sourceSeqId: 10, queryStart: 1, queryEnd: 25000, queryOffset: 0,
        refStart: 1, refEnd: 25000, strand: "+", identityPct: 98, alignLength: 25000, approximate: false,
      }],
    }],
    [key2, {
      status: "resolved",
      hits: [{
        hitId: 2, sourceSeqId: 11, queryStart: 1, queryEnd: 25000, queryOffset: 0,
        refStart: 50001, refEnd: 75000, strand: "+", identityPct: 92, alignLength: 25000, approximate: false,
      }],
    }],
  ]);

  // Final Path (50 kb) shorter than Ref (100 kb): bottom budget must be W * 50000 / 100000 = 500 (not stretched to 1000).
  const dualHtml = renderFinalPathCard({
    projectName: "Demo",
    chrName: "Chr01",
    finalPathEntry: entry,
    viewMode: "graph",
    trackViewportPx: 1000,
    primaryDatasetName: "DS1",
    alignmentTrackView: { alignmentLength: 10000, minIdentityPct: 0 },
    referenceView: {
      available: true,
      enabled: true,
      showReference: true,
      parentChrName: "Chr01",
      targetChrName: "Chr01",
      chrLength: 100000,
      referenceChrId: 4,
      refMembers: [{ segmentStartBp: 1, segmentEndBp: 100000 }],
      hasExplicitRefMembers: true,
      status: "ready",
      sourceMode: "backend",
      partialCoverage: false,
      errorMessage: "",
      itemsByTupleKey,
    },
    controlledTooltips: true,
  }, { ...createDeps(), i18n: createI18n() });

  assert.doesNotMatch(dualHtml, /data-final-path-reference-toggle="1"/);
  assert.match(dualHtml, /data-final-path-dual-reference="1"/);
  assert.match(dualHtml, /height="216"/);
  assert.match(dualHtml, /class="final-path-ref-bar" x="0\.00" y="46\.00" width="1000\.00" height="14\.00"/);
  assert.match(dualHtml, /class="final-path-ref-bar"[^>]*data-app-tooltip="Chr01 \| start=1 \| end=100,000 \| length=100,000 bp"/);
  assert.match(dualHtml, /class="track-ctg-label is-ref final-path-ref-bar-label"[^>]*>Chr01<\/text>/);
  assert.match(dualHtml, /class="track-tick-guide is-major"[^>]*y2="148\.00"/);
  assert.match(dualHtml, /data-final-path-ref-label="1"[\s\S]*Chr01[\s\S]*\[R\]/);
  assert.match(dualHtml, /data-final-path-path-label="1"[\s\S]*<strong>Final Path<\/strong>/);

  // Verify bottom bars occupy [0, 500] total width (250 each), NOT stretched to 1000.
  const seg1Slot = dualHtml.match(/data-final-path-segment-id="seg-1"[\s\S]*?data-final-path-slot-left="([^"]+)"[\s\S]*?data-final-path-slot-right="([^"]+)"/);
  const seg2Slot = dualHtml.match(/data-final-path-segment-id="seg-2"[\s\S]*?data-final-path-slot-left="([^"]+)"[\s\S]*?data-final-path-slot-right="([^"]+)"/);
  assert.ok(seg1Slot && seg2Slot);
  assert.equal(seg1Slot[1], "0.00");
  assert.equal(seg1Slot[2], "250.00");
  assert.equal(seg2Slot[1], "250.00");
  assert.equal(seg2Slot[2], "500.00");

  // Only bottom groups own data-final-path-segment-id / slot attributes / .track-ctg.
  assert.equal((dualHtml.match(/data-final-path-segment-id=/g) || []).length, 2);
  assert.equal((dualHtml.match(/class="track-ctg(?=[" ])/g) || []).length, 2);
  assert.equal((dualHtml.match(/class="final-path-ref-ribbon\b/g) || []).length, 2);

  // Independent visual offsets change only the bottom endpoints, including reverse hits.
  const shiftedHtml = renderFinalPathCard({
    projectName: "Demo",
    chrName: "Chr01",
    finalPathEntry: entry,
    viewMode: "graph",
    trackViewportPx: 1000,
    primaryDatasetName: "DS1",
    graphOffsetsByChr: new Map([["Chr01", new Map([["seg-1", 250], ["seg-2", 650]])]]),
    alignmentTrackView: { alignmentLength: 10000, minIdentityPct: 0 },
    referenceView: {
      available: true,
      enabled: true,
      showReference: true,
      parentChrName: "Chr01",
      targetChrName: "Chr01",
      chrLength: 100000,
      referenceChrId: 4,
      refMembers: [{ segmentStartBp: 1, segmentEndBp: 100000 }],
      hasExplicitRefMembers: true,
      status: "ready",
      sourceMode: "backend",
      partialCoverage: false,
      errorMessage: "",
      itemsByTupleKey,
    },
    controlledTooltips: true,
  }, { ...createDeps(), i18n: createI18n() });
  // seg-1 (forward) moved to [250, 500] at bottom, top stays [0, 250]
  assert.match(shiftedHtml, /data-fp-ref-segment-id="seg-1"[^>]*points="0\.00,60\.00 250\.00,60\.00 500\.00,132\.00 250\.00,132\.00"/);

  assert.match(shiftedHtml, /data-fp-ref-segment-id="seg-2"[^>]*points="500\.00,60\.00 750\.00,60\.00 900\.00,132\.00 1150\.00,132\.00"/);
  assert.match(shiftedHtml, /viewBox="0 0 1150 216"/);

  // Longer Final Path (50 kb) than Ref (25 kb): Ref bar scales to W * 25000 / 50000 = 500.
  const longerFpHtml = renderFinalPathGraph({
    ...createDeps(),
    finalPathEntry: entry,
    trackViewportPx: 1000,
    referenceView: {
      available: true,
      enabled: true,
      parentChrName: "Chr01",
      targetChrName: "Chr01",
      chrLength: 25000,
      refMembers: [],
      status: "ready",
      itemsByTupleKey: new Map(),
    },
  });
  assert.match(longerFpHtml, /class="final-path-ref-bar" x="0\.00" y="46\.00" width="500\.00" height="14\.00"/);

  // Short refinement_patch segments keep at least FINAL_PATH_SEGMENT_MIN_WIDTH_PX (8px) even against a much larger Ref.
  const patchSha = "a".repeat(64);
  const shortPatchEntry = {
    chrName: "Chr01",
    mode: "segments",
    segments: [
      {
        segmentId: "seg-main",
        type: "ctg",
        assemblyCtgId: 11,
        datasetName: "DS1",
        ctgName: "tig1",
        overallLen: 5000000,
        start: 1,
        end: 5000000,
        source: { dataset: "DS1", contig: "tig1", start: 1, end: 5000000 },
      },
      {
        segmentId: "seg-patch",
        type: "ctg",
        sourceKind: "refinement_patch",
        refinementPatchSha256: patchSha,
        ctgName: "patch-1",
        overallLen: 120,
        start: 1,
        end: 120,
        refinement: { mode: "manual", tool: "degap", locusId: "gap-1" },
      },
    ],
  };
  const patchDualHtml = renderFinalPathGraph({
    ...createDeps(),
    finalPathEntry: shortPatchEntry,
    trackViewportPx: 1000,
    referenceView: {
      available: true,
      enabled: true,
      parentChrName: "Chr01",
      targetChrName: "Chr01",
      chrLength: 10000000,
      refMembers: [{ segmentStartBp: 1, segmentEndBp: 10000000 }],
      hasExplicitRefMembers: true,
      status: "ready",
      itemsByTupleKey: new Map(),
    },
  });
  const patchSlot = patchDualHtml.match(/data-final-path-segment-id="seg-patch"[\s\S]*?data-final-path-slot-left="([^"]+)"[\s\S]*?data-final-path-slot-right="([^"]+)"/);
  assert.ok(patchSlot);
  assert.ok(Number(patchSlot[2]) - Number(patchSlot[1]) >= 8, "refinement patch must retain >= 8px floor width");
  assert.doesNotMatch(patchDualHtml, /data-fp-ref-segment-id="seg-patch"/);

  // Very short total Final Path vs large Ref still preserves 8px floor for every segment.
  const tinyPathDualHtml = renderFinalPathGraph({
    ...createDeps(),
    finalPathEntry: {
      chrName: "Chr01",
      mode: "segments",
      segments: [shortPatchEntry.segments[1]],
    },
    trackViewportPx: 1000,
    referenceView: {
      available: true,
      enabled: true,
      parentChrName: "Chr01",
      targetChrName: "Chr01",
      chrLength: 10000000,
      refMembers: [{ segmentStartBp: 1, segmentEndBp: 10000000 }],
      hasExplicitRefMembers: true,
      status: "ready",
      itemsByTupleKey: new Map(),
    },
  });
  const tinySlot = tinyPathDualHtml.match(/data-final-path-segment-id="seg-patch"[\s\S]*?data-final-path-slot-left="([^"]+)"[\s\S]*?data-final-path-slot-right="([^"]+)"/);
  assert.ok(tinySlot);
  assert.equal(Number(tinySlot[2]) - Number(tinySlot[1]), 8);

  // Unavailable reference renders exact single-track layout (height=154, barY=70) without any Ref toggle.
  const offHtml = renderFinalPathCard({
    projectName: "Demo",
    chrName: "Chr01",
    finalPathEntry: entry,
    viewMode: "graph",
    trackViewportPx: 1000,
    referenceView: { available: false, enabled: false, chrLength: 0 },
  }, { ...createDeps(), i18n: createI18n() });
  assert.doesNotMatch(offHtml, /data-final-path-reference-toggle="1"/);
  assert.match(offHtml, /height="154"/);
  assert.doesNotMatch(offHtml, /data-final-path-dual-reference="1"/);
  assert.doesNotMatch(offHtml, /final-path-ref-bar/);

  // Compact mode (DEGAP) ignores dual-track even if referenceView is passed.
  const compactHtml = renderFinalPathGraph({
    ...createDeps(),
    finalPathEntry: entry,
    compact: "degap",
    trackViewportPx: 1000,
    referenceView: { available: true, enabled: true, parentChrName: "Chr01", chrLength: 100000, itemsByTupleKey },
  });
  assert.match(compactHtml, /height="78"/);
  assert.doesNotMatch(compactHtml, /final-path-ref-bar/);

  // Error state renders explicit Retry button without leaking into SVG.
  const errorHtml = renderFinalPathCard({
    projectName: "Demo",
    chrName: "Chr01",
    finalPathEntry: entry,
    viewMode: "graph",
    trackViewportPx: 1000,
    referenceView: {
      available: true,
      enabled: true,
      parentChrName: "Chr01",
      targetChrName: "Chr01",
      chrLength: 100000,
      status: "error",
      errorMessage: "DB error",
      itemsByTupleKey: new Map(),
    },
  }, { ...createDeps(), i18n: createI18n() });
  assert.match(errorHtml, /data-final-path-ref-status="error"[\s\S]*data-final-path-reference-retry="1"/);
});

test("dual-track Final Path switches to dense compound-path batches at >= 1000 ribbons without a batching notice", () => {
  const seg = {
    segmentId: "seg-dense",
    type: "ctg",
    datasetName: "DS1",
    ctgName: "ctg1",
    overallLen: 50000,
    start: 1,
    end: 50000,
    source: { dataset: "DS1", contig: "ctg1" },
  };
  const key = buildFinalPathReferenceLocatorTupleKey({ datasetName: "DS1", contigName: "ctg1", low: 1, high: 50000 });
  const hits = Array.from({ length: 1020 }, (_, i) => ({
    hitId: i + 1,
    sourceSeqId: 10,
    queryStart: i * 40 + 1,
    queryEnd: i * 40 + 20,
    queryOffset: 0,
    refStart: i * 40 + 1,
    refEnd: i * 40 + 20,
    strand: "+",
    identityPct: 95,
    alignLength: 12000,
    approximate: false,
  }));
  const html = renderFinalPathGraph({
    ...createDeps(),
    finalPathEntry: { mode: "segments", chrName: "Chr01", totalLength: 50000, segments: [seg] },
    trackViewportPx: 1000,
    alignmentTrackView: { alignmentLength: 10000, minIdentityPct: 0 },
    referenceView: {
      available: true,
      enabled: true,
      parentChrName: "Chr01",
      targetChrName: "Chr01",
      chrLength: 50000,
      status: "ready",
      itemsByTupleKey: new Map([[key, { status: "resolved", hits }]]),
    },
  });
  assert.match(html, /data-final-path-ref-mode="dense"/);
  assert.match(html, /data-fp-ref-batch="1"/);
  const indices = [...html.matchAll(/data-fp-ref-segment-indices="([^"]+)"/g)].flatMap(match => match[1].split(" "));
  assert.deepEqual(indices, Array(hits.length).fill("0"));
  assert.doesNotMatch(html, /<polygon class="final-path-ref-ribbon/);
  assert.match(html, /data-final-path-ref-count="1020"/);
  assert.doesNotMatch(html, /final-path-ref-status-bar|已合并渲染|Rendered .* synteny ribbons/);
  assert.equal(html.match(/data-final-path-dense-hit-surface="1"/g)?.length, 1);
  assert.ok(html.indexOf("data-final-path-dense-hit-surface") < html.indexOf("data-final-path-ref-track"));
});

test("dual-track Final Path renders Ref Cen and Tel marks with tooltips, toggle attrs, and export sanitization", () => {
  const refMember = {
    name: "Chr01:1-100000",
    referenceChrName: "Chr01",
    segmentStartBp: 1,
    segmentEndBp: 100000,
    telomereMarks: [
      { ruleId: "fp_ref_tel", motif: "TTTAGGG", minRepeat: 15, repeatCount: 22, startBp: 1, endBp: 154, ctgStart: 1, ctgEnd: 154, strand: "+" },
    ],
    centromereMarks: [
      { cenId: "fp_ref_cen", queryName: "Chr01_cen", startBp: 48000, endBp: 52000, ctgStart: 48000, ctgEnd: 52000, strand: "+", identity: 99.1 },
    ],
  };
  const seg = {
    segmentId: "seg-1",
    type: "ctg",
    datasetName: "DS1",
    ctgName: "ctg1",
    overallLen: 100000,
    start: 1,
    end: 100000,
  };
  const controlledHtml = renderFinalPathGraph({
    ...createDeps(),
    finalPathEntry: { mode: "segments", chrName: "Chr01", totalLength: 100000, segments: [seg] },
    trackControls: { showTelomeres: true, showCentromeres: false },
    trackViewportPx: 1000,
    controlledTooltips: true,
    trackLabels: { centromereMarkers: "Cen" },
    referenceView: {
      available: true,
      enabled: true,
      parentChrName: "Chr01",
      targetChrName: "Chr01",
      chrLength: 100000,
      refMembers: [refMember],
      status: "ready",
      itemsByTupleKey: new Map(),
    },
  });
  assert.match(controlledHtml, /data-show-centromeres="false" data-show-telomeres="true"/);
  const refTrack = controlledHtml.match(/<g class="final-path-ref-track" data-final-path-ref-track="1">([\s\S]*?)<\/g>/)?.[1] || "";
  assert.match(refTrack, /class="track-telomere-marker" data-path-mark="tel" data-final-path-ref-mark="tel"[^>]*data-app-tooltip="TTTAGGG\|repeat=22\|range=1-154\|strand=\+"/);
  assert.match(refTrack, /class="track-centromere-marker" data-path-mark="cen" data-final-path-ref-mark="cen"[^>]*data-app-tooltip="Cen\|Chr01_cen\|range=48000-52000\|identity=99\.1\|strand=\+"/);
  // Ref track sits outside segment groups so horizontal Final Path segment drags never move Ref marks.
  assert.doesNotMatch(refTrack, /data-final-path-segment-id=/);

  const exportHtml = renderFinalPathGraph({
    ...createDeps(),
    finalPathEntry: { mode: "segments", chrName: "Chr01", totalLength: 100000, segments: [seg] },
    trackControls: { showTelomeres: false, showCentromeres: true },
    trackViewportPx: 1000,
    controlledTooltips: false,
    trackLabels: { centromereMarkers: "Cen" },
    referenceView: {
      available: true,
      enabled: true,
      parentChrName: "Chr01",
      targetChrName: "Chr01",
      chrLength: 100000,
      refMembers: [refMember],
      status: "ready",
      itemsByTupleKey: new Map(),
    },
  });
  const svgOnly = exportHtml.match(/<svg[\s\S]*<\/svg>/)?.[0] || "";
  assert.match(svgOnly, /data-final-path-ref-mark="tel"[^>]*><title>TTTAGGG\|repeat=22\|range=1-154\|strand=\+<\/title><\/rect>/);
  const scopedExport = buildViewportScopedSvgMarkup({ width: 1000, height: 216, scrollLeft: 0, scrollTop: 0, svgMarkup: svgOnly });
  assert.doesNotMatch(scopedExport, /data-final-path-ref-mark="tel"/);
  assert.match(scopedExport, /data-final-path-ref-mark="cen"/);
});
