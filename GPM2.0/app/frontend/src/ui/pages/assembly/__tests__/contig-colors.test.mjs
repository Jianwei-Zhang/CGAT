import { renderProjectPreviewCard } from "../../project-preview-page.js";
import { buildProjectPreviewModel, previewProjectKey } from "../../project-preview-state.js";
import { getMessages } from "../../../i18n/index.js";
import { previewMutationStamp } from "../../../../services/preview-content-events.js";
import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import {
  buildDatasetSlotExportCss,
  contigDatasetSlotAttr,
  createContigColorResolver,
  createDatasetColorCatalog,
  DEFAULT_CONTIG_PALETTE,
  DARK_CONTIG_PALETTE,
  getContigPalette,
  getDatasetSlotColors,
} from "../contig-colors.js";
import { DEFAULT_APP_SETTINGS, setAppSettings } from "../../../../services/app-settings.js";
import { renderFinalPathCard, renderFinalPathGraph } from "../final-path-card.js";
import { buildViewportScopedSvgMarkup } from "../final-path-export-runtime.js";
import { buildProjectPreviewSvgSnapshot } from "../../project-preview-image-export.js";
import { paginateProjectPreview } from "../../project-preview-pdf-export.js";
import {
  PREVIEW_MODEL_VERSION,
  markPreviewDom,
  previewOverrideSignature,
  rememberProjectPreviewDom,
  restoreProjectPreviewDom,
} from "../../project-preview-cache.js";
import { renderAssemblyPage, createState } from "./tabs-semantics-harness.mjs";
import { createIdentityRenderState } from "./identity-render-fixture.mjs";
import { rememberAssemblyDom, restoreAssemblyDom, clearAssemblySessionCache } from "../../../shell/assembly-session-cache.js";

const css = (file) => readFileSync(new URL(`../../../../styles/${file}`, import.meta.url), "utf8");
const palette = DEFAULT_CONTIG_PALETTE;

function segment(id, datasetName, extra = {}) {
  return { segmentId: `seg-${id}`, type: "ctg", assemblyCtgId: id, datasetName,
    ctgName: "same-name", overallLen: 100, start: 1, end: 100, ...extra };
}

const colorContext = {
  primaryCtgs: [{ assemblyCtgId: 1 }, { assemblyCtgId: 4 }],
  supportCtgs: [{ assemblyCtgId: 2 }],
};
const segments = [
  segment(1, "hifiasm"),
  segment(2, "flye"),
  segment(3, "hifiasm", { sourceKind: "ref_segment", referenceChrName: "Chr01", memberStartBp: 1, memberEndBp: 100 }),
  segment(4, "flye", { ctgName: "derived-primary@Chr02" }),
  segment(null, "hifiasm", { segmentId: "source-only", source: { dataset: "flye", contig: "original" } }),
  segment(null, "flye", { segmentId: "split-copy", splitFragmentCtgId: 1, ctgName: "renamed-split@Chr02" }),
];

test("normal ctg colors share root tokens across Main/Local View and Project Export", () => {
  const base = css("base.css");
  const assembly = css("assembly.css");
  const project = css("project-export.css");
  for (const [role, colors] of Object.entries(palette)) {
    for (const [key, value] of Object.entries(colors)) {
      assert.ok(base.includes(`--ctg-${role}-${key}: ${value};`));
      assert.ok(assembly.includes(`var(--ctg-${role}-${key})`));
      assert.ok(project.includes(`var(--ctg-${role}-${key})`));
    }
  }
  for (const [selector, role] of [[".track-ctg", "primary"], [".track-ctg.is-companion", "companion"], [".track-ctg.is-ref.is-active", "ref"]]) {
    const block = assembly.slice(assembly.indexOf(`${selector} {`)).split("}")[0];
    assert.ok(block.includes(`fill: var(--ctg-${role}-fill);`));
    assert.ok(block.includes(`stroke: var(--ctg-${role}-stroke);`));
  }
  assert.ok(assembly.includes(".track-ctg.is-active {\n  fill: #b9d0ea;"), "keep transient selection styling");
});

