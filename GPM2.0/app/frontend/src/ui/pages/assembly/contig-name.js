function normalizeString(value) {
  return String(value ?? "").trim();
}

export function stripContigAssignmentSuffix(name) {
  const text = normalizeString(name);
  const atIndex = text.lastIndexOf("@");
  if (atIndex <= 0 || atIndex >= text.length - 1) {
    return text;
  }
  const suffix = text.slice(atIndex + 1);
  if (!suffix || /\s/.test(suffix)) {
    return text;
  }
  return text.slice(0, atIndex);
}

/**
 * Format a dataset + contig identifier into the canonical `DS:ctg_id` form.
 * - Never double-prefixes when `ctgName` already begins with `${datasetName}:`.
 * - Normalizes legacy `${datasetName}_<rest>` prefixes into `${datasetName}:<rest>`.
 * - Preserves special non-dataset labels (`Gap`, `ref_*`) and bare names when `datasetName` is empty.
 */
export function formatDatasetContigName(datasetName, ctgName, { stripAssignmentSuffix = false } = {}) {
  const rawName = normalizeString(ctgName);
  const rawDataset = normalizeString(datasetName);
  const cleanName = stripAssignmentSuffix ? stripContigAssignmentSuffix(rawName) : rawName;
  if (!cleanName) {
    return "";
  }
  if (!rawDataset) {
    return cleanName;
  }
  const lowerName = cleanName.toLowerCase();
  const lowerDataset = rawDataset.toLowerCase();
  if (lowerName === "gap" || lowerName.startsWith("ref_")) {
    return cleanName;
  }
  const colonPrefix = `${lowerDataset}:`;
  if (lowerName.startsWith(colonPrefix)) {
    const rest = cleanName.slice(rawDataset.length + 1);
    return rest ? `${rawDataset}:${rest}` : cleanName;
  }
  const legacyPrefix = `${lowerDataset}_`;
  if (lowerName.startsWith(legacyPrefix)) {
    const rest = cleanName.slice(rawDataset.length + 1);
    if (rest) {
      return `${rawDataset}:${rest}`;
    }
  }
  return `${rawDataset}:${cleanName}`;
}

export function formatContigDisplayName({
  datasetName = "",
  ctgName = "",
  originId = "",
  fallbackId = null,
  stripAssignmentSuffix = false,
} = {}) {
  const fallbackText = fallbackId !== null && fallbackId !== undefined && normalizeString(fallbackId) !== ""
    ? `Ctg${normalizeString(fallbackId)}`
    : "";
  const baseName = normalizeString(ctgName) || normalizeString(originId) || fallbackText;
  return formatDatasetContigName(datasetName, baseName, { stripAssignmentSuffix });
}

export function resolveContigDisplayNameFromObject(ctg, { datasetName = "", fallbackId = null, stripAssignmentSuffix = false } = {}) {
  const sourceKind = normalizeString(ctg?.sourceKind).toLowerCase();
  const role = normalizeString(ctg?.role ?? ctg?.source?.role).toLowerCase();
  const isRef = sourceKind === "ref_segment" || role === "ref";
  const resolvedDataset = isRef
    ? ""
    : normalizeString(datasetName || ctg?.datasetName || ctg?.source?.datasetName || ctg?.source?.dataset);
  return formatContigDisplayName({
    datasetName: resolvedDataset,
    ctgName: ctg?.name ?? ctg?.ctgName ?? ctg?.label ?? "",
    originId: ctg?.originId ?? ctg?.origin_id ?? ctg?.source?.contig ?? "",
    fallbackId: fallbackId ?? ctg?.assemblyCtgId ?? null,
    stripAssignmentSuffix,
  });
}
