"""Reviewed evidence is an explicit run input; reference disagreement alone never cuts a source."""

import re
from collections import defaultdict

from .q0_sources import Interval, Q0EvidenceError

SCHEMA = "lgz_q0_reviewed_breakpoints_v1"
CONSTRUCTION = "lgz_q0_dataset_backbone_v2"
SELECTOR = "cgat-coverage-backbone-v3"
MIN_INTRA_WITNESS_SEPARATION_BP = 500_000
MAX_BRACKET_BP = 10_000
MAX_INTERNAL_COLLAPSE_BRACKET_BP = 50_000
INTERNAL_COLLAPSE_KIND = "internal_collapse_deletion"


def require(condition, message):
    if not condition:
        raise Q0EvidenceError("q0 breakpoint: " + message)


def review(document, reference_hash, fasta_hashes, paf_hashes, lengths, references):
    """Validate reviewer attestations against this run; abstain on biological vetoes."""
    if document is None:
        return {}, []
    require(
        document["schema"] == SCHEMA and document["reference_sha256"] == reference_hash,
        "unknown schema or stale reference",
    )
    groups = defaultdict(list)
    diagnostics = []
    for item in document["junctions"]:
        ds, q = key = (item["dataset"], item["contig"])
        require(
            key in lengths
            and item["source_fasta_sha256"] == fasta_hashes[ds]
            and item["paf_sha256"] == paf_hashes[ds],
            "source or PAF binding changed",
        )
        left, right = item["left"], item["right"]
        require(
            all(
                z["target"] in references and z["strand"] in ("+", "-") and type(z["edge"]) is int
                for z in (left, right)
            ),
            "invalid arm",
        )
        same_target = left["target"] == right["target"]
        kind = item.get("kind")
        is_internal_collapse = kind == INTERNAL_COLLAPSE_KIND
        if is_internal_collapse:
            require(
                same_target and left["strand"] == right["strand"],
                "internal collapse must stay on same chromosome and strand",
            )
        max_bracket = MAX_INTERNAL_COLLAPSE_BRACKET_BP if is_internal_collapse else MAX_BRACKET_BP
        a, b = sorted((left["edge"], right["edge"]))
        require(0 < a <= b < lengths[key], "boundary outside source")
        methods, assemblies = set(), set()
        for witness in item["opposing_assemblies"]:
            other = witness["dataset"]
            digest = witness["fasta_sha256"]
            require(other in fasta_hashes and fasta_hashes[other] == digest, "unbound witness assembly")
            require(
                (other, witness["left_contig"]) in lengths and (other, witness["right_contig"]) in lengths,
                "witness contig absent from original assembly",
            )
            sep = witness.get("collinear_separation_bp")
            if sep is not None:
                require(type(sep) is int and sep >= 0, "invalid witness collinear separation")
            distinct_or_separated = (
                witness["left_contig"] != witness["right_contig"]
                or (same_target and sep is not None and sep >= MIN_INTRA_WITNESS_SEPARATION_BP)
            )
            if (
                digest != fasta_hashes[ds]
                and digest not in assemblies
                and witness["method"] not in methods
                and witness["method"]
                and witness["left_contig"]
                and witness["right_contig"]
                and distinct_or_separated
            ):
                methods.add(witness["method"])
                assemblies.add(digest)
        assay = item["assay"]
        require(
            bool(assay["libraries"])
            and all(re.fullmatch(r"[0-9a-f]{64}", x) for x in assay["libraries"])
            and re.fullmatch(r"[0-9a-f]{64}", assay["evidence_sha256"]),
            "missing assay provenance",
        )
        counts = [
            assay[k]
            for k in (
                "credible_spans",
                "left_controls",
                "right_controls",
                "left_alternative",
                "right_alternative",
            )
        ]
        require(
            all(type(c) is int and c >= 0 for c in counts)
            and type(assay["powered"]) is bool
            and type(item["shared_junction"]) is bool,
            "invalid evidence assessment",
        )
        spans, lc, rc, la, ra = counts
        spans_ok = (spans == 0) or (is_internal_collapse and spans <= 1 and min(lc, rc) >= 10)
        alt_ok = (min(la, ra) >= 3) or (is_internal_collapse and max(la, ra) >= 6)
        admit = (
            not item["shared_junction"]
            and spans_ok
            and assay["powered"]
            and min(lc, rc) >= 5
            and alt_ok
            and len(methods) >= 2
            and b - a <= max_bracket
        )
        groups[key].append((a, b, admit, item))
    cuts = {}
    for key, rows in sorted(groups.items()):
        rows.sort(key=lambda row: row[:2])
        require(all(l[1] < r[0] for l, r in zip(rows, rows[1:])), "overlapping or duplicate boundary")
        # Preserve strict parent-atomicity across cross-chromosome junctions on a parent,
        # while allowing independent biological intra-chromosomal rearrangements (protected)
        # to remain uncut without vetoing certified misjoins elsewhere on the same contig.
        cross_rows = [row for row in rows if row[3]["left"]["target"] != row[3]["right"]["target"]]
        cross_ok = all(row[2] for row in cross_rows)
        admitted_rows = [
            row
            for row in rows
            if row[2] and (row[3]["left"]["target"] == row[3]["right"]["target"] or cross_ok)
        ]
        rejected_rows = [
            row
            for row in rows
            if not (row[2] and (row[3]["left"]["target"] == row[3]["right"]["target"] or cross_ok))
        ]
        if admitted_rows:
            diagnostics.append(
                dict(
                    dataset=key[0],
                    contig=key[1],
                    status="certified_misjoin",
                    junctions=[row[3] for row in admitted_rows],
                )
            )
            cuts[key] = [(row[0], row[1]) for row in admitted_rows]
        if rejected_rows:
            diagnostics.append(
                dict(
                    dataset=key[0],
                    contig=key[1],
                    status="protected",
                    junctions=[row[3] for row in rejected_rows],
                )
            )
    return cuts, diagnostics


