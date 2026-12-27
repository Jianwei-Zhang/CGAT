"""Reviewed evidence is an explicit run input; reference disagreement alone never cuts a source."""

import re
from collections import defaultdict

from .q0_sources import Interval, Q0EvidenceError

SCHEMA = "lgz_q0_reviewed_breakpoints_v1"
CONSTRUCTION = "lgz_q0_dataset_backbone_v2"
HYBRID_CONSTRUCTION = "lgz_q0_dataset_backbone_v3"
HYBRID_SELECTOR = "cgat-coverage-backbone-v4"
SELECTOR = "cgat-coverage-backbone-v3"
MIN_INTRA_WITNESS_SEPARATION_BP = 500_000
MAX_BRACKET_BP = 10_000
MAX_INTERNAL_COLLAPSE_BRACKET_BP = 75_000
INTERNAL_COLLAPSE_KIND = "internal_collapse_deletion"
INTRA_REARRANGEMENT_KIND = "intra_rearrangement"
WIDE_TRANSLOCATION_KIND = "wide_bracket_translocation"
ULTRA_WIDE_BRACKET_BP = 30_000
ULTRA_WIDE_MIN_CONTROLS_EACH = 2
ULTRA_WIDE_MIN_CONTROLS_TOTAL = 4
ULTRA_WIDE_MIN_ALT_EACH = 5

# Cross-chromosome junctions carrying two large collinear arms are admitted on raw-read
# evidence alone. Assembly agreement is not independent corroboration, so requiring two
# opposing assembler methods would let a shared or single-source misjoin stand; instead the
# Stage 3 read assay must find zero spanning reads with powered controls and alternatives.
READ_EVIDENCE_ADMISSION = "cross_chromosome_large_arm_read_evidence_v1"
READ_FIRST_ADMISSION = "raw_read_first_evidence_v1"
MIN_READ_EVIDENCE_ARM_BP = 1_000_000


