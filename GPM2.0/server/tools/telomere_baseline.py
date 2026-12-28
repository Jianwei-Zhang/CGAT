"""Select one committed parent; never select by mtime, name, or extension gain."""

import os
import re
import time
from collections import Counter
from pathlib import Path
from lgz_final import validate_baseline
from lgz_contract import validate_contract
from lgz_core.contract.validation_pass import CHANNEL_ENV, can_reuse_validation
from refinement_config import json_file, load_request
from refinement_commit import current_publication, targets
from refinement_batch import baseline_seal, check_seal
from refinement_path import identity
from refinement_tools import TOOLS as GAP
from run_orchestration import sha256_file
from runtime_verification import (
    FAST_STAT_MIN_BYTES,
    resolve_sealed_sha256,
    strict_verify,
)
from lgz_step3 import load_locked_telomere_rules, read_tsv, END_SEARCH_WINDOW as W
from post_lgz_telseeker import plan
from telomere_admission import score, absolute_signal


def gap_batch(layout, run):
    request = load_request(layout.root, run)
    receipt = json_file(layout.path(f".runtime/refinement/completions/{run}.json"))
    from refinement_tools import fingerprint

    if (
        receipt["run_id"] != run
        or receipt["request_sha256"] != fingerprint(request)
        or not re.fullmatch("[a-f0-9]{32}", receipt["batch_id"])
    ):
        raise ValueError("invalid gap completion")
    file = layout.path(f".runtime/refinement/batches/{receipt['batch_id']}.json")
    batch = json_file(file)
    if sha256_file(file) != receipt["batch_sha256"] or set(batch["tools"]) != set(request["selected"]):
        raise ValueError("gap batch changed")
    check_seal(batch["baseline_inputs"])
    check_seal(batch.get("reads_inputs", {}))
    return batch


def choose(selector, batch, metrics):
    if selector == "lgz":
        return "lgz"
    if selector.startswith("gap:"):
        tool = selector[4:]
        if tool not in GAP or batch is not None and batch["tools"].get(tool, {}).get("status") != "published":
            raise ValueError("blocked_parent: requested gap tool not published")
        return tool
    if selector != "auto":
        raise ValueError("unknown parent selector")
    if not batch or not batch["tools"] or batch["status"] == "no_remaining_gaps":
        return "lgz"
    if metrics:
        return max(metrics, key=lambda t: (metrics[t]["closed"], metrics[t]["accepted_edits"], -GAP.index(t)))
    raise ValueError("blocked_parent: no current gap publication")


