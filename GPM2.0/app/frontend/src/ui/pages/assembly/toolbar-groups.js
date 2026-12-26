// Presentation-only groups; parameter fields retain their existing owners and IDs.
const COPY = {
  zh: {
    finalPathDisplay: ["显示", "选择 Final Path 中显示的端粒和着丝粒标记"],
    finalPathFilter: ["筛选", "按比对长度和一致性筛选 Final Path 的参考共线带"],
    finalPathEdit: ["编辑", "撤销、重做、重置或恢复预计算 Final Path"],
    display: ["显示", "选择主视图中显示的结果和标记"],
    localDisplay: ["显示", "选择局部视图中显示的预计算结果图层"],
    filter: ["筛选", "按 Contig 长度、比对长度和一致性筛选显示内容"],
    localFilter: ["筛选", "按比对长度和一致性筛选局部视图的显示内容"],
    edit: ["编辑", "创建分相轨道，以及撤销、重做或重置当前视图的操作"],
    localEdit: ["编辑", "撤销、重做或重置当前局部视图的操作"],
  },
  en: {
    finalPathDisplay: ["Display", "Choose centromere and telomere markers shown in Final Path"],
    finalPathFilter: ["Filter", "Filter Final Path reference synteny ribbons by alignment length and identity"],
    finalPathEdit: ["Edit", "Undo, redo, reset, or restore the precomputed Final Path"],
    display: ["Display", "Choose the result layers and markers shown in Main View"],
    localDisplay: ["Display", "Choose the precomputed result layers shown in this Local View"],
    filter: ["Filter", "Filter displayed content by contig length, alignment length and identity"],
    localFilter: ["Filter", "Filter Local View alignments by length and identity"],
    edit: ["Edit", "Create phased tracks, or undo, redo and reset operations in this view"],
    localEdit: ["Edit", "Undo, redo and reset operations in this Local View"],
  },
};
const escape = value => String(value).replaceAll("&", "&amp;").replaceAll('"', "&quot;").replaceAll("<", "&lt;").replaceAll(">", "&gt;");

// Associate only the caption with the numeric input; menu and settings buttons
// are independent actions, not additional controls inside an implicit label.
export function renderFilterField(id, label, hint, control) {
  return `<div class="assembly-track-inline-field"><label for="${escape(id)}" data-app-tooltip="${escape(hint)}">${escape(label)}</label>${control}</div>`;
}

export function renderToolbarGroup(kind, content, i18n, { local = false, scope } = {}) {
  const fields = (Array.isArray(content) ? content : [content]).map(field => field.trim()).filter(Boolean);
  if (!fields.length) return "";
  const locale = /[\u4e00-\u9fff]/.test(i18n.trackControls?.identityPct || i18n.page?.finalPathGraph) ? "zh" : "en";
  const prefix = scope === "finalPath" ? scope : local ? "local" : "";
  const key = prefix ? `${prefix}${kind[0].toUpperCase()}${kind.slice(1)}` : kind;
  const [label, hint] = COPY[locale][key];
  const caption = `<span class="assembly-toolbar-group-label" tabindex="0" data-app-tooltip="${escape(hint)}" aria-description="${escape(hint)}">${label}</span>`;
  // Keep the caption with its first field, not with the entire group.
  const first = `<div class="assembly-toolbar-group-start">${caption}${fields[0]}</div>`;
  return `<div class="assembly-toolbar-group" data-toolbar-group="${kind}" role="group" aria-label="${label}"><div class="assembly-toolbar-group-content" data-toolbar-group-content>${[first, ...fields.slice(1)].join(" ")}</div></div>`;
}
