import test from "node:test";
import assert from "node:assert/strict";

import {
  __testNormalizeWorkflowError,
  addCtgToPhasedChrTrack,
  createPhasedChrTrack,
  copyProjectWorkspace,
  deleteProject,
  deletePhasedChrTrack,
  exportDegapJobs,
  exportFinalPathFasta,
  exportFinalPathAgp,
  exportProjectFinalPathAgp,
  exportProjectFinalPathFasta,
  executeMainViewHistoryAction,
  getMainViewHistoryStatus,
  getGrtProjectView,
  getProjectOverviewSources,
  initializeProject,
  listFinalPathReferenceHits,
  listPhasedChrTracks,
  listProjectInitializerOptions,
  openWorkspace,
  inspectMainViewDelete,
  removePhasedChrTrackItem,
  reorderPhasedChrTrackItems,
  runCtgEditorAction,
  runMainViewBatchDelete,
  runMainViewEditorAction,
  runMainViewLayoutAction,
  setProjectAssemblyViewState,
  setProjectAutoPipelineDone,
  updateProject,
  writeFinalPathExportBinaryFile,
  writeFinalPathExportTextFile,
} from "../workflow-api.js";

test("copyProjectWorkspace routes through the desktop command", async () => {
  const previousWindow = globalThis.window;
  const calls = [];
  try {
    globalThis.window = {
      __TAURI__: {
        core: {
          invoke: async (command, args) => {
            calls.push({ command, args });
            return {
              workspaceRoot: "D:/projects/rice-copy1",
              projectName: "Rice-copy1",
              copyIndex: 1,
              projectCount: 1,
            };
          },
        },
      },
    };

    const result = await copyProjectWorkspace({
      workspaceRoot: "D:/projects/rice",
      targetRoot: "D:/archives/rice-v2",
      projectName: "Rice v2",
      runId: "copy-1",
    });

    assert.deepEqual(calls, [{
      command: "copy_project_workspace",
      args: {
        request: {
          workspaceRoot: "D:/projects/rice",
          targetRoot: "D:/archives/rice-v2",
          projectName: "Rice v2",
          runId: "copy-1",
        },
      },
    }]);
    assert.equal(result.projectName, "Rice-copy1");
  } finally {
    globalThis.window = previousWindow;
  }
});

test("main-view history services preserve nested Tauri request payloads", async () => {
  const previousWindow = globalThis.window;
  const calls = [];
  try {
    globalThis.window = {
      __TAURI__: {
        core: {
          invoke: async (command, args) => {
            calls.push({ command, args });
            return { ok: true };
          },
        },
      },
    };
    const target = {
      workspaceRoot: "D:\\Desktop\\GPM\\ws1",
      projectId: 7,
      chrName: "Chr01",
      historyCapacity: 0,
    };
    await getMainViewHistoryStatus(target);
    await inspectMainViewDelete({ ...target, assemblyCtgIds: [11, 12] });
    await runMainViewEditorAction({
      ...target,
      action: "rename-ctg",
      args: { assemblyCtgId: 11, newName: "ctg-renamed" },
    });
    await runMainViewLayoutAction({
      ...target,
      action: "drag-ctg",
      args: { trackRole: "support", datasetId: 22, assemblyCtgId: 11, offsetBp: -120.5 },
    });
    await runMainViewBatchDelete({ ...target, assemblyCtgIds: [11, 12] });
    await executeMainViewHistoryAction({ ...target, action: "redo" });

    assert.deepEqual(calls, [
      { command: "get_main_view_history_status", args: { request: target } },
      {
        command: "inspect_main_view_delete",
        args: { request: { ...target, assemblyCtgIds: [11, 12] } },
      },
      {
        command: "run_main_view_editor_action",
        args: {
          request: {
            ...target,
            action: "rename-ctg",
            args: { assemblyCtgId: 11, newName: "ctg-renamed" },
          },
        },
      },
      {
        command: "run_main_view_layout_action",
        args: {
          request: {
            ...target,
            action: "drag-ctg",
            args: {
              trackRole: "support",
              datasetId: 22,
              assemblyCtgId: 11,
              offsetBp: -120.5,
            },
          },
        },
      },
      {
        command: "run_main_view_batch_delete",
        args: { request: { ...target, assemblyCtgIds: [11, 12] } },
      },
      { command: "redo_main_view_history", args: { request: target } },
    ]);
  } finally {
    globalThis.window = previousWindow;
  }
});

test("preserves semantics for plain object throws", () => {
  const normalized = __testNormalizeWorkflowError(
    {
      code: "INVALID_PARAMS",
      message: "project_id must be provided",
      detail: "project_id is required",
      data: {
        code: "INVALID_PARAMS",
        detail: "project_id is required",
      },
      source: "dev-bridge",
      operation: "/api/list-project-chromosomes",
    },
    {
      code: "DEV_BRIDGE_ERROR",
      source: "dev-bridge",
      operation: "/api/fallback",
    },
  );

  assert.equal(normalized.message, "project_id must be provided");
  assert.equal(normalized.code, "INVALID_PARAMS");
  assert.equal(normalized.detail, "project_id is required");
  assert.equal(normalized.source, "dev-bridge");
  assert.equal(normalized.operation, "/api/list-project-chromosomes");
  assert.deepEqual(normalized.data, {
    code: "INVALID_PARAMS",
    detail: "project_id is required",
  });
});

