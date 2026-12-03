"""Project a requested source interval through indexed assembly-to-reference PAF rows."""

import re

from .q0_sources import Interval, Q0EvidenceError


class ReferenceRows:
    def __init__(self, files, index):
        self.files = files
        self.index = index

    def blocks(self, source, window):
        rows = self.index[source.dataset].get(source.contig, ())
        if isinstance(rows, dict):
            domains = [
                (
                    arm["rows"],
                    window.intersection(Interval(arm["lo"], arm["hi"])),
                    (arm["target"], arm["strand"]),
                )
                for arm in rows["arms"]
            ]
        else:
            domains = [(rows, window, None)]
        with self.files[source.dataset].open("rb") as stream:
            for entries, domain, axis in domains:
                if domain is None:
                    continue
                for a, b, offset in entries:
                    if a < domain.end and domain.start < b:
                        yield from self._blocks(stream, source, domain, axis, a, b, offset)

    @staticmethod
    def _blocks(stream, source, window, axis, a, b, offset):
        stream.seek(offset)
        fields = stream.readline().split()
        name, _, start, end, strand, chrom, _, ref_start, ref_end = fields[:9]
        if (
            name.decode() != source.contig
            or (int(start), int(end)) != (a, b)
            or axis
            and axis != (chrom.decode(), strand.decode())
        ):
            raise Q0EvidenceError("reference PAF index points to another locus")
        cigar = next((f[5:] for f in fields[12:] if f.startswith(b"cg:Z:")), None)
        if cigar is None:
            return  # A PAF hull alone is not a paired coordinate block.
        forward = strand == b"+"
        q, r = int(start if forward else end), int(ref_start)
        used = 0
        for m in re.finditer(rb"(\d+)([M=XIDN])", cigar):
            if m.start() != used:
                raise Q0EvidenceError("unsupported operation in reference PAF CIGAR")
            used = m.end()
            n, op = int(m[1]), m[2]
            dq = 0 if op in (b"D", b"N") else n if forward else -n
            dr = 0 if op == b"I" else n
            if dq and dr and min(q, q + dq) < window.end and window.start < max(q, q + dq):
                lo, hi = max(min(q, q + dq), window.start), min(max(q, q + dq), window.end)
                rs = r + (lo - q if forward else q - hi)
                yield (
                    Interval(lo, hi),
                    Interval(rs, rs + hi - lo),
                    chrom.decode(),
                    strand.decode(),
                    f"paf:{source.dataset}:{offset}:{m.start()}",
                )
            q, r = q + dq, r + dr
        if used != len(cigar) or (q, r) != (int(end if forward else start), int(ref_end)):
            raise Q0EvidenceError("reference PAF CIGAR does not match alignment coordinates")
