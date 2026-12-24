import test from "node:test";
import assert from "node:assert/strict";

import {
  formatContigDisplayName,
  formatDatasetContigName,
  resolveContigDisplayNameFromObject,
  stripContigAssignmentSuffix,
} from "../contig-name.js";

test("formatDatasetContigName formats canonical DS:ctg_id without double-prefixing", () => {
  assert.equal(formatDatasetContigName("DS1", "ptg000001l"), "DS1:ptg000001l");
  assert.equal(formatDatasetContigName("DS1", "DS1:ptg000001l"), "DS1:ptg000001l");
  assert.equal(formatDatasetContigName("DS1", "ds1:ptg000001l"), "DS1:ptg000001l");
  assert.equal(formatDatasetContigName("DS1", "DS1_ptg000001l"), "DS1:ptg000001l");
  assert.equal(formatDatasetContigName("DS1", "ds1_ptg000001l"), "DS1:ptg000001l");
  assert.equal(formatDatasetContigName("", "ptg000001l"), "ptg000001l");
  assert.equal(formatDatasetContigName("DS1", ""), "");
  assert.equal(formatDatasetContigName("DS1", "Gap"), "Gap");
  assert.equal(formatDatasetContigName("DS1", "ref_Chr01:1-1000"), "ref_Chr01:1-1000");
  assert.equal(
    formatDatasetContigName("DS1", "ptg000009l@Chr01", { stripAssignmentSuffix: true }),
    "DS1:ptg000009l",
  );
  assert.equal(
    formatDatasetContigName("DS1", "DS1_ptg000009l@Chr01", { stripAssignmentSuffix: true }),
    "DS1:ptg000009l",
  );
});

test("formatContigDisplayName falls back cleanly to originId and Ctg<id>", () => {
  assert.equal(
    formatContigDisplayName({ datasetName: "hifiasm", ctgName: "", originId: "utig4-1", fallbackId: 9 }),
    "hifiasm:utig4-1",
  );
  assert.equal(
    formatContigDisplayName({ datasetName: "hifiasm", ctgName: "", originId: "", fallbackId: 9 }),
    "hifiasm:Ctg9",
  );
  assert.equal(
    formatContigDisplayName({ datasetName: "", ctgName: "ptg1@Chr01", stripAssignmentSuffix: true }),
    "ptg1",
  );
  assert.equal(stripContigAssignmentSuffix("DS1:ptg1@Chr01"), "DS1:ptg1");
  assert.equal(stripContigAssignmentSuffix("DS1:ptg1"), "DS1:ptg1");
});

test("resolveContigDisplayNameFromObject omits dataset prefix for reference segments", () => {
  assert.equal(
    resolveContigDisplayNameFromObject({ sourceKind: "ref_segment", name: "ref_Chr01:1-500", datasetName: "DS1" }),
    "ref_Chr01:1-500",
  );
  assert.equal(
    resolveContigDisplayNameFromObject({ assemblyCtgId: 5, datasetName: "DS2_flye", name: "contig_5" }),
    "DS2_flye:contig_5",
  );
  assert.equal(
    resolveContigDisplayNameFromObject({ assemblyCtgId: 5, name: "contig_5" }, { datasetName: "DS2_flye" }),
    "DS2_flye:contig_5",
  );
});
