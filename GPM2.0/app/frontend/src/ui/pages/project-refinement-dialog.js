import { projectIcon } from "./project-icons.js";
import { renderBackboneComparison } from "./backbone-comparison-view.js";

const labels = {
  zh: {
    previous: "上一个工具", next: "下一个工具", close: "关闭", version: "版本信息", decisions: "采用情况",
    jump: "在装配页查看当前应用结果所在的 Final Path",
    mismatch: "版本身份不匹配", projection: "染色体统计", chromosomes: "涉及染色体",
    versionHint: "下表列出该工具版本的全部染色体，不代表项目当前组装。采用数按项目历史记录统计。",
    gapHint: "仅列出已闭合的 Gap。“当前采用”表示项目正在使用该结果。",
    telHint: "仅列出成功延伸的端粒。“当前采用”表示项目正在使用该结果。",
    manualHint: "仅列出本批次成功的结果。导入时采用的结果目前可能已被替换或撤销。",
    failed: "无法读取工具结果。", raw: "原始信息", other: "其他",
    tiers: { multi_molecule: "多分子支持", single_molecule_best: "单分子最优支持", tool_native_read_support: "工具原生读段支持", high: "高", medium: "中", low: "低" },
    reasons: { verified_terminal_addition: "端粒延伸已验证", accepted: "已接受", closed: "已闭合", extended: "已延伸" },
    gap: "Gap 精修", tel: "端粒精修", history: "项目采用过", active: "当前采用", imported: "导入时采用",
    yes: "是", no: "否", end: "位置", left: "左端", right: "右端", extension: "延伸长度 (bp)",
    support: "支持等级", patch: "补丁长度 (bp)", note: "说明", locus: "位点", run: "运行编号",
  },
  en: {
    previous: "Previous tool", next: "Next tool", close: "Close", version: "Version information", decisions: "Adoption details",
    jump: "View this applied result in Assembly → Final Path",
    mismatch: "Version identity mismatch", projection: "Chromosome statistics", chromosomes: "Affected chromosomes",
    versionHint: "This table shows the tool’s output, not the current assembly. Adoption counts include past selections.",
    gapHint: "Only closed gaps are listed. “In use” marks results in the current assembly.",
    telHint: "Only successful telomere extensions are listed. “In use” marks results in the current assembly.",
    manualHint: "Only successful results from this batch are listed. A result adopted at import may no longer be in use.",
    failed: "Unable to load the tool result.", raw: "Original details", other: "Other",
    tiers: { multi_molecule: "Multiple molecules", single_molecule_best: "Best single molecule", tool_native_read_support: "Native read support", high: "High", medium: "Medium", low: "Low" },
    reasons: { verified_terminal_addition: "Verified telomere extension", accepted: "Accepted", closed: "Closed", extended: "Extended" },
    gap: "Gap closure", tel: "Telomere extension", history: "Previously adopted", active: "In use", imported: "Adopted at import",
    yes: "Yes", no: "No", end: "End", left: "Left", right: "Right", extension: "Extension (bp)",
    support: "Support tier", patch: "Patch length (bp)", note: "Note", locus: "Locus", run: "Run ID",
  },
};

function resultTable(title, headers, rows, { text, escape, jumpTargets }, canJump) {
  const chromosome = (chr, index) => {
    if (!chr || !canJump(chr, index)) return escape(chr || "—");
    jumpTargets.add(chr);
    return `<button type="button" class="ref-result-jump" data-ref-jump="${escape(chr)}"
      data-app-tooltip="${text.jump}" aria-label="${escape(chr)} · ${text.jump}">${escape(chr)}${projectIcon("arrow")}</button>`;
  };
  return `<section><div class="project-section-divider"><h3>${escape(title)}</h3></div><div class="ref-result-table"><table aria-label="${escape(title)}">
    <thead><tr>${headers.map(h => `<th scope="col">${escape(h)}</th>`).join("")}</tr></thead>
    <tbody>${rows.map(([first, ...rest], index) => `<tr><th scope="row">${chromosome(first, index)}</th>${rest.map(value => `<td>${escape(value ?? "—")}</td>`).join("")}</tr>`).join("")}</tbody>
  </table></div></section>`;
}

