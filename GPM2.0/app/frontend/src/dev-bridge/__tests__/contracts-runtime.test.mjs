import assert from "node:assert/strict";
import { EventEmitter } from "node:events";
import test from "node:test";

import { createBackendOperations } from "../backend-operations.js";
import { resolveBackendRuntime, runBackendCommand } from "../backend-runtime.js";
import {
  applyListLimit,
  classifyBridgeErrorCode,
  normalizeToken,
  parseJsonLine,
  parseKeyValueLines,
  requireNumber,
  requireString,
} from "../contracts.js";

function createChildProcess() {
  const child = new EventEmitter();
  child.stdout = new EventEmitter();
  child.stderr = new EventEmitter();
  return child;
}

test("shared dev bridge contracts validate and normalize boundary values", () => {
  assert.doesNotThrow(() => requireString("workspaceRoot", "D:/workspace"));
  assert.throws(() => requireString("workspaceRoot", "  "), /missing required field/);
  assert.doesNotThrow(() => requireNumber("projectId", 0));
  assert.throws(() => requireNumber("projectId", "1"), /missing required number field/);
  assert.equal(normalizeToken("NULL"), null);
  assert.equal(normalizeToken("-12"), -12);
  assert.equal(normalizeToken("Chr01"), "Chr01");
  assert.deepEqual(applyListLimit([1, 2, 3], 2), [1, 2]);
  assert.deepEqual(applyListLimit([1, 2, 3], -1), [1, 2, 3]);
  assert.equal(classifyBridgeErrorCode("GRT_IMPORT_INVALID_JSON: bad recipe"), "GRT_IMPORT_INVALID_JSON");
  assert.equal(classifyBridgeErrorCode("project_id 7 does not exist"), "NOT_FOUND");
  assert.equal(classifyBridgeErrorCode("project name already exists"), "STATE_CONFLICT");
});

test("shared stdout parsers preserve spaced values and reject malformed JSON lines", () => {
  const record = parseKeyValueLines([
    "stage=validate detail=ignored",
    "project_id=12 project_name=Genome Project support_dataset_ids=2,3",
  ].join("\n"));

  assert.deepEqual(record, {
    project_id: "12",
    project_name: "Genome Project",
    support_dataset_ids: "2,3",
  });
  assert.deepEqual(parseJsonLine('json={"ok":true}\n', "json"), { ok: true });
  assert.throws(() => parseJsonLine("json={", "json"), /invalid json/);
  assert.throws(() => parseJsonLine("other={}", "json"), /missing json/);
});

test("backend process runner forwards executable, args, cwd and output", async () => {
  const child = createChildProcess();
  let spawnCall = null;
  const promise = runBackendCommand({
    args: ["list-project-chromosomes", "D:/workspace", "7"],
    backendExe: "D:/bin/gpm_next_backend.exe",
    cwd: "D:/repo/app",
    env: { GPM_TEST: "1" },
    spawnProcess(executable, args, options) {
      spawnCall = { executable, args, options };
      return child;
    },
  });

  child.stdout.emit("data", Buffer.from("chr id=1\n"));
  child.stderr.emit("data", Buffer.from("diagnostic\n"));
  child.emit("close", 0);

  assert.deepEqual(await promise, {
    stdout: "chr id=1\n",
    stderr: "diagnostic\n",
  });
  assert.deepEqual(spawnCall, {
    executable: "D:/bin/gpm_next_backend.exe",
    args: ["list-project-chromosomes", "D:/workspace", "7"],
    options: {
      cwd: "D:/repo/app",
      stdio: ["ignore", "pipe", "pipe"],
      env: { GPM_TEST: "1" },
    },
  });
});

test("backend process runner exposes non-zero status and stderr diagnostics", async () => {
  const child = createChildProcess();
  const promise = runBackendCommand({
    args: ["open-workspace", "D:/missing"],
    backendExe: "backend.exe",
    cwd: "D:/repo/app",
    spawnProcess() {
      return child;
    },
  });

  child.stderr.emit("data", Buffer.from("workspace not found"));
  child.emit("close", 3);

  await assert.rejects(
    promise,
    /backend command failed \(code=3\)[\s\S]*open-workspace D:\/missing[\s\S]*workspace not found/,
  );
});

