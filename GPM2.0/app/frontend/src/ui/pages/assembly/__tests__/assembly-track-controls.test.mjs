import {
  test,
  assert,
  readStylesheetTree,
  __testApplySupportDatasetSelection,
  __testSyncSupportDatasetSelection,
  renderAssemblyPage,
  createState,
  createStore,
  createSupportDsStorageMock,
} from "./tabs-semantics-harness.mjs";
import { getMessages } from "../../../i18n/index.js";
import {
  activateSubviewHistory,
  commitSubviewHistoryOperation,
  rollbackSubviewHistory,
} from "../subview-history-state.js";

test("main ctgs use hover-only outlines matching the Subview role colors", () => {
  const css = readStylesheetTree(new URL("../../../../styles/components.css", import.meta.url), "utf8");
  assert.match(css, /\.assembly-track-svg:not\(\.subview-track-svg\):not\(\.assembly-final-path-svg\) \.track-ctg-group:not\(\[data-main-anchor-segmented="1"\]\):not\(:has\(\.track-telomere-marker:hover, \.track-centromere-marker:hover\)\):hover > \.track-ctg\s*\{\s*stroke: #2e567f;\s*stroke-width: 1;\s*\}/);
  assert.match(css, /\.assembly-track-svg:not\(\.subview-track-svg\):not\(\.assembly-final-path-svg\) \.track-ctg-group:not\(\[data-main-anchor-segmented="1"\]\):not\(:has\(\.track-telomere-marker:hover, \.track-centromere-marker:hover\)\):hover > \.track-ctg\.is-companion\s*\{\s*stroke: #7c6440;\s*\}/);
  assert.match(css, /\.assembly-track-svg:not\(\.subview-track-svg\):not\(\.assembly-final-path-svg\) \.track-ctg-group:hover > \.track-reference-member\s*\{\s*stroke: #8e8e8e;\s*stroke-width: 1;\s*\}/);
  assert.match(css, /\.main-anchor-fragment-hit-zone\[data-main-fragment-role="primary"\]:hover \+ \.main-anchor-fragment-outline[\s\S]*?\{\s*stroke: #2e567f;/);
  assert.match(css, /\.main-anchor-fragment-hit-zone\[data-main-fragment-role="support"\]:hover \+ \.main-anchor-fragment-outline[\s\S]*?\{\s*stroke: #7c6440;/);
});

test("assembly main view renders v1-style collapsible menus with selectable presets and numeric track inputs", () => {
  const html = renderAssemblyPage(createState());

  assert.doesNotMatch(html, /assembly-v1-tool-strip/);
  assert.match(html, /assembly-track-inline-controls/);
  assert.doesNotMatch(html, /data-tool-menu="you-can"/);
  assert.doesNotMatch(html, /data-tool-menu="about-chr"/);
  assert.doesNotMatch(html, /搜索 Contig 名称或 ID/);
  assert.doesNotMatch(html, /打开 \/ 收起染色体列表/);
  assert.doesNotMatch(html, /查看当前 Contig/);
  assert.doesNotMatch(html, /id="assembly-print-view-button"/);
  assert.doesNotMatch(html, /id="assembly-export-chr-ctg-pmolecule-button"/);
  assert.doesNotMatch(html, /id="assembly-export-agp-button"/);
  assert.doesNotMatch(html, /Controls \/ 控件/);
  assert.match(html, /上轨长度 \(bp\)/);
  assert.match(html, /下轨长度 \(bp\)/);
  assert.doesNotMatch(html, /刻度间隔 \(kb\)/);
  assert.doesNotMatch(html, /view-display-settings/);
  assert.doesNotMatch(html, /data-view-tick-control|data-view-tick-interval/);
  assert.doesNotMatch(html, /data-track-combo-field="(?:minTickUnitKb|maxTickCount)"/);
  assert.ok(html.indexOf("上轨长度 ") < html.indexOf("下轨长度 "));
  assert.ok(html.indexOf("下轨长度 ") < html.indexOf("比对长度 (bp)"));
  assert.match(html, /比对长度 \(bp\)/);
  assert.match(html, /一致性 \(%\)/);
  assert.doesNotMatch(html.split('class="assembly-track-layout"')[0], /上轨数据集|下轨数据集/);
  assert.ok(html.indexOf("比对长度 (bp)") < html.indexOf("一致性 (%)"));

  assert.match(
    html,
    /<div class="assembly-track-combo" data-track-combo-field="supportDsCtgLen">/,
  );
  assert.match(
    html,
    /<div class="assembly-track-combo" data-track-combo-field="primaryDsCtgLen">/,
  );
  assert.match(
    html,
    /<input\s+id="assembly-track-support-ds-ctg-len"\s+class="assembly-track-combo-input"\s+type="text"\s+inputmode="numeric"\s+pattern="\[0-9\]\*"\s+value="0"\s+autocomplete="off"[^>]*>/,
  );
  assert.match(
    html,
    /<input\s+id="assembly-track-primary-ds-ctg-len"\s+class="assembly-track-combo-input"\s+type="text"\s+inputmode="numeric"\s+pattern="\[0-9\]\*"\s+value="0"\s+autocomplete="off"[^>]*>/,
  );
  assert.match(
    html,
    /<button type="button" class="assembly-track-combo-toggle" data-track-combo-toggle aria-label="打开上轨长度 \(bp\)候选值" aria-expanded="false" aria-controls="assembly-track-support-ds-ctg-len-menu">/,
  );
  assert.match(
    html,
    /<button type="button" class="assembly-track-combo-toggle" data-track-combo-toggle aria-label="打开下轨长度 \(bp\)候选值" aria-expanded="false" aria-controls="assembly-track-primary-ds-ctg-len-menu">/,
  );
  assert.match(html, /<div id="assembly-track-support-ds-ctg-len-menu" class="assembly-track-combo-menu is-hidden" role="listbox">/);
  assert.match(html, /data-track-combo-value="0"/);
  assert.match(html, /data-track-combo-value="1000"/);
  assert.match(html, /data-track-combo-value="10000"/);
  assert.match(html, /data-track-combo-value="100000"/);

  assert.match(html, /<span class="assembly-track-control-marker" aria-hidden="true">▾<\/span>/);
  assert.match(html, /data-track-combo-value="1000"/);
  assert.match(html, /data-track-combo-value="10000"/);


  assert.match(
    html,
    /<div class="assembly-track-combo" data-track-combo-field="alignmentLength">/,
  );
  assert.match(
    html,
    /<button type="button" class="assembly-track-combo-toggle" data-track-combo-toggle aria-label="打开比对长度 \(bp\)候选值" aria-expanded="false" aria-controls="assembly-track-alignment-length-menu">/,
  );
  assert.match(html, /<div id="assembly-track-alignment-length-menu" class="assembly-track-combo-menu is-hidden" role="listbox">/);
  assert.match(html, /data-track-combo-value="1000"/);
  assert.match(html, /data-track-combo-value="10000"/);
  assert.match(html, /data-track-combo-value="100000"/);
  assert.match(
    html,
    /<div class="assembly-track-combo" data-track-combo-field="minIdentityPct">/,
  );
  assert.match(
    html,
    /<button type="button" class="assembly-track-combo-toggle" data-track-combo-toggle aria-label="打开一致性 \(%\)候选值" aria-expanded="false" aria-controls="assembly-track-identity-pct-menu">/,
  );
  assert.match(html, /<div id="assembly-track-identity-pct-menu" class="assembly-track-combo-menu is-hidden" role="listbox">/);
  assert.match(
    html,
    /<input\s+id="assembly-track-identity-pct"\s+class="assembly-track-combo-input"\s+type="text"\s+inputmode="numeric"\s+pattern="\[0-9\]\*"\s+value="0"\s+autocomplete="off"[^>]*>/,
  );
  assert.match(html, /data-track-combo-value="0"/);
  assert.match(html, /data-track-combo-value="85"/);
  assert.match(html, /data-track-combo-value="90"/);
  assert.match(html, /data-track-combo-value="95"/);
  assert.doesNotMatch(html, /<datalist id="assembly-track-alignment-length-options">/);
  assert.doesNotMatch(html, /<datalist id="assembly-track-identity-pct-options">/);
  assert.doesNotMatch(html, /<datalist id="assembly-track-support-ds-ctg-len-options">/);
});

test("filter numeric presets and positive input values use the theme danger color in both Main and Local views", () => {
  for (const value of [0, 1, 1000, 12345]) {
    const html = renderAssemblyPage(createState({
      assembly: { trackView: { supportDsCtgLen: value, primaryDsCtgLen: value } },
    }));
    for (const id of ["assembly-track-support-ds-ctg-len", "assembly-track-primary-ds-ctg-len"]) {
      const input = html.match(new RegExp(`<input\\s+id="${id}"[^>]*>`))[0];
      assert.ok(input.includes(`value="${value}"`));
      assert.ok(input.includes(`data-track-nonzero="${value > 0}"`));
    }
  }
  for (const [alignmentVal, identityVal] of [[1, 0], [1000, 1], [10000, 85], [100000, 95]]) {
    const html = renderAssemblyPage(createState({
      assembly: {
        trackView: { alignmentLength: alignmentVal, minIdentityPct: identityVal },
        subviewTrackView: { alignmentLength: alignmentVal, minIdentityPct: identityVal },
        subview: {
          mode: "2-contig",
          summary: {
            mode: "2-contig",
            top: { role: "primary", contigId: 2 },
            bottom: { role: "primary", contigId: 5 },
          },
        },
      },
    }));
    for (const id of ["assembly-track-alignment-length", "subview-track-alignment-length"]) {
      const input = html.match(new RegExp(`<input\\s+id="${id}"[^>]*>`))[0];
      assert.ok(input.includes(`value="${alignmentVal}"`));
      assert.ok(input.includes(`data-track-nonzero="${alignmentVal > 0}"`));
    }
    for (const id of ["assembly-track-identity-pct", "subview-track-identity-pct"]) {
      const input = html.match(new RegExp(`<input\\s+id="${id}"[^>]*>`))[0];
      assert.ok(input.includes(`value="${identityVal}"`));
      assert.ok(input.includes(`data-track-nonzero="${identityVal > 0}"`));
    }
  }
  const css = readStylesheetTree(new URL("../../../../styles/components.css", import.meta.url), "utf8");
  for (const field of ["supportDsCtgLen", "primaryDsCtgLen", "alignmentLength", "minIdentityPct"]) {
    assert.match(css, new RegExp(`\\.assembly-track-combo\\[data-track-combo-field="${field}"\\] \\.assembly-track-combo-input\\[data-track-nonzero="true"\\]`));
    assert.match(css, new RegExp(`\\.assembly-track-combo\\[data-track-combo-field="${field}"\\] \\.assembly-track-combo-option:not\\(\\[data-track-combo-value="0"\\]\\)`));
  }
  assert.match(css, /color: var\(--danger, #b91c1c\);/);
});

test("main and local parameter explanations belong to label text, not input containers, in both languages", () => {
  for (const locale of ["zh", "en"]) {
    const labels = getMessages(locale, "assembly").trackControls;
    const state = createState({ assembly: {
      subview: {
        mode: "2-contig",
        summary: {
          mode: "2-contig",
          top: { role: "primary", contigId: 2 },
          bottom: { role: "primary", contigId: 5 },
        },
      },
    } });
    const html = renderAssemblyPage({ ...state, locale });
    for (const key of ["topTrackLengthHint", "bottomTrackLengthHint", "alignmentLengthHint", "identityHint"]) {
      assert.ok(labels[key]?.length > 0, key);
      const marker = `data-app-tooltip="${labels[key]}"`;
      const captions = [...html.matchAll(/<label for="([^"]+)" data-app-tooltip="[^"]+">/g)]
        .filter(([tag]) => tag.includes(marker));
      assert.equal(captions.length, key === "alignmentLengthHint" || key === "identityHint" ? 2 : 1, key);
      for (const [, id] of captions) assert.ok(html.includes(`id="${id}"`));
    }
    assert.equal((html.match(/<div class="assembly-track-inline-field"><label for=/g) || []).length, 6);
    const inputs = [...html.matchAll(/<input\s+id="(?:assembly|subview)-track-(?:support-ds-ctg-len|primary-ds-ctg-len|alignment-length|identity-pct)"[^>]*>/g)];
    assert.equal(inputs.length, 6);
    for (const [input] of inputs) assert.doesNotMatch(input, /data-app-tooltip|\stitle=/);
    const combos = [...html.matchAll(/<div class="assembly-track-combo"[^>]*>[\s\S]*?<\/div>/g)];
    assert.equal(combos.length, 6);
    for (const [combo] of combos) assert.doesNotMatch(combo, /data-app-tooltip|\stitle=/);
    assert.ok(html.includes(`data-app-tooltip="${labels.supportDatasetLengthRulesSettings}"`));
    assert.doesNotMatch(html, /辅助组装 Contig 长度/);
  }
});

test("advanced auxiliary length summary is tooltip-free while retaining accessible rule details", () => {
  for (const locale of ["zh", "en"]) {
    const labels = getMessages(locale, "assembly").trackControls;
    const state = createState({ assembly: { supportDsCtgLenRulesByChr: {
      Chr01: [
        { startBp: 1, endBp: 5_000_000, supportDsCtgLen: 100000 },
        { startBp: 5_000_001, endBp: 10_000_000, supportDsCtgLen: 0 },
      ],
    } } });
    const html = renderAssemblyPage({ ...state, locale });
    const input = html.match(/<input\s+id="assembly-track-support-ds-ctg-len"[^>]*>/)[0];
    assert.match(input, /readonly/);
    assert.doesNotMatch(input, /data-app-tooltip|\stitle=/);
    assert.ok(input.includes(`aria-label="${labels.topTrackLengthBp}"`));
    assert.ok(input.includes(`aria-description="${labels.supportDatasetLengthAdvancedTitle.replace("{count}", "2")}"`));
    assert.ok(html.includes(`data-app-tooltip="${labels.supportDatasetLengthRulesSettings}"`));
  }
});

test("support ds ctg len rules dialog renders close in header and actions in footer", () => {
  const html = renderAssemblyPage(
    createState({
      assembly: {
        supportDsCtgLenRulesDialogOpen: true,
        supportDsCtgLenRulesByChr: {
          Chr01: [
            { startBp: 1, endBp: 5_000_000, supportDsCtgLen: 100000 },
            { startBp: 5_000_001, endBp: 10_000_000, supportDsCtgLen: 0 },
          ],
        },
        trackView: {
          minTickUnitKb: 10000,
          maxTickCount: 10,
          alignmentLength: 1000,
          minIdentityPct: 0,
          supportDsCtgLen: 0,
        },
      },
    }),
  );
  const headMatch = html.match(
    /<div class="assembly-support-ds-len-rules-head">([\s\S]*?)<\/div>\s*<div class="assembly-support-ds-len-rules-body">/,
  );
  assert.ok(headMatch, "expected dialog header");
  assert.match(headMatch[1], /data-support-ds-ctg-len-rules-close="1"/);
  assert.doesNotMatch(headMatch[1], /data-support-ds-ctg-len-rules-reset="1"/);
  assert.doesNotMatch(headMatch[1], /data-support-ds-ctg-len-rules-save="1"/);

  const footMatch = html.match(
    /<div class="assembly-support-ds-len-rules-foot">([\s\S]*?)<\/div>\s*<\/div>\s*<\/article>/,
  );
  assert.ok(footMatch, "expected dialog footer");
  assert.match(footMatch[1], /data-support-ds-ctg-len-rules-add="1"/);
  assert.match(footMatch[1], /data-support-ds-ctg-len-rules-reset="1"/);
  assert.match(footMatch[1], /data-support-ds-ctg-len-rules-save="1"/);
});

test("track combo styles keep dropdown menu unclipped", () => {
  const css = readStylesheetTree(
    new URL("../../../../styles/components.css", import.meta.url),
    "utf8",
  );

  assert.match(css, /\.assembly-track-combo\s*\{[^}]*overflow:\s*visible;/);
  assert.doesNotMatch(css, /\.assembly-track-combo\s*\{[^}]*overflow:\s*hidden;/);
  assert.match(css, /\.assembly-track-select-shell\s*\{[^}]*overflow:\s*hidden;/);
  assert.match(css, /\.assembly-track-fixed-select\s*\{[^}]*overflow:\s*hidden;/);
  assert.match(css, /\.assembly-track-fixed-select\s*\{[^}]*text-overflow:\s*ellipsis;/);
  assert.match(css, /\.assembly-track-fixed-select\s*\{[^}]*white-space:\s*nowrap;/);
});

test("final path card body css keeps a shared bottom padding for graph and table modes", () => {
  const css = readStylesheetTree(
    new URL("../../../../styles/components.css", import.meta.url),
    "utf8",
  );

  assert.match(css, /\.final-path-card-body\s*\{[\s\S]*padding-bottom:\s*\d+px;/);
});

test("assembly card spacing css uses one shared stack gap instead of a standalone final-path margin", () => {
  const css = readStylesheetTree(
    new URL("../../../../styles/components.css", import.meta.url),
    "utf8",
  );

  assert.match(css, /\.assembly-track-content-stack\s*\{[^}]*display:\s*grid;/);
  assert.match(css, /\.assembly-track-content-stack\s*\{[^}]*gap:\s*8px;/);
  assert.doesNotMatch(css, /\.final-path-card\s*\{[^}]*margin-top:\s*\d+px;/);
});

test("main track panel css uses the same horizontal inset rhythm as subview and final path cards", () => {
  const css = readStylesheetTree(
    new URL("../../../../styles/components.css", import.meta.url),
    "utf8",
  );

  assert.match(css, /\.card\s*\{[^}]*padding:\s*10px;/);
  assert.match(css, /\.assembly-track-panel\s*\{[^}]*padding:\s*10px;/);
  assert.match(css, /\.assembly-track-panel\s*\{[^}]*gap:\s*8px;/);
  assert.doesNotMatch(css, /\.assembly-track-panel\s*\{[^}]*padding:\s*6px;/);
});

test("final path table body css keeps a graph-like minimum height without vertical centering", () => {
  const css = readStylesheetTree(
    new URL("../../../../styles/components.css", import.meta.url),
    "utf8",
  );

  assert.match(css, /\.final-path-card-table-body\s*\{[^}]*min-height:\s*\d+px;/);
  assert.doesNotMatch(css, /\.final-path-card-table-body\s*\{[^}]*align-items:\s*center;/);
  assert.doesNotMatch(css, /\.final-path-card-table-body\s*\{[^}]*place-items:\s*center;/);
});

test("final path index header css centers the # label over the index column", () => {
  const css = readStylesheetTree(
    new URL("../../../../styles/components.css", import.meta.url),
    "utf8",
  );

  assert.match(css, /\.final-path-card-list-head\s*>\s*:first-child\s*\{[\s\S]*justify-content:\s*center;/);
  assert.match(css, /\.final-path-card-list-head\s*>\s*:first-child\s*\{[\s\S]*text-align:\s*center;/);
});

test("final path table css uses responsive grids instead of the old fixed 1550px layout", () => {
  const css = readStylesheetTree(
    new URL("../../../../styles/components.css", import.meta.url),
    "utf8",
  );

  assert.doesNotMatch(css, /\.final-path-card-list-head\s*\{[^}]*min-width:\s*1550px;/);
  assert.doesNotMatch(css, /\.final-path-card-list\s*\{[^}]*min-width:\s*1550px;/);
  assert.doesNotMatch(css, /\.final-path-card-list-head\s*\{[^}]*grid-template-columns:\s*78px minmax\(1450px,\s*1fr\);/);
  assert.doesNotMatch(css, /\.final-path-sort-row\s*\{[^}]*grid-template-columns:\s*78px minmax\(1450px,\s*1fr\);/);
  assert.match(css, /\.final-path-card-list-head,\s*\.final-path-sort-row\s*\{[\s\S]*grid-template-columns:\s*64px minmax\(0,\s*1fr\);/);
  assert.match(css, /\.final-path-card-list-head-card,\s*\.final-path-sort-card-grid\s*\{[\s\S]*grid-template-columns:\s*var\(--final-path-table-columns\);/);
  assert.match(css, /\.final-path-card-list-shell\s*\{[^}]*overflow-y:\s*auto;[^}]*max-height:\s*clamp\(240px,\s*38dvh,\s*440px\);/);
  assert.match(css, /\.final-path-card-list-head\s*\{[^}]*position:\s*sticky;[^}]*top:\s*0;/);
});

test("final path header css places the mode toggle after title and highlights the active mode", () => {
  const css = readStylesheetTree(
    new URL("../../../../styles/components.css", import.meta.url),
    "utf8",
  );

  assert.match(css, /\.final-path-card-head\s*\{[^}]*justify-content:\s*space-between;/);
  assert.match(css, /\.final-path-card-title-row\s*\{[^}]*display:\s*inline-flex;/);
  assert.match(css, /\.final-path-card-head-controls\s*\{[^}]*justify-content:\s*flex-end;[^}]*flex-wrap:\s*wrap;/);
  assert.match(css, /\.final-path-card-head-controls [^{]*alignmentLength[^{]*minIdentityPct[^}]*width: var\(--toolbar-combo-width, 86px\);[^}]*max-width: 86px;/);
  assert.match(css, /\.final-path-card-toggle-button\.is-active\s*\{[^}]*font-weight:\s*700;/);
  assert.match(css, /\.final-path-export\s*\{[^}]*position:\s*relative;/);
  assert.match(css, /\.final-path-export-menu\s*\{[^}]*position:\s*absolute;/);
});

test("track tick label css does not force middle anchor", () => {
  const css = readStylesheetTree(
    new URL("../../../../styles/components.css", import.meta.url),
    "utf8",
  );

  assert.doesNotMatch(css, /\.track-tick-label\s*\{[^}]*text-anchor:\s*middle;/);
});

test("subview toolbar keeps title and candidates compact while logical groups can fragment", () => {
  const css = readStylesheetTree(
    new URL("../../../../styles/components.css", import.meta.url),
    "utf8",
  );

  assert.match(css, /\.subview-panel-head\s*\{[^}]*display:\s*flex;[^}]*flex-wrap:\s*nowrap;[^}]*align-items:\s*flex-start;/);
  assert.doesNotMatch(css, /\.subview-panel-guide\s*\{/);
  assert.match(css, /\.subview-candidate-row\s*\{[^}]*justify-content:\s*flex-start;[^}]*flex:\s*1 1 auto;[^}]*min-width:\s*0;/);
  assert.match(css, /\.subview-window \.assembly-track-inline-controls\[data-subview-toolbar\]\s*\{[^}]*display:\s*flex;[^}]*flex-wrap:\s*wrap;[^}]*flex:\s*1 1 0;[^}]*container-type:\s*inline-size;[^}]*overflow:\s*visible;/);
  assert.doesNotMatch(css, /@media \(max-width:\s*700px\)[\s\S]*\.subview-track-inline-controls\s*\{/);
  assert.match(css, /\.subview-candidate-badge\s*\{[^}]*height:\s*2\.1429rem;[^}]*overflow:\s*hidden;[^}]*border:\s*1px solid var\(--theme-line,\s*#b8c2cc\);[^}]*border-radius:\s*4px;/);
  assert.match(css, /\.subview-candidate-slot\s*\{[^}]*border:\s*0;[^}]*background:\s*transparent;/);
  assert.match(css, /\.subview-candidate-remove\s*\{[^}]*border:\s*0;[^}]*background:\s*transparent;/);
  assert.match(css, /\.subview-candidate-remove:hover\s*\{[^}]*background:\s*var\(--theme-red-surface,\s*#f7e8e8\);[^}]*color:\s*var\(--theme-red-ink,\s*#8f2f2f\);/);
  assert.match(css, /\.subview-candidate-remove:focus-visible\s*\{[^}]*outline:\s*2px solid var\(--theme-strong-line,\s*#4f82b5\);/);
});

test("subview anchor endpoints share a row and wrap with the tools window", () => {
  const css = readStylesheetTree(
    new URL("../../../../styles/components.css", import.meta.url),
    "utf8",
  );

  assert.match(css, /\.subview-anchor-endpoints\s*\{[^}]*grid-template-columns:\s*repeat\(2,\s*minmax\(0,\s*1fr\)\);/);
  assert.doesNotMatch(css, /@media \(max-width:\s*360px\)[\s\S]*?\.subview-anchor-endpoints\s*\{/);
});

test("subview selection panel hides history controls before a pair enters", () => {
  const html = renderAssemblyPage(createState());

  assert.match(html, /<article class="subview-selection-panel" data-subview-panel="1">/);
  assert.doesNotMatch(html, /data-subview-action="close-clear"/);
  assert.doesNotMatch(html, /data-subview-action="history-rollback"/);
  assert.doesNotMatch(html, /data-subview-action="history-restore-rollback"/);
  assert.doesNotMatch(html, /data-subview-action="history-reset"/);
});

test("subview history controls follow Identity as one icon group and disable unavailable actions", () => {
  const css = readStylesheetTree(
    new URL("../../../../styles/components.css", import.meta.url),
    "utf8",
  );
  let state = createState({
    assembly: {
      subviewAnchorStateByKey: {},
      subviewHistoryByKey: {},
      subview: {
        mode: "2-contig",
        activeAnchors: [],
        manualAnchors: [],
        flippedCtgs: [],
        trackPairHiddenCtgs: [],
        trackPairSelectedCtgs: [],
        summary: {
          mode: "2-contig",
          top: { role: "primary", contigId: 2 },
          bottom: { role: "primary", contigId: 5 },
        },
      },
    },
  });
  let assembly = activateSubviewHistory(state.assembly, { now: 0 }).assembly;
  let html = renderAssemblyPage({ ...state, assembly });
  const initialIdentityIndex = html.indexOf('id="subview-track-identity-pct"');
  const initialHistoryIndex = html.indexOf('class="subview-history-controls"');
  const initialLeftIndex = html.indexOf('data-subview-action="history-rollback"');
  const initialRightIndex = html.indexOf('data-subview-action="history-restore-rollback"');
  const initialResetIndex = html.indexOf('data-subview-action="history-reset"');
  assert.ok(initialIdentityIndex >= 0 && initialHistoryIndex > initialIdentityIndex);
  assert.ok(initialLeftIndex >= 0 && initialRightIndex > initialLeftIndex && initialResetIndex > initialRightIndex);
  assert.match(html, /data-subview-action="history-rollback"[^>]*disabled[^>]*><svg class="subview-history-icon subview-history-arrow-icon"[^>]*>[\s\S]*<\/svg><\/button>/);
  assert.match(html, /data-subview-action="history-restore-rollback"[^>]*aria-label="暂无可撤销的回退操作"[^>]*disabled[^>]*><svg class="subview-history-icon subview-history-arrow-icon"[^>]*>[\s\S]*<\/svg><\/button>/);
  assert.match(
    html,
    /data-subview-action="history-reset"[^>]*aria-label="将当前局部视图重置为系统默认状态"[^>]*disabled[^>]*><svg class="subview-history-icon subview-history-reset-icon" viewBox="0 0 20 20" fill="none" aria-hidden="true" focusable="false">[\s\S]*<\/svg><\/button>/,
  );
  assert.doesNotMatch(html, />重置<\/button>/);
  assert.doesNotMatch(html, />[←→↺]<\/button>/);
  const sharedHistory = ":is(.main-view-history-controls, .subview-history-controls, .final-path-history-controls)";
  assert.ok(css.includes(`${sharedHistory} > button {`));
  assert.ok(css.includes(`${sharedHistory} > button:disabled {`));
  assert.ok(css.includes(`${sharedHistory} svg {`));
  assert.match(css, /\.final-path-card-head \{ --toolbar-control-size: 26px;/);
  assert.match(css, /\.final-path-history-controls\) \{[^}]*height: var\(--toolbar-control-size\)/);
  assert.match(css, /\.final-path-history-controls\) > button \{[^}]*width: var\(--toolbar-control-size\);[^}]*height: 100%;/);
  assert.match(css, /\.final-path-history-controls\) svg \{[^}]*width: 15px;[^}]*height: 15px;/);

  assembly = commitSubviewHistoryOperation(assembly, {
    nextSubview: {
      ...assembly.subview,
      flippedCtgs: [{ slot: "top", contigId: 2 }],
    },
    operation: { kind: "flip-contig" },
    now: 1,
  }).assembly;
  assembly = rollbackSubviewHistory(assembly, { now: 2 }).assembly;
  state = { ...state, assembly };

  html = renderAssemblyPage(state);
  const leftIndex = html.indexOf('data-subview-action="history-rollback"');
  const rightIndex = html.indexOf('data-subview-action="history-restore-rollback"');
  const separatorIndex = html.indexOf("subview-history-separator");
  const resetIndex = html.indexOf('data-subview-action="history-reset"');
  assert.ok(leftIndex >= 0 && rightIndex > leftIndex);
  assert.ok(separatorIndex > rightIndex && resetIndex > separatorIndex);
  const restoreButton = html.match(/<button[^>]*data-subview-action="history-restore-rollback"[^>]*>/)?.[0] || "";
  assert.doesNotMatch(restoreButton, /\bdisabled\b/);
  assert.match(html, /class="subview-history-separator" aria-hidden="true"><\/span>/);
  assert.match(html, /data-subview-action="history-reset"[^>]*><svg class="subview-history-icon subview-history-reset-icon"[^>]*>[\s\S]*<\/svg><\/button>/);
  assert.match(html, /撤销最近一次回退：恢复“翻转 Contig”后的状态/);
});

test("shared tooltip preserves interval line breaks while wrapping long values", () => {
  const css = readStylesheetTree(new URL("../../../../styles/tooltips.css", import.meta.url), "utf8");
  assert.match(css, /white-space:\s*pre-wrap;/);
  assert.match(css, /overflow-wrap:\s*anywhere;/);
});

test("subview hit bands use their per-hit opaque identity colors", () => {
  const css = readStylesheetTree(
    new URL("../../../../styles/components.css", import.meta.url),
    "utf8",
  );

  assert.match(
    css,
    /\.subview-track-svg\s+\.track-collinearity-band\s*\{[^}]*fill:\s*var\(--alignment-band-paint-fill,[^;]+;[^}]*stroke:\s*var\(--alignment-band-paint-stroke,[^;]+;/,
  );
  assert.match(
    css,
    /\.subview-track-svg\s+\.track-collinearity-band\.is-companion\s*\{[^}]*fill:\s*var\(--alignment-band-paint-fill,[^;]+;[^}]*stroke:\s*var\(--alignment-band-paint-stroke,[^;]+;/,
  );
});

test("transparent hit-band proxies are hidden only after canvas is ready", () => {
  const css = readStylesheetTree(
    new URL("../../../../styles/components.css", import.meta.url),
    "utf8",
  );

  assert.match(
    css,
    /\.assembly-track-scroll\.is-track-band-canvas-ready\s+\.subview-track-svg\s+\.track-collinearity-band\[data-track-band-proxy="1"\]\s*\{[^}]*fill:\s*transparent;[^}]*stroke:\s*transparent;/,
  );
  assert.doesNotMatch(
    css,
    /(^|\n)\.subview-track-svg\s+\.track-collinearity-band\[data-track-band-proxy="1"\]\s*\{[^}]*fill:\s*transparent;/,
  );
});

test("hidden contig css uses dashed chips, blue hidden tag, and outline-only bars", () => {
  const css = readStylesheetTree(
    new URL("../../../../styles/components.css", import.meta.url),
    "utf8",
  );

  assert.match(css, /\.ctg-chip\.is-hidden-contig\s*\{[\s\S]*border-style:\s*dashed;/);
  assert.match(css, /\.ctg-chip-hidden-tag\s*\{[\s\S]*color:\s*var\(--theme-blue-ink,\s*#2e567f\);/);
  assert.match(css, /\.track-ctg\.is-hidden-contig,\s*\.track-ctg\.is-hidden-contig\.is-active,\s*\.track-ctg\.is-hidden-contig\.is-multi-selected\s*\{[\s\S]*fill:\s*none;/);
  assert.match(
    css,
    /\.track-ctg\.is-hidden-contig,\s*\.track-ctg\.is-hidden-contig\.is-active,\s*\.track-ctg\.is-hidden-contig\.is-multi-selected\s*\{[\s\S]*pointer-events:\s*all;/,
  );
});

test("mirror contig css preserves fill color while keeping interaction enabled", () => {
  const css = readStylesheetTree(
    new URL("../../../../styles/components.css", import.meta.url),
    "utf8",
  );

  assert.match(
    css,
    /\.track-ctg\.is-mirror,\s*\.track-ctg\.is-mirror\.is-active,\s*\.track-ctg\.is-mirror\.is-multi-selected,\s*\.track-ctg\.is-mirror\.is-subview-selected\s*\{[^}]*pointer-events:\s*all;/,
  );
  assert.doesNotMatch(
    css,
    /\.track-ctg\.is-mirror,\s*\.track-ctg\.is-mirror\.is-active,\s*\.track-ctg\.is-mirror\.is-multi-selected,\s*\.track-ctg\.is-mirror\.is-subview-selected\s*\{[^}]*fill:\s*none;/,
  );
  assert.doesNotMatch(css, /\.track-ctg\.is-mirror\.is-companion/);
});

test("mirror contig labels do not force bold font weight", () => {
  const css = readStylesheetTree(
    new URL("../../../../styles/components.css", import.meta.url),
    "utf8",
  );

  assert.doesNotMatch(css, /\.track-ctg-label\.is-mirror\s*\{[\s\S]*font-weight:/);
});

test("track labels stay on one line and truncate overflow", () => {
  const css = readStylesheetTree(
    new URL("../../../../styles/components.css", import.meta.url),
    "utf8",
  );

  assert.match(css, /\.assembly-track-label-row\s*\{[^}]*white-space:\s*nowrap;/);
  assert.match(css, /\.assembly-track-label-row\s*\{[^}]*overflow:\s*hidden;/);
  assert.match(css, /\.assembly-track-label-row\s*\{[^}]*text-overflow:\s*ellipsis;/);
  assert.match(css, /\.assembly-track-label-row\s*>\s*span\s*\{[^}]*white-space:\s*nowrap;/);
  assert.match(css, /\.assembly-track-label-row\s*>\s*span\s*\{[^}]*text-overflow:\s*ellipsis;/);
});

test("assembly main view shows 3-track labels when support ds is available", () => {
  const html = renderAssemblyPage(
    createState({
      assembly: {
        supportDatasetId: 22,
        supportChrCtgs: [
          { assemblyCtgId: 30, name: "support-ctg", assignedChrName: "Chr01", memberCount: 1, totalLength: 300, anchorStart: 320 },
        ],
      },
      initializer: {
        datasets: [
          { datasetId: 11, name: "hifiasm", label: "hifiasm" },
          { datasetId: 22, name: "flye", label: "flye" },
        ],
        existingProjects: [
          { projectId: 7, primaryDatasetId: 11, supportDatasetIds: [22] },
        ],
      },
    }),
  );

  assert.match(html, /辅助数据集轨道（flye）/);
  assert.match(html, /ref_chr1/);
  assert.match(html, /主数据集轨道（hifiasm）/);
  assert.match(html, /Ctrl\/Cmd 选择两个 Contig 或两个轨道进行比较/);
  assert.doesNotMatch(html, /Junction 检查/);
  assert.doesNotMatch(html, /subview2-a-ctg-id/);
  assert.doesNotMatch(html, /enter-subview-2/);
});

test("main primary track label is selectable for track-level context menu actions", () => {
  const html = renderAssemblyPage(
    createState({
      initializer: {
        datasets: [{ datasetId: 11, name: "hifiasm", label: "hifiasm" }],
        existingProjects: [{ projectId: 7, primaryDatasetId: 11, supportDatasetIds: [] }],
      },
    }),
  );

  assert.match(
    html,
    /<div class="assembly-track-label-row[^"]*"[^>]*data-app-tooltip="主数据集轨道（hifiasm）"[^>]*>\s*<span class="assembly-track-label-name[^"]*is-track-selectable[^"]*"[^>]*data-track-label-role="primary"[^>]*data-track-label-selectable="1"[^>]*>hifiasm<\/span>[\s\S]*?<span class="assembly-track-role-marker" data-app-tooltip="Primary（主数据集）" aria-label="Primary（主数据集）">\[P\]<\/span>/,
  );
  assert.doesNotMatch(html, /class="assembly-track-label-row[^"]*is-track-selectable/);
});

test("main assembly ctg labels expose runtime lookup metadata", () => {
  const html = renderAssemblyPage(
    createState({
      assembly: {
        supportDatasetId: 22,
        chrCtgs: [
          { assemblyCtgId: 2, name: "ctg-alpha", refOrient: "-", assignedChrName: "Chr01", memberCount: 1, totalLength: 10_000_000, anchorStart: 100 },
        ],
        supportChrCtgs: [
          { assemblyCtgId: 30, name: "support-ctg", refOrient: "+", assignedChrName: "Chr01", memberCount: 1, totalLength: 10_000_000, anchorStart: 150 },
        ],
      },
      initializer: {
        datasets: [
          { datasetId: 11, name: "hifiasm", label: "hifiasm" },
          { datasetId: 22, name: "flye", label: "flye" },
        ],
        existingProjects: [{ projectId: 7, primaryDatasetId: 11, supportDatasetIds: [22] }],
      },
    }),
  );

  assert.match(html, /<text class="track-ctg-label[^"]*"[^>]*data-track-label-for-contig-id="2"[^>]*data-track-label-role="primary"[^>]*>hifiasm:ctg-alpha \(-\)<\/text>/);
  assert.match(html, /<text class="track-ctg-label[^"]*"[^>]*data-track-label-for-contig-id="30"[^>]*data-track-label-role="support"[^>]*>flye:support-ctg \(\+\)<\/text>/);
});

test("assembly rendering keeps a fixed 20px visual gap between adjacent support-track contigs", () => {
  const html = renderAssemblyPage(
    createState({
      assembly: {
        supportDatasetId: 22,
        supportChrCtgs: [
          {
            assemblyCtgId: 30,
            name: "support-a",
            assignedChrName: "Chr01",
            memberCount: 1,
            totalLength: 10_000_000,
            anchorStart: 100,
          },
          {
            assemblyCtgId: 31,
            name: "support-b",
            assignedChrName: "Chr01",
            memberCount: 1,
            totalLength: 10_000_000,
            anchorStart: 200,
          },
        ],
      },
      initializer: {
        datasets: [
          { datasetId: 11, name: "hifiasm", label: "hifiasm" },
          { datasetId: 22, name: "flye", label: "flye" },
        ],
        existingProjects: [{ projectId: 7, primaryDatasetId: 11, supportDatasetIds: [22] }],
      },
    }),
  );

  const matches = [...html.matchAll(/<rect\s+class="track-ctg is-companion"[\s\S]*?x="([^"]+)"[\s\S]*?width="([^"]+)"/g)];
  assert.ok(matches.length >= 2, "expected at least two support-track contig bars");
  const firstX = Number(matches[0][1]);
  const firstWidth = Number(matches[0][2]);
  const secondX = Number(matches[1][1]);
  const visibleGapPx = secondX - (firstX + firstWidth);
  assert.ok(visibleGapPx >= 19.9, `expected visible gap >= 20px, got ${visibleGapPx}`);
});

test("assembly rendering force-separates dense short tail support-track contigs", () => {
  const html = renderAssemblyPage(
    createState({
      assembly: {
        supportDatasetId: 22,
        supportChrCtgs: [
          {
            assemblyCtgId: 30,
            name: "support-main",
            assignedChrName: "Chr01",
            memberCount: 1,
            totalLength: 25_000_000,
            anchorStart: 100,
          },
          {
            assemblyCtgId: 31,
            name: "support-tail-1",
            assignedChrName: "Chr01",
            memberCount: 1,
            totalLength: 1_000,
            anchorStart: 200,
          },
          {
            assemblyCtgId: 32,
            name: "support-tail-2",
            assignedChrName: "Chr01",
            memberCount: 1,
            totalLength: 1_000,
            anchorStart: 300,
          },
          {
            assemblyCtgId: 33,
            name: "support-tail-3",
            assignedChrName: "Chr01",
            memberCount: 1,
            totalLength: 1_000,
            anchorStart: 400,
          },
          {
            assemblyCtgId: 34,
            name: "support-tail-4",
            assignedChrName: "Chr01",
            memberCount: 1,
            totalLength: 1_000,
            anchorStart: 500,
          },
        ],
      },
      initializer: {
        datasets: [
          { datasetId: 11, name: "hifiasm", label: "hifiasm" },
          { datasetId: 22, name: "flye", label: "flye" },
        ],
        existingProjects: [{ projectId: 7, primaryDatasetId: 11, supportDatasetIds: [22] }],
      },
    }),
  );

  const matches = [...html.matchAll(/<rect\s+class="track-ctg is-companion"[\s\S]*?x="([^"]+)"[\s\S]*?width="([^"]+)"/g)];
  assert.ok(matches.length >= 5, "expected dense support-track bars to be rendered");

  const rects = matches.map((match) => ({
    x: Number(match[1]),
    width: Number(match[2]),
  }));
  for (let index = 1; index < rects.length; index += 1) {
    const previous = rects[index - 1];
    const current = rects[index];
    const visibleGapPx = current.x - (previous.x + previous.width);
    assert.ok(visibleGapPx >= 19.9, `expected visible gap >= 20px, got ${visibleGapPx}`);
  }
});

test("assembly rendering does not clip right-side dense primary contigs after forced gap adjustment", () => {
  const html = renderAssemblyPage(
    createState({
      assembly: {
        chrCtgs: [
          {
            assemblyCtgId: 5,
            name: "ctg-main",
            assignedChrName: "Chr01",
            memberCount: 1,
            totalLength: 25_000_000,
            anchorStart: 10,
          },
          {
            assemblyCtgId: 6,
            name: "ctg-tail-1",
            assignedChrName: "Chr01",
            memberCount: 1,
            totalLength: 1_000,
            anchorStart: 20,
          },
          {
            assemblyCtgId: 7,
            name: "ctg-tail-2",
            assignedChrName: "Chr01",
            memberCount: 1,
            totalLength: 1_000,
            anchorStart: 30,
          },
          {
            assemblyCtgId: 8,
            name: "ctg-tail-3",
            assignedChrName: "Chr01",
            memberCount: 1,
            totalLength: 1_000,
            anchorStart: 40,
          },
        ],
      },
    }),
  );

  const svgMatch = html.match(/<svg class="assembly-track-svg"[^>]*width="([^"]+)"/);
  assert.ok(svgMatch, "expected rendered assembly track svg");
  const svgWidth = Number(svgMatch[1]);

  const primaryMatches = [...html.matchAll(/<rect\s+class="track-ctg(?![^"]*is-companion)[^"]*"[\s\S]*?x="([^"]+)"[\s\S]*?width="([^"]+)"/g)];
  assert.ok(primaryMatches.length >= 4, "expected dense primary-track contig bars");

  const maxRight = Math.max(...primaryMatches.map((match) => Number(match[1]) + Number(match[2])));
  assert.ok(
    maxRight <= svgWidth + 0.01,
    `expected right-most primary contig to be fully visible within svg width, got ${maxRight} > ${svgWidth}`,
  );
});

test("main track does not render outside tilted labels for narrow contigs", () => {
  const html = renderAssemblyPage(
    createState({
      assembly: {
        chrCtgs: [
          {
            assemblyCtgId: 501,
            name: "main-very-long-contig-label",
            assignedChrName: "Chr01",
            memberCount: 1,
            totalLength: 1_000,
            anchorStart: 10,
          },
        ],
        supportDatasetId: 22,
        supportChrCtgs: [
          {
            assemblyCtgId: 601,
            name: "support-very-long-contig-label",
            assignedChrName: "Chr01",
            memberCount: 1,
            totalLength: 1_000,
            anchorStart: 10,
          },
        ],
      },
      initializer: {
        datasets: [
          { datasetId: 11, name: "hifiasm", label: "hifiasm" },
          { datasetId: 22, name: "flye", label: "flye" },
        ],
        existingProjects: [{ projectId: 7, primaryDatasetId: 11, supportDatasetIds: [22] }],
      },
    }),
  );

  assert.doesNotMatch(html, /<text class="track-ctg-label[^"]*is-outside/);
  assert.match(html, /<desc data-app-tooltip-source>hifiasm:main-very-long-contig-label \|/);
  assert.match(html, /<desc data-app-tooltip-source>flye:support-very-long-contig-label \|/);
});

test("track contig labels use assembly orient before reference orient", () => {
  const html = renderAssemblyPage(
    createState({
      assembly: {
        chrCtgs: [
          {
            assemblyCtgId: 501,
            name: "primary-flipped",
            assignedChrName: "Chr01",
            memberCount: 1,
            totalLength: 1_000_000,
            anchorStart: 10,
            orient: "-",
            refOrient: "+",
          },
        ],
        supportDatasetId: 22,
        supportChrCtgs: [
          {
            assemblyCtgId: 601,
            name: "support-flipped",
            assignedChrName: "Chr01",
            memberCount: 1,
            totalLength: 1_000_000,
            anchorStart: 10,
            orient: "-",
            refOrient: "+",
          },
        ],
      },
      initializer: {
        datasets: [
          { datasetId: 11, name: "hifiasm", label: "hifiasm" },
          { datasetId: 22, name: "flye", label: "flye" },
        ],
        existingProjects: [{ projectId: 7, primaryDatasetId: 11, supportDatasetIds: [22] }],
      },
    }),
  );

  assert.match(html, />hifiasm:primary-flipped \(-\)<\/text>/);
  assert.match(html, />flye:support-flipped \(-\)<\/text>/);
  assert.doesNotMatch(html, />hifiasm:primary-flipped \(\+\)<\/text>/);
  assert.doesNotMatch(html, />flye:support-flipped \(\+\)<\/text>/);
});

test("assembly visible ctg labels strip chr suffix while hover titles keep full names", () => {
  const html = renderAssemblyPage(
    createState({
      assembly: {
        membersCardCollapsed: false,
        supportDatasetId: 22,
        chrCtgs: [
          {
            assemblyCtgId: 2,
            name: "ptg000009l@Chr22",
            refOrient: "+",
            assignedChrName: "Chr22",
            memberCount: 1,
            totalLength: 500_000,
            anchorStart: 100,
          },
        ],
        supportChrCtgs: [
          {
            assemblyCtgId: 30,
            name: "Ctg1617@Chr22",
            refOrient: "-",
            assignedChrName: "Chr22",
            memberCount: 1,
            totalLength: 500_000,
            anchorStart: 320,
          },
        ],
        subview: {
          mode: "2-contig",
          selectedAContigId: 2,
          selectedARole: "primary",
          selectedBContigId: 30,
          selectedBRole: "support",
          summary: {
            mode: "2-contig",
            top: { contigId: 30, role: "support", contigName: "Ctg1617@Chr22" },
            bottom: { contigId: 2, role: "primary", contigName: "ptg000009l@Chr22" },
          },
        },
      },
      initializer: {
        datasets: [
          { datasetId: 11, name: "hifiasm", label: "hifiasm" },
          { datasetId: 22, name: "flye", label: "flye" },
        ],
        existingProjects: [{ projectId: 7, primaryDatasetId: 11, supportDatasetIds: [22] }],
      },
    }),
  );

  assert.match(html, />hifiasm:ptg000009l \(\+\)<\/text>/);
  assert.match(html, />flye:Ctg1617 \(-\)<\/text>/);
  assert.doesNotMatch(html, /<strong>flye:Ctg1617 \(-\) vs hifiasm:ptg000009l \(\+\)<\/strong>/);
  assert.match(html, /class="subview-candidate-badge" data-app-tooltip="hifiasm:ptg000009l@Chr22 \(\+\)" data-app-tooltip-overflow="\.subview-candidate-name"><strong class="subview-candidate-slot">A<\/strong><span class="subview-candidate-content"><span class="subview-candidate-name">hifiasm:ptg000009l \(\+\)<\/span><span class="subview-candidate-meta">/);
  assert.match(html, /class="subview-candidate-badge" data-app-tooltip="flye:Ctg1617@Chr22 \(-\)" data-app-tooltip-overflow="\.subview-candidate-name"><strong class="subview-candidate-slot">B<\/strong><span class="subview-candidate-content"><span class="subview-candidate-name">flye:Ctg1617 \(-\)<\/span><span class="subview-candidate-meta">/);
  assert.match(html, /class="subview-candidate-remove"[^>]*aria-label="移除该候选"[^>]*><svg class="subview-candidate-remove-icon" viewBox="0 0 16 16" fill="none" aria-hidden="true" focusable="false">/);
  assert.match(html, /<desc data-app-tooltip-source>hifiasm:ptg000009l@Chr22 \(\+\) \| Start: /);
  assert.match(html, /<desc data-app-tooltip-source>flye:Ctg1617@Chr22 \(-\) \| Start: /);
  assert.doesNotMatch(html, />hifiasm:ptg000009l@Chr22 \(\+\)<\/text>/);
  assert.doesNotMatch(html, />flye:Ctg1617@Chr22 \(-\)<\/text>/);
  assert.doesNotMatch(html, /<strong>hifiasm:ptg000009l@Chr22 \(\+\)<\/strong>/);
  assert.doesNotMatch(html, /class="subview-candidate-name">hifiasm:ptg000009l@Chr22<\/span>/);
});

test("main track hides labels that do not fit inside bars and keeps hover titles", () => {
  const html = renderAssemblyPage(
    createState({
      assembly: {
        chrCtgs: [
          {
            assemblyCtgId: 501,
            name: "main-very-long-contig-label",
            assignedChrName: "Chr01",
            memberCount: 1,
            totalLength: 1_000,
            anchorStart: 10,
          },
        ],
        supportDatasetId: 22,
        supportChrCtgs: [
          {
            assemblyCtgId: 601,
            name: "support-very-long-contig-label",
            assignedChrName: "Chr01",
            memberCount: 1,
            totalLength: 1_000,
            anchorStart: 10,
          },
        ],
      },
      initializer: {
        datasets: [
          { datasetId: 11, name: "hifiasm", label: "hifiasm" },
          { datasetId: 22, name: "flye", label: "flye" },
        ],
        existingProjects: [{ projectId: 7, primaryDatasetId: 11, supportDatasetIds: [22] }],
      },
    }),
  );

  assert.doesNotMatch(html, />hifiasm:main-very-long-contig-label \(\+\)<\/text>/);
  assert.doesNotMatch(html, />flye:support-very-long-contig-label \(\+\)<\/text>/);
  assert.match(html, /<desc data-app-tooltip-source>hifiasm:main-very-long-contig-label \|/);
  assert.match(html, /<desc data-app-tooltip-source>flye:support-very-long-contig-label \|/);
});

test("main track keeps narrow contig bars visible without outside labels", () => {
  const html = renderAssemblyPage(
    createState({
      assembly: {
        chrCtgs: [
          {
            assemblyCtgId: 501,
            name: "main-very-long-contig-label",
            assignedChrName: "Chr01",
            memberCount: 1,
            totalLength: 1_000,
            anchorStart: 10,
          },
        ],
        supportDatasetId: 22,
        supportChrCtgs: [
          {
            assemblyCtgId: 601,
            name: "support-very-long-contig-label",
            assignedChrName: "Chr01",
            memberCount: 1,
            totalLength: 1_000,
            anchorStart: 10,
          },
        ],
      },
      initializer: {
        datasets: [
          { datasetId: 11, name: "hifiasm", label: "hifiasm" },
          { datasetId: 22, name: "flye", label: "flye" },
        ],
        existingProjects: [{ projectId: 7, primaryDatasetId: 11, supportDatasetIds: [22] }],
      },
    }),
  );

  const primaryRectMatch = html.match(
    /<rect\s+class="track-ctg(?![^"]*is-companion)[^"]*"[\s\S]*?x="([^"]+)"[\s\S]*?width="([^"]+)"[\s\S]*?<\/rect>/,
  );
  assert.ok(primaryRectMatch, "expected a primary-track contig bar");

  const companionRectMatch = html.match(
    /<rect\s+class="track-ctg is-companion[^"]*"[\s\S]*?x="([^"]+)"[\s\S]*?width="([^"]+)"[\s\S]*?<\/rect>/,
  );
  assert.ok(companionRectMatch, "expected a companion-track contig bar");
  assert.doesNotMatch(html, /<text class="track-ctg-label[^"]*is-outside/);
  assert.match(html, /<desc data-app-tooltip-source>hifiasm:main-very-long-contig-label \|/);
  assert.match(html, /<desc data-app-tooltip-source>flye:support-very-long-contig-label \|/);
});

test("main track hides right-edge overflow labels instead of widening the svg", () => {
  const html = renderAssemblyPage(
    createState({
      assembly: {
        chrCtgs: [
          {
            assemblyCtgId: 5,
            name: "ctg-main",
            assignedChrName: "Chr01",
            memberCount: 1,
            totalLength: 25_000_000,
            anchorStart: 10,
          },
          {
            assemblyCtgId: 6,
            name: "ctg53",
            assignedChrName: "Chr01",
            memberCount: 1,
            totalLength: 1_000,
            anchorStart: 20,
          },
          {
            assemblyCtgId: 7,
            name: "ctg502",
            assignedChrName: "Chr01",
            memberCount: 1,
            totalLength: 1_000,
            anchorStart: 30,
          },
          {
            assemblyCtgId: 8,
            name: "ctg497",
            assignedChrName: "Chr01",
            memberCount: 1,
            totalLength: 1_000,
            anchorStart: 40,
          },
          {
            assemblyCtgId: 9,
            name: "ctg50",
            assignedChrName: "Chr01",
            memberCount: 1,
            totalLength: 1_000,
            anchorStart: 50,
          },
          {
            assemblyCtgId: 10,
            name: "ctg49",
            assignedChrName: "Chr01",
            memberCount: 1,
            totalLength: 1_000,
            anchorStart: 60,
          },
        ],
      },
    }),
  );

  const svgMatch = html.match(/<svg class="assembly-track-svg"[^>]*width="([^"]+)"/);
  assert.ok(svgMatch, "expected rendered assembly track svg");

  assert.doesNotMatch(html, /<text class="track-ctg-label[^"]*is-outside/);
  assert.match(html, /<desc data-app-tooltip-source>ctg53 \|/);
  assert.match(html, /<desc data-app-tooltip-source>ctg497 \|/);
});

test("max-scale main track keeps svg width equal to inner width even with a right-edge overflow label", () => {
  const html = renderAssemblyPage(
    createState({
      assembly: {
        chromosomes: [
          { chrName: "Chr01", chrOrder: 1, chrLength: 30_000_000, ctgCount: 2, placedBp: 28_100_000 },
        ],
        trackView: {
          minTickUnitKb: 10_000,
          maxTickCount: 10,
          alignmentLength: 1000,
          minIdentityPct: 0,
        },
        chrCtgs: [
          {
            assemblyCtgId: 5,
            name: "ctg-main",
            assignedChrName: "Chr01",
            memberCount: 1,
            totalLength: 28_000_000,
            anchorStart: 1,
          },
          {
            assemblyCtgId: 6,
            name: "right-edge-overflow-label-very-very-very-long-contig-name",
            assignedChrName: "Chr01",
            memberCount: 1,
            totalLength: 100_000,
            anchorStart: 29_000_000,
          },
        ],
      },
    }),
  );

  const innerWidthMatch = html.match(
    /data-track-role="primary"[\s\S]*?data-track-inner-width="([^"]+)"/,
  );
  assert.ok(innerWidthMatch, "expected primary track inner width");
  const innerWidth = Number(innerWidthMatch[1]);

  const svgWidthMatch = html.match(/<svg class="assembly-track-svg"[^>]*width="([^"]+)"/);
  assert.ok(svgWidthMatch, "expected primary track svg width");
  const svgWidth = Number(svgWidthMatch[1]);

  assert.equal(
    svgWidth,
    innerWidth,
    `expected max-scale primary svg width ${svgWidth} to match inner width ${innerWidth}`,
  );
});

test("companion collinearity band ctg edge stays within the rendered ctg bar after visual gap adjustment", () => {
  const html = renderAssemblyPage(
    createState({
      assembly: {
        chrCtgs: [
          {
            assemblyCtgId: 2,
            name: "ctg-main",
            assignedChrName: "Chr01",
            memberCount: 1,
            totalLength: 10_000_000,
            anchorStart: 100,
            hits: [],
          },
        ],
        supportDatasetId: 22,
        supportChrCtgs: [
          {
            assemblyCtgId: 30,
            name: "support-a",
            assignedChrName: "Chr01",
            memberCount: 1,
            totalLength: 10_000_000,
            anchorStart: 100,
            hits: [
              {
                ctgStart: 1,
                ctgEnd: 10_000_000,
                refStart: 1000,
                refEnd: 10_001_000,
                blockLength: 10_000_000,
              },
            ],
          },
          {
            assemblyCtgId: 31,
            name: "support-b",
            assignedChrName: "Chr01",
            memberCount: 1,
            totalLength: 10_000_000,
            anchorStart: 200,
            hits: [],
          },
        ],
      },
      initializer: {
        datasets: [
          { datasetId: 11, name: "hifiasm", label: "hifiasm" },
          { datasetId: 22, name: "flye", label: "flye" },
        ],
        existingProjects: [{ projectId: 7, primaryDatasetId: 11, supportDatasetIds: [22] }],
      },
    }),
  );

  const supportRectMatch = html.match(/<rect\s+class="track-ctg is-companion"[\s\S]*?x="([^"]+)"[\s\S]*?width="([^"]+)"/);
  assert.ok(supportRectMatch, "expected first companion ctg bar");
  const supportRectX = Number(supportRectMatch[1]);
  const supportRectRight = supportRectX + Number(supportRectMatch[2]);

  const bandMatch = html.match(/<polygon class="track-collinearity-band is-companion"[^>]*points="([^"]+)"/);
  assert.ok(bandMatch, "expected companion-track collinearity band");
  const points = bandMatch[1]
    .trim()
    .split(/\s+/)
    .map((pair) => pair.split(",").map((value) => Number(value)));

  const ctgEdgeLeft = points[0][0];
  const ctgEdgeRight = points[1][0];
  assert.ok(ctgEdgeLeft >= supportRectX - 0.1, `expected band left edge >= bar left edge, got ${ctgEdgeLeft} < ${supportRectX}`);
  assert.ok(
    ctgEdgeRight <= supportRectRight + 0.1,
    `expected band right edge <= bar right edge, got ${ctgEdgeRight} > ${supportRectRight}`,
  );
});

