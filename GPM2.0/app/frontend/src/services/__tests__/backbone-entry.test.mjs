import { test } from "node:test";
import assert from "node:assert/strict";
import { backboneRoles } from "../backbone-entry.js";
import { normalizeGrtProjectView } from "../../ui/pages/assembly/grt-state.js";
import { getAssemblyI18n } from "../../ui/pages/assembly/i18n.js";
import { renderBackboneComparison } from "../../ui/pages/backbone-comparison-view.js";
const backbone = {
  entry: {
    backbone_mode: "user_supplied",
    entry_mode: "C",
    reference_mode: "self_backbone",
    target_order: ["z", "a"],
    comparison: { label: "immutable input" },
  },
  fasta_available: false,
  comparison: {
    target_records: [{ id: "z", length: 10 }],
    views: [
      {
        version_id: "baseline",
        query_records: [{ id: "z", length: 10 }],
        status: "identity_by_construction",
        total_blocks: 0,
        blocks: [],
      },
    ],
  },
};
test("direct baseline keeps catalog roles, target order and Light refusal", () => {
  const view = normalizeGrtProjectView({
    recipe: { schema_version: "6" },
    backbone,
  });
  const r = backboneRoles(view.backbone, "zh");
  assert.equal(r.baseline, "输入骨架（未运行 LGZ 修补）");
  assert.equal(r.working, r.comparison);
  assert.deepEqual(r.targetOrder, ["z", "a"]);
  assert.equal(r.sequenceAvailable, false);
  const labels = getAssemblyI18n({
    locale: "en",
    assembly: { grtProjectView: view },
  });
  assert.equal(labels.subview.window.ref, "Initial backbone");
  assert.match(labels.page.finalPathRestoreGrtBaseline, /LGZ repair not run/);
  assert.equal(
    getAssemblyI18n({ locale: "en" }).subview.window.ref,
    "Reference",
  );
});
test("comparison renders measured reverse blocks, never synthesizes a self diagonal", () => {
  const self = renderBackboneComparison(backbone, "en", String);
  assert.match(self, /not external validation/);
  assert.doesNotMatch(self, /<line/);
  const ext = structuredClone(backbone);
  ext.entry.reference_mode = "external";
  ext.entry.entry_mode = "B";
  const v = ext.comparison.views[0];
  Object.assign(v, {
    status: "measured",
    total_blocks: 3,
    blocks: [
      {
        count: 3,
        representative: {
          query: "z",
          target: "z",
          start0: 2,
          end0: 8,
          target_start0: 1,
          target_end0: 4,
          strand: "-",
        },
      },
    ],
  });
  const html = renderBackboneComparison(ext, "en", String);
  assert.match(html, /External comparison reference/);
  assert.match(html, /x1="10" x2="40"/);
  assert.match(html, /3 block\(s\)/);
});
