import test from "node:test";
import assert from "node:assert/strict";

import { renderWorkspacePage } from "../workspace-page.js";
import { projectCatalogKey, renderProjectCatalog } from "../project-catalog-view.js";
import { resetOverviewSectionsSession, toggleOverviewSection } from "../project-overview-sections.js";
import { renderProjectRefinementCard } from "../project-refinement-view.js";
import { closeProjectSession, switchWorkspaceFromShell } from "../../shell/session-switchers.js";

function makeWorkspaceState({
  locale = "zh",
  packageSummary = undefined,
  packageMetadata = undefined,
  grtRecipe = null,
  projectExport = undefined,
  assembly = undefined,
} = {}) {
  return {
    locale,
    session: {
      workspacePath: "D:/ws/demo",
      projectId: 7,
      projectName: "DemoProject",
    },
    initializer: {
      loading: false,
      optionsLoaded: true,
      optionsError: "",
      references: [{ referenceGenomeId: 1, name: "ref" }],
      datasets: [{ datasetId: 11, name: "hifiasm", contigCount: 10, totalLengthBp: 1_000_000 }],
      existingProjects: [{
        projectId: 7,
        projectName: "DemoProject",
        createdAt: "1710000000",
        referenceGenomeId: 1,
        primaryDatasetId: 11,
        supportDatasetIds: [],
        isProcessed: true,
      }],
      packageMetadata: packageMetadata || {
        packageMode: "fast",
        sequenceLayout: "partitioned",
        preassignedChr: true,
        chrAssignmentMinCoveragePercent: 60,
        selfAlignmentScope: "chr_partition",
        crossAlignmentScope: "chr_partition",
      },
      grtRecipe,
      ...(packageSummary !== undefined ? { packageSummary } : {}),
    },
    assembly: {
      finalPathByChr: {},
      ...(assembly || {}),
    },
    ...(projectExport ? { projectExport } : {}),
  };
}

function makeCatalogState({
  locale = "zh",
  count = 2,
  packageSummary = null,
  backbone = null,
  editorOpen = false,
} = {}) {
  const makeRow = (id, role, name, len, n50) => ({
    objectType: role === "reference" ? "reference" : "dataset",
    objectId: id,
    originalName: name,
    displayName: name,
    role,
    note: "",
    statistics: { sequenceCount: 5, totalLengthBp: len, n50, n90: Math.floor(n50 * 0.7) },
    locations: [],
    availableFileCount: 0,
    fastaAvailable: true,
  });
  const references = [makeRow(1, "reference", "backbone_or_ref", 142_480_000, 27_780_000)];
  const datasets = [makeRow(2, "primary", "hifiasm", 133_230_000, 25_860_000)];
  for (let index = 2; index < count; index += 1) {
    datasets.push(makeRow(index + 1, "support", `aux_${index}`, 120_000_000, 15_000_000));
  }
  const workspacePath = `/ws/pkg-${locale}-${count}-${packageSummary?.entryMode || "none"}`;
  const state = {
    locale,
    session: { workspacePath, projectId: 7 },
    initializer: {
      packageSummary,
      datasets: datasets.map((row) => ({
        datasetId: row.objectId,
        name: row.originalName,
        contigCount: 5,
        totalLengthBp: row.statistics.totalLengthBp,
      })),
      references: [{ referenceGenomeId: 1, name: "backbone_or_ref" }],
      existingProjects: [{ projectId: 7, supportDatasetIds: [] }],
    },
    ...(backbone
      ? {
          projectExport: {
            workspacePath,
            projectId: 7,
            grtProjectView: {
              recipe: { schemaVersion: "7" },
              backbone,
            },
          },
        }
      : {}),
  };
  state.initializer.projectCatalog = {
    key: projectCatalogKey(state),
    data: { projectId: 7, references, datasets },
    ...(editorOpen
      ? { editor: { key: "reference:1", displayName: "backbone_or_ref", note: "", focusField: "displayName" } }
      : {}),
  };
  return state;
}