test("identity threshold filters out low-identity collinearity hits", () => {
  const html = renderAssemblyPage(
    createState({
      assembly: {
        trackView: {
          minTickUnitKb: 500,
          maxTickCount: 10,
          alignmentLength: 1000,
          minIdentityPct: 90,
        },
        chrCtgs: [
          {
            assemblyCtgId: 2,
            name: "ctg-main",
            assignedChrName: "Chr01",
            memberCount: 1,
            totalLength: 2000,
            anchorStart: 100,
            hits: [],
          },
        ],
        supportDatasetId: 22,
        supportChrCtgs: [
          {
            assemblyCtgId: 30,
            name: "support-identity",
            assignedChrName: "Chr01",
            memberCount: 1,
            totalLength: 2000,
            anchorStart: 100,
            hits: [
              {
                ctgStart: 1,
                ctgEnd: 800,
                refStart: 100,
                refEnd: 900,
                blockLength: 1200,
                mapq: 60,
                identityPct: 89,
              },
              {
                ctgStart: 900,
                ctgEnd: 1800,
                refStart: 1000,
                refEnd: 1900,
                blockLength: 1200,
                mapq: 30,
                identityPct: 95,
              },
            ],
          },
        ],
      },
      initializer: {
        datasets: [
          { datasetId: 11, name: "hifiasm", label: "hifiasm" },
          { datasetId: 22, name: "flye", label: "flye" },
        ],
        existingProjects: [{ projectId: 7, primaryDatasetId: 11, supportDatasetIds: [22] }],
      },
    }),
  );

  const companionBandCount = (html.match(/track-collinearity-band is-companion/g) || []).length;
  const sceneMatch = html.match(
    /<script type="application\/json" data-track-band-canvas-scene>([^<]*"kind":"main-track"[^<]*)<\/script>/,
  );
  assert.ok(sceneMatch, "expected a main-track canvas scene");
  const scene = JSON.parse(sceneMatch[1]);
  assert.equal(companionBandCount, 1);
  assert.equal(scene.bands.length, 1);
});