test("preserves nested data semantics for Error throws", () => {
  const error = new Error("ctg not found");
  error.data = {
    code: "NOT_FOUND",
    detail: "assembly_ctg_id=42",
  };

  const normalized = __testNormalizeWorkflowError(error, {
    code: "TAURI_INVOKE_ERROR",
    source: "tauri",
    operation: "get_ctg_detail",
  });

  assert.equal(normalized.message, "ctg not found");
  assert.equal(normalized.code, "NOT_FOUND");
  assert.equal(normalized.detail, "assembly_ctg_id=42");
  assert.equal(normalized.source, "tauri");
  assert.equal(normalized.operation, "get_ctg_detail");
  assert.deepEqual(normalized.data, {
    code: "NOT_FOUND",
    detail: "assembly_ctg_id=42",
  });
});

test("writeFinalPathExportTextFile routes text payload through the tauri command", async () => {
  const previousWindow = globalThis.window;
  const calls = [];
  try {
    globalThis.window = {
      __TAURI__: {
        core: {
          invoke: async (command, args) => {
            calls.push({ command, args });
            return { ok: true };
          },
        },
      },
    };

    await writeFinalPathExportTextFile({
      outputPath: "D:\\Desktop\\GPM\\exports\\project1_Chr01_path.tsv",
      text: "hello",
    });
  } finally {
    globalThis.window = previousWindow;
  }

  assert.equal(calls[0].command, "write_final_path_export_text_file");
  assert.equal(calls[0].args.outputPath, "D:\\Desktop\\GPM\\exports\\project1_Chr01_path.tsv");
  assert.equal(calls[0].args.text, "hello");
});

test("writeFinalPathExportBinaryFile routes bytes payload through the tauri command", async () => {
  const previousWindow = globalThis.window;
  const calls = [];
  try {
    globalThis.window = {
      __TAURI__: {
        core: {
          invoke: async (command, args) => {
            calls.push({ command, args });
            return { ok: true };
          },
        },
      },
    };

    await writeFinalPathExportBinaryFile({
      outputPath: "D:\\Desktop\\GPM\\exports\\project1_Chr01_path.png",
      bytesBase64: "YWJj",
    });
  } finally {
    globalThis.window = previousWindow;
  }

  assert.equal(calls[0].command, "write_final_path_export_binary_file");
  assert.equal(calls[0].args.outputPath, "D:\\Desktop\\GPM\\exports\\project1_Chr01_path.png");
  assert.equal(calls[0].args.bytesBase64, "YWJj");
});

test("exportFinalPathFasta routes the current finalPathEntry through the tauri command", async () => {
  const previousWindow = globalThis.window;
  const calls = [];
  try {
    globalThis.window = {
      __TAURI__: {
        core: {
          invoke: async (command, args) => {
            calls.push({ command, args });
            return { outputPath: "D:\\Desktop\\GPM\\exports\\project1_Chr01_path.fasta" };
          },
        },
      },
    };

    await exportFinalPathFasta({
      workspaceRoot: "D:\\Desktop\\GPM\\ws1",
      projectId: 7,
      chrName: "Chr01",
      finalPathEntry: { chrName: "Chr01", segments: [] },
      outputPath: "D:\\Desktop\\GPM\\exports\\project1_Chr01_path.fasta",
    });
  } finally {
    globalThis.window = previousWindow;
  }

  assert.equal(calls[0].command, "export_final_path_fasta");
  assert.equal(calls[0].args.workspaceRoot, "D:\\Desktop\\GPM\\ws1");
  assert.equal(calls[0].args.projectId, 7);
  assert.equal(calls[0].args.chrName, "Chr01");
  assert.deepEqual(calls[0].args.finalPathEntry, { chrName: "Chr01", segments: [] });
  assert.equal(calls[0].args.outputPath, "D:\\Desktop\\GPM\\exports\\project1_Chr01_path.fasta");
});

test("exportProjectFinalPathFasta routes the merged finalPathByChr through the tauri command", async () => {
  const previousWindow = globalThis.window;
  const calls = [];
  const finalPathByChr = {
    Chr01: { chrName: "Chr01", segments: [] },
    Chr02: { chrName: "Chr02", segments: [] },
  };
  try {
    globalThis.window = {
      __TAURI__: {
        core: {
          invoke: async (command, args) => {
            calls.push({ command, args });
            return { outputPath: "D:\\Desktop\\GPM\\exports\\project1_project_path.fasta" };
          },
        },
      },
    };

    await exportProjectFinalPathFasta({
      workspaceRoot: "D:\\Desktop\\GPM\\ws1",
      projectId: 7,
      finalPathByChr,
      outputPath: "D:\\Desktop\\GPM\\exports\\project1_project_path.fasta",
    });
  } finally {
    globalThis.window = previousWindow;
  }

  assert.equal(calls[0].command, "export_project_final_path_fasta");
  assert.equal(calls[0].args.workspaceRoot, "D:\\Desktop\\GPM\\ws1");
  assert.equal(calls[0].args.projectId, 7);
  assert.deepEqual(calls[0].args.finalPathByChr, finalPathByChr);
  assert.equal(calls[0].args.outputPath, "D:\\Desktop\\GPM\\exports\\project1_project_path.fasta");
});

