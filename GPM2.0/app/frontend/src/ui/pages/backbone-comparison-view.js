import { backboneRoles } from "../../services/backbone-entry.js";

// Axes are cumulative base pairs in the order delivered by the Server, not a
// join on chromosome names. Each line represents one actual block in a bin.
function axis(records) {
  let total = 0;
  const offsets = new Map();
  for (const r of records) {
    offsets.set(r.id, total);
    total += r.length;
  }
  return (id, bp) => (offsets.get(id) + bp) / total;
}
export function renderBackboneComparison(backbone, locale, escape) {
  const roles = backboneRoles(backbone, locale);
  if (!roles.user || !backbone.comparison) return "";
  const en = locale === "en",
    index = backbone.comparison,
    x = axis(index.target_records);
  const views = index.views
    .map((v) => {
      const y = axis(v.query_records),
        label =
          v.version_id === "initial"
            ? roles.working
            : v.version_id === "baseline"
              ? roles.baseline
              : v.version_id;
      const lines = v.blocks
        .map((bin) => {
          const r = bin.representative,
            plus = r.strand === "+";
          const title = `${r.query} [${r.start0}, ${r.end0}) → ${r.target} [${r.target_start0}, ${r.target_end0}) ${r.strand} · ${bin.count} ${en ? "block(s)" : "个比对块"}`;
          return `<line x1="${100 * x(r.target, r.target_start0)}" x2="${100 * x(r.target, r.target_end0)}" y1="${100 * (1 - y(r.query, plus ? r.start0 : r.end0))}" y2="${100 * (1 - y(r.query, plus ? r.end0 : r.start0))}" stroke="currentColor" vector-effect="non-scaling-stroke" data-app-tooltip="${escape(title)}" aria-label="${escape(title)}" />`;
        })
        .join("");
      const status =
        v.status === "identity_by_construction"
          ? en
            ? "Identical by construction; not a measured alignment."
            : "序列按构建一致，并非实测比对。"
          : v.status === "no_hits"
            ? en
              ? "No measured hits."
              : "实测比对无命中。"
            : `${v.total_blocks} ${en ? "alignment blocks" : "个比对块"}`;
      return `<figure><figcaption>Y: ${escape(label)} · X: ${escape(roles.comparison)} · ${escape(status)}</figcaption>${lines ? `<svg viewBox="0 0 100 100" width="220" height="160" role="img" aria-label="${escape(label)} × ${escape(roles.comparison)}">${lines}</svg>` : ""}</figure>`;
    })
    .join("");
  return `<details class="backbone-comparison"><summary>${escape(roles.working)} · ${escape(roles.baseline)} · ${escape(roles.comparison)}</summary><p>${en ? "Comparison anchor" : "比较基准"}: ${escape(backbone.entry.comparison.label)} · ${roles.self ? (en ? "Self comparison, not external validation." : "自身比较，不代表外部验证。") : en ? "External coordinates are separate from the working axis." : "外部坐标与工作轴独立。"}</p>${views}</details>`;
}
