import { backboneRoles } from "../../services/backbone-entry.js";

// Axes are cumulative base pairs in the order delivered by the Server, not a
// join on chromosome names. Each line represents one actual block in a bin.
function axisGeometry(records = []) {
  let total = 0;
  const offsets = new Map();
  const rawBoundaries = [];
  for (const r of records) {
    if (total > 0) rawBoundaries.push(total);
    offsets.set(r.id, total);
    total += r.length;
  }
  const denom = total > 0 ? total : 1;
  return {
    total,
    count: records.length,
    at: (id, bp) => ((offsets.get(id) ?? 0) + bp) / denom,
    boundaries: total > 0 ? rawBoundaries.map((pos) => (100 * pos) / denom) : [],
  };
}

function formatCompactBp(bp) {
  const n = Number(bp) || 0;
  if (n >= 1_000_000_000) return `${(n / 1_000_000_000).toFixed(2)} Gb`;
  if (n >= 1_000_000) return `${(n / 1_000_000).toFixed(2)} Mb`;
  if (n >= 1_000) return `${(n / 1_000).toFixed(1)} kb`;
  return `${n} bp`;
}

export function renderBackboneComparison(backbone, locale, escape) {
  const roles = backboneRoles(backbone, locale);
  if (!roles.user || !backbone.comparison) return "";
  const en = locale === "en",
    index = backbone.comparison,
    targetAxis = axisGeometry(index.target_records || []);
  const views = (index.views || [])
    .map((v) => {
      const queryAxis = axisGeometry(v.query_records || []),
        label =
          v.version_id === "initial"
            ? roles.working
            : v.version_id === "baseline"
              ? roles.baseline
              : v.version_id;
      let plusBlocks = 0;
      let minusBlocks = 0;
      const lines = (v.blocks || [])
        .map((bin) => {
          const r = bin.representative,
            plus = r.strand === "+";
          const count = Number(bin.count) || 1;
          if (plus) plusBlocks += count;
          else minusBlocks += count;
          const tip = `${r.query} [${r.start0}, ${r.end0}) → ${r.target} [${r.target_start0}, ${r.target_end0}) ${r.strand} · ${bin.count} ${en ? "block(s)" : "个比对块"}`;
          const cls = plus ? "bc-hit is-plus" : "bc-hit is-minus";
          const stroke = plus ? "var(--theme-blue-ink, #1d3557)" : "var(--theme-red-ink, #b91c1c)";
          const fmtCoord = (val) => Number((100 * val).toFixed(4));
          return `<line class="${cls}" x1="${fmtCoord(targetAxis.at(r.target, r.target_start0))}" x2="${fmtCoord(targetAxis.at(r.target, r.target_end0))}" y1="${fmtCoord(1 - queryAxis.at(r.query, plus ? r.start0 : r.end0))}" y2="${fmtCoord(1 - queryAxis.at(r.query, plus ? r.end0 : r.start0))}" stroke="${stroke}" stroke-width="1.75" stroke-linecap="round" vector-effect="non-scaling-stroke" data-app-tooltip="${escape(tip)}" aria-label="${escape(tip)}" />`;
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

      const statsBadges = [
        `<span class="bc-stat-chip is-bp">${queryAxis.count} chr · ${escape(formatCompactBp(queryAxis.total))}</span>`,
      ];
      if (lines) {
        statsBadges.push(
          `<span class="bc-stat-chip is-plus">+ ${plusBlocks} ${en ? "collinear" : "正向共线"}</span>`,
          `<span class="bc-stat-chip is-minus">− ${minusBlocks} ${en ? "inverted" : "反向倒位"}</span>`,
        );
      }
      const gridPaths = lines
        ? [
            ...targetAxis.boundaries.slice(0, 80).map(
              (bx) => `<path class="bc-grid-line is-target" d="M ${bx.toFixed(4)} 0 V 100" fill="none" stroke="var(--border-subtle, #cbd5e1)" stroke-width="0.8" stroke-dasharray="2.5 2.5" vector-effect="non-scaling-stroke" />`,
            ),
            ...queryAxis.boundaries.slice(0, 80).map(
              (qy) => `<path class="bc-grid-line is-query" d="M 0 ${(100 - qy).toFixed(4)} H 100" fill="none" stroke="var(--border-subtle, #cbd5e1)" stroke-width="0.8" stroke-dasharray="2.5 2.5" vector-effect="non-scaling-stroke" />`,
            ),
          ].join("")
        : "";
      const plotHtml = lines
        ? `<svg class="backbone-comparison-svg" viewBox="0 0 100 100" width="260" height="180" role="img" aria-label="${escape(label)} × ${escape(roles.comparison)}"><rect class="bc-plot-frame" x="0" y="0" width="100" height="100" fill="var(--surface-panel, transparent)" stroke="var(--border-default, #94a3b8)" stroke-width="1" vector-effect="non-scaling-stroke" />${gridPaths}${lines}</svg>`
        : `<div class="backbone-comparison-empty" data-bc-empty="${escape(v.status || "empty")}">${escape(status)}</div>`;
      return `<figure class="backbone-comparison-card" data-bc-version="${escape(v.version_id)}" data-bc-status="${escape(v.status || "")}"><div class="backbone-comparison-head"><strong class="backbone-comparison-version">${escape(label)}</strong><div class="backbone-comparison-stats">${statsBadges.join("")}</div></div><figcaption>Y: ${escape(label)} · X: ${escape(roles.comparison)} · ${escape(status)}</figcaption>${plotHtml}</figure>`;
    })
    .join("");
  const modePill = `<span class="backbone-comparison-mode" data-bc-mode="${escape(roles.modeCode)}">Mode ${escape(roles.modeCode)}</span>`;
  return `<details class="backbone-comparison"><summary>${modePill} ${escape(roles.working)} · ${escape(roles.baseline)} · ${escape(roles.comparison)}</summary><p>${en ? "Comparison anchor" : "比较基准"}: ${escape(backbone.entry.comparison.label)} · ${roles.self ? (en ? "Self comparison, not external validation." : "自身比较，不代表外部验证。") : en ? "External coordinates are separate from the working axis." : "外部坐标与工作轴独立。"}</p><div class="backbone-comparison-grid">${views}</div></details>`;
}
