"""Telomere refinement batch report writer and main overview report entry card."""
from __future__ import annotations

from collections import OrderedDict
import csv
import json
from pathlib import Path
import re

from refinement_policy import DEFAULT_POLICY_ID, policy_order
from render_path_story import section
from render_refinement_report import bi, esc, fmt_int, status_badge
from render_telomere_report import (
    _classify_end_bucket,
    _nat_sort_key,
    page,
    render_telomere_comparison_report,
    render_tool_telomere_report,
    tool_display_name,
)
from run_orchestration import sha256_file
from telomere_admission import molecule_count
from telomere_native_reports import build_telomere_native_views, load_telomere_native_views
from workspace_migration import durable_json

FIELDS = (
    "batch parent_id parent_sha256 tool chrom side q3_status parent_present target "
    "native_status native_delta_bp accepted_delta_bp decision reason support_tier "
    "distinct_molecules before_rule_ids after_rule_ids final_present evidence_id"
).split()

TAG = "<!-- CGAT:TELOMERE_SECTION:"
START_TAG = "<!-- CGAT:TELOMERE_SECTION:START -->"
END_TAG = "<!-- CGAT:TELOMERE_SECTION:END -->"
BLOCK = re.compile(
    r"<!-- CGAT:TELOMERE_SECTION:START -->\n(?:(?!<!-- CGAT:TELOMERE_SECTION:).)*?<!-- CGAT:TELOMERE_SECTION:END -->\n?",
    re.DOTALL,
)

OVERVIEW_TELOMERE_STYLE = """<style>
.tel-ov-bar{display:flex;align-items:center;justify-content:space-between;gap:.55rem .85rem;flex-wrap:wrap;margin-bottom:.65rem}
.tel-ov-bar-left{display:flex;align-items:center;gap:.45rem;flex-wrap:wrap;font-size:var(--text-sm);color:var(--text-secondary)}
.tel-ov-bar-right{display:inline-flex;align-items:center;gap:.45rem;flex-wrap:wrap;margin-left:auto}
.refine-ext-link{display:inline-flex;align-items:center;padding:3px 9px;border-radius:999px;border:1px solid var(--tone-ok-line);background:var(--tone-ok-bg);color:var(--tone-ok-ink);font-size:var(--text-xs);font-weight:600;text-decoration:none;white-space:nowrap}
.refine-ext-link:hover{filter:brightness(.97);text-decoration:none}
.refine-ext-link.is-secondary{border-color:var(--border-default);background:var(--surface-subtle);color:var(--brand)}
.tel-ov-tools{display:grid;grid-template-columns:repeat(auto-fit,minmax(220px,1fr));gap:.55rem;margin-bottom:.7rem}
.tel-ov-tool{display:flex;flex-direction:column;gap:.32rem;padding:.6rem .75rem;border:1px solid var(--border-subtle);border-radius:var(--radius-sm);background:var(--surface-subtle);text-decoration:none;color:inherit;transition:border-color .12s,background .12s}
a.tel-ov-tool:hover{border-color:var(--brand);background:var(--surface-panel);text-decoration:none}
.tel-ov-tool.is-degap{border-color:var(--tone-ok-line);background:var(--surface-panel)}
.tel-ov-tool-head{display:flex;align-items:center;justify-content:space-between;gap:.45rem}
.tel-ov-tool-name{font-weight:650;font-size:.86rem;color:var(--text-primary)}
.tel-ov-tool-kpis{display:flex;flex-wrap:wrap;gap:.35rem .85rem;font-size:.77rem;color:var(--text-muted);font-variant-numeric:tabular-nums}
.tel-ov-tool-kpis b{color:var(--text-primary);font-weight:600}
.tel-ov-tool-kpis b.is-gain{color:var(--tone-ok-ink)}
.tel-ov-matrix{display:grid;grid-template-columns:repeat(auto-fill,minmax(168px,1fr));gap:.42rem}
.tel-ov-chr{display:flex;align-items:center;justify-content:space-between;gap:.35rem;padding:.34rem .55rem;border:1px solid var(--border-subtle);border-radius:var(--radius-sm);background:var(--surface-panel);font-size:.77rem}
.tel-ov-chr-name{font:600 .78rem/1.2 var(--font-mono);color:var(--text-primary);overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.tel-ov-ends{display:inline-flex;align-items:center;gap:.25rem;flex-shrink:0}
.tel-ov-pill{display:inline-flex;align-items:center;gap:3px;padding:1px 6px;border-radius:999px;font:600 .69rem/1.35 var(--font-mono);text-decoration:none;border:1px solid var(--border-subtle);background:var(--surface-subtle);color:var(--text-secondary)}
a.tel-ov-pill:hover{border-color:var(--brand);text-decoration:none}
.tel-ov-pill.st-admitted{border-color:var(--tone-ok-line);background:var(--tone-ok-bg);color:var(--tone-ok-ink)}
.tel-ov-pill.st-retained{border-color:var(--tone-info-line);background:var(--tone-info-bg);color:var(--tone-info-ink)}
.tel-ov-pill.st-unresolved{border-color:var(--tone-warn-line);background:var(--tone-warn-bg);color:var(--tone-warn-ink)}
.tel-ov-pill.st-rejected{border-color:var(--tone-err-line);background:var(--tone-err-bg);color:var(--tone-err-ink)}
</style>"""