test("identity input displays manual percent value without snapping to presets", () => {
  const html = renderAssemblyPage(
    createState({
      assembly: {
        trackView: {
          minTickUnitKb: 500,
          maxTickCount: 10,
          alignmentLength: 1000,
          minIdentityPct: 97,
        },
      },
    }),
  );
  assert.match(
    html,
    /<input\s+id="assembly-track-identity-pct"\s+class="assembly-track-combo-input"\s+type="text"\s+inputmode="numeric"\s+pattern="\[0-9\]\*"\s+value="97"\s+autocomplete="off"[^>]*>/,
  );
});

test("support ds sync persists fallback selection when restored value is invalid", () => {
  const storage = createSupportDsStorageMock(JSON.stringify({ supportDatasetId: 999 }));
  const store = createStore(
    createState({
      session: { workspacePath: "/tmp/workspace-sync-persist", projectId: 77 },
      initializer: {
        datasets: [
          { datasetId: 11, name: "hifiasm", label: "hifiasm" },
          { datasetId: 22, name: "flye", label: "flye" },
        ],
        existingProjects: [{ projectId: 77, primaryDatasetId: 11, supportDatasetIds: [22] }],
      },
      assembly: {
        supportDatasetId: null,
      },
    }),
  );

  const result = __testSyncSupportDatasetSelection(store, storage);

  assert.deepEqual(result, { changed: true, supportDatasetId: 22 });
  assert.equal(storage.setCalls.length, 1);
  assert.deepEqual(JSON.parse(storage.readRawValue()), { supportDatasetId: 22 });
});

