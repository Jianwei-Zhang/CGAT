import { readProjectLibrary, partitionChoices, partitionAncestors, projectPartition } from "../../services/project-library.js";
import { readWorkspaceHistory, workspacePathIdentity } from "../../services/workspace-history.js";
import { defaultProjectName } from "../../services/project-session.js";
import { projectEntryBusy } from "../../services/project-drop-controller.js";
import { renderShellSelect, syncShellSelect } from "./shell-select-runtime.js";
import { animateAssemblyNavigationEnter } from "./app-motion.js";

export const ALL_PARTITIONS = "__all__";
export const assemblyNavigationVisible = state => state.activeRoute === "assembly";
const labels = state => state.locale === "en" ? {
  partition: "Project", project: "Assembly", chr: "Chr", all: "All assemblies", unassigned: "Unassigned",
  empty: "No assemblies in this project", chooseProject: "Choose assembly", chooseChr: "Choose chromosome", current: "Current assembly · outside this project",
  switchFailed: "Unable to switch. The current assembly has been kept.",
} : {
  partition: "项目", project: "组装", chr: "Chr", all: "全部组装", unassigned: "未分配",
  empty: "此项目暂无组装", chooseProject: "选择组装", chooseChr: "选择染色体", current: "当前组装 · 不在所选项目内",
  switchFailed: "切换失败，已保留当前组装。",
};
const escape = value => String(value ?? "").replaceAll("&", "&amp;").replaceAll("<", "&lt;").replaceAll(">", "&gt;").replaceAll('"', "&quot;");
const samePath = (a, b) => workspacePathIdentity(a) === workspacePathIdentity(b);

export function assemblyNavigationBusy(state) {
  return Boolean(projectEntryBusy(state) || state.assemblyNavigation?.busy || state.assembly?.loading || state.assembly?.bootstrapping || state.assembly?.mainViewHistory?.inFlight || state.assembly?.subviewRestoring);
}

export function buildAssemblyNavigationModel(state, library = readProjectLibrary(), records = readWorkspaceHistory()) {
  const copy = labels(state), currentPath = state.session?.workspacePath || "";
  const current = records.find(record => samePath(record.path, currentPath)) || { path: currentPath, projectName: state.session?.projectName };
  const ownPartition = projectPartition(library, current);
  const navigation = state.assemblyNavigation || {};
  let filter = samePath(navigation.workspacePath, currentPath) && navigation.partitionId != null ? navigation.partitionId : ownPartition;
  if (filter !== ALL_PARTITIONS && filter && !library.partitions.some(node => node.id === filter)) filter = ownPartition;
  const choices = partitionChoices(library);
  const partitions = [
    { value: ALL_PARTITIONS, label: copy.all }, { value: "", label: copy.unassigned },
    ...choices.map(node => ({ value: node.id, label: node.path, caption: node.name })),
  ].map(item => ({ ...item, selected: item.value === filter }));
  const allowed = new Set(filter && filter !== ALL_PARTITIONS
    ? choices.filter(node => partitionAncestors(library, node.id).some(parent => parent.id === filter)).map(node => node.id) : [""]);
  const within = record => filter === ALL_PARTITIONS || allowed.has(projectPartition(library, record));
  const all = currentPath && !records.some(record => samePath(record.path, currentPath)) ? [...records, current] : records;
  const name = record => (samePath(record.path, currentPath) && state.session?.projectName) || record.projectName || defaultProjectName(record.path);
  const candidates = all.filter(within).sort((a, b) => name(a).localeCompare(name(b), state.locale, { numeric: true }));
  const pathLabel = record => choices.find(node => node.id === projectPartition(library, record))?.path || copy.unassigned;
  const projects = candidates.map(record => ({ value: record.path, label: name(record), selected: samePath(record.path, currentPath), description: pathLabel(record) }));
  if (currentPath && !within(current)) projects.unshift({ value: currentPath, label: name(current), selected: true, description: copy.current });
  if (!candidates.length) projects.push({ value: "", label: copy.empty, disabled: true, selected: !currentPath });
  if (!projects.some(item => item.selected)) projects.unshift({ value: "", label: copy.chooseProject, selected: true, disabled: true });
  const chromosomes = (state.assembly?.chromosomes || []).map(chr => ({ value: chr.chrName, label: chr.chrName,
    selected: chr.chrName === state.assembly?.selectedChrName,
    description: `${Number(chr.ctgCount) || 0} Contigs · ${(Number(chr.placedBp || 0) / 1e6).toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 })} Mb`,
  }));
  if (!chromosomes.some(item => item.selected)) chromosomes.unshift({ value: "", label: copy.chooseChr, selected: true, disabled: true });
  const hasAssembly = Boolean(currentPath && state.session?.projectId);
  const currentScope = !hasAssembly ? "none" : chromosomes.some(chr => chr.selected && chr.value) ? "chromosome" : "assembly";
  return { copy, partitions, projects, chromosomes, filter, currentScope, busy: assemblyNavigationBusy(state) };
}

