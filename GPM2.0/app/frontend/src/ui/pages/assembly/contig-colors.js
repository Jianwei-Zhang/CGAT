import {
  isFinalPathGapSegment,
  isFinalPathRefSegment,
  isFinalPathRefinementPatchSegment,
} from "./final-path-state.js";
import { getAppliedAppTheme, getAppSettings } from "../../../services/app-settings.js";
import {
  DENOVO_DATASET_SLOT_COUNT,
  deriveContigRoleColors,
  deriveDenovoDatasetSlotColors,
  normalizeDenovoColorMode,
} from "../../../services/track-colors.js";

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

export function isPerDatasetDenovoColorMode(mode = getAppSettings().denovoColorMode) {
  return normalizeDenovoColorMode(mode) === "perDataset";
}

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

export function getDatasetSlotColors(
  slotIndex,
  { dark = false, trackColors = getAppSettings().trackColors } = {},
) {
  const normalizedSlot = normalizeNonNegativeSlot(slotIndex);
  return deriveDenovoDatasetSlotColors(normalizedSlot ?? 0, { dark, trackColors });
}

function isCurrentUiDarkTheme() {
  const root = globalThis.document?.documentElement;
  if (root?.dataset?.theme === "dark") return true;
  if (root?.dataset?.theme === "light") return false;
  return getAppliedAppTheme() === "dark";
}

export function datasetSlotColorToken(
  slotIndex,
  property = "fill",
  { trackColors = getAppSettings().trackColors } = {},
) {
  const slot = normalizeNonNegativeSlot(slotIndex) ?? 0;
  const prop = property === "stroke" || property === "text" ? property : "fill";
  if (slot < DENOVO_DATASET_SLOT_COUNT) {
    const fallback = getDatasetSlotColors(slot, { dark: false, trackColors })[prop];
    return `var(--ctg-ds-${slot}-${prop}, ${fallback})`;
  }
  return getDatasetSlotColors(slot, { dark: isCurrentUiDarkTheme(), trackColors })[prop];
}

export function resolveContigColorTokens({
  role = "primary",
  datasetSlot = null,
  mode = getAppSettings().denovoColorMode,
  trackColors = getAppSettings().trackColors,
} = {}) {
  const normalizedRole = String(role || "").trim().toLowerCase();
  if (normalizedRole === "ref") {
    return {
      fill: contigColorToken("ref", "fill"),
      stroke: contigColorToken("ref", "stroke"),
      text: contigColorToken("ref", "text"),
    };
  }
  const slot = normalizeNonNegativeSlot(datasetSlot);
  if (isPerDatasetDenovoColorMode(mode) && slot !== null) {
    return {
      fill: datasetSlotColorToken(slot, "fill", { trackColors }),
      stroke: datasetSlotColorToken(slot, "stroke", { trackColors }),
      text: datasetSlotColorToken(slot, "text", { trackColors }),
    };
  }
  const roleKey = normalizedRole === "companion" || normalizedRole === "support" ? "companion" : "primary";
  return {
    fill: contigColorToken(roleKey, "fill"),
    stroke: contigColorToken(roleKey, "stroke"),
    text: contigColorToken(roleKey, "text"),
  };
}

export function resolveContigExportColors({
  role = "primary",
  datasetSlot = null,
  mode = getAppSettings().denovoColorMode,
  palette = getContigPalette(),
  trackColors = getAppSettings().trackColors,
} = {}) {
  const normalizedRole = String(role || "").trim().toLowerCase();
  if (normalizedRole === "ref") {
    return palette.ref || DEFAULT_CONTIG_PALETTE.ref;
  }
  const slot = normalizeNonNegativeSlot(datasetSlot);
  if (isPerDatasetDenovoColorMode(mode) && slot !== null) {
    if (slot === 0) {
      return palette.primary || getDatasetSlotColors(0, { dark: false, trackColors });
    }
    return getDatasetSlotColors(slot, { dark: false, trackColors });
  }
  const roleKey = normalizedRole === "companion" || normalizedRole === "support" ? "companion" : "primary";
  return palette[roleKey] || DEFAULT_CONTIG_PALETTE[roleKey];
}