test("support ds sync selects first option after first support dataset is appended", () => {
  const storage = createSupportDsStorageMock(null);
  const store = createStore(
    createState({
      session: { workspacePath: "/tmp/workspace-sync-first-append", projectId: 78 },
      initializer: {
        datasets: [
          { datasetId: 11, name: "hifiasm", label: "hifiasm" },
        ],
        existingProjects: [{ projectId: 78, primaryDatasetId: 11, supportDatasetIds: [] }],
      },
      assembly: {
        supportDatasetId: null,
      },
    }),
  );

  assert.deepEqual(
    __testSyncSupportDatasetSelection(store, storage),
    { changed: false, supportDatasetId: null },
  );

  store.setState({
    ...store.getState(),
    initializer: {
      ...store.getState().initializer,
      datasets: [
        { datasetId: 11, name: "hifiasm", label: "hifiasm" },
        { datasetId: 22, name: "flye", label: "flye" },
      ],
      existingProjects: [{ projectId: 78, primaryDatasetId: 11, supportDatasetIds: [22] }],
    },
  });

  const result = __testSyncSupportDatasetSelection(store, storage);

  assert.deepEqual(result, { changed: true, supportDatasetId: 22 });
  assert.equal(storage.setCalls.length, 1);
  assert.deepEqual(JSON.parse(storage.readRawValue()), { supportDatasetId: 22 });
});

