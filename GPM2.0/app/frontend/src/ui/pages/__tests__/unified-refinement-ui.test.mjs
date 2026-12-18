import test from "node:test";
import assert from "node:assert/strict";

import {
  MANUAL_REFINEMENT_GAP_TOOLS,
  MANUAL_REFINEMENT_TEL_TOOLS,
  addManualRefinementTelTool,
  buildManualRefinementExportRequest,
  countManualRefinementJobs,
  normalizeManualRefinementTools,
  removeManualRefinementTelTool,
  resolveManualRefinementTelCandidate,
} from "../assembly/manual-refinement-state.js";
import { renderManualRefinementCard } from "../assembly/manual-refinement-card.js";
import {
  renderProjectRefinementCard,
  runCommitRefinementSelection,
  runPreviewRefinementSelection,
} from "../project-refinement-view.js";

function createStore(initial) {
  let state = initial;
  return {
    getState: () => state,
    setState: (patch) => {
      state = { ...state, ...(typeof patch === "function" ? patch(state) : patch) };
    },
  };
}

test("manual refinement enforces locus-priority-v2 ordering and multi-tool Tel selection without silent DEGAP fallback", () => {
  assert.deepEqual(MANUAL_REFINEMENT_GAP_TOOLS, ["degap", "tgsgapcloser", "quartet", "lrgapcloser"]);
  assert.deepEqual(MANUAL_REFINEMENT_TEL_TOOLS, ["degap", "teloclip", "telocomp"]);

  // Canonicalizes telseeker alias in Tel namespace and orders by locus-priority-v2.
  assert.deepEqual(
    normalizeManualRefinementTools(["telocomp", "telseeker", "teloclip"], "tel_right"),
    ["degap", "teloclip", "telocomp"],
  );

  const entry = {
    chrName: "Chr01",
    segments: [
      { segmentId: "ctg-L", type: "ctg", assemblyCtgId: 1, ctgName: "ctg-L", start: 1, end: 100, overallLen: 100 },
      { segmentId: "gap-1", type: "gap", gapSizeBp: 100 },
      { segmentId: "ctg-R", type: "ctg", assemblyCtgId: 2, ctgName: "ctg-R", start: 1, end: 100, overallLen: 100 },
    ],
  };
  const telCand = resolveManualRefinementTelCandidate(entry, "ctg-R", "right", "teloclip");
  let loci = addManualRefinementTelTool([], telCand, "teloclip").loci;
  loci = addManualRefinementTelTool(loci, telCand, "telocomp").loci;
  assert.deepEqual(loci[0].tools, ["teloclip", "telocomp"]);
  assert.equal(countManualRefinementJobs(loci), 2);

  const built = buildManualRefinementExportRequest({ loci }, { scope: "all", locale: "en" });
  assert.equal(built.ok, true);
  assert.deepEqual(built.request.loci, [
    { chr: "Chr01", kind: "tel_right", segment_id: "ctg-R", tools: ["teloclip", "telocomp"] },
  ]);

  // Removing all tools from a Tel locus removes the locus cleanly (never silently re-enables DEGAP).
  loci = removeManualRefinementTelTool(loci, telCand.locusKey, "teloclip");
  assert.deepEqual(loci[0].tools, ["telocomp"]);
  loci = removeManualRefinementTelTool(loci, telCand.locusKey, "telocomp");
  assert.equal(loci.length, 0);

  // Manual task card renders one row per (telomere x tool) aligned with Gap, plus project default motif hint.
  const html = renderManualRefinementCard(
    {
      chrName: "Chr01",
      telomereMotifs: ["TTTAGGG"],
      locale: "en",
      manualRefinement: {
        panelOpen: true,
        loci: [
          { chr: "Chr01", kind: "tel_right", segmentId: "ctg-R", label: "ctg-R", tools: ["teloclip", "telocomp"], motif: "" },
        ],
      },
    },
    { escapeAttr: (s) => String(s), escapeHtml: (s) => String(s) },
  );
  assert.equal((html.match(/class="manual-ref-tel-row/g) || []).length, 2);
  assert.equal((html.match(/data-manual-ref-motif-input/g) || []).length, 1);
  assert.doesNotMatch(html, /DEGAP TelSeeker/);
  assert.match(html, /manual-ref-tool-badge is-tool-teloclip">Teloclip<\/span>/);
  assert.match(html, /manual-ref-tool-badge is-tool-telocomp">Telocomp<\/span>/);
  assert.match(html, /data-manual-ref-motif-default-hint[^>]*>Default motif: TTTAGGG</);
  assert.match(html, /placeholder="Default: TTTAGGG"/);
});

test("unified Project -> Refinement card renders Gap + Tel tool scopes, Light hydration banner, and preview->commit with stale guard", async () => {
  const scopesPayload = {
    projectId: 7,
    revision: 3,
    policyId: "locus-priority-v2",
    hydration: {
      preview: true,
      patchBytesAvailable: false,
      missingSequenceObjects: ["a".repeat(64)],
    },
    scopes: [
      {
        scopeId: "auto",
        kind: "auto",
        policy: "locus-priority-v2",
        activeGeneration: "1".repeat(64),
        masks: {
          "gap:degap": true,
          "gap:tgsgapcloser": true,
          "gap:quartet": true,
          "tel:degap": true,
          "tel:teloclip": true,
        },
        tools: {
          gap: [
            { tool: "degap", enabled: true },
            { tool: "tgsgapcloser", enabled: true },
            { tool: "quartet", enabled: true },
          ],
          tel: [
            { tool: "degap", enabled: true },
            { tool: "teloclip", enabled: true },
          ],
        },
        counts: {
          gap: { scheduled: 2, admitted: 2, applied: 2 },
          tel: { scheduled: 2, admitted: 1, applied: 1 },
        },
        loci: [
          {
            slot: "tel:Chr01:L",
            chr: "Chr01",
            family: "tel",
            ownerScope: "auto",
            mode: "priority",
            activeCandidateId: null,
            activeTool: null,
            candidates: [
              { candidateId: "cid-l-degap", tool: "degap", status: "unchanged", hydrated: true, applied: false, proof: { target: false, decision: "unchanged", reason: "no_candidate" } },
              { candidateId: "cid-l-tc", tool: "teloclip", status: "unchanged", hydrated: true, applied: false, proof: { target: false, decision: "unchanged", reason: "no_candidate" } },
            ],
          },
          {
            slot: "tel:Chr01:R",
            chr: "Chr01",
            family: "tel",
            ownerScope: "auto",
            mode: "priority",
            activeCandidateId: "cid-degap",
            activeTool: "degap",
            candidates: [
              { candidateId: "cid-degap", tool: "degap", status: "extended", hydrated: false, applied: true, proof: { target: true, accepted_delta_bp: 30, support_tier: "high" } },
              { candidateId: "cid-tc", tool: "teloclip", status: "extended", hydrated: false, applied: false, proof: { target: true, accepted_delta_bp: 42, support_tier: "medium" } },
            ],
          },
        ],
      },
    ],
  };

  const store = createStore({
    locale: "en",
    session: { workspacePath: "/ws", projectId: 7 },
    initializer: { projectRefinementUi: {} },
    assembly: { finalPathByChr: {} },
    projectExport: {
      projectId: 7,
      workspacePath: "/ws",
      grtProjectView: { recipe: {}, autoRefinementEffects: [] },
      manualRefinementResults: [],
      refinementScopes: scopesPayload,
    },
  });

  const html = renderProjectRefinementCard(store.getState());
  // ONE unified Import Patch button; Home renders statistical table + Light hydration banner only
  // (per-locus selection and version switching live in Assembly -> Final Path right-click menu).
  assert.equal((html.match(/data-project-refinement-import/g) || []).length, 1);
  assert.match(html, /data-ref-hydration-banner/);
  assert.match(html, /<table class="project-refinement-table"/);
  assert.doesNotMatch(html, /has-action-column/);
  assert.match(html, /<span>Resolved<\/span><span class="project-refinement-col-help"[^>]*data-app-tooltip="[^"]+">\?<\/span>/);
  assert.match(html, /<td class="project-refinement-kind-cell" rowspan="3"><span class="project-refinement-kind-badge is-kind-gap" data-refinement-kind="gap">Gap<\/span><\/td>/);
  assert.match(html, /<tr class="project-refinement-row is-family-start">\s*<td class="project-refinement-kind-cell is-last-row-span" rowspan="2"><span class="project-refinement-kind-badge is-kind-tel" data-refinement-kind="tel">Tel<\/span><\/td>/);
  assert.match(html, /DEGAP GapFiller<\/th>/);
  assert.match(html, /TGS-GapCloser<\/th>/);
  assert.match(html, /quarTeT<\/th>/);
  assert.match(html, /aria-label="View result details: DEGAP TelSeeker"[\s\S]*?1 \/ 1[\s\S]*?1 in use/);
  assert.match(html, /aria-label="View result details: Teloclip"[\s\S]*?1 \/ 1[\s\S]*?Not in use/);
  assert.doesNotMatch(html, /data-ref-scope-tool-checkbox|data-ref-scope-toggle-loci|data-ref-selection-preview/);

  // Preview -> Commit flow with stale-request guard: slow first preview must not clobber newer preview.
  let resolveSlow;
  let callIndex = 0;
  const previewFn = ({ request }) => {
    callIndex += 1;
    if (callIndex === 1) {
      return new Promise((res) => { resolveSlow = res; });
    }
    return Promise.resolve({
      previewToken: "tok-new",
      scopeId: request.scopeId,
      expectedRevision: 3,
      canCommit: true,
      changedChromosomes: ["Chr01"],
      gained: [],
      lost: [],
      switched: [{ slot: "tel:Chr01:R", chr: "Chr01", fromTool: "degap", toTool: "teloclip" }],
      protected: [],
      conflicts: [],
      missingBytes: [],
    });
  };
  const slowPromise = runPreviewRefinementSelection({}, store, {
    scopeId: "auto",
    masks: { "tel:degap": false, "tel:teloclip": false },
  }, () => {}, { previewRefinementSelection: previewFn });
  const fastResult = await runPreviewRefinementSelection({}, store, {
    scopeId: "auto",
    masks: { "tel:degap": false, "tel:teloclip": true },
  }, () => {}, { previewRefinementSelection: previewFn });
  resolveSlow({ previewToken: "tok-stale", scopeId: "auto", expectedRevision: 3, canCommit: true, changedChromosomes: [], gained: [], lost: [], switched: [], protected: [], conflicts: [] });
  await slowPromise;
  assert.equal(fastResult.previewToken, "tok-new");
  assert.equal(store.getState().initializer.projectRefinementUi.selectionPreview.previewToken, "tok-new");

  let committedReq = null;
  const ok = await runCommitRefinementSelection({}, store, { scopeId: "auto" }, () => {}, {
    flushAssemblyProjectState: async () => {},
    commitRefinementSelection: async ({ request }) => {
      committedReq = request;
      return { revision: 4, changedChromosomes: ["Chr01"], gained: 0, lost: 0, switched: 1, idempotent: false, missingBytes: [] };
    },
    getProjectAssemblyViewState: async () => ({ finalPathByChr: {} }),
    getGrtProjectView: async () => ({}),
    listManualRefinementResults: async () => [],
    listProjectRefinementScopes: async () => ({ ...scopesPayload, revision: 4 }),
    reloadProjectOverviewData: async () => {},
  });
  assert.equal(ok, true);
  assert.equal(committedReq.previewToken, "tok-new");
  assert.equal(committedReq.expectedRevision, 3);
});

test("commit refinement refresh merges untouched GRT baseline chromosomes beneath single-chromosome saved finalPathByChr", async () => {
  const scopesPayload = {
    revision: 3,
    scopes: [{
      scopeId: "auto",
      label: "Auto",
      gapTools: [],
      telTools: [{ tool: "teloclip", selected: true, hydrated: true }],
      counts: { gapTotal: 0, telTotal: 1, adopted: 1, conflict: 0, unhydrated: 0 },
    }],
  };
  let state = {
    locale: "zh",
    session: { workspacePath: "/ws", projectId: 7 },
    initializer: {
      projectRefinementUi: {
        projectKey: "/ws::7",
        selectionPreview: {
          scopeId: "auto",
          previewToken: "tok-c07",
          expectedRevision: 3,
          canCommit: true,
          changedChromosomes: ["C07"],
          gained: [],
          lost: [],
          switched: [],
          protected: [],
          conflicts: [],
          missingBytes: [],
        },
      },
    },
    assembly: { finalPathByChr: {} },
    projectPreview: { loaded: true },
    projectExport: { projectId: 7, workspacePath: "/ws", refinementScopes: scopesPayload },
  };
  const store = {
    getState: () => state,
    setState: (patch) => { state = { ...state, ...patch }; },
  };

  const ok = await runCommitRefinementSelection({}, store, { scopeId: "auto" }, () => {}, {
    flushAssemblyProjectState: async () => {},
    commitRefinementSelection: async () => ({
      revision: 4,
      changedChromosomes: ["C07"],
      gained: 1,
      lost: 0,
      switched: 0,
      idempotent: false,
      missingBytes: [],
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
    listManualRefinementResults: async () => [],
    listProjectRefinementScopes: async () => ({ ...scopesPayload, revision: 4 }),
    reloadProjectOverviewData: async () => {},
  });

  assert.equal(ok, true);
  for (const map of [state.assembly.finalPathByChr, state.projectExport.finalPathByChr]) {
    assert.deepEqual(Object.keys(map).sort(), ["A01", "A02", "C07"]);
    assert.deepEqual(map.A01.segments, []);
    assert.equal(map.A02.segments[0].segmentId, "a02-base");
    assert.equal(map.C07.segments[0].segmentId, "c07-refined");
  }
});
