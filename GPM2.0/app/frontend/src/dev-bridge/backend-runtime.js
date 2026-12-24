import { spawn } from "node:child_process";
import path from "node:path";

import { resolveDefaultBackendExe, resolveRootDirFromFileUrl } from "../../dev-bridge-paths.js";
import { classifyBridgeErrorCode } from "./contracts.js";

export function resolveBackendRuntime({
  fileUrl = import.meta.url,
  backendExe = process.env.GPM_NEXT_BACKEND_EXE,
  spawnProcess = spawn,
} = {}) {
  const sourceDir = resolveRootDirFromFileUrl(fileUrl);
  const frontendRoot = path.resolve(sourceDir, "../..");
  const resolvedBackendExe = backendExe || resolveDefaultBackendExe(frontendRoot);

  return {
    backendExe: resolvedBackendExe,
    runBackend(args, { stdin } = {}) {
      return runBackendCommand({
        args,
        stdin,
        backendExe: resolvedBackendExe,
        cwd: path.resolve(frontendRoot, ".."),
        spawnProcess,
      });
    },
  };
}

export function runBackendCommand({ args, stdin, backendExe, cwd, spawnProcess = spawn, env = process.env }) {
  return new Promise((resolve, reject) => {
    const child = spawnProcess(backendExe, args, {
      cwd,
      stdio: [stdin === undefined ? "ignore" : "pipe", "pipe", "pipe"],
      env: { ...env },
    });
    let inputError;
    let stdout = "";
    let stderr = "";

    if (stdin !== undefined) {
      child.stdout.setEncoding("utf8");
      child.stderr.setEncoding("utf8");
      // Preserve the CLI diagnostic when an older backend exits before reading.
      child.stdin.on("error", (error) => { inputError = error; });
    }
    child.stdout.on("data", (chunk) => {
      stdout += chunk.toString();
    });
    child.stderr.on("data", (chunk) => {
      stderr += chunk.toString();
    });
    child.on("error", reject);
    child.on("close", (code) => {
      if (code !== 0) {
        const detail = stderr || stdout;
        const error = new Error(
          `backend command failed (code=${code})\nargs=${args.join(" ")}\n${detail}`,
        );
        error.code = classifyBridgeErrorCode(detail);
        error.data = { exitCode: code };
        reject(error);
        return;
      }
      if (inputError) return reject(inputError);
      resolve({ stdout, stderr });
    });
    if (stdin !== undefined) child.stdin.end(stdin);
  });
}
