import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { DEFAULT_APP_SETTINGS, setAppSettings } from "../../../services/app-settings.js";
import { renderProjectCatalog, projectCatalogKey } from "../project-catalog-view.js";

test("catalog badges carry role identity, not an index-dependent dataset color in default role mode", () => {
  setAppSettings({ ...DEFAULT_APP_SETTINGS, denovoColorMode: "role" }, { persist: false });
  const state = {locale:"zh", session:{workspacePath:"/ws", projectId:1}, importer:{},
    initializer:{existingProjects:[{projectId:1, primaryDatasetId:1, supportDatasetIds:[2,3,4]}],datasets:[]}};
  state.initializer.projectCatalog = {key:projectCatalogKey(state),data:{
    references:[{objectType:"reference", objectId:1, role:"reference", displayName:"Ref"}],
    datasets:["primary","support","support","support"].map((role,i)=>({objectType:"dataset", objectId:i+1, role, displayName:`ds${i+1}`}))}};
  const output = renderProjectCatalog(state);
  assert.equal((output.match(/data-dataset-role="support"/g) || []).length, 3);
  assert.match(output, /data-dataset-role="primary"/);
  assert.match(output, /data-dataset-role="reference"/);
  assert.doesNotMatch(output, /data-ctg-ds-slot=/);
  const css = readFileSync(new URL("../../../styles/importer.css", import.meta.url), "utf8");
  for (const [role, palette] of [["reference","ref"],["primary","primary"],["support","companion"]]) {
    assert.match(css, new RegExp(`\\.project-dataset-role\\[data-dataset-role="${role}"\\]\\s*\\{[^}]*background: var\\(--ctg-${palette}-fill\\);[^}]*color: var\\(--ctg-${palette}-text\\)`));
  }
  assert.match(
    css,
    /\.project-dataset-role\[data-ctg-ds-slot\]:not\(\[data-dataset-role="reference"\]\)\s*\{[^}]*background: var\(--ctg-slot-fill\);[^}]*border-color: var\(--ctg-slot-stroke\);[^}]*color: var\(--ctg-slot-text\)/,
  );
});

test("catalog badges align each de novo dataset to its canonical slot color in perDataset mode", () => {
  try {
    setAppSettings({ ...DEFAULT_APP_SETTINGS, denovoColorMode: "perDataset" }, { persist: false });
    const state = {
      locale: "zh",
      session: { workspacePath: "/ws", projectId: 1 },
      importer: {},
      initializer: {
        existingProjects: [{ projectId: 1, primaryDatasetId: 10, supportDatasetIds: [40, 20, 30] }],
        datasets: [
          { datasetId: 10, name: "Hifiasm_P" },
          { datasetId: 20, name: "Flye_A1" },
          { datasetId: 30, name: "Verkko_A2" },
          { datasetId: 40, name: "Canu_A3" },
        ],
      },
    };
    state.initializer.projectCatalog = {
      key: projectCatalogKey(state),
      editor: { key: "dataset:20", displayName: "Flye_A1", note: "" },
      data: {
        references: [{ objectType: "reference", objectId: 1, role: "reference", displayName: "Ref" }],
        datasets: [
          { objectType: "dataset", objectId: 10, role: "primary", originalName: "Hifiasm_P", displayName: "Hifiasm_P" },
          { objectType: "dataset", objectId: 40, role: "support", originalName: "Canu_A3", displayName: "Canu_A3" },
          { objectType: "dataset", objectId: 20, role: "support", originalName: "Flye_A1", displayName: "Flye_A1" },
          { objectType: "dataset", objectId: 30, role: "support", originalName: "Verkko_A2", displayName: "Verkko_A2" },
        ],
      },
    };
    const output = renderProjectCatalog(state);
    assert.match(output, /data-catalog-object="reference:1"[\s\S]*?<span class="project-dataset-role" data-dataset-role="reference">/);
    assert.match(output, /data-catalog-object="dataset:10"[\s\S]*?<span class="project-dataset-role" data-dataset-role="primary" data-ctg-ds-slot="0">/);
    assert.match(output, /data-catalog-object="dataset:40"[\s\S]*?<span class="project-dataset-role" data-dataset-role="support" data-ctg-ds-slot="1">/);
    assert.match(output, /data-catalog-object="dataset:20"[\s\S]*?<span class="project-dataset-role" data-dataset-role="support" data-ctg-ds-slot="2">/);
    assert.match(output, /data-catalog-object="dataset:30"[\s\S]*?<span class="project-dataset-role" data-dataset-role="support" data-ctg-ds-slot="3">/);
    assert.match(output, /id="catalog-dialog-title"[\s\S]*?<span class="project-dataset-role" data-dataset-role="support" data-ctg-ds-slot="2">/);
  } finally {
    setAppSettings(DEFAULT_APP_SETTINGS, { persist: false });
  }
});
