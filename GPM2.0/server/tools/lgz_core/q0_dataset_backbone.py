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


def select(paths, ref_length):
    """Use dataset order for ties; never trade away baseline coverage for fewer joins."""
    base = paths[0]
    viable = [p for p in paths if p.components and p.footprint >= base.footprint and p.oriented >= base.oriented
              and (not base.components or p.gaps <= base.gaps)]
    if not viable:
        return base
    best = max(p.oriented for p in viable)
    return min((p for p in viable if (best - p.oriented) * 100 <= ref_length),
               key=lambda p: (p.gaps, -p.oriented, -p.footprint))
