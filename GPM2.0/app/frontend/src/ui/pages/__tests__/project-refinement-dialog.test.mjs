import test from "node:test";
import assert from "node:assert/strict";
import { createStore } from "../../../state/store.js";
import { bindProjectRefinementCard, renderProjectRefinementCard } from "../project-refinement-view.js";

const session = { workspacePath: "/mock", projectId: 7 };
const version = (tool, id, closed) => ({ tool, version_id: id.repeat(64), closed, original_gaps: 6, project_adopted_gaps: 0 });
const scope = {
  kind: "auto", scopeId: "auto", activeGeneration: "a".repeat(64),
  tools: { gap: [{ tool: "degap" }], tel: [{ tool: "degap" }, { tool: "teloclip" }, { tool: "telocomp" }] },
  loci: [
    { family: "tel", chr: "chr3", slot: "tel:chr3:R", candidates: [
      { tool: "telocomp", status: "extended", applied: false, proof: { accepted_delta_bp: 42, support_tier: "tool_native_read_support", reason: "verified_terminal_addition" } },
      { tool: "teloclip", status: "unchanged" },
      { tool: "degap", status: "extended", applied: true, proof: { accepted_delta_bp: 17 } },
    ] },
    { family: "tel", chr: "chr4", slot: "tel:chr4:L", candidates: [{ tool: "telocomp", status: "unchanged" }] },
  ],
};

function fixture(effects, scopes = [], extra = {}, locale = "zh") {
  const store = createStore({ session, locale, projectExport: {
    ...session, grtProjectView: { recipe: { schemaVersion: "7" }, autoRefinementEffects: effects },
    refinementScopes: { projectId: 7, scopes }, ...extra,
  } });
  const html = renderProjectRefinementCard(store.getState());
  const keys = Array.from(html.matchAll(/data-refinement-result="([^"]+)"/g), m => m[1].replaceAll("&quot;", '"'));
  const events = {}, nodes = {}, loads = [];
  const dialog = {
    setAttribute() {}, addEventListener(name, listener) { events[name] = listener; },
    querySelector(key) { return nodes[key] ??= { focus() {}, querySelector: this.querySelector }; },
    showModal() { this.open = true; }, close() { this.open = false; }, remove() { this.isConnected = false; },
  };
  const doc = { querySelector() {}, createElement: () => dialog, body: { append(d) { d.isConnected = true; } } };
  let click, focus = 0;
  const host = { addEventListener(name, listener) { if (name === "click") click = listener; } };
  bindProjectRefinementCard(host, store, () => assert.fail("preview must not rerender Home"), {
    previewProjectRefinementVersion: args => new Promise(resolve => loads.push({ ...args, resolve })),
  });
  return { html, keys, loads, store, dialog, events, nodes, focused: () => focus,
    open(i = 0) {
      const button = { ownerDocument: doc, dataset: { refinementResult: keys[i] }, isConnected: true, focus() { focus++; } };
      click({ target: { closest: selector => selector === "[data-refinement-result]" ? button : null } });
    },
    nav(refNav) { events.click({ target: { closest: () => ({ dataset: { refNav } }) } }); },
    jump(refJump) { events.click({ target: { closest: () => ({ dataset: { refJump } }) } }); },
    body: () => nodes[".ref-result-body"].innerHTML,
    content: () => nodes["[data-ref-version]"]?.innerHTML || "",
  };
}

test("seven tools: only nonzero results with evidence open the modal, including unapplied telomeres", async () => {
  const f = fixture([version("lrgapcloser", "1", 0), version("quartet", "2", 0), version("tgsgapcloser", "3", 0), version("degap", "4", 1)], [scope]);
  assert.match(f.html, /自动精修 7 个工具 · 3 个工具有成果/);
  assert.doesNotMatch(f.html, /project-refinement-(action-cell|detail-row)|项目采用过 0/);
  assert.equal(f.keys.length, 3);
  assert.doesNotMatch(f.html, /is-kind-mixed|Gap \+ 端粒/);
  f.open(2);
  assert.equal(f.dialog.open, true);
  assert.equal(f.nodes.h3.textContent, "Telocomp");
  assert.match(f.body(), /1 \/ 2[\s\S]*chr3[\s\S]*右端[\s\S]*42[\s\S]*工具原生读段支持[\s\S]*否[\s\S]*端粒延伸已验证/);
  assert.doesNotMatch(f.body(), /chr4|>17<|verified_terminal_addition|tool_native_read_support/);
  assert.equal(f.loads.length, 0);
  f.nav("previous");
  assert.equal(f.nodes.h3.textContent, "DEGAP TelSeeker");
  assert.match(f.body(), /1 \/ 1[\s\S]*>17</);
  assert.doesNotMatch(f.body(), />42<|Gap 精修/);
  assert.equal(f.loads.length, 0);
  f.nav("previous");
  assert.equal(f.nodes.h3.textContent, "DEGAP GapFiller");
  assert.match(f.body(), /1 \/ 6[\s\S]*该工具版本的全部染色体/);
  assert.doesNotMatch(f.body(), />17<|端粒精修/);
  const load = f.loads[0];
  assert.equal(load.tool, "degap");
  assert.equal(load.versionId, "4".repeat(64));
  load.resolve({ ...load, chromosomes: [{ chr: "<a>", bp: 12345, segments: 5, gapSegments: 0 }], decisions: { adopted: 1 }, runId: "run1" });
  await Promise.resolve();
  assert.match(f.content(), /&lt;a&gt;[\s\S]*12,345[\s\S]*项目已采用: 1[\s\S]*run1/);
  f.nav("previous");
  assert.equal(f.nodes.h3.textContent, "Telocomp");
  f.events.cancel({ preventDefault() {} });
  assert.equal(f.dialog.isConnected, false);
  assert.equal(f.focused(), 1);
});