function candidateTable(family, records, batch, title, ctx) {
  const { text, copy, number, escape } = ctx;
  const manual = Boolean(batch);
  const tel = family === "tel";
  const headers = [copy.recordHeaders[0], ...(tel ? [text.end, text.extension, text.support] : [text.locus, text.patch]), manual ? text.imported : text.active];
  const originals = new Map();
  function translated(value, dictionary) {
    if (!value) return "";
    if (Object.hasOwn(dictionary, value)) return dictionary[value];
    if (!originals.has(value)) originals.set(value, originals.size + 1);
    return `${text.other} [${originals.get(value)}]`;
  }
  const rows = records.map(({ locus, candidate }) => {
    const proof = candidate.proof || {};
    const applied = manual ? (locus.appliedTool ? locus.appliedTool === candidate.tool : null) : candidate.applied;
    const side = proof.side || locus.side || ({ tel_left: "L", tel_right: "R" })[locus.kind] || /^tel:.+:([LR])$/.exec(locus.slot)?.[1];
    const position = side === "L" ? text.left : side === "R" ? text.right : "—";
    const values = tel
      ? [position, number(proof.accepted_delta_bp ?? candidate.patchLengthBp), translated(proof.support_tier || proof.tel_evidence?.support_tier, text.tiers) || "—"]
      : [proof.gap_id || locus.locusId || locus.slot, number(candidate.patchLengthBp ?? proof.patch?.length)];
    return [locus.chr, ...values, applied === true ? text.yes : applied === false ? text.no : "—", translated(candidate.reason || proof.reason, text.reasons)];
  });
  headers.push(text.note);
  // Omit optional columns with no reported values rather than filling the table with dashes.
  for (let i = headers.length - 1; i >= 2; i--) {
    if (rows.some(row => row[i] && row[i] !== "—")) continue;
    headers.splice(i, 1);
    rows.forEach(row => row.splice(i, 1));
  }
  const notes = originals.size ? `<details><summary>${text.raw}</summary><ol>${[...originals.keys()].map(value => `<li>${escape(value)}</li>`).join("")}</ol></details>` : "";
  return resultTable(title, headers, rows, ctx, (_, index) => {
    const { locus, candidate } = records[index];
    if (manual) return locus.adoptionState === "active" && locus.activeTool === candidate.tool
      && batch.resultSha256 && locus.activeResultSha256 === batch.resultSha256;
    return candidate.applied === true && (!locus.activeCandidateId || locus.activeCandidateId === candidate.candidateId);
  }) + notes;
}

function renderVersion(data, active, ctx) {
  const { locale, text, copy, number, escape } = ctx;
  const chromosomes = data.chromosomes.map(c => [c.chr, number(c.bp), number(c.segments), number(c.gapSegments)]);
  const decisions = Object.entries(data.decisions || {}).map(([key, count]) => {
    const label = Object.hasOwn(copy.selectionReasons, key) ? copy.selectionReasons[key] : `${text.other} (${key})`;
    return `<li>${escape(label)}: ${number(count)}</li>`;
  }).join("");
  return `${resultTable(text.projection, copy.recordHeaders, chromosomes, ctx, chr => active.has(chr))}
    ${decisions ? `<details><summary>${text.decisions}</summary><ul>${decisions}</ul></details>` : ""}
    ${renderBackboneComparison(data.backbone, locale, escape)}
    <details><summary>${text.version}</summary><code>${escape(data.versionId)}</code>
      ${data.runId ? `<p>${text.run}: ${escape(data.runId)}</p>` : ""}</details>`;
}

function renderRow(row, group, ctx) {
  const { copy, text, escape, number } = ctx;
  const manual = group.kind === "manual-imported";
  const title = row.family === "tel" ? text.tel : text.gap;
  const adopted = row.version ? text.history : text.active;
  const hint = row.version ? text.versionHint : manual ? text.manualHint : row.family === "tel" ? text.telHint : text.gapHint;
  const metric = (label, value) => `<div><dt>${escape(label)}</dt><dd>${escape(value)}</dd></div>`;
  return `<dl class="ref-result-metrics">
    ${metric(copy.tableColumns[3], `${number(row.filled)} / ${number(row.total)}`)}
    ${row.adopted != null ? metric(adopted, number(row.adopted)) : ""}
    ${metric(text.chromosomes, row.chromosomes.length ? number(new Set(row.chromosomes).size) : "—")}
  </dl>
  <p class="ref-result-hint">${hint}</p>
  ${row.version ? `<div data-ref-version><p role="status">${copy.loadingVersion}</p></div>`
    : candidateTable(row.family, row.records, group.batch, title, ctx)}`;
}

