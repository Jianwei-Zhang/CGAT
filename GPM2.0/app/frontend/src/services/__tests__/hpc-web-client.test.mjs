import test from "node:test";
import assert from "node:assert/strict";

import { isTauriRuntime, isHpcWebRuntime, isNativeDesktopTauri, invokeCommand } from "../backend-api.js";
import { renderHpcJobsPage } from "../../ui/pages/hpc-jobs-page.js";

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
});