test("Home header badges accurately reflect all 5 package types in zh and en", () => {
  const cases = [
    {
      name: "Mode A Full LGZ-only",
      packageSummary: {
        packageKind: "full",
        entryMode: "reference_lgz",
        referenceMode: "reference",
        lgzExecuted: true,
        readsQcEnabled: true,
        refinement: {
          hasAuto: false,
          hasGapAuto: false,
          hasTelAuto: false,
          hasManual: false,
          needsSequenceHydration: false,
          missingSequenceCount: 0,
        },
      },
      zh: {
        mustMatch: [
          /data-package-badge="delivery"[^>]*data-app-tooltip="含完整序列">Full<\/span>/,
          /data-package-badge="entry">Mode A · 参考引导 · LGZ<\/span>/,
          /data-package-badge="refinement">LGZ-only<\/span>/,
          /class="project-qc-tag is-enabled">Reads 质控 · 已启用<\/span>/,
        ],
        mustNotMatch: [/data-package-badge="hydration"|data-package-badge="comparison"|data-package-badge="donors"|自动精修|待补齐序列/],
      },
      en: {
        mustMatch: [
          /data-package-badge="delivery"[^>]*data-app-tooltip="Full sequences included">Full<\/span>/,
          /data-package-badge="entry">Mode A · Reference-guided · LGZ<\/span>/,
          /data-package-badge="refinement">LGZ-only<\/span>/,
          /class="project-qc-tag is-enabled">Reads QC · Enabled<\/span>/,
        ],
        mustNotMatch: [/data-package-badge="hydration"|data-package-badge="comparison"|data-package-badge="donors"|Auto refinement|Hydration needed/],
      },
    },
    {
      name: "Mode A Light + Gap+Tel auto needing hydration",
      packageSummary: {
        packageKind: "light",
        entryMode: "reference_lgz",
        referenceMode: "reference",
        lgzExecuted: true,
        readsQcEnabled: false,
        refinement: {
          hasAuto: true,
          hasGapAuto: true,
          hasTelAuto: true,
          hasManual: false,
          needsSequenceHydration: true,
          missingSequenceCount: 4,
        },
      },
      zh: {
        mustMatch: [
          /data-package-badge="delivery"[^>]*data-app-tooltip="轻量预览包，不含原始序列（尚缺 4 个序列对象）">Light<\/span>/,
          /data-package-badge="entry">Mode A · 参考引导 · LGZ<\/span>/,
          /data-package-badge="refinement">自动精修 · Gap \+ Tel<\/span>/,
          /class="project-package-tag is-warn" data-package-badge="hydration"[^>]*>待补齐序列 \(4\)<\/span>/,
        ],
        mustNotMatch: [/LGZ-only|project-qc-tag/],
      },
      en: {
        mustMatch: [
          /data-package-badge="delivery"[^>]*data-app-tooltip="Light preview package without sequence bytes \(4 sequence object\(s\) missing\)">Light<\/span>/,
          /data-package-badge="entry">Mode A · Reference-guided · LGZ<\/span>/,
          /data-package-badge="refinement">Auto refinement · Gap \+ Tel<\/span>/,
          /class="project-package-tag is-warn" data-package-badge="hydration"[^>]*>Hydration needed \(4\)<\/span>/,
        ],
        mustNotMatch: [/LGZ-only|project-qc-tag/],
      },
    },
    {
      name: "Mode B Backbone+LGZ",
      packageSummary: {
        packageKind: "full",
        entryMode: "backbone_lgz",
        referenceMode: "external",
        donorCount: 2,
        comparisonLabel: "B73_RefGen_v5",
        lgzExecuted: true,
        readsQcEnabled: false,
        refinement: {
          hasAuto: true,
          hasGapAuto: true,
          hasTelAuto: false,
          hasManual: false,
          needsSequenceHydration: false,
          missingSequenceCount: 0,
        },
      },
      zh: {
        mustMatch: [
          /data-package-badge="delivery"[^>]*>Full<\/span>/,
          /data-package-badge="entry">Mode B · 自备骨架 · LGZ<\/span>/,
          /data-package-badge="donors"[^>]*>2 个供体组装<\/span>/,
          /data-package-badge="comparison"[^>]*>外部参考：B73_RefGen_v5<\/span>/,
          /data-package-badge="refinement">自动精修 · Gap<\/span>/,
        ],
        mustNotMatch: [/LGZ-only|data-package-badge="hydration"/],
      },
      en: {
        mustMatch: [
          /data-package-badge="delivery"[^>]*>Full<\/span>/,
          /data-package-badge="entry">Mode B · User backbone · LGZ<\/span>/,
          /data-package-badge="donors"[^>]*>2 donors<\/span>/,
          /data-package-badge="comparison"[^>]*>External ref: B73_RefGen_v5<\/span>/,
          /data-package-badge="refinement">Auto refinement · Gap<\/span>/,
        ],
        mustNotMatch: [/LGZ-only|data-package-badge="hydration"/],
      },
    },
    {
      name: "Mode C Backbone Direct no-LGZ",
      packageSummary: {
        packageKind: "full",
        entryMode: "backbone_direct",
        referenceMode: "self_backbone",
        lgzExecuted: false,
        readsQcEnabled: false,
        refinement: {
          hasAuto: true,
          hasGapAuto: false,
          hasTelAuto: true,
          hasManual: false,
          needsSequenceHydration: false,
          missingSequenceCount: 0,
        },
      },
      zh: {
        mustMatch: [
          /data-package-badge="delivery"[^>]*>Full<\/span>/,
          /data-package-badge="entry">Mode C · 自备骨架直通（未运行 LGZ）<\/span>/,
          /data-package-badge="comparison"[^>]*>自身骨架对照<\/span>/,
          /data-package-badge="refinement">自动精修 · Tel<\/span>/,
        ],
        mustNotMatch: [/LGZ-only|data-package-badge="hydration"|data-package-badge="donors"/],
      },
      en: {
        mustMatch: [
          /data-package-badge="delivery"[^>]*>Full<\/span>/,
          /data-package-badge="entry">Mode C · Direct backbone \(no LGZ\)<\/span>/,
          /data-package-badge="comparison"[^>]*>Self-backbone axis<\/span>/,
          /data-package-badge="refinement">Auto refinement · Tel<\/span>/,
        ],
        mustNotMatch: [/LGZ-only|data-package-badge="hydration"|data-package-badge="donors"/],
      },
    },
    {
      name: "Legacy manual",
      packageSummary: {
        packageKind: "legacy",
        entryMode: "manual",
        referenceMode: null,
        lgzExecuted: false,
        readsQcEnabled: false,
        refinement: {
          hasAuto: false,
          hasGapAuto: false,
          hasTelAuto: false,
          hasManual: false,
          needsSequenceHydration: false,
          missingSequenceCount: 0,
        },
      },
      zh: {
        mustMatch: [/data-package-badge="entry">本地组装<\/span>/],
        mustNotMatch: [/data-package-badge="delivery"|data-package-badge="refinement"|data-package-badge="hydration"|LGZ-only/],
      },
      en: {
        mustMatch: [/data-package-badge="entry">Local assembly<\/span>/],
        mustNotMatch: [/data-package-badge="delivery"|data-package-badge="refinement"|data-package-badge="hydration"|LGZ-only/],
      },
    },
  ];

  for (const item of cases) {
    for (const locale of ["zh", "en"]) {
      const html = renderWorkspacePage(makeWorkspaceState({
        locale,
        packageSummary: item.packageSummary,
      }));
      assert.match(html, /class="project-heading-meta"/, `${item.name} (${locale}) should render header meta`);
      for (const pattern of item[locale].mustMatch) {
        assert.match(html, pattern, `${item.name} (${locale}) missing ${pattern}`);
      }
      for (const pattern of item[locale].mustNotMatch) {
        assert.doesNotMatch(html, pattern, `${item.name} (${locale}) unexpected ${pattern}`);
      }
    }
  }

  // Mode C with no auto refinement must NOT render LGZ-only because lgzExecuted is false.
  const directNoAutoHtml = renderWorkspacePage(makeWorkspaceState({
    locale: "en",
    packageSummary: {
      packageKind: "full",
      entryMode: "backbone_direct",
      referenceMode: "self_backbone",
      lgzExecuted: false,
      readsQcEnabled: false,
      refinement: {
        hasAuto: false,
        hasGapAuto: false,
        hasTelAuto: false,
        hasManual: false,
        needsSequenceHydration: false,
        missingSequenceCount: 0,
      },
    },
  }));
  assert.match(directNoAutoHtml, /Direct backbone \(no LGZ\)/);
  assert.doesNotMatch(directNoAutoHtml, /LGZ-only|data-package-badge="refinement"/);
});

