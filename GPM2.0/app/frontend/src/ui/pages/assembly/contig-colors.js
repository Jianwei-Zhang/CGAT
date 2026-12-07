import { isFinalPathRefSegment } from "./final-path-state.js";
import { getAppSettings } from "../../../services/app-settings.js";
import { deriveContigRoleColors } from "../../../services/track-colors.js";

// Stable track colors, shared by Main/Local View, Final Path and project exports.
// Keep these headless-export fallbacks in sync with the :root tokens in base.css.
export const DEFAULT_CONTIG_PALETTE = Object.freeze({
  primary: Object.freeze({ fill: "#d2dfef", stroke: "#6d85a1", text: "#243a54" }),
  companion: Object.freeze({ fill: "#e7dec4", stroke: "#8a7551", text: "#5c492a" }),
  ref: Object.freeze({ fill: "#cfcfcf", stroke: "#8e8e8e", text: "#4f4f4f" }),
});

export const DARK_CONTIG_PALETTE = Object.freeze({
  primary: Object.freeze({ fill: "#28486e", stroke: "#6899d1", text: "#e8f2ff" }),
  companion: Object.freeze({ fill: "#594527", stroke: "#bf9b63", text: "#faefd9" }),
  ref: Object.freeze({ fill: "#384352", stroke: "#8292a6", text: "#e2e8f0" }),
});

export function contigColorToken(role, property = "fill") {
  const palette = DEFAULT_CONTIG_PALETTE[role] || DEFAULT_CONTIG_PALETTE.companion;
  const normalizedRole = DEFAULT_CONTIG_PALETTE[role] ? role : "companion";
  return `var(--ctg-${normalizedRole}-${property}, ${palette[property]})`;
}

export function getContigPalette() {
  const root = globalThis.document?.documentElement;
  const custom = getAppSettings().trackColors || {};
  // Standalone SVG/PNG exports always use a white publication canvas while
  // reflecting the user's customized biological track colors.
  const styles = root && root.dataset?.theme !== "dark" && typeof globalThis.getComputedStyle === "function"
    ? globalThis.getComputedStyle(root)
    : null;
  return Object.fromEntries(Object.entries(DEFAULT_CONTIG_PALETTE).map(([role, colors]) => {
    if (custom[role]) {
      return [role, deriveContigRoleColors(custom[role], { dark: false })];
    }
    return [
      role,
      Object.fromEntries(Object.entries(colors).map(([property, fallback]) => [
        property,
        styles?.getPropertyValue?.(`--ctg-${role}-${property}`)?.trim() || fallback,
      ])),
    ];
  }));
}

function normalizeDataset(value) {
  const name = String(value || "").trim().toLowerCase();
  return name === "-" ? "" : name;
}

function normalizePositiveDatasetId(value) {
  const parsed = Number(value);
  return Number.isSafeInteger(parsed) && parsed > 0 ? parsed : null;
}

// Keep the classic two-tone palette bound to the dataset object rather than track
// position: the project's primary dataset (DS1) always stays blue ("primary"),
// while all non-primary datasets stay warm beige ("companion"), everywhere.
export function resolveDatasetColorRole({
  datasetId = null,
  datasetName = "",
  projectPrimaryDatasetId = null,
  projectPrimaryDatasetName = "",
  role = "",
} = {}) {
  const normalizedRole = String(role || "").trim().toLowerCase();
  if (normalizedRole === "ref") return "ref";
  const dsId = normalizePositiveDatasetId(datasetId);
  const primaryId = normalizePositiveDatasetId(projectPrimaryDatasetId);
  if (dsId !== null && primaryId !== null) {
    return dsId === primaryId ? "primary" : "companion";
  }
  const dsName = normalizeDataset(datasetName);
  const primaryName = normalizeDataset(projectPrimaryDatasetName);
  if (dsName && primaryName) {
    return dsName === primaryName ? "primary" : "companion";
  }
  return normalizedRole === "support" || normalizedRole === "companion" ? "companion" : "primary";
}

export function createContigColorResolver({
  primaryDatasetId = null,
  primaryDatasetName = "",
  primaryCtgs = [],
  supportCtgs = [],
  supportMirroredCtgs = [],
  sourceCtgs = [],
} = {}) {
  const normalizedPrimaryId = normalizePositiveDatasetId(primaryDatasetId);
  const primaryDataset = normalizeDataset(primaryDatasetName);
  const rolesById = new Map();
  const datasetIdByCtgId = new Map();
  for (const list of [sourceCtgs, supportMirroredCtgs, supportCtgs, primaryCtgs]) {
    for (const ctg of Array.isArray(list) ? list : []) {
      const ctgId = Number(ctg?.assemblyCtgId);
      const dsId = normalizePositiveDatasetId(ctg?.datasetId);
      if (Number.isSafeInteger(ctgId) && ctgId > 0 && dsId !== null && !datasetIdByCtgId.has(ctgId)) {
        datasetIdByCtgId.set(ctgId, dsId);
      }
    }
  }
  for (const [role, ctgs] of [["companion", supportCtgs], ["primary", primaryCtgs]]) {
    for (const ctg of Array.isArray(ctgs) ? ctgs : []) {
      const id = Number(ctg?.assemblyCtgId);
      if (Number.isSafeInteger(id) && id > 0) rolesById.set(id, role);
    }
  }
  return (segment) => {
    if (isFinalPathRefSegment(segment)) return "ref";
    if (normalizedPrimaryId !== null) {
      const directDatasetId = normalizePositiveDatasetId(segment?.datasetId ?? segment?.source?.datasetId);
      if (directDatasetId !== null) {
        return directDatasetId === normalizedPrimaryId ? "primary" : "companion";
      }
      for (const id of [segment?.splitFragmentCtgId, segment?.assemblyCtgId]) {
        const ctgDatasetId = datasetIdByCtgId.get(Number(id));
        if (ctgDatasetId !== undefined) {
          return ctgDatasetId === normalizedPrimaryId ? "primary" : "companion";
        }
      }
    }
    // Actual track membership wins for derived ctgs assigned to the primary lane.
    // Split/cross-chr copies keep their own IDs; never infer identity from a label.
    for (const id of [segment?.splitFragmentCtgId, segment?.assemblyCtgId]) {
      const role = rolesById.get(Number(id));
      if (role) return role;
    }
    const dataset = normalizeDataset(segment?.source?.dataset || segment?.datasetName);
    return dataset && primaryDataset && dataset !== primaryDataset ? "companion" : "primary";
  };
}
