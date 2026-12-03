"""Structural gaps for user-supplied chromosomes, never a global legacy default."""

import re

POLICY = "user_backbone_structural_n100_v1"
MIN_GAP = 100


def spans(sequence):
    cursor = 0
    for match in re.finditer(r"[Nn]{100,}", sequence):
        if match.start() > cursor:
            yield "source", cursor, match.start()
        yield "gap", match.start(), match.end()
        cursor = match.end()
    if cursor < len(sequence):
        yield "source", cursor, len(sequence)