def arms(length, cuts):
    return [Interval(a, b) for a, b in zip([0] + [b for _, b in cuts], [a for a, _ in cuts] + [length])]


def crosses(start, end, cuts):
    # Also rejects crossing a zero-width forbidden edge (but allows touching it).
    return any(start < b and a < end for a, b in cuts)


def clip_hit(hit, lo, hi, cigar):
    """Clip to a forward-query slice; assign deletions to their right in CIGAR traversal."""
    qs, qe, st, t, rs, re_, mq, win = hit
    l, r = max(qs, lo), min(qe, hi)
    if l >= r:
        return None
    if (l, r) == (qs, qe):
        return hit
    require(bool(cigar), "partial PAF row needs cg:Z:")
    i, j = (l - qs, r - qs) if st == "+" else (qe - r, qe - l)
    q, p, consumed = 0, rs, 0
    first = last = None
    for m in re.finditer(rb"(\d+)([MIDN=X])", cigar):
        n, op = int(m[1]), m[2]
        require(m.start() == consumed and n > 0, "malformed CIGAR")
        consumed = m.end()
        a = b = p
        if op in (b"D", b"N"):
            if i <= q < j or q == j == qe - qs:
                b = p + n
            p += n
        else:
            if op != b"I":
                a, b = p + max(q, i) - q, p + min(q + n, j) - q
                p += n
            q += n
        if a < b:
            if first is None:
                first = a
            last = b
    require(consumed == len(cigar) and (q, p) == (qe - qs, re_), "CIGAR disagrees with PAF endpoints")
    return (l, r, st, t, first, last, mq, win) if first is not None else None


def validate_arm_index(decisions, cuts, lengths, resolve):
    """Index offsets are derived data, not evidence: verify their axis and source domain."""
    arms_by_key = {}
    for (ds, q), fences in cuts.items():
        allowed = set(arms(lengths[ds, q], fences))
        entry = decisions["reference_row_index"][ds].get(q, {"arms": []})
        require(isinstance(entry, dict), "certified source lacks interval index")
        by_domain = {}
        with resolve(decisions["evidence"][ds]["artifact"]).open("rb") as stream:
            for arm in entry["arms"]:
                span = Interval(arm["lo"], arm["hi"])
                axis = (arm["target"], arm["strand"])
                require(
                    span in allowed
                    and span not in by_domain
                    and axis[0] in decisions["searches"]
                    and axis[1] in ("+", "-"),
                    "wrong or duplicate indexed arm",
                )
                by_domain[span] = axis
                require(bool(arm["rows"]), "indexed arm without evidence")
                for a, b, pos in arm["rows"]:
                    require(
                        type(pos) is int and pos >= 0 and a < span.end and span.start < b,
                        "invalid arm offset",
                    )
                    stream.seek(pos)
                    raw = stream.readline()
                    z = raw.split(None, 12)
                    require(
                        len(z) >= 12
                        and (z[0].decode(), int(z[1]), int(z[2]), int(z[3]), z[5].decode(), z[4].decode())
                        == (q, lengths[ds, q], a, b, *axis)
                        and (10 <= int(z[11]) < 255 or int(z[11]) == 255 and b"\tzw:Z:gpm_window_" in raw),
                        "arm offset points to another PAF row",
                    )
        arms_by_key[ds, q] = by_domain
    for chr_name, search in decisions["searches"].items():
        for item in (search["path"] or {}).get("slices", ()):
            ds, q = (item["source"][k] for k in ("dataset", "contig"))
            placement = item["placement_id"]
            require(
                isinstance(placement, list)
                and len(placement) == 6
                and placement[:3] == [chr_name, ds, q]
                and placement[5] == item["orientation"],
                "wrong placement identity",
            )
            domain = Interval(*placement[3:5])
            piece = Interval(**item["interval"])
            require(domain.contains(piece) and domain.end <= lengths[ds, q], "slice outside placement")
            expected = arms_by_key.get((ds, q))
            require(
                (
                    expected.get(domain) == (chr_name, item["orientation"])
                    if expected is not None
                    else domain == Interval(0, lengths[ds, q])
                ),
                "slice not supported by its indexed arm",
            )