test("support dataset selection persists project-scoped main track view state", async () => {
  const persisted = [];
  const store = createStore(
    createState({
      session: { workspacePath: "/tmp/ws", projectId: 7 },
      initializer: {
        datasets: [
          { datasetId: 11, name: "hifiasm", label: "hifiasm" },
          { datasetId: 22, name: "flye", label: "flye" },
        ],
        existingProjects: [{ projectId: 7, primaryDatasetId: 11, supportDatasetIds: [22] }],
      },
      assembly: {
        supportDatasetId: null,
        supportChrCtgs: [],
        finalPathByChr: {
          Chr01: {
            mode: "segments",
            chrName: "Chr01",
            segments: [
              {
                segmentId: "seg-1",
                type: "ctg",
                assemblyCtgId: 8,
                datasetName: "",
                ctgName: "flye_ctg8",
                overallLen: 1200,
                start: 1,
                end: 1200,
              },
            ],
            updatedAt: "1",
          },
        },
        trackView: {
          supportDsCtgLen: 10000,
          minTickUnitKb: 250,
          maxTickCount: 15,
          alignmentLength: 10000,
          minIdentityPct: 95,
        },
      },
    }),
  );

  await __testApplySupportDatasetSelection(store, 22, {
    async loadSupportChrCtgs() {
      return [{ assemblyCtgId: 30, name: "Ctg30" }];
    },
    async persistProjectAssemblyViewState(payload) {
      persisted.push(payload);
    },
  });

  assert.equal(store.getState().assembly.supportDatasetId, 22);
  assert.deepEqual(persisted, [
    {
      workspaceRoot: "/tmp/ws",
      projectId: 7,
      supportDatasetId: 22,
      trackView: {
        supportDsCtgLen: 10000,
        minTickUnitKb: 250,
        maxTickCount: 15,
        alignmentLength: 10000,
        minIdentityPct: 95,
      },
      supportDsCtgLenRulesByChr: {},
      supportMirroredCtgs: [],
      hiddenPrimaryCtgIds: [],
      hiddenPrimaryCtgIdsByChr: {},
      trackDragOffsets: [],
      subviewTrackDragOffsets: [],
      subviewAnchorStateByKey: {},
      subviewHistoryByKey: {},
      trackScrollState: store.getState().assembly.trackScrollState,
      subviewTrackScrollState: store.getState().assembly.subviewTrackScrollState,
      finalPathTrackScrollState: store.getState().assembly.finalPathTrackScrollState,
      membersCardCollapsed: true,
      finalPathViewMode: "graph",
      finalPathByChr: store.getState().assembly.finalPathByChr,
      degapProjectState: {},
    },
  ]);
});