test("operation factory exposes every registered operation and maps exact CLI contracts", async () => {
  const calls = [];
  const handlers = createBackendOperations({
    async runBackend(args) {
      calls.push(args);
      if (args[0] === "list-new-sequences") {
        return {
          stdout: [
            "sequence assembly_seq_id=8 dataset=flye seq=ctg8 len=1200 hidden=false",
            "sequence assembly_seq_id=9 dataset=flye seq=ctg9 len=800 hidden=true",
          ].join("\n"),
          stderr: "",
        };
      }
      if (args[0] === "get-runtime-settings") {
        return {
          stdout: 'updated_at=2026-08-09T10:00:00Z degap_workspace_settings_json={"threads":8}',
          stderr: "",
        };
      }
      if (args[0] === "copy-project-workspace") {
        return {
          stdout: [
            "workspace_root=D:/projects/rice-copy2",
            "project_name=Rice-copy2",
            "copy_index=2",
            "project_count=1",
          ].join("\n"),
          stderr: "",
        };
      }
      if (args[0] === "get-project-copy-defaults") {
        return {
          stdout: [
            "workspace_root=D:/projects/rice-copy2",
            "project_name=Rice-copy2",
            "copy_index=2",
          ].join("\n"),
          stderr: "",
        };
      }
      throw new Error(`unexpected operation ${args[0]}`);
    },
  });

  assert.equal(Object.keys(handlers).length, 49);
  assert.equal(typeof handlers.getProjectOverviewSources, "function");
  assert.equal(typeof handlers.listProjectCatalog, "function");
  assert.equal(typeof handlers.updateProjectCatalog, "function");
  const sequences = await handlers.listNewSequences({
    workspaceRoot: "D:/workspace",
    projectId: 7,
    limit: 1,
  });
  const settings = await handlers.getRuntimeSettings({ workspaceRoot: "D:/workspace" });
  const defaults = await handlers.getProjectCopyDefaults({ workspaceRoot: "D:/projects/rice" });
  const copied = await handlers.copyProjectWorkspace({
    workspaceRoot: "D:/projects/rice",
    targetRoot: "D:/archives/rice-v2",
    projectName: "Rice v2",
  });

  assert.deepEqual(calls, [
    ["list-new-sequences", "D:/workspace", "7"],
    ["get-runtime-settings", "D:/workspace"],
    ["get-project-copy-defaults", "D:/projects/rice"],
    [
      "copy-project-workspace",
      "D:/projects/rice",
      "--target-root",
      "D:/archives/rice-v2",
      "--project-name",
      "Rice v2",
    ],
  ]);
  assert.deepEqual(sequences, {
    items: [{
      assemblySeqId: 8,
      datasetName: "flye",
      seqName: "ctg8",
      seqLength: 1200,
      hidden: false,
    }],
  });
  assert.deepEqual(settings, {
    updatedAt: "2026-08-09T10:00:00Z",
    degapWorkspaceSettings: { threads: 8 },
    source: "workspace_db",
  });
  assert.deepEqual(defaults, {
    targetRoot: "D:/projects/rice-copy2",
    projectName: "Rice-copy2",
    copyIndex: 2,
  });
  assert.deepEqual(copied, {
    workspaceRoot: "D:/projects/rice-copy2",
    projectName: "Rice-copy2",
    copyIndex: 2,
    projectCount: 1,
  });
});

