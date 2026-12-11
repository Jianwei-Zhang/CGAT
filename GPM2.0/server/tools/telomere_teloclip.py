"""Accept additions only. Never copy a Teloclip replacement into the delivered LGZ contig."""

import csv
import re
from pathlib import Path


def require(condition, msg):
    if not condition:
        raise ValueError(msg)


HEADER = "Contig|Original bp|Final bp|Left +bp|Right +bp|Total +bp|Left read|Right read|Left trim|Right trim".split(
    "|"
)


def number(cell):
    if cell == "-":
        return 0
    require(re.fullmatch(r"\+?(?:\d+|\d{1,3}(?:,\d{3})+)", cell), "invalid Teloclip integer: " + cell)
    return int(cell.replace(",", ""))


class TeloclipProjection:
    def __init__(self, report="extend.txt", overhangs="overhang.tsv"):
        text = Path(report).read_text()
        counts = re.findall(r"^\|\s*Contigs extended\s*\|\s*([\d,]+)\s*\|\s*$", text, re.M)
        require(len(counts) == 1, "missing Teloclip summary count")
        self.rows = {}
        section = re.search(r"^## Extensions Applied\s*$(.*?)(?=^## |\Z)", text, re.M | re.S)
        if section:
            table = [line.strip("|").split("|") for line in section[1].splitlines() if line.startswith("|")]
            require(
                len(table) >= 2 and [x.strip() for x in table[0]] == HEADER,
                "unexpected Teloclip table schema",
            )
            for cells in table[2:]:
                require(len(cells) == len(HEADER), "malformed Teloclip table row")
                cid, n, m, l, r, total, lr, rr, lt, rt = [x.strip() for x in cells]
                n, m, l, r, total, lt, rt = map(number, (n, m, l, r, total, lt, rt))
                require(
                    cid not in self.rows and n > 0 and n + l + r == m and l + r == total and lt + rt < n,
                    "bad extension lengths: " + cid,
                )
                self.rows[cid] = (n, m, l, r, lt, rt, lr, rr)
        require(len(self.rows) == number(counts[0]), "incomplete Teloclip table")
        # Store geometry only for winning reads.
        wanted = {
            (c, side, read)
            for c, (_, _, l, r, lt, rt, lr, rr) in self.rows.items()
            for side, gain, read in [("L", l, lr), ("R", r, rr)]
            if gain
        }
        self.geometry = set()
        with open(overhangs) as fh:
            for row in csv.DictReader(fh, delimiter="\t"):
                key = (row["contig"], row["end"], row["read"])
                if key in wanted:
                    n, a, b, gap, clip, net = map(
                        int,
                        (
                            row[k]
                            for k in (
                                "contig_length",
                                "aln_start",
                                "aln_end",
                                "gap_from_end",
                                "clip_length",
                                "overhang_length",
                            )
                        ),
                    )
                    require(
                        1 <= a <= b <= n and gap == (a - 1 if key[1] == "L" else n - b) and net == clip - gap,
                        "inconsistent overhang coordinates: " + str(key),
                    )
                    self.geometry.add((*key, n, gap, clip, net))

    def certificates(self, parent, bam):
        import pysam

        result = {}
        with pysam.AlignmentFile(bam, "rb") as alignments:
            for chrom, (n, m, l, r, lt, rt, lr, rr) in self.rows.items():
                require(
                    chrom in parent.records and n == parent.records[chrom][1],
                    "teloclip reference length mismatch",
                )
                for side, net, t, read in [("L", l, lt, lr), ("R", r, rt, rr)]:
                    if not net:
                        require(not t and read == "-", "trim without supported extension")
                        continue
                    require(
                        (chrom, side, read, n, t, net + t, net) in self.geometry,
                        "missing winning-read geometry: " + chrom + "." + side,
                    )
                    pos = t if side == "L" else n - t - 1
                    clips = set()
                    for a in alignments.fetch(chrom, pos, pos + 1):
                        if (
                            a.is_secondary
                            or a.is_supplementary
                            or a.query_name != read
                            or not a.cigartuples
                            or not a.query_sequence
                        ):
                            continue
                        op, length = a.cigartuples[0 if side == "L" else -1]
                        if (
                            op != 4
                            or length != net + t
                            or (a.reference_start if side == "L" else n - a.reference_end) != t
                        ):
                            continue
                        prox_op, prox_len = a.cigartuples[-1 if side == "L" else 0]
                        prox_clip = prox_len if prox_op in (4, 5) else 0
                        seq = a.query_sequence[:length] if side == "L" else a.query_sequence[-length:]
                        clips.add(
                            (
                                seq,
                                a.is_reverse,
                                a.reference_start,
                                a.reference_end,
                                int(a.mapping_quality),
                                int(prox_clip),
                                len(a.query_sequence),
                            )
                        )
                    require(len(clips) == 1, "ambiguous or missing winning alignment: " + read)
                    seq, reverse, start, end, mq, prox_clip, qlen = clips.pop()
                    result[chrom + "." + side] = dict(
                        net=net,
                        trim=t,
                        extension=seq.encode(),
                        reads=[read],
                        reverse=reverse,
                        interval=[start, end],
                        mapping_quality=mq,
                        proximal_clip_bp=prox_clip,
                        aligned_bp=end - start,
                        query_length=qlen,
                        support_tier="tool_native_read_support",
                        method="teloclip.extend",
                    )
        return result
