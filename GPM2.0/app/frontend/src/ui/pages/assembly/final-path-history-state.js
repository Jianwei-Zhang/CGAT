import { retainHistoryEntries } from "../../../services/app-settings.js";
import {
  FINAL_PATH_GAP_BP,
  buildFinalPathEntry,
  isFinalPathGapSegment,
} from "./final-path-state.js";

export const FINAL_PATH_HISTORY_SCHEMA_VERSION = 1;
const FINAL_PATH_HISTORY_STORAGE_PREFIX = "gpm.finalPathHistory.v1:";

const FINAL_PATH_HISTORY_OPERATION_KINDS = new Set([
  "append-ctg",
  "insert-ctg",
  "append-gap",
  "insert-gap",
  "remove-segment",
  "move-segment",
  "update-segment",
  "flip-segment",
  "restore-baseline",
  "reset",
]);

function isPlainObject(value) {
  return Boolean(value) && typeof value === "object" && !Array.isArray(value);
}

function normalizeString(value) {
  return String(value || "").trim();
}

function normalizePositiveInt(value) {
  const numeric = Number(value);
  return Number.isInteger(numeric) && numeric > 0 ? numeric : null;
}

function nowTimestamp(now = Date.now()) {
  const numeric = Number(now);
  return Number.isFinite(numeric) ? new Date(numeric).toISOString() : new Date().toISOString();
}

export function cloneFinalPathEntryForHistory(entry, chrName = "") {
  const resolvedChrName = normalizeString(chrName || entry?.chrName);
  if (!resolvedChrName) {
    return null;
  }
  const normalized = buildFinalPathEntry({
    chrName: resolvedChrName,
    segments: Array.isArray(entry?.segments) ? entry.segments : [],
    updatedAt: String(entry?.updatedAt || ""),
    hiddenPrimaryCtgIds: Array.isArray(entry?.hiddenPrimaryCtgIds) ? entry.hiddenPrimaryCtgIds : [],
    q4Length: entry?.q4Length,
    q4Sha256: entry?.q4Sha256,
    serverBaseline: entry?.serverBaseline === true,
  });
  return normalized ? structuredClone(normalized) : null;
}

export function buildFinalPathHistoryFingerprint(entry, chrName = "") {
  const normalized = cloneFinalPathEntryForHistory(entry, chrName);
  if (!normalized) {
    return "";
  }
  return JSON.stringify({
    chrName: normalized.chrName,
    segments: normalized.segments.map((segment) => {
      if (isFinalPathGapSegment(segment)) {
        return {
          type: "gap",
          gapSizeBp: normalizePositiveInt(segment?.gapSizeBp) || FINAL_PATH_GAP_BP,
        };
      }
      return {
        type: "ctg",
        sourceKind: normalizeString(segment?.sourceKind) || "assembly_ctg",
        assemblyCtgId: normalizePositiveInt(segment?.assemblyCtgId),
        datasetName: normalizeString(segment?.datasetName),
        ctgName: normalizeString(segment?.ctgName),
        originId: normalizeString(segment?.originId),
        referenceChrId: normalizePositiveInt(segment?.referenceChrId),
        referenceChrName: normalizeString(segment?.referenceChrName),
        memberStartBp: normalizePositiveInt(segment?.memberStartBp),
        memberEndBp: normalizePositiveInt(segment?.memberEndBp),
        overallLen: normalizePositiveInt(segment?.overallLen),
        start: normalizePositiveInt(segment?.start),
        end: normalizePositiveInt(segment?.end),
        refinementPatchSha256: normalizeString(segment?.refinementPatchSha256),
      };
    }),
  });
}

export function areFinalPathHistoryEntriesEqual(left, right, chrName = "") {
  const leftFp = buildFinalPathHistoryFingerprint(left, chrName);
  const rightFp = buildFinalPathHistoryFingerprint(right, chrName);
  return Boolean(leftFp) && leftFp === rightFp;
}

export function normalizeFinalPathHistoryOperation(value) {
  const kind = normalizeString(value?.kind);
  if (!FINAL_PATH_HISTORY_OPERATION_KINDS.has(kind)) {
    return null;
  }
  const target = normalizeString(value?.target);
  const count = normalizePositiveInt(value?.count);
  return {
    kind,
    ...(target ? { target } : {}),
    ...(count ? { count } : {}),
  };
}