test("version switches, mismatches and workspace changes invalidate outstanding loads", async () => {
  const f = fixture([version("quartet", "a", 1), version("quartet", "b", 2)]);
  f.open();
  f.nav("next");
  const [first, second] = f.loads;
  assert.notEqual(first.versionId, second.versionId);
  second.resolve({ ...first, chromosomes: [] });
  await Promise.resolve();
  assert.match(f.content(), /role="alert">版本身份不匹配/);
  first.resolve({ ...first, chromosomes: [{ chr: "stale" }] });
  await Promise.resolve();
  assert.doesNotMatch(f.content(), /stale/);
  f.nav("previous");
  f.store.setState({ session: { ...session, workspacePath: "/other" } });
  assert.equal(f.dialog.open, false);
  f.loads[2].resolve({ ...first, chromosomes: [{ chr: "wrong project" }] });
  await Promise.resolve();
  assert.doesNotMatch(f.content(), /wrong project/);
});

test("a zero-result Gap version cannot suppress successful current Tel results or expose an empty preview", () => {
  const f = fixture([version("degap", "4", 0)], [scope]);
  assert.equal(f.keys.length, 2);
  f.open();
  assert.match(f.body(), />17</);
  assert.equal(f.loads.length, 0);
  f.nav("close");
  assert.equal(f.dialog.open, false);
  const noEvidence = fixture([{ tool: "quartet", closed: 1 }, version("degap", "x", 2)]);
  assert.equal(noEvidence.keys.length, 0);
});

test("manual results keep candidate lengths and sides within a single batch, without version calls", () => {
  const f = fixture([], [], { manualRefinementResults: [{ resultSha256: "a".repeat(64), batchSha256: "b".repeat(64), loci: [
    { kind: "gap", chr: "chr1", locusId: "g1", candidates: [{ tool: "degap", status: "closed", patchLengthBp: 136 }] },
    { kind: "tel_left", chr: "chr2", candidates: [{ tool: "degap", status: "extended", patchLengthBp: 72 }] },
  ] }] });
  f.open();
  assert.match(f.dialog.innerHTML, /data-ref-nav="next"/);
  assert.match(f.body(), /g1[\s\S]*136/);
  assert.doesNotMatch(f.body(), /左端/);
  f.nav("next");
  assert.match(f.body(), /左端[\s\S]*72/);
  assert.doesNotMatch(f.body(), /g1/);
  assert.equal(f.loads.length, 0);
});

test("English Tel-only details translate evidence and never read Gap versions", () => {
  const auto = { kind: "auto", loci: [{ ...scope.loci[0], candidates: [scope.loci[0].candidates[0]] }] };
  const f = fixture([], [auto], {}, "en");
  f.open();
  assert.doesNotMatch(f.dialog.innerHTML, /data-ref-nav="next"/);
  assert.match(f.body(), /Only successful telomere extensions[\s\S]*Support tier[\s\S]*Right[\s\S]*Native read support[\s\S]*Verified telomere extension/);
  assert.doesNotMatch(f.body(), /[一-龥]|tool_native_read_support|verified_terminal_addition/);
  assert.equal(f.loads.length, 0);
});