def strip_block(html: str) -> str:
    if TAG not in html:
        return html
    result, n = BLOCK.subn("", html)
    if n != 1 or TAG in result:
        raise ValueError("invalid telomere overview block")
    return result


def extract_batch(html: str) -> str | None:
    if TAG not in html:
        return None
    strip_block(html)
    m = BLOCK.search(html)
    if not m:
        return None
    b = re.search(r"04_telomere/([0-9a-f]{32})/", m.group(0))
    return b.group(1) if b else None


def _render_overview_card(batch: str, comparison: dict | None = None) -> str:
    comp = comparison if isinstance(comparison, dict) else None
    tools_map: dict = (comp.get("tools") or {}) if comp else {}
    tool_keys = list(tools_map.keys()) if tools_map else []
    has_degap = ("degap" in tool_keys) if comp is not None else True

    ext_buttons = []
    if has_degap:
        ext_buttons.append(
            f'<a class="refine-ext-link" href="04_telomere/{esc(batch)}/degap/report.html" '
            'target="_blank" rel="noopener noreferrer">'
            + bi("DEGAP (TelSeeker) 报告 ↗", "DEGAP (TelSeeker) report ↗")
            + "</a>"
        )
    ext_buttons.append(
        f'<a class="refine-ext-link is-secondary" href="04_telomere/{esc(batch)}/report.html">'
        + bi("端粒跨工具对比 ↗", "Telomere comparison ↗")
        + "</a>"
    )

    if comp is None:
        left_note = bi(
            "已完成 LGZ 后端粒精修评估，点击右侧入口查看 DEGAP (TelSeeker) 报告与跨工具对比明细。",
            "Post-LGZ telomere refinement completed; open the DEGAP (TelSeeker) report or cross-tool comparison.",
        )
        body = (
            OVERVIEW_TELOMERE_STYLE
            + '<div class="tel-ov-bar">'
            + f'<div class="tel-ov-bar-left">{left_note}</div>'
            + f'<div class="tel-ov-bar-right">{"".join(ext_buttons)}</div>'
            + "</div>"
        )
        return section(
            "telomere-refinement",
            "07b",
            "端粒精修",
            "Telomere Refinement",
            body,
            sub_zh="q3 → Telomere",
            sub_en="q3 → Telomere",
        )

    census = comp.get("census") or {}
    before_map = census.get("before") or {}
    rows = comp.get("ends") or []
    total_ends = len(before_map) or (len(rows) // max(1, len(tool_keys)))
    target_cnt = comp.get("denominator") if isinstance(comp.get("denominator"), int) else len(census.get("targets") or [])
    parent_id = str((comp.get("parent") or {}).get("parent_id") or "lgz")
    motif_votes = comp.get("motif_votes") or census.get("counts") or {}
    top_motif = next(iter(motif_votes.keys()), None)

    right_note = bi(
        f"{target_cnt} 个待修补端 / 共 {total_ends} 端 · {len(tool_keys)} 个工具",
        f"{target_cnt} target end(s) / {total_ends} total · {len(tool_keys)} tool(s)",
    )
    meta_bits = [
        bi(f"输入基线：{parent_id}", f"Input parent: {parent_id}"),
    ]
    if top_motif:
        meta_bits.append(f'Motif <code>{esc(top_motif)}</code>')
    meta_bits.append(bi("点击染色体端进入对应报告定位审计证据", "Click any end capsule to open per-end audit"))

    tool_cards = []
    for tk in tool_keys:
        tr = tools_map.get(tk) or {}
        t_disp = tool_display_name(tk)
        t_st = str(tr.get("status") or "published")
        new_p = tr.get("new_positive")
        fin_p = tr.get("final_positive")
        acc_bp = tr.get("accepted_bp")
        fin_txt = f"{fin_p} / {total_ends}" if isinstance(fin_p, int) else "—"
        bp_txt = f"+{acc_bp:,} bp" if isinstance(acc_bp, int) else "—"
        cls_extra = " is-degap" if tk == "degap" else ""
        tool_cards.append(
            f'<a class="tel-ov-tool{cls_extra}" href="04_telomere/{esc(batch)}/{esc(tk)}/report.html">'
            f'<div class="tel-ov-tool-head"><span class="tel-ov-tool-name">{esc(t_disp)}</span>{status_badge(t_st)}</div>'
            '<div class="tel-ov-tool-kpis">'
            f'<span>{bi("新增采纳", "Admitted")} <b class="is-gain">{fmt_int(new_p)}</b></span>'
            f'<span>{bi("最终阳性", "Final +")} <b>{esc(fin_txt)}</b></span>'
            f'<span>{bi("净延伸", "Net")} <b class="is-gain">{esc(bp_txt)}</b></span>'
            "</div></a>"
        )

    # Compact chromosome 5'(L) / 3'(R) capsule grid (prioritizing degap if present, else default/first tool)
    primary_tool = "degap" if has_degap else (tool_keys[0] if tool_keys else None)
    primary_rows = [r for r in rows if r.get("tool") == primary_tool] if primary_tool else []
    by_chr: OrderedDict[str, dict[str, dict]] = OrderedDict()
    for r in sorted(primary_rows, key=lambda x: (_nat_sort_key(x.get("chrom", "")), 0 if x.get("side") == "L" else 1)):
        by_chr.setdefault(str(r.get("chrom") or ""), {})[str(r.get("side") or "L")] = r

    chr_cells = []
    for chr_name, sides in by_chr.items():
        pills = []
        for sc in ("L", "R"):
            r = sides.get(sc)
            if not r:
                pills.append(f'<span class="tel-ov-pill">{sc}:—</span>')
                continue
            bkt = _classify_end_bucket(r)
            sym = {"admitted": "+EXT", "retained": "+", "unresolved": "0", "rejected": "!"}[bkt]
            href = (
                f"04_telomere/{esc(batch)}/{esc(primary_tool)}/report.html#end-{esc(chr_name)}.{sc}"
                if primary_tool
                else f"04_telomere/{esc(batch)}/report.html"
            )
            pills.append(
                f'<a class="tel-ov-pill st-{esc(bkt)}" href="{href}" '
                f'title="{esc(chr_name)}.{sc}: {esc(r.get("reason") or bkt)}">{sc}:{sym}</a>'
            )
        chr_cells.append(
            f'<div class="tel-ov-chr">'
            f'<span class="tel-ov-chr-name" title="{esc(chr_name)}">{esc(chr_name)}</span>'
            f'<span class="tel-ov-ends">{"".join(pills)}</span>'
            "</div>"
        )

    matrix_html = f'<div class="tel-ov-matrix">{"".join(chr_cells)}</div>' if chr_cells else ""

    body = (
        OVERVIEW_TELOMERE_STYLE
        + '<div class="tel-ov-bar">'
        + '<div class="tel-ov-bar-left">' + " · ".join(meta_bits) + "</div>"
        + f'<div class="tel-ov-bar-right">{"".join(ext_buttons)}</div>'
        + "</div>"
        + (f'<div class="tel-ov-tools">{"".join(tool_cards)}</div>' if tool_cards else "")
        + matrix_html
    )
    return section(
        "telomere-refinement",
        "07b",
        "端粒精修",
        "Telomere Refinement",
        body,
        sub_zh="q3 → Telomere",
        sub_en="q3 → Telomere",
        right=right_note,
    )


def overlay(html: str, batch: str, comparison: dict | None = None) -> str:
    from refine_report import SECTION_START

    html = strip_block(html)
    if not re.fullmatch("[0-9a-f]{32}", batch):
        raise ValueError("invalid batch")
    final_anchor = '<section class="panel" id="final-path"'
    if final_anchor in html:
        at = html.find(final_anchor)
    elif SECTION_START in html:
        at = html.find(SECTION_START)
    else:
        at = html.rfind("</main>")
    if at < 0:
        raise ValueError("missing overview main")
    card = _render_overview_card(batch, comparison)
    if TAG in card:
        raise ValueError("nested telomere marker forbidden")
    return f"{html[:at]}{START_TAG}\n{card}\n{END_TAG}\n{html[at:]}"


def table(path: Path, rows: list[dict]) -> None:
    with path.open("x", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, FIELDS, delimiter="\t", lineterminator="\n")
        w.writeheader()
        w.writerows(rows)


def end_rows(batch, parent, tool, census, status, ends):
    rows = []
    for k, b in census["before"].items():
        c, s = k.rsplit(".", 1)
        r = ends.get(k, {})
        a = r.get("after", {})
        support = r.get("evidence", [])
        rows.append(
            dict(
                batch=batch,
                parent_id=parent["parent_id"],
                parent_sha256=parent["assembly_sha256"],
                tool=tool,
                chrom=c,
                side=s,
                q3_status=census["q3_status"][k],
                parent_present=b["present"],
                target=k in census["targets"],
                native_status=status,
                native_delta_bp=r.get("native_delta_bp"),
                accepted_delta_bp=r.get("accepted_delta_bp"),
                decision=r.get("decision", status),
                reason=r.get("reason", status),
                support_tier=r.get("support_tier"),
                distinct_molecules=molecule_count(support) if support else None,
                before_rule_ids=",".join(b["matched_rule_ids"]),
                after_rule_ids=",".join(a.get("matched_rule_ids", [])),
                final_present=a.get("present"),
                evidence_id=k if r else None,
            )
        )
    return rows


def write(
    directory: Path,
    batch: str,
    parent: dict,
    census: dict,
    tools: dict,
    rows: list[dict],
    *,
    native_dirs: dict[str, Path] | None = None,
    private_paths: list[str] | tuple[str, ...] = (),
    include_overview_link: bool = True,
) -> dict:
    directory.mkdir()
    positives: dict[str, list[str]] = {}
    sibling_tools = list(tools.keys())
    native_views_by_tool: dict[str, dict] = {}

    for tool, record in tools.items():
        subset = [r for r in rows if r["tool"] == tool]
        measured = record["status"] == "published"
        target = directory / tool
        target.mkdir()
        for r in subset:
            if r["decision"] == "accepted":
                positives.setdefault(r["chrom"] + "." + r["side"], []).append(tool)
        record.update(
            new_positive=sum(r["decision"] == "accepted" for r in subset) if measured else None,
            final_positive=sum(bool(r["final_present"]) for r in subset) if measured else None,
            accepted_bp=sum(r["accepted_delta_bp"] or 0 for r in subset) if measured else None,
        )
        nv_info = {"status": "not_generated", "global_href": None, "end_hrefs": {}, "files": {}}
        if tool == "degap" and native_dirs and native_dirs.get("degap"):
            nv_info = build_telomere_native_views(native_dirs["degap"], target, private_paths)
        native_views_by_tool[tool] = nv_info
        (target / "report.html").write_text(
            render_tool_telomere_report(
                tool,
                parent,
                census,
                record,
                subset,
                batch=batch,
                sibling_tools=sibling_tools,
                native_view=nv_info,
                include_overview_link=include_overview_link,
            ),
            encoding="utf-8",
        )

    tel_order = policy_order("tel", DEFAULT_POLICY_ID)
    default_by_end = {
        end_key: next((t for t in tel_order if t in winners), None)
        for end_key, winners in positives.items()
    }
    comparison_payload = dict(
        schema="cgat.telomere-comparison",
        schema_version=1,
        policy_id=DEFAULT_POLICY_ID,
        batch=batch,
        parent=parent,
        census=census,
        denominator=len(census["targets"]),
        motif_votes=census["counts"],
        attempted=0 if census["skip"] else len(census["targets"]),
        tools=tools,
        accepted_by_end=positives,
        server_default_by_end=default_by_end,
        ends=rows,
    )
    durable_json(directory / "comparison.json", comparison_payload)
    table(directory / "telomere_comparison.tsv", rows)
    (directory / "report.html").write_text(
        render_telomere_comparison_report(
            comparison_payload,
            native_views_by_tool=native_views_by_tool,
            include_overview_link=include_overview_link,
        ),
        encoding="utf-8",
    )
    durable_json(
        directory / "manifest.json",
        {
            f.relative_to(directory).as_posix(): sha256_file(f)
            for f in sorted(directory.rglob("*"))
            if f.is_file() and f.relative_to(directory).as_posix() != "manifest.json"
        },
    )
    return comparison_payload


def re_render_batch(
    directory: Path,
    *,
    include_overview_link: bool = True,
) -> dict:
    """Re-render comparison and per-tool HTML reports from existing comparison.json (+ native_visualization if present)."""
    comp_file = Path(directory) / "comparison.json"
    comparison = json.loads(comp_file.read_text(encoding="utf-8"))
    batch = str(comparison.get("batch") or Path(directory).name)
    parent = comparison.get("parent") or {}
    census = comparison.get("census") or {}
    tools = comparison.get("tools") or {}
    rows = comparison.get("ends") or []
    sibling_tools = list(tools.keys())
    native_views_by_tool: dict[str, dict] = {}

    for tool, record in tools.items():
        target = Path(directory) / tool
        target.mkdir(parents=True, exist_ok=True)
        subset = [r for r in rows if r.get("tool") == tool]
        nv_info = load_telomere_native_views(target) if tool == "degap" else {"status": "not_generated", "global_href": None, "end_hrefs": {}, "files": {}}
        native_views_by_tool[tool] = nv_info
        (target / "report.html").write_text(
            render_tool_telomere_report(
                tool,
                parent,
                census,
                record,
                subset,
                batch=batch,
                sibling_tools=sibling_tools,
                native_view=nv_info,
                include_overview_link=include_overview_link,
            ),
            encoding="utf-8",
        )

    (Path(directory) / "report.html").write_text(
        render_telomere_comparison_report(
            comparison,
            native_views_by_tool=native_views_by_tool,
            include_overview_link=include_overview_link,
        ),
        encoding="utf-8",
    )
    durable_json(
        Path(directory) / "manifest.json",
        {
            f.relative_to(directory).as_posix(): sha256_file(f)
            for f in sorted(Path(directory).rglob("*"))
            if f.is_file() and f.relative_to(directory).as_posix() != "manifest.json"
        },
    )
    return comparison