function normalizeHistoryStackEntry(value, chrName) {
  if (!isPlainObject(value)) {
    return null;
  }
  const operation = normalizeFinalPathHistoryOperation(value.operation);
  const entry = cloneFinalPathEntryForHistory(value.entry, chrName);
  if (!operation || !entry) {
    return null;
  }
  const seq = normalizePositiveInt(value.seq) || 1;
  return { operation, entry, seq };
}

export function normalizeFinalPathHistoryRecord(value, chrName = "") {
  if (!isPlainObject(value) || Number(value.version) !== FINAL_PATH_HISTORY_SCHEMA_VERSION) {
    return null;
  }
  const resolvedChrName = normalizeString(chrName || value.chrName);
  if (!resolvedChrName || normalizeString(value.chrName || resolvedChrName) !== resolvedChrName) {
    return null;
  }
  const current = cloneFinalPathEntryForHistory(value.current, resolvedChrName);
  const defaultEntry = cloneFinalPathEntryForHistory(value.defaultEntry, resolvedChrName);
  if (!current || !defaultEntry) {
    return null;
  }
  const past = (Array.isArray(value.past) ? value.past : [])
    .map((item) => normalizeHistoryStackEntry(item, resolvedChrName))
    .filter(Boolean);
  const forward = (Array.isArray(value.forward) ? value.forward : [])
    .map((item) => normalizeHistoryStackEntry(item, resolvedChrName))
    .filter(Boolean);
  return {
    version: FINAL_PATH_HISTORY_SCHEMA_VERSION,
    chrName: resolvedChrName,
    defaultEntry,
    current,
    past,
    forward,
    updatedAt: normalizeString(value.updatedAt),
  };
}

export function normalizeFinalPathHistoryByChr(value) {
  const source = isPlainObject(value) ? value : {};
  return Object.fromEntries(
    Object.entries(source)
      .map(([chrName, record]) => {
        const normalizedChrName = normalizeString(chrName);
        return [normalizedChrName, normalizeFinalPathHistoryRecord(record, normalizedChrName)];
      })
      .filter(([chrName, record]) => chrName && record),
  );
}

function resolveNextHistorySeq(historyByChr) {
  let maxSeq = 0;
  Object.values(historyByChr || {}).forEach((record) => {
    for (const item of [...(record?.past || []), ...(record?.forward || [])]) {
      const seq = Number(item?.seq || 0);
      if (Number.isFinite(seq) && seq > maxSeq) {
        maxSeq = seq;
      }
    }
  });
  return maxSeq + 1;
}

function buildStorageKey(workspacePath, projectId) {
  const workspace = normalizeString(workspacePath);
  const pid = normalizePositiveInt(projectId);
  if (!workspace || !pid) {
    return "";
  }
  return `${FINAL_PATH_HISTORY_STORAGE_PREFIX}${workspace}::${pid}`;
}

export function loadPersistedFinalPathHistory(workspacePath, projectId) {
  const key = buildStorageKey(workspacePath, projectId);
  if (!key) {
    return {};
  }
  try {
    const raw = globalThis.localStorage?.getItem?.(key);
    if (!raw) {
      return {};
    }
    return normalizeFinalPathHistoryByChr(JSON.parse(raw));
  } catch {
    return {};
  }
}

export function savePersistedFinalPathHistory(workspacePath, projectId, historyByChr) {
  const key = buildStorageKey(workspacePath, projectId);
  if (!key) {
    return;
  }
  try {
    const normalized = normalizeFinalPathHistoryByChr(historyByChr);
    globalThis.localStorage?.setItem?.(key, JSON.stringify(normalized));
  } catch {
    // Ignore storage quota / unavailable storage errors; in-memory history still works.
  }
}

