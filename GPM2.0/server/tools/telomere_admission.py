"""Structural certificates are checked before scoring either side of a proposal."""

from lgz_core.splice import homologous
from refinement_policy import MAX_FLANK_REPLACEMENT_BP, RAW_TIP_BP
from lgz_step3 import terminal_signal, END_SEARCH_WINDOW as W

ADMISSION_POLICY_VERSION = "cgat.telomere-admission.v3"
MIN_ANCHOR_MAPQ = 20
MAX_PROXIMAL_CLIP_BP = MAX_FLANK_REPLACEMENT_BP


def conserved_tip(parent, chrom, n, side, t, ext, cert=None):
    if t <= RAW_TIP_BP:
        return True
    # Compare from the intact chromosome outwards. The published patch is
    # still addition-only: never swap native bases into the LGZ parent.
    if side == "L":
        tip, donor = parent.seq(chrom, 0, t)[::-1], ext[-t:][::-1]
    else:
        tip, donor = parent.seq(chrom, n - t, n), ext[:t]
    if tip.upper() == donor.upper() or (
        t <= MAX_FLANK_REPLACEMENT_BP and homologous(tip.decode(), donor.decode())
    ):
        return True
    return (
        isinstance(cert, dict)
        and t <= MAX_FLANK_REPLACEMENT_BP
        and cert.get("tip_trim_bp") == t
        and cert.get("support_tier") == "multi_molecule"
        and molecule_count(cert.get("bindings") or ()) >= 2
    )


def strong_anchor(cert):
    identity = cert.get("anchor_identity")
    aligned = cert.get("anchor_aligned_bp", cert.get("aligned_bp"))
    clip = cert.get("proximal_clip_bp")
    return (type(identity) in (int, float) and 0.95 <= identity <= 1
            and type(aligned) is int and aligned >= 3000
            and type(clip) is int and 0 <= clip <= MAX_PROXIMAL_CLIP_BP
            and all(row.get("original_id") and row.get("input_sha256") for row in cert["bindings"]))


def score(window, side, rules):
    return terminal_signal(window.decode(), "5prime" if side == "L" else "3prime", rules)


def molecule_count(bindings):
    # A read copied into a second input file is not independent support. PacBio
    # passes of one movie/ZMW likewise represent one physical molecule.
    def molecule(row):
        name = row["original_id"].split()[0]
        parts = name.split("/")
        return "/".join(parts[:2]) if len(parts) >= 3 and parts[1].isdigit() else name

    return len({molecule(row) for row in bindings})


def absolute_signal(signal, length, side):
    """Q3 was called on a bounded window; report positions on the complete chromosome."""
    offset = max(0, length - W) if side == "R" else 0
    return dict(
        signal,
        window_start=signal["window_start"] + offset,
        window_end=signal["window_end"] + offset,
        report_signal_intervals=[(a + offset, b + offset) for a, b in signal["report_signal_intervals"]],
    )


def admit(parent, native, evidence, targets, rules):
    if list(parent.records) != list(native.records):
        raise ValueError("native chromosome inventory/order changed")
    rows, accepted = {}, {}
    for chrom, (_, n, _) in parent.records.items():
        sides = [chrom + "." + s for s in "LR"]
        cert = [evidence.get(k, {}) for k in sides]
        (l, tl), (r, tr) = [(c.get("net", 0), c.get("trim", 0)) for c in cert]
        m = native.records[chrom][1]
        if min(l, r, tl, tr) < 0 or tl + tr >= n or n + l + r != m or (tl and not l) or (tr and not r):
            raise ValueError("invalid native terminal lengths: " + chrom)
        intact = parent.exact(native, chrom, 0, n, l)
        if not parent.exact(
            native,
            chrom,
            0 if intact else tl,
            n if intact else n - tr,
            l if intact else l + tl,
            unique=bool(l or r),
        ):
            raise ValueError("unexplained interior edit or ambiguous terminal offsets: " + chrom)
        windows = [parent.seq(chrom, 0, min(n, W)), parent.seq(chrom, max(0, n - W), n)]
        for i, (side, k, c, g, t, w) in enumerate(zip("LR", sides, cert, (l, r), (tl, tr), windows)):
            before = absolute_signal(score(w, side, rules), n, side)
            row = rows[k] = dict(
                target=k in targets,
                before=before,
                after=before,
                native_delta_bp=g,
                accepted_delta_bp=0,
                decision="unchanged",
                reason="no_candidate",
            )
            if not g:
                continue
            ext = native.seq(chrom, 0, l + tl) if i == 0 else native.seq(chrom, m - r - tr, m)
            expected = c.get("extension")
            if expected is not None and ext.upper() != expected.upper():
                raise ValueError("native graft contradicts winning sequence: " + k)
            row["native_evidence"] = {k: v for k, v in c.items() if k not in ("extension", "bindings")}
            row.update(
                decision="rejected",
                support_tier=c.get("support_tier"),
                evidence=c.get("bindings", []),
                trim_bp=t,
            )
            add = ext[:g] if i == 0 else ext[t:]
            combined = (add[:W] + w)[:W] if i == 0 else (w + add[-W:])[-W:]
            after = score(combined, side, rules)
            hits = after["report_signal_intervals"]
            after = absolute_signal(after, n + g, side)
            row["proposal_signal"] = after
            if not conserved_tip(parent, chrom, n, side, t, ext, c):
                row["reason"] = "rejected_terminal_replacement"
            elif k not in targets or before["present"]:
                row["reason"] = "protected_end"
            elif not after["present"] or not any(a < g if i == 0 else b > len(combined) - g for a, b in hits):
                row["reason"] = "no_new_terminal_signal"
            elif c.get("support_tier") not in (
                "multi_molecule",
                "single_molecule_best",
                "tool_native_read_support",
            ) or not c.get("bindings"):
                row["reason"] = "unverified_read_support"
            elif c["support_tier"] == "multi_molecule" and molecule_count(c["bindings"]) < 2:
                row["reason"] = "unverified_multi_molecule_support"
            elif (c.get("mapping_quality") is not None and int(c["mapping_quality"]) < MIN_ANCHOR_MAPQ
                  and not strong_anchor(c)):
                row["reason"] = "unanchored_low_mapq"
            elif c.get("proximal_clip_bp") is not None and int(c["proximal_clip_bp"]) > MAX_PROXIMAL_CLIP_BP:
                row["reason"] = "unanchored_proximal_clip"
            else:
                accepted[k] = add
                row.update(
                    after=after, decision="accepted", reason="verified_terminal_addition", accepted_delta_bp=g
                )
        if n < W and any(k in accepted for k in sides):
            both = accepted.get(sides[0], b"") + windows[0] + accepted.get(sides[1], b"")
            if any(
                score(both[:W] if s == "L" else both[-W:], s, rules)["present"] != rows[k]["after"]["present"]
                for s, k in zip("LR", sides)
            ):
                for k in sides:
                    if accepted.pop(k, None):
                        rows[k].update(
                            after=rows[k]["before"],
                            decision="rejected",
                            reason="coupled_terminal_windows",
                            accepted_delta_bp=0,
                        )
    if evidence.keys() - rows.keys():
        raise ValueError("unknown chromosome in terminal evidence")
    return rows, accepted