test("exportDegapJobs uses the dev bridge when tauri is unavailable", async () => {
  const previousWindow = globalThis.window;
  const previousFetch = globalThis.fetch;
  const settings = {
    degapPath: "/opt/DEGAP/bin/DEGAP.py",
    hifiReads: ["/reads/a.fq.gz"],
    gpmServerPath: "/srv/gpm",
    outRoot: "/srv/degap/main",
  };
  const jobs = [
    {
      jobType: "gapfiller",
      jobId: "Chr05_A_B_left",
      leftCtg: "A",
      rightCtg: "B",
      flag: "left",
      outPath: "/srv/degap/job1",
      left: { assemblyCtgId: 11, start: 1, end: 100 },
      right: { assemblyCtgId: 12, start: 1, end: 100 },
    },
  ];
  const calls = [];
  try {
    globalThis.window = {};
    globalThis.fetch = async (path, options) => {
      calls.push({ path, options });
      return {
        ok: true,
        json: async () => ({
          outputDir: "D:\\Desktop\\GPM\\exports\\degap",
          manifestPath: "D:\\Desktop\\GPM\\exports\\degap\\jobs.tsv",
          prepareScriptPath: "D:\\Desktop\\GPM\\exports\\degap\\prepare_degap_shared.sh",
          scripts: [],
        }),
      };
    };

    const result = await exportDegapJobs({
      workspaceRoot: "D:\\Desktop\\GPM\\ws1",
      projectId: 7,
      outputDir: "D:\\Desktop\\GPM\\exports\\degap",
      settings,
      jobs,
    });

    assert.equal(result.manifestPath, "D:\\Desktop\\GPM\\exports\\degap\\jobs.tsv");
  } finally {
    globalThis.window = previousWindow;
    globalThis.fetch = previousFetch;
  }

  assert.equal(calls.length, 1);
  assert.equal(calls[0].path, "/api/export-degap-jobs");
  assert.equal(calls[0].options.method, "POST");
  assert.equal(calls[0].options.headers["content-type"], "application/json");
  assert.deepEqual(JSON.parse(calls[0].options.body), {
    workspaceRoot: "D:\\Desktop\\GPM\\ws1",
    projectId: 7,
    outputDir: "D:\\Desktop\\GPM\\exports\\degap",
    settings,
    jobs,
  });
});

test("listProjectInitializerOptions preserves partitioned package metadata from tauri", async () => {
  const previousWindow = globalThis.window;
  try {
    globalThis.window = {
      __TAURI__: {
        core: {
          invoke: async (command) => {
            assert.equal(command, "list_project_initializer_options");
            return {
              grtRecipe: {
                workflow: "gpm_grt_precomputed_v2",
                recipeId: "recipe-1",
                primaryDataset: "hifiasm",
                supportDatasets: ["flye"],
                readsQcEnabled: true,
              },
              packageMetadata: {
                packageMode: "fast",
                sequenceLayout: "partitioned",
                preassignedChr: true,
                chrAssignmentMinCoveragePercent: 60,
                selfAlignmentScope: "chr_partition",
                crossAlignmentScope: "chr_partition",
              },
              references: [{ referenceGenomeId: 1, label: "Ref #1" }],
              datasets: [{ datasetId: 1, label: "hifiasm", fastaAvailable: true }],
              existingProjects: [],
            };
          },
        },
      },
    };

    const result = await listProjectInitializerOptions({
      workspaceRoot: "D:\\Desktop\\GPM\\ws1",
    });

    assert.equal(result.packageMetadata.packageMode, "fast");
    assert.equal(result.packageMetadata.sequenceLayout, "partitioned");
    assert.equal(result.packageMetadata.preassignedChr, true);
    assert.equal(result.packageMetadata.selfAlignmentScope, "chr_partition");
    assert.equal(result.grtRecipe.recipeId, "recipe-1");
    assert.deepEqual(result.grtRecipe.supportDatasets, ["flye"]);
  } finally {
    globalThis.window = previousWindow;
  }
});

test("initializeProject sends the phased capability to the locked LGZ command", async () => {
  const previousWindow = globalThis.window;
  const calls = [];
  try {
    globalThis.window = {
      __TAURI__: {
        core: {
          invoke: async (command, args) => {
            calls.push({ command, args });
            return {
              projectId: 7,
              projectName: "grt-project",
              supportDatasetIds: [2, 3],
              phasedAssemblyEnabled: true,
              grtProjectView: { recipe: { recipeId: "recipe-1" } },
              existingProjects: [],
            };
          },
        },
      },
    };

    const result = await initializeProject({
      workspaceRoot: "D:\\Desktop\\GPM\\ws1",
      projectName: "grt-project",
      referenceGenomeId: 999,
      primaryDatasetId: 999,
      supportDatasetIds: [999],
      phasedAssemblyEnabled: true,
    });

    assert.deepEqual(calls, [{
      command: "initialize_project",
      args: {
        request: {
          workspaceRoot: "D:\\Desktop\\GPM\\ws1",
          projectName: "grt-project",
          phasedAssemblyEnabled: true,
        },
      },
    }]);
    assert.deepEqual(result.supportDatasetIds, [2, 3]);
    assert.equal(result.phasedAssemblyEnabled, true);
    assert.equal(result.grtProjectView.recipe.recipeId, "recipe-1");
  } finally {
    globalThis.window = previousWindow;
  }
});

test("LGZ project view routes only the lean project-view command", async () => {
  const previousWindow = globalThis.window;
  const calls = [];
  try {
    globalThis.window = {
      __TAURI__: {
        core: {
          invoke: async (command, args) => {
            calls.push({ command, args });
            return { command, args };
          },
        },
      },
    };

    await getGrtProjectView({ workspaceRoot: "D:\\ws", projectId: 7 });

    assert.deepEqual(calls, [{
      command: "get_grt_project_view",
      args: { workspaceRoot: "D:\\ws", projectId: 7 },
    }]);
  } finally {
    globalThis.window = previousWindow;
  }
});