export function renderAssemblyNavigation(state) {
  const model = buildAssemblyNavigationModel(state);
  const field = (kind, id, text, options) => `<label class="assembly-navigation-field assembly-navigation-${kind}" for="${id}-toggle"><span class="assembly-navigation-label">${text}</span>${renderShellSelect(id, text, options, { bounded: true, keepOpenOnSelect: true })}</label>`;
  return `<div class="assembly-navigation" data-current-scope="${model.currentScope}" data-assembly-navigation ${assemblyNavigationVisible(state) ? "" : "hidden"}>
    ${field("partition", "assembly-partition-select", model.copy.partition, model.partitions)}
    ${field("project", "session-workspace-select", model.copy.project, model.projects)}
    ${field("chr", "assembly-chromosome-select", model.copy.chr, model.chromosomes)}
  </div>`;
}

const PICKER_MIN_CH = [7, 14, 7];
const PICKER_FALLBACK_WIDTHS = [70, 160, 70];
const PICKER_WEIGHTS = [1, 1.6, 0.8];

// WebKit can give an auto-sized flex button less room than its caption even
// without a max-width cap. Measure the glyphs, not the previously sized box.
function naturalPickerWidth(wrap) {
  const caption = wrap.querySelector?.("[data-shell-select-caption]");
  const toggle = wrap.querySelector?.("[data-shell-select-toggle]");
  const range = caption?.ownerDocument?.createRange?.();
  range?.selectNodeContents(caption);
  const textWidth = range?.getBoundingClientRect?.().width || caption?.scrollWidth || 0;
  if (!textWidth) return 0;
  const chrome = toggle?.offsetWidth - caption?.clientWidth;
  return Math.ceil(textWidth + (chrome >= 20 && chrome <= 60 ? chrome : 30)) + 2;
}

export function assemblyNavigationShouldStack({ width, routesWidth, toolsWidth, labelWidths = [], pickerMinWidths = PICKER_FALLBACK_WIDTHS }) {
  // Minimum trigger widths come from the rendered font, not selected-name lengths.
  return width < routesWidth + toolsWidth + [...labelWidths, ...pickerMinWidths].reduce((sum, value) => sum + value, 0) + 66;
}

export function computeAssemblyPickerWidths({
  availableWidth,
  naturalWidths = [],
  minWidths = PICKER_FALLBACK_WIDTHS,
  weights = PICKER_WEIGHTS,
}) {
  const count = naturalWidths.length;
  if (!count || !Number.isFinite(availableWidth) || availableWidth <= 0) {
    return naturalWidths.map(() => null);
  }
  const totalNatural = naturalWidths.reduce((sum, value) => sum + value, 0);
  // Leave all pickers uncapped whenever every full name fits comfortably.
  if (totalNatural <= availableWidth) {
    return naturalWidths.map(() => null);
  }

  // Water-filling: shorter pickers whose full name fits their weighted share
  // remain uncapped and donate spare room to longer pickers before compressing.
  const caps = Array(count).fill(null);
  const remaining = new Set(naturalWidths.map((_, index) => index));
  let budget = availableWidth;

  while (remaining.size > 0) {
    let weightSum = 0;
    for (const index of remaining) weightSum += weights[index] || 1;
    let settled = false;
    for (const index of [...remaining]) {
      const share = budget * ((weights[index] || 1) / weightSum);
      if (naturalWidths[index] <= share) {
        budget -= naturalWidths[index];
        remaining.delete(index);
        settled = true;
      }
    }
    if (!settled) break;
  }

  if (remaining.size === 0) return caps;

  const indices = [...remaining];
  const floorFor = index => Math.min(naturalWidths[index], minWidths[index] || 0);
  const floorSum = indices.reduce((sum, index) => sum + floorFor(index), 0);
  if (floorSum >= budget) {
    const denom = floorSum || indices.length;
    for (const index of indices) {
      const ratio = floorSum > 0 ? floorFor(index) / denom : 1 / denom;
      caps[index] = Math.max(24, Math.floor(budget * ratio));
    }
    return caps;
  }

  let surplus = budget - floorSum;
  const active = new Set(indices);
  while (active.size > 0) {
    let weightSum = 0;
    for (const index of active) weightSum += weights[index] || 1;
    let settled = false;
    for (const index of [...active]) {
      const floor = floorFor(index);
      const share = floor + surplus * ((weights[index] || 1) / weightSum);
      if (naturalWidths[index] <= share) {
        surplus -= naturalWidths[index] - floor;
        active.delete(index);
        settled = true;
      }
    }
    if (!settled) {
      for (const index of active) {
        const floor = floorFor(index);
        const share = floor + surplus * ((weights[index] || 1) / weightSum);
        caps[index] = Math.max(24, Math.floor(share));
      }
      break;
    }
  }
  return caps;
}