test("Home header badges fall back gracefully without packageSummary and react to live hydration state", () => {
  const fallbackState = makeWorkspaceState({
    locale: "zh",
    packageSummary: null,
    packageMetadata: { packageMode: "light", sequenceLayout: "partitioned", preassignedChr: true },
    projectExport: {
      workspacePath: "D:/ws/demo",
      projectId: 7,
      grtProjectView: {
        recipe: { schemaVersion: "7" },
        backbone: { entry: { backbone_mode: "user_supplied", entry_mode: "C", reference_mode: "self_backbone" } },
      },
      refinementScopes: {
        hydration: { patchBytesAvailable: false, missingSequenceObjects: ["a".repeat(64), "b".repeat(64)] },
        scopes: [{
          scopeId: "auto",
          kind: "auto",
          tools: { gap: [{ tool: "degap", enabled: true }], tel: [{ tool: "teloclip", enabled: true }] },
        }],
      },
    },
  });
  const html = renderWorkspacePage(fallbackState);
  assert.match(html, /data-package-badge="delivery"[^>]*>Light<\/span>/);
  assert.match(html, /data-package-badge="entry">Mode C · 自备骨架直通（未运行 LGZ）<\/span>/);
  assert.match(html, /data-package-badge="comparison"[^>]*>自身骨架对照<\/span>/);
  assert.match(html, /data-package-badge="refinement">自动精修 · Gap \+ Tel<\/span>/);
  assert.match(html, /data-package-badge="hydration"[^>]*>待补齐序列 \(2\)<\/span>/);

  // Mode B fallback without packageSummary derives donor count and external --ref label from backbone.entry.
  const modeBFallbackHtml = renderWorkspacePage(makeWorkspaceState({
    locale: "en",
    packageSummary: null,
    packageMetadata: { packageMode: "full", sequenceLayout: "partitioned", preassignedChr: true },
    projectExport: {
      workspacePath: "D:/ws/demo",
      projectId: 7,
      grtProjectView: {
        recipe: { schemaVersion: "6" },
        backbone: {
          entry: {
            backbone_mode: "user_supplied",
            entry_mode: "B",
            reference_mode: "external",
            donor_datasets: ["hifiasm", "verkko"],
            comparison: { label: "T2T-CHM13" },
          },
        },
      },
    },
  }));
  assert.match(modeBFallbackHtml, /data-package-badge="entry">Mode B · User backbone · LGZ<\/span>/);
  assert.match(modeBFallbackHtml, /data-package-badge="donors"[^>]*>2 donors<\/span>/);
  assert.match(modeBFallbackHtml, /data-package-badge="comparison"[^>]*>External ref: T2T-CHM13<\/span>/);

  // Live hydrated scopes override stale needsSequenceHydration from initial packageSummary.
  const hydratedState = makeWorkspaceState({
    locale: "en",
    packageSummary: {
      packageKind: "light",
      entryMode: "reference_lgz",
      referenceMode: "reference",
      lgzExecuted: true,
      readsQcEnabled: false,
      refinement: {
        hasAuto: true,
        hasGapAuto: true,
        hasTelAuto: false,
        hasManual: false,
        needsSequenceHydration: true,
        missingSequenceCount: 3,
      },
    },
    projectExport: {
      workspacePath: "D:/ws/demo",
      projectId: 7,
      refinementScopes: {
        hydration: { patchBytesAvailable: true, missingSequenceObjects: [] },
        scopes: [{ scopeId: "auto", kind: "auto", tools: { gap: [{ tool: "degap", enabled: true }], tel: [] } }],
      },
    },
  });
  const hydratedHtml = renderWorkspacePage(hydratedState);
  assert.match(hydratedHtml, /data-package-badge="delivery"[^>]*data-app-tooltip="Light preview package without sequence bytes">Light<\/span>/);
  assert.doesNotMatch(hydratedHtml, /data-package-badge="hydration"|Hydration needed/);
});