test("LGZ project view uses the dev bridge without trace endpoints", async () => {
  const previousWindow = globalThis.window;
  const previousFetch = globalThis.fetch;
  const calls = [];
  try {
    globalThis.window = {};
    globalThis.fetch = async (path, options) => {
      const payload = JSON.parse(options.body);
      calls.push({ path, payload });
      return {
        ok: true,
        json: async () => ({ path, payload, status: "server" }),
      };
    };

    const projectView = await getGrtProjectView({ workspaceRoot: "D:\\ws", projectId: 7 });

    assert.deepEqual(calls.map((call) => call.path), ["/api/get-grt-project-view"]);
    assert.deepEqual(calls[0].payload, { workspaceRoot: "D:\\ws", projectId: 7 });
    assert.equal(projectView.status, "server");
  } finally {
    globalThis.window = previousWindow;
    globalThis.fetch = previousFetch;
  }
});

test("openWorkspace preserves partitioned package metadata from tauri", async () => {
  const previousWindow = globalThis.window;
  try {
    globalThis.window = {
      __TAURI__: {
        core: {
          invoke: async (command) => {
            assert.equal(command, "open_workspace");
            return {
              packageMetadata: {
                packageMode: "fast",
                sequenceLayout: "partitioned",
                preassignedChr: true,
                chrAssignmentMinCoveragePercent: 60,
                selfAlignmentScope: "chr_partition",
                crossAlignmentScope: "chr_partition",
              },
              references: [{ referenceGenomeId: 1, label: "Ref #1" }],
              datasets: [{ datasetId: 1, label: "hifiasm", fastaAvailable: false }],
              existingProjects: [],
            };
          },
        },
      },
    };

    const result = await openWorkspace({
      workspaceRoot: "D:\\Desktop\\GPM\\ws1",
    });

    assert.equal(result.packageMetadata.sequenceLayout, "partitioned");
    assert.equal(result.datasets[0].fastaAvailable, false);
  } finally {
    globalThis.window = previousWindow;
  }
});

test("updateProject tauri wraps the camelCase request payload", async () => {
  const previousWindow = globalThis.window;
  const calls = [];
  try {
    globalThis.window = {
      __TAURI__: {
        core: {
          invoke: async (command, args) => {
            calls.push({ command, args });
            return {
              projectId: 7,
              projectName: "renamed",
              referenceGenomeId: 1,
              primaryDatasetId: 2,
              projectDatasetCount: 2,
              phasedAssemblyEnabled: true,
              chrAssignmentMinCoveragePercent: 60,
              isProcessed: true,
              existingProjects: [],
            };
          },
        },
      },
    };

    const result = await updateProject({
      workspaceRoot: "D:\\Desktop\\GPM\\ws1",
      projectId: 7,
      projectName: "renamed",
      referenceGenomeId: 1,
      primaryDatasetId: 2,
      supportDatasetIds: [3],
      chrAssignmentMinCoveragePercent: 60,
      phasedAssemblyEnabled: true,
      stateOrLocale: { locale: "en" },
    });

    assert.deepEqual(calls, [{
      command: "update_project",
      args: {
        request: {
          workspaceRoot: "D:\\Desktop\\GPM\\ws1",
          projectId: 7,
          projectName: "renamed",
          referenceGenomeId: 1,
          primaryDatasetId: 2,
          supportDatasetIds: [3],
          chrAssignmentMinCoveragePercent: 60,
          phasedAssemblyEnabled: true,
        },
      },
    }]);
    assert.equal(result.projectName, "renamed");
  } finally {
    globalThis.window = previousWindow;
  }
});

test("setProjectAssemblyViewState tauri wraps the complete request payload", async () => {
  const previousWindow = globalThis.window;
  const calls = [];
  try {
    globalThis.window = {
      __TAURI__: {
        core: {
          invoke: async (command, args) => {
            calls.push({ command, args });
            return { projectId: 9, finalPathViewMode: "table" };
          },
        },
      },
    };

    await setProjectAssemblyViewState({
      workspaceRoot: "D:\\Desktop\\GPM\\ws1",
      projectId: 9,
      finalPathViewMode: "table",
    });

    assert.deepEqual(calls, [{
      command: "update_project_assembly_view_state",
      args: {
        request: {
          workspaceRoot: "D:\\Desktop\\GPM\\ws1",
          projectId: 9,
          supportDatasetId: null,
          trackView: {},
          supportDsCtgLenRulesByChr: {},
          supportMirroredCtgs: [],
          hiddenPrimaryCtgIds: [],
          hiddenPrimaryCtgIdsByChr: {},
          trackDragOffsets: [],
          subviewTrackDragOffsets: [],
          subviewAnchorStateByKey: {},
          subviewHistoryByKey: {},
          trackScrollState: {},
          subviewTrackScrollState: {},
          finalPathTrackScrollState: {},
          finalPathViewMode: "table",
          finalPathByChr: {},
          degapProjectState: {},
        },
      },
    }]);
  } finally {
    globalThis.window = previousWindow;
  }
});