test("main-view history dev operations map exact CLI contracts", async () => {
  const calls = [];
  const handlers = createBackendOperations({
    async runBackend(args) {
      calls.push(args);
      return { stdout: 'result_json={"changed":true}', stderr: "" };
    },
  });
  const target = { workspaceRoot: "D:/workspace", projectId: 7, chrName: "Chr01" };
  await handlers.getMainViewHistoryStatus(target);
  await handlers.inspectMainViewDelete({ ...target, assemblyCtgIds: [11, 12] });
  await handlers.runMainViewEditorAction({
    ...target,
    action: "rename-ctg",
    args: { assemblyCtgId: 11, newName: "renamed" },
  });
  await handlers.runMainViewLayoutAction({
    ...target,
    action: "create-mirror",
    args: { datasetId: 22, assemblyCtgId: 11, mirrorEntry: { datasetId: 22, assemblyCtgId: 11 } },
  });
  await handlers.runMainViewBatchDelete({ ...target, assemblyCtgIds: [11, 12] });
  await handlers.executeMainViewHistoryAction({ ...target, action: "redo", historyCapacity: 0 });

  assert.deepEqual(calls, [
    ["main-view-history-status", "D:/workspace", "7", "Chr01"],
    ["inspect-main-view-delete", "D:/workspace", "7", "Chr01", "11,12"],
    [
      "run-main-view-editor-action",
      "D:/workspace",
      "7",
      "Chr01",
      "rename-ctg",
      '{"assemblyCtgId":11,"newName":"renamed"}',
    ],
    [
      "run-main-view-layout-action",
      "D:/workspace",
      "7",
      "Chr01",
      "create-mirror",
      '{"datasetId":22,"assemblyCtgId":11,"mirrorEntry":{"datasetId":22,"assemblyCtgId":11}}',
    ],
    ["run-main-view-batch-delete", "D:/workspace", "7", "Chr01", "11,12"],
    ["redo-main-view-history", "D:/workspace", "7", "Chr01", "--history-capacity", "0"],
  ]);
});

test("alignment operations pass identity thresholds and preserve raw MAPQ in parsed hits", async () => {
  const calls = [];
  const handlers = createBackendOperations({
    async runBackend(args) {
      calls.push(args);
      if (args[0] === "get-junction-inspection") {
        return {
          stdout: [
            "project_id=7 evidence_hit_count=1",
            "hit query_ctg_id=11 query_id=101 query_name=q subject_ctg_id=22 subject_id=202 subject_name=s strand=+ q=1..100 s=2..101 mapq=60 identity_pct=96.5 align_length=100 mismatch_count=3 gap_open_count=0 evalue=0 bit_score=180 origin=ds_ds_paf",
          ].join("\n"),
          stderr: "",
        };
      }
      return {
        stdout: [
          "member order=1 ref_chr_id=3 name=ref_Chr01:1-100 chr=Chr01 start=1 end=100 anchor_start=1 ref_orient=+ bp=100 hits=1",
          "hit member_order=1 hit_id=9 dataset_id=2 source_seq_id=4 strand=+ query_start=1 query_end=100 ref_start=1 ref_end=100 block_length=100 identity_pct=98.75 mapq=40 ctg_start=1 ctg_end=100",
        ].join("\n"),
        stderr: "",
      };
    },
  });

  const inspection = await handlers.getJunctionInspection({
    workspaceRoot: "D:/workspace",
    projectId: 7,
    leftAssemblyCtgId: 11,
    rightAssemblyCtgId: 22,
    minAlignmentLength: 1000,
    minIdentityPct: 95.5,
  });
  const reference = await handlers.listReferenceTrackMembers({
    workspaceRoot: "D:/workspace",
    projectId: 7,
    chrName: "Chr01",
  });

  assert.deepEqual(calls, [
    ["get-junction-inspection", "D:/workspace", "7", "11", "22", "--min-align-length", "1000", "--min-identity-pct", "95.5"],
    ["list-reference-track-members", "D:/workspace", "7", "Chr01"],
  ]);
  assert.equal(inspection.hits[0].identityPct, 96.5);
  assert.equal(inspection.hits[0].mapq, 60);
  assert.equal(reference.items[0].hits[0].identityPct, 98.75);
  assert.equal(reference.items[0].hits[0].mapq, 40);
});