test("Dataset catalog aligns reference role label to Initial backbone / 初始骨架 for Mode B & C across table, collapsed summary, and details dialog", () => {
  function renderCollapsedCatalog(options) {
    resetOverviewSectionsSession();
    const state = makeCatalogState({ ...options, count: 5 });
    toggleOverviewSection(state, "datasets");
    return renderProjectCatalog(state);
  }
  const userBackboneCases = [
    {
      label: "Mode B via projectBackbone",
      backbone: { entry: { backbone_mode: "user_supplied", entry_mode: "B", reference_mode: "external" } },
      packageSummary: null,
    },
    {
      label: "Mode C via packageSummary fallback",
      backbone: null,
      packageSummary: { packageKind: "full", entryMode: "backbone_direct", referenceMode: "self_backbone", lgzExecuted: false },
    },
    {
      label: "Mode B via packageSummary fallback",
      backbone: null,
      packageSummary: { packageKind: "full", entryMode: "backbone_lgz", referenceMode: "external", lgzExecuted: true },
    },
  ];

  for (const item of userBackboneCases) {
    for (const [locale, expected] of [["zh", "初始骨架"], ["en", "Initial backbone"]]) {
      const tableAndDialogHtml = renderProjectCatalog(makeCatalogState({
        locale,
        count: 2,
        backbone: item.backbone,
        packageSummary: item.packageSummary,
        editorOpen: true,
      }));
      const roleBadges = [...tableAndDialogHtml.matchAll(/<span class="project-dataset-role" data-dataset-role="reference">([^<]+)<\/span>/g)]
        .map((match) => match[1]);
      assert.deepEqual(roleBadges, [expected, expected], `${item.label} (${locale}) table + dialog badges`);

      const collapsedHtml = renderCollapsedCatalog({
        locale,
        backbone: item.backbone,
        packageSummary: item.packageSummary,
      });
      assert.match(
        collapsedHtml,
        new RegExp(`class="project-section-summary"[^>]*>${expected} 142\\.48 Mb`),
        `${item.label} (${locale}) collapsed summary`,
      );
    }
  }

  // Mode A and Legacy manual keep Reference / 参考.
  for (const summary of [
    { packageKind: "full", entryMode: "reference_lgz", referenceMode: "reference", lgzExecuted: true },
    { packageKind: "legacy", entryMode: "manual", referenceMode: null, lgzExecuted: false },
    null,
  ]) {
    for (const [locale, expected] of [["zh", "参考"], ["en", "Reference"]]) {
      const html = renderProjectCatalog(makeCatalogState({
        locale,
        count: 2,
        packageSummary: summary,
        editorOpen: true,
      }));
      const roleBadges = [...html.matchAll(/<span class="project-dataset-role" data-dataset-role="reference">([^<]+)<\/span>/g)]
        .map((match) => match[1]);
      assert.deepEqual(roleBadges, [expected, expected]);

      const collapsedHtml = renderCollapsedCatalog({ locale, packageSummary: summary });
      assert.match(collapsedHtml, new RegExp(`class="project-section-summary"[^>]*>${expected} 142\\.48 Mb`));
    }
  }
});

