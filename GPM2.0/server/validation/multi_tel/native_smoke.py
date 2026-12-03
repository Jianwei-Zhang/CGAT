#!/usr/bin/env python3
"""Run every locked engine on one tiny, deterministic end (native lane only)."""

import argparse
from pathlib import Path
import random
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tools"))
from telomere_admission import admit
from telomere_path import Genome
from telomere_recipes import execute
from telomere_config import TOOLS
from workspace_layout import initialize_workspace


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("work", type=Path)
    p.add_argument("--tools", nargs="+", choices=TOOLS, default=TOOLS)
    a = p.parse_args()
    work = a.work.resolve()
    work.mkdir(parents=True, exist_ok=False)
    lay = initialize_workspace(work / "project", job_outputs=True, project_delivery=True)
    rand = random.Random(125911)
    body = "".join(rand.choices("ACGT", k=42000))
    motif = "TTAGGG"
    graft = motif * 145
    fasta = work / "base.fa"
    fasta.write_text(">chr_1\n" + motif * 45 + body + "\n")
    reads = work / "reads.fa"
    reads.write_text("".join(f">m{i}\n{body[-(21000 + i * 191) :]}{graft}\n" for i in range(4)))
    rules = [dict(rule_id="tel", motif=motif, chromosome_min_repeat=5)]
    plans = dict(motif=motif, targets=["chr_1.R"])
    groups = {"hifi": [str(reads)], "ont": []}
    with Genome(fasta, work) as parent:
        for tool in a.tools:
            job = work / tool
            job.mkdir()
            proposal, status, evidence, recipe = execute(tool, lay, job, parent, plans, groups, 2)
            with Genome(proposal, work) as native:
                rows, adds = admit(parent, native, evidence, plans["targets"], rules)
            print(tool, status, recipe["runtime_sha256"], {k: len(v) for k, v in adds.items()}, flush=True)
            if adds.get("chr_1.R", b"").upper() != graft.encode():
                raise ValueError(tool + ": missing verified synthetic graft")


if __name__ == "__main__":
    main()
