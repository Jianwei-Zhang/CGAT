// Package keys (including `lgz`) identify immutable versions, not display roles.
export function backboneRoles(backbone, locale = "en") {
  const entry = backbone?.entry;
  const user = entry?.backbone_mode === "user_supplied";
  const en = locale === "en",
    direct = user && entry.entry_mode === "C";
  const self = user && entry.reference_mode === "self_backbone";
  const working = user
    ? en
      ? "Initial backbone"
      : "初始骨架"
    : en
      ? "Reference"
      : "参考";
  const donorDatasets = user && Array.isArray(entry?.donor_datasets)
    ? entry.donor_datasets.filter((item) => typeof item === "string" && item.trim())
    : [];
  const comparisonLabel = user ? String(entry?.comparison?.label || "").trim() : "";
  return {
    user,
    direct,
    donorLgz: user && !direct,
    modeCode: user ? (direct ? "C" : "B") : "A",
    self,
    working,
    comparison: self
      ? working
      : en
        ? "External comparison reference"
        : "外部比较参考",
    comparisonLabel,
    donorDatasets,
    donorCount: donorDatasets.length,
    baseline: direct
      ? en
        ? "Input backbone (LGZ repair not run)"
        : "输入骨架（未运行 LGZ 修补）"
      : "LGZ",
    targetOrder: user ? entry.target_order || [] : [],
    sequenceAvailable: backbone?.fasta_available !== false,
  };
}

