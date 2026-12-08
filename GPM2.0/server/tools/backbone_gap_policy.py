"""Structural gaps for user-supplied chromosomes, never a global legacy default."""

import re

try:
    from lgz_core.common import iter_n_runs
except ModuleNotFoundError:
    from .lgz_core.common import iter_n_runs

POLICY = "user_backbone_structural_n100_v1"
MIN_GAP = 100


def spans(sequence):
    cursor = 0
    if hasattr(sequence, "iter_chunks"):
        for start, end in iter_n_runs(sequence, MIN_GAP):
            if start > cursor:
                yield "source", cursor, start
            yield "gap", start, end
            cursor = end
    else:
        for match in re.finditer(r"[Nn]{100,}", sequence):
            if match.start() > cursor:
                yield "source", cursor, match.start()
            yield "gap", match.start(), match.end()
            cursor = match.end()
    if cursor < len(sequence):
        yield "source", cursor, len(sequence)
