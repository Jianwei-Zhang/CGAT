"""Projection of a run-scoped backbone plan. Skipped work has no measurement."""


def stages(cfg, timing, run_status):
    units = timing["units"]

    def matches(unit, *names):
        return any(unit == n or unit.startswith(n + ":") for n in names)

    groups = [
        ("00_intake", []),
        (
            "01_inputs",
            [
                u
                for u in units
                if matches(
                    u["unit"], "ref", "assign", "chr", "q0_chr", "backbone_comparison"
                )
            ],
        ),
        (
            "02_q0",
            [u for u in units if matches(u["unit"], "backbone_q0", "de_novo_q0")],
        ),
        (
            "03_lgz",
            [
                u
                for u in units
                if matches(u["unit"], "grt_step1", "grt_step2", "grt_step3")
            ],
        ),
        ("04_gapfill", [u for u in units if u["unit"] == "refinement"]),
        ("05_telomere", [u for u in units if u["unit"] == "telomere_refinement"]),
        ("06_report", []),
        ("07_delivery", [u for u in units if u["unit"].startswith("package_")]),
    ]
    result = []
    for name, us in groups:
        actual = [u for u in us if u["execution"] != "not_run"]
        states = {u["status"] for u in actual}
        reason = None
        if name == "00_intake":
            status, execution = "success", "computed"
        elif name == "06_report":
            status, execution = run_status, "computed"
        elif not actual:
            status, execution, reason = (
                "skipped",
                "not_run",
                "no_explicit_donors" if name == "03_lgz" else "not_requested",
            )
        else:
            status = next(
                (
                    s
                    for s in ("failed", "interrupted", "running", "pending")
                    if s in states
                ),
                "success",
            )
            execution = (
                "cache_reused"
                if all(u["execution"] == "cache_reused" for u in actual)
                else "computed"
                if status != "pending"
                else "pending"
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
        entry_mode=cfg["entry_mode"],
        stages=result,
        baseline_handoff=next(
            (u for u in units if u["unit"] == "backbone_baseline"), None
        ),
    )
