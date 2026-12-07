import test from "node:test";
import assert from "node:assert/strict";

import {
  buildFinalPathRefinementMenuItems,
  resolveFinalPathSegmentRefinementLoci,
} from "../final-path-refinement-menu.js";
import {
  buildAssemblyContextMenuItems,
  resolveFinalPathGraphSegmentContextTarget,
} from "../context-menu.js";

function noopActions(overrides = {}) {
  const names = [
    "enterSubviewFromTrackSelections", "enterSubviewFromCandidates",
    "setSubviewTrackPairCtgHidden", "toggleSubviewContigFlip",
    "moveContextSubviewMemberToOtherLane", "removeContextSubviewMember",
    "deleteSelectedSubviewTrackPairCtgs", "clearSubviewTrackPairHiddenCtgs",
    "setSelectedPrimaryTrackCtgsHidden", "deleteSelectedTrackCtgs",
    "restoreSelectedDeletedCtgs", "canEditTrackCtg",
    "addFinalPathContigRelativeToSegment", "addFinalPathGapRelativeToSegment",
    "deleteFinalPathSegment", "flipFinalPathSegment",
    "openDegapSettings", "requestDegapGapJob", "requestDegapTelseekerJob",
    "toggleSupportTrackCtgMirror", "togglePrimaryTrackCtgHidden",
    "toggleSubviewAnchorEdge", "copySubviewAnchorWithOffset",
    "deleteSubviewManualAnchor", "appendTrackContigToFinalPath",
    "addTrackContigToPhasedTrack", "removePhasedTrackItem",
    "deletePhasedTrack", "importAddCtgIntoTrack", "setActiveHitsTrack",
    "setAssemblyActionFeedback", "openAssemblyContextMenuAt",
    "applyEditorAction", "promptForRenameCtg",
    "promptForDeleteShorterThanLength", "buildRenameCtgActionArgs",
    "confirm", "rerender",
  ];
  const base = {};
  for (const name of names) base[name] = () => {};
  return { ...base, ...overrides };
}

test("unified Gap refinement segment menu orders filled candidates first by priority and dispatches pin/undo/resume", async () => {
  const entry = {
    chrName: "Chr01",
    segments: [
      { segmentId: "ctg-1", type: "ctg", ctgName: "ctg1", start: 1, end: 1000, overallLen: 1000 },
      {
        segmentId: "auto-gap-Chr01-cid-degap",
        type: "ctg",
        ctgName: "patch_degap",
        start: 1,
        end: 420,
        overallLen: 420,
        refinement: {
          family: "gap",
          tool: "degap",
          candidateId: "cid-degap",
          gapId: "gap-abc",
        },
      },
      { segmentId: "ctg-2", type: "ctg", ctgName: "ctg2", start: 1, end: 1000, overallLen: 1000 },
    ],
  };
  const scopes = {
    scopes: [{
      scopeId: "auto",
      kind: "auto",
      masks: { "gap:degap": true, "gap:tgsgapcloser": true, "gap:quartet": true },
      loci: [{
        slot: "gap:gap-abc",
        chr: "Chr01",
        family: "gap",
        mode: "pin",
        activeCandidateId: "cid-degap",
        activeTool: "degap",
        candidates: [
          { candidateId: "cid-q", tool: "quartet", status: "unfilled", hydrated: true, applied: false, proof: {} },
          { candidateId: "cid-tgs", tool: "tgsgapcloser", status: "closed", hydrated: true, applied: false, proof: { accepted_delta_bp: 418 } },
          { candidateId: "cid-degap", tool: "degap", status: "closed", hydrated: true, applied: true, proof: { accepted_delta_bp: 420 } },
        ],
      }],
    }],
  };

  const calls = [];
  const state = {
    locale: "zh",
    session: { workspacePath: "/ws", projectId: 7 },
    assembly: {
      selectedChrName: "Chr01",
      finalPathByChr: { Chr01: entry },
      refinementScopes: scopes,
    },
  };
  const items = buildFinalPathRefinementMenuItems({
    host: {},
    store: { getState: () => state },
    state,
    finalPathEntry: entry,
    chrName: "Chr01",
    segmentId: "auto-gap-Chr01-cid-degap",
    segmentType: "ctg",
    actions: { applyFinalPathRefinementSelection: async (_h, _s, payload) => calls.push(payload) },
  });

  assert.equal(items.length, 1);
  assert.equal(items[0].label, "精修版本 (DEGAP GapFiller)");
  const labels = items[0].children.map((c) => c.label);
  assert.deepEqual(labels, [
    "✓ DEGAP GapFiller (+420 bp)",
    "TGS-GapCloser (+418 bp)",
    "quarTeT (未闭合)",
    "恢复自动选择（先填上再按优先级）",
    "撤销此精修",
  ]);
  assert.equal(items[0].children[0].disabled, true);
  assert.equal(items[0].children[1].disabled, false);
  assert.equal(items[0].children[2].disabled, true);

  await items[0].children[1].run();
  await items[0].children[3].run();
  await items[0].children[4].run();
  assert.deepEqual(calls.map((c) => [c.kind, c.action, c.candidateId || null, c.slot]), [
    ["unified", "pin", "cid-tgs", "gap:gap-abc"],
    ["unified", "resume_priority", null, "gap:gap-abc"],
    ["unified", "undo", null, "gap:gap-abc"],
  ]);

  // Non-refined ordinary segment gets no refinement version menu.
  assert.deepEqual(
    resolveFinalPathSegmentRefinementLoci({
      state,
      finalPathEntry: entry,
      chrName: "Chr01",
      segmentId: "ctg-1",
      segmentType: "ctg",
    }),
    [],
  );
});

