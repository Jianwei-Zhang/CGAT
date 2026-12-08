import { listServerFs } from "../../services/hpc-web-client.js";

function escapeHtml(text) {
  return String(text ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;");
}

function formatSize(bytes) {
  if (typeof bytes !== "number" || !Number.isFinite(bytes)) return "";
  if (bytes < 1024) return `${bytes} B`;
  const units = ["KB", "MB", "GB", "TB"];
  let val = bytes / 1024;
  let idx = 0;
  while (val >= 1024 && idx < units.length - 1) {
    val /= 1024;
    idx += 1;
  }
  return `${val.toFixed(val >= 100 ? 0 : 1)} ${units[idx]}`;
}

/**
 * Opens a server-side filesystem browser dialog in HPC Web mode.
 * @param {{
 *   mode?: "file" | "directory" | "save" | "workspace",
 *   title?: string,
 *   initialPath?: string,
 *   defaultFileName?: string,
 *   extensions?: string[],
 *   locale?: string,
 * }} options
 * @returns {Promise<string>}
 */
export function requestServerPathPicker(options = {}) {
  const doc = globalThis.document;
  if (!doc?.body) return Promise.resolve("");

  const mode = options.mode || "file";
  const locale = options.locale === "en" ? "en" : "zh";
  const isEn = locale === "en";
  const dialog = doc.createElement("dialog");
  dialog.className = "app-dialog server-path-dialog";

  const titleText =
    options.title
    || (mode === "directory" || mode === "workspace"
      ? (isEn ? "Select Server Directory" : "选择服务器目录")
      : mode === "save"
        ? (isEn ? "Save to Server Path" : "保存到服务器路径")
        : (isEn ? "Select Server File" : "选择服务器文件"));

  dialog.innerHTML = `
    <div class="spp-shell">
      <div class="spp-header">
        <div>
          <h3 class="spp-title">${escapeHtml(titleText)}</h3>
          <p class="spp-subtitle">${isEn ? "Browse files directly on the HPC server — no upload or download needed." : "直接浏览集群服务器文件系统，无需上传或下载大文件。"}</p>
        </div>
        <button type="button" class="button ghost spp-close" data-spp-cancel>&times;</button>
      </div>
      <div class="spp-toolbar">
        <button type="button" class="button ghost" data-spp-up>${isEn ? "Up" : "上一级"}</button>
        <input type="text" class="spp-path-input" data-spp-path placeholder="/path/on/server" autocomplete="off" />
        <button type="button" class="button ghost" data-spp-go>${isEn ? "Go" : "前往"}</button>
        <input type="text" class="spp-filter-input" data-spp-filter placeholder="${isEn ? "Filter..." : "筛选文件名..."}" autocomplete="off" />
        <label class="spp-hidden-toggle"><input type="checkbox" data-spp-hidden /> ${isEn ? "Hidden" : "隐藏文件"}</label>
      </div>
      <div class="spp-body">
        <aside class="spp-bookmarks" data-spp-bookmarks></aside>
        <section class="spp-main">
          <div class="spp-hint" data-spp-hint hidden></div>
          <div class="spp-error" data-spp-error hidden></div>
          <div class="spp-list" data-spp-list></div>
        </section>
      </div>
      ${mode === "save" ? `
        <div class="spp-save-row">
          <label>${isEn ? "File name:" : "文件名："}</label>
          <input type="text" class="spp-save-input" data-spp-save-name value="${escapeHtml(options.defaultFileName || "")}" autocomplete="off" />
        </div>
      ` : ""}
      <div class="spp-footer">
        <div class="spp-selected-preview" data-spp-selected></div>
        <div class="spp-actions">
          <button type="button" class="button ghost" data-spp-cancel>${isEn ? "Cancel" : "取消"}</button>
          <button type="button" class="button primary" data-spp-confirm>${isEn ? "Select" : "确定选择"}</button>
        </div>
      </div>
    </div>
  `;

  doc.body.append(dialog);

  let currentPath = options.initialPath || "";
  let parentPath = null;
  let selectedPath = "";
  let currentEntries = [];
  let showHidden = false;
  let filterText = "";

  const pathInput = dialog.querySelector("[data-spp-path]");
  const filterInput = dialog.querySelector("[data-spp-filter]");
  const hiddenInput = dialog.querySelector("[data-spp-hidden]");
  const bookmarksEl = dialog.querySelector("[data-spp-bookmarks]");
  const hintEl = dialog.querySelector("[data-spp-hint]");
  const errorEl = dialog.querySelector("[data-spp-error]");
  const listEl = dialog.querySelector("[data-spp-list]");
  const selectedEl = dialog.querySelector("[data-spp-selected]");
  const saveNameInput = dialog.querySelector("[data-spp-save-name]");
  const confirmBtn = dialog.querySelector("[data-spp-confirm]");
  const upBtn = dialog.querySelector("[data-spp-up]");

  function effectiveSelection() {
    if (mode === "save") {
      const name = String(saveNameInput?.value || "").trim();
      if (!name) return "";
      if (name.startsWith("/")) return name;
      return currentPath ? `${currentPath.replace(/\/+$/, "")}/${name}` : name;
    }
    if (mode === "directory" || mode === "workspace") {
      return selectedPath || currentPath;
    }
    // In file mode, only allow confirming an actual file (not a highlighted directory).
    const found = currentEntries.find((entry) => entry.path === selectedPath);
    if (found?.isDir) return "";
    return selectedPath;
  }

  function updateFooter() {
    const chosen = effectiveSelection();
    selectedEl.textContent = chosen || (isEn ? "Nothing selected" : "尚未选择");
    confirmBtn.disabled = !chosen;
  }

  function syncSelectedRowClasses() {
    for (const el of listEl.querySelectorAll("[data-spp-row]")) {
      el.classList.toggle("is-selected", el.dataset.sppRow === selectedPath);
    }
  }

  function renderEntries() {
    if (!currentEntries.length) {
      listEl.innerHTML = `<div class="spp-empty">${isEn ? "No matching entries in this directory." : "当前目录没有匹配项。"}</div>`;
      return;
    }
    listEl.innerHTML = currentEntries
      .map((entry) => {
        const isSelected = entry.path === selectedPath;
        const icon = entry.isDir ? "📁" : "📄";
        const badges = (entry.badges || [])
          .map((b) => `<span class="spp-badge spp-badge-${escapeHtml(entry.kind)}">${escapeHtml(b)}</span>`)
          .join("");
        const rightMeta = entry.isDir
          ? `<button type="button" class="spp-enter-btn" data-spp-enter="${escapeHtml(entry.path)}">${isEn ? "Open" : "进入"} →</button>`
          : `<span class="spp-row-size">${escapeHtml(formatSize(entry.sizeBytes))}</span>`;
        return `
          <div class="spp-row ${isSelected ? "is-selected" : ""}" data-spp-row="${escapeHtml(entry.path)}" data-spp-isdir="${entry.isDir ? "1" : "0"}">
            <span class="spp-row-name">${icon} <span>${escapeHtml(entry.name)}</span> ${badges}</span>
            ${rightMeta}
          </div>
        `;
      })
      .join("");
  }

  async function loadDir(targetPath) {
    errorEl.hidden = true;
    listEl.innerHTML = `<div class="spp-empty">${isEn ? "Loading..." : "正在读取服务器目录..."}</div>`;
    try {
      const res = await listServerFs({
        path: targetPath || null,
        showHidden,
        mode: mode === "directory" || mode === "workspace" ? "directory" : "file",
        extensions: options.extensions || null,
        filter: filterText || null,
      });
      currentPath = res.currentPath || "";
      parentPath = res.parentPath || null;
      currentEntries = res.entries || [];
      pathInput.value = currentPath;
      upBtn.disabled = !parentPath;
      if (mode === "directory" || mode === "workspace") {
        selectedPath = currentPath;
      } else {
        selectedPath = "";
      }

      bookmarksEl.innerHTML = `
        <div class="spp-bookmarks-title">${isEn ? "Quick Locations" : "快捷位置"}</div>
        ${(res.bookmarks || [])
          .map(
            (b) => `<button type="button" class="spp-bookmark" data-spp-bm="${escapeHtml(b.path)}" title="${escapeHtml(b.path)}">${escapeHtml(b.label)}</button>`,
          )
          .join("")}
      `;

      const hint = res.currentWorkspaceHint;
      if (hint && hint.kind && hint.kind !== "plain_directory") {
        hintEl.hidden = false;
        const suggested = hint.suggestedOpenPath || "";
        hintEl.innerHTML = `
          <div class="spp-hint-text">
            <strong>${escapeHtml(hint.summary)}</strong>
            ${suggested ? `<div class="spp-hint-path">${escapeHtml(suggested)}</div>` : ""}
          </div>
          ${suggested && mode !== "save" ? `<button type="button" class="button primary spp-use-suggested" data-spp-suggested="${escapeHtml(suggested)}">${isEn ? "Use Suggested" : "选用推荐路径"}</button>` : ""}
        `;
      } else {
        hintEl.hidden = true;
        hintEl.innerHTML = "";
      }

      renderEntries();
      updateFooter();
    } catch (err) {
      errorEl.hidden = false;
      errorEl.textContent = err?.message || String(err);
      listEl.innerHTML = "";
      updateFooter();
    }
  }

  return new Promise((resolve) => {
    let settled = false;
    const finish = (val) => {
      if (settled) return;
      settled = true;
      if (dialog.open) dialog.close();
      dialog.remove();
      resolve(val);
    };

    dialog.addEventListener("cancel", (e) => {
      e.preventDefault();
      finish("");
    });
    dialog.addEventListener("click", (e) => {
      if (e.target.closest("[data-spp-cancel]")) {
        finish("");
        return;
      }
      if (e.target.closest("[data-spp-confirm]")) {
        finish(effectiveSelection());
        return;
      }
      if (e.target.closest("[data-spp-up]") && parentPath) {
        void loadDir(parentPath);
        return;
      }
      if (e.target.closest("[data-spp-go]")) {
        void loadDir(pathInput.value.trim());
        return;
      }
      const bm = e.target.closest("[data-spp-bm]");
      if (bm) {
        void loadDir(bm.dataset.sppBm);
        return;
      }
      const sug = e.target.closest("[data-spp-suggested]");
      if (sug) {
        finish(sug.dataset.sppSuggested);
        return;
      }
      const enterBtn = e.target.closest("[data-spp-enter]");
      if (enterBtn) {
        e.stopPropagation();
        void loadDir(enterBtn.dataset.sppEnter);
        return;
      }
      const row = e.target.closest("[data-spp-row]");
      if (row) {
        const rowPath = row.dataset.sppRow;
        const isDir = row.dataset.sppIsdir === "1";
        if (mode === "save" && !isDir && saveNameInput) {
          const parts = rowPath.split("/");
          saveNameInput.value = parts[parts.length - 1] || "";
        } else {
          selectedPath = rowPath;
        }
        // Toggle class in-place instead of rebuilding innerHTML so native dblclick fires reliably.
        syncSelectedRowClasses();
        updateFooter();
      }
    });

    dialog.addEventListener("dblclick", (e) => {
      const row = e.target.closest("[data-spp-row]");
      if (!row) return;
      e.preventDefault();
      const rowPath = row.dataset.sppRow;
      const isDir = row.dataset.sppIsdir === "1";
      if (isDir) {
        void loadDir(rowPath);
      } else if (mode === "file") {
        finish(rowPath);
      } else if (mode === "save" && saveNameInput) {
        const parts = rowPath.split("/");
        saveNameInput.value = parts[parts.length - 1] || "";
        finish(effectiveSelection());
      }
    });

    pathInput.addEventListener("keydown", (e) => {
      if (e.key === "Enter") {
        e.preventDefault();
        void loadDir(pathInput.value.trim());
      }
    });
    filterInput.addEventListener("input", () => {
      filterText = filterInput.value.trim();
      void loadDir(currentPath);
    });
    hiddenInput.addEventListener("change", () => {
      showHidden = hiddenInput.checked;
      void loadDir(currentPath);
    });
    saveNameInput?.addEventListener("input", updateFooter);

    if (typeof dialog.showModal === "function") dialog.showModal();
    else dialog.setAttribute("open", "");
    void loadDir(currentPath);
  });
}