test("four dataset Assembly renders all four project datasets on both top and bottom track menus", () => {
  const html = renderAssemblyPage(createState({
    initializer: {existingProjects:[{projectId:7, primaryDatasetId:11, supportDatasetIds:[22,33,44]}],
      datasets:[11,22,33,44].map(datasetId=>({datasetId,name:datasetId === 22 ? "nextdenovo_with_a_very_long_name" : `ds-${datasetId}`}))},
    assembly: {supportDatasetId:22, primaryTrackDatasetId:33, supportChrCtgs:[]},
  }));
  const options = html.match(/<select[^>]*id="assembly-support-dataset-id"[^>]*>([\s\S]*?)<\/select>/)?.[1];
  assert.ok(options, "top track dataset select is rendered");
  assert.deepEqual([...options.matchAll(/<option value="(\d+)"/g)].map(match=>Number(match[1])), [11,22,33,44]);
  const primaryOptions = html.match(/<select[^>]*id="assembly-primary-dataset-id"[^>]*>([\s\S]*?)<\/select>/)?.[1];
  assert.ok(primaryOptions, "bottom track dataset select is rendered");
  assert.deepEqual([...primaryOptions.matchAll(/<option value="(\d+)"/g)].map(match=>Number(match[1])), [11,22,33,44]);
  assert.match(primaryOptions, /<option value="33" selected>/);
  assert.match(html, /<select[^>]*id="assembly-support-dataset-id"[^>]*hidden/);
  assert.match(html, /id="assembly-support-dataset-id-toggle"[^>]*aria-haspopup="listbox"[^>]*aria-expanded="false"[^>]*aria-controls="assembly-support-dataset-id-menu"/);
  const menu = html.match(/<div id="assembly-support-dataset-id-menu" class="assembly-track-combo-menu is-hidden"[^>]*>([\s\S]*?)<\/div>/)?.[1];
  assert.ok(menu, "top track datasets use the same menu class as numeric presets");
  assert.deepEqual([...menu.matchAll(/data-support-dataset-option="(\d+)"/g)].map(match => Number(match[1])), [11,22,33,44]);
  assert.match(menu, /class="assembly-track-combo-option is-active" data-support-dataset-option="22" role="option" aria-selected="true"/);
  assert.match(menu, /class="assembly-track-combo-option" data-support-dataset-option="33"/);
  const css = readStylesheetTree(new URL("../../../../styles/components.css", import.meta.url), "utf8");
  assert.match(css, /\.assembly-track-select-shell\.is-support\s*\{[^}]*overflow:\s*visible;/);
  assert.match(css, /\.assembly-support-dataset-value\s*\{[^}]*display:\s*none;/);
  assert.doesNotMatch(menu, /data-app-tooltip=/);
  assert.match(menu, /data-support-dataset-option="22"[^>]*>nextdenovo_with_a_very_long_name<\/button>/);
  assert.match(html, /id="assembly-support-dataset-id-toggle"[^>]*aria-label="上轨数据集: nextdenovo_with_a_very_long_name"/);
  assert.equal((html.match(/is-track-picker/g) || []).length, 2);
  assert.doesNotMatch(html.split('data-main-track-labels')[0], /data-support-dataset-option|data-support-dataset-label/);
  assert.match(
    html,
    /<span class="assembly-track-label-name[^"]*"[^>]*data-track-label-role="support"[^>]*>nextdenovo_with_a_very_long_name<\/span><div[^>]*is-track-picker[^>]*data-track-combo-field="supportDatasetId"[\s\S]*?<\/div><span class="assembly-track-role-marker" data-app-tooltip="Auxiliary（辅助数据集）" aria-label="Auxiliary（辅助数据集）">\[A\]<\/span>/,
  );
  assert.match(
    html,
    /<span class="assembly-track-label-name[^"]*"[^>]*data-track-label-role="primary"[^>]*>ds-33<\/span><div[^>]*is-track-picker[^>]*data-track-combo-field="primaryTrackDatasetId"[\s\S]*?<\/div><span class="assembly-track-role-marker" data-app-tooltip="Primary（主数据集）" aria-label="Primary（主数据集）">\[P\]<\/span>/,
  );
  assert.match(css, /\.assembly-track-combo\.is-track-picker\s*\{[^}]*flex:\s*0 0 auto;[^}]*min-width:\s*18px;/);
  assert.match(css, /\.assembly-track-label-row\s*\{[^}]*height:\s*var\(--track-label-row-height,\s*18px\);[^}]*line-height:\s*1;/);
  assert.match(html, /data-main-track-labels style="[^"]*--track-label-row-height:18px"/);
  assert.match(css, /\.assembly-track-label-name\.is-track-selectable:hover\s*\{/);
  assert.doesNotMatch(css, /\.assembly-track-label-row\.is-track-selectable:hover\s*\{/);
  const popupRule = css.match(/\.assembly-track-select-shell\.is-support \.assembly-track-combo-menu\s*\{([^}]*)\}/)?.[1];
  assert.match(popupRule, /grid-template-columns:\s*minmax\(0,\s*1fr\);/);
  assert.doesNotMatch(popupRule, /width:\s*max-content|right:\s*auto/);
  const optionRule = css.match(/\.assembly-track-select-shell\.is-support \.assembly-track-combo-option\s*\{([^}]*)\}/)?.[1];
  for (const declaration of ["min-width: 0;", "overflow: hidden;", "text-overflow: ellipsis;", "white-space: nowrap;"]) {
    assert.ok(optionRule.includes(declaration), declaration);
  }


});