test("deleteProject tauri does not synthesize an empty project list when backend omits it", async () => {
  const previousWindow = globalThis.window;
  try {
    globalThis.window = {
      __TAURI__: {
        core: {
          invoke: async (command, args) => {
            assert.equal(command, "delete_project");
            assert.equal(args.workspaceRoot, "D:\\Desktop\\GPM\\ws1");
            assert.equal(args.projectId, 7);
            return {
              projectId: 7,
              deleted: true,
            };
          },
        },
      },
    };

    const result = await deleteProject({
      workspaceRoot: "D:\\Desktop\\GPM\\ws1",
      projectId: 7,
    });

    assert.equal(result.deleted, true);
    assert.equal(Object.hasOwn(result, "existingProjects"), false);
  } finally {
    globalThis.window = previousWindow;
  }
});

test("runCtgEditorAction rejects removed deep-edit actions before dispatch", async () => {
  await assert.rejects(
    () => runCtgEditorAction({
      workspaceRoot: "D:\\Desktop\\GPM\\ws1",
      projectId: 7,
      action: "split-ctg",
      args: {
        assemblyCtgId: 8,
        breakAfterMemberId: 1001,
        newName: "ctg-split",
      },
    }),
    /unsupported|unknown/i,
  );
});

test("updateProject mock allows processed project safe one-way edits only", async () => {
  const previousWindow = globalThis.window;
  try {
    globalThis.window = {};

    const created = await initializeProject({
      workspaceRoot: "D:\\Desktop\\GPM\\ws1",
      projectName: `project-threshold-lock-${Date.now()}`,
      referenceGenomeId: 1,
      primaryDatasetId: 1,
      supportDatasetIds: [2],
      chrAssignmentMinCoveragePercent: 60,
    });

    await setProjectAutoPipelineDone({
      workspaceRoot: "D:\\Desktop\\GPM\\ws1",
      projectId: created.projectId,
      done: true,
    });

    const updated = await updateProject({
      workspaceRoot: "D:\\Desktop\\GPM\\ws1",
      projectId: created.projectId,
      projectName: `${created.projectName}-renamed`,
      referenceGenomeId: 1,
      primaryDatasetId: 1,
      supportDatasetIds: [2, 3],
      chrAssignmentMinCoveragePercent: 60,
      phasedAssemblyEnabled: true,
      stateOrLocale: { locale: "en" },
    });
    assert.equal(updated.projectName, `${created.projectName}-renamed`);
    assert.deepEqual(updated.supportDatasetIds, [2, 3]);
    assert.equal(updated.phasedAssemblyEnabled, true);
    assert.equal(updated.isProcessed, true);

    await assert.rejects(
      () => updateProject({
        workspaceRoot: "D:\\Desktop\\GPM\\ws1",
        projectId: created.projectId,
        projectName: `${created.projectName}-renamed`,
        referenceGenomeId: 1,
        primaryDatasetId: 1,
        supportDatasetIds: [2],
        chrAssignmentMinCoveragePercent: 66,
        stateOrLocale: { locale: "en" },
      }),
      /only renaming|allowed/i,
    );

    await assert.rejects(
      () => updateProject({
        workspaceRoot: "D:\\Desktop\\GPM\\ws1",
        projectId: created.projectId,
        projectName: `${created.projectName}-renamed`,
        referenceGenomeId: 1,
        primaryDatasetId: 1,
        supportDatasetIds: [3],
        chrAssignmentMinCoveragePercent: 60,
        phasedAssemblyEnabled: true,
        stateOrLocale: { locale: "en" },
      }),
      /only renaming|allowed/i,
    );

    await assert.rejects(
      () => updateProject({
        workspaceRoot: "D:\\Desktop\\GPM\\ws1",
        projectId: created.projectId,
        projectName: `${created.projectName}-renamed`,
        referenceGenomeId: 1,
        primaryDatasetId: 1,
        supportDatasetIds: [2, 3],
        chrAssignmentMinCoveragePercent: 60,
        phasedAssemblyEnabled: false,
        stateOrLocale: { locale: "en" },
      }),
      /only renaming|allowed/i,
    );
  } finally {
    globalThis.window = previousWindow;
  }
});