export function commitFinalPathHistoryOperation(
  historyByChr,
  { chrName, beforeEntry, afterEntry, operation, now = Date.now() } = {},
) {
  const resolvedChrName = normalizeString(chrName || afterEntry?.chrName || beforeEntry?.chrName);
  const normalizedOperation = normalizeFinalPathHistoryOperation(operation);
  const normalizedBefore = cloneFinalPathEntryForHistory(beforeEntry, resolvedChrName);
  const normalizedAfter = cloneFinalPathEntryForHistory(afterEntry, resolvedChrName);
  const normalizedMap = normalizeFinalPathHistoryByChr(historyByChr);
  if (!resolvedChrName || !normalizedOperation || !normalizedBefore || !normalizedAfter) {
    return { historyByChr: normalizedMap, changed: false };
  }
  if (areFinalPathHistoryEntriesEqual(normalizedBefore, normalizedAfter, resolvedChrName)) {
    return { historyByChr: normalizedMap, changed: false };
  }
  const existing = normalizedMap[resolvedChrName];
  const baseRecord = existing || {
    version: FINAL_PATH_HISTORY_SCHEMA_VERSION,
    chrName: resolvedChrName,
    defaultEntry: normalizedBefore,
    current: normalizedBefore,
    past: [],
    forward: [],
    updatedAt: nowTimestamp(now),
  };
  const seq = resolveNextHistorySeq(normalizedMap);
  const nextRecord = {
    ...baseRecord,
    current: normalizedAfter,
    past: retainHistoryEntries([
      ...baseRecord.past,
      { operation: normalizedOperation, entry: normalizedBefore, seq },
    ]),
    forward: [],
    updatedAt: nowTimestamp(now),
  };
  return {
    historyByChr: {
      ...normalizedMap,
      [resolvedChrName]: nextRecord,
    },
    changed: true,
    operation: normalizedOperation,
  };
}

function resolveTargetChrNames({ chrName = "", chrNames = [] } = {}) {
  const list = Array.isArray(chrNames) && chrNames.length
    ? chrNames.map(normalizeString).filter(Boolean)
    : [normalizeString(chrName)].filter(Boolean);
  return Array.from(new Set(list));
}

function resolveLiveEntry(currentByChr, chrName, fallbackEntry = null) {
  const live = currentByChr && typeof currentByChr === "object" ? currentByChr[chrName] : null;
  return cloneFinalPathEntryForHistory(live || fallbackEntry || { chrName, segments: [] }, chrName);
}

function moveFinalPathHistory(
  historyByChr,
  direction,
  { chrName = "", chrNames = [], currentByChr = {}, now = Date.now() } = {},
) {
  const normalizedMap = normalizeFinalPathHistoryByChr(historyByChr);
  const targets = resolveTargetChrNames({ chrName, chrNames });
  let chosenChr = "";
  let chosenRecord = null;
  let chosenSeq = -1;
  targets.forEach((name) => {
    const record = normalizedMap[name];
    const stack = direction === "forward" ? record?.forward : record?.past;
    if (!record || !Array.isArray(stack) || !stack.length) {
      return;
    }
    const topSeq = Number(stack[stack.length - 1]?.seq || 0);
    if (topSeq >= chosenSeq) {
      chosenSeq = topSeq;
      chosenChr = name;
      chosenRecord = record;
    }
  });
  if (!chosenChr || !chosenRecord) {
    return { historyByChr: normalizedMap, changed: false, targetChrName: "" };
  }
  const sourceStack = direction === "forward" ? chosenRecord.forward : chosenRecord.past;
  const popped = sourceStack[sourceStack.length - 1];
  const currentEntry = resolveLiveEntry(currentByChr, chosenChr, chosenRecord.current);
  const nextEntry = cloneFinalPathEntryForHistory(popped.entry, chosenChr);
  const seq = resolveNextHistorySeq(normalizedMap);
  const nextRecord = direction === "forward"
    ? {
        ...chosenRecord,
        current: nextEntry,
        past: retainHistoryEntries([
          ...chosenRecord.past,
          { operation: popped.operation, entry: currentEntry, seq },
        ]),
        forward: chosenRecord.forward.slice(0, -1),
        updatedAt: nowTimestamp(now),
      }
    : {
        ...chosenRecord,
        current: nextEntry,
        past: chosenRecord.past.slice(0, -1),
        forward: [
          ...chosenRecord.forward,
          { operation: popped.operation, entry: currentEntry, seq },
        ],
        updatedAt: nowTimestamp(now),
      };
  return {
    historyByChr: {
      ...normalizedMap,
      [chosenChr]: nextRecord,
    },
    changed: true,
    targetChrName: chosenChr,
    nextEntry,
    operation: popped.operation,
  };
}