export function contigDatasetSlotAttr(
  datasetSlot,
  {
    role = "primary",
    mode = getAppSettings().denovoColorMode,
    trackColors = getAppSettings().trackColors,
  } = {},
) {
  if (!isPerDatasetDenovoColorMode(mode)) return "";
  const normalizedRole = String(role || "").trim().toLowerCase();
  if (normalizedRole === "ref" || normalizedRole === "gap") return "";
  const slot = normalizeNonNegativeSlot(datasetSlot);
  if (slot === null) return "";
  if (slot < DENOVO_DATASET_SLOT_COUNT) {
    return ` data-ctg-ds-slot="${slot}"`;
  }
  const colors = getDatasetSlotColors(slot, { dark: isCurrentUiDarkTheme(), trackColors });
  return ` data-ctg-ds-slot="${slot}" style="--ctg-slot-fill:${colors.fill};--ctg-slot-stroke:${colors.stroke};--ctg-slot-text:${colors.text}"`;
}

export function buildDatasetSlotExportCss({
  slots = [],
  mode = getAppSettings().denovoColorMode,
  palette = getContigPalette(),
  trackColors = getAppSettings().trackColors,
} = {}) {
  if (!isPerDatasetDenovoColorMode(mode)) return "";
  const slotSet = new Set(Array.from({ length: DENOVO_DATASET_SLOT_COUNT }, (_, index) => index));
  for (const raw of Array.isArray(slots) ? slots : []) {
    const slot = normalizeNonNegativeSlot(raw);
    if (slot !== null) slotSet.add(slot);
  }
  const orderedSlots = [...slotSet].sort((a, b) => a - b);
  return orderedSlots.map((slot) => {
    const colors = slot === 0
      ? (palette.primary || getDatasetSlotColors(0, { dark: false, trackColors }))
      : getDatasetSlotColors(slot, { dark: false, trackColors });
    return [
      `.track-ctg[data-ctg-ds-slot="${slot}"]:not(.is-ref),.track-ctg.is-companion[data-ctg-ds-slot="${slot}"]:not(.is-ref){fill:${colors.fill};stroke:${colors.stroke};}`,
      `.track-ctg-label[data-ctg-ds-slot="${slot}"]:not(.is-ref),.track-ctg-label.is-companion[data-ctg-ds-slot="${slot}"]:not(.is-ref){fill:${colors.text};}`,
    ].join("");
  }).join("");
}

function normalizeDataset(value) {
  const name = String(value || "").trim().toLowerCase();
  return name === "-" ? "" : name;
}

function normalizePositiveDatasetId(value) {
  const parsed = Number(value);
  return Number.isSafeInteger(parsed) && parsed > 0 ? parsed : null;
}

function normalizeNonNegativeSlot(value) {
  if (value === null || value === undefined || value === "") return null;
  const parsed = Number(value);
  return Number.isSafeInteger(parsed) && parsed >= 0 ? parsed : null;
}

function datasetDisplayOrder(dataset) {
  const raw = dataset?.displayOrder ?? dataset?.display_order;
  if (raw === null || raw === undefined || raw === "") return Number.MAX_SAFE_INTEGER;
  const parsed = Number(raw);
  return Number.isFinite(parsed) ? parsed : Number.MAX_SAFE_INTEGER;
}

