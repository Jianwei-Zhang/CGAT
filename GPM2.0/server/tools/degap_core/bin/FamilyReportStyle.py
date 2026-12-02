"""Static inline assets for the offline L/R family report. No job data in JS."""

CSS = """
:root {
  --fr-left:#2b6cb0;--fr-right:#c97a16;--flank-orig:#cbd5e1;
  --flank-l:#8fa3b8;--flank-r:#a3b5c7;
  --svg-guide:#e5e7eb;--svg-grid:#d1d5db;
}
html[data-theme="dark"] {
  --fr-left:#5c98d4;--fr-right:#e09c44;--flank-orig:#475569;
  --flank-l:#4d6078;--flank-r:#5d728a;
  --svg-guide:#263240;--svg-grid:#344354;
}
body {background:var(--bg)}
.fr-status-plate {display:inline-flex;align-items:center;height:22px;padding:0 9px;border-radius:5px;font-size:11.5px;font-weight:650;line-height:1;letter-spacing:0.01em;border:1px solid transparent;white-space:nowrap;flex-shrink:0}
.fr-status-plate.is-closed {background:var(--tone-ok-bg);color:var(--tone-ok-ink);border-color:var(--tone-ok-line)}
.fr-status-plate.is-unclosed {background:var(--tone-err-bg);color:var(--tone-err-ink);border-color:var(--tone-err-line)}
.sheet {max-width:1200px;margin:0 auto;padding:20px 24px 40px;background:transparent}
.sheet h2,.sheet h3,.sheet p,.sheet figure {margin:0}
.sheet h2 {font-size:var(--text-card);line-height:1.3;font-weight:650;color:var(--ink)}
.sheet h3 {font-size:12.5px;font-weight:650;color:var(--ink);margin:0}
.section-title,.section-head-left,.player-bar,.controls,.fr-legend,.pills,.subhead-row,.fr-meta-row {display:flex;align-items:center;flex-wrap:wrap;gap:6px 12px}
.section-title {justify-content:space-between}
.section-head-left {gap:8px;flex-wrap:nowrap}
.subhead-row {justify-content:space-between;margin-bottom:8px}
.lang-switch {display:inline-flex;align-items:center;height:28px;background:var(--surface-muted);border:1px solid var(--border-subtle);border-radius:6px;padding:2px;gap:1px;flex-shrink:0}
.lang-switch button {height:22px;font-family:var(--font-sans);font-size:var(--text-sm);font-weight:500;border:0;background:transparent;color:var(--text-secondary);padding:0 9px;border-radius:4px;cursor:pointer;min-width:34px;transition:background-color .12s ease,color .12s ease}
.lang-switch button:hover:not([aria-pressed="true"]) {background:var(--surface-hover);color:var(--text-primary)}
.lang-switch button[aria-pressed="true"] {background:var(--surface-panel);color:var(--brand);font-weight:650;box-shadow:0 1px 2px rgba(15,23,42,.08)}
.fr-theme-wrap {display:inline-flex;align-items:center;flex-shrink:0}
.fr-theme-wrap button {display:inline-flex;align-items:center;justify-content:center;width:28px;height:28px;padding:0;border:1px solid var(--border-subtle);border-radius:6px;background:var(--surface-panel);color:var(--text-secondary);cursor:pointer;transition:background-color .12s ease,border-color .12s ease,color .12s ease}
.fr-theme-wrap button:hover {background:var(--surface-hover);border-color:var(--border-default);color:var(--text-primary)}
.fr-theme-wrap .ico-sun {display:none}
.fr-theme-wrap .ico-moon {display:block}
html[data-theme="dark"] .fr-theme-wrap .ico-moon {display:none}
html[data-theme="dark"] .fr-theme-wrap .ico-sun {display:block}
.ov-head-meta {font-size:var(--text-sm);color:var(--text-secondary);font-family:var(--font-mono);font-variant-numeric:tabular-nums;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;max-width:100%}
.fr-ov-kpis {display:grid;grid-template-columns:repeat(3,minmax(0,1fr));border:1px solid var(--border);border-radius:var(--radius-sm);background:var(--surface-subtle);overflow:hidden}
.fr-ov-kpi {padding:11px 16px;border-right:1px solid var(--border);min-width:0;display:flex;flex-direction:column;gap:4px}
.fr-ov-kpi:last-child {border-right:0}
.fr-ov-kpi > span {display:flex;flex-direction:column;gap:2px;font-size:11px;font-weight:500;color:var(--ink-muted);line-height:1.25}
.fr-ov-kpi > span b {display:block;font-size:18px;font-weight:700;color:var(--ink);font-family:var(--font-mono);font-variant-numeric:tabular-nums;letter-spacing:-0.02em;line-height:1.2;margin-top:1px;overflow-wrap:anywhere}
.fr-ov-kpi.is-ok > span b {color:var(--gen-closed)}
.fr-ov-kpi.is-err > span b {color:var(--err-ink)}
.fr-ov-kpi.is-muted > span b {color:var(--ink-muted)}
.fr-ov-sub {display:flex;align-items:center;flex-wrap:wrap;gap:4px 8px;font-size:11.5px;color:var(--ink-secondary);line-height:1.3;font-variant-numeric:tabular-nums}
.fr-ov-sub b {font-family:var(--font-mono);font-weight:600;color:var(--ink)}
.fr-ov-sub-muted {color:var(--ink-muted)}
.fr-ov-sub-ok {color:var(--tone-ok-ink);font-weight:550}
.fr-ov-sub-err {color:var(--tone-err-ink);font-weight:600}
.fr-lr-track {display:flex;width:100%;height:5px;border-radius:999px;overflow:hidden;background:var(--surface-muted);gap:1px;margin-top:2px}
.fr-lr-seg-l {display:block;height:100%;background:var(--fr-left)}
.fr-lr-seg-r {display:block;height:100%;background:var(--fr-right)}
.fr-id-fill {display:block;height:100%;background:var(--gen-closed)}
.fr-ov-subblock {margin-top:14px;padding-top:14px;border-top:1px solid var(--border)}
.ov-sub-head {display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:6px 12px;margin-bottom:8px}
.ov-sub-left {display:inline-flex;align-items:center;flex-wrap:wrap;gap:6px 8px}
.ov-sub-head h3 {font-size:13px;font-weight:650;color:var(--ink);margin:0}
button[data-rt-open] {width:100%;display:flex;align-items:center;gap:6px 12px;flex-wrap:wrap;margin-top:12px;padding:8px 12px;border:1px solid var(--border-subtle);border-radius:var(--radius);background:var(--surface-subtle);font-family:var(--font-sans);font-size:var(--text-xs);color:var(--text-secondary);font-variant-numeric:tabular-nums;text-align:left;cursor:pointer;transition:border-color .12s ease,background-color .12s ease,box-shadow .12s ease}
button[data-rt-open]:hover {border-color:var(--brand);background:var(--surface-panel);box-shadow:0 1px 3px rgba(15,23,42,.06)}
.ov-rt-head {display:inline-flex;align-items:center;gap:5px;white-space:nowrap;color:var(--text-muted)}
.ov-rt-head b {color:var(--text-primary);font-family:var(--font-mono);font-weight:600}
.ov-rt-track {flex:1 1 150px;min-width:100px;display:flex;height:7px;border-radius:999px;overflow:hidden;background:var(--surface-muted);gap:1px}
.ov-rt-seg {display:block;height:100%}
.ov-rt-legend {display:inline-flex;align-items:center;gap:4px 10px;flex-wrap:wrap}
.ov-rt-item {display:inline-flex;align-items:center;gap:4px;white-space:nowrap}
.ov-rt-item b {font-family:var(--font-mono);font-weight:600;color:var(--text-primary)}
.ov-rt-dot {display:inline-block;width:7px;height:7px;border-radius:2px;flex-shrink:0}
.ov-rt-more {margin-left:auto;color:var(--accent);font-weight:600;white-space:nowrap}
dialog.story-dialog {width:min(1020px,calc(100vw - 28px));max-height:calc(100vh - 36px);padding:0;border:1px solid var(--border-default);border-radius:var(--radius);background:var(--surface-panel);color:var(--text-primary);box-shadow:0 20px 50px rgba(15,23,42,.24);overflow:hidden}
dialog.story-dialog::backdrop {background:rgba(15,23,42,.45);backdrop-filter:blur(2px)}
.dlg-head {display:flex;align-items:center;justify-content:space-between;gap:12px;padding:12px 18px;border-bottom:1px solid var(--border-subtle);background:var(--surface-panel)}
.dlg-head h3 {margin:0;font-size:var(--text-card);font-weight:650;color:var(--text-primary)}
button[data-rt-close] {width:28px;height:28px;border-radius:var(--radius-sm);border:1px solid var(--border-subtle);background:var(--surface-subtle);color:var(--text-secondary);font-size:16px;line-height:1;cursor:pointer;display:inline-flex;align-items:center;justify-content:center}
button[data-rt-close]:hover {border-color:var(--border-default);background:var(--surface-hover);color:var(--text-primary)}
.dlg-body {padding:14px 18px 18px;overflow-y:auto;max-height:calc(100vh - 96px)}
.story-meta-strip {display:flex;flex-wrap:wrap;gap:6px 16px;align-items:center;font-size:var(--text-sm);color:var(--text-secondary);font-variant-numeric:tabular-nums}
.story-meta-strip b {color:var(--text-primary);font-family:var(--font-mono);font-weight:600}
.ov-rt-strip {margin:0 0 12px;padding:8px 12px;border:1px solid var(--border-subtle);border-radius:var(--radius-sm);background:var(--surface-subtle)}
.ov-rt-params {margin:12px 0 8px;font-size:var(--text-xs);color:var(--text-muted);font-variant-numeric:tabular-nums}
.fr-rt-charts {display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:12px;margin-bottom:12px}
.ov-svg-scroll {max-height:320px;overflow-y:auto;width:100%}
.ov-svg {width:100%;display:block;height:auto}
.ov-svg text {font-family:var(--font-sans)}
.ov-bar-lbl {font-size:10.5px;fill:var(--text-secondary);font-family:var(--font-mono)}
.ov-bar-val {font-size:10px;fill:var(--text-muted);font-family:var(--font-mono)}
.ov-ax-txt {font-size:9.5px;fill:var(--text-muted);font-family:var(--font-mono)}
.ov-rt-table-wrap {overflow-x:auto;border:1px solid var(--border-subtle);border-radius:var(--radius-sm);background:var(--surface-panel)}
.ov-rt-table {width:100%;border-collapse:collapse;table-layout:fixed;font-size:var(--text-sm);text-align:left}
.ov-rt-table th,.ov-rt-table td {padding:7px 12px;font-size:var(--text-sm);border-top:0;border-bottom:1px solid var(--border-subtle);vertical-align:middle}
.ov-rt-table thead th {font-size:var(--text-xs);font-weight:600;color:var(--text-secondary);background:var(--surface-subtle);white-space:nowrap}
.ov-rt-table tbody th[scope="row"] {background:transparent;color:var(--text-primary);font-weight:500;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.ov-rt-table tbody tr:hover > td,.ov-rt-table tbody tr:hover > th {background:var(--surface-subtle)}
.ov-rt-table tbody tr:last-child > * {border-bottom:0}
.ov-rt-table .col-unit {width:34%}
.ov-rt-table .col-stage {width:15%;white-space:nowrap;color:var(--text-secondary)}
.ov-rt-table .col-num {width:13%;text-align:right;white-space:nowrap;font-variant-numeric:tabular-nums}
.ov-rt-table .col-status {width:12%;text-align:center;white-space:nowrap}
.rt-badge {display:inline-flex;align-items:center;gap:4px;padding:1px 7px;border-radius:3px;font-size:var(--text-xs);font-weight:550;line-height:1.4;border:1px solid transparent;white-space:nowrap}
.rt-badge.tone-ok {color:var(--tone-ok-ink);background:var(--tone-ok-bg);border-color:var(--tone-ok-line)}
.rt-badge.tone-err {color:var(--tone-err-ink);background:var(--tone-err-bg);border-color:var(--tone-err-line)}
.rt-badge.tone-info {color:var(--tone-info-ink);background:var(--tone-info-bg);border-color:var(--tone-info-line)}
.rt-badge.tone-warn {color:var(--tone-warn-ink);background:var(--tone-warn-bg);border-color:var(--tone-warn-line)}
.rt-badge.tone-muted {color:var(--muted-ink);background:var(--muted-bg);border-color:var(--muted-border)}
.fr-rt-empty {padding:12px 14px;margin-bottom:12px;border:1px dashed var(--border-default);border-radius:var(--radius-sm);background:var(--surface-subtle);font-size:var(--text-sm);color:var(--text-secondary);line-height:1.5}
.chapter {background:var(--surface);border:1px solid var(--border);border-radius:var(--radius-md);box-shadow:var(--shadow-xs);margin-bottom:16px;overflow:hidden}
.sheet .section-title {background:transparent;border-bottom:1px solid var(--border);padding:12px 20px;margin:0}
.chapter-body {padding:16px 20px}
.fr-legend {gap:4px 12px;font-size:11px;color:var(--ink-muted)}
.fr-leg-item {display:inline-flex;align-items:center;gap:5px;white-space:nowrap}
.fr-swatch {display:inline-block;width:10px;height:7px;border-radius:2px;flex-shrink:0}
.fr-swatch.is-orig {background:var(--flank-orig)}
.fr-swatch.is-l {background:var(--fr-left)}
.fr-swatch.is-r {background:var(--fr-right)}
.fr-swatch.is-bridge {background:var(--gen-closed)}
.fr-swatch.is-flank-l {background:var(--flank-l)}
.fr-swatch.is-flank-r {background:var(--flank-r)}
.fr-swatch.is-unclosed {background:repeating-linear-gradient(-45deg,var(--err-bg),var(--err-bg) 2px,var(--err-border) 2px,var(--err-border) 4px);border:1px solid var(--err-border)}
.fr-dot {display:inline-block;width:7px;height:7px;border-radius:999px;flex-shrink:0}
.fr-dot.is-acc {background:var(--gen-closed)}
.fr-dot.is-prot {background:var(--ink-muted)}
.fr-dot.is-ret {background:var(--fr-right)}
.fr-player-frame {border:1px solid var(--border);border-radius:var(--radius-sm);background:var(--surface-subtle);overflow:hidden}
.player-bar {display:flex;align-items:center;justify-content:flex-start;flex-wrap:wrap;gap:6px 10px;padding:7px 12px;margin:0;background:var(--surface-panel);border-bottom:1px solid var(--border)}
.controls {display:inline-flex;align-items:center;gap:4px;flex-shrink:0}
.controls button {height:24px;font-family:var(--font-sans);font-size:11.5px;font-weight:600;border:1px solid var(--accent-border);background:var(--accent-soft);color:var(--brand);border-radius:5px;cursor:pointer;padding:0 9px;display:inline-flex;align-items:center;justify-content:center;transition:background-color .12s ease,border-color .12s ease,color .12s ease}
.controls button:disabled {opacity:.38;cursor:default}
.controls button:hover:not(:disabled) {border-color:var(--brand);background:var(--brand);color:#fff}
.controls .play[aria-pressed="true"] {background:var(--brand);border-color:var(--brand);color:#fff}
.controls button[data-speed] {height:24px;min-width:30px;padding:0 7px;font-family:var(--font-mono);font-size:11px;font-weight:600;border:1px solid var(--border-subtle);border-radius:5px;color:var(--ink-secondary);background:var(--surface-subtle)}
.controls button[data-speed]:hover:not(:disabled) {border-color:var(--accent);color:var(--accent);background:var(--accent-soft)}
.controls button[data-speed][aria-pressed="true"] {border-color:var(--accent);background:var(--accent-soft);color:var(--accent)}
.pills {display:inline-flex;align-items:center;flex-wrap:wrap;gap:3px;padding:2px;background:var(--surface-muted);border:1px solid var(--border-subtle);border-radius:6px;max-height:64px;overflow:auto;min-width:0}
.pills button {height:24px;font-family:var(--font-mono);font-size:11px;font-weight:500;padding:0 10px;border-radius:4px;border:1px solid transparent;background:transparent;color:var(--ink-secondary);cursor:pointer;white-space:nowrap;transition:background-color .12s ease,color .12s ease,border-color .12s ease,box-shadow .12s ease}
.pills button:hover:not([aria-current="step"]) {background:var(--surface-panel);color:var(--ink);border-color:var(--border-subtle)}
.pills [aria-current="step"] {background:var(--surface-panel);color:var(--brand);border-color:transparent;font-weight:700;box-shadow:inset 0 0 0 1.5px var(--brand)}
.pills button[data-outcome="stop"] {color:var(--tone-err-ink)}
.pills button[data-outcome="stop"][aria-current="step"] {color:var(--tone-err-ink);box-shadow:inset 0 0 0 1.5px var(--gen-gap)}
.pills button[data-outcome="backoff"] {color:var(--warn-ink)}
.pills button[data-outcome="backoff"][aria-current="step"] {color:var(--warn-ink);box-shadow:inset 0 0 0 1.5px var(--fr-right)}
html[data-theme="dark"] .controls button:hover:not(:disabled),html[data-theme="dark"] .controls .play[aria-pressed="true"] {color:#0f1419}
.scene {background:var(--surface-subtle);border:1px solid var(--border);border-radius:var(--radius-sm);padding:8px 10px}
.fr-player-frame > .scene {border:0;border-radius:0;padding:8px 10px 6px}
.graphic {width:100%;display:block;height:auto}
.canvas {min-width:0}
.graphic text {font-family:var(--font-sans);font-size:11px;fill:var(--ink-secondary)}
.graphic .label {font-size:11.5px;font-weight:650;fill:var(--ink)}
.graphic .delta {font-size:10px;fill:#ffffff;font-weight:600;font-family:var(--font-mono)}
.graphic .tick {font-size:9.5px;fill:var(--ink-muted);font-family:var(--font-mono)}
.graphic .ver-tag {font-size:9.5px;font-weight:650;font-family:var(--font-mono);fill:var(--ink-secondary)}
.graphic .ver-tag-l {fill:var(--fr-left)}
.graphic .ver-tag-r {fill:var(--fr-right)}
.graphic .anchor-line {stroke:var(--ink-muted);stroke-opacity:.58}
.graphic .anchor-tag {font-size:9px;font-weight:650;font-family:var(--font-mono);fill:var(--ink-secondary)}
.graphic .gap-bracket {stroke:var(--gen-closed);fill:none}
.graphic .gap-pill-bg {fill:var(--surface-panel);fill-opacity:.95;stroke:var(--tone-ok-line);stroke-width:.75}
.graphic .gap-pill-txt {font-size:9.5px;font-weight:600;font-family:var(--font-mono);fill:var(--tone-ok-ink)}
.graphic .ov-zone-txt {font-size:9.5px;font-weight:550;font-family:var(--font-mono);fill:var(--tone-ok-ink);fill-opacity:.88}
.graphic .gap-core-band {fill:var(--gen-closed);fill-opacity:.22;stroke:none}
.graphic .gap-core-edge {fill:none;stroke:var(--gen-closed);stroke-width:.85;stroke-opacity:.58}
.graphic .gap-trim-band {fill:var(--fr-left);fill-opacity:.18;stroke:none}
.graphic .gap-trim-edge {fill:none;stroke:var(--fr-left);stroke-width:.85;stroke-opacity:.5}
.graphic .callout-leader {fill:none;stroke:var(--gen-closed);stroke-width:.75;stroke-opacity:.55}
.graphic .unclosed-pill-bg {fill:var(--tone-err-bg);fill-opacity:.95;stroke:var(--tone-err-line);stroke-width:.75}
.graphic .unclosed-pill-txt {font-size:9.5px;font-weight:600;font-family:var(--font-mono);fill:var(--tone-err-ink)}
.graphic .match-bar {fill:var(--gen-closed);fill-opacity:.86}
.graphic .overhang-bar {fill:var(--gen-gap);fill-opacity:.9}
.graphic .coord-tag {font-size:9.5px;font-family:var(--font-mono);fill:var(--ink-secondary)}
.graphic .val-l {font-size:10px;fill:var(--fr-left);font-weight:650;font-family:var(--font-mono)}
.graphic .val-r {font-size:10px;fill:var(--fr-right);font-weight:650;font-family:var(--font-mono)}
.graphic .seg-orig {fill:var(--flank-orig)}
.graphic .seg-flank-l {fill:var(--flank-l)}
.graphic .seg-flank-r {fill:var(--flank-r)}
.graphic .seg-l {fill:var(--fr-left)}
.graphic .seg-r {fill:var(--fr-right)}
.graphic .seg-bridge {fill:var(--gen-closed)}
.graphic .overlap-bridge,.graphic .synteny-subblock {stroke:none}
.graphic .ribbon-edge {fill:none;stroke:var(--gen-closed);stroke-width:.6;stroke-opacity:.34}
.graphic .synteny-bg {fill:var(--ink-muted);fill-opacity:.10;stroke:none}
.graphic .synteny-bg-edge {fill:none;stroke:var(--ink-muted);stroke-width:.5;stroke-opacity:.25}
.graphic .synteny-inv {fill:var(--gen-gap);fill-opacity:.11;stroke:none}
.graphic .synteny-inv-edge {fill:none;stroke:var(--gen-gap);stroke-width:.5;stroke-opacity:.32}
.graphic .step-align-sub {fill:var(--fr-right);fill-opacity:.13;stroke:none}
.graphic .step-align-edge {fill:none;stroke:var(--fr-right);stroke-width:.7;stroke-opacity:.52;stroke-dasharray:3 2}
.graphic .step-align-inv {fill:var(--gen-gap);fill-opacity:.13;stroke:none}
.graphic .step-align-inv-edge {fill:none;stroke:var(--gen-gap);stroke-width:.7;stroke-opacity:.48;stroke-dasharray:3 2}
.graphic .step-pill-bg {fill:var(--surface-panel);fill-opacity:.95;stroke:var(--warn-border);stroke-width:.75}
.graphic .step-pill-txt {font-size:9.5px;font-weight:550;font-family:var(--font-mono);fill:var(--warn-ink)}
.graphic .stop-cap {fill:none;stroke:var(--gen-gap);stroke-width:2.2;stroke-linecap:round}
.graphic .stop-pill-bg {fill:var(--tone-err-bg);fill-opacity:.96;stroke:var(--tone-err-line);stroke-width:.85}
.graphic .stop-pill-txt {font-size:9.5px;font-weight:600;font-family:var(--font-mono);fill:var(--tone-err-ink)}
.graphic .backoff-cap {fill:none;stroke:var(--fr-right);stroke-width:2;stroke-dasharray:2.5 2;stroke-linecap:round}
.graphic .backoff-pill-bg {fill:var(--warn-bg);fill-opacity:.96;stroke:var(--warn-border);stroke-width:.85}
.graphic .backoff-pill-txt {font-size:9.5px;font-weight:600;font-family:var(--font-mono);fill:var(--warn-ink)}
.graphic .svg-guide {stroke:var(--svg-guide)}
.graphic .svg-grid {stroke:var(--svg-grid)}
.graphic .seg-sep,.graphic .seg-break,.graphic .dot-ring {stroke:var(--surface-subtle)}
.graphic .line-l {stroke:var(--fr-left)}
.graphic .line-r {stroke:var(--fr-right)}
.graphic .area-l {fill:var(--fr-left)}
.graphic .area-r {fill:var(--fr-right)}
.graphic .dot-l {fill:var(--fr-left)}
.graphic .dot-r {fill:var(--fr-right)}
.graphic .hatch-stroke {stroke:var(--gen-gap)}
@keyframes frStepIn {from{opacity:.18}to{opacity:1}}
.graphic g[data-current="true"] {animation:frStepIn .22s ease-out}
.graphic [data-current="true"] .seg-bar {stroke:var(--ink);stroke-opacity:.42;stroke-width:1.1}
@media(prefers-reduced-motion:reduce){.graphic g[data-current="true"]{animation:none}}
.sheet [hidden],.graphic [hidden] {display:none!important}
.caption {margin-top:0;padding:6px 12px;background:var(--surface-panel);border-top:1px solid var(--border);font-size:11.5px;color:var(--ink-secondary)}
.cap-line {display:flex;align-items:baseline;justify-content:space-between;gap:4px 14px;flex-wrap:wrap}
.caption strong {color:var(--ink);font-size:11.5px;font-weight:600;font-family:var(--font-mono);font-variant-numeric:tabular-nums}
.cap-main {display:inline-flex;align-items:center;flex-wrap:wrap;gap:6px}
.cap-tag {display:inline-flex;align-items:center;padding:1px 6px;border-radius:4px;font-size:10.5px;font-weight:600;font-family:var(--font-sans);border:1px solid transparent;line-height:1.35}
.cap-tag.is-err {background:var(--tone-err-bg);color:var(--tone-err-ink);border-color:var(--tone-err-line)}
.cap-tag.is-warn {background:var(--warn-bg);color:var(--warn-ink);border-color:var(--warn-border)}
.cap-detail {font-size:11px;color:var(--ink-muted);line-height:1.35;font-family:var(--font-mono)}
.unclosed-banner {margin-top:8px;padding:7px 12px;border-radius:var(--radius-sm);background:var(--err-bg);border:1px solid var(--err-border);color:var(--err-ink);font-size:12px;display:flex;flex-wrap:wrap;gap:6px 12px;align-items:center}
.unclosed-banner b {font-weight:650}
.unclosed-chips {display:inline-flex;flex-wrap:wrap;gap:4px 8px;align-items:center}
.unclosed-chip {display:inline-flex;align-items:center;gap:4px;padding:1px 7px;border-radius:4px;background:var(--surface-panel);border:1px solid var(--tone-err-line);color:var(--tone-err-ink);font-size:11px;font-weight:550;font-family:var(--font-mono)}
.note {font-size:11px;color:var(--ink-muted);margin-top:6px;line-height:1.45}
.fr-meta-row {gap:6px 16px;margin-top:7px;font-size:12px;color:var(--ink-secondary)}
.fr-meta-row b {color:var(--ink);font-variant-numeric:tabular-nums;font-weight:600}
.fr-stage-chip {display:inline-flex;align-items:center;padding:1px 7px;border-radius:4px;border:1px solid var(--accent-border);background:var(--accent-soft);color:var(--accent);font-family:var(--font-mono);font-size:11px;font-weight:600}
.fr-trim-tag {font-size:11px;color:var(--ink-muted)}
.fr-sr-only {position:absolute;width:1px;height:1px;padding:0;margin:-1px;overflow:hidden;clip:rect(0,0,0,0);white-space:nowrap;border:0}
.track-key {display:flex;flex-wrap:wrap;gap:4px 12px;margin:0;font-size:11px;font-family:var(--font-mono);font-variant-numeric:tabular-nums;color:var(--ink-secondary)}
.track-key span::before {content:"";display:inline-block;width:11px;vertical-align:middle;border-top:2.5px solid var(--fr-left);margin-right:5px;border-radius:2px}
.track-key .track-R::before {border-top:2.5px dashed var(--fr-right)}
.subfig + .subfig {margin-top:14px;padding-top:12px;border-top:1px solid var(--border)}
.fr-charts-grid {display:grid;grid-template-columns:minmax(0,1.25fr) minmax(260px,0.95fr);gap:14px;align-items:stretch}
.fr-chart-card {display:flex;flex-direction:column;background:var(--surface-subtle);border:1px solid var(--border);border-radius:var(--radius-sm);padding:10px 12px;min-width:0}
.fr-chart-card .subhead-row {margin-bottom:8px}
.fr-chart-body {flex:1 1 auto;display:flex;align-items:center;justify-content:center;min-width:0}
.fr-chart-body .canvas {width:100%}
.fr-ledger-wrap {margin-top:14px}
.fr-ledger-wrap h3 {margin-bottom:8px}
.well {overflow:auto;max-height:300px;border:1px solid var(--border);border-radius:var(--radius-sm);background:var(--surface)}
.sheet table {width:100%;border-collapse:collapse;font-size:12px}
.sheet thead th {background:var(--surface-subtle);color:var(--ink-secondary);font-size:11px;font-weight:600;text-align:left;padding:8px 12px;border-bottom:1px solid var(--border);white-space:nowrap;position:sticky;top:0;z-index:1}
.sheet tbody td {padding:8px 12px;border-bottom:1px solid var(--border);vertical-align:middle;color:var(--ink)}
.sheet tbody tr:last-child td {border-bottom:0}
.sheet tbody tr:hover td {background:var(--surface-subtle)}
.ledger-tbl th:first-child,.ledger-tbl td:first-child {width:14%;white-space:nowrap}
.ledger-tbl th:nth-child(2),.ledger-tbl td:nth-child(2),
.ledger-tbl th:nth-child(3),.ledger-tbl td:nth-child(3) {width:43%}
.elig-tbl th,.elig-tbl td {white-space:nowrap}
.elig-tbl th:nth-child(1),.elig-tbl td:nth-child(1),
.elig-tbl th:nth-child(2),.elig-tbl td:nth-child(2) {width:14%}
.elig-tbl th:nth-child(3),.elig-tbl td:nth-child(3),
.elig-tbl th:nth-child(4),.elig-tbl td:nth-child(4),
.elig-tbl th:nth-child(5),.elig-tbl td:nth-child(5) {width:18%;font-variant-numeric:tabular-nums}
.elig-tbl th:nth-child(6),.elig-tbl td:nth-child(6) {width:18%}
.hist-tbl th:nth-child(1),.hist-tbl td:nth-child(1) {width:12%;font-family:var(--font-mono);font-weight:600}
.hist-tbl th:nth-child(2),.hist-tbl td:nth-child(2) {width:14%;font-family:var(--font-mono)}
.hist-tbl th:nth-child(3),.hist-tbl td:nth-child(3) {width:20%;font-variant-numeric:tabular-nums}
.hist-tbl th:nth-child(4),.hist-tbl td:nth-child(4) {width:54%}
.edit-tbl th:nth-child(1),.edit-tbl td:nth-child(1) {width:8%;white-space:nowrap}
.edit-tbl th:nth-child(2),.edit-tbl td:nth-child(2) {width:16%;white-space:nowrap}
.edit-tbl th:nth-child(3),.edit-tbl td:nth-child(3) {width:13%;white-space:nowrap}
.edit-tbl th:nth-child(4),.edit-tbl td:nth-child(4) {width:27%}
.edit-tbl th:nth-child(5),.edit-tbl td:nth-child(5) {width:16%;white-space:nowrap}
.edit-tbl th:nth-child(6),.edit-tbl td:nth-child(6) {width:20%}
.fr-warn-line {margin:4px 0 8px;padding:6px 10px;border-radius:var(--radius-sm);background:var(--warn-bg);border:1px solid var(--warn-border);color:var(--warn-ink);font-size:11.5px;line-height:1.4}
.att-tag {display:inline-flex;align-items:center;margin-left:6px;padding:1px 6px;border-radius:4px;font-size:10.5px;font-weight:600;border:1px solid transparent;vertical-align:middle}
.att-tag.is-warn {background:var(--warn-bg);color:var(--warn-ink);border-color:var(--warn-border)}
.att-tag.is-muted {background:var(--muted-bg);color:var(--muted-ink);border-color:var(--muted-border)}
.matrix-scroll {width:100%;overflow:auto;max-height:220px;display:flex;justify-content:center}
.matrix {display:grid;width:max-content;gap:4px;align-items:stretch;padding:2px;font-family:var(--font-mono);font-size:11.5px;text-align:center}
.matrix span {padding:6px 10px;border-radius:4px;line-height:1.2}
.m-head {background:var(--surface);color:var(--ink-secondary);font-weight:600;border:1px solid var(--border)}
.m-corner {background:transparent;color:var(--ink-muted);font-weight:600}
.cell {border:1px solid transparent;transition:border-color .12s ease}
.cell:hover,.cell:focus-visible {border-color:var(--ink);outline:none}
.win {color:var(--ok-ink);background:var(--ok-bg);border-color:var(--ok-border);font-weight:700}
.pass {color:var(--tone-info-ink, var(--accent));background:var(--tone-info-bg, var(--accent-soft));border-color:var(--tone-info-line, var(--accent-border))}
.reject {color:var(--warn-ink);background:var(--warn-bg);border-color:var(--warn-border)}
.none {color:var(--muted-ink);background:var(--muted-bg)}
.unknown {color:var(--ink-muted);background:var(--surface);border:1px dashed var(--border-strong)}
.m-legend {display:flex;flex-wrap:wrap;gap:4px 10px;font-size:10.5px;color:var(--ink-muted);font-family:var(--font-mono)}
.drawer {border-top:1px solid var(--border);padding:2px 0}
.drawer:first-child {border-top:0}
.drawer > summary {list-style:none;cursor:pointer;padding:9px 0;font-size:12.5px;font-weight:600;color:var(--ink-secondary);display:flex;align-items:center;gap:7px;user-select:none}
.drawer > summary::-webkit-details-marker {display:none}
.drawer > summary::before {content:"\\25B8";font-size:0.7rem;color:var(--ink-muted);transition:transform .12s ease}
.drawer[open] > summary::before {transform:rotate(90deg)}
.drawer > summary:hover {color:var(--ink)}
.drawer-cnt {font-family:var(--font-mono);font-size:10.5px;font-weight:500;color:var(--ink-muted);background:var(--surface-muted);border:1px solid var(--border);border-radius:999px;padding:1px 7px;margin-left:2px}
.drawer > .well,.drawer > nav,.drawer > .jr-root {margin:4px 0 10px}
.drawer > .jr-root {border:0;box-shadow:none;background:transparent}
.drawer > .jr-root > .section-header {display:none}
.drawer > .jr-root > .section-body {padding:4px 0 0}
.sheet footer {font-size:11px;color:var(--ink-muted);padding:4px 2px 0;text-align:center}
.links {display:flex;flex-wrap:wrap;gap:6px 8px}
.links a:not([aria-disabled="true"]) {display:inline-flex;align-items:center;padding:3px 9px;border-radius:var(--radius-sm);border:1px solid var(--accent-border);background:var(--accent-soft);color:var(--accent);font-family:var(--font-mono);font-size:11px;font-weight:500;transition:background-color .12s ease,border-color .12s ease}
.links a:not([aria-disabled="true"]):hover {background:var(--brand-soft, var(--accent-soft));border-color:var(--accent);text-decoration:none}
.links a[aria-disabled="true"] {display:inline-flex;align-items:center;padding:3px 9px;border-radius:var(--radius-sm);border:1px solid var(--border);background:var(--surface-subtle);color:var(--ink-muted);font-family:var(--font-mono);font-size:11px;font-weight:500;cursor:default;text-decoration:none}
@media(max-width:1024px){.sheet{padding:16px 16px 32px}}
@media(max-width:900px){.fr-ov-kpis{grid-template-columns:1fr}.fr-ov-kpi{border-right:0;border-bottom:1px solid var(--border)}.fr-ov-kpi:last-child{border-bottom:0}.fr-charts-grid,.fr-rt-charts{grid-template-columns:minmax(0,1fr)}}
@media(max-width:768px){.sheet{padding:12px 14px 28px}.chapter-body{padding:12px 14px}.sheet .section-title{padding:10px 14px}
.controls button{font-size:11.5px;padding:4px 8px}.controls{gap:4px}.graphic .delta{display:none}
.caption,.track-key,.links {overflow-wrap:anywhere}.matrix span{padding:4px 6px}}
@media print {.controls,.pills,.lang-switch,.fr-theme-wrap,button[data-rt-open]{display:none}.degap-topbar{position:static;box-shadow:none}.sheet{max-width:none;padding:0}.graphic{min-width:0}.chapter{break-inside:avoid;box-shadow:none}.well,.matrix-scroll{max-height:none}}
"""