test("missing evidence stays unknown; unrecognized original notes are escaped and collapsed", () => {
  const auto = { kind: "auto", loci: [{ family: "tel", chr: "chr7", slot: "tel:chr7:L", candidates: [
    { tool: "telseeker", status: "extended", proof: { reason: "<new_status>" } },
  ] }] };
  const f = fixture([], [auto]);
  f.open();
  assert.equal(f.nodes.h3.textContent, "DEGAP TelSeeker");
  assert.match(f.body(), /左端[\s\S]*其他 \[1\][\s\S]*<details><summary>原始信息<\/summary>[\s\S]*&lt;new_status&gt;/);
  assert.doesNotMatch(f.body(), /<new_status>|支持等级|延伸长度|>0 bp<|<dt>当前采用<\/dt>/);
  const foreign = fixture([], [], { refinementScopes: { projectId: 8, scopes: [auto] } });
  assert.equal(foreign.keys.length, 0);
});

test("English Gap explanations and version decisions use the selected locale", async () => {
  const f = fixture([version("degap", "e", 2)], [], {}, "en");
  f.open();
  const load = f.loads[0];
  assert.equal(load.stateOrLocale, "en");
  load.resolve({ ...load, chromosomes: [{ chr: "chr3", bp: 500, segments: 3, gapSegments: 0 }], decisions: { lower_priority: 2 } });
  await Promise.resolve();
  assert.match(f.body(), /Adoption counts include past selections/);
  assert.match(f.content(), /Chromosome statistics[\s\S]*Another closure had priority: 2[\s\S]*Version information/);
  assert.doesNotMatch(f.content(), /[一-龥]|lower_priority/);
});

test("only the applied end links to Assembly Final Path, not another tool on the same chromosome", () => {
  const f = fixture([], [scope]);
  f.open();
  assert.match(f.body(), /data-ref-jump="chr3"[\s\S]*装配页[\s\S]*Final Path/);
  f.nav("next");
  assert.doesNotMatch(f.body(), /data-ref-jump/);
  f.jump("chr3");
  assert.equal(f.dialog.open, true);
  f.nav("previous");
  f.jump("chr3");
  assert.equal(f.dialog.open, false);
  const { activeRoute, assembly } = f.store.getState();
  assert.equal(activeRoute, "assembly");
  assert.equal(assembly.activeTab, "assembly");
  assert.equal(assembly.previewRequestedChrName, "chr3");
  assert.equal(assembly.projectExportScrollToBottom, true);
});

test("Gap version links match the live manifest, not adoption history or all output chromosomes", async () => {
  const v = version("degap", "a", 2);
  const auto = { kind: "auto", loci: ["chr1", "chr2"].map((chr, i) => ({ family: "gap", chr,
    candidates: [{ tool: "degap", status: "closed", applied: true, appliedVersionSha: i ? "b".repeat(64) : v.version_id }],
  })) };
  const f = fixture([v], [auto], { finalPathByChr: { chr3: { segments: [{ refinement: {
    mode: "automatic", tool: "degap", batchSha256: v.version_id,
  } }] } } }, "en");
  f.open();
  const load = f.loads[0];
  load.resolve({ ...load, chromosomes: ["chr1", "chr2", "chr3", "chr4"].map(chr => ({ chr })), decisions: { adopted: 4 } });
  await Promise.resolve();
  assert.match(f.content(), /data-ref-jump="chr1"[\s\S]*Assembly → Final Path/);
  assert.match(f.content(), /data-ref-jump="chr3"/);
  assert.doesNotMatch(f.content(), /data-ref-jump="chr[24]"/);
  f.jump("chr2");
  assert.equal(f.dialog.open, true);
  f.jump("chr1");
  assert.equal(f.store.getState().assembly.previewRequestedChrName, "chr1");
});

test("manual jump requires active adoption of this tool and result, and resolves a phased label", () => {
  const resultSha256 = "a".repeat(64);
  const locus = { kind: "gap", chr: "Chr1.B", candidates: [{ tool: "degap", status: "closed" }],
    appliedTool: "degap", activeTool: "degap", adoptionState: "active", activeResultSha256: resultSha256 };
  const f = fixture([], [], {
    manualRefinementResults: [{ resultSha256, loci: [locus, { ...locus, adoptionState: "undone" },
      { ...locus, activeTool: "quartet" }, { ...locus, activeResultSha256: "b".repeat(64) }] }],
    phasedChrTracksByChr: { Chr1: [{ label: "Chr1.B", haplotypeKey: "B" }] },
  });
  f.open();
  assert.equal(f.body().match(/data-ref-jump=/g)?.length, 1);
  f.jump("Chr1.B");
  const { assembly } = f.store.getState();
  assert.equal(assembly.previewRequestedChrName, "Chr1");
  assert.equal(assembly.activeFinalPathKeyByChr.Chr1, "B");
});
