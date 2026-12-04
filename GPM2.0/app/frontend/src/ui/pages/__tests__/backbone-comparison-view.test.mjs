import test from "node:test";
import assert from "node:assert/strict";

import { renderBackboneComparison } from "../backbone-comparison-view.js";

const escapeHtml = (value) =>
  String(value ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;");

test("renderBackboneComparison returns empty string for Mode A or missing comparison", () => {
  assert.equal(renderBackboneComparison(null, "en", escapeHtml), "");
  assert.equal(
    renderBackboneComparison(
      { entry: { backbone_mode: "de_novo" }, comparison: { target_records: [], views: [] } },
      "zh",
      escapeHtml,
    ),
    "",
  );
  assert.equal(
    renderBackboneComparison(
      { entry: { backbone_mode: "user_supplied", entry_mode: "B", reference_mode: "external", comparison: { label: "ext" } } },
      "en",
      escapeHtml,
    ),
    "",
  );
});

test("renderBackboneComparison renders normalized chromosome gridlines, + / - classes, and summary stats in Mode B & C", () => {
  const backbone = {
    entry: {
      backbone_mode: "user_supplied",
      entry_mode: "B",
      reference_mode: "external",
      target_order: ["Chr02", "Chr01"],
      donor_datasets: ["hifiasm"],
      comparison: { label: "ExternalRef_v2" },
    },
    comparison: {
      target_records: [
        { id: "RefA", length: 600 },
        { id: "RefB", length: 400 },
      ],
      views: [
        {
          version_id: "baseline",
          status: "measured",
          total_blocks: 7,
          query_records: [
            { id: "Chr02", length: 500 },
            { id: "Chr01", length: 500 },
          ],
          blocks: [
            {
              count: 5,
              representative: {
                query: "Chr02",
                target: "RefA",
                start0: 0,
                end0: 400,
                target_start0: 100,
                target_end0: 500,
                strand: "+",
              },
            },
            {
              count: 2,
              representative: {
                query: "Chr01",
                target: "RefB",
                start0: 100,
                end0: 300,
                target_start0: 50,
                target_end0: 250,
                strand: "-",
              },
            },
          ],
        },
        {
          version_id: "DEGAP",
          status: "no_hits",
          total_blocks: 0,
          query_records: [
            { id: "Chr02", length: 520 },
            { id: "Chr01", length: 500 },
          ],
          blocks: [],
        },
      ],
    },
  };

  const enHtml = renderBackboneComparison(backbone, "en", escapeHtml);
  assert.match(enHtml, /^<details class="backbone-comparison">/);
  assert.match(enHtml, /data-bc-mode="B">Mode B<\/span>/);
  assert.match(enHtml, /Comparison anchor: ExternalRef_v2 · External coordinates are separate from the working axis\./);
  assert.match(enHtml, /class="bc-grid-line is-target" d="M 60\.0000 0 V 100"/);
  assert.match(enHtml, /class="bc-grid-line is-query" d="M 0 50\.0000 H 100"/);
  assert.match(enHtml, /<line class="bc-hit is-plus" x1="10" x2="50" y1="100" y2="60"/);
  assert.match(enHtml, /<line class="bc-hit is-minus" x1="65" x2="85" y1="20" y2="40"/);
  assert.match(enHtml, /class="bc-stat-chip is-bp">2 chr · 1\.0 kb<\/span>/);
  assert.match(enHtml, /class="bc-stat-chip is-plus">\+ 5 collinear<\/span>/);
  assert.match(enHtml, /class="bc-stat-chip is-minus">− 2 inverted<\/span>/);
  assert.match(enHtml, /data-app-tooltip="Chr02 \[0, 400\) → RefA \[100, 500\) \+ · 5 block\(s\)"/);
  assert.match(enHtml, /data-bc-empty="no_hits">No measured hits\.<\/div>/);
  assert.doesNotMatch(enHtml, /\btitle=|<\s*title\b/i);

  const zhHtml = renderBackboneComparison(backbone, "zh", escapeHtml);
  assert.match(zhHtml, /比较基准: ExternalRef_v2 · 外部坐标与工作轴独立。/);
  assert.match(zhHtml, /\+ 5 正向共线/);
  assert.match(zhHtml, /− 2 反向倒位/);
  assert.match(zhHtml, /实测比对无命中。/);
  assert.doesNotMatch(zhHtml, /\btitle=|<\s*title\b/i);
});

test("renderBackboneComparison handles Mode C self_backbone identity_by_construction without synthetic lines", () => {
  const modeC = {
    entry: {
      backbone_mode: "user_supplied",
      entry_mode: "C",
      reference_mode: "self_backbone",
      target_order: ["scaf1"],
      comparison: { label: "Initial user backbone" },
    },
    comparison: {
      target_records: [{ id: "scaf1", length: 2_500_000 }],
      views: [
        {
          version_id: "initial",
          status: "identity_by_construction",
          total_blocks: 0,
          query_records: [{ id: "scaf1", length: 2_500_000 }],
          blocks: [],
        },
        {
          version_id: "baseline",
          status: "identity_by_construction",
          total_blocks: 0,
          query_records: [{ id: "scaf1", length: 2_500_000 }],
          blocks: [],
        },
      ],
    },
  };

  const zh = renderBackboneComparison(modeC, "zh", escapeHtml);
  assert.match(zh, /data-bc-mode="C">Mode C<\/span>/);
  assert.match(zh, /输入骨架（未运行 LGZ 修补）/);
  assert.match(zh, /自身比较，不代表外部验证。/);
  assert.match(zh, /1 chr · 2\.50 Mb/);
  assert.doesNotMatch(zh, /<line\b/);
  assert.doesNotMatch(zh, /\btitle=|<\s*title\b/i);
});