test("mock phased track lifecycle allows duplicate ctg references, exact reorder, and delete compaction", async () => {
  const previousWindow = globalThis.window;
  try {
    globalThis.window = {};
    const created = await initializeProject({
      workspaceRoot: "D:\\Desktop\\GPM\\ws1",
      projectName: `project-phased-${Date.now()}`,
    });
    await updateProject({
      workspaceRoot: "D:\\Desktop\\GPM\\ws1",
      projectId: created.projectId,
      projectName: created.projectName,
      referenceGenomeId: 1,
      primaryDatasetId: 1,
      supportDatasetIds: [2, 3],
      chrAssignmentMinCoveragePercent: 60,
      phasedAssemblyEnabled: true,
      stateOrLocale: { locale: "en" },
    });

    const createdTrack = await createPhasedChrTrack({
      workspaceRoot: "D:\\Desktop\\GPM\\ws1",
      projectId: created.projectId,
      parentChrName: "Chr01",
    });
    assert.equal(createdTrack.track.haplotypeKey, "A");
    assert.equal(createdTrack.track.label, "Chr01A");
    const secondTrack = await createPhasedChrTrack({
      workspaceRoot: "D:\\Desktop\\GPM\\ws1",
      projectId: created.projectId,
      parentChrName: "Chr01",
    });
    const thirdTrack = await createPhasedChrTrack({
      workspaceRoot: "D:\\Desktop\\GPM\\ws1",
      projectId: created.projectId,
      parentChrName: "Chr01",
    });
    assert.equal(secondTrack.track.haplotypeKey, "B");
    assert.equal(thirdTrack.track.haplotypeKey, "C");

    const first = await addCtgToPhasedChrTrack({
      workspaceRoot: "D:\\Desktop\\GPM\\ws1",
      projectId: created.projectId,
      phasedTrackId: createdTrack.track.phasedTrackId,
      assemblyCtgId: 42,
    });
    const second = await addCtgToPhasedChrTrack({
      workspaceRoot: "D:\\Desktop\\GPM\\ws1",
      projectId: created.projectId,
      phasedTrackId: createdTrack.track.phasedTrackId,
      assemblyCtgId: 42,
    });
    assert.equal(first.item.gapBeforePx, 20);
    assert.equal(second.item.displayOrder, 2);

    const reordered = await reorderPhasedChrTrackItems({
      workspaceRoot: "D:\\Desktop\\GPM\\ws1",
      projectId: created.projectId,
      phasedTrackId: createdTrack.track.phasedTrackId,
      itemIds: [second.item.itemId, first.item.itemId],
    });
    assert.equal(reordered.itemCount, 2);

    const listed = await listPhasedChrTracks({
      workspaceRoot: "D:\\Desktop\\GPM\\ws1",
      projectId: created.projectId,
      parentChrName: "Chr01",
    });
    assert.deepEqual(
      listed.tracks[0].items.map((item) => item.itemId),
      [second.item.itemId, first.item.itemId],
    );

    await addCtgToPhasedChrTrack({
      workspaceRoot: "D:\\Desktop\\GPM\\ws1",
      projectId: created.projectId,
      phasedTrackId: thirdTrack.track.phasedTrackId,
      assemblyCtgId: 42,
    });

    const deletedMiddle = await deletePhasedChrTrack({
      workspaceRoot: "D:\\Desktop\\GPM\\ws1",
      projectId: created.projectId,
      phasedTrackId: secondTrack.track.phasedTrackId,
    });
    assert.equal(deletedMiddle.deleted, true);
    const compacted = await listPhasedChrTracks({
      workspaceRoot: "D:\\Desktop\\GPM\\ws1",
      projectId: created.projectId,
      parentChrName: "Chr01",
    });
    assert.deepEqual(
      compacted.tracks.map((track) => [track.phasedTrackId, track.haplotypeKey, track.label]),
      [
        [createdTrack.track.phasedTrackId, "A", "Chr01A"],
        [thirdTrack.track.phasedTrackId, "B", "Chr01B"],
      ],
    );

    await removePhasedChrTrackItem({
      workspaceRoot: "D:\\Desktop\\GPM\\ws1",
      projectId: created.projectId,
      phasedTrackItemId: second.item.itemId,
    });
    const deleted = await deletePhasedChrTrack({
      workspaceRoot: "D:\\Desktop\\GPM\\ws1",
      projectId: created.projectId,
      phasedTrackId: createdTrack.track.phasedTrackId,
    });
    assert.equal(deleted.deleted, true);
  } finally {
    globalThis.window = previousWindow;
  }
});

test("phased track services route tauri invoke commands with camelCase payloads", async () => {
  const previousWindow = globalThis.window;
  const calls = [];
  try {
    globalThis.window = {
      __TAURI__: {
        core: {
          invoke: async (command, args) => {
            calls.push({ command, args });
            if (command === "list_phased_chr_tracks") {
              return { projectId: 7, parentChrName: "Chr01", tracks: [] };
            }
            if (command === "create_phased_chr_track") {
              return {
                track: {
                  phasedTrackId: 3,
                  projectId: 7,
                  parentChrName: "Chr01",
                  haplotypeKey: "A",
                  label: "Chr01A",
                  displayOrder: 1,
                  items: [],
                },
              };
            }
            if (command === "add_ctg_to_phased_chr_track") {
              return {
                item: {
                  itemId: 9,
                  phasedTrackId: 3,
                  assemblyCtgId: 42,
                  displayOrder: 1,
                  gapBeforePx: 20,
                },
              };
            }
            return { ok: true };
          },
        },
      },
    };

    await listPhasedChrTracks({
      workspaceRoot: "D:\\Desktop\\GPM\\ws1",
      projectId: 7,
      parentChrName: "Chr01",
    });
    await createPhasedChrTrack({
      workspaceRoot: "D:\\Desktop\\GPM\\ws1",
      projectId: 7,
      parentChrName: "Chr01",
    });
    await addCtgToPhasedChrTrack({
      workspaceRoot: "D:\\Desktop\\GPM\\ws1",
      projectId: 7,
      phasedTrackId: 3,
      assemblyCtgId: 42,
    });

    assert.deepEqual(
      calls.map((call) => call.command),
      [
        "list_phased_chr_tracks",
        "create_phased_chr_track",
        "add_ctg_to_phased_chr_track",
      ],
    );
    assert.equal(calls[2].args.phasedTrackId, 3);
    assert.equal(calls[2].args.assemblyCtgId, 42);
  } finally {
    globalThis.window = previousWindow;
  }
});

test("direct boundary splitting routes through persistent native history without preview calls", async () => {
  const previousWindow=globalThis.window; const calls=[];
  try {
    globalThis.window={__TAURI__:{core:{invoke:async (command,args)=>{calls.push({command,args});return {changed:true};}}}};
    const args={assemblyCtgId:6,side:"left",cutAfter:50038020,minAlignmentLength:10000,minIdentityPct:0};
    await runMainViewEditorAction({workspaceRoot:"D:/workspace",projectId:1,chrName:"NC_141022.1",action:"split-ref-boundary",args});
    assert.equal(calls.length,1);assert.equal(calls[0].command,"run_main_view_editor_action");
    assert.deepEqual(calls[0].args.request.args,args);
  } finally {globalThis.window=previousWindow;}
});

