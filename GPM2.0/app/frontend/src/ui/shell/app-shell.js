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

export function renderAppBrandLogo() {
  return `<svg class="app-brand-logo" viewBox="176 152 708 708" width="28" height="28" role="img" aria-label="GPM 2.0" focusable="false"><g transform="translate(192 192) scale(80)"><path class="app-brand-logo-primary" d="M4 0 5 1 4 2 3 1Z"/><path class="app-brand-logo-accent" d="M0 2h2l1 1 1-1 1 1 1-1h2L5 5 4 4 3 5Z"/><path class="app-brand-logo-primary" d="M3 5 4 6 3 7 2 6Z"/><path class="app-brand-logo-primary" d="M5 5 6 6 5 7 4 6Z"/><path class="app-brand-logo-primary" d="M3 7 4 8H2Z"/><path class="app-brand-logo-primary" d="M5 7 6 8H4Z"/></g><g><circle class="app-brand-logo-badge" cx="790.0" cy="246.0" r="80"/><g transform="translate(752.033898 294.000000) scale(0.135593220 -0.135593220)"><path class="app-brand-logo-badge-ink" d="M236 121H507Q512 121 515.5 117.5Q519 114 519 109V12Q519 7 515.5 3.5Q512 0 507 0H57Q52 0 48.5 3.5Q45 7 45 12V104Q45 113 51 119Q100 167 151.0 223.5Q202 280 215 294Q243 327 272 357Q363 458 363 507Q363 542 338.0 564.5Q313 587 273 587Q233 587 208.0 564.5Q183 542 183 505V480Q183 475 179.5 471.5Q176 468 171 468H53Q48 468 44.5 471.5Q41 475 41 480V527Q44 581 75.0 622.5Q106 664 157.5 686.0Q209 708 273 708Q344 708 396.5 681.5Q449 655 477.5 610.0Q506 565 506 510Q506 468 485.0 424.0Q464 380 422 329Q391 290 355.0 252.0Q319 214 248 142L233 127Q231 125 232.0 123.0Q233 121 236 121Z"/></g></g></svg>`;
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
        <span class="app-brand"${dragAttr}>${renderAppBrandLogo()}</span>
        <nav class="route-nav">
          <span class="route-nav-indicator" data-route-nav-indicator aria-hidden="true"></span>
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