const bindings = new WeakMap();
const signatures = new WeakMap();
export function syncAssemblyNavigation(root, state) {
  const navigation = root.querySelector("[data-assembly-navigation]");
  if (!navigation) return;
  const wasHidden = Boolean(navigation.hidden);
  const visible = assemblyNavigationVisible(state);
  navigation.hidden = !visible;
  const nav = root.querySelector(".app-nav");
  nav?.classList.toggle("has-assembly-navigation", visible);
  if (!visible) {
    navigation.querySelectorAll("[data-shell-select-menu]").forEach(menu => menu.classList.add("is-hidden"));
    navigation.querySelectorAll("[data-shell-select-toggle]").forEach(button => button.setAttribute("aria-expanded", "false"));
    nav?.classList.remove("is-assembly-nav-stacked");
    return;
  }
  const model = buildAssemblyNavigationModel(state);
  if (navigation.dataset.currentScope !== model.currentScope) navigation.dataset.currentScope = model.currentScope;
  for (const [id, title, options] of [["assembly-partition-select", model.copy.partition, model.partitions],
    ["session-workspace-select", model.copy.project, model.projects], ["assembly-chromosome-select", model.copy.chr, model.chromosomes]]) {
    const select = navigation.querySelector(`#${id}`);
    if (!select) continue;
    const signature = JSON.stringify(options);
    if (signatures.get(select) !== signature) {
      select.innerHTML = options.map(item => `<option value="${escape(item.value)}" ${item.selected ? "selected" : ""} ${item.disabled ? "disabled" : ""}${item.caption != null ? ` data-caption="${escape(item.caption)}"` : ""}${item.description ? ` data-description="${escape(item.description)}"` : ""}>${escape(item.label)}</option>`).join("");
      signatures.set(select, signature);
    }
    select.setAttribute("aria-label", title);
    const selected = options.find(item => item.selected);
    // The picker changes its native value before the switch is saved/accepted.
    // Keep the displayed caption on the committed selection, including after a failed switch.
    if (selected && select.value !== selected.value) select.value = selected.value;
    select.setAttribute("data-app-tooltip", selected?.label || title);
    select.closest("label")?.querySelector(".assembly-navigation-label")?.replaceChildren(title);
    select.disabled = model.busy || (id === "assembly-chromosome-select" && !state.assembly?.chromosomes?.length);
    syncShellSelect(select);
  }
  bindings.get(root)?.layout();
  if (wasHidden && visible) {
    animateAssemblyNavigationEnter(navigation);
  }
}