test("single-contig chromosome exposes separate left and right telomere version submenus and disables unhydrated Light candidates", () => {
  const entry = {
    chrName: "Chr02",
    segments: [
      { segmentId: "ctg-only", type: "ctg", ctgName: "ctg_only", start: 1, end: 5000, overallLen: 5000 },
    ],
  };
  const state = {
    locale: "en",
    session: { workspacePath: "/ws", projectId: 7 },
    assembly: {
      selectedChrName: "Chr02",
      finalPathByChr: { Chr02: entry },
      refinementScopes: {
        scopes: [{
          scopeId: "auto",
          kind: "auto",
          masks: { "tel:degap": true, "tel:teloclip": true },
          loci: [
            {
              slot: "tel:Chr02:L",
              chr: "Chr02",
              family: "tel",
              mode: "none",
              activeCandidateId: null,
              activeTool: null,
              candidates: [
                { candidateId: "cid-l-degap", tool: "degap", status: "extended", hydrated: false, applied: false, proof: { accepted_delta_bp: 30 } },
              ],
            },
            {
              slot: "tel:Chr02:R",
              chr: "Chr02",
              family: "tel",
              mode: "none",
              activeCandidateId: null,
              activeTool: null,
              candidates: [
                { candidateId: "cid-r-tc", tool: "teloclip", status: "extended", hydrated: true, applied: false, proof: { accepted_delta_bp: 45, tel_evidence: { repeat_count: 7 } } },
              ],
            },
          ],
        }],
      },
    },
  };

  const items = buildFinalPathRefinementMenuItems({
    host: {},
    store: { getState: () => state },
    state,
    finalPathEntry: entry,
    chrName: "Chr02",
    segmentId: "ctg-only",
    segmentType: "ctg",
    actions: { applyFinalPathRefinementSelection: async () => {} },
  });
  assert.equal(items.length, 2);
  assert.equal(items[0].label, "Left Telomere Version (Not applied)");
  assert.equal(items[0].children[0].disabled, true);
  assert.match(items[0].children[0].label, /patch missing/);
  assert.equal(items[1].label, "Right Telomere Version (Not applied)");
  assert.equal(items[1].children[0].disabled, false);
  assert.match(items[1].children[0].label, /Teloclip \(\+45 bp · 7x\)/);
  assert.ok(items[1].children.some((c) => /Auto-select/.test(c.label)));

  // Non-target telomere ends (proof.target === false, already have telomeres) do not clutter Final Path menus.
  const nonTargetState = {
    ...state,
    assembly: {
      ...state.assembly,
      refinementScopes: {
        scopes: [{
          scopeId: "auto",
          kind: "auto",
          masks: { "tel:degap": true },
          loci: [{
            slot: "tel:Chr02:L",
            chr: "Chr02",
            family: "tel",
            mode: "priority",
            activeCandidateId: null,
            activeTool: null,
            candidates: [
              { candidateId: "cid-l-nt", tool: "degap", status: "unchanged", hydrated: true, applied: false, proof: { target: false } },
            ],
          }],
        }],
      },
    },
  };
  assert.deepEqual(
    buildFinalPathRefinementMenuItems({
      host: {},
      store: { getState: () => nonTargetState },
      state: nonTargetState,
      finalPathEntry: entry,
      chrName: "Chr02",
      segmentId: "ctg-only",
      segmentType: "ctg",
      actions: { applyFinalPathRefinementSelection: async () => {} },
    }),
    [],
  );
});