def resolve(layout, request, integrated, *, lock=None):
    started = time.monotonic()
    channel = os.environ.get(CHANNEL_ENV)
    managed = bool(
        integrated
        and os.environ.get("GPM_REPORT_UNIT_ID") == "telomere_refinement"
        and os.environ.get("GPM_REPORT_RUN_ID") == request.get("run_id")
        and lock is not None
        and type(lock).__name__ == "ParentLock"
        and getattr(lock, "acquired", False)
    )
    reused = bool(managed and channel and can_reuse_validation(Path(channel), layout.root, request["run_id"]))
    fast_skip = bool(managed and not strict_verify())
    if not reused and not fast_skip:
        validate_contract(layout.root, runtime=True)
    label = "same-run reuse" if reused else ("fast readiness check" if fast_skip else "runtime validation")
    print(
        f"[TELOMERE CHECK] LGZ evidence: {label} "
        f"in {time.monotonic() - started:.2f}s",
        flush=True,
    )
    if not validate_baseline(layout.root):
        raise ValueError("invalid LGZ baseline publication")
    lgz = layout.path("05_final/00_lgz")
    q3 = lgz / "assembly.fa"
    lgz_ptr = json_file(layout.path(".runtime/refinement/lgz_baseline.json"))
    q3_sha = resolve_sealed_sha256(
        q3,
        expected_sha=(lgz_ptr.get("binding") or {}).get("assembly_sha256"),
        stamp=lgz_ptr.get("fasta_stat"),
        allow_symlink=False,
        hasher=sha256_file,
    )
    path = json_file(lgz / "final_path.json")
    run = request["run_id"]
    selector = request["baseline"]
    batch = None
    if selector != "lgz":
        if integrated and os.environ.get("GPM_BREAKPOINT_SKIPPED_REFINEMENT") != "1":
            batch = gap_batch(layout, run)
        elif selector == "auto":
            from report_overview_data import current_completion

            relative = current_completion(layout)
            if relative:
                batch = gap_batch(layout, Path(relative).stem)
            elif any(layout.path(".runtime/refinement/completions").glob("*.json")):
                raise ValueError("no verified current gap completion")
    metrics = {}
    if batch:
        for tool, row in batch["tools"].items():
            if row["status"] != "published":
                continue
            journal = current_publication(layout.root, tool)
            if (
                not journal
                or journal["transaction"] != row["publication_transaction"]
                or journal["run_id"] != row["run_id"]
            ):
                raise ValueError("published gap metrics are not from this attempt")
            directory = targets(layout, tool)["final"]
            prov = json_file(directory / "provenance.json")
            final = json_file(directory / "final_path.json")
            ancestry = final["baseline"]
            if ancestry != {"final_path_sha256": identity(path), "assembly_sha256": q3_sha}:
                raise ValueError("stale ranked gap parent")
            values = dict(closed=prov["counts"]["closed"], accepted_edits=prov["accepted_edit_count"])
            if any(type(v) != int or v < 0 for v in values.values()):
                raise ValueError("invalid gap ranking metrics")
            if (
                prov["tool"] != tool
                or prov["run_id"] != journal["run_id"]
                or values["accepted_edits"] != len(final["edits"])
                or values["closed"] != sum(row["status"] == "closed" for row in prov["gap_outcomes"])
            ):
                raise ValueError(
                    "gap ranking metrics disagree with committed edits and original-gap outcomes"
                )
            metrics[tool] = dict(
                **values,
                publication=journal["transaction"],
                provenance_sha256=sha256_file(directory / "provenance.json"),
            )
    name = choose(selector, batch, metrics)
    directory = lgz
    parent_assembly_sha = q3_sha
    parent_fasta_stat = lgz_ptr.get("fasta_stat")
    tx = sha256_file(lgz / "final_path.json")
    sealed = baseline_seal(layout.root)
    for candidate, m in metrics.items():
        pointer = layout.path(f".runtime/refinement/publication/{candidate}.json")
        sealed[str(pointer)] = sha256_file(pointer)
        sealed[str(targets(layout, candidate)["final"] / "provenance.json")] = m["provenance_sha256"]
    if name != "lgz":
        pub = current_publication(layout.root, name)
        if not pub or (
            batch
            and (
                batch["tools"][name]["publication_transaction"] != pub["transaction"]
                or batch["tools"][name]["run_id"] != pub["run_id"]
            )
        ):
            raise ValueError("gap parent changed or was not committed")
        directory = targets(layout, name)["final"]
        tx = pub["transaction"]
        fp = json_file(directory / "final_path.json")
        if fp["baseline"] != {"final_path_sha256": identity(path), "assembly_sha256": q3_sha}:
            raise ValueError("gap parent belongs to another LGZ assembly")
        pointer = layout.path(f".runtime/refinement/publication/{name}.json")
        sealed[str(pointer)] = sha256_file(pointer)
        parent_fasta_stat = pub.get("fasta_stat")
        parent_assembly_sha = resolve_sealed_sha256(
            directory / "assembly.fa",
            expected_sha=pub["areas"]["final"]["new"]["files"].get("assembly.fa"),
            stamp=parent_fasta_stat,
            allow_symlink=False,
            hasher=sha256_file,
        )
    for f in [
        layout.path(".runtime/refinement/lgz_baseline.json"),
        layout.path("grt/evidence/step3/terminal_status.tsv"),
        layout.path("metadata/grt_telomere_rules.tsv"),
        *(directory / n for n in ("final_path.json", "provenance.json", "sources.tsv")),
    ]:
        sealed[str(f)] = sha256_file(f)
    for fa, expected_sha in ((q3, q3_sha), (directory / "assembly.fa", parent_assembly_sha)):
        st = fa.stat()
        if not strict_verify() and st.st_size >= FAST_STAT_MIN_BYTES:
            sealed[str(fa)] = {"size": st.st_size, "mtime_ns": st.st_mtime_ns}
        else:
            sealed[str(fa)] = expected_sha
    return (
        directory,
        dict(
            parent_id=name,
            parent_tx=tx,
            parent_metrics=metrics,
            considered={t: r["status"] for t, r in (batch or {}).get("tools", {}).items()},
            assembly_sha256=parent_assembly_sha,
            path_sha256=sealed[str(directory / "final_path.json")],
            provenance_sha256=sealed[str(directory / "provenance.json")],
            lgz_sha256=q3_sha,
        ),
        sealed,
    )


def scan(genome, rules):
    return {
        c + "." + s: absolute_signal(
            score(genome.seq(c, 0, min(W, n)) if s == "L" else genome.seq(c, max(0, n - W), n), s, rules),
            n,
            s,
        )
        for c, (_, n, _) in genome.records.items()
        for s in "LR"
    }


def census(layout, q3, parent):
    rules = load_locked_telomere_rules(layout.root)
    rows = read_tsv(layout.path("grt/evidence/step3/terminal_status.tsv"))
    ends, _, _, _ = plan(rows, rules)
    before = scan(parent, rules)
    original = scan(q3, rules)
    if ends.keys() != original.keys() or list(original) != list(before):
        raise ValueError("parent/Q3 census mismatch")
    statuses = {(r["chr"], r["terminal"]): r["final_status"] for r in rows}
    motifs = {r["rule_id"]: r["motif"] for r in rules}
    # Historic frozen rule IDs need not carry a '-rc' suffix. Group actual
    # reverse complements, retaining the frozen forward spelling for the tool.
    families = {}
    for rid, m in sorted(motifs.items(), key=lambda row: row[0].endswith("-rc")):
        rc = m.translate(str.maketrans("ACGT", "TGCA"))[::-1]
        families.setdefault(m, families.get(rc, m))
        families.setdefault(rc, families[m])
    counts = Counter()
    targets = []
    discordant = []
    for k, (c, t) in ends.items():
        known = statuses[c, t] != "unresolved"
        present = original[k]["present"]
        if known != present:
            discordant.append(k)
            continue
        if known:
            counts.update({families[motifs[i]] for i in original[k]["matched_rule_ids"]})
        elif not before[k]["present"]:
            targets.append(k)
    top = [m for m, n in counts.items() if n == max(counts.values())]
    motif = top[0] if len(top) == 1 else None
    reason = (
        "skipped_no_canonical_hits"
        if not counts
        else "skipped_ambiguous_motif"
        if not motif
        else "skipped_no_unresolved_ends"
        if not targets
        else None
    )
    return rules, dict(
        motif=motif,
        counts=dict(counts),
        targets=targets,
        q3=original,
        before=before,
        discordant=discordant,
        q3_status={k: statuses[v] for k, v in ends.items()},
        skip=reason,
    )