test("Refinement keeps Gap and Tel adoption counts separate in zh and en", () => {
  const buildState = (locale, effects, extra = {}) => ({
    locale,
    session: { projectId: 7, workspacePath: "/ws/ref-copy" },
    initializer: {
      ...(extra.packageSummary ? { packageSummary: extra.packageSummary } : {}),
    },
    projectExport: {
      projectId: 7,
      workspacePath: "/ws/ref-copy",
      grtProjectView: {
        recipe: { schemaVersion: "7" },
        autoRefinementEffects: effects,
      },
      ...(extra.refinementScopes ? { refinementScopes: extra.refinementScopes } : {}),
    },
  });

  // 1. Gap-only + Tel-only rows in the same table
  const singleFamilyEffects = [
    { tool: "quartet", project_adopted_gaps: 2, accepted_edits: 2, closed: 2, partial: 0, unfilled: 1, rejected: 0 },
    { tool: "teloclip", project_adopted_gaps: 3, accepted_edits: 3, closed: 3, partial: 0, unfilled: 0, rejected: 0 },
  ];
  const zhSingle = renderProjectRefinementCard(buildState("zh", singleFamilyEffects));
  assert.match(zhSingle, /项目采用过 2 个 Gap/);
  assert.match(zhSingle, /项目采用过 3 个端粒/);
  const enSingle = renderProjectRefinementCard(buildState("en", singleFamilyEffects));
  assert.match(enSingle, /2 gaps adopted by project/);
  assert.match(enSingle, /3 telomeres adopted by project/);

  // 2. Tel-only DEGAP row (via packageSummary)
  const telOnlySummary = {
    packageKind: "full",
    entryMode: "backbone_direct",
    lgzExecuted: false,
    refinement: { hasAuto: true, hasGapAuto: false, hasTelAuto: true },
  };
  const degapEffect = [
    { tool: "degap", project_adopted_gaps: 4, accepted_edits: 4, closed: 4, partial: 0, unfilled: 0, rejected: 0 },
  ];
  const zhTelDegap = renderProjectRefinementCard(buildState("zh", degapEffect, { packageSummary: telOnlySummary }));
  assert.match(zhTelDegap, /DEGAP TelSeeker<\/th>/);
  assert.match(zhTelDegap, /项目采用过 4 个端粒/);
  const enTelDegap = renderProjectRefinementCard(buildState("en", degapEffect, { packageSummary: telOnlySummary }));
  assert.match(enTelDegap, /4 telomeres adopted by project/);

  // 3. One batch, two DEGAP tools with independent denominators.
  const unifiedScopes = {
    scopes: [{
      scopeId: "auto",
      kind: "auto",
      tools: {
        gap: [{ tool: "degap", enabled: true }],
        tel: [{ tool: "degap", enabled: true }],
      },
    }],
  };
  for (const locale of ["zh", "en"]) {
    const html = renderProjectRefinementCard(buildState(locale, degapEffect, { refinementScopes: unifiedScopes }));
    assert.match(html, /data-refinement-kind="gap"[\s\S]*?DEGAP GapFiller[\s\S]*?4 \/ 4/);
    assert.match(html, /data-refinement-kind="tel"[\s\S]*?DEGAP TelSeeker/);
    assert.match(html, locale === "zh" ? /项目采用过 4 个 Gap/ : /4 gaps adopted by project/);
    assert.doesNotMatch(html, /is-kind-mixed|Gap \+ (Tel|端粒)|4 个位点|4 loci/);
  }
});

