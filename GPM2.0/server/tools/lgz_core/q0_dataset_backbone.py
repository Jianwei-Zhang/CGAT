"""Select a whole dataset path for a single reference chromosome."""
from dataclasses import dataclass


@dataclass(frozen=True)
class PathScore:
    ds: str
    components: tuple
    footprint: int
    oriented: int
    internal_gaps: int = 0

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