export function bindAssemblyNavigation(root, store, { flush, switchWorkspace, selectChromosome, refresh, notice }) {
  bindings.get(root)?.dispose();
  const navigation = root.querySelector("[data-assembly-navigation]");
  if (!navigation) return;
  const cleanups = [];
  const on = (node, type, callback) => { if (!node) return; node.addEventListener(type, callback); cleanups.push(() => node.removeEventListener(type, callback)); };
  const sync = () => syncAssemblyNavigation(root, store.getState());
  const patch = value => store.setState({ assemblyNavigation: { ...store.getState().assemblyNavigation, ...value } });
  const run = async action => {
    const initial = store.getState();
    if (!assemblyNavigationVisible(initial) || assemblyNavigationBusy(initial)) { sync(); return; }
    patch({ busy: true }); sync();
    try {
      await flush();
      const current = store.getState();
      if (current.activeRoute !== "assembly" || !samePath(current.session.workspacePath, initial.session.workspacePath)
        || current.session.projectId !== initial.session.projectId) return;
      await action();
    } catch (error) { await notice(`${labels(store.getState()).switchFailed}\n${String(error?.message || error)}`); }
    finally { patch({ busy: false }); sync(); }
  };
  const partition = navigation.querySelector("#assembly-partition-select");
  on(partition, "change", () => {
    if (!assemblyNavigationVisible(store.getState()) || assemblyNavigationBusy(store.getState())) { sync(); return; }
    patch({ partitionId: partition.value, workspacePath: store.getState().session.workspacePath });
    sync();
  });
  const project = navigation.querySelector("#session-workspace-select");
  on(project, "change", async () => {
    const path = project.value;
    if (!path || samePath(path, store.getState().session?.workspacePath)) { sync(); return; }
    // Revalidate the selection against fresh history/partition state before starting I/O.
    const model = buildAssemblyNavigationModel(store.getState());
    if (!model.projects.some(item => item.value === path && !item.disabled)) { sync(); return; }
    await run(async () => {
      const changed = await switchWorkspace(path);
      if (changed === false) return;
      patch({ partitionId: null, workspacePath: store.getState().session.workspacePath });
      refresh();
    });
  });
  const chromosome = navigation.querySelector("#assembly-chromosome-select");
  on(chromosome, "change", async () => {
    const name = chromosome.value;
    if (!name || name === store.getState().assembly?.selectedChrName || !store.getState().assembly?.chromosomes?.some(chr => chr.chrName === name)) { sync(); return; }
    await run(() => {
      if (store.getState().assembly?.chromosomes?.some(chr => chr.chrName === name)) return selectChromosome(name);
    });
  });
  const view = root.ownerDocument?.defaultView;
  const nav = root.querySelector(".app-nav");
  const layout = () => {
    if (!nav?.getBoundingClientRect || !assemblyNavigationVisible(store.getState())) return;
    const style = view?.getComputedStyle?.(nav);
    const width = nav.clientWidth - (parseFloat(style?.paddingLeft) || 10) - (parseFloat(style?.paddingRight) || 10);
    const brandEl = nav.querySelector(".app-brand");
    const brandWidth = brandEl?.classList?.contains?.("app-brand") ? (brandEl.getBoundingClientRect?.().width || 0) : 0;
    const routesWidth = (nav.querySelector(".route-nav")?.getBoundingClientRect().width || 0)
      + (brandWidth > 0 ? brandWidth + 12 : 0);
    const toolsWidth = nav.querySelector(".nav-session-controls")?.getBoundingClientRect().width || 0;
    const labelWidths = [...navigation.querySelectorAll(".assembly-navigation-label")]
      .map(label => Math.ceil(Math.max(label.scrollWidth || 0, label.getBoundingClientRect?.().width || 0)));
    const pickerMinWidths = [...navigation.querySelectorAll("[data-shell-select-toggle]")].map((button, index) => {
      const computed = view?.getComputedStyle?.(button);
      const minimum = computed?.minWidth || "";
      const explicitMin = parseFloat(minimum.replace(/^min\(\s*/, ""));
      if (Number.isFinite(explicitMin) && explicitMin > 0) return explicitMin;
      const fontSize = parseFloat(computed?.fontSize);
      if (Number.isFinite(fontSize) && fontSize > 0) {
        return Math.round(fontSize * 0.65 * (PICKER_MIN_CH[index] || 7)) + 30;
      }
      return PICKER_FALLBACK_WIDTHS[index] || 70;
    });
    const resolvedMins = pickerMinWidths.length === 3 ? pickerMinWidths : PICKER_FALLBACK_WIDTHS;
    const stacked = assemblyNavigationShouldStack({
      width,
      routesWidth,
      toolsWidth,
      labelWidths,
      ...(pickerMinWidths.length === 3 ? { pickerMinWidths } : {}),
    });
    nav.classList.toggle("is-assembly-nav-stacked", stacked);

    const selectWraps = [...navigation.querySelectorAll("[data-shell-select]")];
    if (selectWraps.length !== 3) return;
    const naturalWidths = selectWraps.map(naturalPickerWidth);
    if (naturalWidths.every(value => value > 0)) {
      const labelSum = labelWidths.reduce((sum, value) => sum + value, 0);
      const pillAvailable = stacked ? width : Math.max(0, width - routesWidth - toolsWidth - 24);
      const pickerBudget = Math.max(0, pillAvailable - labelSum - 72);
      const caps = computeAssemblyPickerWidths({
        availableWidth: pickerBudget,
        naturalWidths,
        minWidths: resolvedMins,
        weights: PICKER_WEIGHTS,
      });
      selectWraps.forEach((wrap, index) => {
        wrap.style?.setProperty?.("--assembly-picker-width", `${naturalWidths[index]}px`);
        if (caps[index] != null) wrap.style?.setProperty?.("--assembly-picker-cap", `${caps[index]}px`);
        else wrap.style?.removeProperty?.("--assembly-picker-cap");
      });
    } else {
      selectWraps.forEach(wrap => {
        wrap.style?.removeProperty?.("--assembly-picker-width");
        wrap.style?.removeProperty?.("--assembly-picker-cap");
      });
    }
  };
  let observer;
  if (view?.ResizeObserver && nav) {
    observer = new view.ResizeObserver(layout);
    observer.observe(nav);
    const routeNav = nav.querySelector?.(".route-nav");
    if (routeNav) observer.observe(routeNav);
    const tools = nav.querySelector?.(".nav-session-controls");
    if (tools) observer.observe(tools);
  }
  on(view, "resize", layout);
  on(root.ownerDocument?.fonts, "loadingdone", layout);
  const dispose = () => { observer?.disconnect(); cleanups.splice(0).forEach(fn => fn()); bindings.delete(root); };
  bindings.set(root, { layout, dispose });
  sync();
  return dispose;
}