test("switchWorkspaceFromShell and closeProjectSession propagate and reset initializer.packageSummary", async () => {
  let state = {
    activeRoute: "importer",
    locale: "en",
    session: { workspacePath: "/ws/old", projectId: 1, projectName: "Old" },
    importer: { stages: [] },
    initializer: {
      existingProjects: [{ projectId: 1, projectName: "Old" }],
      grtRecipe: { readsQcEnabled: true },
      packageSummary: { packageKind: "light", entryMode: "reference_lgz", lgzExecuted: true },
    },
    assembly: {},
  };
  const store = {
    getState: () => state,
    setState: (patch) => { state = { ...state, ...patch }; },
  };

  const nextSummary = {
    packageKind: "full",
    entryMode: "backbone_direct",
    referenceMode: "self_backbone",
    lgzExecuted: false,
    readsQcEnabled: false,
    refinement: { hasAuto: false, hasGapAuto: false, hasTelAuto: false, hasManual: false, needsSequenceHydration: false, missingSequenceCount: 0 },
  };
  await switchWorkspaceFromShell(store, "/ws/new", {
    openWorkspace: async () => ({
      workspaceRoot: "/ws/new",
      references: [],
      datasets: [],
      existingProjects: [{ projectId: 2, projectName: "New" }],
      grtRecipe: null,
      packageSummary: nextSummary,
    }),
  });
  assert.deepEqual(store.getState().initializer.packageSummary, nextSummary);

  // Switching to a legacy workspace without packageSummary resets it to null (no stale leakage).
  await switchWorkspaceFromShell(store, "/ws/legacy", {
    openWorkspace: async () => ({
      workspaceRoot: "/ws/legacy",
      references: [],
      datasets: [],
      existingProjects: [{ projectId: 3, projectName: "Legacy" }],
    }),
  });
  assert.equal(store.getState().initializer.packageSummary, null);

  // Closing the session resets packageSummary and grtRecipe.
  store.setState({
    initializer: {
      ...store.getState().initializer,
      grtRecipe: { readsQcEnabled: true },
      packageSummary: nextSummary,
    },
  });
  closeProjectSession(store);
  assert.equal(store.getState().initializer.packageSummary, null);
  assert.equal(store.getState().initializer.grtRecipe, null);
});