test("manual contig split sends only its coordinate and source precondition through native history", async () => {
  const previousWindow=globalThis.window;const calls=[];
  try {
    globalThis.window={__TAURI__:{core:{invoke:async(command,args)=>{calls.push({command,args});return {changed:true};}}}};
    const args={assemblyCtgId:6,cutAfter:42424,sourceStart:1,sourceEnd:100000,orient:"-"};
    await runMainViewEditorAction({workspaceRoot:"D:/workspace",projectId:1,chrName:"ChrA",action:"split-manual-contig",args});
    assert.equal(calls.length,1);assert.equal(calls[0].command,"run_main_view_editor_action");
    assert.equal(calls[0].args.request.action,"split-manual-contig");assert.deepEqual(calls[0].args.request.args,args);
    globalThis.window.__TAURI__.core.invoke=async()=>{throw new Error("stale source");};
    await assert.rejects(runMainViewEditorAction({workspaceRoot:"D:/workspace",projectId:1,chrName:"ChrA",action:"split-manual-contig",args}),/stale source/);
  } finally {globalThis.window=previousWindow;}
});


test("cross-chr evidence and adds use native transport with source identity and no mock success",async()=>{
  const {getContigChrAlignments}=await import("../workflow-api.js");
  const previousWindow=globalThis.window,calls=[];
  try {
    globalThis.window={__TAURI__:{core:{invoke:async(command,args)=>{calls.push({command,args});return {items:[]};}}}};
    const args={assemblyCtgId:6,minAlignmentLength:10000,minIdentityPct:90};
    await getContigChrAlignments({workspaceRoot:"D:/workspace",projectId:1,args});
    assert.equal(calls[0].command,"get_contig_chr_alignments");assert.deepEqual(calls[0].args.args,args);
    const mutation={assemblyCtgId:6,sourceSeqId:1,sourceStart:1,sourceEnd:100000,orient:"-",targetChrName:"B",...args};
    await runMainViewEditorAction({workspaceRoot:"D:/workspace",projectId:1,chrName:"A",action:"add-contig-to-chr",args:mutation});
    assert.equal(calls[1].command,"run_main_view_editor_action");assert.equal(calls[1].args.request.action,"add-contig-to-chr");assert.deepEqual(calls[1].args.request.args,mutation);
    globalThis.window.__TAURI__.core.invoke=async()=>{throw new Error("native failed");};
    await assert.rejects(getContigChrAlignments({workspaceRoot:"D:/workspace",projectId:1,args}),/native failed/);
    await assert.rejects(runMainViewEditorAction({workspaceRoot:"D:/workspace",projectId:1,chrName:"A",action:"add-contig-to-chr",args:mutation}),/native failed/);
  } finally {globalThis.window=previousWindow;}
});

test("undo contig split uses persistent native history and propagates conflicts without mock fallback", async () => {
  const previousWindow = globalThis.window, calls = [];
  try {
    globalThis.window={__TAURI__:{core:{invoke:async(command,args)=>{calls.push({command,args});return {changed:true};}}}};
    const args={assemblyCtgId:3,neighborCtgId:2,side:"left",sourceStart:301,sourceEnd:700,neighborSourceStart:1,neighborSourceEnd:300,orient:"+"};
    await runMainViewEditorAction({workspaceRoot:"D:/workspace",projectId:1,chrName:"ChrA",action:"undo-contig-split",args});
    assert.equal(calls.length,1); assert.equal(calls[0].command,"run_main_view_editor_action");
    assert.equal(calls[0].args.request.action,"undo-contig-split"); assert.deepEqual(calls[0].args.request.args,args);
    globalThis.window.__TAURI__.core.invoke=async()=>{throw new Error("CTG_UNSPLIT_STALE_SOURCE");};
    await assert.rejects(runMainViewEditorAction({workspaceRoot:"D:/workspace",projectId:1,chrName:"ChrA",action:"undo-contig-split",args}),/CTG_UNSPLIT_STALE_SOURCE/);
  } finally {globalThis.window=previousWindow;}
});


test("synchronized local fragment edits keep interval preconditions and one native history request", async () => {
  const previousWindow = globalThis.window, calls = [];
  try {
    globalThis.window = { __TAURI__: { core: { invoke: async (command, args) => { calls.push({ command, args }); return { changed: true }; } } } };
    const args = { action: "delete", sourceStart: 1001, sourceEnd: 5000,
      targets: [{ assemblyCtgId: 6, sourceStart: 1, sourceEnd: 16000, orient: "-" }] };
    await runMainViewEditorAction({ workspaceRoot: "D:/workspace", projectId: 1, chrName: "Chr01", action: "edit-local-fragment", args });
    assert.equal(calls.length, 1); assert.equal(calls[0].command, "run_main_view_editor_action");
    assert.equal(calls[0].args.request.action, "edit-local-fragment"); assert.deepEqual(calls[0].args.request.args, args);
    globalThis.window.__TAURI__.core.invoke = async () => { throw new Error("LOCAL_FRAGMENT_STALE_SOURCE"); };
    await assert.rejects(runMainViewEditorAction({ workspaceRoot: "D:/workspace", projectId: 1, chrName: "Chr01", action: "edit-local-fragment", args }), /LOCAL_FRAGMENT_STALE_SOURCE/);
  } finally { globalThis.window = previousWindow; }
});


