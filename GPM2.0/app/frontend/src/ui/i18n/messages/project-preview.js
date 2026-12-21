export const zh = {
  title: "预览", sectionTitle: "假分子预览", subtitle: "Final Path 来源总览 · 点击染色体进入装配", legend: "查看图例说明",
  loading: "正在加载假分子预览…", retry: "重试", refresh: "刷新", exportImage: "假分子预览图", exportFailed: "预览图导出失败：{message}", exportTooLarge: "预览图过大，无法安全导出完整 PNG；请改用 SVG 或 PDF。", exportExtensionMismatch: "文件扩展名与所选格式不符，请使用 .{ext}。", empty: "暂无染色体",
  noProject: "请先打开组装", open: "进入装配", reference: "参考", unknown: "其他来源",
  compositionAxis: "来源组合", referenceAxis: "参考位置", positionAxis: "位置", pathAxis: "拼接位置", noContigs: "无 Contig",
  noPath: "暂无 Final Path", unpositioned: "未定位", unresolved: "部分片段来源暂无法定位",
  hint: "每个数据集使用自身配色；上方完整来源 Contig 内的已采用区间以边框标记。以卡片内 Final Path 的显示位置为准对齐采用区间，保留完整来源与未采用部分；示意宽度不代表真实长度比例，短片段与 Gap 保证可见。鼠标悬停卡片时显示采用区间高亮，真实长度见提示。",
  length: "长度", referenceHint: "参考染色体", used: "采用区间", source: "来源", gap: "Gap", fragments: "片段",
  telomereMark: "Tel 标记", centromereMark: "着丝粒候选区域",
  filterPlaceholder: "筛选染色体…", gapsOnly: "仅含 Gap", expandAll: "全部展开", collapseAll: "全部收起", noMatches: "没有匹配的染色体", clearFilter: "清除筛选",
};
export const en = {
  title: "Preview", sectionTitle: "Pseudomolecule Preview", subtitle: "Final Path sources · Click a chromosome to open Assembly", legend: "Show Legend",
  loading: "Loading pseudomolecule previews…", retry: "Retry", refresh: "Refresh", exportImage: "Pseudomolecule Preview", exportFailed: "Preview image export failed: {message}", exportTooLarge: "The complete preview is too large to safely export as one PNG. Choose SVG or PDF instead.", exportExtensionMismatch: "The file extension must match the selected format (.{ext}).", empty: "No chromosomes",
  noProject: "Open an assembly first", open: "Open Assembly", reference: "Reference", unknown: "Other sources",
  compositionAxis: "Source composition", referenceAxis: "Reference placement overview", positionAxis: "Placement overview", pathAxis: "Assembly coordinates", noContigs: "No contigs",
  noPath: "No Final Path", unpositioned: "Unpositioned", unresolved: "Some fragment sources cannot be located",
  hint: "Each dataset keeps its own color. Complete source contigs include unused context; outlined intervals identify adopted sources. Adopted intervals align to the displayed Final Path, not a strict length scale. Complete source context is preserved and short fragments and gaps remain visible. Hover over a card to highlight adopted intervals; tooltips retain true lengths.",
  length: "Length", referenceHint: "Reference chromosome", used: "Used interval", source: "Source", gap: "Gap", fragments: "fragments",
  telomereMark: "Telomere Marker", centromereMark: "Centromere Candidate Region",
  filterPlaceholder: "Filter chromosomes…", gapsOnly: "With gaps", expandAll: "Expand all", collapseAll: "Collapse all", noMatches: "No matching chromosomes", clearFilter: "Clear filter",
};