function collectDatasetAliases(dataset) {
  if (!dataset || typeof dataset !== "object") return [];
  return [dataset.name, dataset.displayName, dataset.label, dataset.originalName]
    .map(normalizeDataset)
    .filter(Boolean);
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

// Canonical cross-view dataset slot catalog.
// Guarantees the SAME De novo dataset gets the EXACT SAME color slot across
// Home Preview, Main View, Local View, Final Path, and all exports regardless of
// chromosome, track visibility/order, or auxiliary contigs moved to primary.
export function createDatasetColorCatalog({
  primaryDatasetId = null,
  primaryDatasetName = "",
  supportDatasetIds = [],
  datasets = [],
  primaryCtgs = [],
  supportCtgs = [],
  supportMirroredCtgs = [],
  sourceCtgs = [],
  segments = [],
} = {}) {
  const normalizedPrimaryId = normalizePositiveDatasetId(primaryDatasetId);
  const normalizedPrimaryName = normalizeDataset(primaryDatasetName);
  const datasetById = new Map();
  for (const ds of Array.isArray(datasets) ? datasets : []) {
    const id = normalizePositiveDatasetId(ds?.datasetId);
    if (id !== null && !datasetById.has(id)) {
      datasetById.set(id, ds);
    }
  }

  const slotByDatasetId = new Map();
  const slotByDatasetName = new Map();
  const entries = [];
  let nextAuxSlot = 1;

  const register = ({ datasetId = null, datasetName = "", aliases = [], forceSlot = null } = {}) => {
    const id = normalizePositiveDatasetId(datasetId);
    const names = [...new Set([normalizeDataset(datasetName), ...aliases.map(normalizeDataset)].filter(Boolean))];
    if (id !== null && slotByDatasetId.has(id)) {
      const existingSlot = slotByDatasetId.get(id);
      for (const name of names) {
        if (!slotByDatasetName.has(name)) slotByDatasetName.set(name, existingSlot);
      }
      return existingSlot;
    }
    if (id === null) {
      for (const name of names) {
        if (slotByDatasetName.has(name)) return slotByDatasetName.get(name);
      }
    } else if (forceSlot === null) {
      // If a name-only entry was registered earlier without a datasetId, adopt its slot.
      for (const name of names) {
        if (slotByDatasetName.has(name)) {
          const existingSlot = slotByDatasetName.get(name);
          const entry = entries.find((item) => item.slot === existingSlot);
          if (entry && entry.datasetId === null) {
            entry.datasetId = id;
            slotByDatasetId.set(id, existingSlot);
            for (const alias of names) {
              if (!slotByDatasetName.has(alias)) slotByDatasetName.set(alias, existingSlot);
            }
            return existingSlot;
          }
        }
      }
    }
    if (id === null && names.length === 0 && forceSlot === null) {
      return null;
    }
    const slot = forceSlot !== null ? forceSlot : nextAuxSlot++;
    if (id !== null) slotByDatasetId.set(id, slot);
    for (const name of names) {
      if (!slotByDatasetName.has(name)) slotByDatasetName.set(name, slot);
    }
    entries.push({ slot, datasetId: id, datasetName: names[0] || "" });
    return slot;
  };

  // 1. Primary dataset -> Slot 0.
  const primaryDatasetObj = normalizedPrimaryId !== null ? datasetById.get(normalizedPrimaryId) : null;
  const primaryAliases = [
    normalizedPrimaryName,
    ...collectDatasetAliases(primaryDatasetObj),
  ].filter(Boolean);
  if (normalizedPrimaryId !== null || primaryAliases.length > 0) {
    register({
      datasetId: normalizedPrimaryId,
      datasetName: primaryAliases[0] || "",
      aliases: primaryAliases,
      forceSlot: 0,
    });
  }

  // 2. Project auxiliary datasets -> Slots 1, 2, 3, ...
  // Respect explicit displayOrder when provided; otherwise preserve the canonical
  // project.supportDatasetIds order before falling back to ascending datasetId.
  const canonicalAuxById = new Map();
  const explicitSupportRank = new Map();
  const explicitSupportIds = (Array.isArray(supportDatasetIds) ? supportDatasetIds : [])
    .map(normalizePositiveDatasetId)
    .filter((id) => id !== null && id !== normalizedPrimaryId);
  if (explicitSupportIds.length > 0) {
    for (const id of explicitSupportIds) {
      if (!canonicalAuxById.has(id)) {
        explicitSupportRank.set(id, explicitSupportRank.size);
        const ds = datasetById.get(id) || { datasetId: id };
        canonicalAuxById.set(id, ds);
      }
    }
  } else {
    for (const ds of Array.isArray(datasets) ? datasets : []) {
      const id = normalizePositiveDatasetId(ds?.datasetId);
      const role = String(ds?.role || "").trim().toLowerCase();
      if (role === "reference" || role === "ref") continue;
      if (id !== null) {
        if (id === normalizedPrimaryId) continue;
        if (!canonicalAuxById.has(id)) canonicalAuxById.set(id, ds);
      }
    }
  }
  const orderedAuxDatasets = [...canonicalAuxById.values()].sort((a, b) => {
    const orderDiff = datasetDisplayOrder(a) - datasetDisplayOrder(b);
    if (orderDiff !== 0) return orderDiff;
    const idA = normalizePositiveDatasetId(a?.datasetId);
    const idB = normalizePositiveDatasetId(b?.datasetId);
    const rankA = explicitSupportRank.has(idA) ? explicitSupportRank.get(idA) : Number.MAX_SAFE_INTEGER;
    const rankB = explicitSupportRank.has(idB) ? explicitSupportRank.get(idB) : Number.MAX_SAFE_INTEGER;
    if (rankA !== rankB) return rankA - rankB;
    return idA - idB;
  });
  for (const ds of orderedAuxDatasets) {
    const id = normalizePositiveDatasetId(ds?.datasetId);
    const aliases = collectDatasetAliases(ds);
    register({ datasetId: id, datasetName: aliases[0] || "", aliases });
  }

  // Index contig IDs to dataset metadata and track-membership fallback roles.
  const rolesById = new Map();
  const datasetIdByCtgId = new Map();
  const datasetNameByCtgId = new Map();
  for (const list of [sourceCtgs, supportMirroredCtgs, supportCtgs, primaryCtgs]) {
    for (const ctg of Array.isArray(list) ? list : []) {
      const ctgId = Number(ctg?.assemblyCtgId);
      if (!Number.isSafeInteger(ctgId) || ctgId <= 0) continue;
      const dsId = normalizePositiveDatasetId(ctg?.datasetId);
      const dsName = normalizeDataset(ctg?.datasetName);
      if (dsId !== null && !datasetIdByCtgId.has(ctgId)) {
        datasetIdByCtgId.set(ctgId, dsId);
      }
      if (dsName && !datasetNameByCtgId.has(ctgId)) {
        datasetNameByCtgId.set(ctgId, dsName);
      }
    }
  }
  for (const [role, ctgs] of [["companion", supportCtgs], ["primary", primaryCtgs]]) {
    for (const ctg of Array.isArray(ctgs) ? ctgs : []) {
      const id = Number(ctg?.assemblyCtgId);
      if (Number.isSafeInteger(id) && id > 0) rolesById.set(id, role);
    }
  }

  // 3. Any additional observed datasets (historical/derived/ghost in ctgs or segments) -> deterministic append.
  const observedById = new Map();
  const observedNameOnly = new Set();
  const collectObserved = (rawId, rawName) => {
    const id = normalizePositiveDatasetId(rawId);
    const name = normalizeDataset(rawName);
    if (id !== null) {
      if (slotByDatasetId.has(id)) {
        if (name && !slotByDatasetName.has(name)) slotByDatasetName.set(name, slotByDatasetId.get(id));
        return;
      }
      const existing = observedById.get(id) || new Set();
      if (name) existing.add(name);
      observedById.set(id, existing);
      return;
    }
    if (name && !slotByDatasetName.has(name)) {
      observedNameOnly.add(name);
    }
  };

  for (const list of [sourceCtgs, supportMirroredCtgs, supportCtgs, primaryCtgs]) {
    for (const ctg of Array.isArray(list) ? list : []) {
      if (String(ctg?.role || "").trim().toLowerCase() === "ref") continue;
      collectObserved(ctg?.datasetId, ctg?.datasetName);
    }
  }
  for (const seg of Array.isArray(segments) ? segments : []) {
    if (!seg || isFinalPathGapSegment(seg) || isFinalPathRefSegment(seg) || isFinalPathRefinementPatchSegment(seg)) continue;
    const directId = normalizePositiveDatasetId(seg?.datasetId ?? seg?.source?.datasetId);
    const lookupId = directId
      ?? datasetIdByCtgId.get(Number(seg?.splitFragmentCtgId))
      ?? datasetIdByCtgId.get(Number(seg?.assemblyCtgId))
      ?? datasetIdByCtgId.get(Number(seg?.splitFromAssemblyCtgId))
      ?? null;
    const name = seg?.source?.dataset ?? seg?.source?.datasetName ?? seg?.datasetName ?? "";
    collectObserved(lookupId, name);
  }

  const sortedObservedIds = [...observedById.keys()].sort((a, b) => a - b);
  for (const id of sortedObservedIds) {
    const ds = datasetById.get(id);
    const aliases = [...observedById.get(id), ...collectDatasetAliases(ds)];
    register({ datasetId: id, datasetName: aliases[0] || "", aliases });
  }
  const sortedObservedNames = [...observedNameOnly]
    .filter((name) => !slotByDatasetName.has(name))
    .sort((a, b) => (a < b ? -1 : a > b ? 1 : 0));
  for (const name of sortedObservedNames) {
    register({ datasetId: null, datasetName: name });
  }

  const resolveRole = (segment, options = {}) => {
    const roleHint = String(options.role ?? segment?.role ?? "").trim().toLowerCase();
    if (roleHint === "ref" || isFinalPathRefSegment(segment)) return "ref";
    if (normalizedPrimaryId !== null) {
      const directDatasetId = normalizePositiveDatasetId(
        options.datasetId ?? segment?.datasetId ?? segment?.source?.datasetId,
      );
      if (directDatasetId !== null) {
        return directDatasetId === normalizedPrimaryId ? "primary" : "companion";
      }
      for (const id of [segment?.splitFragmentCtgId, segment?.assemblyCtgId, segment?.splitFromAssemblyCtgId]) {
        const ctgDatasetId = datasetIdByCtgId.get(Number(id));
        if (ctgDatasetId !== undefined) {
          return ctgDatasetId === normalizedPrimaryId ? "primary" : "companion";
        }
      }
    }
    // Actual track membership wins for derived ctgs assigned to the primary lane.
    // Split/cross-chr copies keep their own IDs; never infer identity from a label.
    for (const id of [segment?.splitFragmentCtgId, segment?.assemblyCtgId, segment?.splitFromAssemblyCtgId]) {
      const role = rolesById.get(Number(id));
      if (role) return role;
    }
    const dataset = normalizeDataset(
      options.datasetName ?? segment?.source?.dataset ?? segment?.source?.datasetName ?? segment?.datasetName,
    );
    if (dataset && normalizedPrimaryName) {
      return dataset === normalizedPrimaryName ? "primary" : "companion";
    }
    return roleHint === "support" || roleHint === "companion" ? "companion" : "primary";
  };

  const resolve = (segment, options = {}) => {
    const roleHint = String(options.role ?? segment?.role ?? "").trim().toLowerCase();
    if (roleHint === "ref" || isFinalPathRefSegment(segment)) {
      return { role: "ref", slot: null, datasetId: null, datasetName: "" };
    }
    if (isFinalPathRefinementPatchSegment(segment)) {
      return { role: resolveRole(segment, options), slot: null, datasetId: null, datasetName: "" };
    }
    const role = resolveRole(segment, options);

    const directDatasetId = normalizePositiveDatasetId(
      options.datasetId ?? segment?.datasetId ?? segment?.source?.datasetId,
    );
    let resolvedDatasetId = directDatasetId;
    if (resolvedDatasetId === null) {
      for (const id of [segment?.splitFragmentCtgId, segment?.assemblyCtgId, segment?.splitFromAssemblyCtgId]) {
        const ctgDatasetId = datasetIdByCtgId.get(Number(id));
        if (ctgDatasetId !== undefined) {
          resolvedDatasetId = ctgDatasetId;
          break;
        }
      }
    }
    let resolvedDatasetName = normalizeDataset(
      options.datasetName ?? segment?.source?.dataset ?? segment?.source?.datasetName ?? segment?.datasetName,
    );
    if (!resolvedDatasetName) {
      for (const id of [segment?.splitFragmentCtgId, segment?.assemblyCtgId, segment?.splitFromAssemblyCtgId]) {
        const ctgDatasetName = datasetNameByCtgId.get(Number(id));
        if (ctgDatasetName) {
          resolvedDatasetName = ctgDatasetName;
          break;
        }
      }
    }

    let slot = null;
    if (resolvedDatasetId !== null && slotByDatasetId.has(resolvedDatasetId)) {
      slot = slotByDatasetId.get(resolvedDatasetId);
    } else if (
      resolvedDatasetId === null
      && normalizedPrimaryId === null
      && [segment?.splitFragmentCtgId, segment?.assemblyCtgId, segment?.splitFromAssemblyCtgId].some((id) => rolesById.has(Number(id)))
    ) {
      slot = role === "primary" ? 0 : (
        resolvedDatasetName && slotByDatasetName.has(resolvedDatasetName)
          ? slotByDatasetName.get(resolvedDatasetName)
          : 1
      );
    } else if (resolvedDatasetName && slotByDatasetName.has(resolvedDatasetName)) {
      slot = slotByDatasetName.get(resolvedDatasetName);
    } else if (resolvedDatasetId !== null || resolvedDatasetName) {
      if (normalizedPrimaryId === null && !normalizedPrimaryName && role === "primary") {
        slot = 0;
      } else {
        slot = register({ datasetId: resolvedDatasetId, datasetName: resolvedDatasetName });
      }
    } else {
      slot = role === "primary" ? 0 : 1;
    }

    return {
      role,
      slot: slot ?? (role === "primary" ? 0 : 1),
      datasetId: resolvedDatasetId,
      datasetName: resolvedDatasetName,
    };
  };

  return {
    resolve,
    resolveRole,
    getSlot({ datasetId = null, datasetName = "", role = "" } = {}) {
      return resolve({ datasetId, datasetName, role }).slot;
    },
    entries: () => entries.map((item) => ({ ...item })),
  };
}

export function resolveDatasetColorAssignment({
  datasetId = null,
  datasetName = "",
  role = "",
  catalog = null,
  projectPrimaryDatasetId = null,
  projectPrimaryDatasetName = "",
  supportDatasetIds = [],
  datasets = [],
} = {}) {
  const effectiveCatalog = catalog || createDatasetColorCatalog({
    primaryDatasetId: projectPrimaryDatasetId,
    primaryDatasetName: projectPrimaryDatasetName,
    supportDatasetIds,
    datasets,
  });
  return effectiveCatalog.resolve({ datasetId, datasetName, role });
}

export function createContigColorResolver(options = {}) {
  const catalog = createDatasetColorCatalog(options);
  return (segment) => catalog.resolveRole(segment);
}