test("Local View SVG fallback overrides canvas-ready transparency when the drag class is on the scroll itself", () => {
  const css = readStylesheetTree(new URL("../../../../styles/components.css", import.meta.url), "utf8");
  for (const tone of ["", ".is-companion"]) {
    const selector = `.assembly-track-scroll.is-subview-track-drag-preview.is-track-band-canvas-ready .subview-track-svg .track-collinearity-band${tone}[data-track-band-proxy="1"]`;
    const index = css.indexOf(selector);
    assert.ok(index >= 0, `missing self-container fallback: ${selector}`);
    const rule = css.slice(index, css.indexOf("}", index));
    assert.ok(rule.includes("fill: var(--alignment-band-paint-fill"));
    assert.ok(rule.includes("stroke: var(--alignment-band-paint-stroke"));
  }
  assert.match(css, /\.is-subview-band-canvas-drag-preview \.subview-track-svg \.track-collinearity-band\[data-track-band-proxy="1"\],[\s\S]*?display: none;/);
});

test("overlapping Main and Local contigs keep opaque outlines and translucent fills", () => {
  const css = readStylesheetTree(new URL("../../../../styles/components.css", import.meta.url));
  assert.match(css, /\.assembly-track-svg:not\(\.assembly-final-path-svg\) \.track-ctg,[\s\S]*?fill-opacity: 0\.68;/);
  assert.doesNotMatch(css, /\.track-ctg\s*\{[^}]*[^-]opacity:/);
});

