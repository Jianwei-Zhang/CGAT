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
    shadow: tuple = ()

    @property
    def gaps(self):
        return max(0, len(self.components) - 1) + self.internal_gaps


# Each additional reported gap must buy strictly more than 1% (1/100) of
# chromosome reference coverage on average (matching the 1% tie-break band below).
# Downstream LGZ Step1/2/3 can patch missing ends/arms from other donors,
# whereas fragmented pericentromeric shard piles create hard-to-close internal
# gaps that should not displace intact 0-2 gap backbones.
# Compare *differences*: a fragmented but much more complete assembly can still win.
# Cap the gap disqualification budget at MAX_GAP_PENALTY (5% of chromosome length,
# i.e. 5 gap-equivalents at GAP_SCALE=100) so an assembly with a large >5% collapse/
# deletion can never disqualify a substantially more complete assembly merely by
# having many fewer gaps.
GAP_SCALE = 100
MAX_GAP_PENALTY = 0.05
_MAX_GAP_PENALTY_GAPS = int(round(MAX_GAP_PENALTY * GAP_SCALE))


def select(paths, ref_length):
    """Choose a coverage leader unless a similarly complete path has fewer gaps."""
    nonempty = [p for p in paths if p.components]
    if not nonempty:
        return paths[0]

    # A simpler path disqualifies this one only when each extra gap buys
    # <= 1/GAP_SCALE (1%) of the chromosome on average, capped at MAX_GAP_PENALTY (5%).
    # No dataset has a veto.
    viable = [p for p in nonempty if not any(
        q.gaps < p.gaps
        and (p.oriented - q.oriented) * GAP_SCALE <= min(p.gaps - q.gaps, _MAX_GAP_PENALTY_GAPS) * ref_length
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
    extra_gaps = scored.gaps - baseline.gaps
    net_gain = baseline.penalty - scored.penalty - (baseline.oriented - scored.oriented)
    clean_gain = (
        baseline.penalty > 0
        and scored.penalty == 0
        and GAP_SCALE * net_gain > ref_length * min(extra_gaps, _MAX_GAP_PENALTY_GAPS)
    )
    reason = (
        "coverage_loss_gt_5pp"
        if loss > 5 * ref_length
        else "coverage_loss_gt_1pp_and_more_gaps"
        if loss > ref_length and extra_gaps > 0 and not clean_gain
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
                shadow_spill_components=[
                    dict(contig=q, start=lo, end=hi, off_bp=off) for (q, lo, hi), off in p.shadow
                ],
                effective_bp=p.oriented - p.penalty,
            )
            for p in paths
        ],
    )
