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
  return {
    user,
    direct,
    self,
    working,
    comparison: self
      ? working
      : en
        ? "External comparison reference"
        : "外部比较参考",
    baseline: direct
      ? en
        ? "Input backbone (LGZ repair not run)"
        : "输入骨架（未运行 LGZ 修补）"
      : "LGZ",
    targetOrder: user ? entry.target_order || [] : [],
    sequenceAvailable: backbone?.fasta_available !== false,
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
