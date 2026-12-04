"""Read-only entry, stage and axis projections. Never infer donors from assemblies."""

from collections import Counter
from functools import lru_cache
import hashlib
import re


def stages(cfg, timing, run_status):
    mode = cfg.get("entry_mode", "A")
    rows = timing.get("units", []) if isinstance(timing, dict) else timing or []
    units = []
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        unit = row.get("unit") or row.get("stage_id")
        if isinstance(unit, str):
            units.append(dict(row, unit=unit))

    groups = [
        ("00_intake", {"prepare"}),
        ("01_inputs", {"ref", "assign", "chr", "q0_chr", "q0_evidence", "backbone_comparison"}),
        (
            "02_q0",
            {
                "backbone_q0",
                "de_novo_q0",
                "lgz_prepare",
                "grt_prepare",
                "prepare_lgz_inputs",
                "prepare_grt_inputs",
            },
        ),
        (
            "03_lgz",
            {"grt_step1", "grt_step2", "grt_step3", "grt_step12", "step1", "step2", "step3"},
        ),
        ("04_gapfill", {"refinement"}),
        ("05_telomere", {"telomere_refinement"}),
        ("06_report", set()),
        ("07_delivery", {"package_full", "package_light"}),
    ]
    result = []
    for name, ids in groups:
        us = [
            u
            for u in units
            if u["unit"].partition(":")[0] in ids
            or (name == "07_delivery" and u["unit"].startswith("package_"))
        ]
        actual = [u for u in us if u.get("execution") != "not_run" and u.get("status") != "skipped"]
        states = {u.get("status", "unknown") for u in actual}
        reason = None
        if name == "00_intake" and not us:
            status, execution = "success", "computed"
        elif name == "06_report":
            status, execution = run_status or "unknown", "computed"
        elif not actual:
            reason = next((u["reason"] for u in us if u.get("reason")), None)
            if name == "03_lgz" and mode == "C":
                reason = "no_explicit_donors"
            status, execution = "skipped", "not_run"
            reason = reason or "not_requested"
        else:
            status = next(
                (
                    s
                    for s in ("failed", "interrupted", "running", "pending", "unknown")
                    if s in states
                ),
                "success",
            )
            execution = (
                "cache_reused"
                if all(u.get("execution") == "cache_reused" for u in actual)
                else "pending"
                if status == "pending"
                else "unknown"
                if status == "unknown"
                else "computed"
            )
        result.append(
            dict(
                id=name,
                status=status,
                execution=execution,
                reason=reason,
                units=[u["unit"] for u in us],
            )
        )
    return dict(
        schema="cgat.backbone-stages.v1",
        entry_mode=mode,
        stages=result,
        baseline_handoff=next((u for u in units if u["unit"] == "backbone_baseline"), None),
    )


def refinement_stage(ledger, batch):
    stage = next(s for s in ledger["stages"] if s["id"] == "04_gapfill")
    stage["tools"] = {k: r["status"] for k, r in batch["tools"].items()}
    if batch["status"] == "not_requested":
        stage.update(status="skipped", execution="not_run", reason="not_requested")
    elif batch["status"] == "no_remaining_gaps":
        stage.update(status="success", execution="computed", reason="no_remaining_gaps")


def count(value):
    if isinstance(value, list):
        return len(value)
    return value if type(value) is int and value >= 0 else None


def backbone_chromosomes(cfg, stats):
    measured = {r["sequence"]: r for r in (stats or {}).get("sequences", [])}
    result = []
    for r in cfg["records"]:
        row = measured.get(r["id"], {})
        if row.get("length_bp") != r["length"]:
            row = {}
        gaps = count(r.get("structural_gaps", row.get("gap_count")))
        masks = count(r.get("short_masks", row.get("short_mask_count")))
        # Older stats did not count short runs; zero is provable only if no short N bases exist.
        if masks is None and row.get("n_bp") is not None and row["n_bp"] == row.get("gap_bp"):
            masks = 0
        result.append(
            dict(
                chr=r["id"],
                length_bp=r["length"],
                structural_gap_count=gaps,
                short_mask_count=masks,
            )
        )
    return result


def total(rows, key):
    return sum(r[key] for r in rows) if all(r[key] is not None for r in rows) else None


def gap_policy(cfg):
    policy = cfg.get("gap_policy")
    return {"id": policy} if isinstance(policy, str) else policy


def length_stats(lengths):
    lengths = sorted(lengths, reverse=True)
    bp = sum(lengths)
    stats = dict(sequence_count=len(lengths), length_bp=bp, n50_bp=None, n90_bp=None)
    cumulative = 0
    for n in lengths:
        cumulative += n
        for key, pct in (("n50_bp", 50), ("n90_bp", 90)):
            if stats[key] is None and cumulative * 100 >= bp * pct:
                stats[key] = n
    return stats


def ticks(records):
    result, offset = [], 0
    for r in records:
        result.append(dict(id=r["id"], offset_bp=offset, length_bp=r["length"]))
        offset += r["length"]
    return result, offset


@lru_cache(maxsize=32)
def _paf_strands(path, signature, sha):
    # Multi-block bins retain one strand, not the orientations of all members.
    # Only the content-bound raw PAF can establish the two exact counts.
    digest, strands = hashlib.sha256(), Counter()
    with path.open("rb") as stream:
        for line in stream:
            digest.update(line)
            if line.strip():
                fields = line.split(b"\t", 5)
                if len(fields) < 6 or fields[4] not in (b"+", b"-"):
                    return None
                strands[fields[4]] += 1
    if digest.hexdigest() == sha:
        return strands[b"+"], strands[b"-"]
    return None