test("getProjectOverviewSources forwards a single compact desktop operation and preserves backend errors", async () => {
  const previousWindow = globalThis.window;
  const calls = [], sources = { chromosomes: [], ctgs: [], primaryCtgIds: [], phasedChrTracksByChr: {} };
  try {
    globalThis.window = { __TAURI__: { core: { invoke: async (command, args) => {
      calls.push({ command, args });
      if (args.projectId === 8) throw { code: "NOT_FOUND", message: "missing overview project" };
      return sources;
    } } } };
    assert.equal(await getProjectOverviewSources({ workspaceRoot: "D:/workspace", projectId: 7 }), sources);
    assert.deepEqual(calls, [{ command: "get_project_overview_sources", args: { workspaceRoot: "D:/workspace", projectId: 7 } }]);
    await assert.rejects(getProjectOverviewSources({ workspaceRoot: "D:/workspace", projectId: 8 }), /missing overview project/);
  } finally { globalThis.window = previousWindow; }
});

test("exportFinalPathAgp routes the current finalPathEntry through the tauri command", async () => {
  const previousWindow = globalThis.window;
  const calls = [];
  try {
    globalThis.window = {
      __TAURI__: {
        core: {
          invoke: async (command, args) => {
            calls.push({ command, args });
            return { outputPath: "D:\\Desktop\\GPM\\exports\\project1_Chr01_path.agp" };
          },
        },
      },
    };

    await exportFinalPathAgp({
      includeComponents: true,
      workspaceRoot: "D:\\Desktop\\GPM\\ws1",
      projectId: 7,
      chrName: "Chr01",
      finalPathEntry: { chrName: "Chr01", segments: [] },
      outputPath: "D:\\Desktop\\GPM\\exports\\project1_Chr01_path.agp",
    });
  } finally {
    globalThis.window = previousWindow;
  }

  assert.equal(calls[0].command, "export_final_path_agp");
  assert.equal(calls[0].args.includeComponents, true);
  assert.equal(calls[0].args.workspaceRoot, "D:\\Desktop\\GPM\\ws1");
  assert.equal(calls[0].args.projectId, 7);
  assert.equal(calls[0].args.chrName, "Chr01");
  assert.deepEqual(calls[0].args.finalPathEntry, { chrName: "Chr01", segments: [] });
  assert.equal(calls[0].args.outputPath, "D:\\Desktop\\GPM\\exports\\project1_Chr01_path.agp");
});

test("exportProjectFinalPathAgp routes the merged finalPathByChr through the tauri command", async () => {
  const previousWindow = globalThis.window;
  const calls = [];
  const finalPathByChr = {
    Chr01: { chrName: "Chr01", segments: [] },
    Chr02: { chrName: "Chr02", segments: [] },
  };
  try {
    globalThis.window = {
      __TAURI__: {
        core: {
          invoke: async (command, args) => {
            calls.push({ command, args });
            return { outputPath: "D:\\Desktop\\GPM\\exports\\project1_project_path.agp" };
          },
        },
      },
    };

    await exportProjectFinalPathAgp({
      workspaceRoot: "D:\\Desktop\\GPM\\ws1",
      projectId: 7,
      finalPathByChr,
      outputPath: "D:\\Desktop\\GPM\\exports\\project1_project_path.agp",
    });
  } finally {
    globalThis.window = previousWindow;
  }

  assert.equal(calls[0].command, "export_project_final_path_agp");
  assert.equal(calls[0].args.includeComponents, false);
  assert.equal(calls[0].args.workspaceRoot, "D:\\Desktop\\GPM\\ws1");
  assert.equal(calls[0].args.projectId, 7);
  assert.deepEqual(calls[0].args.finalPathByChr, finalPathByChr);
  assert.equal(calls[0].args.outputPath, "D:\\Desktop\\GPM\\exports\\project1_project_path.agp");
});

test("Final Path reference transports agree for both locator types and never invent evidence", async () => {
  const previousWindow = globalThis.window;
  const previousFetch = globalThis.fetch;
  const payload = { workspaceRoot: "D:/work", projectId: 7, chrName: "Chr01", sources: [
    { datasetName: "DS3", contigName: "ctg7", low: 101, high: 200 },
    { assemblyCtgId: 42, low: 1, high: 80 },
  ] };
  const result = { projectId: 7, chrName: "Chr01", referenceChrId: 4, chrLength: 90000, items: [
    { sourceIndex: 0, status: "resolved", hits: [] },
    { sourceIndex: 1, status: "unresolved", hits: [] },
  ] };
  try {
    globalThis.window = { __TAURI__: { core: { invoke: async (command, args) => {
      assert.equal(command, "list_final_path_reference_hits");
      assert.deepEqual(args, payload);
      return result;
    } } } };
    assert.deepEqual(await listFinalPathReferenceHits(payload), result);
    globalThis.window = {};
    globalThis.fetch = async (url, options) => {
      assert.equal(url, "/api/list-final-path-reference-hits");
      assert.equal(options.method, "POST");
      assert.deepEqual(JSON.parse(options.body), payload);
      return { ok: true, json: async () => result };
    };
    assert.deepEqual(await listFinalPathReferenceHits(payload), result);
    for (const code of ["DEV_BRIDGE_NOT_FOUND", "INVALID_CIGAR"]) {
      globalThis.fetch = async () => ({ ok: false, json: async () => ({ code, message: code }) });
      await assert.rejects(listFinalPathReferenceHits(payload), { code });
    }
  } finally {
    globalThis.window = previousWindow;
    globalThis.fetch = previousFetch;
  }
});