test("manual refinement locus integrates into Final Path context menu in both Graph and Table views", async () => {
  const entry = {
    chrName: "Chr03",
    segments: [
      { segmentId: "ctg-L", type: "ctg", ctgName: "ctgL", start: 1, end: 500, overallLen: 500 },
      {
        segmentId: "patch-seg-1",
        type: "ctg",
        sourceKind: "refinement_patch",
        refinementPatchSha256: "a".repeat(64),
        ctgName: "patch",
        start: 1,
        end: 200,
        overallLen: 200,
        refinement: { mode: "manual", tool: "degap", locusId: "loc-1", adoptionRevision: 2 },
      },
      { segmentId: "ctg-R", type: "ctg", ctgName: "ctgR", start: 1, end: 500, overallLen: 500 },
    ],
  };
  const calls = [];
  const state = {
    locale: "zh",
    session: { workspacePath: "/ws", projectId: 7 },
    assembly: {
      selectedChrName: "Chr03",
      finalPathByChr: { Chr03: entry },
      manualRefinementResults: [{
        resultSha256: "b".repeat(64),
        loci: [{
          locusId: "loc-1",
          chr: "Chr03",
          kind: "gap",
          target: "orig-gap-1",
          adoptionState: "active",
          adoptionRevision: 2,
          activeTool: "degap",
          activeResultSha256: "b".repeat(64),
          candidates: [
            { tool: "degap", status: "closed", switchable: true, patch: { length: 200 } },
            { tool: "quartet", status: "closed", switchable: true, patch: { length: 210 } },
          ],
        }],
      }],
    },
  };

  // Table view right-click target resolves on row, but ignores editable inputs.
  const rowNode = {
    getAttribute: (name) => ({
      "data-final-path-segment-id": "patch-seg-1",
      "data-final-path-segment-type": "ctg",
      "data-final-path-target-chr-name": "Chr03",
    }[name] || null),
    closest: (sel) => {
      if (sel === ".final-path-card[data-final-path-view-mode='table']") return {};
      if (sel === "[data-final-path-segment-id][data-final-path-segment-type]") return rowNode;
      return null;
    },
  };
  const tableTarget = resolveFinalPathGraphSegmentContextTarget(rowNode);
  assert.deepEqual(tableTarget, { segmentId: "patch-seg-1", segmentType: "ctg", targetChrName: "Chr03" });

  const inputInsideTable = {
    closest: (sel) => (sel === "input, select, textarea" ? {} : rowNode.closest(sel)),
  };
  assert.equal(resolveFinalPathGraphSegmentContextTarget(inputInsideTable), null);

  const menuItems = buildAssemblyContextMenuItems({
    finalPathSegmentContext: tableTarget,
    host: {},
    store: { getState: () => state },
    state,
    actions: noopActions({
      applyFinalPathRefinementSelection: async (_h, _s, payload) => calls.push(payload),
    }),
  });
  assert.equal(menuItems[0].label, "精修版本 (DEGAP GapFiller)");
  await menuItems[0].children[1].run();
  await menuItems[0].children[2].run();
  assert.deepEqual(calls, [
    {
      kind: "manual",
      locusId: "loc-1",
      chr: "Chr03",
      family: "gap",
      action: "switch",
      resultSha256: "b".repeat(64),
      tool: "quartet",
      toolLabel: "quarTeT",
      expectedRevision: 2,
    },
    {
      kind: "manual",
      locusId: "loc-1",
      chr: "Chr03",
      family: "gap",
      action: "undo",
      expectedRevision: 2,
    },
  ]);
});
