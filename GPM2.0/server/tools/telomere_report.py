import csv
import re
from refinement_policy import DEFAULT_POLICY_ID, policy_order
from render_telomere_report import page
from telomere_admission import molecule_count
from run_orchestration import sha256_file
from workspace_migration import durable_json

FIELDS = "batch parent_id parent_sha256 tool chrom side q3_status parent_present target native_status native_delta_bp accepted_delta_bp decision reason support_tier distinct_molecules before_rule_ids after_rule_ids final_present evidence_id".split()
TAG = "<!-- CGAT:TELOMERE_SECTION:"
BLOCK = re.compile(
    r'<!-- CGAT:TELOMERE_SECTION:START -->\n<section><h2>Telomere refinement / 端粒优化</h2><a href="04_telomere/([0-9a-f]{32})/report.html">Comparison / 比较</a></section>\n<!-- CGAT:TELOMERE_SECTION:END -->\n'
)


def strip_block(html):
    if TAG not in html:
        return html
    result, n = BLOCK.subn("", html)
    if n != 1 or TAG in result:
        raise ValueError("invalid telomere overview block")
    return result


def overlay(html, batch):
    from refine_report import SECTION_START

    html = strip_block(html)
    if not re.fullmatch("[0-9a-f]{32}", batch):
        raise ValueError("invalid batch")
    at = html.find(SECTION_START) if SECTION_START in html else html.rfind("</main>")
    if at < 0:
        raise ValueError("missing overview main")
    return (
        html[:at]
        + f'{TAG}START -->\n<section><h2>Telomere refinement / 端粒优化</h2><a href="04_telomere/{batch}/report.html">Comparison / 比较</a></section>\n{TAG}END -->\n'
        + html[at:]
    )


def table(path, rows):
    with path.open("x", newline="") as f:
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


def write(directory, batch, parent, census, tools, rows):
    directory.mkdir()
    links = []
    positives = {}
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
        (target / "report.html").write_text(page(parent, subset, tool))
        links.append((tool + "/report.html", tool))
    tel_order = policy_order("tel", DEFAULT_POLICY_ID)
    default_by_end = {
        end_key: next((t for t in tel_order if t in winners), None)
        for end_key, winners in positives.items()
    }
    durable_json(
        directory / "comparison.json",
        dict(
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
        ),
    )
    table(directory / "telomere_comparison.tsv", rows)
    (directory / "report.html").write_text(page(parent, rows, "Telomere comparison / 端粒比较", links))
    durable_json(
        directory / "manifest.json",
        {
            f.relative_to(directory).as_posix(): sha256_file(f)
            for f in sorted(directory.rglob("*"))
            if f.is_file()
        },
    )