test("roles follow track IDs, canonical sources and Ref, never display names or chromosome suffixes", () => {
  const resolve = createContigColorResolver({ primaryDatasetName: " HIFIASM ", ...colorContext });
  const before = JSON.stringify(segments);
  assert.deepEqual(segments.map(resolve), ["primary", "companion", "ref", "primary", "companion", "primary"]);
  assert.equal(resolve(segment(99, "flye")), "companion");
  assert.equal(resolve(segment(99, "flye", { source: { dataset: "hifiasm" } })), "primary");
  assert.equal(resolve(segment(99, "")), "primary");
  assert.equal(JSON.stringify(segments), before, "color resolution must not rewrite source or coordinates");
});

test("missing primary dataset metadata does not classify every ctg as a companion", () => {
  for (const primaryDatasetName of ["", "-"]) {
    const resolve = createContigColorResolver({ primaryDatasetName });
    assert.equal(resolve(segment(1, "hifiasm")), "primary");
  }
});

test("Final Path and Project Path Overview render the same stable tone for each ctg without forced selection", () => {
  const entry = { chrName: "Chr02", mode: "segments", segments };
  const graph = renderFinalPathGraph({
    escapeAttr: String, escapeHtml: String, finalPathEntry: entry,
    primaryDatasetName: "hifiasm", ctgColorContext: colorContext,
  });
  const state = {
    session: { workspacePath: "/tmp/ws", projectId: 7, projectName: "p1" },
    initializer: { datasets: [{ datasetId: 1, name: "hifiasm" }], existingProjects: [{ projectId: 7, primaryDatasetId: 1 }] },
    assembly: { chrCtgs: [colorContext.primaryCtgs[0]], supportChrCtgs: colorContext.supportCtgs },
    projectExport: { projectId: 7, loaded: true, mutationStamp: previewMutationStamp({ workspaceRoot: "/tmp/ws", projectId: 7 }), workspacePath: "/tmp/ws", primaryCtgsByChr: { Chr02: colorContext.primaryCtgs }, finalPathByChr: { Chr02: entry } },
  };
  const before = JSON.stringify(state);
  const [card] = buildProjectPreviewModel({ chromosomes: [{ chrName: "Chr02" }],
    datasets: state.initializer.datasets, project: state.initializer.existingProjects[0],
    ctgs: [...colorContext.primaryCtgs.map(ctg => ({ ...ctg, datasetId: 1 })), ...colorContext.supportCtgs.map(ctg => ({ ...ctg, datasetId: 2 }))], finalPathByChr: { Chr02: entry } });
  const html = renderProjectPreviewCard(card, getMessages("en", "projectPreview"));
  const roles = ["", " is-companion", " is-ref", "", " is-companion", ""];
  assert.deepEqual([...graph.matchAll(/<rect\s+class="(track-ctg[^"]*)"/g)].map(m => m[1]), roles.map(role => `track-ctg${role}`));
  assert.doesNotMatch(graph, /class="track-ctg(?:-group)? is-active/);
  assert.deepEqual(card.paths[0].parts.map(part => part.role), ["primary", "companion", "ref", "primary", "companion", "primary"]);
  assert.equal((html.match(/data-final-path-kind="ctg"/g) || []).length, segments.length);
  assert.equal(JSON.stringify(state), before);
  const snapshot = buildProjectPreviewSvgSnapshot({ ...state, projectPreview: { key: previewProjectKey(state), cards: [card],
    modelVersion: PREVIEW_MODEL_VERSION, loaded: true, localSignature: previewOverrideSignature({}, {}), mutationStamp: state.projectExport.mutationStamp } });
  const colors = [...snapshot.svgMarkup.matchAll(/height="16" fill="([^"]+)" stroke="none"/g)].map(m => m[1]);
  assert.deepEqual(colors.slice(0, segments.length), [palette.primary, palette.companion, palette.ref, palette.primary, palette.companion, palette.primary].map(p => p.fill));
});

test("headless exports have the same palette fallbacks as the app", () => {
  assert.deepEqual(getContigPalette(), palette);
});

test("standalone exports keep the light publication palette even while the app runs in dark mode", () => {
  const originalDocument = globalThis.document;
  const originalGetComputedStyle = globalThis.getComputedStyle;
  try {
    globalThis.document = { documentElement: { dataset: { theme: "dark" } } };
    let computedStyleReads = 0;
    globalThis.getComputedStyle = () => {
      computedStyleReads += 1;
      return { getPropertyValue: () => " #112233 " };
    };
    assert.deepEqual(getContigPalette(), palette);
    assert.equal(computedStyleReads, 0, "a dark mounted app must not leak dark tokens into exports");

    globalThis.document.documentElement.dataset.theme = "light";
    assert.equal(getContigPalette().primary.fill, "#112233", "light theme still resolves live tokens");
  } finally {
    if (originalDocument === undefined) delete globalThis.document;
    else globalThis.document = originalDocument;
    if (originalGetComputedStyle === undefined) delete globalThis.getComputedStyle;
    else globalThis.getComputedStyle = originalGetComputedStyle;
  }
});

test("dark theme remaps every contig role to a deeper fill with lighter ink", () => {
  const luminance = (hex) => {
    const [r, g, b] = hex.replace("#", "").match(/../g).map((channel) => parseInt(channel, 16));
    return 0.2126 * r + 0.7152 * g + 0.0722 * b;
  };
  for (const role of ["primary", "companion", "ref"]) {
    const dark = DARK_CONTIG_PALETTE[role];
    const light = palette[role];
    assert.ok(luminance(dark.fill) < luminance(light.fill) - 40, `${role} fill is deeper in dark`);
    assert.ok(luminance(dark.stroke) > luminance(dark.fill), `${role} stroke reads against its fill`);
    assert.ok(luminance(dark.text) > luminance(dark.fill) + 120, `${role} ink contrasts its fill`);
  }
  // Role separation survives the dark remap in fill, stroke and ink.
  for (const property of ["fill", "stroke", "text"]) {
    const values = ["primary", "companion", "ref"].map((role) => DARK_CONTIG_PALETTE[role][property]);
    assert.equal(new Set(values).size, 3, `${property} stays distinct per role`);
  }
});

test("standalone SVG exports resolve current root tokens instead of leaking app-only CSS variables", () => {
  const originalDocument = globalThis.document;
  const originalGetComputedStyle = globalThis.getComputedStyle;
  try {
    globalThis.document = { documentElement: {} };
    globalThis.getComputedStyle = () => ({ getPropertyValue: key => key === "--ctg-primary-fill" ? " #abc123 " : "" });
    assert.equal(getContigPalette().primary.fill, "#abc123");
    assert.equal(getContigPalette().companion.fill, palette.companion.fill);
    const svg = buildViewportScopedSvgMarkup({ svgMarkup: '<svg><rect class="track-ctg" /></svg>', width: 100, height: 50 });
    assert.match(svg, /\.track-ctg\{fill:#abc123;/);
    assert.doesNotMatch(svg, /var\(--ctg-/);
  } finally {
    if (originalDocument === undefined) delete globalThis.document;
    else globalThis.document = originalDocument;
    if (originalGetComputedStyle === undefined) delete globalThis.getComputedStyle;
    else globalThis.getComputedStyle = originalGetComputedStyle;
  }
});

test("canonical cross-view dataset slots stay identical across Home Preview, Main View, Local View, Final Path, and exports", () => {
  const originalDocument = globalThis.document;
  try {
    globalThis.document = {
      documentElement: {
        dataset: { theme: "dark" },
        style: { setProperty() {}, removeProperty() {} },
      },
    };
    const datasets = [
      { datasetId: 10, name: "Hifiasm_P", displayOrder: 1 },
      { datasetId: 20, name: "Flye_A1", displayOrder: 2 },
      { datasetId: 30, name: "Verkko_A2", displayOrder: 3 },
      { datasetId: 40, name: "Canu_A3", displayOrder: 4 },
    ];
    const project = {
      projectId: 9,
      primaryDatasetId: 10,
      supportDatasetIds: [40, 20, 30], // deliberately unsorted to verify canonical (displayOrder, datasetId) ordering
    };
    const catalog = createDatasetColorCatalog({
      primaryDatasetId: project.primaryDatasetId,
      supportDatasetIds: project.supportDatasetIds,
      datasets,
    });
    assert.equal(catalog.getSlot({ datasetId: 10 }), 0);
    assert.equal(catalog.getSlot({ datasetId: 20 }), 1);
    assert.equal(catalog.getSlot({ datasetId: 30 }), 2);
    assert.equal(catalog.getSlot({ datasetId: 40 }), 3);
    assert.equal(catalog.resolve({ role: "ref" }).slot, null);

    // Default "role" mode emits zero data-ctg-ds-slot attributes.
    setAppSettings({ ...DEFAULT_APP_SETTINGS, denovoColorMode: "role" }, { persist: false });
    assert.equal(contigDatasetSlotAttr(2, { role: "companion" }), "");

    // Switch to perDataset mode (while UI is in dark mode to also prove exports stay light!).
    setAppSettings({ ...DEFAULT_APP_SETTINGS, theme: "dark", denovoColorMode: "perDataset" }, { persist: false });

    const ctgs = [
      { assemblyCtgId: 101, datasetId: 10, datasetName: "Hifiasm_P", name: "p_ctg1", originId: "p_ctg1", totalLength: 1000, lengthBp: 1000, startBp: 1, endBp: 1000, assignedChrName: "Chr01", anchorStart: 0, orient: "+", hits: [] },
      // Auxiliary Verkko_A2 (datasetId 30 -> Slot 2) moved onto Primary track!
      { assemblyCtgId: 102, datasetId: 30, datasetName: "Verkko_A2", name: "moved_a2", originId: "moved_a2", totalLength: 900, lengthBp: 900, startBp: 1001, endBp: 1900, assignedChrName: "Chr01", anchorStart: 1000, orient: "+", hits: [] },
      { assemblyCtgId: 201, datasetId: 20, datasetName: "Flye_A1", name: "a1_ctg", originId: "a1_ctg", totalLength: 800, lengthBp: 800, startBp: 1, endBp: 800, assignedChrName: "Chr01", anchorStart: 0, orient: "+", hits: [] },
      { assemblyCtgId: 401, datasetId: 40, datasetName: "Canu_A3", name: "a3_ctg", originId: "a3_ctg", totalLength: 700, lengthBp: 700, startBp: 1, endBp: 700, assignedChrName: "Chr01", anchorStart: 0, orient: "+", hits: [] },
    ];
    const fpSegments = [
      { segmentId: "fp-p", type: "ctg", assemblyCtgId: 101, datasetId: 10, datasetName: "Hifiasm_P", ctgName: "p_ctg1", originId: "p_ctg1", overallLen: 1000, start: 1, end: 1000, orient: "+" },
      { segmentId: "fp-a1", type: "ctg", assemblyCtgId: 201, datasetId: 20, datasetName: "Flye_A1", ctgName: "a1_ctg", originId: "a1_ctg", overallLen: 800, start: 1, end: 800, orient: "+" },
      { segmentId: "fp-a2", type: "ctg", assemblyCtgId: 102, datasetId: 30, datasetName: "Verkko_A2", ctgName: "moved_a2", originId: "moved_a2", overallLen: 900, start: 1, end: 900, orient: "+" },
      { segmentId: "fp-a3", type: "ctg", assemblyCtgId: 401, datasetId: 40, datasetName: "Canu_A3", ctgName: "a3_ctg", originId: "a3_ctg", overallLen: 700, start: 1, end: 700, orient: "+" },
      { segmentId: "fp-ref", type: "ctg", sourceKind: "ref_segment", referenceChrName: "Chr01", ctgName: "Chr01:1-500", overallLen: 500, start: 1, end: 500, memberStartBp: 1, memberEndBp: 500 },
      { segmentId: "fp-gap", type: "gap", gapLen: 100 },
    ];
    const fpEntry = { chrName: "Chr01", mode: "segments", segments: fpSegments };

    // 1. Home Pseudomolecule Preview + SVG/PDF export
    const [card] = buildProjectPreviewModel({
      chromosomes: [{ chrName: "Chr01", chrLength: 4000, chrOrder: 1 }],
      referenceGenomeId: 1,
      datasets,
      project,
      ctgs,
      finalPathByChr: { Chr01: fpEntry },
    });
    assert.deepEqual(
      card.tracks.map((t) => [t.name, t.datasetSlot]),
      [["Hifiasm_P", 0], ["Flye_A1", 1], ["Verkko_A2", 2], ["Canu_A3", 3]],
    );
    assert.deepEqual(
      card.paths[0].parts.map((p) => (p.gap ? "gap" : p.role === "ref" ? "ref" : p.datasetSlot)),
      [0, 1, 2, 3, "ref", "gap"],
    );
    const previewHtml = renderProjectPreviewCard(card, getMessages("en", "projectPreview"));
    for (const slot of [0, 1, 2, 3]) {
      assert.match(previewHtml, new RegExp(`var\\(--ctg-ds-${slot}-fill,`));
      assert.match(previewHtml, new RegExp(`var\\(--ctg-ds-${slot}-stroke,`));
    }
    assert.match(previewHtml, /var\(--ctg-ref-fill, #cfcfcf\)/);

    const previewState = {
      locale: "en",
      session: { workspacePath: "/ws/per-ds", projectId: 9, projectName: "per-ds-proj" },
      initializer: { datasets, existingProjects: [project] },
      projectPreview: {
        key: previewProjectKey({ session: { workspacePath: "/ws/per-ds", projectId: 9 } }),
        cards: [card],
        modelVersion: PREVIEW_MODEL_VERSION,
        loaded: true,
        localSignature: previewOverrideSignature({}, {}),
        mutationStamp: previewMutationStamp({ workspaceRoot: "/ws/per-ds", projectId: 9 }),
      },
    };
    const previewSnapshot = buildProjectPreviewSvgSnapshot(previewState);
    assert.doesNotMatch(previewSnapshot.svgMarkup, /var\(--ctg-/);
    const expectedLightFills = [0, 1, 2, 3].map((slot) => getDatasetSlotColors(slot, { dark: false }).fill);
    for (const fill of expectedLightFills) {
      assert.ok(previewSnapshot.svgMarkup.includes(`fill="${fill}"`), `preview SVG export uses light fill ${fill}`);
    }
    const pdfPages = paginateProjectPreview(previewSnapshot);
    assert.ok(pdfPages.length >= 1);
    for (const fill of expectedLightFills) {
      assert.ok(pdfPages[0].snapshot.svgMarkup.includes(`fill="${fill}"`), `preview PDF page uses light fill ${fill}`);
    }

    // 2. Assembly Main View (including auxiliary Verkko_A2 contig moved onto Primary track!)
    const mainState = createState({
      session: { workspacePath: "/ws/per-ds", projectId: 9, projectName: "per-ds-proj" },
      initializer: { datasets, existingProjects: [project] },
      assembly: {
        selectedChrName: "Chr01",
        chromosomes: [{ chrName: "Chr01", chrOrder: 1, chrLength: 4000, ctgCount: 2, placedBp: 1900 }],
        chrCtgs: [ctgs[0], ctgs[1]], // p_ctg1 (slot 0) + moved_a2 from Verkko_A2 (slot 2)
        supportDatasetId: 20,
        supportChrCtgs: [ctgs[2]], // a1_ctg from Flye_A1 (slot 1)
        supportMirroredCtgs: [{ ...ctgs[3], mirrorChrName: "Chr01" }], // Canu_A3 (slot 3)
        finalPathByChr: { Chr01: fpEntry },
      },
    });
    const mainHtml = renderAssemblyPage(mainState);
    assert.match(mainHtml, /data-ctg-ds-slot="0"[^>]*data-track-contig-id="101"/, "primary contig gets slot 0");
    assert.match(mainHtml, /data-ctg-ds-slot="2"[^>]*data-track-contig-id="102"/, "moved auxiliary contig on primary track keeps its dataset slot 2");
    assert.match(mainHtml, /data-ctg-ds-slot="1"[^>]*data-track-contig-id="201"/, "auxiliary track contig gets slot 1");

    // 3. Assembly Final Path Graph + Table Sort Cards + Standalone Export SVG
    const fpColorContext = {
      primaryDatasetId: project.primaryDatasetId,
      supportDatasetIds: project.supportDatasetIds,
      datasets,
      primaryCtgs: [ctgs[0], ctgs[1]],
      supportCtgs: [ctgs[2]],
      supportMirroredCtgs: [ctgs[3]],
    };
    const fpGraph = renderFinalPathGraph({
      escapeAttr: String, escapeHtml: String, finalPathEntry: fpEntry,
      primaryDatasetName: "Hifiasm_P", ctgColorContext: fpColorContext,
    });
    assert.match(fpGraph, /data-ctg-ds-slot="0"[\s\S]*?data-final-path-segment-id="fp-p"/);
    assert.match(fpGraph, /data-ctg-ds-slot="1"[\s\S]*?data-final-path-segment-id="fp-a1"/);
    assert.match(fpGraph, /data-ctg-ds-slot="2"[\s\S]*?data-final-path-segment-id="fp-a2"/);
    assert.match(fpGraph, /data-ctg-ds-slot="3"[\s\S]*?data-final-path-segment-id="fp-a3"/);
    assert.doesNotMatch(fpGraph, /data-ctg-ds-slot="\d+"[^>]*data-final-path-segment-id="fp-ref"/);

    const fpTable = renderFinalPathCard({
      projectName: "per-ds-proj", chrName: "Chr01", finalPathEntry: fpEntry,
      viewMode: "table", primaryDatasetName: "Hifiasm_P", ctgColorContext: fpColorContext,
    }, { escapeAttr: String, escapeHtml: String, i18n: getMessages("en", "assembly") });
    assert.match(fpTable, /data-final-path-row-id="fp-p"[^>]*data-ctg-ds-slot="0"/);
    assert.match(fpTable, /data-final-path-row-id="fp-a1"[^>]*data-ctg-ds-slot="1"/);
    assert.match(fpTable, /data-final-path-row-id="fp-a2"[^>]*data-ctg-ds-slot="2"/);
    assert.match(fpTable, /data-final-path-row-id="fp-a3"[^>]*data-ctg-ds-slot="3"/);
    assert.doesNotMatch(fpTable, /data-final-path-row-id="fp-ref"[^>]*data-ctg-ds-slot=/);

    const fpExportSvg = buildViewportScopedSvgMarkup({
      svgMarkup: fpGraph.match(/<svg[\s\S]*<\/svg>/)[0],
      width: 1200,
      height: 154,
    });
    assert.doesNotMatch(fpExportSvg, /var\(--ctg-/);
    for (let slot = 0; slot <= 3; slot += 1) {
      const light = getDatasetSlotColors(slot, { dark: false });
      assert.ok(fpExportSvg.includes(`data-ctg-ds-slot="${slot}"`), `Final Path export keeps slot ${slot} attr`);
      assert.ok(fpExportSvg.includes(`fill:${light.fill};stroke:${light.stroke};`), `Final Path export embeds light slot ${slot} CSS`);
    }
    // High slot (>=10) export CSS is also emitted cleanly when observed.
    const slot12Css = buildDatasetSlotExportCss({ slots: [12] });
    assert.ok(slot12Css.includes(`data-ctg-ds-slot="12"`));
    assert.ok(slot12Css.includes(getDatasetSlotColors(12, { dark: false }).fill));

    // 4. Assembly Local View (composition, pairwise 2-contig, and track-pair modes) uses identical dataset slots.
    for (const localMode of ["composition", "2-contig", "track-pair"]) {
      const localState = createIdentityRenderState(localMode);
      const localHtml = renderAssemblyPage(localState);
      assert.match(localHtml, /class="track-ctg subview-track-ctg[^"]*" data-ctg-ds-slot="0"/, `${localMode} primary slot 0`);
      assert.match(localHtml, /class="track-ctg subview-track-ctg is-companion[^"]*" data-ctg-ds-slot="1"/, `${localMode} companion slot 1`);
    }

    // 5. DOM caches invalidate when denovoColorMode toggles.
    const fakePreviewHost = {
      childNodes: [{ id: "node" }],
      querySelector: () => ({}),
      replaceChildren() {},
    };
    markPreviewDom(fakePreviewHost, previewState);
    rememberProjectPreviewDom(fakePreviewHost);
    assert.equal(restoreProjectPreviewDom(fakePreviewHost, previewState), true);
    setAppSettings({ ...DEFAULT_APP_SETTINGS, denovoColorMode: "role" }, { persist: false });
    assert.equal(restoreProjectPreviewDom(fakePreviewHost, previewState), false, "preview DOM cache invalidates on color mode toggle");

    clearAssemblySessionCache();
    const fakeAssemblyHost = {
      dataset: { route: "assembly" },
      childNodes: [{ id: "asm" }],
      querySelector: () => null,
      querySelectorAll: () => [],
      replaceChildren() {},
    };
    rememberAssemblyDom(fakeAssemblyHost, mainState);
    assert.equal(restoreAssemblyDom(fakeAssemblyHost, mainState), true);
    setAppSettings({ ...DEFAULT_APP_SETTINGS, denovoColorMode: "perDataset" }, { persist: false });
    assert.equal(restoreAssemblyDom(fakeAssemblyHost, mainState), false, "assembly DOM cache invalidates on color mode toggle");
  } finally {
    clearAssemblySessionCache();
    setAppSettings(DEFAULT_APP_SETTINGS, { persist: false });
    if (originalDocument === undefined) delete globalThis.document;
    else globalThis.document = originalDocument;
  }
});

test("createDatasetColorCatalog preserves supportDatasetIds order without displayOrder, resolves splitFromAssemblyCtgId, and skips refinement_patch", () => {
  const catalog = createDatasetColorCatalog({
    primaryDatasetId: 1,
    supportDatasetIds: [8, 4],
    datasets: [
      { datasetId: 1, name: "Primary_DS" },
      { datasetId: 4, name: "Support_Four" },
      { datasetId: 8, name: "Support_Eight" },
    ],
    supportCtgs: [
      { assemblyCtgId: 501, datasetId: 8, datasetName: "Support_Eight" },
    ],
    segments: [
      { type: "ctg", sourceKind: "refinement_patch", refinementPatchSha256: "abc123", ctgName: "patch_1" },
    ],
  });
  assert.equal(catalog.getSlot({ datasetId: 1 }), 0);
  assert.equal(catalog.getSlot({ datasetId: 8 }), 1, "supportDatasetIds rank 0 wins over workspace ID sort");
  assert.equal(catalog.getSlot({ datasetId: 4 }), 2, "supportDatasetIds rank 1 wins over workspace ID sort");
  assert.equal(
    catalog.resolve({ type: "ctg", assemblyCtgId: null, splitFromAssemblyCtgId: 501 }).slot,
    1,
    "rewritten split segment with assemblyCtgId: null resolves via splitFromAssemblyCtgId",
  );
  assert.equal(
    catalog.resolve({ type: "ctg", sourceKind: "refinement_patch", refinementPatchSha256: "abc123" }).slot,
    null,
    "manual refinement_patch keeps patch styling without allocating a dataset slot",
  );
  assert.equal(catalog.entries().length, 3, "refinement_patch does not allocate an extra catalog entry");
});
