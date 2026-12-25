import { renderAssemblyNavigation } from "./assembly-navigation.js";
import { getMessages } from "../i18n/index.js";
import { getAppliedAppTheme, getAppSettings, resolveAppTheme, setAppSettings, subscribeAppTheme } from "../../services/app-settings.js";
import { projectIcon } from "../pages/project-icons.js";
import { requestAppNotice } from "./app-dialog.js";
import { getWindowChromeMode, renderWindowChromeControls, renderWindowResizeHandles } from "./app-window-chrome.js";

function isDarkTheme() {
  return (getAppliedAppTheme() || resolveAppTheme(getAppSettings().theme,
    globalThis.matchMedia?.("(prefers-color-scheme: dark)")?.matches)) === "dark";
}

function isMacPlatform() {
  const platform = String(globalThis.navigator?.platform || globalThis.navigator?.userAgent || "");
  return /mac/i.test(platform);
}

export function settingsShortcutLabel() {
  return isMacPlatform() ? "⌘," : "Ctrl+,";
}

function themeToggleLabel(labels, dark) {
  return dark ? labels.switchToLight : labels.switchToDark;
}

const themeBindings = new WeakMap();
export function bindAppThemeToggle(root, { getLocale }) {
  themeBindings.get(root)?.();
  const button = root.querySelector("[data-app-theme-toggle]");
  if (!button) return;
  const sync = () => {
    const dark = isDarkTheme(), label = themeToggleLabel(getMessages(getLocale(), "shell"), dark);
    button.setAttribute("data-app-tooltip", label);
    button.setAttribute("aria-label", label);
    button.setAttribute("aria-pressed", String(dark));
    button.innerHTML = projectIcon(dark ? "sun" : "moon");
  };
  const toggle = () => {
    try {
      setAppSettings({ ...getAppSettings(), theme: isDarkTheme() ? "light" : "dark" });
      sync();
    } catch {
      void requestAppNotice(getMessages(getLocale(), "shell").themeSaveFailed, { locale: getLocale() });
    }
  };
  button.addEventListener("click", toggle);
  const unsubscribe = subscribeAppTheme(sync);
  themeBindings.set(root, () => {
    unsubscribe();
    button.removeEventListener("click", toggle);
  });
  sync();
}

const updateDotBindings = new WeakMap();
export function bindAppShellUpdateIndicator(root, updater) {
  updateDotBindings.get(root)?.();
  const dot = root.querySelector("[data-shell-update-dot]");
  if (!dot || !updater) return;
  const sync = () => {
    const state = updater.getState?.();
    dot.hidden = !(state?.version && !["checking", "installing"].includes(state.phase));
  };
  const unsubscribe = updater.subscribe?.(sync);
  updateDotBindings.set(root, () => unsubscribe?.());
  sync();
}

export function renderAppShell(state) {
  const locale = state.locale === "en" ? "en" : "zh";
  const labels = getMessages(locale, "shell");
  const dark = isDarkTheme(), themeLabel = themeToggleLabel(labels, dark);
  const settingsTooltip = labels.settingsShortcut.replace("{shortcut}", settingsShortcutLabel());
  const chromeMode = getWindowChromeMode();
  const shellChromeAttrs = chromeMode === "custom"
    ? ' data-window-chrome-mode="custom" data-window-maximized="false"'
    : chromeMode === "macos-overlay"
      ? ' data-window-chrome-mode="macos-overlay"'
      : "";
  const navChromeAttrs = chromeMode !== "none"
    ? ` data-window-chrome-mode="${chromeMode}" data-tauri-drag-region`
    : "";

  const dragAttr = chromeMode !== "none" ? " data-tauri-drag-region" : "";

  return `
    <div class="desktop-shell"${shellChromeAttrs}>
      <nav class="panel app-nav"${navChromeAttrs}>
        <span class="app-brand"${dragAttr}><img class="app-brand-logo" src="/gpm-logo.svg" alt="GPM 2.0" width="24" height="24" draggable="false" /></span>
        <nav class="route-nav">
          <button class="route-button" data-route="importer">${labels.workspaceRoute}</button>
          <button class="route-button" data-route="assembly">${labels.assembly}</button>
        </nav>
        ${renderAssemblyNavigation(state)}
        <div class="nav-session-controls">
          <button type="button" class="button app-shell-icon-button app-theme-toggle" data-app-theme-toggle data-app-tooltip="${themeLabel}" aria-label="${themeLabel}" aria-pressed="${dark}">${projectIcon(dark ? "sun" : "moon")}</button>
          <button type="button" class="button app-shell-icon-button app-settings-button" data-app-settings data-app-tooltip="${settingsTooltip}" aria-label="${labels.settings}" aria-haspopup="dialog">${projectIcon("settings")}<span class="app-settings-update-dot" data-shell-update-dot hidden aria-hidden="true"></span></button>${renderWindowChromeControls(labels, chromeMode)}
        </div>
      </nav>
      <main class="main-stage">
        <section class="panel stage-panel">
          <div id="route-host"></div>
        </section>
      </main>${renderWindowResizeHandles(chromeMode)}
    </div>
  `;
}
