"""Select a whole dataset path for a single reference chromosome."""
from dataclasses import dataclass, replace


@dataclass(frozen=True)
class PathScore:
    ds: str
    components: tuple
    footprint: int
    oriented: int
    internal_gaps: int = 0
    spill: int = 0
    penalty: int = 0

    @property
    def gaps(self):
        return max(0, len(self.components) - 1) + self.internal_gaps


# Charge one chromosome percentage point per four additional reported gaps.
# Compare *differences*: a fragmented but much more complete assembly can win.
GAP_SCALE = 400


def select(paths, ref_length):
    """Choose a coverage leader unless a similarly complete path has fewer gaps."""
    nonempty = [p for p in paths if p.components]
    if not nonempty:
        return paths[0]

    # A simpler path disqualifies this one only when each extra gap buys
    # <= 1/400 of the chromosome on average. No dataset has a veto.
    viable = [p for p in nonempty if not any(
        q.gaps < p.gaps and (p.oriented - q.oriented) * GAP_SCALE <= (p.gaps - q.gaps) * ref_length
        for q in nonempty)]
    best = max(p.oriented for p in viable)
    # Integer, inclusive 1% band; min is stable in original dataset order.
    return min((p for p in viable if (best - p.oriented) * 100 <= ref_length),
               key=lambda p: (p.gaps, -p.oriented, -p.footprint))


def guarded_select(paths, ref_length):
    baseline = select(paths, ref_length)
    adjusted = [replace(p, oriented=p.oriented - p.penalty) for p in paths]
    scored = paths[adjusted.index(select(adjusted, ref_length))]
    loss = (baseline.oriented - scored.oriented) * 100
    reason = (
        "coverage_loss_gt_5pp"
        if loss > 5 * ref_length
        else "coverage_loss_gt_1pp_and_more_gaps"
        if loss > ref_length and scored.gaps > baseline.gaps
        else None
    )
    return (baseline if reason else scored), dict(
        unpenalized=baseline.ds,
        penalized=scored.ds,
        reverted=reason,
        alternatives=[
            dict(
                dataset=p.ds,
                components=len(p.components),
                gaps=p.gaps,
                raw_ref_bp=p.footprint,
                oriented_ref_bp=p.oriented,
                spill_bp=p.spill,
                penalty_bp=p.penalty,
                effective_bp=p.oriented - p.penalty,
            )
            for p in paths
        ],
    )
