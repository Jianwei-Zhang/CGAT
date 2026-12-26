import test from "node:test";
import assert from "node:assert/strict";

import { renderAssemblyFinalPathCard } from "../render-final-path.js";
import { getMessages } from "../../../i18n/index.js";
import { beginAssemblyViewRequest } from "../assembly-view-request.js";
import {
  ensureFinalPathReferenceEvidence,
  isFinalPathReferenceUnavailableError,
  readFinalPathReferenceView,
  resetFinalPathReferenceRuntime,
  resolveFinalPathReferenceEvidenceForExport,
} from "../final-path-reference-runtime.js";

function createDeferred() {
  let resolve;
  let reject;
  const promise = new Promise((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

function createStore(initialState) {
  let state = initialState;
  return {
    getState() {
      return state;
    },
    setState(patch) {
      state = { ...state, ...patch };
    },
  };
}

function createMountedHost() {
  return {
    querySelector(selector) {
      if (selector === "[data-final-path-graph-svg]") {
        return { tagName: "svg" };
      }
      return null;
    },
  };
}

function createState(overrides = {}) {
  return {
    session: {
      workspacePath: "/ws/demo",
      projectId: 7,
      projectName: "Demo",
    },
    assembly: {
      activeTab: "assembly",
      loading: false,
      referenceGenomeId: 2,
      selectedChrName: "Chr01",
      chromosomes: [
        { chrName: "Chr01", chrLength: 90000, referenceChrId: 4 },
        { chrName: "Chr02", chrLength: 80000, referenceChrId: 5 },
      ],
      finalPathViewMode: "graph",
      trackView: {},
      finalPathByChr: {
        Chr01: {
          mode: "segments",
          chrName: "Chr01",
          totalLength: 100,
          segments: [
            {
              segmentId: "seg-1",
              type: "ctg",
              datasetName: "DS3",
              ctgName: "ctg7",
              overallLen: 500,
              start: 101,
              end: 200,
              source: { dataset: "DS3", contig: "ctg7" },
            },
          ],
        },
        Chr02: {
          mode: "segments",
          chrName: "Chr02",
          totalLength: 100,
          segments: [
            {
              segmentId: "seg-2",
              type: "ctg",
              datasetName: "DS3",
              ctgName: "ctg9",
              overallLen: 500,
              start: 1,
              end: 100,
              source: { dataset: "DS3", contig: "ctg9" },
            },
          ],
        },
      },
      chrCtgs: [],
      supportChrCtgs: [],
      supportMirroredCtgs: [],
      ...(overrides.assembly || {}),
    },
  };
}

test("Final Path rerenders filter cached reference ribbons without Main thresholds or new IPC", async () => {
  const store = createStore(createState());
  const host = createMountedHost();
  beginAssemblyViewRequest(store);
  let requests = 0;
  const deps = {
    store, escapeAttr: String, escapeHtml: String,
    getAssemblyI18n: () => getMessages("en", "assembly"),
    getCurrentProject: () => null, getDatasetNameById: () => "DS3",
    async listFinalPathReferenceHits() {
      requests += 1;
      return {
        projectId: 7, chrName: "Chr01", referenceChrId: 4, chrLength: 90000,
        items: [{ sourceIndex: 0, status: "resolved", hits: [{
          hitId: 53, sourceSeqId: 88, queryStart: 121, queryEnd: 150, queryOffset: 0,
          refStart: 501, refEnd: 530, strand: "+", identityPct: 97.5, alignLength: 12000,
        }] }],
      };
    },
  };
  await ensureFinalPathReferenceEvidence(host, store, deps);
  const render = (alignmentLength, minIdentityPct) => {
    store.setState({ assembly: {
      ...store.getState().assembly,
      trackView: { alignmentLength: 100000, minIdentityPct: 100 },
      finalPathTrackView: { alignmentLength, minIdentityPct },
    } });
    const html = renderAssemblyFinalPathCard(store.getState(), deps);
    assert.match(html, /data-toolbar-group="filter"/);
    assert.equal(ensureFinalPathReferenceEvidence(host, store, deps), null);
    return html.includes('data-fp-ref-segment-id="seg-1"');
  };
  assert.equal(render(12000, 97), true);
  assert.equal(render(12001, 97), false);
  assert.equal(render(12000, 98), false);
  assert.equal(render(10000, 0), true);
  assert.equal(requests, 1);
  resetFinalPathReferenceRuntime(store);
});

test("ensureFinalPathReferenceEvidence fetches once, caches within generation, and dedupes concurrent calls", async () => {
  const store = createStore(createState());
  beginAssemblyViewRequest(store);
  const host = createMountedHost();
  const pending = createDeferred();
  const calls = [];
  let rerenders = 0;

  const listFinalPathReferenceHits = (payload) => {
    calls.push(payload);
    return pending.promise;
  };

  const p1 = ensureFinalPathReferenceEvidence(host, store, {
    listFinalPathReferenceHits,
    rerenderFinalPathCard: () => { rerenders += 1; },
  });
  const p2 = ensureFinalPathReferenceEvidence(host, store, {
    listFinalPathReferenceHits,
    rerenderFinalPathCard: () => { rerenders += 1; },
  });
  assert.equal(calls.length, 1, "concurrent mount calls should dedupe in-flight tuples");
  assert.equal(p2, null);

  assert.equal(readFinalPathReferenceView(store.getState(), { store }).status, "loading");

  pending.resolve({
    projectId: 7,
    chrName: "Chr01",
    referenceChrId: 4,
    chrLength: 90000,
    items: [{
      sourceIndex: 0,
      status: "resolved",
      hits: [{
        hitId: 53,
        sourceSeqId: 88,
        queryStart: 121,
        queryEnd: 150,
        queryOffset: 0,
        refStart: 501,
        refEnd: 530,
        strand: "-",
        identityPct: 97.5,
        alignLength: 12000,
        approximate: false,
      }],
    }],
  });
  await p1;

  assert.equal(rerenders, 1);
  const view = readFinalPathReferenceView(store.getState(), { store });
  assert.equal(view.status, "ready");
  assert.equal(view.sourceMode, "backend");
  assert.equal(view.itemsByTupleKey.size, 1);

  // Subsequent rebind in same generation reuses cache with zero IPC.
  const p3 = ensureFinalPathReferenceEvidence(host, store, {
    listFinalPathReferenceHits,
    rerenderFinalPathCard: () => { rerenders += 1; },
  });
  assert.equal(p3, null);
  assert.equal(calls.length, 1);
  resetFinalPathReferenceRuntime(store);
});

test("ensureFinalPathReferenceEvidence drops stale A -> B -> A responses across generation changes", async () => {
  const store = createStore(createState());
  const host = createMountedHost();
  const reqA1 = createDeferred();
  const reqB = createDeferred();
  const reqA2 = createDeferred();
  let callIndex = 0;
  const deferreds = [reqA1, reqB, reqA2];
  let rerenders = 0;

  const listFinalPathReferenceHits = () => deferreds[callIndex++].promise;

  // Visit A (gen 1)
  beginAssemblyViewRequest(store);
  const pA1 = ensureFinalPathReferenceEvidence(host, store, {
    listFinalPathReferenceHits,
    rerenderFinalPathCard: () => { rerenders += 1; },
  });

  // Navigate to B (gen 2)
  beginAssemblyViewRequest(store);
  store.setState({ assembly: { ...store.getState().assembly, selectedChrName: "Chr02" } });
  const pB = ensureFinalPathReferenceEvidence(host, store, {
    listFinalPathReferenceHits,
    rerenderFinalPathCard: () => { rerenders += 1; },
  });

  // Navigate back to A (gen 3)
  beginAssemblyViewRequest(store);
  store.setState({ assembly: { ...store.getState().assembly, selectedChrName: "Chr01" } });
  const pA2 = ensureFinalPathReferenceEvidence(host, store, {
    listFinalPathReferenceHits,
    rerenderFinalPathCard: () => { rerenders += 1; },
  });

  // Stale A1 resolves first with stale hitId=1 — MUST be dropped!
  reqA1.resolve({
    projectId: 7,
    chrName: "Chr01",
    referenceChrId: 4,
    chrLength: 90000,
    items: [{
      sourceIndex: 0,
      status: "resolved",
      hits: [{
        hitId: 1, sourceSeqId: 88, queryStart: 121, queryEnd: 150, queryOffset: 0,
        refStart: 100, refEnd: 130, strand: "+", identityPct: 80, alignLength: 10000, approximate: false,
      }],
    }],
  });
  const resA1 = await pA1;
  assert.equal(resA1.stale, true);
  assert.equal(rerenders, 0);

  // Stale B resolves — MUST be dropped!
  reqB.resolve({
    projectId: 7,
    chrName: "Chr02",
    referenceChrId: 5,
    chrLength: 80000,
    items: [{ sourceIndex: 0, status: "resolved", hits: [] }],
  });
  const resB = await pB;
  assert.equal(resB.stale, true);
  assert.equal(rerenders, 0);

  // Fresh A2 resolves with hitId=99 — MUST apply!
  reqA2.resolve({
    projectId: 7,
    chrName: "Chr01",
    referenceChrId: 4,
    chrLength: 90000,
    items: [{
      sourceIndex: 0,
      status: "resolved",
      hits: [{
        hitId: 99, sourceSeqId: 88, queryStart: 121, queryEnd: 150, queryOffset: 0,
        refStart: 501, refEnd: 530, strand: "-", identityPct: 98, alignLength: 15000, approximate: false,
      }],
    }],
  });
  const resA2 = await pA2;
  assert.equal(resA2.ok, true);
  assert.equal(rerenders, 1);
  const view = readFinalPathReferenceView(store.getState(), { store });
  const [item] = [...view.itemsByTupleKey.values()];
  assert.equal(item.hits[0].hitId, 99);
  resetFinalPathReferenceRuntime(store);
});

test("ensureFinalPathReferenceEvidence defers DOM rerender during active drag gestures", async () => {
  const store = createStore(createState());
  beginAssemblyViewRequest(store);
  const host = createMountedHost();
  const pending = createDeferred();
  let gestureActive = false;
  let rerenders = 0;

  const p = ensureFinalPathReferenceEvidence(host, store, {
    listFinalPathReferenceHits: () => pending.promise,
    isGestureActive: () => gestureActive,
    rerenderFinalPathCard: () => { rerenders += 1; },
  });

  gestureActive = true;
  pending.resolve({
    projectId: 7,
    chrName: "Chr01",
    referenceChrId: 4,
    chrLength: 90000,
    items: [{ sourceIndex: 0, status: "resolved", hits: [] }],
  });
  const res = await p;
  assert.equal(res.deferred, true);
  assert.equal(rerenders, 0, "must not replace DOM while drag gesture is active");
  assert.equal(readFinalPathReferenceView(store.getState(), { store }).status, "ready", "results stay cached for drag-end rerender");
  resetFinalPathReferenceRuntime(store);
});

test("ensureFinalPathReferenceEvidence falls back on unavailable command but never masks real errors or empty backend results", async () => {
  const baseState = createState({
    assembly: {
      chrCtgs: [{
        assemblyCtgId: 12,
        datasetName: "DS3",
        originId: "ctg7",
        hits: [{
          hitId: 7,
          sourceSeqId: 33,
          queryStart: 101,
          queryEnd: 200,
          refStart: 1001,
          refEnd: 1100,
          strand: "+",
          blockLength: 12000,
          identityPct: 95,
        }],
      }],
    },
  });

  // 1. DEV_BRIDGE_NOT_FOUND triggers standalone fallback.
  const fallbackStore = createStore(baseState);
  beginAssemblyViewRequest(fallbackStore);
  const pFallback = ensureFinalPathReferenceEvidence(createMountedHost(), fallbackStore, {
    listFinalPathReferenceHits: async () => {
      const err = new Error("route not found");
      err.code = "DEV_BRIDGE_NOT_FOUND";
      throw err;
    },
    rerenderFinalPathCard: () => {},
  });
  await pFallback;
  const fallbackView = readFinalPathReferenceView(fallbackStore.getState(), { store: fallbackStore });
  assert.equal(fallbackView.sourceMode, "fallback");
  assert.equal(fallbackView.partialCoverage, true);
  assert.equal([...fallbackView.itemsByTupleKey.values()][0].hits.length, 1);
  resetFinalPathReferenceRuntime(fallbackStore);

  // 2. Successful empty backend response NEVER mixes fallback hits.
  const emptyStore = createStore(baseState);
  beginAssemblyViewRequest(emptyStore);
  await ensureFinalPathReferenceEvidence(createMountedHost(), emptyStore, {
    listFinalPathReferenceHits: async () => ({
      projectId: 7,
      chrName: "Chr01",
      referenceChrId: 4,
      chrLength: 90000,
      items: [{ sourceIndex: 0, status: "resolved", hits: [] }],
    }),
    rerenderFinalPathCard: () => {},
  });
  const emptyView = readFinalPathReferenceView(emptyStore.getState(), { store: emptyStore });
  assert.equal(emptyView.sourceMode, "backend");
  assert.equal([...emptyView.itemsByTupleKey.values()][0].hits.length, 0);
  resetFinalPathReferenceRuntime(emptyStore);

  // 3. Real backend error enters error state, does not rebind-loop, and recovers on forceRetry.
  const errStore = createStore(baseState);
  beginAssemblyViewRequest(errStore);
  let attempts = 0;
  const failingApi = async () => {
    attempts += 1;
    if (attempts === 1) {
      const err = new Error("corrupt CIGAR in database");
      err.code = "SQLITE_CORRUPT";
      throw err;
    }
    return {
      projectId: 7,
      chrName: "Chr01",
      referenceChrId: 4,
      chrLength: 90000,
      items: [{ sourceIndex: 0, status: "resolved", hits: [] }],
    };
  };
  await ensureFinalPathReferenceEvidence(createMountedHost(), errStore, {
    listFinalPathReferenceHits: failingApi,
    rerenderFinalPathCard: () => {},
  });
  assert.equal(readFinalPathReferenceView(errStore.getState(), { store: errStore }).status, "error");
  assert.equal(attempts, 1);

  // Passive rebind does not loop.
  assert.equal(
    ensureFinalPathReferenceEvidence(createMountedHost(), errStore, {
      listFinalPathReferenceHits: failingApi,
      rerenderFinalPathCard: () => {},
    }),
    null,
  );
  assert.equal(attempts, 1);

  // Explicit forceRetry retries and recovers.
  await ensureFinalPathReferenceEvidence(
    createMountedHost(),
    errStore,
    { listFinalPathReferenceHits: failingApi, rerenderFinalPathCard: () => {} },
    { forceRetry: true },
  );
  assert.equal(attempts, 2);
  assert.equal(readFinalPathReferenceView(errStore.getState(), { store: errStore }).status, "ready");
  resetFinalPathReferenceRuntime(errStore);
});

test("isFinalPathReferenceUnavailableError distinguishes missing commands from real DB/validation errors", () => {
  assert.equal(isFinalPathReferenceUnavailableError({ code: "DEV_BRIDGE_NOT_FOUND", message: "missing" }), true);
  assert.equal(isFinalPathReferenceUnavailableError({ code: "UNKNOWN_COMMAND", message: "unknown" }), true);
  assert.equal(isFinalPathReferenceUnavailableError({ code: "SQLITE_CORRUPT", message: "corrupt" }), false);
  assert.equal(isFinalPathReferenceUnavailableError({ code: "INVALID_PARAMS", message: "bad input" }), false);
});

test("resolveFinalPathReferenceEvidenceForExport resolves evidence even when triggered from Table mode", async () => {
  const tableState = createState({
    assembly: {
      finalPathViewMode: "table",
    },
  });
  const store = createStore(tableState);
  beginAssemblyViewRequest(store);
  let calls = 0;
  const resolved = await resolveFinalPathReferenceEvidenceForExport({
    state: tableState,
    store,
    deps: {
      listFinalPathReferenceHits: async () => {
        calls += 1;
        return {
          projectId: 7,
          chrName: "Chr01",
          referenceChrId: 4,
          chrLength: 90000,
          items: [{
            sourceIndex: 0,
            status: "resolved",
            hits: [{
              hitId: 53, sourceSeqId: 88, queryStart: 121, queryEnd: 150, queryOffset: 0,
              refStart: 501, refEnd: 530, strand: "+", identityPct: 99, alignLength: 15000, approximate: false,
            }],
          }],
        };
      },
    },
  });
  assert.equal(calls, 1);
  assert.equal(resolved.status, "ready");
  assert.equal(resolved.itemsByTupleKey.size, 1);
  resetFinalPathReferenceRuntime(store);
});