def is_junction_admitted(
    *,
    read_evidence: bool,
    read_first_admission: bool = False,
    is_internal_collapse: bool,
    is_intra_rearrangement: bool = False,
    is_wide_translocation: bool = False,
    shared_junction: bool,
    opposing_method_count: int,
    powered: bool,
    credible_spans: int,
    left_controls: int,
    right_controls: int,
    left_alternative: int,
    right_alternative: int,
    bracket_bp: int,
) -> bool:
    """Single source of truth for per-junction admission shared by producer and validator."""
    is_wide_bracket = is_internal_collapse or is_intra_rearrangement or is_wide_translocation
    max_bracket = MAX_INTERNAL_COLLAPSE_BRACKET_BP if is_wide_bracket else MAX_BRACKET_BP
    if read_first_admission:
        # Raw reads were supplied: adjudicate strictly by powered raw-read evidence
        # without letting shared_junction or low opposing-assembly count veto, and
        # without relaxing the >=5/5 control floor.
        return (
            bracket_bp <= max_bracket
            and powered
            and min(left_controls, right_controls) >= 5
            and credible_spans == 0
            and min(left_alternative, right_alternative) >= 3
        )
    ultra_wide_controls_ok = (
        is_wide_bracket
        and not read_evidence
        and bracket_bp > ULTRA_WIDE_BRACKET_BP
        and credible_spans == 0
        and min(left_controls, right_controls) >= ULTRA_WIDE_MIN_CONTROLS_EACH
        and (left_controls + right_controls) >= ULTRA_WIDE_MIN_CONTROLS_TOTAL
        and min(left_alternative, right_alternative) >= ULTRA_WIDE_MIN_ALT_EACH
    )
    controls_ok = (min(left_controls, right_controls) >= 5) or ultra_wide_controls_ok
    if bracket_bp > max_bracket or not powered or not controls_ok:
        return False
    if read_evidence:
        # Agreeing assemblies are not dissent: the read assay alone decides this join.
        return (
            not is_wide_bracket
            and credible_spans == 0
            and min(left_alternative, right_alternative) >= 3
        )
    spans_ok = (credible_spans == 0) or (
        is_internal_collapse and credible_spans <= 1 and min(left_controls, right_controls) >= 10
    )
    alt_ok = (min(left_alternative, right_alternative) >= 3) or (
        is_wide_bracket and max(left_alternative, right_alternative) >= 6
    )
    return not shared_junction and spans_ok and alt_ok and opposing_method_count >= 2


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
        is_intra_rearrangement = kind == INTRA_REARRANGEMENT_KIND
        is_wide_translocation = kind == WIDE_TRANSLOCATION_KIND
        if is_internal_collapse:
            require(
                same_target and left["strand"] == right["strand"],
                "internal collapse must stay on same chromosome and strand",
            )
        elif is_intra_rearrangement:
            require(
                same_target,
                "intra rearrangement must stay on same chromosome",
            )
        elif is_wide_translocation:
            require(
                not same_target,
                "wide bracket translocation must span distinct chromosomes",
            )
        a, b = sorted((left["edge"], right["edge"]))
        require(0 < a <= b < lengths[key], "boundary outside source")
        admission = item.get("admission")
        require(
            admission is None
            or (type(admission) is str and admission in {READ_EVIDENCE_ADMISSION, READ_FIRST_ADMISSION}),
            "unknown admission mode",
        )
        read_evidence = admission == READ_EVIDENCE_ADMISSION
        read_first_admission = admission == READ_FIRST_ADMISSION
        if read_evidence:
            require(
                not same_target and not is_internal_collapse and not is_wide_translocation,
                "read-evidence admission needs two large cross-chromosome arms",
            )
            arms_bp = item.get("arms_bp")
            require(
                isinstance(arms_bp, dict) and set(arms_bp.keys()) == {"left", "right"},
                "read-evidence admission requires arms_bp with exact left/right keys",
            )
            left_arm = arms_bp["left"]
            right_arm = arms_bp["right"]
            contig_len = lengths[key]
            require(
                type(left_arm) is int
                and type(right_arm) is int
                and left_arm >= MIN_READ_EVIDENCE_ARM_BP
                and right_arm >= MIN_READ_EVIDENCE_ARM_BP
                and left_arm <= left["edge"]
                and right_arm <= contig_len - right["edge"]
                and left_arm <= contig_len
                and right_arm <= contig_len
                and left_arm + right_arm <= contig_len + max(0, left["edge"] - right["edge"]),
                "read-evidence admission needs two large cross-chromosome arms within contig bounds",
            )
        elif "arms_bp" in item:
            raise Q0EvidenceError("q0 breakpoint: arms_bp only belongs to read-evidence admission")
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
        admit = is_junction_admitted(
            read_evidence=read_evidence,
            read_first_admission=read_first_admission,
            is_internal_collapse=is_internal_collapse,
            is_intra_rearrangement=is_intra_rearrangement,
            is_wide_translocation=is_wide_translocation,
            shared_junction=item["shared_junction"],
            opposing_method_count=len(methods),
            powered=assay["powered"],
            credible_spans=spans,
            left_controls=lc,
            right_controls=rc,
            left_alternative=la,
            right_alternative=ra,
            bracket_bp=b - a,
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


TRIM_REASONS = frozenset({'protected_anomaly_outside_placement', 'complementary_span_trim'})


def trim_domains(decisions, lengths):
    from .common import canonical_json, sha256_bytes
    domains = {}
    for trim in decisions.get('placement_trims', ()):
        require(
            isinstance(trim, dict)
            and set(trim) == {
                'chromosome', 'dataset', 'contig', 'strand',
                'parent_domain', 'trimmed_domain', 'reason', 'seam_proof_sha256',
            },
            'invalid trim schema',
        )
        key = trim['dataset'], trim['contig']
        chrom, st = trim['chromosome'], trim['strand']
        parent = Interval(**trim['parent_domain'])
        span = Interval(**trim['trimmed_domain'])
        require(decisions['schema'] == HYBRID_CONSTRUCTION and key not in domains
                and key in lengths and parent == Interval(0, lengths[key])
                and st in ('+', '-') and parent.contains(span) and parent != span
                and (span.start == 0 or span.end == parent.end)
                and trim['reason'] in TRIM_REASONS, 'invalid trim domain')
        search = decisions['searches'][chrom]
        plan = search.get('hybrid_span_replacement', {})
        seams = plan.get('seams', [])
        incoming = [chrom, *key, span.start, span.end, st]
        require(plan.get('incoming') == incoming, 'unbound placement trim')
        slices, joins = (search['path'][k] for k in ('slices', 'joins'))
        ids = [s['placement_id'] for s in slices]
        require(len(ids) > 1 and len(joins) == len(ids) - 1, 'incomplete trimmed placement')
        indices = [idx for idx, pid in enumerate(ids) if pid == incoming]
        require(bool(indices) and len(indices) < len(ids), 'incomplete trimmed placement')
        is_prefix = indices == list(range(len(indices)))
        is_suffix = indices == list(range(len(ids) - len(indices), len(ids)))
        require(is_prefix or is_suffix, 'incomplete trimmed placement')
        edge = len(indices) - 1 if is_prefix else len(ids) - len(indices) - 1
        require(
            joins[edge] == dict(kind='reference_unknown', join_id=[chrom, *ids[edge:edge + 2]], n_bp=100),
            'wrong trim switch',
        )
        if len(indices) == 1:
            require(Interval(**slices[indices[0]]['interval']) == span, 'wrong trim switch')
        else:
            parts = [Interval(**slices[idx]['interval']) for idx in indices]
            for g_idx in range(indices[0], indices[-1]):
                jg = joins[g_idx]
                require(
                    jg.get('kind') == 'input_assembly_gap'
                    and jg.get('gap_source') == dict(dataset=key[0], contig=key[1]),
                    'wrong trim internal gap',
                )
                parts.append(Interval(**jg['gap_interval']))
            parts.sort()
            require(
                parts[0].start == span.start
                and parts[-1].end == span.end
                and all(a.end == b.start for a, b in zip(parts, parts[1:])),
                'wrong trim switch',
            )
        seam_sha = trim.get('seam_proof_sha256')
        if seam_sha is not None:
            require(
                len(seams) >= 1
                and seams[0]['support'] >= 3
                and incoming in seams[0]['window']['placements']
                and sha256_bytes(canonical_json(seams).encode()) == seam_sha
                and ids[edge:edge + 2] == seams[0]['window']['placements'],
                'unbound placement trim',
            )
        else:
            require(seams == [], 'unbound placement trim')
        domains[key] = (span, (chrom, st), plan['paf_offsets'])
    return domains


def validate_arm_index(decisions, cuts, lengths, resolve):
    """Index offsets are derived data, not evidence: verify their axis and source domain."""
    arms_by_key = {}
    trims = trim_domains(decisions, lengths)
    require(not trims.keys() & cuts.keys(), 'trim is not a cut')
    for ds, q in sorted(cuts.keys() | trims.keys()):
        trim = trims.get((ds, q))
        allowed = {trim[0]} if trim else set(arms(lengths[ds, q], cuts[ds, q]))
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
                if trim:
                    require(axis == trim[1] and [r[2] for r in arm['rows']] == trim[2], 'wrong trim offsets')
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
                    if trim:
                        cigar = next((v[5:] for v in raw.split() if v.startswith(b'cg:Z:')), None)
                        hit = clip_hit((a, b, axis[1], axis[0], int(z[7]), int(z[8]), int(z[11]), False),
                                       span.start, span.end, cigar)
                        require(
                            hit is not None and (hit[1] - hit[0]) * 100 >= 95 * (span.end - span.start),
                            'trim missing paired evidence',
                        )
        require(not trim or set(by_domain) == allowed, 'missing trim index')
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
