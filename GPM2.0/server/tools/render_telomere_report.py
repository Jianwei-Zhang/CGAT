"""Offline, escaped reports; do not turn motif-positive ends into T2T claims."""

from html import escape


def page(parent, rows, title, links=()):
    def e(v):
        return escape(str(v) if v is not None else "—", quote=True)

    headings = (
        "tool",
        "chrom",
        "side",
        "native_delta_bp",
        "accepted_delta_bp",
        "decision",
        "reason",
        "support_tier",
    )
    metrics = "; ".join(
        f"{e(t)}: closed={e(v['closed'])}, accepted={e(v['accepted_edits'])}"
        for t, v in parent.get("parent_metrics", {}).items()
    )
    header = "".join("<th>" + e(k) + "</th>" for k in headings)
    body = "".join("<tr>" + "".join("<td>" + e(r[k]) + "</td>" for k in headings) + "</tr>" for r in rows)
    return (
        '<!doctype html><html lang="en"><meta charset="utf-8"><meta http-equiv="Content-Security-Policy" content="default-src \'none\'">'
        "<title>"
        + e(title)
        + "</title><main><h1>"
        + e(title)
        + "</h1><p>Parent / 输入: "
        + e(parent["parent_id"])
        + " · "
        + e(parent["assembly_sha256"])
        + "</p><p>Considered gap parents / 候选输入: "
        + (metrics or "—")
        + "</p><p>Independent motif-positive ends; not proof of complete chromosomes. 独立判定，不代表染色体完整。</p>"
        + " ".join('<a href="' + e(href) + '">' + e(label) + "</a>" for href, label in links)
        + "<table><thead><tr>"
        + header
        + "</tr></thead><tbody>"
        + body
        + "</tbody></table></main></html>\n"
    )
