"""Shared synthetic PAF/workspace helpers for reference-locality tests."""

from pathlib import Path


def paf(q, ql, qs, qe, strand, t, ts, te, mq=60, tl=50_000_000, de=0.001, tp="P", window=False, extra=()):
    block = qe - qs
    matches = int(block * (1 - de))
    tags = [f"tp:A:{tp}", f"de:f:{de}"]
    if window:
        tags.append("zw:Z:gpm_window_0001")
    tags.extend(extra)
    fields = [q, ql, qs, qe, strand, t, tl, ts, te, matches, block, mq, *tags]
    return "\t".join(str(v) for v in fields) + "\n"


def write_paf(path, lines):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(lines))
    return path


AXES = {f"chr{i}": 50_000_000 for i in (1, 2, 3)}
AXES.update({"chr1A": 50_000_000, "chr1B": 50_000_000, "chr1D": 50_000_000})
