"""Native, unpolished Max runner. Executed inside the pinned TeloComp overlay."""

import csv
import json
import logging
import os
from pathlib import Path
import runpy
import sys


def build():
    import pysam
    from Bio import SeqIO
    from telocomp_Complement import post_tel_to_genome
    from telocomp_Det_Ext import process_bam_overhang

    spec = json.loads(Path("mapping.json").read_text())
    motif = spec["motif"]
    targets = [k.rsplit(".", 1) for k in spec["targets"]]
    aliases = {c: f"C{i:06d}" for i, c in enumerate(sorted({c for c, _ in targets}))}
    Path("chrom-alias.json").write_text(json.dumps(aliases))
    have = False
    for k in ("hifi", "ont"):
        d = Path(k)
        d.mkdir()
        sel = Path(k + "_selected")
        sel.mkdir()
        if k not in spec["bams"]:
            continue
        process_bam_overhang(spec["bams"][k], str(d), [motif], 0.2, logging.getLogger())
        for c, s in targets:
            f = d / f"{c}_{s}.fasta"
            if f.is_file():
                os.link(f, sel / f"{aliases[c]}_{s}.fasta")
                have = True
    for n in ("MaxLength_L", "MaxLength_R", "MaxLength_NP"):
        Path(n).mkdir()
    if have:
        sys.argv = [
            "telocomp_maxmin.py",
            "--Max_length",
            "--dir_ont",
            "ont_selected",
            "--dir_hifi",
            "hifi_selected",
        ]
        runpy.run_module("telocomp_maxmin", run_name="__main__")
        if not any(Path("MaxLength_NP").glob("*.fasta")):
            raise ValueError("native Max returned no winning records")
    with open("target-ref.fa", "x") as out:
        for rec in SeqIO.parse("ref.fa", "fasta"):
            if rec.id in aliases:
                rec.id = rec.name = aliases[rec.id]
                rec.description = ""
                SeqIO.write(rec, out, "fasta")
    post_tel_to_genome("MaxLength_NP", "target-ref.fa", motif)
    with open("telomere_positions.txt", newline="") as f:
        applied = list(csv.DictReader(f, delimiter="\t"))
    evidence = {}
    rev = {v: k for k, v in aliases.items()}
    for row in applied:
        a, s = row["chromosome"].rsplit("_", 1)
        chrom = rev[a]
        key = chrom + "." + s
        files = list(Path("MaxLength_" + s).glob(f"{a}_max_*_{s}.fasta"))
        if len(files) != 1 or key in evidence:
            raise ValueError("ambiguous Max read")
        winner = SeqIO.read(files[0], "fasta")
        read, tag = winner.id.split("|", 1)
        if tag not in (chrom + "_" + s, chrom + "_" + s + "_HiFi", chrom + "_" + s + "_ONT"):
            raise ValueError("Max read has wrong target")
        ext = str(winner.seq).upper()
        chosen = SeqIO.read(f"MaxLength_NP/{a}_longest_np_{s}.fasta", "fasta")
        if str(chosen.seq).upper() != ext or len(ext) != int(row["length"]):
            raise ValueError("native Max candidate mismatch")
        matches = set()
        for platform, bam in spec["bams"].items():
            with pysam.AlignmentFile(bam, "rb") as alignments:
                n = alignments.get_reference_length(chrom)
                pos = 0 if s == "L" else n - 1
                for aln in alignments.fetch(chrom, pos, pos + 1):
                    if (
                        aln.is_secondary
                        or aln.is_supplementary
                        or aln.query_name != read
                        or not aln.cigartuples
                    ):
                        continue
                    op, length = aln.cigartuples[0 if s == "L" else -1]
                    if op != 4 or length != len(ext):
                        continue
                    seq = aln.query_sequence or ""
                    clip = seq[:length] if s == "L" else seq[-length:]
                    if clip.upper() == ext and (
                        aln.reference_start == 0 if s == "L" else aln.reference_end == n
                    ):
                        prox_op, prox_len = aln.cigartuples[-1 if s == "L" else 0]
                        prox_clip = prox_len if prox_op in (4, 5) else 0
                        matches.add(
                            (
                                platform,
                                aln.is_reverse,
                                aln.reference_start,
                                aln.reference_end,
                                int(aln.mapping_quality),
                                int(prox_clip),
                                len(seq),
                            )
                        )
        if len(matches) != 1:
            raise ValueError("ambiguous or missing Max winning alignment")
        platform, reverse, start, end, mq, prox_clip, qlen = matches.pop()
        evidence[key] = dict(
            platform=platform,
            reverse=reverse,
            interval=[start, end],
            mapping_quality=mq,
            proximal_clip_bp=prox_clip,
            aligned_bp=end - start,
            query_length=qlen,
            trim=0,
            net=len(ext),
            extension=ext,
            reads=[read],
            method="TeloComp.Max_length",
            support_tier="tool_native_read_support",
        )
    changed = iter(SeqIO.parse("new_genome.fasta", "fasta"))
    with open("proposal.fa", "x") as out:
        for rec in SeqIO.parse("ref.fa", "fasta"):
            if rec.id in aliases:
                replacement = next(changed)
                if replacement.id != aliases[rec.id]:
                    raise ValueError("native complement changed chromosome order")
                rec.seq = replacement.seq
            SeqIO.write(rec, out, "fasta")
    if next(changed, None) is not None:
        raise ValueError("extra complemented chromosome")
    Path("max-evidence.json").write_text(json.dumps(evidence))