SCRIPT = """(() => {
  const root = document.querySelector('[data-player]');
  const pills = [...root.querySelectorAll('[data-step]')];
  const layers = [...root.querySelectorAll('[data-from]')];
  const stepLayers = [...(root.querySelectorAll('[data-only-step]') || [])];
  const captions = [...root.querySelectorAll('[data-caption]')];
  const play = root.querySelector('.play'), prev = root.querySelector('.prev'), next = root.querySelector('.next');
  const speedBtn = root.querySelector ? root.querySelector('[data-speed]') : null;
  const last = pills.length - 1;
  let step = last, clock = null, rate = 1;
  function stepMs() {
    const base = last >= 8 ? 420 : 550;
    return Math.round(base / rate);
  }
  function langIsEn() {
    return !!(typeof document !== 'undefined' && document.documentElement && document.documentElement.getAttribute && document.documentElement.getAttribute('data-lang') !== 'zh');
  }
  function updatePlayLabel() {
    if (!play) return;
    play.textContent = clock !== null
      ? (langIsEn() ? 'Ⅱ Pause' : 'Ⅱ 暂停')
      : (langIsEn() ? '▶ Play' : '▶ 播放过程');
  }
  function stop() {
    clearInterval(clock); clock = null;
    updatePlayLabel(); play.setAttribute('aria-pressed', 'false');
  }
  function show(n) {
    step = n;
    pills.forEach((p,i) => p.setAttribute('aria-current', i === n ? 'step' : 'false'));
    captions.forEach((c,i) => c.hidden = i !== n);
    layers.forEach(el => {
      const from = Number(el.dataset.from);
      el.toggleAttribute('hidden', from > n);
      el.setAttribute('data-current', from === n && n > 0 && (clock !== null || n < last) ? 'true' : 'false');
    });
    stepLayers.forEach(el => {
      const at = Number(el.dataset.onlyStep);
      el.toggleAttribute('hidden', at !== n);
    });
    if (prev) prev.disabled = n === 0;
    if (next) next.disabled = n === last;
    if (n === last) stop();
  }
  pills.forEach((p,i) => p.addEventListener('click', () => {stop(); show(i);}));
  if (prev) prev.addEventListener('click', () => {stop(); show(Math.max(0, step-1));});
  if (next) next.addEventListener('click', () => {stop(); show(Math.min(last, step+1));});
  play.addEventListener('click', () => {
    if (clock !== null) {stop(); return;}
    if (step === last) show(0);
    play.setAttribute('aria-pressed','true');
    clock = setInterval(() => show(Math.min(last,step+1)), stepMs());
    updatePlayLabel();
  });
  if (speedBtn) {
    speedBtn.addEventListener('click', () => {
      rate = rate === 1 ? 2 : 1;
      speedBtn.textContent = rate + '×';
      speedBtn.setAttribute('aria-pressed', rate === 2 ? 'true' : 'false');
      if (clock !== null) {
        clearInterval(clock);
        clock = setInterval(() => show(Math.min(last, step + 1)), stepMs());
      }
    });
  }
  show(last);
  if (document.documentElement && document.addEventListener && document.querySelectorAll) {
    const rtDlg = document.getElementById ? document.getElementById('frRuntimeDialog') : null;
    function openRt() {
      if (!rtDlg) return;
      if (typeof rtDlg.showModal === 'function') { if (!rtDlg.open) rtDlg.showModal(); }
      else { rtDlg.setAttribute('open', ''); }
    }
    function closeRt() {
      if (!rtDlg) return;
      if (typeof rtDlg.close === 'function' && rtDlg.open) rtDlg.close();
      else rtDlg.removeAttribute('open');
    }
    document.addEventListener('click', (e) => {
      const t = e.target;
      if (rtDlg && t === rtDlg) { closeRt(); return; }
      const rtOpen = t && t.closest ? t.closest('[data-rt-open]') : null;
      if (rtOpen) { openRt(); return; }
      const rtClose = t && t.closest ? t.closest('[data-rt-close]') : null;
      if (rtClose) { closeRt(); return; }
      const tbtn = t && t.closest ? t.closest('[data-theme-toggle]') : null;
      if (tbtn) {
        const dark = document.documentElement.getAttribute('data-theme') === 'dark';
        const nextTheme = dark ? 'light' : 'dark';
        document.documentElement.setAttribute('data-theme', nextTheme);
        tbtn.setAttribute('aria-pressed', nextTheme === 'dark' ? 'true' : 'false');
        return;
      }
      const btn = t && t.closest ? t.closest('[data-lang-switch] button[data-lang]') : null;
      if (!btn) return;
      const l = btn.getAttribute('data-lang') === 'zh' ? 'zh' : 'en';
      document.documentElement.setAttribute('data-lang', l);
      document.documentElement.lang = l === 'zh' ? 'zh-CN' : 'en';
      document.querySelectorAll('[data-lang-switch] button[data-lang]').forEach(b => {
        b.setAttribute('aria-pressed', b.getAttribute('data-lang') === l ? 'true' : 'false');
      });
      updatePlayLabel();
    });
  }
})();"""