test("cross-chr evidence dev bridge preserves the typed query and result JSON",async()=>{
  const calls=[];const operations=createBackendOperations({runBackend:async args=>{calls.push(args);return {stdout:'result_json={"items":[]}\n'};}});
  const args={assemblyCtgId:6,minAlignmentLength:10000,minIdentityPct:90};
  assert.deepEqual(await operations.getContigChrAlignments({workspaceRoot:"D:/workspace",projectId:1,args}),{items:[]});
  assert.deepEqual(calls[0],["get-contig-chr-alignments","D:/workspace","1",JSON.stringify(args)]);
});


test("overview bridge uses one JSON source operation with provenance intact", async () => {
  const calls = [], sources = { chromosomes: [{ chrName: "Chr1" }], ctgs: [
    { assemblyCtgId: 3, sourceFragment: { sourceStart: 10 }, derivedTargetDatasetId: 1 },
  ], primaryCtgIds: [3], phasedChrTracksByChr: {} };
  const operations = createBackendOperations({ runBackend: async args => {
    calls.push(args); return { stdout: JSON.stringify(sources) + "\n" };
  } });
  assert.deepEqual(await operations.getProjectOverviewSources({ workspaceRoot: "D:/workspace", projectId: 7 }), sources);
  assert.deepEqual(calls, [["get-project-overview-sources", "D:/workspace", "7"]]);
  await assert.rejects(operations.getProjectOverviewSources({ projectId: 7 }), /workspaceRoot/);
  const invalid = createBackendOperations({ runBackend: async () => ({ stdout: "not JSON" }) });
  await assert.rejects(invalid.getProjectOverviewSources({ workspaceRoot: "D:/workspace", projectId: 7 }), SyntaxError);
});

test("Final Path reference hits pipe long UTF-8 inputs through the backend runtime, never argv", async () => {
  const payload = {
    workspaceRoot: "D:/workspace", projectId: 7, chrName: "染色体1",
    sources: Array.from({ length: 3000 }, (_, i) => ({ datasetName: "DS3", contigName: `序列${i}`, low: 1, high: 10 })),
  };
  const result = {
    projectId: 7, chrName: payload.chrName, referenceChrId: 4, chrLength: 90000,
    items: payload.sources.map((_, sourceIndex) => ({ sourceIndex, status: "resolved", hits: [] })),
  };
  const handlers = createBackendOperations(resolveBackendRuntime({
    backendExe: process.execPath,
    spawnProcess(exe, args, { stdio }) {
      assert.deepEqual(args, ["list-final-path-reference-hits", "D:/workspace", "7"]);
      assert.deepEqual(stdio, ["pipe", "pipe", "pipe"]);
      const child = createChildProcess();
      child.stdout.setEncoding = child.stderr.setEncoding = (encoding) => assert.equal(encoding, "utf8");
      child.stdin = new EventEmitter();
      child.stdin.end = (input) => {
        assert.deepEqual(JSON.parse(input), { chrName: payload.chrName, sources: payload.sources });
        queueMicrotask(() => {
          child.stdout.emit("data", JSON.stringify(result));
          child.emit("close", 0);
        });
      };
      return child;
    },
  }));
  assert.deepEqual(await handlers.listFinalPathReferenceHits(payload), result);
  for (const patch of [{ projectId: 0 }, { projectId: 1.5 }, { chrName: "" }, { sources: null }]) {
    await assert.rejects(handlers.listFinalPathReferenceHits({ ...payload, ...patch }), { code: "INVALID_REQUEST" });
  }
});

test("stdin EPIPE does not hide an older CLI's unknown command diagnostic", async () => {
  const child = createChildProcess();
  child.stdout.setEncoding = child.stderr.setEncoding = () => {};
  child.stdin = new EventEmitter();
  child.stdin.end = () => {
    child.stdin.emit("error", Object.assign(new Error("pipe closed"), { code: "EPIPE" }));
    child.stderr.emit("data", "unrecognized subcommand 'list-final-path-reference-hits'");
    child.emit("close", 2);
  };
  await assert.rejects(runBackendCommand({
    args: ["list-final-path-reference-hits", "root", "7"],
    backendExe: "backend.exe", stdin: "{}", spawnProcess: () => child,
  }), /unrecognized subcommand 'list-final-path-reference-hits'/);
});