def comparison_summary(cfg, index, layout):
    if index is None:
        return None
    targets, bp = ticks(index["target_records"])
    views = []
    for v in index["views"]:
        query, query_bp = ticks(v["query_records"])
        bins = Counter(b["representative"]["strand"] for b in v["blocks"])
        blocks = v["total_blocks"]
        exact = (bins["+"], bins["-"]) if len(v["blocks"]) == blocks else None
        sha = v.get("alignment_artifact_sha256")
        if exact is None and layout and isinstance(sha, str) and re.fullmatch("[a-f0-9]{64}", sha):
            raw = layout.path("runs/backbone_comparison/" + sha + ".paf")
            if raw.is_file() and raw.resolve().is_relative_to(layout.root) and not raw.is_symlink():
                st = raw.stat()
                exact = _paf_strands(
                    raw, (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns), sha
                )
        plus, minus = exact if exact and sum(exact) == blocks else (None, None)
        version = v["version_id"]
        role = {
            "initial": "initial_backbone",
            "baseline": "lgz_baseline" if cfg["entry_mode"] == "B" else "direct_baseline",
        }.get(version, "refined_tool")
        # Gap tools publish their tool name; telomere variants use tel-<parent>-<tool>.
        version_role = role
        if role == "refined_tool":
            version_role = "telomere_refined" if version.startswith("tel-") else "gap_refined"
        views.append(
            dict(
                version_id=version,
                role=role,
                version_role=version_role,
                status=v["status"],
                query_total_bp=query_bp,
                query_ticks=query,
                total_blocks=blocks,
                shown_bins=len(v["blocks"]),
                plus_bins=bins["+"],
                minus_bins=bins["-"],
                plus_blocks=plus,
                minus_blocks=minus,
            )
        )
    return dict(
        available=True,
        reference_mode=index["reference_mode"],
        comparison_label=cfg["comparison"]["label"],
        target_total_bp=bp,
        target_ticks=targets,
        views=views,
    )


def intake_overview(cfg, refs, assemblies, *, external_stats=None, target_order=()):
    """Project only report-safe summary statistics, never input paths or sequences."""

    def dataset(row, role=None):
        stats = row.get("stats") or {}
        keys = ("sequence_count", "length_bp", "n50_bp", "n90_bp", "n_bp", "gap_bp", "gap_count")
        facts = {k: stats[k] for k in keys if type(stats.get(k)) is int and stats[k] >= 0}
        if "n90_bp" not in facts and stats.get("sequences"):
            facts["n90_bp"] = length_stats(r["length_bp"] for r in stats["sequences"])["n90_bp"]
        return dict(name=row["name"], role=role or row["role"], stats=facts)

    mode = cfg["entry_mode"] if cfg else "A"
    roles = dict(
        working_backbone=None,
        donor_datasets=[],
        external_comparison=None,
        reference_datasets=[],
        de_novo_assemblies=[],
    )
    initial, label, masks = None, None, 0
    if cfg:
        label = cfg["comparison"]["label"]
        working = refs[0] if refs else {"name": "Initial_user_backbone"}
        rows = backbone_chromosomes(cfg, working.get("stats"))
        masks = total(rows, "short_mask_count")
        sizes = length_stats(r["length"] for r in cfg["records"])
        initial = dict(
            name=working["name"],
            **sizes,
            structural_gap_count=total(rows, "structural_gap_count"),
            short_mask_count=masks,
            chromosomes=rows,
        )
        roles["working_backbone"] = dataset(working, "working_backbone")
        roles["working_backbone"]["stats"].update(sizes)
        by_name = {r["name"]: r for r in assemblies}
        roles["donor_datasets"] = [
            dataset(by_name.get(name, {"name": name}), "donor") for name in cfg["donor_datasets"]
        ]
        if cfg["reference_mode"] == "external":
            roles["external_comparison"] = dict(
                label=label,
                **dataset({"name": label, "stats": external_stats}, "external_comparison"),
            )
    else:
        roles["reference_datasets"] = [dataset(r) for r in refs]
        roles["de_novo_assemblies"] = [dataset(r) for r in assemblies]
    return dict(
        schema="cgat.entry-overview.v1",
        entry_mode=mode,
        backbone_mode="user_supplied" if cfg else "de_novo",
        reference_mode=cfg["reference_mode"] if cfg else "reference_guided",
        lgz_executed=mode != "C",
        q0_constructed=mode == "A",
        comparison_label=label,
        target_order=cfg["target_order"] if cfg else list(target_order),
        gap_policy=gap_policy(cfg) if cfg else None,
        short_mask_count=masks,
        initial_backbone=initial,
        input_roles=roles,
        stage_plan=None,
        comparison_summary=None,
    )


def run_overview(intake, cfg, comparison, plan, layout):
    """Attach run evidence without mutating the frozen input projection."""
    roles = intake["input_roles"]
    if comparison and roles["external_comparison"]:
        sizes = length_stats(r["length"] for r in comparison["target_records"])
        roles = dict(roles, external_comparison=dict(roles["external_comparison"], stats=sizes))
    return dict(
        intake,
        stage_plan=plan,
        input_roles=roles,
        comparison_summary=comparison_summary(cfg, comparison, layout),
    )