export function rollbackFinalPathHistory(historyByChr, options = {}) {
  return moveFinalPathHistory(historyByChr, "past", options);
}

export function restoreFinalPathHistoryRollback(historyByChr, options = {}) {
  return moveFinalPathHistory(historyByChr, "forward", options);
}

export function resetFinalPathHistory(
  historyByChr,
  { chrName = "", chrNames = [], currentByChr = {}, now = Date.now() } = {},
) {
  let nextMap = normalizeFinalPathHistoryByChr(historyByChr);
  const targets = resolveTargetChrNames({ chrName, chrNames });
  const restoredEntriesByChr = {};
  let changed = false;
  targets.forEach((name) => {
    const record = nextMap[name];
    if (!record) {
      return;
    }
    const currentEntry = resolveLiveEntry(currentByChr, name, record.current);
    const defaultEntry = cloneFinalPathEntryForHistory(record.defaultEntry, name);
    if (!defaultEntry || areFinalPathHistoryEntriesEqual(currentEntry, defaultEntry, name)) {
      return;
    }
    const committed = commitFinalPathHistoryOperation(nextMap, {
      chrName: name,
      beforeEntry: currentEntry,
      afterEntry: defaultEntry,
      operation: { kind: "reset" },
      now,
    });
    if (committed.changed) {
      nextMap = committed.historyByChr;
      restoredEntriesByChr[name] = defaultEntry;
      changed = true;
    }
  });
  return {
    historyByChr: nextMap,
    changed,
    restoredEntriesByChr,
  };
}

export function resolveFinalPathHistoryStatus(assembly, { chrNames = [] } = {}) {
  const normalizedMap = normalizeFinalPathHistoryByChr(assembly?.finalPathHistoryByChr);
  const targets = resolveTargetChrNames({ chrNames });
  let undoChrName = "";
  let undoOperation = null;
  let undoSeq = -1;
  let redoChrName = "";
  let redoOperation = null;
  let redoSeq = -1;
  let canReset = false;

  targets.forEach((name) => {
    const record = normalizedMap[name];
    if (!record) {
      return;
    }
    if (record.past.length) {
      const top = record.past[record.past.length - 1];
      if (Number(top?.seq || 0) >= undoSeq) {
        undoSeq = Number(top?.seq || 0);
        undoChrName = name;
        undoOperation = top.operation;
      }
    }
    if (record.forward.length) {
      const top = record.forward[record.forward.length - 1];
      if (Number(top?.seq || 0) >= redoSeq) {
        redoSeq = Number(top?.seq || 0);
        redoChrName = name;
        redoOperation = top.operation;
      }
    }
    const liveEntry = resolveLiveEntry(assembly?.finalPathByChr, name, record.current);
    if (!areFinalPathHistoryEntriesEqual(liveEntry, record.defaultEntry, name)) {
      canReset = true;
    }
  });

  return {
    canUndo: Boolean(undoOperation),
    canRedo: Boolean(redoOperation),
    canReset,
    undoOperation,
    redoOperation,
    undoChrName,
    redoChrName,
    targetChrNames: targets,
  };
}

function formatTemplate(template, vars = {}) {
  return String(template || "").replace(/\{(\w+)\}/g, (_match, key) => String(vars[key] ?? ""));
}

export function formatFinalPathHistoryOperation(operation, i18n) {
  const normalized = normalizeFinalPathHistoryOperation(operation);
  const historyI18n = i18n?.finalPathHistory || {};
  if (!normalized) {
    return String(historyI18n.operationFallback || "Final Path edit");
  }
  const template = historyI18n.operations?.[normalized.kind]
    || historyI18n.operationFallback
    || "Final Path edit";
  return formatTemplate(template, {
    target: normalized.target || String(historyI18n.targetFallback || "segment"),
    count: normalized.count || 1,
  });
}

export function formatFinalPathHistoryActionLabel(template, operation, i18n) {
  return formatTemplate(template, {
    action: formatFinalPathHistoryOperation(operation, i18n),
  });
}