test("top and bottom length filters act independently on each track and never filter mirror tracks", () => {
  const html = renderAssemblyPage(createState({
    initializer: {
      datasets: [
        { datasetId: 11, name: "hifiasm", label: "hifiasm" },
        { datasetId: 22, name: "flye", label: "flye" },
        { datasetId: 33, name: "canu", label: "canu" },
      ],
      existingProjects: [{ projectId: 7, primaryDatasetId: 11, supportDatasetIds: [22, 33] }],
    },
    assembly: {
      supportDatasetId: 11,
      primaryTrackDatasetId: 33,
      trackView: {
        supportDsCtgLen: 20000,
        primaryDsCtgLen: 15000,
        primaryTrackDatasetId: 33,
      },
      supportChrCtgs: [
        { assemblyCtgId: 101, name: "top_short", totalLength: 10000, anchorStart: 100, hits: [] },
        { assemblyCtgId: 102, name: "top_long", totalLength: 25000, anchorStart: 1000, hits: [] },
      ],
      chrCtgs: [
        { assemblyCtgId: 201, name: "bottom_short", totalLength: 12000, anchorStart: 100, hits: [] },
        { assemblyCtgId: 202, name: "bottom_long", totalLength: 18000, anchorStart: 1000, hits: [] },
      ],
      supportMirroredCtgs: [
        {
          datasetId: 22,
          datasetName: "flye",
          chrName: "Chr01",
          assemblyCtgId: 301,
          name: "mirror_short",
          totalLength: 3000,
          lengthBp: 3000,
          startBp: 1,
          endBp: 3000,
          anchorStart: 500,
          hits: [],
        },
      ],
    },
  }));

  assert.doesNotMatch(html, /data-track-contig-id="101"/);
  assert.match(html, /data-track-contig-id="102"[^>]*data-track-role="support"/);
  assert.doesNotMatch(html, /data-track-contig-id="201"/);
  assert.match(html, /data-track-contig-id="202"[^>]*data-track-role="primary"[^>]*data-track-dataset-id="33"/);
  assert.match(html, /data-track-contig-id="301"[^>]*data-track-role="support"[^>]*data-track-is-mirror="1"/);
  assert.match(html, /辅助数据集轨道（hifiasm）/);
  assert.match(html, /主数据集轨道（canu）/);
});

test("swapping main view top and bottom datasets keeps globally unified per-dataset color slots across main, mirror, and final path", () => {
  const html = renderAssemblyPage(createState({
    initializer: {
      datasets: [
        { datasetId: 11, name: "DS1_hifiasm", label: "DS1_hifiasm" },
        { datasetId: 22, name: "DS2_flye", label: "DS2_flye" },
        { datasetId: 33, name: "DS3_verkko", label: "DS3_verkko" },
      ],
      existingProjects: [{ projectId: 7, primaryDatasetId: 11, supportDatasetIds: [22, 33] }],
    },
    assembly: {
      supportDatasetId: 11,
      primaryTrackDatasetId: 33,
      trackView: {
        primaryTrackDatasetId: 33,
      },
      supportChrCtgs: [
        {
          assemblyCtgId: 101,
          datasetId: 11,
          datasetName: "DS1_hifiasm",
          name: "ptg000012l",
          totalLength: 40000,
          anchorStart: 100,
          hits: [{ refStart: 100, refEnd: 20000, ctgStart: 1, ctgEnd: 19900, identityPct: 99, strand: "+" }],
        },
      ],
      chrCtgs: [
        {
          assemblyCtgId: 301,
          datasetId: 33,
          datasetName: "DS3_verkko",
          name: "contig-0003405",
          totalLength: 35000,
          anchorStart: 100,
          hits: [{ refStart: 100, refEnd: 20000, ctgStart: 1, ctgEnd: 19900, identityPct: 98, strand: "-" }],
        },
      ],
      supportMirroredCtgs: [
        {
          datasetId: 22,
          datasetName: "DS2_flye",
          chrName: "Chr01",
          assemblyCtgId: 201,
          name: "flye_mirror",
          totalLength: 10000,
          lengthBp: 10000,
          startBp: 1,
          endBp: 10000,
          anchorStart: 500,
          hits: [],
        },
      ],
      finalPathViewMode: "graph",
      finalPathByChr: {
        Chr01: {
          mode: "segments",
          segments: [
            {
              segmentId: "fp-ds3",
              type: "ctg",
              assemblyCtgId: 301,
              datasetId: 33,
              datasetName: "DS3_verkko",
              ctgName: "contig-0003405",
              orientation: "-",
              start: 1,
              end: 20000,
              overallLen: 35000,
            },
            {
              segmentId: "fp-ds1",
              type: "ctg",
              assemblyCtgId: 101,
              datasetId: 11,
              datasetName: "DS1_hifiasm",
              ctgName: "ptg000012l",
              orientation: "+",
              start: 1,
              end: 15000,
              overallLen: 40000,
            },
          ],
        },
      },
    },
  }));

  // Main View top track shows DS1 (primary blue, no is-companion), bottom track shows DS3 (companion beige), mirror track shows DS2 (companion beige).
  const topCtgGroup = html.match(/<g class="([^"]*)"[^>]*data-track-contig-id="101"/)?.[1] || "";
  const bottomCtgGroup = html.match(/<g class="([^"]*)"[^>]*data-track-contig-id="301"/)?.[1] || "";
  const mirrorCtgGroup = html.match(/<g class="([^"]*)"[^>]*data-track-contig-id="201"/)?.[1] || "";
  assert.ok(topCtgGroup.includes("track-ctg-group") && !topCtgGroup.includes("is-companion"), `DS1 on top stays blue: ${topCtgGroup}`);
  assert.ok(bottomCtgGroup.includes("is-companion"), `DS3 on bottom stays beige: ${bottomCtgGroup}`);
  assert.ok(mirrorCtgGroup.includes("is-companion"), `DS2 mirror stays beige: ${mirrorCtgGroup}`);

  // Collinearity legend renders a single neutral light-gray identity gradient bar.
  assert.match(html, /var\(--alignment-legend-neutral-low/);

  // Final Path segments keep the exact same dataset-object colors as Main View (DS3 -> companion beige, DS1 -> primary blue).
  const fpDs3Group = html.match(/<g\s+class="([^"]*)"\s+data-final-path-segment-id="fp-ds3"/)?.[1] || "";
  const fpDs1Group = html.match(/<g\s+class="([^"]*)"\s+data-final-path-segment-id="fp-ds1"/)?.[1] || "";
  assert.ok(fpDs3Group.includes("is-companion"), `Final Path DS3 stays beige: ${fpDs3Group}`);
  assert.ok(fpDs1Group.includes("track-ctg-group") && !fpDs1Group.includes("is-companion"), `Final Path DS1 stays blue: ${fpDs1Group}`);

  // Unified Tel/Cen pill toggles render across Main View and Final Path.
  assert.match(html, /class="end-marker-pill is-tel is-active"/);
  assert.match(html, /class="end-marker-pill is-cen is-active"/);
});
