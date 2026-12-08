import { requestAppPrompt } from "../ui/shell/app-dialog.js";
import { requestServerPathPicker } from "../ui/shell/server-path-picker.js";
import { getLocale, t } from "../ui/i18n/index.js";
import { hpcRpcInvoke, hpcSubscribeEvent, isHpcWebRuntime } from "./hpc-web-client.js";

export { isHpcWebRuntime };

export function isNativeDesktopTauri() {
  return Boolean(window.__TAURI__?.core?.invoke);
}

export function isTauriRuntime() {
  return isNativeDesktopTauri() || isHpcWebRuntime();
}

let pendingBackendCommands = 0;
let installingUpdate = false;
export function getPendingBackendCommands() { return pendingBackendCommands; }

export async function invokeCommand(command, args = {}, stateOrLocale = "zh") {
  if (!isTauriRuntime()) {
    const error = new Error(t(stateOrLocale, "importer.runtime.backendCommandUnavailable", { command }));
    error.code = "RUNTIME_ERROR";
    error.source = "browser-preview";
    error.operation = command;
    throw error;
  }
  const tracked = !command.startsWith("app_update_");
  const installing = command === "app_update_install";
  // The checked project flush happens before this call. Freeze new project
  // commands while the installer is taking over, including delayed autosaves.
  if ((tracked && installingUpdate) || (installing && (installingUpdate || pendingBackendCommands))) {
    throw new Error("update_work_busy");
  }
  if (installing) installingUpdate = true;
  if (tracked) pendingBackendCommands++;
  try {
    if (isNativeDesktopTauri()) {
      return await window.__TAURI__.core.invoke(command, args);
    }
    return await hpcRpcInvoke(command, args);
  }
  finally {
    if (tracked) pendingBackendCommands--;
    if (installing) installingUpdate = false;
  }
}

export async function listenBackendEvent(eventName, handler) {
  if (isNativeDesktopTauri()) {
    const listen = window.__TAURI__?.event?.listen;
    if (typeof listen !== "function") {
      return () => {};
    }
    const unlisten = await listen(eventName, handler);
    return typeof unlisten === "function" ? unlisten : () => {};
  }
  if (isHpcWebRuntime()) {
    return await hpcSubscribeEvent(eventName, handler);
  }
  return () => {};
}

export async function pickZipFilePath(stateOrLocale = "zh") {
  if (isHpcWebRuntime() && !isNativeDesktopTauri()) {
    return await requestServerPathPicker({
      mode: "file",
      extensions: ["zip", "gz", "tgz"],
      locale: getLocale(stateOrLocale),
    });
  }
  if (!isNativeDesktopTauri()) {
    const fallback = await requestAppPrompt(t(stateOrLocale, "importer.runtime.promptZipPath"), "", { locale: getLocale(stateOrLocale) });
    return (fallback || "").trim();
  }
  const selected = await invokeCommand("pick_zip_file_path", {}, stateOrLocale);
  return typeof selected === "string" ? selected : "";
}

export async function pickDirectoryPath(stateOrLocale = "zh") {
  if (isHpcWebRuntime() && !isNativeDesktopTauri()) {
    return await requestServerPathPicker({
      mode: "directory",
      locale: getLocale(stateOrLocale),
    });
  }
  if (!isNativeDesktopTauri()) {
    if ("showDirectoryPicker" in window) {
      try {
        const handle = await window.showDirectoryPicker();
        return handle.name;
      } catch {
        return "";
      }
    }
    const fallback = await requestAppPrompt(t(stateOrLocale, "importer.runtime.promptDirectoryPath"), "", { locale: getLocale(stateOrLocale) });
    return (fallback || "").trim();
  }
  const selected = await invokeCommand("pick_directory_path", {}, stateOrLocale);
  return typeof selected === "string" ? selected : "";
}

export async function pickSaveFilePath({ defaultPath = "", filters = [] } = {}, stateOrLocale = "zh") {
  if (isHpcWebRuntime() && !isNativeDesktopTauri()) {
    return await requestServerPathPicker({
      mode: "save",
      defaultFileName: String(defaultPath || "").trim(),
      locale: getLocale(stateOrLocale),
    });
  }
  if (!isNativeDesktopTauri()) {
    const fallback = await requestAppPrompt(getLocale(stateOrLocale) === "en" ? "Save path" : "保存路径", String(defaultPath || "").trim(), { locale: getLocale(stateOrLocale) });
    return (fallback || "").trim();
  }
  const selected = await invokeCommand("pick_save_file_path", {
    defaultPath,
    filters,
  }, stateOrLocale);
  return typeof selected === "string" ? selected : "";
}