// Keep the modal out of the page render cycle: neither loading nor switching a
// result should rebuild Home, scroll the table, or modify project state.
export function openRefinementDialog({ trigger, store, entries, identity, copy, locale, escape, isCurrent, loadVersion, versionChromosomes, jump }) {
  const doc = trigger.ownerDocument;
  let index = entries.findIndex(entry => entry.key === trigger.dataset.refinementResult);
  if (index < 0 || !doc || doc.querySelector("dialog.ref-result-dialog[open]")) return;
  const text = labels[locale === "en" ? "en" : "zh"];
  const counts = new Intl.NumberFormat(locale === "en" ? "en-US" : "zh-CN");
  const number = value => Number.isFinite(value) ? counts.format(value) : "—";
  const jumpTargets = new Set();
  const ctx = { copy, locale, text, number, escape, jumpTargets };
  const dialog = doc.createElement("dialog");
  dialog.className = "project-catalog-dialog ref-result-dialog";
  dialog.setAttribute("aria-labelledby", "ref-result-title");
  const control = (action, icon) => `<button type="button" data-ref-nav="${action}" aria-label="${text[action]}" data-app-tooltip="${text[action]}">${projectIcon(icon)}</button>`;
  dialog.innerHTML = `<header class="project-catalog-dialog-head"><div class="ref-result-heading">
    <h3 id="ref-result-title" aria-live="polite"></h3><span data-ref-kind></span><span data-ref-source></span></div><div class="ref-result-controls">
    ${entries.length > 1 ? `${control("previous", "previous")}<span data-ref-index></span>${control("next", "chevron")}` : ""}
    ${control("close", "close")}</div></header><div class="ref-result-body" tabindex="0"></div>`;
  const body = dialog.querySelector(".ref-result-body");
  let request = 0;
  async function show() {
    const token = ++request;
    jumpTargets.clear();
    const { group, row } = entries[index];
    const { version, tool, family } = row;
    dialog.querySelector("h3").textContent = tool;
    const badge = dialog.querySelector("[data-ref-kind]");
    badge.className = `project-refinement-kind-badge is-kind-${family}`;
    badge.textContent = copy.familyLabels[family];
    dialog.querySelector("[data-ref-source]").textContent = [group.headerTitle,
      version ? `#${version.id.slice(0, 12)}` : group.batchShort].filter(Boolean).join(" · ");
    if (entries.length > 1) dialog.querySelector("[data-ref-index]").textContent = `${index + 1} / ${entries.length}`;
    body.innerHTML = renderRow(row, group, ctx);
    body.scrollTop = 0;
    if (!version) return;
    const output = body.querySelector("[data-ref-version]");
    const current = () => token === request && dialog.open && isCurrent(store.getState());
    try {
      const data = await loadVersion({ ...identity, versionId: version.id, tool: version.tool, stateOrLocale: locale });
      if (!current()) return;
      if (data?.versionId !== version.id || data.tool !== version.tool || !Array.isArray(data.chromosomes)) throw new Error(text.mismatch);
      output.innerHTML = renderVersion(data, versionChromosomes(version), ctx);
    } catch (error) {
      if (!current()) return;
      const message = error?.message || String(error);
      output.innerHTML = message === text.mismatch ? `<p role="alert">${text.mismatch}</p>`
        : `<p role="alert">${text.failed}</p><details><summary>${text.raw}</summary>${escape(message)}</details>`;
    }
  }
  function close() {
    if (!dialog.isConnected) return;
    request++;
    unsubscribe();
    if (dialog.open) dialog.close();
    dialog.remove();
    if (trigger.isConnected && isCurrent(store.getState())) trigger.focus({ preventScroll: true });
  }
  const unsubscribe = store.subscribe(next => { if (!isCurrent(next)) close(); });
  dialog.addEventListener("cancel", event => { event.preventDefault(); close(); });
  dialog.addEventListener("close", close);
  dialog.addEventListener("click", event => {
    const chr = event.target.closest("[data-ref-jump]")?.dataset.refJump;
    if (chr) {
      if (!dialog.open || !jumpTargets.has(chr) || !isCurrent(store.getState())) return;
      close();
      jump(chr);
      return;
    }
    const action = event.target.closest("[data-ref-nav]")?.dataset.refNav;
    if (action === "close") return close();
    if (event.target === dialog) {
      const rect = dialog.getBoundingClientRect();
      if (event.clientX < rect.left || event.clientX > rect.right || event.clientY < rect.top || event.clientY > rect.bottom) close();
      return;
    }
    if (!action) return;
    index = (index + (action === "next" ? 1 : -1) + entries.length) % entries.length;
    void show();
  });
  doc.body.append(dialog);
  dialog.showModal();
  dialog.querySelector('[data-ref-nav="close"]').focus();
  void show();
}