export function describePackageEntryPresentation(summary, backbone, locale = "en") {
  const en = locale === "en";
  const roles = backboneRoles(backbone, locale);
  const entryMode = summary?.entryMode || null;
  let entryBadge = null;
  if (entryMode === "reference_lgz") {
    entryBadge = {
      mode: "A",
      className: "is-entry-mode is-mode-a",
      label: en ? "Mode A · Reference-guided · LGZ" : "Mode A · 参考引导 · LGZ",
    };
  } else if (entryMode === "backbone_lgz") {
    entryBadge = {
      mode: "B",
      className: "is-entry-mode is-mode-b",
      label: en ? "Mode B · User backbone · LGZ" : "Mode B · 自备骨架 · LGZ",
    };
  } else if (entryMode === "backbone_direct") {
    entryBadge = {
      mode: "C",
      className: "is-entry-mode is-direct is-mode-c",
      label: en ? "Mode C · Direct backbone (no LGZ)" : "Mode C · 自备骨架直通（未运行 LGZ）",
    };
  } else if (entryMode === "manual" && summary?.hasExplicitSummary) {
    entryBadge = {
      mode: "manual",
      className: "is-entry-mode is-manual",
      label: en ? "Local assembly" : "本地组装",
    };
  }

  const donorCount = Number.isInteger(summary?.donorCount) && summary.donorCount > 0
    ? summary.donorCount
    : (entryMode === "backbone_lgz" && roles.donorCount > 0 ? roles.donorCount : 0);
  const donorBadge = entryMode === "backbone_lgz" && donorCount > 0
    ? {
        count: donorCount,
        label: en ? `${donorCount} donor${donorCount === 1 ? "" : "s"}` : `${donorCount} 个供体组装`,
        tooltip: en
          ? `${donorCount} explicit donor assembly dataset(s) (--ds) mapped onto the user backbone`
          : `${donorCount} 个显式供体组装数据集（--ds）映射至自备骨架参与 LGZ 修补`,
      }
    : null;

  const isUserBackboneMode = entryMode === "backbone_lgz" || entryMode === "backbone_direct";
  const referenceMode = summary?.referenceMode || (roles.user ? (roles.self ? "self_backbone" : "external") : null);
  const rawCmpLabel = String(summary?.comparisonLabel || (referenceMode === "external" ? roles.comparisonLabel : "") || "").trim();
  let comparisonBadge = null;
  if (isUserBackboneMode && referenceMode === "external") {
    comparisonBadge = {
      isExternal: true,
      label: rawCmpLabel
        ? (en ? `External ref: ${rawCmpLabel}` : `外部参考：${rawCmpLabel}`)
        : (en ? "External comparison" : "外部参考对照"),
      tooltip: en
        ? "External comparison genome (--ref), independent of the working backbone axis"
        : "外部比较参考基因组（--ref），独立于自备骨架工作坐标轴",
    };
  } else if (isUserBackboneMode && referenceMode === "self_backbone") {
    comparisonBadge = {
      isExternal: false,
      label: en ? "Self-backbone axis" : "自身骨架对照",
      tooltip: en
        ? "Self-backbone coordinate comparison (not external validation)"
        : "自身骨架坐标对照（非外部独立验证）",
    };
  }

  return {
    entryBadge,
    donorBadge,
    comparisonBadge,
  };
}
export function projectBackbone(state) {
  const pe = state?.projectExport,
    session = state?.session;
  if (
    pe?.grtProjectView?.recipe?.schemaVersion &&
    pe.projectId === session?.projectId &&
    pe.workspacePath === session?.workspacePath
  )
    return pe.grtProjectView.backbone;
  return state?.assembly?.grtProjectView?.backbone;
}
const memo = new WeakMap();
export function assemblyBackboneLabels(base, backbone, locale) {
  const r = backboneRoles(backbone, locale);
  if (!r.user) return base;
  let variants = memo.get(base);
  if (!variants) memo.set(base, (variants = new Map()));
  if (variants.has(r.direct)) return variants.get(r.direct);
  const en = locale === "en",
    sub = base.subview,
    tools = sub.tools;
  const anchorManager = { ...tools.anchorManager, sourceRef: r.working };
  const labels = {
    ...base,
    workingAxis: r.working,
    subview: {
      ...sub,
      window: { ...sub.window, ref: r.working },
      tools: {
        ...tools,
        anchorManager,
        compositionManager: {
          ...tools.compositionManager,
          sources: { ...tools.compositionManager.sources, ref: r.working },
        },
      },
    },
  };
  if (r.direct) {
    const restore = en
      ? "Restore the delivered Final Path, including accepted refinement."
      : "恢复交付的 Final Path，保留已接纳的精修。";
    labels.page = {
      ...base.page,
      finalPathRestoreGrtBaseline: r.baseline,
      finalPathRestoreGrtBaselineHint: restore,
      finalPathRestoreGrtBaselineCurrent: en
        ? "Already using the delivered path."
        : "当前已是交付路径。",
      phasedTrackGrtNoticeTitle: r.baseline,
      phasedTrackGrtNoticeMessage: en
        ? "The delivered path is unavailable on phased tracks."
        : "分型轨道不显示交付路径。",
    };
    labels.runtime = {
      ...base.runtime,
      finalPathGrtBaselineConfirm: en
        ? "Replace Final Path edits for {chrName} with the delivered path?"
        : "用交付路径覆盖 {chrName} 的 Final Path 编辑？",
    };
    labels.grt = {
      ...base.grt,
      title: r.baseline,
      sourceCards: en ? "Source cards" : "来源卡片",
      grtFinalPathAnchor: r.working,
    };
    labels.grtResult = {
      ...base.grtResult,
      resultName: r.working,
      showResult: r.baseline,
      showResultHint: r.baseline,
      resultPath: r.working,
      gapLabel: en ? "Structural gap" : "结构缺口",
      noMainIntervals: en
        ? "No input-backbone interval on this track"
        : "当前轨道无输入骨架区间",
      noSubviewLinks: en
        ? "No backbone connection in this view"
        : "当前视图无骨架连接",
    };
    Object.assign(anchorManager, {
      sourceGrt: r.working,
      grtReadOnly: r.baseline,
    });
  }
  variants.set(r.direct, labels);
  return labels;
}

export function previewBackbone(state) {
  const preview = state?.projectPreview,
    session = state?.session;
  if (
    preview?.key &&
    preview.key ===
      JSON.stringify([session?.workspacePath, session?.projectId]) &&
    preview.backbone
  )
    return preview.backbone;
  return projectBackbone(state);
}
