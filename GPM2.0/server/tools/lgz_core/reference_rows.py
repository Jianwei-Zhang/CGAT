"""Project a requested source interval through indexed assembly-to-reference PAF rows."""
import re

from .q0_sources import Interval, Q0EvidenceError


class ReferenceRows:
    def __init__(self, files, index):
        self.files = files
        self.index = index

    def blocks(self, source, window):
        rows = self.index[source.dataset].get(source.contig, ())
        relevant = [p for a, b, p in rows if a < window.end and window.start < b]
        if not relevant:
            return
        with self.files[source.dataset].open('rb') as stream:
            for offset in relevant:
                stream.seek(offset)
                fields = stream.readline().split()
                name, _, start, end, strand, chrom, _, ref_start, ref_end = fields[:9]
                if name.decode() != source.contig:
                    raise Q0EvidenceError('reference PAF index points to another contig')
                cigar = next((f[5:] for f in fields[12:] if f.startswith(b'cg:Z:')), None)
                if cigar is None:
                    continue  # A PAF hull alone is not a paired coordinate block.
                forward = strand == b'+'
                q, r = int(start if forward else end), int(ref_start)
                used = 0
                for m in re.finditer(rb'(\d+)([M=XIDN])', cigar):
                    if m.start() != used:
                        raise Q0EvidenceError('unsupported operation in reference PAF CIGAR')
                    used = m.end()
                    n, op = int(m[1]), m[2]
                    dq = 0 if op in (b'D', b'N') else n if forward else -n
                    dr = 0 if op == b'I' else n
                    if dq and dr and min(q,q+dq) < window.end and window.start < max(q,q+dq):
                        yield (Interval(min(q,q+dq), max(q,q+dq)), Interval(r, r+n), chrom.decode(),
                               strand.decode(), f'paf:{source.dataset}:{offset}:{m.start()}')
                    q, r = q+dq, r+dr
                if used != len(cigar) or (q,r) != (int(end if forward else start), int(ref_end)):
                    raise Q0EvidenceError('reference PAF CIGAR does not match alignment coordinates')
